import asyncio
import builtins
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.datastructures import State
from starlette.requests import Request

from app import bootstrap, main
from app.analytics import runtime
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.database import ProjectionsDatabase
from app.analytics.scheduling import InProcessProjectionScheduler
from app.api import activation, dependencies
from app.api.endpoints import (
    companion_session, creator_vault, insights, text_analysis_native_acquisition, text_analysis_preview, transport_ws,
)
from app.bootstrap import StartupStore
from app.core import repeats
from app.core.readiness import look_again, startup_owner
from app.persistence.database import LocalSQLite
from app.persistence.deletion_operations import ManagedDeletionOperations
from app.persistence.factory import create_canonical_repositories
from app.persistence.history import ProjectionDamaged, StreamKey
from app.persistence.retention import CreatorVaultRetention
from app.persistence import sqlite_api as sqlite3
from app import services
from app.services import retention_maintenance
from app.transport.manager import InMemoryTransportManager
from tests import test_creator_vault_retention as vault, test_history_v2 as deltas
from tests.wait_support import TEST_WAIT_SECONDS, wait_for_test_state

pytestmark = [pytest.mark.asyncio, pytest.mark.ci_tier("integration")]


@asynccontextmanager
async def scheduler(monkeypatch):
    rows = SimpleNamespace(opened=True, projections=SimpleNamespace(close=lambda: None))
    scheduler = InProcessProjectionScheduler(rows, reconciliation_interval=0)
    store = StartupStore("fixture")
    store.value = object()
    monkeypatch.setattr(main.app, "state", State(dict(
        analytics_scheduler=scheduler, startup_states=main.app.state.startup_states)))
    monkeypatch.setattr(main, "analytics_source", store)
    monkeypatch.setattr(main, "account_bound_to_session", lambda policy, _: policy.identity.creator_account_id)
    try:
        yield scheduler
    finally:
        assert await scheduler.close()


async def readiness(accounts=("first", "other", "empty")):
    from app.security.runtime_policy import AuthContext
    from types import SimpleNamespace
    request = SimpleNamespace(method="GET")
    return [
        (await main.startup_readiness(request, Response(), SimpleNamespace(
            identity=AuthContext("reader", account, "creator")
        )))["analytics"]
        for account in accounts
    ]


async def test_failed_binding_reports_unavailable_and_can_retry_same_store(monkeypatch):
    from app.analytics import nlp_preview_execution, runtime
    from app.analytics.nlp_runtime import FindingsRuntime
    from app.services.text_analysis_preview import TextAnalysisPreviewService
    from tests.test_nlp_dependency_runtime import Projections, Service

    projections = Projections()
    gate = SimpleNamespace(dependency_authority_gate=None)
    preview = SimpleNamespace(
        authentication=SimpleNamespace(database=gate),
        bind=lambda *_: object.__new__(TextAnalysisPreviewService),
    )
    configuration = SimpleNamespace(
        execution=None, preview=preview, clock=lambda: datetime.now(timezone.utc), interval=0.25,
        dependencies=lambda source, findings: Service(source, findings, []),
    )
    findings = FindingsRuntime(object(), projections, configuration, lambda _: None)
    store = StartupStore("fixture")
    runtime_instance = SimpleNamespace(
        findings=findings, dependencies=None, scheduler=object(),
        rows=SimpleNamespace(start=Mock(), projections=SimpleNamespace(
            ensure_ready=lambda: None, startup_readiness=lambda: "ready")),
        questions=SimpleNamespace(report_clock=Mock()),
    )
    runtime_owner = SimpleNamespace(
        startup_services_bound=runtime.startup_services_bound,
        start_default_analytics_runtime=AsyncMock(),
    )
    monkeypatch.setattr(main.app, "state", State())
    monkeypatch.setattr(main, "_analytics_runtime", lambda: runtime_owner)
    monkeypatch.setattr(main, "prepare_optional_analytics", lambda: None)
    monkeypatch.setattr(main, "start_optional_dependencies", AsyncMock())
    monkeypatch.setattr(main, "configure_analytics_runtime", lambda: runtime_instance)
    monkeypatch.setattr(main, "canonical_store", SimpleNamespace(require=object))
    monkeypatch.setattr(main, "analytics_source", store)
    monkeypatch.setattr(nlp_preview_execution, "PreviewComputeOwner", lambda *args, **kwargs: object())
    monkeypatch.setattr(findings, "_preview_turn", lambda: False)
    # A failure is shown at once.
    monkeypatch.setattr(repeats, "QUIET_SECONDS", 0)

    cancel = Event()

    async def stop_polling(*args):
        cancel.set()

    monkeypatch.setattr(main, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=stop_polling))
    heard = asyncio.Event()
    monkeypatch.setattr(startup_owner, "entries", [(asyncio.get_running_loop(), heard.set)])
    try:
        with monkeypatch.context() as fault:
            fault.setitem(sys.modules, "app.services.text_analysis_preview", None)
            with pytest.raises(ImportError):
                await asyncio.to_thread(findings._bind)
        assert heard.is_set()
        assert findings._store is projections.store
        await main._start_durable_analytics(cancel, asyncio.Event(), SimpleNamespace(state="ready"))
        assert store.readiness() == "unavailable"
        assert not cancel.is_set()

        await asyncio.sleep(0)
        heard.clear()
        findings.start(runtime_instance.scheduler)
        findings.wake()
        await asyncio.wait_for(heard.wait(), 5)
        assert store.readiness() == "ready"
    finally:
        assert await findings.close(2)


