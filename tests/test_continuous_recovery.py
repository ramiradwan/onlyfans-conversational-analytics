"""Recover canonical changes and expiry without relying on delivery notifications."""

import asyncio
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.analytics.scheduling import InProcessProjectionScheduler
from app.models.analytics import AvailabilityStatus
from app.persistence.retention import CreatorVaultRetention
from tests.test_continuous_analytics import ready
from tests.continuous_analytics_fixture import ACCOUNT, NOW, advance, cold_equal, insert_message

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


def test_published_cut_cannot_mix_a_deletion_with_an_earlier_head(ready):
    from app.analytics.errors import ProjectionUnavailable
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


def test_late_topic_in_midpoint_minute_has_one_encoding(tmp_path):
    import json
    from app.analytics.sqlite_projection_store import recompute_generation
    from tests.continuous_analytics_fixture import cleanup, make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=0)
    minute = (NOW - timedelta(days=1)).replace(second=0, microsecond=0)
    try:
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "first", minute, 1, text="first")
            insert_message(db, "chat-0", "last", minute + timedelta(seconds=40), 2, text="price")
            advance(db)
        f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
        with f.stores.database.read() as db:
            generation, raw = db.execute("SELECT generation_id,window_totals FROM analysis_publications "
                                         "WHERE published=1").fetchone()
            totals = json.loads(raw)
            assert totals[2] == {"pricing": 1} and totals[4] == {}
            recompute_generation(db, generation, materialize_projection=False)
    finally:
        cleanup(f)


def test_projection_recomputation_uses_only_its_verified_input_rows(ready, monkeypatch):
    from app.analytics import query_canonical, summary_buckets

    f = ready
    f.pipeline.project_account(ACCOUNT)
    store = f.stores.projections
    expected = store.get(ACCOUNT)
    scans = []
    for owner, name in ((summary_buckets, "read"), (query_canonical, "_published_chats")):
        original = getattr(owner, name)

        def watch(*args, original=original, name=name, **kwargs):
            scans.append(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, watch)
    assert store.published_read(ACCOUNT, lambda value: value) == expected
    assert scans == []
    with f.stores.database.transaction() as db:
        db.execute("DROP TRIGGER analysis_results_once")
        db.execute("UPDATE analysis_publications SET window_totals='[]' WHERE published=1")
    with pytest.raises(ValueError, match="analysis_publication_results_invalid"):
        store.published_read(ACCOUNT, lambda value: value)


async def test_default_summary_rows_do_not_grow_with_conversations(tmp_path, analytics_schema, monkeypatch):
    from app.persistence.database import _TrackedConnection
    from app.services import insights_service as service
    from tests.continuous_analytics_fixture import cleanup, make_fixture

    counts = []
    for chats in (1, 25):
        f = make_fixture(tmp_path / str(chats), conversations=chats, messages=1, schema=analytics_schema)
        f.scheduler = InProcessProjectionScheduler(f.pipeline)
        try:
            projection = f.pipeline.project_account(ACCOUNT).artifact.projection
            expected = service._analytics_update_from_projection(projection, None, None)
            rows = []
            execute = _TrackedConnection.execute

            def observed(connection, sql, *args):
                cursor = execute(connection, sql, *args)
                if cursor.description:
                    factory = cursor.row_factory

                    def count(c, row):
                        rows.append(row[0] if "group_concat(metrics)" in sql else 1)
                        return factory(c, row) if factory else row

                    cursor.row_factory = count
                return cursor

            with monkeypatch.context() as patch:
                patch.setattr(service, "analytics_runtime", lambda: f)
                patch.setattr(_TrackedConnection, "execute", observed)
                result = await service.build_analytics_update(ACCOUNT, None, None)
            assert result == expected
            counts.append(sum(rows))
        finally:
            f.scheduler.abort()
            cleanup(f)
    assert counts[0] == counts[1] > 0


def test_conversation_calibration_requires_both_flags_and_accepts_an_empty_selection(ready):
    from app.analytics.summary_buckets import ConversationTotals
    from app.models.analytics import AnalysisMode, CalibrationStatus

    assert ConversationTotals.from_metrics([]).all_model
    metric = ready.pipeline.project_account(ACCOUNT).artifact.projection.conversation_metrics[0]
    for update in ({"mode": AnalysisMode.MODEL}, {"calibration_status": CalibrationStatus.CALIBRATED}):
        changed = metric.model_copy(update={"provenance": metric.provenance.model_copy(update=update)})
        assert not ConversationTotals.from_metrics([changed]).all_model


def test_summary_transfers_one_ordered_metric_array(ready):
    from app.analytics import summary_buckets
    from app.persistence import sqlite_api

    f = ready
    f.pipeline.project_account(ACCOUNT)
    expected = f.stores.projections.get(ACCOUNT).conversation_metrics
    transfers = []

    class Observed:
        oversized = False

        def execute(self, sql, args):
            cursor = db.execute(sql, args)
            if "selected_analysis_metrics" not in sql:
                return cursor
            if self.oversized and "group_concat" in sql:
                raise sqlite_api.DataError("string or blob too big")
            rows = cursor.fetchall()
            self.rows = rows
            transfers.append(len(rows))
            return self

        def __iter__(self):
            return iter(self.rows)

        def fetchone(self):
            return self.rows[0]

    with f.stores.database.read() as db:
        row = db.execute("SELECT * FROM projection_generations WHERE status='active'").fetchone()
        owner = row["generation_id"], row["creator_account_id"]
        observed = Observed()
        for observed.oversized in (False, True):
            assert summary_buckets._read_metrics(observed, owner) == expected
    assert transfers == [1, len(expected)]


def test_summary_guard_catalog_is_read_once_per_snapshot(ready):
    from app.analytics.validation_receipt import content_stamp

    with ready.stores.database.read() as db:
        db.execute("BEGIN")
        statements = []
        db.set_trace_callback(statements.append)
        try:
            assert content_stamp(db)
        finally:
            db.set_trace_callback(None)
        assert len([s for s in statements if "type='trigger'" in s]) == 1


@pytest.mark.asyncio
async def test_busy_build_yields_at_bounded_checkpoints(ready, monkeypatch):
    from app.analytics.scheduling import _CancellationToken

    scheduler = InProcessProjectionScheduler(ready.pipeline)
    token = _CancellationToken()
    waits = []
    monkeypatch.setattr(token._cancelled, "wait", lambda seconds: waits.append(seconds) or False)

    def build(account, *, publication_epoch, cancellation_check):
        from types import SimpleNamespace

        assert not cancellation_check()
        assert not waits
        with scheduler.question_read():
            for _ in range(100):
                assert not cancellation_check()
            assert 0 < len(waits) < 100 and max(waits) <= 0.01
            token.cancel()
            assert cancellation_check()
        return SimpleNamespace(source_revision=1, staged_generation_id="candidate")

    monkeypatch.setattr(ready.pipeline, "build_candidate", build)
    try:
        scheduler._build_observed(ACCOUNT, 1, False, 0, token)
    finally:
        assert await scheduler.close(timeout=10)


def test_summary_uses_request_handles_for_live_checks(ready, monkeypatch):
    from app.persistence.database import LocalSQLite

    f = ready
    f.pipeline.project_account(ACCOUNT)
    opens = []
    connect = LocalSQLite.connect

    def count(store, *args, **kwargs):
        opens.append(store.path)
        return connect(store, *args, **kwargs)

    monkeypatch.setattr(LocalSQLite, 'connect', count)
    result = f.stores.projections.published_read(ACCOUNT, lambda p, totals: totals(p.window), summary=True)
    assert result.count == 9
    assert opens.count(f.repositories.database.path) == 1
    assert opens.count(f.stores.database.path) <= 2


def test_summary_reselects_after_append_during_assembly(ready, monkeypatch):
    from app.services.insights_service import _read_published

    f = ready
    f.pipeline.project_account(ACCOUNT)
    with f.repositories.database.transaction() as db:
        insert_message(db, 'chat-1', 'append', NOW, 10)
        advance(db)
    candidate = f.pipeline.build_candidate(ACCOUNT)
    seen = []

    def consume(header, totals):
        seen.append(totals(header.window).count)
        if len(seen) == 1:
            f.pipeline.publish_candidate(candidate)
        return seen[-1]

    assert _read_published(f, ACCOUNT, consume, summary=True) == 10
    assert seen == [9, 10]


