"""Persisted analysis layout parity against the frozen graph fixture."""

from collections import Counter
from contextlib import contextmanager
from shutil import copyfile
from struct import pack
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.graph_algorithm_fixture import seed_legacy_metric

from app.analytics.graph_projection import stable_node_id
from app.analytics.graph_store import GraphReferentialIntegrityError, GraphStoreError
from app.analytics.opaque_refs import account_ref, conversation_ref, message_ref
from app.analytics.validation_receipt import ValidationReceipts, content_stamp
from app.models.analytics import GraphAlgorithmBounds, GraphNodeKind, GraphRelation, GraphTraversalBounds
from app.persistence import sqlite_api as sqlite3
from app.persistence.backup import backup_projections_database, verify_backup
from tests.test_graph_logical_records import (
    ACCOUNT, FIRST, LONG, NOW, OTHER, algorithm_answers, bounded_answers, build_reference, exchange_bytes, expected,
    fact_pricing_digest, pricing_signature, records, reference, section_signatures, source_rows,
)


pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]

RETIRED_GRAPH_OBJECTS = {
    "graph_node_identities", "graph_node_content", "graph_edge_content", "graph_segments",
    "generation_graph_segments", "graph_segment_nodes", "graph_segment_edges",
    "graph_membership_pages", "graph_segment_membership_pages", "graph_membership_nodes", "graph_membership_edges",
    "graph_segment_chunks", "graph_segment_chunk_headers", "conversation_graph_units", "conversation_graph_refs",
    "conversation_enrichment_units", "conversation_enrichment_refs", "enrichment_content", "enrichment_refs",
    "enrichment_owned_records", "conversation_fragments", "conversation_page_sets", "conversation_page_content",
    "conversation_page_refs", "conversation_owned_pages", "generation_content_bulk_cleanup",
    "enrichment_reuse", "conversation_pages",
}


@pytest.fixture(scope="module")
def persisted(tmp_path_factory, reference):
    yield from build_reference(tmp_path_factory.mktemp("analysis-facts"),
                               layout="analysis", match_source=reference.source)


def test_complete_artifact_matches_base(reference, persisted):
    for account, legacy in reference.artifacts.items():
        partition = account_ref(account)
        actual = persisted.artifacts[account]
        assert actual == legacy
        graph = persisted.stores.graph
        assert records(graph.nodes(partition)) == records(legacy.nodes)
        assert records(graph.edges(partition)) == records(legacy.edges)
        assert graph.partition_revision(partition) == legacy.projection.source_revision
        for node in {item.kind: item for item in legacy.nodes}.values():
            assert graph.get_node(partition, node.node_id) == node
        with graph.database.shared_reads(), persisted.source.history.database.shared_reads():
            for edge in legacy.edges:
                assert graph.get_edge(partition, edge.edge_id) == edge
    legacy, actual = reference.artifacts[ACCOUNT], persisted.artifacts[ACCOUNT]
    assert exchange_bytes(actual, persisted) == exchange_bytes(legacy, reference)
    assert fact_pricing_digest(actual.nodes, actual.edges, persisted) == fact_pricing_digest(
        legacy.nodes, legacy.edges, reference,
    )


@pytest.mark.parametrize("section", (
    "message_precedes", "sequence", "sent", "received_by", "contains", "cross_block",
    "conversation_precedes", "participates_in", "affects", "engagement", "topics",
    "topic_edges", "entities", "entity_edges",
))
def test_persisted_section_matches_base(reference, persisted, expected, section):
    def sections(fixture):
        artifact = fixture.artifacts[ACCOUNT]
        reader = fixture.stores.graph
        partition = artifact.projection.account_ref
        return section_signatures(reader.nodes(partition), reader.edges(partition),
                                  artifact.projection.message_enrichments)

    assert sections(persisted)[section] == sections(reference)[section] == expected["sections"][section]


def test_bounded_answers_match_base(reference, persisted):
    assert bounded_answers(persisted.stores.graph) == bounded_answers(reference.stores.graph)


def test_algorithm_input_multiset_matches_base(reference, persisted, monkeypatch):
    from app.analytics.networkx_adapter import BoundedNetworkXAlgorithms

    original = BoundedNetworkXAlgorithms._graph
    inputs = []

    def observe(subgraph, check):
        graph = original(subgraph, check)
        inputs.append((sorted(graph.nodes), sorted(graph.edges(keys=True))))
        return graph

    monkeypatch.setattr(BoundedNetworkXAlgorithms, "_graph", staticmethod(observe))
    legacy = algorithm_answers(reference.stores.graph)
    expected_inputs = inputs.copy()
    inputs.clear()
    assert algorithm_answers(persisted.stores.graph) == legacy
    assert inputs == expected_inputs


def test_published_pricing_three_way_result(reference, persisted, expected):
    assert pricing_signature(persisted) == pricing_signature(reference) == expected["pricing"]


@pytest.mark.asyncio
async def test_metric_responses_match_base(reference, persisted, monkeypatch):
    from app.services import insights_service as insights

    responses = []
    for fixture in (reference, persisted):
        async def projection(account, *, source=None):
            return fixture.stores.projections.get(account, canonical_identity=fixture.source.read_identity(account))

        monkeypatch.setattr(insights, "active_projection", projection)
        monkeypatch.setattr(insights, "analytics_runtime", lambda source=None: SimpleNamespace(
            source=fixture.source, pipeline=fixture.pipeline,
        ))
        responses.append([
            (await read(start, end, ACCOUNT)).model_dump(mode="json")
            for start, end in ((None, None), (FIRST, NOW), (FIRST, FIRST))
            for read in (insights.fetch_topic_metrics, insights.fetch_sentiment_trend,
                         insights.fetch_response_time_metrics)
        ])
        responses[-1].append((await insights.build_analytics_update(ACCOUNT, FIRST, NOW)).model_dump(mode="json"))
        responses[-1].append(insights.saved_metrics(ACCOUNT))
        raw = fixture.source.account_read_model(ACCOUNT)
        responses[-1].append(insights._conversations_from_snapshot(
            ACCOUNT, raw, fixture.artifacts[ACCOUNT].projection,
        ))
    assert responses[0] == responses[1]


@pytest.mark.parametrize("surface", ("full_sync", "conversation_list"))
@pytest.mark.asyncio
async def test_public_snapshot_responses_match_base(reference, persisted, monkeypatch, surface):
    from app.analytics.identity import canonical_identity
    from app.services import insights_service as insights

    responses = []
    for fixture in (reference, persisted):
        async def canonical_account(account):
            return fixture.source.account_read_model(account)

        async def active_projection(account, snapshot):
            return fixture.stores.projections.get(account, canonical_identity=canonical_identity(snapshot))

        scheduler = SimpleNamespace(canonical_account=canonical_account, active_projection=active_projection)
        runtime = SimpleNamespace(source=fixture.source, pipeline=fixture.pipeline, scheduler=scheduler)
        monkeypatch.setattr(insights, "analytics_runtime", lambda source=None: runtime)
        account_responses = {}
        for account in fixture.artifacts:
            if surface == "full_sync":
                response = await insights.get_full_snapshot(account)
                account_responses[account] = response.model_dump(mode="json")
            else:
                account_responses[account] = records(await insights.fetch_conversations_for_account(account))
        responses.append(account_responses)
    assert responses[0] == responses[1]


def test_persisted_projection_backup_verifies(persisted):
    path = persisted.directory / "analysis.backup"
    manifest = backup_projections_database(persisted.stores.database, path)
    assert verify_backup(path, expected_store="projections") == manifest


def test_builtin_readers_omit_retired_graph_storage(persisted, monkeypatch):
    import re

    database = persisted.stores.database
    with database.read() as db:
        schema = tuple(db.execute("SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL"))
    names = {row[0] for row in schema}
    assert not names & RETIRED_GRAPH_OBJECTS
    obsolete = re.compile(r"\b(?:" + "|".join(sorted(RETIRED_GRAPH_OBJECTS)) + r")\b")
    assert not any(obsolete.search(row[1]) for row in schema)

    observed = []
    connect = database.connect

    def trace_connect():
        db = connect()
        db.set_trace_callback(lambda statement: observed.append(bool(obsolete.search(statement))))
        return db

    monkeypatch.setattr(database, "connect", trace_connect)
    assert persisted.stores.projections.get_artifact(ACCOUNT) == persisted.artifacts[ACCOUNT]
    assert bounded_answers(persisted.stores.graph)
    assert algorithm_answers(persisted.stores.graph)
    assert pricing_signature(persisted)
    assert observed and not any(observed)


def test_layout_selection_is_explicit(reference, persisted):
    for fixture, layout in ((reference, "graph"), (persisted, "analysis")):
        with fixture.stores.database.read() as connection:
            generations = connection.execute(
                "SELECT graph_layout FROM projection_generations WHERE status='active'"
            )
            assert Counter(row[0] for row in generations) == {layout: len(fixture.artifacts)}
    partition = account_ref(ACCOUNT)
    absent = stable_node_id(partition, GraphNodeKind.MESSAGE, message_ref(ACCOUNT, LONG, "missing"))
    assert persisted.stores.graph.get_node(partition, absent) is None