@pytest.mark.parametrize("missing", [False, True])
async def test_first_acquisition_status_import_is_off_loop_or_unavailable(monkeypatch, missing):
    endpoint = text_analysis_native_acquisition
    optional = "app.services.text_analysis_native_acquisition"
    api = FastAPI()
    api.include_router(endpoint.router)
    api.dependency_overrides[endpoint.require_activated_runtime] = lambda: None
    api.dependency_overrides[endpoint.get_authenticated_runtime_policy] = object
    monkeypatch.setattr(endpoint, "_authorize", lambda *args: None)
    cold_service_import(monkeypatch, optional)
    imported = []
    original = builtins.__import__

    def import_service(name, *args, **kwargs):
        if name == optional:
            imported.append(thread_location())
            if missing:
                raise ModuleNotFoundError(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_service)
    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/api/v1/nlp/text-analysis-acquisition/preview")
    if missing:
        assert response.status_code == 503
        assert response.json() == {"detail": {"code": "text_analysis_acquisition_unavailable"}}
    else:
        assert response.status_code == 200
    assert imported == ["worker"]


@pytest.mark.parametrize("missing", [False, True])
async def test_saved_evidence_lookups_and_first_import_are_off_loop(monkeypatch, missing):
    endpoint = text_analysis_preview
    optional = "app.services.text_analysis_preview"
    monkeypatch.setattr(endpoint, "verify_same_origin", lambda *_: None)
    monkeypatch.setattr(endpoint, "verify_csrf_token", lambda *_: None)
    monkeypatch.setattr(endpoint, "QuestionEvidence", SimpleNamespace(model_validate=lambda value: value))
    monkeypatch.setattr(endpoint, "account_bound_to_session", lambda *_: "fixture")
    observed = []
    monkeypatch.setattr(endpoint, "require_analytics_account", lambda _: observed.append(thread_location()))
    original = builtins.__import__
    cold_service_import(monkeypatch, optional)

    def import_service(name, *args, **kwargs):
        if name == optional:
            observed.append(thread_location())
            if missing:
                raise ModuleNotFoundError(name)
            original(name, *args, **kwargs)

            def read_saved_evidence(*args):
                observed.append(thread_location())
                return "fixture"
            return SimpleNamespace(preview_service=lambda: SimpleNamespace(read_saved_evidence=read_saved_evidence))
        return original(name, *args, **kwargs)

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    monkeypatch.setattr(builtins, "__import__", import_service)
    request = Request({"type": "http", "headers": [(b"content-type", b"application/json")], "query_string": b""}, receive)
    if missing:
        with pytest.raises(endpoint.HTTPException) as raised:
            await endpoint.saved_evidence("fixture", request, Response(), object())
        assert raised.value.status_code == 503
        assert raised.value.detail == {"code": "text_analysis_preview_unavailable"}
    else:
        assert await endpoint.saved_evidence("fixture", request, Response(), object()) == "fixture"
    assert observed == ["worker"] * (2 if missing else 3)


def cold_service_import(monkeypatch, name):
    monkeypatch.setattr(services, name.rsplit(".", 1)[-1], None, raising=False)
    monkeypatch.setitem(sys.modules, name, None)
    del sys.modules[name]


async def test_pending_signing_setup_returns_typed_response_without_closing_channel(monkeypatch):
    endpoint = companion_session
    setup = asyncio.create_task(asyncio.Event().wait())
    sent = asyncio.Queue()
    closed = []
    delivered = False
    auth_ticket = "fixture"
    pin = SimpleNamespace(creator_account_id="fixture")
    authority = SimpleNamespace(
        validate_config=lambda *args: None,
        current_policy=lambda: SimpleNamespace(identity=SimpleNamespace(role="agent", creator_account_id="fixture")),
    )
    request = {
        "operation": "agent.signing-rule.resolve", "protocol_version": "2",
        "auth_ticket": auth_ticket, "agent_installation_id": str(uuid4()), "creator_account_id": "fixture",
        "request": {"schema": "signing-parameter-request/v1", "engine": "onlyfans-sha1-checksum/v1",
                    "parameter_schema": "local-packaged-signing-rule/v1", "source_revision": "fixture",
                    "catalog_sequence": 0, "keyset_sequence": 0, "object_sha256": None},
    }

    async def receive():
        nonlocal delivered
        if delivered:
            await asyncio.Future()
        delivered = True
        return {"type": "rpc.request", "id": str(uuid4()), "method": "agent.signing-rule.resolve", "params": request}

    async def idle(*args, **kwargs):
        await asyncio.Future()

    async def close(code):
        closed.append(code)

    original = builtins.__import__
    signing_imports = []

    def watch_import(name, *args, **kwargs):
        if name == "app.services.signing_parameters":
            signing_imports.append(name)
        return original(name, *args, **kwargs)

    def force_expiry(awaitable):
        assert awaitable is setup
        raise TimeoutError("dispatch deadline")

    channel = SimpleNamespace(authority=authority, websocket=SimpleNamespace(client=None),
                              receive=receive, send=sent.put, close=close, watch_authority=idle)
    rpc = endpoint.SessionRPC(authority, pin)
    rpc.auth_ticket, rpc.capabilities = auth_ticket, {"signing.parameters.v1"}

    def session(*args):
        return rpc

    session.METHODS = rpc.METHODS
    monkeypatch.setattr(endpoint, "SessionRPC", session)
    monkeypatch.setattr(transport_ws, "_agent_socket", idle)
    monkeypatch.setattr(endpoint, "asyncio", SimpleNamespace(
        shield=force_expiry, to_thread=asyncio.to_thread, Queue=asyncio.Queue, timeout=asyncio.timeout, create_task=asyncio.create_task,
        wait=asyncio.wait, FIRST_COMPLETED=asyncio.FIRST_COMPLETED, gather=asyncio.gather,
    ))
    monkeypatch.setattr(builtins, "__import__", watch_import)
    serve = asyncio.create_task(endpoint._serve(channel, pin, signing_startup=setup))
    try:
        response = await asyncio.wait_for(sent.get(), 5)
        assert response.get("result") == {
            "schema": "signing-parameter-resolution/v1", "status": "unavailable", "keyset": None,
            "catalog": None, "reason": "storage", "retry_after_ms": 30_000,
        }
        assert not signing_imports and not setup.done() and not closed
        # Without a startup task the call loads the service itself, and the watcher sees that load.
        await rpc.resolve_signing_parameters(request)
        assert signing_imports == ["app.services.signing_parameters"]
    finally:
        serve.cancel()
        setup.cancel()
        await asyncio.gather(serve, setup, return_exceptions=True)


