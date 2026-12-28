"""Recover canonical changes and expiry without relying on delivery notifications."""

import asyncio
from contextlib import nullcontext
from datetime import timedelta
import json
from threading import Event

import pytest

from app.analytics.errors import ProjectionUnavailable
from app.analytics.message_analysis import follow, thread
from app.analytics.message_analysis.read import MessageAnalysisUnavailable
from app.analytics.message_analysis.rows import MessageAnalyzer
from app.analytics.query_runtime import QuestionResources
from app.analytics.scheduling import InProcessProjectionScheduler
from app.persistence.retention import CreatorVaultRetention
from app.services import insights_service
from tests.evidence_cards import read_card
from tests.continuous_analytics_fixture import (
    ACCOUNT, NOW, advance, check_summary, cleanup, insert_message, make_fixture, reopen_fixture, stored_ids,
)
from tests.test_analytics_evidence import policy
from tests.test_continuous_analytics import ready  # noqa: F401
from tests.test_history_kind_adoption import synthetic_kind
from tests.wait_support import TEST_WAIT_SECONDS, wait_for_test_state

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]


def _append(fixture, key):
    with fixture.repositories.database.transaction() as db:
        insert_message(db, "chat-1", key, NOW - timedelta(hours=1), 4)
        advance(db)


@pytest.fixture
async def idle(ready, monkeypatch):
    """Disable only the commit notification. Let the real worker reach its first idle wait."""
    monkeypatch.setattr(ready.repositories.database, "observe_commits", lambda wake: nullcontext())
    monkeypatch.setattr(thread, "IDLE_SECONDS", 0.1)
    pause, waiting = ready.rows._pause, Event()

    def observe(seconds):
        if seconds == thread.IDLE_SECONDS:
            waiting.set()
        pause(seconds)

    monkeypatch.setattr(ready.rows, "_pause", observe)
    ready.rows.start()
    assert await asyncio.to_thread(waiting.wait, TEST_WAIT_SECONDS)
    assert len(stored_ids(ready)) == 9
    yield ready
    assert ready.rows.close(TEST_WAIT_SECONDS)


@pytest.mark.asyncio
async def test_missed_notification_is_recovered_with_normal_admission(idle):
    _append(idle, "new")
    await wait_for_test_state(lambda: "new" in stored_ids(idle))
    with idle.rows.snapshot(ACCOUNT) as (state, _):
        assert state.source_revision == 2 and state.creator_metrics.message_count == 10
    assert idle.rows.close(TEST_WAIT_SECONDS)
    _append(idle, "after-close")
    assert not idle.rows._thread.is_alive()
    assert "after-close" not in stored_ids(idle)


@pytest.mark.asyncio
async def test_creator_deletion_without_notification_is_recovered(idle):
    revision = idle.source.account_revision(ACCOUNT)
    CreatorVaultRetention(idle.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, "m-1-1")
    assert idle.source.account_revision(ACCOUNT) == revision + 1
    await wait_for_test_state(lambda: "m-1-1" not in stored_ids(idle))
    with idle.rows.snapshot(ACCOUNT) as (state, _):
        assert state.source_revision == revision + 1 and state.creator_metrics.message_count == 8


@pytest.mark.asyncio
async def test_idle_expiry_rebuilds_surviving_messages(idle, monkeypatch):
    monkeypatch.setattr(follow, "COMPARED", 1)
    idle.clock.now = NOW + timedelta(days=82)
    # One row was due and the next was within the one-minute early retirement margin.
    await wait_for_test_state(lambda: not {"m-0-0", "m-0-1"} & stored_ids(idle))
    with idle.rows.snapshot(ACCOUNT) as (state, _):
        assert state.creator_metrics.message_count == 7
        assert state.window.start == NOW - timedelta(days=8) + timedelta(minutes=2)


@pytest.mark.asyncio
async def test_periodic_recovery_survives_an_initial_storage_failure(ready, monkeypatch):
    ensure = ready.stores.projections.ensure_ready
    attempted = Event()

    def transient_failure():
        if not attempted.is_set():
            attempted.set()
            raise OSError("interrupted")
        return ensure()

    monkeypatch.setattr(ready.stores.projections, "ensure_ready", transient_failure)
    ready.rows.start()
    await wait_for_test_state(lambda: len(stored_ids(ready)) == 9)
    assert attempted.is_set()


