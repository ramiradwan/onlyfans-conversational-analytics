"""A store that can't be opened now opens as soon as it can, without a new start of the program."""

from __future__ import annotations

import asyncio
import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.datastructures import State

from app import main
from app.bootstrap import StartupStore
from app.core import failure_report, repeats
from app.core.repeats import LONGEST_SECONDS, QUIET_SECONDS, Repeats
from app.persistence import sqlite_api as sqlite3
from app.persistence.history import ProjectionDamaged
from app.persistence.migrations import MigrationIntegrityError, MigrationLockError
from app.persistence.upgrade_lifecycle import UpgradeRecoveryRequired
from app.security.installation_key import InstallationKeyPolicyError, InstallationKeyUnavailable
from app.services import retention_maintenance
from tests.simulated_time import SimulatedTime

pytestmark = [pytest.mark.asyncio, pytest.mark.ci_tier("integration")]
SQLITE_BUSY, SQLITE_IOERR = 5, 10
start_analytics = main._start_durable_analytics


def coded(error: sqlite3.Error, code: int) -> sqlite3.Error:
    error.sqlite_errorcode = code
    return error


class Failing:
    """A step that fails until `until` seconds have passed."""

    def __init__(self, time, error, until, answer=None):
        self.time, self.error, self.until, self.answer, self.attempts = time, error, until, answer, 0

    def __call__(self, *args, **kwargs):
        self.attempts += 1
        if self.time.now < self.until:
            raise self.error
        return self.answer


@pytest.fixture
def opening(monkeypatch):
    """The start of the program with stores that the test makes fail."""
    time = SimulatedTime(monkeypatch, seconds=600)
    state = State()
    state.retained_history_checks = {}
    monkeypatch.setattr(main.app, "state", state)
    stores = SimpleNamespace(**{name: StartupStore(name) for name in ("canonical_store", "bridge_store", "analytics_source")})
    for name, store in vars(stores).items():
        monkeypatch.setattr(main, name, store)
    removals = Mock()
    removals.pending_accounts.return_value = []
    steps = {
        "messages": "app.persistence.factory.open_canonical_history",
        "inbox_file": "app.persistence.history.ProjectionRepository.open_database",
        "inbox": "app.persistence.factory.open_bridge_repositories",
        "deletions": "app.persistence.deletion_operations.ManagedDeletionOperations",
    }
    for target in steps.values():
        monkeypatch.setattr(target, Mock(return_value=removals))
    sweep = AsyncMock()
    monkeypatch.setattr(retention_maintenance, "start_default_retention_maintenance", sweep)
    inbox = SimpleNamespace(projection=SimpleNamespace(pending_accounts=lambda: []), start=AsyncMock())
    monkeypatch.setattr(main, "new_transport", lambda repositories: inbox)
    monkeypatch.setattr(main, "_start_durable_analytics", AsyncMock())
    told, stop = [], Mock()

    def fail(step, error, until):
        failing = Failing(time, error, until, removals)
        if step == "sweep":
            sweep.side_effect = failing
        else:
            monkeypatch.setattr(steps[step], failing)
        return failing

    def reported():
        return {(report["part"], report["code"], report["ends"]) for report in map(json.loads, told) if "part" in report}

    with failure_report.connected(told.append, stop):
        yield SimpleNamespace(time=time, stores=stores, inbox=inbox, fail=fail, told=told, reported=reported, stop=stop,
                              start=lambda: asyncio.wait_for(main._start_durable_history(time), 30))


