import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from shutil import copy2, copytree

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api import security
from app.persistence import auth
from app.persistence.migrations import MigrationChecksumError, MigrationRunner
from tests.kept_connections import connections_kept
from tests.test_auth_store import issue_session


pytestmark = [
    pytest.mark.ci_tier("integration"),
    pytest.mark.windows_compat,
    pytest.mark.skipif(os.name != "nt", reason="Uses Windows file identity and WAL handling"),
]


@pytest.fixture
def request_store(tmp_path, monkeypatch):
    catalog = copytree(Path(auth.__file__).with_name("auth_sql"), tmp_path / "auth_sql")
    monkeypatch.setattr(auth, "__file__", str(tmp_path / "auth.py"))
    location = tmp_path / "auth.sqlite3"
    monkeypatch.setattr(security.settings, "auth_database_path", location)
    store = auth.SQLiteAuthenticationStore(location)
    backup = copy2(location, tmp_path / "backup.sqlite3")
    session = issue_session(store, datetime.now(timezone.utc))
    checks = []
    validate = MigrationRunner._validate_database

    def counted(connection):
        checks.append(True)
        validate(connection)

    monkeypatch.setattr(MigrationRunner, "_validate_database", staticmethod(counted))
    app = FastAPI()

    @app.get("/protected")
    def protected(policy=Depends(security.get_authenticated_runtime_policy)):
        return {"role": policy.identity.role}

    with TestClient(app) as client:
        client.cookies.set(security.settings.bridge_session_cookie_name,
                           security.webauthn_session_token(session.policy.identity, session.session_value))
        yield client, store.database, catalog / "0001_local_authentication.sql", backup, checks


def test_unchanged_auth_is_validated_once(request_store):
    client, _, _, _, checks = request_store
    assert client.get("/protected").status_code == 200
    assert client.get("/protected").status_code == 200
    assert len(checks) == 1


def test_auth_owner_and_session_share_only_unchanged_validation(request_store):
    client, database, _, _, checks = request_store
    auth.SQLiteAuthenticationStore(database.path)
    assert client.get("/protected").status_code == 200
    auth.SQLiteAuthenticationStore(database.path)
    assert len(checks) == 1
    with database.transaction() as connection:
        connection.execute("UPDATE bridge_sessions SET revoked_at=?", (datetime.now(timezone.utc).isoformat(),))
    auth.SQLiteAuthenticationStore(database.path)
    assert client.get("/protected").status_code == 401
    assert len(checks) == 2


def test_live_wal_session_reuses_only_verified_frames(request_store):
    client, database, _, _, checks = request_store
    with database.read() as writer:
        writer.execute("CREATE TABLE wal_test (id INTEGER PRIMARY KEY)")
        for _ in range(2):
            assert client.get("/protected").status_code == 200
            auth.SQLiteAuthenticationStore(database.path)
        assert len(checks) == 1
        writer.execute("UPDATE bridge_sessions SET revoked_at=?", (datetime.now(timezone.utc).isoformat(),))
        assert client.get("/protected").status_code == 401
        assert len(checks) == 2


def test_auth_revocation_committed_during_validation_read_is_observed(request_store, monkeypatch):
    client, database, _, _, _ = request_store
    assert client.get("/protected").status_code == 200
    read = auth.SQLiteAuthenticationStore._read_bridge_session
    revoked = False

    def revoke_before_read(store, connection, session_value, **kwargs):
        nonlocal revoked
        if not revoked:
            revoked = True
            with database.transaction() as writer:
                writer.execute("UPDATE bridge_sessions SET revoked_at=?",
                               (datetime.now(timezone.utc).isoformat(),))
        return read(store, connection, session_value, **kwargs)

    monkeypatch.setattr(auth.SQLiteAuthenticationStore, "_read_bridge_session", revoke_before_read)
    assert client.get("/protected").status_code == 401


