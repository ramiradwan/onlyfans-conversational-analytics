"""A removed message leaves every answer, and the answers come back as soon as its clean-up is done."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import bootstrap
from app.analytics import nlp_erasure
from app.analytics.message_analysis.thread import MessageAnalysisFollower
from app.api.endpoints import creator_vault
from app.api.security import get_runtime_policy
from app.persistence.deletion_operations import ManagedDeletionOperations
from app.services import retention_maintenance
from app.services.derived_deletion import DerivedDeletionService
from app.startup_state import StartupStates
from tests.message_analysis_fixture import World, stored_rows
from tests.test_analytics_evidence import policy
from tests.test_message_analysis import runtime, wait_until  # noqa: F401
from tests.test_message_analysis_reads import client, composed, full  # noqa: F401

pytestmark = pytest.mark.ci_tier("integration")

COMMANDS = "/api/v1/settings/creator-vault/commands"


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """An account without an archive. Its oldest message is the only one of its day, and expires in ten minutes."""
    world = World(tmp_path_factory.mktemp("template"), now=datetime.now(timezone.utc).replace(microsecond=0))
    first, world.oldest = world.accounts[0], world.now - timedelta(days=30) + timedelta(minutes=10)
    world.fill(first, 40, 5, days=20)
    world.add_message(first, world.pick(first)["chat_id"], world.oldest, message_id="oldest")
    world.follow()
    return world


@pytest.fixture
def world(template, tmp_path):
    return template.copy(tmp_path / "world")


@pytest.fixture
def maintained(world, client, monkeypatch):  # noqa: F811
    """The app's sweep and erasure worker, with a periodic pass that comes too late to help and no time to wait for the rows.

    Return for each pass whether it finished what it found, and whether it moved an erasure forward. After one that did
    neither, the worker takes its full pause.
    """
    world.messages.track_deletion_fences(frozenset())
    follows = MessageAnalysisFollower.follows

    def follows_already(rows, account, removal, timeout):
        if not follows(rows, account, removal, 0):
            raise ValueError("nlp_findings_deadline")
        return True

    monkeypatch.setattr(MessageAnalysisFollower, "follows", follows_already)
    transport = SimpleNamespace(canonical_database=world.messages, project_committed_state=AsyncMock(),
                                schedule_projection=lambda account: None)
    for module in (bootstrap, creator_vault):
        monkeypatch.setattr(module, "transport_manager", transport)
    for store, opened in ((bootstrap.canonical_store, world.history), (bootstrap.analytics_source, world.history),
                          (bootstrap.bridge_store, None)):
        for name, value in dict(value=opened, failed=False, storage_state=None, account_fenced=None).items():
            monkeypatch.setattr(store, name, value)
    monkeypatch.setattr(creator_vault, "_retention", lambda: world.retention)
    monkeypatch.setattr(retention_maintenance, "utc_now", lambda: world.now)
    monkeypatch.setattr(retention_maintenance, "_default_recovery_roots", lambda: ())
    monkeypatch.setattr(retention_maintenance, "DEFAULT_MAINTENANCE_INTERVAL_SECONDS", 3600)
    client.app.include_router(creator_vault.router)
    client.app.dependency_overrides[get_runtime_policy] = lambda: policy("first")
    run_pending, moved_forward, ended, moved = DerivedDeletionService.run_pending, nlp_erasure.moved_forward, [], []

    async def recorded_pass(service, **options):
        finished = await run_pending(service, **options)
        ended.append(finished)
        return finished

    def recorded_move(before, after):
        moved.append((ended[-1], moved_forward(before, after)))
        return moved[-1][1]

    monkeypatch.setattr(DerivedDeletionService, "run_pending", recorded_pass)
    monkeypatch.setattr(nlp_erasure, "moved_forward", recorded_move)
    client.portal.call(partial(retention_maintenance.start_default_retention_maintenance, startup_cancel=lambda: False))
    try:
        wait_until(lambda: len(ended) == retention_maintenance.STARTUP_DELETION_PASSES)
        yield moved
    finally:
        assert client.portal.call(retention_maintenance.shutdown_default_retention_maintenance)


def remove_oldest(world, client, way):  # noqa: F811
    if way == "command":
        assert client.post(COMMANDS, json=dict(action="delete_message", target_id="oldest")).status_code == 200
    else:
        # The first sweep waits until the inbox is open, or can't be opened.
        world.now += timedelta(minutes=11)
        bootstrap.bridge_store.failed = True


def is_stored(world) -> bool:
    with world.messages.read() as db:
        return db.execute("SELECT 1 FROM account_messages WHERE message_id='oldest'").fetchone() is not None


def has_row(world) -> bool:
    return any(row.message_id == "oldest" for row in stored_rows(world, world.accounts[0]).values())


def counts_oldest(world, answer) -> bool:
    days = {datetime.fromisoformat(point["date"]).date() for point in answer["sentiment_trend"]["trend"]}
    return world.oldest.date() in days


@pytest.mark.parametrize(("way", "enabled"), [("command", False), ("sweep", True)])
def test_the_clean_up_goes_on_when_the_rows_have_followed(world, runtime, client, maintained, way, enabled):  # noqa: F811
    """The rows are held back until the worker takes its full pause."""
    rows, operations = composed(runtime, enabled).message_analysis, ManagedDeletionOperations(world.messages)
    assert not enabled or counts_oldest(world, full(client)[1])
    remove_oldest(world, client, way)
    wait_until(lambda: (False, False) in maintained)
    assert not is_stored(world) and has_row(world) and operations.fenced_accounts() == {"first"}
    assert full(client)[1]["detail"]["code"] == "analytics_projection_building"
    rows.start()
    wait_until(lambda: not operations.fenced_accounts())
    assert not has_row(world)
    if enabled:
        answers = []
        wait_until(lambda: answers.append(full(client)) or answers[-1][0] == 200)
        assert not counts_oldest(world, answers[-1][1])


def test_the_clean_up_goes_on_when_the_analytics_file_can_be_opened(world, runtime, client, maintained, monkeypatch):  # noqa: F811
    projections = runtime(True).pipeline.projections
    with monkeypatch.context() as held:
        held.setattr(projections, "_open_store", lambda: 1 / 0)
        remove_oldest(world, client, "command")
        wait_until(lambda: (False, False) in maintained)
    passes = len(maintained)
    projections.ensure_ready()
    wait_until(lambda: len(maintained) > passes)


@pytest.fixture
def stores(world, monkeypatch):
    world.messages.track_deletion_fences(frozenset())
    messages, findings = bootstrap.StartupStore("storage_unavailable"), bootstrap.StartupStore("analytics_unavailable")
    messages.value = findings.value = world.history
    findings.account_fenced = world.messages.deletion_fenced
    monkeypatch.setattr(bootstrap, "canonical_store", messages)
    monkeypatch.setattr(bootstrap, "analytics_source", findings)
    return messages, messages, findings


@pytest.mark.parametrize(("way", "enabled"), [("command", True), ("sweep", True), ("command", False)])
def test_only_current_rows_answer_the_summary_during_cleanup(world, runtime, client, stores, monkeypatch, way, enabled):  # noqa: F811
    """No worker acknowledges the removal, even when the rows have caught up."""
    configured = composed(runtime, enabled)
    states = StartupStates(lambda: (*stores, configured.scheduler))
    if enabled:
        assert counts_oldest(world, full(client)[1])
    else:
        monkeypatch.setattr("app.services.insights_service.build_analytics_update",
                            lambda *args: pytest.fail("A generation read passed the deletion fence"))
    if way == "command":
        world.retention.delete_message("first", "oldest")
    else:
        world.now += timedelta(minutes=11)
        assert world.retention.enforce("first", now=world.now) == ["oldest"]
    assert not is_stored(world) and has_row(world)
    assert full(client)[0] == 503
    world.follow()
    assert not has_row(world) and world.messages.deletion_fenced("first")
    assert client.get("/api/v1/insights/questions").status_code == 503
    assert client.get("/api/v1/insights/findings/publication").status_code == 503
    status, answer = full(client)
    assert status == (200 if enabled else 503)
    if enabled:
        assert not counts_oldest(world, answer)
    state = client.portal.call(states.read, "first")
    assert state.findings == "starting"
    assert state.analytics == ("ready" if enabled else "starting")
    if enabled:
        assert client.get("/api/v1/insights/full", params={"creator_account_id": "other"}).status_code == 403
        stores[2].failed = True
        assert full(client)[0] == 503
        assert client.portal.call(states.read, "first").analytics == "unavailable"


def test_closed_runtime_at_summary_selection_returns_the_analytics_error(client, stores, monkeypatch):  # noqa: F811
    from app.analytics.errors import ProjectionCoordinatorClosed

    def closed():
        raise ProjectionCoordinatorClosed()

    monkeypatch.setattr("app.services.insights_service.analytics_runtime", closed)
    status, answer = full(client)
    assert status == 503
    assert answer["detail"] == {"code": ProjectionCoordinatorClosed.code, "message": ProjectionCoordinatorClosed.public_message,
                                "availability": "unavailable"}


def test_a_second_removal_during_a_refusal_withholds_the_days(world, runtime, client, stores, monkeypatch):  # noqa: F811
    from app.analytics.message_analysis import thread

    composed(runtime, True)
    with world.messages.read() as db:
        other = db.execute("SELECT message_id FROM account_messages WHERE creator_account_id='first' "
                           "AND message_id!='oldest' AND is_deleted=0 LIMIT 1").fetchone()[0]
    world.retention.delete_message("first", other)
    assert world.messages.deletion_fenced("first")
    read_day = thread.message_day

    def remove_after_first_day(source, account, start, end, order):
        day = read_day(source, account, start, end, order)
        if order == "ASC":
            assert day == world.oldest.date()
            with ThreadPoolExecutor(1) as pool:
                pool.submit(world.retention.delete_message, account, "oldest").result()
        return day

    monkeypatch.setattr(thread, "message_day", remove_after_first_day)
    status, answer = full(client)
    assert not is_stored(world)
    assert status == 503 and "days" not in answer["detail"]


def test_a_removal_that_has_not_committed_holds_the_summary(world, runtime, client, stores, monkeypatch):  # noqa: F811
    """The old rows and the committed messages still agree behind the pre-commit fence."""
    configured = composed(runtime, True)
    transaction = world.messages.transaction
    assert counts_oldest(world, full(client)[1])

    @contextmanager
    def before_commit():
        with transaction() as db:
            yield db
            assert world.messages.deletion_fenced("first")
            assert world.messages.committing_deletion == "first"
            status, answer = full(client)
            assert status == 503 and "days" not in answer["detail"]
            assert not configured.message_analysis.heads("first", None).get("metrics")

    monkeypatch.setattr(world.messages, "transaction", before_commit)
    world.retention.delete_message("first", "oldest")


def test_no_answer_counts_a_removed_message_while_saves_arrive(world, runtime, client, maintained):  # noqa: F811
    composed(runtime, True).message_analysis.start()
    first, given = world.accounts[0], []
    chat = world.pick(first)["chat_id"]

    def answered() -> bool:
        """Save a message and ask once. An answer that was asked for after the removal must not count the removed one."""
        world.add_message(first, chat, world.now)
        stored = is_stored(world)
        status, answer = full(client)
        if status != 200:
            return False
        given.append((stored, counts_oldest(world, answer)))
        assert stored or not given[-1][1]
        return not stored

    with ThreadPoolExecutor(1) as pool:
        wait_until(lambda: answered() or given)
        removal = pool.submit(remove_oldest, world, client, "command")
        wait_until(answered)
        removal.result()
    assert given[0] == (True, True) and given[-1] == (False, False)
