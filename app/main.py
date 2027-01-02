"""FastAPI application for ingestion, analytics, Agent, and Bridge traffic."""

import logging
import asyncio
import os
import time
from contextlib import asynccontextmanager, nullcontext
from functools import lru_cache
from importlib import import_module
from threading import Event
from typing import Literal

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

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
from app.core import failure_report
from app.core.broadcast import broadcast
from app.core.config import settings
from app.core.customer_release import resolve_hosted_api_origin
from app.core.readiness import STORES, startup_step
from app.core.repeats import Repeats
from app.core.resource_paths import resource_path
from app.core.trusted_extensions import trusted_extensions
from app.persistence.auth import InstallationKeyReference, SQLiteAuthenticationStore
from app.persistence.database import keep_connections
from app.persistence.history import ProjectionReplayPending
from app.persistence.store_writer import WriterClosed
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
    InstallationKeyPolicyError,
    InstallationKeyUnavailable,
    WindowsCNGInstallationKeyProvider,
)
from app.startup_state import StartupStates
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
    configured = _analytics_runtime().configure_default_analytics_runtime(
        source,
        backend=settings.canonical_persistence_backend,
        projections_path=settings.analytics_projection_database_path,
        findings=requested_findings,
        dependencies=_dependency_configuration,
        open_conversations=_open_conversations,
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


def _installation_key_ready() -> bool:
    if settings.websocket_auth_mode == "local_session":
        try:
            initialize_installation_key()
        except InstallationKeyUnavailable as error:
            failure_report.report("activation", "installation_key_unavailable", error)
            return False
    return True


def activate_runtime() -> bool:
    """Ready the installation key, then evaluate the activation conditions. Return whether to ask for the key again.

    An installation whose key provider is unavailable still starts and serves
    the bounded loopback provisioning surface without activating. An
    installation-key policy refusal stops startup.
    """
    ready = _installation_key_ready()
    _evaluate_activation()
    return not ready


async def _activate_later(cancel: Event) -> None:
    """Ask for the installation key again until it is ready."""
    repeats = Repeats()
    try:
        while not await asyncio.to_thread(cancel.wait, repeats.failed()):
            if await asyncio.to_thread(_installation_key_ready):
                await asyncio.to_thread(_evaluate_activation)
                return
    except InstallationKeyPolicyError as error:
        failure_report.end("activation", "program_failed", error)


def _evaluate_activation() -> None:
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
app.state.startup_states = StartupStates(lambda: (
    canonical_store, bridge_store, analytics_source, getattr(app.state, "analytics_scheduler", None)))


@app.exception_handler(StoreUnavailable)
@app.exception_handler(ProjectionReplayPending)
@app.exception_handler(WriterClosed)
async def unavailable_store(request: Request, error: StoreUnavailable | ProjectionReplayPending | WriterClosed):
    return JSONResponse({"detail": getattr(error, "detail", "starting")}, status_code=503,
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

allowed_origins.extend(f"chrome-extension://{identity}" for identity in trusted_extensions())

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


async def _repeated(cancel: Event, part: str, code: str, attempt, *stores, ends=lambda error: False) -> bool:
    """Repeat a failed attempt with growing pauses, and mark the stores while its failure lasts.

    Return whether an attempt succeeded. Cancellation ends the attempts, and so does an error that ends the program.
    """
    repeats, marked = Repeats(), False
    while not cancel.is_set():
        try:
            await attempt()
        except Exception as error:
            if cancel.is_set():
                break
            ended = _state_changed(part, error) or ends(error)
            if not ended:
                failure_report.report(part, code, error)
            pause = repeats.failed()
            if ended or repeats.lasts:
                marked = True
                for store in stores:
                    store.failed = True
            if ended:
                break
            await asyncio.to_thread(cancel.wait, pause)
        else:
            # The mark of another attempt that still fails stays.
            for store in stores if marked else ():
                store.failed = False
            return True
    return False


async def _start_durable_analytics(cancel: Event, storage_ready: asyncio.Event, first_sweep):
    owner = runtime = None

    async def check():
        await _check_retained_store("analytics-projections.sqlite3")

    async def prepare():
        nonlocal owner
        owner = await asyncio.to_thread(_analytics_runtime)

    def storage_state():
        state = runtime.rows.projections.startup_readiness()
        if state == "ready":
            state = first_sweep.state
        if state != "ready" or owner.startup_services_bound(runtime):
            return state
        services = (runtime.dependencies, runtime.findings)
        return "unavailable" if any(service is not None and service.failing for service in services) else "starting"

    async def start():
        nonlocal runtime
        runtime = configure_analytics_runtime()
        app.state.report_clock = runtime.questions.report_clock
        app.state.analytics_scheduler = runtime.scheduler
        await asyncio.to_thread(runtime.rows.projections.ensure_ready)
        analytics_source.storage_state = storage_state
        storage_ready.set()
        if cancel.is_set():
            return
        # A pending deletion waits for the removal of its rows, not for the sweep.
        runtime.rows.start(analyze=False)
        # Analytics reads every message, so what was due at the start is removed first.
        while first_sweep.state != "ready" and not cancel.is_set():
            await asyncio.sleep(.05)
        if not cancel.is_set():
            await owner.start_default_analytics_runtime()

    if not (await _repeated(cancel, "analytics", "analytics_unavailable", check, analytics_source)
            and await _repeated(cancel, "analytics", "analytics_unavailable", prepare, analytics_source)):
        return
    await asyncio.to_thread(prepare_optional_analytics)
    await start_optional_dependencies()
    if await _repeated(cancel, "analytics", "analytics_unavailable", start, analytics_source) and not cancel.is_set():
        analytics_source.value = canonical_store.require()


def _state_changed(part: str, error: Exception) -> bool:
    """End the program when a file isn't the one that this start has admitted. Only a new start admits it."""
    from app.persistence.upgrade_lifecycle import UpgradeRecoveryRequired

    if not isinstance(error, UpgradeRecoveryRequired):
        return False
    failure_report.end(part, str(error), error)
    return True


def _messages_unreadable(error: Exception) -> bool:
    """End the program when the saved messages can't be read, so that nothing writes to them."""
    from app.persistence import sqlite_api
    from app.persistence.migrations import MigrationError, can_pass

    if can_pass(error) or not isinstance(error, (sqlite_api.DatabaseError, MigrationError)):
        return False
    failure_report.end("messages", "messages_unreadable", error)
    return True


async def _start_durable_history(cancel: Event, *, analytics_after_bridge: bool | None = None):
    from app.core.lifecycle_receipts import startup_span
    from app.persistence.deletion_operations import ManagedDeletionOperations
    from app.persistence.history import ProjectionDamaged, ProjectionRepository
    from app.persistence.migrations import startup_migration_supervision
    from app.services.retention_maintenance import FirstSweep, start_default_retention_maintenance
    storage_ready, first_sweep = asyncio.Event(), FirstSweep()
    factory = history = deletions = inbox_file = manager = None

    async def open_inbox_file():
        nonlocal inbox_file
        with startup_span("startup.bridge_checks"):
            await _check_retained_store("projections.sqlite3")
            inbox_file = await asyncio.to_thread(ProjectionRepository.open_database, settings.projection_database_path)

    async def open_messages():
        nonlocal factory, history, deletions
        with startup_span("startup.canonical_gate"):
            if history is None:
                await _check_retained_store("canonical.sqlite3")
                factory = await asyncio.to_thread(import_module, "app.persistence.factory")
                history = await asyncio.to_thread(factory.open_canonical_history, settings.canonical_database_path)
            with startup_span("startup.retention"):
                deletions = ManagedDeletionOperations(history.database)
                accounts = await asyncio.to_thread(deletions.fenced_accounts)
                await asyncio.to_thread(history.database.track_deletion_fences, accounts)
                analytics_source.account_fenced = history.database.deletion_fenced
                bridge_store.account_fenced = history.database.projection_deletion_fenced

    async def start_removals():
        nonlocal analytics_after_bridge
        await start_default_retention_maintenance(
            startup_cancel=cancel.is_set,
            first_sweep=first_sweep,
            deletion_ready=lambda: storage_ready.is_set() and (bridge_store.value is not None or bridge_store.failed),
        )
        if analytics_after_bridge is None:
            pending = await asyncio.to_thread(deletions.pending_accounts)
            analytics_after_bridge = bool(pending) or "analytics-projections.sqlite3" in checks

    async def open_inbox():
        nonlocal manager
        if manager is None:
            repositories = factory.open_bridge_repositories(
                history, settings.projection_database_path, verified_database=inbox_file,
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
                try:
                    await manager.project_committed_state(account)
                except ProjectionDamaged:
                    raise
                except Exception:
                    # It starts again by itself.
                    pass
        await manager.start()

    async def start_analytics():
        while analytics_after_bridge and bridge_store.value is None and not bridge_store.failed:
            if cancel.is_set():
                return
            await asyncio.sleep(.05)
        await _start_durable_analytics(cancel, storage_ready, first_sweep)

    checks = getattr(app.state, "retained_history_checks", {})
    retained = tuple(settings.auth_database_path.parent / name for name in checks)
    with startup_migration_supervision(cancel.is_set, retained_history=retained):
        inbox_checks = asyncio.create_task(
            _repeated(cancel, "inbox", "inbox_unavailable", open_inbox_file, bridge_store), name="bridge-store-checks")
        opened = await _repeated(cancel, "messages", "messages_unavailable", open_messages,
                                 canonical_store, bridge_store, analytics_source, ends=_messages_unreadable)
        if opened and not cancel.is_set():
            canonical_store.value = history
            failure_report.opened()
            opened = await _repeated(cancel, "messages", "messages_unavailable", start_removals,
                                     bridge_store, analytics_source)
        if not opened or cancel.is_set():
            await inbox_checks
            return

        analytics = asyncio.create_task(start_analytics(), name="analytics-startup")
        try:
            with startup_span("startup.bridge_gate"):
                if (await inbox_checks
                        and await _repeated(cancel, "inbox", "inbox_unavailable", open_inbox, bridge_store,
                                            ends=lambda error: isinstance(error, ProjectionDamaged))
                        and not cancel.is_set()):
                    bridge_store.value = manager
        finally:
            await analytics


@app.on_event("startup")
async def startup_event():
    app.state.runtime_shutdown_drained = False
    from app.core.lifecycle_receipts import start
    start()
    disposable = settings.canonical_persistence_backend == "memory"
    if disposable:
        await start_optional_dependencies()
    ask_again = activate_runtime()
    await broadcast.connect()
    keep_connections(True)
    if disposable:
        from app.persistence.deletion_operations import ManagedDeletionOperations

        database = transport_manager.canonical_database
        # This store is older than the program that starts. A durable one is opened by it.
        database.writer.open()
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
        app.state.later_activation = asyncio.create_task(
            _activate_later(app.state.history_cancel), name="later-activation",
        ) if ask_again else None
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
    from app.services.retention_maintenance import start_default_retention_maintenance

    runtime = configure_analytics_runtime()
    await asyncio.to_thread(runtime.rows.projections.ensure_ready)
    app.state.analytics_scheduler = runtime.scheduler
    app.state.report_clock = runtime.questions.report_clock
    runtime.rows.start(analyze=False)
    await start_default_retention_maintenance()
    await _analytics_runtime().start_default_analytics_runtime()


@asynccontextmanager
async def _connections_closed_after():
    try:
        yield
    finally:
        # The normal close of a store is only recorded once none of its connections is open.
        keep_connections(False)


@app.on_event("shutdown")
@_connections_closed_after()
async def shutdown_event():
    global _grant_refresh
    app.state.runtime_shutdown_drained = False
    disposable = settings.canonical_persistence_backend == "memory"
    if canonical_store.value is not None:
        # The steps below can end early. No change may still run in its thread then.
        await canonical_store.value.database.writer.close()
    if not disposable:
        startups = [task for task in (app.state.history_startup, getattr(app.state, "later_activation", None)) if task]
        app.state.history_cancel.set()
        _, waiting = await asyncio.wait(startups, timeout=5)
        if waiting:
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
    states = (await app.state.startup_states.read(account)).fields
    return {name: states[name] for name in ("inbox", "findings", "analytics", "removals", "steps") if name in states}


# Keep the SPA catch-all last so explicit health/API routes always win.
app.include_router(frontend.router, tags=["Frontend"])
