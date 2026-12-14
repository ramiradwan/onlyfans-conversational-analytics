"""Initialization and metadata access for the disposable projections file."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal
from threading import RLock

from app.persistence.database import ProjectionsSQLite
from app.persistence.migrations import MigrationRunner
from app.analytics.opaque_refs import normalize_account_ref


# Restore the caller's cache target before handing off the validated reader.
STARTUP_VALIDATION_CACHE_KIB = 512 * 1024
GENERATION_WRITE_CACHE_KIB = 16 * 1024
GENERATION_VERIFICATION_CACHE_KIB = 32 * 1024
MAX_GENERATION_VERIFICATION_CACHE_KIB = 512 * 1024
# Only the owned, nonmaterializing persisted read uses this larger target.
PERSISTED_GENERATION_READ_CACHE_KIB = 512 * 1024
GENERATION_RETIREMENT_CACHE_KIB = 128 * 1024
MAX_CONTENT_WRITE_CACHE_KIB = 128 * 1024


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
                raise RuntimeError("analytics_startup_validation_cache_not_restored")

    try:
        if changed:
            connection.execute(f"PRAGMA cache_size={target}")
            if int(connection.execute("PRAGMA cache_size").fetchone()[0]) != target:
                raise RuntimeError("analytics_startup_validation_cache_not_set")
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
def generation_verification_cache(connection, *, cache_kib: int = GENERATION_VERIFICATION_CACHE_KIB):
    """Use a bounded local target without changing any other connection's cache."""

    if (type(cache_kib) is not int
            or not 0 < cache_kib <= MAX_GENERATION_VERIFICATION_CACHE_KIB):
        raise ValueError("analytics_verification_cache_target_invalid")
    previous = int(connection.execute("PRAGMA cache_size").fetchone()[0])
    target = -cache_kib
    changed = previous != target

    def restore():
        if changed or int(connection.execute("PRAGMA cache_size").fetchone()[0]) != previous:
            connection.execute(f"PRAGMA cache_size={previous}")
            if int(connection.execute("PRAGMA cache_size").fetchone()[0]) != previous:
                raise RuntimeError("analytics_verification_cache_not_restored")

    try:
        if changed:
            connection.execute(f"PRAGMA cache_size={target}")
            if int(connection.execute("PRAGMA cache_size").fetchone()[0]) != target:
                raise RuntimeError("analytics_verification_cache_not_set")
        yield
    except BaseException:
        try:
            restore()
        except BaseException:
            # Preserve validation/cancellation; the owning connection is closed.
            pass
        raise
    else:
        # Success cannot return validation values through a failed restoration.
        restore()


