import asyncio
from contextlib import nullcontext
import json
import threading

import httpx

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.trusted_extensions import STORE_EXTENSIONS
from app.onboarding import helper_events
from app.onboarding.admission_routes import ORIGIN
from app.onboarding.browser_routes import browser_router
from app.onboarding.helper_events import BrowserTaskEventResponse
from app.onboarding.routes import SCOPED_SETUP_EVENT, SETUP_EVENT_PROFILE, DesktopEventResponse, desktop_router
from test_desktop_browser_routes import headers
from test_desktop_browser_tasks import browser_access, observation, setup as browser_setup

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier("fast"), pytest.mark.windows_compat]


def unchanging(wake):
    """The stores of an archive that stay as they are."""
    return nullcontext(lambda: None)


class Served:
    """Drive one streaming response in-process and collect its frames."""

    def __init__(self, response):
        self.response, self.chunks, self.status = response, asyncio.Queue(), None
        self.disconnect = asyncio.Event()

    async def _receive(self):
        await self.disconnect.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message):
        if message["type"] == "http.response.start":
            self.status = message["status"]
        elif message["type"] == "http.response.body" and message.get("body"):
            await self.chunks.put(message["body"].decode())

    def start(self):
        scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "asgi": {"spec_version": "2.4"}}
        self.task = asyncio.create_task(self.response(scope, self._receive, self._send))
        return self

    async def frame(self, timeout=1):
        while True:
            chunk = await asyncio.wait_for(self.chunks.get(), timeout)
            if not chunk.startswith(":"):
                # An access value can bring the entry to saved data with it.
                event, data = chunk.split("\n\n")[0].split("\n")
                return event.removeprefix("event: "), json.loads(data.removeprefix("data: "))

    async def close(self):
        self.disconnect.set()
        self.task.cancel()
        await asyncio.wait_for(asyncio.gather(self.task, return_exceptions=True), TEST_WAIT_SECONDS)


def task_row(coordinator, browser):
    return coordinator.admissions.task(browser.identifier, generation=browser.generation)


@pytest.mark.asyncio
async def test_browser_task_events_frame_state_changes_and_end_after_terminal(tmp_path):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = await browser_access(setup)
    served = Served(BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers)).start()
    try:
        event, value = await served.frame()
        assert event == "browser-task"
        assert value == {"task_id": task["task_id"], "admission_generation": browser.generation, "state": "pending"}
        assert tasks.helpers.live(task["task_id"], browser.generation)
        second = Served(BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers)).start()
        await asyncio.wait_for(second.task, TEST_WAIT_SECONDS)
        assert second.status == 429
        tasks.complete(task["operation_id"])
        event, value = await served.frame()
        assert value["state"] == "completed"
        await asyncio.wait_for(served.task, TEST_WAIT_SECONDS)
        assert not tasks.helpers.live(task["task_id"], browser.generation)
    finally:
        await served.close()


def test_browser_task_events_require_the_helper_role(tmp_path):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    asyncio.run(browser_access(setup))
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, None))
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/api/v1/browser-tasks/events", headers=headers(native)).status_code == 401
        assert client.get("/api/v1/browser-tasks/events?x=1", headers=headers(native)).status_code == 400


@pytest.mark.asyncio
async def test_focus_is_answered_only_by_the_live_helper_of_that_generation(tmp_path, monkeypatch):
    monkeypatch.setattr(helper_events, "FOCUS_SECONDS", 0.2)
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = await browser_access(setup)
    assert await tasks.helpers.focus(task["task_id"], browser.generation) is False
    served = Served(BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers)).start()
    try:
        await served.frame()
        pending = asyncio.create_task(tasks.helpers.focus(task["task_id"], browser.generation, timeout=1))
        event, value = await served.frame()
        assert event == "browser-task-focus"
        assert value == {"task_id": task["task_id"], "admission_generation": browser.generation}
        assert tasks.helpers.focused(task["task_id"], "other-generation") is False
        assert tasks.helpers.focused(task["task_id"], browser.generation) is True
        assert await pending is True
        # Without a confirmation, focus gives up and the caller opens Chrome instead.
        assert await tasks.helpers.focus(task["task_id"], browser.generation) is False
    finally:
        await served.close()


