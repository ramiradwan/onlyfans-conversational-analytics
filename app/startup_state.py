"""The one owner of the startup states. An account has a state while somebody listens to it."""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial

from app.analytics.errors import ProjectionBackpressure, ProjectionCoordinatorClosed
from app.bootstrap import StartupStoreState
from app.core.readiness import Listeners, startup_owner, startup_steps
from app.services.insights_service import summary_answers


@dataclass(frozen=True)
class StartupState:
    """What a page is told. The removals tell it which of its conversations lost messages since it last asked."""

    inbox: StartupStoreState
    findings: StartupStoreState
    analytics: StartupStoreState | None  # None until the saved Summary has answered.
    retrying: bool | None
    steps: dict[str, str] | None
    removals: int = 0
    removed_since: int | None = None
    removed: dict[str, int] | None = None

    @property
    def fields(self) -> dict:
        return {name: value for name, value in vars(self).items() if value is not None}


class SavedSummary:
    """Whether the saved Summary answers while analysis work is pending or failed. The analysis rows don't need this.

    It asks one question at a time, and only for listeners that want to know. A no stands until something changes.
    A yes stands for a moment and is then asked again: an edited message with a new chat makes the Summary refuse,
    and nothing in memory shows that. A question that failed or found no room is asked again after a moment too.
    """

    def __init__(self, account, look):
        self.account, self.look, self.askers = account, look, 0
        self.question = self.timer = None
        self.forget()

    def read(self, analytics, scheduler, removals):
        """The state of the analysis. The last one stands until a question has an answer."""
        if not scheduler or not self.askers:
            self.forget("starting" if self.askers else None)
            return analytics if analytics == "ready" or not scheduler else None
        if self.basis not in (None, (scheduler, removals)):
            # An answer from before a removal or from another scheduler says nothing about now.
            self.forget("starting")
        self.basis = scheduler, removals
        if analytics != "ready" and self.due and not (self.question or self.timer):
            self.ask(scheduler)
        if analytics == "ready" or self.state == "in memory":
            self.state = analytics
        return self.state

    def forget(self, state=None):
        """Give up the answer, also the one to a question that still runs."""
        self.state, self.began, self.basis, self.due = state, None, None, True
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def ask(self, scheduler):
        self.due, self.began = False, asyncio.get_running_loop().time()
        try:
            self.question = scheduler.check_state(partial(summary_answers, scheduler, self.account))
            self.question.add_done_callback(self.answered)
        except (ProjectionBackpressure, ProjectionCoordinatorClosed):
            self.take(None)

    def answered(self, question):
        self.question, failed = None, question.cancelled() or question.exception()
        if self.began is not None:
            self.take(None if failed else question.result())
        self.look(False)

    def take(self, answer):
        """Without a yes the state in memory stands. `answer` is None if the question failed or found no room."""
        self.state, loop = "ready" if answer else "in memory", asyncio.get_running_loop()
        if answer is not False:
            self.timer = loop.call_later(min(2, max(.1, 50 * (loop.time() - self.began))), self.ended)

    def ended(self):
        self.timer = None
        self.look()


class _Account(Listeners):
    def __init__(self, account, stores):
        super().__init__()
        self.account, self.stores, self.state = account, stores, None
        self.summary = SavedSummary(account, self.look)

    def look(self, changed=True):
        """Work out the state from memory, and tell the listeners if it is different."""
        account, (messages, inbox, findings, scheduler) = self.account, self.stores()
        history = messages.value
        self.summary.due |= changed
        # A deletion raises its fence before the count, so read them in the opposite order.
        named = history.database.named_removals(account) if history else {"removals": 0}
        # The saved report needs the open store and no unfinished removal. It does not wait for a rebuild.
        states = dict(inbox=inbox.readiness(account), findings=findings.readiness(account))
        # Only the Summary can use current rows before the other stores finish cleanup.
        rows = scheduler and scheduler.pipeline.message_analysis
        if states["findings"] != "ready" and not (rows and rows.opened and findings.readiness() == "ready"):
            scheduler = None
        analytics = scheduler.startup_readiness(account) if scheduler else states["findings"]
        if history and (history.database.committing_deletion == account
                        or history.database.named_removals(account) != named):
            # A deletion has no count and no names yet, or got them just now. It asks for another look after its commit.
            self.state = None
            return
        scheduler = scheduler if scheduler and not scheduler.closed else None
        if not scheduler or rows is None:
            analytics = self.summary.read(analytics, scheduler, named["removals"])
        elif rows.opened:
            # The rows tell what they haven't counted yet.
            analytics = "ready"
        states["analytics"] = analytics
        state = StartupState(**states, **named, steps=startup_steps(states) or None,
                             retrying=analytics == "unavailable" and findings.retrying or None)
        if state != self.state:
            self.state = state
            self.tell()


class StartupStates:
    def __init__(self, stores):
        """`stores` is asked at each look for the messages, the inbox, the findings and the scheduler, or None for it."""
        self._stores, self._accounts = stores, {}

    @contextmanager
    def listen(self, account, wake, *, summary=False):
        """Have `wake` called after each change of the state. Only for a `summary` listener the saved Summary is asked."""
        key, had = (asyncio.get_running_loop(), account), None
        entry = self._accounts[key] = self._accounts.get(key) or _Account(account, self._stores)

        def next_state(again=False) -> StartupState | None:
            """The current state, once unless it is asked for again. States in between are left out.

            There is none while a deletion commits. A listener then still knows the state that it had.
            """
            nonlocal had
            known, had = had, entry.state or had
            return entry.state if again or had != known else None

        entry.summary.askers += summary
        try:
            with startup_owner.listen(entry.look):
                entry.look()
                with entry.listen(wake):
                    yield next_state
        finally:
            entry.summary.askers -= summary
            if not entry.summary.askers:
                entry.summary.forget()
            if not entry.entries:
                self._accounts.pop(key, None)

    async def read(self, account, *, opening=False) -> StartupState:
        """The current state. Without `opening` it waits for the answer of the saved Summary."""
        changed = asyncio.Event()
        with self.listen(account, changed.set, summary=not opening) as next_state:
            while not (state := next_state(again=True)) or state.analytics is None and not opening:
                await changed.wait()
                changed.clear()
            return state