def test_incremental_publication_matches_full_results(ready, monkeypatch):
    from app.analytics import publication_results

    f = ready
    with f.repositories.database.transaction() as db:
        for i in range(75):
            insert_message(db, "chat-0", f"history-{i}", NOW-timedelta(days=6, minutes=i), 10+i)
        advance(db)
    f.pipeline.project_account(ACCOUNT)
    compute = publication_results.compute
    full = []

    def observed(*args, **kwargs):
        full.append(True)
        return compute(*args, **kwargs)

    def results():
        with f.stores.database.read() as db:
            return tuple(db.execute("""SELECT window_totals,reply_index FROM analysis_publications
                JOIN projection_generations USING(generation_id) WHERE status='active'""").fetchone())

    monkeypatch.setattr(publication_results, "compute", observed)
    with f.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "new", NOW-timedelta(minutes=1), 88)
        insert_message(db, "chat-1", "same-time", NOW-timedelta(minutes=1), 90)
        advance(db)
    f.pipeline.project_account(ACCOUNT)
    first = results()
    assert not full
    with f.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET sent_at=? WHERE message_id='new'",
                   ((NOW-timedelta(days=7)).isoformat(),))
        advance(db)
    f.pipeline.project_account(ACCOUNT)
    second = results()
    assert not full and first != second
    f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True))
    assert full and results() == second


def test_summary_creator_counts_match_individual_metrics(ready):
    from app.services.insights_service import _analytics_update_from_projection

    metrics = ready.pipeline.project_account(ACCOUNT).artifact.projection.conversation_metrics
    chats, messages = len(metrics), sum(item.message_count for item in metrics)
    assert 1 < chats < messages
    summary = ready.stores.projections.published_read(ACCOUNT, lambda p, totals:
        _analytics_update_from_projection(p, None, None, totals), summary=True)
    assert summary.creator_metrics.conversation_count == chats
    assert summary.creator_metrics.message_count == messages
    for name in ("priority_scores", "unread_counts", "conversation_metrics"):
        expected = messages if name == "conversation_metrics" else chats
        provenance = summary.slice_provenance[name]
        assert provenance.sample_count == provenance.eligible_sample_count == expected
    assert summary.metric_provenance["priority_scores"].sample_count == chats


def test_published_summary_does_not_decode_chat_buckets(ready, monkeypatch):
    from app.analytics import summary_buckets
    from app.services.insights_service import _analytics_update_from_projection

    f = ready
    f.pipeline.project_account(ACCOUNT)
    projection = f.stores.projections.get_artifact(ACCOUNT).projection
    expected = _analytics_update_from_projection(projection, None, None)

    def consume(header, totals):
        return _analytics_update_from_projection(header, None, None, totals)

    monkeypatch.setattr(summary_buckets, 'read', lambda *args: pytest.fail('walked chat buckets'))
    assert f.stores.projections.published_read(ACCOUNT, consume, summary=True) == expected


@pytest.mark.parametrize("damage", ["receipt", "guard", "coverage", "count", "omission"])
def test_index_refuses_unbound_reply_results(ready, damage):
    import json
    import time_machine
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.query_runtime import QuestionResources
    from tests.test_analytics_evidence import policy
    from tests.test_history_kind_adoption import synthetic_kind

    f = ready
    with f.repositories.database.transaction() as db:
        for i in range(3):
            chat = f"chat-{i}"
            kind = synthetic_kind(conversation=chat)
            kind["context"]["account_id"] = ACCOUNT
            db.execute("UPDATE account_messages SET event_kind_json=? WHERE chat_id=?", (json.dumps(kind), chat))
    with time_machine.travel(NOW, tick=False):
        f.pipeline.project_account(ACCOUNT)
    resources = QuestionResources(f.source, f.pipeline, clock=lambda: NOW)
    plan = dict(question="no_later_creator_reply.v1", timezone="UTC", page_size=1,
                start=NOW-timedelta(days=9), end=NOW, cutoff=NOW)
    try:
        page = resources.execute(policy(ACCOUNT), plan).page
        assert page.total_matching_conversations == 3 and page.has_more
        with f.stores.database.transaction() as db:
            if damage == "receipt":
                db.execute("UPDATE projection_generations SET startup_receipt=zeroblob(40) WHERE status='active'")
            elif damage == "guard":
                db.execute("DROP TRIGGER analysis_results_once")
            else:
                # Exercise a damaged payload with the same schema and epoch.
                seq, = db.execute("SELECT seq FROM analysis_publications WHERE published=1").fetchone()
                blob = db.open_blob("analysis_publications", "reply_index", seq, False)
                try:
                    offset = 4 + 2 * 24
                    blob.seek(offset + {"coverage": 8, "count": 16, "omission": 20}[damage])
                    blob.write((1).to_bytes(8 if damage == "coverage" else 4, "big"))
                finally:
                    blob.close()
        with pytest.raises(ProjectionUnavailable):
            resources.execute(policy(ACCOUNT), plan)
    finally:
        resources.close()


@pytest.mark.parametrize("later", [False, True])
def test_reply_page_skips_unreturned_conversations(ready, monkeypatch, later):
    import time_machine
    from app.analytics import query_canonical
    from app.analytics.query_runtime import QuestionResources
    from tests.test_analytics_evidence import policy
    from tests.test_history_kind_adoption import synthetic_kind
    import json

    f = ready
    with f.repositories.database.transaction() as db:
        if later:
            insert_message(db, "chat-0", "after-cutoff", NOW-timedelta(hours=1), 16)
        for i in range(3):
            chat = f'chat-{i}'
            kind = synthetic_kind(conversation=chat)
            kind['context']['account_id'] = ACCOUNT
            db.execute("UPDATE account_messages SET event_kind_json=? WHERE chat_id=?", (json.dumps(kind), chat))
    with time_machine.travel(NOW, tick=False):
        f.pipeline.project_account(ACCOUNT)
    resources = QuestionResources(f.source, f.pipeline, clock=lambda: NOW)
    end = NOW-timedelta(hours=2)
    plan = dict(question="no_later_creator_reply.v1", timezone="UTC", page_size=1,
                start=NOW-timedelta(days=9), end=end, cutoff=end)
    read = query_canonical._published_chats
    visited = []

    def counted(*args):
        for row in read(*args):
            visited.append(row[0])
            yield row

    monkeypatch.setattr(query_canonical, "_published_chats", counted)
    try:
        first = resources.execute(policy(ACCOUNT), plan)
        assert first.page.total_matching_conversations == 3
        assert first.page.evaluated_conversation_count == 3
        assert len(first.page.rows) == 1 and first.page.has_more
        assert len(visited) <= 1 + later
        second = resources.execute(policy(ACCOUNT), dict(plan, cursor=first.next_cursor))
        assert second.page.total_matching_conversations == 3
        assert second.page.rows[0].conversation_ref != first.page.rows[0].conversation_ref
        assert len(visited) <= 2 * (1 + later)
        third = resources.execute(policy(ACCOUNT), dict(plan, cursor=second.next_cursor))
        assert not third.page.has_more
        assert [p.page.rows[0].latest_evidence_at for p in (first, second, third)] == [
            NOW-timedelta(days=8)+timedelta(hours=i, minutes=2) for i in (2, 1, 0)]
    finally:
        resources.close()


@pytest.mark.asyncio
async def test_summary_reads_while_all_build_workers_are_busy(ready, monkeypatch):
    from app.services import insights_service

    f = ready
    f.scheduler = InProcessProjectionScheduler(f.pipeline, worker_count=1)
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda source=None: f)
    started, release = Event(), Event()
    build = f.pipeline.build_candidate

    def held(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return build(*args, **kwargs)

    try:
        await f.scheduler.start()
        await f.scheduler.wait(ACCOUNT)
        monkeypatch.setattr(f.pipeline, "build_candidate", held)
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "pending", NOW, 10)
            advance(db)
        await f.scheduler.schedule(ACCOUNT, f.source.account_revision(ACCOUNT))
        assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        update = await asyncio.wait_for(insights_service.build_analytics_update(ACCOUNT, None, None), TEST_WAIT_SECONDS)
        assert update.creator_metrics.message_count == 9
    finally:
        release.set()
        assert await f.scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_reconciliation_yields_during_question_and_finishes_its_checks(ready, monkeypatch):
    from types import SimpleNamespace
    from app.services import insights_service
    from tests.test_analytics_evidence import policy

    scheduler = InProcessProjectionScheduler(ready.pipeline)
    started, release = Event(), Event()
    checks, yields = [], []

    def execute(*args, **kwargs):
        started.set()
        assert release.wait(10)

    def prepare(account, revision, cancellation_check):
        for _ in range(3):
            assert not cancellation_check()
            checks.append(revision)
        return True

    def pause(timeout):
        assert 0 < timeout <= .01
        yields.append(len(checks))
        return False

    ready.scheduler = scheduler
    ready.questions = SimpleNamespace(closed=False, execute=execute)
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda: ready)
    monkeypatch.setattr(ready.pipeline, "prepare_questions", prepare)
    monkeypatch.setattr(scheduler._publication_closed, "wait", pause)
    question = asyncio.create_task(insights_service.answer_question(policy(ACCOUNT), {}))
    try:
        assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        assert await scheduler._projection_is_current(ACCOUNT, 1)
        release.set()
        await question
        assert await scheduler._projection_is_current(ACCOUNT, 2)
        assert checks == [1, 1, 1, 2, 2, 2]
        assert yields == [0, 1, 2]
    finally:
        release.set()
        await question
        assert await scheduler.close()


