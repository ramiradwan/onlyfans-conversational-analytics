"""Sign-in close latency with a healthy wait: Provider admission to the helper frame and to the paired end control."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest

from app.bootstrap import transport_manager
from app.onboarding import timing
from app.onboarding.browser_tasks import BrowserTasks
from app.onboarding.helper_events import BrowserTaskEventResponse
from app.onboarding.task_ends import BrowserTaskEnds
from test_browser_task_ends import ADVERTISEMENT, ends_of, opened
from test_browser_task_events import Served
from test_companion_browser_controls import ACCOUNT, Channel
from test_desktop_authentication import accept, auth  # noqa: F401 - fixture
from test_desktop_ceremonies import authorized, setup  # noqa: F401 - fixture

pytestmark = [pytest.mark.ci_tier("fast")]
LATENCY = 0.1
# The admission frame and two reconciliation reads fit. A fourth wait does not.
BUDGET = 0.4


@pytest.fixture(autouse=True)
def reset_manager():
    transport_manager.reset()
    transport_manager.browser_task_advertised = None
    timing.reset()
    yield
    transport_manager.reset()
    transport_manager.browser_task_advertised = None


class VirtualClock:
    """Advance asyncio timers when only timed or signalled work is pending."""

    def __init__(self, wall_clock):
        self.seconds = 0.0
        self.running = 0
        self.offloads = set()
        self.loop = asyncio.get_running_loop()
        self.wall_clock = wall_clock
        self.select = self.loop._selector.select
        self.to_thread = asyncio.to_thread

    @asynccontextmanager
    async def installed(self, monkeypatch):
        with monkeypatch.context() as patches:
            patches.setattr(self.loop, "time", lambda: self.seconds)
            patches.setattr(self.loop._selector, "select", self.select_ready)
            patches.setattr(asyncio, "to_thread", self.offload)
            try:
                yield
            finally:
                await self.drain()

    def select_ready(self, timeout=None):
        if not timeout:
            return self.select(timeout)
        if self.running:
            # Local thread work takes no virtual time. Its completion wakes the loop.
            return self.select(None)
        ready = self.select(0)
        if not ready:
            self.seconds += timeout
            self.wall_clock[0] += timedelta(seconds=timeout)
        return ready

    async def offload(self, function, /, *args, **kwargs):
        self.running += 1
        task = asyncio.create_task(self.to_thread(function, *args, **kwargs))
        self.offloads.add(task)
        task.add_done_callback(self.finished)
        return await asyncio.shield(task)

    def finished(self, task):
        self.offloads.remove(task)
        self.running -= 1
        if not task.cancelled():
            task.exception()

    async def drain(self):
        while self.offloads:
            await asyncio.wait(self.offloads)
        assert self.running == 0

    def sleep_in_thread(self, delay):
        async def wait():
            self.running -= 1
            try:
                await asyncio.sleep(delay)
            finally:
                self.running += 1

        asyncio.run_coroutine_threadsafe(wait(), self.loop).result()


class Slow:
    """Every provider request takes LATENCY before it reaches the scripted client."""

    def __init__(self, client, clock):
        self._client = client
        self._clock = clock

    def __getattr__(self, name):
        value = getattr(self._client, name)
        if not callable(value):
            return value

        def delayed(*args, **kwargs):
            self._clock.sleep_in_thread(LATENCY)
            return value(*args, **kwargs)
        return delayed


class Waits:
    """A held outcome wait. Its first frame and each later frame arrive LATENCY after the server state."""

    def __init__(self, clock):
        self.clock = clock
        self.revision = 1
        self.changed = asyncio.Event()
        self.held = asyncio.Event()

    def envelope(self, request, *, before_send):
        before_send()
        self.clock.sleep_in_thread(LATENCY)
        return request

    async def hints(self, envelope):
        sent = 0
        while True:
            if sent == self.revision:
                self.changed.clear()
                self.held.set()
                await self.changed.wait()
            await asyncio.sleep(LATENCY)
            sent = self.revision
            yield (sent, "retired", "committed") if sent > 1 else (sent, "active", "awaiting-authentication")

    def admit(self):
        self.revision += 1
        self.changed.set()


@pytest.mark.asyncio
async def test_virtual_clock_drains_offload_after_caller_cancels(monkeypatch):
    clock = VirtualClock([datetime.fromtimestamp(0, timezone.utc)])
    started, finished = asyncio.Event(), asyncio.Event()
    release = Event()

    def worker():
        clock.loop.call_soon_threadsafe(started.set)
        release.wait()
        clock.loop.call_soon_threadsafe(finished.set)

    try:
        async with clock.installed(monkeypatch):
            caller = asyncio.create_task(asyncio.to_thread(worker))
            try:
                await started.wait()
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
                assert not finished.is_set()
            finally:
                # The worker can finish only once context exit yields to the loop.
                clock.loop.call_soon(release.set)
        assert finished.is_set()
        assert not clock.offloads
    finally:
        await clock.drain()


@pytest.fixture
async def sign_in_clock(auth, monkeypatch):
    *_, wall_clock = auth
    clock = VirtualClock(wall_clock)
    async with clock.installed(monkeypatch):
        yield clock


@pytest.mark.asyncio
@pytest.mark.parametrize("run", range(5))
async def test_admission_reaches_the_helper_and_the_paired_session_within_budget(auth, run, monkeypatch, sign_in_clock):
    """Measure sequential waits and product timers from admission to both ends.

    Local compute and thread scheduling add no virtual time.
    """
    coordinator, _, authentication, client, _, native, _ = auth
    clock = sign_in_clock
    authentication.client = Slow(client, clock)
    authentication.ceremonies.client = Slow(authentication.ceremonies.client, clock)
    waits = Waits(clock)
    authentication.waits = waits
    operation, _ = accept(auth)
    identifier = operation["operation_id"]
    tasks = BrowserTasks(coordinator.admissions, extension_id="a" * 32)
    owner = coordinator.owner

    async def execute(current, *, reconcile, actor=None):
        owner.calls.append((dict(current), reconcile))
        return await authentication.execute(current, authorize=authorized, read_guard=authorized, reconcile=reconcile)

    owner.execute = execute
    owner.automatic_recovery = lambda current: current["operation_id"] == identifier
    owner.probe_interval = lambda current: authentication.probe_interval(current["operation_id"])
    owner.probe = lambda current: authentication.probe(current["operation_id"], authorize=authorized)
    owner.wait = lambda current: authentication.wait(current["operation_id"], authorize=authorized)
    owner.settled = lambda current, result: tasks.complete(current["operation_id"]) if result.state == "completed" else None

    coordinator._start(operation, reconcile=False, actor=None)
    await coordinator.drain()
    task_id = tasks.prepare(operation, "browser.authentication")
    code = coordinator.admissions.reissue_task_entry(native.identifier, generation=native.generation, task_id=task_id)
    browser = coordinator.admissions.consume(code, role="browser_task")
    task = coordinator.admissions.task(browser.identifier, generation=browser.generation)

    ends = BrowserTaskEnds(coordinator, transport_manager)
    paired_end = clock.loop.create_future()
    send = Channel.send

    async def observe_send(channel, value):
        await send(channel, value)
        if value.get("action") == "browser.task.end" and not paired_end.done():
            paired_end.set_result(clock.seconds)

    monkeypatch.setattr(Channel, "send", observe_send)
    channel, session = await opened()
    await session.capabilities(ADVERTISEMENT)
    ends.record(task, transport_manager.browser_task_pairing(ACCOUNT, session.token))
    served = Served(BrowserTaskEventResponse(coordinator, browser, task, tasks.helpers)).start()
    coordinator.start()
    try:
        event, value = await served.frame()
        assert (event, value["state"]) == ("browser-task", "pending")
        # Startup recovery and the wait's first frame settle before the server admits.
        async with asyncio.timeout(5):
            await waits.held.wait()
            await coordinator.drain()
        assert ends_of(channel) == []

        client.attempts[client.current]["state"] = "admitted"
        admitted = clock.seconds
        waits.admit()

        async def helper():
            while True:
                event, value = await served.frame()
                if (event, value.get("state")) == ("browser-task", "completed"):
                    return clock.seconds

        async with asyncio.timeout(BUDGET * 3):
            helper_at, paired_at = await asyncio.gather(helper(), paired_end)
        helper_closed = round(helper_at - admitted, 6)
        paired_closed = round(paired_at - admitted, 6)
        assert max(helper_closed, paired_closed) < BUDGET, (
            f"helper frame after {helper_closed:.3f} s, paired end after {paired_closed:.3f} s"
        )
        sent = ends_of(channel)
        assert len(sent) == 1 and (sent[0]["task_id"], sent[0]["admission_generation"]) == (
            task["task_id"], task["admission_generation"])
    finally:
        await served.close()
        await ends.stop()
        await coordinator.stop()