def test_open_mints_an_entry_only_without_a_session_or_live_helper(tmp_path, monkeypatch):
    monkeypatch.setattr(helper_events, "FOCUS_SECONDS", 0.05)
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = asyncio.run(browser_access(setup))
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, None))
    path = "/api/v1/desktop/browser-tasks/" + task["task_id"] + "/open"
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.post(path, json={}, headers=headers(browser)).status_code == 401
        launched = tasks.launch_signal(task["operation_id"])
        assert not launched.is_set()
        response = client.post(path, json={}, headers=headers(native))
        assert response.status_code == 200
        assert set(response.json()) == {"state", "entry_code", "presentation", "browser"} and response.json()["state"] == "entry"
        assert response.json()["browser"] is None
        assert response.json()["presentation"] != browser.generation
        # The returned route lets the click's deferred key preparation start.
        assert launched.is_set()
        # The reissue fenced the earlier helper generation.
        assert client.get("/api/v1/browser-tasks/payload", headers=headers(browser)).status_code == 401
        tasks.complete(task["operation_id"])
        assert client.post(path, json={}, headers=headers(native)).json() == {"state": "unavailable"}


def test_open_names_the_browser_whose_extension_answered(tmp_path):
    identity, name = tuple(STORE_EXTENSIONS.items())[-1]
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = asyncio.run(browser_access(setup))
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, None))
    assert tasks.extensions(task["operation_id"], task["purpose"])[1] is None
    tasks.observe(browser, {**observation(browser), "extension_id": identity})
    choices, known = tasks.extensions(task["operation_id"], task["purpose"])
    assert next(iter(choices)) == identity and known == name
    # An answer that comes later never moves the return address of a sign-in.
    assert tasks.sign_in_extension(task["operation_id"]) == "a" * 32
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.post("/api/v1/desktop/browser-tasks/" + task["task_id"] + "/open", json={}, headers=headers(native))
    assert response.json()["state"] == "entry" and response.json()["browser"] == name


def test_open_prefers_the_paired_session_and_mints_no_entry(tmp_path):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = asyncio.run(browser_access(setup))
    calls = []

    async def dispatcher(request, session, task_id):
        calls.append(task_id)
        return "dispatched"

    tasks.dispatcher = dispatcher
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, None))
    path = "/api/v1/desktop/browser-tasks/" + task["task_id"] + "/open"
    with TestClient(app, base_url=ORIGIN) as client:
        # Only sign-in tasks are dispatched; this access task still uses the helper route.
        assert client.post(path, json={}, headers=headers(native)).json()["state"] == "entry"
        assert calls == []
    with coordinator.store.database.transaction() as connection:
        connection.execute("UPDATE desktop_browser_tasks SET purpose='browser.authentication' WHERE task_id=?",
                           (task["task_id"],))
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.post(path, json={}, headers=headers(native)).json() == {"state": "dispatched"}
        assert calls == [task["task_id"]]


@pytest.mark.asyncio
async def test_open_focuses_a_live_helper_instead_of_opening_chrome(tmp_path):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = await browser_access(setup)
    served = Served(BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers)).start()
    try:
        await served.frame()
        app = FastAPI()
        app.include_router(browser_router(coordinator, tasks, None))
        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            opening = asyncio.create_task(client.post("/api/v1/desktop/browser-tasks/" + task["task_id"] + "/open",
                                                      json={}, headers=headers(native)))
            event, _ = await served.frame()
            assert event == "browser-task-focus"
            again = await client.post("/api/v1/desktop/browser-tasks/" + task["task_id"] + "/open",
                                      json={}, headers=headers(native))
            assert again.status_code == 429
            confirmed = await client.post("/api/v1/browser-tasks/focused", json={}, headers=headers(browser))
            assert confirmed.status_code == 200
            assert (await opening).json() == {"state": "focused"}
    finally:
        await served.close()


