"""FastAPI application for ingestion, analytics, Agent, and Bridge traffic."""

import logging
import asyncio
import os
import time
from contextlib import nullcontext
from functools import lru_cache, partial
from importlib import import_module
from threading import Event
from typing import Literal

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.analytics.errors import ProjectionBackpressure, ProjectionCoordinatorClosed
from app.api.activation import require_activated_runtime
from app.api.dependencies import account_bound_to_session, get_authenticated_account_session
from app.api.endpoints import (
    capability_license,
    companion_pairing,
    creator_vault,
    frontend,
    history,
    insights,
    nlp_dependencies,
    paid_insights,
    saved_data,
    text_analysis_execution,
    text_analysis_preview,
    text_analysis_client,
    text_analysis_reissue,
    text_analysis_native_acquisition,
    transport_ws,
    webauthn,
)
from app.bootstrap import (
    StartupStoreState, StoreUnavailable, analytics_source, bridge_store, canonical_store,
    history_source as checked_history_source, new_transport, transport_manager,
)
from app.core.broadcast import broadcast
from app.core.config import settings
from app.core.customer_release import resolve_hosted_api_origin
from app.core.readiness import (
    STORES, listeners as readiness_listeners, readiness_changed, startup_step, startup_steps,
)
from app.core.resource_paths import resource_path
from app.persistence.auth import InstallationKeyReference, SQLiteAuthenticationStore
from app.persistence.history import ProjectionReplayPending
from app.security.activation_gate import (
    evaluate_runtime_activation,
    record_activation,
)
from app.security.capability_license_composition import (
    durable_capability_license_delivery,
)
from app.security.capability_license_redemption import (
    durable_capability_license_opaque_redemption,
)
from app.security.runtime_policy import RuntimePolicy
from app.security.grant_refresh import (
    GrantRefreshLifecycle,
    configured_grant_refresh,
    renewal_runs,
)
from app.security.installation_key import (
    InstallationKeyAuthority,
    InstallationKeyUnavailable,
    WindowsCNGInstallationKeyProvider,
)
from app.services.insights_service import summary_answers
from app.transport.companion_origin import CompanionOriginBoundary

logger = logging.getLogger(__name__)

_installation_key_authority: InstallationKeyAuthority | None = None
_installation_key_reference: InstallationKeyReference | None = None
_grant_refresh: GrantRefreshLifecycle | None = None


def _analytics_runtime():
    from app.analytics import runtime

    return runtime


def __getattr__(name: str):
    if name == "analytics_runtime":
        return _analytics_runtime()
    if name == "history_source":
        return checked_history_source()
    raise AttributeError(name)


@lru_cache(maxsize=1)
def _capability_license_store() -> SQLiteAuthenticationStore:
    return SQLiteAuthenticationStore(settings.auth_database_path)


def configure_capability_license_delivery() -> None:
    """Wire shipping CapabilityLicense delivery and opaque redemption actions."""

    hosted_origin = resolve_hosted_api_origin()
    capability_license.configure_capability_license_delivery(
        durable_capability_license_delivery(
            _capability_license_store,
            hosted_origin=hosted_origin,
        )
    )
    capability_license.configure_capability_license_redemption(
        durable_capability_license_opaque_redemption(
            _capability_license_store,
            hosted_origin=hosted_origin,
        )
    )


def start_grant_refresh() -> None:
    """Renew verified installation grants without delaying local startup."""
    global _grant_refresh
    if _grant_refresh is not None or not renewal_runs(settings):
        return
    from app.provisioning.claim_submission import (
        hosted_transport,
        installation_proof_authority,
    )

    @lru_cache(maxsize=1)
    def open_store():
        return SQLiteAuthenticationStore(settings.auth_database_path)

    _grant_refresh = configured_grant_refresh(
        open_store,
        hosted_origin=resolve_hosted_api_origin(),
        transport_factory=hosted_transport,
        proof_authority_factory=installation_proof_authority,
    )
    _grant_refresh.start()


_findings_configuration = None
_UNSET_FINDINGS = object()
_dependency_configuration = None


