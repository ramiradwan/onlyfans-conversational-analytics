"""The program goes on while a change of the message store takes its time.

The removals here stand still inside their transaction until the test lets them go on.
"""

from __future__ import annotations

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.analytics import runtime
from app.api.endpoints import creator_vault, transport_ws
from app.api.security import get_runtime_policy
from app.bootstrap import transport_manager
from app.main import app
from app.persistence.factory import create_canonical_repositories
from app.persistence.retention import CreatorVaultRetention
from app.persistence.store_writer import StoreWriter, WriterClosed
from app.services import retention_maintenance
from app.transport import DEV_ACCOUNT_ID
from app.transport.manager import (
    LEASE_EXPIRED_CLOSE_CODE, LEASE_TIMEOUT_SECONDS, REQUIRED_CONFIG_REVISION, InMemoryTransportManager, utc_now,
)
from tests.inner_protocol_harness import inner_protocol_app  # noqa: F401
from tests.test_bridge_during_startup import bounded_frames, connect, until, until_companion  # noqa: F401
from tests.test_creator_vault_api import (
    READINESS, creator_csrf, message_exists, policy, post_command, reset_test_state, seed_message,
)
from tests.test_websocket_transport import (
    agent_handshake, bind_agent_payload, commit_fixture_snapshot, fixture,
)
from tests.wait_support import TEST_WAIT_SECONDS, wait_for_test_state

pytestmark = [pytest.mark.ci_tier("integration")]

AGENT = "/__test__/agent-protocol"
COMMANDS = "/api/v1/settings/creator-vault/commands"
REMOVE = {"action": "delete_conversation", "target_id": "removed-chat"}
SETTINGS = "/api/v1/settings/history"
PAUSE = {
    "desired_state": "paused", "consent_policy_version": None, "accept_consent": False, "recent_window_days": 30,
    "page_size": 100, "pages_per_wake": 2, "request_interval_ms": 500, "retry_limit": 3,
}
# What the extension reports about itself, with the change that stores it.
REPORTS = {
    "agent.heartbeat": "_record_heartbeat", "presence.observed": "_record_presence",
    "config.applied": "_record_config_applied", "command.result": "record_command_result",
}


@pytest.fixture
def program(inner_protocol_app):  # noqa: F811
    reset_test_state()
    app.dependency_overrides[get_runtime_policy] = lambda: policy()
    with TestClient(app) as client, ThreadPoolExecutor(3) as pool:
        yield SimpleNamespace(client=client, pool=pool)
    app.dependency_overrides.clear()
    reset_test_state()


@pytest.fixture
def removal(program, monkeypatch):
    running, released = Event(), Event()
    purge = CreatorVaultRetention._purge_scope
    database = transport_manager.canonical_database
    patience = database.busy_timeout_ms

    def held(*scope):
        running.set()
        assert released.wait(TEST_WAIT_SECONDS), "the removal was never released"
        purge(*scope)

    monkeypatch.setattr(CreatorVaultRetention, "_purge_scope", staticmethod(held))

    def start(*, impatient=False):
        seed_message(message_id="removed", chat_id="removed-chat", participant_id="removed-fan")
        if impatient:
            # A change that does not wait for its turn finds the store locked, and fails at once.
            # The projection has a thread of its own and does wait for the store, so it ends first.
            program.client.portal.call(wait_for_test_state, lambda: not transport_manager._projection_tasks)
            monkeypatch.setattr(database, "busy_timeout_ms", 1)
        answer = program.pool.submit(post_command, program.client, REMOVE, csrf=creator_csrf())
        assert running.wait(TEST_WAIT_SECONDS)
        return answer

    def release():
        monkeypatch.setattr(database, "busy_timeout_ms", patience)
        released.set()

    yield SimpleNamespace(start=start, running=running, release=release)
    released.set()


@pytest.fixture
def asked(monkeypatch):
    """Return when the program has asked for a change, which then waits for its turn."""
    run, names = StoreWriter.run, []

    def noted(writer, change, *args, **options):
        names.append(change.__name__)
        return run(writer, change, *args, **options)

    def wait(name, times=1):
        deadline = time.monotonic() + TEST_WAIT_SECONDS
        while names.count(name) < times:
            assert time.monotonic() < deadline, f"{name} was not asked for: {names}"
            time.sleep(.01)

    monkeypatch.setattr(StoreWriter, "run", noted)
    return wait


