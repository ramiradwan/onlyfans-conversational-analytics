from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from app.api.security import AuthContext, csrf_token, get_runtime_policy
from app.bootstrap import analytics_source, bridge_store, transport_manager
from app.main import app
from app.security.runtime_policy import AuthorizationEpoch, RuntimePolicy
from app.transport.manager import DEV_ACCOUNT_ID, DEV_PRINCIPAL_ID
from tests.wait_support import wait_for_test_state

pytestmark = [pytest.mark.ci_tier('integration')]


# The routes read the system clock, so the seeded history is dated from it.
NOW = datetime.now(timezone.utc).replace(microsecond=0)
READINESS = "/api/v1/startup/readiness"


def reset_test_state() -> None:
    """Reset the disposable history and its matching receipts together, only between tests."""
    from app.main import configure_analytics_runtime

    transport_manager.reset()
    with transport_manager.canonical_database.transaction() as connection:
        connection.execute("DELETE FROM managed_deletion_operations")
        connection.execute("DELETE FROM archive_membership")
        connection.execute("DELETE FROM participant_deletion_chat_scopes")
        connection.execute("DELETE FROM deletion_barriers")
        connection.execute("DELETE FROM derived_deletion_work")
        connection.execute("DELETE FROM archive_policies")
    # Clearing the barriers restarts revision numbering. An older test can have reached a higher revision.
    projections = configure_analytics_runtime().rows.projections
    projections.ensure_ready()
    with projections.database.transaction() as connection:
        connection.execute("DELETE FROM nlp_erasure_state")


@pytest.fixture(autouse=True)
def reset_manager(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.services.retention_maintenance.utc_now", lambda: NOW)
    monkeypatch.delenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", raising=False)
    reset_test_state()
    app.dependency_overrides.clear()
    app.dependency_overrides[get_runtime_policy] = lambda: policy()
    yield
    app.dependency_overrides.clear()
    reset_test_state()


def policy(role: str = "creator") -> RuntimePolicy:
    return RuntimePolicy(
        identity=AuthContext(
            DEV_PRINCIPAL_ID,
            DEV_ACCOUNT_ID,
            role,
            "dev-platform-creator",
            "development-session" if role == "creator" else f"{role}-session",
        ),
        authorization_epoch=AuthorizationEpoch(0),
    )


def creator_csrf() -> str:
    return csrf_token(policy())


def seed_message(
    *,
    message_id: str = "message-1",
    chat_id: str = "chat-1",
    participant_id: str = "participant-1",
    sent_at: datetime = NOW,
) -> None:
    now = NOW.isoformat()
    with transport_manager.canonical_database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO account_heads(creator_account_id,updated_at) VALUES (?,?)",
            (DEV_ACCOUNT_ID, now),
        )
        connection.execute(
            """INSERT OR IGNORE INTO account_chats(
                   creator_account_id,chat_id,record_kind,platform_user_id,display_name,
                   upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,
                   winning_event_id,is_deleted,updated_at,lifecycle_origin,lifecycle_started_at)
               VALUES (?,?,'full',?,'Participant',?,'chat-hash',1,1,'chat-event',0,?,
                       'ordinary',?)""",
            (DEV_ACCOUNT_ID, chat_id, participant_id, now, now, now),
        )
        connection.execute(
            """INSERT OR IGNORE INTO account_messages(
                   creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,
                   direction,upstream_updated_at,content_hash,winning_stream_epoch,
                   winning_source_seq,winning_event_id,is_deleted,updated_at,
                   lifecycle_origin,lifecycle_started_at)
               VALUES (?,?,?,?,?,?,'inbound',NULL,'message-hash',1,1,'message-event',0,?,
                       'ordinary',?)""",
            (
                DEV_ACCOUNT_ID,
                message_id,
                chat_id,
                participant_id,
                "private text",
                sent_at.isoformat(),
                now,
                now,
            ),
        )


def message_exists(message_id: str) -> bool:
    with transport_manager.canonical_database.read() as connection:
        return (
            connection.execute(
                """SELECT 1 FROM account_messages
                   WHERE creator_account_id=? AND message_id=?""",
                (DEV_ACCOUNT_ID, message_id),
            ).fetchone()
            is not None
        )


def post_command(client: TestClient, payload: dict, *, csrf: str | None = None):
    headers = {}
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    return client.post(
        "/api/v1/settings/creator-vault/commands",
        headers=headers,
        json=payload,
    )


def removals():
    """Other tests of this process can have removed messages."""
    return transport_manager.canonical_database.deletion_count(DEV_ACCOUNT_ID)


@pytest.mark.parametrize(
    ("inbox", "analytics"),
    [("starting", "unavailable"), ("ready", "starting"), ("unavailable", "ready")],
)
def test_startup_readiness_reports_each_surface(monkeypatch, inbox, analytics):
    with TestClient(app) as client, monkeypatch.context() as gates:
        for gate, state in ((bridge_store, inbox), (analytics_source, analytics)):
            gates.setattr(gate, "value", object() if state == "ready" else None)
            gates.setattr(gate, "failed", state == "unavailable")
        reply = client.get(READINESS)
        assert reply.status_code == 200
        assert reply.json() == {"inbox": inbox, "findings": analytics, "analytics": analytics, "removals": removals()}
        assert reply.headers["Cache-Control"] == "no-store"


def test_startup_readiness_polls_without_store_io(monkeypatch):
    from contextvars import ContextVar

    from app.api.security import local_session_token
    from app.core.config import settings
    from app.persistence.database import AuthSQLite, LocalSQLite

    polling = ContextVar("polling_startup_readiness", default=False)
    auth_reads = []

    async def readiness_scope(scope, receive, send):
        token = polling.set(scope.get("path") == READINESS)
        try:
            await app(scope, receive, send)
        finally:
            polling.reset(token)

    def check(method):
        def guarded(store, *args, **kwargs):
            if polling.get():
                if not isinstance(store, AuthSQLite):
                    raise AssertionError("readiness touched storage")
                if method.__name__ == "read":
                    auth_reads.append(1)
            return method(store, *args, **kwargs)

        return guarded

    del app.dependency_overrides[get_runtime_policy]
    with TestClient(readiness_scope) as client, monkeypatch.context() as stores:
        client.cookies.set(settings.bridge_session_cookie_name, local_session_token(policy().identity))
        for name in ("__init__", "connect", "read"):
            stores.setattr(LocalSQLite, name, check(getattr(LocalSQLite, name)))
        for _ in range(32):
            reply = client.get(READINESS)
            assert reply.status_code == 200
            assert reply.json() == {"inbox": "ready", "findings": "ready", "analytics": "ready", "removals": removals()}
    assert auth_reads, "readiness did not use real session storage"


def test_startup_readiness_requires_a_valid_session(monkeypatch):
    from app.core.config import settings

    del app.dependency_overrides[get_runtime_policy]
    with TestClient(app) as client:
        monkeypatch.setattr(settings, "websocket_auth_mode", "local_session")
        response = client.get(READINESS)
        assert response.status_code == 401
        assert response.headers["Cache-Control"] == "no-store"
        client.cookies.set(settings.bridge_session_cookie_name, "invalid-synthetic-cookie")
        response = client.get(READINESS)
        assert response.status_code == 401
        assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("method", ["put", "delete"])