@pytest.mark.parametrize("warm", [False, True], ids=["before_start", "during_run"])
def test_auth_catalog_edit_requires_revalidation(request_store, warm):
    client, _, migration, _, _ = request_store
    if warm:
        assert client.get("/protected").status_code == 200
    before = migration.stat()
    current = migration.read_bytes()
    migration.write_bytes(current.replace(b"CREATE", b"create", 1))
    os.utime(migration, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(MigrationChecksumError):
        client.get("/protected")


def test_auth_pending_catalog_migration_uses_forward_runner(request_store):
    client, database, migration, _, _ = request_store
    assert client.get("/protected").status_code == 200
    version = len(list(migration.parent.glob("*.sql"))) + 1
    migration.with_name(f"{version:04d}_fixture_extension.sql").write_bytes(
        b"CREATE TABLE fixture_extension(value INTEGER);\n"
    )
    assert client.get("/protected").status_code == 200
    with database.read() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == version


def test_auth_identical_file_replacement_requires_revalidation(request_store, tmp_path):
    client, database, _, _, checks = request_store
    assert client.get("/protected").status_code == 200
    replacement = copy2(database.path, tmp_path / "replacement.sqlite3")
    replacement.replace(database.path)
    assert client.get("/protected").status_code == 200
    assert len(checks) == 2
    assert client.get("/protected").status_code == 200
    assert len(checks) == 2


@pytest.mark.parametrize("retain_wal", [False, True], ids=["checkpointed", "wal"])
def test_auth_ledger_edit_requires_revalidation(request_store, retain_wal):
    client, database, _, _, _ = request_store
    assert client.get("/protected").status_code == 200

    def change_ledger():
        with database.transaction() as connection:
            connection.execute("UPDATE schema_migrations SET checksum=? WHERE version=1", ("0" * 64,))

    if retain_wal:
        with database.read():
            change_ledger()
            assert database.path.with_suffix(".sqlite3-wal").stat().st_size > 0
            with pytest.raises(MigrationChecksumError):
                client.get("/protected")
    else:
        change_ledger()
        with pytest.raises(MigrationChecksumError):
            client.get("/protected")


def test_auth_in_place_restore_requires_revalidation(request_store):
    client, database, _, backup, checks = request_store
    assert client.get("/protected").status_code == 200
    identity = database.path.stat().st_ino
    database.path.write_bytes(backup.read_bytes())
    assert database.path.stat().st_ino == identity
    assert client.get("/protected").status_code == 401
    assert len(checks) == 2
    assert client.get("/protected").status_code == 401
    assert len(checks) == 2

@pytest.mark.parametrize("concurrent_write", [False, True])
def test_runtime_authentication_uses_current_schema_without_the_migration_lock(request_store, monkeypatch, concurrent_write):
    from app.api.endpoints.webauthn import authentication_store
    from app.persistence.migrations import InstallationMigrationLock

    client, database, _, _, _ = request_store
    if concurrent_write:
        monkeypatch.setattr(auth.SQLiteAuthenticationStore, "_finish_validation", lambda *args: False)
    with InstallationMigrationLock(database.path.parent / ".auth-migration.lock"):
        assert authentication_store().database.path == database.path
        assert client.get("/protected").status_code == 200

def test_idle_progress_reconciliation_preserves_startup_validation(request_store):
    client, database, _, _, checks = request_store
    store = auth.SQLiteAuthenticationStore(database.path)
    for _ in range(2):
        store.reconcile_onboarding_progress(observed_at=datetime.now(timezone.utc))
        assert client.get("/protected").status_code == 200
    assert len(checks) == 1


def test_pairing_probe_reuses_admission_connection(request_store, monkeypatch):
    _, database, _, _, _ = request_store
    connections = []
    connect = auth.AuthSQLite.connect

    def counted(self, **kwargs):
        connections.append(True)
        return connect(self, **kwargs)

    monkeypatch.setattr(auth.AuthSQLite, "connect", counted)
    auth.SQLiteAuthenticationStore(database.path)
    assert len(connections) == 1


@pytest.mark.parametrize("ending", ["revoked", "principal revoked", "expired"])
def test_an_ended_session_is_refused_at_the_next_request_while_connections_stay_open(request_store, monkeypatch, ending):
    client, database, _, _, _ = request_store
    with connections_kept():
        store = auth.SQLiteAuthenticationStore(database.path)
        for _ in range(2):
            assert client.get("/protected").status_code == 200
        with store.database.read() as connection:
            session, principal = connection.execute("SELECT session_id, principal_id FROM bridge_sessions").fetchone()
        assert database.open_connection_count(database.path)
        if ending == "revoked":
            store.revoke(auth.RevocationKey(auth.RevocationScopeType.BRIDGE_SESSION, session))
        elif ending == "principal revoked":
            store.revoke(auth.RevocationKey(auth.RevocationScopeType.PRINCIPAL, principal))
        else:
            later = datetime.now(timezone.utc) + timedelta(hours=1, seconds=1)
            monkeypatch.setattr(auth.SQLiteAuthenticationStore, "_now", lambda self: later)
        assert client.get("/protected").status_code == 401
