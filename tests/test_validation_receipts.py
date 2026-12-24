"""Require an unchanged stored snapshot before consuming a validation receipt."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from app.analytics.validation_receipt import (
    MAX_RECEIPTS, ValidationReceipts, content_stamp,
)
from app.analytics.sqlite_projection_store import ProjectionValidationError
from app.persistence import sqlite_api as sqlite3
from tests.continuous_analytics_fixture import ACCOUNT, make_fixture, cleanup, advance

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.fixture
def fixture(tmp_path, analytics_schema):
    value = make_fixture(tmp_path, schema=analytics_schema)

    yield value
    cleanup(value)


def observed_validation(fixture, monkeypatch):
    store = fixture.stores.projections
    observed = Mock(wraps=store._validate_persisted_generation)
    monkeypatch.setattr(store, '_validate_persisted_generation', observed)
    return observed


def test_advance_rejects_another_generations_coverage_and_receipt(fixture):
    from types import SimpleNamespace
    from app.analytics import publication_results as results
    from app.analytics.validation_receipt import matches_summary, reply_proof, RECEIPT_HEADER
    from tests.analytics_coverage_fixture import seed_coverage

    f = fixture
    store = f.stores.projections
    f.pipeline.project_account(ACCOUNT)
    with store.database.read() as db:
        prior = db.execute("SELECT * FROM projection_generations WHERE status='active'").fetchone()
        foreign = db.execute("SELECT reply_index FROM analysis_publications WHERE generation_id=?",
                             (prior["generation_id"],)).fetchone()[0]
    with f.repositories.database.transaction() as db:
        seed_coverage(db, ACCOUNT, ("chat-0", "chat-1", "chat-2"), f.clock.now)
        advance(db)
    projection = f.pipeline.publish_candidate(
        f.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True)).artifact.projection
    graph = store._active_analysis[3]
    with store.database.transaction() as db:
        current = db.execute("SELECT * FROM projection_generations WHERE status='active'").fetchone()
        owner = db.execute("SELECT * FROM analysis_publications WHERE generation_id=?",
                           (current["generation_id"],)).fetchone()
        expected = results.compute(db, owner, graph, projection, lambda: None)
        assert expected[1] == owner["reply_index"] and expected[1] != foreign
        assert len(foreign) == len(expected[1])
        blob = db.open_blob("analysis_publications", "reply_index", owner["seq"], False)
        try:
            blob.write(foreign)
        finally:
            blob.close()
        receipt = prior["startup_receipt"]
        db.execute("UPDATE projection_generations SET startup_receipt=? WHERE status='active'", (receipt,))
        assert receipt[RECEIPT_HEADER:] == reply_proof(foreign)
        stamp = content_stamp(db)
        assert matches_summary(db, prior, stamp)
        assert not matches_summary(db, dict(current, startup_receipt=receipt), stamp)
        # No changed conversation can hide reuse of the previous coverage.
        transition = SimpleNamespace(touched=())
        assert results.advance(db, owner, transition, graph, projection, lambda: None) == expected


def _remove_totals(db, generation, *, sealed):
    from app.analytics.validation_receipt import generation_binding, publication_receipt, reply_proof

    guard = db.execute("SELECT sql FROM sqlite_master WHERE name='analysis_results_once'").fetchone()[0]
    db.execute("DROP TRIGGER analysis_results_once")
    assert db.execute("""UPDATE analysis_publications SET window_totals=NULL
        WHERE generation_id=? AND window_totals IS NOT NULL AND reply_index IS NOT NULL""", (generation,)).rowcount == 1
    db.execute(guard)
    if sealed:
        # Simulate a receipt issued before validation required the result pair.
        row = db.execute("SELECT * FROM projection_generations WHERE generation_id=?", (generation,)).fetchone()
        raw = db.execute("SELECT reply_index FROM analysis_publications WHERE generation_id=?", (generation,)).fetchone()[0]
        binding = generation_binding(dict(row, startup_receipt=None))
        saved = publication_receipt(db, content_stamp(db), binding, reply_proof(raw))
        assert saved
        db.execute("UPDATE projection_generations SET startup_receipt=? WHERE generation_id=?", (saved, generation))


@pytest.mark.parametrize("path", [
    "activation", "startup", "sealed_startup", "projection", "question", "receipt", "replay",
])
def test_reply_index_without_totals_is_never_accepted(fixture, monkeypatch, path):
    import time_machine
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.query_runtime import QuestionResources
    from app.analytics.sqlite_projection_store import recompute_generation
    from tests.test_analytics_evidence import policy

    f = fixture
    store = f.stores.projections
    with time_machine.travel(f.clock.now, tick=False):
        candidate = f.pipeline.build_candidate(ACCOUNT)
        generation = candidate.staged_generation_id
        if path not in ("activation", "receipt"):
            published = f.pipeline.publish_candidate(candidate)
            if path == "replay":
                projection = published.artifact.projection
    with store.database.transaction() as db:
        _remove_totals(db, generation, sealed=path in ("sealed_startup", "question"))
    if path == "activation":
        with pytest.raises(ProjectionValidationError):
            f.pipeline.publish_candidate(candidate)
    elif path == "receipt":
        from app.analytics.validation_receipt import capture_receipt

        with store.database.read() as db, pytest.raises(ValueError, match="analysis_publication_results_invalid"):
            capture_receipt(db, generation, verified_stamp=content_stamp(db))
    elif path == "replay":
        from app.analytics import publication_results

        with store.database.read() as db:
            owner = db.execute("SELECT * FROM analysis_publications WHERE generation_id=?", (generation,)).fetchone()
            with pytest.raises(ValueError, match="analysis_publication_results_invalid"):
                publication_results.verify(db, owner, projection, lambda: None)
    elif path in ("startup", "sealed_startup"):
        store.close()
        reopened, _ = _restart(f, monkeypatch)
        try:
            with reopened.database.read() as db:
                assert not db.execute("SELECT 1 FROM projection_generations WHERE status='active'").fetchone()
        finally:
            reopened.close()
    elif path == "projection":
        with store.database.read() as db, pytest.raises(ValueError, match="analysis_publication_results_invalid"):
            recompute_generation(db, generation)
    else:
        resources = QuestionResources(f.source, f.pipeline, clock=lambda: f.clock.now)
        plan = dict(question="no_later_creator_reply.v1", timezone="UTC", page_size=1,
                    start=f.clock.now-timedelta(days=9), end=f.clock.now, cutoff=f.clock.now)
        try:
            with pytest.raises(ProjectionUnavailable):
                resources.execute(policy(ACCOUNT), plan)
        finally:
            resources.close()


def test_unchanged_candidate_uses_full_staging_check_once(fixture, monkeypatch):
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    assert candidate.staged_generation_id in fixture.stores.projections._validation_receipts.entries
    observed = observed_validation(fixture, monkeypatch)
    result = fixture.pipeline.publish_candidate(candidate)
    assert result.changed
    observed.assert_not_called()
    assert not fixture.stores.projections._validation_receipts.entries
    assert len(result.artifact.projection.message_enrichments) == 9


def test_publication_keeps_verified_source_after_trigger_recheck(fixture, monkeypatch):
    from app.analytics import source_snapshot

    now = [0]
    monkeypatch.setattr(fixture.source._tokens, '_clock', lambda: now[0])
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    scan = Mock(wraps=source_snapshot.scan_identity)
    monkeypatch.setattr(source_snapshot, 'scan_identity', scan)

    def expire(phase, _):
        if phase == 'activated':
            now[0] = 61

    fixture.stores.projections.crash_hook = expire
    assert fixture.pipeline.publish_candidate(candidate).changed
    scan.assert_not_called()


@pytest.mark.parametrize('condition', ['disabled', 'expired', 'missing', 'schema_changed', 'tracking_removed', 'other_content'])
def test_unusable_receipt_runs_independent_final_check(fixture, monkeypatch, condition):
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    store = fixture.stores.projections
    cache = store._validation_receipts
    if condition == 'disabled':
        store.reuse_validation_receipts = False
    elif condition == 'expired':
        key = candidate.staged_generation_id
        cache.entries[key] = replace(cache.entries[key], expires_at=0)
    elif condition == 'missing':
        cache.entries.clear()
    else:
        with store.database.transaction() as db:
            if condition == 'schema_changed':
                db.execute('CREATE TABLE synthetic_receipt_change(value INTEGER)')
            elif condition == 'tracking_removed':
                db.execute('DROP TRIGGER generation_content_graph_owned_nodes_insert')
            else:
                db.execute('UPDATE generation_content_epoch SET value=value+1')
    observed = observed_validation(fixture, monkeypatch)
    assert fixture.pipeline.publish_candidate(candidate).changed
    observed.assert_called_once_with(candidate.staged_generation_id, materialize_projection=False)


@pytest.mark.parametrize('stage', ['validated', 'canonical_completed'])
@pytest.mark.parametrize('target', ['node', 'projection'])
def test_changed_stored_content_never_uses_an_old_receipt(fixture, stage, target):
    def tamper(phase, generation):
        if phase != stage:
            return
        with fixture.stores.database.transaction() as db:
            if target == 'node':
                db.execute('DROP TRIGGER analysis_messages_immutable')
                db.execute('''UPDATE analysis_messages SET character_count=character_count+1
                    WHERE row_id IN (SELECT row_id FROM selected_analysis_messages WHERE generation_id=?)''',
                    (generation,))
            else:
                db.execute('DROP TRIGGER projection_document_update_blocked')
                db.execute('''UPDATE analytics_projections
                    SET document_json=json_set(document_json,'$.creator_metrics.active_from',NULL)
                    WHERE generation_id=?''', (generation,))
    fixture.stores.projections.crash_hook = tamper
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    with pytest.raises(ProjectionValidationError):
        fixture.pipeline.publish_candidate(candidate)
    assert fixture.stores.projections.get(ACCOUNT) is None


@pytest.mark.parametrize('statement', [
    'DELETE FROM generation_content_epoch',
    'UPDATE generation_content_epoch SET value=0',
    'UPDATE generation_content_epoch SET value=value-1',
    'INSERT OR REPLACE INTO generation_content_epoch VALUES(1,0)',
])
def test_content_counter_cannot_be_reset(fixture, statement):
    fixture.pipeline.build_candidate(ACCOUNT)
    with fixture.stores.database.transaction() as db:
        before = content_stamp(db)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(statement)
        assert content_stamp(db) == before


def test_receipt_requires_an_activation_transaction_and_is_single_use(fixture):
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    store = fixture.stores.projections
    with store.database.read() as db:
        row = db.execute('SELECT * FROM projection_generations WHERE generation_id=?',
                         (candidate.staged_generation_id,)).fetchone()
        with pytest.raises(ValueError):
            store._validation_receipts.take(db, row)
        db.execute('BEGIN IMMEDIATE')
        assert store._validation_receipts.take(db, row)
        assert not store._validation_receipts.take(db, row)
        db.rollback()


def test_receipts_are_process_local_bounded_and_expire_without_sliding(fixture):
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    receipt = fixture.stores.projections._validation_receipts.entries[candidate.staged_generation_id]
    cache = ValidationReceipts()
    for index in range(MAX_RECEIPTS + 1):
        cache.put(replace(receipt, generation_id=str(index)))
    assert len(cache.entries) == MAX_RECEIPTS and '0' not in cache.entries
    assert not ValidationReceipts().entries


@pytest.mark.parametrize('field,value', [('creator_account_id', 'a1:'+'0'*64),
    ('canonical_revision', 999), ('pipeline_config_digest', 'sha256:'+'0'*64),
    ('graph_digest', 'sha256:'+'0'*64), ('expected_active_revision', 999),
    ('owner_instance_nonce', 'different-owner')])
def test_receipt_binds_generation_metadata(fixture, field, value):
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    store = fixture.stores.projections
    with store.database.transaction() as db:
        row = dict(db.execute('SELECT * FROM projection_generations WHERE generation_id=?',
                              (candidate.staged_generation_id,)).fetchone())
        row[field] = value
        assert not store._validation_receipts.take(db, row)


def test_future_catalogs_do_not_reuse_an_unreviewed_receipt(fixture):
    with fixture.stores.database.read() as db:
        assert content_stamp(db) is not None
        db.execute('BEGIN IMMEDIATE')
        db.execute('PRAGMA user_version=999')
        assert content_stamp(db) is None
        db.rollback()
        assert content_stamp(db) is not None


def test_every_tracking_trigger_is_required(fixture):
    with fixture.stores.database.read() as db:
        names = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name GLOB 'generation_content_*'")]
        # Erasure state still affects the graph content stamp.
        assert {name for name in names if name.startswith('generation_content_nlp_')} == {
            f'generation_content_nlp_erasure_{event}' for event in ('insert', 'update', 'delete')
        }
        assert len(names) == 53
        for name in names:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DROP TRIGGER ' + name)
            assert content_stamp(db) is None
            db.rollback()
        assert content_stamp(db) is not None


def test_a_change_during_verification_prevents_a_receipt(fixture, monkeypatch):
    import app.analytics.sqlite_projection_store as storage
    original = storage.recompute_generation
    calls = []
    def changed(connection, *args, **kwargs):
        result = original(connection, *args, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            connection.execute('UPDATE generation_content_epoch SET value=value+1')
        return result
    monkeypatch.setattr(storage, 'recompute_generation', changed)
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    assert candidate.staged_generation_id not in fixture.stores.projections._validation_receipts.entries
    assert fixture.pipeline.publish_candidate(candidate).changed
    assert len(calls) == 2


def test_rolled_back_mutations_do_not_invalidate_unchanged_data(fixture):
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    store = fixture.stores.projections
    with store.database.read() as db:
        original = content_stamp(db)
        db.execute('BEGIN IMMEDIATE')
        db.execute('UPDATE generation_content_epoch SET value=value+1')
        assert content_stamp(db) != original
        db.rollback()
        assert content_stamp(db) == original
    assert fixture.pipeline.publish_candidate(candidate).changed


def _restart(fixture, monkeypatch):
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.retention_store import RetentionBoundLazySQLiteAnalyticsProjectionStore

    store = RetentionBoundLazySQLiteAnalyticsProjectionStore(
        fixture.stores.database.path, activation=fixture.repositories.projection_activation,
        canonical_identity_reader=fixture.source.read_identity, clock=lambda: fixture.clock.now)
    pipeline = fixture.pipeline
    store.require_startup_validation((pipeline.pipeline_revision, pipeline.pipeline_config_digest))
    observed = Mock(wraps=storage.recompute_generation)
    monkeypatch.setattr(storage, 'recompute_generation', observed)
    try:
        store.ensure_ready()
    except BaseException:
        store.close()
        raise
    return store, observed


@pytest.mark.parametrize('operation', ['clean', 'staged', 'cancelled', 'purged', 'prior_cut'])
def test_publication_survives_restart(fixture, monkeypatch, operation):
    store = fixture.stores.projections
    pipeline = fixture.pipeline
    expected = pipeline.project_account(ACCOUNT).artifact.projection
    if operation == 'purged':
        expected = pipeline.project_account(ACCOUNT, force=True).artifact.projection
    with store.database.read() as db:
        initial = content_stamp(db)
    if operation in ('staged', 'cancelled'):
        candidate = pipeline.build_candidate(ACCOUNT, force=True)
        if operation == 'cancelled':
            pipeline.discard_candidate(candidate)
    if operation == 'purged':
        with store.database.transaction() as db:
            assert db.execute("DELETE FROM projection_generations WHERE status='retired'").rowcount == 1
    if operation == 'prior_cut':
        fixture.clock.now += timedelta(days=1)
        assert pipeline.pipeline_revision != expected.pipeline_revision
    elif operation != 'clean':
        with store.database.read() as db:
            assert content_stamp(db) != initial
    store.close()
    reopened, observed = _restart(fixture, monkeypatch)
    try:
        assert reopened.get(ACCOUNT) == expected
        observed.assert_not_called()
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_window_roll_publishes_fresh_receipt(fixture, monkeypatch):
    from app.analytics.scheduling import InProcessProjectionScheduler
    from tests.continuous_analytics_fixture import insert_message

    boundary = fixture.clock.now.replace(hour=0) + timedelta(days=1)
    with fixture.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'edge', boundary - timedelta(days=90) + timedelta(minutes=15))

    def active_receipt():
        with fixture.stores.database.read() as db:
            return db.execute(
                "SELECT startup_receipt FROM projection_generations WHERE status='active'"
            ).fetchone()[0]

    scheduler = InProcessProjectionScheduler(fixture.pipeline)
    try:
        await scheduler.start()
        await scheduler.wait(ACCOUNT)
        first = fixture.stores.projections.get(ACCOUNT)
        assert first.creator_metrics.message_count == 10
        original = active_receipt()
        assert original
        fixture.clock.now = boundary - timedelta(hours=1)
        await scheduler.reconcile_once()
        await scheduler.wait(ACCOUNT)
        rolled = fixture.stores.projections.get(ACCOUNT)
        assert rolled.creator_metrics.message_count == 9
        assert rolled.pipeline_revision != first.pipeline_revision
        assert rolled.source_revision == first.source_revision
        assert active_receipt() not in (None, original)
    finally:
        assert await scheduler.close()
    fixture.stores.projections.close()
    fixture.clock.now = boundary
    reopened, observed = _restart(fixture, monkeypatch)
    try:
        assert reopened.get(ACCOUNT) == rolled
        observed.assert_not_called()
    finally:
        reopened.close()


@pytest.mark.parametrize('fault', [
    'fact', 'recreated', 'foreign', 'older', 'rollback', 'upgrade', 'rules', 'expired', 'binding', 'missing', 'damaged',
])
def test_restart_requires_verification(fixture, monkeypatch, tmp_path, fault):
    import shutil

    store = fixture.stores.projections
    pipeline = fixture.pipeline
    path = store.database.path
    backup = tmp_path / 'prior.sqlite3'
    canonical = fixture.repositories.database.path
    if fault == 'rollback':
        shutil.copyfile(canonical, backup)
        with fixture.repositories.database.transaction() as db:
            advance(db)
    published = pipeline.project_account(ACCOUNT).artifact.projection
    if fault == 'older':
        shutil.copyfile(path, backup)
        pipeline.project_account(ACCOUNT, force=True)
    store.close()
    if fault in ('fact', 'recreated'):
        with store.database.transaction() as db:
            update = """UPDATE analysis_messages SET character_count=character_count+1
                        WHERE row_id=(SELECT min(row_id) FROM analysis_messages)"""
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(update)
            before = content_stamp(db)
            guards = ['analysis_messages_immutable']
            if fault == 'recreated':
                guards.append('generation_content_analysis_messages_update')
            definitions = [db.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
                           for name in guards]
            for name in guards:
                db.execute('DROP TRIGGER ' + name)
            assert db.execute(update).rowcount == 1
            if fault == 'recreated':
                for definition in definitions:
                    db.execute(definition)
                after = content_stamp(db)
                assert before[-1] == after[-1] and before[-2] != after[-2]
    elif fault == 'binding':
        with store.database.transaction() as db:
            db.execute("UPDATE projection_generations SET validated_at='2026-01-01T00:00:00.000000Z' WHERE status='active'")
    elif fault in ('missing', 'damaged'):
        with store.database.transaction() as db:
            db.execute("UPDATE projection_generations SET startup_receipt=? WHERE status='active'",
                       (None if fault == 'missing' else bytes(40),))
    elif fault == 'foreign':
        foreign = make_fixture(tmp_path / 'other')
        try:
            foreign.pipeline.project_account(ACCOUNT)
            foreign.stores.projections.close()
            shutil.copyfile(foreign.stores.database.path, path)
        finally:
            cleanup(foreign)
    elif fault == 'older':
        shutil.copyfile(backup, path)
    elif fault == 'rollback':
        shutil.copyfile(backup, canonical)
    elif fault == 'upgrade':
        pipeline.pipeline_config_digest = 'sha256:' + '0' * 64
    elif fault == 'rules':
        pipeline._base_revision += '+updated'
    elif fault == 'expired':
        fixture.clock.now = published.creator_metrics.active_from + timedelta(days=90)
    from app.analytics import sqlite_projection_store as storage
    counters = Mock(wraps=storage.startup_count)
    monkeypatch.setattr(storage, 'startup_count', counters)
    reopened, observed = _restart(fixture, monkeypatch)
    try:
        assert all(args[0] != 'startup_publication_hits' for args, _ in counters.call_args_list)
        if fault in ('foreign', 'rollback'):
            with reopened.database.read() as db:
                assert not db.execute("SELECT 1 FROM projection_generations WHERE status='active'").fetchone()
            assert reopened.get(ACCOUNT) is None
        else:
            assert observed.call_count >= 1
        if fault in ('fact', 'recreated'):
            assert reopened.get(ACCOUNT) is None
        if fault == 'expired':
            from app.analytics.projection_store import CLEAR_PIPELINE_REVISION

            cleared = reopened.get(ACCOUNT)
            assert cleared.pipeline_revision == CLEAR_PIPELINE_REVISION
            assert cleared.creator_metrics.message_count == 0
    finally:
        reopened.close()


def test_fact_page_damage_makes_the_store_again(fixture, monkeypatch):
    from app.persistence.migrations import MigrationRunner

    fixture.pipeline.project_account(ACCOUNT)
    store = fixture.stores.projections
    with store.database.read() as db:
        page = db.execute("SELECT rootpage FROM sqlite_master WHERE name='analysis_messages'").fetchone()[0]
        size = int(db.execute("PRAGMA page_size").fetchone()[0])
        assert db.execute("SELECT count(*) FROM analysis_messages").fetchone()[0] == 9
    store.close()
    path = store.database.path
    with path.open('r+b') as data:
        data.seek(page * size - 160)
        original = data.read(2)
        data.seek(-2, 1)
        data.write(bytes(x ^ 0x55 for x in original))
    damaged = path.read_bytes()[(page - 1) * size:page * size]
    check = Mock(wraps=MigrationRunner._validate_database)
    monkeypatch.setattr(MigrationRunner, '_validate_database', staticmethod(check))
    reopened, _ = _restart(fixture, monkeypatch)
    try:
        # One check finds the damage, the other one admits the new file.
        assert check.call_count == 2
        assert reopened.get(ACCOUNT) is None
        with reopened.database.read() as db:
            assert not db.execute("SELECT 1 FROM analysis_messages").fetchone()
        assert damaged not in path.read_bytes()
    finally:
        reopened.close()


@pytest.mark.parametrize("reason", ["copy", "restore", "missing", "damaged"])
def test_full_startup_renews_file_receipt(fixture, monkeypatch, tmp_path, reason):
    import shutil
    from app.analytics import graph_analysis_verification as verification

    fixture.pipeline.project_account(ACCOUNT)
    store = fixture.stores.projections
    path = store.database.path
    store.close()
    if reason == "copy":
        original = tmp_path / "source.sqlite3"
        path.rename(original)
        shutil.copyfile(original, path)
    elif reason == "restore":
        from types import SimpleNamespace
        from app.analytics.canonical_source import HistoryAnalyticsSource
        from app.persistence.backup import backup_canonical_database, backup_projections_database
        from app.persistence.factory import create_canonical_repositories
        from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers

        root = tmp_path / "restored"
        canonical, analytics = tmp_path / "c.backup", tmp_path / "a.backup"
        backup_canonical_database(fixture.repositories.database, canonical)
        backup_projections_database(store.database, analytics)
        restore_backup_pair_with_deletion_barriers(
            canonical, root / "canonical.sqlite3", projections_backup=analytics,
            projections_destination=root / "analytics.sqlite3", now=fixture.clock.now)
        repositories = create_canonical_repositories("sqlite", canonical_path=root / "canonical.sqlite3")
        fixture = SimpleNamespace(
            repositories=repositories, source=HistoryAnalyticsSource(repositories.history),
            stores=SimpleNamespace(database=SimpleNamespace(path=root / "analytics.sqlite3")),
            clock=fixture.clock, pipeline=fixture.pipeline)
    else:
        with store.database.transaction() as db:
            db.execute("UPDATE projection_generations SET startup_receipt=? WHERE status='active'",
                       (None if reason == "missing" else bytes(40),))
    from app.persistence.database import _TrackedConnection

    execute = _TrackedConnection.execute
    statements = []

    def observe(db, sql, *args, **kwargs):
        if any(name in sql for name in ("selected_analysis_", "analysis_lookup", "analysis_mentions")):
            statements.append(" ".join(sql.split()))
        return execute(db, sql, *args, **kwargs)

    decode = Mock(wraps=verification.fact_values)
    monkeypatch.setattr(verification, "fact_values", decode)
    for count in (9, 0):
        with monkeypatch.context() as patch:
            statements.clear()
            patch.setattr(_TrackedConnection, "execute", observe)
            reopened, observed = _restart(fixture, patch)
            try:
                assert observed.call_count == int(bool(count))
                assert decode.call_count == count
                # One ordered fact stream per conversation supplies both proofs.
                reads = sum("FROM selected_analysis_messages" in sql and "ORDER BY" in sql for sql in statements)
                joins = sum("NOT EXISTS(SELECT 1 FROM selected_analysis_metrics" in sql for sql in statements)
                wide = sum("SELECT * FROM selected_analysis_metrics" in sql and "ORDER BY" in sql for sql in statements)
                dependencies = sum("FROM analysis_lookup" in sql or "FROM analysis_mentions" in sql
                                   for sql in statements)
                assert (reads, joins, wide, dependencies) == ((3, 0, 0, 6) if count else (0, 0, 0, 0))
                with reopened.database.read() as db:
                    assert db.execute("SELECT count(*) FROM projection_generations WHERE status='active'").fetchone()[0] == 1
            finally:
                reopened.close()
                decode.reset_mock()


def test_validation_releases_writer_while_deriving_facts(fixture, monkeypatch):
    from app.analytics import sqlite_projection_store as storage
    original = storage.recompute_generation
    probes = []

    def observe(*args, **kwargs):
        with fixture.stores.database.read() as other:
            other.execute("PRAGMA busy_timeout=0")
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
            probes.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(storage, "recompute_generation", observe)
    fixture.pipeline.build_candidate(ACCOUNT)
    assert probes == [True]


def test_publication_keeps_algorithm_reads_off_the_writer(fixture, monkeypatch):
    from app.analytics.opaque_refs import account_ref
    from app.models.analytics import GraphAlgorithmBounds
    from tests.continuous_analytics_fixture import NOW

    fixture.pipeline.project_account(ACCOUNT)
    from app.persistence.database import _TrackedConnection

    graph = fixture.stores.graph
    partition = account_ref(ACCOUNT)
    bounds = GraphAlgorithmBounds(account_ref=partition, start_time=NOW-timedelta(days=10), end_time=NOW,
                                  max_hops=2, include_timeless=True, max_nodes=200, max_edges=500, wall_clock_ms=10000)
    execute = _TrackedConnection.execute
    writes = []

    def read(stage, seed):
        def observe(db, sql, *args, **kwargs):
            if sql.strip().upper().startswith(("BEGIN IMMEDIATE", "UPDATE ", "INSERT ", "DELETE ")):
                writes.append((stage, sql.strip().split()[0]))
            return execute(db, sql, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(_TrackedConnection, "execute", observe)
            assert graph.compute_centrality(partition, algorithm="degree", bounds=bounds, seed=seed).values
            assert graph.detect_communities(partition, algorithm="connected_components", bounds=bounds,
                                            seed=seed).node_count

    from app.analytics import graph_analysis_reuse
    build = graph_analysis_reuse.build_from_parent
    stages = []

    def during_build(*args, **kwargs):
        stages.append("building")
        read("building", 21)
        return build(*args, **kwargs)

    monkeypatch.setattr(graph_analysis_reuse, "build_from_parent", during_build)
    candidate = fixture.pipeline.build_candidate(ACCOUNT, force=True)
    try:
        read("validated", 22)
    finally:
        fixture.pipeline.discard_candidate(candidate)
    read("idle", 23)
    assert stages == ["building"]
    assert writes == []


@pytest.mark.parametrize("fault", ["input_digest", "evidence_count", "locator"])
def test_full_and_transition_reject_damaged_retained_inputs(fixture, monkeypatch, fault):
    from app.analytics import graph_analysis_versions as rows
    from app.analytics import sqlite_projection_store as storage
    from tests.continuous_analytics_fixture import insert_message

    f = fixture
    f.pipeline.project_account(ACCOUNT)
    active = f.stores.database.active_generation(ACCOUNT).generation_id
    with f.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "new-tail", f.clock.now, 8)
        advance(db)
    read, verify = rows.read_conversation, storage.recompute_generation
    checked = []

    def damaged(*args, **kwargs):
        old = read(*args, **kwargs)
        if old.chat != "chat-0":
            return old
        (first, digest), *rest = old.rows
        if fault == "input_digest":
            assert digest != bytes(32)
            return replace(old, rows=((first, bytes(32)), *rest))
        if fault == "locator":
            old.sources[0][3][2] += 100
        else:
            first.enrichment.sentiment.evidence_count += 1
        return old

    def compare(db, generation, **options):
        assert content_stamp(db)
        checked.append("transition" if options.get("analysis_parent") else "full")
        return verify(db, generation, **options)

    monkeypatch.setattr(rows, "read_conversation", damaged)
    monkeypatch.setattr(storage, "recompute_generation", compare)
    with pytest.raises(ValueError, match="analysis_(selection|generation)_digest_invalid"):
        f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
    assert checked == ["transition", "full"]
    assert f.stores.database.active_generation(ACCOUNT).generation_id == active


def test_direction_edit_with_identical_links_uses_transition(fixture, monkeypatch):
    from app.analytics import sqlite_projection_store as storage
    from tests.test_append_materialization_work import _assert_canonical, _assert_bindings

    f = fixture
    with f.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET direction='outbound' WHERE message_id='m-0-0'")
        advance(db)
    f.pipeline.project_account(ACCOUNT)
    with f.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET direction='inbound', winning_source_seq=9 WHERE message_id='m-0-1'")
        advance(db)
    observe = Mock(wraps=storage.recompute_generation)
    monkeypatch.setattr(storage, "recompute_generation", observe)
    f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
    assert [bool(call.kwargs.get("analysis_parent")) for call in observe.call_args_list] == [True]
    _assert_canonical(f, f.stores.projections.get_artifact(ACCOUNT))
    _assert_bindings(f)


def test_consecutive_minutes_cannot_share_one_row(tmp_path, analytics_schema, monkeypatch):
    from app.analytics import sqlite_projection_store as storage
    from tests.continuous_analytics_fixture import insert_message

    f = make_fixture(tmp_path, conversations=1, messages=64, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "extra", f.clock.now - timedelta(days=8) + timedelta(minutes=64), 64)
            advance(db)
        original = storage.recompute_generation
        checked = []

        def investigate(db, generation, **options):
            parent = options.get("analysis_parent")
            if parent:
                db.execute("SAVEPOINT damage")
                try:
                    rows = db.execute("""SELECT minute,bucket FROM selected_analysis_minutes
                        WHERE generation_id=? ORDER BY minute""", (generation,)).fetchall()
                    assert len(rows) == 65
                    (first, left), (_, right) = rows[-2:]
                    db.execute("DROP TRIGGER analysis_minutes_immutable")
                    db.execute("DROP TRIGGER analysis_minutes_delete_guard")
                    assert db.execute("UPDATE analysis_minutes SET bucket=? WHERE minute=? AND valid_to IS NULL",
                                      (left + "," + right, first)).rowcount == 1
                    assert db.execute("DELETE FROM analysis_minutes WHERE valid_from=valid_to").rowcount == 1
                    for proof in (parent, None):
                        with pytest.raises(ValueError, match="analysis_summary_invalid"):
                            original(db, generation, **dict(options, analysis_parent=proof))
                        checked.append(bool(proof))
                finally:
                    db.execute("ROLLBACK TO damage")
                    db.execute("RELEASE damage")
            return original(db, generation, **options)

        monkeypatch.setattr(storage, "recompute_generation", investigate)
        f.pipeline.project_account(ACCOUNT)
        assert checked == [True, False]
    finally:
        cleanup(f)


@pytest.mark.parametrize("extra", [
    0,
    pytest.param(64, marks=[pytest.mark.slow, pytest.mark.ci_tier("scale")]),
])
def test_full_and_transition_reject_the_same_damaged_selection(fixture, monkeypatch, extra):
    """Check both readers inside the same rollback-only fault injection."""
    from app.analytics import sqlite_projection_store as storage
    from tests.continuous_analytics_fixture import insert_message, cold_equal
    f = fixture
    if extra:
        from datetime import timedelta

        with f.repositories.database.transaction() as db:
            for i in range(extra):
                insert_message(db, "chat-0", f"extra-{i}", f.clock.now - timedelta(seconds=extra-i), i+1)
            advance(db)
    f.pipeline.project_account(ACCOUNT)
    with f.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "reply", f.clock.now, 21)
        advance(db)

    original = storage.recompute_generation
    checked = []

    def investigate(db, generation, **options):
        parent = options.get("analysis_parent")
        if not parent:
            return original(db, generation, **options)
        seq = db.execute("SELECT seq FROM analysis_publications WHERE generation_id=?", (generation,)).fetchone()[0]
        private = f" WHERE valid_from={seq} AND valid_to={seq}"
        owner = " WHERE generation_id=(SELECT generation_id FROM analysis_publications WHERE seq=%d)" % seq
        fact = " WHERE fact_id IN (SELECT row_id FROM analysis_messages" + private + ")"
        message = "UPDATE analysis_messages SET "
        metric = "UPDATE analysis_metrics SET "
        link = "UPDATE analysis_relationships SET "
        doc = "UPDATE analytics_projections SET document_json=json_set(document_json,"
        faults = [
            ("projection_document_update_blocked", doc + "'$.source_revision',0)" + owner),
            ("projection_document_update_blocked", doc + "'$.creator_metrics.message_count',1)" + owner),
            ("projection_document_update_blocked", doc + "'$.analyzers[0].mean_confidence',0.123456)" + owner),
            ("graph_stats_update_blocked", "UPDATE graph_partition_stats SET node_count=node_count+1" + owner),
            ("analysis_publications_seal", "UPDATE analysis_publications SET retention_cutoff='2000-01-01T00:00:00.000000Z'" + owner),
            ("analysis_publications_seal", "UPDATE analysis_publications SET basis=0" + owner),
            ("analysis_messages_immutable", message + "sent_at=(SELECT retention_cutoff FROM analysis_publications"
             + owner + ")" + private),
            ("analysis_messages_immutable", message + "skipped=-1" + private),
            ("analysis_messages_immutable", message + "stream_epoch=stream_epoch+1" + private),
            ("analysis_messages_immutable", message + "source_seq=source_seq+1" + private),
            ("analysis_messages_immutable", message + """message_ref=(SELECT old.message_ref
                FROM analysis_messages old WHERE old.valid_to IS NULL
                AND old.conversation_ref=analysis_messages.conversation_ref LIMIT 1)""" + private),
            ("analysis_messages_immutable", message + "sentiment_score=x'7FF8000000000000'" + private),
            ("analysis_messages_immutable", message + "input_digest=zeroblob(32)" + private),
            ("analysis_messages_immutable", message + "character_count=character_count+1" + private),
            ("analysis_mentions_immutable", "UPDATE analysis_mentions SET confidence=zeroblob(8)" + fact),
            ("analysis_lookup_immutable", "UPDATE analysis_lookup SET prefix=zeroblob(8)" + fact),
            ("analysis_relationships_immutable", link + "elapsed=elapsed+1" + private + " AND kind=0"),
            ("analysis_relationships_immutable", link + "predecessor=zeroblob(32)" + private + " AND kind=1"),
            ("analysis_metrics_immutable", metric + "participant_prefix=zeroblob(8)" + private),
            ("analysis_summary_immutable", metric + "summary='[]'" + private),
            ("analysis_metrics_immutable", metric + "response_ticks='0'" + private),
            ("analysis_metrics_immutable", metric + "metrics=json_set(metrics,'$.turn_count',1)" + private),
            ("analysis_metrics_immutable", metric + "metrics=json_set(metrics,'$.maximum_silence_seconds',0)" + private),
            ("analysis_metrics_immutable", metric + "metrics=json_set(metrics,'$.median_response_seconds',0)" + private),
            ("analysis_ranks_immutable", "UPDATE analysis_ranks SET samples=samples+1" + private),
            (None, "INSERT INTO analysis_lookup SELECT row_id,1,999,zeroblob(8) FROM analysis_messages" + private),
            (None, f"INSERT INTO analysis_closures VALUES ({seq},'messages',-1)"),
        ]
        for family in ("messages", "relationships", "metrics", "ranks"):
            table = "analysis_" + family
            columns = [r[1] for r in db.execute(f"PRAGMA table_info({table})")][1:]
            fields = ",".join(columns)
            faults.append((None, f"INSERT INTO {table} ({fields}) SELECT {fields} FROM {table}" + private + " LIMIT 1"))
            if family != "metrics":
                orphan = ",".join("zeroblob(32)" if name == "conversation_ref" else name for name in columns)
                faults.append((None, f"INSERT INTO {table} ({fields}) SELECT {orphan} FROM {table}" + private + " LIMIT 1"))
        if extra:
            faults.extend([
                ("analysis_minutes_immutable", "UPDATE analysis_minutes SET bucket=bucket||' '" + private),
                ("analysis_minutes_immutable", "UPDATE analysis_minutes SET minute='2001-01-01T10:00'" + private),
                ("analysis_minutes_delete_guard", "DELETE FROM analysis_minutes" + private),
                (None, "INSERT INTO analysis_minutes SELECT creator_account_id,zeroblob(32),minute,"
                 "valid_from,valid_to,bucket FROM analysis_minutes" + private),
            ])
        for trigger, sql in faults:
            db.execute("SAVEPOINT damage")
            try:
                if trigger:
                    with pytest.raises(sqlite3.IntegrityError):
                        db.execute(sql)
                    db.execute("DROP TRIGGER " + trigger)
                    assert content_stamp(db) is None
                assert db.execute(sql).rowcount > 0, sql
                for proof in (None, parent):
                    with pytest.raises(ValueError):
                        original(db, generation, **dict(options, analysis_parent=proof))
            finally:
                db.execute("ROLLBACK TO damage")
                db.execute("RELEASE damage")
        for family in ("messages", "relationships", "metrics", "ranks"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"DELETE FROM analysis_{family} WHERE valid_to IS NULL")
        for table in ("analysis_concepts", "analysis_mentions", "analysis_lookup"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"DELETE FROM {table}")
        checked.append(len(faults))
        return original(db, generation, **options)

    monkeypatch.setattr(storage, "recompute_generation", investigate)
    result = f.pipeline.project_account(ACCOUNT)
    assert checked == [38 if extra else 34]
    cold_equal(f, result.artifact)


@pytest.mark.parametrize("kind", [0, 1])
def test_transition_rederives_relationship_routes(fixture, monkeypatch, kind):
    from app.analytics import graph_analysis_versions as versions
    from tests.continuous_analytics_fixture import insert_message

    fixture.pipeline.project_account(ACCOUNT)
    with fixture.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "latest", fixture.clock.now, 21)
        advance(db)
    relationship = versions.relationship

    def misroute(*args):
        row = relationship(*args)
        return (*row[:-1], bytes(8)) if row[1] == kind else row

    monkeypatch.setattr(versions, "relationship", misroute)
    with pytest.raises(ValueError, match="analysis_(adjacency|timeline)_invalid"):
        fixture.pipeline.build_candidate(ACCOUNT)


def test_summary_collects_conversation_fields_in_two_passes(fixture):
    from app.services.insights_service import _analytics_update_from_projection

    class CountedMetrics(list):
        passes = 0

        def __iter__(self):
            self.passes += 1
            return super().__iter__()

    projection = fixture.pipeline.project_account(ACCOUNT).artifact.projection
    expected = _analytics_update_from_projection(projection, None, None)
    metrics = CountedMetrics(projection.conversation_metrics)
    assert metrics
    counted = projection.model_copy(update={"conversation_metrics": metrics})
    assert _analytics_update_from_projection(counted, None, None) == expected
    assert metrics.passes <= 2


@pytest.mark.parametrize("baseline", [False, True])
def test_summary_uses_verified_buckets_during_staging_and_after_activation(fixture, monkeypatch, baseline):
    from app.analytics import graph_analysis_verification, metrics
    from app.analytics import sqlite_projection_store as storage
    from app.analytics import graph_analysis_facts as facts
    from app.analytics.opaque_refs import conversation_ref
    from app.models.analytics import AnalysisMode, CalibrationStatus
    from app.services import insights_service as insights
    from tests.continuous_analytics_fixture import insert_message
    f = fixture
    original = metrics.build_conversation_metrics_from_bound_values

    def calibrated(*args, **kwargs):
        metric = original(*args, **kwargs)
        if baseline and metric.conversation_ref == conversation_ref(ACCOUNT, "chat-1"):
            return metric
        return metric.model_copy(update={"provenance": metric.provenance.model_copy(update={
            "mode": AnalysisMode.MODEL, "calibration_status": CalibrationStatus.CALIBRATED})})

    for module in (metrics, graph_analysis_verification):
        monkeypatch.setattr(module, "build_conversation_metrics_from_bound_values", calibrated)
    prior = f.pipeline.project_account(ACCOUNT).artifact.projection
    with f.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "new", f.clock.now, 21)
        advance(db)
    staged = f.pipeline.build_candidate(ACCOUNT)

    def verify(expected):
        flags = [m.provenance.mode == "model" and m.provenance.calibration_status == "calibrated"
                 for m in expected.conversation_metrics]
        assert len(flags) == 3 and flags.count(False) == int(baseline)
        with monkeypatch.context() as scoped:
            def unexpected(*args, **kwargs):
                pytest.fail("summary decoded history")
            scoped.setattr(storage, "recompute_generation", unexpected)
            scoped.setattr(storage, "_materialize_verified_projection", unexpected)
            scoped.setattr(facts, "fact_values", unexpected)
            for start, end in [(None, None), (prior.creator_metrics.active_from, prior.creator_metrics.active_from),
                               (f.clock.now, None), (None, prior.creator_metrics.active_from + timedelta(minutes=1))]:
                response = insights._read_published(f, ACCOUNT,
                    lambda p, totals: insights._analytics_update_from_projection(p, start, end, totals), summary=True)
                assert not {"message_enrichments", "conversation_metrics", "priorityScores",
                            "unreadCounts"}.intersection(response.model_dump())
                assert response.all_conversations_model is not baseline
                assert response.model_dump_json() == insights._analytics_update_from_projection(
                    expected, start, end).model_dump_json()

    verify(prior)
    f.pipeline.publish_candidate(staged)
    verify(f.stores.projections.get_artifact(ACCOUNT).projection)


@pytest.mark.parametrize("table,trigger,change", [
    ("analysis_metrics", "analysis_summary_immutable", "summary='[]'"),
    ("analysis_metrics", "analysis_metrics_immutable", "input_digest=zeroblob(32)"),
    ("analysis_messages", "analysis_messages_immutable", "sentiment_evidence_count=sentiment_evidence_count+1"),
    ("analysis_messages", "analysis_messages_immutable", "character_count=character_count+1"),
])
def test_summary_refuses_damaged_active_input(fixture, monkeypatch, table, trigger, change):
    from app.analytics.errors import ProjectionUnavailable
    from tests.continuous_analytics_fixture import insert_message
    f = fixture
    store = f.stores.projections
    f.pipeline.project_account(ACCOUNT)
    with f.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "new", f.clock.now, 21)
        advance(db)
    staged = f.pipeline.build_candidate(ACCOUNT)
    with store.database.transaction() as db:
        sql = f"UPDATE {table} SET {change} WHERE valid_to IS NULL"
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(sql)
        definition = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (trigger,)).fetchone()[0]
        db.execute("DROP TRIGGER " + trigger)
        assert db.execute(sql).rowcount > 0
        db.execute(definition)
    with pytest.raises(ProjectionUnavailable):
        store.published_read(ACCOUNT, lambda p: p, summary=True)
    with pytest.raises((ProjectionValidationError, ValueError)):
        f.pipeline.publish_candidate(staged)
    store.close()
    reopened, observed = _restart(f, monkeypatch)
    try:
        assert observed.called
        assert reopened.get(ACCOUNT) is None
    finally:
        reopened.close()


def test_summary_rounds_exact_values_once(fixture):
    from app.analytics.summary_buckets import exact, rounded
    from app.services.insights_service import _analytics_update_from_projection
    from tests.continuous_analytics_fixture import insert_message

    scores = [1., 1., .2, .777778]
    assert rounded(sum(map(exact, scores)), 4) == .744444
    assert rounded(1 + 1 + 33 + 85, 4 * 60_000_000) == 0.
    f = fixture
    with f.repositories.database.transaction() as db:
        for i, ticks in enumerate((1, 1, 33, 85)):
            start = f.clock.now - timedelta(seconds=20-i, microseconds=500000)
            insert_message(db, "chat-0", f"start-{i}", start, 2*i)
            insert_message(db, "chat-0", f"end-{i}", start+timedelta(microseconds=ticks), 2*i+1)
        advance(db)
    full = f.pipeline.project_account(ACCOUNT).artifact.projection
    for millis in (22000, 20500, 19000):
        bounds = f.clock.now - timedelta(milliseconds=millis), f.clock.now - timedelta(seconds=17)
        expected = _analytics_update_from_projection(full, *bounds)
        result = f.stores.projections.published_read(ACCOUNT,
            lambda p, totals: _analytics_update_from_projection(p, *bounds, totals), summary=True)
        assert result == expected
        if millis == 22000:
            assert result.response_time_metrics.average_handling_time_minutes == 0.


def _summary_counts(store):
    from app.services.insights_service import _analytics_update_from_projection

    def consume(projection, totals):
        answer = _analytics_update_from_projection(projection, None, None, totals)
        return answer.creator_metrics.message_count, answer.sentiment_trend.range_provenance.sample_count

    return store.published_read(ACCOUNT, consume, summary=True)


@pytest.mark.parametrize("stage", ["verification", "activation"])
def test_summary_rejects_reused_sequence(fixture, monkeypatch, stage):
    from app.analytics import graph_analysis_delta as delta, sqlite_projection_store as storage
    from app.persistence.database import _TrackedConnection
    from tests.continuous_analytics_fixture import insert_message

    f = fixture
    store = f.stores.projections
    f.pipeline.project_account(ACCOUNT)
    with f.repositories.database.transaction() as db:
        for i in range(3):
            insert_message(db, f"chat-{i}", f"extra-{i}", f.clock.now - timedelta(seconds=2), 17)
        advance(db)
    # Product collection preserves the parent proof needed for the transition.
    store.rollback_retention = 0
    f.pipeline.project_account(ACCOUNT)
    with store.database.read() as db:
        assert [row[0] for row in db.execute("SELECT seq FROM analysis_publications")] == [2]
    with f.repositories.database.transaction() as db:
        db.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,
            platform_user_id,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
            VALUES (?,'fourth','full','other-fan','chat-hash',1,1,0,?)""", (ACCOUNT, f.clock.now.isoformat()))
        insert_message(db, "fourth", "new", f.clock.now, 18)
        advance(db)

    execute = _TrackedConnection.execute

    def reuse(db, sql, *args, **kwargs):
        if sql.startswith("INSERT INTO analysis_publications("):
            sql = sql.replace("analysis_publications(", "analysis_publications(seq,").replace("VALUES (", "VALUES (1,")
        return execute(db, sql, *args, **kwargs)

    recompute = storage.recompute_generation
    checked = []

    def paired(db, generation, **options):
        parent = options.get("analysis_parent")
        if parent:
            assert tuple(db.execute("SELECT seq,basis FROM analysis_publications WHERE published=0").fetchone()) == (1, 2)
            for proof in (None, parent):
                with pytest.raises(ValueError, match="analysis_sequence_invalid"):
                    recompute(db, generation, **dict(options, analysis_parent=proof))
                checked.append(proof is not None)
        return recompute(db, generation, **options)

    with monkeypatch.context() as fault:
        fault.setattr(_TrackedConnection, "execute", reuse)
        if stage == "verification":
            fault.setattr(storage, "recompute_generation", paired)
            with pytest.raises(ValueError, match="analysis_sequence_invalid"):
                f.pipeline.build_candidate(ACCOUNT)
            assert checked == [False, True]
        else:
            # Isolate the activation guard by admitting the bad number during staging.
            require = delta.require
            fault.setattr(delta, "require", lambda ok, reason: require(ok or reason == "analysis_sequence_invalid", reason))
            candidate = f.pipeline.build_candidate(ACCOUNT)
    if stage == "activation":
        assert _summary_counts(store) == (12, 12)
        with pytest.raises(sqlite3.IntegrityError, match="analysis_sequence_invalid"):
            f.pipeline.publish_candidate(candidate)
    assert _summary_counts(store) == (12, 12)
    store.close()
    reopened, _ = _restart(f, monkeypatch)
    try:
        # The previous summary was readable during the build. Its selection
        # is missing the fourth conversation on this independent start.
        assert reopened.get(ACCOUNT) is None
    finally:
        reopened.close()