def test_history_settings_require_publication_before_writing(monkeypatch, method):
    from app.api.endpoints import history
    from app.bootstrap import _TransportReference

    url = "/api/v1/settings/history"
    with TestClient(app) as client:
        initial = client.get(url)
        headers = {"If-Match": initial.headers["etag"], "X-CSRF-Token": creator_csrf()}
        with monkeypatch.context() as gates:
            gates.setattr(history, "transport_manager", _TransportReference())
            gates.setattr(bridge_store, "value", None)
            if method == "put":
                result = client.put(url, headers=headers, json={
                    "desired_state": "running", "consent_policy_version": "history-consent-v1",
                    "accept_consent": True, "recent_window_days": 30, "page_size": 100,
                    "pages_per_wake": 2, "request_interval_ms": 500, "retry_limit": 3,
                })
            else:
                result = client.delete(f"{url}/consent", headers=headers)
            assert result.status_code == 503
            assert client.get(url).headers["etag"] == initial.headers["etag"], "settings committed without publication"


@pytest.mark.parametrize("failure", [
    "none", "canonical", "bridge", "analytics", "pending_lookup", "expired",
    "manager", "binding", "operational", "retirement", "retirement_follow",
    "retirement_failure", "retirement_compaction_failure",
])
def test_durable_history_startup_gates_allow_shell_before_checks(tmp_path, failure):
    env = dict(os.environ, CANONICAL_PERSISTENCE_BACKEND="sqlite",
               CANONICAL_DATABASE_PATH=str(tmp_path / "canonical.sqlite3"),
               PROJECTION_DATABASE_PATH=str(tmp_path / "bridge.sqlite3"),
               ANALYTICS_PROJECTION_DATABASE_PATH=str(tmp_path / "analytics.sqlite3"),
               AUTH_DATABASE_PATH=str(tmp_path / "auth.sqlite3"),
               SECURITY_SIGNING_SECRET="synthetic-test-signing-secret-for-startup-readiness")
    script = r"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from time import monotonic, sleep

from fastapi.testclient import TestClient
from fastapi.responses import JSONResponse
from starlette.testclient import WebSocketDenialResponse
from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
from app.api.security import AuthContext, local_session_token
from app.core import repeats
from app.core.config import settings
from app.persistence.deletion_operations import ManagedDeletionOperations
from app.persistence.factory import create_canonical_repositories
from app.persistence.migrations import MigrationError, MigrationIntegrityError, MigrationRunner
from app.transport.manager import DEV_ACCOUNT_ID, DEV_PRINCIPAL_ID, InMemoryTransportManager
from app.services import retention_maintenance

repositories = create_canonical_repositories('sqlite', canonical_path=settings.canonical_database_path,
                                             projection_path=settings.projection_database_path)
failure = sys.argv[1]
retirement = failure.startswith('retirement')
if failure in ('bridge', 'analytics', 'pending_lookup', 'retirement_failure', 'retirement_compaction_failure'):
    # The failure lasts until the test ends it.
    repeats.QUIET_SECONDS, repeats.LONGEST_SECONDS = 0, .2
migration_entered, migration_release = Event(), Event()
compaction_entered, compaction_release = Event(), Event()
retry_retirement = Event()
compactions = 0
follow_entered, follow_release = Event(), Event()
if retirement:
    from dataclasses import replace
    from app.analytics.database import ProjectionsDatabase
    from tests.retired_graph_fixture import earlier_catalog

    path = settings.analytics_projection_database_path
    previous = ProjectionsDatabase(path, migrations_dir=earlier_catalog(path.parent, 42))
    with previous.transaction() as db:
        db.execute('CREATE TABLE fixture_pages(data BLOB)')
        db.execute('INSERT INTO fixture_pages VALUES(zeroblob(131072))')
        db.execute('DROP TABLE fixture_pages')
        assert db.execute('PRAGMA freelist_count').fetchone()[0] > 0
    apply = MigrationRunner._apply
    compact = MigrationRunner._compact_graph_retirement

    def held_retirement(db, migration):
        if migration.name == 'retire_built_in_graph':
            assert db.execute('PRAGMA user_version').fetchone()[0] == 42
            migration_entered.set()
            assert migration_release.wait(15)
            if failure == 'retirement_failure' and not retry_retirement.is_set():
                migration = replace(migration, sql=migration.sql + '\nSELECT fixture_retirement_failure();')
        return apply(db, migration)

    def held_compaction(runner, db):
        assert db.execute('PRAGMA user_version').fetchone()[0] == 55
        global compactions
        compactions += 1
        compaction_entered.set()
        assert compaction_release.wait(15)
        if failure == 'retirement_compaction_failure' and not retry_retirement.is_set():
            raise MigrationError('synthetic retirement compaction failure')
        return compact(runner, db)

    MigrationRunner._apply = staticmethod(held_retirement)
    MigrationRunner._compact_graph_retirement = held_compaction

wall = datetime.now(timezone.utc)
periodic = Event()
if failure == 'retirement_follow':
    from app.analytics.message_analysis.thread import MessageAnalysisFollower
    from tests.test_projection_v2 import commit_seed, raw_message

    message = raw_message("saved")
    message["sent_at"] = wall.isoformat()
    commit_seed(repositories, account_id=DEV_ACCOUNT_ID, messages=[message])
    follow = MessageAnalysisFollower._work

    def held_follow(self, rows):
        follow_entered.set()
        assert follow_release.wait(15)
        return follow(self, rows)

    MessageAnalysisFollower._work = held_follow

if failure == 'expired':
    from tests.test_creator_vault_retention import seed_message
    seed_message(repositories.database, sent_at=datetime.now(timezone.utc) - timedelta(days=366))
if failure == 'pending_lookup':
    from tests.test_creator_vault_retention import seed_message
    seed_message(repositories.database, sent_at=wall)
    retention_maintenance.DEFAULT_MAINTENANCE_INTERVAL_SECONDS = .1
    retention_maintenance.utc_now = lambda: wall
if failure in ('expired', 'pending_lookup'):
    original_sweep = retention_maintenance.RetentionMaintenance.run_once
    def observe_sweep(self):
        result = original_sweep(self)
        if result.expired_message_count:
            periodic.set()
        return result
    retention_maintenance.RetentionMaintenance.run_once = observe_sweep
if failure == 'pending_lookup':
    pending_accounts = ManagedDeletionOperations.pending_accounts
    def fail_lookup(self, **kwargs):
        raise RuntimeError('synthetic pending lookup failure')
    ManagedDeletionOperations.pending_accounts = fail_lookup
entered = {name: Event() for name in ('canonical', 'bridge')}
release = {name: Event() for name in entered}
analytics_entered, analytics_release = Event(), Event()
manager_entered, manager_release = Event(), Event()
binding_entered, binding_release = Event(), Event()
original = MigrationRunner._validate_database
open_analytics = LazySQLiteAnalyticsProjectionStore._open_checked_store
start_manager = InMemoryTransportManager.start
open_attempts = 0
import_finished = False

def check(db):
    name = Path(db.execute('PRAGMA database_list').fetchone()[2]).stem
    if name in entered:
        assert import_finished, 'history validation ran during import'
        entered[name].set()
        assert release[name].wait(15)
        if failure == name:
            raise MigrationError('synthetic store validation failure')
    return original(db)

MigrationRunner._validate_database = staticmethod(check)

def checked_analytics(store):
    global open_attempts
    open_attempts += 1
    analytics_entered.set()
    assert analytics_release.wait(15)
    if failure == 'analytics':
        raise MigrationIntegrityError('synthetic analytics validation failure')
    if failure == 'operational' and open_attempts == 1:
        raise OSError('synthetic analytics open failure')
    return open_analytics(store)

