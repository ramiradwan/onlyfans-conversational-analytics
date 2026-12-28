"""One lifecycle owner for the analysis rows, findings and saved reports."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from uuid import uuid4

from app.analytics.database import GraphRetirementUpgradeError, ProjectionsDatabase
from app.analytics.errors import ProjectionStorageUnavailable
from app.core.lifecycle_receipts import startup_span, startup_timed
from app.core.readiness import erasure_due, look_again, then_look_again
from app.persistence import sqlite_api as sqlite3
from app.persistence.database import LocalSQLite, SQLiteConfigurationError, SQLiteFileChangedError, is_sound, mark_damaged
from app.persistence.managed_recovery import remove_set_aside_stores
from app.persistence.migrations import MigrationFileChangedError, MigrationIntegrityError, is_unreadable
from app.persistence.private_files import (
    PrivateFileSecurityError,
    apply_private_file_security,
    private_file_identity,
    reject_path_aliases,
    sync_directory,
)


_STORAGE_FAILURES = (sqlite3.DatabaseError, OSError, PrivateFileSecurityError, SQLiteConfigurationError)


def _integrity_failure(error: Exception) -> bool:
    if isinstance(error, GraphRetirementUpgradeError) and isinstance(error.__cause__, Exception):
        return _integrity_failure(error.__cause__)
    return is_unreadable(error) or isinstance(error, MigrationIntegrityError)


def _requires_quarantine(error: Exception) -> bool:
    return _integrity_failure(error) or isinstance(error, (MigrationFileChangedError, SQLiteFileChangedError))


class LazySQLiteAnalyticsProjectionStore:
    """Only the startup owner and follower may open or recover the file."""

    def __init__(
        self,
        path: str | Path,
        *,
        contributions,
        busy_timeout_ms: int = 5_000,
        retry_backoff_seconds: float = 0.05,
    ) -> None:
        try:
            self.path = reject_path_aliases(path)
        except PrivateFileSecurityError as error:
            raise ValueError("projection_path_unsafe") from error
        self.contributions = contributions
        self.busy_timeout_ms = busy_timeout_ms
        self.retry_backoff_seconds = retry_backoff_seconds
        self._lock = RLock()
        self._database: ProjectionsDatabase | None = None
        self._next_retry_at = 0.0
        self._failure_count = 0
        self._needs_recovery = False
        self._open_failed = False
        self._closed = False
        self.initial_validation_failed = False
        self.recovery_count = 0

    @property
    def database(self) -> ProjectionsDatabase | None:
        database = self._database
        return database if database is not None and is_sound(self.path) else None

    def startup_readiness(self):
        if self._open_failed or self._needs_recovery or (self._database is not None and not is_sound(self.path)):
            return "unavailable"
        return "ready" if self._database is not None else "starting"

    @staticmethod
    def _require_file(database):
        if private_file_identity(database.path, missing_ok=True, repair_permissions=False) != database.opening_file_identity:
            raise SQLiteFileChangedError("analytics_file_replaced")
        # A failed page read can leave both the file and its identity intact.
        # An I/O error can do this too. Require full validation before deciding
        # whether this file needs to be set aside.
        if not is_sound(database.path):
            raise SQLiteConfigurationError("analytics_validation_required")

    @classmethod
    def _require_owner(cls, database, connection):
        cls._require_file(database)
        row = connection.execute(
            "SELECT schema_identity,store_id FROM projection_store_identity WHERE singleton=1"
        ).fetchone()
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if row is None or (version, *row) != database.store_identity:
            raise SQLiteFileChangedError("analytics_store_replaced")

    @contextmanager
    def lifecycle_store(self, *, connections=None):
        """Keep the database bound throughout a maintenance operation. Never initiate repair."""
        with self._lock:
            database = self._database
            if self._closed or self._needs_recovery or self._open_failed:
                raise ProjectionStorageUnavailable()
            if database is None:
                if any(Path(f"{self.path}{suffix}").exists() for suffix in ("", "-wal", "-shm", "-journal")):
                    raise ProjectionStorageUnavailable()
            else:
                try:
                    with database.read(connections=connections) as db:
                        self._require_owner(database, db)
                except _STORAGE_FAILURES:
                    raise ProjectionStorageUnavailable() from None
            yield database

    @contextmanager
    def report_read_snapshot(self):
        """Pin a report without waiting for the writer's lifecycle lock."""
        database = self.database
        if database is None:
            raise ProjectionStorageUnavailable()
        with database.read_snapshot(require_wal=True) as db:
            self._require_owner(database, db)
            yield db
            db.rollback()
            db.execute("BEGIN")
            self._require_owner(database, db)
            if self._database is not database:
                raise ProjectionStorageUnavailable()

    @startup_timed("startup.storage_open")
    def ensure_ready(self) -> None:
        """Validate before opening. Only a damaged or replaced store can be set aside."""
        with then_look_again(), self._startup_open_lock():
            if self._closed or self.initial_validation_failed:
                raise ProjectionStorageUnavailable()
            database = self._database
            if database is not None:
                try:
                    self._require_file(database)
                    with database.read() as db:
                        self._require_owner(database, db)
                    return
                except _STORAGE_FAILURES as error:
                    self._database = None
                    self._open_failed = True
                    self._needs_recovery = _requires_quarantine(error)
                    if self._needs_recovery:
                        mark_damaged(self.path)
                    look_again()
            if time.monotonic() < self._next_retry_at:
                raise ProjectionStorageUnavailable()
            for attempt in range(2):
                recovering = self._needs_recovery
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    if recovering:
                        self._quarantine_unlocked()
                        self._needs_recovery = False
                    database = self._open_checked_store()
                    break
                except Exception as error:
                    self._open_failed = True
                    if not self.recovery_count:
                        if _integrity_failure(error) and not is_unreadable(error):
                            self.initial_validation_failed = True
                            raise ProjectionStorageUnavailable() from None
                        if isinstance(error, GraphRetirementUpgradeError):
                            # Reopening after the ledger commits cannot retry the compaction.
                            if error.migration_committed:
                                raise
                            self._record_recovery_failure_unlocked()
                            raise ProjectionStorageUnavailable() from None
                    damaged = _requires_quarantine(error)
                    if damaged:
                        self._needs_recovery = True
                        mark_damaged(self.path)
                    if recovering or attempt or not damaged:
                        self._record_recovery_failure_unlocked()
                        raise ProjectionStorageUnavailable() from None
            self._database = database
            self._open_failed = False
            self._failure_count = 0
            self._next_retry_at = 0.0
            self.recovery_count += 1
            remove_set_aside_stores(self.path.parent)
            erasure_due.tell()

    @contextmanager
    def _startup_open_lock(self):
        with startup_span("startup.storage_open_wait"):
            self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    def _open_checked_store(self):
        database = ProjectionsDatabase.open_verified(
            self.path,
            busy_timeout_ms=self.busy_timeout_ms,
            contributions=self.contributions,
        )
        with database.read() as db:
            self._require_owner(database, db)
        return database

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._database = None

    def _record_recovery_failure_unlocked(self) -> None:
        self._failure_count += 1
        delay = min(2.0, self.retry_backoff_seconds * (2 ** min(self._failure_count - 1, 6)))
        self._next_retry_at = time.monotonic() + delay

    def _quarantine_unlocked(self) -> None:
        with LocalSQLite.exclusive_lifecycle(self.path):
            if LocalSQLite.open_connection_count(self.path):
                raise SQLiteConfigurationError("projection_storage_in_use")
            nonce = uuid4().hex
            moved = False
            # A start can judge the file without its sidecars, but not the sidecars without their file.
            for suffix in ("-wal", "-shm", ""):
                source = Path(f"{self.path}{suffix}")
                if not source.exists():
                    continue
                quarantine = self.path.with_name(
                    f".{self.path.name}.{nonce}.quarantine{suffix}"
                )
                os.replace(source, quarantine)
                apply_private_file_security(quarantine)
                moved = True
            if moved:
                sync_directory(self.path.parent)
