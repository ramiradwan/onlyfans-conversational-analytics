"""Carry an existing enrichment proof through protected generation cleanup."""

from dataclasses import dataclass, field, replace
import hashlib
import json

from app.analytics.conversation_enrichment_units import ConversationEnrichmentProof
from app.analytics.validation_receipt import content_stamp, generation_binding


GUARD_NAMES = (
    'conversation_enrichment_units_immutable',
    'conversation_enrichment_units_replace_blocked',
    'conversation_enrichment_units_referenced',
    'conversation_enrichment_refs_building',
    'conversation_enrichment_refs_immutable',
    'conversation_enrichment_refs_delete',
    'conversation_enrichment_refs_replace_blocked',
    'projection_generation_transition_monotonic',
    'projection_generation_identity_immutable',
    'projection_generation_delete_retired_only',
    'generation_content_bulk_cleanup_insert',
    'generation_content_bulk_cleanup_delete',
    'generation_content_bulk_cleanup_update',
    'generation_content_bulk_cleanup_arm_epoch',
    'generation_content_bulk_cleanup_graph_arm_epoch',
    'conversation_page_content_reclaim',
    'conversation_graph_refs_delete',
    'conversation_graph_unit_reclaim',
    'generation_content_conversation_page_sets_delete',
    'generation_content_conversation_pages_delete',
    'generation_content_conversation_page_content_delete',
    'generation_content_conversation_page_refs_delete',
)
GUARD_DIGEST = "256dbd8dfa5dfac13911a2683fa9cdc665bd45fa3b03f251fd1dc687465cc85b"
GUARD_DIGESTS = {
    17: GUARD_DIGEST,
    18: GUARD_DIGEST,
    19: "74e6d61917e9f0b644d2d85fcd2166689280849c7e913c7042d7556f8c6f8ba0",
    20: "080907d543c0fe5632ac20ceaf4273232f751caacd08bac9145d5daf4a7d158e",
    21: "080907d543c0fe5632ac20ceaf4273232f751caacd08bac9145d5daf4a7d158e",
    22: "3712667e2921862395802fb1e0d7745ef628c9a32c08be28e4b9c80f99f1e0af",
    23: "bf3daafe97f37c06e8edfc54bf5167a9557c14abb83771a2f56016f7c1547abd",
    # Index-only migration; retain the complete existing guard signature.
    24: "bf3daafe97f37c06e8edfc54bf5167a9557c14abb83771a2f56016f7c1547abd",
    25: "bf3daafe97f37c06e8edfc54bf5167a9557c14abb83771a2f56016f7c1547abd",
    26: "3a1478a6d7d4ecf7239df3530a44a4fcc696440cc46ce6207388b9a08c2161ed",
    27: "a67374cd22423347fffd1c558b34c727f3746cbb3efb3b365b7090613d311fc2",
    28: "68736086295d8fb34c6b80ad3e88762cfe33710b5e81137f4c2cb9d458601e70",
    29: "68736086295d8fb34c6b80ad3e88762cfe33710b5e81137f4c2cb9d458601e70",
    30: "08e451131368ced1fd5483644c2dc3bdd7d8a3ebd4fa487b75f5aa479eede23a",
    31: "08e451131368ced1fd5483644c2dc3bdd7d8a3ebd4fa487b75f5aa479eede23a",
    32: "08e451131368ced1fd5483644c2dc3bdd7d8a3ebd4fa487b75f5aa479eede23a",
    33: "bfe729c21de3f6f5ea61ac499e25b965c3884bf1ef2a146736d5fa2aa9d7fbc4",
    34: 'f78d4ebc931f3c9648a0afa0810156f49ba2efcb6d7765cb0d0a5ad9a20f8f34',
    35: 'f78d4ebc931f3c9648a0afa0810156f49ba2efcb6d7765cb0d0a5ad9a20f8f34',
    36: 'f78d4ebc931f3c9648a0afa0810156f49ba2efcb6d7765cb0d0a5ad9a20f8f34',
    37: 'ba2424b66a5e83baec959475009809f916e46ce76bdcfe890d8d9c0875e15bbb',
    38: '256a9c953a68a4240162418581496086866c8aa07eccf3ca55ab8992dad234a5',
    39: 'b35e3f20693fca68a459bb720d5c6ed68a80aa90dec49273b293995a6a241db3',
    40: '3fa080ca1688ac0ab019cf7765832ac062286afec5a492bed3040dae101182a6',
    41: '3fa080ca1688ac0ab019cf7765832ac062286afec5a492bed3040dae101182a6',
    42: '1703c0c1200254c5c8e6e3227f4813c907bc505d8c2b992731bc8a0660812cfc',
}