LazySQLiteAnalyticsProjectionStore._open_checked_store = checked_analytics
from app import main
app = main.app
from app.services import insights_service

if failure == 'manager':
    async def held_manager(self):
        import asyncio
        manager_entered.set()
        assert await asyncio.to_thread(manager_release.wait, 15)
        await start_manager(self)
    InMemoryTransportManager.start = held_manager

if failure == 'binding':
    from app.analytics.nlp_dependency_runtime import DependencyConfiguration
    class HeldService:
        def __init__(self, source, findings):
            self.source, self.findings, self.gate = source, findings, None
        def start(self):
            binding_entered.set()
            assert binding_release.wait(15)
        def close(self, timeout):
            return True
    def configure_binding():
        main._dependency_configuration = DependencyConfiguration(HeldService)
    main.prepare_optional_analytics = configure_binding

async def retained_read(*args, **kwargs):
    return JSONResponse({'fixture': 'saved'})

insights_service.build_analytics_update = retained_read
import_finished = True

canonical_url = '/api/v1/settings/history'
bridge_url = '/api/v1/conversations/missing/messages'
readiness_url = '/api/v1/startup/readiness'
analytics_url = '/api/v1/insights/full'

def readiness(client, inbox, analytics, findings=None):
    reply = client.get(readiness_url)
    assert reply.status_code == 200, 'readiness did not answer during startup'
    assert reply.headers['Cache-Control'] == 'no-store'
    state = reply.json()
    assert state == {
        'inbox': inbox, 'findings': findings or analytics, 'analytics': analytics, 'removals': 0}, state

def wait_status(client, path, status, detail=None):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        response = client.get(path)
        if response.status_code == status and (detail is None or response.json()['detail'] == detail):
            return
        sleep(.05)
    raise AssertionError((path, response.status_code, response.text))

def fixture(name):
    return json.loads(Path(f'shared/fixtures/protocol/v2/{name}.json').read_text(encoding='utf-8'))

def bridge_waits(client, inbox='starting'):
    with client.websocket_connect('/ws/bridge') as socket:
        hello = fixture('bridge.hello')
        hello['payload']['capabilities'].extend(['bridge.lifetime', 'startup.ready'])
        socket.send_json(hello)
        session, state = socket.receive_json(), socket.receive_json()
        assert session['type'] == 'bridge.session', session
        assert state['payload']['startup']['inbox'] == inbox, state
        resync = fixture('state.resync')
        resync['payload'].update(connection_id=session['payload']['connection_id'], creator_account_id=DEV_ACCOUNT_ID,
                                 bridge_session_id=hello['payload']['bridge_session_id'])
        socket.send_json(resync)
        while (answer := socket.receive_json())['type'] == 'system.state':
            pass
        assert (answer['type'], answer['payload']['code']) == ('protocol.error', 'pre_handshake'), answer
        assert answer['correlation_id'] == resync['message_id']
    try:
        with client.websocket_connect('/ws/agent'):
            raise AssertionError('the companion connected before the inbox opened')
    except WebSocketDenialResponse as error:
        assert error.status_code == 503

def wait_readiness(client, inbox, analytics):
    deadline = monotonic() + 8
    while monotonic() < deadline:
        state = client.get(readiness_url).json()
        if [state[name] for name in ('inbox', 'findings', 'analytics')] == [inbox, analytics, analytics]:
            break
        sleep(.05)
    readiness(client, inbox, analytics)

with TestClient(app) as client:
    client.cookies.set(settings.bridge_session_cookie_name, local_session_token(AuthContext(
        DEV_PRINCIPAL_ID, DEV_ACCOUNT_ID, 'creator', 'synthetic-platform', 'synthetic-session',
    )))
    try:
        assert entered['canonical'].wait(5)
        assert client.get('/').status_code == 200
        assert entered['bridge'].wait(5), 'bridge checks waited for canonical checks'
        readiness(client, 'starting', 'starting')
        assert client.get(canonical_url).json()['detail'] == 'starting'
        assert client.get(bridge_url).status_code == 503
        bridge_waits(client)
        release['canonical'].set()
        if failure == 'canonical':
            wait_status(client, canonical_url, 503, 'storage_unavailable')
            readiness(client, 'unavailable', 'unavailable')
            bridge_waits(client, 'unavailable')
        elif failure == 'pending_lookup':
            wait_readiness(client, 'unavailable', 'unavailable')
            assert client.get(canonical_url).status_code == 200, 'pending lookup closed canonical reads'
            wait_status(client, bridge_url, 503, 'projection_unavailable')
            wait_status(client, analytics_url, 503)
            wall += timedelta(days=366)
            assert periodic.wait(4), 'periodic retention stopped after the pending lookup failure'
            with repositories.database.read() as db:
                assert db.execute('SELECT count(*) FROM account_messages WHERE is_deleted=0').fetchone()[0] == 0
            release['bridge'].set()
            analytics_release.set()
            sleep(.5)
            readiness(client, 'unavailable', 'unavailable')
            ManagedDeletionOperations.pending_accounts = pending_accounts
            wait_readiness(client, 'ready', 'ready')
        elif failure == 'expired':
            wait_status(client, canonical_url, 200)
            assert not periodic.is_set(), 'the first sweep did not wait for the inbox'
            release['bridge'].set()
            wait_status(client, bridge_url, 404)
            assert periodic.wait(4), 'the first sweep did not remove expired data'
            with repositories.database.read() as db:
                assert db.execute('SELECT count(*) FROM account_messages WHERE is_deleted=0').fetchone()[0] == 0
        else:
            assert entered['bridge'].wait(5)
            wait_status(client, canonical_url, 200)
            assert client.get('/').status_code == 200
            assert client.get(bridge_url).json()['detail'] == 'starting'
            bridge_waits(client)
            release['bridge'].set()
            if failure == 'bridge':
                wait_status(client, bridge_url, 503, 'projection_unavailable')
                assert analytics_entered.wait(5)
                readiness(client, 'unavailable', 'starting')
                bridge_waits(client, 'unavailable')
                sleep(.5)
                assert client.get(bridge_url).status_code == 503, 'inbox opened without passing its check'
                failure = 'none'
                wait_status(client, bridge_url, 404)
                readiness(client, 'ready', 'starting')
            else:
                if failure == 'manager':
                    assert manager_entered.wait(5)
                    assert client.get(bridge_url).json() == {'detail': 'starting'}, 'inbox opened during manager startup'
                    assert client.get(readiness_url).json()['inbox'] == 'starting'
                    bridge_waits(client)
                    manager_release.set()
                wait_status(client, bridge_url, 404)
                assert analytics_entered.wait(5)
                readiness(client, 'ready', 'starting')
                if failure == 'none':
                    from app.bootstrap import analytics_source
                    assert analytics_source.value is None, 'analytics gate opened before validation'
                    assert client.get(analytics_url).status_code == 503, 'analytics served before validation'
                analytics_release.set()
                if failure == 'binding':
                    from app.bootstrap import analytics_source
                    assert binding_entered.wait(5)
                    assert analytics_source.readiness() == 'starting'
                    readiness(client, 'ready', 'starting')
                    assert client.get(analytics_url).status_code == 503, 'analytics served before configured services bound'
                    binding_release.set()
                if retirement:
                    assert migration_entered.wait(5)
                    readiness(client, 'ready', 'starting')
                    assert client.get(analytics_url).json()['detail']['availability'] == 'building'
                    migration_release.set()
                    if failure != 'retirement_failure':
                        assert compaction_entered.wait(5)
                        readiness(client, 'ready', 'starting')
                        assert client.get(analytics_url).json()['detail']['availability'] == 'building'
                        compaction_release.set()
                failed_retirement = failure in {'retirement_failure', 'retirement_compaction_failure'}
                want = 'unavailable' if failure == 'analytics' or failed_retirement else 'ready'
                wait_readiness(client, 'ready', want)
                if failure == 'retirement_follow':
                    # The inbox and findings need only their open stores. Saved metrics
                    # must not answer until the follower has counted the message.
                    assert follow_entered.wait(5)
                    assert insights_service.saved_metrics(DEV_ACCOUNT_ID) is None
                    assert client.get(analytics_url).json() == {'fixture': 'saved'}
                    saved_cookie = client.cookies.get(settings.bridge_session_cookie_name)
                    client.cookies.set(settings.bridge_session_cookie_name, local_session_token(AuthContext(
                        DEV_PRINCIPAL_ID, 'empty-fixture', 'creator', 'synthetic-platform', 'synthetic-session',
                    )))
                    readiness(client, 'ready', 'ready')
                    client.cookies.set(settings.bridge_session_cookie_name, saved_cookie)
                    follow_release.set()
                    deadline = monotonic() + 10
                    while (metrics := insights_service.saved_metrics(DEV_ACCOUNT_ID)) is None and monotonic() < deadline:
                        sleep(.05)
                    assert metrics and metrics["creator_metrics"]["message_count"] == 1
                    readiness(client, 'ready', 'ready')
                if failure == 'analytics':
                    tried, deadline = open_attempts, monotonic() + 8
                    while open_attempts < tried + 3 and monotonic() < deadline:
                        readiness(client, 'ready', 'unavailable')
                        sleep(.05)
                    assert open_attempts >= tried + 3, 'the check was not repeated'
                    assert client.get(analytics_url).status_code == 503, 'analytics opened without passing its check'
                    assert not list(settings.analytics_projection_database_path.parent.glob('*.quarantine*'))
                    LazySQLiteAnalyticsProjectionStore._open_checked_store = open_analytics
                    wait_readiness(client, 'ready', 'ready')
                    assert client.get(analytics_url).json() == {'fixture': 'saved'}
                elif failed_retirement:
                    reply = client.get(analytics_url)
                    assert reply.status_code == 503
                    assert reply.json() == {'detail': {
                        'code': 'analytics_projection_error',
                        'message': 'Analytics could not be prepared.',
                        'availability': 'error',
                        'retryable': True,
                    }}
                    with previous.read() as db:
                        expected_version = 42 if failure == 'retirement_failure' else 55
                        assert db.execute('PRAGMA user_version').fetchone()[0] == expected_version
                    if failure == 'retirement_compaction_failure':
                        tried, deadline = compactions, monotonic() + 8
                        while compactions < tried + 3 and monotonic() < deadline:
                            readiness(client, 'ready', 'unavailable')
                            sleep(.05)
                        assert compactions >= tried + 3, 'the compaction was not repeated'
                        assert client.get(analytics_url).status_code == 503, 'analytics opened without its compaction'
                    retry_retirement.set()
                    compaction_release.set()
                    wait_readiness(client, 'ready', 'ready')
                    assert client.get(analytics_url).json() == {'fixture': 'saved'}
                    assert not list(path.parent.glob('*.quarantine*'))
                    with previous.read() as db:
                        assert db.execute("SELECT count(*) FROM sqlite_schema WHERE type='view' "
                                          "AND name='inbox_compaction_pending'").fetchone()[0] == 0
                else:
                    assert client.get(analytics_url).json() == {'fixture': 'saved'}
                    if failure == 'operational':
                        assert open_attempts >= 2
    finally:
        for event in release.values():
            event.set()
        analytics_release.set()
        manager_release.set()
        binding_release.set()
        migration_release.set()
        compaction_release.set()
        follow_release.set()
