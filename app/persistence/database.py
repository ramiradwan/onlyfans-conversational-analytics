"""Connection management for independently scoped local SQLite files."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
from threading import RLock, get_ident, local
from typing import Callable, Iterator, TypeVar

from app.persistence import sqlite_api as sqlite3
from app.persistence.private_files import (
    PrivateFileSecurityError,
    create_private_windows_wal_files,
    private_file_identity,
    reject_path_aliases,
)
from app.security.local_data_key import (
    LocalDataKeyError,
    database_key,
    protect_local_secret,
)


_T = TypeVar('_T')


# Only installed schemas with the complete set of contributing rules may admit work.
_CAPACITY = {
    'canonical_capacity': (
        23, 'knowledge', ('job_rows', 'storage_units'),
        "name GLOB 'canonical_capacity_*'",
        'c4330d7deecf6d782f9e734d7092e5ce6c44561ea39633bcc423ead328e4cb03',
    ),
    'analytics_capacity': (
        37, 'nlp', ('account_rows', 'record_bytes', 'snapshot_bytes', 'source_rows'),
        "name GLOB 'analytics_capacity_*' OR name IN "
        "('nlp_records_immutable','nlp_snapshots_immutable','nlp_source_page_immutable')",
        '3dbb8985d48aaca6e6a9dcf4ae562c9bf4c9eef2defa3e58e405cdead62ebdca',
    ),
}


def capacity_values(db, table):
    """Check all rules and budgets on the connection that owns admission."""
    version, owner, names, predicate, digest = _CAPACITY[table]
    if db.execute('PRAGMA user_version').fetchone()[0] != version:
        raise ValueError(f'{owner}_capacity_catalog')
    rules = db.execute(
        "SELECT group_concat(sql,char(0)) FROM (SELECT sql FROM sqlite_master "
        f"WHERE type='trigger' AND ({predicate}) ORDER BY name)"
    ).fetchone()[0]
    if not rules or hashlib.sha256(rules.encode()).hexdigest() != digest:
        raise ValueError(f'{owner}_capacity_tracking')
    rows = db.execute(f'SELECT name,value,audit_failed FROM {table} ORDER BY name').fetchall()
    if (tuple(r[0] for r in rows) != names
            or any(type(r[1]) is not int or r[1] < 0 or r[2] != 0 for r in rows)):
        raise ValueError(f'{owner}_capacity_invalid')
    return {r[0]: r[1] for r in rows}


class SQLiteConfigurationError(RuntimeError):
    """Raised when SQLite cannot provide the required durability profile."""


class StartupValidationUnavailable(SQLiteConfigurationError):
    """Existing connections prevent a protected startup validation scope."""


def open_encrypted_sqlite(
    path: str | Path,
    encryption_key: bytes,
    *,
    read_only: bool = False,
    immutable: bool = False,
    isolation_level: str | None = None,
    check_same_thread: bool = False,
) -> sqlite3.Connection:
    """Open a SQLCipher database with explicit key material.

    This narrow escape hatch exists for encrypted backup verification and
    re-encryption during restore. Normal runtime code uses ``LocalSQLite``.
    """

    memory_database = str(path) == ":memory:"
    if immutable and not read_only:
        raise SQLiteConfigurationError("immutable SQLite requires read-only opening")
    target = reject_path_aliases(path) if not memory_database else None
    if target is not None:
        if immutable and target.with_name(target.name + "-wal").exists():
            raise SQLiteConfigurationError("immutable SQLite cannot inspect retained WAL")
        if read_only:
            if not target.is_file():
                raise SQLiteConfigurationError("read-only SQLite source is missing")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
    location = (
        ":memory:"
        if target is None
        else f"{target.as_uri()}?mode=ro{'&immutable=1' if immutable else ''}"
        if read_only
        else target
    )
    connection = sqlite3.connect(
        location,
        uri=read_only,
        isolation_level=isolation_level,
        check_same_thread=check_same_thread,
    )
    try:
        _configure_connection_cipher(connection, encryption_key)
        connection.row_factory = sqlite3.Row
        return connection
    except BaseException:
        connection.close()
        raise


def _configure_connection_cipher(
    connection: sqlite3.Connection, encryption_key: bytes
) -> None:
    if len(encryption_key) != 32:
        raise SQLiteConfigurationError("SQLite encryption key must contain 32 bytes")
    from app.persistence.json_header import configure_json_functions

    configure_json_functions(connection)
    key_hex = encryption_key.hex()
    connection.execute(f'PRAGMA key = "x\'{key_hex}\'"')
    sqlite3.require_cipher(connection)
    # The packaged Windows community build cannot reliably VirtualLock memory
    # and emits an unbounded warning stream when this optional hardening mode
    # is forced on. At-rest encryption remains mandatory.
    connection.execute("PRAGMA cipher_memory_security = OFF")
    connection.execute("PRAGMA cipher_plaintext_header_size = 0")


_CONNECTION_COUNTS: dict[Path, int] = {}
_CONNECTION_COUNTS_LOCK = RLock()
_LIFECYCLE_LOCKS: dict[Path, RLock] = {}
_CONNECTION_TRANSITION_LOCKS: dict[Path, RLock] = {}
_DEPENDENCY_AUTHORITY_LOCKS: dict[Path, RLock] = {}


def _connection_locks(path: Path) -> tuple[RLock, RLock]:
    """Return stable per-path locks without holding the registry lock."""

    with _CONNECTION_COUNTS_LOCK:
        lifecycle = _LIFECYCLE_LOCKS.setdefault(path, RLock())
        transition = _CONNECTION_TRANSITION_LOCKS.setdefault(path, RLock())
    return lifecycle, transition


class _TrackedConnection(sqlite3.Connection):
    _tracked_path: Path | None = None
    _owner_token: object | None = None
    _transition_lock: RLock | None = None
    _tracking_closed: bool = False
    _secured_file_identity: tuple[int, int] | None = None
    _secured_file_identities: tuple | None = None

    def _close_native(self) -> None:
        super().close()

    def close(self) -> None:
        path = self._tracked_path
        transition = self._transition_lock
        if path is None or transition is None:
            self._close_native()
            return
        with transition:
            if self._tracking_closed:
                return
            # Native SQLCipher close must complete before another native open on
            # the same file can begin, and before lifecycle accounting reports
            # this connection as gone.
            self._close_native()
            with _CONNECTION_COUNTS_LOCK:
                remaining = _CONNECTION_COUNTS.get(path, 1) - 1
                if remaining > 0:
                    _CONNECTION_COUNTS[path] = remaining
                else:
                    _CONNECTION_COUNTS.pop(path, None)
            self._tracking_closed = True


class LocalSQLite:
    """Open independently scoped connections with the accepted SQLite profile."""

    store_name = "local"

    def __init__(
        self,
        path: str | Path,
        *,
        busy_timeout_ms: int = 5_000,
        key_scope: str | None = None,
        encryption_key: bytes | None = None,
    ) -> None:
        if busy_timeout_ms < 0:
            raise ValueError("busy_timeout_ms must be non-negative")
        try:
            self.path = reject_path_aliases(path)
        except PrivateFileSecurityError as error:
            raise SQLiteConfigurationError("SQLite path is not safe") from error
        self.busy_timeout_ms = busy_timeout_ms
        self._connection_owner_token = object()
        self._private_observation_local = local()
        self._shared_read: ContextVar[list | None] = ContextVar("shared_read", default=None)
        self.key_scope = key_scope or self.store_name
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._encryption_key = bytes(
                encryption_key
                if encryption_key is not None
                else database_key(self.path, self.key_scope)
            )
        except LocalDataKeyError as error:
            raise SQLiteConfigurationError(
                f"{self.store_name} database key is unavailable"
            ) from error
        if len(self._encryption_key) != 32:
            raise SQLiteConfigurationError("SQLite encryption key must contain 32 bytes")

    def connect(self) -> sqlite3.Connection:
        lifecycle, transition = _connection_locks(self.path)
        with lifecycle:
            with transition:
                connection = sqlite3.connect(
                    self.path,
                    timeout=self.busy_timeout_ms / 1000,
                    isolation_level=None,
                    check_same_thread=False,
                    factory=_TrackedConnection,
                )
                connection._tracked_path = self.path
                connection._owner_token = self._connection_owner_token
                connection._transition_lock = transition
                with _CONNECTION_COUNTS_LOCK:
                    _CONNECTION_COUNTS[self.path] = (
                        _CONNECTION_COUNTS.get(self.path, 0) + 1
                    )
        try:
            # The last Windows connection may unlink both sidecars. Keep its
            # close out of the interval between private creation and WAL open.
            with transition if os.name == "nt" else nullcontext():
                if os.name == "nt":
                    try:
                        create_private_windows_wal_files(self.path)
                    except (OSError, PrivateFileSecurityError) as error:
                        raise SQLiteConfigurationError(
                            f"{self.store_name} SQLite private-file security failed"
                        ) from error
                self._configure_cipher(connection)
                connection.row_factory = sqlite3.Row
                connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
                journal_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if os.name == "nt":
                    # A new or converted database defers opening the WAL until
                    # its first read. Pin it before another connection can close.
                    connection.execute("PRAGMA schema_version").fetchone()
            if str(journal_mode).lower() != "wal":
                raise SQLiteConfigurationError(
                    f"{self.store_name} SQLite did not enter WAL mode: {journal_mode!r}"
                )
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute("PRAGMA foreign_keys = ON")
            if connection.execute("PRAGMA synchronous").fetchone()[0] != 2:
                raise SQLiteConfigurationError(
                    f"{self.store_name} SQLite is not synchronous=FULL"
                )
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise SQLiteConfigurationError(
                    f"{self.store_name} SQLite foreign keys are disabled"
                )
            self._private_observation_local.files = None
            connection._secured_file_identity = self._restrict_permissions()
            connection._secured_file_identities = self._private_observation_local.files
            return connection
        except BaseException:
            connection.close()
            raise

    def owns_connection(self, connection: sqlite3.Connection) -> bool:
        """Identify a live native connection opened by this exact store owner."""
        return (type(connection) is _TrackedConnection
                and connection._owner_token is self._connection_owner_token
                and connection._tracked_path == self.path
                and not connection._tracking_closed)

    def open_detached(
        self,
        path: str | Path,
        *,
        read_only: bool = False,
        isolation_level: str | None = None,
        query_only: bool = False,
    ) -> sqlite3.Connection:
        """Open an encrypted auxiliary copy under this database's key.

        Backup and migration code must use this method so SQLCipher never
        emits an unkeyed temporary database.
        """

        target = Path(path).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        location = f"{target.as_uri()}?mode=ro" if read_only else target
        connection = sqlite3.connect(
            location,
            uri=read_only,
            timeout=self.busy_timeout_ms / 1000,
            isolation_level=isolation_level,
            check_same_thread=False,
        )
        try:
            self._configure_cipher(connection)
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            if query_only:
                connection.execute("PRAGMA query_only = ON")
                if int(connection.execute("PRAGMA query_only").fetchone()[0]) != 1:
                    raise SQLiteConfigurationError("SQLite query-only mode was refused")
            return connection
        except BaseException:
            connection.close()
            raise

    def protected_encryption_key(self, *, purpose: str) -> bytes:
        """Return a current-user-wrapped copy for an encrypted backup sidecar."""

        try:
            return protect_local_secret(self._encryption_key, purpose=purpose)
        except LocalDataKeyError as error:
            raise SQLiteConfigurationError("SQLite backup key protection failed") from error

    def _configure_cipher(self, connection: sqlite3.Connection) -> None:
        _configure_connection_cipher(connection, self._encryption_key)

    @contextmanager
    def shared_reads(self) -> Iterator[None]:
        """Within this block, reads on this thread and context reuse one connection.

        Transactions still open their own connection. Tasks or threads started in
        the block open their own connections, including after the block ends.
        """
        if self._shared_read.get() is not None:
            yield
            return
        holder = [self.connect(), get_ident()]
        token = self._shared_read.set(holder)
        try:
            yield
        finally:
            self._shared_read.reset(token)
            connection, holder[0] = holder[0], None
            connection.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        holder = self._shared_read.get()
        if holder is not None and holder[0] is not None and holder[1] == get_ident():
            yield holder[0]
            return
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        """Read several related facts on one owned connection without reserving the writer."""
        connection = self.connect()
        try:
            connection.execute("PRAGMA query_only=ON")
            if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
                raise SQLiteConfigurationError("SQLite query-only mode was refused")
            connection.execute("BEGIN")
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            with self._transaction(connection, immediate=immediate):
                yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self, connection: sqlite3.Connection, *, immediate: bool) -> Iterator[sqlite3.Connection]:
        try:
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            # BEGIN IMMEDIATE forces WAL/SHM creation before caller-controlled
            # values are written, so their DACL/mode can be verified first.
            self._restrict_permissions()
            yield connection
            connection.commit()
            from app.core.lifecycle_receipts import committed
            committed(connection)
            self._restrict_permissions()
        except BaseException:
            connection.rollback()
            raise

    def read_or_transaction(
        self, read: Callable[[sqlite3.Connection], _T | None], write: Callable[[sqlite3.Connection], _T],
    ) -> _T:
        """Evaluate on a consistent, enforced read-only snapshot first.

        A read result of None requires a durable transaction. Discard the
        snapshot and re-evaluate under the ordinary write transaction on the
        same native connection; never promote a stale snapshot to a writer.
        """
        connection = self.connect()
        try:
            connection.execute("PRAGMA query_only = ON")
            if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
                raise SQLiteConfigurationError("SQLite query-only mode was refused")
            connection.execute("BEGIN")
            try:
                result = read(connection)
            finally:
                connection.rollback()
            if result is not None:
                return result
            connection.execute("PRAGMA query_only = OFF")
            if connection.execute("PRAGMA query_only").fetchone()[0] != 0:
                raise SQLiteConfigurationError("SQLite query-only mode could not be cleared")
            with self._transaction(connection, immediate=True):
                return write(connection)
        finally:
            connection.close()

    def validate_integrity(self) -> None:
        with self.read() as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise SQLiteConfigurationError(
                    f"{self.store_name} SQLite integrity check failed: {result}"
                )
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise SQLiteConfigurationError(
                    f"{self.store_name} SQLite foreign-key check failed: {violations!r}"
                )

    def _restrict_permissions(self) -> tuple[int, int]:
        return self._observe_private_files()[0]

    def _observe_private_files(self) -> tuple:
        """Freshly secure and identify the database and both WAL sidecars."""
        identities = []
        for suffix in ('', '-wal', '-shm'):
            candidate = self.path if not suffix else Path(f'{self.path}{suffix}')
            try:
                observed = private_file_identity(candidate, missing_ok=bool(suffix))
            except PrivateFileSecurityError as error:
                raise SQLiteConfigurationError(
                    f'{self.store_name} SQLite private-file security failed'
                ) from error
            identities.append(observed)
        if identities[0] is None:
            raise SQLiteConfigurationError('SQLite file disappeared during its security check')
        result = tuple(identities)
        self._private_observation_local.files = result
        return result

    @staticmethod
    def open_connection_count(path: str | Path) -> int:
        try:
            target = reject_path_aliases(path)
        except PrivateFileSecurityError:
            return 0
        with _CONNECTION_COUNTS_LOCK:
            return _CONNECTION_COUNTS.get(target, 0)

    @staticmethod
    @contextmanager
    def exclusive_lifecycle(path: str | Path) -> Iterator[Path]:
        try:
            target = reject_path_aliases(path)
        except PrivateFileSecurityError as error:
            raise SQLiteConfigurationError("SQLite path is not safe") from error
        lifecycle, _ = _connection_locks(target)
        with lifecycle:
            with _CONNECTION_COUNTS_LOCK:
                if _CONNECTION_COUNTS.get(target, 0):
                    raise StartupValidationUnavailable(
                        "SQLite lifecycle operation requires closed connections"
                    )
            yield target


class CanonicalSQLite(LocalSQLite):
    """Authoritative canonical database using full durability settings."""

    store_name = "canonical"


class AuthSQLite(LocalSQLite):
    """Authoritative local authentication database."""

    @property
    def dependency_authority_gate(self):
        """Share short dependency authority commits across owner facades."""
        with _CONNECTION_COUNTS_LOCK:
            return _DEPENDENCY_AUTHORITY_LOCKS.setdefault(self.path, RLock())

    store_name = "auth"


class ProjectionsSQLite(LocalSQLite):
    """Disposable projections database using the accepted full-sync topology."""

    store_name = "projections"

    @staticmethod
    def scan_capacity(db):
        """Independent full sums for migration, audit and recovery only."""
        return {
            'account_rows': db.execute('SELECT count(*) FROM nlp_accounts').fetchone()[0],
            'source_rows': db.execute('SELECT count(*) FROM nlp_sources').fetchone()[0],
            'record_bytes': db.execute('SELECT COALESCE(sum(length(document)),0) FROM nlp_records').fetchone()[0],
            'snapshot_bytes': sum(db.execute(f'SELECT COALESCE(sum(length(document)),0) FROM {table}').fetchone()[0]
                                  for table in ('nlp_snapshots', 'nlp_snapshot_source_pages')),
        }

    @classmethod
    def verify_capacity_in(cls, db):
        if capacity_values(db, 'analytics_capacity') != cls.scan_capacity(db):
            raise ValueError('nlp_capacity_mismatch')

    def audit_capacity(self):
        with self.transaction() as db:
            if capacity_values(db, 'analytics_capacity') == self.scan_capacity(db):
                return True
            db.execute('UPDATE analytics_capacity SET audit_failed=1')
            return False

    def recompute_capacity(self):
        with self.transaction() as db:
            values = self.scan_capacity(db)
            db.executemany('UPDATE analytics_capacity SET value=?,audit_failed=0 WHERE name=?',
                           ((value, name) for name, value in values.items()))
            self.verify_capacity_in(db)
            return values


# One class serves two derivation scopes, so its callers name the scope
# explicitly instead of relying on ``store_name``. Readers outside the runtime
# import these rather than repeating the literals.
PROJECTION_KEY_SCOPE = "projection"
ANALYTICS_PROJECTION_KEY_SCOPE = "analytics-projection"