def prepare_optional_analytics():
    global _dependency_configuration, _findings_configuration
    try:
        from app.services.nlp_setup import preparation_configuration
        _dependency_configuration = preparation_configuration(_capability_license_store, settings.auth_database_path.parent)
        if _dependency_configuration is not None and settings.canonical_persistence_backend != "sqlite":
            _dependency_configuration = None
            logger.warning("nlp_dependency_event reason_code=projection_configuration_unavailable")
        if _dependency_configuration is not None:
            from app.core.optional_execution import installed_execution_release
            release = installed_execution_release()
            if release is not None:
                from app.services.installed_findings_configuration import installed_findings_configuration
                _findings_configuration = installed_findings_configuration(
                    _capability_license_store(), _dependency_configuration, release
                )
                _dependency_configuration = None
    except Exception:
        logger.warning("nlp_dependency_event reason_code=release_configuration_unavailable")


def _open_conversations(creator_account_id: str) -> tuple[str, ...]:
    manager = bridge_store.value
    return () if manager is None else manager.open_conversations(creator_account_id)


def configure_analytics_runtime(*, findings=_UNSET_FINDINGS):
    """Build the analytics runtime from application-owned resources."""

    global _findings_configuration
    requested_findings = _findings_configuration if findings is _UNSET_FINDINGS else findings
    source = checked_history_source()
    from app.persistence.projection_activation import SQLiteProjectionActivationRepository
    activation = (
        transport_manager.projection_activation if settings.canonical_persistence_backend == "memory"
        else SQLiteProjectionActivationRepository(source.history.database)
    )

    configured = _analytics_runtime().configure_default_analytics_runtime(
        source,
        backend=settings.canonical_persistence_backend,
        projections_path=settings.analytics_projection_database_path,
        canonical_path=settings.canonical_database_path,
        canonical_database=source.history.database,
        activation=activation,
        findings=requested_findings,
        dependencies=_dependency_configuration,
        require_startup_validation=settings.canonical_persistence_backend == "sqlite",
        open_conversations=_open_conversations,
        post_commit_rebuild_enabled=(
            settings.canonical_persistence_backend == "sqlite"
        ),
    )
    _findings_configuration = requested_findings
    return configured


# The disposable application also serves isolated in-process callers.
if settings.canonical_persistence_backend == "memory":
    prepare_optional_analytics()
    configure_analytics_runtime()
configure_capability_license_delivery()


def initialize_installation_key() -> InstallationKeyReference:
    """Load or create the TPM-backed installation key."""
    global _installation_key_authority, _installation_key_reference
    store = SQLiteAuthenticationStore(settings.auth_database_path)
    if settings.environment.lower() == "test":
        active = store.installation_key_reference()
        if active is not None:
            _installation_key_authority = None
            _installation_key_reference = active
            return active
    authority = InstallationKeyAuthority(
        store, WindowsCNGInstallationKeyProvider()
    )
    reference = authority.ensure_ready()
    _installation_key_authority = authority
    _installation_key_reference = reference
    return reference


def activate_runtime() -> None:
    """Ready the installation key, then evaluate the activation conditions.

    An installation whose key provider is unavailable still starts and serves
    the bounded loopback provisioning surface without activating. An
    installation-key policy refusal stops startup.
    """
    if settings.websocket_auth_mode == "local_session":
        try:
            initialize_installation_key()
        except InstallationKeyUnavailable:
            logger.warning(
                "activation_event reason_code=installation_key_unavailable"
            )
    decision = record_activation(evaluate_runtime_activation())
    if decision.production and not decision.activated:
        logger.warning(
            "activation_event reason_code=runtime_activation_refused conditions=%s",
            ",".join(decision.refused_conditions),
        )

# -------------------------------------------------
# FastAPI application metadata from settings
# -------------------------------------------------
app = FastAPI(
    title=settings.app_name,
    description="Ingest, enrich, and analyze OnlyFans creator–fan conversations",
    version=settings.version,
)


@app.exception_handler(StoreUnavailable)
@app.exception_handler(ProjectionReplayPending)
async def unavailable_store(request: Request, error: StoreUnavailable | ProjectionReplayPending):
    detail = error.detail if isinstance(error, StoreUnavailable) else "starting"
    return JSONResponse({"detail": detail}, status_code=503,
                        headers={"Cache-Control": "no-store"})


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, error: StarletteHTTPException):
    response = await http_exception_handler(request, error)
    if request.url.path == "/api/v1/startup/readiness":
        response.headers["Cache-Control"] = "no-store"
    return response