"""
    child = subprocess.run([sys.executable, "-c", script, failure], env=env,
                           capture_output=True, text=True, timeout=45)
    assert child.returncode == 0, child.stderr


def test_inbox_readiness_tracks_live_deletion_until_projection_activation(monkeypatch):
    from threading import Event
    from types import SimpleNamespace

    from app.persistence.retention import CreatorVaultRetention

    seed_message(message_id="erased")
    seed_message(message_id="surviving")
    database = transport_manager.canonical_database
    projection = transport_manager.projection
    with database.transaction() as connection:
        connection.execute("UPDATE account_heads SET canonical_revision=1 WHERE creator_account_id=?", (DEV_ACCOUNT_ID,))
        CreatorVaultRetention._queue_reseed(connection, DEV_ACCOUNT_ID, NOW.isoformat())
    projection.catch_up(DEV_ACCOUNT_ID)
    built, resume = Event(), Event()
    activate = projection._activate_committed_projection

    def hold_activation(*args, **kwargs):
        built.set()
        assert resume.wait(10)
        return activate(*args, **kwargs)

    with TestClient(app) as client:
        prior_snapshot = projection.window_snapshot(DEV_ACCOUNT_ID)
        sent = []

        async def send_text(document):
            sent.append(document)

        socket = SimpleNamespace(send_text=send_text)
        path = "/api/v1/conversations/chat-1/messages"
        assert client.get(path).status_code == 200
        # The deletion wakes the app's worker. Hold its replay instead of starting a second one.
        monkeypatch.setattr(projection, "_activate_committed_projection", hold_activation)
        try:
            CreatorVaultRetention(database, clock=lambda: NOW).delete_message(DEV_ACCOUNT_ID, "erased")
            assert built.wait(10), "deletion did not start inbox replay"
            status = client.get(READINESS).json()
            page = client.get(path)
            assert (status["inbox"], page.status_code, page.json()) == (
                "starting", 503, {"detail": "starting"},
            ), "inbox served a pending replay as a missing conversation"
            client.portal.call(transport_manager.send_bridge, socket, "state.snapshot", prior_snapshot)
            assert not sent, "bridge sent a snapshot during deletion replay"
        finally:
            resume.set()
        client.portal.call(wait_for_test_state, lambda: not database.projection_deletion_fenced(DEV_ACCOUNT_ID))
        assert client.get(READINESS).json()["inbox"] == "ready"
        page = client.get(path)
        assert page.status_code == 200
        assert [item["message_id"] for item in page.json()["items"]] == ["surviving"]
        client.portal.call(transport_manager.send_bridge, socket, "state.snapshot", projection.window_snapshot(DEV_ACCOUNT_ID))
        assert len(sent) == 1, "bridge did not resume snapshots after activation"


@pytest.mark.parametrize("conversations,warm_slot", [(4, False), (60, False), (60, True)])
def test_message_deletion_replays_only_affected_bridge_conversation(monkeypatch, conversations, warm_slot):
    from app.persistence.retention import CreatorVaultRetention

    projection = transport_manager.projection
    database = transport_manager.canonical_database
    for index in range(conversations):
        seed_message(message_id=f"message-{index}", chat_id=f"chat-{index}")
    seed_message(message_id="remaining", chat_id="chat-0")

    def rebuild():
        with database.transaction() as connection:
            connection.execute(
                "UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?",
                (DEV_ACCOUNT_ID,),
            )
            CreatorVaultRetention._queue_reseed(connection, DEV_ACCOUNT_ID, NOW.isoformat())
        projection.catch_up(DEV_ACCOUNT_ID)

    def projected_rows():
        _, authority = projection._projection_authority(DEV_ACCOUNT_ID)
        with projection.database.read() as connection:
            row = projection._readable_projection_account(connection, DEV_ACCOUNT_ID, authority)
            slot = int(row["projection_slot"])
            return [
                [tuple(record) for record in connection.execute(
                    f"SELECT {columns} FROM {table} WHERE creator_account_id=? "
                    "AND projection_slot=? ORDER BY 1", (DEV_ACCOUNT_ID, slot)
                )]
                for table, columns in (
                    ("projection_messages", "message_id,conversation_id,text,sent_at,direction,sentiment"),
                    ("conversation_summaries", "conversation_id,document_json"),
                )
            ]

    rebuild()
    # Leave the standby one revision behind.
    if warm_slot:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?",
                (DEV_ACCOUNT_ID,),
            )
            connection.execute(
                """INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,conversation_id,created_at)
                   SELECT creator_account_id,canonical_revision,'entity','chat-0',? FROM account_heads
                   WHERE creator_account_id=?""", (NOW.isoformat(), DEV_ACCOUNT_ID),
            )
        projection.catch_up(DEV_ACCOUNT_ID)
    touched = []
    original = projection._process_conversation_ids

    def record(canonical, derived, account, slot, ids, rebuild_ids, **kwargs):
        touched.extend((slot, cid) for cid in rebuild_ids)
        return original(canonical, derived, account, slot, ids, rebuild_ids, **kwargs)

    monkeypatch.setattr(projection, "_process_conversation_ids", record)
    CreatorVaultRetention(database, clock=lambda: NOW).delete_message(DEV_ACCOUNT_ID, "message-0")
    with pytest.raises(LookupError, match="projection_unavailable"):
        projection.window_snapshot(DEV_ACCOUNT_ID)
    with pytest.raises(LookupError, match="projection_unavailable"):
        projection.message_rows(DEV_ACCOUNT_ID, "chat-0", before=None, limit=50)
    projection.catch_up(DEV_ACCOUNT_ID)
    assert sorted(touched) == [(0, "chat-0"), (1, "chat-0")]
    actual = projected_rows()
    assert all(row[0] != "message-0" for row in actual[0])
    rebuild()
    def digest(rows):
        return hashlib.sha256(json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()

    assert digest(actual) == digest(projected_rows())


def test_durable_deletion_keeps_analytics_fenced_without_waiting_in_startup(tmp_path):
    env = dict(os.environ, CANONICAL_PERSISTENCE_BACKEND="sqlite",
               CANONICAL_DATABASE_PATH=str(tmp_path / "canonical.sqlite3"),
               PROJECTION_DATABASE_PATH=str(tmp_path / "bridge.sqlite3"),
               ANALYTICS_PROJECTION_DATABASE_PATH=str(tmp_path / "analytics.sqlite3"),
               AUTH_DATABASE_PATH=str(tmp_path / "auth.sqlite3"))
    script = r"""
