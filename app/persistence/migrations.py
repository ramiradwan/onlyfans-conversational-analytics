"""Forward-only, checksummed, locked, restart-safe SQLite migrations."""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable, TypeVar
from uuid import uuid4

from app.core.bootstrap_status import poll_without_progress
from app.core.lifecycle_receipts import startup_span
from app.persistence import sqlite_api as sqlite3
from app.persistence.database import (LocalSQLite, ProjectionsSQLite, _checked_capacity_rows,
                                      _checked_durable_capacity, canonical_validation_cache, mark_sound)
from app.persistence.managed_recovery import prune_managed_recovery_files, prune_replaced_migration_backups
from app.persistence.private_files import (
    PrivateFileSecurityError,
    apply_private_directory_security,
    apply_private_file_security,
    private_file_identity,
    sync_directory,
    sync_file,
)


_ValidatedReadResult = TypeVar("_ValidatedReadResult")


MIGRATION_NAME = re.compile(r"^(?P<version>[0-9]{4})_(?P<name>[a-z0-9_]+)\.sql$")
TRANSACTION_CONTROL = re.compile(
    r"\A\s*(?:(?:--[^\r\n]*)(?:\r?\n|\Z)\s*)*"
    r"(?:BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE)\b",
    re.IGNORECASE,
)
CANONICAL_MIGRATIONS_DIR = Path(__file__).with_name("sql")
_CATCHUP_V9_CHECKSUM = "16dd7b5eabaff870a1313140123cd3081ccd50790ea1d3c3f6bf5dfadfbf7239"
_ANALYTICS_V9_CHECKSUM = "74043156dce6ef81f2fca8db3d4ccd47772f2cd862afdbd05baf00d621b4a772"


class MigrationError(RuntimeError):
    """Base class for canonical migration failures."""


class MigrationIntegrityError(MigrationError):
    """A completed SQLite check reported invalid storage."""


class DamagedPagesError(sqlite3.DatabaseError):
    """The file holds pages that its key doesn't authenticate."""

    sqlite_errorcode = sqlite3.SQLITE_CORRUPT


class MigrationFileChangedError(MigrationError):
    """A different file was observed during startup migration."""


class MigrationChecksumError(MigrationError):
    """An applied migration no longer matches the signed release catalog."""


class SchemaCompatibilityError(MigrationError):
    """The database ledger is missing, inconsistent, or newer than this binary."""


class NewerSchemaError(SchemaCompatibilityError):
    """A newer version of the app last wrote the database."""


class MigrationLockError(MigrationError):
    """Another Brain or updater owns the installation migration lock."""


class MigrationCancelled(MigrationError):
    """The owning process cancelled at a safe migration boundary."""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str
    checksum: str


@dataclass(frozen=True, slots=True)
class SchemaInspection:
    """Compatibility of an existing store; inspection executes no migration."""

    current_version: int
    target_version: int
    pending_versions: tuple[int, ...]


_PROCESS_MIGRATION_MUTEXES: dict[str, threading.Lock] = {}
_PROCESS_MIGRATION_MUTEXES_GUARD = threading.Lock()
_STARTUP_CANCELLATION: ContextVar[Callable[[], bool] | None] = ContextVar("startup_migration_cancellation", default=None)
_RETAINED_HISTORY: ContextVar[dict | None] = ContextVar("retained_history", default=None)


def retained_files(path: Path):
    """Observe the database and any committed journal under the startup writer lease."""
    def stamp(file):
        stat = file.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    try:
        wal = stamp(path.with_name(path.name + "-wal"))
    except FileNotFoundError:
        wal = None
    return stamp(path), wal if wal and wal[2] else None


def admit_history(path: Path, files):
    history = _RETAINED_HISTORY.get()
    if history is not None and path in history:
        history[path] = files


def _consume_history(path: Path) -> bool:
    history = _RETAINED_HISTORY.get()
    if not history or path not in history:
        return False
    return history.pop(path) == retained_files(path)


