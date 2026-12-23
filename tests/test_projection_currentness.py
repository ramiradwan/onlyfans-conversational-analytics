"""Scheduler currentness must remain bound to live source and checked storage."""

from datetime import timedelta
from unittest.mock import Mock

import pytest

from app.analytics.currentness import GenerationCurrentness
from app.analytics.sqlite_projection_store import ProjectionValidationError
from app.persistence import sqlite_api
from tests.continuous_analytics_fixture import ACCOUNT, make_fixture, cleanup

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    value = make_fixture(tmp_path)
    value.pipeline.project_account(ACCOUNT)
    value.reads = Mock(wraps=value.stores.projections._validate_persisted_generation)
    monkeypatch.setattr(value.stores.projections, '_validate_persisted_generation', value.reads)
    yield value
    cleanup(value)


def current(fixture):
    return fixture.pipeline.projection_is_current(ACCOUNT, 1)


@pytest.mark.parametrize('identity_preparation', [True, False])
def test_question_verification_cancels_before_materializing_or_installing_proof(fixture, monkeypatch, identity_preparation):
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.errors import ProjectionBuildCancelled

    store = fixture.stores.projections
    store._startup_projections.clear()
    if not identity_preparation:
        monkeypatch.setattr(fixture.source, 'prepare_question_identity', None)
    cancelled = False
    verify = storage.recompute_generation
    calls = []

    def cancel(*args, **kwargs):
        nonlocal cancelled
        cancelled = True
        calls.append(kwargs['materialize_projection'])
        return verify(*args, **kwargs)

    monkeypatch.setattr(storage, 'recompute_generation', cancel)
    with pytest.raises(ProjectionBuildCancelled):
        fixture.pipeline.prepare_questions(ACCOUNT, 1, cancellation_check=lambda: cancelled)
    assert calls == [False]
    assert not store._currentness.entries
    assert not store._startup_projections


def test_append_reuses_the_predecessor_checked_by_question_preparation(fixture, monkeypatch):
    from app.analytics import sqlite_projection_store as storage
    from tests.continuous_analytics_fixture import NOW, advance, insert_message

    store = fixture.stores.projections
    assert fixture.pipeline.prepare_questions(ACCOUNT, 1)
    predecessor = store.database.active_generation(ACCOUNT).generation_id
    calls = []
    recompute = storage.recompute_generation

    def observe(db, generation, **kwargs):
        if generation == predecessor:
            calls.append(generation)
        return recompute(db, generation, **kwargs)

    monkeypatch.setattr(storage, 'recompute_generation', observe)
    with fixture.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'new-tail', NOW, 2)
        advance(db)
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    assert fixture.pipeline.publish_candidate(candidate).changed
    assert not calls


def test_preparation_does_not_reverify_an_older_active_revision(fixture, monkeypatch):
    from tests.continuous_analytics_fixture import NOW, advance, insert_message

    original = fixture.stores.projections
    activation, path = original.activation, original.database.path
    original.close()
    from app.analytics.factory import create_analytics_stores
    reopened = create_analytics_stores(
        'sqlite', projections_path=path, activation=activation,
        canonical_identity_reader=fixture.source.read_identity, retention_clock=lambda: NOW,
    ).projections
    try:
        verify = Mock(wraps=reopened._validate_persisted_generation)
        monkeypatch.setattr(reopened, '_validate_persisted_generation', verify)
        monkeypatch.setattr(fixture.pipeline, 'projections', reopened)
        with fixture.repositories.database.transaction() as db:
            insert_message(db, 'chat-0', 'new-tail', NOW, 2)
            advance(db)
        assert not fixture.pipeline.prepare_questions(ACCOUNT, 2)
        verify.assert_not_called()
    finally:
        reopened.close()


def test_unchanged_reconciliation_does_not_verify_the_graph_twice(fixture):
    assert current(fixture) and current(fixture)
    assert fixture.reads.call_count == 1