@pytest.mark.parametrize("failure", ["missing", "pending"])
async def test_signing_setup_failure_preserves_independent_shutdown(monkeypatch, failure):
    from app.services import retention_maintenance, signing_parameters

    async def drained(**kwargs):
        return True

    monkeypatch.setattr(main.app, "state", State())
    state = main.app.state
    state.history_startup = asyncio.create_task(asyncio.sleep(0))
    state.history_cancel = Event()
    state.history_transport = SimpleNamespace(stop=AsyncMock())
    grant_refresh = SimpleNamespace(stop=AsyncMock())
    monkeypatch.setattr(main.settings, "canonical_persistence_backend", "sqlite")
    monkeypatch.setattr(main, "canonical_store", type(main.canonical_store)("fixture"))
    monkeypatch.setattr(main, "_analytics_runtime", lambda: SimpleNamespace(shutdown_default_analytics_runtime=drained))
    monkeypatch.setattr(main, "_grant_refresh", grant_refresh)
    monkeypatch.setattr(main.broadcast, "disconnect", AsyncMock())
    monkeypatch.setattr(retention_maintenance, "shutdown_default_retention_maintenance", drained)
    stop_signing = AsyncMock()
    monkeypatch.setattr(signing_parameters, "stop_signing_parameters", stop_signing)
    if failure == "missing":
        monkeypatch.setitem(sys.modules, "app.services.signing_parameters", None)
        startup = asyncio.create_task(main._start_signing_parameter_service())
        await startup
    else:
        startup = asyncio.create_task(asyncio.Event().wait())

        async def simulate_expiry(tasks, **kwargs):
            if startup in tasks:
                return set(), set(tasks)
            return await asyncio.wait(tasks, **kwargs)

        monkeypatch.setattr(main, "asyncio", SimpleNamespace(wait=simulate_expiry))
    state.signing_parameters_startup = startup
    try:
        await main.shutdown_event()
        state.history_transport.stop.assert_awaited_once()
        grant_refresh.stop.assert_awaited_once()
        main.broadcast.disconnect.assert_awaited_once()
        stop_signing.assert_not_awaited()
        assert state.runtime_shutdown_drained is (failure == "missing")
        if failure == "pending":
            assert startup.cancelling() or startup.cancelled()
    finally:
        startup.cancel()
        await asyncio.gather(startup, return_exceptions=True)


def thread_location():
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return "worker"
    return "loop"


async def test_bridge_durable_policy_lookup_runs_in_worker(monkeypatch):
    observed = []

    class ProbeComplete(Exception):
        pass

    def policy_lookup(*args):
        observed.append(thread_location())
        return SimpleNamespace(identity=SimpleNamespace(session_id="fixture", creator_account_id="fixture"))

    def session_open(*args):
        observed.append(thread_location())
        raise ProbeComplete()

    native = SimpleNamespace(store=SimpleNamespace(desktop_session_is_open=session_open))
    socket = SimpleNamespace(accept=AsyncMock(), receive_text=AsyncMock(return_value="{}"),
                             app=SimpleNamespace(state=SimpleNamespace(account_passkey_authority=native)))
    hello = SimpleNamespace(type="bridge.hello", payload=SimpleNamespace(requested_creator_account_id="fixture"))
    monkeypatch.setattr(transport_ws, "BRIDGE_TO_BRAIN_ADAPTER", SimpleNamespace(validate_json=lambda _: hello))
    monkeypatch.setattr(transport_ws, "connection_runtime_policy", policy_lookup)
    with pytest.raises(ProbeComplete):
        await transport_ws._bridge_socket(socket)
    assert observed == ["worker", "worker"]


async def test_signing_trust_file_is_read_in_worker(monkeypatch):
    from app.services import signing_parameters

    observed = []

    def read_text(**kwargs):
        observed.append(thread_location())
        raise OSError("fixture")

    monkeypatch.setattr(main.settings, "environment", "fixture")
    monkeypatch.setattr(signing_parameters, "resource_path", lambda _: SimpleNamespace(read_text=read_text))
    with pytest.raises(OSError):
        await signing_parameters.start_signing_parameters(None)
    assert observed == ["worker"]


@contextmanager
def followed(account="first"):
    """One listener of the startup state."""
    changed = asyncio.Event()

    async def heard():
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            while not (state := next_state()):
                await changed.wait()
                changed.clear()
            return state

    with main.app.state.startup_states.listen(account, changed.set) as next_state:
        yield SimpleNamespace(heard=heard, now=lambda: next_state(True))