@pytest.mark.parametrize("failures", [1, 2])
def test_summary_survives_startup_receipt_failure(fixture, failures, monkeypatch):
    from app.analytics.sqlite_projection_store import SQLiteAnalyticsProjectionStore as Store

    f = fixture
    f.pipeline.project_account(ACCOUNT)
    f.stores.projections.close()
    with f.stores.database.transaction() as db:
        db.execute("UPDATE projection_generations SET startup_receipt=NULL WHERE status='active'")
    save = Store._save_startup_receipt
    attempts = []

    def busy(self, *args):
        attempts.append(True)
        if len(attempts) <= failures:
            raise sqlite3.OperationalError("busy")
        save(self, *args)

    with monkeypatch.context() as startup:
        startup.setattr(Store, "_save_startup_receipt", busy)
        reopened, checked = _restart(f, startup)
        try:
            assert checked.call_count == 1
            with reopened.database.transaction() as writer:
                with monkeypatch.context() as read:
                    read.setattr(reopened.database, "transaction", lambda: pytest.fail("read tried to write"))
                    for _ in range(2):
                        assert _summary_counts(reopened) == (9, 9)
                saved = writer.execute("SELECT startup_receipt FROM projection_generations WHERE status='active'").fetchone()[0]
                assert bool(saved) == (failures == 1)
            assert checked.call_count == 1 and len(attempts) == 2
        finally:
            reopened.close()
    again, checked = _restart(f, monkeypatch)
    try:
        assert checked.call_count == int(failures == 2)
        assert _summary_counts(again) == (9, 9)
    finally:
        again.close()


