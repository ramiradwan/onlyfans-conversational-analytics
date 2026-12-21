"""Populate an earlier catalog with graph markers discarded by migration 0043."""

from pathlib import Path
from shutil import copyfile
from uuid import uuid4

from app.analytics.database import ProjectionsDatabase
from app.analytics.graph_analysis_facts import (
    BLOCK_BYTES, BLOCK_MESSAGES, TOPIC, binary, block_hasher, encode_fact, expanded_message, fact_payload,
    lookup_entries, opaque, prefix, selection_hasher, timestamp,
)
from app.analytics.graph_constructors import stable_node_id
from app.analytics.source_snapshot import encoded
from app.models.analytics import GraphNodeKind
from app.analytics.opaque_refs import account_ref
from app.analytics.ownership import current_build_owner
from app.analytics.projection_encoding import projection_document


_RETIRED_TABLES = (
    'generation_graph_segments', 'graph_segments', 'graph_node_identities', 'graph_node_content',
    'graph_edge_content', 'graph_membership_pages', 'graph_segment_membership_pages', 'graph_membership_nodes',
    'graph_membership_edges', 'graph_segment_chunks', 'conversation_graph_refs', 'conversation_graph_units',
    'conversation_enrichment_refs', 'conversation_enrichment_units', 'enrichment_refs', 'enrichment_owned_records',
    'enrichment_content', 'conversation_fragments', 'conversation_page_refs', 'conversation_owned_pages',
    'conversation_page_sets', 'conversation_page_content',
)


def earlier_catalog(directory, version):
    catalog = Path(directory) / f"catalog-{version}"
    catalog.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve().parents[1] / "app" / "analytics" / "sql"
    for migration in source.glob("*.sql"):
        if int(migration.name[:4]) <= version:
            copyfile(migration, catalog / migration.name)
    return catalog


def seed_owned_projection(path, *, version, account, source, activation, now):
    from app.analytics.pipeline import AnalyticsPipeline
    from app.analytics.sqlite_projection_store import SQLiteAnalyticsProjectionStore

    database = ProjectionsDatabase(path, migrations_dir=earlier_catalog(path.parent, version))
    from tests.continuous_analytics_fixture import OwnedGraphProjector

    store = SQLiteAnalyticsProjectionStore(database, activation=activation, canonical_identity_reader=source.read_identity)
    try:
        pipeline = AnalyticsPipeline(source, projections=store, graph_projector=OwnedGraphProjector(), clock=lambda: now)
        # These catalogs predate graph_layout. Materialize the stored graph only after migration.
        artifact = pipeline._build(account, source.account_read_model(account), projection_generation=1)
        options = dict(creator_account_id=account, canonical_identity=source.read_identity(account))
        generation = store.stage_artifact(artifact, **options)
        assert store.publish_generation(generation, **options)
    finally:
        store.close()
    return database, artifact


def seed_retired_graph(path, *, version, account, identity, activation, now, artifact=None, blocks=1, block_bytes=1):
    database = ProjectionsDatabase(path, migrations_dir=earlier_catalog(path.parent, version))
    owner = current_build_owner("fixture-owner")
    epoch = uuid4().hex
    generation = str(uuid4())
    partition = account_ref(account)
    digest = "sha256:" + "a" * 64
    projection = artifact.projection if artifact is not None else None
    pipeline = projection.pipeline_revision if projection else 'fixture-retired'
    configuration = projection.pipeline_config_digest if projection else digest
    pipeline_identity = projection.pipeline_identity_digest if projection else digest
    projection_hash = projection.projection_digest if projection else digest
    graph_hash = projection.graph_digest if projection else digest
    activation.register_publication_epoch(epoch, owner.owner_id, owner.capability_digest)
    intent = activation.reserve(
        creator_account_id=account, account_ref=partition, generation_id=generation,
        canonical_identity=identity, projection_digest=projection_hash, graph_digest=graph_hash,
        pipeline_revision=pipeline, pipeline_config_digest=configuration,
        pipeline_identity_digest=pipeline_identity, expected_previous_generation_id=None,
        expected_previous_revision=None, publication_epoch=epoch, writer_owner=owner,
        publication_capability_digest=owner.capability_digest,
    )
    intent = activation.complete(intent)
    parameters = dict(
        account=partition, epoch=epoch, generation=generation, owner=owner.owner_id,
        capability=owner.capability_digest, revision=identity.revision,
        identity=identity.content_digest, pipeline=intent.pipeline_revision,
        configuration=configuration, pipeline_identity=pipeline_identity, projection=projection_hash, graph=graph_hash,
        document=projection_document(projection) if projection else None,
        nodes=projection.graph.node_count if projection else 0,
        edges=projection.graph.edge_count if projection else 0,
        pid=owner.pid, process_start=owner.process_started_at, nonce=owner.instance_nonce,
        now=now.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        intent=intent.intent_id, witness=intent.witness_sequence, digest=digest[7:],
        blocks=blocks, block_bytes=block_bytes,
        node_id='g1:' + '0' * 64, edge_id='e1:' + '0' * 64,
        chat='c1:' + '1' * 64, second_chat='c1:' + '2' * 64, participant='p1:' + '3' * 64,
    )
    script = Path(__file__).with_name("fixtures").joinpath("retired_graph.sql").read_text(encoding="utf-8")
    with database.transaction() as connection:
        for statement in script.split(";"):
            if statement.strip():
                connection.execute(statement, parameters)
        tables = _RETIRED_TABLES + (('generation_content_bulk_cleanup',) if version >= 22 else ())
        for table in tables:
            assert connection.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone(), table
        assert not connection.execute('PRAGMA foreign_key_check').fetchall()
    return database


