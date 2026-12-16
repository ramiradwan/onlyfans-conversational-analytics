"""Persisted analysis layout parity against the frozen graph fixture."""

from collections import Counter
from contextlib import contextmanager
from struct import pack
from types import SimpleNamespace
from uuid import uuid4

import pytest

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


@pytest.fixture(scope="module")
def persisted(tmp_path_factory):
    yield from build_reference(tmp_path_factory.mktemp("analysis-facts"),
                               _generation_layout="analysis")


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
        monkeypatch.setattr(insights, "analytics_runtime", lambda: SimpleNamespace(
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
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}}) as fixture:
        yield fixture


def test_sqlite_rebuild_job_selects_analysis(small_legacy):
    import time_machine
    from app.analytics.pipeline import rebuild_projection

    store = small_legacy.stores.projections
    with time_machine.travel(NOW, tick=False):
        assert rebuild_projection(small_legacy.source, ACCOUNT, projections=store) == small_legacy.artifacts[ACCOUNT]
    with store.database.read() as db:
        assert db.execute("SELECT graph_layout FROM projection_generations WHERE status='active'").fetchone()[0] == "analysis"


@pytest.mark.asyncio
async def test_scheduler_upgrades_layout_with_saved_state(small_legacy, monkeypatch):
    from app.analytics.scheduling import InProcessProjectionScheduler
    from app.persistence.factory import create_canonical_repositories
    from app.services import insights_service as insights

    old = small_legacy.stores.projections
    partition = account_ref(ACCOUNT)
    tables = ("nlp_accounts", "nlp_sources", "nlp_jobs", "nlp_report_sources",
              "nlp_report_findings", "nlp_subjects", "nlp_erasure_state", "analytics_capacity")
    canonical = create_canonical_repositories("sqlite", canonical_path=small_legacy.directory / "canonical.sqlite3")
    with canonical.database.transaction() as db:
        db.execute("INSERT INTO findings_selections(installation_id,creator_account_id,selection_version,state,"
                   "profile_sha256,recovery_intent,selection_binding) VALUES('fixture',?,2,'selected',?,"
                   "'fixture-recovery',?)", (ACCOUNT, 'a' * 64, b'fixture-binding'))
        choice = tuple(db.execute("SELECT * FROM findings_selections").fetchone())
    with old.database.transaction() as db:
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
        expected = {name: list(map(tuple, db.execute(f"SELECT * FROM {name} ORDER BY 1"))) for name in tables}
        predecessor = db.execute("SELECT generation_id FROM projection_generations WHERE status='active'").fetchone()[0]
    async def responses(pipeline, scheduler):
        runtime = SimpleNamespace(source=small_legacy.source, pipeline=pipeline, scheduler=scheduler)
        monkeypatch.setattr(insights, 'analytics_runtime', lambda source=None: runtime)
        return ((await insights.get_full_snapshot(ACCOUNT)).model_dump(mode="json"),
                records(await insights.fetch_conversations_for_account(ACCOUNT)))

    baseline = InProcessProjectionScheduler(small_legacy.pipeline)
    try:
        previous_answers = await responses(small_legacy.pipeline, baseline)
    finally:
        assert await baseline.close(timeout=15)
    old.close()
    pipeline = builtin_pipeline(small_legacy)
    scheduler = InProcessProjectionScheduler(pipeline)
    try:
        await scheduler.start(recover=True)
        await scheduler.wait(ACCOUNT)
        store = pipeline.projections._store
        assert store.get_artifact(ACCOUNT) == small_legacy.artifacts[ACCOUNT]
        assert await responses(pipeline, scheduler) == previous_answers
        with store.database.read() as db:
            assert db.execute("SELECT graph_layout FROM projection_generations WHERE status='active'").fetchone()[0] == "analysis"
            assert db.execute("SELECT status FROM projection_generations WHERE generation_id=?", (predecessor,)).fetchone()[0] == "retired"
            assert {name: list(map(tuple, db.execute(f"SELECT * FROM {name} ORDER BY 1"))) for name in tables} == expected
            store.database.verify_capacity_in(db)
        with canonical.database.read() as db:
            assert tuple(db.execute("SELECT * FROM findings_selections").fetchone()) == choice
    finally:
        assert await scheduler.close(timeout=15)


