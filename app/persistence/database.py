"""Connection management for independently scoped local SQLite files."""

from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from copy import copy
from functools import wraps
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
from threading import Event, Lock, RLock, current_thread, get_ident, local
from time import monotonic
from typing import Any, Callable, Iterator, NamedTuple, TypeVar
from weakref import ref

from app.core.readiness import erasure_due, then_look_again
from app.persistence import sqlite_api as sqlite3
from app.persistence.deletion_scope import retention_utc_us, retention_utc_us_or_null, sent_before_deletion
from app.persistence.message_observations import merge_observation
from app.persistence.private_files import (
    PrivateFileSecurityError,
    create_private_windows_wal_files,
    private_file_identity,
    reject_path_aliases,
)
from app.persistence.store_writer import StoreWriter
from app.security.local_data_key import (
    LocalDataKeyError,
    database_key,
    protect_local_secret,
)


ANALYTICS_BACKUP_SCHEMA_VERSIONS = (38, 39, 40, 41, 42, 43, 44, 46, 47, 49, 50, 51, 52, 53, 54)
BUILT_IN_GRAPH_RETIREMENT_VERSION = 43
_LEGACY_ANALYTICS_CAPACITY_RULES = (
    "name GLOB 'analytics_capacity_*' OR name IN "
    "('nlp_records_immutable','nlp_snapshots_immutable','nlp_source_page_immutable')"
)
_REPORT_CAPACITY_RULES = (
    "name GLOB 'analytics_capacity_*' OR name GLOB 'nlp_subject_*' "
    "OR name GLOB 'nlp_report_fan_coverage_*' OR name GLOB 'nlp_report_task_coverage_*' "
    "OR name GLOB 'nlp_report_finding_check_*'"
)


# Only installed schemas with the complete set of contributing rules may admit work.
_CAPACITY = {
    'canonical_capacity': (
        (29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50), 'knowledge', ('job_rows', 'storage_units'),
        "name GLOB 'canonical_capacity_*' OR name GLOB 'analytics_change_findings_selections_*'",
        'e60088f473aaab11d6f0bccfac9c5815a06f782cdc790807360ae4e4daa404ce',
    ),
    'analytics_capacity': (
        (BUILT_IN_GRAPH_RETIREMENT_VERSION, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55), 'nlp', ('account_rows', 'literal_bytes', 'record_bytes', 'report_rows', 'source_rows'),
        _REPORT_CAPACITY_RULES,
        '97144bd4d154b7a2b89fb6961df138f6b0aed5faf0fb485e2aa757edc6381567',
    ),
}
_DURABLE_CATALOG_SHA256 = {
    26: '22c6c449fca3f2739dd1d5e86a97a70251778bafc04eeacfbb2c6c65d14e6c8c',
    27: '22c6c449fca3f2739dd1d5e86a97a70251778bafc04eeacfbb2c6c65d14e6c8c',
    28: '4bc3e843001be1c43a1b19d55e0178c9f9a3819451c49a6d2230485190e72b56',
    29: '4a29c20aae6832198c3d95df10b1b5dd7a67a25ad5cebffd77ed99c7cf865366',
    30: '4a29c20aae6832198c3d95df10b1b5dd7a67a25ad5cebffd77ed99c7cf865366',
    31: '4a29c20aae6832198c3d95df10b1b5dd7a67a25ad5cebffd77ed99c7cf865366',
    32: '799847f625a085910be08826ab4b1fa59b45c70993998a8e2885f1dc121a09c3',
    33: '799847f625a085910be08826ab4b1fa59b45c70993998a8e2885f1dc121a09c3',
    34: '799847f625a085910be08826ab4b1fa59b45c70993998a8e2885f1dc121a09c3',
    35: '799847f625a085910be08826ab4b1fa59b45c70993998a8e2885f1dc121a09c3',
    36: '799847f625a085910be08826ab4b1fa59b45c70993998a8e2885f1dc121a09c3',
    37: '799847f625a085910be08826ab4b1fa59b45c70993998a8e2885f1dc121a09c3',
    38: '799847f625a085910be08826ab4b1fa59b45c70993998a8e2885f1dc121a09c3',
    39: '799847f625a085910be08826ab4b1fa59b45c70993998a8e2885f1dc121a09c3',
    40: '799847f625a085910be08826ab4b1fa59b45c70993998a8e2885f1dc121a09c3',
    41: '2611be6d01d317a40ccf739232b3d852fe4dec8d23da96c6f88942dfdd591836',
    42: '2611be6d01d317a40ccf739232b3d852fe4dec8d23da96c6f88942dfdd591836',
    43: '2611be6d01d317a40ccf739232b3d852fe4dec8d23da96c6f88942dfdd591836',
    44: '2611be6d01d317a40ccf739232b3d852fe4dec8d23da96c6f88942dfdd591836',
    45: '2611be6d01d317a40ccf739232b3d852fe4dec8d23da96c6f88942dfdd591836',
    46: '2611be6d01d317a40ccf739232b3d852fe4dec8d23da96c6f88942dfdd591836',
    47: '2611be6d01d317a40ccf739232b3d852fe4dec8d23da96c6f88942dfdd591836',
    48: '2611be6d01d317a40ccf739232b3d852fe4dec8d23da96c6f88942dfdd591836',
    49: 'c5a8af8bc874fcf794658ee0131110c1522047348963b7bca5dc3b0b4680f7d7',
    50: 'c5a8af8bc874fcf794658ee0131110c1522047348963b7bca5dc3b0b4680f7d7',
}
_DURABLE_CAPACITY_NAMES = ('live_jobs', 'live_bytes', 'exempt_bytes', 'compact_bytes')


def capacity_values(db, table):
    """Check all rules and budgets on the connection that owns admission."""
    versions, owner, *_ = _CAPACITY[table]
    if db.execute('PRAGMA user_version').fetchone()[0] not in versions:
        raise ValueError(f'{owner}_capacity_catalog')
    values = _checked_capacity_rows(db, table)
    if table == 'canonical_capacity':
        values.update(_checked_durable_capacity(db))
    return values


def _checked_durable_capacity(db):
    digest = hashlib.sha256(b'knowledge-durable-catalog.v1\0')
    for kind, name, sql in db.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL "
        "AND (name GLOB 'knowledge_*' OR name IN "
        "('text_analysis_job_retire','text_analysis_intent_receipt','text_analysis_intent_immutable',"
        "'text_analysis_job_state')) ORDER BY type,name"
    ):
        digest.update((kind + '\0' + name + '\0' + sql.replace('\r\n', '\n') + '\0').encode())
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if digest.hexdigest() != _DURABLE_CATALOG_SHA256.get(version):
        raise ValueError('knowledge_durable_catalog')
    rows = db.execute('SELECT singleton,live_jobs,live_bytes,exempt_bytes,compact_bytes FROM knowledge_meter').fetchall()
    if (len(rows) != 1 or rows[0][0] != 1 or any(type(v) is not int or v < 0 for v in rows[0][1:])
            or db.execute('SELECT 1 FROM knowledge_retiring LIMIT 1').fetchone()):
        raise ValueError('knowledge_capacity_invalid')
    return dict(zip(_DURABLE_CAPACITY_NAMES, rows[0][1:], strict=True))