def answers(program):
    return program.client.get(READINESS).status_code == 200


def save(seq, session, hello):
    frame = bind_agent_payload(fixture("ingest.delta"), session, hello)
    frame["message_id"] = str(uuid4())
    frame["payload"].update(event_id=str(uuid4()), source_seq=seq)
    frame["payload"]["change"]["message"]["message_id"] = f"saved-{seq}"
    return frame


def test_a_page_keeps_its_connection_and_its_answers(program, removal):
    with program.client.websocket_connect("/ws/bridge") as page:
        connect(page)
        until_companion(page)
        answer, since = removal.start(), utc_now()
        assert answers(program)
        # The program repeats the page's state every five seconds.
        until(page, lambda frame: frame["type"] == "companion.state"
              and datetime.fromisoformat(frame["payload"]["changed_at"]) > since)
        assert not answer.done()
        removal.release()
        assert answer.result(TEST_WAIT_SECONDS).status_code == 200
        until(page, lambda frame: frame["type"] == "state.snapshot")


def test_saves_wait_for_the_removal_and_keep_their_order(program, removal, asked, monkeypatch):
    send, told = transport_manager.send_agent, []

    async def noted(websocket, kind, payload, **options):
        if kind == "ingest.ack":
            told.append((payload["committed_source_seq"], message_exists(f"saved-{payload['committed_source_seq']}")))
        await send(websocket, kind, payload, **options)

    with program.client.websocket_connect(AGENT) as extension:
        hello, session = agent_handshake(extension)
        commit_fixture_snapshot(extension, session, hello)
        monkeypatch.setattr(transport_manager, "send_agent", noted)
        answer = removal.start(impatient=True)
        for seq in (1, 2):
            extension.send_json(save(seq, session, hello))
        asked("ingest_delta")
        assert answers(program)
        assert not answer.done() and not told
        removal.release()
        frames = [extension.receive_json() for _ in range(2)]
        assert answer.result(TEST_WAIT_SECONDS).status_code == 200
    assert [frame["type"] for frame in frames] == ["ingest.ack"] * 2
    assert told == [(1, True), (2, True)]
    assert not message_exists("removed")


def test_saves_go_on_while_a_removal_is_cleaned_up(program, monkeypatch):
    cleaning, released, reconcile = Event(), Event(), runtime.reconcile_findings_erasure

    def held(*args, **options):
        cleaning.set()
        assert released.wait(TEST_WAIT_SECONDS)
        return reconcile(*args, **options)

    monkeypatch.setattr(runtime, "reconcile_findings_erasure", held)
    with program.client.websocket_connect(AGENT) as extension:
        hello, session = agent_handshake(extension)
        commit_fixture_snapshot(extension, session, hello)
        seed_message(message_id="removed", chat_id="removed-chat", participant_id="removed-fan")
        answer = program.pool.submit(post_command, program.client, REMOVE, csrf=creator_csrf())
        try:
            assert cleaning.wait(TEST_WAIT_SECONDS)
            extension.send_json(save(1, session, hello))
            assert extension.receive_json()["type"] == "ingest.ack"
            assert not answer.done()
        finally:
            released.set()
        assert answer.result(TEST_WAIT_SECONDS).status_code == 200


def test_a_save_whose_connection_was_replaced_while_it_waited_is_refused(program, removal, asked):
    with program.client.websocket_connect(AGENT) as first:
        hello, session = agent_handshake(first)
        commit_fixture_snapshot(first, session, hello)
        answer = removal.start()
        with program.client.websocket_connect(AGENT) as second:
            second.send_json(hello)
            asked("_admit_agent", 2)
            first.send_json(save(1, session, hello))
            asked("ingest_delta")
            assert not answer.done()
            removal.release()
            refused = first.receive_json()
            assert refused["type"] == "ingest.rejected"
            assert (refused["payload"]["code"], refused["payload"]["retryable"]) == ("stale_fence", False)
            assert second.receive_json()["type"] == "agent.session"
        assert answer.result(TEST_WAIT_SECONDS).status_code == 200
    assert not message_exists("saved-1")


