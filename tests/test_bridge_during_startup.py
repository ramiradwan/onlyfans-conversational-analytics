"""A page connects as soon as the program answers, and the connection brings the start."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from concurrent.futures import Future
from contextlib import ExitStack, suppress
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from itertools import dropwhile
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
from app.api.endpoints import saved_data, transport_ws
from app.bootstrap import StartupStore, bridge_store, transport_manager
from app.core import failure_report, repeats
from app.core.readiness import startup_owner, startup_step
from app.persistence import sqlite_api as sqlite3
from app.persistence.companion_pairing import CompanionPairingPersistence
from app.persistence.database import _close_kept
from app.persistence.history import ProjectionCursorStale, ProjectionDamaged
from app.persistence.migrations import is_unreadable
from app.persistence.retention import CreatorVaultRetention
from app.protocol import BRIDGE_TO_BRAIN_ADAPTER
from app.transport import DEV_ACCOUNT_ID, manager as transport
from app.transport.manager import InMemoryTransportManager
from tests.test_connections_between_operations import damage
from tests.test_projection_v2 import chat, commit_seed, raw_message
from tests.test_websocket_transport import fixture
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


def connect(socket, *more):
    hello = fixture("bridge.hello")
    hello["payload"]["capabilities"].extend([*CAPABILITIES, *more])
    socket.send_json(hello)
    session = socket.receive_json()
    assert session["type"] == "bridge.session"
    # A page that does not ask for heartbeats refuses a field that it does not know.
    assert session["payload"].get("heartbeat_interval_seconds", "none") == (
        transport_ws.BRIDGE_HEARTBEAT_SECONDS if "bridge.heartbeat" in more else "none")
    return dict(connection_id=session["payload"]["connection_id"], creator_account_id=DEV_ACCOUNT_ID,
                bridge_session_id=hello["payload"]["bridge_session_id"])


def startup(socket):
    frame = socket.receive_json()
    assert frame["type"] == "system.state", frame
    return frame["payload"]["startup"]


@pytest.fixture
def inbox(monkeypatch):
    """The program with an inbox whose state and a clock whose time the test sets. The state is not repeated."""
    transport_manager.reset()
    monkeypatch.setattr(transport_ws, "STATE_REPEAT_SECONDS", 3600)
    with TestClient(main.app) as client:
        client.portal.call(asyncio.sleep, 0)

        def become(state):
            bridge_store.storage_state = lambda: state

        async def forward(seconds):
            loop = asyncio.get_running_loop()
            now = loop.time
            monkeypatch.setattr(loop, "time", lambda: now() + seconds)

        become("starting")
        try:
            yield SimpleNamespace(client=client, become=become, forward=partial(client.portal.call, forward))
        finally:
            bridge_store.storage_state = None
            transport_manager.reset()


@pytest.fixture
def opening_rows(inbox, monkeypatch):
    """Keep row storage in its opening state while the inbox becomes ready."""
    from app.core.readiness import look_again

    scheduler = main.app.state.analytics_scheduler
    with monkeypatch.context() as patch:
        patch.setattr(type(scheduler.rows), "opened", property(lambda rows: False))

        def finish():
            patch.undo()
            look_again()

        yield finish


def until(socket, last):
    """The frames up to the one that `last` accepts. Frames that repeat cannot keep a test running."""
    frames, end = [], time.monotonic() + TEST_WAIT_SECONDS
    while not frames or not last(frames[-1]):
        assert time.monotonic() < end, Counter(frame["type"] for frame in frames)
        frames.append(socket.receive_json())
    return frames


def until_companion(socket):
    """The frames up to the first companion state, which ends what a new connection gets."""
    return until(socket, lambda frame: frame["type"] == "companion.state")


def the_rest(client, page, socket):
    """What is still on its way to a page, with one repeat of its state."""
    client.portal.call(wait_for_test_state, lambda: not transport_manager._projection_tasks)
    binding = next(item for item in transport_manager.bridges.values() if str(item.connection_id) == page["connection_id"])
    told = binding.startup
    client.portal.call(binding.queue_system_repair)
    client.portal.call(wait_for_test_state, lambda: binding.startup is not told)
    client.portal.call(wait_for_test_state, lambda: not transport_manager._projection_tasks)
    binding.waiting["end"] = '{"type": "end"}', None
    client.portal.call(binding.queued.set)
    return until(socket, lambda frame: frame["type"] == "end")[:-1]


def lists(frames):
    return [frame["payload"] for frame in frames if frame["type"] == "state.snapshot"]


def states(frames):
    """The states of the start. A frame of another sender carries none before the connection has its first."""
    return [frame["payload"]["startup"] for frame in frames
            if frame["type"] == "system.state" and "startup" in frame["payload"]]


def kept_message(name):
    """Return a message that no sweep removes while the test runs."""
    return raw_message(f"message-{name}", name) | {"sent_at": datetime.now(timezone.utc).isoformat()}


def seed(account=DEV_ACCOUNT_ID, *, due=True):
    """Add a chat with one message, due for removal unless the test needs it to stay."""
    name = f"due-{uuid4()}"
    message = raw_message(f"message-{name}", name) if due else kept_message(name)
    commit_seed(SimpleNamespace(history=transport_manager.history), account_id=account, stream_id=uuid4(),
                chats=[chat(name)], messages=[message])
    transport_manager.projection.catch_up(account)
    return name


def expire(account=DEV_ACCOUNT_ID):
    """Remove what is due, as a sweep does, and return the new count of removals."""
    count = transport_manager.canonical_database.deletion_count(account)
    saved_data._enforce_retention(account)
    assert transport_manager.canonical_database.deletion_count(account) == count + 1
    return count + 1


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
        inbox.become("unavailable")
        assert startup(socket)["inbox"] == "unavailable"
    monkeypatch.setattr(transport_ws, "STATE_REPEAT_SECONDS", .01)
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        assert [startup(socket)["inbox"] for _ in range(3)] == ["unavailable"] * 3


def test_the_first_state_waits_for_no_store(inbox, opening_rows):
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        state = startup(socket)
        assert state["inbox"] == state["analytics"] == "starting"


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
                                    "closes during the list", "a projection pass lists it", "the read fails once"])
def test_a_page_gets_its_first_list_once_in_every_order(inbox, monkeypatch, opening_rows, moment):
    calls, tell, snapshot, bind = [], transport_ws._tell_page, transport_manager.send_snapshot, transport_manager.bind_bridge
    window = transport_manager.projection.window_snapshot

    def read(*args, **options):
        if moment == "the read fails once" and not calls:
            calls.append("failed")
            raise LookupError
        return window(*args, **options)

    async def told(websocket, kind, payload, *args):
        await tell(websocket, kind, payload, *args)
        if moment == "while the state is sent" and kind == "system.state":
            inbox.become("ready")

    async def bound(*args, **kwargs):
        binding = await bind(*args, **kwargs)
        if moment == "closes before the binding":
            inbox.become("starting")
        return binding

    async def listed(binding, *args, **kwargs):
        if moment == "closes during the list" and not calls:
            calls.append("closed")
            inbox.become("starting")
            return None
        if moment == "closes during the list":
            calls.append("listed")
        if moment == "a projection pass lists it" and not calls:
            calls.append("passed")
            await snapshot(binding)
        return await snapshot(binding, *args, **kwargs)

    reading, release = Event(), Event()
    if moment == "closes during the list":
        watch = transport_manager.watch_startup

        async def watch_slow_heads(binding, states):
            page = binding.websocket.state
            original = page.publication_reader

            def held(*args, **kwargs):
                reading.set()
                assert release.wait(TEST_WAIT_SECONDS)
                return original(*args, **kwargs)

            page.publication_reader = held
            await watch(binding, states)

        monkeypatch.setattr(transport_manager, "watch_startup", watch_slow_heads)

    monkeypatch.setattr(transport_ws, "_tell_page", told)
    monkeypatch.setattr(transport_manager, "bind_bridge", bound)
    monkeypatch.setattr(transport_manager, "send_snapshot", listed)
    monkeypatch.setattr(transport_manager.projection, "window_snapshot", read)
    if moment not in ("while the state is sent", "after"):
        inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        page = connect(socket)
        if moment == "after":
            assert startup(socket)["inbox"] == "starting"
            inbox.become("ready")
        try:
            frames = until_companion(socket)
            if moment == "closes during the list":
                # Let the convergence pass finish while the watcher's first state is still pending.
                assert reading.wait(TEST_WAIT_SECONDS)
                inbox.client.portal.call(transport_manager.project_committed_state, DEV_ACCOUNT_ID)
                assert calls == ["closed"]
        finally:
            release.set()
        if moment in ("closes before the binding", "closes during the list"):
            # Companion and analytics can both arrive while the inbox is still closed.
            if not any(state["inbox"] == "starting" for state in states(frames)):
                frames += until(socket, lambda frame: frame["payload"].get("startup", {}).get("inbox") == "starting")
            assert not lists(frames)
            inbox.become("ready")
            frames += until(socket, lambda frame: frame["type"] == "state.snapshot")
        # Opening the analysis store must not send a second list.
        assert states(frames)[-1]["analytics"] == "starting"
        opening_rows()
        frames += until(socket, lambda frame: frame["payload"].get("startup", {}).get("analytics") == "ready")
        frames += the_rest(inbox.client, page, socket)
    kinds = [frame["type"] for frame in frames]
    assert kinds.count("state.snapshot") == 1, kinds
    before_list = states(frames[:kinds.index("state.snapshot")])
    assert before_list[-1]["inbox"] == "ready", "the list came before the state that opens the page's session"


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
        page = connect(socket)
        assert startup(socket)["removals"] == removals
        if moment == "while it starts":
            inbox.client.portal.call(remove)
        inbox.become("ready")
        frames = until_companion(socket)
        if not lists(frames):
            frames += until(socket, lambda frame: frame["type"] == "state.snapshot")
        frames += the_rest(inbox.client, page, socket)
    rows = [{row["conversation_id"] for row in item["conversations"]} for item in lists(frames)]
    assert rows == [{"kept"}]
    assert states(frames)[-1]["removals"] == removals + 1


def test_the_state_of_the_text_analysis_does_not_wait_for_the_analytics(inbox, monkeypatch):
    monkeypatch.setattr(main, "analytics_source", StartupStore("fixture"))
    monkeypatch.setattr(main.app.state, "report_clock", None, raising=False)
    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        page = connect(socket, "storage.heads", "text_analysis.heads")
        told = until(socket, lambda frame: frame["payload"].get("storage", {}).get("text_analysis"))[-1]
        assert told["payload"]["startup"]["analytics"] == "starting"
        # The connection lasts.
        the_rest(inbox.client, page, socket)


def test_an_inbox_that_opens_again_does_not_wait_for_analysis(inbox, opening_rows):
    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        until_companion(socket)
        inbox.become("starting")
        until(socket, lambda frame: frame["payload"].get("startup", {}).get("inbox") == "starting")
        inbox.become("ready")
        frames = until(socket, lambda frame: frame["type"] == "state.snapshot")
        assert states(frames)[-1]["inbox"] == "ready"
        assert states(frames)[-1]["analytics"] == "starting"


@pytest.mark.parametrize("remove", [
    lambda name: expire(),
    lambda name: CreatorVaultRetention(transport_manager.canonical_database).delete_conversation(DEV_ACCOUNT_ID, name),
], ids=["expiry", "deletion"])
def test_a_removal_that_nobody_reports_brings_its_state_and_one_list(inbox, remove):
    name = seed()
    removals = transport_manager.canonical_database.deletion_count(DEV_ACCOUNT_ID)
    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        page = connect(socket)
        frames = until_companion(socket) + the_rest(inbox.client, page, socket)
        assert [item["removals"] for item in lists(frames)] == [removals]
        remove(name)
        frames = until(socket, lambda frame: frame["type"] == "state.snapshot") + the_rest(inbox.client, page, socket)
    assert frames[0]["type"] == "system.state"
    assert len(lists(frames)) == 1
    told = [item for frame in frames for item in states([frame]) + lists([frame])]
    # The state of the analysis can change right before the removal, and that frame still tells the old count.
    after = list(dropwhile(lambda item: item["removals"] == removals, told))
    assert after[0] in states(frames) and lists(frames)[0] in after
    # Each frame since then tells on its own which chat lost messages.
    for item in after:
        assert (item["removals"], item["removed"][name], item["removed_since"] <= removals) == (removals + 1, removals + 1, True)


def test_an_activation_waits_for_the_state_that_names_a_removal(inbox, monkeypatch):
    from app.analytics import publication_events

    name, entered, release = seed(), Event(), Event()
    read = publication_events.publication_heads

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(TEST_WAIT_SECONDS)
        return read(*args, **kwargs)

    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        page = connect(socket)
        until_companion(socket)
        the_rest(inbox.client, page, socket)
        monkeypatch.setattr(publication_events, "publication_heads", held)
        try:
            count = expire()
            assert entered.wait(TEST_WAIT_SECONDS)
            # Finish the inbox replay before the watcher can announce the removal.
            inbox.client.portal.call(transport_manager.project_committed_state, DEV_ACCOUNT_ID)
            binding = next(iter(transport_manager.bridges.values()))
            assert binding.listed == count - 1
        finally:
            release.set()
        frames = until(socket, lambda frame: frame["type"] == "state.snapshot")
        assert states(frames)[-1]["removed"][name] == count
        frames += the_rest(inbox.client, page, socket)
        assert [item["removals"] for item in lists(frames)] == [count]


def test_a_removal_right_after_the_first_list_brings_another_one(inbox):
    seed()
    removals = transport_manager.canonical_database.deletion_count(DEV_ACCOUNT_ID)
    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        page = connect(socket)
        assert startup(socket)["removals"] == removals
        # A queued list can still be superseded. Expire only after the page receives it.
        frames = until(socket, lambda frame: frame["type"] == "state.snapshot")
        assert frames[-1]["payload"]["removals"] == removals
        assert expire() == removals + 1
        frames += until(socket, lambda frame: frame["type"] == "state.snapshot")
        frames += the_rest(inbox.client, page, socket)
    assert [item["removals"] for item in lists(frames)] == [removals, removals + 1]


# The state itself is read from the first table, and the second one only for new messages.
@pytest.mark.parametrize("table", ["projection_accounts", "projection_messages"])
def test_an_inbox_file_damaged_while_the_program_runs_ends_the_program(inbox, table):
    """The file can't be replaced while it is in use. The next start makes it again from the messages."""
    seed(due=False)
    inbox.become("ready")
    store, run = transport_manager.projection.database, inbox.client.portal.call
    told, stop = [], Mock()
    with (inbox.client.websocket_connect("/ws/bridge") as first,
          failure_report.connected(lambda line: told.append(json.loads(line)), stop)):
        page = connect(first)
        until_companion(first)
        the_rest(inbox.client, page, first)
        whole = damage(store, table=table)
        try:
            name = f"new-{uuid4()}"
            commit_seed(SimpleNamespace(history=transport_manager.history), account_id=DEV_ACCOUNT_ID,
                        stream_id=uuid4(), chats=[chat(name)], messages=[kept_message(name)])
            with pytest.raises(ProjectionDamaged) as raised:
                run(transport_manager.project_committed_state, DEV_ACCOUNT_ID)
            assert is_unreadable(raised.value.__cause__)
            assert [(report["part"], report["code"], report["ends"]) for report in told] == [
                ("inbox", "inbox_damaged", True)]
            stop.assert_called_once_with()
            # No repeat is left, and the sweep that runs each second goes on.
            # A prior attempt can leave a cancelled handle on the same failure record.
            timer = transport_manager._projection_failures[DEV_ACCOUNT_ID].repeat
            assert timer is None or timer.cancelled()
            run(transport_manager.expire, datetime.now(timezone.utc))
        finally:
            run(transport_manager.stop)
            _close_kept(store.path)
            store.path.write_bytes(whole)


