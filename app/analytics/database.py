"""Initialization and metadata access for the disposable projections file."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from app.persistence.database import ProjectionsSQLite, SQLiteConfigurationError, SQLiteFileChangedError
from app.persistence.migrations import MigrationError, MigrationFileChangedError, MigrationRunner, is_unreadable


# Restore the caller's cache target before handing off the validated reader.
STARTUP_VALIDATION_CACHE_KIB = 512 * 1024
REPORT_WRITE_CACHE_KIB = 128 * 1024


@contextmanager
def startup_validation_cache(connection):
    """Bound the full startup checks' cache and restore before reader handoff."""

    previous = int(connection.execute("PRAGMA cache_size").fetchone()[0])
    target = -STARTUP_VALIDATION_CACHE_KIB
    changed = previous != target

    def restore():
        if changed or int(connection.execute("PRAGMA cache_size").fetchone()[0]) != previous:
            connection.execute(f"PRAGMA cache_size={previous}")
            if int(connection.execute("PRAGMA cache_size").fetchone()[0]) != previous:
                raise SQLiteConfigurationError("analytics_startup_validation_cache_not_restored")

    try:
        if changed:
            connection.execute(f"PRAGMA cache_size={target}")
            if int(connection.execute("PRAGMA cache_size").fetchone()[0]) != target:
                raise SQLiteConfigurationError("analytics_startup_validation_cache_not_set")
        yield
    except BaseException:
        try:
            restore()
        except BaseException:
            # Keep the primary validation/cancellation failure. The owner
            # closes this connection; no validated reader can receive it.
            pass
        raise
    else:
        # A restoration failure after successful checks blocks handoff.
        restore()


@contextmanager
def report_write_cache(connection):
    """Limit the cache used when updating saved report rows."""

    previous = int(connection.execute("PRAGMA cache_size").fetchone()[0])
    target = -REPORT_WRITE_CACHE_KIB
    if previous != target:
        connection.execute(f"PRAGMA cache_size={target}")
    try:
        yield
    finally:
        if previous != target:
            connection.execute(f"PRAGMA cache_size={previous}")


def checked_store_id(connection) -> str:
    """Bind erasure receipts to the current store and its complete set of write guards."""
    rules = connection.execute(
        "SELECT group_concat(sql,char(0)) FROM (SELECT sql FROM sqlite_master WHERE type='trigger' ORDER BY name)"
    ).fetchone()[0]
    identity = connection.execute(
        "SELECT store_id FROM projection_store_identity WHERE singleton=1"
    ).fetchone()
    if (identity is None or connection.execute("PRAGMA user_version").fetchone()[0] != 55
            or connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1
            or not rules or hashlib.sha256(rules.encode()).hexdigest() !=
            "6e5b38c00800fb1d985157de40f7dc0005e1f3c235bc01b0f81db230fbcc7d01"):
        raise ValueError("nlp_erasure_guards_invalid")
    return identity[0]


class ProjectionUpgradeError(MigrationError):
    """Retry the forward migration using the existing database."""


class ReportUpgradeError(ProjectionUpgradeError):
    """Retry with the original projection. A blank store cannot prove a prior choice."""


class GraphRetirementUpgradeError(ProjectionUpgradeError):
    """Graph retirement did not finish in the startup store."""

    def __init__(self):
        super().__init__("graph retirement upgrade incomplete")


def apply_analytics_migration(connection, migration):
    """Apply the same data migration on open and on detached restore."""
    if migration.name not in ("summary_buckets", "conversation_totals"):
        return MigrationRunner._apply(connection, migration)
    from functools import partial
    from app.analytics.summary_buckets import backfill, backfill_conversation_totals

    size, compute = (1, backfill) if migration.name == "summary_buckets" else (3, backfill_conversation_totals)
    connection.create_function(migration.name, size, partial(compute, connection))
    try:
        return MigrationRunner._apply(connection, migration)
    finally:
        connection.create_function(migration.name, size, None)


