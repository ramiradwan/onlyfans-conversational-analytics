"""Lazy, disposable SQLite projection storage with scheduler-owned recovery."""

from __future__ import annotations

from app.core.readiness import erasure_due, look_again, then_look_again
from app.core.lifecycle_receipts import startup_timed, startup_span

import os
from contextlib import contextmanager
from app.persistence import sqlite_api as sqlite3
import time
from pathlib import Path
from threading import RLock
from typing import Any, Callable
from uuid import uuid4

from pydantic import ValidationError

from app.analytics.database import GraphRetirementUpgradeError, ProjectionsDatabase
from app.analytics.errors import ProjectionStorageNotOpen, ProjectionStorageUnavailable
from app.analytics.graph_store import GraphReferentialIntegrityError
from app.analytics.identity import CanonicalIdentity
from app.analytics.sqlite_projection_store import (
    _STORAGE_FAILURES,
    ProjectionValidationError,
    SQLiteAnalyticsProjectionStore,
    VerifiedProjectionOpenError,
)
from app.persistence.database import LocalSQLite, SQLiteConfigurationError, SQLiteFileChangedError, mark_damaged
from app.persistence.managed_recovery import remove_set_aside_stores
from app.persistence.migrations import MigrationFileChangedError, MigrationIntegrityError, is_unreadable
from app.persistence.private_files import (
    PrivateFileSecurityError,
    apply_private_file_security,
    reject_path_aliases,
    private_file_identity,
    sync_directory,
)
from app.persistence.projection_activation import ProjectionActivationRepository


FailureCallback = Callable[[str | None], None]
FileIdentity = tuple[int, int]
StoreIdentity = tuple[int, str, str, str | None]
_UNOBSERVED_FILE_IDENTITY = object()


def _integrity_failure(error: Exception) -> bool:
    if isinstance(error, (VerifiedProjectionOpenError, GraphRetirementUpgradeError)) and isinstance(error.__cause__, Exception):
        return _integrity_failure(error.__cause__)
    return is_unreadable(error) or isinstance(
        error, (MigrationIntegrityError, ProjectionValidationError, GraphReferentialIntegrityError),
    )


def _requires_quarantine(error: Exception) -> bool:
    return _integrity_failure(error) or isinstance(
        error, (MigrationFileChangedError, SQLiteFileChangedError, ValidationError),
    )