@pytest.mark.parametrize('mutation', ['edit', 'delete', 'revision'])
def test_source_mutations_are_not_hidden_by_a_positive_proof(fixture, mutation):
    assert current(fixture)
    with fixture.repositories.database.transaction() as db:
        if mutation == 'edit':
            db.execute("UPDATE account_messages SET text='Changed synthetic source'")
        elif mutation == 'delete':
            db.execute("DELETE FROM account_messages WHERE message_id='m-0-0'")
        else:
            db.execute('UPDATE account_heads SET canonical_revision=canonical_revision+1')
    assert not current(fixture)


@pytest.mark.parametrize('mutation', ['node', 'document'])
def test_actual_content_tamper_invalidates_a_currentness_proof(fixture, mutation):
    assert current(fixture)
    with fixture.stores.database.transaction() as db:
        if mutation == 'node':
            db.execute('DROP TRIGGER analysis_messages_immutable')
            db.execute("UPDATE analysis_messages SET character_count=character_count+1")
        else:
            db.execute('DROP TRIGGER projection_document_update_blocked')
            db.execute("UPDATE analytics_projections SET document_json=json_set(document_json,'$.creator_metrics.message_count',999)")
    with pytest.raises(ProjectionValidationError):
        current(fixture)


@pytest.mark.parametrize('origin, verifications', [('built', 1), ('started', 0)])
def test_unchanged_analysis_is_not_verified_again_while_the_app_runs(fixture, monkeypatch, origin, verifications):
    from app.analytics import sqlite_projection_store as storage

    verify = Mock(wraps=storage.recompute_generation)
    monkeypatch.setattr(storage, 'recompute_generation', verify)
    store = fixture.stores.projections
    if origin == 'started':
        store.close()
        store = type(store)(
            store.database.path, activation=store.activation, canonical_identity_reader=fixture.source.read_identity,
            clock=lambda: fixture.clock.now,
            startup_pipeline=(fixture.pipeline.pipeline_revision, fixture.pipeline.pipeline_config_digest),
        )
        monkeypatch.setattr(fixture.pipeline, 'projections', store)
    elapsed = [0]
    monkeypatch.setattr(store._currentness, 'clock', lambda: elapsed[0], raising=False)
    try:
        for _ in range(5):
            assert fixture.pipeline.prepare_questions(ACCOUNT, 1)
            elapsed[0] += 3600
        assert verify.call_count == verifications
    finally:
        store.close()


def test_source_expiry_is_checked_on_a_warm_proof(fixture):
    with fixture.stores.database.read() as db:
        first = db.execute('SELECT first_source FROM projection_query_metadata').fetchone()[0]
    from datetime import datetime
    assert current(fixture)
    fixture.clock.now = datetime.fromisoformat(first.replace('Z', '+00:00')) + timedelta(days=90)
    assert not current(fixture)
    assert fixture.reads.call_count == 1


def test_witness_is_checked_even_on_a_warm_proof(fixture, monkeypatch):
    assert current(fixture)
    monkeypatch.setattr(fixture.stores.projections.activation, 'get', lambda generation: None)
    assert not current(fixture)


@pytest.mark.parametrize('change', ['epoch', 'generation', 'changed_stamp', 'missing_stamp', 'restart'])
def test_missing_or_changed_currentness_proof_reverifies_safely(fixture, monkeypatch, change):
    import app.analytics.currentness as module
    assert current(fixture)
    assert fixture.reads.call_count == 1
    if change in ('epoch', 'generation'):
        with fixture.stores.database.transaction() as db:
            db.execute('UPDATE generation_content_epoch SET value=value+1' if change == 'epoch' else
                       "UPDATE projection_generations SET validated_at='2026-09-18T12:00:01.000000Z'")
    elif change == 'restart':
        fixture.stores.projections._currentness = GenerationCurrentness()
    else:
        original = module.content_stamp
        if change == 'changed_stamp':
            monkeypatch.setattr(module, 'content_stamp', lambda db: (*original(db), 'changed'))
        else:
            monkeypatch.setattr(module, 'content_stamp', lambda db: None)
    assert current(fixture)
    assert fixture.reads.call_count == 2
    if change == 'missing_stamp':
        assert current(fixture)
        assert fixture.reads.call_count == 3