# -------------------------------------------------
# CORS for frontend + extension
# Loose in dev, configurable via settings/environment
# -------------------------------------------------
allowed_origins = [settings.bridge_origin]
if settings.websocket_auth_mode == "development_stub":
    allowed_origins.extend(
        [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
        ]
    )

# Add extension origin if extension_id is set
if settings.extension_id:
    allowed_origins.append(f"chrome-extension://{settings.extension_id}")

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(CompanionOriginBoundary)

# -------------------------------------------------
# Static file mount (Vite build output in app/static/dist)
# -------------------------------------------------
app.mount("/static", StaticFiles(directory=resource_path("app/static")), name="static")

# -------------------------------------------------
# Router Registration
# -------------------------------------------------
app.include_router(transport_ws.router, tags=["Transport"])
app.include_router(history.router)
app.include_router(insights.router)
app.include_router(nlp_dependencies.router)
app.include_router(text_analysis_execution.router)
app.include_router(text_analysis_preview.router)
app.include_router(paid_insights.router)
app.include_router(text_analysis_client.router)
app.include_router(text_analysis_reissue.router)
app.include_router(text_analysis_native_acquisition.router)
app.include_router(webauthn.router)
app.include_router(creator_vault.router)
app.include_router(saved_data.router)
app.include_router(companion_pairing.router)
app.include_router(capability_license.router)

if os.environ.get("LOCAL_PROVISIONING_HANDOFF_TOKEN") is not None:
    from app.api.endpoints.desktop_onboarding import configure_desktop_setup

    configure_desktop_setup(app, launcher_token=os.environ["LOCAL_PROVISIONING_HANDOFF_TOKEN"], grant_refresh=lambda: _grant_refresh)

# -------------------------------------------------
# Startup & Shutdown events — manage Broadcast lifecycle
# -------------------------------------------------
async def start_optional_dependencies():
    from app.services.nlp_dependencies import dependency_service
    dependencies = dependency_service()
    if dependencies is not None and _dependency_configuration is None:
        try:
            await asyncio.to_thread(dependencies.start)
        except Exception:
            dependencies.disable()
            logger.warning('nlp_dependency_event reason_code=startup_unavailable')


# The step a file's check is reported as, and the stores that wait for it.
_CHECK_STEPS = {
    "canonical.sqlite3": ("messages_check", STORES),
    "projections.sqlite3": ("inbox_check", ("inbox",)),
    "analytics-projections.sqlite3": ("analytics_check", ("findings", "analytics")),
}


async def _check_retained_store(name: str):
    checks = getattr(app.state, "retained_history_checks", {})
    check = checks.get(name)
    if check is not None:
        step, stores = _CHECK_STEPS[name]
        with startup_step(step, *stores):
            await asyncio.to_thread(check)


def _signing_parameter_owner():
    import app.services.signing_parameters as owner

    return owner


async def _start_signing_parameter_service():
    try:
        owner = await asyncio.to_thread(_signing_parameter_owner)
        await owner.start_signing_parameters(_capability_license_store)
        return owner
    except Exception:
        logger.error("startup_store_event store=signing_parameters status=error")