@contextmanager
def startup_migration_supervision(should_cancel: Callable[[], bool], *, retained_history: tuple[Path, ...] = ()):
    """Carry parent observation through ordinary constructors and ASGI startup."""
    history = _RETAINED_HISTORY.set(dict.fromkeys(retained_history))
    inherited = _STARTUP_CANCELLATION.get()
    token = _STARTUP_CANCELLATION.set(
        should_cancel if inherited is None else lambda: should_cancel() or inherited()
    )
    try:
        yield
    finally:
        _STARTUP_CANCELLATION.reset(token)
        _RETAINED_HISTORY.reset(history)


def is_unreadable(error: BaseException) -> bool:
    """Whether SQLite can't read the file as a database. A lock, a disk error or an unknown schema is not that."""
    return isinstance(error, sqlite3.DatabaseError) and (
        (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB))


def can_pass(error: BaseException) -> bool:
    """Whether another attempt can get past the error: a lock or a disk error, never what a file holds."""
    lasting = sqlite3.SQLITE_ERROR, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB
    return any(
        isinstance(cause, (OSError, MigrationLockError, MigrationFileChangedError))
        and not isinstance(cause, FileNotFoundError)
        or isinstance(cause, sqlite3.OperationalError)
        and (getattr(cause, "sqlite_errorcode", None) or sqlite3.SQLITE_ERROR) & 0xFF not in lasting
        for cause in (error, error.__cause__))


@contextmanager
def naming_damaged_pages(connection, should_cancel):
    """Report damaged pages as such. SQLCipher gives most of them a general error or a failed check."""
    try:
        yield
    except (sqlite3.DatabaseError, MigrationIntegrityError) as error:
        if isinstance(error, sqlite3.DatabaseError) and getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
            raise
        try:
            # This reads the whole file, and SQLite can't interrupt it.
            damaged = not should_cancel() and connection.execute("PRAGMA cipher_integrity_check").fetchone() is not None
        except sqlite3.DatabaseError:
            damaged = False
        if should_cancel():
            raise MigrationCancelled("startup maintenance cancelled") from None
        if not damaged:
            raise
        raise DamagedPagesError("database disk image is malformed") from error


@contextmanager
def cancellable_sql(connection, should_cancel):
    connection.set_progress_handler(lambda: int(should_cancel()), 1000)
    try:
        yield
    except sqlite3.DatabaseError:
        if should_cancel():
            raise MigrationCancelled("startup maintenance cancelled")
        raise
    finally:
        connection.set_progress_handler(None, 0)


def copy_with_progress(source, destination, should_cancel):
    remaining_pages = None

    def progress(status, remaining, _total):
        nonlocal remaining_pages
        if status != sqlite3.SQLITE_OK or (remaining_pages is not None and remaining >= remaining_pages):
            if poll_without_progress(should_cancel):
                raise MigrationCancelled("startup maintenance cancelled")
            return
        remaining_pages = remaining
        if should_cancel():
            raise MigrationCancelled("startup maintenance cancelled")

    source.backup(destination, pages=1024, progress=progress)
    if should_cancel():
        raise MigrationCancelled("startup maintenance cancelled")


def process_migration_mutex(lock_path: str | Path) -> threading.Lock:
    """Return the process-wide mutex covering one installation lock path.

    The installation lock excludes other processes and reports contention as a
    refusal. Threads of one process share that single lock file, so they are
    serialized here first and reach the file lock one at a time.
    """

    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The same file reaches callers under different spellings: short 8.3
    # components, unresolved links, and mixed case. Key on the resolved name so
    # every spelling selects one mutex.
    key = os.path.normcase(str(path.parent.resolve() / path.name))
    with _PROCESS_MIGRATION_MUTEXES_GUARD:
        mutex = _PROCESS_MIGRATION_MUTEXES.get(key)
        if mutex is None:
            mutex = threading.Lock()
            _PROCESS_MIGRATION_MUTEXES[key] = mutex
    return mutex


class InstallationMigrationLock:
    """A small cross-platform advisory lock held for the complete migration run."""

    def __init__(self, path: Path, *, timeout_seconds: float = 0.0) -> None:
        self.path = path
        self.timeout_seconds = timeout_seconds
        self._handle: BinaryIO | None = None

    def __enter__(self) -> "InstallationMigrationLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            apply_private_file_security(self.path)
        except PrivateFileSecurityError as error:
            handle.close()
            raise MigrationLockError(
                "migration lock private-file security failed"
            ) from error
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    lock_flags = (
                        fcntl.LOCK_EX  # type: ignore[attr-defined]
                        | fcntl.LOCK_NB  # type: ignore[attr-defined]
                    )
                    fcntl.flock(  # type: ignore[attr-defined]
                        handle.fileno(), lock_flags
                    )
                self._handle = handle
                return self
            except OSError as error:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise MigrationLockError(
                        f"migration lock is already held: {self.path}"
                    ) from error
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    def __exit__(self, exc_type, exc, traceback) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
        handle.close()