def builtin_pipeline(fixture, clock=lambda: NOW):
    from app.analytics.runtime import _build_pipeline

    return _build_pipeline(fixture.source, configuration=SimpleNamespace(
        backend="sqlite", projections_path=fixture.directory / "analytics.sqlite3",
        canonical_path=fixture.directory / "canonical.sqlite3", canonical_database=None,
        activation=fixture.stores.projections.activation, findings=SimpleNamespace(clock=clock),
    ))


@pytest.fixture
def small_legacy(tmp_path):
    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         legacy_version=41) as fixture:
        yield fixture


@pytest.fixture
def small_owned(tmp_path, analytics_schema):
    for path in analytics_schema:
        copyfile(path, tmp_path / path.name)
    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         layout="owned") as fixture:
        yield fixture


@pytest.fixture
def pre_retirement_catalog(tmp_path):
    from pathlib import Path
    from shutil import copyfile

    def build(version):
        catalog = tmp_path / f"catalog-{version}"
        catalog.mkdir()
        for migration in Path("app/analytics/sql").glob("*.sql"):
            if int(migration.name[:4]) <= version:
                copyfile(migration, catalog / migration.name)
        return catalog
    return build


@pytest.fixture
def pre_2b_legacy(tmp_path):
    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         legacy_version=41) as fixture:
        yield fixture


_OPTIONAL_RETIRED_REFERENCES = {
    'owned-cache': {'enrichment_owned_records'},
    'shared-cache': {'enrichment_content', 'enrichment_refs'},
    'membership-v1': {'conversation_graph_units', 'conversation_graph_refs'},
    'enrichment-unit': {'conversation_enrichment_units', 'conversation_enrichment_refs'},
    'fragment': {'conversation_fragments'},
    'page-set': {'conversation_page_sets'},
    'owned-page': {'conversation_page_sets', 'conversation_owned_pages'},
    'shared-page': {'conversation_page_sets', 'conversation_page_content', 'conversation_page_refs'},
}


@pytest.mark.parametrize('references', [*_OPTIONAL_RETIRED_REFERENCES, 'combined'])
def test_retirement_keeps_caller_owned_graph_with_optional_references(tmp_path, pre_retirement_catalog, references):
    from pathlib import Path
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.pipeline import AnalyticsPipeline
    from app.persistence.backup import (
        _destination_database, _discarded_built_in_generations, backup_canonical_database, restore_backup,
    )
    from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
    from tests.retired_graph_fixture import seed_retired_graph

    rows = {account: {LONG: (participant, messages[:6])} for account in (ACCOUNT, OTHER)
            for participant, messages in (source_rows()[account][LONG],)}
    catalog = pre_retirement_catalog(41)
    with contextmanager(build_reference)(tmp_path, rows=rows, project=False, migrations_dir=catalog) as fixture:
        store = fixture.stores.projections
        store.close()
        pipeline = AnalyticsPipeline(fixture.source, clock=lambda: NOW)
        obsolete = pipeline.project_account(OTHER).artifact
        seed_retired_graph(fixture.stores.database.path, version=41, account=OTHER,
            identity=fixture.source.read_identity(OTHER), activation=store.activation, now=NOW,
            artifact=obsolete).release_wal_anchor()
        from app.analytics.retention_store import RetentionBoundSQLiteAnalyticsProjectionStore

        def seed_optional_references(phase, generation):
            if phase != 'built':
                return
            tables = (set.union(*_OPTIONAL_RETIRED_REFERENCES.values()) if references == 'combined'
                      else _OPTIONAL_RETIRED_REFERENCES[references])
            script = Path(__file__).with_name('fixtures').joinpath('retired_graph.sql').read_text(encoding='utf-8')
            with fixture.stores.database.transaction() as db:
                parameters = dict(generation=generation, account=account_ref(ACCOUNT), digest='a' * 64,
                    now=NOW.isoformat(), chat=conversation_ref(ACCOUNT, LONG), second_chat='c1:' + 'b' * 64,
                    participant='p1:' + 'c' * 64, identity='sha256:' + 'd' * 64,
                    configuration=artifact.projection.pipeline_config_digest, graph=artifact.projection.graph_digest)
                inserted = set()
                for statement in script.split(';'):
                    if statement.strip().startswith('INSERT INTO '):
                        table = statement.split()[2]
                        if table in tables:
                            db.execute(statement, parameters)
                            inserted.add(table)
                assert inserted == tables
                if 'conversation_graph_units' in tables:
                    assert db.execute('SELECT checksum_version FROM conversation_graph_units WHERE creator_account_id=?',
                                      (parameters['account'],)).fetchone()[0] == 1

        old = RetentionBoundSQLiteAnalyticsProjectionStore(fixture.stores.database, clock=lambda: NOW,
            activation=store.activation, canonical_identity_reader=fixture.source.read_identity,
            crash_hook=seed_optional_references, reconcile=False)
        try:
            artifact = AnalyticsPipeline(fixture.source, clock=lambda: NOW).project_account(ACCOUNT).artifact
            from tests.continuous_analytics_fixture import OwnedGraphProjector
            writer = AnalyticsPipeline(fixture.source, projections=old, graph_projector=OwnedGraphProjector(),
                                       clock=lambda: NOW)
            assert writer.project_account(ACCOUNT).artifact == artifact
            with old.database.read() as db:
                selected = _discarded_built_in_generations(db)
                assert selected == {db.execute('SELECT generation_id FROM projection_generations WHERE creator_account_id=?',
                                               (account_ref(OTHER),)).fetchone()[0]}
            backup = tmp_path / 'mixed.backup'
            manifest = backup_projections_database(old.database, backup)
            assert verify_backup(backup, expected_store='projections') == manifest
            canonical_backup = tmp_path / 'canonical.backup'
            backup_canonical_database(store.activation.database, canonical_backup)
        finally:
            old.close()

        def assert_migrated(db):
            assert db.execute('PRAGMA user_version').fetchone()[0] == 53
            assert [row[0] for row in db.execute('SELECT creator_account_id FROM projection_generations')] == [account_ref(ACCOUNT)]
            assert db.execute('SELECT count(*) FROM graph_owned_nodes').fetchone()[0] == len(artifact.nodes)
            assert db.execute('SELECT count(*) FROM graph_owned_edges').fetchone()[0] == len(artifact.edges)
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'

        updated = ProjectionsDatabase(fixture.stores.database.path)
        with updated.read() as db:
            assert_migrated(db)
        reopened = RetentionBoundSQLiteAnalyticsProjectionStore(updated, clock=lambda: NOW,
            activation=store.activation, canonical_identity_reader=fixture.source.read_identity)
        try:
            assert reopened.get_artifact(ACCOUNT) == artifact
        finally:
            reopened.close()

        standalone = tmp_path / 'standalone' / 'analytics.sqlite3'
        assert restore_backup(backup, standalone, expected_store='projections') == manifest
        paired = tmp_path / 'paired' / 'analytics.sqlite3'
        _, restored = restore_backup_pair_with_deletion_barriers(
            canonical_backup, paired.with_name('canonical.sqlite3'), projections_backup=backup,
            projections_destination=paired, now=NOW,
        )
        assert restored == manifest
        for path in (standalone, paired):
            database = _destination_database('projections', path)
            db = database.open_detached(path, read_only=True)
            try:
                assert_migrated(db)
                from app.analytics.sqlite_projection_store import recompute_generation

                generation = db.execute('SELECT generation_id FROM projection_generations').fetchone()[0]
                values = recompute_generation(db, generation, materialize_graph=True)
                assert values['projection'] == artifact.projection
                assert tuple(values['nodes']) == tuple(sorted(artifact.nodes, key=lambda node: node.node_id))
                assert tuple(values['edges']) == tuple(sorted(artifact.edges, key=lambda edge: edge.edge_id))
            finally:
                db.close()


def test_sqlite_rebuild_job_selects_analysis(small_legacy):
    import time_machine
    from app.analytics.pipeline import rebuild_projection

    small_legacy.stores.projections.close()
    pipeline = builtin_pipeline(small_legacy)
    try:
        pipeline.ensure_projection_storage()
        store = pipeline.projections._store
        with time_machine.travel(NOW, tick=False):
            assert rebuild_projection(small_legacy.source, ACCOUNT, projections=store) == small_legacy.artifacts[ACCOUNT]
        with store.database.read() as db:
            assert db.execute("SELECT graph_layout FROM projection_generations WHERE status='active'").fetchone()[0] == "analysis"
    finally:
        pipeline.close_projection_storage()


