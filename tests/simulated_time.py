"""Time that passes at once for work that is repeated with pauses."""

from threading import Event
from types import SimpleNamespace

from app.core import repeats


class SimulatedTime(Event):
    """An event whose waits only move the clock that `Repeats` reads. It is set when `seconds` have passed."""

    def __init__(self, monkeypatch, seconds=60):
        super().__init__()
        self.now, self.end, self.pauses = 0.0, seconds, []
        monkeypatch.setattr(repeats, "time", SimpleNamespace(monotonic=lambda: self.now))

    def wait(self, timeout=None):
        self.pauses.append(timeout)
        self.now += timeout
        if self.now >= self.end:
            self.set()
        return self.is_set()