@pytest.mark.asyncio
async def test_pending_revision_supersedes_an_older_currentness_check(ready, monkeypatch):
    scheduler = InProcessProjectionScheduler(ready.pipeline, worker_count=1)
    started, release = Event(), Event()
    checked = []

    def verify(account, revision, *, cancellation_check):
        started.set()
        assert release.wait(10)
        checked.append(cancellation_check())
        return False

    monkeypatch.setattr(ready.pipeline, "_prepare_questions", verify)
    probe = asyncio.create_task(scheduler._projection_is_current(ACCOUNT, 1))
    try:
        assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        with ready.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "pending", NOW, 10)
            advance(db)
        await scheduler.schedule(ACCOUNT, 2)
        release.set()
        assert not await probe
        assert checked == [True]
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
        cold_equal(ready, ready.stores.projections.get_artifact(ACCOUNT))
    finally:
        release.set()
        await probe
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_periodic_check_gives_way_to_a_recovery_request(ready, monkeypatch, changed):
    from app.analytics import sqlite_projection_store as storage

    f = ready
    f.pipeline.project_account(ACCOUNT)
    scheduler = InProcessProjectionScheduler(f.pipeline, worker_count=2)
    entered, release = [Event(), Event()], [Event(), Event()]
    verify, build = storage.recompute_generation, f.pipeline.build_candidate
    checks, builds, released = [], [], []

    def held(*args, **kwargs):
        if builds:
            return verify(*args, **kwargs)
        index = len(checks)
        checks.append("ended")
        entered[index].set()
        released.append(release[index].wait(TEST_WAIT_SECONDS))
        result = verify(*args, **kwargs)
        checks[index] = "finished"
        return result

    def record(*args, **kwargs):
        builds.append(args)
        return build(*args, **kwargs)

    monkeypatch.setattr(storage, "recompute_generation", held)
    monkeypatch.setattr(f.pipeline, "build_candidate", record)
    revision = 1
    periodic = asyncio.create_task(scheduler.reconcile_once())
    try:
        assert await asyncio.to_thread(entered[0].wait, TEST_WAIT_SECONDS)
        if changed:
            CreatorVaultRetention(f.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, "m-1-1")
            revision = f.source.account_revision(ACCOUNT)
            assert revision > 1
        await scheduler.request_recovery(ACCOUNT, revision)
        recovery = scheduler._recovery_task
        release[0].set()
        await asyncio.wait_for(periodic, TEST_WAIT_SECONDS)
        assert checks[0] == "ended"
        if not changed:
            # Neither another periodic check nor another request ends the recovery's own check.
            # Both leave a request, which the saved result of that check answers.
            assert await asyncio.to_thread(entered[1].wait, TEST_WAIT_SECONDS)
            await asyncio.wait_for(scheduler.reconcile_once(), TEST_WAIT_SECONDS)
            assert scheduler._recovery_requests == {ACCOUNT: revision}
            await scheduler.request_recovery(ACCOUNT, revision)
            release[1].set()
        await asyncio.wait_for(recovery, TEST_WAIT_SECONDS)
        state = await asyncio.wait_for(scheduler.wait(ACCOUNT), TEST_WAIT_SECONDS)
        assert state.availability == AvailabilityStatus.AVAILABLE
        assert all(released)
        assert checks == (["ended"] if changed else ["ended", "finished"])
        assert len(builds) == int(changed)
        assert f.stores.projections.database.active_generation(ACCOUNT).canonical_revision == revision
    finally:
        for gate in release:
            gate.set()
        await asyncio.gather(periodic, return_exceptions=True)
        assert await scheduler.close(timeout=10)


def _hold_first_result(pipeline, monkeypatch):
    """Hold the first check after its last read, and record its result and its release."""
    checked, release, results = Event(), Event(), []
    prepare = pipeline.prepare_questions

    def held(*args, **kwargs):
        current = prepare(*args, **kwargs)
        if not checked.is_set():
            checked.set()
            results.append((current, release.wait(TEST_WAIT_SECONDS)))
        return current

    monkeypatch.setattr(pipeline, "prepare_questions", held)
    return checked, release, results