from threading import Event
from time import monotonic, sleep

from fastapi.testclient import TestClient
from app.analytics.opaque_refs import account_ref
from app.core.config import settings
from app.persistence.factory import create_canonical_repositories
from app.persistence.retention import CreatorVaultRetention
from app.persistence.deletion_operations import ManagedDeletionOperations
from app.transport import DEV_ACCOUNT_ID

repositories = create_canonical_repositories(
    'sqlite', canonical_path=settings.canonical_database_path, projection_path=settings.projection_database_path,
)
retention = CreatorVaultRetention(repositories.database)
retention.delete_message(DEV_ACCOUNT_ID, 'deleted-message')

from app import main
from app.analytics import runtime
from app.bootstrap import analytics_source
started, release, expired, erased = Event(), Event(), Event(), Event()
acknowledging, release_acknowledgement = Event(), Event()
acknowledge = ManagedDeletionOperations.acknowledge
remaining = 20

def held_acknowledgement(*args, **kwargs):
    acknowledging.set()
    assert release_acknowledgement.wait(6), 'canonical acknowledgement timed out'
    return acknowledge(*args, **kwargs)

def erase(account, revision, *, account_wide, **kwargs):
    global remaining
    started.set()
    if not release.wait(6):
        expired.set()
        return None
    if remaining:
        remaining -= 1
        return None
    erased.set()
    return {'account_ref': account_ref(account), 'target_revision': revision,
            'deletion_evidence': ManagedDeletionOperations(repositories.database).evidence(account, revision),
            'store_identity': 'synthetic-retained-analysis', 'account_revision': account_wide}

runtime.reconcile_findings_erasure = erase
ManagedDeletionOperations.acknowledge = held_acknowledgement
with TestClient(main.app) as client:
    try:
        assert client.get('/').status_code == 200
        assert started.wait(5)
        assert not expired.is_set(), 'startup awaited the erasure attempt'
        deadline = monotonic() + 4
        while analytics_source.storage_state() != 'ready' and monotonic() < deadline:
            sleep(.05)
        assert analytics_source.storage_state() == 'ready', 'analytics storage did not open'
        response = client.get('/api/v1/insights/questions')
        assert response.status_code == 503, response.text
        reply = client.get('/api/v1/startup/readiness')
        assert reply.status_code == 200
        assert reply.json() == {'inbox': 'ready', 'findings': 'starting', 'analytics': 'ready', 'removals': 0}
        release.set()
        assert acknowledging.wait(5), 'startup erasure stopped at the routine step limit'
        assert erased.is_set()
        assert client.get('/api/v1/insights/questions').status_code == 503, 'analytics served before canonical acknowledgement'
        assert client.get('/api/v1/startup/readiness').json()['findings'] == 'starting', 'readiness opened before canonical acknowledgement'
    finally:
        release.set()
        release_acknowledgement.set()
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get('/api/v1/insights/questions')
        if response.status_code == 200:
            break
        sleep(.05)
    assert response.status_code == 200, 'startup erasure stopped at the routine step limit'
    assert response.json()['questions']
    expected = {'inbox': 'ready', 'findings': 'ready', 'analytics': 'ready', 'removals': 0}
    deadline = monotonic() + 5
    while monotonic() < deadline:
        ready = client.get('/api/v1/startup/readiness').json()
        if ready == expected:
            break
        sleep(.05)
    assert ready == expected, ready