def test_ended_records_one_display_notice_and_changes_no_task_state(tmp_path):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = asyncio.run(browser_access(setup))
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, None))
    with TestClient(app, base_url=ORIGIN) as client:
        before = task_row(coordinator, browser)["state"]
        for bad in ({}, {"reason": "completed"}, {"reason": "task_expired", "extra": 1}):
            assert client.post("/api/v1/browser-tasks/ended", json=bad, headers=headers(browser)).status_code == 400
        assert client.post("/api/v1/browser-tasks/ended", json={"reason": "profile_mismatch"},
                           headers=headers(browser)).status_code == 200
        assert client.post("/api/v1/browser-tasks/ended", json={"reason": "task_expired"},
                           headers=headers(browser)).status_code == 200
        assert task_row(coordinator, browser)["state"] == before
        notices = client.get("/api/v1/desktop/browser-tasks/notices", headers=headers(native))
        assert notices.json() == {"notices": [{"task_id": task["task_id"], "reason": "profile_mismatch"}]}
        assert client.get("/api/v1/desktop/browser-tasks/notices", headers=headers(browser)).status_code == 401
        tasks.complete(task["operation_id"])
        assert client.get("/api/v1/desktop/browser-tasks/notices", headers=headers(native)).json() == {"notices": []}


@pytest.mark.parametrize("reason", ["needs_account", "needs_consent", "needs_permission"])
def test_a_helper_reports_why_the_extension_cannot_open_its_task(tmp_path, reason):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = asyncio.run(browser_access(setup))
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, None))
    with TestClient(app, base_url=ORIGIN) as client:
        before = task_row(coordinator, browser)["state"]
        assert client.post("/api/v1/browser-tasks/ended", json={"reason": reason},
                           headers=headers(browser)).status_code == 200
        assert task_row(coordinator, browser)["state"] == before
        notices = client.get("/api/v1/desktop/browser-tasks/notices", headers=headers(native))
        assert notices.json() == {"notices": [{"task_id": task["task_id"], "reason": reason}]}


@pytest.mark.asyncio
async def test_the_desktop_stream_shows_a_helper_notice_and_its_clearing(tmp_path):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = await browser_access(setup)

    served = Served(DesktopEventResponse(coordinator, native, actor=lambda: None, active=set(),
                                         deadline=lambda: 1800.0, notices=tasks.current_notices)).start()
    try:
        event, _ = await served.frame()
        assert event == SCOPED_SETUP_EVENT
        tasks.helpers.notice(task["task_id"], browser.generation, "profile_mismatch")
        event, value = await served.frame()
        assert event == SCOPED_SETUP_EVENT
        assert value["browser_notices"] == [{"task_id": task["task_id"], "reason": "profile_mismatch",
                                              "operation_id": task["operation_id"], "admission_generation": browser.generation}]
        tasks.complete(task["operation_id"])
        event, value = await served.frame()
        assert event == SCOPED_SETUP_EVENT and value["browser_notices"] == []
    finally:
        await served.close()


def test_open_of_a_sign_in_task_still_preparing_mints_no_entry(tmp_path):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = asyncio.run(browser_access(setup))

    async def dispatcher(request, session, task_id):
        return "preparing"

    tasks.dispatcher = dispatcher
    with coordinator.store.database.transaction() as connection:
        connection.execute("UPDATE desktop_browser_tasks SET purpose='browser.authentication' WHERE task_id=?",
                           (task["task_id"],))
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, None))
    path = "/api/v1/desktop/browser-tasks/" + task["task_id"] + "/open"
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.post(path, json={}, headers=headers(native)).json() == {"state": "unavailable"}
    with coordinator.store.database.read() as connection:
        assert connection.execute("SELECT count(*) FROM desktop_admission_entries").fetchone()[0] == 0