@pytest.mark.asyncio
async def test_analysis_that_expires_during_the_recovery_check_is_built_again(ready, monkeypatch):
    from app.analytics.projection_store import CLEAR_PIPELINE_REVISION

    f = ready
    with f.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET sent_at=? WHERE message_id='m-0-0'",
                   ((NOW - timedelta(days=89)).isoformat(),))
    f.pipeline.project_account(ACCOUNT)
    scheduler = InProcessProjectionScheduler(f.pipeline, worker_count=2)
    checked, release, results = _hold_first_result(f.pipeline, monkeypatch)
    revision = f.source.account_revision(ACCOUNT)
    try:
        await scheduler.request_recovery(ACCOUNT, revision)
        recovery = scheduler._recovery_task
        assert await asyncio.to_thread(checked.wait, TEST_WAIT_SECONDS)
        f.clock.now += timedelta(days=2)
        # This round clears the expired analysis. No other round follows.
        await asyncio.wait_for(scheduler.reconcile_once(), TEST_WAIT_SECONDS)
        cleared = f.stores.projections.database.active_generation(ACCOUNT)
        assert (cleared.pipeline_revision, cleared.canonical_revision) == (CLEAR_PIPELINE_REVISION, revision)
        release.set()
        await asyncio.wait_for(recovery, TEST_WAIT_SECONDS)
        state = await asyncio.wait_for(scheduler.wait(ACCOUNT), TEST_WAIT_SECONDS)
        assert results == [(True, True)]
        assert state.availability == AvailabilityStatus.AVAILABLE
        artifact = f.stores.projections.get_artifact(ACCOUNT)
        assert len(artifact.projection.message_enrichments) == 8
        cold_equal(f, artifact)
    finally:
        release.set()
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_revision_that_only_the_periodic_check_finds_is_built(ready, monkeypatch):
    f = ready
    f.pipeline.project_account(ACCOUNT)
    scheduler = InProcessProjectionScheduler(f.pipeline, worker_count=2)
    checked, release, results = _hold_first_result(f.pipeline, monkeypatch)
    try:
        await scheduler.request_recovery(ACCOUNT, 1)
        recovery = scheduler._recovery_task
        assert await asyncio.to_thread(checked.wait, TEST_WAIT_SECONDS)
        with f.repositories.database.transaction() as db:
            advance(db)
        await asyncio.wait_for(scheduler.reconcile_once(), TEST_WAIT_SECONDS)
        assert scheduler._recovery_requests == {ACCOUNT: 2}
        release.set()
        await asyncio.wait_for(recovery, TEST_WAIT_SECONDS)
        state = await asyncio.wait_for(scheduler.wait(ACCOUNT), TEST_WAIT_SECONDS)
        assert results == [(True, True)]
        assert state.availability == AvailabilityStatus.AVAILABLE
        assert f.stores.projections.database.active_generation(ACCOUNT).canonical_revision == 2
    finally:
        release.set()
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_request_that_arrives_while_the_recovery_ends_is_answered(ready, monkeypatch):
    f = ready
    f.pipeline.project_account(ACCOUNT)
    scheduler = InProcessProjectionScheduler(f.pipeline, worker_count=2)
    work, workers = scheduler._recovery_worker, []

    async def request_before_the_task_is_done():
        await work()
        if len(workers) == 1:
            await scheduler.request_recovery(ACCOUNT, 1)
            workers.append(scheduler._recovery_task)

    monkeypatch.setattr(scheduler, "_recovery_worker", request_before_the_task_is_done)
    try:
        await scheduler.request_recovery(ACCOUNT, 1)
        workers.append(scheduler._recovery_task)
        for index in range(2):
            await asyncio.wait_for(workers[index], TEST_WAIT_SECONDS)
        assert not scheduler._recovery_requests
        assert scheduler.state(ACCOUNT).availability == AvailabilityStatus.AVAILABLE
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize("moments, ended, builds", [
    pytest.param(["read"], 1, [2], id="during-the-check"),
    pytest.param(["read", "read", "read"], 1, [4], id="several-during-the-check"),
    pytest.param(["verified"], 1, [2], id="just-before-the-end"),
    pytest.param(["returned"], 0, [2], id="after-the-end"),
    pytest.param(["read", "building", "built"], 1, [3, 4], id="until-the-first-build"),
])
async def test_newer_request_ends_the_recovery_check_and_is_built_once(ready, monkeypatch, moments, ended, builds):
    from app.analytics import sqlite_projection_store as storage
    from app.analytics.errors import ProjectionBuildCancelled

    f = ready
    f.pipeline.project_account(ACCOUNT)
    scheduler = InProcessProjectionScheduler(f.pipeline, worker_count=2)
    loop = asyncio.get_running_loop()
    verify, prepare, build = storage.recompute_generation, f.pipeline.prepare_questions, f.pipeline.build_candidate
    messages = iter([f"m-{chat}-1" for chat in range(3)])
    checks, built = [], []

    async def change():
        CreatorVaultRetention(f.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, next(messages))
        await scheduler.request_recovery(ACCOUNT, f.source.account_revision(ACCOUNT))

    def reach(moment):
        """Hold the work at this moment until the changes that belong to it are requested."""
        while moments and moments[0] == moment:
            moments.pop(0)
            asyncio.run_coroutine_threadsafe(change(), loop).result(TEST_WAIT_SECONDS)

    def held_verification(*args, **kwargs):
        reach("read")
        result = verify(*args, **kwargs)
        reach("verified")
        return result

    def held_check(account, revision, **options):
        try:
            checks.append(prepare(account, revision, **options))
        except ProjectionBuildCancelled:
            checks.append("ended")
            raise
        reach("returned")
        return checks[-1]

    def held_build(*args, **kwargs):
        reach("building")
        candidate = build(*args, **kwargs)
        built.append(candidate.source_revision)
        reach("built")
        return candidate

    monkeypatch.setattr(storage, "recompute_generation", held_verification)
    monkeypatch.setattr(f.pipeline, "prepare_questions", held_check)
    monkeypatch.setattr(f.pipeline, "build_candidate", held_build)
    try:
        await scheduler.request_recovery(ACCOUNT, 1)
        await asyncio.wait_for(scheduler._recovery_task, TEST_WAIT_SECONDS)
        state = await asyncio.wait_for(scheduler.wait(ACCOUNT), TEST_WAIT_SECONDS)
        assert state.availability == AvailabilityStatus.AVAILABLE
        assert not moments
        assert checks.count("ended") == ended
        assert built == builds
        assert f.stores.projections.database.active_generation(ACCOUNT).canonical_revision == builds[-1]
        assert not scheduler._recovery_requests and not scheduler._work
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_steady_requests_do_not_hold_off_the_build(ready, monkeypatch):
    f = ready
    f.pipeline.project_account(ACCOUNT)
    scheduler = InProcessProjectionScheduler(f.pipeline, worker_count=2)
    loop, checks = asyncio.get_running_loop(), []
    prepare, build = f.pipeline.prepare_questions, Mock(wraps=f.pipeline.build_candidate)

    def request_during_each_check(account, revision, **options):
        if not build.called and len(checks) < 10:
            checks.append(revision)
            with f.repositories.database.transaction() as db:
                advance(db)
            asyncio.run_coroutine_threadsafe(
                scheduler.request_recovery(account, revision + 1), loop).result(TEST_WAIT_SECONDS)
        return prepare(account, revision, **options)

    monkeypatch.setattr(f.pipeline, "prepare_questions", request_during_each_check)
    monkeypatch.setattr(f.pipeline, "build_candidate", build)
    try:
        await scheduler.request_recovery(ACCOUNT, 1)
        await asyncio.wait_for(scheduler._recovery_task, TEST_WAIT_SECONDS)
        state = await asyncio.wait_for(scheduler.wait(ACCOUNT), TEST_WAIT_SECONDS)
        assert state.availability == AvailabilityStatus.AVAILABLE
        assert checks == [1, 2]
        assert f.stores.projections.database.active_generation(ACCOUNT).canonical_revision == 3
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_full_queue_does_not_hold_off_the_build(monkeypatch):
    from app.analytics.errors import ProjectionBackpressure
    from app.analytics.pipeline import AnalyticsPipeline
    from app.canonical.read_models import AccountReadModel

    revisions = dict.fromkeys(["first", "second", "third"], 1)
    pipeline = AnalyticsPipeline(SimpleNamespace(
        account_exists=revisions.__contains__,
        account_read_model=lambda account: AccountReadModel(view_revision=revisions[account])))
    # One account is built and one waits. The queue refuses the third.
    scheduler = InProcessProjectionScheduler(pipeline, worker_count=1, queue_capacity=1)
    loop, may_build = asyncio.get_running_loop(), asyncio.Event()
    prepare, drain, schedule = pipeline.prepare_questions, scheduler._drain_account, scheduler.schedule
    checks, refused, admitted = [], [], []

    def request_during_each_check(account, revision, **options):
        if "third" not in admitted and checks.count("third") < 10:
            checks.append(account)
            revisions[account] += 1
            asyncio.run_coroutine_threadsafe(
                scheduler.request_recovery(account, revisions[account]), loop).result(TEST_WAIT_SECONDS)
        return prepare(account, revision, **options)

    async def hold_build(*args):
        await may_build.wait()
        await drain(*args)

    async def schedule_or_empty_the_queue(account, revision, **options):
        """The queue is full at this attempt and empty at the next check."""
        try:
            await schedule(account, revision, **options)
        except ProjectionBackpressure:
            refused.append(account)
            may_build.set()
            for other in revisions:
                await scheduler.wait(other)
            if "third" not in admitted:
                may_build.clear()
            raise
        admitted.append(account)
        if account == "third":
            may_build.set()

    monkeypatch.setattr(pipeline, "prepare_questions", request_during_each_check)
    monkeypatch.setattr(scheduler, "_drain_account", hold_build)
    monkeypatch.setattr(scheduler, "schedule", schedule_or_empty_the_queue)
    try:
        for account in revisions:
            await scheduler.request_recovery(account, 1)
        await asyncio.wait_for(scheduler._recovery_task, TEST_WAIT_SECONDS)
        for account in revisions:
            await asyncio.wait_for(scheduler.wait(account), TEST_WAIT_SECONDS)
        # The first check ends, the second meets the full queue, the third is followed by the build.
        assert checks.count("third") == 3
        assert refused.count("third") == 1
        assert {account: pipeline.projections.get(account).source_revision for account in revisions} == revisions
    finally:
        may_build.set()
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize("checking", [False, True])
async def test_newer_request_for_a_current_analysis_builds_nothing(ready, monkeypatch, checking):
    from app.analytics import sqlite_projection_store as storage

    f = ready
    with f.repositories.database.transaction() as db:
        advance(db)
    f.pipeline.project_account(ACCOUNT)
    scheduler = InProcessProjectionScheduler(f.pipeline, worker_count=2)
    check, build = Mock(wraps=f.pipeline.prepare_questions), Mock(wraps=f.pipeline.build_candidate)
    monkeypatch.setattr(f.pipeline, "prepare_questions", check)
    monkeypatch.setattr(f.pipeline, "build_candidate", build)
    loop, newer = asyncio.get_running_loop(), [2]
    prepare_epoch, verify = scheduler._ensure_publication_epoch, storage.recompute_generation

    async def request():
        while newer:
            await scheduler.request_recovery(ACCOUNT, newer.pop())

    async def request_while_waiting():
        await request()
        return await prepare_epoch()

    def request_while_checking(*args, **kwargs):
        asyncio.run_coroutine_threadsafe(request(), loop).result(TEST_WAIT_SECONDS)
        return verify(*args, **kwargs)

    if checking:
        monkeypatch.setattr(storage, "recompute_generation", request_while_checking)
    else:
        monkeypatch.setattr(scheduler, "_ensure_publication_epoch", request_while_waiting)
    try:
        await scheduler.request_recovery(ACCOUNT, 1)
        await asyncio.wait_for(scheduler._recovery_task, TEST_WAIT_SECONDS)
        state = await asyncio.wait_for(scheduler.wait(ACCOUNT), TEST_WAIT_SECONDS)
        assert state.availability == AvailabilityStatus.AVAILABLE
        build.assert_not_called()
        assert [call.args for call in check.call_args_list] == [(ACCOUNT, 1), (ACCOUNT, 2)][not checking:]
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_cancelled_published_read_keeps_storage_until_return(ready):
    from app.analytics.errors import ProjectionBackpressure, ProjectionCoordinatorClosed

    scheduler = InProcessProjectionScheduler(ready.pipeline, worker_count=1)
    started, release = Event(), Event()

    def held():
        started.set()
        assert release.wait(10)

    read = asyncio.create_task(scheduler.run_read(held))
    try:
        assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
        with pytest.raises(ProjectionBackpressure):
            await scheduler.run_read(lambda: None)
        assert not await scheduler.close(timeout=0)
        assert scheduler.detached_worker_count == 1
        with pytest.raises(ProjectionCoordinatorClosed):
            await scheduler.run_read(lambda: None)
    finally:
        release.set()
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_pending_arrivals_coalesce_while_a_published_read_is_open(ready, monkeypatch):
    from app.analytics.errors import ProjectionUnavailable
    from app.services.insights_service import _published

    f = ready
    f.scheduler = InProcessProjectionScheduler(f.pipeline, worker_count=1, queue_capacity=1)
    started, release = Event(), Event()
    revisions = []

    def hold(projection):
        started.set()
        assert release.wait(10)
        return projection.source_revision

    def record(*args, **kwargs):
        candidate = build(*args, **kwargs)
        revisions.append(candidate.source_revision)
        return candidate

    read = None
    try:
        await f.scheduler.start()
        await f.scheduler.wait(ACCOUNT)
        build = f.pipeline.build_candidate
        monkeypatch.setattr(f.pipeline, "build_candidate", record)
        read = asyncio.create_task(_published(f, ACCOUNT, hold))
        assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        for i in range(8):
            with f.repositories.database.transaction() as db:
                insert_message(db, "chat-0", f"arrival-{i}", NOW, 10+i)
                advance(db)
            revision = f.source.account_revision(ACCOUNT)
            await f.scheduler.schedule(ACCOUNT, revision)
        state = await asyncio.wait_for(f.scheduler.wait(ACCOUNT), TEST_WAIT_SECONDS)
        assert state.availability == AvailabilityStatus.AVAILABLE
        assert revisions == [revision]
        release.set()
        with pytest.raises(ProjectionUnavailable):
            await read
        cold_equal(f, f.stores.projections.get_artifact(ACCOUNT))
    finally:
        release.set()
        if read:
            await asyncio.gather(read, return_exceptions=True)
        assert await f.scheduler.close(timeout=10)