@pytest.mark.asyncio
async def test_newer_revision_is_followed_while_a_summary_is_open(ready, monkeypatch):
    from app.analytics.message_analysis.read import message_analysis_follows

    monkeypatch.setattr(follow, "CHANGES", 1)
    ready.follow()
    ready.rows.start()
    with pytest.raises(MessageAnalysisUnavailable, match="behind"):
        with ready.rows.snapshot(ACCOUNT) as (state, _):
            assert state.creator_metrics.message_count == 9
            _append(ready, "new")
            CreatorVaultRetention(ready.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, "m-1-1")
            # A bounded group can retire the deletion before the rest of the revision.
            await wait_for_test_state(lambda: message_analysis_follows(
                ready.stores.projections.database, ready.repositories.database, ACCOUNT, 3))
            stored = stored_ids(ready)
            assert "new" in stored and "m-1-1" not in stored
            assert state.source_revision == 1
    with ready.rows.snapshot(ACCOUNT) as (state, _):
        assert state.source_revision == 3 and state.creator_metrics.message_count == 9


@pytest.mark.asyncio
async def test_summary_reads_while_daily_comparison_is_busy(ready, monkeypatch):
    ready.follow()
    ready.clock.now += timedelta(days=1)
    started, release = Event(), Event()
    analyze = MessageAnalyzer.__call__

    def held(self, account, message):
        started.set()
        assert release.wait(TEST_WAIT_SECONDS)
        return analyze(self, account, message)

    ready.scheduler = InProcessProjectionScheduler(ready.rows)
    monkeypatch.setattr(MessageAnalyzer, "__call__", held)
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda: ready)
    ready.rows.start()
    try:
        assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        answer = await asyncio.wait_for(insights_service.build_analytics_update(ACCOUNT, None, None), timeout=10)
        assert answer.creator_metrics.message_count == 9
    finally:
        release.set()
        assert ready.rows.close(TEST_WAIT_SECONDS)
        assert await ready.scheduler.close()


@pytest.mark.asyncio
async def test_summary_rechecks_expiry_after_assembly(ready, monkeypatch):
    ready.follow()
    ready.scheduler = InProcessProjectionScheduler(ready.rows)
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda: ready)
    ready.clock.now = NOW + timedelta(days=82) - timedelta(microseconds=1)
    assemble, counts = insights_service._analytics_update, []

    def expire(*args):
        answer = assemble(*args)
        counts.append(answer.creator_metrics.message_count)
        ready.clock.now += timedelta(microseconds=1)
        return answer

    try:
        with monkeypatch.context() as patch:
            patch.setattr(insights_service, "_analytics_update", expire)
            with pytest.raises(ProjectionUnavailable):
                await insights_service.build_analytics_update(ACCOUNT, None, None)
        assert counts == [9]
        ready.follow()
        current = await insights_service.build_analytics_update(ACCOUNT, None, None)
        assert current.creator_metrics.message_count == 7
    finally:
        assert await ready.scheduler.close()


@pytest.mark.parametrize("interrupted", [False, True])
def test_restart_or_restore_excludes_expired_and_deleted_rows(ready, tmp_path, monkeypatch, interrupted):
    from app.persistence.backup import backup_canonical_database, backup_projections_database
    from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers

    with ready.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "edge", NOW - timedelta(days=89))
        advance(db)
    ready.follow()
    assert len(stored_ids(ready)) == 10
    CreatorVaultRetention(ready.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, "m-1-1")
    _append(ready, "arrival")
    if interrupted:
        remove = follow.remove

        def stop_after_row_write(*args):
            remove(*args)
            raise InterruptedError("before position update")

        with monkeypatch.context() as patch:
            patch.setattr(follow, "remove", stop_after_row_write)
            with pytest.raises(InterruptedError, match="before position update"):
                ready.follow()
        assert "m-1-1" in stored_ids(ready)
        with pytest.raises(MessageAnalysisUnavailable, match="behind"), ready.rows.snapshot(ACCOUNT):
            pytest.fail("answered after an interrupted write")
    else:
        ready.follow()
        assert "m-1-1" not in stored_ids(ready)
    canonical, projections = tmp_path / "c.backup", tmp_path / "p.backup"
    backup_canonical_database(ready.repositories.database, canonical)
    backup_projections_database(ready.stores.projections.database, projections)
    due = NOW + timedelta(days=1)
    directory = tmp_path / "restored"
    _, manifest = restore_backup_pair_with_deletion_barriers(
        canonical, directory / "canonical.sqlite3", projections_backup=projections,
        projections_destination=directory / "analytics.sqlite3", now=due)
    assert (manifest is None) is interrupted
    cleanup(ready)
    for path in (tmp_path, directory):
        restarted = reopen_fixture(path, due)
        try:
            if path == directory:
                assert not stored_ids(restarted)
            reason = "behind" if path == directory or interrupted else "expired"
            with pytest.raises(MessageAnalysisUnavailable, match=reason), restarted.rows.snapshot(ACCOUNT):
                pytest.fail("answered with unrecovered rows")
            check_summary(restarted)
            saved = stored_ids(restarted)
            assert len(saved) == 9 and "arrival" in saved
            assert not saved & {"edge", "m-1-1"}
        finally:
            cleanup(restarted)


