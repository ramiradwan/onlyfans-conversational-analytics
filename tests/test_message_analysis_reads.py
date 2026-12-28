"""What the app answers from the analysis rows while messages are counted, arrive and are removed."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import json
from threading import Event, current_thread
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.analytics import runtime as analytics_runtime
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.graph_analysis_versions import remove_left_versions
from app.analytics.message_analysis import follow, thread as thread_module
from app.analytics.message_analysis.read import NEVER, MessageAnalysisUnavailable
from app.analytics.message_analysis.position import RESULT_RETENTION
from app.analytics.message_analysis.rows import DAY_US, MILLION, microseconds, moment
from app.analytics.opaque_refs import account_ref, conversation_ref, message_ref
from app.analytics.query_cursor import StaleQuestionCursor
from app.analytics.query_execution import QuestionBudget, QuestionCancelled, QuestionLimitExceeded, QuestionLimits
from app.analytics.query_runtime import PricingNotQualified, QuestionResources
from app.analytics.pipeline import AnalyticsPipeline
from app.api import activation
from app.api.dependencies import get_authenticated_account_session
from app.api.endpoints import insights
from app.api.security import csrf_token
from app.models.insights import AnalyticsUpdate
from app.persistence import database as database_module
from app.protocol.payloads import PublicationHeads
from app.security import analysis_authorization
from app.services import insights_service
from tests.analytics_coverage_fixture import seed_coverage
from tests.message_analysis_fixture import (
    World, check_equal, differences, event_kind, expected_summary, published, stamp, stored_rows, summary,
)
from tests.test_analytics_evidence import policy
from tests.test_message_analysis import UNLUCKY, change_rows, follower, reason, runtime, value, wait_until  # noqa: F401
from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]

VERSIONS = "messages", "metrics", "relationships", "ranks", "minutes"
RETIREMENT_STEPS = ("lookup", "mentions", *VERSIONS)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """Two accounts at the time of the test, because the app's own clocks also run in some of them."""
    world = World(tmp_path_factory.mktemp("template"), ("first", "second"), archive=True,
                  now=datetime.now(timezone.utc).replace(microsecond=0))
    for account in world.accounts:
        world.fill(account, 50, 5)
    world.follow()
    return world


@pytest.fixture
def world(template, tmp_path, request, monkeypatch):
    if getattr(request, "param", None) == "durable":
        # Publication leases require the app's normal FULL synchronous mode.
        from tests import message_analysis_fixture
        monkeypatch.setattr(message_analysis_fixture, "without_flushing", lambda _: None)
    return template.copy(tmp_path / "world")


@pytest.fixture
def between(monkeypatch):
    """Read, and do something in another thread just before one of the statements. Return the answer and the statements."""
    reader, work = current_thread(), SimpleNamespace(statements=None)

    class Connection(database_module._TrackedConnection):
        def execute(self, sql, parameters=(), /):
            if current_thread() is reader and work.statements is not None and self.in_transaction:
                if len(work.statements) == work.at:
                    with ThreadPoolExecutor(1) as other:
                        other.submit(work.act).result()
                work.statements.append(sql)
            return super().execute(sql, parameters)

    def run(read, at=None, act=None):
        work.statements, work.at, work.act = [], at, act
        try:
            return read(), work.statements
        finally:
            work.statements = None

    monkeypatch.setattr(database_module, "_TrackedConnection", Connection)
    return run


def chats(values) -> dict:
    return {metrics.conversation_ref: metrics.model_dump() for metrics in values.conversation_metrics}


def test_an_answer_holds_no_message_that_was_removed_while_it_was_made(world, between):
    """The removal comes before each statement of the reads in turn, up to the last look at the messages."""
    first, thread = world.accounts[0], follower(world)

    def answer(values):
        return summary(values, None, None), chats(values)

    def remove():
        message = world.pick(first)
        world.retention.delete_message("first", message["message_id"])
        world.add_message(first, message["chat_id"], world.now)

    def remove_and_follow():
        remove()
        world.follow()

    _, statements = between(lambda: thread.read("first", answer, TEST_WAIT_SECONDS))
    last = max(number for number, sql in enumerate(statements) if "safety_revision" in sql)
    assert last > 20
    for at in range(last + 1):
        given, _ = between(lambda: thread.read("first", answer, TEST_WAIT_SECONDS), at, remove_and_follow)
        projection, failed = published(world, first)
        wrong = list(differences(given, (expected_summary(projection, failed, None, None), chats(projection))))
        assert given[1] and not wrong, (at, statements[at], wrong[:3])
        # The rows haven't followed yet, so nothing is answered.
        with pytest.raises(MessageAnalysisUnavailable, match="behind"):
            between(lambda: thread.read("first", answer, 0), at, remove)
        world.follow()


def test_summary_uses_day_totals_when_the_window_contains_every_counted_message(tmp_path, between):
    world = World(tmp_path, ("first", "second"), unlucky=UNLUCKY)
    first, second = world.accounts
    start, end = world.now - timedelta(days=4, hours=19), world.now - timedelta(hours=3)
    middle = start + (end - start) / 2
    with world.opened():
        chat, other = world.add_chat(first), world.add_chat(first)
        world.add_message(second, world.add_chat(second), middle, text="Thanks #travel @other")
        for at in (start - timedelta(hours=1), middle, end + timedelta(hours=1)):
            world.add_message(first, chat, at, text="Hello" + UNLUCKY)
        for at, inbound in ((start, True), (start, False), (start, True), (middle, False), (end, True), (end, False)):
            world.add_message(first, chat, at, inbound=inbound, text="Hello #work @one @one")
        world.add_message(first, other, end, text="Thanks #travel")
        world.follow()
        projection, failed = published(world, first)
        assert len(failed) == 3
        with world.read(first) as values:
            for low, high in ((None, None), (start, end), (start, middle), (middle, end), (end, end)):
                given, statements = between(lambda: summary(values, low, high))
                wrong = list(differences(given, expected_summary(projection, failed, low, high)))
                assert not wrong, wrong[:3]
                if low in (None, start) and high in (None, end):
                    assert not any("previous_inbound" in statement for statement in statements)


