import asyncio
import hashlib
import json
from copy import deepcopy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from app.core.resource_paths import resource_path
from app.onboarding.contract import validate
from app.onboarding.admission_routes import COOKIE_NAMES, CSRF, GENERATION, ORIGIN, csrf_token
from app.onboarding.routes import SCOPED_SETUP_EVENT, SETUP_EVENT_PROFILE, DesktopEventResponse, desktop_router
from app.provisioning.events import events
from test_desktop_coordinator import command, setup as coordinator_setup

from tests.wait_support import TEST_WAIT_SECONDS


@pytest.fixture
def setup(tmp_path, auth_schema):
    return coordinator_setup.__wrapped__(tmp_path, auth_schema)

pytestmark = [pytest.mark.ci_tier("fast"), pytest.mark.windows_compat]


def test_phase_observation_is_scoped_closed_and_has_no_authority(setup, caplog):
    import logging
    coordinator, owner, session, _ = setup
    caplog.set_level(logging.INFO, logger="app.onboarding.timing")
    with client_for(coordinator, session) as client:
        value = {"operation": "frontend", "phase": "command-send", "status": "ok", "elapsed_ms": 12}
        assert client.post("/api/v1/desktop/setup/timing", json=value).status_code == 204
        assert client.post("/api/v1/desktop/setup/timing", json={**value, "url": "private"}).status_code == 400
        assert client.post("/api/v1/desktop/setup/timing", json=value, headers={CSRF: "wrong"}).status_code == 403
        assert not owner.calls
    assert caplog.messages == ["event=sign_in_phase operation=frontend phase=command-send status=ok elapsed_ms=12"]


def test_launch_steps_are_recorded_and_helper_steps_are_not_accepted_here(setup, caplog):
    import logging
    coordinator, owner, session, _ = setup
    caplog.set_level(logging.INFO, logger="app.onboarding.timing")
    with client_for(coordinator, session) as client:
        for phase, status in (("task-found", 204), ("launch", 204), ("waiting", 400), ("payload", 400)):
            value = {"operation": "frontend", "phase": phase, "status": "ok", "elapsed_ms": 40}
            assert client.post("/api/v1/desktop/setup/timing", json=value).status_code == status, phase
    assert caplog.messages == ["event=sign_in_phase operation=frontend phase=task-found status=ok elapsed_ms=40",
        "event=sign_in_phase operation=frontend phase=launch status=ok elapsed_ms=40"]


def client_for(coordinator, session):
    app = FastAPI()
    app.include_router(desktop_router(coordinator))
    client = TestClient(app, base_url=ORIGIN)
    client.headers.update({"Host": "bridge.localhost:17871", "Origin": ORIGIN,
        GENERATION: session.generation, CSRF: csrf_token(session.identifier),
        "Cookie": COOKIE_NAMES["desktop"] + "=" + session.identifier})
    return client


def test_desktop_snapshot_and_commands_require_the_exact_role_and_generation(setup):
    coordinator, owner, session, _ = setup
    with client_for(coordinator, session) as client:
        snapshot = client.get("/api/v1/desktop/setup")
        assert snapshot.status_code == 200 and snapshot.headers["cache-control"] == "no-store"
        value = command(snapshot.json())
        response = client.post("/api/v1/desktop/setup/commands", json=value, headers={CSRF: "wrong"})
        assert response.status_code == 403
        response = client.post("/api/v1/desktop/setup/commands", json=value, headers={GENERATION: "wrong"})
        assert response.status_code == 401
        response = client.get("/api/v1/desktop/setup", headers={"Cookie": COOKIE_NAMES["browser_task"] + "=" + session.identifier})
        assert response.status_code == 401
    assert not owner.calls and not owner.admissions


@pytest.mark.parametrize("change,status", [
    ({"Host": "localhost:17871"}, 421), ({"Origin": "https://elsewhere.test"}, 403),
    ({"Sec-Fetch-Site": "cross-site"}, 403),
])
def test_request_origin_cannot_be_substituted(setup, change, status):
    coordinator, _, session, _ = setup
    with client_for(coordinator, session) as client:
        assert client.get("/api/v1/desktop/setup", headers=change).status_code == status


@pytest.mark.parametrize("content,status", [
    ('{"action":"browser.access","action":"account.connect"}', 400),
    ('{"x":NaN}', 400), ('{"x":Infinity}', 400), ('[]', 400),
    ('"' + 'a' * 16384 + '"', 413),
])
def test_closed_parser_rejects_duplicate_keys_nonfinite_values_and_oversize_bodies(setup, content, status):
    coordinator, owner, session, _ = setup
    with client_for(coordinator, session) as client:
        response = client.post("/api/v1/desktop/setup/commands", content=content,
            headers={"Content-Type": "application/json"})
    assert response.status_code == status and not owner.calls


