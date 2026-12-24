from contextlib import contextmanager, suppress

listeners = set()


def readiness_changed():
    for loop, event in listeners.copy():
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(event.set)


STORES = ("inbox", "findings", "analytics")
# The startup work each store waits for, latest last. A named step is an observation and admits nothing.
_steps: dict[str, list[str]] = {store: [] for store in STORES}


@contextmanager
def startup_step(step: str, *stores: str):
    """Name the work that the stores wait for while it runs."""
    for store in stores:
        _steps[store].append(step)
    readiness_changed()
    try:
        yield
    finally:
        for store in stores:
            _steps[store].remove(step)
        readiness_changed()


def startup_steps(states) -> dict[str, str]:
    """The latest step of each store that is still starting."""
    return {store: _steps[store][-1] for store in STORES if states.get(store) == "starting" and _steps[store]}


@contextmanager
def publish_readiness():
    try:
        yield
    finally:
        readiness_changed()
