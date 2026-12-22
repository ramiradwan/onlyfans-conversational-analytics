"""Content-free task invalidations for a desktop helper page, under its own task admission."""
from __future__ import annotations

import asyncio
import json

from fastapi.responses import JSONResponse, StreamingResponse

from app.onboarding import timing
from app.onboarding.admission import AdmissionRefused
from app.onboarding.admission_routes import HEADERS
from app.provisioning.events import events

TERMINAL = frozenset({"completed", "cancelled", "expired"})
NOTICES = frozenset({"extension_unavailable", "profile_mismatch", "account_mismatch",
                     "task_changed", "task_expired", "unavailable",
                     "needs_account", "needs_consent", "needs_permission"})
FOCUS_SECONDS = 2.0
# How long a served sign-in entry may go without its popup opening or reporting.
BACKSTOP_SECONDS = 15.0


class HelperStreams:
    """Which helper generations hold a stream now, their pending focus requests, and their sign-in backstops."""

    def __init__(self):
        self._live: dict[tuple[str, str], dict] = {}
        self._notices: dict[tuple[str, str], tuple[str, bool]] = {}
        # task_id -> (generation, timer). A satisfied or fired backstop keeps its generation with no timer.
        self._backstops: dict[str, tuple[str, asyncio.TimerHandle | None]] = {}
        self._expiring: set[asyncio.Task] = set()

    def live(self, task_id, generation):
        return (task_id, generation) in self._live

    def _open(self, task_id, generation):
        if (task_id, generation) in self._live or len(self._live) >= 16:
            return None
        entry = {"focus": asyncio.Event(), "end": asyncio.Event(), "ack": None}
        self._live[(task_id, generation)] = entry
        return entry

    def _close(self, task_id, generation, entry):
        if self._live.get((task_id, generation)) is entry:
            del self._live[(task_id, generation)]
            if entry["ack"] is not None and not entry["ack"].done():
                entry["ack"].set_result(False)

    async def focus(self, task_id, generation, *, timeout=None):
        """Ask the live helper to focus itself. True only after it confirms."""
        timeout = FOCUS_SECONDS if timeout is None else timeout
        entry = self._live.get((task_id, generation))
        if entry is None:
            return False
        if entry["ack"] is None or entry["ack"].done():
            entry["ack"] = asyncio.get_running_loop().create_future()
        ack = entry["ack"]
        entry["focus"].set()
        try:
            return await asyncio.wait_for(asyncio.shield(ack), timeout)
        except TimeoutError:
            return False

    def focused(self, task_id, generation):
        entry = self._live.get((task_id, generation))
        if entry is None or entry["ack"] is None or entry["ack"].done():
            return False
        entry["ack"].set_result(True)
        return True

    def notice(self, task_id, generation, reason, *, recheck=False):
        """Record one display-only notice per generation. It changes no task state."""
        if reason not in NOTICES:
            raise ValueError("Unknown browser notice")
        key = (task_id, generation)
        saved = (reason, recheck and reason == "task_changed")
        previous = self._notices.get(key)
        if previous is not None and not (saved[1] and previous in {("unavailable", False), ("task_changed", False)}):
            return False
        if previous is None and len(self._notices) >= 64:
            self._notices.pop(next(iter(self._notices)))
        self._notices[key] = saved
        events.publish()
        return True

    def needs_browser_recheck(self, task_id, generation):
        return self._notices.get((task_id, generation)) == ("task_changed", True)

    def notices(self, tasks, *, scoped=False):
        notices = []
        for task in sorted(tasks, key=lambda item: item["task_id"]):
            task_id, generation = task["task_id"], task["admission_generation"]
            saved = self._notices.get((task_id, generation))
            if saved is None:
                continue
            notice = {"task_id": task_id, "reason": saved[0]}
            if scoped:
                notice.update(admission_generation=generation, operation_id=task["operation_id"])
            notices.append(notice)
        return notices

    def clear_notice(self, task_id, generation):
        if self._notices.pop((task_id, generation), None) is not None:
            events.publish()

    def arm(self, task_id, generation, current):
        """Start one backstop for this sign-in generation, when its entry is first served.

        `current` runs off the event loop and says whether the generation is still the task's live attempt.
        """
        held = self._backstops.get(task_id)
        if held is not None and held[0] == generation:
            return False
        if held is not None and held[1] is not None:
            held[1].cancel()
        self._backstops.pop(task_id, None)
        if len(self._backstops) >= 64:
            _, oldest = self._backstops.pop(next(iter(self._backstops)))
            if oldest is not None:
                oldest.cancel()
        handle = asyncio.get_running_loop().call_later(BACKSTOP_SECONDS, self._fire, task_id, generation, current)
        self._backstops[task_id] = (generation, handle)
        return True

    def satisfy(self, task_id, generation):
        """The popup opened or reported for this generation. A backstop that already fired stays as it was."""
        held = self._backstops.get(task_id)
        if held is None or held[0] != generation or held[1] is None:
            return False
        held[1].cancel()
        self._backstops[task_id] = (generation, None)
        return True

    def _fire(self, task_id, generation, current):
        held = self._backstops.get(task_id)
        if held is None or held[0] != generation or held[1] is None:
            return
        self._backstops[task_id] = (generation, None)
        task = asyncio.ensure_future(self._expire(task_id, generation, current))
        self._expiring.add(task)
        task.add_done_callback(self._expiring.discard)

    async def _expire(self, task_id, generation, current):
        try:
            if not await asyncio.to_thread(current):
                return
            # The read can return after reissue or after another attempt armed
            # the backstop. Recheck on this turn before publishing feedback.
            if self._backstops.get(task_id) != (generation, None) or not current():
                return
        except Exception:
            return
        key = (task_id, generation)
        if self._notices.get(key) == ("task_changed", False):
            del self._notices[key]
        self.notice(task_id, generation, "unavailable")
        entry = self._live.get((task_id, generation))
        if entry is not None:
            entry["end"].set()


