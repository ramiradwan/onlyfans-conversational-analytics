import asyncio
from contextlib import contextmanager, suppress


class Listeners:
    """Those who follow one fact. Whoever changes it tells them, from any thread, and does not know them."""

    def __init__(self):
        self.entries = []

    @contextmanager
    def listen(self, wake):
        """Have `wake` called on this loop after each change, once for all who gave the same one."""
        entry = asyncio.get_running_loop(), wake
        self.entries.append(entry)
        try:
            yield
        finally:
            self.entries.remove(entry)

    def tell(self):
        for loop, wake in set(self.entries):
            # A loop can close while its listeners are told.
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(wake)


# Whoever changes something that the startup states are made of calls `look_again`. Only their owner, startup_state.py,
# listens here. It alone knows whether a state differs, and who follows it.
startup_owner = Listeners()
look_again = startup_owner.tell

# Told when a transaction has removed something, and when what an erasure waited for has happened. Its worker listens.
erasure_due = Listeners()

STORES = ("inbox", "findings", "analytics")
# The startup work each store waits for, latest last. A named step is an observation and admits nothing.
_steps: dict[str, list[str]] = {store: [] for store in STORES}


@contextmanager
def startup_step(step: str, *stores: str):
    """Name the work that the stores wait for while it runs."""
    for store in stores:
        _steps[store].append(step)
    look_again()
    try:
        yield
    finally:
        for store in stores:
            _steps[store].remove(step)
        look_again()


def startup_steps(states) -> dict[str, str]:
    """The latest step of each store that is still starting."""
    return {store: _steps[store][-1] for store in STORES if states.get(store) == "starting" and _steps[store]}


@contextmanager
def then_look_again():
    try:
        yield
    finally:
        look_again()
