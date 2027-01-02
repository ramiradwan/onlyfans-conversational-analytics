"""When something that failed is tried again, and when its failure is shown."""

from __future__ import annotations

import time

FIRST_SECONDS, LONGEST_SECONDS = .2, 30.0
# A failure that passes within this time isn't shown.
QUIET_SECONDS = 12.0


class Repeats:
    """The growing pauses between the attempts at one thing."""

    def __init__(self):
        self.succeeded()

    def succeeded(self) -> None:
        self._since, self._pause, self._next = None, 0.0, 0.0

    def failed(self) -> float:
        """Return the pause before the next attempt."""
        now = time.monotonic()
        self._since = now if self._since is None else self._since
        self._pause = min(max(FIRST_SECONDS, 2 * self._pause), LONGEST_SECONDS)
        self._next = now + self._pause
        return self._pause

    @property
    def due(self) -> bool:
        """Whether the pause after a failure is over."""
        return self._since is not None and time.monotonic() >= self._next

    @property
    def lasts(self) -> bool:
        return self._since is not None and time.monotonic() - self._since >= QUIET_SECONDS