@asynccontextmanager
async def connected(database, account):
    """The watcher of one bridge connection, with the states it sends.

    `removed` holds what a page makes of each: the conversations that lost messages since it last heard of a ready report.
    """
    frames, heads, removed, payloads, settled = asyncio.Queue(), dict(metrics="1", findings="1"), [], [], None
    connection = SimpleNamespace(heads=heads, frames=frames, removed=removed, payloads=payloads, known=[],
        sampled=lambda: None, sent=lambda: asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS))

    async def send(socket, kind, payload):
        nonlocal settled
        startup = payload["startup"]
        payloads.append(payload)
        settled = startup["removals"] if settled is None else settled
        removed.append({name: count for name, count in startup["removed"].items() if count > settled}
                       if startup["removed_since"] <= settled else None)
        if startup["findings"] == "ready":
            settled = startup["removals"]
        frames.put_nowait((startup["inbox"], startup["findings"], startup["analytics"],
                           payload.get("publications", {}).get("metrics")))

    def publish(metrics):
        """Commit a new marker to the analytics file."""
        heads["metrics"] = metrics
        for path, wake in tuple(LocalSQLite._observers):
            if path == connection.state.publication_path:
                wake()

    connection.publish = publish
    connection.state = SimpleNamespace(
        publication_delay=None, publication_wait=None, publication_path=Path("analytics.sqlite3").absolute(),
        publication_reader=lambda known, **options: connection.known.append(known and known["metrics"]) or connection.sampled() or dict(heads),
        storage_reader=lambda known: None)
    # The page of this connection has its first list.
    binding = SimpleNamespace(creator_account_id=account, marker="", model=None, report=None, watching=None,
        connection_id="page", listed=database.deletion_count(account),
        websocket=SimpleNamespace(state=connection.state))
    manager = SimpleNamespace(send_bridge=send, schedule_projection=Mock(),
                              bridges={"page": binding}, system_state_payload=lambda account: {}, canonical_database=database)
    await InMemoryTransportManager.watch_startup(manager, binding, main.app.state.startup_states)
    try:
        yield connection
    finally:
        binding.watching.cancel()
        await asyncio.gather(binding.watching, return_exceptions=True)


@asynccontextmanager
async def watched(monkeypatch):
    """A connection on memory stores whose messages can be removed."""
    repositories = create_canonical_repositories("memory")
    database = repositories.database
    database.track_deletion_fences(frozenset())
    monkeypatch.setattr(vault, "ACCOUNT", "first")
    vault.seed_message(database)
    retention = CreatorVaultRetention(database, clock=lambda: vault.NOW)
    monkeypatch.setattr(main.canonical_store, "value", repositories.history)
    monkeypatch.setattr(main.bridge_store, "account_fenced", database.projection_deletion_fenced)
    projection = InMemoryTransportManager(repositories).projection
    async with connected(database, "first") as connection:
        connection.delete = lambda: retention.delete_message("first", "message-1")
        connection.expire = lambda: retention.enforce("first", now=vault.NOW + timedelta(days=90))
        connection.finish = lambda: projection.catch_up("first")
        yield connection


async def test_a_publication_deadline_wakes_a_connection_without_a_commit(monkeypatch):
    async with scheduler(monkeypatch), watched(monkeypatch) as connection:
        connection.state.publication_delay = .01
        assert await connection.sent() == ("ready", "ready", "ready", "1")
        connection.heads["metrics"] = "2"
        assert await connection.sent() == ("ready", "ready", "ready", "2")


@pytest.mark.parametrize("removal", ["delete", "expire"])
async def test_a_connection_sees_a_removal_that_ended_between_two_frames(monkeypatch, removal):
    async with scheduler(monkeypatch):
        async with watched(monkeypatch) as connection:
            assert await connection.sent() == ("ready", "ready", "ready", "1")
            connection.publish("2")
            assert await connection.sent() == ("ready", "ready", "ready", "2")
            # The watcher cannot run between these two calls.
            assert getattr(connection, removal)()
            connection.finish()
            assert await connection.sent() == ("ready", "ready", "ready", "2")
            assert connection.frames.empty()
            # The count is what tells the page of it.
            counts = [payload["startup"]["removals"] for payload in connection.payloads]
            assert counts == [0, 0, 1]
            # What was told before the removal is not known afterwards, so it can't be repeated.
            assert connection.known[:3] == [None, "1", None]


async def test_a_reconnect_tells_of_a_removal_after_the_state_of_the_last_frame(monkeypatch):
    async with scheduler(monkeypatch), watched(monkeypatch) as connection:
        assert await connection.sent() == ("ready", "ready", "ready", "1")

        def remove():
            connection.sampled = lambda: None
            assert connection.delete()
            connection.finish()

        # The frame has the state from before the removal and the markers from after it.
        connection.sampled = remove
        connection.publish("2")
        assert await connection.sent() == ("ready", "ready", "ready", "2")
        last = connection.payloads[1]["startup"]
        # The connection ends here, and the markers stay the same until the maintenance.
        async with connected(main.canonical_store.value.database, "first") as reconnected:
            await reconnected.sent()
            now = reconnected.payloads[0]["startup"]
            assert now != last and (last["removals"], now["removals"]) == (0, 1)