def test_summary_combines_repeated_exact_contributions(monkeypatch):
    import json
    from fractions import Fraction
    from app.analytics import summary_buckets as buckets
    from app.models.analytics import AnalyticsWindow, WindowScope

    instants = [buckets.timestamp(NOW + timedelta(minutes=i)) for i in range(10)]
    raw = json.dumps([[at, at, True, True, 1, 1, 1, 0, 0, "-1/3", "2/7", {}] for at in instants])
    values = []

    def observe(value):
        values.append(value)
        return Fraction(value)

    monkeypatch.setattr(buckets, "Fraction", observe)
    window = AnalyticsWindow(scope=WindowScope.ALL_TIME)
    totals = buckets.read(None, None, None, [(None, raw)], window)
    assert totals.confidence == Fraction(20, 7)
    assert totals.days == {NOW.date(): [Fraction(-10, 3), 10]}
    assert len(values) == 2


@pytest.mark.parametrize("messages", [1, 3])
def test_idle_question_rechecks_triggers_without_per_chat_queries(tmp_path, analytics_schema, monkeypatch, messages):
    import time_machine
    from app.analytics.question_connections import QuestionReadLease
    from app.analytics.query_runtime import QuestionResources
    from tests.continuous_analytics_fixture import cleanup, make_fixture
    from tests.test_analytics_evidence import policy

    f = make_fixture(tmp_path, schema=analytics_schema, messages=messages)
    now = [0.0]
    monkeypatch.setattr(f.source._tokens, "_clock", lambda: now[0])
    with time_machine.travel(NOW, tick=False):
        f.pipeline.project_account(ACCOUNT)
    resources = QuestionResources(f.source, f.pipeline, clock=lambda: NOW)
    reads = []
    execute = QuestionReadLease.execute

    def observe(lease, sql, *args):
        reads.append(sql)
        return execute(lease, sql, *args)

    monkeypatch.setattr(QuestionReadLease, "execute", observe)
    plan = dict(question="no_later_creator_reply.v1", timezone="UTC",
                start=NOW-timedelta(days=9), end=NOW, cutoff=NOW)
    try:
        warm = resources.execute(policy(ACCOUNT), plan)
        reads.clear()
        now[0] += 60
        idle = resources.execute(policy(ACCOUNT), plan)
        assert idle.page == warm.page
        assert sum("analytics_source_token_*" in sql for sql in reads) == 1
        assert sum("selected_analysis_messages" in sql for sql in reads) == 1
    finally:
        resources.close()
        cleanup(f)


@pytest.mark.asyncio
async def test_missed_notification_is_recovered_with_normal_admission(ready):
    scheduler = InProcessProjectionScheduler(ready.pipeline)
    try:
        await scheduler.start()
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
        ready.source.loaded.clear()
        with ready.repositories.database.transaction() as db:
            insert_message(db, 'chat-1', 'new', NOW-timedelta(hours=1), 4)
            advance(db)
        await scheduler.reconcile_once()
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
        assert ready.source.loaded == ['chat-1']
        assert ready.source.full_reads == 0
        cold_equal(ready, ready.pipeline.projections.get_artifact(ACCOUNT))
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_creator_deletion_without_notification_is_recovered(ready):
    scheduler = InProcessProjectionScheduler(ready.pipeline)
    try:
        await scheduler.start()
        await scheduler.wait(ACCOUNT)
        revision = ready.source.account_revision(ACCOUNT)
        CreatorVaultRetention(ready.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, 'm-1-1')
        assert ready.source.account_revision(ACCOUNT) == revision + 1
        await scheduler.reconcile_once()
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
        artifact = ready.pipeline.projections.get_artifact(ACCOUNT)
        assert len(artifact.projection.message_enrichments) == 8
        cold_equal(ready, artifact)
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_idle_expiry_rebuilds_surviving_messages(ready):
    with ready.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET sent_at=? WHERE message_id='m-0-0'",
                   ((NOW-timedelta(days=89)).isoformat(),))
    scheduler = InProcessProjectionScheduler(ready.pipeline)
    try:
        await scheduler.start()
        await scheduler.wait(ACCOUNT)
        ready.clock.now += timedelta(days=2)
        await scheduler.reconcile_once()
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
        artifact = ready.pipeline.projections.get_artifact(ACCOUNT)
        assert len(artifact.projection.message_enrichments) == 8
        cold_equal(ready, artifact)
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_periodic_reconciliation_runs_without_queries_and_stops_on_close(ready):
    scheduler = InProcessProjectionScheduler(ready.pipeline, reconciliation_interval=0.05)
    try:
        await scheduler.start()
        await scheduler.wait(ACCOUNT)
        with ready.repositories.database.transaction() as db:
            insert_message(db, 'chat-1', 'new', NOW-timedelta(hours=1), 4)
            advance(db)
        async with asyncio.timeout(15):
            while True:
                state = scheduler.state(ACCOUNT)
                if state.availability == AvailabilityStatus.AVAILABLE and state.attempted_revision == 2:
                    break
                await asyncio.sleep(0.025)
        assert len(ready.pipeline.projections.get(ACCOUNT).message_enrichments) == 10
    finally:
        assert await scheduler.close(timeout=10)
    assert scheduler._reconciliation_task.done()
    await scheduler.reconcile_once()
    assert scheduler.closed