def test_what_is_told_of_a_counted_period_stays_the_same_while_older_messages_are_counted(world, monkeypatch):
    monkeypatch.setattr(follow, "ANALYZED", 6)
    world.analyzer.unlucky = UNLUCKY
    world.rows.path.unlink()
    world.open(world.folder)
    first, given, told = world.accounts[0], {}, []

    def period(values, start):
        found = summary(values, moment(start), None)
        return {name: found[name] for name in ("topics", "sentiment_trend", "response_time_metrics", "requested_window")} | {
            name: found["slice_provenance"][name] for name in ("topics", "sentiment_trend", "response_time_metrics")}

    with world.opened():
        while world.follow(1):
            if reason(world, first) not in (None, "filling"):
                continue
            with world.read(first) as values:
                if values.counted_from in (0, NEVER):
                    assert values.heads["counting"] == (dict(counted_from=None, days=[]) if values.counted_from else None)
                    continue
                told.append(values.heads)
                assert values.creator_metrics is None and values.graph is None
                for start in (values.counted_from, (values.counted_from // DAY_US + 1) * DAY_US, values.counted_from + 3 * DAY_US):
                    given[start] = period(values, start)
        assert len(given) > 10 and len({heads["metrics"] for heads in told}) == 1
        with world.read(first) as values:
            for start, answer in given.items():
                assert not list(differences(answer, period(values, start))), moment(start)
            assert values.heads["counting"] is None and values.heads["metrics"] != told[0]["metrics"]
            trend = summary(values, None, None)["sentiment_trend"]["trend"]
    days = [(point["date"], point["sentiment_score"], point["message_count"]) for point in trend]
    for heads in told:
        heads["counting"]["removals"] = 0
        counting = PublicationHeads.model_validate_json(json.dumps(heads | dict(findings=""))).model_dump()["counting"]
        assert [tuple(day.values()) for day in counting["days"]] == [day for day in days if day[0] >= counting["counted_from"]]
    assert len(told[-1]["counting"]["days"]) > 10


def test_a_change_moves_the_marker_also_when_the_number_of_messages_stays(world):
    first, thread = world.accounts[0], follower(world)
    chat = world.pick(first)["chat_id"]
    message = world.add_message(first, chat, world.now, text="One")
    world.follow()
    markers = [thread.heads("first", None)["metrics"]]
    world.retention.delete_message("first", message)
    world.add_message(first, chat, world.now, text="Another")
    world.follow()
    markers.append(thread.heads("first", None)["metrics"])
    change_rows(world, "UPDATE message_analysis_accounts SET repairs=repairs+1")
    markers.append(thread.heads("first", None)["metrics"])
    assert len(set(markers)) == 3
    # While the rows can't answer, what a page knows stands, and a page that knows nothing gets no marker.
    world.add_message(first, chat, world.now)
    assert thread.heads("first", dict(metrics="shown", counting=None))["metrics"] == "shown"
    for known in (None, dict(disk_full=True)):
        assert thread.heads("first", known) == dict(disk_full=False)


def test_the_place_of_the_filler_within_one_second(tmp_path, monkeypatch):
    """The filler goes by the text of the time, and that puts a whole second after its fractions."""
    monkeypatch.setattr(follow, "ANALYZED", 1)
    world = World(tmp_path)
    first = world.accounts[0]
    second = world.now - timedelta(days=2)
    chat = world.add_chat(first)
    for fraction in (0, 500_000, 250_000, 750_000):
        world.add_message(first, chat, second + timedelta(microseconds=fraction))
    total, refused = 4, 0
    with world.opened():
        while world.follow(1):
            if reason(world, first) not in (None, "filling"):
                continue
            missing = total - len(stored_rows(world, first))
            with world.read(first) as values:
                for fraction in range(0, MILLION, 250_000):
                    start = microseconds(second) + fraction
                    try:
                        values.require_filled(start)
                    except MessageAnalysisUnavailable:
                        refused += 1
                    else:
                        assert not missing, "a message without a row is part of the period"
    assert refused and not missing


@pytest.fixture
def client(world, runtime, monkeypatch):  # noqa: F811
    """The routes for the first account, over the app's own composition."""
    app = FastAPI()
    app.include_router(insights.router)
    app.dependency_overrides[get_authenticated_account_session] = lambda: policy("first")
    app.dependency_overrides[activation.require_activated_runtime] = lambda: None
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda *source: analytics_runtime.analytics_runtime())
    with TestClient(app) as client:
        client.headers["x-csrf-token"] = csrf_token(policy("first"))
        yield client


def composed(runtime, enabled):  # noqa: F811
    configured = runtime(enabled)
    configured.pipeline.projections.ensure_ready()
    return configured


def full(client, **period):
    response = client.get("/api/v1/insights/full", params={name: when.isoformat() for name, when in period.items()})
    return response.status_code, response.json()


def test_the_routes_answer_from_the_rows_and_wait_for_the_newest_change(world, runtime, client, monkeypatch):  # noqa: F811
    first, rows, refused = world.accounts[0], composed(runtime, True).message_analysis, []
    read = rows._read

    def follow_after_a_refusal(*args):
        try:
            return read(*args)
        except MessageAnalysisUnavailable as error:
            refused.append(error.reason)
            world.follow()
            raise

    def change():
        message = world.pick(first)
        world.retention.delete_message("first", message["message_id"])
        world.add_message(first, message["chat_id"], world.now)

    monkeypatch.setattr(rows, "_read", follow_after_a_refusal)
    # The rows are made within the read here, and that time isn't part of its wait.
    monkeypatch.setattr(thread_module, "monotonic", lambda: 0.0)
    for days in (None, 7):
        change()
        start = None if days is None else world.now - timedelta(days=days)
        status, answer = full(client, **({} if days is None else {"start_date": start}))
        assert status == 200, answer
        projection, failed = published(world, first)
        expected = AnalyticsUpdate.model_validate(expected_summary(projection, failed, start, None)).model_dump(mode="json")
        assert not list(differences(answer, expected))
        change()
        saved = insights_service.saved_metrics("first")
        projection, _ = published(world, first)
        assert saved.keys() == {"source_revision", "creator_metrics", "conversation_metrics"}
        assert saved["creator_metrics"] == projection.creator_metrics.model_dump(mode="json")
        assert ({chat["conversation_ref"]: chat for chat in saved["conversation_metrics"]}
                == {chat.conversation_ref: chat.model_dump(mode="json") for chat in projection.conversation_metrics})
    assert refused == ["behind"] * 4
    response = client.post("/api/v1/insights/questions", json=dict(
        question="no_later_creator_reply.v1", timezone="UTC", start=(world.now - timedelta(days=1)).isoformat(),
        end=world.now.isoformat(), cutoff=world.now.isoformat()))
    assert response.status_code == 200, response.json()
    assert "source_snapshot_digest" in response.json()["question"]["snapshot"]


def test_what_a_refusal_tells(world, runtime, client, monkeypatch):  # noqa: F811
    """Which days have messages, also before any is counted, and whether the answer is on its way."""
    monkeypatch.setattr(thread_module, "READ_SECONDS", 0)
    first, configured = world.accounts[0], composed(runtime, True)
    with world.messages.read() as db:
        sent = [datetime.fromisoformat(row[0]) for row in db.execute(
            "SELECT sent_at FROM account_messages WHERE creator_account_id='first' AND is_deleted=0")]
    oldest = world.now - RESULT_RETENTION

    def days(start=oldest, end=world.now):
        found = sorted(when.date().isoformat() for when in sent if start <= when <= end and when > oldest)
        return found[:1] + found[-1:]

    def told(status, answer):
        assert status == 503, answer
        return answer["detail"]["availability"], answer["detail"]["days"]

    change_rows(world, "UPDATE message_analysis_accounts SET revision=revision-1")
    period = dict(start_date=world.now - timedelta(days=20), end_date=world.now - timedelta(days=4))
    assert told(*full(client)) == ("building", days())
    assert told(*full(client, **period)) == ("building", days(*period.values())) != ("building", days())
    assert told(*full(client, start_date=world.now + timedelta(days=1))) == ("building", [])
    assert insights_service.saved_metrics("first") is None
    change_rows(world, "UPDATE message_analysis_accounts SET revision=revision+1")
    assert full(client)[0] == 200

    # A row that may no longer be shown hasn't left yet.
    with monkeypatch.context() as later:
        later.setattr(configured.message_analysis, "_clock", lambda: world.now + timedelta(days=30))
        status, answer = full(client)
    assert told(status, answer)[0] == "unavailable" and answer["detail"]["code"] == "analytics_projection_unavailable"

    # A new version of the analyzers counts every message again, and nothing older is shown.
    change_rows(world, "UPDATE message_analysis_analyzers SET config_digest='sha256:" + "1" * 64 + "'")
    assert told(*full(client, start_date=world.now - timedelta(days=1)))[0] == "building"
    monkeypatch.setattr(configured.message_analysis, "_admitted", lambda account: False)
    status, answer = full(client)
    assert told(status, answer) == ("error", days()) and answer["detail"]["code"] == "analytics_projection_not_admitted"
    with world.messages.transaction() as db:
        db.execute("DELETE FROM account_heads WHERE creator_account_id='first'")
    assert full(client)[0] == 404


@pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])
def test_no_way_in_builds_a_generation_while_the_rows_answer(world, runtime, monkeypatch, enabled):  # noqa: F811
    """Nor does one look for a generation to build. With the setting off each of these ways builds one."""
    first, built, build = world.accounts[0], [], AnalyticsPipeline._build
    monkeypatch.setattr(AnalyticsPipeline, "_build", lambda self, *args, **options: built.append(args[0]) or build(self, *args, **options))
    for name in ("creator_rebuild_policy", "require_stored_analysis_run"):
        monkeypatch.setattr(analysis_authorization, name, lambda *_: None)
    configured = runtime(enabled)
    scheduler, source = configured.scheduler, configured.source
    if enabled:
        monkeypatch.setattr(scheduler, "_projection_is_current", lambda *args: built.append(args))
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda *_: configured)

    async def rebuild():
        with pytest.raises(insights_service.ProjectionUnavailable) if enabled else nullcontext():
            await insights_service.rebuild_projection(policy("first"))

    async def read():
        assert await asyncio.to_thread(configured.message_analysis.follows, "first", 1, TEST_WAIT_SECONDS)
        result = await insights_service.answer_question(policy("first"), dict(
            question="no_later_creator_reply.v1", timezone="UTC", start=(world.now - timedelta(days=1)).isoformat(),
            end=world.now.isoformat(), cutoff=world.now.isoformat()))
        assert result.question.snapshot.source_revision == source.account_revision("first")
        await insights_service.build_analytics_update("first", None, None)
        await asyncio.to_thread(insights_service.saved_metrics, "first")

    async def run():
        loop = asyncio.get_running_loop()
        await analytics_runtime.start_default_analytics_runtime(defer_rebuild=True)
        ways = dict(
            start=lambda: asyncio.sleep(0),
            regular_check=scheduler.reconcile_once,
            commit=lambda: analytics_runtime.request_projection_rebuild("first", source=source),
            worker=lambda: asyncio.to_thread(analytics_runtime.request_rebuild_from_worker, "first", loop),
            recovery=lambda: scheduler.request_recovery("first", source.account_revision("first")),
            schedule=lambda: scheduler.schedule("first", source.account_revision("first"), retry_failed=True, force=True),
            creator=rebuild, **dict(reads=read) if enabled else {})
        try:
            for name, way in ways.items():
                await way()
                if not enabled:
                    await asyncio.to_thread(wait_until, lambda: built)
                if not enabled or name == "start":
                    await asyncio.to_thread(wait_until, lambda: scheduler.startup_readiness("first") == "ready")
                assert bool(built) is not enabled and scheduler.startup_readiness("first") == "ready", name
                built.clear()
                world.add_message(first, world.pick(first)["chat_id"], world.now)
        finally:
            assert await analytics_runtime.shutdown_default_analytics_runtime(timeout=TEST_WAIT_SECONDS)

    asyncio.run(run())
    assert not built
    assert bool(value(world, "SELECT count(*) FROM projection_generations")) is not enabled


