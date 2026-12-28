"""Process-local lifecycle for derived analytics."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from threading import RLock
from typing import Callable, Literal

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.errors import ProjectionCoordinatorClosed, ProjectionStorageUnavailable
from app.analytics.factory import create_analytics_stores
from app.analytics.message_analysis.thread import MessageAnalysisFollower
from app.analytics.nlp_dependency_runtime import DependencyConfiguration, DependencyRuntime
from app.analytics.nlp_execution import require_findings_execution
from app.analytics.nlp_navigation import NavigationRegistry
from app.analytics.nlp_runtime import FindingsConfiguration, FindingsRuntime
from app.analytics.query_runtime import QuestionResources
from app.analytics.scheduling import InProcessProjectionScheduler
from app.core.config import settings


@dataclass(frozen=True, slots=True)
class AnalyticsRuntime:
    """One reader and worker for the application's message history."""

    source: HistoryAnalyticsSource
    rows: MessageAnalysisFollower
    scheduler: InProcessProjectionScheduler
    questions: QuestionResources
    findings: FindingsRuntime | None = None
    dependencies: DependencyRuntime | None = None


@dataclass(frozen=True, slots=True)
class _DefaultRuntimeConfiguration:
    source: HistoryAnalyticsSource
    projections_path: Path
    findings: FindingsConfiguration | None
    findings_navigation: NavigationRegistry | None
    dependencies: DependencyConfiguration | None
    open_conversations: Callable[[str], tuple[str, ...]] | None


_RUNTIME: AnalyticsRuntime | None = None
_RUNTIME_LOCK = RLock()
_DEFAULT_CONFIGURATION: _DefaultRuntimeConfiguration | None = None
LOGGER = logging.getLogger(__name__)


def _abort_runtime(runtime: AnalyticsRuntime) -> bool:
    """Keep the storage owner until all users have released their handles."""
    runtime.scheduler.stop()
    if runtime.dependencies is not None and not runtime.dependencies.abort():
        return False
    if runtime.findings is not None and not runtime.findings.abort():
        return False
    if not runtime.rows.close(1.0):
        return False
    try:
        runtime.questions.close()
    except Exception:
        LOGGER.warning("analytics_question_event reason_code=question_connections_close_incomplete")
        return False
    return runtime.questions.wait_closed(0) and runtime.scheduler.abort()


def configure_default_analytics_runtime(
    source: HistoryAnalyticsSource,
    *,
    backend: Literal["memory", "sqlite"],
    projections_path: str | Path | None = None,
    findings: FindingsConfiguration | None = None,
    findings_navigation: NavigationRegistry | None = None,
    dependencies: DependencyConfiguration | None = None,
    open_conversations: Callable[[str], tuple[str, ...]] | None = None,
) -> AnalyticsRuntime:
    """Bind the application to one canonical database and its separate analysis file."""
    if backend not in {"memory", "sqlite"}:
        raise ValueError(f"Unsupported analytics backend {backend!r}")
    if findings is not None and (backend != "sqlite" or not isinstance(findings, FindingsConfiguration)):
        raise ValueError("findings_configuration_invalid")
    if dependencies is not None and (backend != "sqlite" or type(dependencies) is not DependencyConfiguration or findings is not None):
        raise ValueError("dependency_configuration_invalid")
    if findings is not None:
        require_findings_execution()
    if findings_navigation is not None and not isinstance(findings_navigation, NavigationRegistry):
        raise ValueError("findings_navigation_invalid")
    if backend == "memory":
        # The disposable history lives in its own temporary directory.
        projections_path = Path(source.history.database.path).with_name("analytics-projections.sqlite3")
    if projections_path is None:
        raise ValueError("projections_path is required for the sqlite backend")
    configuration = _DefaultRuntimeConfiguration(
        source, Path(projections_path), findings, findings_navigation, dependencies, open_conversations
    )
    global _DEFAULT_CONFIGURATION, _RUNTIME
    with _RUNTIME_LOCK:
        if _RUNTIME is not None:
            if _DEFAULT_CONFIGURATION == configuration and not _RUNTIME.scheduler.closed:
                return _RUNTIME
            if not _abort_runtime(_RUNTIME):
                raise ProjectionCoordinatorClosed()
            _RUNTIME = None
        _RUNTIME = _create_runtime(configuration)
        _DEFAULT_CONFIGURATION = configuration
        return _RUNTIME


def analytics_runtime() -> AnalyticsRuntime:
    global _RUNTIME
    with _RUNTIME_LOCK:
        if _RUNTIME is None:
            if _DEFAULT_CONFIGURATION is None:
                raise RuntimeError("default analytics runtime has not been configured by bootstrap")
            _RUNTIME = _create_runtime(_DEFAULT_CONFIGURATION)
        if _RUNTIME.scheduler.closed:
            raise ProjectionCoordinatorClosed()
        return _RUNTIME


@lru_cache(maxsize=4)
def _auth_store(path: Path):
    from app.persistence.auth import SQLiteAuthenticationStore
    return SQLiteAuthenticationStore(path)


def _require_analysis_run(account: str) -> None:
    if settings.identity_binding_source == "verified_grants":
        from app.security.analysis_authorization import require_stored_analysis_run
        require_stored_analysis_run(_auth_store(settings.auth_database_path.resolve()), account)


def _admitted(account: str) -> bool:
    try:
        _require_analysis_run(account)
    except Exception:
        # Keep removing expired or deleted messages while new analysis waits for authority.
        return False
    return True


def _utc_now():
    return datetime.now(timezone.utc)


