"""Failures of the program, told to the window that started it.

A report names a closed code, the part, the class of the error and the place that raised it. The
text of an error can hold anything, so it never leaves the process.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import traceback
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

SCHEMA = "ofca-failure/v1"
OPENED = b'{"schema":"ofca-opened/v1"}\n'
# A failure that repeats is counted. Only so many different ones are told.
MAX_KINDS = 64
_PLAIN = re.compile(r"[A-Za-z0-9_.]{1,64}")

_lock = threading.Lock()
_kinds: dict[tuple, list] = {}
_write: Callable[[bytes], None] | None = None
_stop: Callable[[], None] | None = None
_root: Path | None = None
_ending = False


@contextmanager
def connected(write, stop):
    """Send the reports of this process with `write`. `stop` ends the program in order."""
    global _write, _stop, _root, _ending
    with _lock:
        _kinds.clear()
        _write, _stop, _ending = write, stop, False
    try:
        yield
    finally:
        with _lock:
            _write, _stop, _root, _ending = None, None, None, False


def recorded_in(root: Path) -> None:
    """Name the data folder whose record the window writes."""
    global _root
    _root = root


def remove_record() -> None:
    """Remove the window's record together with everything that is saved."""
    if _root is not None:
        for name in ("failures.log", "failures.1.log"):
            # The record holds nothing of hers, so a file in use doesn't stop a deletion.
            with suppress(OSError):
                (_root / "diagnostics" / name).unlink(missing_ok=True)


def report(part: str, code: str, error: BaseException, *, needs: int = 0) -> None:
    """Tell a failure that the program repeats by itself."""
    _send(part, code, error, needs, ends=False)


def end(part: str, code: str, error: BaseException, *, needs: int = 0) -> None:
    """Tell a failure that only a new start can end, and end the program in order."""
    global _ending
    with _lock:
        first, _ending = not _ending and _stop is not None, _ending or _stop is not None
        stop = _stop
    # The first reason is the one that the program ends for.
    _send(part, code, error, needs, ends=first)
    if first:
        stop()


def opened() -> None:
    """Tell that the saved messages are open. The program counts as running from here on."""
    with _lock:
        write = _write
    if write is not None:
        write(OPENED)


def ending() -> bool:
    return _ending


def _place(error: BaseException) -> tuple[str, int]:
    """The innermost line of the app's own code, else the innermost line."""
    place = own = None
    for frame, line in traceback.walk_tb(error.__traceback__):
        place = frame.f_globals.get("__name__") or "unknown", line
        if place[0].split(".")[0] == "app":
            own = place
    return own or place or ("unknown", 0)


def _plain(name: str) -> str:
    return name if _PLAIN.fullmatch(name) else "unknown"


def _send(part, code, error, needs, *, ends):
    module, line = _place(error)
    kind = part, code, _plain(type(error).__name__), _plain(module), line
    with _lock:
        if kind not in _kinds and len(_kinds) >= MAX_KINDS and not ends:
            return
        known = _kinds.setdefault(kind, [secrets.token_hex(4), 0])
        known[1] += 1
        reference, count = known
        # The first, the second, the fourth and so on.
        if count & (count - 1) and not ends:
            return
        write = _write
    logger.error("failure_event part=%s code=%s error=%s place=%s:%d count=%d ref=%s", *kind, count, reference)
    if write is not None:
        names = "part", "code", "error", "module", "line"
        write((json.dumps({"schema": SCHEMA, **dict(zip(names, kind)), "count": count, "ref": reference,
                           "ends": ends, "needs": needs}, separators=(",", ":")) + "\n").encode("ascii"))