def left(world) -> int:
    with world.rows.read() as db:
        return sum(db.execute(f"SELECT count(*) FROM analysis_{table}").fetchone()[0] for table in RETIREMENT_STEPS)


def version_schema(world):
    with world.rows.read() as db:
        return sorted(tuple(row) for row in db.execute("SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL"))


def leave_versions(world, runtime):
    # At least one conversation also has separately stored minute buckets.
    world.fill(world.accounts[0], 65, 1, days=1)
    world.follow()
    for account in world.accounts:
        composed(runtime, False).pipeline.project_account(account.name)
    analytics_runtime.reset_analytics_runtimes()
    composed(runtime, True)
    analytics_runtime.reset_analytics_runtimes()


def test_version_cleanup_releases_a_whole_family_and_resumes_after_shutdown(world, runtime, monkeypatch):  # noqa: F811
    leave_versions(world, runtime)
    tables, before = version_schema(world), left(world)
    epoch = "SELECT value FROM generation_content_epoch WHERE singleton=1"
    start = value(world, epoch)
    stopped = Event()

    class StopAfterDrop(database_module._TrackedConnection):
        def execute(self, sql, parameters=(), /):
            result = super().execute(sql, parameters)
            if sql.startswith("DROP TABLE"):
                stopped.set()
            return result

    with monkeypatch.context() as fault:
        fault.setattr(database_module, "_TrackedConnection", StopAfterDrop)
        with pytest.raises(InterruptedError):
            remove_left_versions(world.rows.ending_with(stopped), stopped=stopped)
    assert left(world) == before and version_schema(world) == tables and value(world, epoch) == start

    # A new worker finds the next family from the database, without a separate progress record.
    for index, family in enumerate(RETIREMENT_STEPS, 1):
        assert value(world, f"SELECT count(*) FROM analysis_{family}")
        assert remove_left_versions(world.rows)
        assert not value(world, f"SELECT count(*) FROM analysis_{family}")
        assert version_schema(world) == tables and value(world, epoch) == start + index
        with world.rows.read() as db:
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert not remove_left_versions(world.rows)
    # A worker with nothing to retire must succeed while a different writer holds the file.
    with world.rows.transaction():
        assert not remove_left_versions(world.rows.ending_with(Event(), busy_timeout_ms=0))
    for table in ("lookup", "mentions", "concepts"):
        assert not value(world, f"SELECT count(*) FROM analysis_{table}")
    check_equal(world)


