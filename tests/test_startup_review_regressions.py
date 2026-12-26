import asyncio
import builtins
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
from threading import Barrier, Event
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.datastructures import State
from starlette.requests import Request

from app import bootstrap, main, startup_state
from app.analytics import runtime
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.database import ProjectionsDatabase
from app.analytics.errors import ProjectionBackpressure, ProjectionCoordinatorClosed
from app.analytics.scheduling import InProcessProjectionScheduler
from app.api import activation, dependencies
from app.api.endpoints import (
    companion_session, creator_vault, insights, text_analysis_native_acquisition, text_analysis_preview, transport_ws,
)
from app.bootstrap import StartupStore
from app.core.readiness import look_again, startup_owner
from app.persistence.database import LocalSQLite, SQLiteConfigurationError
from app.persistence.deletion_operations import ManagedDeletionOperations
from app.persistence.factory import create_canonical_repositories
from app.persistence.history import StreamKey
from app.persistence.retention import CreatorVaultRetention
from app import services
from app.services import retention_maintenance
from app.transport.manager import InMemoryTransportManager
from tests import test_creator_vault_retention as vault, test_history_v2 as deltas
from tests.wait_support import TEST_WAIT_SECONDS, wait_for_test_state

pytestmark = [pytest.mark.asyncio, pytest.mark.ci_tier("integration")]


class FixturePipeline:
    def __init__(self):
        self.source = SimpleNamespace(account_revisions=lambda: [("first", 1), ("other", 1)])
        self.message_analysis = None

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
        with (startup_owner.listen(lambda: heard.append(owner.startup_readiness("other"))),
              monkeypatch.context() as fault):
            fault.setattr(owner, "_ensure_projection_storage", storage_failed)
            await owner.request_recovery("other", 1)
            await owner._recovery_task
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
        findings=findings, dependencies=None, message_analysis=None, scheduler=object(),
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


@pytest.mark.parametrize(("change", "state"), [
    (None, "ready"), ("error", "starting"), ("fence", "starting"), ("close", "unavailable"),
])
async def test_newer_states_win_over_the_saved_analysis_answer(monkeypatch, change, state):
    async with scheduler(monkeypatch) as owner:
        entered, release = Event(), Event()

        def answers(asked, account):
            assert (asked, account, thread_location()) == (owner, "first", "worker")
            entered.set()
            assert release.wait(2 * TEST_WAIT_SECONDS)
            if change == "error":
                raise OSError("fixture")
            return True

        monkeypatch.setattr(startup_state, "summary_answers", answers)
        assert await readiness(["first"]) == ["ready"]
        assert not entered.is_set()
        monkeypatch.setattr(owner, "_discovery_pending", True)
        question = asyncio.create_task(readiness(["first"]))
        try:
            assert await asyncio.to_thread(entered.wait, TEST_WAIT_SECONDS)
            if change == "fence":
                main.analytics_source.account_fenced = lambda account: account == "first"
            elif change == "close":
                assert not await owner.close(timeout=.1), "the question still runs"
            if change in ("fence", "close"):
                assert await asyncio.wait_for(question, TEST_WAIT_SECONDS) == [state], "the state waited for the answer"
        finally:
            release.set()
        assert await question == [state]


class Clock:
    """The running loop as the app sees it, with a time that only the test moves."""

    def __init__(self, monkeypatch):
        self.now, self.timers, self.loop = 1000, {}, asyncio.get_running_loop()
        self.call_soon_threadsafe = self.loop.call_soon_threadsafe
        view = SimpleNamespace(**dict(vars(asyncio), get_running_loop=lambda: self))
        monkeypatch.setattr(startup_state, "asyncio", view)

    def time(self):
        return self.now

    def call_later(self, delay, callback):
        key = object()
        self.timers[key] = self.now + delay, callback
        return SimpleNamespace(cancel=lambda: self.timers.pop(key, None))

    def advance(self, seconds):
        self.now += seconds
        for key, (due, callback) in tuple(self.timers.items()):
            if due <= self.now:
                del self.timers[key]
                callback()


@contextmanager
def followed(account="first", *, summary=True):
    """One listener of the startup state."""
    changed = asyncio.Event()

    async def heard():
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            while not (state := next_state()):
                await changed.wait()
                changed.clear()
            return state

    with main.app.state.startup_states.listen(account, changed.set, summary=summary) as next_state:
        yield SimpleNamespace(heard=heard, now=lambda: next_state(True))