"""
    child = subprocess.run([sys.executable, "-c", script], env=env,
                           capture_output=True, text=True, timeout=40)
    assert child.returncode == 0, child.stderr


def test_readiness_follows_a_new_deletion_until_durable_acknowledgement(monkeypatch):
    from app.persistence.deletion_operations import ManagedDeletionOperations
    from app.persistence.retention import CreatorVaultRetention

    database = transport_manager.canonical_database
    operations = ManagedDeletionOperations(database)
    retention = CreatorVaultRetention(database)

    # This test supplies both receipts. The worker can otherwise acknowledge
    # the latest deletion as soon as it sees that the findings store is absent.
    monkeypatch.setattr("app.analytics.runtime.reconcile_findings_erasure", lambda *args, **kwargs: None)
    insights = "/api/v1/insights/questions"
    seed_message(message_id="new-deletion")
    seed_message(message_id="kept")
    with TestClient(app) as client:
        from app.services.insights_service import saved_metrics

        def counted(expected):
            metrics = saved_metrics(DEV_ACCOUNT_ID)
            return metrics is not None and metrics["creator_metrics"]["message_count"] == expected

        client.portal.call(wait_for_test_state, lambda: counted(2))
        assert client.get(insights).status_code == 200
        assert client.get(READINESS).json()["findings"] == "ready"
        current = retention.delete_message(DEV_ACCOUNT_ID, "new-deletion")
        assert client.get(insights).status_code == 503
        status = client.get(READINESS).json()
        assert status["findings"] == "starting", "readiness missed a new deletion"
        # Summary can answer from current rows while other reports remain fenced.
        assert status["analytics"] == "ready"
        client.portal.call(wait_for_test_state, lambda: counted(1))
        assert client.get("/api/v1/insights/full").status_code == 200
        assert client.get(insights).status_code == 503

        newer = retention.delete_message(DEV_ACCOUNT_ID, "newer-deletion")
        receipt = {"target_revision": current, "account_revision": current, "store_identity": "synthetic-store"}
        assert operations.acknowledge(DEV_ACCOUNT_ID, current, "synthetic-store", json.dumps(receipt)) is False
        assert client.get(insights).status_code == 503
        assert client.get(READINESS).json()["findings"] == "starting"
        receipt.update(target_revision=newer, account_revision=newer,
                       deletion_evidence=operations.evidence(DEV_ACCOUNT_ID, newer))
        assert operations.acknowledge(DEV_ACCOUNT_ID, newer, "synthetic-store", json.dumps(receipt))
        assert client.get(insights).status_code == 200
        assert client.get(READINESS).json()["findings"] == "ready"


def test_creator_vault_commands_are_creator_authorized_and_gate_indefinite() -> None:
    with TestClient(app) as client:
        initial = client.get("/api/v1/settings/creator-vault")
        assert initial.status_code == 200
        assert initial.headers["cache-control"] == "no-store"
        assert initial.json()["policy"] == {
            "enabled": False,
            "policy_type": "disabled",
            "finite_horizon_days": None,
            "revision": 0,
            "shared": False,
            "working_days": 90,
            "oldest_message_at": None,
        }
        assert initial.json()["capabilities"]["indefinite_retention"] is False

        missing_csrf = post_command(
            client,
            {"action": "enable_finite", "finite_horizon_days": 365},
        )
        assert missing_csrf.status_code == 403

        enabled = post_command(
            client,
            {"action": "enable_finite", "finite_horizon_days": 365},
            csrf=creator_csrf(),
        )
        assert enabled.status_code == 200
        assert enabled.json()["status"]["policy"] == {
            "enabled": True,
            "policy_type": "finite",
            "finite_horizon_days": 365,
            "revision": 1,
            "shared": False,
            "working_days": 90,
            "oldest_message_at": None,
        }

        indefinite = post_command(
            client,
            {"action": "enable_indefinite"},
            csrf=creator_csrf(),
        )
        assert indefinite.status_code == 409
        assert indefinite.json()["detail"] == "indefinite_retention_unavailable"

        disabled = post_command(
            client,
            {"action": "disable"},
            csrf=creator_csrf(),
        )
        assert disabled.status_code == 200
        assert disabled.json()["status"]["policy"]["enabled"] is False
        assert disabled.json()["status"]["policy"]["policy_type"] == "disabled"

    app.dependency_overrides[get_runtime_policy] = lambda: policy("operator")
    with TestClient(app) as client:
        assert client.get("/api/v1/settings/creator-vault").status_code == 403
        denied = post_command(
            client,
            {"action": "enable_finite", "finite_horizon_days": 30},
            csrf=csrf_token(policy("operator")),
        )
        assert denied.status_code == 403


def test_shared_period_requires_current_confirmation(monkeypatch):
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    with TestClient(app) as client:
        seed_message()
        status = client.get("/api/v1/settings/creator-vault").json()
        assert status["creator_account_id"] == DEV_ACCOUNT_ID
        assert status["policy"]["oldest_message_at"]
        assert not status["policy"]["shared"]
        command = {"action": "enable_finite", "finite_horizon_days": 365}
        assert post_command(client, command, csrf=creator_csrf()).status_code == 422
        command["expected_revision"] = status["policy"]["revision"]
        short = dict(command, finite_horizon_days=89)
        assert post_command(client, short, csrf=creator_csrf()).status_code == 422
        # A backlog larger than a writer turn finishes with one confirmation.
        monkeypatch.setattr("app.persistence.retention.EXPIRY_GROUP_SIZE", 1)
        monkeypatch.setattr("app.api.endpoints.creator_vault.SWEEP_TRANSACTION_SECONDS", 0)
        for key in ("late-1", "late-2"):
            seed_message(message_id=key, sent_at=NOW - timedelta(days=91))
        changed = post_command(client, command, csrf=creator_csrf())
        assert changed.status_code == 200 and changed.json()["status"]["policy"]["shared"]
        assert changed.json()["status"]["policy"]["revision"] == command["expected_revision"] + 1
        assert not message_exists("late-1") and not message_exists("late-2")
        stale = post_command(client, dict(command, finite_horizon_days=90), csrf=creator_csrf())
        assert stale.status_code == 409 and stale.json()["detail"] == "archive_policy_changed"
        assert client.get("/api/v1/settings/creator-vault").json()["policy"]["finite_horizon_days"] == 365


def test_indefinite_control_appears_only_when_production_gate_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    with TestClient(app) as client:
        status = client.get("/api/v1/settings/creator-vault")
        assert status.status_code == 200
        assert status.json()["capabilities"]["indefinite_retention"] is True
        enabled = post_command(
            client,
            {"action": "enable_indefinite", "expected_revision": status.json()["policy"]["revision"]},
            csrf=creator_csrf(),
        )
        assert enabled.status_code == 200
        assert enabled.json()["status"]["policy"]["policy_type"] == "indefinite_until_delete"


@pytest.mark.parametrize("command", [
    {"action": "enable_finite", "finite_horizon_days": 365}, {"action": "enable_indefinite"}, {"action": "disable"}])
def test_every_policy_command_starts_the_replay_that_opens_the_inbox(monkeypatch, command):
    from app.persistence.retention import CreatorVaultRetention

    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    _seed_message_page_for_deletion()
    database = transport_manager.canonical_database
    with TestClient(app) as client:
        with database.transaction() as connection:
            connection.execute("UPDATE archive_membership SET source_event_at=? WHERE message_id='message-1'",
                               ((NOW - timedelta(days=91)).isoformat(),))
        assert CreatorVaultRetention(database).enforce(DEV_ACCOUNT_ID) == ["message-1"]
        revision = CreatorVaultRetention(database).policy(DEV_ACCOUNT_ID).revision
        assert post_command(client, dict(command, expected_revision=revision), csrf=creator_csrf()).status_code == 200
        client.portal.call(wait_for_test_state, lambda: not database.projection_deletion_fenced(DEV_ACCOUNT_ID))
        page = client.get("/api/v1/conversations/chat-1/messages")
        assert [item["message_id"] for item in page.json()["items"]] == ["message-2"]


@pytest.mark.parametrize(
    ("action", "target_id", "seed_kwargs"),
    [
        ("delete_message", "message-1", {}),
        ("delete_conversation", "chat-1", {}),
        ("delete_participant", "participant-1", {}),
    ],
)
def test_selective_delete_commands_call_canonical_retention_authority(
    action: str,
    target_id: str,
    seed_kwargs: dict,
) -> None:
    from app.persistence.retention import CreatorVaultRetention

    seed_message(**seed_kwargs)
    with transport_manager.canonical_database.transaction() as connection:
        connection.execute("UPDATE account_heads SET canonical_revision=1 WHERE creator_account_id=?", (DEV_ACCOUNT_ID,))
        CreatorVaultRetention._queue_reseed(connection, DEV_ACCOUNT_ID, NOW.isoformat())
    transport_manager.projection.catch_up(DEV_ACCOUNT_ID)
    with TestClient(app) as client:
        path = "/api/v1/conversations/chat-1/messages"
        assert [row["message_id"] for row in client.get(path).json()["items"]] == ["message-1"]
        enabled = post_command(
            client,
            {"action": "enable_finite", "finite_horizon_days": 365},
            csrf=creator_csrf(),
        )
        assert enabled.status_code == 200
        deleted = post_command(
            client,
            {"action": action, "target_id": target_id},
            csrf=creator_csrf(),
        )
        assert deleted.status_code == 200
        assert deleted.json()["deletion_revision"] == 1
        assert message_exists("message-1") is False
        page = client.get(path)
        if action == "delete_message":
            assert page.status_code == 200
            assert page.json()["items"] == []
        else:
            assert page.status_code == 404


def _seed_message_page_for_deletion():
    from app.persistence.retention import CreatorVaultRetention

    for index in (1, 2):
        seed_message(message_id=f"message-{index}")
    database = transport_manager.canonical_database
    with database.transaction() as connection:
        transport_manager.history._canonical_revision(connection, DEV_ACCOUNT_ID, NOW.isoformat())
        CreatorVaultRetention._queue_reseed(connection, DEV_ACCOUNT_ID, NOW.isoformat())
    transport_manager.projection.catch_up(DEV_ACCOUNT_ID)
    return transport_manager.projection


def _delete_newest(client):
    return post_command(client, {"action": "delete_message", "target_id": "message-2"}, csrf=creator_csrf())


def test_message_page_rejects_erasure_during_cursor_encoding(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.api.endpoints import history

    _seed_message_page_for_deletion()
    encoding, resume = Event(), Event()
    original = type(history.cursor_codec).encode

    def held(codec, cursor):
        encoding.set()
        assert resume.wait(10)
        return original(codec, cursor)

    with TestClient(app) as client, ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(type(history.cursor_codec), "encode", held)
        page = pool.submit(client.get, "/api/v1/conversations/chat-1/messages?limit=1")
        try:
            assert encoding.wait(10)
            assert _delete_newest(client).status_code == 200
        finally:
            resume.set()
        assert page.result().status_code == 409


def test_message_page_rejects_erasure_after_building_response(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.api.endpoints.history import MessagePageResponse

    _seed_message_page_for_deletion()
    built, resume = Event(), Event()
    validate = MessagePageResponse.model_validate_json

    def hold_response(cls, *args, **kwargs):
        page = validate(*args, **kwargs)
        built.set()
        assert resume.wait(10)
        return page

    with TestClient(app) as client, ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(MessagePageResponse, "model_validate_json", classmethod(hold_response))
        pending = pool.submit(client.get, "/api/v1/conversations/chat-1/messages?limit=1")
        try:
            assert built.wait(10)
            assert _delete_newest(client).status_code == 200
        finally:
            resume.set()
        assert pending.result().status_code == 409


def test_deletion_confirms_while_an_inflight_page_body_is_held():
    import asyncio
    import httpx

    _seed_message_page_for_deletion()
    path = "/api/v1/conversations/chat-1/messages"

    async def exercise():
        sending, resume = asyncio.Event(), asyncio.Event()

        async def wrapped(scope, receive, send):
            async def hold_body(event):
                if scope["path"] == path and event["type"] == "http.response.body":
                    sending.set()
                    await resume.wait()
                await send(event)

            await app(scope, receive, hold_body)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wrapped), base_url="http://testserver",
        ) as client:
            page = asyncio.create_task(client.get(path, params={"limit": 1}))
            try:
                await asyncio.wait_for(sending.wait(), 10)
                command = await asyncio.wait_for(client.post(
                    "/api/v1/settings/creator-vault/commands",
                    json={"action": "delete_message", "target_id": "message-2"},
                    headers={"X-CSRF-Token": creator_csrf()},
                ), 5)
                assert command.status_code == 200
                assert not page.done()
            finally:
                resume.set()
                sent_page = await page
            assert sent_page.status_code == 200
            assert [item["message_id"] for item in sent_page.json()["items"]] == ["message-2"]

    with TestClient(app) as client:
        client.portal.call(exercise)
        assert [item["message_id"] for item in client.get(path).json()["items"]] == ["message-1"]


def test_scoped_deletion_retries_projection_after_findings_complete(monkeypatch):
    from app.analytics import runtime
    from app.analytics.opaque_refs import account_ref
    from app.persistence.deletion_operations import ManagedDeletionOperations
    from app.services.derived_deletion import DerivedDeletionService

    projection = _seed_message_page_for_deletion()
    database = transport_manager.canonical_database
    operations = ManagedDeletionOperations(database)

    def fail_replay(account):
        raise RuntimeError("replay interrupted")

    def reconcile(account, revision, **kwargs):
        return dict(account_ref=account_ref(account), target_revision=revision, store_identity="synthetic",
                    account_revision=0, deletion_evidence=operations.evidence(account, revision))

    with TestClient(app) as client:
        monkeypatch.setattr(runtime, "reconcile_findings_erasure", reconcile)
        path = "/api/v1/conversations/chat-1/messages"
        # The erasure worker tries it too, beside the request.
        with monkeypatch.context() as interruption:
            interruption.setattr(projection, "catch_up", fail_replay)
            response = _delete_newest(client)
            with database.read() as connection:
                assert not database.deletion_pending_in(connection, DEV_ACCOUNT_ID)
                assert database.projection_deletion_pending_in(connection, DEV_ACCOUNT_ID)
            assert response.status_code == 200
            assert response.json()["deletion_revision"] == 1
            assert response.json()["deletion_operation"] is None
            assert client.get(path).status_code == 503
            assert DEV_ACCOUNT_ID in operations.pending_accounts()

        worker = DerivedDeletionService(
            operations, project_committed=transport_manager.project_committed_state, reconcile_findings=reconcile,
        )
        client.portal.call(worker.run_pending)
        assert DEV_ACCOUNT_ID not in operations.pending_accounts()
        page = client.get(path)
        assert page.status_code == 200
        assert [item["message_id"] for item in page.json()["items"]] == ["message-1"]


def test_unlink_rejects_retired_preserve_command_then_deletes() -> None:
    seed_message()
    with TestClient(app) as client:
        assert post_command(
            client,
            {"action": "enable_finite", "finite_horizon_days": 365},
            csrf=creator_csrf(),
        ).status_code == 200

        preserved = post_command(
            client,
            {"action": "unlink", "unlink_archive_treatment": "preserve"},
            csrf=creator_csrf(),
        )
        assert preserved.status_code == 422
        assert message_exists("message-1") is True
        deleted = post_command(client, {"action": "unlink"}, csrf=creator_csrf())
        assert deleted.status_code == 200
        assert deleted.json()["deletion_revision"] == 1
        assert message_exists("message-1") is False


def test_delete_all_command_deletes_managed_vault_scope() -> None:
    seed_message()
    with TestClient(app) as client:
        assert post_command(
            client,
            {"action": "enable_finite", "finite_horizon_days": 365},
            csrf=creator_csrf(),
        ).status_code == 200
        all_deleted = post_command(
            client,
            {"action": "delete_all"},
            csrf=creator_csrf(),
        )
        assert all_deleted.status_code == 200
        assert all_deleted.json()["deletion_revision"] == 1
        assert message_exists("message-1") is False


def test_delete_all_command_clears_a_late_raw_event_when_the_source_clock_is_ahead() -> None:
    from app.persistence.backup import _pinned_read_snapshot
    from tests import test_history_v2 as frames

    history = transport_manager.history
    with TestClient(app) as client:
        key, _ = frames.commit_base_snapshot(history, messages=[frames.raw_message("prior", sent_at=NOW.isoformat())])
        assert history.commit_delta(key, frames.delta(1, dict(
            type="message.delete", message_id="gone", chat_id="chat-1"))).status == "accepted"
        future = NOW + timedelta(hours=1)
        late = frames.raw_message("gone", sent_at=future.isoformat())
        assert history.commit_delta(key, frames.delta(2, dict(type="message.upsert", message=late))).status == "accepted"
        assert not message_exists("gone")
        retry = transport_manager.projection.page_retry_check(DEV_ACCOUNT_ID)
        with _pinned_read_snapshot(history.database) as pinned:
            reference = "SELECT 1 FROM raw_event_references WHERE scope_key='gone'"
            assert pinned.connection.execute(reference).fetchone()
            response = post_command(client, {"action": "delete_all"}, csrf=creator_csrf())
            assert response.status_code == 200
            assert response.json()["deletion_operation"]["status"] == "complete"
            assert pinned.connection.execute(reference).fetchone()
            assert not retry()
            with history.database.read() as db:
                assert not db.execute("SELECT 1 FROM raw_ingest_events").fetchone()
                assert not db.execute("SELECT 1 FROM raw_event_references").fetchone()
        assert history.commit_delta(key, frames.delta(3, dict(type="message.upsert", message=late))).status == "accepted"
        later = frames.raw_message("new", sent_at=(future + timedelta(seconds=1)).isoformat())
        assert history.commit_delta(key, frames.delta(4, dict(type="message.upsert", message=later))).status == "accepted"
        with history.database.read() as db:
            assert not db.execute("SELECT 1 FROM raw_event_references WHERE scope_key='gone'").fetchone()
        assert not message_exists("gone") and message_exists("new")


def test_creator_vault_export_route_returns_truthful_attachment() -> None:
    seed_message()
    with TestClient(app) as client:
        assert post_command(
            client,
            {"action": "enable_finite", "finite_horizon_days": 365},
            csrf=creator_csrf(),
        ).status_code == 200

        response = client.get("/api/v1/settings/creator-vault/export")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-disposition"] == (
            'attachment; filename="creator-vault-export.json"'
        )
        document = response.json()
        assert document["manifest"]["export_type"] == "creator_vault"
        assert document["manifest"]["content"]["message_count"] == 1
        assert document["messages"][0]["text"] == "private text"
        assert document["manifest"]["copy_domains"]["managed_recovery"] == {
            "managed_by_product": True,
            "inspection_complete": False,
            "recognized_cohort_count": 0,
            "within_retention_cohort_count": 0,
            "expired_cohort_count": 0,
            "unrecognized_file_count": 0,
            "copies_observed": False,
            "copies_may_remain": True,
        }

def test_vault_rechecks_policy_if_it_changes_during_operation_read(monkeypatch):
    from app.api.endpoints import creator_vault as vault
    from app.persistence.deletion_operations import ManagedDeletionOperations

    retention = vault._retention()
    retention.policy(DEV_ACCOUNT_ID)
    original = ManagedDeletionOperations.outstanding
    calls = []

    def competing(owner, account):
        calls.append(account)
        if len(calls) == 1:
            retention.set_policy(account, 'finite', finite_horizon_days=123, creator_action_ref='test')
        return original(owner, account)

    monkeypatch.setattr(ManagedDeletionOperations, "outstanding", competing)
    result = vault._status(DEV_ACCOUNT_ID)
    assert result.policy.finite_horizon_days == 123 and len(calls) == 2


def test_storage_heads_follow_config_echo_and_maintenance_only_on_commit():
    from app.persistence.retention import storage_heads
    from app.api.endpoints.creator_vault import _retention
    database = transport_manager.canonical_database
    account = DEV_ACCOUNT_ID
    transport_manager.history.history_settings(account)
    _retention().policy(account)
    def heads():
        return storage_heads(database, account)
    baseline = heads()
    wakes = []
    with database.observe_commits(lambda: wakes.append(True)):
        with pytest.raises(RuntimeError):
            with database.transaction() as db:
                db.execute("UPDATE history_settings SET required_config_revision='other' WHERE creator_account_id=?", (account,))
                raise RuntimeError()
        assert baseline == heads() and not wakes
        with database.transaction() as db:
            db.execute("UPDATE history_settings SET required_config_revision='current' WHERE creator_account_id=?", (account,))
        assert wakes == [True]
    required = heads()
    assert required['history'] != baseline['history'] and required['vault'] == baseline['vault']
    with database.transaction() as db:
        db.execute("UPDATE history_settings SET effective_config_revision='current' WHERE creator_account_id=?", (account,))
    applied = heads()
    assert applied['history'] != required['history']
    with database.transaction() as db:
        db.execute("INSERT INTO managed_deletion_operations VALUES('test',?,2,'pending','now','now',NULL)", (account,))
    pending = heads()
    assert pending['vault'] != applied['vault'] and pending['history'] == applied['history']
    with database.transaction() as db:
        db.execute("UPDATE managed_deletion_operations SET status='incomplete' WHERE operation_id='test'")
    assert heads()['vault'] != pending['vault']
    with database.transaction() as db:
        db.execute("UPDATE managed_deletion_operations SET status='complete' WHERE operation_id='test'")
    assert heads() == applied
    _retention().set_policy(account, 'finite', finite_horizon_days=121, creator_action_ref='test')
    assert heads()['vault'] != applied['vault']
    assert storage_heads(database, account, creator=False)['vault'] is None


def test_a_repeated_config_confirmation_leaves_the_saved_settings_alone():
    from app.persistence.retention import storage_heads
    database, history, account = transport_manager.canonical_database, transport_manager.history, DEV_ACCOUNT_ID
    history.bind_history_config(account, config_revision="confirmed",
        settings_revision=int(history.history_settings(account)["settings_revision"]))
    required, wakes = storage_heads(database, account), []
    applied = history.mark_history_config_applied(account, "confirmed")
    confirmed = storage_heads(database, account)
    assert applied["effective_config_revision"] == "confirmed" and confirmed != required
    with database.observe_commits(lambda: wakes.append(True)):
        assert history.mark_history_config_applied(account, "confirmed") == applied
        assert history.mark_history_config_applied(account, "later") == applied
        assert storage_heads(database, account) == confirmed and not wakes
        revised = history.update_history_settings(account, expected_revision=applied["settings_revision"], values=applied)
        assert history.mark_history_config_applied(account, "confirmed") == revised and wakes


def test_storage_heads_skip_completed_operations_and_old_work():
    from app.persistence.retention import storage_heads
    database = transport_manager.canonical_database
    with database.transaction() as db:
        db.executemany("INSERT INTO managed_deletion_operations VALUES(?,?,2,'complete','then','then',NULL)",
                       ((str(i), DEV_ACCOUNT_ID) for i in range(1000)))
    steps = []
    with database.read_snapshot() as db:
        db.set_progress_handler(lambda: steps.append(1) or 0, 1)
        storage_heads(database, DEV_ACCOUNT_ID, connection=db)
        assert len(steps) < 400
        db.set_progress_handler(None, 0)
        assert any('vault_reseed' in row[3] for row in db.execute(
            "EXPLAIN QUERY PLAN SELECT completed_at FROM projection_work WHERE creator_account_id=? "
            "AND work_kind='reseed' AND conversation_id IS NULL AND created_at=? ORDER BY work_id DESC LIMIT 1",
            (DEV_ACCOUNT_ID, 'then')))