def test_version_cleanup_keeps_new_dependencies_and_untouched_rules(world, runtime):  # noqa: F811
    leave_versions(world, runtime)
    before = left(world)
    with world.rows.transaction() as db:
        db.execute("""CREATE TABLE dependent(fact INTEGER REFERENCES analysis_messages(row_id) ON DELETE CASCADE)""")
        db.execute("INSERT INTO dependent SELECT row_id FROM analysis_messages LIMIT 1")
    with pytest.raises(ValueError, match="analysis_versions_referenced"):
        remove_left_versions(world.rows)
    assert left(world) == before and value(world, "SELECT count(*) FROM dependent") == 1
    with world.rows.transaction() as db:
        db.execute("DROP TABLE dependent")
        db.execute("CREATE TRIGGER new_rule AFTER DELETE ON analysis_lookup BEGIN SELECT 1; END")
    with pytest.raises(ValueError, match="analysis_version_schema_changed"):
        remove_left_versions(world.rows)
    assert left(world) == before


# Switch back after each change in message dependencies, and after the last family.
@pytest.mark.parametrize("families", [1, 2, 3, len(RETIREMENT_STEPS)])
def test_switch_back_between_version_families(world, runtime, families):  # noqa: F811
    from app.analytics.graph_analysis_facts import binary
    from app.analytics.opaque_refs import message_ref

    leave_versions(world, runtime)
    first, second = world.accounts
    # Delete a recent message that actually contributed to the retired generation.
    with world.messages.read() as db:
        message, chat = db.execute("""SELECT message_id,chat_id FROM account_messages
            WHERE creator_account_id=? AND is_deleted=0 ORDER BY sent_at DESC LIMIT 1""", (first.name,)).fetchone()
    removed = binary(message_ref(first.name, chat, message))
    assert value(world, """SELECT count(*) FROM analysis_messages
        WHERE creator_account_id=? AND message_ref=? AND valid_to IS NULL""", account_ref(first.name), removed) == 1
    for _ in range(families):
        assert remove_left_versions(world.rows)
    world.retention.delete_message(first.name, message)
    off = composed(runtime, False)
    for account in (first, second):
        off.pipeline.project_account(account.name)
        assert not remove_left_versions(world.rows)
        assert not [table for table in VERSIONS if value(world, f"""SELECT count(*) FROM analysis_{table} v
            JOIN analysis_publications p USING (creator_account_id) WHERE v.valid_from<p.seq""")]
        projection, _ = published(world, account)
        assert projection.creator_metrics.message_count == value(world, """SELECT count(*) FROM selected_analysis_messages
            WHERE creator_account_id=?""", account_ref(account.name))
        with world.rows.read() as db:
            rebuilt = {row[0] for row in db.execute("""SELECT message_ref FROM selected_analysis_messages
                WHERE creator_account_id=?""", (account_ref(account.name),))}
        assert removed not in rebuilt
        assert rebuilt == {binary(item.message_ref) for item in projection.message_enrichments}