def _checked_capacity_rows(db, table, *, creating_version=None):
    _, owner, names, predicate, digest = _CAPACITY[table]
    if table == 'canonical_capacity' and creating_version == 23:
        predicate = "name GLOB 'canonical_capacity_*'"
        digest = 'c4330d7deecf6d782f9e734d7092e5ce6c44561ea39633bcc423ead328e4cb03'
    if table == 'analytics_capacity' and creating_version in (37, 38):
        predicate = _LEGACY_ANALYTICS_CAPACITY_RULES
    if table == 'analytics_capacity' and creating_version == 37:
        names = ('account_rows', 'record_bytes', 'snapshot_bytes', 'source_rows')
        digest = '3dbb8985d48aaca6e6a9dcf4ae562c9bf4c9eef2defa3e58e405cdead62ebdca'
    if table == 'analytics_capacity' and creating_version == 38:
        names = ('account_rows', 'literal_bytes', 'record_bytes', 'report_rows', 'snapshot_bytes', 'source_rows')
        digest = '1024e990d4ca96ae770983899888d98abb82e504311c1d24d42bdf9803b081f4'
    if table == 'analytics_capacity' and (creating_version or db.execute("PRAGMA user_version").fetchone()[0]) == 55:
        names = ('account_rows', 'literal_bytes', 'queue_locator_bytes', 'record_bytes', 'report_locator_bytes',
                 'report_rows', 'source_rows')
        digest = '5c5bedbfb54b14e5bb9ad19bdd108d2d9d30ef7e3aa96d2b3bf129d8a6a454b9'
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


_T = TypeVar('_T')


class SQLiteConfigurationError(RuntimeError):
    """Raised when SQLite cannot provide the required durability profile."""


class SQLiteFileChangedError(SQLiteConfigurationError):
    """A fresh file observation differs from the open store identity."""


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
    canonical: bool = False,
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
        if canonical:
            _configure_constraints(connection, "canonical")
        return connection
    except BaseException:
        connection.close()
        raise


INBOX_SPACE = " \t\n\r\f\v\u00a0\ufeff\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"


def inbox_title(row):
    return (row["display_name"] or "").strip(INBOX_SPACE) or (
        f"Fan {row['platform_user_id']}" if row["platform_user_id"] else "Unknown fan")


def inbox_rank(document: str) -> bytes:
    """Match the inbox's millisecond order and UTF-16 title and identifier ties."""
    import json
    row = json.loads(document)
    stamp = row["last_message_at"] or (row["latest_message"] or {}).get("sent_at")
    if not stamp:
        # Undated pairs retain the snapshot's identifier order.
        return b"\xff" * 8 + row["conversation_id"].encode()
    time = (1 << 63) - retention_utc_us(stamp) // 1000
    title = inbox_title(row)
    prefix = title.lower().encode("utf-16-be").hex().encode("ascii")
    return time.to_bytes(8, "big") + prefix + b"!" + row["conversation_id"].encode("utf-16-be")


def _require_query_only(connection):
    connection.execute("PRAGMA query_only=ON")
    if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
        raise SQLiteConfigurationError("SQLite query-only mode was refused")


def _configure_constraints(connection: sqlite3.Connection, store_name: str) -> None:
    if store_name == "projections":
        connection.create_function("inbox_rank", 1, inbox_rank, deterministic=True)
    if store_name == "canonical":
        connection.create_function("merge_observation", 2, merge_observation, deterministic=True)
    connection.execute("PRAGMA foreign_keys = ON")
    if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise SQLiteConfigurationError(f"{store_name} SQLite foreign keys are disabled")
    if store_name in {"canonical", "auth"}:
        connection.execute("PRAGMA recursive_triggers = ON")
        if connection.execute("PRAGMA recursive_triggers").fetchone()[0] != 1:
            raise SQLiteConfigurationError(f"{store_name} SQLite recursive triggers are disabled")


def _configure_connection_cipher(
    connection: sqlite3.Connection, encryption_key: bytes
) -> None:
    if len(encryption_key) != 32:
        raise SQLiteConfigurationError("SQLite encryption key must contain 32 bytes")
    from app.persistence.json_header import configure_json_functions

    configure_json_functions(connection)
    connection.create_function("sent_before_deletion", 2, sent_before_deletion, deterministic=True)
    connection.create_function("retention_utc_us_or_null", 1, retention_utc_us_or_null, deterministic=True)
    connection.create_function("retention_utc_us", 1, retention_utc_us, deterministic=True)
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
# Stores this process validated or admitted and has not seen damaged since.
_SOUND: set[Path] = set()


def mark_sound(path: Path) -> None:
    _SOUND.add(path)


def mark_damaged(path: Path) -> None:
    _SOUND.discard(path)
    held_answers(path).clear()


def is_sound(path: Path) -> bool:
    """Whether the last validation or admission still stands, even with live connections."""
    return path in _SOUND


def sound_and_closed(path: Path) -> bool:
    with _CONNECTION_COUNTS_LOCK:
        return is_sound(path) and not _CONNECTION_COUNTS.get(path)


