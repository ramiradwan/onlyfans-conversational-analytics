"""The owner of the startup states: who is told, when, and what runs meanwhile."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import main
from app.core.readiness import Listeners, look_again, startup_owner
from app.persistence.factory import create_canonical_repositories
from app.persistence.retention import CreatorVaultRetention
from tests import test_creator_vault_retention as vault
from tests.test_startup_review_regressions import Gate, followed, scheduler
from tests.wait_support import TEST_WAIT_SECONDS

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


async def test_connections_share_the_state_and_release_it_when_the_last_listener_leaves(monkeypatch):
    async with scheduler(monkeypatch) as owner:
        states = main.app.state.startup_states
        with followed() as first, followed() as other:
            assert first.now() == other.now() and len(states._accounts) == 1
            owner.rows.opened = False
            look_again()
            await told()
            assert first.now().analytics == other.now().analytics == "starting"
            owner.rows.opened = True
            look_again()
            await told()
            assert first.now().analytics == other.now().analytics == "ready"
        assert not startup_owner.entries and not states._accounts


async def test_the_state_changes_with_its_storage_owner(monkeypatch):
    async with scheduler(monkeypatch) as owner:
        with followed() as page:
            assert (await page.heard()).analytics == "ready"
            owner.stop()
            assert (await page.heard()).analytics == "unavailable"
            assert (await main.app.state.startup_states.read("other")).analytics == "unavailable"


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
                question = asyncio.create_task(main.app.state.startup_states.read("first"))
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

        def readiness(account=None):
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
