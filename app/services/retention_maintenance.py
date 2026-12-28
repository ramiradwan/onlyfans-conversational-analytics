"""Runtime enforcement for bounded canonical and managed-recovery retention."""
from __future__ import annotations

import asyncio
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Callable, Iterable, Literal

from app.core.config import settings
from app.core.readiness import erasure_due, look_again
from app.persistence.database import CanonicalSQLite
from app.persistence.managed_recovery import (
    migration_backups_dir,
    prune_managed_recovery_files,
    remove_set_aside_stores,
)
from app.persistence.retention import CreatorVaultRetention, utc_now
from app.persistence.store_writer import WriterClosed


LOGGER = logging.getLogger(__name__)
DEFAULT_MAINTENANCE_INTERVAL_SECONDS = 60.0
FIRST_SWEEP_RETRY_SECONDS = 5.0
MINIMUM_ERASURE_REST_SECONDS = 0.25
# Reserve time for change finalization and commit, which run after the group budget.
SWEEP_TRANSACTION_SECONDS = 0.5
SWEEP_REST_SECONDS = 0.15
STARTUP_DELETION_PASSES = 2


@dataclass(frozen=True, slots=True)
class RetentionMaintenanceResult:
    accounts_checked: int
    expired_message_count: int
    removed_recovery_file_count: int
    failed_account_count: int


class FirstSweep:
    """The state of the first sweep that is complete for every account."""

    state: Literal["starting", "ready", "unavailable"] = "starting"


class RetentionMaintenance:
    """Apply time-based lifecycle rules without waiting for another user action."""

    def __init__(
        self,
        database: CanonicalSQLite,
        *,
        managed_recovery_roots: Iterable[str | Path] = (),
        clock: Callable[[], datetime] = utc_now,
        on_source_change: Callable[[str], None] | None = None,
        transaction_seconds: float = math.inf,
        stopping: Event | None = None,
    ) -> None:
        self.database = database
        self._managed_recovery_roots = tuple(
            Path(os.path.abspath(os.fspath(root))) for root in managed_recovery_roots
        )
        self._clock = clock
        self._on_source_change = on_source_change
        self._transaction_seconds = transaction_seconds
        self._stopping = stopping or Event()

    def run_once(self) -> RetentionMaintenanceResult:
        observed_at = self._clock()
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("retention maintenance clock must be timezone-aware")
        observed_at = observed_at.astimezone(timezone.utc)

        with self.database.read() as connection:
            account_ids = [
                str(row[0])
                for row in connection.execute(
                    "SELECT creator_account_id FROM account_heads ORDER BY creator_account_id"
                )
            ]

        retention = CreatorVaultRetention(
            self.database,
            clock=self._clock,
        )
        expired_message_count = failed_account_count = 0
        for account_id in account_ids:
            expired, finished = [], False
            try:
                while not finished:
                    removed, finished = retention.enforce_within(
                        account_id, self._transaction_seconds, now=observed_at)
                    expired += removed
                    # A capture that waits to write tries again every tenth of a second.
                    if not finished and self._stopping.wait(SWEEP_REST_SECONDS):
                        break
            except Exception as error:
                failed_account_count += 1
                LOGGER.warning("retention_maintenance_event reason_code=account_enforcement_failed error_type=%s",
                               type(error).__name__)
            if expired and self._on_source_change is not None:
                try:
                    self._on_source_change(account_id)
                except Exception:
                    LOGGER.warning("retention_maintenance_event reason_code=source_notification_failed")
            expired_message_count += len(expired)

        removed_recovery_file_count = 0
        seen_roots: set[Path] = set()
        for root in self._managed_recovery_roots:
            if root in seen_roots:
                continue
            seen_roots.add(root)
            remove_set_aside_stores(root)
            try:
                removed_recovery_file_count += len(
                    prune_managed_recovery_files(root, now=observed_at)
                )
            except OSError as error:
                # A backup that is in use stays for the next sweep.
                LOGGER.warning("retention_maintenance_event reason_code=recovery_file_removal_failed error_type=%s",
                               type(error).__name__)

        return RetentionMaintenanceResult(
            accounts_checked=len(account_ids),
            expired_message_count=expired_message_count,
            removed_recovery_file_count=removed_recovery_file_count,
            failed_account_count=failed_account_count,
        )


