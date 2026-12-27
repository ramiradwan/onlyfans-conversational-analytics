"""Check bounded token reads and cancellation during question preparation."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.analytics.errors import ProjectionUnavailable, ProjectionBuildCancelled
from app.analytics.identity import canonical_identity
from app.analytics.query_execution import QuestionBudget, QuestionLimits, QuestionLimitExceeded
from app.analytics.query_contracts import QuestionPlan
from app.analytics.scheduling import InProcessProjectionScheduler
from app.persistence.database import finish_canonical_change_record
from tests.continuous_analytics_fixture import ACCOUNT, NOW, cleanup, make_fixture
from tests.analytics_coverage_fixture import seed_coverage

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.fixture
def source_fixture(tmp_path, monkeypatch):
    import app.analytics.source_snapshot as snapshots
    fixture = make_fixture(tmp_path)
    fixture.now = [0.0]
    fixture.source._tokens._clock = lambda: fixture.now[0]
    fixture.scan = Mock(wraps=snapshots.scan_identity)
    monkeypatch.setattr(snapshots, "scan_identity", fixture.scan)
    yield fixture
    cleanup(fixture)


def bounded_scope(source):
    return source.open_question_scope(ACCOUNT, QuestionBudget(QuestionLimits(max_records=2)))


def test_publication_proof_reads_only_account_progress_and_identity(source_fixture):
    from app.analytics.query_publication import reading
    from app.persistence import sqlite_api

    inputs = {}

    def observe(action, table, column, _db, source):
        if action == sqlite_api.SQLITE_READ and source != "reading_progress":
            inputs.setdefault(table, set()).add(column)
        return 0

    database = source_fixture.repositories.database
    with database.transaction() as db:
        seed_coverage(db, ACCOUNT, [f"chat-{index}" for index in range(3)], NOW)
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
        "account_heads": {"canonical_revision"},
        "analytics_source_tokens": {"token"},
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
def test_conversation_coverage_is_lazily_charged_to_the_same_budget(source_fixture, kind):
    f = source_fixture
    with f.repositories.database.transaction() as db:
        seed_coverage(db, ACCOUNT, [f"chat-{index}" for index in range(3)], NOW)
    f.source.prepare_question_identity(ACCOUNT)
    statements = []
    budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
    with f.source.open_question_scope(ACCOUNT, budget) as scope:
        assert budget.records_examined == 2
        scope.connection.set_trace_callback(statements.append)
        rows = scope.conversations(coverage_question(kind), budget)
        assert next(rows).coverage == "complete"
        first_conversation_records = budget.records_examined
        assert len(list(rows)) == 2
    assert sum("JOIN reading_progress" in sql for sql in statements) == 1
    assert sum("FROM account_coverage_heads" in sql for sql in statements) == 1
    assert sum("FROM coverage_members" in sql for sql in statements) == 3

    statements.clear()
    budget = QuestionBudget(QuestionLimits(max_records=first_conversation_records-1,
                                          wall_clock_ms=30_000))
    with pytest.raises(QuestionLimitExceeded):
        with f.source.open_question_scope(ACCOUNT, budget) as scope:
            assert budget.records_examined == 2
            scope.connection.set_trace_callback(statements.append)
            next(scope.conversations(coverage_question(kind), budget))
    assert sum("JOIN reading_progress" in sql for sql in statements) == 1
    assert sum("FROM account_coverage_heads" in sql for sql in statements) == 1
    assert not any("FROM coverage_members" in sql for sql in statements)


def test_coverage_cache_stays_with_its_scope_and_source_identity(source_fixture):
    f = source_fixture
    with f.repositories.database.transaction() as db:
        seed_coverage(db, ACCOUNT, [f"chat-{index}" for index in range(3)], NOW)
    original = f.source.prepare_question_identity(ACCOUNT)
    question = coverage_question("no_later_creator_reply.v1")
    budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
    with f.source.open_question_scope(ACCOUNT, budget) as scope:
        assert {row.coverage for row in scope.conversations(question, budget)} == {"complete"}
    with f.repositories.database.transaction() as db:
        db.execute("UPDATE coverage_members SET history_started_at=NULL WHERE creator_account_id=?", (ACCOUNT,))
        # Model a restore with different coverage at the same revision.
        finish_canonical_change_record(db, restored=True)
    with bounded_scope(f.source) as scope:
        assert scope.identity != original
    refreshed = f.source.prepare_question_identity(ACCOUNT)
    assert refreshed.revision == original.revision and refreshed != original
    budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
    with f.source.open_question_scope(ACCOUNT, budget) as scope:
        assert {row.coverage for row in scope.conversations(question, budget)} == {"partial"}


@pytest.mark.parametrize("instant", [0, 61])
def test_unprepared_questions_check_live_identity_without_scanning(source_fixture, instant):
    f = source_fixture
    f.now[0] = instant
    with bounded_scope(f.source) as scope:
        assert scope.identity == canonical_identity(f.source.account_read_model(ACCOUNT))
    f.scan.assert_not_called()


def test_saved_question_identity_uses_a_bounded_token_read(source_fixture):
    from app.analytics.errors import CanonicalRevisionChanged
    from app.analytics.query_identity import canonical_question_identity

    budget = QuestionBudget(QuestionLimits(max_records=2))
    expected = source_fixture.source.read_identity(ACCOUNT)
    with source_fixture.repositories.database.read_snapshot() as db:
        assert canonical_question_identity(db, ACCOUNT, expected.revision, budget) == expected
        with pytest.raises(CanonicalRevisionChanged):
            canonical_question_identity(db, ACCOUNT, expected.revision + 1, QuestionBudget(QuestionLimits()))
    assert budget.records_examined == 2


def test_question_trigger_checks_have_a_fixed_deadline(source_fixture):
    source = source_fixture.source
    with source_fixture.repositories.database.read() as db:
        checks = []
        db.set_trace_callback(lambda sql: checks.append(1) if "SELECT name,sql FROM sqlite_master" in sql else None)
        first = source._tokens.token(db, ACCOUNT)
        assert first and len(checks) == 1
        source_fixture.now[0] = 59
        assert source._tokens.token(db, ACCOUNT) == first
        assert len(checks) == 1
        source_fixture.now[0] = 60
        assert source._tokens.token(db, ACCOUNT) == first
        assert len(checks) == 2
        db.execute("BEGIN")
        db.execute("DROP TRIGGER analytics_source_token_account_messages_update")
        assert source._tokens.token(db, ACCOUNT) is None
        assert len(checks) == 3
        db.rollback()
        assert source._tokens.token(db, ACCOUNT) == first
        assert len(checks) == 4


def test_preparation_is_account_scoped(source_fixture):
    f = source_fixture
    f.source.prepare_question_identity(ACCOUNT)
    assert f.source.prepare_question_identity("another-account") is None
    assert f.scan.call_count == 0


@pytest.mark.asyncio
async def test_query_recovery_prepares_without_rebuilding(source_fixture, monkeypatch):
    f = source_fixture
    f.pipeline.project_account(ACCOUNT)
    f.now[0] = 61
    scheduler = InProcessProjectionScheduler(f.pipeline)
    def unexpected_build(*args, **kwargs):
        pytest.fail("an unchanged publication must not rebuild for identity preparation")
    monkeypatch.setattr(f.pipeline, "build_candidate", unexpected_build)
    try:
        await scheduler.request_recovery(ACCOUNT, 1)
        await scheduler._recovery_task
        assert scheduler.state(ACCOUNT).availability.value == "available"
        with bounded_scope(f.source):
            pass
    finally:
        assert await scheduler.close(timeout=10)
        assert scheduler.detached_worker_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('admitted_revision', [1, 2])
async def test_reconciliation_coalesces_with_admitted_update(source_fixture, monkeypatch, admitted_revision):
    from tests.continuous_analytics_fixture import advance, insert_message

    f = source_fixture
    f.pipeline.project_account(ACCOUNT)
    with f.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'new-tail', NOW, 2)
        advance(db)
    scheduler = InProcessProjectionScheduler(f.pipeline)
    monkeypatch.setattr(scheduler, '_launch_workers_locked', Mock())
    prepare = Mock(wraps=f.pipeline.prepare_questions)
    monkeypatch.setattr(f.pipeline, 'prepare_questions', prepare)
    try:
        await scheduler.start(recover=False)
        await scheduler.schedule(ACCOUNT, admitted_revision, force=admitted_revision < 2)
        await scheduler.reconcile_once()
        assert scheduler._work[ACCOUNT].requested_revision == 2
        prepare.assert_not_called()
    finally:
        assert await scheduler.close(timeout=5)


def test_cancelled_preparation_releases_the_snapshot(source_fixture, monkeypatch):
    f = source_fixture
    original = f.source._tokens.token
    observed = []
    def watch(db, account):
        observed.append(db.in_transaction)
        return original(db, account)
    monkeypatch.setattr(f.source._tokens, "token", watch)
    with pytest.raises(ProjectionBuildCancelled):
        f.source.prepare_question_identity(ACCOUNT, cancellation_check=lambda: bool(observed))
    assert observed == [True, False]
    f.scan.assert_not_called()


def test_missing_tracking_cannot_prepare_or_read_an_identity(source_fixture, monkeypatch):
    f = source_fixture
    f.source.prepare_question_identity(ACCOUNT)
    monkeypatch.setattr(f.source._tokens, "token", lambda *args: None)
    with pytest.raises(ProjectionUnavailable) as error:
        f.source.prepare_question_identity(ACCOUNT)
    assert error.value.availability == "error"
    with pytest.raises(ProjectionUnavailable):
        with bounded_scope(f.source):
            pass
    assert f.scan.call_count == 0


def test_changed_token_during_preparation_cannot_publish_prepared_identity(source_fixture, monkeypatch):
    from dataclasses import replace
    from app.analytics.errors import CanonicalRevisionChanged
    f = source_fixture
    original = f.source._tokens.token
    calls = []
    def changing_token(db, account):
        value = original(db, account)
        calls.append(value)
        return value if len(calls) == 1 else replace(value, value="changed-during-scan")
    monkeypatch.setattr(f.source._tokens, "token", changing_token)
    with pytest.raises(CanonicalRevisionChanged):
        f.source.prepare_question_identity(ACCOUNT)
    assert f.scan.call_count == 0 and len(calls) == 2


def test_preparation_proof_keeps_the_store_authority_check(source_fixture, monkeypatch):
    from dataclasses import replace

    f = source_fixture
    f.pipeline.project_account(ACCOUNT)
    store = f.stores.projections
    identity = f.source.read_identity(ACCOUNT)
    verify = store._validate_persisted_generation

    def change(*args, **kwargs):
        result = verify(*args, **kwargs)
        monkeypatch.setattr(store, 'canonical_identity_reader',
                           lambda _: replace(identity, content_digest='sha256:' + '0' * 64))
        return result

    monkeypatch.setattr(store, '_validate_persisted_generation', change)
    assert not f.pipeline.prepare_questions(ACCOUNT, identity.revision)


def test_readiness_rechecks_the_prepared_identity_after_publication_validation(source_fixture, monkeypatch):
    from app.analytics.identity import CanonicalIdentity
    f = source_fixture
    f.pipeline.project_account(ACCOUNT)
    identity = f.source.read_identity(ACCOUNT)
    changed = CanonicalIdentity(identity.revision, "sha256:" + "0" * 64)
    monkeypatch.setattr(f.source, "prepare_question_identity", Mock(side_effect=[identity, changed]))
    assert not f.pipeline.prepare_questions(ACCOUNT, identity.revision)


@pytest.mark.parametrize("mutation", ["edit", "delete", "schema"])
def test_committed_changes_are_rechecked_before_preparation(source_fixture, mutation):
    f = source_fixture
    previous = f.source.prepare_question_identity(ACCOUNT)
    with f.repositories.database.transaction() as db:
        if mutation == "edit":
            db.execute("UPDATE account_messages SET text=? WHERE message_id=?",
                       ("Synthetic changed text", "m-1-1"))
        elif mutation == "delete":
            db.execute("DELETE FROM account_messages WHERE message_id=?", ("m-1-1",))
        else:
            db.execute("DROP TRIGGER analytics_source_token_account_messages_update")
    if mutation == "schema":
        with pytest.raises(ProjectionUnavailable):
            with bounded_scope(f.source):
                pass
        with pytest.raises(ProjectionUnavailable) as error:
            f.source.prepare_question_identity(ACCOUNT)
        assert error.value.availability == "error"
    else:
        expected = canonical_identity(f.source.account_read_model(ACCOUNT))
        with bounded_scope(f.source) as scope:
            assert scope.identity == expected
        assert expected != previous
        assert f.source.prepare_question_identity(ACCOUNT) == expected
        assert f.scan.call_count == 0