def test_a_preparing_sign_in_poll_reads_its_payload_through_one_store_connection(tmp_path, monkeypatch):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, _, _ = setup
    _, task, browser = asyncio.run(browser_access(setup))
    with coordinator.store.database.transaction() as connection:
        connection.execute("UPDATE desktop_browser_tasks SET purpose='browser.authentication' WHERE task_id=?",
                           (task["task_id"],))

    class Preparing:
        def browser_entry(self, operation_id):
            with coordinator.store.database.read() as connection:
                connection.execute("SELECT 1 FROM desktop_setup_operations WHERE operation_id=?", (operation_id,))
            return None

    database, opened = coordinator.store.database, []
    connect = database.connect
    monkeypatch.setattr(database, "connect", lambda *args, **kwargs: opened.append(1) or connect(*args, **kwargs))
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, Preparing()))
    with TestClient(app, base_url=ORIGIN) as client:
        opened.clear()
        response = client.get("/api/v1/browser-tasks/payload", headers=headers(browser))
        assert response.status_code == 200 and response.json()["ceremony"] is None
        assert response.json()["task"]["task_id"] == task["task_id"]
        assert len(opened) == 1


@pytest.mark.asyncio
async def test_a_preparing_sign_in_stream_frames_its_entry_opening_without_a_state_change(tmp_path):
    from app.provisioning.events import events
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, _, _ = setup
    _, task, browser = await browser_access(setup)
    opened = [False]
    served = Served(BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers,
                                             entry=lambda row: opened[0])).start()
    try:
        assert (await served.frame())[1]["state"] == "pending"
        events.publish()
        with pytest.raises(TimeoutError):
            await served.frame(timeout=0.2)
        opened[0] = True
        events.publish()
        event, value = await served.frame()
        assert event == "browser-task"
        assert value == {"task_id": task["task_id"], "admission_generation": browser.generation, "state": "pending"}
    finally:
        await served.close()


@pytest.mark.asyncio
async def test_open_reissues_at_once_for_a_sign_in_helper_still_waiting_for_its_ceremony(tmp_path):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = await browser_access(setup)
    with coordinator.store.database.transaction() as connection:
        connection.execute("UPDATE desktop_browser_tasks SET purpose='browser.authentication' WHERE task_id=?",
                           (task["task_id"],))

    class Preparing:
        def browser_entry(self, operation_id):
            return None

    served = Served(BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers)).start()
    try:
        await served.frame()
        app = FastAPI()
        app.include_router(browser_router(coordinator, tasks, Preparing()))
        import httpx
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            response = await asyncio.wait_for(client.post("/api/v1/desktop/browser-tasks/" + task["task_id"] + "/open",
                                                          json={}, headers=headers(native)), TEST_WAIT_SECONDS)
        assert response.json()["state"] == "entry"
    finally:
        await served.close()

@pytest.mark.asyncio
async def test_a_helper_stream_reads_its_task_off_the_event_loop_and_keeps_a_wake_from_that_read(tmp_path):
    import threading
    from app.provisioning.events import events
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, _, _ = setup
    _, task, browser = await browser_access(setup)
    loop_thread, threads, opened = threading.get_ident(), [], [False, False]

    def entry(row):
        threads.append(threading.get_ident())
        if opened[1]:
            # A commit lands while this read is in flight. Its wake must reach the next pass.
            opened[0], opened[1] = True, False
            events.publish()
            return False
        return opened[0]

    served = Served(BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers,
                                             entry=entry)).start()
    try:
        assert (await served.frame())[1]["state"] == "pending"
        opened[1] = True
        events.publish()
        event, value = await served.frame()
        assert event == "browser-task" and value["state"] == "pending"
        assert opened == [True, False] and len(threads) >= 3
        assert loop_thread not in threads
    finally:
        await served.close()

class Opened:
    """A sign-in ceremony whose entry exists."""

    def browser_entry(self, operation_id):
        return {"entry": "served"}


async def sign_in_entry(tmp_path, monkeypatch, *, seconds=60):
    monkeypatch.setattr(helper_events, "BACKSTOP_SECONDS", seconds)
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = setup
    _, task, browser = await browser_access(setup)
    with coordinator.store.database.transaction() as connection:
        connection.execute("UPDATE desktop_browser_tasks SET purpose='browser.authentication' WHERE task_id=?",
                           (task["task_id"],))
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, Opened()))
    return coordinator, tasks, native, task, browser, app


def armed_backstop(tasks, task):
    return tasks.helpers._backstops[task["task_id"]][1]


async def fire(tasks, backstop):
    """Run the backstop now, as if its time had passed, and wait for the read it starts."""
    if not backstop.cancelled():
        backstop._run()
    await asyncio.wait_for(asyncio.gather(*tasks.helpers._expiring), TEST_WAIT_SECONDS)