@pytest.mark.asyncio
async def test_event_subscribes_before_read_and_retains_changes_while_sending(setup):
    coordinator, owner, session, _ = setup
    active = set()
    response = DesktopEventResponse(coordinator, session, actor=lambda: None, active=active, deadline=lambda: 1000)
    frames = []
    original = coordinator.read
    subscriptions_before = len(events._listeners)

    def read(*args, **kwargs):
        assert len(events._listeners) == subscriptions_before + 1
        return original(*args, **kwargs)

    coordinator.read = read

    async def send(message):
        if message["type"] == "http.response.body" and message["body"].startswith(b"event: setup"):
            frames.append(json.loads(message["body"].decode().split("data: ", 1)[1])["snapshot"])
            if len(frames) == 1:
                owner.facts["browser_access"] = "verified"
                events.publish()
            else:
                raise OSError("disconnected")

    async def receive():
        await asyncio.Event().wait()

    with pytest.raises(ClientDisconnect):
        # The stream would send the changed snapshot at its 15-second repair.
        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send), 5)
    assert [value["next_task"] for value in frames] == ["browser-access", "account-connection"]
    assert not active and len(events._listeners) == subscriptions_before


@pytest.mark.asyncio
async def test_a_changed_entry_to_saved_data_follows_an_equal_snapshot(setup):
    coordinator, _, session, _ = setup
    offered = [{"available": True}]
    response = DesktopEventResponse(coordinator, session, actor=lambda: None, active=set(), deadline=lambda: 1000,
                                    saved=lambda: offered[-1])
    frames = []

    async def send(message):
        if message["type"] == "http.response.body" and message["body"].startswith(b"event: setup"):
            frames.append(message["body"].decode().split("\n\n")[:2])
            if len(frames) == 2:
                raise OSError("disconnected")
            offered.append({"available": False})
            events.publish()

    async def receive():
        await asyncio.Event().wait()

    with pytest.raises(ClientDisconnect):
        # The stream would send the entry at its 15-second repair.
        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send), 5)
    assert frames[0][0] == frames[1][0]
    assert [entry for _, entry in frames] == [
        'event: saved\ndata: {"available":true}', 'event: saved\ndata: {"available":false}']


@pytest.mark.asyncio
async def test_event_snapshot_reads_leave_the_event_loop_free(setup):
    import threading
    coordinator, _, session, _ = setup
    response = DesktopEventResponse(coordinator, session, actor=lambda: None, active=set(), deadline=lambda: 1000)
    loop = asyncio.get_running_loop()
    original = coordinator.read
    observed = []

    def read(*args, **kwargs):
        # Other loop work, such as a sign-in effect's result, runs while the snapshot is read.
        ran = threading.Event()
        loop.call_soon_threadsafe(ran.set)
        observed.append(ran.wait(TEST_WAIT_SECONDS))
        return original(*args, **kwargs)

    coordinator.read = read

    async def send(message):
        if message["type"] == "http.response.body" and message["body"].startswith(b"event: setup"):
            raise OSError("disconnected")

    async def receive():
        await asyncio.Event().wait()

    with pytest.raises(ClientDisconnect):
        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send), 5)
    assert observed == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(("actions", "warmed"), [(["account.connect"], 1), (["auth.select"], 1), ([], 0)])
async def test_a_view_that_can_start_a_sign_in_warms_the_hosted_connection(setup, actions, warmed):
    coordinator, _, session, _ = setup
    calls = []
    response = DesktopEventResponse(coordinator, session, actor=lambda: None, active=set(), deadline=lambda: 1000,
                                    warm=lambda: calls.append(1))
    coordinator.read = lambda *args, **kwargs: {"allowed_actions": actions, "pending_operations": []}

    async def send(message):
        if message["type"] == "http.response.body" and message["body"].startswith(b"event: setup"):
            raise OSError("disconnected")

    async def receive():
        await asyncio.Event().wait()

    with pytest.raises(ClientDisconnect):
        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send), 5)
    assert len(calls) == warmed


@pytest.mark.asyncio
async def test_event_subscription_released_if_headers_cannot_be_sent(setup):
    coordinator, _, session, _ = setup
    active = set()
    response = DesktopEventResponse(coordinator, session, actor=lambda: None, active=active, deadline=lambda: 1000)
    before = len(events._listeners)

    async def send(message):
        raise OSError("disconnected before first frame")

    async def receive():
        await asyncio.Event().wait()

    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
    assert not active and len(events._listeners) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("wake", ["timeout", "event"])
