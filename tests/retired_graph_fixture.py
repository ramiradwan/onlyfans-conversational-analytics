"""Populate legacy projection documents or graph markers for upgrades."""

from pathlib import Path
from shutil import copyfile
from uuid import uuid4

from app.analytics.database import ProjectionsDatabase
from app.analytics.opaque_refs import account_ref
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


def seed_retired_graph(path, *, version, account, identity, now, artifact=None, blocks=1, block_bytes=1):
    database = ProjectionsDatabase(path, migrations_dir=earlier_catalog(path.parent, version))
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
    parameters = dict(
        account=partition, epoch=epoch, generation=generation, owner="fixture-owner",
        capability=digest, revision=identity.revision,
        identity=identity.content_digest, pipeline=pipeline,
        configuration=configuration, pipeline_identity=pipeline_identity, projection=projection_hash, graph=graph_hash,
        document=projection_document(projection) if projection else None,
        nodes=projection.graph.node_count if projection else 0,
        edges=projection.graph.edge_count if projection else 0,
        pid=1, process_start=now.isoformat(), nonce=uuid4().hex,
        now=now.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        intent=uuid4().hex, witness=1, digest=digest[7:],
        blocks=blocks, block_bytes=block_bytes,
        node_id='g1:' + '0' * 64, edge_id='e1:' + '0' * 64,
        chat='c1:' + '1' * 64, second_chat='c1:' + '2' * 64, participant='p1:' + '3' * 64,
    )
    script = Path(__file__).with_name("fixtures").joinpath("retired_graph.sql").read_text(encoding="utf-8")
    # Versions 6–9 exercise document upgrades before segmented graph storage existed.
    documents_only = version in (6, 7, 8, 9)
    if documents_only:
        script, boundary, _ = script.partition("INSERT INTO graph_partition_stats")
        assert boundary and projection is not None
    with database.transaction() as connection:
        for statement in script.split(";"):
            if statement.strip():
                connection.execute(statement, parameters)
        tables = _RETIRED_TABLES + (('generation_content_bulk_cleanup',) if version >= 22 else ())
        if not documents_only:
            for table in tables:
                assert connection.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone(), table
        assert not connection.execute('PRAGMA foreign_key_check').fetchall()
    return database


def seed_legacy_summary(path, *, version=51):
    """One real metric in an unfinished selection for the historical backfills."""
    from app.analytics.enrichment import EnrichmentStage
    from app.analytics.metrics import build_conversation_metrics
    from app.models.analytics import CanonicalConversation, CanonicalMessage

    assert version in (46, 49, 50, 51)
    database = ProjectionsDatabase(path, migrations_dir=earlier_catalog(path.parent, version))
    stamp = "2026-09-10T12:00:00.000000Z"
    account = "synthetic-summary"
    conversation = CanonicalConversation(
        conversation_id="chat", platform_user_id="peer",
        messages=[CanonicalMessage(message_id="one", source_ordinal=0, text="",
                                   sent_at=stamp, direction="inbound")],
    )
    inputs = EnrichmentStage().enrich_conversation(account, conversation)
    metric = build_conversation_metrics(account, conversation, inputs)
    partition = account_ref(account)
    digest = "sha256:" + "1" * 64
    chat = bytes.fromhex(metric.conversation_ref[3:])
    peer = bytes.fromhex(metric.participant_ref[3:])
    with database.transaction() as db:
        db.execute("INSERT INTO projection_publication_epochs VALUES('epoch','owner',?,'open',?,NULL)",
                   (digest, stamp))
        db.execute("""INSERT INTO projection_generations(
            generation_id,creator_account_id,status,schema_version,build_version,canonical_revision,
            canonical_content_digest,canonical_high_water_json,pipeline_revision,pipeline_config_digest,
            pipeline_identity_digest,publication_epoch,owner_id,owner_pid,owner_process_started_at,
            owner_instance_nonce,owner_capability_digest,lease_expires_at,started_at,graph_layout)
            VALUES('sample',?,'building',3,'sample',1,?,'{}','sample',?,?,'epoch','owner',1,?,'abc',?,?,?,'analysis')""",
            (partition, digest, digest, digest, stamp, digest, stamp, stamp))
        db.execute("""INSERT INTO analysis_publications(seq,generation_id,creator_account_id,basis,retention_cutoff)
                      VALUES(1,'sample',?,0,'2026-07-01T00:00:00.000000Z')""", (partition,))
        db.execute("""INSERT INTO analysis_messages(
            creator_account_id,valid_from,valid_to,conversation_ref,message_ref,sent_at,stream_epoch,source_seq,
            message_id,skipped,direction,character_count,sentiment_label,sentiment_score,sentiment_confidence,
            sentiment_evidence_count,engagement_state,engagement_confidence,engagement_signal_count,input_digest)
            VALUES(?,1,1,?,?,?,1,1,'one',0,0,0,1,zeroblob(8),zeroblob(8),0,0,zeroblob(8),0,zeroblob(32))""",
            (partition, chat, bytes.fromhex(inputs[0].message_ref[3:]), stamp))
        db.execute("""INSERT INTO analysis_metrics(
            creator_account_id,valid_from,valid_to,conversation_ref,participant_ref,conversation_prefix,
            participant_prefix,started_at,chat_key,input_digest,metrics,response_ticks)
            VALUES(?,1,1,?,?,?,?,?,'chat',zeroblob(32),?,'[]')""",
            (partition, chat, peer, chat[:8], peer[:8], stamp, metric.model_dump_json()))
        if version >= 49:
            db.execute("""UPDATE analysis_publications SET window_totals='[1,1,1,0,0,"0","0",[],{}]',
                          reply_index=zeroblob(8) WHERE seq=1""")
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    return database