@pytest.mark.asyncio
async def test_serving_an_open_sign_in_entry_starts_its_accepted_handoff_wait(tmp_path, monkeypatch):
    import httpx
    coordinator, _, _, task, browser, app = await sign_in_entry(tmp_path, monkeypatch)
    served = []
    coordinator.owner.entry_served = served.append
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            assert (await client.get("/api/v1/browser-tasks/payload", headers=headers(browser))).status_code == 200
        assert served == [task["operation_id"]]
    finally:
        await coordinator.stop()


@pytest.mark.asyncio
async def test_a_served_sign_in_that_never_opens_shows_unavailable_and_ends_its_helper(tmp_path, monkeypatch):
    import httpx
    coordinator, tasks, native, task, browser, app = await sign_in_entry(tmp_path, monkeypatch, seconds=0.1)
    served = Served(BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers)).start()
    try:
        await served.frame()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            assert (await client.get("/api/v1/browser-tasks/payload", headers=headers(browser))).status_code == 200
        before = task_row(coordinator, browser)["state"]
        event, value = await served.frame(timeout=TEST_WAIT_SECONDS)
        assert (event, value) == ("browser-task-end", {"task_id": task["task_id"], "admission_generation": browser.generation})
        assert tasks.current_notices(native) == [{"task_id": task["task_id"], "reason": "unavailable"}]
        assert task_row(coordinator, browser)["state"] == before
        await asyncio.wait_for(served.task, TEST_WAIT_SECONDS)
    finally:
        await served.close()


@pytest.mark.asyncio
async def test_a_refusal_reported_as_task_changed_gives_way_to_the_backstop_notice(tmp_path, monkeypatch):
    import httpx
    coordinator, tasks, native, task, browser, app = await sign_in_entry(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.get("/api/v1/browser-tasks/payload", headers=headers(browser))).status_code == 200
        backstop = armed_backstop(tasks, task)
        # The helper of a refused attach reports task_changed and closes. The app shows nothing for it.
        assert (await client.post("/api/v1/browser-tasks/ended", json={"reason": "task_changed"},
                                  headers=headers(browser))).status_code == 200
        await fire(tasks, backstop)
    assert tasks.current_notices(native) == [{"task_id": task["task_id"], "reason": "unavailable"}]


@pytest.mark.asyncio
async def test_a_shown_helper_notice_is_kept_when_the_backstop_fires(tmp_path, monkeypatch):
    import httpx
    coordinator, tasks, native, task, browser, app = await sign_in_entry(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.get("/api/v1/browser-tasks/payload", headers=headers(browser))).status_code == 200
        backstop = armed_backstop(tasks, task)
        assert (await client.post("/api/v1/browser-tasks/ended", json={"reason": "needs_account"},
                                  headers=headers(browser))).status_code == 200
        await fire(tasks, backstop)
    assert tasks.current_notices(native) == [{"task_id": task["task_id"], "reason": "needs_account"}]


@pytest.mark.asyncio
async def test_an_opened_popup_stops_the_backstop_and_a_late_one_changes_nothing(tmp_path, monkeypatch):
    import httpx
    coordinator, tasks, native, task, browser, app = await sign_in_entry(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.get("/api/v1/browser-tasks/payload", headers=headers(browser))).status_code == 200
        backstop = armed_backstop(tasks, task)
        assert (await client.post("/api/v1/browser-tasks/opened", json={}, headers=headers(browser))).json() == {"state": "opened"}
        await fire(tasks, backstop)
        assert tasks.current_notices(native) == []
    coordinator, tasks, native, task, browser, app = await sign_in_entry(tmp_path / "late", monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.get("/api/v1/browser-tasks/payload", headers=headers(browser))).status_code == 200
        await fire(tasks, armed_backstop(tasks, task))
        assert (await client.post("/api/v1/browser-tasks/opened", json={}, headers=headers(browser))).status_code == 200
        assert tasks.current_notices(native) == [{"task_id": task["task_id"], "reason": "unavailable"}]


