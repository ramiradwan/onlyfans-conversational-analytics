from __future__ import annotations

from contextlib import closing
import subprocess
import sys
from threading import Event, Thread

import pytest

from app.persistence import database as database_module

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows owner-only file security")
def test_interrupted_reopen_keeps_private_wal_and_shared_memory(tmp_path):
    from app.persistence.private_files import private_file_identity

    database = database_module.AuthSQLite(tmp_path / "auth.sqlite3", encryption_key=b"r" * 32)
    with database.fresh(create=True) as connection:
        connection.execute("CREATE TABLE sample (value INTEGER NOT NULL)")
        connection.execute("INSERT INTO sample VALUES (42)")
    sidecars = [database.path.with_name(database.path.name + suffix) for suffix in ("-wal", "-shm")]
    assert not any(path.exists() for path in sidecars)

    # Model power loss after SQLite has opened the WAL, before the ordinary
    # final permission check can run. No application write is in flight.
    program = """
import os
from pathlib import Path
import sys
from app.persistence.database import AuthSQLite

database = AuthSQLite(Path(sys.argv[1]), encryption_key=b"r" * 32)
database._restrict_permissions = lambda: os._exit(41)
database.connect()
"""
    result = subprocess.run([sys.executable, "-B", "-c", program, str(database.path)],
                            capture_output=True, timeout=30)
    assert result.returncode == 41, result.stderr
    for path in sidecars:
        assert private_file_identity(path, repair_permissions=False)
    with closing(database_module.open_encrypted_sqlite(database.path, b"r" * 32, read_only=True)) as reader:
        assert reader.execute("SELECT value FROM sample").fetchone()[0] == 42


@pytest.mark.skipif(sys.platform != "win32", reason="Windows owner-only file security")
@pytest.mark.parametrize("existing", [False, True], ids=["fresh", "converted-from-delete"])
def test_first_wal_connection_keeps_private_sidecars_when_another_closes(tmp_path, existing):
    from app.persistence.private_files import private_file_identity

    database = database_module.AuthSQLite(tmp_path / "auth.sqlite3", encryption_key=b"r" * 32)
    if existing:
        with closing(database_module.open_encrypted_sqlite(database.path, b"r" * 32)) as previous:
            previous.execute("PRAGMA journal_mode = DELETE")
            previous.execute("CREATE TABLE sample (value INTEGER)")
    with database.fresh(create=True) as first:
        with closing(database.connect()) as second:
            second.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()
        first.execute("BEGIN IMMEDIATE")
        for suffix in ("-shm", "-wal"):
            path = database.path.with_name(database.path.name + suffix)
            assert private_file_identity(path, repair_permissions=False)
        first.rollback()


def test_connection_ownership_rejects_other_owners_detached_and_closed_handles(tmp_path):
    database = database_module.CanonicalSQLite(tmp_path / 'owned.sqlite3', encryption_key=b'r' * 32)
    other_owner = database_module.CanonicalSQLite(database.path, encryption_key=b'r' * 32)
    with database.fresh(create=True) as owned, closing(other_owner.connect()) as foreign:
        assert database.owns_connection(owned)
        assert not database.owns_connection(foreign)
        assert not other_owner.owns_connection(owned)
        with closing(database.open_detached(tmp_path / 'detached.sqlite3')) as detached:
            assert not database.owns_connection(detached)
        owned.close()
        assert not database.owns_connection(owned)


class ProbeLock:
    def __init__(self) -> None:
        self.depth = 0

    def __enter__(self):
        self.depth += 1
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.depth -= 1

    @property
    def entered(self) -> bool:
        return self.depth > 0


def test_native_open_and_close_use_same_transition_lock(tmp_path, monkeypatch) -> None:
    path = (tmp_path / "transition.sqlite3").resolve()
    probe = ProbeLock()
    with database_module._CONNECTION_COUNTS_LOCK:
        database_module._CONNECTION_TRANSITION_LOCKS[path] = probe

    original_connect = database_module.sqlite3.connect
    native_open_observed = False

    def checked_connect(*args, **kwargs):
        nonlocal native_open_observed
        assert probe.entered
        native_open_observed = True
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(database_module.sqlite3, "connect", checked_connect)
    database = database_module.ProjectionsSQLite(path, encryption_key=b"r" * 32)
    connection = database.connect(create=True)
    assert native_open_observed

    original_close_native = database_module._TrackedConnection._close_native
    native_close_observed = False

    def checked_close(self) -> None:
        nonlocal native_close_observed
        assert probe.entered
        assert database_module.LocalSQLite.open_connection_count(path) == 1
        native_close_observed = True
        original_close_native(self)

    monkeypatch.setattr(
        database_module._TrackedConnection,
        "_close_native",
        checked_close,
    )
    connection.close()

    assert native_close_observed
    assert database_module.LocalSQLite.open_connection_count(path) == 0


