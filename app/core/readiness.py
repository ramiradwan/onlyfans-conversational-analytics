from contextlib import contextmanager, suppress

listeners = set()


def readiness_changed():
    for loop, event in listeners.copy():
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(event.set)


@contextmanager
def publish_readiness():
    try:
        yield
    finally:
        readiness_changed()