class _AnalyticsMigrationRunner(MigrationRunner):
    """The analytics store's runner, for its opener and for desktop maintenance."""

    def __init__(self, database, *, contributions=None, **options):
        super().__init__(database, **options)
        self.contributions = contributions

    def _apply(self, connection, migration):
        if migration.name == "retire_built_in_graph":
            # As in the inbox store, the file stays marked until it is compacted.
            migration = replace(migration, sql=f"{migration.sql}\nCREATE VIEW inbox_compaction_pending AS SELECT 1;")
            try:
                return super()._apply(connection, migration)
            except Exception as error:
                self._check_cancellation()
                raise GraphRetirementUpgradeError() from error
        if migration.name in ("analysis_layout", "retire_analysis_generations", "archive_report"):
            try:
                return super()._apply(connection, migration)
            except Exception as error:
                raise ProjectionUpgradeError("analysis migration incomplete") from error
        if migration.name != "findings_reports":
            return apply_analytics_migration(connection, migration)
        try:
            # A file created in the open transaction holds no saved choice.
            if not connection.in_transaction:
                from app.analytics.nlp_report_upgrade import adopt_saved_choices
                adopt_saved_choices(connection, self.contributions)
            super()._apply(connection, migration)
        except Exception as error:
            raise ReportUpgradeError("saved report migration incomplete") from error

    def _compact_graph_retirement(self, connection):
        try:
            super()._compact_graph_retirement(connection)
        except MigrationFileChangedError:
            raise
        except Exception as error:
            self._check_cancellation()
            if is_unreadable(error):
                raise
            raise GraphRetirementUpgradeError() from error

    def _backup(self, source, applied, target_version):
        try:
            return super()._backup(source, applied, target_version)
        except Exception as error:
            if applied:
                raise ProjectionUpgradeError("projection migration backup incomplete") from error
            raise

    @staticmethod
    def _validate_database(connection) -> None:
        with startup_validation_cache(connection):
            MigrationRunner._validate_database(connection)


class ProjectionsDatabase(ProjectionsSQLite):
    """The production projections SQLite file and its migration catalog."""

    def __init__(
        self,
        path: str | Path,
        *,
        busy_timeout_ms: int = 5_000,
        migrations_dir: str | Path | None = None,
        contributions=None,
    ) -> None:
        self._initialize(path, busy_timeout_ms=busy_timeout_ms, migrations_dir=migrations_dir, contributions=contributions)
        self.migration_runner.run()

    @classmethod
    def open_verified(
        cls, path: str | Path, *, busy_timeout_ms: int = 5_000,
        migrations_dir: str | Path | None = None,
        contributions=None,
    ):
        """Complete migrations and consume one protected validation snapshot."""

        database = cls.__new__(cls)
        database._initialize(path, busy_timeout_ms=busy_timeout_ms, migrations_dir=migrations_dir, contributions=contributions)
        def identity(connection):
            # MigrationRunner checked user_version against the ledger. Its
            # read-only callback permits SELECTs, not additional PRAGMAs.
            row = connection.execute(
                "SELECT (SELECT max(version) FROM schema_migrations), schema_identity, store_id "
                "FROM projection_store_identity WHERE singleton=1"
            ).fetchone()
            if row is None:
                raise SQLiteConfigurationError("projection_store_identity_missing")
            return connection._secured_file_identity, tuple(row)

        _, (database.opening_file_identity, database.store_identity) = (
            database.migration_runner.run_with_validated_read(identity)
        )
        return database

    def _initialize(
        self, path: str | Path, *, busy_timeout_ms: int,
        migrations_dir: str | Path | None, contributions=None,
    ) -> None:
        super().__init__(
            path,
            busy_timeout_ms=busy_timeout_ms,
            key_scope="analytics-projection",
        )
        self.migrations_dir = Path(
            migrations_dir or Path(__file__).with_name("sql")
        )
        self.opening_file_identity = None
        self.store_identity = None
        self.migration_runner = _AnalyticsMigrationRunner(
            self,
            migrations_dir=self.migrations_dir,
            contributions=contributions,
        )

    def connect(self, **options):
        connection = super().connect(**options)
        try:
            if (self.opening_file_identity is not None
                    and self.opening_file_identity != connection._secured_file_identity):
                raise SQLiteFileChangedError("analytics_file_replaced")
            # The follower checkpoints its groups of writes. Idle connections
            # share the normal last-operation and removal cleanup.
            connection.execute("PRAGMA wal_autocheckpoint=0")
            if int(connection.execute("PRAGMA wal_autocheckpoint").fetchone()[0]) != 0:
                raise RuntimeError("analytics_wal_autocheckpoint_not_disabled")
            return connection
        except BaseException:
            connection.close()
            raise
