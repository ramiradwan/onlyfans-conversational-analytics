"""Bounded, account-scoped hints about committed analytics publications."""

from __future__ import annotations

import asyncio
from threading import RLock


class _PublicationSignal(asyncio.Event):
    """Coalesce each kind separately on the subscriber's loop."""

    def __init__(self):
        super().__init__()
        self.pending = {'analytics-changed', 'findings-changed'}

    def notify(self, event):
        self.pending.add(event)
        self.set()

    def take(self):
        events = sorted(self.pending)
        self.pending.clear()
        self.clear()
        return events


class PublicationEvents:
    def __init__(self, maximum=8):
        self._maximum = maximum
        self._lock = RLock()
        self._listeners = set()

    def subscribe(self, account):
        listener = (account, asyncio.get_running_loop(), _PublicationSignal())
        with self._lock:
            if len(self._listeners) >= self._maximum:
                return None
            self._listeners.add(listener)
        return listener

    def unsubscribe(self, listener):
        with self._lock:
            self._listeners.discard(listener)

    def publish(self, account, *, report=False):
        with self._lock:
            listeners = tuple(item for item in self._listeners if item[0] == account)
        self._signal(listeners, 'findings-changed' if report else 'analytics-changed')

    def recheck_sessions(self):
        with self._lock:
            listeners = tuple(self._listeners)
        self._signal(listeners)

    @staticmethod
    def _signal(listeners, event='analytics-changed'):
        for _, loop, signal in listeners:
            try:
                loop.call_soon_threadsafe(signal.notify, event)
            except RuntimeError:
                # A closed listener cannot undo an already committed publication.
                continue


publication_events = PublicationEvents()