@pytest.mark.parametrize("kind", REPORTS)
def test_a_report_whose_connection_was_replaced_while_it_waited_is_refused(program, removal, asked, kind):
    hello = fixture("agent.hello")
    hello["payload"]["applied_config_revision"] = REQUIRED_CONFIG_REVISION
    with program.client.websocket_connect(AGENT) as first:
        first.send_json(hello)
        session, _ = first.receive_json(), first.receive_json()
        answer = removal.start()
        with program.client.websocket_connect(AGENT) as second:
            second.send_json(hello)
            asked("_admit_agent", 2)
            first.send_json(bind_agent_payload(fixture(kind), session, hello))
            asked(REPORTS[kind])
            assert not answer.done()
            removal.release()
            refused = first.receive_json()
            assert (refused["type"], refused["payload"]["code"]) == ("protocol.error", "identity_conflict")
            with pytest.raises(WebSocketDisconnect):
                first.receive_json()
            assert second.receive_json()["type"] == "agent.session"
            stored = transport_manager.config_authority.installation(
                DEV_ACCOUNT_ID, transport_manager.active_agents[DEV_ACCOUNT_ID].agent_installation_id)
            # The configuration that the report names is unknown.
            assert stored.last_failure is None
        assert answer.result(TEST_WAIT_SECONDS).status_code == 200


def test_a_heartbeat_whose_lease_expired_while_it_waited_lets_the_extension_connect_again(program, removal, asked):
    with program.client.websocket_connect(AGENT) as extension:
        hello, session = agent_handshake(extension)
        answer = removal.start()
        portal, late = program.client.portal, utc_now() + timedelta(seconds=LEASE_TIMEOUT_SECONDS * 3)
        due = portal.start_task_soon(transport_manager.expire, late)
        portal.call(asyncio.sleep, 0)
        extension.send_json(bind_agent_payload(fixture("agent.heartbeat"), session, hello))
        asked("_record_heartbeat")
        assert not answer.done()
        removal.release()
        # After a fatal error the extension stays away.
        with pytest.raises(WebSocketDisconnect) as ended:
            extension.receive_json()
        assert ended.value.code == LEASE_EXPIRED_CLOSE_CODE
        due.result(TEST_WAIT_SECONDS)
        assert answer.result(TEST_WAIT_SECONDS).status_code == 200


@pytest.mark.parametrize("change", ["save", "revoke"])
def test_an_extension_that_connects_while_the_settings_wait_gets_the_whole_change(program, removal, asked, change):
    answer = removal.start()
    headers = {"If-Match": "0", "X-CSRF-Token": creator_csrf()}
    changing = (program.pool.submit(program.client.put, SETTINGS, json=PAUSE, headers=headers) if change == "save"
                else program.pool.submit(program.client.delete, f"{SETTINGS}/consent", headers=headers))
    asked("_change_history_settings")
    with program.client.websocket_connect(AGENT) as extension:
        extension.send_json(fixture("agent.hello"))
        asked("_admit_agent")
        assert not answer.done()
        removal.release()
        session = extension.receive_json()
        assert session["type"] == "agent.session"
        changed = changing.result(TEST_WAIT_SECONDS)
    assert (changed.status_code, changed.json()["settings_revision"]) == (200, 1)
    document = transport_manager.required_config_document(DEV_ACCOUNT_ID)
    stored = transport_manager.history.history_settings(DEV_ACCOUNT_ID)
    assert (session["payload"]["required_config_revision"], stored["required_config_revision"]) == (
        document.config_revision, document.config_revision)
    assert document.config_revision != REQUIRED_CONFIG_REVISION and not document.history_acquisition.enabled
    # The extension has not applied the document yet.
    assert stored["effective_settings_revision"] is None
    assert answer.result(TEST_WAIT_SECONDS).status_code == 200