def test_store_bytes_per_message(tmp_path, monkeypatch):
    from app.analytics import compact_graph, graph_analysis_facts, graph_analysis_verification

    def refuse(*args, **kwargs):
        pytest.fail("analysis layout opened a legacy record path")

    monkeypatch.setattr(compact_graph.CompactGraph, "add", refuse)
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
                for side in ("source", "target"):
                    assert db.execute("SELECT count(*) FROM graph_edge_content "
                                      f"INDEXED BY graph_edge_content_by_{side}").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM analysis_messages").fetchone()[0] > 0
                legacy = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND "
                    "(name GLOB 'graph_*' OR name GLOB 'conversation_*' OR name GLOB 'enrichment_*') "
                    "AND name NOT IN ('graph_partition_stats','graph_format_control')").fetchall()
                assert {k: db.execute(f"SELECT count(*) FROM {k}").fetchone()[0] for (k,) in legacy} == {
                    k: 0 for (k,) in legacy
                }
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


@pytest.mark.parametrize("layout", ("graph", "analysis"))
@pytest.mark.asyncio
async def test_startup_recomputes_once(tmp_path, monkeypatch, layout):
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.factory import create_analytics_stores
    from app.analytics.scheduling import InProcessProjectionScheduler
    from app.services import insights_service as insights

    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:24])}},
                                         _generation_layout=layout) as fixture:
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


@pytest.mark.parametrize("failure", ("threshold", "bookkeeping"))
def test_checked_startup_keeps_original_store(small_legacy, monkeypatch, failure):
    from app.analytics import sqlite_projection_store as storage

    small_legacy.stores.projections.close()
    if failure == "threshold":
        monkeypatch.setattr(storage.SQLiteAnalyticsProjectionStore, "_MAX_STARTUP_MESSAGES", 1, raising=False)
    else:
        def fail(*args, **kwargs):
            raise RuntimeError("fixture_startup_bookkeeping_failure")
        monkeypatch.setattr(storage.SQLiteAnalyticsProjectionStore, "_retain_startup_verification", fail)
    path = small_legacy.directory / "analytics.sqlite3"
    original = path.stat()
    pipeline = builtin_pipeline(small_legacy)
    try:
        pipeline.ensure_projection_storage()
        assert path.stat().st_ino == original.st_ino
        if failure == "threshold":
            assert account_ref(ACCOUNT) in pipeline.projections._store._startup_projections
        assert pipeline.projections.get(ACCOUNT) == small_legacy.artifacts[ACCOUNT].projection
        assert not list(path.parent.glob("*.quarantine*"))
    finally:
        pipeline.close_projection_storage()


def test_analysis_migration_failure_keeps_original_store(small_legacy, monkeypatch):
    from app.analytics import database
    from app.analytics.resilient_projection_store import ProjectionStorageUnavailable
    from app.persistence.migrations import MigrationError

    small_legacy.stores.projections.close()
    apply = database.MigrationRunner._apply
    path = small_legacy.directory / "analytics.sqlite3"
    original = path.stat()
    import re
    from pathlib import Path

    migration = Path("app/analytics/sql/0042_analysis_layout.sql").read_text(encoding="utf-8")
    with small_legacy.stores.projections.database.transaction() as db:
        for trigger in re.findall(r"^CREATE TRIGGER (\w+)", migration, re.MULTILINE):
            db.execute(f"DROP TRIGGER {trigger}")
        db.execute("DELETE FROM schema_migrations WHERE version=42")
        db.execute("PRAGMA user_version=41")

    def fail(runner, connection, migration):
        if migration.name == "analysis_layout":
            raise MigrationError("fixture_analysis_layout_migration_failure")
        return apply(runner, connection, migration)

    monkeypatch.setattr(database.MigrationRunner, "_apply", fail)
    pipeline = builtin_pipeline(small_legacy)
    try:
        with pytest.raises(ProjectionStorageUnavailable):
            pipeline.ensure_projection_storage()
        assert path.stat().st_ino == original.st_ino
        assert not list(path.parent.glob("*.quarantine*"))
    finally:
        pipeline.close_projection_storage()


