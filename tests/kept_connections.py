"""Stores as the running app has them, with their connections open between operations."""
from __future__ import annotations

from contextlib import contextmanager
from threading import Lock

from app.persistence.database import keep_connections

_blocks, _change = [], Lock()


@contextmanager
def connections_kept():
    with _change:
        _blocks.append(None)
        keep_connections(True)
    try:
        yield
    finally:
        with _change:
            _blocks.pop()
            if not _blocks:
                keep_connections(False)
