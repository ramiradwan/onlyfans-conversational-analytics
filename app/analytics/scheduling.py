"""Bound reads and coordinate report maintenance through shutdown."""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, TypeVar, cast

import anyio

from app.analytics.errors import ProjectionBackpressure, ProjectionCoordinatorClosed
from app.analytics.message_analysis.thread import MessageAnalysisFollower
from app.core.readiness import then_look_again

_Result = TypeVar("_Result")
LOGGER = logging.getLogger(__name__)
REPORT_SPACING_SECONDS = 3.0


class _ExecutorSaturated(RuntimeError):
    pass


class _OwnedBoundedExecutor:
    """ThreadPoolExecutor with a hard running-plus-queued task bound."""

    def __init__(
        self,
        *,
        max_workers: int,
        max_tasks: int,
        thread_name_prefix: str,
    ) -> None:
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix=thread_name_prefix,
        )
        self._slots = threading.BoundedSemaphore(max_tasks)
        self._lock = threading.RLock()
        self._futures: set[concurrent.futures.Future[object]] = set()
        self._shutdown = False

    def submit(
        self, callable_: Callable[[], _Result]
    ) -> concurrent.futures.Future[_Result]:
        if not self._slots.acquire(blocking=False):
            raise _ExecutorSaturated()
        with self._lock:
            if self._shutdown:
                self._slots.release()
                raise ProjectionCoordinatorClosed()
            try:
                future = self._executor.submit(callable_)
            except BaseException:
                self._slots.release()
                raise
            untyped = cast(concurrent.futures.Future[object], future)
            self._futures.add(untyped)
            future.add_done_callback(self._completed)
            return future

    def _completed(self, future: concurrent.futures.Future[object]) -> None:
        with self._lock:
            if future in self._futures:
                self._futures.remove(future)
                self._slots.release()

    def begin_shutdown(self) -> tuple[concurrent.futures.Future[object], ...]:
        """Seal submissions, cancel queued calls, and snapshot active calls."""

        with self._lock:
            self._shutdown = True
            futures = tuple(self._futures)
            self._executor.shutdown(wait=False, cancel_futures=True)
            return futures

    def join(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)


@dataclass(slots=True)
class _ReportEntry:
    state: str = 'ready'
    due: float = 0.
    backoff: float = 0.
    again: bool = False
    served: bool = False