@pytest.mark.asyncio
async def test_scheduler_upgrades_layout_with_saved_state(pre_2b_legacy, monkeypatch):
    from app.analytics.scheduling import InProcessProjectionScheduler
    from app.persistence.factory import create_canonical_repositories
    from app.services import insights_service as insights

    old = pre_2b_legacy.stores.projections
    partition = account_ref(ACCOUNT)
    tables = ("nlp_accounts", "nlp_sources", "nlp_jobs", "nlp_report_sources",
              "nlp_report_findings", "nlp_subjects", "nlp_erasure_state", "analytics_capacity")
    canonical = create_canonical_repositories("sqlite", canonical_path=pre_2b_legacy.directory / "canonical.sqlite3")
    with canonical.database.transaction() as db:
        db.execute("INSERT INTO findings_selections(installation_id,creator_account_id,selection_version,state,"
                   "profile_sha256,recovery_intent,selection_binding) VALUES('fixture',?,2,'selected',?,"
                   "'fixture-recovery',?)", (ACCOUNT, 'a' * 64, b'fixture-binding'))
        choice = tuple(db.execute("SELECT * FROM findings_selections").fetchone())
    with old.database.transaction() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 41
        db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode,queue_epoch,scan_epoch) "
                   "VALUES(?,'{}',1,'paused',4,3)", (partition,))
        db.execute("INSERT INTO nlp_report_sources VALUES(?, 'message', 'chat', 'source', 'version', 'speaker', ?, "
                   "'record','complete',0,'result','digest',?,'inbound','conversation',1,'complete',1,NULL,NULL)",
                   (partition, NOW.timestamp(), NOW.timestamp() + 86400))
        subject = db.execute("INSERT INTO nlp_subjects(account_ref,key) VALUES(?,'fixture')", (partition,)).lastrowid
        db.execute("INSERT INTO nlp_report_findings SELECT account_ref,message_id,0,1,'concept.fixture',"
                   "'concept_mentions','fixture',NULL,?,sent_at,speaker_ref,participant FROM nlp_report_sources",
                   (subject,))
        db.execute("INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,conversation_id,"
                   "message_id,lane) VALUES(?,'source','version','speaker','conversation','message','live')", (partition,))
        db.execute("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,state,lane) "
                   "VALUES(?,'source','version',1,0,'pending','live')", (partition,))
        db.execute("INSERT INTO nlp_erasure_state(account_ref,target_revision,account_wide,phase) VALUES(?,1,0,'complete')",
                   (partition,))
        removed = {"nlp_sources": {"read_metadata"}, "nlp_jobs": {"record_digest"}}
        expected = {
            name: [{key: row[key] for key in row.keys() if key not in removed.get(name, ())}
                   for row in db.execute(f"SELECT * FROM {name} ORDER BY 1")]
            for name in tables
        }
        # Rows from before the first verified sweep have no counted progress.
        expected["nlp_accounts"][0].update(progress_epoch=0, progress_total=0, progress_assessed=0,
                                           progress_partial=0, progress_unreadable=0, progress_unknown=0)
        expected["nlp_sources"][0]["progress_epoch"] = None
        predecessor = db.execute("SELECT generation_id FROM projection_generations WHERE status='active'").fetchone()[0]
    async def responses(pipeline, scheduler):
        runtime = SimpleNamespace(source=pre_2b_legacy.source, pipeline=pipeline, scheduler=scheduler)
        monkeypatch.setattr(insights, 'analytics_runtime', lambda source=None: runtime)
        return ((await insights.get_full_snapshot(ACCOUNT)).model_dump(mode="json"),
                records(await insights.fetch_conversations_for_account(ACCOUNT)))

    baseline = InProcessProjectionScheduler(pre_2b_legacy.pipeline)
    try:
        previous_answers = await responses(pre_2b_legacy.pipeline, baseline)
    finally:
        assert await baseline.close(timeout=15)
    old.close()
    pipeline = builtin_pipeline(pre_2b_legacy)
    scheduler = InProcessProjectionScheduler(pipeline)
    try:
        pipeline.ensure_projection_storage()
        store = pipeline.projections._store
        assert store.get(ACCOUNT) is None
        with store.database.read() as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
            assert not RETIRED_GRAPH_OBJECTS & {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
        await scheduler.start(recover=True)
        await scheduler.wait(ACCOUNT)
        assert store.get_artifact(ACCOUNT) == pre_2b_legacy.artifacts[ACCOUNT]
        assert await responses(pipeline, scheduler) == previous_answers
        with store.database.read() as db:
            assert db.execute("SELECT graph_layout FROM projection_generations WHERE status='active'").fetchone()[0] == "analysis"
            assert not db.execute("SELECT 1 FROM projection_generations WHERE generation_id=?", (predecessor,)).fetchone()
            for name in tables:
                assert [dict(row) for row in db.execute(f"SELECT * FROM {name} ORDER BY 1")] == expected[name]
            store.database.verify_capacity_in(db)
        backup = pre_2b_legacy.directory / "mixed-layout.backup"
        manifest = backup_projections_database(store.database, backup)
        assert verify_backup(backup, expected_store="projections") == manifest
        with canonical.database.read() as db:
            assert tuple(db.execute("SELECT * FROM findings_selections").fetchone()) == choice
    finally:
        assert await scheduler.close(timeout=15)


def test_retirement_drops_segments_without_per_row_cleanup(pre_2b_legacy):
    from app.analytics.database import ProjectionsDatabase

    stores = pre_2b_legacy.stores
    with stores.database.transaction() as db:
        assert db.execute("SELECT 1 FROM generation_graph_segments LIMIT 1").fetchone()
        db.execute("""CREATE TRIGGER reject_segment_row_cleanup BEFORE DELETE ON graph_segments
            BEGIN SELECT RAISE(ABORT,'legacy_graph_row_cleanup'); END""")
    stores.projections.close()

    upgraded = ProjectionsDatabase(stores.database.path)
    with upgraded.read() as db:
        assert not db.execute("SELECT 1 FROM projection_generations").fetchone()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("layout", ("analysis", "owned"))
def test_upgrade_preserves_owned_and_rebuilds_unordered_analysis(tmp_path, pre_retirement_catalog, layout):
    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         migrations_dir=pre_retirement_catalog(42),
                                         layout=layout) as fixture:
        with fixture.stores.database.read() as db:
            generation = active(db, ACCOUNT)["generation_id"]
        fixture.stores.projections.close()
        pipeline = builtin_pipeline(fixture)
        try:
            pipeline.ensure_projection_storage()
            store = pipeline.projections._store
            if layout == "analysis":
                assert store.get_artifact(ACCOUNT) is None
                pipeline.project_account(ACCOUNT)
            assert store.get_artifact(ACCOUNT) == fixture.artifacts[ACCOUNT]
            with store.database.read() as db:
                assert (active(db, ACCOUNT)["generation_id"] == generation) == (layout == "owned")
                assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='generation_graph_segments'").fetchone()
        finally:
            pipeline.close_projection_storage()


@pytest.mark.parametrize("version", (42, 43, 44))
def test_prior_backup_checks_surviving_analysis_facts(tmp_path, pre_retirement_catalog, version):
    from app.persistence.backup import SQLiteBackupError, _verify_database

    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         migrations_dir=pre_retirement_catalog(version),
                                         layout="analysis") as fixture:
        backup = tmp_path / "prior-analysis.backup"
        manifest = backup_projections_database(fixture.stores.database, backup)
        assert manifest.schema_version == version
        assert verify_backup(backup, expected_store="projections") == manifest
        with temporary_changes(fixture) as db:
            generation = active(db, ACCOUNT)["generation_id"]
            block = db.execute("SELECT block_id FROM generation_analysis_blocks WHERE generation_id=?", (generation,)).fetchone()[0]
            db.execute("DROP TRIGGER analysis_messages_immutable")
            db.execute("UPDATE analysis_messages SET sentiment_confidence=? WHERE block_id=? AND slot=0",
                       (pack(">d", 0.123456789), block))
            with pytest.raises(SQLiteBackupError, match="backup projection rows do not match digests"):
                _verify_database(db, "projections")


@pytest.mark.asyncio
async def test_interrupted_layout_rebuild_resumes(pre_2b_legacy):
    from app.analytics.scheduling import InProcessProjectionScheduler

    pre_2b_legacy.stores.projections.close()
    interrupted = builtin_pipeline(pre_2b_legacy)
    try:
        interrupted.ensure_projection_storage()
        candidate = interrupted.build_candidate(ACCOUNT)
        assert candidate.staged_generation_id is not None
        assert interrupted.projections.get(ACCOUNT) is None
    finally:
        interrupted.close_projection_storage()
    pipeline = builtin_pipeline(pre_2b_legacy)
    scheduler = InProcessProjectionScheduler(pipeline)
    try:
        await scheduler.start(recover=True)
        await scheduler.wait(ACCOUNT)
        rebuilt = pipeline.projections.get_artifact(ACCOUNT)
        expected = pre_2b_legacy.artifacts[ACCOUNT]
        assert rebuilt.projection.graph_digest == expected.projection.graph_digest
        assert rebuilt.projection.message_enrichments == expected.projection.message_enrichments
    finally:
        assert await scheduler.close(timeout=15)


@pytest.mark.asyncio
async def test_retirement_does_not_require_a_source_for_every_account(pre_2b_legacy, monkeypatch):
    from app.analytics.scheduling import InProcessProjectionScheduler

    pre_2b_legacy.stores.projections.close()
    monkeypatch.setattr(pre_2b_legacy.source, "account_revisions", lambda: [])
    monkeypatch.setattr(pre_2b_legacy.source, "account_exists", lambda account: False)
    pipeline = builtin_pipeline(pre_2b_legacy)
    scheduler = InProcessProjectionScheduler(pipeline)
    try:
        await scheduler.start(recover=True)
        assert pipeline.projections.get(ACCOUNT) is None
        store = pipeline.projections._store
        with store.database.read() as db:
            store.database.verify_capacity_in(db)
            assert db.execute("PRAGMA user_version").fetchone()[0] == 53
    finally:
        assert await scheduler.close(timeout=15)