@pytest.mark.parametrize("layout", ("graph", "analysis"))
@pytest.mark.parametrize("consumer", ("summary", "questions"))
@pytest.mark.parametrize("retained", (True, False))
def test_startup_fallback_confirms_live_publication(tmp_path, monkeypatch, layout, consumer, retained):
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.factory import create_analytics_stores

    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:4])}},
                                         _generation_layout=layout) as fixture:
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
                                         _generation_layout="analysis") as fixture:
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


@pytest.mark.parametrize("layout", ("graph", "analysis"))
@pytest.mark.parametrize("budget", ("oversize", "eviction"))
def test_startup_shares_verified_results_beyond_retention_budget(tmp_path, monkeypatch, layout, budget):
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.factory import create_analytics_stores

    fixture_rows = source_rows()
    rows = {account: {chat: (participant, messages[:4])
                      for chat, (participant, messages) in list(chats.items())[:1]}
            for account, chats in fixture_rows.items()}
    monkeypatch.setattr(storage.SQLiteAnalyticsProjectionStore, "_MAX_STARTUP_MESSAGES", 1, raising=False)
    with contextmanager(build_reference)(tmp_path, rows=rows, _generation_layout=layout) as fixture:
        from app.analytics.projection_encoding import projection_document

        limit = (1 if budget == "oversize" else
                 max(len(projection_document(item.projection).encode("utf-8")) for item in fixture.artifacts.values()))
        monkeypatch.setattr(storage.SQLiteAnalyticsProjectionStore, "_STARTUP_PROJECTION_BYTES", limit, raising=False)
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


@pytest.fixture(params=("graph", "analysis"))
def startup_layout_fixture(tmp_path, request):
    participant, messages = source_rows()[ACCOUNT][LONG]
    with contextmanager(build_reference)(tmp_path, rows={ACCOUNT: {LONG: (participant, messages[:4])}},
                                         _generation_layout=request.param) as fixture:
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
    return db.execute("SELECT * FROM generation_analysis_blocks WHERE generation_id=?",
                      (generation,)).fetchone()


def copy_selection(db, row, generation):
    fields = dict(row)
    fields["generation_id"] = generation
    db.execute("INSERT INTO generation_analysis_blocks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", tuple(fields.values()))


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
        old_ref = db.execute("SELECT message_ref FROM analysis_messages WHERE block_id=? AND slot=0",
                             (row["block_id"],)).fetchone()[0]
        identity = stable_node_id(partition, GraphNodeKind.MESSAGE, "m1:" + old_ref.hex())
        reader = AnalysisGraphRecords(db, generation, partition, None)
        assert reader._find_node(identity)[0] is not None
        db.execute("DROP TRIGGER generation_analysis_blocks_delete_guard")
        db.execute("DELETE FROM generation_analysis_blocks WHERE generation_id=? AND block_id=?",
                   (generation, row["block_id"]))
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
    with graph.database.shared_reads(), temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        row = selection(db, generation)
        candidate = building_copy(db, active(db, ACCOUNT))
        copy_selection(db, row, candidate)
        assert db.execute("SELECT 1 FROM graph_algorithm_metrics WHERE generation_id=? AND algorithm=? "
                          "AND parameter_hash=?", (generation, algorithm, warm.parameter_hash)).fetchone()
        db.execute("DROP TRIGGER generation_analysis_blocks_delete_guard")
        db.execute("DELETE FROM generation_analysis_blocks WHERE generation_id=? AND block_id=?",
                   (generation, row["block_id"]))
        with pytest.raises(GraphReferentialIntegrityError, match="analysis_selection_digest_invalid"):
            run(partition, **args)
    assert run(partition, **args) == warm


def test_account_scoped_analysis_selection(persisted):
    with temporary_changes(persisted, foreign_keys=False) as db:
        first = active(db, ACCOUNT)
        foreign = selection(db, active(db, OTHER)["generation_id"])
        candidate = building_copy(db, first)
        generation = first["generation_id"]
        owned = selection(db, generation)
        with pytest.raises(sqlite3.IntegrityError, match="analysis_insert_invalid"):
            copy_selection(db, dict(owned) | {"block_id": foreign["block_id"]}, candidate)
        db.execute("DROP TRIGGER generation_analysis_blocks_immutable")
        db.execute("UPDATE generation_analysis_blocks SET block_id=? WHERE generation_id=? AND block_id=?",
                   (foreign["block_id"], generation, owned["block_id"]))
        with pytest.raises(ValueError, match="analysis_block_selection_invalid"):
            recompute(db, generation)