async def test_a_yes_stands_until_its_time_ends_or_memory_rules_it_out(monkeypatch):
    answers, took, deletions, questions = True, 1 / 32, 0, []

    def ask(*_):
        questions.append(None)
        clock.now += took
        return answers

    async def heard():
        state = await page.heard()
        return state.findings, state.analytics, len(questions), [due - clock.now for due, _ in clock.timers.values()]

    async def asked(count):
        await wait_for_test_state(lambda: len(questions) == count and not states._accounts[clock, "first"].summary.question)
        return page.now().analytics, [due - clock.now for due, _ in clock.timers.values()]

    async with scheduler(monkeypatch) as owner:
        clock = Clock(monkeypatch)
        monkeypatch.setattr(owner, "_discovery_pending", True)
        # A listener doesn't hear of a state that is over before it looks. The test holds the answer that ends one.
        gate = Gate(ask)
        monkeypatch.setattr(startup_state, "summary_answers", gate)
        monkeypatch.setattr(main.canonical_store, "value", SimpleNamespace(
            database=SimpleNamespace(named_removals=lambda account: {"removals": deletions}, committing_deletion=None)))
        states = main.app.state.startup_states
        with followed() as page:
            assert page.now().analytics is None
            # A yes stands for fifty times as long as its question took.
            assert await heard() == ("ready", "ready", 1, [50 / 32])
            answers = False
            clock.advance(1)
            look_again()
            await asyncio.sleep(0)
            assert await asked(1) == ("ready", [50 / 32 - 1])
            clock.advance(50 / 32 - 1)
            # A no has no end of its own. Any change brings the next question.
            assert await heard() == ("ready", "starting", 2, [])
            look_again()
            assert await asked(3) == ("starting", [])
            answers, took = True, 1
            look_again()
            assert await heard() == ("ready", "ready", 4, [2])
            # A deletion ends the yes, even one that began and ended between two looks.
            deletions = 1
            gate.hold()
            look_again()
            # The saved report does not wait for the question about the Summary.
            state = await page.heard()
            assert (state.findings, state.analytics, state.removals) == ("ready", "starting", 1)
            gate.open.set()
            assert await heard() == ("ready", "ready", 5, [2])
            main.analytics_source.account_fenced = lambda account: True
            assert await heard() == ("starting", "starting", 5, [])
            gate.hold()
            main.analytics_source.account_fenced = lambda account: False
            state = await page.heard()
            assert (state.findings, state.analytics) == ("ready", "starting")
            gate.open.set()
            assert await heard() == ("ready", "ready", 6, [2])
            # The clock can show no time at all for a question. The next one still has to wait.
            took = 0
            clock.advance(2)
            assert await asked(7) == ("ready", [pytest.approx(.1)])
        assert not clock.timers and not states._accounts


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
        publication_reader=lambda known: connection.known.append(known and known["metrics"]) or connection.sampled() or dict(heads),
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
        connection.expire = lambda: retention.enforce("first", now=vault.NOW + timedelta(days=30))
        connection.finish = lambda: projection.catch_up("first")
        yield connection


async def test_a_yes_ends_without_another_change(monkeypatch):
    answers, asked = True, 0

    def ask(*_):
        nonlocal asked
        asked, clock.now = asked + 1, clock.now + 1
        return answers

    async with scheduler(monkeypatch) as owner:
        clock = Clock(monkeypatch)
        monkeypatch.setattr(owner, "_discovery_pending", True)
        monkeypatch.setattr(startup_state, "summary_answers", ask)
        async with watched(monkeypatch) as connection:
            assert await connection.sent() == ("ready", "ready", "ready", "1")
            for count in range(1, 4):
                await wait_for_test_state(lambda: asked == count and clock.timers)
                answers = count < 3
                # Only the end of the yes wakes the watcher here.
                clock.advance(2)
            assert await connection.sent() == ("ready", "ready", "starting", "1")
            assert asked == 4