async def _start_durable_analytics(cancel: Event, storage_ready: asyncio.Event, first_sweep):
    from app.analytics.errors import ProjectionStorageUnavailable
    from app.persistence import sqlite_api
    from app.persistence.database import SQLiteConfigurationError

    if analytics_source.failed:
        return
    try:
        while not cancel.is_set():
            try:
                await _check_retained_store("analytics-projections.sqlite3")
                break
            except (OSError, sqlite_api.OperationalError, SQLiteConfigurationError):
                await asyncio.sleep(.2)
        else:
            return
        owner = await asyncio.to_thread(_analytics_runtime)
        await asyncio.to_thread(prepare_optional_analytics)
        await start_optional_dependencies()
        runtime = configure_analytics_runtime()
        projections = runtime.pipeline.projections

        def storage_state():
            state = projections.startup_readiness()
            if state == "ready":
                state = first_sweep.state
            if state != "ready" or owner.startup_services_bound(runtime):
                return state
            return "unavailable" if services_failed() else "starting"

        def services_failed():
            services = (runtime.dependencies, runtime.findings)
            return any(service is not None and not service.bound and service.failure for service in services)

        analytics_source.storage_state = storage_state
        analytics_source.needs_restart = lambda: projections.initial_validation_failed or services_failed()
        app.state.report_clock = lambda: runtime.questions.report_clock()
        app.state.analytics_scheduler = runtime.scheduler
        while not cancel.is_set():
            try:
                await asyncio.to_thread(projections.ensure_ready)
                storage_ready.set()
                if runtime.message_analysis is not None:
                    # A pending deletion waits for the removal of its rows, not for the sweep.
                    runtime.message_analysis.start(analyze=False)
                # Analytics reads every message, so what was due at the start is removed first.
                while first_sweep.state != "ready":
                    if cancel.is_set():
                        return
                    await asyncio.sleep(.05)
                await owner.start_default_analytics_runtime(defer_rebuild=True)
                break
            except ProjectionStorageUnavailable:
                if projections.initial_validation_failed:
                    raise
                await asyncio.sleep(.2)
        if not cancel.is_set():
            analytics_source.value = canonical_store.require()
    except Exception:
        analytics_source.failed = True
        logger.error("startup_store_event store=analytics status=error")


async def _start_durable_history(cancel: Event, *, analytics_after_bridge: bool | None = None):
    from app.core.lifecycle_receipts import startup_span
    from app.persistence.deletion_operations import ManagedDeletionOperations
    from app.persistence.history import ProjectionRepository
    from app.persistence.migrations import startup_migration_supervision
    from app.services.retention_maintenance import FirstSweep, start_default_retention_maintenance
    storage_ready, first_sweep = asyncio.Event(), FirstSweep()

    async def open_bridge():
        with startup_span("startup.bridge_checks"):
            await _check_retained_store("projections.sqlite3")
            return await asyncio.to_thread(ProjectionRepository.open_database, settings.projection_database_path)

    checks = getattr(app.state, "retained_history_checks", {})
    retained = tuple(settings.auth_database_path.parent / name for name in checks)
    with startup_migration_supervision(cancel.is_set, retained_history=retained):
        bridge_open = asyncio.create_task(open_bridge(), name="bridge-store-checks")
        try:
            with startup_span("startup.canonical_gate"):
                await _check_retained_store("canonical.sqlite3")
                factory = await asyncio.to_thread(import_module, "app.persistence.factory")
                history = await asyncio.to_thread(factory.open_canonical_history, settings.canonical_database_path)
                with startup_span("startup.retention"):
                    deletions = ManagedDeletionOperations(history.database)
                    accounts = await asyncio.to_thread(deletions.fenced_accounts)
                    await asyncio.to_thread(history.database.track_deletion_fences, accounts)
                    analytics_source.account_fenced = history.database.deletion_fenced
                    bridge_store.account_fenced = history.database.projection_deletion_fenced
                if cancel.is_set():
                    await asyncio.gather(bridge_open, return_exceptions=True)
                    return
                canonical_store.value = history
            await start_default_retention_maintenance(
                startup_cancel=cancel.is_set,
                first_sweep=first_sweep,
                deletion_ready=lambda: storage_ready.is_set() and (bridge_store.value is not None or bridge_store.failed),
            )
            if analytics_after_bridge is None:
                pending = await asyncio.to_thread(deletions.pending_accounts)
                analytics_after_bridge = bool(pending) or "analytics-projections.sqlite3" in checks
        except Exception:
            canonical_store.failed = canonical_store.value is None
            bridge_store.failed = analytics_source.failed = True
            logger.error("startup_store_event store=%s status=error",
                         "canonical" if canonical_store.failed else "dependent")
            await asyncio.gather(bridge_open, return_exceptions=True)
            return

        analytics = (None if analytics_after_bridge else
                     asyncio.create_task(_start_durable_analytics(cancel, storage_ready, first_sweep), name="analytics-startup"))
        try:
            with startup_span("startup.bridge_gate"):
                verified_database = await bridge_open
                if cancel.is_set():
                    return
                repositories = factory.open_bridge_repositories(
                    history, settings.projection_database_path, verified_database=verified_database,
                )
                manager = new_transport(repositories)
                manager.browser_task_advertised = transport_manager.browser_task_advertised
                app.state.history_transport = manager
                def accounts_behind():
                    # An inbox that only waits for the replay of a sweep is current.
                    projection = manager.projection
                    return [account for account in projection.pending_accounts()
                            if projection.state(account)["status"] != "current"]

                behind = await asyncio.to_thread(accounts_behind)
                with startup_step("inbox_update", "inbox") if behind else nullcontext():
                    for account in behind:
                        if cancel.is_set():
                            return
                        await manager.project_committed_state(account)
                await manager.start()
                if not cancel.is_set():
                    bridge_store.value = manager
        except Exception:
            bridge_store.failed = True
            logger.error("startup_store_event store=bridge status=error")
        finally:
            if analytics is not None:
                await analytics
            elif not cancel.is_set():
                await _start_durable_analytics(cancel, storage_ready, first_sweep)