def _guards_match(connection):
    if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        return False
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if version >= 23:
        state = connection.execute(
            "SELECT page_retirement,graph_retirement "
            "FROM generation_content_bulk_cleanup WHERE singleton=1"
        ).fetchone()
        if state is None or any(int(value) != 0 for value in state):
            return False
    elif version >= 22:
        state = connection.execute(
            "SELECT page_retirement FROM generation_content_bulk_cleanup WHERE singleton=1"
        ).fetchone()
        if state is None or int(state[0]) != 0:
            return False
    rows = connection.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
    )
    try:
        signatures = {row[0]: hashlib.sha256(row[1].encode()).hexdigest() for row in rows}
    finally:
        rows.close()
    encoded = json.dumps(signatures, sort_keys=True, separators=(",", ":")).encode()
    expected = GUARD_DIGESTS.get(version)
    return expected is not None and hashlib.sha256(encoded).hexdigest() == expected


@dataclass(frozen=True, slots=True)
class EnrichmentProofTransition:
    proof: ConversationEnrichmentProof
    account_ref: str
    references: tuple[tuple, ...]
    connection: object = field(repr=False, compare=False)


def _references(connection, generation_id, expected_count):
    rows = connection.execute(
        """SELECT r.creator_account_id,r.conversation_ref,r.unit_id,r.ordinal,
                  r.input_digest,r.config_digest,r.retention_cutoff,r.expires_at,
                  u.unit_id
           FROM conversation_enrichment_refs r
           LEFT JOIN conversation_enrichment_units u
             USING(creator_account_id,unit_id)
           WHERE r.generation_id=? ORDER BY r.conversation_ref""",
        (generation_id,),
    )
    try:
        return tuple(tuple(row) for row in rows.fetchmany(expected_count + 1))
    finally:
        rows.close()


def capture_transition(connection, generation, proof):
    """Capture only a currently valid proof inside the caller's write transaction."""
    if not connection.in_transaction:
        raise ValueError("enrichment_transition_requires_transaction")
    if generation is None or proof is None:
        return None
    if (generation["status"] not in ("active", "activation_pending")
            or proof.generation_id != generation["generation_id"]
            or proof.binding != generation_binding(generation)
            or proof.stamp != content_stamp(connection)
            or not _guards_match(connection)):
        return None
    account = generation["creator_account_id"]
    expected = tuple(sorted(
        (header.account_ref, header.conversation_ref, header.unit_id)
        for header in proof.headers
    ))
    if not expected or any(value[0] != account for value in expected):
        return None
    references = _references(connection, proof.generation_id, len(expected))
    if (tuple(row[:3] for row in references) != expected
            or any(row[2] != row[8] for row in references)):
        return None
    return EnrichmentProofTransition(proof, account, references, connection)


def finish_transition(connection, transition):
    """Return a proof to install only after the enclosing transaction commits."""
    if not connection.in_transaction:
        raise ValueError("enrichment_transition_requires_transaction")
    if transition is None or transition.connection is not connection:
        return None
    proof = transition.proof
    generation = connection.execute(
        """SELECT * FROM projection_generations
           WHERE generation_id=? AND creator_account_id=? AND status='active'""",
        (proof.generation_id, transition.account_ref),
    ).fetchone()
    stamp = content_stamp(connection)
    if (generation is None or proof.binding != generation_binding(generation)
            or stamp is None or stamp[:3] != proof.stamp[:3]
            or stamp[3] < proof.stamp[3] or not _guards_match(connection)):
        return None
    # With the same schema, active references and their selected content cannot
    # be replaced or updated. Check the complete selection, including order and
    # retention bounds, without opening immutable payloads again.
    if _references(connection, proof.generation_id, len(transition.references)) != transition.references:
        return None
    return replace(proof, stamp=tuple(stamp))
