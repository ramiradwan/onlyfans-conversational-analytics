import asyncio
import builtins
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
import pytest
from starlette.datastructures import State
from starlette.requests import Request

from app import main
from app.analytics.errors import ProjectionBackpressure
from app.analytics.scheduling import InProcessProjectionScheduler
from app.api.endpoints import companion_session, text_analysis_native_acquisition, text_analysis_preview, transport_ws
from app.bootstrap import StartupStore
from app.core.readiness import listeners
from app import services

pytestmark = [pytest.mark.asyncio, pytest.mark.ci_tier("integration")]


class FixturePipeline:
    def __init__(self):
        self.source = SimpleNamespace(account_revisions=lambda: [("first", 1), ("other", 1)])

    def set_projection_failure_callback(self, callback):
        pass

    def projection_storage_requires_recovery(self):
        return False

    def open_publication_epoch(self, *args, **kwargs):
        return "fixture"

    def fence_publication_epoch(self, *args):
        pass

    def revoke_publication_epoch(self, *args):
        pass

    def passive_projection_checkpoint(self):
        pass

    def close_projection_storage(self):
        pass

    def build_candidate(self, *args, **kwargs):
        raise OSError("fixture")

    def prepare_questions(self, *args, **kwargs):
        return True


@asynccontextmanager
async def scheduler(monkeypatch):
    pipeline = FixturePipeline()
    scheduler = InProcessProjectionScheduler(pipeline, reconciliation_interval=0)
    store = StartupStore("fixture")
    store.value = object()
    monkeypatch.setattr(main.app, "state", State())
    main.app.state.analytics_scheduler = scheduler
    monkeypatch.setattr(main, "analytics_source", store)
    monkeypatch.setattr(main, "account_bound_to_session", lambda policy, _: policy.identity.creator_account_id)
    try:
        yield scheduler
    finally:
        assert await scheduler.close()


async def readiness():
    from app.security.runtime_policy import AuthContext
    from types import SimpleNamespace
    request = SimpleNamespace(method="GET")
    return [
        (await main.startup_readiness(request, Response(), SimpleNamespace(
            identity=AuthContext("reader", account, "creator")
        )))["analytics"]
        for account in ("first", "other", "empty")
    ]


@pytest.mark.parametrize("operation", ["discovery", "check", "rebuild", "recovery"])
async def test_readiness_waits_for_work_on_another_account(monkeypatch, operation):
    async with scheduler(monkeypatch) as owner:
        if operation != "discovery":
            await owner.reconcile_once()
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold_check(account, revision, **_):
            if account == "other":
                entered.set()
                await release.wait()
            return True

        async def hold_rebuild(*args):
            entered.set()
            await release.wait()
            await drain(*args)

        drain = owner._drain_account
        monkeypatch.setattr(owner, "_projection_is_current", hold_check)
        if operation == "discovery":
            await owner.start(defer_rebuild=True)
            work = owner._reconciliation_task
        elif operation == "check":
            work = asyncio.create_task(owner.reconcile_once())
        elif operation == "recovery":
            await owner.request_recovery("other", 1)
            work = owner._recovery_task
        else:
            monkeypatch.setattr(owner, "_drain_account", hold_rebuild)
            await owner.schedule("other", 1, force=True)
            work = asyncio.gather(*owner._workers)
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert await readiness() == ["starting"] * 3
        finally:
            release.set()
            await work
        assert await readiness() == ["ready", "unavailable" if operation == "rebuild" else "ready", "ready"]


async def test_one_finished_check_does_not_hide_an_overlapping_check(monkeypatch):
    async with scheduler(monkeypatch) as owner:
        entered, release = asyncio.Event(), asyncio.Event()

        async def check(account, revision):
            if asyncio.current_task() is held:
                entered.set()
                await release.wait()
            return True

        monkeypatch.setattr(owner, "_projection_is_current", check)
        held = asyncio.create_task(owner.reconcile_once())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await owner.reconcile_once()
            assert await readiness() == ["starting"] * 3
        finally:
            release.set()
            await held