@pytest.mark.asyncio
async def test_reconciliation_does_not_bypass_analysis_authorization(ready, monkeypatch):
    import app.analytics.licensed_pipeline as licensed
    from app.security.runtime_policy import RuntimeAuthorizationDenied

    def denied(*args):
        raise RuntimeAuthorizationDenied('Analysis is not authorized')
    monkeypatch.setattr(licensed, '_auth_store', lambda path: object())
    monkeypatch.setattr(licensed, 'require_stored_analysis_run', denied)
    pipeline = licensed.LicensedAnalyticsPipeline(ready.source, projections=ready.stores.projections,
        enrichment=ready.pipeline.enrichment, clock=lambda: NOW)
    scheduler = InProcessProjectionScheduler(pipeline)
    try:
        await scheduler.start()
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.ERROR
        assert [a.calls for a in ready.analyzers] == [0, 0, 0]
        assert ready.source.loaded == []
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_licensed_analysis_starts_without_a_message_and_while_another_session_closes(ready, tmp_path, monkeypatch):
    import app.analytics.licensed_pipeline as licensed
    from app.persistence.auth import SQLiteAuthenticationStore
    from tests import test_analysis_restart_offline as authority_fixture

    monkeypatch.setattr(authority_fixture, "ACCOUNT", ACCOUNT)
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
    pipeline = licensed.LicensedAnalyticsPipeline(ready.source, projections=ready.stores.projections,
        enrichment=ready.pipeline.enrichment, clock=lambda: NOW)
    scheduler = InProcessProjectionScheduler(pipeline)
    try:
        await scheduler.start()
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
        assert len(pipeline.projections.get(ACCOUNT).message_enrichments) == 9
        closing.append("due")
        with ready.repositories.database.transaction() as db:
            insert_message(db, "chat-1", "older-history", NOW-timedelta(days=40), 4)
            advance(db)
        await scheduler.reconcile_once()
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
        assert closing == ["due", "done"]
        assert len(pipeline.projections.get(ACCOUNT).message_enrichments) == 10
        cold_equal(ready, pipeline.projections.get_artifact(ACCOUNT))

        calls = [analyzer.calls for analyzer in ready.analyzers]
        store.revoke_authorized_account_binding(ACCOUNT)
        with ready.repositories.database.transaction() as db:
            insert_message(db, "chat-1", "after-revocation", NOW-timedelta(hours=1), 5)
            advance(db)
        await scheduler.reconcile_once()
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.ERROR
        assert [analyzer.calls for analyzer in ready.analyzers] == calls
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_commit_notification_reads_only_the_account_head(ready):
    scheduler = InProcessProjectionScheduler(ready.pipeline)
    try:
        assert await scheduler.canonical_revision(ACCOUNT) == 1
        assert ready.source.loaded == [] and ready.source.full_reads == 0
    finally:
        assert await scheduler.close(timeout=10)


@pytest.mark.asyncio
async def test_periodic_recovery_survives_an_initial_storage_failure(ready, monkeypatch):
    from app.analytics.errors import ProjectionStorageUnavailable
    scheduler = InProcessProjectionScheduler(ready.pipeline, reconciliation_interval=0.05)
    ensure = scheduler._ensure_projection_storage
    attempts = 0
    async def transient_failure():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ProjectionStorageUnavailable()
        await ensure()
    monkeypatch.setattr(scheduler, '_ensure_projection_storage', transient_failure)
    try:
        with pytest.raises(ProjectionStorageUnavailable):
            await scheduler.start()
        async with asyncio.timeout(15):
            while scheduler.state(ACCOUNT).availability != AvailabilityStatus.AVAILABLE:
                await asyncio.sleep(0.025)
        assert attempts >= 2
    finally:
        assert await scheduler.close(timeout=10)
    assert scheduler._reconciliation_task.done()


def test_window_cut_excludes_midnight_and_preserves_exact_source_bound(ready):
    from app.analytics.historical_derivation import historical_retention_cutoff

    midnight = NOW.replace(hour=0) - timedelta(days=89)
    exact = NOW - timedelta(days=90)
    with ready.repositories.database.transaction() as db:
        for index, instant in enumerate((exact, exact + timedelta(microseconds=1), midnight,
                                          midnight + timedelta(microseconds=1))):
            insert_message(db, 'chat-0', f'boundary-{index}', instant)
    assert historical_retention_cutoff(NOW) == exact
    from app.analytics.pipeline import AnalyticsPipeline
    cold = AnalyticsPipeline(ready.source, clock=lambda: NOW)
    snapshot = ready.source.account_read_model(ACCOUNT)
    built = cold._build(ACCOUNT, snapshot, projection_generation=1)
    assert all(item.sent_at > exact for item in built.projection.message_enrichments)
    artifact = ready.pipeline.project_account(ACCOUNT).artifact
    first = min(item.sent_at for item in artifact.projection.message_enrichments)
    assert first > exact
    assert first == midnight + timedelta(microseconds=1)
    assert ready.stores.projections.retention_due_at(ACCOUNT) == first + timedelta(days=90)
    cold_equal(ready, artifact)


def _assert_window_private(ready):
    from app.analytics.graph_analysis_facts import instant

    cutoff = ready.clock.now - timedelta(days=90)
    with ready.stores.database.read() as db:
        rows = db.execute("""SELECT status, min(sent_at) FROM projection_generations
            JOIN selected_analysis_messages USING(generation_id)
            WHERE status IN ('active', 'retired') GROUP BY status""").fetchall()
    assert rows and all(instant(row[1]) > cutoff for row in rows)
    projection = ready.stores.projections.get(ACCOUNT)
    assert projection is not None
    assert all(item.sent_at > cutoff for item in projection.message_enrichments)
    return projection


@pytest.mark.asyncio
async def test_window_roll_serves_until_activation_and_retires_on_time(ready, monkeypatch):
    from app.analytics import retention_store
    from app.services.insights_service import _projection_is_current

    boundary = NOW.replace(hour=0) + timedelta(days=1)
    roll = boundary - timedelta(hours=1)
    oldest = boundary - timedelta(days=90) + timedelta(minutes=15)
    with ready.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'oldest', oldest)
        insert_message(db, 'chat-1', 'midnight', boundary - timedelta(days=89))

    class Timer:
        def __init__(self, delay, callback, args):
            self.when = ready.clock.now + timedelta(seconds=delay)
            self.fire = lambda: callback(*args)

        def start(self):
            pass

        def cancel(self):
            pass

    monkeypatch.setattr(retention_store, 'Timer', Timer)
    store = ready.stores.projections
    scheduler = InProcessProjectionScheduler(ready.pipeline)
    try:
        ready.clock.now = roll - timedelta(microseconds=1)
        await scheduler.start()
        await scheduler.wait(ACCOUNT)
        first = _assert_window_private(ready)
        assert first.creator_metrics.message_count == 11
        ready.source.loaded.clear()
        publish = store.publish_generation
        served = []

        def observe(*args, **kwargs):
            active = _assert_window_private(ready)
            assert _projection_is_current(active, ready, active.source_revision)
            served.append(active.projection_digest)
            assert not ready.pipeline._pending_questions.is_pending(ACCOUNT)
            return publish(*args, **kwargs)

        monkeypatch.setattr(store, 'publish_generation', observe)
        ready.clock.now = roll
        timer = store._retention_timers[ACCOUNT]
        if timer.when <= roll:
            timer.fire()
        await scheduler.reconcile_once()
        assert (await scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
        assert served == [first.projection_digest]
        assert ready.source.loaded == ['chat-0', 'chat-1']
        current = _assert_window_private(ready)
        assert current.creator_metrics.message_count == 9
        assert current.projection_generation > first.projection_generation
        assert current.pipeline_revision != first.pipeline_revision
        assert current.source_revision == first.source_revision
        cold_equal(ready, store.get_artifact(ACCOUNT))
        # A cancelled predecessor wake can arrive after the swap.
        timer.fire()
        assert store._retention_timers[ACCOUNT].when == oldest + timedelta(days=90)
        for now in (boundary, oldest + timedelta(days=90), roll - timedelta(days=1)):
            ready.clock.now = now
            timer = store._retention_timers[ACCOUNT]
            if timer.when <= now:
                timer.fire()
            assert _assert_window_private(ready).projection_digest == current.projection_digest
            await scheduler.reconcile_once()
            await scheduler.wait(ACCOUNT)
            assert served == [first.projection_digest]
    finally:
        assert await scheduler.close()


@pytest.mark.asyncio
async def test_window_late_roll_refuses_clears_and_recovers(ready):
    from app.analytics.projection_store import CLEAR_PIPELINE_REVISION

    with ready.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'expired', NOW - timedelta(days=89))
    scheduler = InProcessProjectionScheduler(ready.pipeline)
    try:
        await scheduler.start()
        await scheduler.wait(ACCOUNT)
        assert _assert_window_private(ready).creator_metrics.message_count == 10
        ready.clock.now += timedelta(days=2)
        assert ready.stores.projections.get(ACCOUNT) is None
        assert ready.stores.database.active_generation(ACCOUNT).pipeline_revision == CLEAR_PIPELINE_REVISION
        await scheduler.reconcile_once()
        await scheduler.wait(ACCOUNT)
        assert _assert_window_private(ready).creator_metrics.message_count == 9
    finally:
        assert await scheduler.close()