def _create_runtime(configuration: _DefaultRuntimeConfiguration) -> AnalyticsRuntime:
    from app.analytics.nlp_report_maintenance import ReportMaintenance

    source = configuration.source
    database = source.history.database
    clock = configuration.findings.clock if configuration.findings is not None else _utc_now
    projections = create_analytics_stores(
        projections_path=configuration.projections_path, canonical_database=database, lazy=True, retention_clock=clock
    ).projections
    rows = MessageAnalysisFollower(database, projections, _admitted, clock)
    questions = QuestionResources(source, rows, clock=clock, findings_navigation=configuration.findings_navigation)
    scheduler = InProcessProjectionScheduler(rows)
    scheduler.attach_report_maintenance(ReportMaintenance(
        database, projections, clock=lambda: questions.report_clock().timestamp()))
    findings = dependencies = None
    if configuration.findings is not None:
        def authorize(account):
            configuration.findings.authorize(account)
            _require_analysis_run(account)

        findings = FindingsRuntime(source, projections, configuration.findings, authorize,
                                   open_conversations=configuration.open_conversations)
    if configuration.dependencies is not None:
        dependencies = DependencyRuntime(source, projections, configuration.dependencies.factory)
    return AnalyticsRuntime(source, rows, scheduler, questions, findings, dependencies)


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
    runtime = analytics_runtime()
    with runtime.rows.projections.lifecycle_store() as store:
        if store is None:
            if acknowledge_absence is not None:
                acknowledge_absence(absent)
            return absent
        receipt = FindingsErasure(
            runtime.source, store, clock=runtime.questions.clock
        ).step(
            account_id, target_revision, account_wide=account_wide, deadline=deadline, startup=startup
        )
    # The rows of removed messages are removed by a thread of their own.
    if receipt is not None and not runtime.rows.follows(
            account_id, target_revision, 0 if deadline is None else deadline - time.monotonic()):
        return None
    return receipt


def findings_erasure_places(accounts):
    """Read where each account's erasure stands in the store, for the pacing of the deletion worker."""
    from app.analytics.nlp_erasure import erasure_place

    with _RUNTIME_LOCK:
        configuration = _DEFAULT_CONFIGURATION
    if configuration is None:
        return dict.fromkeys(accounts)
    with analytics_runtime().rows.projections.lifecycle_store() as database:
        if database is None:
            return dict.fromkeys(accounts)
        with database.read_snapshot() as db:
            return {account: erasure_place(db, account) for account in accounts}


async def start_default_analytics_runtime() -> None:
    """Start analysis after the initial removal sweep."""
    runtime = analytics_runtime()
    if not runtime.rows.opened:
        await asyncio.to_thread(runtime.rows.projections.ensure_ready)
    await runtime.scheduler.start()
    runtime.questions.start()
    if runtime.dependencies is not None:
        runtime.dependencies.start()
    if runtime.findings is not None:
        runtime.findings.start(runtime.scheduler)
    runtime.rows.start()


def startup_services_bound(runtime: AnalyticsRuntime) -> bool:
    return all(service is None or service.bound for service in (runtime.dependencies, runtime.findings))


def request_report_maintenance(account: str, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Wake reports and optional findings. Committed messages wake the row worker directly."""
    with _RUNTIME_LOCK:
        runtime = _RUNTIME
    if runtime is None or runtime.scheduler.closed:
        return
    if loop is None:
        runtime.scheduler.request_report_maintenance(account)
        if runtime.findings is not None:
            runtime.findings.wake()
    else:
        runtime.scheduler.post_report_maintenance(loop, account)
        if runtime.findings is not None:
            loop.call_soon_threadsafe(runtime.findings.wake)


async def shutdown_default_analytics_runtime(*, timeout: float = 5.0) -> bool:
    """Join all readers and workers before releasing storage. A timeout keeps the owner."""
    global _RUNTIME
    with _RUNTIME_LOCK:
        runtime = _RUNTIME
    if runtime is None:
        return True
    deadline = time.monotonic() + max(0.0, timeout)

    if not await shutdown_analytics_runtime(runtime, deadline):
        return False
    with _RUNTIME_LOCK:
        if time.monotonic() > deadline:
            return False
        if _RUNTIME is runtime:
            _RUNTIME = None
    return True


async def shutdown_analytics_runtime(runtime: AnalyticsRuntime, deadline: float) -> bool:
    """Stop admission and join every reader and worker before releasing storage."""

    def remaining():
        return max(0, deadline - time.monotonic())

    runtime.scheduler.stop()
    if not await asyncio.to_thread(runtime.rows.close, remaining()):
        return False
    if runtime.dependencies is not None and not await runtime.dependencies.shutdown(remaining()):
        return False
    if runtime.findings is not None and not await runtime.findings.close(remaining()):
        return False
    try:
        runtime.questions.close()
    except Exception:
        LOGGER.warning("analytics_question_event reason_code=question_connections_close_incomplete")
        return False
    if not await asyncio.to_thread(runtime.questions.wait_closed, remaining()):
        return False
    if not await runtime.scheduler.close(timeout=remaining()):
        return False
    return time.monotonic() <= deadline


def reset_analytics_runtimes() -> None:
    """Clear derived process state while retaining bootstrap configuration."""
    global _RUNTIME
    with _RUNTIME_LOCK:
        if _RUNTIME is not None and _abort_runtime(_RUNTIME):
            _RUNTIME = None


def invalidate_question_sources(account_id: str) -> None:
    """Expire elapsed registrations without revoking concurrent requests."""
    with _RUNTIME_LOCK:
        runtime = _RUNTIME
    if runtime is not None:
        try:
            runtime.questions.evidence.expire()
        except Exception:
            LOGGER.warning("analytics_question_event reason_code=evidence_invalidation_failed")