@pytest.mark.parametrize("removals", [63, 64, 65])
async def test_a_state_tells_how_far_back_its_names_are_complete(monkeypatch, removals):
    async with scheduler(monkeypatch):
        repositories = create_canonical_repositories("memory")
        database = repositories.database
        database.track_deletion_fences(frozenset())
        monkeypatch.setattr(main.canonical_store, "value", repositories.history)
        states = main.app.state.startup_states
        first = await states.read("first")
        assert (first.removals, first.removed_since, first.removed) == (0, 0, {})
        for number in range(1, removals + 1):
            database._count_deletion("first", frozenset({f"chat-{number}"}))
        state = await states.read("first")
        # Only the last 64 have their names.
        since = max(0, removals - 64)
        assert (state.removals, state.removed_since) == (removals, since)
        assert state.removed == {f"chat-{number}": number for number in range(since + 1, removals + 1)}


def test_only_removals_are_counted_and_only_a_limited_number_of_names_is_kept():
    repositories = create_canonical_repositories("memory")
    database, history = repositories.database, repositories.history
    database.track_deletion_fences(frozenset())
    key, _ = deltas.commit_base_snapshot(history)
    account = key.creator_account_id
    assert history.commit_delta(key, deltas.delta(
        1, {"type": "message.delete", "message_id": "message-1", "chat_id": "chat-1"})).status == "accepted"

    def named():
        removals = database.named_removals(account)
        assert removals["removals"] == database.deletion_count(account)
        return tuple(removals.values())

    assert named() == (1, 0, {"chat-1": 1})
    # This snapshot removes nothing, and the removal before it still waits for its replay.
    deltas.commit_base_snapshot(history, stream_id=uuid4(), chats=[deltas.chat("chat-2")],
                                messages=[deltas.raw_message("message-2", "chat-2")])
    assert database.projection_deletion_fenced(account)
    assert named() == (1, 0, {"chat-1": 1})
    database._count_deletion(account, frozenset(map(str, range(101))))
    assert database._projection_removals[account][-1] == (2, None)
    assert named() == (2, 2, {})
    for names in ({"chat-1", "chat-2"}, {"chat-1"}):
        database._count_deletion(account, frozenset(names))
    assert named() == (4, 2, {"chat-1": 4, "chat-2": 3})
    # The names go back only as far as they are all below the limit.
    database._count_deletion(account, frozenset(map(str, range(99))))
    assert named() == (5, 3, {"chat-1": 4, **dict.fromkeys(map(str, range(99)), 5)})


# The steps below compare the reported state with the Summary endpoint on the real stores.
ACCOUNT = "synthetic-readiness-owner"
# Ingest dates its records from the system clock, so the history is dated from it too.
NOW = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)


class Gate:
    """Hold the next call of a step on its worker thread, before the step runs or after it."""

    def __init__(self, step, *, after=False):
        self.step, self.after, self.fail, self.holding = step, after, None, False
        self.open, self.entered = Event(), Event()

    def __call__(self, *args, **kwargs):
        result = self.step(*args, **kwargs) if self.after else None
        if self.holding:
            self.holding = False
            self.entered.set()
            # Longer than any check that something does not wait for this step.
            assert self.open.wait(2 * TEST_WAIT_SECONDS)
        if self.fail is not None:
            raise self.fail
        return result if self.after else self.step(*args, **kwargs)

    def hold(self):
        self.entered.clear()
        self.open.clear()
        self.holding = True

    async def reached(self):
        assert await asyncio.to_thread(self.entered.wait, TEST_WAIT_SECONDS)


@asynccontextmanager
async def served(tmp_path, monkeypatch):
    """The default runtime on SQLite stores, with the Summary endpoint and the startup state."""
    s = SimpleNamespace(clock=SimpleNamespace(now=NOW), sequence=0)
    canonical_path = tmp_path / "canonical.sqlite3"
    repositories = create_canonical_repositories("sqlite", canonical_path=canonical_path)
    s.repositories, s.database, s.history = repositories, repositories.database, repositories.history
    s.database.track_deletion_fences(frozenset())
    s.retention = CreatorVaultRetention(s.database, clock=lambda: s.clock.now)
    stream = StreamKey(ACCOUNT, deltas.INSTALLATION_ID, deltas.STREAM_ID)
    with s.database.transaction() as db:
        s.history._ensure_stream(db, stream, NOW.isoformat())
        s.history._advance_checkpoint(db, stream, 0, NOW.isoformat())
    monkeypatch.setattr(deltas, "ACCOUNT_ID", ACCOUNT)
    s.path = tmp_path / "analytics.sqlite3"
    with runtime._RUNTIME_LOCK:
        previous = runtime._DEFAULT_CONFIGURATION
        owned = runtime.configure_default_analytics_runtime(
            HistoryAnalyticsSource(s.history), backend="sqlite", projections_path=s.path)
    s.scheduler, s.projections, s.rows = owned.scheduler, owned.rows.projections, owned.rows
    s.rows._clock = lambda: s.clock.now
    s.erasure = Gate(runtime.reconcile_findings_erasure)
    monkeypatch.setattr(runtime, "reconcile_findings_erasure", s.erasure)

    inbox = SimpleNamespace(canonical_database=s.database, project_committed_state=AsyncMock())
    monkeypatch.setattr(bootstrap, "transport_manager", inbox)
    monkeypatch.setattr(creator_vault, "transport_manager", inbox)
    monkeypatch.setattr(bootstrap.bridge_store, "value", None)
    monkeypatch.setattr(main.app, "state", State(dict(
        analytics_scheduler=s.scheduler, startup_states=main.app.state.startup_states)))
    for store, values in ((bootstrap.analytics_source, dict(
            value=object(), failed=False, storage_state=s.projections.startup_readiness,
            account_fenced=s.database.deletion_fenced)),
            (bootstrap.canonical_store, dict(value=s.history, failed=False))):
        for name, value in values.items():
            monkeypatch.setattr(store, name, value)
    for module in (main, dependencies, insights):
        monkeypatch.setattr(module, "account_bound_to_session", lambda policy, requested: ACCOUNT)
    api = FastAPI()
    api.include_router(insights.router)
    api.dependency_overrides[activation.require_activated_runtime] = lambda: None
    api.dependency_overrides[dependencies.get_authenticated_account_session] = lambda: SimpleNamespace()

    async def commit(*changes):
        for change in changes:
            s.sequence += 1
            result = await asyncio.to_thread(s.history.commit_delta, stream, deltas.delta(s.sequence, change))
            assert result.status == "accepted"
        runtime.request_report_maintenance(ACCOUNT)

    async def settled():
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            while True:
                reply = await client.get("/api/v1/insights/full")
                if reply.status_code == 200:
                    return reply.json()
                assert reply.status_code == 503
                await asyncio.sleep(.01)

    @asynccontextmanager
    async def held(gate, start):
        gate.hold()
        started = asyncio.create_task(start())
        try:
            await gate.reached()
            yield
        finally:
            gate.open.set()
        await started

    s.commit, s.settled, s.held = commit, settled, held
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://served") as client:
            s.client = client
            await commit(*({"type": "chat.upsert", "chat": deltas.chat(chat)} for chat in ("chat-a", "chat-b")),
                         *(message(*fields) for fields in (("a1", "chat-a", 20), ("a2", "chat-a", 2),
                             ("a3", "chat-a", 2), ("b0", "chat-b", 15), ("b1", "chat-b", 2))))
            await runtime.start_default_analytics_runtime()
            await settled()
            yield s
    finally:
        s.erasure.open.set()
        assert await runtime.shutdown_default_analytics_runtime(timeout=TEST_WAIT_SECONDS)
        with runtime._RUNTIME_LOCK:
            runtime._DEFAULT_CONFIGURATION = previous