def test_the_generations_leave_when_the_rows_take_over(world, runtime, client, monkeypatch):  # noqa: F811
    """They go at once, and their versions by family. What is still there then isn't part of a later generation."""
    first, generations = world.accounts[0], "SELECT count(*) FROM projection_generations"
    message = world.pick(first)
    for account in world.accounts:
        composed(runtime, False).pipeline.project_account(account.name)
    before, tables = left(world), version_schema(world)
    assert full(client)[0] == 200 and value(world, generations) == 2 and before > 200
    analytics_runtime.reset_analytics_runtimes()

    composed(runtime, True)
    assert value(world, generations) == 0 and left(world) == before and version_schema(world) == tables
    analytics_runtime.reset_analytics_runtimes()

    # The setting is taken back before the versions are gone.
    world.retention.delete_message("first", message["message_id"])
    off = composed(runtime, False)
    snapshot = world.rows.read_snapshot

    @contextmanager
    def publish_after_read():
        with snapshot() as db:
            yield db
        off.pipeline.project_account("first")

    # The new publication arrives after the worker sees leftovers but before it gets the writer.
    with monkeypatch.context() as race:
        race.setattr(world.rows, "read_snapshot", publish_after_read)
        assert not remove_left_versions(world.rows)
    assert value(world, generations) == 1
    assert not [table for table in VERSIONS if value(world, f"""SELECT count(*) FROM analysis_{table} v
        JOIN analysis_publications p USING (creator_account_id) WHERE v.valid_from<p.seq""")]
    status, answer = full(client)
    projection, failed = published(world, first)
    assert status == 200 and answer["creator_metrics"]["message_count"] == projection.creator_metrics.message_count
    assert answer["topics"] == expected_summary(projection, failed, None, None)["topics"]
    analytics_runtime.reset_analytics_runtimes()

    rows = composed(runtime, True).message_analysis
    assert value(world, generations) == 0 and left(world) > 0
    rows.start()
    try:
        wait_until(lambda: left(world) == 0)
        assert full(client)[0] == 200
    finally:
        assert rows.close(20)
    assert version_schema(world) == tables
    check_equal(world)


def test_a_full_disk_is_told_until_there_is_space_again(world, monkeypatch):
    monkeypatch.setattr(thread_module, "FULL_SECONDS", 0.05)
    first, told, connect = world.accounts[0], [], world.rows.connect
    world.follow()
    with world.rows.read() as db:
        db.execute("VACUUM")
        size = db.execute("PRAGMA page_count").fetchone()[0]

    def limited(**options):
        connection = connect(**options)
        connection.execute(f"PRAGMA max_page_count={size if full_disk else 1 << 30}")
        return connection

    full_disk = True
    monkeypatch.setattr(world.rows, "connect", limited)
    change_rows(world, "UPDATE message_analysis_analyzers SET config_digest='sha256:" + "1" * 64 + "'")
    thread = follower(world)
    monkeypatch.setattr(world.rows, "wake_observers", lambda: told.append(thread._disk_full))
    chat = world.pick(first)["chat_id"]
    with world.opened():
        for _ in range(150):
            world.add_message(first, chat, world.now)
    thread.start()
    try:
        # Nothing is committed on a full disk, and whoever follows the file hears of it all the same.
        wait_until(lambda: True in told)
        known = thread.heads("first", None)
        assert known["disk_full"] and PublicationHeads(findings="", metrics="", disk_full=True).model_dump() == dict(
            findings="", metrics="", disk_full=True)
        assert thread.heads("first", dict(known, metrics="shown"))["metrics"] == known.get("metrics", "shown")
        full_disk = False
        wait_until(lambda: not told[-1])
        wait_until(lambda: not any(reason(world, account) for account in world.accounts))
        assert thread.heads("first", known) == dict(thread.heads("first", None), disk_full=False, counting=None)
    finally:
        assert thread.close(20)
    check_equal(world)


@pytest.fixture
def questions(tmp_path):
    """No publication, a real follower and the app's question and evidence owners."""
    world = World(tmp_path, archive=True, unlucky=UNLUCKY)
    with world.opened():
        runtime = QuestionResources(HistoryAnalyticsSource(world.history), SimpleNamespace(message_analysis=follower(world)),
                                    clock=lambda: world.now)
        try:
            yield world, runtime
        finally:
            runtime.close()


def ask(world, runtime, *, activity=False, chat=None, **options):
    plan = dict(timezone="UTC", start=world.now - timedelta(days=14), end=world.now, cutoff=world.now,
                question="participant_activity_decline.v1" if activity else "no_later_creator_reply.v1")
    if chat:
        plan["filters"] = dict(conversation_ref=conversation_ref("first", chat))
    return runtime.execute(policy("first"), plan | options)


def send(world, chat, age, *, kind="human_message", matching=True, inbound=True, text="Sample"):
    world.number += 1
    key = f"message-{world.number}"
    sender = chat.replace("chat", "person") if matching else "other"
    message = dict(message_id=key, chat_id=chat, text=text, sent_at=stamp(world.now - age),
                   sender_platform_user_id=sender if inbound else "first", direction="inbound" if inbound else "outbound")
    if kind:
        message["event_kind"] = event_kind(chat, kind, world.number)
    world.send(world.accounts[0], dict(type="message.upsert", message=message))
    return key