@pytest.mark.parametrize("bound", ["session", "runtime"])
async def test_planned_stream_end_rechecks_deadlines_before_another_read(setup, monkeypatch, wake, bound):
    from datetime import datetime, timezone
    coordinator, _, session, clock = setup
    deadline, reads, original = [1000], [], coordinator.read

    def read(*args, **kwargs):
        reads.append(True)
        return original(*args, **kwargs)

    async def wait(awaitable, seconds):
        awaitable.close()
        if bound == "session":
            clock[0] = datetime.fromtimestamp(session.expires_at, timezone.utc)
        else:
            deadline[0] = 0
        if wake == "timeout":
            raise TimeoutError

    coordinator.read = read
    response = DesktopEventResponse(coordinator, session, actor=lambda: None, active=set(), deadline=lambda: deadline[0])
    response.listener = events.subscribe()
    frames = response.frames()
    try:
        assert (await anext(frames)).startswith(f"event: {SCOPED_SETUP_EVENT}\n")
        monkeypatch.setattr("app.onboarding.routes.asyncio.wait_for", wait)
        assert await anext(frames) == "event: setup-end\ndata: {}\n\n"
        with pytest.raises(StopAsyncIteration):
            await anext(frames)
        assert reads == [True]
    finally:
        await frames.aclose()
        events.unsubscribe(response.listener)

@pytest.mark.parametrize("scoped", [False, True])
def test_snapshot_sse_matches_browser_wire_vectors(setup, monkeypatch, scoped):
    coordinator, _, session, _ = setup
    vectors = json.loads(resource_path("shared/desktop-onboarding/wire-vectors.json").read_text("utf-8"))
    app = FastAPI()
    app.include_router(desktop_router(coordinator, next_expiry=lambda: 0))
    request_headers = {"Host": "bridge.localhost:17871", "Origin": ORIGIN,
        GENERATION: session.generation, "Cookie": COOKIE_NAMES["desktop"] + "=" + session.identifier}
    if scoped:
        request_headers[SETUP_EVENT_PROFILE] = SCOPED_SETUP_EVENT
    with TestClient(app, base_url=ORIGIN, headers=request_headers) as client:
        for variant in vectors["descriptions"]:
            value = deepcopy(vectors["snapshot"])
            value["decision"]["offer"]["description"] = variant["pattern"] * variant["repeat"]
            monkeypatch.setattr(coordinator, "read", lambda *_args, **_kwargs: validate(value, kind="snapshot"))
            response = client.get("/api/v1/desktop/setup/events")
            assert response.status_code == 200
            event, data = response.content.splitlines()[:2]
            payload = data.removeprefix(b"data: ")
            assert event == f"event: {SCOPED_SETUP_EVENT}".encode()
            assert payload.startswith(b'{"snapshot":') and payload.endswith(b',"browser_notices":[]}')
            payload = payload.removeprefix(b'{"snapshot":').removesuffix(b',"browser_notices":[]}')
            assert len(payload) == variant["utf8_bytes"]
            assert hashlib.sha256(payload).hexdigest() == variant["sha256"]
            assert json.loads(payload) == value

@pytest.mark.asyncio
async def test_scoped_setup_follows_committed_owner_without_step_publish(setup):
    coordinator, owner, session, _ = setup
    response = DesktopEventResponse(coordinator, session, actor=lambda: None, active=set(), deadline=lambda: 1000)
    frames = []
    async def send(message):
        if message["type"] != "http.response.body":
            return
        frames.append(json.loads(message["body"].decode().split("data: ", 1)[1])["snapshot"])
        if len(frames) == 1:
            coordinator._accept(session, command(frames[0]))
        else:
            raise OSError("closed")
    with pytest.raises(ClientDisconnect):
        # A missing commit notification could otherwise be hidden by the 15-second stream repair.
        await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.4"}}, None, send), 5)
    assert len(frames) == 2 and frames[1]["pending_operations"][0]["state"] == "accepted"
    assert not owner.calls and not response.active


@pytest.mark.asyncio
async def test_setup_notice_omits_other_journeys():
    selected, other = events.subscribe("selected"), events.subscribe("other")
    try:
        events.publish(journey_id="selected")
        await asyncio.sleep(0)
        assert selected[1].is_set() and not other[1].is_set()
    finally:
        events.unsubscribe(selected)
        events.unsubscribe(other)