@pytest.mark.asyncio
async def test_the_backstop_of_a_settled_or_replaced_attempt_does_nothing(tmp_path, monkeypatch):
    import httpx
    coordinator, tasks, native, task, browser, app = await sign_in_entry(tmp_path, monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.get("/api/v1/browser-tasks/payload", headers=headers(browser))).status_code == 200
        backstop = armed_backstop(tasks, task)
        tasks.complete(task["operation_id"])
        await fire(tasks, backstop)
    assert tasks.current_notices(native) == []
    coordinator, tasks, native, task, browser, app = await sign_in_entry(tmp_path / "replaced", monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.get("/api/v1/browser-tasks/payload", headers=headers(browser))).status_code == 200
        backstop = armed_backstop(tasks, task)
        # Try again reissues the entry. The earlier generation's timer no longer speaks for the task.
        coordinator.admissions.reissue_task_entry(native.identifier, generation=native.generation, task_id=task["task_id"])
        await fire(tasks, backstop)
    assert tasks.current_notices(native) == []


def test_a_sign_in_payload_read_records_its_queue_wait_and_handler_time(tmp_path, caplog):
    import logging
    import re
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, _, _ = setup
    _, task, browser = asyncio.run(browser_access(setup))

    class Preparing:
        def browser_entry(self, operation_id):
            return None

    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, Preparing()))
    caplog.set_level(logging.INFO, logger="app.onboarding.timing")
    with TestClient(app, base_url=ORIGIN) as client:
        # A browser-access helper polls for a long time and records nothing.
        assert client.get("/api/v1/browser-tasks/payload", headers=headers(browser)).status_code == 200
        assert not caplog.messages
        with coordinator.store.database.transaction() as connection:
            connection.execute("UPDATE desktop_browser_tasks SET purpose='browser.authentication' WHERE task_id=?",
                               (task["task_id"],))
        assert client.get("/api/v1/browser-tasks/payload", headers=headers(browser)).status_code == 200
    assert [re.sub(r"elapsed_ms=\d+", "elapsed_ms=n", message) for message in caplog.messages] == [
        "event=sign_in_phase operation=helper phase=payload-queue status=ok elapsed_ms=n",
        "event=sign_in_phase operation=helper phase=payload-handler status=ok elapsed_ms=n"]


ENDED = "/api/v1/browser-tasks/ended"
NOTICES = "/api/v1/desktop/browser-tasks/notices"


def reissue_notice_task(coordinator, native, original, task_id):
    admissions = coordinator.admissions
    before = task_row(coordinator, original)
    code = admissions.reissue_task_entry(native.identifier, generation=native.generation, task_id=task_id)
    successor = admissions.consume(code, role="browser_task")
    after = task_row(coordinator, successor)
    assert successor.generation != original.generation
    assert after["task_id"] == before["task_id"]
    assert after["operation_id"] == before["operation_id"]
    assert after["expires_at"] == before["expires_at"]
    return successor


@pytest.mark.asyncio
async def test_f04_old_notice_is_not_visible_after_reissue(tmp_path):
    fixture = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = fixture
    _, task, original = await browser_access(fixture)
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, None))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.post(ENDED, json={"reason": "profile_mismatch"}, headers=headers(original))).status_code == 200
        reissue_notice_task(coordinator, native, original, task["task_id"])
        observed = (await client.get(NOTICES, headers=headers(native))).json()
    assert observed == {"notices": []}


@pytest.mark.asyncio
async def test_f04_admitted_old_body_cannot_overwrite_successor_notice(tmp_path):
    fixture = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = fixture
    _, task, original = await browser_access(fixture)
    app = FastAPI()
    app.include_router(browser_router(coordinator, tasks, None))
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_body():
        started.set()
        await asyncio.wait_for(release.wait(), 5)
        yield b'{"reason":"profile_mismatch"}'

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        old = asyncio.create_task(client.post(ENDED, content=delayed_body(), headers={**headers(original), "Content-Type": "application/json"}))
        try:
            await asyncio.wait_for(started.wait(), 5)
            successor = reissue_notice_task(coordinator, native, original, task["task_id"])
            assert (await client.post(ENDED, json={"reason": "needs_consent"}, headers=headers(successor))).status_code == 200
            expected = {"notices": [{"task_id": task["task_id"], "reason": "needs_consent"}]}
            assert (await client.get(NOTICES, headers=headers(native))).json() == expected
        finally:
            release.set()
            delayed_response = await asyncio.wait_for(old, 5)
        tasks.helpers.clear_notice(task["task_id"], original.generation)
        observed = (await client.get(NOTICES, headers=headers(native))).json()
        tasks.complete(task["operation_id"])
        assert (await client.get(NOTICES, headers=headers(native))).json() == {"notices": []}
    assert delayed_response.status_code == 401
    assert observed == expected


