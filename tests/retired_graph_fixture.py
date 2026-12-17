"""Populate an earlier catalog with graph markers discarded by migration 0043."""

from pathlib import Path
from shutil import copyfile
from uuid import uuid4

from app.analytics.database import ProjectionsDatabase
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
    artifact = AnalyticsPipeline(source, clock=lambda: now).project_account(account).artifact
    store = SQLiteAnalyticsProjectionStore(database, activation=activation, canonical_identity_reader=source.read_identity)
    try:
        assert store.replace_artifact(artifact, creator_account_id=account)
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
