"""Verify the tracking schema and bind a publication to its source token."""

from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import secrets
from threading import RLock
import time

from app.analytics.identity import CanonicalIdentity, token_identity
from app.analytics.opaque_refs import account_ref

TOKEN_SCHEMA_DIGEST = '98dbe712bc3c6e4858d17166358b8162dbd4d9bdebf572430842d9c5d7ab0cab'
TRIGGER_CHECK_SECONDS = 60.0


@dataclass(frozen=True)
class SourceToken:
    schema: int
    value: str
    revision: int

    @property
    def identity(self):
        return token_identity(self.revision, self.value)


@dataclass(frozen=True, slots=True)
class SourceIdentityProof:
    """Authenticate an independently observed source snapshot and its safety cut."""

    account_ref: str
    token: SourceToken
    identity: CanonicalIdentity
    signature: str
    cut: tuple | None = None


_PROOF_SECRET = secrets.token_bytes(32)


def _graph_build_evidence(source: str, projection_digest: str) -> tuple[str, str]:
    """Bind the full graph's verified content to its source for this process."""
    payload = json.dumps([source, projection_digest], separators=(",", ":")).encode()
    return source, hmac.new(_PROOF_SECRET, b"graph-build\0" + payload, hashlib.sha256).hexdigest()


def _proof_payload(account: str, token: SourceToken, identity: CanonicalIdentity, cut=None) -> bytes:
    return json.dumps(
        [account, token.schema, token.value, token.revision,
         identity.revision, identity.content_digest, cut],
        ensure_ascii=True, separators=(",", ":"),
    ).encode("utf-8")


def source_identity_proof(
    account_id: str, token: SourceToken | None, identity: CanonicalIdentity, *, cut=None
) -> SourceIdentityProof | None:
    if token is None or token.identity != identity:
        return None
    account = account_ref(account_id)
    signature = hmac.new(
        _PROOF_SECRET, _proof_payload(account, token, identity, cut), hashlib.sha256
    ).hexdigest()
    return SourceIdentityProof(account, token, identity, signature, cut)