def test_blocked_native_close_remains_tracked_until_native_teardown_finishes(
    tmp_path,
    monkeypatch,
) -> None:
    path = tmp_path / "blocked-close.sqlite3"
    database = database_module.ProjectionsSQLite(path, encryption_key=b"r" * 32)
    connection = database.connect(create=True)
    close_started = Event()
    release_close = Event()
    errors: list[BaseException] = []
    original_close_native = database_module._TrackedConnection._close_native

    def blocked_close(self) -> None:
        close_started.set()
        release_close.wait()
        original_close_native(self)

    monkeypatch.setattr(
        database_module._TrackedConnection,
        "_close_native",
        blocked_close,
    )

    def close_connection() -> None:
        try:
            connection.close()
        except BaseException as error:  # pragma: no cover - asserted below
            errors.append(error)

    closer = Thread(target=close_connection)
    closer.start()
    assert close_started.wait(30), "native SQLite close did not begin"

    assert database_module.LocalSQLite.open_connection_count(path) == 1
    with pytest.raises(
        database_module.SQLiteConfigurationError,
        match="requires closed connections",
    ):
        with database_module.LocalSQLite.exclusive_lifecycle(path):
            pass

    release_close.set()
    closer.join(30)
    assert not closer.is_alive(), "native SQLite close did not complete"
    assert errors == []
    assert database_module.LocalSQLite.open_connection_count(path) == 0


@pytest.mark.parametrize("opening", ["runtime", "detached", "encrypted"])
def test_connection_configuration_cancellation_closes_native_handle(
    tmp_path, monkeypatch, opening: str,
) -> None:
    import asyncio

    path = tmp_path / "cancelled-open.sqlite3"
    database = database_module.ProjectionsSQLite(path, encryption_key=b"r" * 32)
    original_connect = database_module.sqlite3.connect
    connections = []

    def connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connections.append(connection)
        return connection

    def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(database_module.sqlite3, "connect", connect)
    if opening == "encrypted":
        monkeypatch.setattr(database_module, "_configure_connection_cipher", cancelled)
        operation = lambda: database_module.open_encrypted_sqlite(path, b"r" * 32)
    else:
        monkeypatch.setattr(database, "_configure_cipher", cancelled)
        operation = lambda: database.connect(create=True) if opening == "runtime" else database.open_detached(path)
    with pytest.raises(asyncio.CancelledError):
        operation()
    assert len(connections) == 1
    assert database_module.LocalSQLite.open_connection_count(path) == 0
    with pytest.raises(database_module.sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")



def test_private_file_observation_preserves_live_sqlcipher_write_lock(tmp_path):
    """A second process must never acquire an active transaction's write lock."""
    import os
    import stat
    from app.persistence.private_files import PrivateFileSecurityError, private_file_identity

    database = database_module.ProjectionsSQLite(tmp_path / "write-lock.sqlite3", encryption_key=b"r" * 32)
    with database.fresh(create=True) as connection:
        connection.execute("CREATE TABLE fixture (value INTEGER NOT NULL)")
        connection.execute("INSERT INTO fixture VALUES (1)")

    contender = """
import sys
from app.persistence.database import open_encrypted_sqlite
from app.persistence.sqlite_api import OperationalError
connection = open_encrypted_sqlite(sys.argv[1], b'r' * 32)
try:
    connection.execute('PRAGMA busy_timeout=0')
    try:
        connection.execute('BEGIN IMMEDIATE')
    except OperationalError as error:
        if str(error) != 'database is locked':
            raise
        print('blocked')
    else:
        connection.rollback()
        print('acquired')
finally:
    connection.close()
"""

    def competing_writer():
        result = subprocess.run(
            [sys.executable, "-c", contender, str(database.path)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        return result.stdout.strip()

    with database.transaction() as connection:
        connection.execute("UPDATE fixture SET value=2")
        assert competing_writer() == "blocked"
        # Exercise read-only identity checks and the repair path, including
        # the WAL and SHM observations made by the actual persistence layer.
        identity = private_file_identity(database.path, repair_permissions=False)
        assert identity
        if hasattr(os, "O_PATH"):
            # Exercise actual mode repair on the locked inode as well as the
            # already-private observation. Read-only verification must refuse
            # the insecure mode without changing it.
            os.chmod(database.path, 0o640)
            with pytest.raises(PrivateFileSecurityError):
                private_file_identity(database.path, repair_permissions=False)
            assert stat.S_IMODE(database.path.stat().st_mode) == 0o640
            assert competing_writer() == "blocked"
            assert private_file_identity(database.path) == identity
            assert stat.S_IMODE(database.path.stat().st_mode) == 0o600
        database._restrict_permissions()
        assert competing_writer() == "blocked"
    assert competing_writer() == "acquired"
    with database.read() as connection:
        assert connection.execute("SELECT value FROM fixture").fetchone()[0] == 2