@pytest.mark.asyncio
async def test_f04_admitted_old_backstop_read_cannot_overwrite_successor_notice(tmp_path, monkeypatch):
    coordinator, tasks, native, task, original, app = await sign_in_entry(tmp_path, monkeypatch, seconds=0)
    completed_read, resume = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    arm = tasks.helpers.arm

    def arm_with_delayed_result(task_id, generation, current):
        def delayed_current():
            result = current()
            loop.call_soon_threadsafe(completed_read.set)
            if not resume.wait(5):
                raise TimeoutError("fixture failed to return held read")
            return result
        return arm(task_id, generation, delayed_current)

    monkeypatch.setattr(tasks.helpers, "arm", arm_with_delayed_result)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            assert (await client.get("/api/v1/browser-tasks/payload", headers=headers(original))).status_code == 200
            await asyncio.wait_for(completed_read.wait(), 5)
            old_backstops = tuple(tasks.helpers._expiring)
            assert len(old_backstops) == 1
            successor = reissue_notice_task(coordinator, native, original, task["task_id"])
            assert (await client.post(ENDED, json={"reason": "needs_account"}, headers=headers(successor))).status_code == 200
            expected = {"notices": [{"task_id": task["task_id"], "reason": "needs_account"}]}
            assert (await client.get(NOTICES, headers=headers(native))).json() == expected
            resume.set()
            await asyncio.wait_for(asyncio.gather(*old_backstops), 5)
            observed = (await client.get(NOTICES, headers=headers(native))).json()
        assert observed == expected
    finally:
        resume.set()
        await coordinator.stop()

@pytest.mark.asyncio
async def test_scoped_stream_pairs_current_feedback_with_its_snapshot(tmp_path):
    fixture = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, native, _ = fixture
    _, task, browser = await browser_access(fixture)
    app = FastAPI()
    app.include_router(desktop_router(coordinator, notices=tasks.current_notices, next_expiry=lambda: 0))
    app.include_router(browser_router(coordinator, tasks, None))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.post(ENDED, json={"reason": "profile_mismatch"}, headers=headers(browser))).status_code == 200
        path = "/api/v1/desktop/setup/events"
        scoped_headers = {**headers(native), SETUP_EVENT_PROFILE: SCOPED_SETUP_EVENT}
        default = await client.get(path, headers=headers(native))
        assert default.text.startswith(f"event: {SCOPED_SETUP_EVENT}\ndata: ")
        assert "event: browser-notices" not in default.text
        frame = await client.get(path, headers=scoped_headers)
        assert frame.status_code == 200
        event, data = frame.text.splitlines()[:2]
        assert event == f"event: {SCOPED_SETUP_EVENT}"
        projection = json.loads(data.removeprefix("data: "))
        assert projection == {
            "snapshot": json.loads(default.text.splitlines()[1].removeprefix("data: "))["snapshot"],
            "browser_notices": [{"task_id": task["task_id"], "reason": "profile_mismatch",
                                 "operation_id": task["operation_id"], "admission_generation": browser.generation}],
        }
        assert (await client.get(path, headers={**scoped_headers, SETUP_EVENT_PROFILE: "unknown"})).status_code == 400
        assert (await client.get(path, headers={**headers(browser), SETUP_EVENT_PROFILE: SCOPED_SETUP_EVENT})).status_code == 401
        successor = reissue_notice_task(coordinator, native, browser, task["task_id"])
        assert (await client.post(ENDED, json={"reason": "needs_consent"}, headers=headers(successor))).status_code == 200
        frame = await client.get(path, headers=scoped_headers)
        projection = json.loads(frame.text.splitlines()[1].removeprefix("data: "))
        assert projection["browser_notices"] == [{
            "task_id": task["task_id"], "reason": "needs_consent", "operation_id": task["operation_id"],
            "admission_generation": successor.generation,
        }]

