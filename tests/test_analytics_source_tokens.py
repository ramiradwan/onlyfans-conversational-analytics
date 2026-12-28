"""Check exact identity reuse without treating account revision as content identity."""

from unittest.mock import Mock

import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.identity import canonical_identity
from app.persistence.retention import CreatorVaultRetention
from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture, cleanup

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    import app.analytics.source_snapshot as snapshots
    f = make_fixture(tmp_path)
    scan = Mock(wraps=snapshots.scan_identity)
    monkeypatch.setattr(snapshots, 'scan_identity', scan)
    f.scan = scan
    yield f
    cleanup(f)


def test_unchanged_identity_is_reused_but_not_source_records(fixture):
    first = fixture.source.read_identity(ACCOUNT)
    assert fixture.source.read_identity(ACCOUNT) == first
    assert fixture.scan.call_count == 0
    assert first == canonical_identity(fixture.source.account_read_model(ACCOUNT))


@pytest.mark.parametrize('sql', [
    "UPDATE account_messages SET text='Changed' WHERE message_id='m-1-1'",
    "UPDATE account_messages SET direction='outbound' WHERE message_id='m-1-1'",
    "UPDATE account_messages SET sent_at='2026-09-17T12:00:00+00:00' WHERE message_id='m-1-1'",
    "UPDATE account_messages SET sender_platform_user_id='changed' WHERE message_id='m-1-1'",
    "UPDATE account_messages SET winning_source_seq=70 WHERE message_id='m-1-1'",
    "UPDATE account_messages SET is_deleted=1 WHERE message_id='m-1-1'",
    "DELETE FROM account_messages WHERE message_id='m-1-1'",
    "UPDATE account_chats SET platform_user_id='changed' WHERE chat_id='chat-1'",
    "UPDATE account_chats SET display_name='Changed' WHERE chat_id='chat-1'",
    "UPDATE account_chats SET is_deleted=1 WHERE chat_id='chat-1'",
    "UPDATE account_heads SET canonical_revision=canonical_revision+1",
])
def test_source_mutations_change_the_token_in_the_writing_transaction(fixture, sql):
    before = fixture.source.read_identity(ACCOUNT)
    with fixture.repositories.database.transaction() as db:
        token = fixture.source.observed_token_in(db, ACCOUNT)
        db.execute(sql)
        assert fixture.source.observed_token_in(db, ACCOUNT).value != token.value
    actual = fixture.source.read_identity(ACCOUNT)
    assert fixture.scan.call_count == 0
    assert actual != before
    assert actual == canonical_identity(fixture.source.account_read_model(ACCOUNT))


def test_trigger_recheck_does_not_reload_messages(fixture):
    now = [0.0]
    fixture.source._tokens._clock = lambda: now[0]
    first = fixture.source.read_identity(ACCOUNT)
    now[0] = 61.0
    assert fixture.source.read_identity(ACCOUNT) == first
    fixture.scan.assert_not_called()


@pytest.mark.parametrize('kind,target', [('message','m-1-1'), ('conversation','chat-1'), ('participant','synthetic-fan'), ('all',None)])
def test_creator_deletion_invalidates_identity(fixture, kind, target):
    before = fixture.source.read_identity(ACCOUNT)
    retention = CreatorVaultRetention(fixture.repositories.database, clock=lambda: NOW)
    method = getattr(retention, 'delete_' + kind)
    method(ACCOUNT, target) if target else method(ACCOUNT)
    assert fixture.source.read_identity(ACCOUNT) != before
    assert fixture.source.read_identity(ACCOUNT) == canonical_identity(fixture.source.account_read_model(ACCOUNT))
    assert fixture.scan.call_count == 0


def test_rollback_cannot_poison_a_committed_identity(fixture):
    first = fixture.source.read_identity(ACCOUNT)
    with fixture.repositories.database.read() as db:
        db.execute('BEGIN')
        db.execute("UPDATE account_messages SET text='Uncommitted'")
        supplied = HistoryAnalyticsSource(fixture.repositories.history, connection=db)
        assert supplied.read_identity(ACCOUNT) != first
        assert db.in_transaction
        db.rollback()
    assert fixture.source.read_identity(ACCOUNT) == first
    fixture.scan.assert_not_called()


def test_missing_tracking_trigger_disables_reuse(fixture):
    fixture.source.read_identity(ACCOUNT)
    with fixture.repositories.database.transaction() as db:
        db.execute('DROP TRIGGER analytics_source_token_account_messages_update')
        db.execute("UPDATE account_messages SET text='Changed without trigger'")
    from app.analytics.errors import ProjectionUnavailable
    assert fixture.source.read_identity(ACCOUNT) is None
    with pytest.raises(ProjectionUnavailable):
        fixture.source.account_read_model(ACCOUNT)
    with fixture.repositories.database.read_snapshot() as db:
        assert fixture.source.observed_token_in(db, ACCOUNT) is None
    fixture.scan.assert_not_called()


@pytest.mark.parametrize("during", ["read", "between"])
def test_processing_scope_rejects_changes_to_the_source(fixture, during):
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.query_execution import QuestionBudget, QuestionLimits

    def change():
        with fixture.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='Concurrent edit' WHERE message_id='m-1-1'")

    budget = QuestionBudget(QuestionLimits())
    with pytest.raises(ProjectionUnavailable):
        with fixture.source.open_processing_scope(ACCOUNT, budget) as scope:
            with scope.read():
                if during == "read":
                    change()
            if during == "between":
                change()
            else:
                pytest.fail("a stale read reached processing")
    assert fixture.repositories.database.open_connection_count(fixture.repositories.database.path) == 0


def test_same_account_recreation_gets_a_new_token(fixture):
    first = fixture.source.read_identity(ACCOUNT)
    with fixture.repositories.database.transaction() as db:
        db.execute('DELETE FROM account_heads WHERE creator_account_id=?', (ACCOUNT,))
        db.execute('INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,?,?)',
            (ACCOUNT, 1, NOW.isoformat()))
    assert fixture.source.read_identity(ACCOUNT) != first
    fixture.scan.assert_not_called()
