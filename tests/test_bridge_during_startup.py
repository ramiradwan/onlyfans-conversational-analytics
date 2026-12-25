"""A page connects as soon as the program answers, and the connection brings the start."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from contextlib import ExitStack
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from app import bootstrap, main
from app.api.dependencies import require_analytics_account
from app.api.endpoints import transport_ws
from app.bootstrap import StartupStore, analytics_source, bridge_store, canonical_store, transport_manager
from app.core.readiness import listeners, readiness_changed, startup_step
from app.persistence.retention import CreatorVaultRetention
from app.protocol import BRIDGE_TO_BRAIN_ADAPTER
from app.transport import DEV_ACCOUNT_ID
from app.transport.manager import InMemoryTransportManager
from tests.test_projection_v2 import chat, commit_seed, raw_message
from tests.test_websocket_transport import fixture, summary_question  # noqa: F401
from tests.wait_support import TEST_WAIT_SECONDS, wait_for_test_state

pytestmark = [pytest.mark.ci_tier("integration")]

CAPABILITIES = ["bridge.lifetime", "companion.checkpoint", "startup.ready", "analytics.heads", "inbox.window",
                "inbox.search", "report.progress", "model.progress"]


@pytest.fixture(autouse=True)
def bounded_frames(monkeypatch):
    """A frame that never comes fails its test."""
    async def frame(socket):
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            return await socket._send_rx.receive()

    monkeypatch.setattr(WebSocketTestSession, "receive", lambda socket: socket.portal.call(frame, socket))


def connect(socket):
    hello = fixture("bridge.hello")
    hello["payload"]["capabilities"].extend(CAPABILITIES)
    socket.send_json(hello)
    session = socket.receive_json()
    assert session["type"] == "bridge.session"
    return dict(connection_id=session["payload"]["connection_id"], creator_account_id=DEV_ACCOUNT_ID,
                bridge_session_id=hello["payload"]["bridge_session_id"])


def startup(socket):
    frame = socket.receive_json()
    assert frame["type"] == "system.state", frame
    return frame["payload"]["startup"]


@pytest.fixture
def inbox(monkeypatch):
    """The program with an inbox whose state the test sets. The state is not repeated."""
    transport_manager.reset()
    monkeypatch.setattr(transport_ws, "STATE_REPEAT_SECONDS", 3600)
    with TestClient(main.app) as client:
        client.portal.call(asyncio.sleep, 0)

        def become(state):
            bridge_store.storage_state = lambda: state

        become("starting")
        try:
            yield SimpleNamespace(client=client, become=become)
        finally:
            bridge_store.storage_state = None
            transport_manager.reset()


@pytest.fixture
def question(summary_question):  # noqa: F811
    """An open question about the saved Summary, of a program that has nothing published."""
    main.app.state.analytics_scheduler.pipeline = SimpleNamespace(projections=None)
    return summary_question


def until_companion(socket):
    """The frames up to the first companion state, which ends what a new connection gets."""
    frames = []
    while not frames or frames[-1]["type"] != "companion.state":
        frames.append(socket.receive_json())
    return frames


def test_a_page_connects_before_the_inbox_opens_and_hears_every_step(inbox):
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        first = startup(socket)
        assert (first["inbox"], "steps" in first) == ("starting", False)
        with startup_step("messages_check", "inbox"):
            assert startup(socket)["steps"] == {"inbox": "messages_check"}
            with startup_step("inbox_update", "inbox"):
                assert startup(socket)["steps"] == {"inbox": "inbox_update"}
            assert startup(socket)["steps"] == {"inbox": "messages_check"}
        assert "steps" not in startup(socket)
        inbox.become("ready")
        assert startup(socket)["inbox"] == "ready"
        frames = until_companion(socket)
        assert [frame["type"] for frame in frames].count("state.snapshot") == 1
        assert frames[0]["type"] == "state.snapshot"


def test_the_state_is_repeated_only_after_its_time(inbox, monkeypatch):
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        assert startup(socket)["inbox"] == "starting"
        for _ in range(3):
            # Work that changes nothing for the page.
            inbox.client.portal.call(readiness_changed)
            inbox.client.portal.call(asyncio.sleep, .05)
        inbox.become("unavailable")
        assert startup(socket)["inbox"] == "unavailable"
    monkeypatch.setattr(transport_ws, "STATE_REPEAT_SECONDS", .01)
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        assert [startup(socket)["inbox"] for _ in range(3)] == ["unavailable"] * 3


def test_the_first_state_waits_for_no_store(inbox, question):
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        assert "analytics" not in startup(socket)
        assert not question.done()


def commands():
    """Each message that a page can send after its hello, from the protocol itself."""
    union = BRIDGE_TO_BRAIN_ADAPTER.json_schema()["discriminator"]["mapping"]
    return sorted(set(union) - {"bridge.hello"})


@pytest.mark.parametrize("kind", commands())
def test_no_message_is_carried_out_before_the_inbox_opens(inbox, monkeypatch, kind):
    for name in ("send_snapshot", "watch_startup", "watch_companion", "bind_bridge"):
        monkeypatch.setattr(InMemoryTransportManager, name, AsyncMock(side_effect=AssertionError(name)))
    monkeypatch.setattr(transport_ws, "InboxSearch", lambda *_: pytest.fail("the search was opened"))
    payload = {"state.resync": dict(last_applied_view_revision=0, reason="revision_gap"),
               "inbox.search": dict(query="row", unread=False, after=None)}.get(kind, dict(active=True))
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        identity = connect(socket)
        assert startup(socket)["inbox"] == "starting"
        message = dict(protocol_version="2", type=kind, message_id=str(uuid4()), payload=dict(payload, **identity))
        BRIDGE_TO_BRAIN_ADAPTER.validate_json(json.dumps(message))
        for _ in range(3):
            socket.send_json(message)
            answer = socket.receive_json()
            assert (answer["type"], answer["correlation_id"]) == ("protocol.error", message["message_id"])
            assert (answer["payload"]["code"], answer["payload"]["fatal"], answer["payload"]["retryable"]) == (
                "pre_handshake", False, True)
        inbox.become("unavailable")
        assert startup(socket)["inbox"] == "unavailable"
        socket.send_json(message)
        assert socket.receive_json()["payload"]["code"] == "pre_handshake"
        assert not transport_manager.bridges


# Where the inbox opens while a page connects. A closed one opens again for the page.
@pytest.mark.parametrize("moment", ["before", "while the state is sent", "after", "closes before the binding",
                                    "closes during the list", "a projection pass lists it"])
def test_a_page_gets_its_first_list_once_in_every_order(inbox, monkeypatch, question, moment):
    lists, tell, snapshot, bind = [], transport_ws._tell_page, transport_manager.send_snapshot, transport_manager.bind_bridge

    async def told(websocket, kind, payload, *args):
        await tell(websocket, kind, payload, *args)
        if moment == "while the state is sent" and kind == "system.state":
            inbox.become("ready")

    async def bound(*args, **kwargs):
        binding = await bind(*args, **kwargs)
        if moment == "closes before the binding":
            inbox.become("starting")
            asyncio.get_running_loop().call_later(.05, inbox.become, "ready")
        return binding

    async def listed(binding, *args, **kwargs):
        if moment == "closes during the list" and not lists:
            lists.append("closed")
            inbox.become("starting")
            asyncio.get_running_loop().call_later(.05, inbox.become, "ready")
            return None
        if moment == "a projection pass lists it" and not lists:
            lists.append("passed")
            await snapshot(binding)
        return await snapshot(binding, *args, **kwargs)

    monkeypatch.setattr(transport_ws, "_tell_page", told)
    monkeypatch.setattr(transport_manager, "bind_bridge", bound)
    monkeypatch.setattr(transport_manager, "send_snapshot", listed)
    if moment not in ("while the state is sent", "after"):
        inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        if moment == "after":
            assert startup(socket)["inbox"] == "starting"
            inbox.become("ready")
        frames = until_companion(socket)
        # Nothing waited for the analysis, and its answer brings no second list.
        assert not question.done()
        question.set_result(True)
        while frames[-1]["payload"].get("startup", {}).get("analytics") != "ready":
            frames.append(socket.receive_json())
        # Everything that was still on its way comes before a repeated state.
        binding, = transport_manager.bridges.values()
        while "state.snapshot" not in [frame["type"] for frame in frames]:
            frames.append(socket.receive_json())
        inbox.client.portal.call(binding.refresh_system, True)
        frames.append(socket.receive_json())
        assert frames[-1]["type"] == "system.state"
    kinds = [frame["type"] for frame in frames]
    assert kinds.count("state.snapshot") == 1, kinds
    states = [frame["payload"]["startup"]["inbox"] for frame in frames[:kinds.index("state.snapshot")]
              if frame["type"] == "system.state"]
    assert states[-1] == "ready", "the list came before the state that opens the page's session"


@pytest.mark.parametrize("moment", ["while it starts", "before the binding"])
def test_a_removal_before_the_first_list_leaves_only_the_new_list(inbox, monkeypatch, moment):
    commit_seed(SimpleNamespace(history=transport_manager.history), account_id=DEV_ACCOUNT_ID,
                chats=[chat("kept"), chat("removed")], messages=[raw_message("message", "removed")])
    transport_manager.projection.catch_up(DEV_ACCOUNT_ID)
    database, bind = transport_manager.canonical_database, transport_manager.bind_bridge
    removals = database.deletion_count(DEV_ACCOUNT_ID)

    async def remove():
        await asyncio.to_thread(CreatorVaultRetention(database).delete_conversation, DEV_ACCOUNT_ID, "removed")
        # Whatever removes messages asks for the new list itself.
        transport_manager.schedule_projection(DEV_ACCOUNT_ID)

    async def bound(*args, **kwargs):
        if moment == "before the binding":
            await remove()
        return await bind(*args, **kwargs)

    monkeypatch.setattr(transport_manager, "bind_bridge", bound)
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        assert startup(socket)["removals"] == removals
        if moment == "while it starts":
            inbox.client.portal.call(remove)
        inbox.become("ready")
        frames = until_companion(socket)
        while "state.snapshot" not in [frame["type"] for frame in frames]:
            frames.append(socket.receive_json())
        # Everything that was still on its way comes before a repeated state.
        binding, = transport_manager.bridges.values()
        inbox.client.portal.call(binding.refresh_system, True)
        frames.append(socket.receive_json())
    assert {row["conversation_id"] for frame in frames if frame["type"] == "state.snapshot"
            for row in frame["payload"]["conversations"]} == {"kept"}
    assert frames[-1]["payload"]["startup"]["removals"] == removals + 1


def test_an_inbox_that_opens_again_does_not_wait_for_a_running_question(inbox, question):
    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        until_companion(socket)
        inbox.become("starting")
        while startup(socket)["inbox"] != "starting":
            pass
        inbox.become("ready")
        while startup(socket)["inbox"] != "ready":
            pass
        assert not question.done()
        assert socket.receive_json()["type"] == "state.snapshot"


def test_many_pages_leave_nothing_behind_when_they_close_during_a_start(inbox):
    client = inbox.client

    def tasks():
        return Counter(task.get_coro().__qualname__ for task in asyncio.all_tasks())

    before, watching = client.portal.call(tasks), set(listeners)
    for _ in range(3):
        with ExitStack() as pages:
            sockets = [pages.enter_context(client.websocket_connect("/ws/bridge")) for _ in range(8)]
            for socket in sockets:
                connect(socket)
                assert startup(socket)["inbox"] == "starting"
            assert len(listeners) == len(watching) + 8
            for state in ("unavailable", "starting"):
                inbox.become(state)
                for socket in sockets:
                    assert startup(socket)["inbox"] == state
    client.portal.call(wait_for_test_state, lambda: tasks() <= before)
    assert set(listeners) == watching
    assert not transport_manager.bridges


@pytest.mark.parametrize("change", ["ended", "another"])
def test_a_session_that_ends_during_the_start_ends_its_connection(inbox, monkeypatch, change):
    policy = transport_ws.connection_runtime_policy
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        assert startup(socket)["inbox"] == "starting"

        def changed(websocket):
            current = policy(websocket)
            identity = current.identity if change == "another" else None
            return SimpleNamespace(identity=identity and SimpleNamespace(
                principal_id=identity.principal_id, creator_account_id="another", session_id=identity.session_id))

        monkeypatch.setattr(transport_ws, "connection_runtime_policy", changed)
        inbox.become("starting")
        answer = socket.receive_json()
        assert (answer["type"], answer["payload"]["code"], answer["payload"]["fatal"]) == (
            "protocol.error", "unauthorized", True)
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()


async def test_a_binding_that_ended_during_its_first_list_gets_no_watcher():
    read, before, tasks = AsyncMock(), set(listeners), asyncio.all_tasks()
    binding = SimpleNamespace(connection_id="page")
    manager = SimpleNamespace(bridges={"page": object()})
    await InMemoryTransportManager.watch_startup(manager, binding, read)
    read.assert_not_awaited()
    assert (set(listeners), asyncio.all_tasks()) == (before, tasks)


def test_a_store_tells_every_change_of_its_state():
    store = StartupStore("fixture")
    heard = []
    entry = Mock(call_soon_threadsafe=lambda call: call()), Mock(set=lambda: heard.append(store.readiness()))
    listeners.add(entry)
    try:
        store.value = object()
        store.storage_state = lambda: "unavailable"
        store.failed = True
    finally:
        listeners.discard(entry)
    assert heard == ["ready", "unavailable", "unavailable"]


@pytest.mark.parametrize("cause,retrying", [("sweep", True), ("storage", True), ("validation", False),
                                            ("services", False), ("start", False)])
async def test_the_state_tells_whether_the_program_tries_again(monkeypatch, cause, retrying):
    """Only a cause that ends without a restart is `retrying`, in the state and in a refused read."""
    services = SimpleNamespace(bound=False, failure="failed" if cause == "services" else None)
    projections = SimpleNamespace(startup_readiness=lambda: "unavailable" if cause in ("storage", "validation") else "ready",
                                  initial_validation_failed=cause == "validation", ensure_ready=lambda: None)
    owner = SimpleNamespace(startup_services_bound=lambda _: cause != "services",
                            start_default_analytics_runtime=AsyncMock(side_effect=RuntimeError if cause == "start" else None))
    runtime = SimpleNamespace(pipeline=SimpleNamespace(projections=projections), scheduler=None, questions=None,
                              dependencies=services, findings=None, message_analysis=None)
    source = StartupStore("analytics_projection_storage_unavailable")
    monkeypatch.setattr(main, "analytics_source", source)
    monkeypatch.setattr(bootstrap, "analytics_source", source)
    monkeypatch.setattr(main.app.state, "analytics_scheduler", None, raising=False)
    monkeypatch.setattr(main.app.state, "report_clock", None, raising=False)
    monkeypatch.setattr(main, "_check_retained_store", AsyncMock())
    monkeypatch.setattr(main, "_analytics_runtime", lambda: owner)
    monkeypatch.setattr(main, "prepare_optional_analytics", lambda: None)
    monkeypatch.setattr(main, "start_optional_dependencies", AsyncMock())
    monkeypatch.setattr(main, "configure_analytics_runtime", lambda: runtime)
    cancel, sweep = Event(), SimpleNamespace(state="unavailable" if cause == "sweep" else "ready")
    start = asyncio.create_task(main._start_durable_analytics(cancel, asyncio.Event(), sweep))
    try:
        await wait_for_test_state(lambda: source.readiness() == "unavailable")
        states = await main.store_readiness(DEV_ACCOUNT_ID)
        assert (states["analytics"], states.get("retrying", False)) == ("unavailable", retrying)
        with pytest.raises(HTTPException) as refused:
            require_analytics_account(DEV_ACCOUNT_ID)
        assert (refused.value.status_code, refused.value.headers.get("Retry-After")) == (503, "5" if retrying else None)
        if cause == "sweep":
            sweep.state = "ready"
            await asyncio.wait_for(start, TEST_WAIT_SECONDS)
            states = await main.store_readiness(DEV_ACCOUNT_ID)
            assert (states["analytics"], "retrying" in states) == ("ready", False)
    finally:
        cancel.set()
        await asyncio.gather(start, return_exceptions=True)


async def test_the_saved_data_stream_tells_when_a_store_changes(monkeypatch):
    """The page has no connection of its own there. Its stream wakes a read that a closed store refused."""
    from app.api.endpoints.webauthn import AccessEventResponse, AccessStreams

    sent, closed = [], asyncio.Event()
    streams = AccessStreams()

    async def send(message):
        sent.append(message.get("body", b"").decode())

    async def receive():
        await closed.wait()
        return {"type": "http.disconnect"}

    states = ["available", 1]
    database = SimpleNamespace(observe_commits=lambda wake: main.nullcontext())
    response = AccessEventResponse(streams, lambda: tuple(states), database, lambda: None, archive=True)
    before = set(listeners)
    serving = asyncio.create_task(response({"type": "http"}, receive, send))
    try:
        await wait_for_test_state(lambda: any("event: access" in text for text in sent))
        assert not any("event: stores" in text for text in sent)
        canonical_store.failed = False
        await wait_for_test_state(lambda: any("event: stores" in text for text in sent))
        states[0] = "locked"
        analytics_source.failed = False
        await asyncio.wait_for(serving, TEST_WAIT_SECONDS)
    finally:
        closed.set()
        await asyncio.gather(serving, return_exceptions=True)
    assert set(listeners) == before
