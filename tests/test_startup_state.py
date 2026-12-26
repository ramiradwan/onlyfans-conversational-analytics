"""The owner of the startup states: who is told, when, and what runs meanwhile."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import main, startup_state
from app.analytics.errors import ProjectionBackpressure
from app.core.readiness import Listeners, look_again, startup_owner
from app.persistence.factory import create_canonical_repositories
from app.persistence.retention import CreatorVaultRetention
from tests import test_creator_vault_retention as vault
from tests.test_startup_review_regressions import Clock, Gate, followed, scheduler
from tests.wait_support import TEST_WAIT_SECONDS, wait_for_test_state

pytestmark = [pytest.mark.asyncio, pytest.mark.ci_tier("fast")]


async def told():
    """Let everything that is due on this loop run."""
    for _ in range(5):
        await asyncio.sleep(0)


async def test_a_listener_hears_each_state_once_and_nothing_without_a_change(monkeypatch):
    async with scheduler(monkeypatch):
        states, source, wake = main.app.state.startup_states, main.analytics_source, Mock()
        with states.listen("first", wake) as next_state:
            first = next_state()
            assert (first.findings, first.analytics) == ("ready", "ready")
            for _ in range(5):
                look_again()
            await told()
            wake.assert_not_called()
            assert next_state() is None
            source.failed = True
            await told()
            wake.assert_called_once_with()
            assert next_state().findings == "unavailable"
            assert next_state() is None
            # A repetition is asked for.
            assert next_state(again=True).findings == "unavailable"
            # A listener that comes late gets the newest state, and none if it is the one that it knows.
            source.failed = False
            await told()
            source.failed = True
            await told()
            assert wake.call_count == 3
            assert next_state() is None


async def test_the_connections_of_an_account_share_one_question(monkeypatch):
    asked = []

    def answers(_, account):
        asked.append(account)
        return True

    async with scheduler(monkeypatch) as owner:
        clock = Clock(monkeypatch)
        monkeypatch.setattr(owner, "_discovery_pending", True)
        monkeypatch.setattr(startup_state, "summary_answers", answers)
        with followed(summary=False) as opening:
            # The state of an open inbox does not need the answer.
            assert opening.now().analytics is None
            look_again()
            await told()
            assert not asked
            with followed() as one, followed() as two, followed("other") as other:
                assert [(await page.heard()).analytics for page in (one, two, other)] == [None] * 3
                assert [(await page.heard()).analytics for page in (one, two, other, opening)] == ["ready"] * 4
                assert (await main.app.state.startup_states.read("first")).analytics == "ready"
                assert sorted(asked) == ["first", "other"] and len(clock.timers) == 2


async def test_nothing_runs_while_nobody_listens(monkeypatch):
    asked, states = [], []
    async with scheduler(monkeypatch) as owner:
        clock = Clock(monkeypatch)
        monkeypatch.setattr(owner, "_discovery_pending", True)
        monkeypatch.setattr(startup_state, "summary_answers", lambda *_: asked.append(1) or True)
        with followed() as page, followed(summary=False):
            states.append(await page.heard())
            states.append(await page.heard())
            assert len(clock.timers) == 1
        for changes in range(3):
            look_again()
            main.analytics_source.failed = not changes % 2
            clock.advance(5)
            await told()
        assert [state.analytics for state in states] == [None, "ready"] and len(asked) == 1
        assert not clock.timers and not startup_owner.entries and not main.app.state.startup_states._accounts


@pytest.mark.parametrize("room", [False, True])
async def test_a_question_that_failed_or_found_no_room_is_asked_again_after_a_moment(monkeypatch, room):
    async with scheduler(monkeypatch) as owner:
        clock, check, asked = Clock(monkeypatch), owner.check_state, []

        def check_state(ask):
            asked.append(ask)
            if len(asked) > 1:
                return check(lambda: True)
            if room:
                return check(Mock(side_effect=OSError("fixture")))
            raise ProjectionBackpressure()

        monkeypatch.setattr(owner, "_discovery_pending", True)
        monkeypatch.setattr(owner, "check_state", check_state)
        with followed() as page:
            while (await page.heard()).analytics != "starting":
                pass
            # Nothing else changes here.
            clock.advance(.09)
            await told()
            assert len(asked) == 1
            clock.advance(.02)
            assert (await page.heard()).analytics == "ready" and len(asked) == 2


async def test_a_no_waits_for_a_change_and_the_repeat_of_a_connection_is_none(monkeypatch):
    async with scheduler(monkeypatch) as owner:
        clock, asked, answers = Clock(monkeypatch), Mock(wraps=owner.check_state), Mock(return_value=False)
        monkeypatch.setattr(owner, "_discovery_pending", True)
        monkeypatch.setattr(owner, "check_state", asked)
        monkeypatch.setattr(startup_state, "summary_answers", answers)
        with followed() as page:
            assert [(await page.heard()).analytics for _ in range(2)] == [None, "starting"]
            answers.return_value = True
            for _ in range(3):
                clock.advance(5)
                assert page.now().analytics == "starting"
                await told()
            assert asked.call_count == 1 and not clock.timers
            look_again()
            assert (await page.heard()).analytics == "ready"


async def test_without_a_listener_that_asks_only_memory_says_ready(monkeypatch):
    gate = Gate(lambda: False)
    async with scheduler(monkeypatch) as owner:
        monkeypatch.setattr(startup_state, "summary_answers", lambda *_: gate())
        with followed(summary=False) as opening:
            assert opening.now().analytics == "ready"
            monkeypatch.setattr(owner, "_discovery_pending", True)
            look_again()
            await told()
            assert opening.now().analytics is None
            main.analytics_source.account_fenced = lambda account: True
            await told()
            assert opening.now().analytics == "starting"
            main.analytics_source.account_fenced = lambda account: False
            await told()
            assert (opening.now().findings, opening.now().analytics) == ("ready", None)
            gate.hold()
            try:
                with followed() as page:
                    await gate.reached()
                    assert page.now().analytics is None
            finally:
                gate.open.set()


async def test_the_answer_from_a_scheduler_that_was_replaced_is_dropped(monkeypatch):
    asked, gate = [], Gate(lambda: True)

    def answers(owner, _):
        asked.append(owner)
        return owner is old and gate()

    async with scheduler(monkeypatch) as old, scheduler(monkeypatch) as new:
        monkeypatch.setattr(startup_state, "summary_answers", answers)
        for owner in (old, new):
            monkeypatch.setattr(owner, "_discovery_pending", True)
        main.app.state.analytics_scheduler = old
        gate.hold()
        try:
            with followed() as page:
                await gate.reached()
                main.app.state.analytics_scheduler = new
                look_again()
                assert [(await page.heard()).analytics for _ in range(2)] == [None, "starting"]
                gate.open.set()
                await wait_for_test_state(lambda: asked == [old, new])
                await told()
                assert page.now().analytics == "starting"
        finally:
            gate.open.set()


async def test_the_analysis_rows_need_no_question(monkeypatch):
    async with scheduler(monkeypatch) as owner:
        rows = SimpleNamespace(opened=False)
        monkeypatch.setattr(owner.pipeline, "message_analysis", rows)
        monkeypatch.setattr(owner, "_discovery_pending", True)
        monkeypatch.setattr(owner, "check_state", None)
        with followed() as page:
            assert (await page.heard()).analytics == "starting"
            rows.opened = True
            look_again()
            assert (await page.heard()).analytics == "ready"


async def test_the_check_of_an_account_is_told_while_another_one_is_checked(monkeypatch):
    checked, release = set(), asyncio.Event()

    async def check(account, revision, **_):
        if account == "other":
            await release.wait()
        checked.add(account)
        return True

    async with scheduler(monkeypatch) as owner:
        monkeypatch.setattr(owner, "_discovery_pending", True)
        monkeypatch.setattr(owner, "_projection_is_current", check)
        # The check can store what the Summary needs.
        monkeypatch.setattr(startup_state, "summary_answers", lambda _, account: account in checked)
        with followed() as page:
            assert [(await page.heard()).analytics for _ in range(2)] == [None, "starting"]
            checks = asyncio.create_task(owner.reconcile_once())
            try:
                assert (await page.heard()).analytics == "ready"
            finally:
                release.set()
                await checks


@pytest.mark.parametrize("fails", [False, True])
async def test_a_first_look_during_the_commit_of_a_deletion_waits_for_its_end(monkeypatch, fails):
    async with scheduler(monkeypatch):
        repositories = create_canonical_repositories("memory")
        database = repositories.database
        database.track_deletion_fences(frozenset())
        monkeypatch.setattr(vault, "ACCOUNT", "first")
        vault.seed_message(database)
        monkeypatch.setattr(main.canonical_store, "value", repositories.history)
        removed = Gate(database._removed_conversations)
        removed.fail = OSError("fixture") if fails else None
        monkeypatch.setattr(database, "_removed_conversations", removed)
        retention = CreatorVaultRetention(database, clock=lambda: vault.NOW)
        removed.hold()
        deletion = asyncio.create_task(asyncio.to_thread(retention.delete_message, "first", "message-1"))
        try:
            await removed.reached()
            assert database.committing_deletion == "first"
            with followed() as page, followed("other") as other:
                assert other.now().removals == 0
                question = asyncio.create_task(main.app.state.startup_states.read("first", opening=True))
                look_again()
                await told()
                assert page.now() is None and not question.done()
                removed.open.set()
                # The deletion asks for another look by itself, also when it is taken back.
                for state in (await page.heard(), await asyncio.wait_for(question, TEST_WAIT_SECONDS)):
                    assert (state.findings, state.removals) == ("ready", not fails)
        finally:
            removed.open.set()
            result, = await asyncio.gather(deletion, return_exceptions=True)
        assert isinstance(result, OSError) == fails


@pytest.mark.parametrize("fails", [False, True])
async def test_no_state_is_told_while_a_deletion_commits(monkeypatch, fails):
    async with scheduler(monkeypatch):
        repositories = create_canonical_repositories("memory")
        database = repositories.database
        database.track_deletion_fences(frozenset())
        monkeypatch.setattr(vault, "ACCOUNT", "first")
        vault.seed_message(database)
        monkeypatch.setattr(main.canonical_store, "value", repositories.history)
        # A deletion that is taken back stops before its commit. Any other one is gone from the store before its count.
        step = Gate(database._removed_conversations if fails else database._count_deletion)
        step.fail = OSError("fixture") if fails else None
        monkeypatch.setattr(database, step.step.__name__, step)
        retention, wake = CreatorVaultRetention(database, clock=lambda: vault.NOW), Mock()
        with main.app.state.startup_states.listen("first", wake) as connected:
            known = connected()
            assert known.removals == 0
            step.hold()
            deletion = asyncio.create_task(asyncio.to_thread(retention.delete_message, "first", "message-1"))
            try:
                await step.reached()
                with followed() as joined:
                    assert connected() is None and connected(again=True) is None and joined.now() is None
                    step.open.set()
                    state = await joined.heard()
                    assert (state.findings, state.removals) == ("ready", not fails)
                    await told()
                    # The page that was there hears only of a deletion that stands.
                    assert connected() == (None if fails else state)
            finally:
                step.open.set()
                result, = await asyncio.gather(deletion, return_exceptions=True)
        assert isinstance(result, OSError) == fails


async def test_a_deletion_that_ends_during_a_look_is_in_the_next_state(monkeypatch):
    async with scheduler(monkeypatch):
        counts = iter([0, 1])
        count = next(counts)

        def readiness(account):
            nonlocal count
            count = next(counts, count)
            return "ready"

        monkeypatch.setattr(main.canonical_store, "value", SimpleNamespace(database=SimpleNamespace(
            named_removals=lambda account: {"removals": count}, committing_deletion=None)))
        monkeypatch.setattr(main.analytics_source, "readiness", readiness)
        with followed() as page:
            assert page.now() is None
            look_again()
            assert (await page.heard()).removals == 1


async def test_a_loop_that_closes_does_not_keep_the_others_from_hearing():
    listeners, heard, ended = Listeners(), asyncio.Event(), asyncio.new_event_loop()
    ended.close()
    listeners.entries.append((ended, Mock()))
    with listeners.listen(heard.set):
        # Most of what changes a state runs in another thread.
        await asyncio.to_thread(listeners.tell)
        await asyncio.wait_for(heard.wait(), TEST_WAIT_SECONDS)
    assert len(listeners.entries) == 1


async def test_only_the_owner_hears_that_it_should_look_again():
    app = Path(main.__file__).parent
    users = {path.relative_to(app).as_posix() for path in app.rglob("*.py")
             if "startup_owner" in path.read_text(encoding="utf-8")}
    assert users == {"core/readiness.py", "startup_state.py"}