def _centrality_bounds(partition):
    return GraphAlgorithmBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=2, max_nodes=2000, max_edges=5000, wall_clock_ms=30000)


def damage_block_account(db, block, account):
    db.execute("DROP TRIGGER analysis_blocks_immutable")
    db.execute("UPDATE analysis_blocks SET creator_account_id=? WHERE block_id=?", (account, block["block_id"]))
    physical = db.execute("SELECT creator_account_id,conversation_ref FROM analysis_blocks WHERE block_id=?",
                          (block["block_id"],)).fetchone()
    assert physical["conversation_ref"] == block["conversation_ref"]
    assert physical["creator_account_id"] != block["creator_account_id"]


def test_verifier_rejects_mismatched_account_with_matching_conversation(persisted):
    with temporary_changes(persisted, foreign_keys=False) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        damage_block_account(db, selection(db, generation), account_ref(OTHER))
        with pytest.raises(ValueError, match="analysis_block_selection_invalid"):
            recompute(db, generation)


@pytest.fixture(scope="module", params=("foreign_block", "account_only"))
def damaged_selection(tmp_path_factory, request):
    rows = source_rows()
    rows[OTHER][LONG][1].pop(0)
    reference = build_reference(tmp_path_factory.mktemp("analysis-damaged-selection"),
                                rows=rows, _generation_layout="analysis")
    try:
        fixture = next(reference)
        partition = account_ref(ACCOUNT)
        fixture.stores.graph.compute_centrality(
            partition, algorithm="degree", bounds=_centrality_bounds(partition), seed=810,
        )
        with fixture.stores.database.read() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            current = active(db, ACCOUNT)["generation_id"]
            conversation = bytes.fromhex(conversation_ref(ACCOUNT, LONG)[3:])
            if request.param == "account_only":
                block = db.execute(
                    "SELECT * FROM generation_analysis_blocks WHERE generation_id=? AND conversation_ref=? AND block_ordinal=0",
                    (current, conversation),
                ).fetchone()
                damage_block_account(db, block, account_ref(OTHER))
                routed_node = stable_node_id(partition, GraphNodeKind.MESSAGE, message_ref(ACCOUNT, LONG, "m000"))
            else:
                foreign = selection(db, active(db, OTHER)["generation_id"])
                assert db.execute("SELECT mention_count FROM analysis_blocks WHERE block_id=?",
                                  (foreign["block_id"],)).fetchone()[0] == 0
                db.execute("DROP TRIGGER generation_analysis_blocks_immutable")
                db.execute(
                    "UPDATE generation_analysis_blocks SET block_id=? "
                    "WHERE generation_id=? AND conversation_ref=? AND block_ordinal=0",
                    (foreign["block_id"], current, conversation),
                )
                routed_node = stable_node_id(account_ref(OTHER), GraphNodeKind.MESSAGE, message_ref(OTHER, LONG, "m001"))
            db.commit()
        yield fixture.stores.graph, routed_node
    finally:
        reference.close()


@pytest.mark.parametrize("operation", (
    "nodes", "get_node", "foreign_route", "neighborhood", "degree", "centrality", "cached_centrality", "communities",
))
def test_public_reader_rejects_foreign_block(damaged_selection, operation):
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
    with pytest.raises(GraphReferentialIntegrityError, match="analysis_block_selection_invalid"):
        reads[operation]()