@pytest.mark.asyncio
async def test_quiet_helper_rechecks_with_a_complete_frame(tmp_path, monkeypatch):
    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, _, _ = setup
    _, _, browser = await browser_access(setup)
    response = BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers)
    served = Served(response).start()
    try:
        original = asyncio.wait
        async def shorter(waits, **kwargs):
            return await original(waits, timeout=0.05, return_when=kwargs["return_when"])
        monkeypatch.setattr("app.onboarding.helper_events.asyncio.wait", shorter)
        first = await served.frame()
        assert await asyncio.wait_for(served.frame(), 1) == first
    finally:
        await served.close()

@pytest.mark.asyncio
async def test_mixed_watches_yield_only_access_and_promote_after_close(tmp_path):
    from app.api.endpoints.webauthn import AccessEventResponse, AccessStreams

    setup = browser_setup.__wrapped__(tmp_path)
    coordinator, tasks, _, _ = setup
    _, task, browser = await browser_access(setup)
    watchers = []

    def start(response):
        watchers.append(Served(response).start())
        return watchers[-1]

    def access(archive=False):
        return start(AccessEventResponse(AccessStreams(), lambda: ("available", {"available": False}),
                                         coordinator.store.database, lambda: None, stores=unchanging if archive else None))

    def helper():
        return start(BrowserTaskEventResponse(coordinator, browser, task_row(coordinator, browser), tasks.helpers))

    try:
        optional, first, second = access(), access(True), access(True)
        for watch in watchers:
            await watch.frame()
        denied = helper()
        await asyncio.wait_for(asyncio.shield(denied.task), TEST_WAIT_SECONDS)
        assert denied.status == 429
        assert not tasks.helpers.live(task["task_id"], browser.generation)
        third = access(True)
        assert "revision" in (await third.frame())[1]
        assert optional.task.done()
        for request in [access, lambda: access(True)]:
            extra = request()
            await asyncio.wait_for(asyncio.shield(extra.task), TEST_WAIT_SECONDS)
            assert extra.status == 429
        assert not any(w.task.done() for w in [first, second, third])
        await second.close()
        assert (await helper().frame())[0] == "browser-task"
        extra = access()
        await asyncio.wait_for(asyncio.shield(extra.task), TEST_WAIT_SECONDS)
        assert extra.status == 429
    finally:
        for watch in watchers:
            await watch.close()

@pytest.mark.asyncio
async def test_archive_repair_survives_unchanged_wakes(monkeypatch):
    from types import SimpleNamespace
    from app.api.endpoints import webauthn

    now = 0
    clock = SimpleNamespace(time=lambda: now)
    # Only the scripted wakes advance the archive to its virtual repair deadline.
    monkeypatch.setattr(webauthn, "asyncio", SimpleNamespace(
        get_running_loop=lambda: clock, to_thread=asyncio.to_thread, timeout=lambda _: asyncio.timeout(None)))
    entered = asyncio.Event()

    class Wake(asyncio.Event):
        async def wait(self):
            entered.set()
            return await super().wait()

    wake = Wake()
    owner = webauthn.AccessEventResponse(SimpleNamespace(closed=False), lambda: ("available", (1,)),
        None, lambda: None, stores=unchanging)
    owner.listener = None, wake
    stream = owner.frames()
    first = await anext(stream)
    second = asyncio.create_task(anext(stream))
    try:
        for tick in range(1, 13):
            await asyncio.wait_for(entered.wait(), TEST_WAIT_SECONDS)
            assert not second.done()
            entered.clear()
            now = webauthn._KEEPALIVE_SECONDS * tick / 12
            wake.set()
        assert await asyncio.wait_for(second, TEST_WAIT_SECONDS) == first
    finally:
        if not second.done():
            second.cancel()
            await asyncio.gather(second, return_exceptions=True)
        await stream.aclose()