def _blocks(conversation, check):
    block, size = [], 0
    for index in range(len(conversation.rows)):
        item, input_digest = conversation.rows[index]
        check()
        row, mentions = encode_fact(item, input_digest)
        payload = fact_payload(row, mentions)
        if len(payload) > BLOCK_BYTES:
            raise ValueError("analysis_message_exceeds_block_budget")
        if len(block) == BLOCK_MESSAGES or size + len(payload) > BLOCK_BYTES:
            yield block
            block, size = [], 0
        block.append((item, row, mentions, payload))
        size += len(payload)
    yield block


def _block_write_plan(conversation, config, check):
    first = 0
    for block in _blocks(conversation, check):
        digest = block_hasher(conversation.metrics, config)
        for _, _, _, payload in block:
            digest.update(payload)
        yield first, len(block), digest.digest(), block
        first += len(block)


def seed_analysis_blocks(writer, conversations, config, check, changes):
    account, generation = writer.partition_key, writer.generation_id
    selection = selection_hasher(generation, account)
    with writer._owned_transaction() as db:
        published_questions = db.execute("PRAGMA user_version").fetchone()[0] >= 45
    for ordinal, conversation in enumerate(conversations):
        metrics = conversation.metrics
        if metrics.account_ref != account:
            raise ValueError("analysis_account_mismatch")
        cref = binary(metrics.conversation_ref)
        participant = binary(metrics.participant_ref)
        for block_ordinal, (first_sequence, count, identity, block) in enumerate(
            _block_write_plan(conversation, config, check)
        ):
            check()
            questions = None
            if published_questions and conversation.questions is not None:
                coverage, messages = conversation.questions
                questions = encoded([coverage, [x[3] for x in messages[first_sequence:first_sequence + count]]])
            selection.update(fact_payload(
                (cref, ordinal, participant, conversation.input_digest, conversation.cutoff,
                 block_ordinal, first_sequence), (identity,),
            ))
            if questions:
                selection.update(questions.encode())
            with writer._owned_transaction() as db:
                existing = db.execute(
                    "SELECT block_id FROM analysis_blocks WHERE creator_account_id=? AND digest=?",
                    (account, identity),
                ).fetchone()
                if existing is None:
                    block_id = db.execute(
                        """INSERT INTO analysis_blocks(owner_generation,creator_account_id,conversation_ref,
                               digest,schema_version,message_count,mention_count,fact_bytes,first_sent_at,last_sent_at)
                           VALUES (?,?,?,?,1,?,?,?,?,?)""",
                        (generation, account, cref, identity, len(block), sum(len(x[2]) for x in block),
                         sum(len(x[3]) for x in block), block[0][1][2] if block else None,
                         block[-1][1][2] if block else None),
                    ).lastrowid
                    _insert_block(db, block_id, block, generation, account, metrics, check)
                else:
                    block_id = existing[0]
                values = (generation, account, cref, ordinal, participant,
                     prefix(stable_node_id(account, GraphNodeKind.CONVERSATION, metrics.conversation_ref)),
                     prefix(stable_node_id(account, GraphNodeKind.PARTICIPANT, metrics.participant_ref)),
                     timestamp(metrics.started_at), conversation.input_digest, conversation.cutoff,
                     block_ordinal, first_sequence, block_id)
                if published_questions:
                    values += (questions,)
                db.execute("INSERT INTO generation_analysis_blocks VALUES (" +
                           ",".join("?" for _ in values) + ")", values)
    with writer._owned_transaction() as db:
        db.execute("UPDATE projection_generations SET analysis_selection_digest=? WHERE generation_id=?",
                   (selection.digest(), generation))


def _insert_block(db, block_id, block, generation, account, metrics, check):
    previous = None
    db.executemany("INSERT INTO analysis_messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ((block_id, slot, *row) for slot, (_, row, _, _) in enumerate(block)))
    routes = []
    for slot, (item, _, mentions, _) in enumerate(block):
        check()
        for kind, ordinal, ref, taxonomy, label, confidence, evidence in mentions:
            existing = db.execute(
                """SELECT concept_id,taxonomy_or_type,label FROM analysis_concepts
                   WHERE creator_account_id=? AND kind=? AND reference=?""", (account, kind, ref),
            ).fetchone()
            if existing is not None:
                if (existing[1], existing[2]) != (taxonomy, label):
                    raise ValueError("analysis_concept_collision")
                concept = existing[0]
            else:
                identity = stable_node_id(account, GraphNodeKind.TOPIC if kind == TOPIC else GraphNodeKind.ENTITY,
                                          opaque("t1" if kind == TOPIC else "x1", ref))
                concept = db.execute(
                    "INSERT INTO analysis_concepts VALUES (NULL,?,?,?,?,?,?,?)",
                    (generation, account, kind, ref, prefix(identity), taxonomy, label),
                ).lastrowid
            db.execute("INSERT INTO analysis_mentions VALUES (?,?,?,?,?,?,?)",
                       (block_id, slot, kind, ordinal, concept, confidence, evidence))
        nodes, edges = expanded_message(account, metrics, item, previous, routes_only=True)
        previous = (nodes[0].node_id, item.enrichment.sent_at)
        routes.extend((block_id, slot, *route) for route in lookup_entries(nodes, edges))
    db.executemany("INSERT INTO analysis_lookup VALUES (?,?,?,?,?)", routes)