@pytest.mark.parametrize("step,error,part", [
    ("messages", coded(sqlite3.OperationalError("locked"), SQLITE_BUSY), "messages"),
    ("messages", coded(sqlite3.OperationalError("disk"), SQLITE_IOERR), "messages"),
    ("messages", MigrationLockError("held"), "messages"),
    ("messages", PermissionError("held by another program"), "messages"),
    ("messages", MemoryError(), "messages"),
    ("deletions", coded(sqlite3.OperationalError("locked"), SQLITE_BUSY), "messages"),
    ("sweep", OSError("disk"), "messages"),
    ("inbox_file", OSError("disk"), "inbox"),
    ("inbox_file", coded(sqlite3.OperationalError("locked"), SQLITE_BUSY), "inbox"),
    ("inbox", OSError("disk"), "inbox"),
])
async def test_messages_and_inbox_open_when_their_cause_ends(opening, step, error, part):
    failing = opening.fail(step, error, until=90)
    await opening.start()
    assert failing.attempts > 2 and 90 <= opening.time.now < 90 + 2 * LONGEST_SECONDS
    assert opening.stores.canonical_store.readiness() == opening.stores.bridge_store.readiness() == "ready"
    assert opening.stores.bridge_store.value is opening.inbox
    assert opening.reported() == {(part, f"{part}_unavailable", False)}
    main._start_durable_analytics.assert_awaited_once()
    opening.stop.assert_not_called()


async def test_a_failure_is_shown_only_while_it_lasts(opening, monkeypatch):
    shown = []
    opening.fail("messages", OSError("disk"), until=40)
    wait = opening.time.wait

    def waiting(pause):
        before = opening.time.now
        shown.append((before, opening.stores.bridge_store.readiness()))
        return wait(pause)

    monkeypatch.setattr(opening.time, "wait", waiting)
    await opening.start()
    assert [state for at, state in shown if at < QUIET_SECONDS] == ["starting"] * sum(at < QUIET_SECONDS for at, _ in shown)
    assert {state for at, state in shown if at >= QUIET_SECONDS} == {"unavailable"}
    assert opening.stores.bridge_store.readiness() == "ready"


@pytest.mark.parametrize("step", ["messages", "deletions", "inbox_file"])
async def test_the_window_hears_once_that_the_messages_are_open(opening, monkeypatch, step):
    """From here on the program counts as running. What opens after the messages doesn't matter to it."""
    heard, write = [], opening.told.append

    def tell(line):
        if line == failure_report.OPENED:
            heard.append((opening.time.now, opening.stores.bridge_store.value))
        write(line)

    monkeypatch.setattr(failure_report, "_write", tell)
    opening.fail(step, OSError("disk"), until=90)
    await opening.start()
    [(at, inbox)] = heard
    assert inbox is None and (at >= 90 or step == "inbox_file")


@pytest.mark.parametrize("name,part", [
    ("canonical.sqlite3", "messages"),
    ("projections.sqlite3", "inbox"),
    ("analytics-projections.sqlite3", "analytics"),
])
async def test_a_file_that_changed_during_the_start_ends_the_program(opening, monkeypatch, name, part):
    """Only a new start looks at the file again, so another attempt can't succeed."""
    check = Mock(side_effect=UpgradeRecoveryRequired("upgrade_retained_state_changed"))
    monkeypatch.setattr(main, "_start_durable_analytics", start_analytics)
    main.app.state.retained_history_checks[name] = check
    opening.stop.side_effect = opening.time.set
    await opening.start()
    check.assert_called_once_with()
    assert opening.reported() == {(part, "upgrade_retained_state_changed", True)}
    opening.stop.assert_called_once_with()


@pytest.mark.parametrize("moment", ["storage", "waiting", "sweep"])
async def test_a_cancelled_start_begins_no_analytics(monkeypatch, moment):
    cancel = Event()

    class Sweep:
        @property
        def state(self):
            # The sweep can also end in the moment of the cancellation.
            cancel.set()
            return "ready" if moment == "sweep" else "starting"

    rows = SimpleNamespace(start=Mock(), projections=SimpleNamespace(
        startup_readiness=lambda: "ready", ensure_ready=cancel.set if moment == "storage" else lambda: None))
    runtime = SimpleNamespace(rows=rows, scheduler=None, questions=SimpleNamespace(report_clock=None))
    owner = SimpleNamespace(start_default_analytics_runtime=AsyncMock())
    store = StartupStore("analytics_source")
    monkeypatch.setattr(main.app, "state", State())
    monkeypatch.setattr(main, "analytics_source", store)
    monkeypatch.setattr(main, "_analytics_runtime", lambda: owner)
    monkeypatch.setattr(main, "prepare_optional_analytics", lambda: None)
    monkeypatch.setattr(main, "start_optional_dependencies", AsyncMock())
    monkeypatch.setattr(main, "configure_analytics_runtime", lambda: runtime)
    await asyncio.wait_for(start_analytics(cancel, asyncio.Event(), Sweep()), 30)
    assert rows.start.call_count == (moment != "storage")
    owner.start_default_analytics_runtime.assert_not_awaited()
    assert store.value is None