class BrowserTaskEventResponse(StreamingResponse):
    """One stream per task generation. Frames say only that the task's state changed."""

    def __init__(self, coordinator, session, task, streams, *, entry=None):
        self.coordinator, self.session, self.task, self.streams = coordinator, session, task, streams
        # Whether the task's ceremony entry is open. Its change is framed like a state change.
        self.entry_open = entry or (lambda task: False)
        super().__init__(self.frames(), media_type="text/event-stream", headers=HEADERS | {"X-Accel-Buffering": "no"})
        self.listener = self.entry = None

    async def __call__(self, scope, receive, send):
        self.entry = self.streams._open(self.task["task_id"], self.session.generation)
        if self.entry is None or not await events.watch(self):
            if self.entry is not None:
                self.streams._close(self.task["task_id"], self.session.generation, self.entry)
            await JSONResponse({"reason": "stream_limit_reached"}, status_code=429,
                               headers=HEADERS | {"Retry-After": "1"})(scope, receive, send)
            return
        self.listener = events.subscribe(self.task["journey_id"])
        try:
            loop, signal, *_ = self.listener
            with self.coordinator.store.database.observe_commits(lambda: loop.call_soon_threadsafe(signal.set)):
                await super().__call__(scope, receive, send)
        finally:
            events.unsubscribe(self.listener)
            events.unwatch(self)
            self.streams._close(self.task["task_id"], self.session.generation, self.entry)

    def _state(self):
        with self.coordinator.store.database.shared_reads():
            with self.coordinator.store.database.read() as connection:
                _, task = self.coordinator.admissions._require(connection, self.session.identifier,
                    role="browser_task", generation=self.session.generation)
            state = task["state"]
            if state not in TERMINAL and task["expires_at"] <= self.coordinator.admissions._now():
                state = "expired"
            entry = state not in TERMINAL and self.entry_open(dict(task))
        return state, entry, task["expires_at"]

    async def frames(self):
        signal, focus, end = self.listener[1], self.entry["focus"], self.entry["end"]
        loop = asyncio.get_running_loop()
        repair = loop.time() + 15
        previous = None
        try:
            while not self.coordinator._closed:
                if end.is_set():
                    # The sign-in backstop fired. The helper stops and asks the extension to close it.
                    yield "event: browser-task-end\ndata: " + json.dumps({"task_id": self.task["task_id"],
                        "admission_generation": self.session.generation}, separators=(",", ":")) + "\n\n"
                    return
                # Clear before the authoritative read, so a commit during it wakes the next pass.
                # The read runs off the event loop; this stream waits for it before its next frame.
                signal.clear()
                state, entry, expires_at = await asyncio.to_thread(self._state)
                if (state, entry) != previous or loop.time() >= repair:
                    repair = loop.time() + 15
                    previous = (state, entry)
                    yield "event: browser-task\ndata: " + json.dumps({"task_id": self.task["task_id"],
                        "admission_generation": self.session.generation, "state": state},
                        separators=(",", ":")) + "\n\n"
                    if state in TERMINAL:
                        timing.close(self.task["operation_id"], "helper")
                        return
                if focus.is_set():
                    focus.clear()
                    yield "event: browser-task-focus\ndata: " + json.dumps({"task_id": self.task["task_id"],
                        "admission_generation": self.session.generation}, separators=(",", ":")) + "\n\n"
                remaining = expires_at - self.coordinator.admissions._now()
                if remaining <= 0:
                    continue
                waiters = {asyncio.ensure_future(signal.wait()), asyncio.ensure_future(focus.wait()),
                           asyncio.ensure_future(end.wait())}
                try:
                    done, _ = await asyncio.wait(waiters, timeout=min(max(0, repair - loop.time()), remaining),
                                                 return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for waiter in waiters:
                        waiter.cancel()
                if not done:
                    previous = None
        except AdmissionRefused:
            return