def read_migration_sources(directory: Path) -> tuple[tuple[str, bytes], ...]:
    if not directory.is_dir():
        raise MigrationError(f"migration directory is missing: {directory}")
    with os.scandir(directory) as entries:
        filenames = sorted(entry.name for entry in entries if entry.is_file())
    sources = []
    for filename in filenames:
        match = MIGRATION_NAME.fullmatch(filename)
        if match is None:
            if Path(filename).suffix == ".sql":
                raise MigrationError(f"invalid migration filename: {filename}")
            continue
        sources.append((filename, (directory / filename).read_bytes()))
    return tuple(sources)


def _read_migrations(directory: Path) -> list[Migration]:
    return _parse_migration_sources(read_migration_sources(directory))


def _parse_migration_sources(sources: tuple[tuple[str, bytes], ...]) -> list[Migration]:
    migrations: list[Migration] = []
    for filename, raw in sources:
        match = MIGRATION_NAME.fullmatch(filename)
        assert match is not None
        sql = raw.decode("utf-8")
        if TRANSACTION_CONTROL.search(sql):
            raise MigrationError(
                f"migration {filename} must not manage its own transaction"
            )
        migrations.append(
            Migration(
                version=int(match.group("version")),
                name=match.group("name"),
                sql=sql,
                checksum=hashlib.sha256(raw).hexdigest(),
            )
        )
    return migrations


def _validate_catalog_sequence(migrations: list[Migration]) -> list[Migration]:
    if not migrations:
        raise MigrationError("the canonical migration catalog is empty")
    versions = [item.version for item in migrations]
    expected = list(range(1, len(migrations) + 1))
    if versions != expected:
        raise MigrationError(
            f"migration versions must be contiguous from 0001: {versions!r}"
        )
    return migrations


def load_migration_catalog(
    migrations_dir: str | Path | None = None,
) -> list[Migration]:
    """Load and checksum one contiguous catalog without inspecting a database."""

    return _validate_catalog_sequence(
        _read_migrations(Path(migrations_dir or CANONICAL_MIGRATIONS_DIR))
    )


def resolve_migration_catalog(
    connection: sqlite3.Connection,
    migrations_dir: str | Path | None = None,
) -> list[Migration]:
    """Select an exact canonical history; callers still validate its full ledger.

    Both audited v9 histories are immutable. Their missing feature is applied at
    v10, and v11 onward is shared. Selection never rewrites ledger rows, executes
    SQL migrations, or changes custom/authentication/projection catalogs.
    """

    directory = Path(migrations_dir or CANONICAL_MIGRATIONS_DIR)
    catalog = load_migration_catalog(directory)
    if directory.resolve() != CANONICAL_MIGRATIONS_DIR.resolve():
        return catalog
    legacy = _read_migrations(directory / "legacy_analytics_v9")
    default_pair = [(m.version, m.name, m.checksum) for m in catalog[8:10]]
    legacy_pair = [(m.version, m.name, m.checksum) for m in legacy]
    if default_pair != [
        (9, "message_catchup", _CATCHUP_V9_CHECKSUM),
        (10, "analytics_source_tokens", _ANALYTICS_V9_CHECKSUM),
    ] or legacy_pair != [
        (9, "analytics_source_tokens", _ANALYTICS_V9_CHECKSUM),
        (10, "message_catchup", _CATCHUP_V9_CHECKSUM),
    ]:
        raise MigrationChecksumError("canonical v9 compatibility resources differ")
    legacy_catalog = _validate_catalog_sequence(catalog[:8] + legacy + catalog[10:])
    row = connection.execute(
        "SELECT name, checksum FROM schema_migrations WHERE version=9"
    ).fetchone()
    if row is None or tuple(row) == ("message_catchup", _CATCHUP_V9_CHECKSUM):
        return catalog
    if tuple(row) == ("analytics_source_tokens", _ANALYTICS_V9_CHECKSUM):
        return legacy_catalog
    raise MigrationChecksumError("canonical migration 0009 checksum/name mismatch")