def test_builder_reads_only_changed_inputs(fixture, monkeypatch):
    from app.analytics import graph_analysis_facts as facts, graph_analysis_versions as versions
    from app.analytics import query_facts, sqlite_projection_store as storage
    from tests.continuous_analytics_fixture import cold_equal, insert_message

    f = fixture
    f.pipeline.project_account(ACCOUNT)
    with f.repositories.database.transaction() as db:
        insert_message(db, "chat-1", "delta", f.clock.now, 58)
        advance(db)
    old = versions.read_conversation
    reads = []
    queries = []
    original = query_facts.capture_questions
    scanned = Mock(wraps=versions.message_rows)
    monkeypatch.setattr(versions, "message_rows", scanned)

    def load(*args, **kwargs):
        result = old(*args, **kwargs)
        reads.append(result.chat)
        return result

    def capture(*args, **kwargs):
        queries.append(args[2])
        return original(*args, **kwargs)

    monkeypatch.setattr(versions, "read_conversation", load)
    monkeypatch.setattr(query_facts, "capture_questions", capture)
    bounded = Mock(wraps=facts._bounded_candidate_graph)
    monkeypatch.setattr(facts, "_bounded_candidate_graph", bounded)
    verify = Mock(wraps=storage.recompute_generation)
    monkeypatch.setattr(storage, "recompute_generation", verify)
    f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
    assert set(reads) <= {"chat-1"} and set(queries) <= {"chat-1"}
    assert not bounded.called
    assert not queries and not scanned.called
    assert verify.call_count == 1 and verify.call_args.kwargs.get("analysis_parent")
    cold_equal(f, f.stores.projections.get_artifact(ACCOUNT))