@pytest.mark.parametrize("table", ["account_messages", "account_heads", "history_settings", "account_coverage_heads"])
def test_a_page_hears_that_the_app_keeps_trying_while_the_messages_cannot_be_read(inbox, monkeypatch, table):
    monkeypatch.setattr(transport, "PROJECTION_FAILURE_QUIET_SECONDS", 0)

    def told(frames):
        return [(frame["payload"]["readiness"], frame["payload"]["processing_mode"], frame["payload"]["detail"])
                for frame in frames if frame["type"] == "system.state"][-1]

    seed(due=False)
    inbox.become("ready")
    store, run = transport_manager.canonical_database, inbox.client.portal.call
    with inbox.client.websocket_connect("/ws/bridge") as first:
        page = connect(first)
        until_companion(first)
        the_rest(inbox.client, page, first)
        name = f"new-{uuid4()}"
        commit_seed(SimpleNamespace(history=transport_manager.history), account_id=DEV_ACCOUNT_ID,
                    stream_id=uuid4(), chats=[chat(name)], messages=[kept_message(name)])
        whole = damage(store, table=table)
        try:
            with suppress(sqlite3.DatabaseError):
                run(transport_manager.project_committed_state, DEV_ACCOUNT_ID)
            failing = "unavailable", "resyncing", "projection_failed"
            assert told(the_rest(inbox.client, page, first)) == failing
            # The checkpoint of the connection passes, and a page that opens now hears the same.
            inbox.forward(5)
            transport_manager._pairing_wake.set()
            assert told(the_rest(inbox.client, page, first)) == failing
            with inbox.client.websocket_connect("/ws/bridge") as second:
                page = connect(second)
                frames = until_companion(second)
                assert told(frames + the_rest(inbox.client, page, second)) == failing
        finally:
            run(transport_manager.stop)
            _close_kept(store.path)
            store.path.write_bytes(whole)