async def test_a_publication_deadline_does_not_wait_for_the_end_of_a_yes(monkeypatch):
    def ask(*_):
        clock.now += 1
        return True

    async with scheduler(monkeypatch) as owner:
        clock = Clock(monkeypatch)
        monkeypatch.setattr(owner, "_discovery_pending", True)
        monkeypatch.setattr(startup_state, "summary_answers", ask)
        async with watched(monkeypatch) as connection:
            connection.state.publication_delay = .01
            assert await connection.sent() == ("ready", "ready", "ready", "1")
            # The clock stands still, so the yes from the first frame stands.
            connection.heads["metrics"] = "2"
            assert await connection.sent() == ("ready", "ready", "ready", "2")


@pytest.mark.parametrize("pending,removal", [(False, "delete"), (True, "expire")])
async def test_a_connection_sees_a_removal_that_ended_between_two_frames(monkeypatch, pending, removal):
    async with scheduler(monkeypatch) as owner:
        monkeypatch.setattr(owner, "_discovery_pending", pending)
        monkeypatch.setattr(startup_state, "summary_answers", lambda *_: True)
        async with watched(monkeypatch) as connection:
            assert await connection.sent() == ("ready", "ready", "ready", "1")
            connection.publish("2")
            assert await connection.sent() == ("ready", "ready", "ready", "2")
            # The watcher cannot run between these two calls.
            assert getattr(connection, removal)()
            connection.finish()
            if pending:
                # The saved report does not wait for the question about the Summary.
                assert await connection.sent() == ("ready", "ready", "starting", "2")
            assert await connection.sent() == ("ready", "ready", "ready", "2")
            assert connection.frames.empty()
            # The count is what tells the page of it.
            counts = [payload["startup"]["removals"] for payload in connection.payloads]
            assert counts == [0, 0, *[1] * (1 + pending)]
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


async def test_a_connection_hears_of_a_deletion_during_its_only_question(monkeypatch):
    running, most, asked = 0, 0, 0

    def answers(*_):
        nonlocal running, most, asked
        running, asked, clock.now = running + 1, asked + 1, clock.now + 1
        most = max(most, running)
        try:
            return gate()
        finally:
            running -= 1

    gate = Gate(lambda: True)
    async with scheduler(monkeypatch) as owner:
        clock = Clock(monkeypatch)
        monkeypatch.setattr(owner, "_discovery_pending", True)
        monkeypatch.setattr(startup_state, "summary_answers", answers)
        async with watched(monkeypatch) as connection:
            assert await connection.sent() == ("ready", "ready", "ready", "1")
            gate.hold()
            try:
                connection.delete()
                connection.finish()
                assert await connection.sent() == ("ready", "ready", "starting", "1")
                await gate.reached()
                connection.delete()
                assert await connection.sent() == ("starting", "ready", "starting", "1")
                connection.finish()
                assert await connection.sent() == ("ready", "ready", "starting", "1")
                assert asked == 2
            finally:
                gate.open.set()
            assert await connection.sent() == ("ready", "ready", "ready", "1")
            assert (most, asked) == (1, 3)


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
            HistoryAnalyticsSource(s.history), backend="sqlite", projections_path=s.path,
            canonical_path=canonical_path, activation=repositories.projection_activation,
            require_startup_validation=True)
    pipeline, s.scheduler, s.projections = owned.pipeline, owned.scheduler, owned.pipeline.projections
    pipeline._retention_clock = s.projections._retention_clock = lambda: s.clock.now
    # No periodic pass repairs what a step leaves behind.
    monkeypatch.setattr(s.scheduler, "reconciliation_interval", 0)
    s.build, s.check = Gate(pipeline.build_candidate), Gate(pipeline.prepare_questions, after=True)
    s.erasure = Gate(runtime.reconcile_findings_erasure)
    monkeypatch.setattr(pipeline, "build_candidate", s.build)
    monkeypatch.setattr(pipeline, "prepare_questions", s.check)
    monkeypatch.setattr(runtime, "reconcile_findings_erasure", s.erasure)

    inbox = SimpleNamespace(canonical_database=s.database, project_committed_state=AsyncMock())
    monkeypatch.setattr(bootstrap, "transport_manager", inbox)
    monkeypatch.setattr(creator_vault, "transport_manager", inbox)
    monkeypatch.setattr(bootstrap.bridge_store, "value", None)
    monkeypatch.setattr(main.app, "state", State(dict(
        analytics_scheduler=s.scheduler, startup_states=main.app.state.startup_states)))
    for store, values in ((bootstrap.analytics_source, dict(
            value=object(), failed=False, storage_state=s.projections.startup_readiness,
            needs_restart=None, account_fenced=s.database.deletion_fenced)),
            (bootstrap.canonical_store, dict(value=s.history, failed=False))):
        for name, value in values.items():
            monkeypatch.setattr(store, name, value)
    for module in (main, dependencies, insights):
        monkeypatch.setattr(module, "account_bound_to_session", lambda policy, requested: ACCOUNT)
    api = FastAPI()
    api.include_router(insights.router)
    api.dependency_overrides[activation.require_activated_runtime] = lambda: None
    api.dependency_overrides[dependencies.get_authenticated_account_session] = lambda: SimpleNamespace()

    async def rebuild():
        await runtime.request_projection_rebuild(ACCOUNT)

    async def commit(*changes, rebuilds=True):
        for change in changes:
            s.sequence += 1
            result = await asyncio.to_thread(s.history.commit_delta, stream, deltas.delta(s.sequence, change))
            assert result.status == "accepted"
        if rebuilds:
            # The ingest handler requests this after each committed batch.
            await rebuild()

    async def observe(step, expected):
        [state] = await readiness([ACCOUNT])
        reply = await client.get("/api/v1/insights/full")
        assert (state, reply.status_code == 200) == (expected, expected == "ready"), step

    async def settled():
        while busy := [task for task in (s.scheduler._recovery_task, *s.scheduler._workers)
                       if task is not None and not task.done()]:
            await asyncio.gather(*busy)

    async def rebuilt(step):
        await settled()
        await observe(f"{step}, rebuilt", "ready")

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

    s.rebuild, s.commit, s.observe, s.settled, s.rebuilt, s.held = rebuild, commit, observe, settled, rebuilt, held
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://served") as client:
            await commit(*({"type": "chat.upsert", "chat": deltas.chat(chat)} for chat in ("chat-a", "chat-b")),
                         *(message(*fields) for fields in (("a1", "chat-a", 20), ("a2", "chat-a", 2),
                             ("a3", "chat-a", 2), ("b0", "chat-b", 15), ("b1", "chat-b", 2))), rebuilds=False)
            await runtime.start_default_analytics_runtime()
            await settled()
            yield s
    finally:
        for gate in (s.build, s.check, s.erasure):
            gate.open.set()
        assert await runtime.shutdown_default_analytics_runtime(timeout=TEST_WAIT_SECONDS)
        with runtime._RUNTIME_LOCK:
            runtime._DEFAULT_CONFIGURATION = previous


