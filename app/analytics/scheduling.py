"""Bounded coordination for post-canonical analytics projection work."""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import logging
import secrets
import threading
import time
from collections import OrderedDict, deque
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from typing import Callable, Literal, TypeVar, cast
from uuid import uuid4

import anyio

from app.core.readiness import then_look_again
from app.analytics.errors import (
    AnalyticsError,
    ProjectionBackpressure,
    ProjectionBuildCancelled,
    ProjectionCoordinatorClosed,
    ProjectionStorageUnavailable,
)
from app.analytics.historical_derivation import ROLL_LEAD, projection_boundary
from app.analytics.ownership import capability_digest
from app.analytics.pipeline import (
    AnalyticsPipeline,
    ProjectionCandidate,
    ProjectionCutChanged,
)
from app.canonical.read_models import AccountReadModel
from app.models.analytics import AvailabilityStatus
from app.security.runtime_policy import RuntimeAuthorizationDenied


_Result = TypeVar("_Result")
LOGGER = logging.getLogger(__name__)
REPORT_SPACING_SECONDS = 3.0
_RebuildScope = Callable[[], AbstractContextManager]


@dataclass(frozen=True, slots=True)
class ProjectionScheduleState:
    availability: AvailabilityStatus
    requested_revision: int | None = None
    attempted_revision: int | None = None
    reason_code: str | None = None


class _CancellationToken:
    def __init__(self) -> None:
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def yield_to_reader(self) -> bool:
        return self._cancelled.wait(0.010)


