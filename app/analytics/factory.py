"""One analytics file paired with the application's canonical database."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
from app.persistence.contributions import ContributionRepository
from app.persistence.database import CanonicalSQLite


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class AnalyticsStores:
    projections: LazySQLiteAnalyticsProjectionStore
    contributions: ContributionRepository


def create_contribution_reader(database: CanonicalSQLite, *, clock=utc_now):
    """Compose source-checked recovery from the application-owned canonical store."""
    if not isinstance(database, CanonicalSQLite):
        raise ValueError('canonical_database_owner_required')
    from app.analytics.nlp_contribution_sources import ContributionSourceGuard
    return ContributionRepository(database, source_guard=ContributionSourceGuard(), clock=lambda: clock().timestamp())


def create_analytics_stores(
    *,
    canonical_database: CanonicalSQLite,
    projections_path: str | Path,
    busy_timeout_ms: int = 5_000,
    lazy: bool = False,
    retention_clock: Callable[[], datetime] = utc_now,
) -> AnalyticsStores:
    """Open now or defer validation to the startup worker."""
    contributions = create_contribution_reader(canonical_database, clock=retention_clock)
    if Path(projections_path).expanduser().resolve() == canonical_database.path:
        raise ValueError("canonical and projections databases must use separate files")
    projections = LazySQLiteAnalyticsProjectionStore(
        projections_path,
        busy_timeout_ms=busy_timeout_ms,
        contributions=contributions,
    )
    if not lazy:
        projections.ensure_ready()
    return AnalyticsStores(projections, contributions)