class _ReportQueue:
    """One bounded lane. All transitions use the scheduler lock."""

    capacity = 64

    def __init__(self, lock, stop, prefix):
        self.lock, self.stop = lock, stop
        self.clock = time.monotonic
        self.loop = None
        self.prefix = prefix
        self.executor = _OwnedBoundedExecutor(max_workers=1, max_tasks=1, thread_name_prefix=prefix)
        self.owner = self.future = self.timer = self.tick = None
        self.entries = {}
        self.ready = deque()
        self.scan = self.rescan = self.posted = False
        self.displaced_retry = False
        self.cursor = None
        self.reserved = 0
        self.scan_due = self.scan_delay = 0.
        self.prefer_scan = True

    def attach(self, owner):
        with self.lock:
            if self.stop.is_set():
                return
            self.clear()
            self.owner = owner
            if owner is not None and hasattr(owner, 'cancelled'):
                owner.cancelled = self.stop.is_set

    def clear(self):
        if self.tick:
            self.tick.cancel()
            self.tick = None
        if self.timer:
            self.timer.cancel()
        self.timer = self.owner = self.cursor = self.loop = None
        self.ready.clear()
        self.entries.clear()
        self.scan = self.rescan = self.posted = False
        self.displaced_retry = False
        self.reserved = 0
        self.scan_due = self.scan_delay = 0.

    def start(self, loop, interval):
        with self.lock:
            if self.stop.is_set() or self.owner is None or self.tick is not None:
                return
            self.loop = loop
            self.request(loop, None)
            if interval:
                def reconcile():
                    self.tick = None
                    self.start(loop, interval)
                self.tick = loop.call_later(interval, reconcile)

    def pending(self):
        with self.lock:
            active = sum(slot.state != 'cooling' for slot in self.entries.values())
            return active + int(self.scan or self.rescan or self.reserved > 0)

    def _enqueue(self, key, *, discovered=False):
        entry = self.entries.get(key)
        if entry is None:
            if len(self.entries) + self.reserved >= self.capacity:
                if self.scan and (self.cursor is not None or self.reserved):
                    self.rescan = True
                self.scan = True
                return
            self.entries[key] = _ReportEntry(backoff=30. if self.displaced_retry else 0.)
            self.ready.append(key)
        elif entry.state == 'running' and not discovered:
            entry.again = True
        elif entry.state == 'cooling':
            entry.state = 'waiting'

    def request(self, loop, key, *, posted=False):
        with self.lock:
            if self.stop.is_set() or self.owner is None:
                return
            if key is None:
                self.scan = True
            else:
                self._enqueue(key)
            if self.loop is not None and loop is not self.loop:
                loop, posted = self.loop, True
            if not posted:
                self._pump(loop)
            elif not self.posted:
                self.posted = True
                try:
                    loop.call_soon_threadsafe(self.wake)
                except RuntimeError:
                    self.posted = False

    def wake(self):
        with self.lock:
            self.posted = False
            self._pump(asyncio.get_running_loop())

    def _due(self):
        with self.lock:
            self.timer = None
            self._pump(asyncio.get_running_loop())

    def _yield_due(self):
        # Only ready work can yield. Its previous delay has already elapsed.
        # Keep new admissions until served and allow the first retry in place.
        continuous = all(e.served and e.state == 'ready' for e in self.entries.values())
        for key, entry in tuple(self.entries.items()):
            if (entry.state == 'ready' and entry.served and entry.backoff != 1.
                    and (entry.due or continuous)):
                self.ready.remove(key)
                del self.entries[key]
                if entry.backoff:
                    self.displaced_retry = True
                self.rescan = True
                if self.capacity - len(self.entries) == 16:
                    break

    def _pump(self, loop):
        if self.stop.is_set() or self.owner is None or self.future is not None:
            return
        now = self.clock()
        for key, entry in tuple(self.entries.items()):
            if entry.due <= now:
                if entry.state == 'cooling':
                    del self.entries[key]
                elif entry.state == 'waiting':
                    entry.state = 'ready'
                    self.ready.append(key)
        if (self.scan and self.prefer_scan and self.scan_due <= now
                and len(self.entries) == self.capacity):
            self._yield_due()
        free = self.capacity - len(self.entries)
        discover = self.scan and free and self.scan_due <= now
        owner = self.owner
        if discover and (self.prefer_scan or not self.ready):
            key = None
            self.prefer_scan = False
            self.reserved = min(free, 16)
            call = functools.partial(owner.accounts_with_work, self.cursor, self.reserved)
        elif self.ready:
            self.prefer_scan = True
            key = self.ready.popleft()
            self.entries[key].state = 'running'
            call = functools.partial(owner.run, key)
        else:
            times = [s.due for s in self.entries.values() if s.state in ('waiting','cooling')]
            if self.scan and free:
                times.append(self.scan_due)
            if times and self.timer is None:
                self.timer = loop.call_later(max(0., min(times)-now), self._due)
            return
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        self.future = self.executor.submit(call)

        def finish(done):
            completed = self.clock()
            try:
                loop.call_soon_threadsafe(self._finish, owner, key, done, completed)
            except RuntimeError:
                pass

        self.future.add_done_callback(finish)

    def _finish(self, owner, key, future, completed):
        try:
            result = future.result()
        except (Exception, asyncio.CancelledError):
            LOGGER.warning('analytics_report_event reason_code=maintenance_unavailable')
            result = None
        with self.lock:
            self.future = None
            if self.stop.is_set():
                return
            if owner is self.owner:
                if key is None:
                    self.reserved = 0
                    if result is None:
                        self.scan_delay = min(30., self.scan_delay*2 or 1.)
                        self.scan_due = completed+self.scan_delay
                    else:
                        self.scan_delay = self.scan_due = 0.
                        for account in result.accounts:
                            self._enqueue(account, discovered=True)
                        self.cursor = result.cursor
                        if self.cursor is None:
                            self.scan, self.rescan = self.rescan, False
                            if not self.scan:
                                self.displaced_retry = False
                else:
                    self._complete(key, result, completed)
            self._pump(asyncio.get_running_loop())

    def _complete(self, key, result, completed):
        published = result is not None and result.outcome == 'applied' and result.complete
        entry = self.entries[key]
        entry.served = True
        if (result is None or result.outcome == 'refused'
                or (result.scopes and not result.acknowledged and not result.reconstructed)):
            entry.backoff = min(30., entry.backoff*2 or 1.)
            entry.due = completed + entry.backoff
            entry.state = 'waiting'
            entry.again = False
        elif result.more and result.acknowledged:
            entry.backoff = 0.
            entry.due = 0.
            entry.state = 'ready'
            self.ready.append(key)
        else:
            entry.backoff = 0.
            # Leave time to open evidence before the next publication invalidates it.
            # Keep the short delay when cooling entries would stall account discovery.
            coalesce = published and len(self.entries) < self.capacity
            entry.due = completed + (REPORT_SPACING_SECONDS if coalesce else 1.)
            entry.state = 'waiting' if entry.again or result.more else 'cooling'
            entry.again = False