async def test_verified_projection_clears_superseded_failure(monkeypatch):
    async with scheduler(monkeypatch) as owner:
        await owner.schedule("other", 1, force=True)
        await asyncio.gather(*owner._workers)
        assert await readiness() == ["ready", "unavailable", "ready"]
        await owner.reconcile_once()
        assert await readiness() == ["ready"] * 3


async def test_older_verification_preserves_a_newer_rebuild_failure(monkeypatch):
    async with scheduler(monkeypatch) as owner:
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold_check(account, revision):
            if account == "other":
                assert revision == 1
                entered.set()
                await release.wait()
            return True

        monkeypatch.setattr(owner, "_projection_is_current", hold_check)
        check = asyncio.create_task(owner.reconcile_once())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await owner.schedule("other", 2, force=True)
            await asyncio.gather(*owner._workers)
        finally:
            release.set()
            await check
        assert await readiness() == ["ready", "unavailable", "ready"]


async def test_storage_error_completes_recovery_with_failure_and_rescan_recovers(monkeypatch):
    async def storage_failed():
        await asyncio.sleep(0)
        raise OSError("fixture")

    async with scheduler(monkeypatch) as owner:
        heard = []
        page = Mock(set=lambda: heard.append(owner.startup_readiness("other")))
        listener = asyncio.get_running_loop(), page
        listeners.add(listener)
        try:
            with monkeypatch.context() as fault:
                fault.setattr(owner, "_ensure_projection_storage", storage_failed)
                await owner.request_recovery("other", 1)
                await owner._recovery_task
        finally:
            listeners.discard(listener)
        assert heard == ["starting", "unavailable"]
        assert not owner._recovery_requests
        assert await readiness() == ["ready", "unavailable", "ready"]
        await owner.reconcile_once()
        assert await readiness() == ["ready"] * 3


async def test_failed_discovery_exits_starting_and_can_be_rechecked(monkeypatch):
    async with scheduler(monkeypatch) as owner:
        def discovery_failed():
            raise OSError("fixture")

        with monkeypatch.context() as fault:
            fault.setattr(owner.pipeline.source, "account_revisions", discovery_failed)
            await owner.start(defer_rebuild=True)
            await owner._reconciliation_task
        assert await readiness() == ["unavailable"] * 3
        await owner.reconcile_once()
        assert await readiness() == ["ready"] * 3


async def test_one_shot_recheck_retries_backpressure(monkeypatch):
    async with scheduler(monkeypatch) as owner:
        check = AsyncMock(side_effect=[ProjectionBackpressure(), True, True])
        monkeypatch.setattr(owner, "_projection_is_current", check)
        await owner.start(defer_rebuild=True)
        await asyncio.wait_for(owner._reconciliation_task, 5)
        assert check.await_count == 3
        assert await readiness() == ["ready"] * 3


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
    findings = FindingsRuntime(object(), SimpleNamespace(projections=projections), configuration, lambda _: None)
    store = StartupStore("fixture")
    runtime_instance = SimpleNamespace(
        findings=findings, dependencies=None, scheduler=object(),
        pipeline=SimpleNamespace(projections=SimpleNamespace(ensure_ready=lambda: None, startup_readiness=lambda: "ready")),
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

    cancel = Event()

    async def stop_polling(*args):
        cancel.set()

    monkeypatch.setattr(main, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=stop_polling))
    heard = asyncio.Event()
    listener = asyncio.get_running_loop(), heard
    listeners.add(listener)
    try:
        with monkeypatch.context() as fault:
            fault.setitem(sys.modules, "app.services.text_analysis_preview", None)
            with pytest.raises(ImportError):
                await asyncio.to_thread(findings._bind)
        assert heard.is_set()
        assert findings._store is projections.store
        await main._start_durable_analytics(cancel, asyncio.Event())
        assert store.readiness() == "unavailable"
        assert not cancel.is_set()

        await asyncio.sleep(0)
        heard.clear()
        findings.start(runtime_instance.scheduler)
        findings.wake()
        await asyncio.wait_for(heard.wait(), 5)
        assert store.readiness() == "ready"
    finally:
        listeners.discard(listener)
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