def test_row_reply_uses_exact_sources_and_keeps_failed_analysis_and_cursor_order(questions):
    world, resources = questions
    first, second, tied, unknown, different, answered, at_end = [world.add_chat(world.accounts[0]) for _ in range(7)]
    ago = timedelta(days=1)
    ids = {first: send(world, first, ago), second: send(world, second, ago, text="Failed" + UNLUCKY)}
    send(world, first, timedelta(), kind="non_message_event")
    send(world, tied, ago)
    send(world, tied, ago, inbound=False)
    send(world, unknown, ago, kind=None)
    send(world, different, ago, matching=False)
    send(world, answered, ago)
    send(world, answered, timedelta(), inbound=False)
    send(world, at_end, timedelta())
    world.follow()
    assert value(world, "SELECT count(*) FROM message_analysis_missing WHERE failed=1") == 1
    result = ask(world, resources, page_size=1)
    assert result.question.snapshot.source_message_count == 9
    assert (result.page.evaluated_conversation_count, result.page.undetermined_conversation_count,
            result.page.total_matching_conversations) == (6, 3, 2)
    assert result.page.coverage.history == "unknown" and result.next_cursor
    # Fresh reads advance the clock, but don't change which answer owns the cursor.
    world.now += timedelta(seconds=1)
    plan = result.question.plan.model_dump()
    next_page = resources.execute(policy("first"), plan | {"cursor": result.next_cursor})
    assert result.question.snapshot == next_page.question.snapshot and not next_page.next_cursor
    ordered = sorted(ids, key=lambda chat: conversation_ref("first", chat))
    for chat, row in zip(ordered, result.page.rows + next_page.page.rows, strict=True):
        reference, = row.evidence
        assert reference.message_ref == message_ref("first", chat, ids[chat])
        assert reference.source_revision == result.question.snapshot.source_revision
        assert resources.resolve(policy("first"), reference).location.message_id == ids[chat]
        scoped = ask(world, resources, chat=chat)
        assert scoped.page.rows == (row,) and scoped.question.snapshot.source_message_count == 1
        assert scoped.question.snapshot.retention_due_at == result.question.snapshot.retention_due_at
    with pytest.raises(EvidenceUnavailable):
        resources.resolve(policy("other"), reference)
    assert value(world, "SELECT count(*) FROM projection_generations") == 0
    send(world, first, timedelta(), inbound=False)
    with pytest.raises(insights_service.ProjectionUnavailable):
        ask(world, resources)
    world.follow()
    with pytest.raises(StaleQuestionCursor):
        resources.execute(policy("first"), plan | {"cursor": result.next_cursor})


def test_row_activity_requires_complete_history_including_removals_and_counts_the_cutoff(questions):
    world, resources = questions
    chat = world.add_chat(world.accounts[0])
    messages = [send(world, chat, timedelta(days=days)) for days in (14, 13, 12, 11, 8, 7, 0)]
    world.follow()
    page = ask(world, resources, activity=True, chat=chat).page
    assert page.undetermined_conversation_count == 1 and not page.rows
    with world.messages.transaction() as db:
        seed_coverage(db, "first", [chat], world.now)
    world.follow()
    page = ask(world, resources, activity=True, chat=chat).page
    row, = page.rows
    assert page.coverage.history == "complete" and (row.earlier_messages, row.recent_messages) == (5, 2)
    assert {resources.resolve(policy("first"), ref).location.message_id for ref in row.evidence} == {messages[4], messages[-1]}
    world.retention.delete_message("first", messages[-1])
    world.follow()
    with pytest.raises(EvidenceUnavailable):
        resources.resolve(policy("first"), row.evidence[0])
    page = ask(world, resources, activity=True, chat=chat).page
    assert page.undetermined_conversation_count == 1 and not page.rows and page.coverage.history == "partial"


@pytest.mark.parametrize("change", ["delete", "append", "expire", "restore", "proof"])
def test_row_question_rechecks_the_source_before_registering_evidence(questions, monkeypatch, change):
    from app.analytics import canonical_source

    world, resources = questions
    chat = world.add_chat(world.accounts[0])
    key = send(world, chat, timedelta(days=1))
    with world.messages.transaction() as db:
        seed_coverage(db, "first", [chat], world.now)
    world.follow()
    read, evidence = canonical_source.read_transaction_evidence, []

    def advance(*args, **kwargs):
        record = read(*args, **kwargs)
        evidence.append(record.reference())
        if change == "delete":
            world.retention.delete_message("first", key)
        elif change == "append":
            send(world, chat, timedelta(), inbound=False)
        elif change == "expire":
            world.now += timedelta(days=89)
        elif change == "proof":
            with world.messages.transaction() as db:
                db.execute("UPDATE coverage_members SET head_reconciled_through=NULL")
        else:
            with world.messages.transaction() as db:
                db.execute("UPDATE knowledge_store_identity SET restore_incarnation=lower(hex(randomblob(16)))")
        return record

    monkeypatch.setattr(canonical_source, "read_transaction_evidence", advance)
    with pytest.raises(insights_service.ProjectionUnavailable):
        ask(world, resources)
    assert len(evidence) == 1
    with pytest.raises(EvidenceUnavailable):
        resources.resolve(policy("first"), evidence[0])


def test_row_question_keeps_cancellation_and_pricing_gate(questions):
    world, resources = questions
    world.follow()
    assert not ask(world, resources).page.rows
    with pytest.raises(PricingNotQualified):
        ask(world, resources, question="pricing_discussions.v1")
    with pytest.raises(QuestionCancelled):
        resources.execute(policy("first"), ask(world, resources).question.plan, cancellation_check=lambda: True)