@app.on_event("startup")
async def startup_event():
    app.state.runtime_shutdown_drained = False
    from app.core.lifecycle_receipts import start
    start()
    disposable = settings.canonical_persistence_backend == "memory"
    if disposable:
        await start_optional_dependencies()
    activate_runtime()
    await broadcast.connect()
    if disposable:
        from app.persistence.deletion_operations import ManagedDeletionOperations

        database = transport_manager.canonical_database
        accounts = await asyncio.to_thread(ManagedDeletionOperations(database).fenced_accounts)
        await asyncio.to_thread(database.track_deletion_fences, accounts)
        analytics_source.account_fenced = database.deletion_fenced
        bridge_store.account_fenced = database.projection_deletion_fenced
        await transport_manager.start()
    else:
        for gate in (canonical_store, bridge_store):
            gate.value, gate.failed = None, False
        analytics_source.value = None
        analytics_source.storage_state = None
        analytics_source.account_fenced = None
        app.state.analytics_scheduler = None
        app.state.report_clock = None
        bridge_store.account_fenced = None
        app.state.history_transport = None
        app.state.history_cancel = Event()
        app.state.history_startup = asyncio.create_task(
            _start_durable_history(app.state.history_cancel), name="history-startup",
        )
    start_grant_refresh()
    app.state.signing_parameters_startup = asyncio.create_task(
        _start_signing_parameter_service(), name="signing-parameter-startup",
    )
    if disposable:
        await app.state.signing_parameters_startup
    if hasattr(app.state, "desktop_coordinator"):
        app.state.desktop_coordinator.start()
    saved_data.start_account_passkey_withdrawals(app)
    if not disposable:
        return
    # Use resources created for this application lifecycle.
    configure_analytics_runtime()
    from app.services.retention_maintenance import start_default_retention_maintenance

    await start_default_retention_maintenance()
    # Recover every canonical account's analytics projection in the
    # background; readiness must not wait on this potentially slow replay.
    _analytics_runtime().launch_default_analytics_runtime()