def test_removals_are_told_while_the_list_is_still_being_read(inbox, monkeypatch):
    names = [seed()]
    read, reading, release = transport_manager.projection.window_snapshot, Event(), Event()

    def held(*args, **options):
        payload = read(*args, **options)
        reading.set()
        assert release.wait(TEST_WAIT_SECONDS)
        return payload

    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        page = connect(socket)
        until_companion(socket)
        inbox.client.portal.call(wait_for_test_state, lambda: not transport_manager._projection_tasks)
        monkeypatch.setattr(transport_manager.projection, "window_snapshot", held)
        try:
            counts = []
            for number in range(3):
                if number:
                    names.append(seed())
                counts.append(expire())
                frames = until(socket, lambda frame: frame["payload"].get("startup", {}).get("removals") == counts[-1])
                assert not lists(frames) and states(frames)[-1]["removed"][names[-1]] == counts[-1]
                assert reading.wait(TEST_WAIT_SECONDS)
        finally:
            release.set()
        frames = until(socket, lambda frame: frame["type"] == "state.snapshot")
        frames += the_rest(inbox.client, page, socket)
    # The overtaken list goes out with its older count, and one list follows for the removals during its read.
    assert [item["removals"] for item in lists(frames)] == [counts[0], counts[-1]]
    assert lists(frames)[-1]["removed"].items() >= dict(zip(names, counts)).items()