@pytest.mark.parametrize("during", ["resume", "session"])
def test_settings_changed_while_the_session_opens_reach_the_extension_in_order(program, monkeypatch, during):
    waiting, release = Event(), Event()
    resume, send = transport_manager.resume_state_for, transport_manager.send_agent

    async def hold():
        waiting.set()
        assert await asyncio.to_thread(release.wait, TEST_WAIT_SECONDS)

    async def held_resume(lease):
        await hold()
        return await resume(lease)

    async def held_session(socket, kind, payload, **kwargs):
        if kind == "agent.session":
            await hold()
        return await send(socket, kind, payload, **kwargs)

    if during == "resume":
        monkeypatch.setattr(transport_manager, "resume_state_for", held_resume)
    else:
        monkeypatch.setattr(transport_manager, "send_agent", held_session)

    with program.client.websocket_connect(AGENT) as extension:
        extension.send_json(fixture("agent.hello"))
        try:
            assert waiting.wait(TEST_WAIT_SECONDS)
            headers = {"If-Match": "0", "X-CSRF-Token": creator_csrf()}
            assert program.client.put(SETTINGS, json=PAUSE, headers=headers).status_code == 200
            latest = transport_manager.required_config_document(DEV_ACCOUNT_ID)
            assert latest.config_revision != REQUIRED_CONFIG_REVISION
        finally:
            release.set()
        session = extension.receive_json()
        assert session["type"] == "agent.session"
        assert extension.receive_json()["type"] == "sync.required"
        if during == "resume":
            assert session["payload"]["required_config_revision"] == latest.config_revision
        else:
            assert session["payload"]["required_config_revision"] == REQUIRED_CONFIG_REVISION
            notice = extension.receive_json()
            assert notice["type"] == "config.available"
            assert notice["payload"]["connection_id"] == session["payload"]["connection_id"]
            assert notice["payload"]["required_config_revision"] == latest.config_revision
            assert notice["payload"]["digest"] == latest.digest


def test_a_save_that_outlives_its_connection_reaches_the_list(program, monkeypatch):
    """The answer has nobody to go to, so nothing after it can bring the message to the list."""
    committing, released, ingest = Event(), Event(), transport_manager.ingest_delta

    class Connection:
        def __init__(self):
            self.incoming, self.sent, self.left = asyncio.Queue(), asyncio.Queue(), False

        async def accept(self):
            pass

        async def receive_text(self):
            return json.dumps(await self.incoming.get())

        async def send_text(self, text):
            if self.left:
                raise WebSocketDisconnect(1006)
            self.sent.put_nowait(json.loads(text))

        send_json, receive_json = (lambda self, frame: self.incoming.put_nowait(frame)), (lambda self: self.sent.get())

    def held(lease, payload):
        committing.set()
        assert released.wait(TEST_WAIT_SECONDS)
        return ingest(lease, payload)

    async def exercise():
        extension = Connection()
        serving = asyncio.create_task(transport_ws._agent_socket(extension))
        extension.send_json(hello)
        session = await extension.receive_json()
        assert session["type"] == "agent.session"
        assert session["payload"]["resume_action"] == "resume"
        extension.send_json(save(1, session, hello))
        assert await asyncio.to_thread(committing.wait, TEST_WAIT_SECONDS)
        extension.left = True
        released.set()
        await serving
        await wait_for_test_state(lambda: not transport_manager._projection_tasks)
        assert transport_manager.projection.pending_accounts() == []

    with program.client.websocket_connect(AGENT) as extension:
        hello, session = agent_handshake(extension)
        commit_fixture_snapshot(extension, session, hello)
    monkeypatch.setattr(transport_manager, "ingest_delta", held)
    program.client.portal.call(exercise)
    assert message_exists("saved-1")


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_a_removal_is_whole_and_ends_the_open_questions(program, removal, monkeypatch, outcome):
    ended = []
    monkeypatch.setattr(runtime, "invalidate_question_sources",
                        lambda account: ended.append((account, message_exists("removed"))))
    if outcome == "failed":
        purge = CreatorVaultRetention._purge_scope

        def failing(*scope):
            purge(*scope)
            raise RuntimeError("the removal failed")

        monkeypatch.setattr(CreatorVaultRetention, "_purge_scope", staticmethod(failing))
    database = transport_manager.canonical_database
    count = database.deletion_count(DEV_ACCOUNT_ID)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            request = asyncio.create_task(client.post(COMMANDS, json=REMOVE, headers={"X-CSRF-Token": creator_csrf()}))
            assert await asyncio.to_thread(removal.running.wait, TEST_WAIT_SECONDS)
            if outcome == "cancelled":
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            assert not ended
            removal.release()
            if outcome == "failed":
                with pytest.raises(RuntimeError, match="the removal failed"):
                    await request
            async with asyncio.timeout(TEST_WAIT_SECONDS), database.writer.turn():
                pass

    seed_message(message_id="removed", chat_id="removed-chat", participant_id="removed-fan")
    program.client.portal.call(exercise)
    removed = outcome == "cancelled"
    assert ended == [(DEV_ACCOUNT_ID, not removed)]
    assert database.deletion_count(DEV_ACCOUNT_ID) == count + removed
    with database.read() as connection:
        barriers = connection.execute("SELECT count(*) FROM deletion_barriers").fetchone()[0]
        assert (barriers, database.deletion_pending_in(connection, DEV_ACCOUNT_ID)) == (removed, removed)