def test_published_cut_cannot_mix_a_deletion_with_an_earlier_head(ready):
    from app.analytics.source_tokens import check_published_cut, publication_cut

    f = ready
    database = f.repositories.database
    with database.read() as db:
        cut = publication_cut(db, ACCOUNT)
        revision = db.execute("SELECT canonical_revision FROM account_heads").fetchone()[0]

        class Interleaved:
            deleted = False

            def execute(self, sql, args):
                cursor = db.execute(sql, args)
                if "canonical_change_epochs" in sql and not self.deleted:
                    self.deleted = True
                    CreatorVaultRetention(database, clock=lambda: NOW).delete_message(ACCOUNT, "m-1-1")
                return cursor

        # Neither committed state has both the old barriers and the new revision.
        connection = Interleaved()
        with pytest.raises(ProjectionUnavailable):
            check_published_cut(connection, ACCOUNT, revision + 1, cut)
        assert connection.deleted
        assert db.execute("SELECT canonical_revision FROM account_heads").fetchone()[0] > revision


@pytest.mark.asyncio
async def test_cancelled_summary_read_keeps_storage_until_return(ready):
    from app.analytics.errors import ProjectionBackpressure, ProjectionCoordinatorClosed

    scheduler = InProcessProjectionScheduler(ready.rows, worker_count=1)
    started, release, counts = Event(), Event(), []
    ready.follow()

    def held(state):
        started.set()
        assert release.wait(10)
        counts.append(state.creator_metrics.message_count)

    read = asyncio.create_task(scheduler.run_read(lambda: ready.rows.read(ACCOUNT, held)))
    try:
        assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
        with pytest.raises(ProjectionBackpressure):
            await scheduler.run_read(lambda: None)
        assert not await scheduler.close(timeout=0)
        assert scheduler.detached_worker_count == 1 and ready.rows.opened
        with pytest.raises(ProjectionCoordinatorClosed):
            await scheduler.run_read(lambda: None)
    finally:
        release.set()
        assert await scheduler.close(timeout=10)
    assert counts == [9]


@pytest.mark.asyncio
async def test_default_summary_rows_do_not_grow_with_conversations(tmp_path, analytics_schema, monkeypatch):
    from app.persistence.database import _TrackedConnection

    counts = []
    for chats in (1, 25):
        fixture = make_fixture(tmp_path / str(chats), conversations=chats, messages=0, schema=analytics_schema)
        fixture.scheduler = InProcessProjectionScheduler(fixture.rows)
        try:
            # Hold the number of days, participants and topics constant.
            with fixture.repositories.database.transaction() as db:
                for index in range(chats):
                    insert_message(db, f"chat-{index}", f"message-{index}", NOW)
                advance(db)
            check_summary(fixture)
            rows = []
            execute = _TrackedConnection.execute

            def observe(connection, sql, *args):
                cursor = execute(connection, sql, *args)
                if cursor.description:
                    factory = cursor.row_factory

                    def count(c, row):
                        rows.append(1)
                        return factory(c, row) if factory else row

                    cursor.row_factory = count
                return cursor

            with monkeypatch.context() as patch:
                patch.setattr(insights_service, "analytics_runtime", lambda: fixture)
                patch.setattr(_TrackedConnection, "execute", observe)
                result = await insights_service.build_analytics_update(ACCOUNT, None, None)
            assert result.creator_metrics.message_count == result.creator_metrics.conversation_count == chats
            counts.append(len(rows))
        finally:
            assert await fixture.scheduler.close()
            cleanup(fixture)
    assert counts[0] == counts[1] > 0


def test_summary_creator_counts_match_individual_metrics(ready):
    ready.follow()
    with ready.rows.snapshot(ACCOUNT) as (state, _):
        metrics = state.conversation_metrics
        summary = insights_service._analytics_update(state, None, None)
    chats, messages = len(metrics), sum(item.message_count for item in metrics)
    assert 1 < chats < messages
    assert summary.creator_metrics.conversation_count == chats
    assert summary.creator_metrics.message_count == messages
    for name in ("priority_scores", "unread_counts", "conversation_metrics"):
        expected = messages if name == "conversation_metrics" else chats
        provenance = summary.slice_provenance[name]
        assert provenance.sample_count == provenance.eligible_sample_count == expected
    assert summary.metric_provenance["priority_scores"].sample_count == chats