@pytest.mark.asyncio
async def test_retirement_rebuild_excludes_erased_source(pre_2b_legacy):
    from app.analytics.scheduling import InProcessProjectionScheduler
    from app.persistence.retention import CreatorVaultRetention

    expected = {item.message_ref for item in pre_2b_legacy.artifacts[ACCOUNT].projection.message_enrichments}
    key = next(key for key, _, _ in pre_2b_legacy.rows[ACCOUNT][LONG][1]
               if message_ref(ACCOUNT, LONG, key) in expected)
    erased = message_ref(ACCOUNT, LONG, key)
    canonical = pre_2b_legacy.source.history.database
    CreatorVaultRetention(canonical, clock=lambda: NOW).delete_message(ACCOUNT, key)
    pre_2b_legacy.stores.projections.close()
    pipeline = builtin_pipeline(pre_2b_legacy)
    scheduler = InProcessProjectionScheduler(pipeline)
    try:
        await scheduler.start(recover=True)
        await scheduler.wait(ACCOUNT)
        projection = pipeline.projections.get(ACCOUNT)
        assert {item.message_ref for item in projection.message_enrichments} == expected - {erased}
        with canonical.read() as db:
            assert db.execute("SELECT 1 FROM deletion_barriers WHERE creator_account_id=? AND scope_key=?",
                              (ACCOUNT, key)).fetchone()
    finally:
        assert await scheduler.close(timeout=15)


def test_store_bytes_per_message(tmp_path, monkeypatch):
    from app.analytics import graph_analysis_facts, graph_analysis_verification

    def refuse(*args, **kwargs):
        pytest.fail("analysis layout constructed a legacy graph record")

    expand = graph_analysis_facts.expanded_message

    def route_only(*args, **kwargs):
        assert kwargs.get('routes_only'), 'the fact writer constructed full graph records for lookup routes'
        return expand(*args, **kwargs)

    monkeypatch.setattr(graph_analysis_facts, 'expanded_message', route_only)
    monkeypatch.setattr(graph_analysis_verification, 'expanded_message', expand)
    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         project=False) as fixture:
        fixture.stores.projections.close()
        pipeline = builtin_pipeline(fixture)
        pipeline.ensure_projection_storage()
        fresh = pipeline.projections._store

        candidate = pipeline._build
        from app.analytics import graph_constructors

        def without_models(*args, **kwargs):
            with monkeypatch.context() as gate:
                gate.setattr(graph_constructors, "GraphNode", refuse)
                gate.setattr(graph_constructors, "GraphEdge", refuse)
                return candidate(*args, **kwargs)

        monkeypatch.setattr(pipeline, "_build", without_models)
        try:
            pipeline.project_account(ACCOUNT)
            with fresh.database.read() as db:
                catalog = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
                assert not RETIRED_GRAPH_OBJECTS & catalog
                for side in ("source", "target"):
                    assert f"graph_edge_content_by_{side}" not in catalog
                assert db.execute("SELECT count(*) FROM analysis_messages").fetchone()[0] > 0
                assert db.execute("SELECT count(*) FROM graph_owned_nodes").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM graph_owned_edges").fetchone()[0] == 0
        finally:
            pipeline.close_projection_storage()


def test_pricing_uses_selected_existence_queries(persisted, expected, monkeypatch):
    from app.analytics.graph_analysis_reader import AnalysisGraphRecords

    def refuse(*args, **kwargs):
        pytest.fail("pricing expanded graph records")

    monkeypatch.setattr(AnalysisGraphRecords, "read_prefix", refuse)
    assert pricing_signature(persisted) == expected["pricing"]


def test_startup_full_checks_present(small_legacy, monkeypatch):
    from app.persistence.database import _TrackedConnection

    small_legacy.stores.projections.close()
    observed = []
    execute = _TrackedConnection.execute

    def trace(connection, sql, *args, **kwargs):
        if connection._tracked_path == small_legacy.directory / "analytics.sqlite3":
            if sql in ("PRAGMA integrity_check", "PRAGMA foreign_key_check"):
                observed.append(sql)
        return execute(connection, sql, *args, **kwargs)

    monkeypatch.setattr(_TrackedConnection, "execute", trace)
    pipeline = builtin_pipeline(small_legacy)
    try:
        pipeline.ensure_projection_storage()
        assert observed == ["PRAGMA integrity_check", "PRAGMA foreign_key_check"]
    finally:
        pipeline.close_projection_storage()


def test_startup_work_tracks_small_store(tmp_path, monkeypatch):
    from app.analytics import sqlite_projection_store as storage

    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         project=False) as fixture:
        fixture.stores.projections.close()
        pipeline = builtin_pipeline(fixture)
        pipeline.ensure_projection_storage()
        pipeline.project_account(ACCOUNT)
        pipeline.close_projection_storage()

        def refuse(*args, **kwargs):
            pytest.fail("analysis startup entered legacy graph validation")

        monkeypatch.setattr(storage, "_validate_generation_links", refuse)
        pipeline = builtin_pipeline(fixture)
        try:
            pipeline.ensure_projection_storage()
            assert pipeline.prepare_questions(ACCOUNT, 1)
        finally:
            pipeline.close_projection_storage()


@pytest.mark.parametrize("layout", ("owned", "analysis"))
@pytest.mark.asyncio
async def test_startup_recomputes_once(tmp_path, monkeypatch, layout):
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.factory import create_analytics_stores
    from app.analytics.scheduling import InProcessProjectionScheduler
    from app.services import insights_service as insights

    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         layout=layout) as fixture:
        fixture.stores.projections.close()
        calls = []
        recompute = storage.recompute_generation

        def observed(*args, **kwargs):
            calls.append(args[1])
            return recompute(*args, **kwargs)

        monkeypatch.setattr(storage, "recompute_generation", observed)
        stores = create_analytics_stores("sqlite", projections_path=tmp_path / "analytics.sqlite3",
            activation=fixture.stores.projections.activation, canonical_identity_reader=fixture.source.read_identity,
            retention_clock=lambda: NOW)
        fixture.pipeline.projections = stores.projections
        fixture.pipeline.graph = stores.graph
        scheduler = InProcessProjectionScheduler(fixture.pipeline)
        try:
            monkeypatch.setattr(insights, 'analytics_runtime', lambda source=None: SimpleNamespace(
                source=fixture.source, pipeline=fixture.pipeline, scheduler=scheduler))
            data = await insights.get_full_snapshot(ACCOUNT)
            assert data is not None
            assert fixture.pipeline.prepare_questions(ACCOUNT, fixture.artifacts[ACCOUNT].projection.source_revision)
            assert stores.projections.get(ACCOUNT) == fixture.artifacts[ACCOUNT].projection
            assert len(calls) == 1
        finally:
            assert await scheduler.close(timeout=15)


@pytest.mark.parametrize("failure", ("payload_budget", "bookkeeping"))
def test_checked_startup_keeps_original_store(small_owned, monkeypatch, failure):
    from app.analytics import sqlite_projection_store as storage

    small_owned.stores.projections.close()
    if failure == "payload_budget":
        monkeypatch.setattr(storage.SQLiteAnalyticsProjectionStore, "_STARTUP_PROJECTION_BYTES", 1)
    else:
        def fail(*args, **kwargs):
            raise RuntimeError("fixture_startup_bookkeeping_failure")
        monkeypatch.setattr(storage.SQLiteAnalyticsProjectionStore, "_retain_startup_verification", fail)
    path = small_owned.directory / "analytics.sqlite3"
    original = path.stat()
    pipeline = builtin_pipeline(small_owned)
    try:
        pipeline.ensure_projection_storage()
        assert path.stat().st_ino == original.st_ino
        if failure == "payload_budget":
            assert account_ref(ACCOUNT) in pipeline.projections._store._startup_projections
        assert pipeline.projections.get(ACCOUNT) == small_owned.artifacts[ACCOUNT].projection
        if failure == "payload_budget":
            assert not pipeline.projections._store._startup_payloads
        assert not list(path.parent.glob("*.quarantine*"))
    finally:
        pipeline.close_projection_storage()


def test_analysis_migration_failure_keeps_original_store(pre_2b_legacy, monkeypatch):
    from dataclasses import replace

    from app.analytics import database
    from app.analytics.resilient_projection_store import ProjectionStorageUnavailable

    pre_2b_legacy.stores.projections.close()
    apply = database.MigrationRunner._apply
    path = pre_2b_legacy.directory / "analytics.sqlite3"
    original = path.stat()
    interrupted = []

    def fail(runner, connection, migration):
        if migration.name == "retire_built_in_graph":
            interrupted.append(migration.version)
            migration = replace(migration, sql=migration.sql + "\nSELECT fixture_interrupted_migration();")
        return apply(connection, migration)

    pipeline = builtin_pipeline(pre_2b_legacy)
    try:
        with monkeypatch.context() as fault:
            fault.setattr(database.MigrationRunner, "_apply", fail)
            with pytest.raises(ProjectionStorageUnavailable):
                pipeline.ensure_projection_storage()
        assert path.stat().st_ino == original.st_ino
        assert not list(path.parent.glob("*.quarantine*"))
        assert interrupted == [43]
        with pre_2b_legacy.stores.database.read() as db:
            assert db.execute("SELECT graph_layout FROM projection_generations WHERE status='active'").fetchone()[0] == "graph"
            assert db.execute("SELECT 1 FROM generation_graph_segments LIMIT 1").fetchone()
        pipeline.ensure_projection_storage()
        assert path.stat().st_ino == original.st_ino
        assert pipeline.projections.get_artifact(ACCOUNT) is None
        with pipeline.projections._store.database.read() as db:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='generation_graph_segments'").fetchone()
    finally:
        pipeline.close_projection_storage()