@pytest.mark.parametrize("cause,refusals", [("removal", 1), ("removal", 2), ("removal", 5), ("question", 2), ("failure", 2)])
def test_a_refused_list_comes_later(inbox, monkeypatch, cause, refusals):
    # Advancing the checkpoint clock can also wake the expiry sweep.
    seed(due=cause == "removal")
    read, refused = transport_manager.projection.window_snapshot, []

    def refuse(*args, **options):
        if len(refused) < refusals:
            refused.append(None)
            raise LookupError if cause == "failure" else ProjectionCursorStale("cursor_stale")
        return read(*args, **options)

    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        page = connect(socket)
        until_companion(socket)
        inbox.client.portal.call(wait_for_test_state, lambda: not transport_manager._projection_tasks)
        monkeypatch.setattr(transport_manager.projection, "window_snapshot", refuse)
        if cause == "removal":
            expire()
        else:
            socket.send_json(dict(protocol_version="2", type="state.resync", message_id=str(uuid4()),
                                  payload=dict(page, last_applied_view_revision=0, reason="revision_gap")))
        inbox.client.portal.call(wait_for_test_state, lambda: refused)
        removals, frames = transport_manager.canonical_database.deletion_count(DEV_ACCOUNT_ID), []
        # Each checkpoint asks for the list while it is missing.
        end = time.monotonic() + TEST_WAIT_SECONDS
        while not lists(frames):
            assert time.monotonic() < end, len(refused)
            inbox.forward(5)
            frames += until_companion(socket)
        frames += the_rest(inbox.client, page, socket)
    assert len(refused) == refusals
    assert [item["removals"] for item in lists(frames)] == [removals]


