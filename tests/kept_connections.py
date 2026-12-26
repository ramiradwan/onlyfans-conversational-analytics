"""Stores as the running app has them, with their connections open between operations."""
from __future__ import annotations

from contextlib import contextmanager
from functools import cache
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


@cache
def install():
    """Let an update of the analytics open each store once, as in the running app. The files are closed after it."""
    from app.analytics.pipeline import AnalyticsPipeline

    for name in ("build_candidate", "publish_candidate"):
        setattr(AnalyticsPipeline, name, connections_kept()(getattr(AnalyticsPipeline, name)))