@pytest.mark.parametrize("layout", ("owned", "analysis"))
@pytest.mark.parametrize("consumer", ("summary", "questions"))
@pytest.mark.parametrize("retained", (True, False))
def test_startup_fallback_confirms_live_publication(tmp_path, monkeypatch, layout, consumer, retained):
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.factory import create_analytics_stores

    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:4])}},
                                         layout=layout) as fixture:
        fixture.stores.projections.close()
        if not retained:
            monkeypatch.setattr(storage.SQLiteAnalyticsProjectionStore, "_retain_startup_verification",
                                lambda *args, **kwargs: None)
        store = create_analytics_stores("sqlite", projections_path=tmp_path / "analytics.sqlite3",
            activation=fixture.stores.projections.activation, canonical_identity_reader=fixture.source.read_identity,
            retention_clock=lambda: NOW).projections
        try:
            with store.database.transaction() as db:
                db.execute("UPDATE generation_content_epoch SET value=value+1")
            original = storage.recompute_generation

            def revoke(*args, **kwargs):
                result = original(*args, **kwargs)
                monkeypatch.setattr(store.activation, "get", lambda generation_id: None)
                return result

            monkeypatch.setattr(storage, "recompute_generation", revoke)
            if consumer == "summary":
                assert store.get(ACCOUNT) is None
            else:
                projection = fixture.artifacts[ACCOUNT].projection
                assert not store.projection_currentness(ACCOUNT, fixture.source.read_identity(ACCOUNT),
                    projection.pipeline_revision, projection.pipeline_config_digest, lambda: NOW)
        finally:
            store.close()


def test_new_analysis_question_preparation_verifies_once(tmp_path, monkeypatch):
    from app.analytics import sqlite_projection_store as storage

    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:4])}},
                                         layout="analysis") as fixture:
        store = fixture.stores.projections
        assert not store._startup_projections
        original = storage.recompute_generation
        calls = []

        def observe(connection, generation, **kwargs):
            calls.append(generation)
            return original(connection, generation, **kwargs)

        monkeypatch.setattr(storage, "recompute_generation", observe)
        assert fixture.pipeline.prepare_questions(ACCOUNT, fixture.artifacts[ACCOUNT].projection.source_revision)
        assert len(calls) == 1


@pytest.mark.parametrize("layout", ("owned", "analysis"))
@pytest.mark.parametrize("budget", ("oversize", "eviction"))
def test_startup_shares_verified_results_beyond_retention_budget(tmp_path, monkeypatch, layout, budget):
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.factory import create_analytics_stores

    fixture_rows = source_rows()
    rows = {account: {chat: (participant, messages[:4])
                      for chat, (participant, messages) in list(chats.items())[:1]}
            for account, chats in fixture_rows.items()}
    with contextmanager(build_reference)(tmp_path, rows=rows, layout=layout) as fixture:
        from app.analytics.projection_encoding import projection_document

        limit = (1 if budget == "oversize" else
                 max(len(projection_document(item.projection).encode("utf-8")) for item in fixture.artifacts.values()))
        monkeypatch.setattr(storage.SQLiteAnalyticsProjectionStore, "_STARTUP_PROJECTION_BYTES", limit)
        fixture.stores.projections.close()
        calls = Counter()
        original = storage.recompute_generation

        def count(connection, generation, **kwargs):
            calls[generation] += 1
            return original(connection, generation, **kwargs)

        monkeypatch.setattr(storage, "recompute_generation", count)
        store = create_analytics_stores("sqlite", projections_path=tmp_path / "analytics.sqlite3",
            activation=fixture.stores.projections.activation, canonical_identity_reader=fixture.source.read_identity,
            retention_clock=lambda: NOW).projections
        try:
            fixture.pipeline.projections = store
            for account, artifact in fixture.artifacts.items():
                projection = artifact.projection
                assert fixture.pipeline.prepare_questions(account, projection.source_revision)
                assert store.get(account) == store.get(account) == projection
            assert store.get(next(iter(rows))) == next(iter(fixture.artifacts.values())).projection
            assert len(store._startup_payloads) < len(rows)
            assert store._startup_payload_bytes <= limit
            assert len(calls) == len(rows)
            assert set(calls.values()) == {1}
        finally:
            store.close()


@pytest.fixture(params=("owned", "analysis"))
def startup_layout_fixture(tmp_path, request, analytics_schema):
    for path in analytics_schema:
        copyfile(path, tmp_path / path.name)
    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:4])}},
                                         layout=request.param) as fixture:
        yield fixture


@pytest.mark.parametrize("consumer", ("summary", "questions"))
@pytest.mark.parametrize("fault", ("store", "generation", "epoch", "witness", "identity", "retention"))
def test_startup_mismatch_recomputes(startup_layout_fixture, monkeypatch, fault, consumer):
    from dataclasses import replace
    from datetime import timedelta
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.factory import create_analytics_stores

    fixture = startup_layout_fixture
    fixture.stores.projections.close()
    store = create_analytics_stores("sqlite", projections_path=fixture.directory / "analytics.sqlite3",
        activation=fixture.stores.projections.activation, canonical_identity_reader=fixture.source.read_identity,
        retention_clock=lambda: NOW).projections
    try:
        key = account_ref(ACCOUNT)
        candidate, first = store._startup_projections[key]
        projection = fixture.artifacts[ACCOUNT].projection
        identity = fixture.source.read_identity(ACCOUNT)
        clock = lambda: NOW
        if fault == "store":
            candidate = replace(candidate, database_identity=(-1, -1))
        elif fault == "generation":
            candidate = replace(candidate, row=tuple(sorted({**dict(candidate.row), "generation_id": "previous"}.items())))
        elif fault == "epoch":
            with store.database.transaction() as db:
                db.execute("UPDATE generation_content_epoch SET value=value+1")
        elif fault == "witness":
            get = store.activation.get
            monkeypatch.setattr(store.activation, "get", lambda key: replace(get(key), completed_at=NOW))
        elif fault == "identity":
            identity = replace(identity, content_digest="sha256:" + "0" * 64)
        elif fault == "retention":
            clock = lambda: NOW + timedelta(days=91)
            monkeypatch.setattr(store, "_retention_clock", clock)
            monkeypatch.setattr(store, "_expire_active_generation", lambda *args: None)
        store._startup_projections[key] = (candidate, first)

        calls = []
        recompute = storage.recompute_generation

        def observed(*args, **kwargs):
            calls.append(args[1])
            return recompute(*args, **kwargs)

        monkeypatch.setattr(storage, "recompute_generation", observed)
        if consumer == "summary":
            ready = store.get(ACCOUNT, canonical_identity=identity) == projection
        else:
            ready = store.projection_currentness(ACCOUNT, identity, projection.pipeline_revision,
                                                projection.pipeline_config_digest, clock)
        assert ready is (fault not in {"identity", "retention"})
        if consumer == 'summary' and fault in {'identity', 'retention'}:
            assert calls == []
        else:
            assert calls == [candidate.receipt.generation_id]
    finally:
        store.close()


@contextmanager
def temporary_changes(fixture, *, foreign_keys=True):
    with fixture.stores.database.read() as db:
        db.execute(f"PRAGMA foreign_keys={int(foreign_keys)}")
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        finally:
            db.rollback()


def active(db, account):
    return db.execute(
        "SELECT * FROM projection_generations WHERE creator_account_id=? AND status='active'",
        (account_ref(account),),
    ).fetchone()


def building_copy(db, source):
    generation = str(uuid4())
    values = dict(source)
    values.update(generation_id=generation, status="building", analysis_selection_digest=None)
    marks = ",".join("?" for _ in values)
    db.execute(f"INSERT INTO projection_generations({','.join(values)}) VALUES ({marks})", tuple(values.values()))
    return generation


def selection(db, generation):
    return db.execute("SELECT * FROM selected_analysis_messages WHERE generation_id=?",
                      (generation,)).fetchone()


def copy_selection(db, row, generation):
    db.execute("""INSERT INTO analysis_publications(generation_id,creator_account_id,basis,retention_cutoff)
        SELECT ?,creator_account_id,seq,retention_cutoff FROM analysis_publications WHERE generation_id=?""",
        (generation, row["generation_id"]))


def recompute(db, generation):
    from app.analytics.sqlite_projection_store import recompute_generation

    return recompute_generation(db, generation, materialize_projection=False)


def test_exact_generation_membership(persisted):
    from app.analytics.graph_analysis_reader import AnalysisGraphRecords

    with temporary_changes(persisted) as db:
        owner = active(db, ACCOUNT)
        generation, partition = owner["generation_id"], owner["creator_account_id"]
        row = selection(db, generation)
        candidate = building_copy(db, owner)
        copy_selection(db, row, candidate)
        old_ref = row["message_ref"]
        identity = stable_node_id(partition, GraphNodeKind.MESSAGE, "m1:" + old_ref.hex())
        reader = AnalysisGraphRecords(db, generation, partition, None)
        assert reader._find_node(identity)[0] is not None
        db.execute("DROP TRIGGER analysis_messages_delete_guard")
        db.execute("DELETE FROM analysis_messages WHERE row_id=?", (row["row_id"],))
        assert reader._find_node(identity) == (None, None)