@pytest.mark.parametrize("forward", [True, False])
def test_dense_midpoint_shift_uses_verified_rows(tmp_path, analytics_schema, forward):
    fixture = make_fixture(tmp_path, conversations=2, messages=0, schema=analytics_schema)
    start = NOW - timedelta(hours=1)
    before, after = (40, 60) if forward else (60, 40)
    try:
        with fixture.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "start", start)
            insert_message(db, "chat-0", "end", start + timedelta(seconds=before))
            for i, second in enumerate([20, 20.000001, *([25] * 128), 30, 30.000001]):
                insert_message(db, f"chat-{i % 2}", f"point-{i}", start + timedelta(seconds=second), i)
            advance(db)
        check_summary(fixture)
        with fixture.repositories.database.transaction() as db:
            for mid, second in (("end", after), ("point-3", 15)):
                db.execute("UPDATE account_messages SET sent_at=? WHERE message_id=?",
                           ((start + timedelta(seconds=second)).isoformat(), mid))
            advance(db)
        check_summary(fixture, (start, start + timedelta(seconds=after)))
    finally:
        cleanup(fixture)


@pytest.mark.parametrize("messages", [1, 3])
def test_idle_question_rechecks_triggers_without_per_chat_queries(tmp_path, analytics_schema, monkeypatch, messages):
    from app.analytics.source_tokens import TRIGGER_CHECK_SECONDS
    from app.persistence.database import _TrackedConnection

    fixture = make_fixture(tmp_path, schema=analytics_schema, messages=messages)
    fixture.follow()
    resources = QuestionResources(fixture.source, fixture.rows, clock=lambda: NOW)
    elapsed = 0
    monkeypatch.setattr(fixture.source._tokens, "_clock", lambda: elapsed)
    reads = []
    execute = _TrackedConnection.execute

    def observe(connection, sql, *args):
        reads.append(sql)
        return execute(connection, sql, *args)

    plan = dict(question="no_later_creator_reply.v1", timezone="UTC",
                start=NOW - timedelta(days=9), end=NOW, cutoff=NOW)
    try:
        warm = resources.execute(policy(ACCOUNT), plan)
        elapsed += TRIGGER_CHECK_SECONDS
        with monkeypatch.context() as patch:
            patch.setattr(_TrackedConnection, "execute", observe)
            idle = resources.execute(policy(ACCOUNT), plan)
        assert idle.page == warm.page
        assert idle.page.evaluated_conversation_count == 3
        assert sum("analytics_source_token_*" in sql for sql in reads) == 1
        assert sum("FROM account_messages " in sql for sql in reads) == 1
    finally:
        resources.close()
        cleanup(fixture)


@pytest.mark.parametrize("later", [False, True])
def test_reply_pages_bind_only_returned_evidence(ready, monkeypatch, later):
    from app.analytics import canonical_source

    with ready.repositories.database.transaction() as db:
        if later:
            insert_message(db, "chat-0", "after-cutoff", NOW - timedelta(hours=1), 16)
        for i in range(3):
            chat = f"chat-{i}"
            kind = synthetic_kind(conversation=chat)
            kind["context"]["account_id"] = ACCOUNT
            db.execute("UPDATE account_messages SET event_kind_json=? WHERE chat_id=?", (json.dumps(kind), chat))
    ready.follow()
    resources = QuestionResources(ready.source, ready.rows, clock=lambda: NOW)
    end = NOW - timedelta(hours=2)
    plan = dict(question="no_later_creator_reply.v1", timezone="UTC", page_size=1,
                start=NOW - timedelta(days=9), end=end, cutoff=end)
    read, evidence = canonical_source.read_transaction_evidence, []

    def counted(*args, **kwargs):
        record = read(*args, **kwargs)
        evidence.append(record.reference())
        return record

    monkeypatch.setattr(canonical_source, "read_transaction_evidence", counted)
    try:
        for index in (2, 1, 0):
            answer = resources.execute(policy(ACCOUNT), plan)
            assert answer.page.total_matching_conversations == 3
            assert answer.page.evaluated_conversation_count == 3
            assert answer.page.has_more is bool(index)
            row, = answer.page.rows
            assert row.latest_evidence_at == NOW - timedelta(days=8) + timedelta(hours=index, minutes=2)
            assert len(evidence) == 1 and evidence.pop() == row.evidence[0]
            plan["cursor"] = answer.next_cursor
    finally:
        resources.close()