def test_a_long_removal_costs_the_extension_no_lease(program, removal, asked, monkeypatch):
    clock = SimpleNamespace(now=utc_now())
    monkeypatch.setattr("app.transport.manager.utc_now", lambda: clock.now)
    with program.client.websocket_connect(AGENT) as extension:
        hello, session = agent_handshake(extension)
        lease = transport_manager.active_agents[DEV_ACCOUNT_ID]
        answer = removal.start(impatient=True)
        extension.send_json(bind_agent_payload(fixture("agent.heartbeat"), session, hello))
        asked("_record_heartbeat")
        clock.now += timedelta(seconds=LEASE_TIMEOUT_SECONDS * 3)
        due = program.client.portal.start_task_soon(transport_manager.expire, clock.now)
        asked("_expire")
        assert not answer.done() and not due.done()
        removal.release()
        due.result(TEST_WAIT_SECONDS)
        assert answer.result(TEST_WAIT_SECONDS).status_code == 200
        assert transport_manager.active_agents[DEV_ACCOUNT_ID] is lease
        assert (lease.status, lease.last_heartbeat_at) == ("connected", clock.now)
        assert not transport_manager._sweeper_task.done(), "nothing looks for expired leases any more"


def test_the_program_closes_when_the_running_removal_has_ended(program, removal, asked, monkeypatch):
    writer = transport_manager.canonical_database.writer
    stop, exists_at_stop = transport_manager.stop, []

    async def stopped():
        exists_at_stop.append(message_exists("removed"))
        await stop()
        # The test client reads an answer with the help of this loop, which ends right after the program.
        await asyncio.wait([asyncio.wrap_future(request) for request in (answer, waiting)], timeout=TEST_WAIT_SECONDS)

    monkeypatch.setattr(transport_manager, "stop", stopped)
    answer = removal.start()
    waiting = program.pool.submit(post_command, program.client, {"action": "disable"}, csrf=creator_csrf())
    asked("_apply_command", 2)

    def release():
        deadline = time.monotonic() + TEST_WAIT_SECONDS
        while not writer._closed and time.monotonic() < deadline:
            time.sleep(.01)
        assert not exists_at_stop and not answer.done() and not waiting.done()
        removal.release()
        return time.monotonic()

    released = program.pool.submit(release)
    program.client.__exit__(None, None, None)
    took = time.monotonic() - released.result()
    assert took < TEST_WAIT_SECONDS, "asyncio waits 300 seconds for a thread that does not end"
    assert exists_at_stop == [False]
    # The removal is stored. Its clean-up belongs to the next start.
    for request in (answer, waiting):
        refused = request.result(TEST_WAIT_SECONDS)
        assert (refused.status_code, refused.json()) == (503, {"detail": "closing"})
    # The fixture closes the program that runs.
    program.client.__enter__()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_passes", [1, 0], ids=["startup", "periodic"])