@pytest.mark.parametrize("algorithm", ("degree", "betweenness", "connected_components", "louvain"))
def test_cached_algorithms_refuse_removed_selection(persisted, algorithm):
    graph = persisted.stores.graph
    partition = account_ref(ACCOUNT)
    if algorithm in {"degree", "betweenness"}:
        run = graph.compute_centrality
    else:
        run = graph.detect_communities
    args = dict(algorithm=algorithm, bounds=_centrality_bounds(partition), seed=817)
    warm = run(partition, **args)
    seed_legacy_metric(graph.database, partition, warm)
    with graph.database.shared_reads(), temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        row = selection(db, generation)
        candidate = building_copy(db, active(db, ACCOUNT))
        copy_selection(db, row, candidate)
        assert db.execute("SELECT 1 FROM graph_algorithm_metrics WHERE generation_id=? AND algorithm=? "
                          "AND parameter_hash=?", (generation, algorithm, warm.parameter_hash)).fetchone()
        db.execute("DROP TRIGGER analysis_messages_delete_guard")
        db.execute("DELETE FROM analysis_messages WHERE row_id=?", (row["row_id"],))
        with pytest.raises(GraphReferentialIntegrityError, match="analysis_selection_digest_invalid"):
            run(partition, **args)
    assert run(partition, **args) == warm


def _centrality_bounds(partition):
    return GraphAlgorithmBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=2, max_nodes=2000, max_edges=5000, wall_clock_ms=30000)


def test_account_scoped_analysis_selection(persisted):
    with temporary_changes(persisted, foreign_keys=False) as db:
        owner = active(db, ACCOUNT)
        with pytest.raises(sqlite3.IntegrityError, match="analysis_insert_invalid"):
            db.execute("INSERT INTO analysis_publications(generation_id,creator_account_id,basis,retention_cutoff) VALUES (?,?,0,'')",
                       (building_copy(db, owner), account_ref(OTHER)))


def test_verifier_rejects_mismatched_account_with_matching_conversation(persisted):
    with temporary_changes(persisted, foreign_keys=False) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        db.execute("DROP TRIGGER analysis_messages_immutable")
        db.execute("UPDATE analysis_messages SET creator_account_id=? WHERE row_id=?",
                   (account_ref(OTHER), selection(db, generation)["row_id"]))
        with pytest.raises(ValueError, match="analysis_"):
            recompute(db, generation)


@pytest.fixture(scope="module", params=("foreign_publication", "account_only"))
def damaged_selection(tmp_path_factory, request):
    rows = source_rows()
    rows[OTHER][LONG][1].pop(0)
    reference = build_reference(tmp_path_factory.mktemp("analysis-damaged-selection"),
                                rows=rows, layout="analysis")
    try:
        fixture = next(reference)
        partition = account_ref(ACCOUNT)
        warm = fixture.stores.graph.compute_centrality(
            partition, algorithm="degree", bounds=_centrality_bounds(partition), seed=810,
        )
        seed_legacy_metric(fixture.stores.database, partition, warm)
        with fixture.stores.database.read() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            current = active(db, ACCOUNT)["generation_id"]
            db.execute("DROP TRIGGER analysis_publications_seal")
            if request.param == "account_only":
                db.execute("UPDATE analysis_publications SET creator_account_id=? WHERE generation_id=?",
                           (account_ref(OTHER), current))
                routed_node = stable_node_id(partition, GraphNodeKind.MESSAGE, message_ref(ACCOUNT, LONG, "m000"))
            else:
                foreign = active(db, OTHER)["generation_id"]
                db.execute("UPDATE analysis_publications SET generation_id=? WHERE generation_id=?", (str(uuid4()), current))
                db.execute("UPDATE analysis_publications SET generation_id=? WHERE generation_id=?", (current, foreign))
                routed_node = stable_node_id(account_ref(OTHER), GraphNodeKind.MESSAGE, message_ref(OTHER, LONG, "m001"))
            db.commit()
        yield fixture.stores.graph, routed_node
    finally:
        reference.close()


@pytest.mark.parametrize("operation", (
    "nodes", "get_node", "foreign_route", "neighborhood", "degree", "centrality", "cached_centrality", "communities",
))
def test_public_reader_rejects_foreign_publication(damaged_selection, operation):
    graph, routed_node = damaged_selection
    partition = account_ref(ACCOUNT)
    conversation = stable_node_id(partition, GraphNodeKind.CONVERSATION, conversation_ref(ACCOUNT, LONG))
    traversal = GraphTraversalBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=1, max_results=3, max_visited=12, wall_clock_ms=30000)
    algorithms = _centrality_bounds(partition)
    reads = {
        "nodes": lambda: graph.nodes(partition),
        "get_node": lambda: graph.get_node(partition, conversation),
        "foreign_route": lambda: graph.get_node(partition, routed_node),
        "neighborhood": lambda: graph.neighborhood(partition, conversation, bounds=traversal),
        "degree": lambda: graph.degree(partition, conversation, bounds=traversal),
        "centrality": lambda: graph.compute_centrality(partition, algorithm="degree", bounds=algorithms, seed=811),
        "cached_centrality": lambda: graph.compute_centrality(partition, algorithm="degree", bounds=algorithms, seed=810),
        "communities": lambda: graph.detect_communities(
            partition, algorithm="connected_components", bounds=algorithms, seed=812,
        ),
    }
    with pytest.raises(GraphReferentialIntegrityError, match="analysis_(publication|selection_digest)_invalid"):
        reads[operation]()


def test_lookup_collision_requires_full_identity(persisted, monkeypatch):
    from app.analytics import graph_analysis_reader as storage

    partition = account_ref(ACCOUNT)
    absent = stable_node_id(partition, GraphNodeKind.MESSAGE, message_ref(ACCOUNT, LONG, "missing"))
    with persisted.stores.database.read() as db:
        generation = active(db, ACCOUNT)["generation_id"]
        row = selection(db, generation)
        candidate = db.execute("SELECT prefix FROM analysis_lookup WHERE fact_id=? AND family=0 LIMIT 1",
                               (row["row_id"],)).fetchone()[0]
        actual_prefix = storage.prefix
        monkeypatch.setattr(storage, "prefix", lambda key: candidate if key == absent else actual_prefix(key))
        reader = storage.AnalysisGraphRecords(db, generation, partition, None)
        assert reader._find_node(absent) == (None, None)


def test_lookup_coverage_is_independently_verified(persisted):
    with temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        block = selection(db, generation)["row_id"]
        db.execute("DROP TRIGGER analysis_lookup_delete_guard")
        db.execute("DELETE FROM analysis_lookup WHERE fact_id=? AND family=0 AND selector=0", (block,))
        with pytest.raises(ValueError, match="analysis_lookup_coverage_invalid"):
            recompute(db, generation)


def test_verifier_rejects_route_omitted_at_write(tmp_path, monkeypatch):
    from app.analytics import graph_analysis_facts as facts, graph_analysis_verification as verification

    writer_routes = facts.lookup_entries
    omitted = []

    received = iter(range(1000))

    def omit_received_by(nodes, edges):
        for family, selector, prefix in writer_routes(nodes, edges):
            if family == facts.EDGE:
                edge = edges[selector]
                if edge.relation == GraphRelation.RECEIVED_BY and next(received) == 17:
                    omitted.append(True)
                    continue
            yield family, selector, prefix

    for module in (facts, verification):
        if getattr(module, "lookup_entries", None) is writer_routes:
            monkeypatch.setattr(module, "lookup_entries", omit_received_by)
    conversations = source_rows()[ACCOUNT]
    with pytest.raises(ValueError, match="analysis_lookup_coverage_invalid"):
        list(build_reference(tmp_path, rows={ACCOUNT: {LONG: conversations[LONG]}}, layout="analysis"))
    assert omitted == [True]


def test_header_prefix_reads_use_prefix_indexes(persisted, monkeypatch):
    from app.analytics.graph_analysis_reader import AnalysisGraphRecords

    original = AnalysisGraphRecords._checked_rows
    observed = {}

    def plan_records(reader, sql, parameters):
        for column in ("conversation_prefix", "participant_prefix"):
            if f"s.{column}=?" in sql:
                observed[column] = [row[3] for row in reader.db.execute("EXPLAIN QUERY PLAN " + sql, parameters)]
        yield from original(reader, sql, parameters)

    monkeypatch.setattr(AnalysisGraphRecords, "_checked_rows", plan_records)
    graph = persisted.stores.graph
    partition = account_ref(ACCOUNT)
    counterpart = next(node for node in persisted.artifacts[ACCOUNT].nodes if node.properties.get("role") == "counterpart")
    assert graph.get_node(partition, counterpart.node_id) == counterpart
    assert set(observed) == {"conversation_prefix", "participant_prefix"}
    for column, plan in observed.items():
        assert any(f"USING INDEX analysis_selection_by_{column}" in detail
                   and f"{column}=?" in detail for detail in plan), plan
        assert all(not detail.startswith(("SEARCH s USING PRIMARY KEY", "SCAN s")) for detail in plan), plan


def test_logical_endpoint_closure(persisted, monkeypatch):
    from app.analytics import graph_analysis_verification as verification

    expand = verification.expanded_message

    def missing_endpoint(*args):
        nodes, edges = expand(*args)
        return nodes, [edges[0].model_copy(update={"target_id": "g1:" + "f" * 64}), *edges[1:]]

    monkeypatch.setattr(verification, "expanded_message", missing_endpoint)
    with temporary_changes(persisted) as db, pytest.raises(
        GraphReferentialIntegrityError, match="analysis_graph_endpoint_absent",
    ):
        recompute(db, active(db, ACCOUNT)["generation_id"])