_ROLL = NOW.replace(hour=23)
_DUE = _ROLL + timedelta(minutes=75)
_TICK = timedelta(microseconds=1)


@pytest.fixture
def roll_account(ready):
    ready.clock.now = _ROLL - _TICK
    with ready.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'edge', _DUE - timedelta(days=90), 8)
    return ready


def _expired_rows(database, now):
    from app.analytics.graph_analysis_facts import instant

    with database.read() as db:
        rows = db.execute("""SELECT status, min(sent_at) FROM projection_generations
            JOIN selected_analysis_messages USING(generation_id)
            WHERE status IN ('active', 'retired') GROUP BY status""")
        return [status for status, first in rows if instant(first) + timedelta(days=90) <= now]


@pytest.fixture
async def roll_runtime(roll_account, monkeypatch):
    from app.services import insights_service

    f = roll_account
    f.scheduler, f.message_analysis = InProcessProjectionScheduler(f.pipeline), None
    monkeypatch.setattr(insights_service, 'analytics_runtime', lambda source=None: f)
    try:
        await f.scheduler.start()
        assert (await f.scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
        yield f
    finally:
        assert await f.scheduler.close()


@pytest.mark.asyncio
async def test_roll_summary_refuses_selection_swap(roll_runtime, monkeypatch):
    from app.services.insights_service import build_analytics_update

    f = roll_runtime
    f.clock.now = _ROLL
    candidate = f.pipeline.build_candidate(ACCOUNT, publication_epoch=f.scheduler._publication_epoch)
    select = f.stores.projections._startup_active_row
    selections = []

    def activate_after_selection(*args, **kwargs):
        generation = select(*args, **kwargs)
        selections.append(generation['generation_id'])
        if len(selections) == 1:
            f.scheduler._publish_if_open(candidate)
        return generation

    monkeypatch.setattr(f.stores.projections, '_startup_active_row', activate_after_selection)
    from app.analytics.errors import ProjectionUnavailable
    with pytest.raises(ProjectionUnavailable):
        await build_analytics_update(ACCOUNT, None, None)
    assert selections
    update = await build_analytics_update(ACCOUNT, None, None)
    _check_stored_messages(f, update, 9)


def _check_stored_messages(f, update, expected):
    def check(projection):
        assert projection.source_revision == update.source_revision
        assert len(projection.message_enrichments) == update.creator_metrics.message_count == expected
        return True

    assert f.stores.projections.published_read(ACCOUNT, check)


@pytest.mark.asyncio
@pytest.mark.parametrize('loses_message', [True, False])
async def test_roll_arrival_crosses_cut_without_reconciliation(roll_runtime, monkeypatch, loses_message):
    from app.services.insights_service import build_analytics_update

    f = roll_runtime
    with f.repositories.database.transaction() as db:
        if not loses_message:
            db.execute("UPDATE account_messages SET sent_at=? WHERE message_id='edge'", (NOW.isoformat(),))
        insert_message(db, 'chat-0', 'arrival', f.clock.now, 9)
        advance(db)
    build = f.pipeline.build_candidate
    cuts = []

    def cross(*args, **kwargs):
        candidate = build(*args, **kwargs)
        cuts.append(candidate.pipeline_revision)
        f.clock.now = _ROLL
        return candidate

    monkeypatch.setattr(f.pipeline, 'build_candidate', cross)
    await f.scheduler.schedule(ACCOUNT, f.source.account_revision(ACCOUNT))
    assert (await f.scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
    assert len(cuts) == 2 and cuts[0] != cuts[1] == f.pipeline.pipeline_revision
    update = await build_analytics_update(ACCOUNT, None, None)
    _check_stored_messages(f, update, 10 if loses_message else 11)
    cold_equal(f, f.stores.projections.get_artifact(ACCOUNT))


@pytest.mark.parametrize('hour, newer', [(12, False), (12, True), (22, False)])
def test_roll_question_uses_published_cut(tmp_path, analytics_schema, hour, newer):
    import json
    from datetime import datetime, timezone
    from app.analytics.evidence import EvidenceUnavailable
    from app.analytics.query_runtime import QuestionResources
    from tests.continuous_analytics_fixture import make_fixture
    from tests.test_analytics_evidence import policy
    from tests.test_history_kind_adoption import synthetic_kind

    now = (datetime.now(timezone.utc) + timedelta(days=2)).replace(hour=hour, minute=0, second=0, microsecond=0)
    f = make_fixture(tmp_path, now=now, messages=0, schema=analytics_schema)
    at = now - timedelta(days=89, hours=18)
    with f.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'edge', at)
        db.execute("UPDATE account_messages SET event_kind_json=? WHERE message_id='edge'",
                   (json.dumps(synthetic_kind()),))
        if newer:
            insert_message(db, 'chat-1', 'newer', now - timedelta(days=1))
    resources = QuestionResources(f.source, f.pipeline, clock=lambda: f.clock.now)
    try:
        f.pipeline.project_account(ACCOUNT)
        request = dict(question='no_later_creator_reply.v1', timezone='UTC',
                       start=at-timedelta(hours=1), end=at+timedelta(hours=1), cutoff=now)
        who = policy(ACCOUNT)
        if hour == 22:
            f.clock.now = now.replace(hour=23)
        result = resources.execute(who, request)
        assert result.question.retention_cutoff_exclusive == now.replace(hour=0) - timedelta(days=89)
        assert result.question.selection_clipped_by_retention == (hour == 12)
        assert len(result.page.rows) == int(hour == 22)
        if hour == 22:
            reference = result.page.rows[0].evidence[0]
            assert reference.sent_at == at
            resources.resolve(who, reference)
            f.clock.now = at + timedelta(days=90)
            with pytest.raises(EvidenceUnavailable):
                resources.resolve(who, reference)
    finally:
        resources.close()
        f.stores.projections.close()


def test_roll_restore_excludes_expired_predecessor(roll_account, tmp_path):
    from app.analytics.database import ProjectionsDatabase
    from app.persistence.backup import backup_canonical_database, backup_projections_database
    from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers

    f = roll_account
    f.pipeline.project_account(ACCOUNT)
    f.clock.now = _ROLL
    assert f.pipeline.project_account(ACCOUNT).changed
    assert _expired_rows(f.stores.database, _DUE) == ['retired']
    canonical, projections = tmp_path / 'c.backup', tmp_path / 'p.backup'
    backup_canonical_database(f.repositories.database, canonical)
    backup_projections_database(f.stores.database, projections)
    target = tmp_path / 'restored' / 'analytics.sqlite3'
    _, manifest = restore_backup_pair_with_deletion_barriers(
        canonical, target.with_name('canonical.sqlite3'), projections_backup=projections,
        projections_destination=target, now=_DUE)
    if manifest is None:
        assert not target.exists()
    else:
        assert not _expired_rows(ProjectionsDatabase(target), _DUE)


@pytest.mark.asyncio
async def test_roll_reconcile_purges_without_timer_or_read(roll_runtime):
    f = roll_runtime
    f.clock.now = _ROLL
    await f.scheduler.reconcile_once()
    await f.scheduler.wait(ACCOUNT)
    assert _expired_rows(f.stores.database, _DUE) == ['retired']
    f.clock.now = _DUE
    await f.scheduler.reconcile_once()
    await f.scheduler.wait(ACCOUNT)
    assert not _expired_rows(f.stores.database, _DUE)


@pytest.mark.asyncio
async def test_roll_summary_rechecks_after_assembly(roll_runtime, monkeypatch):
    from app.analytics.errors import ProjectionUnavailable
    from app.services import insights_service

    f = roll_runtime
    f.clock.now = _DUE - _TICK
    assemble = insights_service._analytics_update_from_projection
    calls = []

    def expire(*args, **kwargs):
        result = assemble(*args, **kwargs)
        calls.append(True)
        f.clock.now = _DUE
        timer = f.stores.projections._retention_timers[ACCOUNT]
        timer.function(*timer.args)
        return result

    monkeypatch.setattr(insights_service, '_analytics_update_from_projection', expire)
    with pytest.raises(ProjectionUnavailable):
        await insights_service.build_analytics_update(ACCOUNT, None, None)
    assert calls == [True]


@pytest.mark.asyncio
async def test_roll_expiry_after_canonical_advance(roll_runtime):
    f = roll_runtime
    with f.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'arrival', f.clock.now, 9)
        advance(db)
    f.clock.now = _DUE
    timer = f.stores.projections._retention_timers[ACCOUNT]
    timer.function(*timer.args)
    assert not _expired_rows(f.stores.database, _DUE)
    await f.scheduler.reconcile_once()
    assert (await f.scheduler.wait(ACCOUNT)).availability == AvailabilityStatus.AVAILABLE
    assert f.stores.projections.get(ACCOUNT).creator_metrics.message_count == 10