class HeldAnswers:
    """What this process worked out from one store. Every commit to it ends the answers, so no writer has to."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._commits = 0
        self.clear()

    def clear(self) -> None:
        """Also forget which file passed the full check."""
        with self._lock:
            self.checked = None
            self._answers = {}

    def current(self) -> dict:
        """Return the answers one check may use and add to. A commit leaves this dictionary to the checks before it."""
        with self._lock:
            return {} if self._commits else self._answers

    def observe(self, identity: tuple[int, int] | None) -> None:
        """A missing or different file ends the answers even when the subsequent open fails."""
        checked = self.checked
        if checked and checked[0] != identity:
            self.clear()

    @contextmanager
    def commit(self) -> Iterator[None]:
        with self._lock:
            self._commits += 1
        try:
            yield
        finally:
            with self._lock:
                self._commits -= 1
                self._answers = {}


_HELD: dict[Path, HeldAnswers] = {}


def held_answers(path: Path) -> HeldAnswers:
    """Share the answers between all owners of one store."""
    return _HELD.get(path) or _HELD.setdefault(path, HeldAnswers())


# SQLITE_IOERR, SQLITE_CORRUPT and SQLITE_NOTADB primary result codes.
_DAMAGE_CODES = (10, 11, 26)


def note_damage(path: Path, error: BaseException | None) -> None:
    """Withdraw a store from the sound set when an error or its cause reports damage."""
    for _ in range(8):
        if error is None:
            return
        code = getattr(error, "sqlite_errorcode", None)
        # SQLITE_CANTOPEN can also follow a disappearing file between the observation and the open.
        if path in _HELD and (isinstance(error, SQLiteConfigurationError) or code and (code & 0xFF) == 14):
            held_answers(path).clear()
        if isinstance(error, sqlite3.DatabaseError) and code is not None and (code & 0xFF) in _DAMAGE_CODES:
            mark_damaged(path)
            return
        error = error.__cause__ or error.__context__


@contextmanager
def observe_damage(path: Path):
    """Withdraw a store from the sound set when a statement reports damage."""
    try:
        yield
    except Exception as error:
        note_damage(path, error)
        raise


def observing_damage(database_of):
    """Observe damage reported inside a method. `database_of` maps its owner to the store."""
    def decorate(method):
        @wraps(method)
        def observed(self, *args, **kwargs):
            with observe_damage(database_of(self).path):
                return method(self, *args, **kwargs)
        return observed
    return decorate


def observing_damage_within(database_of):
    """The same for a method that returns a context manager, across its whole block."""
    def decorate(method):
        @contextmanager
        @wraps(method)
        def observed(self, *args, **kwargs):
            with observe_damage(database_of(self).path), method(self, *args, **kwargs) as value:
                yield value
        return observed
    return decorate


_LIFECYCLE_LOCKS: dict[Path, RLock] = {}
_CONNECTION_TRANSITION_LOCKS: dict[Path, RLock] = {}
_DEPENDENCY_AUTHORITY_LOCKS: dict[Path, RLock] = {}
# Processing slots under the counts lock.
_PROCESSING: dict[Path, set] = {}
_KEPT_PER_FILE = 8
# An ordinary operation reopens the file to read its schema once a connection reaches this age.
KEPT_SECONDS = 60
# What an operation can change on its connection. The next one starts with the values from the opening.
_SETTINGS = ("query_only", "foreign_keys", "recursive_triggers", "synchronous", "busy_timeout", "cache_size",
             "wal_autocheckpoint", "temp_store", "secure_delete", "ignore_check_constraints")
# The rest is under the counts lock.
_keeping = False
# Open connections that no operation uses, with the ones whose closing failed.
_IDLE: dict[Path, list[_TrackedConnection]] = {}
# A connection is kept only in the generation of its file that it was opened in.
_GENERATIONS: Counter[Path] = Counter()
# Exclusive and migration work that runs. Nothing that opens meanwhile is kept.
_EXCEPTIONAL: Counter[Path] = Counter()
# Counts the removals of rows whose old pages the WAL of a file can still hold.
_REMOVALS: Counter[Path] = Counter()


class _Owner:
    """Identifies a database object and its copies. A connection goes back to no other one."""

    __slots__ = ("__weakref__",)


class _Opening(NamedTuple):
    owner: ref[_Owner]
    generation: int
    at: float
    leaves_no_wal: bool
    settings: dict[str, int]
    attributes: dict[str, Any]


def keep_connections(keep: bool) -> None:
    """Say whether connections stay open between operations. They do while the app runs."""
    global _keeping
    with _CONNECTION_COUNTS_LOCK:
        _keeping = keep
        paths = () if keep else tuple(_CONNECTION_COUNTS)
    with ExitStack() as closing_all:
        for path in paths:
            closing_all.callback(_close_kept, path)


def _generation(path: Path) -> int | None:
    """Return the generation that a new connection belongs to, or None when it is not kept."""
    return _GENERATIONS[path] if _keeping and not _EXCEPTIONAL[path] else None


def _close_kept(path: Path) -> None:
    """Close the idle connections of a file. One that is in use closes when it comes back."""
    with _CONNECTION_COUNTS_LOCK:
        _GENERATIONS[path] += 1
        idle = tuple(_IDLE.get(path, ()))
    with ExitStack() as closing_all:
        for connection in idle:
            closing_all.callback(connection.close)


@contextmanager
def _nothing_kept(path: Path) -> Iterator[None]:
    with _CONNECTION_COUNTS_LOCK:
        _EXCEPTIONAL[path] += 1
    with held_answers(path).commit():
        try:
            _close_kept(path)
            yield
        finally:
            held_answers(path).clear()
            with _CONNECTION_COUNTS_LOCK:
                _EXCEPTIONAL[path] -= 1


def _discard(connection: _TrackedConnection) -> None:
    """Close a connection. When that fails it stays in the list, and the next work that needs the file tries again."""
    with _CONNECTION_COUNTS_LOCK:
        if connection._tracking_closed:
            return
        connection._opening = None
        idle = _IDLE.setdefault(connection._tracked_path, [])
        if connection not in idle:
            idle.append(connection)
    connection.close()


def _wal_used(path: Path) -> bool:
    try:
        return os.stat(f"{path}-wal").st_size > 0
    except OSError:
        return False


def _checkpointer(path: Path) -> _TrackedConnection | None:
    """Return an idle connection if the WAL has to be emptied. The counts lock is held."""
    idle = _IDLE.get(path, ())
    due = path in _REMOVALS
    alone = _CONNECTION_COUNTS.get(path) == len(idle)
    return next((connection for connection in idle if (opening := connection._opening) is not None
                 and (due or alone and opening.leaves_no_wal)), None)


def operation_ended(path: Path) -> None:
    """Empty the WAL after a removal of rows, or when no operation is left on a file that leaves none.

    Every operation comes here once its own reading and writing is over, also when its connection has closed. The lock
    lets one try at a time, so of several that end together the last one finds nobody in its way.
    """
    with _CONNECTION_COUNTS_LOCK:
        if _checkpointer(path) is None:
            return
        due = path in _REMOVALS
    if not (due or _wal_used(path)):
        return
    with _connection_locks(path)[1]:
        with _CONNECTION_COUNTS_LOCK:
            connection, removals = _checkpointer(path), _REMOVALS.get(path)
            if connection is None:
                return
            connection._emptying = True
        emptied = False
        try:
            with closing(sqlite3.Cursor(connection)) as cursor:
                cursor.execute("PRAGMA busy_timeout=0")
                busy = cursor.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
                cursor.execute(f"PRAGMA busy_timeout={connection._opening.settings['busy_timeout']}")
            emptied = not busy
        except sqlite3.Error as error:
            note_damage(path, error)
            with suppress(sqlite3.Error):
                _discard(connection)
        finally:
            with _CONNECTION_COUNTS_LOCK:
                del connection._emptying
                # A removal that was counted meanwhile can have written after the checkpoint.
                if emptied and _REMOVALS.get(path) == removals:
                    _REMOVALS.pop(path, None)


def _connection_locks(path: Path) -> tuple[RLock, RLock]:
    """Return stable per-path locks without holding the registry lock."""

    with _CONNECTION_COUNTS_LOCK:
        lifecycle = _LIFECYCLE_LOCKS.setdefault(path, RLock())
        transition = _CONNECTION_TRANSITION_LOCKS.setdefault(path, RLock())
    return lifecycle, transition


def _registering(name):
    def register(self, *args, **options):
        # Nothing lists what was registered, so the connection ends with its operation.
        self._opening = None
        return getattr(sqlite3.Connection, name)(self, *args, **options)
    return register


class _TrackedConnection(sqlite3.Connection):
    create_function = _registering("create_function")
    create_aggregate = _registering("create_aggregate")
    create_collation = _registering("create_collation")
    _tracked_path: Path | None = None
    _opened_in_wal: bool = False
    _owner_token: object | None = None
    _transition_lock: RLock | None = None
    _tracking_closed: bool = False
    _immediate_writer: bool = False
    _rollback_only: bool = False
    _configuration_proof = None
    _secured_file_identity: tuple[int, int] | None = None
    _secured_file_identities: tuple | None = None
    _opening: _Opening | None = None
    _emptying: bool = False

    def cursor(self, *args, **options):
        # SQLCipher also calls cursor() for execute, executemany and executescript.
        # Before tracking begins the native open can still be configuring this connection.
        if self._tracked_path is not None and self._owner_token is None:
            raise sqlite3.ProgrammingError("The operation that had this connection has ended")
        return super().cursor(*args, **options)

    def _mark_rollback_only(self):
        self._rollback_only = True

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
                idle = _IDLE.get(path, ())
                if self in idle:
                    idle.remove(self)
            self._tracking_closed = True
        operation_ended(path)


class _Rows:
    """Only materialized values from bounded processing statements may escape."""

    __slots__ = ('_rows', 'rowcount')

    def __init__(self, cursor):
        self._rows = iter(cursor.fetchall())
        self.rowcount = cursor.rowcount

    def __iter__(self):
        return self._rows

    def fetchone(self):
        return next(self._rows, None)

    def fetchall(self):
        return list(self._rows)


def _processing_read(action, first, second, database, source):
    # SQLite's authorizer sees compiled operations, including trigger bodies.
    if action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, 33):  # RECURSIVE
        return 0
    if action == sqlite3.SQLITE_FUNCTION and (source or second not in (
            'last_insert_rowid', 'total_changes', 'changes', 'load_extension', 'sqlcipher_export')):
        return 0
    if action == 19 and second is None and first in ('user_version', 'schema_version'):
        return 0
    return 1


def _processing_write(action, *args):
    # DELETE, INSERT and UPDATE in the caller's transaction.
    return sqlite3.SQLITE_OK if action in (9, 18, 23) else _processing_read(action, *args)


class _ProcessingLease:
    __slots__ = ('__handle', '__thread')

    def __init__(self, connection):
        self.__handle = connection
        self.__thread = current_thread()

    def _expire(self):
        self.__handle = None

    def _owned_by(self, database):
        return (self.__thread is current_thread() and self.__handle is not None
                and database.owns_connection(self.__handle))

    def __check(self):
        if self.__thread is not current_thread() or self.__handle is None:
            raise SQLiteConfigurationError('Inactive processing operation')

    @property
    def in_transaction(self):
        self.__check()
        return self.__handle.in_transaction

    @property
    def _immediate_writer(self):
        self.__check()
        return self.__handle._immediate_writer

    def _mark_rollback_only(self):
        self.__check()
        self.__handle._rollback_only = True

    def execute(self, sql, parameters=(), /):
        self.__check()
        with closing(self.__handle.execute(sql, parameters)) as cursor:
            return _Rows(cursor)

    def executemany(self, sql, parameters, /):
        self.__check()
        with closing(self.__handle.executemany(sql, parameters)) as cursor:
            return _Rows(cursor)


_HISTORY = {
    'auth': 'SELECT s.store_id AS processing_identity,NULL,',
    'canonical': 'SELECT s.store_id AS processing_identity,s.restore_incarnation,',
}
for _name, _table in (('auth', 'auth_store_identity'), ('canonical', 'knowledge_store_identity')):
    _HISTORY[_name] += (
        'p.auth_store_id,p.canonical_store_id,p.installation_id,p.incarnation,p.valid '
        f'FROM {_table} s LEFT JOIN authoritative_pair p ON p.singleton=1 WHERE s.singleton=1'
    )
_HISTORY['projections'] = ('SELECT store_id AS processing_identity,schema_identity '
                            'FROM projection_store_identity WHERE singleton=1')


class _ProcessingSlot:
    def __init__(self, database):
        self.database = database
        self.path = database.path
        self.connection = None
        self.history = None
        self.busy = False
        self.retire = False

    def _checked_files(self):
        if self.database.path != self.path:
            raise SQLiteConfigurationError('Processing store retired')
        return self.database._checked_files()

    def open_fresh(self):
        lifecycle, transition = _connection_locks(self.path)
        with lifecycle:
            # The last connection removes both sidecars while it closes.
            with transition:
                self._checked_files()
            return self.database.connect()

    def take(self):
        lifecycle, _ = _connection_locks(self.path)
        with lifecycle:
            with _CONNECTION_COUNTS_LOCK:
                if self.busy or _EXCEPTIONAL[self.path]:
                    return None
                self.busy = True
                _PROCESSING.setdefault(self.path, set()).add(self)
        # A registered busy lease already excludes exclusive lifecycle changes.
        # Existing handles can verify their files without blocking other opens.
        try:
            if self.retire:
                raise SQLiteConfigurationError('Processing store retired')
            if self.connection is None:
                self.connection = self.open_fresh()
            elif self._checked_files() != self.connection._secured_file_identities:
                raise SQLiteConfigurationError('Processing files changed')
            return self.connection
        except BaseException:
            self.release(True)
            raise

    def release(self, failed):
        with _CONNECTION_COUNTS_LOCK:
            kept = not failed and not self.retire
            if kept:
                self.busy = False
            else:
                self.retire = True
        if kept:
            operation_ended(self.path)
            return
        try:
            if self.connection is not None:
                self.connection.close()
        except BaseException:
            with _CONNECTION_COUNTS_LOCK:
                self.busy = False
            raise
        with _CONNECTION_COUNTS_LOCK:
            self.busy = False
            self.connection = None
            self.retire = False
            slots = _PROCESSING[self.path]
            slots.remove(self)
            if not slots:
                del _PROCESSING[self.path]

    def drain(self):
        with _CONNECTION_COUNTS_LOCK:
            if self.busy:
                self.retire = True
                return
            if self.connection is None:
                return
            self.busy = True
        self.release(True)

    def observe(self, handle):
        name = self.database.store_name
        if not self.database.owns_connection(handle):
            raise SQLiteConfigurationError('Foreign processing handle')
        with closing(handle.execute(_HISTORY[name])) as cursor:  # Existing transaction or autocommit.
            row = cursor.fetchone()
        if row is None or not row[0] or (self.history is not None and tuple(row) != self.history):
            raise SQLiteConfigurationError('Processing store history changed')
        if name == 'canonical' and row[6] is None and (not row[1] or row[1] == '0' * 32):
            raise SQLiteConfigurationError('Invalid processing restore identity')
        if name != 'projections' and row[6] is not None:
            if (row[6] != 1 or row[2 if name == 'auth' else 3] != row[0]
                    or not all(isinstance(row[i], str) and len(row[i]) == 32
                               and all(ch in '0123456789abcdef' for ch in row[i]) for i in (2, 3, 5))):
                raise SQLiteConfigurationError('Invalid processing store pair')
        self.history = tuple(row)


class ProcessingConnections:
    """One bounded batch on its owning thread. No implicit participants."""

    def __init__(self, *databases):
        if not 1 <= len(databases) <= 3:
            raise SQLiteConfigurationError('Invalid processing residence')
        self._slots = tuple(_ProcessingSlot(db) for db in dict.fromkeys(databases))
        self.thread = current_thread()

    def __enter__(self):
        self._check()
        return self

    def _check(self):
        if self.thread is not current_thread():
            raise SQLiteConfigurationError('Inactive processing owner')

    def __exit__(self, *exc):
        self._check()
        self.thread = None
        with ExitStack() as stack:
            for slot in self._slots:
                stack.callback(slot.drain)

    @contextmanager
    def operation(self, database, *, write=False, immediate=True):
        self._check()
        slot = next((s for s in self._slots if s.database is database), None)
        if slot is None:
            raise SQLiteConfigurationError('Wrong processing store')
        with observe_damage(database.path):
            kept = slot.take()
        failed = True
        try:
            with observe_damage(database.path), (
                    nullcontext(kept) if kept is not None else closing(slot.open_fresh())) as db:
                with database._transaction(db, immediate=immediate) if write else nullcontext():
                    slot.observe(db)
                    if database.store_name != 'projections':
                        for other in self._slots:
                            if (other.database.store_name not in (database.store_name, 'projections')
                                    and other.history and slot.history[2:] != other.history[2:]):
                                raise SQLiteConfigurationError('Processing stores disagree')
                    lease = _ProcessingLease(db)
                    db.set_authorizer(_processing_write if write else _processing_read)
                    try:
                        yield lease
                    finally:
                        lease._expire()
                        db.set_authorizer(None)
                if db.in_transaction:
                    raise SQLiteConfigurationError('Unfinished processing transaction')
            failed = False
        finally:
            if kept is not None:
                slot.release(failed)


class LocalSQLite:
    """Open independently scoped connections with the accepted SQLite profile."""

    store_name = "local"
    _stopped: Event | None = None
    _observers = set()
    _observer_lock = RLock()

    def observe_commits(self, wake):
        return self.observe_path(self.path, wake)

    @classmethod
    @contextmanager
    def observe_path(cls, path, wake):
        entry = (Path(path).absolute(), wake)
        with cls._observer_lock:
            cls._observers.add(entry)
        try:
            yield
        finally:
            with cls._observer_lock:
                cls._observers.discard(entry)

    def wake_observers(self):
        with self._observer_lock:
            listeners = tuple(self._observers)
        for path, wake in listeners:
            if self.path == path:
                try:
                    wake()
                except Exception:
                    continue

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
        self._connection_owner_token = _Owner()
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

    def connect(self, *, create: bool = False, require_wal: bool = False) -> sqlite3.Connection:
        """Only initialization can create a store. A restored file can still need conversion to WAL."""
        location = self.path if create else f"{self.path.as_uri()}?mode=rw"
        lifecycle, transition = _connection_locks(self.path)
        with lifecycle:
            with transition:
                connection = sqlite3.connect(
                    location,
                    uri=not create,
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
            with self._opening_live_wal(connection):
                self._configure_cipher(connection)
                connection.row_factory = sqlite3.Row
                connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
                journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
                connection._opened_in_wal = str(journal_mode).lower() == "wal"
                if not require_wal and not connection._opened_in_wal:
                    journal_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(journal_mode).lower() != "wal":
                raise SQLiteConfigurationError(
                    f"{self.store_name} SQLite did not enter WAL mode: {journal_mode!r}"
                )
            connection.execute("PRAGMA synchronous = FULL")
            _configure_constraints(connection, self.store_name)
            if connection.execute("PRAGMA synchronous").fetchone()[0] != 2:
                raise SQLiteConfigurationError(
                    f"{self.store_name} SQLite is not synchronous=FULL"
                )
            self._private_observation_local.files = None
            connection._secured_file_identity = self._restrict_permissions()
            connection._secured_file_identities = self._private_observation_local.files
            return connection
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def _opening_live_wal(self, connection):
        """Even a read-only inspection can create both sidecars of the live store."""
        if os.name != "nt":
            yield
            return
        # The last connection can unlink both sidecars. Keep its close out of the interval
        # between private creation and the first read, which pins even a newly converted WAL.
        with _connection_locks(self.path)[1]:
            try:
                create_private_windows_wal_files(self.path)
            except (OSError, PrivateFileSecurityError) as error:
                raise SQLiteConfigurationError(f"{self.store_name} SQLite private-file security failed") from error
            yield
            connection.execute("PRAGMA schema_version").fetchone()

    def owns_connection(self, connection: sqlite3.Connection) -> bool:
        """Identify a live native connection opened by this exact store owner."""
        if type(connection) is _ProcessingLease:
            return connection._owned_by(self)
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
            with self._opening_live_wal(connection) if read_only and target == self.path else nullcontext():
                self._configure_cipher(connection)
                connection.row_factory = sqlite3.Row
                connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            if self.store_name == "canonical":
                _configure_constraints(connection, self.store_name)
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

    def ending_with(self, stopped: Event, *, busy_timeout_ms: int | None = None) -> LocalSQLite:
        """The same store for work whose statements end once the event is set."""
        store = copy(self)
        store._stopped = stopped
        if busy_timeout_ms is not None:
            store.busy_timeout_ms = busy_timeout_ms
        return store

    @contextmanager
    def fresh(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        """Open a connection for a copy, a restore or a migration. It is never kept."""
        with observe_damage(self.path), closing(self.connect(create=create)) as connection:
            yield connection

    @contextmanager
    def nothing_kept(self) -> Iterator[None]:
        """Close the idle connections, and keep none that is open before the block ends."""
        with _nothing_kept(self.path):
            yield

    @contextmanager
    def lend(self, *, require_wal: bool = False) -> Iterator[sqlite3.Connection]:
        """Lend one connection to one operation. An operation that fails has its connection closed."""
        with observe_damage(self.path):
            connection, clean = self._take(require_wal), False
            try:
                opening = connection._opening
                if opening is not None and opening.settings["busy_timeout"] != self.busy_timeout_ms:
                    connection.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
                if self._stopped is not None:
                    connection.set_progress_handler(self._stopped.is_set, 100_000)
                yield connection
                clean = True
            finally:
                self._give_back(connection, clean)

    def _take(self, require_wal: bool) -> sqlite3.Connection:
        """Return a connection that an earlier operation of this object has left, or a new one."""
        now = monotonic()
        with _CONNECTION_COUNTS_LOCK:
            generation, idle = _generation(self.path), _IDLE.get(self.path, [])
            free = [other for other in idle if not other._emptying]
            usable = [other for other in free if other._opening is not None and other._opening.generation == generation
                      and now - other._opening.at < KEPT_SECONDS and other._opening.owner() is not None]
            unusable = [other for other in free if other not in usable]
            connection = next(
                (other for other in reversed(usable) if other._opening.owner() is self._connection_owner_token), None)
            if connection is not None:
                idle.remove(connection)
                connection._owner_token = self._connection_owner_token
        if connection is None:
            connection = self._open(require_wal)
        else:
            try:
                if not self._same_files(connection):
                    raise SQLiteFileChangedError("SQLite files changed")
            except BaseException:
                try:
                    _discard(connection)
                finally:
                    _close_kept(self.path)
                raise
        # Only now, because the last connection that closes also empties and removes the WAL.
        for other in unusable:
            # A connection that does not close stays in the list and is tried again.
            with suppress(sqlite3.Error):
                other.close()
        return connection

    def _open(self, require_wal: bool) -> sqlite3.Connection:
        at = monotonic()
        with _CONNECTION_COUNTS_LOCK:
            generation = _generation(self.path)
        lifecycle, transition = _connection_locks(self.path)
        with lifecycle:
            # Auth admission can secure a restored copy. Message and projection updates
            # require private files even when migration or shutdown prevents reuse.
            if generation is not None or self.store_name != "auth":
                with transition:
                    # SQLite's mode=rw is the final existence check, even if the primary
                    # disappears between this observation and the native open.
                    self._checked_files(allow_missing=True)
            connection = self.connect(require_wal=True) if require_wal else self.connect()
        if generation is None:
            return connection
        try:
            settings = {name: connection.execute(f"PRAGMA {name}").fetchone()[0] for name in _SETTINGS}
        except BaseException:
            connection.close()
            raise
        attributes = {name: value for name, value in vars(connection).items() if name != "_owner_token"}
        # SQLite limits the WAL of the message store by itself, and only a removal empties it.
        leaves_no_wal = self.store_name != "canonical"
        connection._opening = _Opening(
            ref(self._connection_owner_token), generation, at, leaves_no_wal, settings, attributes)
        return connection

    def _same_files(self, connection: sqlite3.Connection) -> bool:
        return self._checked_files() == connection._secured_file_identities

    def _checked_files(self, *, allow_missing: bool = False) -> tuple:
        """Identify the private files for an open connection. Nothing is repaired, and a second name of a file is refused."""
        try:
            if reject_path_aliases(self.path) != self.path:
                raise SQLiteConfigurationError("SQLite path changed")
            files = tuple(private_file_identity(
                Path(f"{self.path}{suffix}"), missing_ok=allow_missing or bool(suffix),
                repair_permissions=False, require_single_link=True,
            ) for suffix in ("", "-wal", "-shm"))
            if self.store_name == "auth":
                held_answers(self.path).observe(files[0])
            return files
        except PrivateFileSecurityError as error:
            raise SQLiteConfigurationError("SQLite files are not safe") from error

    def _give_back(self, connection: sqlite3.Connection, clean: bool) -> None:
        kept = False
        try:
            if clean and connection._opening is not None and self._settled(connection):
                with _CONNECTION_COUNTS_LOCK:
                    idle = _IDLE.setdefault(self.path, [])
                    if connection._opening.generation == _generation(self.path) and len(idle) < _KEPT_PER_FILE:
                        idle.append(connection)
                        kept = True
        except sqlite3.Error as error:
            note_damage(self.path, error)
        finally:
            if kept:
                operation_ended(self.path)
            else:
                _discard(connection)

    def _settled(self, connection: sqlite3.Connection) -> bool:
        """Return the connection to the state after its opening, or say that something of the operation stays."""
        opening = connection._opening
        connection.set_authorizer(None)
        connection.set_progress_handler(None, 0)
        connection.set_trace_callback(None)
        connection.rollback()
        # Fails the next statement if an earlier one still runs. Otherwise it has no effect.
        connection.interrupt()
        for name, value in opening.settings.items():
            if connection.execute(f"PRAGMA {name}").fetchone()[0] != value:
                connection.execute(f"PRAGMA {name}={value}")
                if connection.execute(f"PRAGMA {name}").fetchone()[0] != value:
                    return False
        if (connection.row_factory is not sqlite3.Row or connection.text_factory is not str
                or connection.isolation_level is not None):
            return False
        files = {row[1] for row in connection.execute("PRAGMA database_list")}
        if files - {"main", "temp"}:
            return False
        if "temp" in files:
            for (name,) in connection.execute("SELECT name FROM temp.sqlite_schema WHERE type='table'").fetchall():
                connection.execute(f'DROP TABLE temp."{name}"')
            if connection.execute("SELECT 1 FROM temp.sqlite_schema LIMIT 1").fetchone():
                return False
        # The next operation reads its pages from the file, so it meets damage there as a new connection would.
        connection.execute("PRAGMA shrink_memory")
        state = vars(connection)
        state.clear()
        state.update(opening.attributes, _opening=opening)
        return True

    @contextmanager
    def shared_reads(self) -> Iterator[None]:
        """Within this block, reads on this thread and context reuse one connection.

        Transactions still open their own connection. Tasks or threads started in
        the block open their own connections, including after the block ends.
        """
        if self._shared_read.get() is not None:
            yield
            return
        with self.lend() as connection:
            holder = [connection, get_ident()]
            token = self._shared_read.set(holder)
            try:
                yield
            finally:
                self._shared_read.reset(token)
                holder[0] = None

    def _shared_connection(self) -> sqlite3.Connection | None:
        holder = self._shared_read.get()
        return holder[0] if holder is not None and holder[1] == get_ident() else None

    @contextmanager
    def read(self, *, connections=None) -> Iterator[sqlite3.Connection]:
        if connections is not None:
            with connections.operation(self) as operation:
                yield operation
            return
        shared = self._shared_connection()
        if shared is not None:
            yield shared
            return
        with self.lend() as connection:
            yield connection

    @contextmanager
    def read_snapshot(self, *, require_wal: bool = False,
                      busy_timeout_ms: int | None = None) -> Iterator[sqlite3.Connection]:
        """Read related facts without reserving the writer. A shorter wait applies from the native open."""
        store = self
        if busy_timeout_ms is not None and busy_timeout_ms < self.busy_timeout_ms:
            store = copy(self)
            store.busy_timeout_ms = max(0, busy_timeout_ms)
        with store.lend(require_wal=require_wal) as connection:
            _require_query_only(connection)
            connection.execute("BEGIN")
            yield connection

    @contextmanager
    def transaction(self, *, immediate: bool = True, connections=None) -> Iterator[sqlite3.Connection]:
        if connections is not None:
            with connections.operation(self, write=True, immediate=immediate) as operation:
                yield operation
            return
        with self.lend() as connection:
            with self._transaction(connection, immediate=immediate):
                yield connection

    @contextmanager
    def _transaction(self, connection: sqlite3.Connection, *, immediate: bool) -> Iterator[sqlite3.Connection]:
        connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        connection._immediate_writer = immediate
        before = connection.total_changes
        try:
            # BEGIN IMMEDIATE forces WAL/SHM creation before caller-controlled
            # values are written, so their DACL/mode can be verified first.
            self._restrict_permissions()
            yield connection
            if connection._rollback_only:
                raise SQLiteConfigurationError('Canonical transaction requires rollback')
            if self.store_name == "canonical":
                finish_canonical_change_record(connection)
            if self.store_name == "auth" and self.finalize_evidence and (
                    connection.total_changes != before or connection._configuration_proof):
                self.finalize_evidence(connection)
            changed = ((self.store_name in ("auth", "canonical") or self.key_scope == "analytics-projection")
                       and connection.total_changes != before)
            with held_answers(self.path).commit() if changed and self.store_name == "auth" else nullcontext():
                connection.commit()
            if changed:
                self.wake_observers()
            from app.core.lifecycle_receipts import committed
            committed(connection)
            self._restrict_permissions()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection._immediate_writer = False
            connection._rollback_only = False
            connection._configuration_proof = None

    def read_or_transaction(
        self, read: Callable[[sqlite3.Connection], _T | None], write: Callable[[sqlite3.Connection], _T] | None = None,
    ) -> _T:
        """Evaluate on a consistent, enforced read-only snapshot first.

        A read result of None requires a durable transaction. Discard the
        snapshot and re-evaluate under the ordinary write transaction; never
        promote a stale snapshot to a writer. A shared read connection serves
        only the snapshot. Without `write` the snapshot is the whole operation.
        """
        shared = self._shared_connection()
        if shared is not None and shared.in_transaction:
            shared = None
        with self.lend() if shared is None else nullcontext(shared) as connection:
            _require_query_only(connection)
            connection.execute("BEGIN")
            try:
                result = read(connection)
            finally:
                connection.rollback()
                connection.execute("PRAGMA query_only = OFF")
            if connection.execute("PRAGMA query_only").fetchone()[0] != 0:
                raise SQLiteConfigurationError("SQLite query-only mode could not be cleared")
            if result is not None or write is None:
                return result
            if shared is None:
                with self._transaction(connection, immediate=True):
                    return write(connection)
        with self.transaction() as connection:
            return write(connection)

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
        if self.store_name == "auth":
            held_answers(self.path).observe(result[0])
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
        with lifecycle, _nothing_kept(target):
            with _CONNECTION_COUNTS_LOCK:
                slots = tuple(_PROCESSING.get(target, ()))
            for slot in slots:
                slot.drain()
            with _CONNECTION_COUNTS_LOCK:
                # A returning slot can still own its registration after native close.
                if _CONNECTION_COUNTS.get(target, 0) or _PROCESSING.get(target):
                    raise StartupValidationUnavailable(
                        "SQLite lifecycle operation requires closed connections"
                    )
            yield target


@contextmanager
def canonical_validation_cache(connection):
    """Provide a connection-local 128 MiB target for canonical startup checks."""
    previous = int(connection.execute("PRAGMA cache_size").fetchone()[0])
    connection.execute("PRAGMA cache_size=-131072")
    try:
        yield
    finally:
        connection.execute(f"PRAGMA cache_size={previous}")


PROJECTION_DELETION_PENDING_SQL = """SELECT {value} FROM projection_work AS work
    WHERE work.creator_account_id={account} AND work.canonical_revision>COALESCE((
        SELECT MAX(intent.target_canonical_revision)
        FROM projection_activation_intents AS intent
        JOIN account_heads AS head USING (creator_account_id)
        WHERE intent.creator_account_id=work.creator_account_id
          AND intent.state='activated' AND intent.activated_view_revision=head.view_revision
    ), -1) AND EXISTS (
        SELECT 1 FROM deletion_barriers AS barrier
        WHERE barrier.creator_account_id=work.creator_account_id AND barrier.deleted_at=work.created_at
    )"""
# A sweep names the messages of its replays and leaves out the erasure flag that every other deletion sets.
EXPIRY_WORK = """message_ids IS NOT NULL AND erase=0 AND EXISTS (
        SELECT 1 FROM deletion_barriers AS barrier
        WHERE barrier.creator_account_id=projection_work.creator_account_id
          AND barrier.deleted_at=projection_work.created_at)"""


def finish_canonical_change_record(connection, *, restored=False):
    """Publish the touched scopes at the revision committed by this writer."""
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version < 30:
        return
    if connection.execute(
        "SELECT 1 FROM schema_migrations WHERE version=30 AND name='canonical_change_record'"
    ).fetchone() is None:
        return
    if restored:
        connection.execute("DELETE FROM canonical_change_record")
        connection.execute("UPDATE canonical_change_epochs SET epoch=randomblob(16)")
        return
    # The pending index orders the touched revisions of each account. Keep its
    # first one, including the initial -1 marker, before modifying that index.
    pending = {}
    for account, previous, revision in connection.execute(
        """SELECT DISTINCT p.creator_account_id,p.pending_from,h.canonical_revision
           FROM canonical_change_record AS p INDEXED BY canonical_change_pending
           CROSS JOIN account_heads AS h ON h.creator_account_id=p.creator_account_id
           WHERE p.pending_from IS NOT NULL ORDER BY p.creator_account_id,p.pending_from"""
    ):
        pending.setdefault(account, (previous, revision))
    for account, (previous, revision) in pending.items():
        if previous == -1:
            connection.execute(
                "DELETE FROM canonical_change_record WHERE creator_account_id=? AND scope='account' AND scope_key=''",
                (account,),
            )
        elif revision <= previous:
            revision += 1
            connection.execute(
                "UPDATE account_heads SET canonical_revision=? WHERE creator_account_id=?", (revision, account),
            )
        published = connection.execute(
            """UPDATE canonical_change_record INDEXED BY canonical_change_pending SET revision=?,pending_from=NULL
               WHERE creator_account_id=? AND pending_from IS NOT NULL""", (revision, account),
        )
        if version >= 45:
            _retire_change_locations(connection, account, published.rowcount)


def _retire_change_locations(connection, account, published):
    """Keep the last change of each chat after its individual locations age out.

    Match the number of stamps published by this transaction. Small commits also
    clear a backlog gradually, even after a large import or a jump in revisions.
    """
    old = """FROM canonical_change_record INDEXED BY canonical_change_locations
             WHERE creator_account_id=?1 AND pending_from IS NULL AND locator!=''
               AND revision<(SELECT revision FROM canonical_revision_marks WHERE creator_account_id=?1
                             ORDER BY revision LIMIT 1)"""
    if not connection.execute(f"SELECT 1 {old} LIMIT 1", (account,)).fetchone():
        return
    batch = f"{old} ORDER BY revision,scope,scope_key,locator LIMIT ?2"
    parameters = (account, max(64, published))
    # Only blank locations are written here, so both queries see exactly the same batch.
    connection.execute(f"""
        INSERT INTO canonical_change_record(creator_account_id,scope,scope_key,revision,is_removed)
        SELECT ?1,scope,scope_key,max(revision),NOT EXISTS (
            SELECT 1 FROM account_chats WHERE creator_account_id=?1 AND chat_id=scope_key AND is_deleted=0
        )
        FROM (SELECT scope,scope_key,revision {batch})
        GROUP BY scope,scope_key
        ON CONFLICT DO UPDATE SET revision=excluded.revision
        WHERE revision<excluded.revision""", parameters)
    connection.execute(f"""
        DELETE FROM canonical_change_record WHERE (creator_account_id,scope,scope_key,locator) IN (
            SELECT creator_account_id,scope,scope_key,locator {batch}
        )""", parameters)


CanonicalPosition = tuple[bytes | None, int | None]


def read_canonical_changes(
    connection: sqlite3.Connection, account: str, position: CanonicalPosition | None,
) -> tuple[CanonicalPosition, frozenset[tuple[str, str]] | None]:
    """Return the current position and changed scopes, or None for full verification.

    Read the source in the same snapshot. An absent head has no revision. An
    account scope never substitutes for the conversation scopes in the result.
    """
    epoch, revision = position or (None, None)
    rows = connection.execute(
        """SELECT e.epoch,h.canonical_revision,r.scope,r.scope_key
           FROM canonical_change_epochs AS e
           LEFT JOIN account_heads AS h USING (creator_account_id)
           LEFT JOIN canonical_change_record AS r INDEXED BY canonical_change_revision
             ON r.creator_account_id=e.creator_account_id AND e.epoch=? AND r.pending_from IS NULL
            AND r.revision>? AND r.revision<=h.canonical_revision
           WHERE e.creator_account_id=?""", (epoch, revision, account),
    ).fetchall()
    if not rows:
        return (None, None), None
    current, head = rows[0][:2]
    if current != epoch or head is None or revision is None or not 0 <= revision <= head:
        return (current, head), None
    return (current, head), frozenset((scope, key) for _, _, scope, key in rows if scope is not None)


REMOVALS_KEPT = 64
REMOVED_CONVERSATIONS_LIMIT = 100
# A writer also removes the rows that its new record replaces. Each limit below keeps one
# transaction short in a store with many old rows, and the next writer goes on from there.
# A reader that is more inbox views behind reads its page again, so older changes have no reader.
CHANGE_VIEWS_KEPT = 100
# Whole readings go until this many rows are removed. One reading has a row for each chat.
READING_ROWS_REMOVED = 5_000
# An update of the inbox writes a few rows to each of its two tables, so the old ones run out.
REPLAYED_ROWS_REMOVED = 1_000
# A check has a row for each chat that it reconciled. The daily page limit keeps those few.
CHECKS_REMOVED = 100


class CanonicalSQLite(LocalSQLite):
    """Authoritative canonical database using full durability settings."""

    store_name = "canonical"
    _deletion_fences: set[str] | None = None
    _projection_deletion_fences: set[str] | None = None
    _projection_deletions: Counter[str] | None = None
    # The deletions that closed the inbox. Expiry does not.
    _projection_closures: Counter[str] | None = None
    # The last deletions, with the conversations that lost messages. None stands for unknown ones.
    _projection_removals: dict[str, tuple[tuple[int, frozenset[str] | None], ...]] | None = None
    # The account whose deletion has raised its fence and not its count. The lock admits one at a time.
    committing_deletion: str | None = None

    def __init__(self, *args, **options) -> None:
        super().__init__(*args, **options)
        self.writer = StoreWriter()

    def track_deletion_fences(self, accounts: frozenset[str]) -> None:
        with self.read_snapshot() as connection:
            deleted = connection.execute(
                """SELECT creator_account_id FROM deletion_barriers
                   UNION SELECT creator_account_id FROM projection_work INDEXED BY projection_work_pending
                   WHERE completed_at IS NULL"""
            )
            self._projection_deletion_fences = {
                row[0] for row in deleted if self.projection_deletion_pending_in(connection, row[0])
            }
        self._deletion_fence_lock = RLock()
        self._projection_deletions = self._projection_deletions or Counter()
        self._projection_closures = self._projection_closures or Counter()
        self._projection_removals = self._projection_removals or {}
        self._deletion_fences = set(accounts)

    def deletion_fenced(self, account: str) -> bool:
        fences = self._deletion_fences
        return fences is not None and account in fences

    def projection_deletion_fenced(self, account: str) -> bool:
        fences = self._projection_deletion_fences
        return fences is not None and account in fences

    def deletion_count(self, account: str) -> int:
        """Return a value that each deletion changes."""
        return self._projection_deletions[account] if self._projection_deletions is not None else 0

    def named_removals(self, account: str) -> dict[str, Any]:
        """Return the count of the deletions and their conversations, as each frame tells them to a page.

        After the count `removed_since`, every conversation that lost messages is named with the count of its last one.
        """
        entries = (self._projection_removals or {}).get(account, ())
        count = since = entries[-1][0] if entries else 0
        last: dict[str, int] = {}
        for number, names in reversed(entries):
            if names is None or len(last.keys() | names) > REMOVED_CONVERSATIONS_LIMIT:
                break
            since, last = number - 1, {**dict.fromkeys(sorted(names), number), **last}
        return {"removals": count, "removed_since": since, "removed": last}

    def _count_deletion(self, account: str, removed: frozenset[str] | None, *, closing: bool = True) -> None:
        count = self._projection_deletions[account] + 1
        if removed and len(removed) > REMOVED_CONVERSATIONS_LIMIT:
            removed = None
        self._projection_removals[account] = (
            *self._projection_removals.get(account, ())[1 - REMOVALS_KEPT:], (count, removed))
        self._projection_deletions[account] = count
        self._projection_closures[account] += closing

    @staticmethod
    def _removed_conversations(connection: sqlite3.Connection, account: str, revision: int) -> frozenset[str] | None:
        if connection.execute("PRAGMA user_version").fetchone()[0] < 33:
            return None
        names = {row[0] for row in connection.execute(
            f"""SELECT conversation_id FROM projection_work
               WHERE creator_account_id=? AND canonical_revision>? AND work_kind!='coverage'
                 AND (erase=1 OR conversation_id IS NULL OR {EXPIRY_WORK})""", (account, revision),
        )}
        return None if None in names else frozenset(names)

    def projection_deletion_mark(self, account: str) -> int | None:
        """Return the count of the deletions that close the inbox, or None while one is pending."""
        # A deletion raises its fence before the count, so read them in the opposite order.
        count = self._projection_closures[account] if self._projection_closures is not None else 0
        return None if self.projection_deletion_fenced(account) else count

    @classmethod
    def projection_deletion_pending_in(cls, connection: sqlite3.Connection, account: str) -> bool:
        """Say whether a deletion closes the inbox. A replay of expired messages does not."""
        return cls.removals_pending_in(connection, account)[0]

    @staticmethod
    def removals_pending_in(connection: sqlite3.Connection, account: str) -> tuple[bool, str | None, bool]:
        """Return whether a deletion closes the inbox, the time of the newest sweep that waits for its replay,
        and whether nothing but sweeps waits.
        """
        keyed = connection.execute("PRAGMA user_version").fetchone()[0] >= 33
        rows = connection.execute(
            # Older writers recorded upstream tombstones without an erasure flag.
            f"""SELECT erase OR (message_ids IS NULL AND work_kind!='coverage' AND EXISTS (
                       SELECT 1 FROM entity_tombstones AS t
                        WHERE t.creator_account_id=projection_work.creator_account_id
                          AND t.deleted_at=projection_work.created_at
                          AND (projection_work.conversation_id IS NULL OR projection_work.conversation_id=t.chat_id)
                   )), CASE WHEN {EXPIRY_WORK} THEN created_at END
                 FROM projection_work INDEXED BY projection_work_pending
                WHERE creator_account_id=? AND completed_at IS NULL""", (account,),
        ).fetchall() if keyed else []
        # Without the keys an expiry looks like any other deletion.
        other = "work.message_ids IS NULL OR work.erase" if keyed else "1"
        closing = any(row[0] for row in rows) or any(row[0] for row in connection.execute(
            PROJECTION_DELETION_PENDING_SQL.format(value=other, account="?"), (account,),
        ))
        sweeps = [row[1] for row in rows]
        return closing, max(filter(None, sweeps), default=None), bool(sweeps) and None not in sweeps

    @staticmethod
    def deletion_pending_in(connection: sqlite3.Connection, account: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM derived_deletion_work WHERE creator_account_id=? AND completed_revision<target_revision",
            (account,),
        ).fetchone() is not None

    def _note_removal(self) -> None:
        # Within its transaction, so no checkpoint can succeed between this and the commit.
        with _CONNECTION_COUNTS_LOCK:
            _REMOVALS[self.path] += 1

    @contextmanager
    def deletion_transaction(self, account: str, *, removes: bool = True) -> Iterator[sqlite3.Connection]:
        """Commit what can remove something, and tell the erasure worker if it did and derived clean-up is left.

        What was left before is not told, because each pass of the worker commits here and would wake it again.
        An activation of the inbox only ends a removal. It says that it removes nothing itself.
        """
        fences = self._deletion_fences
        projection_fences = self._projection_deletion_fences
        if fences is None or projection_fences is None:
            with self.transaction() as connection:
                if removes:
                    self._note_removal()
                yield connection
            return

        with then_look_again(), self._deletion_fence_lock:
            checks = (
                (fences, self.deletion_pending_in),
                (projection_fences, self.projection_deletion_pending_in),
            )
            previous = tuple(account in tracked for tracked, _ in checks)
            pending, head = None, "SELECT canonical_revision FROM account_heads WHERE creator_account_id=?"
            deleted, removed = False, None
            try:
                with self.transaction() as connection:
                    if removes:
                        self._note_removal()
                    revision = connection.execute(head, (account,)).fetchone()
                    yield connection
                    closing, swept_at, _ = self.removals_pending_in(connection, account)
                    pending = self.deletion_pending_in(connection, account), closing
                    self.committing_deletion = account
                    # Publish before deletion commits and clear after durable activation or acknowledgement.
                    for (tracked, _), blocked in zip(checks, pending):
                        if blocked:
                            tracked.add(account)
                    # Upkeep beside a deletion that still waits for its replay deletes nothing.
                    if (closing or swept_at) and connection.execute(head, (account,)).fetchone() != revision:
                        removed = self._removed_conversations(connection, account, revision[0] if revision else 0)
                        deleted = removed != frozenset()
            except BaseException:
                if deleted:
                    self._count_deletion(account, None, closing=pending[1])
                if pending is not None and pending != previous:
                    # A post-commit error can leave the transaction durable.
                    try:
                        with self.read_snapshot() as connection:
                            for tracked, check in checks:
                                if not check(connection, account):
                                    tracked.discard(account)
                    except (sqlite3.Error, SQLiteConfigurationError):
                        pass
                raise
            else:
                # A reader that knows the names can read again at once, so the messages must be gone by then.
                if deleted:
                    self._count_deletion(account, removed, closing=pending[1])
            finally:
                self.committing_deletion = None
                if deleted and pending[0]:
                    erasure_due.tell()
            for (tracked, _), blocked in zip(checks, pending):
                if not blocked:
                    tracked.discard(account)


class AuthSQLite(LocalSQLite):
    """Authoritative local authentication database."""

    @property
    def dependency_authority_gate(self):
        """Share short dependency authority commits across owner facades."""
        with _CONNECTION_COUNTS_LOCK:
            return _DEPENDENCY_AUTHORITY_LOCKS.setdefault(self.path, RLock())

    store_name = "auth"
    finalize_evidence = None


class ProjectionsSQLite(LocalSQLite):
    """Disposable projections database using the accepted full-sync topology."""

    store_name = "projections"

    @staticmethod
    def scan_capacity(db):
        """Independent full sums for migration, audit and recovery only."""
        values = {
            'account_rows': db.execute('SELECT count(*) FROM nlp_accounts').fetchone()[0],
            'source_rows': db.execute('SELECT count(*) FROM nlp_sources').fetchone()[0],
        }
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nlp_report_sources'").fetchone():
            values['record_bytes'] = db.execute('SELECT COALESCE(sum(length(document)),0) FROM nlp_records').fetchone()[0]
            values['snapshot_bytes'] = sum(
                db.execute(f'SELECT COALESCE(sum(length(document)),0) FROM {table}').fetchone()[0]
                for table in ('nlp_snapshots', 'nlp_snapshot_source_pages'))
            return values

        def total(table, fields, numeric=0):
            costs = [f'coalesce(length(CAST({column} AS BLOB)),0)' for column in fields.split()]
            expression = '+'.join(costs + [str(numeric * 8)])
            return db.execute(f'SELECT coalesce(sum({expression}),0) FROM {table}').fetchone()[0]

        count, size = db.execute('SELECT count(*),coalesce(sum(record_bytes),0) FROM nlp_report_sources').fetchone()
        values['report_rows'] = count
        values['record_bytes'] = size
        if db.execute('PRAGMA user_version').fetchone()[0] == 55:
            keys = 'account_ref source_ref conversation_id message_id'
            values['queue_locator_bytes'] = total('nlp_sources', keys)
            values['report_locator_bytes'] = total('nlp_report_sources', keys)
        subjects = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nlp_subjects'").fetchone()
        values['literal_bytes'] = (total('nlp_report_findings', 'literal_key') + total('nlp_subjects', 'key')
                                   if subjects else total('nlp_report_findings', 'literal_key phrase_id node_id'))
        if not subjects:
            values['snapshot_bytes'] = total(
                'nlp_report_sources', 'account_ref message_id conversation_id source_ref source_version speaker_ref '
                'status coverage contribution_id record_sha256 direction conversation_ref topic_coverage invalid_reason', 6)
            values['snapshot_bytes'] += total('nlp_report_findings', 'account_ref message_id category_id task reason', 2)
        return values

    @classmethod
    def verify_capacity_in(cls, db, *, allow_legacy_backup=False):
        version = db.execute('PRAGMA user_version').fetchone()[0] if allow_legacy_backup else None
        if allow_legacy_backup and version in ANALYTICS_BACKUP_SCHEMA_VERSIONS:
            values = _checked_capacity_rows(db, 'analytics_capacity', creating_version=version)
        else:
            values = capacity_values(db, 'analytics_capacity')
        if values != cls.scan_capacity(db):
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
