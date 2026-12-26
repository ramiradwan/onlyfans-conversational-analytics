"""Process-local lifecycle for derived analytics."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Callable, Literal

from app.analytics.errors import (
    ProjectionCoordinatorClosed,
    ProjectionStorageUnavailable,
)
from app.analytics.factory import create_analytics_stores
from app.analytics.identity import canonical_identity, source_identity
from app.analytics.licensed_pipeline import LicensedAnalyticsPipeline
from app.analytics.message_analysis.thread import MessageAnalysisFollower
from app.analytics.pipeline import AnalyticsPipeline, CanonicalReadModelSource
from app.analytics.scheduling import InProcessProjectionScheduler
from app.analytics.query_runtime import QuestionResources
from app.analytics.nlp_runtime import FindingsConfiguration, FindingsRuntime
from app.analytics.nlp_dependency_runtime import DependencyConfiguration, DependencyRuntime
from app.analytics.nlp_execution import require_findings_execution
from app.analytics.nlp_navigation import NavigationRegistry
from app.core.config import settings
from app.persistence.projection_activation import ProjectionActivationRepository
from app.persistence.database import CanonicalSQLite
from app.security.analysis_authorization import clear_analysis_policies


AnalyticsBackend = Literal["memory", "sqlite"]


@dataclass(frozen=True, slots=True)
class AnalyticsRuntime:
    """One process-local analytics pipeline and its owned scheduler."""

    source: CanonicalReadModelSource
    pipeline: AnalyticsPipeline
    scheduler: InProcessProjectionScheduler
    questions: QuestionResources | None = None
    findings: FindingsRuntime | None = None
    dependencies: DependencyRuntime | None = None
    message_analysis: MessageAnalysisFollower | None = None


@dataclass(frozen=True, slots=True)
class _DefaultRuntimeConfiguration:
    """Dependencies supplied by bootstrap for the default analytics runtime."""

    source: CanonicalReadModelSource
    backend: AnalyticsBackend
    projections_path: str | Path | None
    canonical_path: str | Path | None
    activation: ProjectionActivationRepository | None
    post_commit_rebuild_enabled: bool
    findings: FindingsConfiguration | None
    findings_navigation: NavigationRegistry | None
    canonical_database: CanonicalSQLite | None = None
    dependencies: DependencyConfiguration | None = None
    require_startup_validation: bool = False
    open_conversations: Callable[[str], tuple[str, ...]] | None = None


_RUNTIMES: dict[int, AnalyticsRuntime] = {}
_RUNTIME_LOCK = RLock()
_DEFAULT_CONFIGURATION: _DefaultRuntimeConfiguration | None = None
_STARTUP_TASK: asyncio.Task[None] | None = None
_STARTUP_TASK_SOURCE_KEY: int | None = None
LOGGER = logging.getLogger(__name__)


def _abort_runtime(runtime: AnalyticsRuntime) -> bool:
    """Attempt every owner cleanup; retain runtimes with live native handles."""
    if runtime.dependencies is not None and not runtime.dependencies.abort():
        return False
    if runtime.findings is not None and not runtime.findings.abort():
        return False
    if runtime.message_analysis is not None and not runtime.message_analysis.close(1.0):
        return False
    closed = True
    try:
        if runtime.questions is not None:
            runtime.questions.close()
    except Exception:
        closed = False
        LOGGER.warning('analytics_question_event reason_code=question_connections_close_incomplete')
    finally:
        drained = runtime.scheduler.abort()
    return (closed and drained is not False and not getattr(runtime.scheduler, 'detached_worker_count', 0)
            and (runtime.questions is None or runtime.questions.wait_closed(0)))


def configure_default_analytics_runtime(
    source: CanonicalReadModelSource,
    *,
    backend: AnalyticsBackend,
    projections_path: str | Path | None = None,
    canonical_path: str | Path | None = None,
    canonical_database: CanonicalSQLite | None = None,
    activation: ProjectionActivationRepository | None = None,
    post_commit_rebuild_enabled: bool | None = None,
    findings: FindingsConfiguration | None = None,
    findings_navigation: NavigationRegistry | None = None,
    dependencies: DependencyConfiguration | None = None,
    require_startup_validation: bool = False,
    open_conversations: Callable[[str], tuple[str, ...]] | None = None,
) -> AnalyticsRuntime:
    """Configure the default runtime from bootstrap-owned dependencies."""

    if backend not in {"memory", "sqlite"}:
        raise ValueError(f"Unsupported analytics backend {backend!r}")
    if findings is not None and (backend != 'sqlite' or not isinstance(findings, FindingsConfiguration)):
        raise ValueError('findings_configuration_invalid')
    if dependencies is not None and (backend != "sqlite" or type(dependencies) is not DependencyConfiguration or findings is not None):
        raise ValueError("dependency_configuration_invalid")
    if findings is not None:
        require_findings_execution()
    if findings_navigation is not None and not isinstance(findings_navigation, NavigationRegistry):
        raise ValueError('findings_navigation_invalid')
    configuration = _DefaultRuntimeConfiguration(
        source=source,
        backend=backend,
        projections_path=projections_path,
        canonical_path=canonical_path,
        canonical_database=canonical_database,
        activation=activation,
        post_commit_rebuild_enabled=(
            backend == "sqlite"
            if post_commit_rebuild_enabled is None
            else post_commit_rebuild_enabled
        ),
        findings=findings,
        findings_navigation=findings_navigation,
        dependencies=dependencies,
        require_startup_validation=require_startup_validation,
        open_conversations=open_conversations,
    )
    global _DEFAULT_CONFIGURATION, _STARTUP_TASK, _STARTUP_TASK_SOURCE_KEY
    with _RUNTIME_LOCK:
        previous = _DEFAULT_CONFIGURATION
        if previous is not None and previous.source is not source:
            previous_runtime = _RUNTIMES.get(id(previous.source))
            if (
                previous_runtime is not None
                and previous_runtime.source is previous.source
            ):
                if _abort_runtime(previous_runtime):
                    _RUNTIMES.pop(id(previous.source), None)
                else:
                    raise ProjectionCoordinatorClosed()
            if _STARTUP_TASK_SOURCE_KEY == id(previous.source):
                if _STARTUP_TASK is not None and not _STARTUP_TASK.done():
                    _STARTUP_TASK.cancel()
                _STARTUP_TASK = None
                _STARTUP_TASK_SOURCE_KEY = None
        existing = _RUNTIMES.get(id(source))
        if (
            existing is not None
            and existing.source is source
            and not existing.scheduler.closed
            and previous == configuration
        ):
            return existing
        if existing is not None and existing.source is source:
            if _abort_runtime(existing):
                _RUNTIMES.pop(id(source), None)
            else:
                raise ProjectionCoordinatorClosed()
            if _STARTUP_TASK_SOURCE_KEY == id(source):
                if _STARTUP_TASK is not None and not _STARTUP_TASK.done():
                    _STARTUP_TASK.cancel()
                _STARTUP_TASK = None
                _STARTUP_TASK_SOURCE_KEY = None
            if _RUNTIMES.get(id(source)) is existing:
                raise ProjectionCoordinatorClosed()
        configured = _runtime_for_source_locked(source, configuration=configuration)
        _DEFAULT_CONFIGURATION = configuration
        return configured


def analytics_runtime(
    source: CanonicalReadModelSource | None = None,
) -> AnalyticsRuntime:
    """Return the default runtime or one built from an explicit source."""

    with _RUNTIME_LOCK:
        configuration: _DefaultRuntimeConfiguration | None = None
        if source is None:
            configuration = _DEFAULT_CONFIGURATION
            if configuration is None:
                raise RuntimeError(
                    "default analytics runtime has not been configured by bootstrap"
                )
            source = configuration.source
        return _runtime_for_source_locked(source, configuration=configuration)


def _runtime_for_source_locked(
    source: CanonicalReadModelSource,
    *,
    configuration: _DefaultRuntimeConfiguration | None,
) -> AnalyticsRuntime:
    key = id(source)
    existing = _RUNTIMES.get(key)
    if (
        existing is not None
        and existing.source is source
        and not existing.scheduler.closed
    ):
        return existing
    if existing is not None and not _abort_runtime(existing):
        raise ProjectionCoordinatorClosed()
    follows = (configuration is not None and configuration.backend == "sqlite" and configuration.canonical_database is not None)
    enabled = follows and settings.message_analysis_enabled
    pipeline = _build_pipeline(source, configuration=configuration, builds=not enabled)
    if configuration is not None and configuration.backend == "sqlite" and configuration.require_startup_validation:
        pipeline.projections.require_startup_validation(
            (pipeline.pipeline_revision, pipeline.pipeline_config_digest)
        )

    def require_analysis_run(account):
        if isinstance(pipeline, LicensedAnalyticsPipeline):
            from app.analytics.licensed_pipeline import _auth_store
            from app.security.analysis_authorization import require_cached_analysis_run
            require_cached_analysis_run(_auth_store(str(settings.auth_database_path.resolve())), account)

    findings = None
    if configuration is not None and configuration.findings is not None:
        def authorize(account):
            configuration.findings.authorize(account)
            require_analysis_run(account)
        findings = FindingsRuntime(source, pipeline, configuration.findings, authorize,
                                   open_conversations=configuration.open_conversations)
    message_analysis = None
    if follows:
        def admitted(account):
            try:
                require_analysis_run(account)
            except Exception:
                # Rows are still removed. New ones wait until the check succeeds.
                return False
            return True
        message_analysis = MessageAnalysisFollower(
            configuration.canonical_database, pipeline.projections, admitted, pipeline._retention_clock, enabled=enabled)
        if enabled:
            pipeline.message_analysis = message_analysis
    runtime = AnalyticsRuntime(
        source=source,
        pipeline=pipeline,
        scheduler=InProcessProjectionScheduler(pipeline, reconciliation_interval=30),
        questions=QuestionResources(source, pipeline, clock=pipeline._retention_clock,
            findings_navigation=configuration.findings_navigation if configuration is not None else None),
        findings=findings,
        dependencies=(DependencyRuntime(source, pipeline.projections, configuration.dependencies.factory)
                      if configuration is not None and configuration.dependencies is not None else None),
        message_analysis=message_analysis,
    )
    if follows:
        from app.analytics.nlp_report_maintenance import ReportMaintenance

        runtime.scheduler.attach_report_maintenance(ReportMaintenance(
            configuration.canonical_database, pipeline.projections, clock=lambda: runtime.questions.report_clock().timestamp()))
    _RUNTIMES[key] = runtime
    return runtime


def _pipeline_type(
    configuration: _DefaultRuntimeConfiguration | None,
):
    if (
        configuration is not None
        and settings.identity_binding_source == "verified_grants"
    ):
        return LicensedAnalyticsPipeline
    return AnalyticsPipeline


def _build_pipeline(
    source: CanonicalReadModelSource,
    *,
    configuration: _DefaultRuntimeConfiguration | None,
    builds: bool = True,
) -> AnalyticsPipeline:
    pipeline_type = _pipeline_type(configuration)
    if configuration is None or configuration.backend == "memory":
        return pipeline_type(source)
    stores = create_analytics_stores(
        "sqlite",
        projections_path=configuration.projections_path,
        canonical_path=configuration.canonical_path,
        canonical_database=configuration.canonical_database,
        activation=configuration.activation,
        canonical_identity_reader=lambda account_id: source_identity(source, account_id),
        lazy=True,
        builds=builds,
        **({'retention_clock': configuration.findings.clock} if configuration.findings is not None else {}),
    )
    return pipeline_type(
        source,
        projections=stores.projections,
        graph=stores.graph,
        **({'clock': configuration.findings.clock} if configuration.findings is not None else {}),
    )


def analytics_pipeline(
    source: CanonicalReadModelSource | None = None,
) -> AnalyticsPipeline:
    return analytics_runtime(source).pipeline


def reconcile_findings_erasure(
    account_id, target_revision, *, account_wide, deadline=None, acknowledge_absence=None, startup=False
):
    """Use the existing storage owner without activating optional analysis."""
    from app.analytics.opaque_refs import account_ref
    from app.analytics.nlp_erasure import FindingsErasure

    with _RUNTIME_LOCK:
        configuration = _DEFAULT_CONFIGURATION
    if configuration is None:
        raise ProjectionStorageUnavailable()
    absent = {
        "account_ref": account_ref(account_id),
        "target_revision": target_revision,
        "store_identity": "absent",
        "account_revision": int(account_wide),
    }
    if configuration.backend == "memory":
        if acknowledge_absence is not None:
            acknowledge_absence(absent)
        return absent
    runtime = analytics_runtime()
    with runtime.pipeline.projections.lifecycle_store() as store:
        if store is None:
            if acknowledge_absence is not None:
                acknowledge_absence(absent)
            return absent
        receipt = FindingsErasure(
            runtime.source, store, clock=runtime.pipeline._retention_clock
        ).step(
            account_id, target_revision, account_wide=account_wide, deadline=deadline, startup=startup
        )
    # The rows of removed messages are removed by a thread of their own.
    if receipt is not None and runtime.message_analysis is not None and not runtime.message_analysis.follows(
            account_id, target_revision, 0 if deadline is None else deadline - time.monotonic()):
        return None
    return receipt


def findings_erasure_places(accounts):
    """Read where each account's erasure stands in the store, for the pacing of the deletion worker."""
    from app.analytics.nlp_erasure import erasure_place

    with _RUNTIME_LOCK:
        configuration = _DEFAULT_CONFIGURATION
    if configuration is None or configuration.backend == "memory":
        return dict.fromkeys(accounts)
    with analytics_runtime().pipeline.projections.lifecycle_store() as store:
        if store is None:
            return dict.fromkeys(accounts)
        with store.database.read_snapshot() as db:
            return {account: erasure_place(db, account) for account in accounts}