def test_first_write_restores_parent_from_startup_selection(fixture, monkeypatch):
    from app.analytics import graph_analysis_verification as verifier
    from tests.continuous_analytics_fixture import insert_message

    f = fixture
    pipeline = f.pipeline
    pipeline.project_account(ACCOUNT)
    pipeline.close_projection_storage()
    reopened, observed = _restart(f, monkeypatch)
    try:
        observed.assert_not_called()
        pipeline.projections = reopened
        pipeline.graph = reopened.graph
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-1", "restart-tail", f.clock.now, 58)
            advance(db)
        full = Mock(wraps=verifier._verify_rows)
        monkeypatch.setattr(verifier, "_verify_rows", full)
        pipeline.publish_candidate(pipeline.build_candidate(ACCOUNT))
        assert not full.called
        assert observed.call_count == 1 and observed.call_args.kwargs.get("analysis_parent")
    finally:
        reopened.close()


@pytest.mark.parametrize("fault", ["component", "selection", "account", "metric"])
def test_carried_conversation_is_independently_verified(fixture, monkeypatch, fault):
    from app.analytics import graph_analysis_reuse as reuse, sqlite_projection_store as storage
    from tests.continuous_analytics_fixture import insert_message

    f = fixture
    f.pipeline.project_account(ACCOUNT)
    with f.repositories.database.transaction() as db:
        insert_message(db, "chat-1", "extra", f.clock.now, 28)
        advance(db)
    original, verify = reuse.build_from_parent, storage.recompute_generation

    def corrupt(*args):
        result = original(*args)
        plan = result[-1]
        if fault == "metric":
            result[2][0].unread_count += 1
        elif fault == "component":
            ref, count, _ = plan.components[0]
            plan.components[0] = ref, count, "0" * 64
        elif fault == "selection":
            plan.fingerprint.update(b"extra")
        else:
            plan.creator = plan.creator.model_copy(update={"participant_count": 123})
        return result

    checked = []

    def observe(*args, **kwargs):
        checked.append(bool(kwargs.get("analysis_parent")))
        return verify(*args, **kwargs)

    monkeypatch.setattr(reuse, "build_from_parent", corrupt)
    monkeypatch.setattr(storage, "recompute_generation", observe)
    with pytest.raises(ValueError, match="analysis_(selection_digest|generation_digest|creator_metrics)_invalid"):
        f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
    assert checked == [True, False]
    assert f.stores.database.active_generation(ACCOUNT).canonical_revision == 1
