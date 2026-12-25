"""Explicit backend selection for rebuildable analytics projections."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Literal

from app.analytics.database import ProjectionsDatabase
from app.analytics.identity import CanonicalIdentity
from app.analytics.graph_store import GraphReader, InMemoryGraphRepository
from app.analytics.projection_store import (
    AnalyticsProjectionStore,
    InMemoryAnalyticsProjectionStore,
)
from app.analytics.retention_store import (
    RetentionBoundLazySQLiteAnalyticsProjectionStore,
    RetentionBoundSQLiteAnalyticsProjectionStore,
    utc_now,
)
from app.persistence.projection_activation import ProjectionActivationRepository
from app.persistence.database import CanonicalSQLite
from app.persistence.contributions import ContributionRepository


ProjectionBackend = Literal["memory", "sqlite"]


@dataclass(frozen=True, slots=True)
class AnalyticsStores:
    projections: AnalyticsProjectionStore
    graph: GraphReader
    database: ProjectionsDatabase | None = None
    contributions: ContributionRepository | None = None


def create_contribution_reader(database: CanonicalSQLite, *, clock=utc_now):
    """Compose source-checked recovery from the application-owned canonical store."""
    if not isinstance(database, CanonicalSQLite):
        raise ValueError('canonical_database_owner_required')
    from app.analytics.nlp_contribution_sources import ContributionSourceGuard
    return ContributionRepository(database, source_guard=ContributionSourceGuard(), clock=lambda: clock().timestamp())


def create_analytics_stores(
    backend: ProjectionBackend = "memory",
    *,
    projections_path: str | Path | None = None,
    canonical_path: str | Path | None = None,
    canonical_database: CanonicalSQLite | None = None,
    activation: ProjectionActivationRepository | None = None,
    canonical_identity_reader: Callable[[str], CanonicalIdentity | None] | None = None,
    busy_timeout_ms: int = 5_000,
    lease_seconds: float = 120.0,
    rollback_retention: int = 1,
    gc_batch_size: int = 8,
    lazy: bool = False,
    retention_clock: Callable[[], datetime] = utc_now,
    builds: bool = True,
) -> AnalyticsStores:
    """Build the projection stores for one backend.

    ``retention_clock`` reads the time the sqlite stores measure the analytics
    retention window against. The memory backend binds no window and ignores it.
    Without ``builds`` the sqlite store removes the generations it finds when it opens.
    """
    if backend == "memory":
        repository = InMemoryGraphRepository(
            rollback_retention=rollback_retention,
            gc_batch_size=gc_batch_size,
        )
        projections = InMemoryAnalyticsProjectionStore(
            graph_repository=repository,
            activation=activation,
            canonical_identity_reader=canonical_identity_reader,
            rollback_retention=rollback_retention,
            gc_batch_size=gc_batch_size,
        )
        return AnalyticsStores(
            projections=projections,
            graph=projections.graph,
        )
    if backend != "sqlite":
        raise ValueError(f"Unsupported analytics persistence backend {backend!r}")
    if projections_path is None:
        raise ValueError("projections_path is required for the sqlite backend")
    contributions = None
    if canonical_database is not None:
        contributions = create_contribution_reader(canonical_database, clock=retention_clock)
        if canonical_path is not None and Path(canonical_path).resolve() != Path(canonical_database.path).resolve():
            raise ValueError('canonical_database_owner_mismatch')
        canonical_path = canonical_database.path
    if canonical_path is not None and (
        Path(projections_path).expanduser().resolve()
        == Path(canonical_path).expanduser().resolve()
    ):
        raise ValueError("canonical and projections databases must use separate files")
    if activation is None or canonical_identity_reader is None:
        raise ValueError(
            "activation and canonical_identity_reader are required for sqlite"
        )
    if lazy:
        projections = RetentionBoundLazySQLiteAnalyticsProjectionStore(
            projections_path,
            activation=activation,
            canonical_identity_reader=canonical_identity_reader,
            busy_timeout_ms=busy_timeout_ms,
            lease_seconds=lease_seconds,
            rollback_retention=rollback_retention,
            gc_batch_size=gc_batch_size,
            clock=retention_clock,
            builds=builds,
            contributions=contributions,
        )
        return AnalyticsStores(
            projections=projections,
            graph=projections.graph,
            contributions=contributions,
        )
    projections = RetentionBoundSQLiteAnalyticsProjectionStore(
        projections_path,
        activation=activation,
        canonical_identity_reader=canonical_identity_reader,
        lease_seconds=lease_seconds,
        rollback_retention=rollback_retention,
        gc_batch_size=gc_batch_size,
        clock=retention_clock,
        builds=builds,
        busy_timeout_ms=busy_timeout_ms,
        contributions=contributions,
    )
    return AnalyticsStores(
        projections=projections,
        graph=projections.graph,
        database=projections.database,
        contributions=contributions,
    )
