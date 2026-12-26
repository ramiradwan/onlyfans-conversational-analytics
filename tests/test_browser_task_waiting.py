"""The paired waiting window: advertised sessions only, opened on accept, ended unless dispatched."""
import json
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.bootstrap import transport_manager
from app.core.trusted_extensions import STORE_EXTENSIONS
from app.onboarding import timing
from app.onboarding.companion import WaitingWindows
from app.provisioning.events import events
from test_companion_browser_controls import ACCOUNT, REPORT, Channel, link
from tests.wait_support import wait_for_test_state

pytestmark = [pytest.mark.ci_tier("fast")]
ADVERTISEMENT = {"controls": ["browser.task.end"], "task_purposes": []}


@pytest.fixture(autouse=True)
def reset_manager():
    transport_manager.reset()
    transport_manager.browser_task_advertised = None
    timing.reset()
    yield
    transport_manager.reset()
    transport_manager.browser_task_advertised = None


async def opened(*, waiting=True):
    channel = Channel()
    session = link(channel)
    await session.report(REPORT)
    await session.capabilities(ADVERTISEMENT)
    if waiting:
        assert await session.waiting({}) == {}
    return channel, session


def waits(channel):
    return [value for value in channel.sent if str(value.get("action", "")).startswith("browser.task.waiting")]


class Operations:
    """The coordinator surface the waiting windows read: closure, operation state and the connected pairing's extension."""

    def __init__(self, holder="a" * 32):
        self.states: dict[str, str] = {}
        self._closed = False
        self.holder = holder
        self.store = SimpleNamespace(database=SimpleNamespace(read=self.read))

    @contextmanager
    def read(self):
        states, holder = self.states, self.holder

        class Connection:
            def execute(self, sql, params):
                if "FROM agent_pairings" in sql:
                    return SimpleNamespace(fetchone=lambda: {"extension_id": holder})
                state = states.get(params[0])
                return SimpleNamespace(fetchone=lambda: None if state is None else {"state": state})
        yield Connection()

    def windows(self, extension_id="a" * 32):
        """Waiting windows of sign-ins that belong to this extension."""
        tasks = SimpleNamespace(store=self.store, sign_in_extension=lambda _: extension_id)
        return WaitingWindows(self, tasks, transport_manager)


def operation(action="auth.select", *, verb="select", browser=True, account=ACCOUNT):
    scope = {"creator_account_id": account, "browser": {"extension_id": "a" * 32} if browser else None}
    if verb is not None:
        scope["authentication_intent"] = {"verb": verb}
    return {"operation_id": str(uuid4()), "action": action, "owner_scope_json": json.dumps(scope)}


@pytest.mark.asyncio
async def test_waiting_advertisement_follows_the_end_advertisement_and_carries_nothing():
    channel = Channel()
    session = link(channel)
    await session.report(REPORT)
    with pytest.raises(ValueError):
        await session.waiting({})
    await session.capabilities(ADVERTISEMENT)
    with pytest.raises(ValueError):
        await session.waiting({"controls": ["browser.task.waiting"]})
    assert await session.waiting({}) == {}


@pytest.mark.asyncio
async def test_waiting_controls_reach_only_an_advertising_session_and_are_closed():
    silent, quiet = await opened(waiting=False)
    operation_id = str(uuid4())
    assert await transport_manager.send_browser_task_waiting(ACCOUNT, quiet.token, operation_id, expires_at=1) is False
    assert waits(silent) == []
    channel, session = await opened()
    assert await transport_manager.send_browser_task_waiting(ACCOUNT, session.token, operation_id, expires_at=1900000000)
    assert await transport_manager.send_browser_task_waiting(ACCOUNT, session.token, operation_id, expires_at=None)
    opened_control, ended = waits(channel)
    assert set(opened_control) == {"type", "id", "action", "operation_id", "expires_at"}
    assert (opened_control["action"], opened_control["operation_id"], opened_control["expires_at"]) == (
        "browser.task.waiting", operation_id, 1900000000)
    assert set(ended) == {"type", "id", "action", "operation_id"}
    assert (ended["action"], ended["operation_id"]) == ("browser.task.waiting.end", operation_id)


@pytest.mark.asyncio
async def test_an_accepted_sign_in_opens_its_window_at_once_and_ends_it_when_refused():
    channel, _ = await opened()
    operations = Operations()
    windows = operations.windows()
    value = operation()
    operations.states[value["operation_id"]] = "accepted"
    windows.accepted(value)
    await wait_for_test_state(lambda: waits(channel))
    assert [(item["action"], item["operation_id"]) for item in waits(channel)] == [("browser.task.waiting", value["operation_id"])]
    operations.states[value["operation_id"]] = "refused"
    events.publish()
    await wait_for_test_state(lambda: len(waits(channel)) >= 2)
    assert [item["action"] for item in waits(channel)] == ["browser.task.waiting", "browser.task.waiting.end"]


@pytest.mark.asyncio
async def test_a_dispatched_sign_in_keeps_its_window_and_any_other_delivery_ends_it():
    channel, _ = await opened()
    operations = Operations()
    windows = operations.windows()
    kept, ended = operation(), operation("account.connect")
    for value in (kept, ended):
        operations.states[value["operation_id"]] = "waiting"
        windows.accepted(value)
    await wait_for_test_state(lambda: len(waits(channel)) >= 2)
    windows.delivered(kept["operation_id"], "dispatched")
    windows.delivered(ended["operation_id"], "unreachable")
    await wait_for_test_state(lambda: not windows._holds and len(waits(channel)) >= 3)
    actions = {(item["action"], item["operation_id"]) for item in waits(channel)}
    assert ("browser.task.waiting.end", kept["operation_id"]) not in actions
    assert ("browser.task.waiting.end", ended["operation_id"]) in actions


@pytest.mark.asyncio
async def test_only_sign_in_selection_with_an_extension_and_a_paired_session_opens_a_window():
    channel, _ = await opened()
    operations = Operations()
    windows = operations.windows()
    for value in (operation("auth.cancel", verb="cancel"), operation("account.connect", verb=None),
                  operation(browser=False), operation(account=None), operation(account="another-creator"),
                  operation("browser.access", verb=None)):
        operations.states[value["operation_id"]] = "accepted"
        windows.accepted(value)
    await wait_for_test_state(lambda: not windows._holds)
    assert waits(channel) == []
    operations._closed = True
    windows.accepted(operation())
    assert not windows._holds
    assert waits(channel) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("connected,chosen", [tuple(STORE_EXTENSIONS), tuple(STORE_EXTENSIONS)[::-1]])
async def test_the_window_opens_only_in_the_extension_that_the_sign_in_belongs_to(connected, chosen):
    channel, _ = await opened()
    operations = Operations(connected)
    for extension_id, expected in ((chosen, []), (connected, ["browser.task.waiting"])):
        windows, value = operations.windows(extension_id), operation()
        operations.states[value["operation_id"]] = "accepted"
        windows.accepted(value)
        await wait_for_test_state(lambda: waits(channel) or not windows._holds)
        assert [item["action"] for item in waits(channel)] == expected
        windows.delivered(value["operation_id"], "dispatched")
        await wait_for_test_state(lambda: not windows._holds)
