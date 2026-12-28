"""The one owner of the startup states. An account has a state while somebody listens to it."""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass

from app.bootstrap import StartupStoreState
from app.core.readiness import Listeners, startup_owner, startup_steps


@dataclass(frozen=True)
class StartupState:
    """What a page is told. The removals tell it which of its conversations lost messages since it last asked."""

    inbox: StartupStoreState
    findings: StartupStoreState
    analytics: StartupStoreState
    retrying: bool | None
    steps: dict[str, str] | None
    removals: int = 0
    removed_since: int | None = None
    removed: dict[str, int] | None = None

    @property
    def fields(self) -> dict:
        return {name: value for name, value in vars(self).items() if value is not None}


class _Account(Listeners):
    def __init__(self, account, stores):
        super().__init__()
        self.account, self.stores, self.state = account, stores, None

    def look(self):
        """Work out the state from memory, and tell the listeners if it is different."""
        account, (messages, inbox, findings, scheduler) = self.account, self.stores()
        history = messages.value
        # A deletion raises its fence before the count, so read them in the opposite order.
        named = history.database.named_removals(account) if history else {"removals": 0}
        # The saved report needs the open store and no unfinished removal.
        states = dict(inbox=inbox.readiness(account), findings=findings.readiness(account))
        # Only the Summary can use current rows before the other stores finish cleanup.
        analytics = states["findings"]
        if scheduler is not None:
            if scheduler.closed:
                analytics = "unavailable"
            elif analytics != "unavailable":
                analytics = findings.readiness() if scheduler.rows.opened else "starting"
        if history and (history.database.committing_deletion == account
                        or history.database.named_removals(account) != named):
            # A deletion has no count and no names yet, or got them just now. It asks for another look after its commit.
            self.state = None
            return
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
    def listen(self, account, wake):
        """Have the listener called after each change of the state."""
        key, had = (asyncio.get_running_loop(), account), None
        entry = self._accounts[key] = self._accounts.get(key) or _Account(account, self._stores)

        def next_state(again=False) -> StartupState | None:
            """The current state, once unless it is asked for again. States in between are left out.

            There is none while a deletion commits. A listener then still knows the state that it had.
            """
            nonlocal had
            known, had = had, entry.state or had
            return entry.state if again or had != known else None

        try:
            with startup_owner.listen(entry.look):
                entry.look()
                with entry.listen(wake):
                    yield next_state
        finally:
            if not entry.entries:
                self._accounts.pop(key, None)

    async def read(self, account) -> StartupState:
        """Wait for a state outside a committing removal."""
        changed = asyncio.Event()
        with self.listen(account, changed.set) as next_state:
            while not (state := next_state(again=True)):
                await changed.wait()
                changed.clear()
            return state
