"""Explicit canonical repository backend selection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from app.persistence.database import CanonicalSQLite, ProjectionsSQLite, canonical_validation_cache
from app.persistence.contributions import ContributionRepository
from app.persistence.history import HistoryRepository, ProjectionRepository
from app.persistence.migrations import MigrationRunner
from app.persistence.projection_activation import (
    SQLiteProjectionActivationRepository,
)
from app.persistence.repositories import (
    SQLiteAgentConfigRepository,
    SQLiteCommandRepository,
)
from app.services.agent_configuration import (
    AgentConfigRepository,
    InMemoryAgentConfigRepository,
)
from app.services.command_execution import CommandRepository, InMemoryCommandRepository


CanonicalBackend = Literal["memory", "sqlite"]


@dataclass(frozen=True, slots=True)
class CanonicalRepositories:
    history: HistoryRepository
    projection: ProjectionRepository
    configuration: AgentConfigRepository
    commands: CommandRepository
    database: CanonicalSQLite
    projection_database: CanonicalSQLite
    projection_activation: SQLiteProjectionActivationRepository
    contributions: ContributionRepository
    temporary_directory: TemporaryDirectory[str] | None = None


class _CanonicalMigrationRunner(MigrationRunner):
    @staticmethod
    def _validate_database(connection) -> None:
        with canonical_validation_cache(connection):
            MigrationRunner._validate_database(connection)


def open_canonical_history(
    path: str | Path, *, migrations_dir: str | Path | None = None,
    busy_timeout_ms: int = 5_000,
) -> HistoryRepository:
    database = CanonicalSQLite(path, busy_timeout_ms=busy_timeout_ms)
    _CanonicalMigrationRunner(database, migrations_dir=migrations_dir).run()
    return HistoryRepository(database)


def open_bridge_repositories(
    history: HistoryRepository, projection_path: str | Path, *,
    temporary_directory: TemporaryDirectory[str] | None = None,
    verified_database: ProjectionsSQLite | None = None,
) -> CanonicalRepositories:
    database = history.database
    projection_database = (ProjectionRepository.open_database(projection_path)
                           if verified_database is None else verified_database)
    projection = ProjectionRepository(projection_database, history)
    return CanonicalRepositories(
        history=history,
        projection=projection,
        configuration=(InMemoryAgentConfigRepository() if temporary_directory is not None
                       else SQLiteAgentConfigRepository(database)),
        commands=(InMemoryCommandRepository() if temporary_directory is not None
                  else SQLiteCommandRepository(database)),
        database=database,
        projection_database=projection.database,
        projection_activation=SQLiteProjectionActivationRepository(database),
        contributions=ContributionRepository(database),
        temporary_directory=temporary_directory,
    )


def create_canonical_repositories(
    backend: CanonicalBackend = "memory",
    *,
    canonical_path: str | Path | None = None,
    projection_path: str | Path | None = None,
    migrations_dir: str | Path | None = None,
    busy_timeout_ms: int = 5_000,
) -> CanonicalRepositories:
    """Create all canonical repositories against one explicitly selected backend."""
    if backend not in {"memory", "sqlite"}:
        raise ValueError(f"Unsupported canonical persistence backend {backend!r}")
    temporary_directory: TemporaryDirectory[str] | None = None
    if backend == "memory":
        temporary_directory = TemporaryDirectory(prefix="onlyfans-brain-")
        root = Path(temporary_directory.name)
        canonical_path = root / "canonical.sqlite3"
        projection_path = root / "projections.sqlite3"
    elif canonical_path is None:
        raise ValueError("canonical_path is required for the sqlite backend")
    if projection_path is None:
        canonical_file = Path(canonical_path).expanduser().resolve()
        projection_path = canonical_file.with_name("projections.sqlite3")
    history = open_canonical_history(
        canonical_path, migrations_dir=migrations_dir, busy_timeout_ms=busy_timeout_ms,
    )
    return open_bridge_repositories(history, projection_path, temporary_directory=temporary_directory)