class InProcessProjectionScheduler:
    """Share request threads for Summary reads and own the report worker."""

    def __init__(
        self,
        rows: MessageAnalysisFollower,
        *,
        worker_count: int = 2,
        reconciliation_interval: float = 30,
    ) -> None:
        if worker_count <= 0:
            raise ValueError("worker_count must be positive")
        if not 0 <= reconciliation_interval <= 3600:
            raise ValueError("reconciliation_interval_invalid")
        self.rows = rows
        self.worker_count = worker_count
        self.reconciliation_interval = reconciliation_interval
        self._state_lock = threading.RLock()
        self._closed = threading.Event()
        self._closing_calls = ()
        self._reads: set[concurrent.futures.Future[None]] = set()
        self._read_capacity = anyio.CapacityLimiter(worker_count)
        self._cleanup = None
        self._storage_closed = False
        self._reports = _ReportQueue(self._state_lock, self._closed, f"analytics-report-{id(self):x}")

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    @property
    def report_thread_count(self) -> int:
        return sum(t.is_alive() and t.name.startswith(self._reports.prefix)
                   for t in threading.enumerate())

    @property
    def detached_worker_count(self) -> int:
        with self._state_lock:
            return sum(not call.done() for call in self._closing_calls) + int(
                self._cleanup is not None and not self._cleanup.done()
            )

    async def run_read(self, operation: Callable[[], _Result]) -> _Result:
        """Use shared request threads without waiting for a worker slot."""
        receipt: concurrent.futures.Future[None] = concurrent.futures.Future()
        with self._state_lock:
            if self.closed:
                raise ProjectionCoordinatorClosed()
            if len(self._reads) >= self.worker_count:
                raise ProjectionBackpressure()
            self._reads.add(receipt)

        def finish(_):
            with self._state_lock:
                self._reads.remove(receipt)

        def read():
            if not receipt.set_running_or_notify_cancel():
                raise ProjectionCoordinatorClosed()
            try:
                return operation()
            finally:
                receipt.set_result(None)

        receipt.add_done_callback(finish)
        try:
            # The caller can leave immediately. The receipt owns the slot until the read exits.
            return await anyio.to_thread.run_sync(
                read, limiter=self._read_capacity, abandon_on_cancel=True
            )
        finally:
            # Cancellation cannot release storage underneath a running read.
            receipt.cancel()

    def attach_report_maintenance(self, maintenance) -> None:
        self._reports.attach(maintenance)

    @property
    def report_pending(self) -> int:
        return self._reports.pending()

    def request_report_maintenance(self, creator_account_id: str) -> None:
        self._reports.request(asyncio.get_running_loop(), creator_account_id)

    def post_report_maintenance(self, loop, account) -> None:
        self._reports.request(loop, account, posted=True)

    async def reconcile_reports(self) -> None:
        self._reports.request(asyncio.get_running_loop(), None)

    async def start(self) -> None:
        if self.closed:
            raise ProjectionCoordinatorClosed()
        self._reports.start(asyncio.get_running_loop(), self.reconciliation_interval)

    def stop(self):
        """Reject new reads and stop maintenance before joining the other owners."""
        with then_look_again(), self._state_lock:
            if self.closed:
                return
            self._closed.set()
            self._reports.clear()
            self._closing_calls = self._reports.executor.begin_shutdown() + tuple(self._reads)

    def _finish_storage(self, receipt):
        try:
            self._reports.executor.join()
            self.rows.projections.close()
            with self._state_lock:
                self._storage_closed = True
        except Exception:
            receipt.set_result(False)
        else:
            receipt.set_result(True)

    def _advance_close(self, loop=None):
        with self._state_lock:
            if self._cleanup is not None:
                if not self._cleanup.done():
                    return None
                succeeded = self._cleanup.result()
                self._cleanup = None
                if not succeeded:
                    return False
            if self._storage_closed:
                return True
            if any(not f.done() for f in self._closing_calls):
                return None
            # This receipt survives cancellation of an individual close caller.
            self._cleanup = receipt = concurrent.futures.Future()
        if loop is not None:
            try:
                loop.run_in_executor(None, self._finish_storage, receipt)
            except RuntimeError:
                receipt.set_result(False)
            return None
        self._finish_storage(receipt)
        return self._advance_close()

    async def close(self, *, timeout: float = 5.0) -> bool:
        """Seal both lanes immediately and retain unfinished cleanup for a later join."""
        if timeout < 0:
            raise ValueError("timeout must be non-negative")
        deadline = time.monotonic() + timeout
        self.stop()
        loop = asyncio.get_running_loop()
        while True:
            result = self._advance_close(loop)
            remaining = deadline - time.monotonic()
            if result is not None or remaining <= 0:
                return result is True and remaining >= 0
            await asyncio.sleep(min(.001, remaining))

    def abort(self) -> bool:
        """Synchronous reset may only discard a fully drained owner."""
        self.stop()
        return self._advance_close() is True