def test_row_cursor_survives_idle_time_but_not_early_removal_without_a_revision(questions):
    world, resources = questions
    first, second, oldest = [world.add_chat(world.accounts[0]) for _ in range(3)]
    send(world, first, timedelta(days=1))
    send(world, second, timedelta(days=2))
    send(world, oldest, RESULT_RETENTION - timedelta(seconds=90), text="Failed" + UNLUCKY)
    world.follow()
    answer = ask(world, resources, page_size=1)
    snapshot = answer.question.snapshot
    assert snapshot.source_message_count == 3 and snapshot.retention_due_at == world.now + timedelta(seconds=90)
    scoped = ask(world, resources, chat=first).question.snapshot
    assert scoped.retention_due_at == snapshot.retention_due_at and scoped.source_message_count == 1
    next_plan = answer.question.plan.model_dump() | {"cursor": answer.next_cursor}
    world.now += timedelta(seconds=31)
    # Still retained until the follower runs. The deadline is the actual retention boundary.
    assert resources.execute(policy("first"), next_plan).question.snapshot == snapshot
    world.follow()
    replacement = ask(world, resources).question.snapshot
    assert replacement.source_revision == snapshot.source_revision and replacement.source_message_count == 2
    with pytest.raises(StaleQuestionCursor):
        resources.execute(policy("first"), next_plan)


def test_row_cursor_rechecks_coverage_when_the_start_becomes_clipped(questions):
    world, resources = questions
    for _ in range(2):
        send(world, world.add_chat(world.accounts[0]), timedelta(days=1))
    world.follow()
    answer = ask(world, resources, page_size=1, start=world.now - RESULT_RETENTION + timedelta(seconds=80))
    assert answer.next_cursor and not answer.question.selection_clipped_by_retention
    world.now += timedelta(seconds=80)
    with pytest.raises(StaleQuestionCursor):
        resources.execute(policy("first"), answer.question.plan.model_dump() | {"cursor": answer.next_cursor})


def test_row_read_leases_end_on_restore_and_after_the_original_deadline(questions):
    world, resources = questions
    chat = world.add_chat(world.accounts[0])
    send(world, chat, timedelta(days=2))
    world.follow()
    reference, = ask(world, resources).page.rows[0].evidence
    with world.messages.transaction() as db:
        db.execute("UPDATE knowledge_store_identity SET restore_incarnation=lower(hex(randomblob(16)))")
    with pytest.raises(EvidenceUnavailable):
        resources.resolve(policy("first"), reference)
    reference, = ask(world, resources).page.rows[0].evidence
    assert resources.resolve(policy("first"), reference)
    world.now += timedelta(minutes=15)
    with pytest.raises(EvidenceUnavailable):
        resources.resolve(policy("first"), reference)


def test_row_candidates_spend_the_budget_and_filter_before_charging_unrelated_chats(questions):
    world, resources = questions
    for _ in range(3):
        chat = world.add_chat(world.accounts[0])
        send(world, chat, timedelta(days=1))
    world.follow()
    with resources.pipeline.message_analysis.snapshot("first") as (state, _):
        for only in (None, conversation_ref("first", chat)):
            budget = QuestionBudget(QuestionLimits(max_records=2))
            with pytest.raises(QuestionLimitExceeded) if only is None else nullcontext():
                places = state.question_places(world.now - timedelta(days=1), world.now, only, budget, activity=False)
                assert len(places) == 1
            assert budget.records_examined == (3 if only is None else 1)


@pytest.mark.parametrize("world", ["durable"], indirect=True)
def test_both_readers_charge_activity_for_each_message_and_keep_the_same_answer(world, runtime, monkeypatch):  # noqa: F811
    from functools import partial
    from app.analytics import query_runtime

    chat = world.add_chat(world.accounts[0])
    with world.opened():
        for number in range(72):
            send(world, chat, timedelta(days=9 + number % 2, minutes=number))
        send(world, chat, timedelta(days=3))
        send(world, chat, timedelta(days=2))
        with world.messages.transaction() as db:
            seed_coverage(db, "first", [chat], world.now)
        world.follow()
        for enabled in (True, False):
            configured = composed(runtime, enabled)
            if not enabled:
                configured.pipeline.project_account("first")
            resources = configured.questions
            answer = ask(world, resources, activity=True, chat=chat)
            row, = answer.page.rows
            assert (row.earlier_messages, row.recent_messages) == (72, 2)
            assert (answer.page.evaluated_conversation_count, answer.page.total_matching_conversations) == (1, 1)
            assert len(row.evidence) == 2
            # A small budget makes the same boundary observable without a ten-thousand-message fixture.
            with monkeypatch.context() as limited:
                limited.setattr(query_runtime, "AnalyticsQuestionService",
                                partial(query_runtime.AnalyticsQuestionService, limits=QuestionLimits(max_records=64)))
                for only in (None, chat):
                    with pytest.raises(QuestionLimitExceeded):
                        ask(world, resources, activity=True, chat=only)
                assert ask(world, resources, chat=chat).page.total_matching_conversations == 1


def test_shutdown_waits_for_a_cancelled_question_to_release_both_snapshots(world, runtime, monkeypatch):  # noqa: F811
    configured = composed(runtime, True)
    resources, rows = configured.questions, configured.pipeline.message_analysis
    opened, release, waiting = Event(), Event(), Event()
    drained = []
    snapshot, wait_closed = rows.snapshot, resources.wait_closed

    @contextmanager
    def pause(*args, **kwargs):
        with snapshot(*args, **kwargs) as pair:
            opened.set()
            assert release.wait(TEST_WAIT_SECONDS)
            yield pair

    def observe(timeout):
        drained.append(wait_closed(0))
        waiting.set()
        return wait_closed(timeout)

    monkeypatch.setattr(rows, "snapshot", pause)
    monkeypatch.setattr(resources, "wait_closed", observe)
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda: configured)

    async def cancel():
        question = asyncio.create_task(insights_service.answer_question(policy("first"), dict(
            question="no_later_creator_reply.v1", timezone="UTC", start=world.now - timedelta(days=1), end=world.now)))
        try:
            assert await asyncio.to_thread(opened.wait, TEST_WAIT_SECONDS)
            question.cancel()
            with pytest.raises(asyncio.CancelledError):
                await question
            closing = asyncio.create_task(analytics_runtime.shutdown_default_analytics_runtime(timeout=TEST_WAIT_SECONDS))
            assert await asyncio.to_thread(waiting.wait, TEST_WAIT_SECONDS)
            assert drained == [False] and not closing.done()
            # A request queued before close but not yet admitted cannot acquire a read slot.
            with pytest.raises(insights_service.ProjectionUnavailable):
                ask(world, resources)
        finally:
            release.set()
        assert await closing
        assert wait_closed(0)

    asyncio.run(cancel())


