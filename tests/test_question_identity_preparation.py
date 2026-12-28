"""Check bounded live source and acquisition proof reads."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.query_contracts import QuestionPlan
from app.analytics.query_execution import QuestionBudget, QuestionLimits, QuestionLimitExceeded
from app.persistence.database import finish_canonical_change_record
from tests.analytics_coverage_fixture import seed_coverage
from tests.question_scope import FullScanQuestionScope
from tests.test_analytics_evidence import ACCOUNT, NOW, stored  # noqa: F401

pytestmark = [pytest.mark.ci_tier("integration")]

CHATS = ("synthetic-chat-a", "synthetic-chat-b")


def test_proof_reads_only_account_progress(stored):
    from app.analytics.query_canonical import reading
    from app.persistence import sqlite_api

    inputs = {}

    def observe(action, table, column, _db, source):
        if action == sqlite_api.SQLITE_READ and source != "reading_progress":
            inputs.setdefault(table, set()).add(column)
        return 0

    database = stored.database
    with database.transaction() as db:
        seed_coverage(db, ACCOUNT, CHATS, NOW)
        db.execute("INSERT INTO message_catchup(creator_account_id,confirmed_through) VALUES (?,?)",
                   (ACCOUNT, NOW.isoformat()))
    with database.read() as db:
        db.set_authorizer(observe)
        try:
            proof = reading(db, ACCOUNT)
        finally:
            db.set_authorizer(None)
    assert proof.complete and proof.confirmed_through == NOW.isoformat()
    expected = {
        "account_coverage_heads": {"active_generation_id"},
        "reading_progress": {"generation_id", "closed_at", "inventory_ended_at", "total", "complete"},
        "message_catchup": {"confirmed_through"},
    }
    assert {name: columns - {"creator_account_id"} for name, columns in inputs.items()} == expected


def coverage_question(kind):
    return SimpleNamespace(plan=QuestionPlan(question=kind, timezone="UTC",
        start=NOW-timedelta(days=10), end=NOW, cutoff=NOW), cutoff=NOW,
        retention_cutoff_exclusive=NOW-timedelta(days=90), selection_clipped_by_retention=False)


@pytest.mark.parametrize("kind", ["no_later_creator_reply.v1", "pricing_discussions.v1"])
def test_conversation_coverage_is_lazily_charged_to_the_same_budget(stored, kind):
    with stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, CHATS, NOW)
    statements = []
    budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
    with stored.database.read() as db:
        scope = FullScanQuestionScope(db, ACCOUNT, budget)
        scope.connection.set_trace_callback(statements.append)
        rows = scope.conversations(coverage_question(kind), budget)
        assert next(rows).coverage == "complete"
        first_conversation_records = budget.records_examined
        assert len(list(rows)) == 1
    assert sum("JOIN reading_progress" in sql for sql in statements) == 1
    assert sum("FROM account_coverage_heads" in sql and "JOIN reading_progress" not in sql for sql in statements) == 1
    assert sum("FROM coverage_members" in sql for sql in statements) == 2

    statements.clear()
    budget = QuestionBudget(QuestionLimits(max_records=first_conversation_records-1,
                                          wall_clock_ms=30_000))
    with pytest.raises(QuestionLimitExceeded):
        with stored.database.read() as db:
            scope = FullScanQuestionScope(db, ACCOUNT, budget)
            scope.connection.set_trace_callback(statements.append)
            next(scope.conversations(coverage_question(kind), budget))
    assert sum("JOIN reading_progress" in sql for sql in statements) == 1
    assert sum("FROM account_coverage_heads" in sql and "JOIN reading_progress" not in sql for sql in statements) == 1
    assert not any("FROM coverage_members" in sql for sql in statements)


def test_coverage_cache_stays_with_its_scope_and_source_identity(stored):
    with stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, CHATS, NOW)
    question = coverage_question("no_later_creator_reply.v1")
    source = HistoryAnalyticsSource(stored.history)

    def proof():
        budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
        with stored.database.read_snapshot() as db:
            scope = FullScanQuestionScope(db, ACCOUNT, budget)
            return (source.observed_token_in(db, ACCOUNT),
                    {row.coverage for row in scope.conversations(question, budget)})

    original, coverage = proof()
    assert coverage == {"complete"}
    with stored.database.transaction() as db:
        db.execute("UPDATE coverage_members SET history_started_at=NULL WHERE creator_account_id=?", (ACCOUNT,))
        finish_canonical_change_record(db, restored=True)
    refreshed, coverage = proof()
    assert refreshed.revision == original.revision and refreshed != original
    assert coverage == {"partial"}


def test_question_trigger_checks_have_a_fixed_deadline(stored):
    source = HistoryAnalyticsSource(stored.history)
    instant = [0]
    source._tokens._clock = lambda: instant[0]
    with stored.database.read() as db:
        checks = []
        db.set_trace_callback(lambda sql: checks.append(1) if "SELECT name,sql FROM sqlite_master" in sql else None)
        first = source._tokens.token(db, ACCOUNT)
        assert first and len(checks) == 1
        instant[0] = 59
        assert source._tokens.token(db, ACCOUNT) == first
        assert len(checks) == 1
        instant[0] = 60
        assert source._tokens.token(db, ACCOUNT) == first
        assert len(checks) == 2
        db.execute("BEGIN")
        db.execute("DROP TRIGGER analytics_source_token_account_messages_update")
        assert source._tokens.token(db, ACCOUNT) is None
        assert len(checks) == 3
        db.rollback()
        assert source._tokens.token(db, ACCOUNT) == first
        assert len(checks) == 4


@pytest.mark.parametrize("mutation", ["edit", "delete", "schema"])
def test_query_tokens_reflect_committed_changes(stored, mutation):
    source = HistoryAnalyticsSource(stored.history)
    with stored.database.read_snapshot() as db:
        previous = source.observed_token_in(db, ACCOUNT)
        assert previous is not None
        assert source.observed_token_in(db, "another-account") is None
    with stored.database.transaction() as db:
        if mutation == "edit":
            db.execute("UPDATE account_messages SET text='Synthetic edit' WHERE creator_account_id=?", (ACCOUNT,))
        elif mutation == "delete":
            db.execute("DELETE FROM account_messages WHERE creator_account_id=?", (ACCOUNT,))
        else:
            db.execute("DROP TRIGGER analytics_source_token_account_messages_update")
    with stored.database.read_snapshot() as db:
        current = source.observed_token_in(db, ACCOUNT)
        if mutation == "schema":
            assert current is None
        else:
            assert current is not None and current != previous