def projection_scheduler(
    source: CanonicalReadModelSource | None = None,
) -> InProcessProjectionScheduler:
    return analytics_runtime(source).scheduler


async def start_default_analytics_runtime(*, defer_rebuild: bool = False) -> InProcessProjectionScheduler:
    """Start the configured scheduler and recover projections."""

    runtime = analytics_runtime()
    if runtime.questions is not None:
        runtime.questions.start()
    scheduler = runtime.scheduler
    if defer_rebuild:
        await scheduler.start(recover=True, defer_rebuild=True)
    else:
        await scheduler.start(recover=True)
    if runtime.dependencies is not None:
        runtime.dependencies.start()
    if runtime.findings is not None:
        runtime.findings.start(scheduler)
    if runtime.message_analysis is not None:
        runtime.message_analysis.start()
    return scheduler


def startup_services_bound(runtime: AnalyticsRuntime) -> bool:
    return all(service is None or service.bound for service in (runtime.dependencies, runtime.findings))


def launch_default_analytics_runtime() -> asyncio.Task[None]:
    """Launch derived-state recovery."""

    global _STARTUP_TASK, _STARTUP_TASK_SOURCE_KEY
    projection_scheduler()
    if _STARTUP_TASK is not None and not _STARTUP_TASK.done():
        return _STARTUP_TASK

    async def start() -> None:
        try:
            await start_default_analytics_runtime()
        except (ProjectionCoordinatorClosed, ProjectionStorageUnavailable):
            LOGGER.warning(
                "analytics_scheduler_event "
                "reason_code=analytics_projection_start_unavailable "
                "event_type=startup count=1"
            )
        except Exception:
            LOGGER.exception(
                "analytics_scheduler_event "
                "reason_code=analytics_projection_start_failed "
                "event_type=startup count=1"
            )

    _STARTUP_TASK = asyncio.create_task(
        start(), name="analytics-projection-startup"
    )
    _STARTUP_TASK_SOURCE_KEY = id(analytics_runtime().source)
    return _STARTUP_TASK