def content_write_cache_target(record_count: int, *, membership_page_count: int = 0) -> int:
    if type(record_count) is not int or record_count < 0:
        raise ValueError("graph_record_count_invalid")
    if (type(membership_page_count) is not int
            or not 0 <= membership_page_count <= record_count):
        raise ValueError("graph_membership_page_count_invalid")
    return max(GENERATION_WRITE_CACHE_KIB,
               min(MAX_CONTENT_WRITE_CACHE_KIB,
                   (record_count + 1) // 2 + membership_page_count))


@contextmanager
def generation_retirement_cache(connection):
    """Use bounded headroom while synchronously reclaiming retired content."""

    previous = int(connection.execute("PRAGMA cache_size").fetchone()[0])
    target = -GENERATION_RETIREMENT_CACHE_KIB
    if previous != target:
        connection.execute(f"PRAGMA cache_size={target}")
    try:
        yield
    finally:
        if previous != target:
            connection.execute(f"PRAGMA cache_size={previous}")


@contextmanager
def content_write_cache(connection, record_count: int, *, membership_page_count: int = 0):
    """Keep the content writer's working set bounded and local to its connection."""

    previous = int(connection.execute("PRAGMA cache_size").fetchone()[0])
    target = -content_write_cache_target(
        record_count, membership_page_count=membership_page_count)
    if previous != target:
        connection.execute(f"PRAGMA cache_size={target}")
    try:
        yield
    finally:
        if previous != target:
            connection.execute(f"PRAGMA cache_size={previous}")


GenerationStatus = Literal[
    "building", "validated", "activation_pending", "active", "retired"
]


@dataclass(frozen=True, slots=True)
class ProjectionGeneration:
    generation_id: str
    creator_account_id: str
    status: GenerationStatus
    schema_version: int
    build_version: str
    canonical_revision: int
    canonical_content_digest: str
    canonical_high_water_json: str
    pipeline_revision: str
    pipeline_config_digest: str
    pipeline_identity_digest: str
    projection_digest: str | None
    graph_digest: str | None
    node_count: int
    edge_count: int
    activation_intent_id: str | None
    witness_sequence: int | None
    expected_active_generation_id: str | None
    expected_active_revision: int | None
    publication_epoch: str | None
    owner_id: str
    owner_pid: int | None
    owner_process_started_at: str | None
    owner_instance_nonce: str | None
    owner_capability_digest: str
    lease_expires_at: datetime
    started_at: datetime
    validated_at: datetime | None
    activated_at: datetime | None
    retired_at: datetime | None

    @property
    def view_revision(self) -> int | None:
        return self.witness_sequence

    @property
    def account_ref(self) -> str:
        return self.creator_account_id


class _AnalyticsMigrationRunner(MigrationRunner):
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
    def open_with_validated_read(
        cls, path: str | Path, reader, *, busy_timeout_ms: int = 5_000,
        migrations_dir: str | Path | None = None,
        contributions=None,
    ):
        """Complete migrations and consume one protected validation snapshot."""

        database = cls.__new__(cls)
        database._initialize(path, busy_timeout_ms=busy_timeout_ms, migrations_dir=migrations_dir, contributions=contributions)
        _, result = database.migration_runner.run_with_validated_read(reader)
        return database, result

    def _initialize(
        self, path: str | Path, *, busy_timeout_ms: int,
        migrations_dir: str | Path | None, contributions=None,
    ) -> None:
        if contributions is not None:
            self.bind_contribution_origins(contributions.origin_is_live, contributions.origin_epoch,
                                           contributions.origin_snapshot)
        super().__init__(
            path,
            busy_timeout_ms=busy_timeout_ms,
            key_scope="analytics-projection",
        )
        self.migrations_dir = Path(
            migrations_dir or Path(__file__).with_name("sql")
        )
        # Digests of immutable findings whose bytes and full profile were verified.
        self._record_checks = {}, RLock()
        self._wal_anchor_lock = RLock()
        self._wal_anchor = None
        self.migration_runner = _AnalyticsMigrationRunner(
            self,
            migrations_dir=self.migrations_dir,
        )

    def _refresh_connection(self, connection):
        connection.origin_snapshot = getattr(self, '_origin_snapshot', nullcontext)
        connection.record_checks = self._record_checks

    def connect(self):
        connection = super().connect()
        try:
            self._refresh_connection(connection)
            connection.create_function('nlp_origin_live', 5, self._contribution_origin_live)
            connection.create_function('nlp_origin_epoch', 2, self._contribution_origin_epoch)
            connection.execute("PRAGMA wal_autocheckpoint=0")
            if int(connection.execute("PRAGMA wal_autocheckpoint").fetchone()[0]) != 0:
                raise RuntimeError("analytics_wal_autocheckpoint_not_disabled")
            return connection
        except BaseException:
            connection.close()
            raise

    def _contribution_origin_live(self, *identity):
        checker = getattr(self, '_contribution_origin_checker', None)
        try:
            return None if checker is None else checker(*identity)
        except Exception:
            return None

    def _contribution_origin_epoch(self, *identity):
        checker = getattr(self, '_contribution_epoch_checker', None)
        try:
            return None if checker is None else checker(*identity)
        except Exception:
            return None

    def bind_contribution_origins(self, checker, epoch_checker, origin_snapshot=nullcontext):
        """Bind a trusted current canonical owner; no path is read from stored metadata."""
        self._origin_snapshot = origin_snapshot
        self._contribution_origin_checker = checker
        self._contribution_epoch_checker = epoch_checker

    def retain_wal_anchor(self) -> None:
        """Keep one idle connection open so commits never own last-close checkpointing."""

        with self._wal_anchor_lock:
            if self._wal_anchor is None:
                self._wal_anchor = self.connect()

    def passive_wal_checkpoint(self):
        """Checkpoint opportunistically without blocking active readers or writers."""

        with self._wal_anchor_lock:
            connection = self._wal_anchor
            if connection is None:
                return None
            row = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            return None if row is None else tuple(row)

    def release_wal_anchor(self) -> None:
        """Checkpoint then release the scheduler-lifetime WAL anchor."""

        with self._wal_anchor_lock:
            connection = self._wal_anchor
            self._wal_anchor = None
        if connection is None:
            return
        try:
            connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        finally:
            connection.close()

    def active_generation(self, creator_account_id: str) -> ProjectionGeneration | None:
        partition_ref = normalize_account_ref(creator_account_id)
        with self.read() as connection:
            row = connection.execute(
                """
                SELECT * FROM projection_generations
                WHERE creator_account_id = ? AND status = 'active'
                """,
                (partition_ref,),
            ).fetchone()
            return None if row is None else generation_from_row(row)

    def generation(self, generation_id: str) -> ProjectionGeneration | None:
        with self.read() as connection:
            row = connection.execute(
                "SELECT * FROM projection_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            return None if row is None else generation_from_row(row)

    def generations(self, creator_account_id: str) -> list[ProjectionGeneration]:
        partition_ref = normalize_account_ref(creator_account_id)
        with self.read() as connection:
            return [
                generation_from_row(row)
                for row in connection.execute(
                    """
                    SELECT * FROM projection_generations
                    WHERE creator_account_id = ?
                    ORDER BY started_at, generation_id
                    """,
                    (partition_ref,),
                )
            ]

    def store_identity(self, *, connection=None) -> tuple[int, str, str, str | None]:
        """Return cheap file/schema/store/active-witness identity metadata."""

        with self.read() if connection is None else nullcontext(connection) as connection:
            row = connection.execute(
                "SELECT store_id, schema_identity FROM projection_store_identity WHERE singleton=1"
            ).fetchone()
            if row is None:
                raise RuntimeError("projection_store_identity_missing")
            active = connection.execute(
                """
                SELECT generation_id, witness_sequence FROM projection_generations
                WHERE status='active' ORDER BY creator_account_id
                """
            ).fetchall()
            witness = "|".join(
                f"{item['generation_id']}:{item['witness_sequence']}" for item in active
            ) or None
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            return version, row["schema_identity"], row["store_id"], witness


def generation_from_row(row) -> ProjectionGeneration:
    return ProjectionGeneration(
        generation_id=row["generation_id"],
        creator_account_id=row["creator_account_id"],
        status=row["status"],
        schema_version=int(row["schema_version"]),
        build_version=row["build_version"],
        canonical_revision=int(row["canonical_revision"]),
        canonical_content_digest=row["canonical_content_digest"],
        canonical_high_water_json=row["canonical_high_water_json"],
        pipeline_revision=row["pipeline_revision"],
        pipeline_config_digest=row["pipeline_config_digest"],
        pipeline_identity_digest=row["pipeline_identity_digest"],
        projection_digest=row["projection_digest"],
        graph_digest=row["graph_digest"],
        node_count=int(row["node_count"]),
        edge_count=int(row["edge_count"]),
        activation_intent_id=row["activation_intent_id"],
        witness_sequence=(
            int(row["witness_sequence"])
            if row["witness_sequence"] is not None
            else None
        ),
        expected_active_generation_id=row["expected_active_generation_id"],
        expected_active_revision=(
            int(row["expected_active_revision"])
            if row["expected_active_revision"] is not None
            else None
        ),
        publication_epoch=row["publication_epoch"],
        owner_id=row["owner_id"],
        owner_pid=(None if row["owner_pid"] is None else int(row["owner_pid"])),
        owner_process_started_at=row["owner_process_started_at"],
        owner_instance_nonce=row["owner_instance_nonce"],
        owner_capability_digest=row["owner_capability_digest"],
        lease_expires_at=datetime.fromisoformat(row["lease_expires_at"]),
        started_at=datetime.fromisoformat(row["started_at"]),
        validated_at=(
            datetime.fromisoformat(row["validated_at"])
            if row["validated_at"] is not None
            else None
        ),
        activated_at=(
            datetime.fromisoformat(row["activated_at"])
            if row["activated_at"] is not None
            else None
        ),
        retired_at=(
            datetime.fromisoformat(row["retired_at"])
            if row["retired_at"] is not None
            else None
        ),
    )