def test_pipeline_configuration_and_requested_revision_are_checked(fixture):
    assert current(fixture)
    assert not fixture.pipeline.projection_is_current(ACCOUNT, 99)
    fixture.pipeline.pipeline_config_digest = 'sha256:' + '0'*64
    assert not current(fixture)


def test_currentness_cache_is_bounded_and_does_not_authorize_other_accounts(fixture):
    from app.analytics.currentness import MAX_CURRENTNESS
    assert current(fixture)
    cache = fixture.stores.projections._currentness
    proof = next(iter(cache.entries.values()))
    cache.entries.clear()
    for index in range(MAX_CURRENTNESS + 1):
        cache.entries['synthetic-key-' + str(index)] = proof
    assert fixture.reads.call_count == 1
    assert current(fixture)
    assert fixture.reads.call_count == 2
    assert len(cache.entries) == MAX_CURRENTNESS
    assert not fixture.pipeline.projection_is_current('absent-synthetic-account', 1)


def unnoticed_changes(db, tables):
    """The kinds of change to these tables that neither raise the content epoch nor are refused."""
    triggers = [' '.join(sql.split()) for sql, in db.execute("SELECT sql FROM sqlite_master WHERE type='trigger'")]
    return {
        (table, change) for table in tables for change in ('INSERT', 'UPDATE', 'DELETE')
        if not any(
            sql.endswith(f' AFTER {change} ON {table} BEGIN UPDATE generation_content_epoch '
                         'SET value=value+1 WHERE singleton=1; END')
            or f' BEFORE {change} ON {table} BEGIN SELECT RAISE(ABORT,' in sql
            for sql in triggers
        )
    }


@pytest.mark.parametrize('owned, layout', [(False, 'analysis'), (True, 'graph')])
def test_a_proof_notices_changes_to_every_table_that_the_full_check_reads(tmp_path, monkeypatch, owned, layout):
    from app.analytics import sqlite_projection_store as storage

    f = make_fixture(tmp_path, owned=owned)
    f.pipeline.project_account(ACCOUNT)
    verify, reads = storage.recompute_generation, set()

    def observed(connection, *args, **kwargs):
        def authorize(action, table, *_):
            if action == sqlite_api.SQLITE_READ:
                reads.add(table)
            return sqlite_api.SQLITE_OK

        connection.set_authorizer(authorize)
        try:
            return verify(connection, *args, **kwargs)
        finally:
            connection.set_authorizer(None)

    monkeypatch.setattr(storage, 'recompute_generation', observed)
    try:
        assert current(f)
        with f.stores.database.transaction() as db:
            assert db.execute('SELECT graph_layout FROM projection_generations').fetchone()[0] == layout
            # Views read tables that the authorizer also reports. The stamp holds the schema itself.
            tables = reads & {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert {'analytics_projections', 'graph_owned_nodes', 'projection_generations'} < tables
            # The proof holds the binding of the generation row and compares it on each read.
            tables.remove('projection_generations')
            if 'projection_publication_epochs' in tables:
                # The check only asks whether the epoch of the generation exists, and it can't go away.
                for change in ('DELETE FROM projection_publication_epochs',
                               "UPDATE projection_publication_epochs SET publication_epoch='other'"):
                    with pytest.raises(sqlite_api.IntegrityError, match='projection_epoch_'):
                        db.execute(change)
                tables.remove('projection_publication_epochs')
            assert unnoticed_changes(db, tables) == set()
            db.execute('DROP TRIGGER generation_content_graph_owned_nodes_update')
            assert unnoticed_changes(db, tables) == {('graph_owned_nodes', 'UPDATE')}
    finally:
        cleanup(f)


def test_storage_change_during_validation_does_not_create_a_reusable_proof(fixture, monkeypatch):
    import app.analytics.currentness as module
    original = module.content_stamp
    serial = [0]
    def changing(db):
        serial[0] += 1
        return (*original(db), serial[0])
    monkeypatch.setattr(module, 'content_stamp', changing)
    assert current(fixture)
    assert not fixture.stores.projections._currentness.entries
    assert current(fixture)
    assert fixture.reads.call_count == 2