def test_cold_recompute_rejects_valid_shape_tamper(persisted):
    with temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        block = selection(db, generation)["row_id"]
        db.execute("DROP TRIGGER analysis_messages_immutable")
        db.execute("UPDATE analysis_messages SET sentiment_confidence=? WHERE row_id=?",
                   (pack(">d", 0.123456789), block))
        with pytest.raises(ValueError, match="analysis_summary_invalid"):
            recompute(db, generation)


def test_reconstructed_property_is_bound_to_graph_root(persisted, monkeypatch):
    from app.analytics import graph_analysis_verification as verification

    expand = verification.expanded_message

    def change_property(account, metrics, item, previous):
        nodes, edges = expand(account, metrics, item, previous)
        if item.position == 17:
            properties = nodes[0].properties
            nodes[0] = nodes[0].model_copy(update={
                "properties": properties | {"character_count": properties["character_count"] + 1},
            })
        return nodes, edges

    monkeypatch.setattr(verification, "expanded_message", change_property)
    with temporary_changes(persisted) as db, pytest.raises(ValueError, match="analysis_generation_digest_invalid"):
        recompute(db, active(db, ACCOUNT)["generation_id"])


@pytest.mark.parametrize("messages,bytes_limit,expected", ((2, 100, [2, 2, 1]), (10, 7, [1, 1, 1, 1, 1])))
def test_analysis_block_construction_stays_bounded(monkeypatch, messages, bytes_limit, expected):
    from tests import retired_graph_fixture as facts

    monkeypatch.setattr(facts, "BLOCK_MESSAGES", messages)
    monkeypatch.setattr(facts, "BLOCK_BYTES", bytes_limit)
    monkeypatch.setattr(facts, "encode_fact", lambda item, digest: (item, ()))
    monkeypatch.setattr(facts, "fact_payload", lambda row, mentions: row)
    conversation = SimpleNamespace(rows=[(b"0000", None)] * 5)
    assert [len(block) for block in facts._blocks(conversation, lambda: None)] == expected
    with pytest.raises(ValueError, match="analysis_message_exceeds_block_budget"):
        list(facts._blocks(SimpleNamespace(rows=[(b"0" * (bytes_limit + 1), None)]), lambda: None))


def test_analysis_candidate_hash_budget_preserves_digest(tmp_path, small_legacy, monkeypatch):
    from app.analytics import graph_analysis_facts as facts

    monkeypatch.setattr(facts, "ANALYSIS_HASH_RECORD_LIMIT", 12, raising=False)
    add = facts.GraphHashes._add_hash
    overflows = []

    def observe(graph, *args):
        try:
            return add(graph, *args)
        except facts.HashBudgetExceeded:
            overflows.append((graph.start, graph.stop))
            raise

    monkeypatch.setattr(facts.GraphHashes, "_add_hash", observe)
    from tests.continuous_analytics_fixture import match_fixture_token

    with contextmanager(build_reference)(tmp_path / "bounded", rows=small_legacy.rows,
                                         layout="analysis", project=False) as fixture:
        match_fixture_token(small_legacy.source, fixture.source, ACCOUNT)
        fixture.pipeline.project_account(ACCOUNT)
        assert fixture.stores.projections.get_artifact(ACCOUNT) == small_legacy.artifacts[ACCOUNT]
        assert overflows


def test_hash_budget_rechecks_ordered_buckets(persisted, monkeypatch):
    from app.analytics import graph_analysis_verification as verification

    original = verification._verify_content
    ranges = []

    def observe(db, generation, projection, graph, check, **kwargs):
        ranges.append((graph.start, graph.stop))
        return original(db, generation, projection, graph, check, **kwargs)

    monkeypatch.setattr(verification, "_MAX_HASH_RECORDS", 2048)
    monkeypatch.setattr(verification, "_verify_content", observe)
    with temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)
        assert recompute(db, generation["generation_id"])["graph_digest"] == generation["graph_digest"]
    assert ranges == [(0, 256), (0, 128), (128, 256)]


def test_analysis_proof_invalidated_by_write(persisted):
    staged = persisted.pipeline.build_candidate(ACCOUNT, force=True)
    generation = staged.staged_generation_id
    try:
        receipt = persisted.stores.projections._validation_receipts.entries[generation]
        first, second = ValidationReceipts(), ValidationReceipts()
        first.put(receipt)
        second.put(receipt)
        with temporary_changes(persisted) as db:
            row = db.execute("SELECT * FROM projection_generations WHERE generation_id=?", (generation,)).fetchone()
            assert first.take(db, row)
            assert receipt.stamp == content_stamp(db)
            building = building_copy(db, row)
            copy_selection(db, selection(db, generation), building)
            assert not second.take(db, row)
    finally:
        persisted.pipeline.discard_candidate(staged)


def test_algorithm_publication_fence(persisted, monkeypatch):
    from app.models.analytics import GraphAlgorithmBounds

    graph = persisted.stores.graph
    partition = account_ref(ACCOUNT)
    bounds = GraphAlgorithmBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=2, max_nodes=2000, max_edges=5000, wall_clock_ms=30000)
    warm = graph.compute_centrality(partition, algorithm="degree", bounds=bounds, seed=461)
    seed_legacy_metric(graph.database, partition, warm)
    staged = persisted.pipeline.build_candidate(ACCOUNT, force=True)
    lookup = graph._algorithm_cache

    def activate(*args, **kwargs):
        result = lookup(*args, **kwargs)
        assert result is not None
        assert persisted.pipeline.publish_candidate(staged).changed
        return result

    monkeypatch.setattr(graph, "_algorithm_cache", activate)
    with pytest.raises(GraphStoreError, match="graph_generation_changed"):
        graph.compute_centrality(partition, algorithm="degree", bounds=bounds, seed=461)


def test_shared_rows_survive_until_last_selection_is_retired(persisted):
    with temporary_changes(persisted) as db:
        owner = active(db, ACCOUNT)
        db.execute("DELETE FROM projection_generations WHERE status='retired' AND creator_account_id=?",
                   (owner["creator_account_id"],))
        row = selection(db, owner["generation_id"])
        fact = row["row_id"]
        second = building_copy(db, owner)
        copy_selection(db, row, second)
        with pytest.raises(sqlite3.IntegrityError, match="analysis_content_referenced"):
            db.execute("DELETE FROM analysis_messages WHERE row_id=?", (fact,))
        with pytest.raises(sqlite3.IntegrityError, match="analysis_insert_invalid"):
            db.execute("INSERT OR REPLACE INTO analysis_messages SELECT * FROM analysis_messages "
                       "WHERE row_id=?", (fact,))
        db.execute("UPDATE projection_generations SET status='retired' WHERE generation_id=?",
                   (owner["generation_id"],))
        db.execute("DELETE FROM projection_generations WHERE generation_id=?", (owner["generation_id"],))
        assert db.execute("SELECT 1 FROM selected_analysis_messages WHERE generation_id=? AND row_id=?",
                          (second, fact)).fetchone()
        db.execute("UPDATE projection_generations SET status='retired' WHERE generation_id=?", (second,))
        db.execute("DELETE FROM projection_generations WHERE generation_id=?", (second,))
        assert not db.execute("SELECT 1 FROM analysis_messages WHERE row_id=?", (fact,)).fetchone()
        for table in ("analysis_mentions", "analysis_lookup"):
            assert db.execute(f"SELECT 1 FROM {table} WHERE fact_id=?", (fact,)).fetchone() is None


def test_bounded_traversal_does_not_expand_unrelated_conversations(persisted, monkeypatch):
    from app.analytics.graph_analysis_reader import AnalysisGraphRecords
    from tests.test_graph_logical_records import FIRST, NOW, node_id
    from app.models.analytics import GraphTraversalBounds, GraphRelation

    expanded = AnalysisGraphRecords._expand
    seen = []

    def observe(reader, row, previous):
        seen.append(row["conversation_ref"])
        return expanded(reader, row, previous)

    monkeypatch.setattr(AnalysisGraphRecords, "_expand", observe)
    partition = account_ref(ACCOUNT)
    root = node_id(ACCOUNT, LONG, "m002")
    bounds = GraphTraversalBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=1, max_results=3, max_visited=12, max_queue=8,
        max_edges_examined=7, wall_clock_ms=30000)
    persisted.stores.graph.neighborhood(partition, root, bounds=bounds, relations={GraphRelation.PRECEDES})
    assert len(set(seen)) == 1 and len(seen) < 20