@app.on_event("shutdown")
async def shutdown_event():
    global _grant_refresh
    app.state.runtime_shutdown_drained = False
    disposable = settings.canonical_persistence_backend == "memory"
    if not disposable:
        startup = app.state.history_startup
        app.state.history_cancel.set()
        done, _ = await asyncio.wait((startup,), timeout=5)
        if not done:
            logger.warning("startup_store_event status=shutdown_timeout")
            return
    from app.services.retention_maintenance import (
        shutdown_default_retention_maintenance,
    )

    if not await shutdown_default_retention_maintenance():
        logger.warning("retention_maintenance_event reason_code=shutdown_drain_timeout")
        return
    started = time.monotonic()

    def remaining():
        return max(0, 5.0 - (time.monotonic() - started))

    drained = await _analytics_runtime().shutdown_default_analytics_runtime(timeout=remaining())
    from app.services.nlp_dependencies import dependency_service
    dependencies = dependency_service()
    dependency_drained = dependencies is None
    if _dependency_configuration is not None:
        dependency_drained = drained and dependencies is None
    elif dependencies is not None and drained:
        try:
            dependency_drained = await asyncio.to_thread(dependencies.close, remaining())
        except Exception:
            logger.warning('nlp_dependency_event reason_code=shutdown_drain_failed')
    signing_startup = getattr(app.state, "signing_parameters_startup", None)
    signing_drained = True
    if signing_startup is not None:
        done, _ = await asyncio.wait((signing_startup,), timeout=remaining())
        if not done:
            logger.warning("startup_store_event store=signing_parameters status=shutdown_timeout")
            signing_startup.cancel()
            signing_drained = False
        elif not signing_startup.cancelled() and (owner := signing_startup.result()) is not None:
            try:
                await owner.stop_signing_parameters()
            except Exception:
                signing_drained = False
                logger.warning("startup_store_event store=signing_parameters status=shutdown_failed")
        app.state.signing_parameters_startup = None
    if hasattr(app.state, "desktop_coordinator"):
        await app.state.desktop_setup_core.close()
    if _grant_refresh is not None:
        await _grant_refresh.stop()
        _grant_refresh = None
    manager = transport_manager if disposable else app.state.history_transport
    if manager is not None:
        await manager.stop()
    if not drained:
        logger.warning(
            "analytics_scheduler_event "
            "reason_code=analytics_projection_shutdown_timeout "
            "event_type=shutdown count=1"
        )
    await broadcast.disconnect()
    from app.core.lifecycle_receipts import finish
    finish(drained and dependency_drained and signing_drained)
    app.state.runtime_shutdown_drained = bool(drained and dependency_drained and signing_drained)

# -------------------------------------------------
# Health Check
# -------------------------------------------------
@app.get("/health", tags=["Health"])
async def health_check():
    """Simple health check endpoint."""
    return {
        "status": "ok",
        "message": "API is running",
        "version": settings.version,
        "environment": settings.environment,
        "capture_counters": bridge_store.value.catchup.counters() if bridge_store.value is not None else {},
    }


@app.head("/api/v1/startup/readiness", dependencies=[Depends(require_activated_runtime)], include_in_schema=False)
@app.get("/api/v1/startup/readiness", dependencies=[Depends(require_activated_runtime)], tags=["Health"])
async def startup_readiness(
    request: Request,
    response: Response,
    policy: RuntimePolicy = Depends(get_authenticated_account_session),
    opening: bool = False,
) -> dict[Literal["inbox", "findings", "analytics", "removals", "steps"], StartupStoreState | int | dict[str, str]]:
    """The startup states for a client without a connection. A page has them on its connection and sends only HEAD."""
    from app.api.security import bridge_binding
    account = account_bound_to_session(policy, None)
    if request.method == "HEAD":
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.headers["X-Bridge-Binding"] = bridge_binding(policy.identity)
    response.headers["Cache-Control"] = "no-store"
    states = await store_readiness(account, opening=opening)
    states.pop("retrying", None)
    return states


def _store_states(account):
    """Return the states in memory and whether the saved analysis may be asked.

    The saved report needs the open store and no unfinished removal. It does not wait for a rebuild.
    """
    analytics = findings = analytics_source.readiness(account)
    scheduler = getattr(app.state, "analytics_scheduler", None)
    open_scheduler = None
    if analytics == "ready" and scheduler is not None:
        analytics = scheduler.startup_readiness(account)
        open_scheduler = None if scheduler.closed else scheduler
    states = {"inbox": bridge_store.readiness(account), "findings": findings, "analytics": analytics}
    if analytics == "unavailable" and analytics_source.retrying:
        states["retrying"] = True
    return states, open_scheduler


async def store_readiness(account, last=None, *, opening=False):
    """The states, and under `steps` the startup work that a starting store waits for."""
    states = await _store_readiness(account, last, opening)
    steps = startup_steps(states)
    return dict(states, steps=steps) if steps else states