def verify_source_identity_proof(
    account_id: str,
    identity: CanonicalIdentity,
    proof: object,
    current_token: SourceToken | None,
) -> bool | None:
    """Return None when the proof cannot establish the source identity."""

    if not isinstance(proof, SourceIdentityProof) or current_token is None:
        return None
    account = account_ref(account_id)
    if proof.account_ref != account or proof.identity != identity:
        return None
    expected = hmac.new(
        _PROOF_SECRET, _proof_payload(account, proof.token, identity, proof.cut), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(proof.signature, expected):
        return None
    return current_token == proof.token


class SourceTokens:
    def __init__(self, *, monotonic=time.monotonic):
        self._clock = monotonic
        self._lock = RLock()
        self._schema = None
        self._deadline = 0.0

    def token(self, connection, account_id: str) -> SourceToken | None:
        schema = int(connection.execute('PRAGMA schema_version').fetchone()[0])
        with self._lock:
            now = self._clock()
            if self._schema is None or self._schema[0] != schema or now >= self._deadline:
                rows = connection.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'analytics_source_token_*'").fetchall()
                values = {row[0]: hashlib.sha256(row[1].encode()).hexdigest() for row in rows}
                digest = hashlib.sha256(json.dumps(values, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='analytics_source_tokens'").fetchone()
                self._schema = (schema, digest == TOKEN_SCHEMA_DIGEST and exists is not None)
                self._deadline = now + TRIGGER_CHECK_SECONDS
            valid = self._schema[1]
        if not valid:
            return None
        row = connection.execute('''SELECT t.token,h.canonical_revision FROM analytics_source_tokens t
            JOIN account_heads h ON h.creator_account_id=t.creator_account_id
            WHERE t.creator_account_id=?''', (account_id,)).fetchone()
        if row is None or not isinstance(row[0], str) or not re.fullmatch('[0-9a-f]{32}', row[0]):
            return None
        return SourceToken(schema, row[0], int(row[1]))


_READ_HEAD_COLUMNS = """, a.canonical_revision,EXISTS(SELECT 1 FROM canonical_change_record
                   WHERE creator_account_id=e.creator_account_id AND pending_from IS NOT NULL)"""
_READ_HEAD_JOIN = "JOIN account_heads a USING(creator_account_id)"


def publication_cut(db, account):
    """Observe the independent barrier sequence in the source snapshot."""
    return _publication_state(db, account, check_head=False)


def _publication_state(db, account, *, check_head):
    """Only readers need the head and pending changes in the marker snapshot."""
    read_columns = _READ_HEAD_COLUMNS if check_head else ""
    read_join = _READ_HEAD_JOIN if check_head else ""
    row = db.execute(f"""
        SELECT hex(e.epoch),i.store_id,i.restore_incarnation,p.canonical_store_id,p.incarnation,
               p.installation_id,p.auth_store_id,p.valid,h.safety_revision,
               coalesce((SELECT max(deletion_revision) FROM deletion_barriers
                         WHERE creator_account_id=e.creator_account_id),0){read_columns}
        FROM canonical_change_epochs e JOIN analytics_change_heads h USING(creator_account_id)
        {read_join}
        CROSS JOIN knowledge_store_identity i LEFT JOIN authoritative_pair p ON p.singleton=i.singleton
        WHERE e.creator_account_id=? AND i.singleton=1""", (account,)).fetchone()
    if row is None or row[7] == 0 or row[3] not in (None, row[1]):
        return None
    return tuple(row)


def allows_publication(db, account, identity, proof, current):
    """Only a signed build snapshot can survive an intervening append."""
    return (isinstance(proof, SourceIdentityProof) and proof.cut is not None
            and current is not None and current.revision > identity.revision
            and current.schema == proof.token.schema
            and verify_source_identity_proof(account, identity, proof, proof.token) is True
            and publication_cut(db, account) == proof.cut)


def check_published_cut(db, account, revision, cut, *, conversation=None, budget=None, membership=None,
                        exact_evidence=False):
    """Match the captured store and check removals since the publication, for the account or the given conversations."""
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.opaque_refs import conversation_ref

    if isinstance(conversation, str):
        conversation = {conversation}
    state = _publication_state(db, account, check_head=True)
    if state is None:
        raise ProjectionUnavailable(availability="building")
    current, head, pending = state[:10], state[10], state[11]
    if (not isinstance(cut, (tuple, list)) or len(cut) != 10
            or tuple(cut[:8]) != current[:8] or pending
            or head < revision or current[8] < cut[8] or current[9] < cut[9]):
        raise ProjectionUnavailable(availability="building")
    # Exact evidence uses the indexed live-message and barrier checks on the same snapshot.
    if exact_evidence or current[8:] == tuple(cut[8:]):
        return False
    if budget:
        budget.check()
    if current[9] > cut[9]:
        if conversation is None:
            raise ProjectionUnavailable(availability="building")
        for kind, key in db.execute("""SELECT scope_kind,scope_key FROM deletion_barriers
                WHERE creator_account_id=? AND deletion_revision>?""", (account, cut[9])):
            if budget:
                budget.consume()
            if kind == "account" or (kind == "conversation" and conversation_ref(account, key) in conversation):
                raise ProjectionUnavailable(availability="building")
            if kind == "participant":
                for (chat,) in db.execute("""SELECT chat_id FROM participant_deletion_chat_scopes
                        WHERE creator_account_id=? AND participant_scope_key=?""",
                                          (account, key)):
                    if budget:
                        budget.consume()
                    if conversation_ref(account, chat) in conversation:
                        raise ProjectionUnavailable(availability="building")
    # A conversation stamp survives purging its last message.
    for scope, key in db.execute("""SELECT DISTINCT scope,scope_key FROM canonical_change_record
            WHERE creator_account_id=? AND pending_from IS NULL AND revision>?""", (account, revision)):
        if budget:
            budget.consume()
        if scope == 'conversation':
            ref = conversation_ref(account, key)
            if conversation is not None and ref not in conversation:
                continue
            if membership is None or not membership(db, key, ref):
                raise ProjectionUnavailable(availability="building")
        elif conversation is None:
            raise ProjectionUnavailable(availability="building")
    return True
