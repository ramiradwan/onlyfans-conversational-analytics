"""Check changes to live rows against fresh whole-account analysis."""

from datetime import timedelta

import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.identity import canonical_identity
from app.analytics.message_analysis.read import MessageAnalysisUnavailable
from app.analytics.message_analysis.rows import MessageAnalyzer
from app.analytics.opaque_refs import account_ref
from app.services import insights_service
from tests.continuous_analytics_fixture import (
    ACCOUNT, NOW, advance, check_summary, cleanup, insert_message, make_fixture,
)

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.fixture
def ready(tmp_path, analytics_schema):
    fixture = make_fixture(tmp_path, schema=analytics_schema)
    yield fixture
    cleanup(fixture)


@pytest.fixture
def analyzed(monkeypatch):
    calls = []
    analyze = MessageAnalyzer.__call__

    def observe(self, account, message):
        calls.append((account, message["message_id"]))
        return analyze(self, account, message)

    monkeypatch.setattr(MessageAnalyzer, "__call__", observe)
    return calls


def test_identity_matches_the_account_without_materializing_it(ready, monkeypatch):
    expected = canonical_identity(ready.source.account_read_model(ACCOUNT))
    monkeypatch.setattr(HistoryAnalyticsSource, "account_read_model", lambda *_: pytest.fail("whole account"))
    assert ready.source.read_identity(ACCOUNT) == expected
    ready.follow()
    with ready.rows.snapshot(ACCOUNT) as (state, _):
        assert state.source_revision == expected.revision
        assert state.creator_metrics.message_count == 9


def test_saved_metrics_read_only_retained_current_rows(ready, monkeypatch, analyzed):
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda: ready)
    assert insights_service.saved_metrics(ACCOUNT) is None
    projection = check_summary(ready).projection
    assert len(analyzed) == 9
    expected = projection.model_dump(mode="json", include={
        "source_revision", "creator_metrics", "conversation_metrics",
    })
    expected["conversation_metrics"].sort(key=lambda m: m["conversation_ref"])
    assert insights_service.saved_metrics(ACCOUNT) == expected
    assert expected["creator_metrics"]["message_count"] == 9
    assert insights_service.saved_metrics("other-creator") is None
    ready.clock.now += timedelta(days=91)
    assert insights_service.saved_metrics(ACCOUNT) is None
    ready.clock.now = NOW
    with ready.repositories.database.transaction() as db:
        db.execute("DELETE FROM account_messages WHERE message_id='m-0-0'")
        advance(db)
    assert insights_service.saved_metrics(ACCOUNT) is None
    ready.follow()
    assert insights_service.saved_metrics(ACCOUNT)["creator_metrics"]["message_count"] == 8
    assert len(analyzed) == 9


def test_append_analyzes_only_the_new_message(ready, analyzed):
    check_summary(ready)
    assert len(analyzed) == 9
    analyzed.clear()
    with ready.repositories.database.transaction() as db:
        insert_message(db, 'chat-1', 'new', NOW-timedelta(hours=1), 4)
        advance(db)
    check_summary(ready)
    assert analyzed == [(ACCOUNT, 'new')]


@pytest.mark.parametrize("coverage", [False, True])
def test_revision_and_coverage_only_changes_reuse_message_enrichment(ready, analyzed, coverage):
    from tests.analytics_coverage_fixture import seed_coverage

    previous = check_summary(ready).projection.source_revision
    analyzed.clear()
    with ready.repositories.database.transaction() as db:
        if coverage:
            seed_coverage(db, ACCOUNT, ("chat-0", "chat-1", "chat-2"), NOW)
        advance(db)
    assert check_summary(ready).projection.source_revision == previous + 1
    assert not analyzed
    with ready.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='synthetic changed price' WHERE message_id='m-1-1'")
        advance(db)
    check_summary(ready)
    assert analyzed == [(ACCOUNT, 'm-1-1')]