async def test_a_clean_up_that_comes_after_the_closing_ends_quietly(monkeypatch, caplog, startup_passes):
    monkeypatch.setattr(retention_maintenance, "STARTUP_DELETION_PASSES", startup_passes)
    monkeypatch.setattr(retention_maintenance, "DEFAULT_MAINTENANCE_INTERVAL_SECONDS", .05)
    reset_test_state()
    seed_message(message_id="removed", chat_id="removed-chat", participant_id="removed-fan")
    creator_vault._retention().delete_conversation(DEV_ACCOUNT_ID, "removed-chat")
    await transport_manager.canonical_database.writer.close()
    await retention_maintenance.start_default_retention_maintenance(startup_cancel=lambda: False)
    try:
        await asyncio.sleep(0)
        worker, = (task for task in asyncio.all_tasks() if task.get_name() == "retention-erasure")
        await asyncio.wait_for(worker, TEST_WAIT_SECONDS)
    finally:
        assert await retention_maintenance.shutdown_default_retention_maintenance()
        reset_test_state()
    assert "erasure_failed" not in caplog.text


def test_each_event_loop_has_its_own_turn(inner_protocol_app):  # noqa: F811
    """The store of the tests outlives the programs and the loops that use it."""
    writer = transport_manager.canonical_database.writer

    async def somebody_waits():
        released = Event()
        first = asyncio.create_task(writer.run(released.wait, TEST_WAIT_SECONDS))
        await asyncio.sleep(0)
        second = asyncio.create_task(writer.run(lambda: "done"))
        await asyncio.sleep(0)
        released.set()
        assert await first
        return await second

    for _ in range(2):
        with TestClient(app) as client:
            assert client.portal.call(somebody_waits) == "done"
    for _ in range(2):
        transport_manager.reset()
        assert asyncio.run(somebody_waits()) == "done"


@pytest.mark.asyncio
async def test_a_cancelled_admission_leaves_no_lease(monkeypatch):
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    admitting, released, admit = Event(), Event(), manager._admit_agent

    def held(*args, **options):
        admitting.set()
        assert released.wait(TEST_WAIT_SECONDS)
        return admit(*args, **options)

    monkeypatch.setattr(manager, "_admit_agent", held)
    task = asyncio.create_task(manager.bind_agent(
        SimpleNamespace(), principal_id="principal", creator_account_id=DEV_ACCOUNT_ID, agent_installation_id=uuid4(),
        agent_stream_id=uuid4(), applied_config_revision=REQUIRED_CONFIG_REVISION,
    ))
    assert await asyncio.to_thread(admitting.wait, TEST_WAIT_SECONDS)
    task.cancel()
    released.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not manager.agent_connections
    assert manager.active_agents[DEV_ACCOUNT_ID].status == "disconnected"
    with manager.canonical_database.read() as connection:
        assert connection.execute("SELECT disconnected_at FROM message_catchup").fetchone()[0] is not None


@pytest.mark.asyncio
async def test_a_started_change_keeps_the_turn_and_a_waiting_one_can_leave():
    writer, started, released, done = StoreWriter(), Event(), Event(), []

    def first():
        started.set()
        assert released.wait(TEST_WAIT_SECONDS)
        done.append("first")

    async def begin(change, *args):
        task = asyncio.create_task(writer.run(change, *args))
        await asyncio.sleep(0)
        return task

    running = await begin(first)
    leaving, second, third = [await begin(done.append, name) for name in ("leaving", "second", "third")]
    assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
    for task in (running, leaving):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not done
    released.set()
    await asyncio.gather(second, third)
    assert done == ["first", "second", "third"]


@pytest.mark.asyncio
async def test_a_closed_writer_refuses_who_waits_and_who_comes():
    writer, released, done = StoreWriter(), Event(), []
    running = asyncio.create_task(writer.run(released.wait, TEST_WAIT_SECONDS))
    await asyncio.sleep(0)
    waiting = asyncio.create_task(writer.run(done.append, "waited"))
    await asyncio.sleep(0)
    closing = asyncio.create_task(writer.close())
    await asyncio.sleep(0)
    assert not closing.done()
    released.set()
    await closing
    assert running.done() and running.result()
    for change in (waiting, writer.run(done.append, "came"), writer.turn().__aenter__()):
        with pytest.raises(WriterClosed):
            await change
    assert not done
