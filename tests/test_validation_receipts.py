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
def fixture(tmp_path):
    value = make_fixture(tmp_path)

    yield value
    cleanup(value)


def observed_validation(fixture, monkeypatch):
    store = fixture.stores.projections
    observed = Mock(wraps=store._validate_persisted_generation)
    monkeypatch.setattr(store, '_validate_persisted_generation', observed)
    return observed


def test_unchanged_candidate_uses_full_staging_check_once(fixture, monkeypatch):
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    assert candidate.staged_generation_id in fixture.stores.projections._validation_receipts.entries
    observed = observed_validation(fixture, monkeypatch)
    result = fixture.pipeline.publish_candidate(candidate)
    assert result.changed
    observed.assert_not_called()
    assert not fixture.stores.projections._validation_receipts.entries
    assert len(result.artifact.projection.message_enrichments) == 9


def test_publication_refresh_reuses_verified_source_after_cache_expiry(fixture, monkeypatch):
    from app.analytics import source_snapshot

    now = [0]
    monkeypatch.setattr(fixture.source._identity_cache, '_clock', lambda: now[0])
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
                    WHERE block_id IN (SELECT block_id FROM generation_analysis_blocks WHERE generation_id=?)''',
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
        assert len(names) == 39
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
                        WHERE block_id=(SELECT min(block_id) FROM analysis_messages) AND slot=0"""
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(update)
            before = content_stamp(db)
            guards = ['analysis_messages_immutable']
            if fault == 'recreated':
                guards.append('generation_content_analysis_messages_insert')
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


def test_fact_page_damage_refuses_startup(fixture, monkeypatch):
    from app.analytics.errors import ProjectionStorageUnavailable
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
    check = Mock(wraps=MigrationRunner._validate_database)
    monkeypatch.setattr(MigrationRunner, '_validate_database', staticmethod(check))
    with pytest.raises(ProjectionStorageUnavailable):
        _restart(fixture, monkeypatch)
    check.assert_called_once()
    assert not list(path.parent.glob('*.quarantine*'))