@pytest.mark.parametrize('change', ['edit', 'late', 'direction', 'participant', 'delete', 'conversation', 'implicit_revision'])
def test_changed_and_deleted_sources_converge(ready, change):
    previous = check_summary(ready).projection.source_revision
    with ready.repositories.database.transaction() as db:
        if change in {'edit', 'implicit_revision'}:
            db.execute("UPDATE account_messages SET text='synthetic support issue' WHERE message_id='m-1-1'")
        elif change == 'late':
            insert_message(db, 'chat-1', 'late', NOW-timedelta(days=9), 4)
        elif change == 'direction':
            db.execute("UPDATE account_messages SET direction='outbound' WHERE message_id='m-1-2'")
        elif change == 'participant':
            db.execute("UPDATE account_chats SET platform_user_id='synthetic-other-person' WHERE chat_id='chat-1'")
        elif change == 'delete':
            db.execute("DELETE FROM account_messages WHERE message_id='m-1-1'")
        else:
            db.execute("DELETE FROM account_messages WHERE chat_id='chat-1'")
            db.execute("DELETE FROM account_chats WHERE chat_id='chat-1'")
        if change != 'implicit_revision':
            advance(db)
    with pytest.raises(MessageAnalysisUnavailable, match="behind"), ready.rows.snapshot(ACCOUNT):
        pytest.fail("served older rows")
    result = check_summary(ready)
    assert result.projection.source_revision == previous + 1
    if change == 'conversation':
        assert len(result.projection.conversation_metrics) == 2


def test_identical_native_ids_and_text_do_not_cross_account_cache_boundaries(ready, analyzed):
    ready.follow()
    assert len(analyzed) == 9
    analyzed.clear()
    other = 'synthetic-separate-owner'
    with ready.repositories.database.transaction() as db:
        for table in ('account_heads', 'account_chats', 'account_messages'):
            columns = [str(row[1]) for row in db.execute(f'PRAGMA table_info({table})')]
            selected = ','.join('?' if name == 'creator_account_id' else '"'+name+'"' for name in columns)
            db.execute(f'INSERT INTO {table} SELECT {selected} FROM {table} WHERE creator_account_id=?',
                       (other, ACCOUNT))
    ready.follow()
    assert sorted(analyzed) == [(other, f'm-{chat}-{message}') for chat in range(3) for message in range(3)]
    with ready.rows.snapshot(ACCOUNT) as (first, _), ready.rows.snapshot(other) as (second, _):
        assert second.account_ref == account_ref(other)
        assert first.creator_metrics.message_count == second.creator_metrics.message_count == 9
        assert {m.conversation_ref for m in first.conversation_metrics}.isdisjoint(
            m.conversation_ref for m in second.conversation_metrics
        )


def test_change_during_analysis_is_followed_before_rows_can_answer(ready, monkeypatch):
    from app.analytics.message_analysis.follow import MessageAnalysisWorker

    ready.follow()
    with ready.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='synthetic first edit' WHERE message_id='m-1-1'")
        advance(db)
    write = MessageAnalysisWorker._write

    def concurrent_edit(worker, group):
        with ready.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='synthetic second edit' WHERE message_id='m-1-1'")
            advance(db)
        write(worker, group)
        with pytest.raises(MessageAnalysisUnavailable, match="behind"), ready.rows.snapshot(ACCOUNT):
            pytest.fail("served an intermediate edit")
        monkeypatch.setattr(MessageAnalysisWorker, "_write", write)

    monkeypatch.setattr(MessageAnalysisWorker, "_write", concurrent_edit)
    assert check_summary(ready).projection.source_revision == 3


@pytest.mark.parametrize('in_transaction', [False, True])
def test_borrowed_identity_read_preserves_the_callers_cursor_and_transaction(ready, in_transaction):
    manager = ready.repositories.database.transaction if in_transaction else ready.repositories.database.read
    with manager() as connection:
        cursor = connection.execute('SELECT chat_id FROM account_chats ORDER BY chat_id')
        assert next(cursor)[0] == 'chat-0'
        borrowed = HistoryAnalyticsSource(ready.repositories.history, connection=connection)
        assert borrowed.read_identity(ACCOUNT) == ready.source.read_identity(ACCOUNT)
        assert connection.in_transaction is in_transaction
        assert [row[0] for row in cursor] == ['chat-1', 'chat-2']