def message(message_id, chat, days, **fields):
    sent = NOW - timedelta(days=days, minutes=int(message_id[1:]))
    return {"type": "message.upsert", "message": {
        **deltas.raw_message(message_id, chat, sent_at=sent.strftime("%Y-%m-%dT%H:%M:%SZ")), **fields}}


def replace_store(s, tmp_path):
    replacement_path = tmp_path / "replacement.sqlite3"
    replacement = ProjectionsDatabase(replacement_path)
    # The follower is paused, but report maintenance uses the same file on another thread.
    with s.projections.lifecycle_store() as current:
        for database in (current, replacement):
            with database.read() as connection:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            assert database.open_connection_count(database.path) == 0
        for path in (s.path, replacement_path):
            for suffix in ("-wal", "-shm"):
                Path(f"{path}{suffix}").unlink(missing_ok=True)
        os.replace(replacement_path, s.path)


async def test_ready_summary_refuses_until_the_rows_match_the_commit(tmp_path, monkeypatch):
    from app.analytics.message_analysis.follow import MessageAnalysisWorker

    async with served(tmp_path, monkeypatch) as s:
        assert await readiness([ACCOUNT]) == ["ready"]
        before = await s.settled()
        assert before["creator_metrics"]["message_count"] == 5
        started, release = Event(), Event()
        step = MessageAnalysisWorker.step

        def held(worker):
            started.set()
            assert release.wait(2 * TEST_WAIT_SECONDS)
            return step(worker)

        with monkeypatch.context() as held_step:
            held_step.setattr(MessageAnalysisWorker, "step", held)
            try:
                await s.commit(message("a4", "chat-a", 1))
                assert await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
                await s.commit({"type": "chat.upsert", "chat": deltas.chat("chat-d")},
                               message("d1", "chat-d", 1),
                               {"type": "message.delete", "message_id": "a3", "chat_id": "chat-a"})
                assert await readiness([ACCOUNT]) == ["ready"]
                assert (await s.client.get("/api/v1/insights/full")).status_code == 503
            finally:
                release.set()
        after = await s.settled()
        assert after["creator_metrics"]["message_count"] == 6 and after["source_revision"] > before["source_revision"]
        s.clock.now += timedelta(days=76)
        assert (await s.client.get("/api/v1/insights/full")).status_code == 503
        await s.commit(message("a5", "chat-a", 1))
        assert (await s.settled())["creator_metrics"]["message_count"] == 5


async def test_replaced_analysis_storage_recovers_on_the_worker_without_a_get(tmp_path, monkeypatch):
    from app.analytics.message_analysis import thread

    monkeypatch.setattr(thread, "IDLE_SECONDS", .05)
    async with served(tmp_path, monkeypatch) as s:
        before = await s.settled()
        identity = s.projections.database
        # Replace the file between passes, while the follower holds no SQLite handles.
        check = Gate(s.projections.ensure_ready)
        check.hold()
        monkeypatch.setattr(s.projections, "ensure_ready", check)
        try:
            await check.reached()
            await asyncio.to_thread(replace_store, s, tmp_path)
        finally:
            check.open.set()
        await wait_for_test_state(lambda: s.projections.database is not None and s.projections.database is not identity)
        assert (await s.settled()) == before