@pytest.mark.parametrize("held", ["the inbox", "the first list", "the session check"])
def test_a_page_hears_that_its_connection_lives_whatever_holds_its_frames(inbox, monkeypatch, held):
    guard, read = transport_ws._guard_pairing_reader, transport_manager.projection.window_snapshot
    entered, release = Event(), Event()

    def hold(answer):
        entered.set()
        assert release.wait(TEST_WAIT_SECONDS)
        return answer()

    def guarded(websocket, binding):
        guard(websocket, binding)
        websocket.state.pairing_reader = partial(hold, websocket.state.pairing_reader)

    if held == "the first list":
        monkeypatch.setattr(transport_manager.projection, "window_snapshot",
                            lambda *args, **options: hold(partial(read, *args, **options)))
    elif held == "the session check":
        monkeypatch.setattr(transport_ws, "_guard_pairing_reader", guarded)
    if held != "the inbox":
        inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket, "bridge.heartbeat")
        startup(socket)
        assert held == "the inbox" or entered.wait(TEST_WAIT_SECONDS)
        try:
            for _ in range(30 // transport_ws.BRIDGE_HEARTBEAT_SECONDS):
                inbox.forward(transport_ws.BRIDGE_HEARTBEAT_SECONDS)
                heard = socket.receive_json()
                assert (heard["type"], heard["payload"]) == ("bridge.heartbeat", {})
        finally:
            release.set()
            inbox.become("ready")
        assert len(lists(until(socket, lambda frame: frame["type"] == "state.snapshot"))) == 1


def test_an_older_page_gets_no_heartbeat(inbox):
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        startup(socket)
        inbox.forward(transport_ws.BRIDGE_HEARTBEAT_SECONDS)
        inbox.become("unavailable")
        assert startup(socket)["inbox"] == "unavailable"


@pytest.mark.parametrize("left, told", [(None, None), (90, 90), (-5, 0)])
def test_a_page_that_asks_learns_how_long_its_sign_in_lasts(inbox, monkeypatch, left, told):
    policy = transport_ws.connection_runtime_policy
    now = datetime.fromtimestamp(1_800_000_000.7, timezone.utc)
    monkeypatch.setattr(transport_ws, "utc_now", lambda: now)

    def signed_in(websocket):
        current = policy(websocket)
        return replace(current, identity=replace(
            current.identity, session_expires_at=None if left is None else int(now.timestamp()) + left))

    monkeypatch.setattr(transport_ws, "connection_runtime_policy", signed_in)
    for asks in (True, False):
        with inbox.client.websocket_connect("/ws/bridge") as socket:
            hello = fixture("bridge.hello")
            hello["payload"]["capabilities"].extend([*CAPABILITIES, *["session.remaining"] * asks])
            socket.send_json(hello)
            # A page that does not ask refuses a field that it does not know.
            session = socket.receive_json()["payload"]
            assert session.get("session_remaining_seconds", "none") == ("none" if told is None or not asks else told)


@pytest.mark.parametrize("fails", ["a send", "the pairing read"])
def test_a_page_that_the_program_drops_hears_of_it_and_gets_a_list_again(inbox, monkeypatch, fails):
    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        page = connect(socket)
        until_companion(socket)
        the_rest(inbox.client, page, socket)
        # A repair can reach the client before the checkpoint fails. Exercise that ordering.
        def pending():
            return socket._send_rx.statistics().current_buffer_used

        if fails == "the pairing read":
            inbox.client.portal.call(transport_manager.broadcast_system_state, DEV_ACCOUNT_ID)
            inbox.client.portal.call(wait_for_test_state, pending)

        queued = Future()

        def fail(*args, **kwargs):
            queued.set_result(pending())
            raise LookupError

        with monkeypatch.context() as patched:
            fault = AsyncMock(side_effect=fail)
            patched.setattr(transport_manager, "send_bridge" if fails == "a send" else "_send_pairing_head", fault)
            if fails == "a send":
                inbox.client.portal.call(transport_manager.broadcast_agent_state, DEV_ACCOUNT_ID)
            else:
                inbox.forward(5)
            # Only status frames already delivered when the fault occurred may precede the close.
            for _ in range(queued.result(timeout=TEST_WAIT_SECONDS)):
                assert socket.receive_json()["type"] == "system.state"
            with pytest.raises(WebSocketDisconnect) as ended:
                socket.receive_json()
            fault.assert_awaited_once()
        assert ended.value.code == 1013 and not transport_manager.bridges
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        connect(socket)
        assert len(lists(until_companion(socket))) == 1


def test_the_checkpoint_goes_out_while_the_pairing_revision_cannot_be_read(inbox, monkeypatch):
    inbox.become("ready")
    with inbox.client.websocket_connect("/ws/bridge") as socket:
        page = connect(socket)
        revision = until_companion(socket)[-1]["payload"]["revision"]
        the_rest(inbox.client, page, socket)
        monkeypatch.setattr(CompanionPairingPersistence, "head", Mock(side_effect=LookupError))
        for _ in range(3):
            inbox.forward(5)
            checkpoint = until_companion(socket)[-1]["payload"]
            # The page compares its list with this revision, and asks for a list that it misses.
            assert checkpoint["revision"] == revision and "view_revision" in checkpoint


def test_every_page_of_the_account_hears_of_a_removal_and_no_page_of_another(inbox):
    other = "account-" + str(uuid4())
    names = [seed(), seed(other)]
    inbox.become("ready")
    with ExitStack() as opened:
        sockets = [opened.enter_context(inbox.client.websocket_connect("/ws/bridge")) for _ in range(2)]
        pages = [connect(socket) for socket in sockets]
        for socket in sockets:
            until_companion(socket)
        before = transport_manager.canonical_database.deletion_count(DEV_ACCOUNT_ID)
        assert expire(other) == 1
        for page, socket in zip(pages, sockets):
            frames = the_rest(inbox.client, page, socket)
            assert (lists(frames), {item["removals"] for item in states(frames)}) == ([], {before})
        removals = expire()
        for page, socket in zip(pages, sockets):
            frames = until(socket, lambda frame: frame["type"] == "state.snapshot") + the_rest(inbox.client, page, socket)
            assert [item["removals"] for item in lists(frames)] == [removals]
            # A row update for the old count may already be on its way when the removal commits.
            counts = [item["removals"] for item in states(frames)]
            assert counts == sorted(counts) and set(counts) <= {before, removals} and counts[-1] == removals
            for item in lists(frames) + states(frames):
                assert names[1] not in item["removed"]
                assert item["removed"].get(names[0]) == (removals if item["removals"] == removals else None)


def test_many_pages_leave_nothing_behind_when_they_close_during_a_start(inbox):
    client = inbox.client

    def tasks():
        return Counter(task.get_coro().__qualname__ for task in asyncio.all_tasks())

    before, watching = client.portal.call(tasks), len(startup_owner.entries)
    for _ in range(3):
        with ExitStack() as pages:
            sockets = [pages.enter_context(client.websocket_connect("/ws/bridge")) for _ in range(8)]
            for socket in sockets:
                connect(socket)
                assert startup(socket)["inbox"] == "starting"
            assert len(startup_owner.entries) == watching + 8
            for state in ("unavailable", "starting"):
                inbox.become(state)
                for socket in sockets:
                    assert startup(socket)["inbox"] == state
    client.portal.call(wait_for_test_state, lambda: tasks() <= before)
    assert len(startup_owner.entries) == watching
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
        inbox.become("unavailable")
        answer = socket.receive_json()
        assert (answer["type"], answer["payload"]["code"], answer["payload"]["fatal"]) == (
            "protocol.error", "unauthorized", True)
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()


async def test_a_binding_that_ended_during_its_first_list_gets_no_watcher():
    states, tasks = Mock(), asyncio.all_tasks()
    binding = SimpleNamespace(connection_id="page")
    manager = SimpleNamespace(bridges={"page": object()})
    await InMemoryTransportManager.watch_startup(manager, binding, states)
    states.listen.assert_not_called()
    assert asyncio.all_tasks() == tasks


def test_a_store_tells_every_change_of_its_state(monkeypatch):
    store = StartupStore("fixture")
    heard = []
    loop = Mock(call_soon_threadsafe=lambda wake: wake())
    monkeypatch.setattr(startup_owner, "entries", [(loop, lambda: heard.append(store.readiness()))])
    store.value = object()
    store.storage_state = lambda: "unavailable"
    store.failed = True
    assert heard == ["ready", "unavailable", "unavailable"]


@pytest.mark.parametrize("cause", ["sweep", "check", "import", "storage", "start", "services"])
async def test_analytics_open_by_themselves_when_their_cause_ends(monkeypatch, cause):
    """A cause that lasts is shown, and the program goes on trying. A refused read names when to ask again."""
    failing, clock = {cause}, SimpleNamespace(now=0.0)
    monkeypatch.setattr(repeats, "time", SimpleNamespace(monotonic=lambda: clock.now))

    def unless(name, answer=None):
        if name in failing:
            raise RuntimeError(name)
        return answer

    services = SimpleNamespace(bound=False, failing=cause == "services")
    projections = SimpleNamespace(startup_readiness=lambda: "ready", ensure_ready=lambda: unless("storage"))
    owner = SimpleNamespace(startup_services_bound=lambda _: "services" not in failing,
                            start_default_analytics_runtime=AsyncMock(side_effect=lambda: unless("start")))
    runtime = SimpleNamespace(rows=SimpleNamespace(projections=projections, start=lambda **_: None),
                              scheduler=None, questions=SimpleNamespace(report_clock=None),
                              dependencies=services, findings=None)
    source = StartupStore("analytics_projection_storage_unavailable")
    for module in (main, bootstrap):
        monkeypatch.setattr(module, "analytics_source", source)
    monkeypatch.setattr(main.app.state, "analytics_scheduler", None, raising=False)
    monkeypatch.setattr(main.app.state, "report_clock", None, raising=False)
    monkeypatch.setattr(main, "_check_retained_store", AsyncMock(side_effect=lambda name: unless("check")))
    monkeypatch.setattr(main, "_analytics_runtime", lambda: unless("import", owner))
    monkeypatch.setattr(main, "prepare_optional_analytics", Mock())
    monkeypatch.setattr(main, "start_optional_dependencies", AsyncMock())
    monkeypatch.setattr(main, "configure_analytics_runtime", lambda: runtime)

    def wait(pause):
        # The cause lasts for longer than a failure is kept quiet.
        clock.now += pause
        if clock.now > 60:
            time.sleep(.01)
        return cancel.is_set()

    cancel, sweep = Event(), SimpleNamespace(state="unavailable" if cause == "sweep" else "ready")
    monkeypatch.setattr(cancel, "wait", wait)
    start = asyncio.create_task(main._start_durable_analytics(cancel, asyncio.Event(), sweep))
    try:
        await wait_for_test_state(lambda: source.readiness() == "unavailable")
        assert (await main.app.state.startup_states.read(DEV_ACCOUNT_ID)).analytics == "unavailable"
        with pytest.raises(HTTPException) as refused:
            require_analytics_account(DEV_ACCOUNT_ID)
        assert (refused.value.status_code, refused.value.headers.get("Retry-After")) == (503, "5")
        failing.clear()
        sweep.state = "ready"
        await asyncio.wait_for(start, TEST_WAIT_SECONDS)
        assert (await main.app.state.startup_states.read(DEV_ACCOUNT_ID)).analytics == "ready"
        # What the program installs once isn't installed again with each attempt.
        main.prepare_optional_analytics.assert_called_once_with()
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
    response = AccessEventResponse(streams, lambda: tuple(states), database, lambda: None,
                                   stores=partial(main.app.state.startup_states.listen, DEV_ACCOUNT_ID))
    before = len(startup_owner.entries)
    serving = asyncio.create_task(response({"type": "http"}, receive, send))
    try:
        await wait_for_test_state(lambda: any("event: access" in text for text in sent))
        assert not any("event: stores" in text for text in sent)
        monkeypatch.setattr(bridge_store, "storage_state", lambda: "unavailable")
        await wait_for_test_state(lambda: any("event: stores" in text for text in sent))
        states[0] = "locked"
        monkeypatch.setattr(bridge_store, "storage_state", lambda: "starting")
        await asyncio.wait_for(serving, TEST_WAIT_SECONDS)
    finally:
        closed.set()
        await asyncio.gather(serving, return_exceptions=True)
    assert len(startup_owner.entries) == before