def test_question_evidence_expires_at_the_exact_source_deadline(ready):
    from app.analytics.evidence import EvidenceUnavailable

    sent = NOW - timedelta(days=90) + timedelta(minutes=2)
    with ready.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "edge", sent)
        kind = synthetic_kind()
        kind["context"]["account_id"] = ACCOUNT
        db.execute("UPDATE account_messages SET event_kind_json=? WHERE message_id='edge'", (json.dumps(kind),))
        advance(db)
    ready.follow()
    resources = QuestionResources(ready.source, ready.rows, clock=lambda: ready.clock.now)
    try:
        plan = dict(question="no_later_creator_reply.v1", timezone="UTC",
                    start=sent - timedelta(hours=1), end=sent + timedelta(hours=1), cutoff=sent + timedelta(hours=1))
        who = policy(ACCOUNT)
        result = resources.execute(who, plan)
        assert result.question.selection_clipped_by_retention
        assert result.question.retention_cutoff_exclusive == sent - timedelta(minutes=1)
        reference = result.page.rows[0].evidence[0]
        assert reference.sent_at == sent
        read_card(resources, who, reference)
        ready.clock.now = sent + timedelta(days=90)
        with pytest.raises(EvidenceUnavailable):
            read_card(resources, who, reference)
        with pytest.raises(ProjectionUnavailable):
            resources.execute(who, plan)
        ready.follow()
        assert not resources.execute(who, plan).page.rows
    finally:
        resources.close()


def test_conversation_calibration_requires_both_flags_and_accepts_an_empty_selection(ready):
    from app.analytics.summary_buckets import ConversationTotals
    from app.models.analytics import AnalysisMode, CalibrationStatus

    assert ConversationTotals.from_metrics([]).all_model
    metric = check_summary(ready).projection.conversation_metrics[0]
    for update in ({"mode": AnalysisMode.MODEL}, {"calibration_status": CalibrationStatus.CALIBRATED}):
        changed = metric.model_copy(update={"provenance": metric.provenance.model_copy(update=update)})
        assert not ConversationTotals.from_metrics([changed]).all_model


def test_licensed_analysis_starts_without_a_message_and_while_another_session_closes(ready, tmp_path, monkeypatch):
    import app.analytics.runtime as licensed
    from app.persistence.auth import SQLiteAuthenticationStore
    from tests import test_analysis_restart_offline as authority_fixture

    monkeypatch.setattr(authority_fixture, "ACCOUNT", ACCOUNT)
    monkeypatch.setattr(licensed.settings, "identity_binding_source", "verified_grants")
    auth_path = tmp_path / "auth.sqlite3"
    authority_fixture._seed_durable_authority(auth_path)
    store = SQLiteAuthenticationStore(auth_path)
    monkeypatch.setattr(licensed, "_auth_store", lambda path: store)
    compose, closing = store.build_runtime_policy_with_capability, []

    def closed_meanwhile(*args, **kwargs):
        policy = compose(*args, **kwargs)
        if closing == ["due"]:
            closing.append("done")
            SQLiteAuthenticationStore(auth_path).close_companion_session("another-session")
        return policy

    monkeypatch.setattr(store, "build_runtime_policy_with_capability", closed_meanwhile)
    analyzer = MessageAnalyzer()
    worker = follow.MessageAnalysisWorker(ready.repositories.database, ready.stores.projections.database,
                                          analyzer, licensed._admitted, lambda: NOW)

    def settle():
        for _ in range(100):
            if worker.step() is None:
                return
        pytest.fail("worker did not settle")

    settle()
    assert len(stored_ids(ready)) == 9
    closing.append("due")
    _append(ready, "older-history")
    settle()
    assert closing == ["due", "done"]
    assert len(stored_ids(ready)) == 10
    store.revoke_authorized_account_binding(ACCOUNT)
    _append(ready, "after-revocation")
    CreatorVaultRetention(ready.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, "m-1-1")
    monkeypatch.setattr(MessageAnalyzer, "__call__", lambda *_: pytest.fail("analysis after revocation"))
    settle()
    saved = stored_ids(ready)
    assert len(saved) == 9 and not saved & {"m-1-1", "after-revocation"}
    with ready.stores.projections.database.read() as db:
        assert db.execute("SELECT count(*) FROM message_analysis_missing WHERE failed=0").fetchone()[0] == 1