async def _store_readiness(account, last=None, opening=False):
    """Pending or failed work leaves a saved analysis ready while it answers a summary read.

    A watcher passes one `last` dict for its connection. A deletion ends a ready state in it, so
    the connection also gets a starting state for a deletion that is already over. `wait` is set
    to the seconds until the state is due again. `removed` names the conversations of the removals
    since the report was last ready, while it is not and when they are all known. `removals` in the
    result counts all of them, so a page that missed some can tell.

    A yes stands for fifty times as long as the question took, between a tenth of a second and two
    seconds, and then the question is due by itself. An edited message with a new chat makes the
    Summary refuse, and nothing in memory shows that, so the state can stay ready until the yes ends.
    Two seconds is below the page's three-second grace. The Summary read checks for itself, so
    nothing outdated is handed out in that time.
    """
    last = {} if last is None else last
    history, loop = canonical_store.value, asyncio.get_running_loop()
    known = last.get("findings"), last.get("removals")

    async def read():
        while True:
            # A deletion raises its fence before the count, so read them in the opposite order.
            deletions = history.database.deletion_count(account) if history else 0
            states, scheduler = _store_states(account)
            if not history or history.database.committing_deletion != account:
                break
            # The commit wakes the watcher before the deletion has its count and its names.
            await asyncio.sleep(.01)
        # Names count from the last frame. This call can read more than once before it returns the next.
        base, told = known[1] or (None, deletions)
        last.pop("removed", None)
        if states["findings"] == "ready" and told == deletions:
            base = deletions
        else:
            if states["findings"] == "ready":
                # This removal is already over. The connection still gets one starting state for it.
                states["findings"], last["wait"] = "starting", 0
            if history and (removed := history.database.removed_since(account, base)):
                last["removed"] = removed
        last.update(findings=states["findings"], removals=(base, deletions))
        return dict(states, removals=deletions), scheduler, deletions

    def refused(states, scheduler):
        last.pop("ready", None)
        if scheduler is not None or states["analytics"] == "ready":
            states["analytics"], last["wait"] = "starting", 0
        return states

    def ask(scheduler):
        try:
            return summary_answers(scheduler, account)
        except Exception:
            return False

    last.pop("wait", None)
    states, scheduler, deletions = await read()
    seen, until = last.get("ready", (deletions, 0))
    if deletions != seen:
        return refused(states, scheduler)
    if states["analytics"] == "ready":
        last["ready"] = deletions, until
        return states
    if scheduler is None:
        last.pop("ready", None)
        return states
    if opening:
        # Only the question tells this state, and the inbox does not wait for it.
        del states["analytics"]
        last["wait"] = 0
        return states
    began = loop.time()
    if until > began:
        last["wait"] = until - began
    question = last.get("question")
    if until > began or question is not None and not question.done():
        # A question that was given up can still run. The last state stands until it ends.
        if "ready" in last:
            states["analytics"] = "ready"
        return states
    if known[0] and known != (states["findings"], last["removals"]):
        # The saved report does not wait for the question about the Summary.
        last["wait"] = 0
        return states
    try:
        question = scheduler.check_state(partial(ask, scheduler))
    except (ProjectionBackpressure, ProjectionCoordinatorClosed):
        return states
    changed, inbox = asyncio.Event(), states["inbox"]
    last["question"], entry = question, (loop, changed)
    question.add_done_callback(lambda _: changed.set())
    readiness_listeners.add(entry)
    try:
        while not question.done():
            await changed.wait()
            changed.clear()
            # A deletion, a storage failure or a shutdown does not wait for the answer.
            states, scheduler, current = await read()
            if scheduler is None or current != deletions:
                question.add_done_callback(lambda _: readiness_changed())
                return refused(states, scheduler)
            if states["inbox"] != inbox:
                # An inbox that opens does not wait either. The last state stands until the question ends.
                question.add_done_callback(lambda _: readiness_changed())
                if "ready" in last:
                    states["analytics"] = "ready"
                return states
    finally:
        readiness_listeners.discard(entry)
    last.pop("ready", None)
    if question.result():
        states["analytics"], ended = "ready", loop.time()
        last["wait"] = min(2, max(.1, 50 * (ended - began)))
        until = ended + last["wait"]
    if states["analytics"] == "ready":
        last["ready"] = deletions, until
    return states


app.state.store_readiness = store_readiness

# Keep the SPA catch-all last so explicit health/API routes always win.
app.include_router(frontend.router, tags=["Frontend"])