def message(message_id, chat, days, **fields):
    sent = NOW - timedelta(days=days, minutes=int(message_id[1:]))
    return {"type": "message.upsert", "message": {
        **deltas.raw_message(message_id, chat, sent_at=sent.strftime("%Y-%m-%dT%H:%M:%SZ")), **fields}}


def replace_store(s, tmp_path):
    current = s.projections.database
    current.release_wal_anchor()
    replacement_path = tmp_path / "replacement.sqlite3"
    replacement = ProjectionsDatabase(replacement_path)
    for database in (current, replacement):
        with database.read() as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert database.open_connection_count(database.path) == 0
    for path in (s.path, replacement_path):
        for suffix in ("-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
    os.replace(replacement_path, s.path)


async def test_ready_means_the_summary_answers_through_every_change(tmp_path, monkeypatch):
    async with served(tmp_path, monkeypatch) as s:
        await s.observe("saved", "ready")
        async with s.held(s.build, lambda: s.commit(message("a4", "chat-a", 1))):
            await s.observe("append, rebuild held", "ready")
            # An edit makes the read check every changed chat, and the saved analysis has no messages of a new one.
            await s.commit({"type": "chat.upsert", "chat": deltas.chat("chat-d")}, message("d1", "chat-d", 1),
                           message("a2", "chat-a", 2, event_kind={
                               "context": {"conversation_id": "chat-a", "account_id": ACCOUNT}}))
            await s.observe("new chat and edit, rebuild held", "starting")
        await s.rebuilt("new chat and edit")
        async with s.held(s.check, s.scheduler.reconcile_once):
            await s.observe("periodic check held", "ready")
        await s.observe("periodic check ended", "ready")

        async with s.held(s.build, lambda: s.commit(
                {"type": "message.delete", "message_id": "a3", "chat_id": "chat-a"})):
            await s.observe("message deleted on the platform, rebuild held", "starting")
        await s.rebuilt("message deleted on the platform")

        async def removed(step, start):
            s.build.hold()
            async with s.held(s.erasure, start):
                await s.observe(f"{step}, erasure held", "starting")
            # The removal requests the rebuild itself.
            await s.build.reached()
            await s.observe(f"{step}, rebuild held", "starting")
            s.build.open.set()
            await s.rebuilt(step)

        async def delete():
            await asyncio.to_thread(s.retention.delete_message, ACCOUNT, "b1")
            with monkeypatch.context() as busy:
                # The response waits for no scheduler worker.
                busy.setattr(s.scheduler, "canonical_revision", AsyncMock(side_effect=ProjectionBackpressure()))
                await creator_vault._finish_deletion(ACCOUNT, None, ManagedDeletionOperations(s.database))

        await removed("own deletion", delete)
        monkeypatch.setattr(retention_maintenance, "utc_now", lambda: s.clock.now)
        monkeypatch.setattr(retention_maintenance, "_default_recovery_roots", lambda: ())
        monkeypatch.setattr(retention_maintenance, "DEFAULT_MAINTENANCE_INTERVAL_SECONDS", .05)
        monkeypatch.setattr(bootstrap.bridge_store, "failed", True)
        stopped = asyncio.Event()
        # The message a1 passes the working limit of 30 days.
        s.clock.now = NOW + timedelta(days=11)
        try:
            await removed("expiry", lambda: retention_maintenance.start_default_retention_maintenance(
                startup_cancel=stopped.is_set))
        finally:
            stopped.set()
            assert await retention_maintenance.shutdown_default_retention_maintenance()

        transaction = s.database.transaction
        with monkeypatch.context() as fault:
            @contextmanager
            def rolled_back():
                with transaction() as connection:
                    yield connection
                    fault.setattr(s.database, "read_snapshot", Mock(side_effect=SQLiteConfigurationError("synthetic")))
                    raise RuntimeError("synthetic rollback")

            fault.setattr(s.database, "transaction", rolled_back)
            with pytest.raises(RuntimeError, match="synthetic rollback"):
                s.retention.delete_message(ACCOUNT, "a4")
        await s.observe("deletion rolled back, outcome unread", "starting")
        s.retention.enforce(ACCOUNT)
        async with s.held(s.build, lambda: s.commit(message("a5", "chat-a", 1))):
            await s.observe("fence cleared, append held", "ready")
        await s.rebuilt("append after the rollback")

        async with s.held(s.check, s.scheduler.reconcile_once):
            s.projections._mark_failed(s.projections._store, None, quarantine=False)
            await s.rebuild()
            await s.settled()
            await s.observe("storage reopened during an older check", "ready")
        await s.observe("older check ended", "ready")
        s.projections._mark_failed(s.projections._store, None, quarantine=False)
        with s.projections.lifecycle_store():
            pass
        await s.rebuild()
        await s.settled()
        replace_store(s, tmp_path)
        async with s.held(s.build, lambda: s.scheduler.request_recovery("other", 1)):
            await s.observe("store replaced, other account's rebuild held", "starting")
        await s.settled()
        # The first rebuild can fail on the replaced file, and the periodic check requests another.
        await s.rebuild()
        await s.settled()
        await s.rebuild()
        await s.rebuilt("replaced store")

        s.build.fail = RuntimeError("synthetic build failure")
        await s.commit(message("a6", "chat-a", 1))
        await s.settled()
        await s.observe("append, build failed", "ready")
        await s.commit({"type": "message.delete", "message_id": "a2", "chat_id": "chat-a"})
        await s.settled()
        await s.observe("message deleted, build failed", "unavailable")
        s.build.fail = None
        async with s.held(s.build, s.rebuild):
            await s.observe("rebuild after the failure held", "starting")
        await s.rebuilt("failure")

        # The message b0 passes the analysis limit of 90 days.
        s.clock.now = NOW + timedelta(days=76)
        async with s.held(s.build, s.scheduler.reconcile_once):
            await s.observe("analysis limit passed, rebuild held", "starting")
        await s.rebuilt("analysis limit passed")


async def test_the_saved_report_waits_for_its_removals_and_not_for_the_rebuild(tmp_path, monkeypatch):
    async with served(tmp_path, monkeypatch) as s, connected(s.database, ACCOUNT) as connection:
        away, back = ("starting", "starting", "starting", None), ("starting", "ready", "starting", "1")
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
        s.build.hold()
        async with s.held(s.erasure, delete):
            assert await connection.sent() == away
            # Another removal in the same conversation is told too.
            for message_id in ("b0", "a1"):
                await remove(message_id)
                assert await connection.sent() == away
        await finish()
        assert await connection.sent() == back
        assert connection.removed == [{}, {"chat-b": 1}, {"chat-b": 2}, {"chat-b": 2, "chat-a": 3}, {"chat-b": 2, "chat-a": 3}]
        await s.build.reached()
        s.build.open.set()
        assert await connection.sent() == ready

        # A removal on the platform needs no fence, and its conversation is known as well.
        async with s.held(s.build, lambda: s.commit(message("a4", "chat-a", 1))):
            target = "a3"
            await s.commit({"type": "message.delete", "message_id": "a3", "chat_id": "chat-a"})
            assert await connection.sent() == back
        assert await connection.sent() == ready
        assert connection.removed[-2:] == [{"chat-a": 4}, {}]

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


async def test_an_edit_with_a_new_chat_ends_a_yes_that_stands(tmp_path, monkeypatch):
    async with served(tmp_path, monkeypatch) as s:
        clock, asked, answers = Clock(monkeypatch), 0, startup_state.summary_answers

        def ask(*args):
            nonlocal asked
            answer = answers(*args)
            asked, clock.now = asked + 1, clock.now + 1
            return answer

        monkeypatch.setattr(startup_state, "summary_answers", ask)
        async with connected(s.database, ACCOUNT) as connection:
            assert await connection.sent() == ("starting", "ready", "ready", "1")
            async with s.held(s.build, lambda: s.commit(message("a4", "chat-a", 1))):
                await wait_for_test_state(lambda: asked == 1 and clock.timers)
                await s.commit({"type": "chat.upsert", "chat": deltas.chat("chat-d")}, message("d1", "chat-d", 1),
                               message("a2", "chat-a", 2, event_kind={
                                   "context": {"conversation_id": "chat-a", "account_id": ACCOUNT}}))
                assert connection.frames.empty() and asked == 1
                clock.advance(2)
                assert await connection.sent() == ("starting", "ready", "starting", "1")
                # The Summary said no. A question that failed would be asked again.
                assert not clock.timers
            assert await connection.sent() == ("starting", "ready", "ready", "1")


@pytest.mark.parametrize("change", ["publication", "removal", "edit"])
async def test_what_can_make_the_summary_answer_again_brings_the_next_question(tmp_path, monkeypatch, change):
    """A no stands until something changes. The clock stands still here, and memory never says ready."""
    async with served(tmp_path, monkeypatch) as s:
        clock, asked, answer = Clock(monkeypatch), [], False
        monkeypatch.setattr(startup_state, "summary_answers", lambda *_: asked.append(answer) or answer)
        monkeypatch.setattr(s.scheduler, "startup_readiness", lambda account: "starting")
        with followed(ACCOUNT) as page:
            assert [(await page.heard()).analytics for _ in range(2)] == [None, "starting"]
            async with s.held(s.build, lambda: s.commit(message("a4", "chat-a", 1))):
                summary = main.app.state.startup_states._accounts[clock, ACCOUNT].summary
                await wait_for_test_state(lambda: not (s.scheduler._recovery_task or summary.question or summary.due))
                assert not (clock.timers or any(asked)) and page.now().analytics == "starting"
                answer = True
                if change == "publication":
                    s.build.open.set()
                elif change == "removal":
                    await s.commit({"type": "message.delete", "message_id": "a3", "chat_id": "chat-a"}, rebuilds=False)
                else:
                    await s.commit(message("a2", "chat-a", 2, event_kind={
                        "context": {"conversation_id": "chat-a", "account_id": ACCOUNT}}))
                async with asyncio.timeout(TEST_WAIT_SECONDS):
                    while (await page.heard()).analytics != "ready":
                        pass


async def test_a_failed_inbox_replay_does_not_hold_the_analysis_state(tmp_path, monkeypatch):
    async with served(tmp_path, monkeypatch) as s, connected(s.database, ACCOUNT) as connection:
        inbox = InMemoryTransportManager(s.repositories)
        assert await connection.sent() == ("starting", "ready", "ready", "1")
        async with s.held(s.build, lambda: s.commit(message("a4", "chat-a", 1))):
            await s.commit({"type": "message.delete", "message_id": "a3", "chat_id": "chat-a"})
            assert await connection.sent() == ("starting", "ready", "starting", "1")
            with monkeypatch.context() as fault:
                fault.setattr(inbox.projection, "catch_up", Mock(side_effect=OSError("synthetic")))
                with pytest.raises(OSError, match="synthetic"):
                    await inbox.project_committed_state(ACCOUNT)
        assert await connection.sent() == ("starting", "ready", "ready", "1")
        await s.rebuilt("message deleted, inbox replay failed")
        # A retention pass that removes nothing is no deletion.
        s.retention.enforce(ACCOUNT)
        assert s.database.projection_deletion_fenced(ACCOUNT)
        connection.publish("2")
        assert await connection.sent() == ("starting", "ready", "ready", "2")
        # Another deletion is one, although the first still waits for its replay.
        await s.commit({"type": "message.delete", "message_id": "a4", "chat_id": "chat-a"})
        await connection.sent()
        assert [payload["startup"]["removals"] for payload in connection.payloads[-2:]] == [1, 2]


async def test_closing_waits_for_a_question_that_was_given_up(tmp_path, monkeypatch):
    async with served(tmp_path, monkeypatch) as s:
        events, gate = [], Gate(startup_state.summary_answers)
        close_storage = s.scheduler.pipeline.close_projection_storage

        def ask(*args):
            try:
                return gate(*args)
            finally:
                events.append("question ended")

        def closed():
            events.append("storage closed")
            close_storage()

        monkeypatch.setattr(startup_state, "summary_answers", ask)
        monkeypatch.setattr(s.scheduler.pipeline, "close_projection_storage", closed)
        monkeypatch.setattr(s.scheduler, "_discovery_pending", True)
        gate.hold()
        question = asyncio.create_task(readiness([ACCOUNT]))
        try:
            await gate.reached()
            # The question leaves every request slot free.
            together = Barrier(s.scheduler.worker_count)
            await asyncio.gather(*(s.scheduler.run_read(lambda: together.wait(TEST_WAIT_SECONDS))
                                   for _ in range(s.scheduler.worker_count)))
            closing = asyncio.create_task(s.scheduler.close(timeout=.2))
            assert await asyncio.wait_for(question, TEST_WAIT_SECONDS) == ["unavailable"], (
                "the state waited for the answer")
            assert not await closing
            assert events == []
            with pytest.raises(ProjectionCoordinatorClosed):
                s.scheduler.check_state(bool)
        finally:
            gate.open.set()
        assert await s.scheduler.close()
        assert events == ["question ended", "storage closed"]


async def test_a_deletion_is_acknowledged_while_its_rebuild_request_stalls(tmp_path, monkeypatch):
    async with served(tmp_path, monkeypatch) as s:
        stalled = asyncio.Event()

        async def stall(*args, **kwargs):
            await stalled.wait()

        monkeypatch.setattr(runtime, "request_projection_rebuild", stall)
        await asyncio.to_thread(s.retention.delete_message, ACCOUNT, "b1")
        assert s.database.deletion_fenced(ACCOUNT)
        try:
            await asyncio.wait_for(creator_vault._finish_deletion(
                ACCOUNT, None, ManagedDeletionOperations(s.database)), TEST_WAIT_SECONDS)
            assert not s.database.deletion_fenced(ACCOUNT)
        finally:
            stalled.set()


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


# Pending work beside a current inbox is the replay of expired messages, which the readers leave out.
@pytest.mark.parametrize("pending", [[], ["first"]])
async def test_an_inbox_that_is_current_names_no_update(monkeypatch, pending):
    seen = []
    monkeypatch.setattr(main, "startup_step", lambda *step: seen.append(step) or main.nullcontext())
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
    projection = SimpleNamespace(pending_accounts=lambda: pending, state=lambda account: {"status": "current"})
    inbox = SimpleNamespace(projection=projection, start=AsyncMock())
    monkeypatch.setattr(main, "new_transport", lambda repositories: inbox)
    monkeypatch.setattr(main, "_start_durable_analytics", AsyncMock())
    await main._start_durable_history(Event())
    assert main.bridge_store.value is inbox
    assert seen == []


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