def test_roll_startup_purges_orphan_after_validation(roll_account, monkeypatch):
    from app.analytics.retention_store import RetentionBoundSQLiteAnalyticsProjectionStore

    f = roll_account

    def interrupt(point, generation):
        if point == 'validated':
            raise RuntimeError('interrupted')

    f.stores.projections.crash_hook = interrupt
    with pytest.raises(RuntimeError, match='interrupted'):
        f.pipeline.project_account(ACCOUNT)
    f.stores.projections.close()
    f.clock.now = _DUE
    monkeypatch.setattr('app.analytics.sqlite_projection_store.process_is_definitely_dead', lambda pid: True)
    revived = RetentionBoundSQLiteAnalyticsProjectionStore(
        f.stores.database.path, activation=f.repositories.projection_activation,
        canonical_identity_reader=f.source.read_identity, clock=lambda: f.clock.now)
    try:
        assert not _expired_rows(revived.database, _DUE)
        assert revived.get(ACCOUNT) is None
    finally:
        revived.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['stage', 'purge', 'delete_on_retry'])
async def test_roll_summary_reverifies_same_generation(roll_runtime, monkeypatch, operation):
    from app.analytics.errors import ProjectionUnavailable
    from app.services.insights_service import build_analytics_update

    f = roll_runtime
    store = f.stores.projections
    f.clock.now = _ROLL
    if operation == 'purge':
        await f.scheduler.reconcile_once()
        await f.scheduler.wait(ACCOUNT)
        f.clock.now = _DUE - _TICK
        assert _expired_rows(store.database, _DUE) == ['retired']

    active = store.database.active_generation(ACCOUNT).generation_id
    verify = store._validate_read
    attempts = []
    staged = None

    def interleave(publication, *args, **kwargs):
        nonlocal staged
        attempts.append(publication['generation_id'])
        if len(attempts) == 1:
            if operation == 'purge':
                f.clock.now = _DUE
                store.reconcile_retention()
            else:
                # Staging performs its own read outside the Summary retry.
                with monkeypatch.context() as staging:
                    staging.setattr(store, '_validate_read', verify)
                    staged = f.pipeline.build_candidate(ACCOUNT, publication_epoch=f.scheduler._publication_epoch)
        elif operation == 'delete_on_retry':
            CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-1-1')
        return verify(publication, *args, **kwargs)

    monkeypatch.setattr(store, '_validate_read', interleave)
    try:
        if operation == 'delete_on_retry':
            with pytest.raises(ProjectionUnavailable):
                await build_analytics_update(ACCOUNT, None, None)
        else:
            update = await build_analytics_update(ACCOUNT, None, None)
        assert attempts == [active, active]
        if operation != 'delete_on_retry':
            monkeypatch.setattr(store, '_validate_read', verify)
            _check_stored_messages(f, update, 9 if operation == 'purge' else 10)
    finally:
        if staged is not None:
            f.pipeline.discard_candidate(staged)


@pytest.mark.parametrize('interruption', ['validated', 'intent_reserved', 'canonical_completed'])
def test_roll_restore_rejects_expired_interrupted_publication(roll_account, tmp_path, interruption):
    from app.persistence.backup import backup_canonical_database, backup_projections_database
    from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers

    f = roll_account
    store = f.stores.projections

    def interrupt(point, generation):
        if point == interruption:
            raise InterruptedError(generation)

    store.crash_hook = interrupt
    with pytest.raises(InterruptedError) as stopped:
        f.pipeline.project_account(ACCOUNT)
    generation = stopped.value.args[0]
    canonical, projections = tmp_path / 'c.backup', tmp_path / 'p.backup'
    backup_canonical_database(f.repositories.database, canonical)
    backup_projections_database(store.database, projections)

    f.clock.now = _DUE
    store.reconcile_retention()
    expected = 'validated' if interruption == 'validated' else 'activation_pending'
    assert store._generation(generation)['status'] == expected
    target = tmp_path / 'restored' / 'analytics.sqlite3'
    _, manifest = restore_backup_pair_with_deletion_barriers(
        canonical, target.with_name('canonical.sqlite3'), projections_backup=projections,
        projections_destination=target, now=_DUE)
    assert manifest is None
    assert not target.exists()


@pytest.mark.parametrize("horizon", [90, 365])
def test_exact_source_deadline_survives_indexed_retention(ready, horizon):
    from datetime import timezone
    from app.analytics.historical_derivation import historical_retention_cutoff, source_time_is_authorized

    db = ready.repositories.database
    retention = CreatorVaultRetention(db, clock=lambda: ready.clock.now)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=horizon, creator_action_ref="choose")
    sent = (NOW - timedelta(days=88) + timedelta(microseconds=123456)).astimezone(
        timezone(timedelta(hours=5, minutes=30)))
    with db.transaction() as cx:
        insert_message(cx, 'chat-0', 'oldest', sent)
        advance(cx)
    ready.pipeline.project_account(ACCOUNT)
    due = sent.astimezone(timezone.utc) + timedelta(days=90)
    assert ready.stores.projections.retention_due_at(ACCOUNT) == due
    for us in (-1, 0, 1):
        instant = due + timedelta(microseconds=us)
        assert source_time_is_authorized(sent, cutoff=historical_retention_cutoff(instant)) is (us < 0)
        removed = retention.enforce(ACCOUNT, now=instant)
        assert removed == (['oldest'] if horizon == 90 and us == 0 else [])
    if horizon == 365:
        with db.read() as cx:
            assert cx.execute("SELECT 1 FROM account_messages WHERE message_id='oldest'").fetchone()
        assert ready.stores.projections.retention_due_at(ACCOUNT) == due


@pytest.mark.parametrize("forward", [True, False])
def test_dense_midpoint_shift_uses_verified_rows(tmp_path, analytics_schema, monkeypatch, forward):
    from app.analytics import publication_results as results
    from app.persistence.database import _TrackedConnection
    from tests.continuous_analytics_fixture import cleanup, make_fixture

    f = make_fixture(tmp_path, conversations=2, messages=0, schema=analytics_schema)
    start = NOW - timedelta(hours=1)
    before, after = (40, 60) if forward else (60, 40)
    try:
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "start", start)
            insert_message(db, "chat-0", "end", start + timedelta(seconds=before))
            for i, second in enumerate([20, 20.000001, *([25] * 128), 30, 30.000001]):
                insert_message(db, f"chat-{i % 2}", f"point-{i}", start + timedelta(seconds=second), i)
            advance(db)
        f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
        with f.repositories.database.transaction() as db:
            for mid, second in (("end", after), ("point-3", 15)):
                db.execute("UPDATE account_messages SET sent_at=? WHERE message_id=?",
                           ((start + timedelta(seconds=second)).isoformat(), mid))
            advance(db)
        original = _TrackedConnection.execute
        ranges = []

        def observe(db, statement, *args, **kwargs):
            if "FROM analysis_messages m" in statement and "analysis_mentions" in statement:
                ranges.append(True)
            return original(db, statement, *args, **kwargs)

        with monkeypatch.context() as scoped:
            scoped.setattr(_TrackedConnection, "execute", observe)
            scoped.setattr(results, "compute", lambda *a: pytest.fail("unexpected full fold"))
            candidate = f.pipeline.build_candidate(ACCOUNT)
            f.pipeline.publish_candidate(candidate)
        cold_equal(f, candidate.artifact())

        def stored():
            with f.stores.database.read() as db:
                return tuple(db.execute("""SELECT window_totals,reply_index FROM analysis_publications
                    JOIN projection_generations USING(generation_id) WHERE status='active'""").fetchone())

        updated = stored()
        f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT, full_rebuild=True))
        assert stored() == updated
        assert not ranges
    finally:
        cleanup(f)
