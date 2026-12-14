"""Lazy, disposable SQLite projection storage with scheduler-owned recovery."""

from __future__ import annotations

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

from app.analytics.database import ProjectionsDatabase
from app.analytics.errors import ProjectionStorageUnavailable
from app.analytics.nlp_contribution_origins import OriginCheckerUnavailable
from app.analytics.graph_store import GraphReferentialIntegrityError
from app.analytics.identity import CanonicalIdentity
from app.analytics.sqlite_projection_store import (
    ProjectionValidationError,
    SQLiteAnalyticsProjectionStore,
)
from app.persistence.database import LocalSQLite, SQLiteConfigurationError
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
        self._failure_notified = False
        self._closed = False
        self._file_identity: FileIdentity | None = None
        self._store_identity: StoreIdentity | None = None
        self.graph = _LazySQLiteGraphReader(self)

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
    def lifecycle_store(self, *, connections=None):
        """Open existing state strictly; erasure cannot replace or quarantine it."""
        with self._lock:
            if self._closed or self._needs_recovery:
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
                store, file_identity, store_identity = self._open_checked_store()
                self._store, self._file_identity, self._store_identity = (
                    store,
                    file_identity,
                    store_identity,
                )
            if not self._identity_matches_unlocked(self._store, connections=connections):
                raise ProjectionStorageUnavailable()
            yield self._store

    @startup_timed("startup.storage_open")
    def ensure_ready(self) -> None:
        """Scheduler-only mutation seam that opens, repairs, or recreates storage."""

        with self._startup_open_lock():
            if self._closed:
                raise ProjectionStorageUnavailable()
            if (
                self._store is not None
                and self.path.exists()
                and not self._needs_recovery
            ):
                if self._identity_matches_unlocked(self._store):
                    return
                self._mark_failed_unlocked(self._store)
            if time.monotonic() < self._next_retry_at:
                raise ProjectionStorageUnavailable()
            recover_first = self._needs_recovery
            self._store = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if recover_first:
                    self._quarantine_unlocked()
                store, file_identity, store_identity = self._open_checked_store()
            except OriginCheckerUnavailable:
                raise
            except Exception:
                if recover_first:
                    self._record_recovery_failure_unlocked()
                    raise ProjectionStorageUnavailable() from None
                try:
                    self._quarantine_unlocked()
                    store, file_identity, store_identity = self._open_checked_store()
                except OriginCheckerUnavailable:
                    raise
                except Exception:
                    self._record_recovery_failure_unlocked()
                    raise ProjectionStorageUnavailable() from None
            self._store = store
            self._file_identity = file_identity
            self._store_identity = store_identity
            self._needs_recovery = False
            self._failure_notified = False
            self._failure_count = 0
            self._next_retry_at = 0.0
            self._recovery_count += 1

    @contextmanager
    def _startup_open_lock(self):
        with startup_span("startup.storage_open_wait"):
            self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    def _open_checked_store(self):
        store = self._open_store()
        try:
            file_identity = self._file_identity_for_path()
            if file_identity != store._opening_file_identity:
                raise SQLiteConfigurationError("projection_file_changed_after_reconciliation")
            store_identity = store.database.store_identity()
            if self._file_identity_for_path() != file_identity:
                raise SQLiteConfigurationError("projection_file_changed_during_opening")
            return store, file_identity, store_identity
        except BaseException:
            store.close()
            raise

    def generation_references_supported(self) -> bool:
        return self._read("generation_references_supported", None)

    def conversation_enrichment_units_supported(self) -> bool:
        return self._read("conversation_enrichment_units_supported", None)

    def check_generation_reference(self, account_id, reference):
        return self._read("check_generation_reference", account_id, account_id, reference)

    def read_generation_artifact(self, account_id, reference):
        return self._read("read_generation_artifact", account_id, account_id, reference)

    def open_conversation_fragments(self, account_id):
        return self._available_store(account_id).open_conversation_fragments(account_id)

    def load_conversation_fragment(self, account_id, *args, **kwargs):
        return self._read("load_conversation_fragment", account_id, account_id, *args, **kwargs)

    def load_enrichment_entries(self, account_id, keys, **kwargs):
        return self._read("load_enrichment_entries", account_id, account_id, keys, **kwargs)

    def load_conversation_enrichment_entries(self, account_id, *args, **kwargs):
        return self._read("load_conversation_enrichment_entries", account_id,
                          account_id, *args, **kwargs)

    def load_enrichment_unit_contents(self, account, unit_ids):
        return self._read("load_enrichment_unit_contents", None, account, unit_ids)

    def question_pricing(self, account_id, snapshot, references, budget):
        return self._read("question_pricing", account_id, account_id, snapshot, references, budget)

    def question_snapshot(self, account_id, canonical_identity, budget):
        with self.question_publications(account_id, budget) as read:
            return read(account_id, canonical_identity, budget)

    def read_findings_snapshot(self, account_id, snapshot, budget):
        return self._read('read_findings_snapshot', account_id, account_id, snapshot, budget)

    def question_connection_database(self, account_id, budget):
        """Borrow only an already available store; recovery retains creation."""
        budget.check()
        with self._lock:
            store = self._store
            available = (not self._closed and store is not None
                         and store.database.path == self.path)
        if not available:
            self._mark_failed(store, account_id)
            raise ProjectionStorageUnavailable()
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
        from app.analytics.query_publication import PublicationFence
        budget.check()
        with self._lock:
            store = self._store
            available = not self._closed and store is not None and self.path.exists()
        if not available:
            self._mark_failed(store, account_id)
            raise ProjectionStorageUnavailable()
        try:
            if lease is not None and lease.database is not store.database:
                raise ProjectionStorageUnavailable()
            with (store.database.read() if lease is None else lease.read()) as connection:
                checks = 0
                fence = PublicationFence(store.database)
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
                        raise ProjectionStorageUnavailable()
                    return store.question_snapshot(account, identity, budget, connection=connection, fence=fence)
                def findings(snapshot):
                    if not checks:
                        raise ValueError('publication_scope_binding_changed')
                    def validate():
                        budget.check()
                        observed = lease.observe() if lease is not None else store.database._restrict_permissions()
                        with self._lock:
                            if (self._closed or self._store is not store
                                    or not self._identity_matches_unlocked(store, connection=connection,
                                                                         file_identity=observed)):
                                raise ProjectionStorageUnavailable()
                    validate()
                    result = store.read_findings_snapshot(account_id, snapshot, budget, connection=connection)
                    validate()
                    return result
                read.findings = findings
                read.fence = fence
                yield read
            budget.check()
        except QuestionLimitExceeded:
            # The request running out of time is not evidence of database corruption.
            raise
        except ProjectionStorageUnavailable:
            self._mark_failed(store, account_id)
            raise
        except _STORAGE_FAILURES as error:
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                # An interruption is not a storage failure. The budget check or
                # the enclosing SQL scope reports it to the caller.
                budget.check()
                raise
            self._mark_failed(store, account_id)
            raise ProjectionStorageUnavailable() from None

    def prepare_update_reuse(self, account, *args):
        return self._read("prepare_update_reuse", account, account, *args)

    def update_reuse_prepared(self, account, identity):
        return self._read("update_reuse_prepared", account, account, identity)

    def predecessor_update_reuse_prepared(self, account, *args):
        return self._read("predecessor_update_reuse_prepared", account, account, *args)

    def projection_currentness(self, account_id, *args, **kwargs):
        return self._read(
            "projection_currentness", account_id, account_id, *args, **kwargs
        )

    def get(self, creator_account_id: str, **kwargs):
        return self._read("get", creator_account_id, creator_account_id, **kwargs)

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

    def integrity_upgrade_required(self, account_id):
        return self._read("integrity_upgrade_required", account_id, account_id)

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
        except _STORAGE_FAILURES:
            self._mark_failed(store, account_id)
            raise ProjectionStorageUnavailable() from None

    def _write(self, method: str, account_id: str | None, *args, **kwargs):
        store = self._available_store(account_id)
        try:
            return getattr(store, method)(*args, **kwargs)
        except _STORAGE_FAILURES:
            self._mark_failed(store, account_id)
            raise ProjectionStorageUnavailable() from None

    def _available_store(
        self, account_id: str | None
    ) -> SQLiteAnalyticsProjectionStore:
        with self._lock:
            store = self._store
            available = (
                not self._closed
                and store is not None
                and self.path.exists()
                and self._identity_matches_unlocked(store)
            )
        if not available:
            self._mark_failed(store, account_id)
            raise ProjectionStorageUnavailable()
        assert store is not None
        return store

    def _mark_failed(
        self,
        failed_store: SQLiteAnalyticsProjectionStore | None,
        account_id: str | None,
    ) -> None:
        callback: FailureCallback | None = None
        with self._lock:
            if self._store is not failed_store:
                return
            callback = self._mark_failed_unlocked(failed_store)
        if callback is not None:
            callback(account_id)

    def _mark_failed_unlocked(
        self, failed_store: SQLiteAnalyticsProjectionStore | None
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
        self._needs_recovery = True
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
            if connections is not None:
                with store.database.read(connections=connections) as lease:
                    observed = store.database.store_identity(connection=lease)
            else:
                observed = (store.database.store_identity() if connection is None
                            else store.database.store_identity(connection=connection))
        except Exception as error:
            from app.analytics.query_execution import QuestionLimitExceeded
            if isinstance(error, QuestionLimitExceeded) or (
                    connection is not None and isinstance(error, sqlite3.OperationalError)):
                # Let the enclosing SQL budget translate its own interruption.
                # It must not be mistaken for a replaced or corrupted store.
                raise
            return False
        expected = self._store_identity
        if (
            self._file_identity != file_identity
            or expected is None
            or observed[:3] != expected[:3]
        ):
            return False
        # The witness is deliberately retained as part of the cached identity.
        # It may advance through this store's own concurrent publications, while
        # the immutable store id and OS file id distinguish file replacement.
        self._store_identity = observed
        return True

    def _file_identity_for_path(self) -> FileIdentity:
        identity = private_file_identity(self.path, repair_permissions=False)
        if identity is None:
            raise SQLiteConfigurationError("projection_file_missing")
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
        self._needs_recovery = True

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
            for suffix in ("", "-wal", "-shm"):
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
        except _STORAGE_FAILURES:
            self._owner._mark_failed(store, account_id)
            raise ProjectionStorageUnavailable() from None


_STORAGE_FAILURES = (
    sqlite3.DatabaseError,
    OSError,
    PrivateFileSecurityError,
    SQLiteConfigurationError,
    ProjectionValidationError,
    GraphReferentialIntegrityError,
    ValidationError,
)