@pytest.mark.parametrize("version", [48, 49])
def test_populated_publication_survives_summary_split(tmp_path, pre_retirement_catalog, version):
    from app.services.insights_service import _analytics_update_from_projection

    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:96])}},
                                         migrations_dir=pre_retirement_catalog(version)) as fixture:
        with fixture.stores.database.read() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == version
            generation = active(db, ACCOUNT)["generation_id"]
            original = tuple(db.execute("SELECT * FROM analysis_publications WHERE generation_id=?",
                                        (generation,)).fetchone())
        fixture.stores.projections.close()
        pipeline = builtin_pipeline(fixture)
        try:
            pipeline.ensure_projection_storage()
            store = pipeline.projections._store
            assert store.get_artifact(ACCOUNT) == fixture.artifacts[ACCOUNT]
            with store.database.read() as db:
                assert db.execute("PRAGMA user_version").fetchone()[0] == 53
                assert active(db, ACCOUNT)["generation_id"] == generation
                assert tuple(db.execute("SELECT * FROM analysis_publications WHERE generation_id=?",
                                        (generation,)).fetchone()) == (
                    (*original, None, None) if version == 48 else original)
                sealed = db.execute("SELECT window_totals FROM analysis_publications WHERE generation_id=?",
                                    (generation,)).fetchone()[0]
                assert (sealed is None) == (version == 48)
            expected = fixture.artifacts[ACCOUNT].projection.creator_metrics.message_count
            assert expected > 0
            assert store.published_read(ACCOUNT, lambda p, totals: totals(p.window).count, summary=True) == expected
            # At 48 nothing is sealed, so the Summary reads every metric and walks the buckets.
            # The build at 49 seals the totals, so that Summary reads them instead.
            summary = store.published_read(ACCOUNT, lambda p, totals:
                _analytics_update_from_projection(p, None, None, totals), summary=True)
            assert summary == _analytics_update_from_projection(fixture.artifacts[ACCOUNT].projection, None, None)
        finally:
            pipeline.projections.close()


@pytest.fixture
def sealed_publications(tmp_path, pre_retirement_catalog, monkeypatch, request):
    import json
    from app.analytics import graph_analysis_verification, metrics, publication_results
    from app.models.analytics import AnalysisMode, CalibrationStatus

    original = publication_results._encode_totals
    build = metrics.build_conversation_metrics_from_bound_values

    def legacy(totals, metrics):
        return json.dumps(json.loads(original(totals, metrics))[:-1], sort_keys=True, separators=(",", ":"))

    def calibrated(*args, **kwargs):
        metric = build(*args, **kwargs)
        if metric.conversation_ref == conversation_ref(OTHER, "trail"):
            return metric
        provenance = metric.provenance.model_copy(update={
            "mode": AnalysisMode.MODEL, "calibration_status": CalibrationStatus.CALIBRATED,
        })
        return metric.model_copy(update={"provenance": provenance})

    for module in (metrics, graph_analysis_verification):
        monkeypatch.setattr(module, "build_conversation_metrics_from_bound_values", calibrated)
    chats = source_rows()[ACCOUNT]
    rows = {account: {key: chats[key] for key in ("market", "workshop", "trail")} for account in (ACCOUNT, OTHER)}
    monkeypatch.setattr(publication_results, "_encode_totals", legacy)
    version = getattr(request, "param", 51)
    with contextmanager(build_reference)(tmp_path, rows=rows, migrations_dir=pre_retirement_catalog(version)) as fixture:
        monkeypatch.setattr(publication_results, "_encode_totals", original)
        fixture.version = version
        with fixture.stores.database.read() as db:
            fixture.sealed = {account: _sealed_results(db, account) for account in rows}
            assert all(len(json.loads(raw)) == 9 for _, raw, _ in fixture.sealed.values())
        yield fixture


def _sealed_results(db, account):
    generation = active(db, account)["generation_id"]
    return (generation, *db.execute("SELECT window_totals,reply_index FROM analysis_publications "
                                    "WHERE generation_id=?", (generation,)).fetchone())


def _check_backfill(db, fixture, account):
    import json

    assert db.execute("PRAGMA user_version").fetchone()[0] == 53
    generation, raw, replies = fixture.sealed[account]
    current, updated, index = _sealed_results(db, account)
    assert (current, index) == (generation, replies)
    assert updated.startswith(raw[:-1] + ",")
    assert json.loads(updated)[9] == {"samples": 4, "coverage": 1.0, "all_model": account == ACCOUNT}


def test_summary_upgrades_sealed_totals_without_republishing(sealed_publications, monkeypatch):
    from datetime import timedelta
    from app.analytics import summary_buckets
    from app.analytics.database import ProjectionsDatabase
    from app.services.insights_service import _analytics_update_from_projection

    fixture = sealed_publications
    fixture.stores.projections.close()
    upgraded = ProjectionsDatabase(fixture.directory / "analytics.sqlite3")
    try:
        with upgraded.read() as db:
            for account in (ACCOUNT, OTHER):
                _check_backfill(db, fixture, account)
    finally:
        upgraded.release_wal_anchor()
    pipeline = builtin_pipeline(fixture)
    try:
        pipeline.ensure_projection_storage()
        store = pipeline.projections._store
        monkeypatch.setattr(summary_buckets, "_read_metrics", lambda *args: pytest.fail("read all metrics"))
        for account in (ACCOUNT, OTHER):
            projection = fixture.artifacts[account].projection
            end = projection.window.end
            for bounds in [(None, None), (end - timedelta(days=7), end), (end - timedelta(days=1), end)]:
                answer = store.published_read(account, lambda p, totals:
                    _analytics_update_from_projection(p, *bounds, totals), summary=True)
                assert answer == _analytics_update_from_projection(projection, *bounds)
    finally:
        pipeline.projections.close()


@pytest.mark.parametrize("sealed_publications", [49, 50, 51], indirect=True)
def test_detached_restore_upgrades_populated_sealed_totals(sealed_publications, tmp_path):
    from contextlib import closing
    from app.persistence import backup

    source, target = tmp_path / "source.backup", tmp_path / "restored" / "analytics.sqlite3"
    manifest = backup_projections_database(sealed_publications.stores.database, source)
    assert manifest.schema_version == sealed_publications.version
    assert backup.restore_backup(source, target, expected_store="projections") == manifest
    database = backup._destination_database("projections", target)
    with closing(database.open_detached(target, read_only=True)) as db:
        for account in (ACCOUNT, OTHER):
            _check_backfill(db, sealed_publications, account)


@pytest.mark.parametrize("sealed_publications", [49, 50, 51], indirect=True)
def test_detached_backup_refuses_wrong_sealed_totals(sealed_publications, tmp_path, monkeypatch):
    import json
    from app.persistence import backup

    fixture = sealed_publications
    untouched = tmp_path / "untouched.backup"
    manifest = backup_projections_database(fixture.stores.database, untouched)
    assert verify_backup(untouched, expected_store="projections") == manifest
    generation, raw, _ = fixture.sealed[ACCOUNT]
    totals = json.loads(raw)
    totals[6] += 1
    with fixture.stores.database.transaction() as db:
        guard = db.execute("SELECT sql FROM sqlite_master WHERE name='analysis_results_once'").fetchone()[0]
        db.execute("DROP TRIGGER analysis_results_once")
        db.execute("UPDATE analysis_publications SET window_totals=? WHERE generation_id=?",
                   (json.dumps(totals, sort_keys=True, separators=(",", ":")), generation))
        db.execute(guard)
    source = tmp_path / "source.backup"
    with monkeypatch.context() as unchecked:
        # Creation recomputes the same rows for its high water and its check. Skip both to back up the change.
        unchecked.setattr(backup, "_projections_high_water", lambda connection: manifest.high_water)
        unchecked.setattr(backup, "_verify_database", lambda *args: None)
        backup_projections_database(fixture.stores.database, source)
    with pytest.raises(backup.SQLiteBackupError) as refused:
        verify_backup(source, expected_store="projections")
    assert str(refused.value.__cause__) == "analysis_publication_results_invalid"


def test_invalid_metric_isolates_failed_backfill(sealed_publications):
    from pydantic import ValidationError
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.sqlite_projection_store import recompute_generation

    fixture = sealed_publications
    with fixture.stores.database.transaction() as db:
        guard = db.execute("SELECT sql FROM sqlite_master WHERE name='analysis_metrics_immutable'").fetchone()[0]
        db.execute("DROP TRIGGER analysis_metrics_immutable")
        db.execute("UPDATE analysis_metrics SET metrics='{}' WHERE conversation_ref=?",
                   (bytes.fromhex(conversation_ref(OTHER, "trail")[3:]),))
        db.execute(guard)
    fixture.stores.projections.close()
    upgraded = ProjectionsDatabase(fixture.directory / "analytics.sqlite3")
    try:
        with upgraded.read() as db:
            _check_backfill(db, fixture, ACCOUNT)
            recompute_generation(db, fixture.sealed[ACCOUNT][0])
            generation, raw, replies = _sealed_results(db, OTHER)
            assert raw is None and replies == fixture.sealed[OTHER][2]
            with pytest.raises(ValidationError):
                recompute_generation(db, generation)
    finally:
        upgraded.release_wal_anchor()


def test_summary_backfills_existing_publication(tmp_path, pre_retirement_catalog):
    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         migrations_dir=pre_retirement_catalog(46), layout="analysis") as fixture:
        with fixture.stores.database.read() as db:
            generation = active(db, ACCOUNT)["generation_id"]
        fixture.stores.projections.close()
        pipeline = builtin_pipeline(fixture)
        try:
            pipeline.ensure_projection_storage()
            store = pipeline.projections._store
            assert store.get_artifact(ACCOUNT) == fixture.artifacts[ACCOUNT]
            with store.database.read() as db:
                assert active(db, ACCOUNT)["generation_id"] == generation
                assert db.execute("SELECT count(*) FROM analysis_metrics WHERE summary <> '[]'").fetchone()[0] == 1
        finally:
            pipeline.projections.close()