def _default_recovery_roots() -> tuple[Path, ...]:
    database_paths = (
        settings.canonical_database_path,
        settings.projection_database_path,
        settings.analytics_projection_database_path,
    )
    roots: list[Path] = []
    for database_path in database_paths:
        parent = Path(database_path).parent
        roots.extend((parent, parent / "backups"))
    # The inbox keeps its migration backups in a folder of its own.
    roots.append(migration_backups_dir(Path(settings.projection_database_path).parent, "projections.sqlite3"))
    return tuple(roots)


_DEFAULT_TASK: asyncio.Task[None] | None = None
_DEFAULT_INFLIGHT: set[asyncio.Task] = set()


async def _owned(awaitable):
    task = asyncio.create_task(awaitable)
    _DEFAULT_INFLIGHT.add(task)

    def finished(done):
        _DEFAULT_INFLIGHT.discard(done)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(finished)
    return await asyncio.shield(task)


async def start_default_retention_maintenance(*, startup_cancel: Callable[[], bool] | None = None,
                                              deletion_ready: Callable[[], bool] | None = None,
                                              first_sweep: FirstSweep | None = None) -> asyncio.Task[None]:
    """Keep bounded lifecycles enforced and report the state of the first complete sweep."""

    global _DEFAULT_TASK
    if _DEFAULT_TASK is not None and not _DEFAULT_TASK.done():
        return _DEFAULT_TASK
    if _DEFAULT_INFLIGHT:
        raise RuntimeError("retention_maintenance_not_drained")
    from app.bootstrap import bridge_store, transport_manager
    from app.persistence.deletion_operations import ManagedDeletionOperations
    from app.services.derived_deletion import DerivedDeletionService

    loop = asyncio.get_running_loop()

    def replay_expiry(account_id):
        manager = bridge_store.value
        if manager is not None:
            manager.schedule_projection(account_id)

    def source_changed(account_id):
        from app.analytics.runtime import invalidate_question_sources

        invalidate_question_sources(account_id)
        loop.call_soon_threadsafe(replay_expiry, account_id)

    def reconcile_findings(account_id, revision, **kwargs):
        from app.analytics.runtime import reconcile_findings_erasure

        return reconcile_findings_erasure(account_id, revision, **kwargs)

    def erasure_places():
        from app.analytics.runtime import findings_erasure_places

        try:
            return findings_erasure_places(operations.fenced_accounts())
        except Exception:
            # Without a readable place the worker keeps its full pause.
            return None

    def moved_forward(before, after):
        from app.analytics.nlp_erasure import moved_forward

        return moved_forward(before, after)

    def maintain_reports(account_id):
        from app.analytics.runtime import request_report_maintenance

        request_report_maintenance(account_id, loop=loop)

    stopping = Event()
    maintenance = RetentionMaintenance(
        transport_manager.canonical_database,
        managed_recovery_roots=_default_recovery_roots(),
        clock=utc_now,
        on_source_change=source_changed,
        transaction_seconds=SWEEP_TRANSACTION_SECONDS,
        stopping=stopping,
    )
    async def project_committed(account_id):
        return await transport_manager.project_committed_state(account_id)

    operations = ManagedDeletionOperations(transport_manager.canonical_database)
    deletions = DerivedDeletionService(
        operations,
        project_committed=project_committed,
        reconcile_findings=reconcile_findings,
        maintain_reports=maintain_reports,
    )

    if startup_cancel is None:
        if (await _owned(asyncio.to_thread(maintenance.run_once))).failed_account_count:
            raise RuntimeError("retention_maintenance_sweep_incomplete")
        await _owned(deletions.run_pending())

    due, first_sweep = asyncio.Event(), first_sweep or FirstSweep()

    async def run_deletions() -> None:
        # From the beginning, because the passes of the start can miss what happens beside them.
        with erasure_due.listen(due.set):
            await follow_deletions()

    async def follow_deletions() -> None:
        if deletion_ready is not None:
            while not deletion_ready():
                await asyncio.sleep(.05)
        finished = False
        if startup_cancel is not None:
            for _ in range(STARTUP_DELETION_PASSES):
                try:
                    finished = await _owned(deletions.run_pending(startup_cancel=startup_cancel))
                except WriterClosed:
                    return
                except Exception:
                    finished = False
                    LOGGER.exception("retention_maintenance_event reason_code=startup_erasure_failed")
        rest = DEFAULT_MAINTENANCE_INTERVAL_SECONDS if finished else MINIMUM_ERASURE_REST_SECONDS
        while True:
            # Erasure that can go on starts at once.
            try:
                # Keep the wait in this task. On Python 3.11 wait_for can lose
                # shutdown cancellation when its child finishes on the same turn.
                async with asyncio.timeout(rest):
                    await due.wait()
            except asyncio.TimeoutError:
                pass
            due.clear()
            rest, started = DEFAULT_MAINTENANCE_INTERVAL_SECONDS, loop.time()
            try:
                before = await _owned(asyncio.to_thread(erasure_places))
                await _owned(deletions.run_pending())
                # A pass that moved the stored erasure forward is followed after a rest as long as the pass.
                # Any other pass keeps the full pause.
                if moved_forward(before, await _owned(asyncio.to_thread(erasure_places))):
                    rest = min(rest, max(loop.time() - started, MINIMUM_ERASURE_REST_SECONDS))
            except WriterClosed:
                return
            except Exception:
                LOGGER.exception("retention_maintenance_event reason_code=periodic_erasure_failed")

    async def run() -> None:
        deletion_worker = asyncio.create_task(run_deletions(), name="retention-erasure")
        try:
            # The inbox opens first. It leaves out what the sweep removes.
            while startup_cancel is not None and bridge_store.value is None and not bridge_store.failed:
                await asyncio.sleep(.05)
            rest = DEFAULT_MAINTENANCE_INTERVAL_SECONDS if startup_cancel is None else 0
            while True:
                await asyncio.sleep(rest)
                complete = False
                try:
                    result = await _owned(asyncio.to_thread(maintenance.run_once))
                    complete = not result.failed_account_count
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("retention_maintenance_event reason_code=periodic_enforcement_failed")
                if first_sweep.state != "ready":
                    first_sweep.state = "ready" if complete else "unavailable"
                    look_again()
                rest = DEFAULT_MAINTENANCE_INTERVAL_SECONDS if first_sweep.state == "ready" else FIRST_SWEEP_RETRY_SECONDS
        finally:
            stopping.set()
            deletion_worker.cancel()
            await asyncio.gather(deletion_worker, return_exceptions=True)

    _DEFAULT_TASK = asyncio.create_task(run(), name="retention-maintenance")
    return _DEFAULT_TASK


async def shutdown_default_retention_maintenance(*, timeout: float = 5.0) -> bool:
    global _DEFAULT_TASK
    deadline = asyncio.get_running_loop().time() + timeout
    task = _DEFAULT_TASK
    if task is not None:
        task.cancel()
        done, _ = await asyncio.wait(
            (task,), timeout=max(0, deadline - asyncio.get_running_loop().time())
        )
        if not done:
            return False
    if _DEFAULT_INFLIGHT:
        _, pending = await asyncio.wait(
            tuple(_DEFAULT_INFLIGHT),
            timeout=max(0, deadline - asyncio.get_running_loop().time()),
        )
        if pending:
            return False
    _DEFAULT_TASK = None
    return True