async def test_the_saved_report_waits_for_its_removals_while_rows_can_answer(tmp_path, monkeypatch):
    async with served(tmp_path, monkeypatch) as s, connected(s.database, ACCOUNT) as connection:
        away = ("starting", "starting", "ready", "1")
        ready = ("starting", "ready", "ready", "1")
        count, transaction = s.database._count_deletion, s.database.transaction

        def counted(account, removed, **options):
            # The page reads again when it hears the names, so a new snapshot has none of the messages.
            with s.database.read_snapshot() as db:
                gone.append(not db.execute("SELECT 1 FROM account_messages WHERE message_id=? AND is_deleted=0",
                                           (target,)).fetchall())
            # A look before the names are there reports nothing.
            for _ in range(2):
                looked.clear()
                look_again()
                assert looked.wait(TEST_WAIT_SECONDS)
            count(account, removed, **options)

        def remove(message_id):
            nonlocal target
            target = message_id
            return asyncio.to_thread(s.retention.delete_message, ACCOUNT, message_id)

        async def finish():
            await creator_vault._finish_deletion(ACCOUNT, None, ManagedDeletionOperations(s.database))

        async def delete():
            await remove("b1")
            await finish()

        gone, target, looked, inbox = [], None, Event(), bootstrap.bridge_store.readiness
        monkeypatch.setattr(bootstrap.bridge_store, "readiness", lambda account: looked.set() or inbox(account))
        monkeypatch.setattr(s.database, "_count_deletion", counted)
        assert await connection.sent() == ready
        async with s.held(s.erasure, delete):
            assert await connection.sent() == away
            # Another removal in the same conversation is told too.
            for message_id in ("b0", "a1"):
                await remove(message_id)
                assert await connection.sent() == away
        await finish()
        assert await connection.sent() == ready
        assert connection.removed == [{}, {"chat-b": 1}, {"chat-b": 2}, {"chat-b": 2, "chat-a": 3}, {"chat-b": 2, "chat-a": 3}]
        # A removal on the platform needs no report fence, and its conversation is known as well.
        await s.commit(message("a4", "chat-a", 1))
        target = "a3"
        await s.commit({"type": "message.delete", "message_id": "a3", "chat_id": "chat-a"})
        assert await connection.sent() == ready
        assert connection.removed[-1] == {"chat-a": 4}

        with monkeypatch.context() as fault:
            @contextmanager
            def unanswered():
                with transaction() as db:
                    yield db
                raise RuntimeError("synthetic failure after the commit")

            fault.setattr(s.database, "transaction", unanswered)
            with pytest.raises(RuntimeError, match="synthetic failure"):
                await remove("a2")
        # The outcome is not known here, so the frame names nothing and every panel clears itself.
        assert await connection.sent() == away
        assert connection.removed[-1] is None and gone == [True] * 5


async def test_a_failed_inbox_replay_does_not_hold_the_analysis_state(tmp_path, monkeypatch):
    async with served(tmp_path, monkeypatch) as s, connected(s.database, ACCOUNT) as connection:
        inbox = InMemoryTransportManager(s.repositories)
        assert await connection.sent() == ("starting", "ready", "ready", "1")
        await s.commit(message("a4", "chat-a", 1))
        await s.commit({"type": "message.delete", "message_id": "a3", "chat_id": "chat-a"})
        with monkeypatch.context() as fault:
            fault.setattr(inbox.projection, "catch_up", Mock(side_effect=OSError("synthetic")))
            with pytest.raises(OSError, match="synthetic"):
                await inbox.project_committed_state(ACCOUNT)
        assert await connection.sent() == ("starting", "ready", "ready", "1")
        await s.settled()
        # A retention pass that removes nothing is no deletion.
        s.retention.enforce(ACCOUNT)
        assert s.database.projection_deletion_fenced(ACCOUNT)
        connection.publish("2")
        assert await connection.sent() == ("starting", "ready", "ready", "2")
        # Another deletion is one, although the first still waits for its replay.
        await s.commit({"type": "message.delete", "message_id": "a4", "chat_id": "chat-a"})
        await connection.sent()
        assert [payload["startup"]["removals"] for payload in connection.payloads[-2:]] == [1, 2]


async def test_a_deletion_is_acknowledged_if_the_report_notification_fails(tmp_path, monkeypatch):
    async with served(tmp_path, monkeypatch) as s:
        refused = Mock(side_effect=RuntimeError("busy"))
        monkeypatch.setattr(runtime, "request_report_maintenance", refused)
        await asyncio.to_thread(s.retention.delete_message, ACCOUNT, "b1")
        assert s.database.deletion_fenced(ACCOUNT)
        await asyncio.wait_for(creator_vault._finish_deletion(
            ACCOUNT, None, ManagedDeletionOperations(s.database)), TEST_WAIT_SECONDS)
        assert refused.called and not s.database.deletion_fenced(ACCOUNT)