class MigrationRunner:
    """Validate and apply an ordered SQL catalog to one canonical database."""

    def __init__(
        self,
        database: LocalSQLite,
        *,
        migrations_dir: str | Path | None = None,
        lock_path: str | Path | None = None,
        backups_dir: str | Path | None = None,
        lock_timeout_seconds: float = 0.0,
        should_cancel: Callable[[], bool] | None = None,
    ) -> None:
        self.database = database
        self.migrations_dir = Path(migrations_dir or Path(__file__).with_name("sql"))
        self.lock_path = Path(
            lock_path or database.path.parent / ".bridge-installation-migration.lock"
        )
        self.backups_dir = Path(backups_dir or database.path.parent / "backups")
        self.lock_timeout_seconds = lock_timeout_seconds
        self.last_backup_path: Path | None = None
        self.should_cancel = should_cancel or _STARTUP_CANCELLATION.get() or (lambda: False)

    def _check_cancellation(self) -> None:
        if self.should_cancel():
            raise MigrationCancelled("startup maintenance cancelled")

    @contextmanager
    def _supervised_read(self):
        """Only a store that can be made again names its damaged pages."""
        rebuildable = isinstance(self.database, ProjectionsSQLite)
        with (self.database.fresh(create=True) as connection, cancellable_sql(connection, self.should_cancel),
              naming_damaged_pages(connection, self.should_cancel) if rebuildable else nullcontext()):
            yield connection

    def run(self) -> list[int]:
        self._check_cancellation()
        with process_migration_mutex(self.lock_path), InstallationMigrationLock(
            self.lock_path, timeout_seconds=self.lock_timeout_seconds
        ), self.database.nothing_kept():
            admitted = _consume_history(self.database.path)
            with self._supervised_read() as connection:
                completed, validated = self._process_migrations(connection, admitted=admitted)
                self._check_cancellation()
                if not validated:
                    connection.execute("BEGIN")
                    try:
                        self._validate_database(connection)
                    finally:
                        connection.rollback()
                mark_sound(self.database.path)
                return completed

    @classmethod
    def inspect(cls, connection: sqlite3.Connection, *, migrations_dir: str | Path | None = None) -> SchemaInspection:
        """Validate an existing read-only snapshot without creating a ledger.

        The startup owner supplies the keyed connection before constructing a
        store. A missing ledger is retained incompatible state, never evidence
        of a fresh installation. This reuses the exact lineage and checksum
        admission used by the forward runner.
        """
        inspection = cls.inspect_lineage(connection, migrations_dir=migrations_dir)
        cls._validate_database(connection)
        return inspection

    @classmethod
    def inspect_lineage(cls, connection: sqlite3.Connection, *,
                        migrations_dir: str | Path | None = None) -> SchemaInspection:
        """Check the migration ledger before scheduling physical admission."""
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone() is None:
            raise SchemaCompatibilityError("existing database migration ledger is missing")
        catalog = resolve_migration_catalog(connection, migrations_dir)
        applied = cls._validate_applied(connection, catalog)
        return SchemaInspection(
            current_version=max(applied, default=0),
            target_version=catalog[-1].version,
            pending_versions=tuple(item.version for item in catalog if item.version not in applied),
        )

    def run_with_validated_read(
        self,
        reader: Callable[[sqlite3.Connection], _ValidatedReadResult],
    ) -> tuple[list[int], _ValidatedReadResult]:
        """Read startup rows after admission under the root lease or local validation.

        The callback runs while BEGIN IMMEDIATE excludes concurrent writers. It
        may only read, cannot finish or replace that transaction, and must
        materialize its result. The snapshot and owned connection close before
        results return, so recovery writes run afterward without reusable proof.
        """

        with process_migration_mutex(self.lock_path), InstallationMigrationLock(
            self.lock_path, timeout_seconds=self.lock_timeout_seconds
        ), self.database.exclusive_lifecycle(self.database.path):
            admitted = _consume_history(self.database.path)
            before_open = private_file_identity(self.database.path, missing_ok=not admitted,
                                                repair_permissions=not admitted)
            with self._supervised_read() as connection:
                identity = getattr(connection, "_secured_file_identity", None)
                if identity is None:
                    raise MigrationError("startup validation file identity unavailable")
                if before_open is not None and identity != before_open:
                    raise MigrationFileChangedError("startup validation file changed during opening")
                self._require_startup_file(identity)
                completed, validated = self._process_migrations(connection, admitted=admitted)
                self._require_startup_file(identity)
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute("PRAGMA query_only = ON")
                    self._require_startup_snapshot(connection, identity)
                    if not validated:
                        self._validate_database(connection)
                    self._require_startup_snapshot(connection, identity)
                    mark_sound(self.database.path)
                    rejected = False

                    def authorize(action, *_details):
                        nonlocal rejected
                        if action in (
                            sqlite3.SQLITE_SELECT,
                            sqlite3.SQLITE_READ,
                            sqlite3.SQLITE_FUNCTION,
                        ):
                            return sqlite3.SQLITE_OK
                        rejected = True
                        return sqlite3.SQLITE_DENY

                    connection.set_authorizer(authorize)
                    try:
                        result = reader(connection)
                    finally:
                        connection.set_authorizer(None)
                    if rejected:
                        raise MigrationError("startup validation reader changed its scope")
                    self._require_startup_snapshot(connection, identity)
                    return completed, result
                finally:
                    if connection.in_transaction:
                        connection.rollback()

    def _require_startup_file(self, identity: tuple[int, int]) -> None:
        if self.database._restrict_permissions() != identity:
            raise MigrationFileChangedError("startup validation file was replaced")

    def _require_startup_snapshot(
        self, connection: sqlite3.Connection, identity: tuple[int, int]
    ) -> None:
        if not connection.in_transaction or (
            int(connection.execute("PRAGMA query_only").fetchone()[0]) != 1
        ):
            raise MigrationError("startup validation snapshot is invalid")
        self._require_startup_file(identity)

    def _process_migrations(self, connection: sqlite3.Connection, *, admitted: bool) -> tuple[list[int], bool]:
        """Return applied versions and whether validation covers the resulting store."""
        self._check_cancellation()
        with startup_span("startup.migration_ledger_validation"):
            self._ensure_ledger(connection)
            creating = self._is_new(connection)
            if creating:
                # Another connection can fill the file until this one holds the write lock.
                connection.execute("BEGIN IMMEDIATE")
                creating = self._is_new(connection)
                if not creating:
                    connection.rollback()
            catalog = self._load_catalog(connection)
            applied = self._validate_applied(connection, catalog)
            pending = [item for item in catalog if item.version not in applied]
        if pending and not creating:
            self._check_cancellation()
            with startup_span("startup.migration_backup"):
                self.last_backup_path = self._backup(
                    connection, applied, catalog[-1].version
                )
        completed: list[int] = []
        # One transaction for the whole catalog leaves the file either new or complete.
        with (startup_span("startup.migrations", pending_count=len(pending)),
              connection if creating else nullcontext()):
            for migration in pending:
                # The progress handler can cancel uncommitted work; _apply
                # rolls back that transaction before cancellation returns.
                self._check_cancellation()
                self._apply(connection, migration)
                completed.append(migration.version)
            if creating:
                # A new file never held the graph this view marks for compaction.
                connection.execute("DROP VIEW IF EXISTS inbox_compaction_pending")
        if completed:
            with startup_span("startup.migration_ledger_validation"):
                self._validate_applied(connection, catalog)
        if connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='view' AND name='inbox_compaction_pending'"
        ).fetchone():
            if applied:
                self._compact_graph_retirement(connection)
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("DROP VIEW inbox_compaction_pending")
                self._validate_database(connection)
            return completed, True
        return completed, admitted and not completed and connection._opened_in_wal

    def _compact_graph_retirement(self, connection: sqlite3.Connection) -> None:
        if not connection.execute("PRAGMA freelist_count").fetchone()[0]:
            return
        with startup_span("startup.migration_compaction"):
            identity = connection._secured_file_identity
            if identity is None or connection.execute("PRAGMA secure_delete").fetchone()[0] != 1:
                raise MigrationError("graph retirement compaction requires a secured file")
            self._require_startup_file(identity)
            if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise MigrationError("graph retirement checkpoint is busy")
            connection.execute("VACUUM")
            if connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise MigrationError("graph retirement compaction checkpoint is busy")
            self._require_startup_file(identity)
            if connection.execute("PRAGMA secure_delete").fetchone()[0] != 1:
                raise MigrationError("graph retirement compaction changed secure deletion")

    def _load_catalog(self, connection: sqlite3.Connection | None = None) -> list[Migration]:
        if connection is None:
            return load_migration_catalog(self.migrations_dir)
        return resolve_migration_catalog(connection, self.migrations_dir)

    @staticmethod
    def _ensure_ledger(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                checksum TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )

    @staticmethod
    def _is_new(connection: sqlite3.Connection) -> bool:
        """Whether the file holds nothing, or nothing but an empty ledger."""
        objects = {tuple(row) for row in connection.execute("SELECT type,name FROM sqlite_schema")}
        return not objects or (
            objects == {("table", "schema_migrations"), ("index", "sqlite_autoindex_schema_migrations_1")}
            and connection.execute("SELECT 1 FROM schema_migrations").fetchone() is None)

    @staticmethod
    def _validate_applied(
        connection: sqlite3.Connection, catalog: list[Migration]
    ) -> dict[int, sqlite3.Row]:
        rows = connection.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        versions = [row["version"] for row in rows]
        if (any(type(version) is not int for version in versions)
                or versions != list(range(1, len(rows) + 1))):
            raise SchemaCompatibilityError(
                f"migration ledger is not contiguous: {versions!r}"
            )
        by_version = {item.version: item for item in catalog}
        applied = {row["version"]: row for row in rows}
        for version, row in applied.items():
            migration = by_version.get(version)
            if migration is None:
                raise NewerSchemaError(
                    f"database schema version {version} is newer or missing from this binary"
                )
            if row["name"] != migration.name or row["checksum"] != migration.checksum:
                raise MigrationChecksumError(
                    f"applied migration {version:04d}_{row['name']} checksum/name mismatch"
                )
        user_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        ledger_version = max(versions, default=0)
        if user_version != ledger_version:
            raise SchemaCompatibilityError(
                f"PRAGMA user_version {user_version} conflicts with ledger {ledger_version}"
            )
        if 30 in applied and by_version[30].name == "canonical_change_record":
            MigrationRunner._validate_change_record(connection, *(by_version[n] for n in sorted(applied) if n >= 30))
        return applied

    @staticmethod
    def _validate_change_record(connection: sqlite3.Connection, *migrations: Migration) -> None:
        expected = {}
        for migration in migrations:
            for statement in sqlite3.script_statements(migration.sql):
                match = re.search(r"^(CREATE|DROP) (?:TABLE|INDEX|VIEW|TRIGGER) (canonical_change_\w+)\b",
                                  statement, re.MULTILINE)
                if match:
                    action, name = match.groups()
                    if action == "DROP":
                        expected.pop(name, None)
                    else:
                        expected[name] = statement[match.start():-1]  # Omit comments and the terminating semicolon.
        installed = dict(connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE name GLOB 'canonical_change_*'"
        ))
        if not expected or installed != expected:
            raise MigrationChecksumError("canonical change record definitions differ from migration 0030")

    def _backup(
        self,
        source: sqlite3.Connection,
        applied: dict[int, sqlite3.Row],
        target_version: int,
    ) -> Path:
        try:
            self.backups_dir.mkdir(parents=True)
        except FileExistsError:
            if not self.backups_dir.is_dir():
                raise
        else:
            # An elevated token's default ACL can make this new runtime-owned
            # container Administrator-only. Bind it to the effective user;
            # existing containers remain outside creation-time hardening.
            apply_private_directory_security(self.backups_dir)
        current_version = max(applied, default=0)
        created_at = datetime.now(timezone.utc)
        timestamp = created_at.strftime("%Y%m%dT%H%M%S%fZ")
        destination = self.backups_dir / (
            f"{self.database.path.name}.schema-v{current_version}-to-v{target_version}."
            f"{timestamp}-{uuid4().hex[:8]}.bak"
        )
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        try:
            backup = self.database.open_detached(temporary)
            try:
                apply_private_file_security(temporary)
                copy_with_progress(source, backup, self.should_cancel)
            finally:
                backup.close()
            apply_private_file_security(temporary)
            verification = self.database.open_detached(temporary)
            try:
                with cancellable_sql(verification, self.should_cancel):
                    result = verification.execute("PRAGMA integrity_check").fetchone()[0]
                if result != "ok":
                    raise MigrationError(
                        f"pre-migration backup verification failed: {result}"
                    )
            finally:
                verification.close()
            sync_file(temporary)
            os.replace(temporary, destination)
            apply_private_file_security(destination)
            sync_directory(destination.parent)
            prune_replaced_migration_backups(destination)
            prune_managed_recovery_files(destination.parent, now=created_at)
        except PrivateFileSecurityError as error:
            temporary.unlink(missing_ok=True)
            raise MigrationError(
                "pre-migration backup private-file security failed"
            ) from error
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return destination

    @staticmethod
    def _apply(connection: sqlite3.Connection, migration: Migration) -> None:
        """Commit one migration, or run it in the transaction the caller already holds."""
        creating = connection.in_transaction
        # A migration can bind its writes to the same application clock as its ledger entry.
        applied_at = datetime.now(timezone.utc).isoformat()
        try:
            if not creating:
                connection.execute("BEGIN IMMEDIATE")
            for statement in sqlite3.script_statements(migration.sql):
                connection.execute(statement, {"applied_at": applied_at})
            connection.execute(
                "INSERT INTO schema_migrations(version, name, checksum, applied_at) VALUES (?,?,?,?)",
                (migration.version, migration.name, migration.checksum, applied_at),
            )
            connection.execute(f"PRAGMA user_version = {migration.version}")
            if migration.name == "canonical_change_record":
                MigrationRunner._validate_change_record(connection, migration)
            elif migration.name in ("deletion_scope", "reading_progress", "erase_deleted_messages"):
                from app.persistence.database import finish_canonical_change_record
                finish_canonical_change_record(connection)
            elif migration.name in ("knowledge_capacity_accounting", "analytics_change_tracking"):
                from app.persistence.contributions import ContributionRepository
                try:
                    # Later migrations have not run yet. Verify the values in the creating transaction.
                    values = _checked_capacity_rows(connection, 'canonical_capacity',
                                                    creating_version=migration.version)
                    if (values['job_rows'], values['storage_units']) != ContributionRepository._scan_capacity(connection):
                        raise ValueError('knowledge_capacity_mismatch')
                except ValueError as error:
                    raise MigrationError("canonical capacity verification failed") from error
            elif migration.name in ("durable_analysis_results", "knowledge_legacy_closed", "archive_results"):
                from app.persistence.contributions import ContributionRepository
                try:
                    values = _checked_capacity_rows(connection, 'canonical_capacity') | _checked_durable_capacity(connection)
                    if values != ContributionRepository._scan_all_capacity(connection):
                        raise ValueError('knowledge_capacity_mismatch')
                except ValueError as error:
                    raise MigrationError("durable result capacity verification failed") from error
            elif migration.name in ("findings_capacity", "findings_reports", "report_subjects", "archive_report"):
                try:
                    values = _checked_capacity_rows(connection, 'analytics_capacity',
                                                    creating_version=migration.version)
                    if values != ProjectionsSQLite.scan_capacity(connection):
                        raise ValueError('nlp_capacity_mismatch')
                except ValueError as error:
                    raise MigrationError("findings capacity verification failed") from error
            if not creating:
                connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise

    @staticmethod
    def _validate_database(connection: sqlite3.Connection) -> None:
        with startup_span("startup.migration_integrity"):
            integrity = connection.execute("PRAGMA integrity_check").fetchall()
        if len(integrity) != 1 or integrity[0][0] != "ok":
            raise MigrationIntegrityError(f"post-migration integrity check failed: {integrity!r}")
        with startup_span("startup.migration_foreign_keys"):
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise MigrationIntegrityError(
                f"post-migration foreign-key check failed: {violations!r}"
            )


class CanonicalMigrationRunner(MigrationRunner):
    """The canonical store's runner, for its opener and for desktop maintenance."""

    @staticmethod
    def _validate_database(connection) -> None:
        with canonical_validation_cache(connection):
            MigrationRunner._validate_database(connection)