class LazySQLiteAnalyticsProjectionStore:
    """Contain projection failures until the scheduler repairs the disposable DB."""

    def __init__(
        self,
        path: str | Path,
        *,
        activation: ProjectionActivationRepository,
        canonical_identity_reader: Callable[[str], CanonicalIdentity | None],
        busy_timeout_ms: int = 5_000,
        lease_seconds: float = 120.0,
        rollback_retention: int = 1,
        gc_batch_size: int = 8,
        retry_backoff_seconds: float = 0.05,
        contributions=None,
    ) -> None:
        try:
            self.path = reject_path_aliases(path)
        except PrivateFileSecurityError as error:
            raise ValueError("projection_path_unsafe") from error
        self.activation = activation
        self.contributions = contributions
        self.canonical_identity_reader = canonical_identity_reader
        self.busy_timeout_ms = busy_timeout_ms
        self.lease_seconds = lease_seconds
        self.rollback_retention = rollback_retention
        self.gc_batch_size = gc_batch_size
        self.retry_backoff_seconds = retry_backoff_seconds
        self._store: SQLiteAnalyticsProjectionStore | None = None
        self._lock = RLock()
        self._failure_callback: FailureCallback | None = None
        self._next_retry_at = 0.0
        self._failure_count = 0
        self._recovery_count = 0
        self._needs_recovery = False
        self._open_failed = False
        self._startup_validation_required = False
        self._startup_pipeline = None
        self._initial_validation_failed = False
        self._retirement_upgrade_failed = False
        self._failure_notified = False
        self._closed = False
        self._file_identity: FileIdentity | None = None
        self._store_identity: StoreIdentity | None = None
        self.graph = _LazySQLiteGraphReader(self)

    def startup_readiness(self):
        if self._startup_validation_required:
            if self._initial_validation_failed or self._retirement_upgrade_failed:
                return "unavailable"
            return "starting"
        if self._open_failed or self._needs_recovery:
            return "unavailable"
        if self._store is not None and not self._closed:
            return "ready"
        return "starting"

    def require_startup_validation(self, pipeline=None) -> None:
        self._startup_pipeline = pipeline
        self._startup_validation_required = True

    @property
    def initial_validation_failed(self) -> bool:
        return self._initial_validation_failed

    @property
    def database(self) -> ProjectionsDatabase | None:
        with self._lock:
            return None if self._store is None else self._store.database

    @property
    def recovery_count(self) -> int:
        with self._lock:
            return self._recovery_count

    def set_failure_callback(self, callback: FailureCallback | None) -> None:
        with self._lock:
            self._failure_callback = callback

    @contextmanager
    def _question_lifecycle(self, budget):
        while not self._lock.acquire(timeout=min(.025, budget.remaining_seconds())):
            budget.check()
        try:
            budget.check()
            yield
        finally:
            self._lock.release()

    @contextmanager
    def lifecycle_store(self, *, budget=None, connections=None):
        """Open existing state without replacing or quarantining it."""
        with self._lock if budget is None else self._question_lifecycle(budget):
            if self._closed or self._needs_recovery or self._initial_validation_failed:
                raise ProjectionStorageUnavailable()
            if not self.path.exists():
                if self._store is not None or any(
                    Path(str(self.path) + suffix).exists()
                    for suffix in ("-wal", "-shm", "-journal")
                ):
                    raise ProjectionStorageUnavailable()
                yield None
                return
            if self._store is None:
                if budget is not None or self._startup_validation_required:
                    raise ProjectionStorageUnavailable()
                store, file_identity, store_identity = self._open_checked_store()
                self._store, self._file_identity, self._store_identity = (
                    store,
                    file_identity,
                    store_identity,
                )
            try:
                matches = self._identity_matches_unlocked(self._store, connections=connections)
            except _STORAGE_FAILURES:
                raise ProjectionStorageUnavailable() from None
            if not matches:
                raise ProjectionStorageUnavailable()
            yield self._store

    @contextmanager
    def report_read_snapshot(self):
        """Read an open report store without taking the report writer's lifecycle lock."""
        store, file_identity, identity = self._store, self._file_identity, self._store_identity

        def check_owner():
            if (store is None or store is not self._store or self._closed or self._needs_recovery
                    or self._initial_validation_failed):
                raise ProjectionStorageUnavailable()
            try:
                unchanged = file_identity == self._file_identity_for_path()
            except _STORAGE_FAILURES:
                raise ProjectionStorageUnavailable() from None
            if not unchanged:
                raise ProjectionStorageUnavailable()

        def check_identity(db):
            row = db.execute(
                "SELECT schema_identity,store_id FROM projection_store_identity WHERE singleton=1"
            ).fetchone()
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (db._secured_file_identity != file_identity or row is None
                    or identity is None or (version, *row) != identity[:3]):
                raise ProjectionStorageUnavailable()

        check_owner()
        with store.database.read_snapshot(existing_only=True) as db:
            check_identity(db)
            yield db
            db.rollback()
            db.execute("BEGIN")
            check_identity(db)
            check_owner()

    @startup_timed("startup.storage_open")
    def ensure_ready(self) -> None:
        """Scheduler-only mutation seam that opens, repairs, or recreates storage."""

        with then_look_again(), self._startup_open_lock():
            if self._closed or self._initial_validation_failed:
                raise ProjectionStorageUnavailable()
            if self._store is not None:
                try:
                    if self._identity_matches_unlocked(self._store):
                        self._startup_validation_required = False
                        return
                except _STORAGE_FAILURES as error:
                    self._mark_failed_unlocked(self._store, quarantine=_requires_quarantine(error))
                else:
                    self._mark_failed_unlocked(self._store, quarantine=True)
            if time.monotonic() < self._next_retry_at:
                raise ProjectionStorageUnavailable()
            for attempt in range(2):
                recovering = self._needs_recovery
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    if recovering:
                        self._quarantine_unlocked()
                        self._needs_recovery = False
                    store, file_identity, store_identity = self._open_checked_store()
                    break
                except Exception as error:
                    self._open_failed = True
                    if self._startup_validation_required:
                        if _integrity_failure(error) and not is_unreadable(error):
                            self._initial_validation_failed = True
                            raise ProjectionStorageUnavailable() from None
                        if isinstance(error, GraphRetirementUpgradeError):
                            self._retirement_upgrade_failed = True
                            # Reopening after the ledger commits cannot retry the compaction.
                            if error.migration_committed:
                                raise
                            self._record_recovery_failure_unlocked()
                            raise ProjectionStorageUnavailable() from None
                    damaged = _requires_quarantine(error)
                    self._needs_recovery |= damaged
                    if damaged:
                        mark_damaged(self.path)
                    if recovering or attempt or not damaged:
                        if recovering or attempt:
                            self._record_recovery_failure_unlocked()
                        raise ProjectionStorageUnavailable() from None
            self._store = store
            self._file_identity = file_identity
            self._store_identity = store_identity
            self._startup_validation_required = False
            self._retirement_upgrade_failed = False
            self._needs_recovery = False
            self._failure_count = 0
            self._next_retry_at = 0.0
            self._recovery_count += 1
            remove_set_aside_stores(self.path.parent)

    @contextmanager
    def _startup_open_lock(self):
        with startup_span("startup.storage_open_wait"):
            self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    def _open_checked_store(self):
        store = None
        try:
            store = self._open_store()
            file_identity = self._file_identity_for_path()
            if file_identity != store._opening_file_identity:
                raise SQLiteFileChangedError("projection_file_changed_after_reconciliation")
            try:
                store_identity = store.database.store_identity()
            except Exception as error:
                raise VerifiedProjectionOpenError("verified projection identity unavailable") from error
            if self._file_identity_for_path() != file_identity:
                raise SQLiteFileChangedError("projection_file_changed_during_opening")
        except BaseException:
            self._open_failed = True
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass
            raise
        self._open_failed = self._failure_notified = False
        # An erasure that found no usable store can go on.
        erasure_due.tell()
        return store, file_identity, store_identity

    def generation_references_supported(self) -> bool:
        return self._read("generation_references_supported", None)

    def check_generation_reference(self, account_id, reference):
        return self._read("check_generation_reference", account_id, account_id, reference)

    def read_generation_artifact(self, account_id, reference):
        return self._read("read_generation_artifact", account_id, account_id, reference)

    def open_analysis_predecessor(self, account_id, *args):
        return self._available_store(account_id).open_analysis_predecessor(account_id, *args)

    def question_pricing(self, account_id, snapshot, references, budget):
        return self._read("question_pricing", account_id, account_id, snapshot, references, budget)

    def question_snapshot(self, account_id, canonical_identity, budget):
        with self.question_publications(account_id, budget) as read:
            return read(account_id, canonical_identity, budget)

    def question_connection_database(self, account_id, budget):
        """Borrow only an already available store; recovery retains creation."""
        budget.check()
        with self._lock:
            store = self._store
            available = (not self._closed and store is not None
                         and store.database.path == self.path)
        if not available:
            moved = store is not None and store.database.path != self.path
            raise self._unavailable_store_error(store, account_id, quarantine=moved)
        budget.check()
        return store.database

    def register_question_connections(self, pool):
        with self._lock:
            store = self._store
            if self._closed or store is None:
                raise ProjectionStorageUnavailable()
            store.register_question_connections(pool)

    @contextmanager
    def question_publications(self, account_id, budget, *, lease=None):
        """Own a connection, not a transaction or cached snapshot, for one question.

        Initial and final reads both see current committed publication metadata
        and recheck the physical file and store identity. No state crosses requests.
        """
        from app.analytics.query_sql import bounded_sql
        from app.analytics.query_execution import QuestionLimitExceeded
        budget.check()
        with self._lock:
            store = self._store
            available = not self._closed and store is not None and self.path.exists()
            missing = not available and not self._closed and store is not None
        if not available:
            raise self._unavailable_store_error(store, account_id, quarantine=missing)
        try:
            if lease is not None and lease.database is not store.database:
                raise ProjectionStorageUnavailable()
            with (store.database.read() if lease is None else lease.read()) as connection:
                checks = 0
                def read(account, identity, current_budget):
                    nonlocal checks
                    if account != account_id or current_budget is not budget:
                        raise ValueError("publication_scope_binding_changed")
                    if checks and lease is not None:
                        lease.close_cursors()
                    # The connection's opening observation binds security and
                    # physical identity to one file handle. The final observation
                    # is newly opened; no trust is carried over from the first.
                    file_identity = (connection._secured_file_identity if checks == 0
                                     else lease.observe() if lease is not None
                                     else store.database._restrict_permissions())
                    checks += 1
                    with bounded_sql(connection, budget), self._lock:
                        # The identity check performs stat and rejects a missing
                        # or replaced path itself. A separate exists() repeats
                        # the same blocking Windows metadata open needlessly.
                        available = (not self._closed and self._store is store
                            and not connection.in_transaction
                            and self._identity_matches_unlocked(store, connection=connection,
                                                               file_identity=file_identity))
                    if not available:
                        if self._store is store and not self._closed and not connection.in_transaction:
                            raise SQLiteFileChangedError("projection_file_changed_during_question")
                        raise ProjectionStorageUnavailable()
                    return store.question_snapshot(account, identity, budget, connection=connection)
                yield read
            budget.check()
        except QuestionLimitExceeded:
            # The request running out of time is not evidence of database corruption.
            raise
        except ProjectionStorageUnavailable:
            self._mark_failed(store, account_id, quarantine=False)
            raise
        except _STORAGE_FAILURES as error:
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                # An interruption is not a storage failure. The budget check or
                # the enclosing SQL scope reports it to the caller.
                budget.check()
                raise
            self._mark_failed(store, account_id, quarantine=_requires_quarantine(error))
            raise ProjectionStorageUnavailable() from None

    def predecessor_update_reuse_prepared(self, account, *args):
        return self._read("predecessor_update_reuse_prepared", account, account, *args)

    def projection_currentness(self, account_id, *args, **kwargs):
        return self._read(
            "projection_currentness", account_id, account_id, *args, **kwargs
        )

    def published_read(self, account, consume, *, summary=False):
        return self._read("published_read", account, account, consume, summary=summary)

    def get(self, creator_account_id: str, **kwargs):
        return self._read("get", creator_account_id, creator_account_id, **kwargs)

    def active_generation_reference(self, creator_account_id: str, **kwargs):
        return self._read("active_generation_reference", creator_account_id, creator_account_id, **kwargs)

    def get_artifact(self, creator_account_id: str, **kwargs):
        return self._read(
            "get_artifact", creator_account_id, creator_account_id, **kwargs
        )

    def replace(self, projection, *, creator_account_id: str, **kwargs):
        return self._write(
            "replace",
            creator_account_id,
            projection,
            creator_account_id=creator_account_id,
            **kwargs,
        )

    def replace_artifact(self, artifact, **kwargs):
        account_id = kwargs.get("creator_account_id")
        if not isinstance(account_id, str) or not account_id:
            raise ValueError("canonical_account_required")
        return self._write(
            "replace_artifact",
            account_id,
            artifact,
            **kwargs,
        )

    def stage_built_artifact(self, artifact, **kwargs):
        return self._write("stage_built_artifact", kwargs.get("creator_account_id"), artifact, **kwargs)

    def stage_artifact(self, artifact, **kwargs):
        account_id = kwargs.get("creator_account_id")
        if not isinstance(account_id, str) or not account_id:
            raise ValueError("canonical_account_required")
        return self._write(
            "stage_artifact",
            account_id,
            artifact,
            **kwargs,
        )

    def publish_generation(self, generation_id: str, **kwargs):
        return self._write("publish_generation", None, generation_id, **kwargs)

    def discard_generation(self, generation_id: str) -> None:
        self._write("discard_generation", None, generation_id)

    def next_projection_generation(self, creator_account_id: str) -> int:
        return self._read(
            "next_projection_generation", creator_account_id, creator_account_id
        )

    def open_publication_epoch(
        self,
        scheduler_owner_id: str,
        capability_secret: str,
        *,
        retain_fence_connection: bool = False,
    ) -> str:
        return self._write(
            "open_publication_epoch",
            None,
            scheduler_owner_id,
            capability_secret,
            retain_fence_connection=retain_fence_connection,
        )

    def revoke_publication_epoch(
        self,
        publication_epoch: str,
        scheduler_owner_id: str,
        capability_secret: str,
    ) -> None:
        self._write(
            "revoke_publication_epoch",
            None,
            publication_epoch,
            scheduler_owner_id,
            capability_secret,
        )

    def fence_publication_epoch(self, publication_epoch: str) -> None:
        with self._lock:
            store = self._store
        if store is not None:
            store.fence_publication_epoch(publication_epoch)

    def clear(self, creator_account_id: str) -> None:
        self._write("clear", creator_account_id, creator_account_id)

    def passive_wal_checkpoint(self):
        return self._write("passive_wal_checkpoint", None)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            store = self._store
            self._store = None
            self._file_identity = None
            self._store_identity = None
        if store is not None:
            store.close()

    def _read(self, method: str, account_id: str | None, *args, **kwargs):
        store = self._available_store(account_id)
        try:
            return getattr(store, method)(*args, **kwargs)
        except _STORAGE_FAILURES as error:
            self._mark_failed(store, account_id, quarantine=_requires_quarantine(error))
            raise ProjectionStorageUnavailable() from None

    def _write(self, method: str, account_id: str | None, *args, **kwargs):
        store = self._available_store(account_id)
        try:
            return getattr(store, method)(*args, **kwargs)
        except _STORAGE_FAILURES as error:
            self._mark_failed(store, account_id, quarantine=_requires_quarantine(error))
            raise ProjectionStorageUnavailable() from None

    def _available_store(
        self, account_id: str | None
    ) -> SQLiteAnalyticsProjectionStore:
        quarantine = False
        with self._lock:
            store = self._store
            if not self._closed and store is not None:
                try:
                    if self._identity_matches_unlocked(store):
                        return store
                except _STORAGE_FAILURES as error:
                    quarantine = _requires_quarantine(error)
                else:
                    quarantine = True
        raise self._unavailable_store_error(store, account_id, quarantine=quarantine)

    def _unavailable_store_error(
        self, store: SQLiteAnalyticsProjectionStore | None, account_id: str | None,
        *, quarantine: bool = False,
    ) -> ProjectionStorageUnavailable:
        with self._lock:
            if store is None and not (self._closed or self._needs_recovery or self._open_failed):
                return ProjectionStorageNotOpen()
        self._mark_failed(store, account_id, quarantine=quarantine)
        return ProjectionStorageUnavailable()

    def _mark_failed(
        self,
        failed_store: SQLiteAnalyticsProjectionStore | None,
        account_id: str | None,
        *,
        quarantine: bool,
    ) -> None:
        with self._lock:
            callback = self._mark_failed_unlocked(failed_store, quarantine=quarantine)
        if callback is not None:
            callback(account_id)

    def _mark_failed_unlocked(
        self, failed_store: SQLiteAnalyticsProjectionStore | None, *, quarantine: bool,
    ) -> FailureCallback | None:
        if self._store is not failed_store:
            return None
        if failed_store is not None:
            try:
                failed_store.close()
            except Exception:
                pass
        self._store = None
        self._file_identity = None
        self._store_identity = None
        self._open_failed = True
        self._needs_recovery |= quarantine
        if quarantine:
            mark_damaged(self.path)
        look_again()
        if self._failure_notified:
            return None
        self._failure_notified = True
        return self._failure_callback

    def _identity_matches_unlocked(
        self, store: SQLiteAnalyticsProjectionStore, *, connection=None, connections=None,
        file_identity=_UNOBSERVED_FILE_IDENTITY,
    ) -> bool:
        try:
            if file_identity is _UNOBSERVED_FILE_IDENTITY:
                file_identity = self._file_identity_for_path()
            if self._file_identity != file_identity:
                return False
            if connections is not None:
                with store.database.read(connections=connections) as lease:
                    observed = store.database.store_identity(connection=lease)
            else:
                observed = (store.database.store_identity() if connection is None
                            else store.database.store_identity(connection=connection))
        except SQLiteFileChangedError:
            return False
        except Exception as error:
            from app.analytics.query_execution import QuestionLimitExceeded
            if isinstance(error, QuestionLimitExceeded) or (
                    connection is not None and isinstance(error, sqlite3.OperationalError)):
                # Let the enclosing SQL budget translate its own interruption.
                # It must not be mistaken for a replaced or corrupted store.
                raise
            if _requires_quarantine(error):
                raise
            raise VerifiedProjectionOpenError("projection identity unavailable") from error
        expected = self._store_identity
        if expected is None or observed[:3] != expected[:3]:
            return False
        # The witness is deliberately retained as part of the cached identity.
        # It may advance through this store's own concurrent publications, while
        # the immutable store id and OS file id distinguish file replacement.
        self._store_identity = observed
        return True

    def _file_identity_for_path(self) -> FileIdentity:
        identity = private_file_identity(self.path, missing_ok=True, repair_permissions=False)
        if identity is None:
            raise SQLiteFileChangedError("projection_file_missing")
        return identity

    def _record_recovery_failure_unlocked(self) -> None:
        self._failure_count += 1
        delay = min(
            2.0,
            self.retry_backoff_seconds
            * (2 ** min(self._failure_count - 1, 6)),
        )
        self._next_retry_at = time.monotonic() + delay
        self._store = None
        self._file_identity = None
        self._store_identity = None

    def _open_store(self) -> SQLiteAnalyticsProjectionStore:
        return SQLiteAnalyticsProjectionStore(
            self.path,
            activation=self.activation,
            canonical_identity_reader=self.canonical_identity_reader,
            lease_seconds=self.lease_seconds,
            rollback_retention=self.rollback_retention,
            gc_batch_size=self.gc_batch_size,
            busy_timeout_ms=self.busy_timeout_ms,
            contributions=self.contributions,
        )

    def _quarantine_unlocked(self) -> None:
        self._store = None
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

