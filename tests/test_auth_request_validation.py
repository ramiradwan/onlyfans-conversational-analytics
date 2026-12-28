"""Session checks answer from memory until a commit to the sign-in store or the end of what they rest on."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from shutil import copy2, copyfile, copytree
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api import security
from app.api.endpoints import transport_ws
from app.persistence import auth
from app.persistence.auth import AuthContext, RevocationKey, RevocationScopeType, SQLiteAuthenticationStore
from app.persistence.database import held_answers
from app.persistence.migrations import MigrationChecksumError, MigrationRunner
from app.transport import manager
from tests.kept_connections import connections_kept
from tests.test_auth_store import issue_session
from tests.wait_support import TEST_WAIT_SECONDS


pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]
LIVE = 200, True, True
ENDED = 401, False, False


@pytest.fixture(scope="module")
def signed_in(tmp_path_factory, auth_schema):
    path = copyfile(auth_schema, tmp_path_factory.mktemp("signed-in") / "auth.sqlite3")
    instant = datetime.now(timezone.utc)
    return path, instant, issue_session(SQLiteAuthenticationStore(path, clock=lambda: instant), instant)


@pytest.fixture
def page(tmp_path, signed_in, monkeypatch):
    """One page with a session, the full checks of its store, and what a request, a send and the desktop check say."""
    source, instant, session = signed_in
    path = copyfile(source, tmp_path / "auth.sqlite3")
    monkeypatch.setattr(security.settings, "auth_database_path", path)
    checks, validate = [], MigrationRunner._validate_database
    monkeypatch.setattr(MigrationRunner, "_validate_database",
                        staticmethod(lambda connection: checks.append(True) or validate(connection)))
    now = SimpleNamespace(value=instant)
    store = SQLiteAuthenticationStore(path, clock=lambda: now.value)
    monkeypatch.setitem(auth._session_stores, path, store)
    identity = session.policy.identity
    name = security.settings.bridge_session_cookie_name
    cookies = {name: security.webauthn_session_token(identity, session.session_value)}
    socket = SimpleNamespace(cookies=cookies, state=SimpleNamespace(), url=SimpleNamespace(path="/ws/bridge"), scope={})
    transport_ws._guard_pairing_reader(socket, SimpleNamespace(
        marker=None, capabilities=(), creator_account_id=identity.creator_account_id, principal_id=identity.principal_id))
    guard = socket.state.pairing_reader
    app = FastAPI()

    @app.get("/protected")
    def protected(policy=Depends(security.get_authenticated_runtime_policy)):
        return {"role": policy.identity.role}

    def sent():
        try:
            return asyncio.run(manager.session_allows(guard))
        except security.HTTPException:
            return False

    def answers():
        return client.get("/protected").status_code, sent(), store.desktop_session_is_open(session.session_id)

    with TestClient(app, cookies=cookies) as client:
        assert answers() == LIVE
        yield SimpleNamespace(path=path, store=store, now=now, session=session, cookies=cookies, client=client,
                              checks=checks, guard=guard, answers=answers)


def test_held_answer_needs_no_thread_and_no_file(page, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("A held answer was looked up elsewhere")

    with monkeypatch.context() as patch:
        for name in ("connect", "read", "read_snapshot", "transaction"):
            patch.setattr(auth.AuthSQLite, name, unexpected)
        patch.setattr(Path, "stat", unexpected)
        patch.setattr(manager, "asyncio", SimpleNamespace(to_thread=unexpected))
        assert asyncio.run(manager.session_allows(page.guard))
        assert page.store.desktop_session_is_open(page.session.session_id)
        assert page.guard()


@pytest.mark.parametrize("scope, value", [
    (RevocationScopeType.BRIDGE_SESSION, None),
    (RevocationScopeType.WEBAUTHN_CREDENTIAL, "credential-1"),
    (RevocationScopeType.PRINCIPAL, "principal-1"),
    (RevocationScopeType.CREATOR_ACCOUNT, "creator-1"),
    (RevocationScopeType.INSTALLATION, "brain-installation-1"),
    (RevocationScopeType.VERIFIED_GRANT, "membership-grant-1"),
])
def test_revocation_ends_held_answers_on_every_path(page, scope, value):
    # Another owner of the same file writes it.
    SQLiteAuthenticationStore(page.path).revoke(RevocationKey(scope, value or page.session.session_id))
    assert page.answers() == ENDED


def test_a_commit_that_ends_no_session_only_repeats_the_read(page):
    page.store.revoke(RevocationKey(RevocationScopeType.AGENT_PAIRING, "pairing-1"))
    assert not page.guard.held()
    assert page.answers() == LIVE
    assert page.guard.held()


def test_a_clock_rollback_during_a_read_cannot_extend_a_grant_backwards(page, monkeypatch):
    page.store.revoke(RevocationKey(RevocationScopeType.AGENT_PAIRING, "pairing-1"))
    end = page.store._session_end

    def rewind(connection, session):
        page.now.value -= timedelta(minutes=2)
        return end(connection, session)

    monkeypatch.setattr(page.store, "_session_end", rewind)
    assert page.guard()
    assert not page.guard.held()
    assert page.answers() == (401, False, True)


@pytest.mark.parametrize("ends", ["session", "grant"])
def test_held_answer_ends_with_the_session_and_each_grant(page, ends):
    start = page.now.value
    end = page.session.policy.expires_at
    if ends == "grant":
        end = start + timedelta(minutes=5)
        with page.store.database.transaction() as connection:
            connection.execute("UPDATE verified_grant_references SET expires_at=? "
                               "WHERE reference_id='membership-grant-1'", (auth._time_text(end),))
        assert page.answers() == LIVE
    page.now.value = end - timedelta(microseconds=1)
    assert page.guard.held() and page.answers() == LIVE
    page.now.value = end
    # The desktop check covers the session and the lock, not the grants.
    assert page.answers() == (401, False, ends == "grant")
    page.now.value = start - timedelta(minutes=1)
    assert not page.guard.held()


@pytest.mark.parametrize("account, suffix", [("creator-1", "x"), ("creator-2", "")], ids=["session", "account"])
def test_held_answer_serves_no_other_session_or_account(page, account, suffix):
    name = security.settings.bridge_session_cookie_name
    page.cookies[name] = security.webauthn_session_token(
        AuthContext("principal-1", account, "creator"), page.session.session_value + suffix)
    page.client.cookies.clear()
    page.client.cookies.set(name, page.cookies[name])
    assert not page.guard.held()
    assert page.answers() == (401, False, True)


def test_a_check_from_before_a_commit_leaves_no_answer(page, monkeypatch):
    read, sign_out = SQLiteAuthenticationStore._read_bridge_session, [page.session.session_id]

    def signed_out_after_reading(*args, **kwargs):
        session = read(*args, **kwargs)
        if sign_out:
            page.store.revoke(RevocationKey(RevocationScopeType.BRIDGE_SESSION, sign_out.pop()))
        return session

    page.store.revoke(RevocationKey(RevocationScopeType.AGENT_PAIRING, "pairing-1"))
    monkeypatch.setattr(SQLiteAuthenticationStore, "_read_bridge_session", signed_out_after_reading)
    assert page.guard()
    assert not sign_out and page.answers() == ENDED


def test_no_answer_is_held_during_a_commit(page):
    with held_answers(page.path).commit():
        assert not page.guard.held()
        assert page.guard()
        assert not page.guard.held()
    assert not page.guard.held()


def test_a_failed_read_leaves_no_answer(page, monkeypatch):
    held_answers(page.path).clear()
    with monkeypatch.context() as patch:
        patch.setattr(SQLiteAuthenticationStore, "_session_end", lambda *args: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            page.guard()
        assert not page.guard.held()
    assert page.answers() == LIVE


def test_the_owners_of_a_file_share_its_full_check(page):
    with page.store.database.transaction() as connection:
        connection.execute("UPDATE bridge_sessions SET csrf_digest=csrf_digest")
    SQLiteAuthenticationStore(page.path).reconcile_onboarding_progress(observed_at=page.now.value)
    assert page.answers() == LIVE
    assert len(page.checks) == 1


def test_another_file_is_checked_at_the_next_read(page, tmp_path):
    replacement = copy2(page.path, tmp_path / "replacement.sqlite3")
    replacement.replace(page.path)
    for _ in range(2):
        SQLiteAuthenticationStore(page.path)
        assert page.answers() == LIVE
        assert len(page.checks) == 2


def test_a_replacement_by_this_process_ends_held_answers(page, auth_schema):
    with auth.AuthSQLite.exclusive_lifecycle(page.path) as path:
        assert not page.guard.held()
        path.write_bytes(auth_schema.read_bytes())
    assert page.answers() == ENDED
    assert len(page.checks) == 2


def test_observing_a_different_file_ends_every_held_answer(page, tmp_path, auth_schema):
    copyfile(auth_schema, tmp_path / "earlier.sqlite3").replace(page.path)
    with page.store.database.read():
        assert not page.guard.held()
    assert page.answers() == ENDED
    assert len(page.checks) == 2


@pytest.mark.parametrize("vanished", ["before observation", "before open"])
def test_a_missing_file_ends_answers_even_when_the_open_fails(page, tmp_path, monkeypatch, vanished):
    from app.persistence import sqlite_api

    connect = auth.AuthSQLite.connect
    moved = tmp_path / "moved.sqlite3"

    def open_missing(store, **options):
        if vanished == "before open":
            page.path.rename(moved)
        else:
            assert not page.guard.held()
        return connect(store, **options)

    with connections_kept():
        if vanished == "before observation":
            page.path.rename(moved)
        monkeypatch.setattr(auth.AuthSQLite, "connect", open_missing)
        with pytest.raises(sqlite_api.OperationalError), page.store.database.read():
            pytest.fail("The missing file was opened")
        assert not page.guard.held()
        assert page.answers() == ENDED
        assert not page.path.exists()


def test_a_kept_connection_refuses_changed_files_and_forgets_its_answers(page, tmp_path):
    from app.persistence import database

    with connections_kept():
        with page.store.database.read() as connection:
            pass
        if os.name == "nt":
            other = copy2(page.path, tmp_path / "other.sqlite3")
            with pytest.raises(PermissionError):
                other.replace(page.path)
        connection._secured_file_identities = ()
        with pytest.raises(database.SQLiteFileChangedError), page.store.database.read():
            pytest.fail("The old connection was reused")
        assert not page.guard.held()
        assert page.answers() == LIVE
        assert len(page.checks) == 2


def test_a_reused_connection_invalidates_only_after_changes(page):
    with connections_kept():
        with page.store.database.transaction() as first:
            first.execute("UPDATE bridge_sessions SET csrf_digest=csrf_digest")
        assert page.guard() and page.guard.held()
        with page.store.database.transaction() as second:
            assert second is first and second.total_changes
        assert page.guard.held()
        page.store.revoke(RevocationKey(RevocationScopeType.BRIDGE_SESSION, page.session.session_id))
        assert page.answers() == ENDED


def test_sign_out_during_a_send_stops_the_next_frame(page):
    sent = []

    async def send(frame):
        if sent:
            pytest.fail("A frame followed sign-out")
        sent.append(frame)
        page.store.revoke(RevocationKey(RevocationScopeType.BRIDGE_SESSION, page.session.session_id))

    async def disconnect(connection_id, where, error):
        assert where == "frames" and isinstance(error, security.HTTPException)

    socket = SimpleNamespace(state=SimpleNamespace(pairing_reader=page.guard), send_text=send)
    binding = SimpleNamespace(websocket=socket, queued=asyncio.Event(), connection_id="page",
                              waiting={1: ("first", None), 2: ("second", None)})
    binding.queued.set()
    asyncio.run(manager.InMemoryTransportManager._send_frames(SimpleNamespace(disconnect_bridge=disconnect), binding))
    assert sent == ["first"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["sign-out", "watch removed", "deletion", "epoch"])
async def test_progress_checks_the_watch_again_after_a_cold_session_read(page, change, monkeypatch):
    from app.api.endpoints import paid_insights

    identity = page.session.policy.identity
    socket = SimpleNamespace(app=page.client.app, state=SimpleNamespace(), cookies=page.cookies, headers={}, scope={},
                             url=SimpleNamespace(path="/ws/bridge"))
    binding = SimpleNamespace(websocket=socket, queued=asyncio.Event(), connection_id="page", report=object(),
        creator_account_id=identity.creator_account_id, principal_id=identity.principal_id,
        marker=security.bridge_binding(identity), capabilities=("analytics.heads", "report.progress"))
    deleting, release = Event(), Event()
    loop, started = asyncio.get_running_loop(), asyncio.Event()
    database = SimpleNamespace(deletion_fenced=lambda _: deleting.is_set())
    monkeypatch.setattr(transport_ws, "transport_manager", SimpleNamespace(canonical_database=database))
    monkeypatch.setattr(paid_insights, "read_progress", lambda *_: SimpleNamespace(model_dump=lambda **_: {}))
    transport_ws._guard_pairing_reader(socket, binding)
    assert socket.state.progress_reader()["status"] == "current"
    assert socket.state.report_current()
    # Force a cold check without invalidating the sampled authorization epoch.
    with page.store.database.transaction() as connection:
        connection.execute("UPDATE bridge_sessions SET csrf_digest=csrf_digest")
    guard = socket.state.pairing_reader
    assert not guard.held()

    def wait_after_read():
        if started.is_set():
            return False  # End the sender at the second frame.
        live = guard()
        loop.call_soon_threadsafe(started.set)
        assert release.wait(TEST_WAIT_SECONDS)
        return live

    async def send(frame):
        pytest.fail("Stale progress was sent")

    async def disconnect(connection_id, where, error):
        assert where == "frames" and isinstance(error, (security.HTTPException, manager.AuthorizationError))

    socket.state.pairing_reader = wait_after_read
    socket.send_text = send
    binding.waiting = {1: ("progress", socket.state.report_current), 2: ("end", None)}
    binding.queued.set()
    sender = asyncio.create_task(manager.InMemoryTransportManager._send_frames(
        SimpleNamespace(disconnect_bridge=disconnect), binding))
    try:
        await asyncio.wait_for(started.wait(), TEST_WAIT_SECONDS)
        if change == "sign-out":
            page.store.revoke(RevocationKey(RevocationScopeType.BRIDGE_SESSION, page.session.session_id))
        elif change == "watch removed":
            binding.report = None
        elif change == "epoch":
            page.store.revoke(RevocationKey(RevocationScopeType.AGENT_PAIRING, "pairing-2"))
        else:
            deleting.set()
    finally:
        release.set()
        await asyncio.wait_for(sender, TEST_WAIT_SECONDS)


def test_an_edited_catalog_refuses_the_first_read(tmp_path, auth_schema):
    path = copyfile(auth_schema, tmp_path / "auth.sqlite3")
    catalog = copytree(Path(auth.__file__).with_name("auth_sql"), tmp_path / "auth_sql")
    migration = catalog / "0001_local_authentication.sql"
    migration.write_bytes(migration.read_bytes().replace(b"CREATE", b"create", 1))
    with pytest.raises(MigrationChecksumError):
        SQLiteAuthenticationStore(path, migrations_dir=catalog)


def test_runtime_authentication_needs_no_migration_lock(page):
    from app.api.endpoints.webauthn import authentication_store
    from app.persistence.migrations import InstallationMigrationLock

    held_answers(page.path).clear()
    with InstallationMigrationLock(page.path.parent / ".auth-migration.lock"):
        assert authentication_store() is page.store
        assert page.answers() == LIVE


def test_pairing_probe_reuses_admission_connection(page, monkeypatch):
    held_answers(page.path).clear()
    connections = []
    connect = auth.AuthSQLite.connect

    def counted(self, **kwargs):
        connections.append(True)
        return connect(self, **kwargs)

    monkeypatch.setattr(auth.AuthSQLite, "connect", counted)
    auth.SQLiteAuthenticationStore(page.path)
    assert len(connections) == 1


@pytest.mark.parametrize("ending", ["revoked", "principal revoked", "expired"])
def test_an_ended_session_is_refused_at_the_next_request_while_connections_stay_open(page, ending):
    with connections_kept():
        store = auth.SQLiteAuthenticationStore(page.path)
        for _ in range(2):
            assert page.answers() == LIVE
        with store.database.read() as connection:
            session, principal = connection.execute("SELECT session_id, principal_id FROM bridge_sessions").fetchone()
        assert store.database.open_connection_count(page.path)
        if ending == "revoked":
            store.revoke(auth.RevocationKey(auth.RevocationScopeType.BRIDGE_SESSION, session))
        elif ending == "principal revoked":
            store.revoke(auth.RevocationKey(auth.RevocationScopeType.PRINCIPAL, principal))
        else:
            page.now.value = page.session.policy.expires_at
        assert page.answers() == ENDED