async def request_projection_rebuild(
    creator_account_id: str,
    *,
    source: CanonicalReadModelSource | None = None,
    revision: int | None = None,
) -> bool:
    """Request a coalesced rebuild after a canonical commit."""

    if source is None:
        with _RUNTIME_LOCK:
            configuration = _DEFAULT_CONFIGURATION
        if configuration is None:
            raise RuntimeError(
                "default analytics runtime has not been configured by bootstrap"
            )
        if not configuration.post_commit_rebuild_enabled:
            return False
    runtime = analytics_runtime(source)
    if runtime.scheduler.closed:
        return False
    runtime.scheduler.request_report_maintenance(creator_account_id)
    if revision is None:
        revision = await runtime.scheduler.canonical_revision(creator_account_id)
    await runtime.scheduler.request_recovery(creator_account_id, revision)
    if runtime.findings is not None:
        runtime.findings.wake()
    return True


def request_rebuild_from_worker(creator_account_id: str, loop: asyncio.AbstractEventLoop) -> None:
    """Request a rebuild if the source has a revision, and wait up to one second until it is pending.

    This is best effort. If it fails or no scheduler runs, the periodic check finds the change, or the
    check at the scheduler's next start.
    """

    read = getattr(analytics_runtime().source, "account_revision", None)
    revision = read(creator_account_id) if callable(read) else None
    if revision is not None:
        # A busy loop must not hold the caller or a shutdown. The request can still run later.
        asyncio.run_coroutine_threadsafe(
            request_projection_rebuild(creator_account_id, revision=revision), loop
        ).result(timeout=1)