class _LazySQLiteGraphReader:
    def __init__(self, owner: LazySQLiteAnalyticsProjectionStore) -> None:
        self._owner = owner

    def partition_revision(self, partition_key: str):
        return self._graph_read(
            "partition_revision", partition_key, partition_key
        )

    def get_node(self, partition_key: str, node_id: str):
        return self._graph_read("get_node", partition_key, partition_key, node_id)

    def get_edge(self, partition_key: str, edge_id: str):
        return self._graph_read("get_edge", partition_key, partition_key, edge_id)

    def nodes(self, partition_key: str):
        return self._graph_read("nodes", partition_key, partition_key)

    def edges(self, partition_key: str):
        return self._graph_read("edges", partition_key, partition_key)

    def neighborhood(self, partition_key: str, node_id: str, **kwargs):
        return self._graph_read(
            "neighborhood", partition_key, partition_key, node_id, **kwargs
        )

    def find_paths(self, partition_key: str, source_id: str, target_id: str, **kwargs):
        return self._graph_read(
            "find_paths",
            partition_key,
            partition_key,
            source_id,
            target_id,
            **kwargs,
        )

    def degree(self, partition_key: str, node_id: str, **kwargs):
        return self._graph_read(
            "degree", partition_key, partition_key, node_id, **kwargs
        )

    def compute_centrality(self, partition_key: str, **kwargs):
        return self._graph_read(
            "compute_centrality", partition_key, partition_key, **kwargs
        )

    def detect_communities(self, partition_key: str, **kwargs):
        return self._graph_read(
            "detect_communities", partition_key, partition_key, **kwargs
        )

    def _graph_read(self, method: str, account_id: str, *args, **kwargs):
        store = self._owner._available_store(account_id)
        try:
            return getattr(store.graph, method)(*args, **kwargs)
        except _STORAGE_FAILURES as error:
            self._owner._mark_failed(store, account_id, quarantine=_requires_quarantine(error))
            raise ProjectionStorageUnavailable() from None