async def test_a_start_names_the_step_that_each_store_waits_for(monkeypatch):
    from functools import partial
    from app.persistence import factory, history

    gates = {name: (Event(), Event()) for name in ("canonical.sqlite3", "projections.sqlite3")}

    def check(name):
        entered, release = gates[name]
        entered.set()
        assert release.wait(2 * TEST_WAIT_SECONDS)

    state = State(dict(startup_states=main.app.state.startup_states))
    state.retained_history_checks = {name: partial(check, name) for name in gates}
    monkeypatch.setattr(main.app, "state", state)
    for name in ("canonical_store", "bridge_store", "analytics_source"):
        monkeypatch.setattr(main, name, StartupStore("fixture"))
    saved = Mock()
    saved.database.named_removals.return_value = {"removals": 0}
    saved.database.committing_deletion = None
    monkeypatch.setattr(factory, "open_canonical_history", Mock(return_value=saved))
    monkeypatch.setattr(history.ProjectionRepository, "open_database", Mock())
    monkeypatch.setattr(factory, "open_bridge_repositories", Mock())
    deletions = Mock()
    deletions.pending_accounts.return_value = []
    monkeypatch.setattr("app.persistence.deletion_operations.ManagedDeletionOperations", lambda database: deletions)
    monkeypatch.setattr(retention_maintenance, "start_default_retention_maintenance", AsyncMock())
    projecting, projected = asyncio.Event(), asyncio.Event()

    async def project(account):
        projecting.set()
        await projected.wait()

    projection = SimpleNamespace(pending_accounts=lambda: ["first"], state=lambda account: {"status": "pending"})
    inbox = SimpleNamespace(projection=projection, project_committed_state=project, start=AsyncMock())
    monkeypatch.setattr(main, "new_transport", lambda repositories: inbox)
    monkeypatch.setattr(main, "_start_durable_analytics", AsyncMock())

    async def steps():
        return (await state.startup_states.read("first")).steps

    async def reach(expected):
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            while await steps() != expected:
                await asyncio.sleep(.01)

    told = asyncio.Event()
    monkeypatch.setattr(startup_owner, "entries", [(asyncio.get_running_loop(), told.set)])
    start = asyncio.create_task(main._start_durable_history(Event()))
    try:
        for entered, _ in gates.values():
            assert await asyncio.to_thread(entered.wait, TEST_WAIT_SECONDS)
        assert told.is_set(), "the owner is told of a step"
        # The inbox waits for both checks and names the one that began last.
        assert await steps() == {"inbox": "inbox_check", "findings": "messages_check", "analytics": "messages_check"}
        gates["projections.sqlite3"][1].set()
        await reach(dict.fromkeys(("inbox", "findings", "analytics"), "messages_check"))
        gates["canonical.sqlite3"][1].set()
        await asyncio.wait_for(projecting.wait(), TEST_WAIT_SECONDS)
        assert await steps() == {"inbox": "inbox_update"}
        told.clear()
        projected.set()
        await asyncio.wait_for(start, TEST_WAIT_SECONDS)
        assert told.is_set(), "and of its end"
        assert main.bridge_store.value is inbox
        assert await steps() is None
    finally:
        projected.set()
        for _, release in gates.values():
            release.set()
        await asyncio.gather(start, return_exceptions=True)


async def start_with(monkeypatch, inbox):
    """Start the program around an inbox whose work the test decides."""
    state = State()
    state.retained_history_checks = {}
    monkeypatch.setattr(main.app, "state", state)
    for name in ("canonical_store", "bridge_store", "analytics_source"):
        monkeypatch.setattr(main, name, StartupStore("fixture"))
    monkeypatch.setattr("app.persistence.factory.open_canonical_history", Mock(return_value=Mock()))
    monkeypatch.setattr("app.persistence.history.ProjectionRepository.open_database", Mock())
    monkeypatch.setattr("app.persistence.factory.open_bridge_repositories", Mock())
    deletions = Mock()
    deletions.pending_accounts.return_value = []
    monkeypatch.setattr("app.persistence.deletion_operations.ManagedDeletionOperations", lambda database: deletions)
    monkeypatch.setattr(retention_maintenance, "start_default_retention_maintenance", AsyncMock())
    monkeypatch.setattr(main, "new_transport", lambda repositories: inbox)
    monkeypatch.setattr(main, "_start_durable_analytics", AsyncMock())
    await main._start_durable_history(Event())


# Pending work beside a current inbox is the replay of expired messages, which the readers leave out.
@pytest.mark.parametrize("pending", [[], ["first"]])
async def test_an_inbox_that_is_current_names_no_update(monkeypatch, pending):
    seen = []
    monkeypatch.setattr(main, "startup_step", lambda *step: seen.append(step) or main.nullcontext())
    projection = SimpleNamespace(pending_accounts=lambda: pending, state=lambda account: {"status": "current"})
    inbox = SimpleNamespace(projection=projection, start=AsyncMock())
    await start_with(monkeypatch, inbox)
    assert main.bridge_store.value is inbox
    assert seen == []


@pytest.mark.parametrize("error", [OSError("disk"), sqlite3.DatabaseError("messages"), ProjectionDamaged()])
async def test_only_a_damaged_inbox_ends_the_start_as_failed(monkeypatch, error):
    damaged = isinstance(error, ProjectionDamaged)
    projection = SimpleNamespace(pending_accounts=lambda: ["first", "second"], state=lambda account: {"status": "pending"})
    inbox = SimpleNamespace(projection=projection, project_committed_state=AsyncMock(side_effect=[error, None]),
                            start=AsyncMock())
    await start_with(monkeypatch, inbox)
    # The work of the other accounts goes on, and the failed work starts again by itself.
    assert inbox.project_committed_state.await_count == (1 if damaged else 2)
    assert main.bridge_store.failed is damaged and main.bridge_store.value is (None if damaged else inbox)


def test_a_connection_frame_carries_steps_for_its_three_stores_only():
    from pydantic import ValidationError
    from app.protocol.payloads import StartupPayload

    states = dict(binding="fixture", inbox="starting", findings="starting", analytics="ready")
    assert "steps" not in StartupPayload(**states).model_dump()
    assert StartupPayload(**states, steps={"inbox": "inbox_update"}).model_dump()["steps"] == {"inbox": "inbox_update"}
    assert "steps" not in StartupPayload(**states, steps={}).model_dump()
    # The page's validator takes and refuses the same values (frontend/tests/StartupReadiness.test.tsx).
    for steps in ({"inbox": ""}, {"vault": "inbox_check"}, {"inbox": True}, None):
        with pytest.raises(ValidationError):
            StartupPayload(**states, steps=steps)