async def shutdown_default_analytics_runtime(*, timeout: float = 5.0) -> bool:
    """Close the default scheduler and await its work."""

    with _RUNTIME_LOCK:
        configuration = _DEFAULT_CONFIGURATION
        if configuration is None:
            return True
        source = configuration.source
        key = id(source)
        runtime = _RUNTIMES.get(key)
    if runtime is None or runtime.source is not source:
        return True
    deadline = time.monotonic() + max(0.0, timeout)
    if runtime.message_analysis is not None and not await asyncio.to_thread(
            runtime.message_analysis.close, max(0, deadline-time.monotonic())):
        return False
    if runtime.dependencies is not None and not await runtime.dependencies.shutdown(max(0, deadline-time.monotonic())):
        return False
    if runtime.findings is not None and not await runtime.findings.close(
            max(0, deadline-time.monotonic())):
        return False
    connections_closed = True
    if runtime.questions is not None:
        try:
            runtime.questions.close()
        except Exception:
            connections_closed = False
            LOGGER.warning('analytics_question_event reason_code=question_connections_close_incomplete')
    drained = await runtime.scheduler.close(timeout=max(0.0, deadline-time.monotonic()))
    if runtime.questions is not None:
        connections_drained = await asyncio.to_thread(
            runtime.questions.wait_closed, max(0.0, deadline-time.monotonic()))
        drained = drained and connections_closed and connections_drained
    global _STARTUP_TASK, _STARTUP_TASK_SOURCE_KEY
    startup_task = _STARTUP_TASK
    _STARTUP_TASK = None
    _STARTUP_TASK_SOURCE_KEY = None
    if startup_task is not None and not startup_task.done():
        startup_task.cancel()
    with _RUNTIME_LOCK:
        drained = drained and time.monotonic() <= deadline
        if drained and _RUNTIMES.get(key) is runtime:
            _RUNTIMES.pop(key, None)
    return drained


def reset_analytics_runtimes() -> None:
    """Clear derived process state while retaining bootstrap configuration."""

    global _STARTUP_TASK, _STARTUP_TASK_SOURCE_KEY
    with _RUNTIME_LOCK:
        for key, runtime in list(_RUNTIMES.items()):
            if _abort_runtime(runtime):
                _RUNTIMES.pop(key, None)
    clear_analysis_policies()
    if _STARTUP_TASK is not None and not _STARTUP_TASK.done():
        _STARTUP_TASK.cancel()
    _STARTUP_TASK = None
    _STARTUP_TASK_SOURCE_KEY = None


def invalidate_question_sources(account_id: str) -> None:
    """Expire elapsed registrations without revoking concurrent requests."""

    with _RUNTIME_LOCK:
        resources = [runtime.questions for runtime in _RUNTIMES.values() if runtime.questions is not None]
    for resource in resources:
        try:
            resource.evidence.expire()
        except Exception:
            LOGGER.warning("analytics_question_event reason_code=evidence_invalidation_failed")