def test_lookup_collision_requires_full_identity(persisted, monkeypatch):
    from app.analytics import graph_analysis_reader as storage

    partition = account_ref(ACCOUNT)
    absent = stable_node_id(partition, GraphNodeKind.MESSAGE, message_ref(ACCOUNT, LONG, "missing"))
    with persisted.stores.database.read() as db:
        generation = active(db, ACCOUNT)["generation_id"]
        row = selection(db, generation)
        candidate = db.execute("SELECT prefix FROM analysis_lookup WHERE block_id=? AND family=0 LIMIT 1",
                               (row["block_id"],)).fetchone()[0]
        actual_prefix = storage.prefix
        monkeypatch.setattr(storage, "prefix", lambda key: candidate if key == absent else actual_prefix(key))
        reader = storage.AnalysisGraphRecords(db, generation, partition, None)
        assert reader._find_node(absent) == (None, None)


def test_lookup_coverage_is_independently_verified(persisted):
    with temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        block = selection(db, generation)["block_id"]
        db.execute("DROP TRIGGER analysis_lookup_delete_guard")
        db.execute("DELETE FROM analysis_lookup WHERE block_id=? AND slot=0 AND family=0 AND selector=0", (block,))
        with pytest.raises(ValueError, match="analysis_lookup_coverage_invalid"):
            recompute(db, generation)


def test_verifier_rejects_route_omitted_at_write(tmp_path, monkeypatch):
    from app.analytics import graph_analysis_facts as facts, graph_analysis_verification as verification

    writer_routes = facts.lookup_entries
    omitted = []

    def omit_received_by(nodes, edges):
        for family, selector, prefix in writer_routes(nodes, edges):
            if family == facts.EDGE:
                edge = edges[selector]
                if edge.relation == GraphRelation.RECEIVED_BY and edge.sequence == 17:
                    omitted.append(True)
                    continue
            yield family, selector, prefix

    for module in (facts, verification):
        if getattr(module, "lookup_entries", None) is writer_routes:
            monkeypatch.setattr(module, "lookup_entries", omit_received_by)
    conversations = source_rows()[ACCOUNT]
    with pytest.raises(ValueError, match="analysis_lookup_coverage_invalid"):
        list(build_reference(tmp_path, rows={ACCOUNT: {LONG: conversations[LONG]}}, _generation_layout="analysis"))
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
        assert any(f"SEARCH s USING INDEX analysis_selection_by_{column}" in detail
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
        block = selection(db, generation)["block_id"]
        db.execute("DROP TRIGGER analysis_messages_immutable")
        db.execute("UPDATE analysis_messages SET sentiment_confidence=? WHERE block_id=? AND slot=0",
                   (pack(">d", 0.123456789), block))
        with pytest.raises(ValueError, match="analysis_block_content_invalid"):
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
    graph.compute_centrality(partition, algorithm="degree", bounds=bounds, seed=461)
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


def test_shared_blocks_survive_until_last_selection_is_retired(persisted):
    with temporary_changes(persisted, foreign_keys=False) as db:
        owner = active(db, ACCOUNT)
        db.execute("DELETE FROM projection_generations WHERE status='retired' AND creator_account_id=?",
                   (owner["creator_account_id"],))
        block = selection(db, owner["generation_id"])
        block_id = block["block_id"]
        second = building_copy(db, owner)
        copy_selection(db, block, second)
        with pytest.raises(sqlite3.IntegrityError, match="analysis_content_referenced"):
            db.execute("DELETE FROM analysis_blocks WHERE block_id=?", (block_id,))
        with pytest.raises(sqlite3.IntegrityError, match="analysis_insert_invalid"):
            db.execute("INSERT OR REPLACE INTO analysis_messages SELECT * FROM analysis_messages "
                       "WHERE block_id=? AND slot=0", (block_id,))
        db.execute("UPDATE projection_generations SET status='retired' WHERE generation_id=?",
                   (owner["generation_id"],))
        db.execute("DELETE FROM projection_generations WHERE generation_id=?", (owner["generation_id"],))
        assert db.execute("SELECT 1 FROM analysis_blocks WHERE block_id=?", (block_id,)).fetchone()
        db.execute("UPDATE projection_generations SET status='retired' WHERE generation_id=?", (second,))
        db.execute("DELETE FROM projection_generations WHERE generation_id=?", (second,))
        for table in ("analysis_blocks", "analysis_messages", "analysis_mentions", "analysis_lookup"):
            assert db.execute(f"SELECT 1 FROM {table} WHERE block_id=?", (block_id,)).fetchone() is None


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