@pytest.mark.parametrize("fail_at", [None, 1, 2, 3])
def test_question_deadline_limits_new_connections_from_native_open(questions, monkeypatch, fail_at):
    from functools import partial
    from app.analytics import query_runtime

    world, resources = questions
    send(world, world.add_chat(world.accounts[0]), timedelta(days=1), inbound=False)
    world.follow()
    opens, now = [], 0.0

    class Connection(database_module._TrackedConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.open_wait = kwargs["timeout"]

        def execute(self, sql, parameters=(), /):
            nonlocal now
            if sql == "PRAGMA journal_mode":
                wait = super().execute("PRAGMA busy_timeout").fetchone()[0]
                opens.append((self._tracked_path, self.open_wait, wait))
                if len(opens) == fail_at:
                    now = 1.0
                    raise database_module.sqlite3.OperationalError("database is locked")
                now += 0.25
            return super().execute(sql, parameters)

    monkeypatch.setattr(database_module, "_TrackedConnection", Connection)
    monkeypatch.setattr(query_runtime, "AnalyticsQuestionService",
                        partial(query_runtime.AnalyticsQuestionService, monotonic=lambda: now))
    with world.messages.nothing_kept(), world.rows.nothing_kept():
        with pytest.raises(QuestionLimitExceeded) if fail_at else nullcontext():
            ask(world, resources)
    expected = [(world.rows.path, 1, 1000), (world.messages.path, 0.75, 750), (world.messages.path, 0.5, 500)]
    assert opens == expected[:fail_at]


def test_short_snapshot_timeout_does_not_change_the_next_loan(questions):
    world, _ = questions
    for store in (world.messages, world.rows):
        with store.nothing_kept(), store.read_snapshot() as baseline:
            original = baseline.execute("PRAGMA busy_timeout").fetchone()[0]
        with store.read_snapshot(busy_timeout_ms=123) as limited:
            assert store.busy_timeout_ms == original
            assert limited.execute("PRAGMA busy_timeout").fetchone()[0] == 123
        with store.read_snapshot() as ordinary:
            assert ordinary is limited
            assert ordinary.execute("PRAGMA busy_timeout").fetchone()[0] == original


@pytest.mark.parametrize("stage", ["head", "position", "closing"])
def test_question_deadline_interrupts_opening_and_closing_sql(questions, monkeypatch, stage):
    from functools import partial
    from app.analytics import query_runtime

    world, resources = questions
    send(world, world.add_chat(world.accounts[0]), timedelta(days=1))
    world.follow()
    inside, cuts = Event(), []

    class Connection(database_module._TrackedConnection):
        def execute(self, sql, parameters=(), /):
            if "h.safety_revision" in sql:
                cuts.append(sql)
            if ((stage == "head" and "JOIN canonical_revision_marks m" in sql)
                    or (stage == "position" and "SELECT * FROM message_analysis_accounts" in sql)
                    or (stage == "closing" and "h.safety_revision" in sql and len(cuts) == 2)):
                # Only a progress check inside this statement can observe the overrun.
                inside.set()
                try:
                    super().execute("""WITH RECURSIVE items(n) AS (SELECT 1 UNION ALL SELECT n+1
                        FROM items WHERE n<1000) SELECT sum(n) FROM items""")
                finally:
                    inside.clear()
            return super().execute(sql, parameters)

    monkeypatch.setattr(database_module, "_TrackedConnection", Connection)
    monkeypatch.setattr(query_runtime, "AnalyticsQuestionService",
                        partial(query_runtime.AnalyticsQuestionService, monotonic=lambda: 2.0 if inside.is_set() else 0.0))
    with world.messages.nothing_kept(), world.rows.nothing_kept(), pytest.raises(QuestionLimitExceeded):
        ask(world, resources)


def test_reply_record_budget_counts_joined_facts_once_across_thousands_of_chats(questions):
    world, resources = questions
    at = world.now - timedelta(days=1)
    chats = [f"chat-{i}" for i in range(3500)]
    with world.messages.transaction() as db:
        db.executemany("""INSERT INTO account_chats(
            creator_account_id,chat_id,record_kind,platform_user_id,content_hash,
            winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
            VALUES ('first',?,'full',?,'synthetic',1,1,0,?)""",
            [(chat, chat, stamp(at)) for chat in chats])
        db.executemany("""INSERT INTO account_messages(
            creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,
            direction,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at,event_kind_json)
            VALUES ('first',?,?,?,'Sample',?,'inbound','synthetic',1,1,0,?,?)""",
            [(chat, chat, chat, stamp(at), stamp(at), json.dumps(event_kind(chat, "human_message", i)))
             for i, chat in enumerate(chats)])
        seed_coverage(db, "first", chats, world.now)
    world.follow()
    first = ask(world, resources)
    assert first.page.evaluated_conversation_count == first.page.total_matching_conversations == len(chats)
    assert not first.page.undetermined_conversation_count and first.next_cursor
    second = ask(world, resources, cursor=first.next_cursor)
    expected = sorted(conversation_ref("first", chat) for chat in chats)
    assert [row.conversation_ref for row in first.page.rows + second.page.rows] == expected[:100]
    assert all(row.coverage == "complete" for row in first.page.rows + second.page.rows)
    assert resources.resolve(policy("first"), second.page.rows[0].evidence[0]).text == "Sample"