@pytest.mark.parametrize("error", [
    coded(sqlite3.DatabaseError("malformed"), sqlite3.SQLITE_CORRUPT),
    coded(sqlite3.DatabaseError("not a database"), sqlite3.SQLITE_NOTADB),
    MigrationIntegrityError("foreign keys"),
])
async def test_unreadable_messages_end_the_program_at_the_first_attempt(opening, error):
    failing = opening.fail("messages", error, until=float("inf"))
    await opening.start()
    assert failing.attempts == 1 and opening.stores.canonical_store.value is None
    assert opening.stores.canonical_store.readiness() == "unavailable"
    assert opening.reported() == {("messages", "messages_unreadable", True)}
    opening.stop.assert_called_once_with()


async def test_a_damaged_inbox_ends_its_attempts(opening):
    opening.inbox.start.side_effect = ProjectionDamaged("projection_damaged")
    await opening.start()
    opening.inbox.start.assert_awaited_once()
    assert opening.stores.bridge_store.readiness() == "unavailable"


@pytest.mark.parametrize("step", ["messages", "inbox_file", "inbox", "sweep"])
async def test_quitting_ends_the_attempts(opening, step):
    """The end of the program isn't held up by a pause, and nothing is opened after it."""
    opening.time.end = 20
    opening.fail(step, OSError("disk"), until=float("inf"))
    await opening.start()
    assert opening.stores.bridge_store.value is None
    opening.stop.assert_not_called()


@pytest.mark.parametrize("error", [InstallationKeyUnavailable("key_open_failed"), InstallationKeyPolicyError("policy")])
async def test_the_installation_key_is_asked_for_until_it_answers(monkeypatch, error):
    time, told, stop = SimulatedTime(monkeypatch, seconds=600), [], Mock()
    monkeypatch.setattr(main.settings, "websocket_auth_mode", "local_session")
    policy = isinstance(error, InstallationKeyPolicyError)
    key = Failing(time, InstallationKeyUnavailable("key_open_failed"), until=70)
    evaluated = Mock(side_effect=lambda: None)
    monkeypatch.setattr(main, "initialize_installation_key", key)
    monkeypatch.setattr(main, "_evaluate_activation", evaluated)
    with failure_report.connected(lambda line: told.append(json.loads(line)), stop):
        assert main.activate_runtime() is True
        evaluated.assert_called_once_with()
        if policy:
            key.error = error
        await asyncio.wait_for(main._activate_later(time), 30)
    if policy:
        # A key that breaks the policy never becomes one that keeps it.
        assert key.attempts == 2 and told[-1]["code"] == "program_failed" and told[-1]["ends"]
        stop.assert_called_once_with()
    else:
        assert time.now >= 70 and evaluated.call_count == 2
        assert {(report["part"], report["code"]) for report in told} == {("activation", "installation_key_unavailable")}
        stop.assert_not_called()


async def test_the_pauses_grow_to_their_limit_and_begin_again(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(repeats, "time", SimpleNamespace(monotonic=lambda: clock.now))
    attempts = Repeats()
    assert not attempts.due and not attempts.lasts
    pauses = []
    for _ in range(10):
        pauses.append(attempts.failed())
        assert not attempts.due
        clock.now += pauses[-1]
        assert attempts.due
    assert pauses[:4] == [.2, .4, .8, 1.6] and pauses[-2:] == [LONGEST_SECONDS] * 2
    assert attempts.lasts
    attempts.succeeded()
    assert not attempts.lasts and attempts.failed() == .2


async def test_a_quit_during_a_pause_ends_it_at_once():
    cancel, entered = Event(), asyncio.Event()

    async def attempt():
        entered.set()
        raise OSError("disk")

    running = asyncio.create_task(main._repeated(cancel, "messages", "messages_unavailable", attempt))
    await entered.wait()
    cancel.set()
    assert await asyncio.wait_for(running, 5) is False