@dataclass(slots=True)
class _AccountWork:
    requested_revision: int
    force_requested: int = 0
    refresh_revision: int | None = None
    attempted_revision: int | None = None
    cancellation: _CancellationToken | None = None
    rebuild_scope: _RebuildScope | None = None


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
    """Coalesce revisions through a bounded, fixed-concurrency coordinator."""

    def __init__(
        self,
        pipeline: AnalyticsPipeline,
        *,
        worker_count: int = 2,
        queue_capacity: int = 64,
        failure_state_capacity: int | None = None,
        reconciliation_interval: float = 0,
    ) -> None:
        if worker_count <= 0:
            raise ValueError("worker_count must be positive")
        if queue_capacity <= 0:
            raise ValueError("queue_capacity must be positive")
        if not 0 <= reconciliation_interval <= 3600:
            raise ValueError("reconciliation_interval_invalid")
        self.reconciliation_interval = reconciliation_interval
        self._reconciliation_task = None
        self.pipeline = pipeline
        self.worker_count = worker_count
        self.queue_capacity = queue_capacity
        self.failure_state_capacity = (
            failure_state_capacity
            if failure_state_capacity is not None
            else worker_count + queue_capacity
        )
        if self.failure_state_capacity <= 0:
            raise ValueError("failure_state_capacity must be positive")

        self._pending: deque[str] = deque()
        self._work: dict[str, _AccountWork] = {}
        self._failures: OrderedDict[str, ProjectionScheduleState] = OrderedDict()
        self._available: OrderedDict[str, int] = OrderedDict()
        self._workers: set[asyncio.Task[None]] = set()
        self._state_lock = threading.RLock()
        self._publication_locks_guard = threading.RLock()
        self._publication_locks: dict[str, tuple[threading.Lock, int]] = {}
        self._publication_closed = threading.Event()
        self._active_publications = 0
        self._scheduler_owner_id = str(uuid4())
        self._publication_capability = secrets.token_hex(32)
        self._publication_epoch: str | None = None
        self._publication_epoch_storage_serial = -1
        self._replaced_epochs: list[str] = []
        self._projection_storage_failure_serial = 0
        self._epoch_lock = asyncio.Lock()
        self._opening_epoch = None
        self._recovery_requests: dict[str, int] = {}
        self._checking_recovery: str | None = None
        self._recovery_task: asyncio.Task[None] | None = None
        self._discovery_pending = False
        self._active_reconciliations = 0
        self._reconciliation_failed = False
        self._closing_calls = ()
        self._reads: set[concurrent.futures.Future[None]] = set()
        self._read_capacity = anyio.CapacityLimiter(worker_count)
        self._active_questions = 0
        self._closing_tasks = ()
        self._closing_epoch = None
        self._cleanup = None
        self._storage_closed = False
        self._reports = _ReportQueue(self._state_lock, self._publication_closed, f"analytics-report-{id(self):x}")
        self._thread_name_prefix = f"analytics-projection-{id(self):x}"
        self._executor = _OwnedBoundedExecutor(
            max_workers=worker_count,
            max_tasks=worker_count + queue_capacity,
            thread_name_prefix=self._thread_name_prefix,
        )
        self._state_checks = _OwnedBoundedExecutor(
            max_workers=worker_count,
            max_tasks=worker_count + queue_capacity,
            thread_name_prefix=f"analytics-state-{id(self):x}",
        )
        self.pipeline.set_projection_failure_callback(
            self._projection_storage_failed
        )
        pending = getattr(pipeline, '_pending_questions', None)
        if pending is not None:
            pending.register(self._pending_question_state)

    @property
    def _builds(self) -> bool:
        """Not while the analysis rows answer. Reads and report maintenance still run here then."""
        return self.pipeline.message_analysis is None

    def _pending_question_state(self, account):
        """A refusal hint bound to the currently owned attempt, not a ready result."""
        with self._state_lock:
            work = self._work.get(account)
            if (self._publication_closed.is_set()
                    or self._publication_epoch is None or work is None
                    or work.attempted_revision is None or work.cancellation is None
                    or work.cancellation.cancelled()):
                return None
            # A same-revision refresh can use the normal verified reader.
            if not work.force_requested and work.refresh_revision == work.attempted_revision:
                return None
            return self._scheduler_owner_id, self._publication_epoch, work.attempted_revision


    @property
    def closed(self) -> bool:
        with self._state_lock:
            return self._publication_closed.is_set()

    @property
    def retained_account_count(self) -> int:
        """Expose the bounded coordinator footprint for deterministic tests."""

        with self._state_lock:
            return len(self._work) + len(self._failures)

    @property
    def pending_worker_count(self) -> int:
        with self._state_lock:
            return sum(not task.done() for task in self._workers)

    @property
    def executor_thread_count(self) -> int:
        return sum(
            thread.is_alive() and thread.name.startswith(self._thread_name_prefix)
            for thread in threading.enumerate()
        )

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

    def check_state(self, operation: Callable[[], _Result]) -> asyncio.Future[_Result]:
        """Start a state check without a request slot. Closing waits for its worker."""
        return asyncio.wrap_future(self._submit_owned(operation, self._state_checks))

    def _submit_owned(
        self, callable_: Callable[[], _Result], executor: _OwnedBoundedExecutor | None = None,
    ) -> concurrent.futures.Future[_Result]:
        with self._state_lock:
            executor = executor or self._executor
            if self._publication_closed.is_set():
                raise ProjectionCoordinatorClosed()
            try:
                return executor.submit(callable_)
            except _ExecutorSaturated as error:
                raise ProjectionBackpressure() from error

    async def _run_owned(self, callable_: Callable[[], _Result]) -> _Result:
        return await asyncio.wrap_future(self._submit_owned(callable_))

    async def run_read(self, operation: Callable[[], _Result]) -> _Result:
        """Use shared request threads without waiting for a worker slot."""
        receipt: concurrent.futures.Future[None] = concurrent.futures.Future()
        with self._state_lock:
            if self._publication_closed.is_set():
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
            return await anyio.to_thread.run_sync(read, limiter=self._read_capacity)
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

    async def canonical_account(self, creator_account_id: str) -> AccountReadModel:
        """Read canonical state without blocking the event-loop thread."""

        return await self.run_read(
            functools.partial(self.pipeline.canonical_account, creator_account_id)
        )

    async def active_projection(
        self, creator_account_id: str, account: AccountReadModel
    ):
        """Read a witness-bound projection without blocking the event loop."""

        return await self.run_read(
            functools.partial(
                self.pipeline.active_projection,
                creator_account_id,
                account,
            )
        )

    @contextmanager
    def _account_publication(self, creator_account_id: str):
        with self._publication_locks_guard:
            current = self._publication_locks.get(creator_account_id)
            lock, users = current if current is not None else (threading.Lock(), 0)
            self._publication_locks[creator_account_id] = (lock, users + 1)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._publication_locks_guard:
                current = self._publication_locks.get(creator_account_id)
                if current is not None and current[0] is lock:
                    remaining = current[1] - 1
                    if remaining:
                        self._publication_locks[creator_account_id] = (
                            lock,
                            remaining,
                        )
                    else:
                        self._publication_locks.pop(creator_account_id, None)

    def _publish_for_attempt(self, candidate: ProjectionCandidate, rebuild_scope: _RebuildScope | None) -> None:
        with rebuild_scope() if rebuild_scope else nullcontext():
            self._publish_if_open(candidate)

    def _publish_if_open(self, candidate: ProjectionCandidate) -> None:
        with self._account_publication(candidate.creator_account_id):
            with self._state_lock:
                if self._publication_closed.is_set():
                    raise ProjectionCoordinatorClosed()
                if candidate.publication_epoch != self._publication_epoch:
                    # Only a storage failure replaces the epoch of an open scheduler.
                    raise ProjectionStorageUnavailable()
                self._active_publications += 1
            try:
                candidate = replace(candidate, publication_cancelled=self._publication_closed.is_set)
                result = self.pipeline.publish_candidate(candidate)
            finally:
                with self._state_lock:
                    self._active_publications -= 1

    def _release_replaced_epochs(self):
        while self._replaced_epochs:
            epoch, activation = self._replaced_epochs.pop(), self.pipeline.projections.activation
            # The connection must close even when the revocation fails.
            with suppress(Exception):
                activation.revoke_publication_epoch(
                    epoch, self._scheduler_owner_id, capability_digest(self._publication_capability))
            activation.release_publication_epoch_fence(epoch)

    def _open_epoch(self, storage_serial):
        self._release_replaced_epochs()
        opened = self.pipeline.open_publication_epoch(
            self._scheduler_owner_id, self._publication_capability, retain_fence_connection=True,
        )
        # The awaiting coroutine can be cancelled while the open is in flight.
        with self._state_lock:
            if self._publication_closed.is_set():
                self._closing_epoch = opened
            elif storage_serial == self._projection_storage_failure_serial:
                self._publication_epoch = opened
                self._publication_epoch_storage_serial = storage_serial
            else:
                self._replaced_epochs.append(opened)

    async def _ensure_publication_epoch(self) -> str:
        async with self._epoch_lock:
            while True:
                with self._state_lock:
                    if self._publication_closed.is_set():
                        raise ProjectionCoordinatorClosed()
                    serial = self._projection_storage_failure_serial
                    if self._publication_epoch is not None and self._publication_epoch_storage_serial == serial:
                        return self._publication_epoch
                    if self._opening_epoch is None or self._opening_epoch.done():
                        self._opening_epoch = self._submit_owned(functools.partial(self._open_epoch, serial))
                await asyncio.wrap_future(self._opening_epoch)

    async def _ensure_projection_storage(self) -> None:
        if not self.pipeline.projection_storage_requires_recovery():
            return
        await self._run_owned(self.pipeline.ensure_projection_storage)

    def _projection_storage_failed(self, creator_account_id: str | None) -> None:
        with self._state_lock:
            self._projection_storage_failure_serial += 1
            if self._publication_epoch is not None:
                self._replaced_epochs.append(self._publication_epoch)
            self._publication_epoch = None
            self._publication_epoch_storage_serial = -1
            if creator_account_id is None:
                self._available.clear()
            else:
                self._available.pop(creator_account_id, None)

    async def request_recovery(
        self, creator_account_id: str, canonical_revision: int, *, unless_covered: bool = False
    ) -> None:
        """Queue one coalesced scheduler-owned repair/rebuild and return."""

        if not self._builds:
            return
        with then_look_again(), self._state_lock:
            if self._publication_closed.is_set():
                return
            if unless_covered:
                work = self._work.get(creator_account_id)
                if canonical_revision <= max(
                    work.requested_revision if work is not None else -1,
                    self._recovery_requests.get(creator_account_id, -1),
                ):
                    return
            self._available.pop(creator_account_id, None)
            self._failures.pop(creator_account_id, None)
            self._recovery_requests[creator_account_id] = max(
                canonical_revision,
                self._recovery_requests.get(creator_account_id, canonical_revision),
            )
            task = self._recovery_task
            if task is not None and not task.done():
                return
            loop = asyncio.get_running_loop()
            self._recovery_task = loop.create_task(
                self._recovery_worker(),
                name="analytics-projection-recovery",
            )

    async def _recovery_worker(self) -> None:
        delay, ended = 0.05, set()
        while True:
            with self._state_lock:
                if self._publication_closed.is_set():
                    self._recovery_requests.clear()
                    return
                accounts = list(self._recovery_requests)
                if not accounts:
                    # A request from now on starts another worker.
                    self._recovery_task = None
                    return
            try:
                await self._ensure_projection_storage()
                await self._ensure_publication_epoch()
            except (ProjectionStorageUnavailable, ProjectionBackpressure):
                await asyncio.sleep(delay)
                delay = min(delay * 2, 2.0)
                continue
            except ProjectionCoordinatorClosed:
                return
            except Exception:
                LOGGER.warning("analytics_scheduler_event reason_code=analytics_projection_recovery_failed")
                with then_look_again(), self._state_lock:
                    for account_id, revision in self._recovery_requests.items():
                        self._record_failure_locked(account_id, revision, revision, "analytics_projection_failed")
                    self._recovery_requests.clear()
                continue
            for account_id in accounts:
                with then_look_again(), self._state_lock:
                    if self._publication_closed.is_set():
                        return
                    revision = self._recovery_requests.pop(account_id)
                    # An earlier result does not answer this request.
                    self._available.pop(account_id, None)
                    self._checking_recovery = account_id
                try:
                    try:
                        current = await self._projection_is_current(account_id, revision, recovery=True)
                    except (ProjectionBackpressure, ProjectionCoordinatorClosed):
                        raise
                    except ProjectionBuildCancelled:
                        # Check the newer request, unless an earlier check ended too and
                        # no build was admitted since. Steady requests cannot hold it off.
                        with self._state_lock:
                            if account_id in self._recovery_requests and account_id not in ended:
                                ended.add(account_id)
                                continue
                        current = False
                    except Exception:
                        current = False
                    if current:
                        with self._state_lock:
                            self._record_available_locked(account_id, revision)
                    else:
                        await self.schedule(account_id, revision, retry_failed=True)
                    ended.discard(account_id)
                except ProjectionCoordinatorClosed:
                    return
                except ProjectionBackpressure:
                    with self._state_lock:
                        self._recovery_requests[account_id] = max(
                            revision,
                            self._recovery_requests.get(account_id, revision),
                        )
                    await asyncio.sleep(delay)
                finally:
                    with then_look_again(), self._state_lock:
                        self._checking_recovery = None
            delay = 0.05

    async def canonical_revision(self, creator_account_id: str) -> int:
        read = getattr(self.pipeline.source, "account_revision", None)
        if callable(read):
            revision = await self._run_owned(functools.partial(read, creator_account_id))
            if revision is None:
                from app.analytics.errors import CanonicalAccountNotFound
                raise CanonicalAccountNotFound()
            return revision
        return (await self.canonical_account(creator_account_id)).view_revision

    async def start(self, *, recover: bool = True, defer_rebuild: bool = False) -> None:
        """Schedule every canonical account that lacks a current projection."""

        with self._state_lock:
            if self._publication_closed.is_set():
                raise ProjectionCoordinatorClosed()
        if not recover:
            await self._ensure_projection_storage()
            await self._ensure_publication_epoch()
            return
        if defer_rebuild:
            await self._ensure_projection_storage()
            await self._ensure_publication_epoch()
        if (self.reconciliation_interval or defer_rebuild) and (
            self._reconciliation_task is None or self._reconciliation_task.done()
        ):
            if defer_rebuild:
                with then_look_again(), self._state_lock:
                    self._discovery_pending = True
            self._reconciliation_task = asyncio.create_task(self._reconcile_periodically(immediate=defer_rebuild),
                name="analytics-canonical-reconciliation")
        if not defer_rebuild:
            await self._ensure_projection_storage()
        self._reports.start(asyncio.get_running_loop(), self.reconciliation_interval)
        if not defer_rebuild:
            await self.reconcile_once()

    async def _reconcile_periodically(self, *, immediate: bool = False) -> None:
        delay = 0 if immediate else self.reconciliation_interval
        while not self.closed:
            if delay:
                now = self.pipeline._retention_clock()
                until_roll = (projection_boundary(now) - ROLL_LEAD - now).total_seconds()
                await asyncio.sleep(min(delay, until_roll))
            try:
                await self.reconcile_once()
                await self._run_owned(self.pipeline.passive_projection_checkpoint)
            except Exception:
                # Currentness is checked on every read; the next wake retries repair.
                pass
            delay = self.reconciliation_interval
            if not delay:
                return

    async def reconcile_once(self) -> None:
        """Recover missed notifications and expired projections through normal admission."""

        if self.closed:
            return
        with then_look_again(), self._state_lock:
            self._active_reconciliations += 1
        try:
            await self._reconcile_accounts()
        except ProjectionCoordinatorClosed:
            return
        except Exception:
            with self._state_lock:
                self._reconciliation_failed = True
            LOGGER.warning("analytics_scheduler_event reason_code=analytics_projection_reconciliation_failed")
            raise
        else:
            with self._state_lock:
                self._reconciliation_failed = False
        finally:
            with then_look_again(), self._state_lock:
                self._active_reconciliations -= 1
                self._discovery_pending = False

    async def _reconcile_accounts(self) -> None:
        await self._ensure_projection_storage()
        await self._ensure_publication_epoch()
        if not self._builds:
            return
        projections = getattr(self.pipeline, "projections", None)
        reconcile = getattr(projections, "reconcile_retention", None)
        if callable(reconcile):
            await self._run_owned(reconcile)
        revisions = await self._run_owned(self.pipeline.source.account_revisions)
        for creator_account_id, revision in revisions:
            while not self.closed:
                try:
                    current = await self._projection_is_current(creator_account_id, revision)
                    break
                except ProjectionBackpressure:
                    await asyncio.sleep(0.001)
                except ProjectionCoordinatorClosed:
                    raise
                except ProjectionBuildCancelled:
                    # Other work has this account. A check under way may have read it
                    # before this revision or before the cleanup above.
                    await self.request_recovery(creator_account_id, revision, unless_covered=True)
                    current = None
                    break
                except Exception:
                    current = False
                    break
            else:
                return
            if current is None:
                continue
            if current:
                # This check can be what the saved Summary waits for, and the other accounts take their time.
                with then_look_again(), self._state_lock:
                    self._record_available_locked(creator_account_id, revision)
                continue
            with self._state_lock:
                previous = self._available.pop(creator_account_id, None)
            while not self.closed:
                try:
                    await self.schedule(
                        creator_account_id,
                        revision,
                        retry_failed=True,
                        refresh_revision=previous,
                    )
                    break
                except ProjectionBackpressure:
                    # Startup recovery owns exactly one bounded waiter and retries
                    # only after admitted work has had an opportunity to finish.
                    await asyncio.sleep(0.001)

    async def schedule(
        self,
        creator_account_id: str,
        canonical_revision: int,
        *,
        retry_failed: bool = False,
        refresh_revision: int | None = None,
        force: bool = False,
        rebuild_scope: _RebuildScope | None = None,
    ) -> None:
        """Admit immediately, coalesce an account, or reject with backpressure."""

        if canonical_revision < 0:
            raise ValueError("canonical_revision must be non-negative")
        if rebuild_scope is not None and not force:
            raise ValueError("creator admission requires an explicit rebuild")
        if not self._builds:
            return
        with self._state_lock:
            if self._publication_closed.is_set():
                raise ProjectionCoordinatorClosed()
            existing = self._work.get(creator_account_id)
            if existing is not None:
                existing.force_requested += int(force)
                if force:
                    existing.rebuild_scope = rebuild_scope
                existing.requested_revision = max(
                    existing.requested_revision,
                    canonical_revision,
                )
                return
            failure = self._failures.get(creator_account_id)
            if (
                failure is not None
                and failure.attempted_revision == canonical_revision
                and not retry_failed
                and not force
            ):
                return
            available = self._available.get(creator_account_id)
            if not force and available is not None and available >= canonical_revision:
                return
        loop = asyncio.get_running_loop()
        with then_look_again(), self._state_lock:
            if self._publication_closed.is_set():
                raise ProjectionCoordinatorClosed()
            existing = self._work.get(creator_account_id)
            if existing is not None:
                existing.force_requested += int(force)
                if force:
                    existing.rebuild_scope = rebuild_scope
                existing.requested_revision = max(
                    existing.requested_revision,
                    canonical_revision,
                )
                return
            failure = self._failures.get(creator_account_id)
            if (
                failure is not None
                and failure.attempted_revision == canonical_revision
                and not retry_failed
                and not force
            ):
                return
            if len(self._pending) >= self.queue_capacity:
                raise ProjectionBackpressure()
            self._failures.pop(creator_account_id, None)
            self._available.pop(creator_account_id, None)
            self._work[creator_account_id] = _AccountWork(
                requested_revision=canonical_revision, force_requested=int(force),
                rebuild_scope=rebuild_scope, refresh_revision=refresh_revision,
            )
            self._pending.append(creator_account_id)
            self._launch_workers_locked(loop)

    @contextmanager
    def question_read(self):
        with self._state_lock:
            self._active_questions += 1
        try:
            yield
        finally:
            with self._state_lock:
                self._active_questions -= 1

    def _reconciliation_cancelled(self, account, revision, recovery=False):
        # A newer request needs this account's lock. An obsolete probe cannot
        # establish currentness and must leave publication to the queued build.
        # A periodic check also gives way to any recovery request, and the check
        # that the recovery runs itself gives way to a request for a newer revision.
        with self._state_lock:
            work = self._work.get(account)
            requested = self._recovery_requests.get(account, -1)
            if requested > revision or (work is not None and work.requested_revision > revision):
                return True
            if not recovery and (requested >= 0 or account == self._checking_recovery):
                return True
            active = self._active_questions
        # Give the bounded question time to run between verification steps.
        # Each step still runs, even under continuous demand. Shutdown wakes the wait.
        if active:
            return self._publication_closed.wait(0.001)
        return self._publication_closed.is_set()

    async def _projection_is_current(
        self,
        creator_account_id: str,
        canonical_revision: int,
        *,
        recovery: bool = False,
    ) -> bool:
        with self._state_lock:
            if creator_account_id in self._work:
                return False
        return await self._run_owned(
            functools.partial(
                self.pipeline.prepare_questions,
                creator_account_id,
                canonical_revision,
                cancellation_check=functools.partial(
                    self._reconciliation_cancelled, creator_account_id, canonical_revision, recovery,
                ),
            )
        )

    def _record_available_locked(
        self, creator_account_id: str, revision: int
    ) -> None:
        failure = self._failures.get(creator_account_id)
        if failure is not None and failure.requested_revision > revision:
            return
        self._failures.pop(creator_account_id, None)
        self._available[creator_account_id] = revision
        self._available.move_to_end(creator_account_id)
        while len(self._available) > self.failure_state_capacity:
            self._available.popitem(last=False)

    def _record_failure_locked(
        self, creator_account_id: str, requested_revision: int, attempted_revision: int, reason_code: str
    ) -> None:
        self._failures[creator_account_id] = ProjectionScheduleState(
            availability=AvailabilityStatus.ERROR,
            requested_revision=requested_revision,
            attempted_revision=attempted_revision,
            reason_code=reason_code,
        )
        self._failures.move_to_end(creator_account_id)
        while len(self._failures) > self.failure_state_capacity:
            self._failures.popitem(last=False)

    def _launch_workers_locked(
        self,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._workers = {task for task in self._workers if not task.done()}
        launch_count = min(
            self.worker_count - len(self._workers),
            len(self._pending),
        )
        for _ in range(launch_count):
            task = loop.create_task(
                self._worker(),
                name="analytics-projection-worker",
            )
            self._workers.add(task)
            task.add_done_callback(self._worker_finished)

    def _worker_finished(self, task: asyncio.Task[None]) -> None:
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass
        with self._state_lock:
            self._workers.discard(task)
            if not self._publication_closed.is_set() and self._pending:
                try:
                    loop = task.get_loop()
                    if not loop.is_running():
                        return
                except RuntimeError:
                    return
                self._launch_workers_locked(loop)

    async def _worker(self) -> None:
        while True:
            with self._state_lock:
                if self._publication_closed.is_set() or not self._pending:
                    return
                creator_account_id = self._pending.popleft()
                work = self._work.get(creator_account_id)
            if work is None:
                continue
            await self._drain_account(creator_account_id, work)

    def _remove_work(self, creator_account_id: str, work: _AccountWork) -> None:
        with then_look_again(), self._state_lock:
            if self._work.get(creator_account_id) is work:
                self._work.pop(creator_account_id, None)

    def _build_observed(self, account, revision, force, epoch, token, rebuild_scope=None):
        from app.core.lifecycle_receipts import emit

        attempt = uuid4().hex
        fields = dict(account_id=account, canonical_revision=revision,
                      attempt_id=attempt, full_rebuild=bool(force))
        emit("build_started", **fields)
        resume = 0.0

        def cancelled():
            nonlocal resume
            if token.cancelled():
                return True
            # Share the interpreter at existing checkpoints. Keep a slice of
            # uninterrupted work even when requests arrive continuously.
            if (self._reads or self._active_questions) and time.monotonic() >= resume:
                stopped = token.yield_to_reader()
                resume = time.monotonic() + 0.005
                return stopped
            return False

        try:
            with rebuild_scope() if rebuild_scope else nullcontext():
                candidate = self.pipeline.build_candidate(
                    account, publication_epoch=epoch, cancellation_check=cancelled,
                    **({"force": True, "full_rebuild": True} if force else {}),
                )
        except ProjectionBuildCancelled:
            emit("build_cancelled", **fields)
            raise
        fields["canonical_revision"] = candidate.source_revision
        emit("build_completed", generation_id=candidate.staged_generation_id, **fields)
        return candidate

    async def _drain_account(
        self,
        creator_account_id: str,
        work: _AccountWork,
    ) -> None:
        retried_cut = False
        while True:
            cut_changed = False
            with then_look_again(), self._state_lock:
                if self._publication_closed.is_set() or self._work.get(creator_account_id) is not work:
                    self._work.pop(creator_account_id, None)
                    return
                attempted_revision = work.requested_revision
                force_attempted = work.force_requested
                rebuild_scope, work.rebuild_scope = work.rebuild_scope, None
                work.attempted_revision = attempted_revision
                token = _CancellationToken()
                work.cancellation = token

            candidate: ProjectionCandidate | None = None
            try:
                await self._ensure_projection_storage()
                publication_epoch = await self._ensure_publication_epoch()
                candidate = await self._run_owned(
                    functools.partial(
                        self._build_observed, creator_account_id, attempted_revision,
                        force_attempted, publication_epoch, token, rebuild_scope,
                    )
                )
            except asyncio.CancelledError:
                token.cancel()
                self._remove_work(creator_account_id, work)
                raise
            except ProjectionBuildCancelled:
                reason_code = "analytics_projection_cancelled"
            except RuntimeAuthorizationDenied:
                reason_code = "analytics_projection_failed" if force_attempted else "analytics_projection_not_admitted"
            except AnalyticsError as error:
                reason_code = error.code
            except Exception:
                reason_code = "analytics_projection_failed"
            else:
                reason_code = None

            published = False
            if candidate is not None and reason_code is None:
                with self._state_lock:
                    eligible = (
                        not self._publication_closed.is_set()
                        and self._work.get(creator_account_id) is work
                    )
                if eligible:
                    try:
                        await self._run_owned(
                            functools.partial(self._publish_for_attempt, candidate, rebuild_scope)
                        )
                        published = True
                    except ProjectionCutChanged as error:
                        cut_changed = True
                        reason_code = error.code
                    except AnalyticsError as error:
                        reason_code = error.code
                    except Exception:
                        reason_code = "analytics_projection_failed"

            if candidate is not None and not published:
                try:
                    await self._run_owned(
                        functools.partial(self.pipeline.discard_candidate, candidate)
                    )
                except ProjectionStorageUnavailable as error:
                    reason_code = error.code
                except Exception:
                    # A failed cleanup must not end the worker. Expired leases make
                    # abandoned inactive work reclaimable on the next startup; it
                    # is never externally visible.
                    pass

            with then_look_again(), self._state_lock:
                work.cancellation = None
                if self._publication_closed.is_set() or self._work.get(creator_account_id) is not work:
                    self._work.pop(creator_account_id, None)
                    return
                if (
                    reason_code is None
                    and published
                    and candidate is not None
                    and candidate.source_revision >= work.requested_revision
                    and force_attempted == work.force_requested
                ):
                    self._work.pop(creator_account_id, None)
                    self._record_available_locked(
                        creator_account_id, candidate.source_revision
                    )
                    from app.core.lifecycle_receipts import emit
                    emit("scheduler_drained", account_id=creator_account_id,
                         canonical_revision=candidate.source_revision,
                         generation_id=candidate.staged_generation_id,
                         pending_accounts=len(self._work),
                         recovery_requests=len(self._recovery_requests),
                         active_publications=self._active_publications)
                    return
                if work.requested_revision > attempted_revision or work.force_requested > force_attempted:
                    continue
                if cut_changed and not retried_cut and reason_code == ProjectionCutChanged.code:
                    retried_cut = True
                    work.rebuild_scope = rebuild_scope
                    continue
                self._work.pop(creator_account_id, None)
                self._record_failure_locked(
                    creator_account_id, work.requested_revision, attempted_revision,
                    reason_code or "analytics_projection_incomplete",
                )
                return

    def startup_readiness(self, account: str) -> Literal["starting", "ready", "unavailable"]:
        """Report global pending work and the account's result without storage I/O."""
        with self._state_lock:
            if self._publication_closed.is_set():
                return "unavailable"
            if (
                self._discovery_pending
                or self._active_reconciliations
                or self._work
                or self._recovery_requests
                or self._checking_recovery is not None
            ):
                return "starting"
            # Admission for new analysis does not gate access to saved data.
            failure = self._failures.get(account)
            if self._reconciliation_failed or (failure and failure.reason_code != "analytics_projection_not_admitted"):
                return "unavailable"
            return "ready"

    def state(
        self,
        creator_account_id: str,
        *,
        canonical_revision: int | None = None,
    ) -> ProjectionScheduleState:
        """Return cached coordinator/active state without canonical I/O."""

        with self._state_lock:
            work = self._work.get(creator_account_id)
            if work is not None:
                return ProjectionScheduleState(
                    availability=AvailabilityStatus.BUILDING,
                    requested_revision=work.requested_revision,
                    attempted_revision=work.attempted_revision,
                )
            failure = self._failures.get(creator_account_id)
            if failure is not None:
                return failure
            available_revision = self._available.get(creator_account_id)
            if available_revision is not None and (
                canonical_revision is None
                or available_revision >= canonical_revision
            ):
                return ProjectionScheduleState(
                    AvailabilityStatus.AVAILABLE,
                    requested_revision=available_revision,
                    attempted_revision=available_revision,
                )
        return ProjectionScheduleState(AvailabilityStatus.UNAVAILABLE)

    async def wait(self, creator_account_id: str) -> ProjectionScheduleState:
        """Test/job seam for awaiting already-scheduled work across event loops."""

        while True:
            with self._state_lock:
                active = creator_account_id in self._work
            if not active:
                return self.state(creator_account_id)
            await asyncio.sleep(0.001)

    @staticmethod
    def _cancel_task(task: asyncio.Task[None]) -> None:
        if task.done():
            return
        loop = task.get_loop()
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if loop is current_loop:
            task.cancel()
        elif loop.is_running():
            loop.call_soon_threadsafe(task.cancel)

    def _seal(self):
        with then_look_again(), self._state_lock:
            if self._publication_closed.is_set():
                return
            self._publication_closed.set()
            self._closing_epoch, self._publication_epoch = self._publication_epoch, None
            self._publication_epoch_storage_serial = -1
            for work in self._work.values():
                if work.cancellation is not None:
                    work.cancellation.cancel()
            self._pending.clear()
            self._work.clear()
            self._failures.clear()
            self._available.clear()
            self._recovery_requests.clear()
            self._reports.clear()
            self._closing_calls = (
                self._reports.executor.begin_shutdown() + self._executor.begin_shutdown()
                + self._state_checks.begin_shutdown() + tuple(self._reads)
            )
            self._closing_tasks = tuple(t for t in (
                *self._workers, self._recovery_task, self._reconciliation_task,
            ) if t is not None)
        for task in self._closing_tasks:
            self._cancel_task(task)

    def _finish_storage(self, receipt):
        # Revoke while an old publisher is still running. Join before releasing storage.
        try:
            with self._state_lock:
                epoch = self._closing_epoch
            if epoch is not None:
                self.pipeline.fence_publication_epoch(epoch)
                for attempt in range(2):
                    try:
                        self.pipeline.revoke_publication_epoch(
                            epoch, self._scheduler_owner_id, self._publication_capability,
                        )
                        break
                    except Exception:
                        if attempt:
                            raise
                with self._state_lock:
                    self._closing_epoch = None
            if all(f.done() for f in self._closing_calls):
                self._reports.executor.join()
                self._executor.join()
                self._state_checks.join()
                self._release_replaced_epochs()
                with self._state_lock:
                    can_close = self._closing_epoch is None
                if can_close:
                    self.pipeline.close_projection_storage()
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
                return True if all(t.done() for t in self._closing_tasks) else None
            if self._closing_epoch is None and any(not f.done() for f in self._closing_calls):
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
        self._seal()
        loop = asyncio.get_running_loop()
        while True:
            result = self._advance_close(loop)
            remaining = deadline - time.monotonic()
            if result is not None or remaining <= 0:
                return result is True and remaining >= 0
            await asyncio.sleep(min(.001, remaining))

    def abort(self) -> bool:
        """Synchronous reset may only discard a fully drained owner."""
        self._seal()
        if any(not call.done() for call in self._closing_calls):
            # A live worker can hold the lifecycle lock needed by revocation.
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return False
            self._advance_close(loop)
            return False
        return self._advance_close() is True
