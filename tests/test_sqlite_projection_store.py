from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import pytest

from app.analytics.errors import (
    CanonicalRevisionChanged,
    ProjectionBuildCancelled,
    ProjectionStorageUnavailable,
)
from app.analytics.graph_identity import graph_id
from app.analytics.graph_privacy import graph_content_digest
from app.analytics.graph_store import GraphDeadlineExceeded, GraphStoreError
from app.analytics.database import ProjectionsDatabase
from app.analytics.factory import create_analytics_stores
from app.analytics.identity import CanonicalIdentity, canonical_identity
from app.analytics.licensed_pipeline import LicensedAnalyticsPipeline, _auth_store
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.opaque_refs import account_ref, validated_account_ref
from app.analytics.pipeline import AnalyticsPipeline
from app.analytics.resilient_projection_store import (
    LazySQLiteAnalyticsProjectionStore,
)
from app.analytics.scheduling import InProcessProjectionScheduler
from app.analytics.sqlite_projection_store import (
    ProjectionValidationError,
    SQLiteAnalyticsProjectionStore,
)
from app.analytics.sqlite_graph_store import SQLiteGraphGenerationWriter
from app.core.config import Settings, settings
from app.models.analytics import (
    AvailabilityStatus,
    GraphAlgorithmBounds,
    GraphNode,
    GraphNodeKind,
    RebuildArtifact,
)
from app.persistence import sqlite_api as sqlite3
from app.persistence.database import LocalSQLite, SQLiteConfigurationError
from app.persistence.factory import CanonicalRepositories, create_canonical_repositories
from app.persistence.history import HistoryRepository, StreamKey
from app.persistence.migrations import MigrationLockError
from app.persistence.projection_activation import ProjectionActivationConflict
from app.protocol.payloads import (
    IngestSnapshotBeginPayload,
    IngestSnapshotChunkPayload,
    IngestSnapshotCommitPayload,
    SnapshotRecordCounts,
)

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


FIXTURES = Path(__file__).parent / "fixtures" / "analytics"
WORKER = Path(__file__).with_name("projection_crash_worker.py")
CONCURRENT_WORKER = Path(__file__).with_name("projection_concurrent_worker.py")


def history_source_for(repositories: CanonicalRepositories) -> HistoryAnalyticsSource:
    return HistoryAnalyticsSource(repositories.history)


def identity_reader(repositories: CanonicalRepositories):
    history_source = history_source_for(repositories)

    def read(account_id: str) -> CanonicalIdentity | None:
        if not history_source.account_exists(account_id):
            return None
        return canonical_identity(history_source.account_read_model(account_id))

    return read


def prepare_empty_canonical(path: Path) -> CanonicalRepositories:
    repositories = create_canonical_repositories(
        "sqlite",
        canonical_path=path,
    )
    assert repositories.database is not None
    if not history_source_for(repositories).account_exists("account-a"):
        with repositories.database.transaction() as connection:
            connection.execute(
                "INSERT INTO account_heads(creator_account_id, updated_at)"
                " VALUES ('account-a', '2026-07-19T00:00:00+00:00')"
            )
    return repositories


def make_store(
    path: Path,
    repositories: CanonicalRepositories,
    *,
    lease_seconds: float = 120.0,
    rollback_retention: int = 1,
    gc_batch_size: int = 8,
) -> SQLiteAnalyticsProjectionStore:
    return SQLiteAnalyticsProjectionStore(
        path,
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        lease_seconds=lease_seconds,
        rollback_retention=rollback_retention,
        gc_batch_size=gc_batch_size,
    )


def advance(repositories: CanonicalRepositories, revision: int) -> None:
    assert repositories.database is not None
    with repositories.database.transaction() as connection:
        connection.execute(
            """
            UPDATE account_heads SET canonical_revision=?
            WHERE creator_account_id='account-a'
            """,
            (revision,),
        )


def pipeline_for(
    repositories: CanonicalRepositories, store: SQLiteAnalyticsProjectionStore
) -> AnalyticsPipeline:
    return AnalyticsPipeline(
        history_source_for(repositories),
        projections=store,
        graph=store.graph,
    )


def test_projection_database_path_has_a_separate_default(monkeypatch) -> None:
    monkeypatch.delenv("PROJECTION_DATABASE_PATH", raising=False)
    configured = Settings(_env_file=None)
    assert configured.projection_database_path == Path("projections.sqlite3")
    assert configured.projection_database_path != configured.canonical_database_path


def test_analytics_projection_connections_disable_wal_autocheckpoint(tmp_path: Path) -> None:
    database = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    with database.read() as connection:
        assert connection.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_scheduler_epoch_retains_and_releases_wal_anchor(tmp_path: Path) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics.sqlite3", repositories)
    pipeline = pipeline_for(repositories, store)
    scheduler = InProcessProjectionScheduler(
        pipeline, worker_count=1, queue_capacity=2, reconciliation_interval=30
    )

    assert store.database.open_connection_count(store.database.path) == 0
    await scheduler.start(recover=False)
    assert store.database.open_connection_count(store.database.path) == 1
    checkpoint = store.passive_wal_checkpoint()
    assert checkpoint is not None and len(checkpoint) == 3
    assert await scheduler.close(timeout=5)
    assert store.database.open_connection_count(store.database.path) == 0


def licensed_epoch_stores(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "auth_database_path", tmp_path / "auth.sqlite3")
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics.sqlite3", repositories)
    auth = _auth_store(str(settings.auth_database_path.resolve())).database
    return repositories, store, auth


def licensed_pipeline_for(
    repositories: CanonicalRepositories, store: SQLiteAnalyticsProjectionStore
) -> LicensedAnalyticsPipeline:
    return LicensedAnalyticsPipeline(
        history_source_for(repositories), projections=store, graph=store.graph
    )


def auth_connections(auth) -> int:
    return LocalSQLite.open_connection_count(auth.path)


def file_size(path: Path) -> int:
    with path.open("rb") as stream:
        return stream.seek(0, os.SEEK_END)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["close", "abort"])
async def test_licensed_scheduler_keeps_one_idle_auth_connection(
    tmp_path: Path, monkeypatch, ending: str
) -> None:
    repositories, store, auth = licensed_epoch_stores(tmp_path, monkeypatch)
    scheduler = InProcessProjectionScheduler(
        licensed_pipeline_for(repositories, store),
        worker_count=1,
        queue_capacity=2,
        reconciliation_interval=30,
    )

    await scheduler.start(recover=False)
    assert auth_connections(auth) == 1
    with auth.read() as connection:
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
    assert auth_connections(auth) == 1
    assert Path(f"{auth.path}-wal").exists()
    if ending == "close":
        assert await scheduler.close(timeout=5)
    else:
        scheduler.abort()
        await asyncio.sleep(0)
    assert auth_connections(auth) == 0
    for suffix in ("", "-wal", "-shm"):
        path = Path(f"{auth.path}{suffix}")
        if path.exists():
            moved = path.with_name(f"{path.name}.moved")
            os.replace(path, moved)
            moved.unlink()
    assert not auth.path.exists()


@pytest.mark.parametrize("ending", ["revoke", "close_projection_storage"])
def test_licensed_epoch_owner_releases_auth_connection(
    tmp_path: Path, monkeypatch, ending: str
) -> None:
    repositories, store, auth = licensed_epoch_stores(tmp_path, monkeypatch)
    pipeline = licensed_pipeline_for(repositories, store)
    epoch = pipeline.open_publication_epoch(
        "owner-a", "capability-a", retain_fence_connection=True
    )
    revoked = False
    try:
        assert auth_connections(auth) == 1
        if ending == "revoke":
            pipeline.revoke_publication_epoch(epoch, "owner-a", "capability-a")
            revoked = True
        else:
            pipeline.close_projection_storage()
        assert auth_connections(auth) == 0
    finally:
        if not revoked:
            pipeline.revoke_publication_epoch(epoch, "owner-a", "capability-a")


def test_each_licensed_epoch_owner_closes_only_its_auth_connection(
    tmp_path: Path, monkeypatch
) -> None:
    repositories, store, auth = licensed_epoch_stores(tmp_path, monkeypatch)
    first = licensed_pipeline_for(repositories, store)
    second = licensed_pipeline_for(repositories, store)
    one = first.open_publication_epoch(
        "owner-a", "capability-a", retain_fence_connection=True
    )
    two = second.open_publication_epoch(
        "owner-b", "capability-b", retain_fence_connection=True
    )
    assert auth_connections(auth) == 2
    first.revoke_publication_epoch(one, "owner-a", "capability-a")
    assert auth_connections(auth) == 1
    second.revoke_publication_epoch(two, "owner-b", "capability-b")
    assert auth_connections(auth) == 0


@pytest.mark.parametrize("failure", ["fence", "findings_anchor"])
def test_licensed_epoch_setup_failure_releases_auth_connection(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    repositories, store, auth = licensed_epoch_stores(tmp_path, monkeypatch)
    pipeline = licensed_pipeline_for(repositories, store)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("injected setup failure")

    if failure == "fence":
        monkeypatch.setattr(store.activation, "prepare_publication_epoch_fence", fail)
    else:
        monkeypatch.setattr(store.database, "retain_wal_anchor", fail)
    with pytest.raises(sqlite3.OperationalError, match="injected setup failure"):
        pipeline.open_publication_epoch(
            "owner-a", "capability-a", retain_fence_connection=True
        )
    assert auth_connections(auth) == 0
    assert store.database.open_connection_count(store.database.path) == 0


@pytest.mark.parametrize(
    "failure", [SQLiteConfigurationError, sqlite3.OperationalError, OSError]
)
def test_licensed_epoch_opens_without_auth_connection_after_open_failure(
    tmp_path: Path, monkeypatch, failure: type[Exception]
) -> None:
    repositories, store, auth = licensed_epoch_stores(tmp_path, monkeypatch)
    pipeline = licensed_pipeline_for(repositories, store)
    connect = auth.connect
    failures = [failure("injected open failure")]

    def connect_after_failure():
        if failures:
            raise failures.pop()
        return connect()

    monkeypatch.setattr(auth, "connect", connect_after_failure)
    epoch = pipeline.open_publication_epoch(
        "owner-a", "capability-a", retain_fence_connection=True
    )
    assert not failures
    assert auth_connections(auth) == 0
    pipeline.revoke_publication_epoch(epoch, "owner-a", "capability-a")
    epoch = pipeline.open_publication_epoch(
        "owner-a", "capability-a", retain_fence_connection=True
    )
    assert auth_connections(auth) == 1
    pipeline.revoke_publication_epoch(epoch, "owner-a", "capability-a")
    assert auth_connections(auth) == 0


def test_licensed_epoch_opens_without_auth_connection_when_the_store_is_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    repositories, store, auth = licensed_epoch_stores(tmp_path, monkeypatch)
    pipeline = licensed_pipeline_for(repositories, store)

    def unavailable(path: str):
        raise MigrationLockError("injected store failure")

    monkeypatch.setattr("app.analytics.licensed_pipeline._auth_store", unavailable)
    epoch = pipeline.open_publication_epoch(
        "owner-a", "capability-a", retain_fence_connection=True
    )
    assert auth_connections(auth) == 0
    pipeline.revoke_publication_epoch(epoch, "owner-a", "capability-a")
    assert store.database.open_connection_count(store.database.path) == 0


def test_licensed_epoch_open_raises_an_unexpected_auth_connection_error(
    tmp_path: Path, monkeypatch
) -> None:
    repositories, store, auth = licensed_epoch_stores(tmp_path, monkeypatch)
    pipeline = licensed_pipeline_for(repositories, store)

    def defect():
        raise RuntimeError("injected defect")

    monkeypatch.setattr(auth, "connect", defect)
    with pytest.raises(RuntimeError, match="injected defect"):
        pipeline.open_publication_epoch(
            "owner-a", "capability-a", retain_fence_connection=True
        )
    assert auth_connections(auth) == 0
    assert store.database.open_connection_count(store.database.path) == 0


def test_licensed_epoch_auth_connection_holds_no_transaction(
    tmp_path: Path, monkeypatch
) -> None:
    repositories, store, auth = licensed_epoch_stores(tmp_path, monkeypatch)
    pipeline = licensed_pipeline_for(repositories, store)
    epoch = pipeline.open_publication_epoch(
        "owner-a", "capability-a", retain_fence_connection=True
    )
    try:
        assert auth_connections(auth) == 1
        with closing(auth.connect()) as writer:
            writer.execute("CREATE TABLE anchor_probe (value INTEGER)")
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO anchor_probe VALUES (1)")
            writer.execute("COMMIT")
            busy = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        assert busy == 0
        assert auth_connections(auth) == 1
        assert file_size(Path(f"{auth.path}-wal")) == 0
    finally:
        pipeline.revoke_publication_epoch(epoch, "owner-a", "capability-a")


def test_licensed_epoch_auth_log_resets_while_connection_is_held(
    tmp_path: Path, monkeypatch
) -> None:
    repositories, store, auth = licensed_epoch_stores(tmp_path, monkeypatch)
    pipeline = licensed_pipeline_for(repositories, store)
    epoch = pipeline.open_publication_epoch(
        "owner-a", "capability-a", retain_fence_connection=True
    )
    wal = Path(f"{auth.path}-wal")
    try:
        with closing(auth.connect()) as writer:
            # A four-page threshold on this writer shows the log reset within a few commits.
            writer.execute("PRAGMA wal_autocheckpoint = 4")
            frame = int(writer.execute("PRAGMA page_size").fetchone()[0]) + 24
            writer.execute("CREATE TABLE anchor_probe (value INTEGER)")
            largest = 0
            for value in range(64):
                writer.execute("INSERT INTO anchor_probe VALUES (?)", (value,))
                largest = max(largest, file_size(wal))
        assert auth_connections(auth) == 1
        assert largest <= 32 + 16 * frame
    finally:
        pipeline.revoke_publication_epoch(epoch, "owner-a", "capability-a")


@pytest.mark.asyncio
async def test_scheduler_recovery_publishes_sqlite_once_through_owned_executor(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    scheduler = InProcessProjectionScheduler(
        pipeline_for(repositories, store), worker_count=2, queue_capacity=4
    )
    await scheduler.start(recover=True)
    state = await scheduler.wait("account-a")
    assert state.availability is AvailabilityStatus.AVAILABLE
    first = store.database.active_generation("account-a")
    assert first is not None

    await scheduler.start(recover=True)
    assert store.database.active_generation("account-a") == first
    assert len(store.database.generations("account-a")) == 1
    assert await scheduler.close(timeout=2)


@pytest.mark.asyncio
async def test_publication_storage_failure_does_not_strand_startup_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.analytics.retention_store import RetentionBoundSQLiteAnalyticsProjectionStore

    canonical_path = tmp_path / "canonical.sqlite3"
    repositories = prepare_empty_canonical(canonical_path)
    source = history_source_for(repositories)
    (account, revision), = source.account_revisions()
    stores = create_analytics_stores(
        "sqlite",
        projections_path=tmp_path / "analytics-projections.sqlite3",
        canonical_path=canonical_path,
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        lazy=True,
    )
    storage = stores.projections
    scheduler = InProcessProjectionScheduler(
        AnalyticsPipeline(source, projections=storage, graph=stores.graph), reconciliation_interval=0,
    )
    attempts = 0
    publish = RetentionBoundSQLiteAnalyticsProjectionStore.publish_generation

    def fail_first_publish(store, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("database is locked")
        return publish(store, *args, **kwargs)

    monkeypatch.setattr(RetentionBoundSQLiteAnalyticsProjectionStore, "publish_generation", fail_first_publish)
    try:
        await scheduler.reconcile_once()
        worker_results = await asyncio.gather(*scheduler._workers, return_exceptions=True)
        failure = scheduler.state(account)
        assert storage.database is None

        for _ in range(2):
            await scheduler.reconcile_once()
            await asyncio.gather(*scheduler._workers)
        assert storage.startup_readiness() == "ready"
        after_rescans = (scheduler.startup_readiness(account), scheduler.startup_readiness("empty"))

        await scheduler.request_recovery(account, revision)
        await scheduler._recovery_task
        await scheduler.schedule(account, revision, force=True)
        await asyncio.gather(*scheduler._workers)

        assert (scheduler.startup_readiness(account), scheduler.startup_readiness("empty")) == ("ready", "ready")
        assert after_rescans == ("ready", "ready")
        assert worker_results == [None]
        assert failure.reason_code == "analytics_projection_storage_unavailable"
        assert attempts == 3
        assert scheduler.retained_account_count == scheduler.pending_worker_count == 0
        assert not scheduler._pending
    finally:
        assert await scheduler.close()


def test_projection_and_graph_survive_restart_with_exact_completed_witness(
    tmp_path: Path,
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projections_path = tmp_path / "analytics-projections.sqlite3"
    repositories = prepare_empty_canonical(canonical_path)
    stores = create_analytics_stores(
        "sqlite",
        projections_path=projections_path,
        canonical_path=canonical_path,
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
    )
    pipeline = AnalyticsPipeline(
        history_source_for(repositories),
        projections=stores.projections,
        graph=stores.graph,
    )
    first = pipeline.project_account("account-a")

    assert first.changed and stores.database is not None
    active = stores.database.active_generation("account-a")
    assert active is not None and active.status == "active"
    expected_identity = identity_reader(repositories)("account-a")
    assert expected_identity is not None
    assert active.canonical_revision == expected_identity.revision
    assert active.canonical_content_digest == expected_identity.content_digest
    watermark = json.loads(active.canonical_high_water_json)
    from app.analytics.source_tokens import publication_cut
    with repositories.database.read_snapshot() as db:
        assert tuple(watermark.pop("cut")) == publication_cut(db, "account-a")
        assert watermark.pop("source_schema") == db.execute("PRAGMA schema_version").fetchone()[0]
    assert watermark.pop("removals") == []
    assert watermark == {
        "source_rows": 1,
        "view_revision": expected_identity.revision,
    }
    assert active.projection_digest == first.artifact.projection.content_digest
    assert active.graph_digest
    intent = repositories.projection_activation.get(active.generation_id)
    assert intent is not None and intent.state == "completed"
    assert intent.graph_digest == active.graph_digest
    assert intent.pipeline_identity_digest == active.pipeline_identity_digest

    restarted_repositories = prepare_empty_canonical(canonical_path)
    restarted = make_store(projections_path, restarted_repositories)
    second = pipeline_for(restarted_repositories, restarted).project_account(
        "account-a"
    )
    assert not second.changed
    assert second.artifact == first.artifact


def test_canonical_advance_immediately_hides_stale_projection_and_graph(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    pipeline_for(repositories, store).project_account("account-a")
    assert store.get("account-a") is not None
    partition_ref = account_ref("account-a")
    assert store.graph.nodes(partition_ref)

    advance(repositories, 1)
    assert store.get("account-a") is None
    assert store.graph.nodes(partition_ref) == []
    assert store.graph.partition_revision(partition_ref) is None


def test_production_graph_mutators_cannot_touch_active_generation(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    pipeline = pipeline_for(repositories, store)
    pipeline._uses_analysis_facts = False
    pipeline.project_account("account-a")
    active = store.database.active_generation("account-a")
    partition_ref = account_ref("account-a")
    nodes = store.graph.nodes(partition_ref)
    edges = store.graph.edges(partition_ref)
    assert active is not None and nodes

    assert not hasattr(store.graph, "upsert_node")
    assert not hasattr(store.graph, "upsert_edge")
    assert not hasattr(store.graph, "replace_partition")
    assert not hasattr(store.graph, "clear_partition")
    assert store.database.active_generation("account-a") == active


def test_production_graph_deadline_includes_active_identity_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    pipeline_for(repositories, store).project_account("account-a")
    original = store.canonical_identity_reader

    def delayed_identity_read(*args, **kwargs):
        time.sleep(0.02)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "canonical_identity_reader", delayed_identity_read)
    with pytest.raises(GraphDeadlineExceeded, match="graph_deadline_exceeded"):
        store.graph.compute_centrality(
            account_ref("account-a"),
            algorithm="degree",
            bounds=GraphAlgorithmBounds(
                creator_account_id=account_ref("account-a"),
                start_time=datetime(1970, 1, 1, tzinfo=timezone.utc),
                end_time=datetime(2100, 1, 1, tzinfo=timezone.utc),
                max_hops=1,
                max_nodes=1,
                max_edges=1,
                wall_clock_ms=1,
                include_timeless=True,
            ),
            seed=47,
        )


def test_canonical_and_projection_paths_must_be_distinct(tmp_path: Path) -> None:
    repositories = create_canonical_repositories("memory")
    path = tmp_path / "one.sqlite3"
    with pytest.raises(ValueError, match="separate files"):
        create_analytics_stores(
            "sqlite",
            projections_path=path,
            canonical_path=path,
            activation=repositories.projection_activation,
            canonical_identity_reader=lambda account_id: None,
        )


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
@pytest.mark.parametrize(
    "crash_stage",
    [
        "built",
        "validated",
        "canonical_intent_reserved",
        "intent_reserved",
        "canonical_completed",
        "activated",
    ],
)
def test_subprocess_crash_reopen_at_every_activation_boundary(
    tmp_path: Path, crash_stage: str
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projections_path = tmp_path / "analytics-projections.sqlite3"
    prepare_empty_canonical(canonical_path)
    result = subprocess.run(
        [
            sys.executable,
            str(WORKER),
            crash_stage,
            str(canonical_path),
            str(projections_path),
        ],
        cwd=Path(__file__).parents[1],
        check=False,
        timeout=15,
    )
    assert result.returncode == 91

    repositories = prepare_empty_canonical(canonical_path)
    reopened = make_store(projections_path, repositories, lease_seconds=1.0)
    if crash_stage in {"built", "validated"}:
        generations = reopened.database.generations("account-a")
        # Positive dead-owner detection may accelerate reclaim; the bounded
        # lease remains the portable fallback on platforms where process
        # liveness cannot be proven immediately.
        if crash_stage == "built":
            assert [generation.status for generation in generations] in ([], ["building"])
        else:
            assert len(generations) == 1
            assert generations[0].status in {"retired", "validated"}
        assert reopened.get("account-a") is None
        time.sleep(1.05)
        recovered = make_store(projections_path, repositories, lease_seconds=1.0)
        generations = recovered.database.generations("account-a")
        expected = [] if crash_stage == "built" else ["retired"]
        assert [generation.status for generation in generations] == expected
    else:
        active = reopened.database.active_generation("account-a")
        assert active is not None
        assert reopened.get("account-a") is not None
        assert repositories.projection_activation.pending() == []


def test_reserved_activation_is_cancelled_after_advance_and_reopen(
    tmp_path: Path,
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projections_path = tmp_path / "analytics-projections.sqlite3"
    prepare_empty_canonical(canonical_path)
    result = subprocess.run(
        [
            sys.executable,
            str(WORKER),
            "intent_reserved",
            str(canonical_path),
            str(projections_path),
        ],
        cwd=Path(__file__).parents[1],
        check=False,
        timeout=15,
    )
    assert result.returncode == 91
    repositories = prepare_empty_canonical(canonical_path)
    pending = repositories.projection_activation.pending()
    assert len(pending) == 1
    advance(repositories, 1)

    reopened = make_store(projections_path, repositories)
    cancelled = repositories.projection_activation.get(pending[0].generation_id)
    assert cancelled is not None and cancelled.state == "cancelled"
    assert reopened.database.active_generation("account-a") is None
    assert reopened.get("account-a") is None


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
def test_concurrent_process_cannot_retire_live_build_or_rollback_winner(
    tmp_path: Path,
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projections_path = tmp_path / "analytics-projections.sqlite3"
    ready = tmp_path / "writer.ready"
    release = tmp_path / "writer.release"
    prepare_empty_canonical(canonical_path)
    process = subprocess.Popen(
        [
            sys.executable,
            str(CONCURRENT_WORKER),
            str(canonical_path),
            str(projections_path),
            str(ready),
            str(release),
        ],
        cwd=Path(__file__).parents[1],
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and process.poll() is None:
            if time.monotonic() >= deadline:
                pytest.fail("first projection writer did not reach the durable boundary")
            time.sleep(0.01)
        assert process.poll() is None

        repositories = prepare_empty_canonical(canonical_path)
        competing = make_store(
            projections_path, repositories, lease_seconds=10
        )
        generations = competing.database.generations("account-a")
        assert len(generations) == 1 and generations[0].status == "building"
        with pytest.raises(ProjectionActivationConflict):
            competing.discard_generation(generations[0].generation_id)
        winner = pipeline_for(repositories, competing).project_account("account-a")
        winner_generation = competing.database.active_generation("account-a")
        assert winner.changed and winner_generation is not None

        release.write_text("release\n", encoding="utf-8")
        assert process.wait(timeout=15) == 92
        recovered = make_store(projections_path, repositories, lease_seconds=10)
        active = recovered.database.active_generation("account-a")
        assert active is not None
        assert active.generation_id == winner_generation.generation_id
        assert sum(
            item.status == "active"
            for item in recovered.database.generations("account-a")
        ) == 1
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_copied_persisted_owner_fields_without_capability_cannot_write(
    tmp_path: Path,
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projection_path = tmp_path / "analytics-projections.sqlite3"
    repositories = prepare_empty_canonical(canonical_path)

    class StopBeforeValidation(RuntimeError):
        pass

    def stop_at_built(stage: str, generation_id: str) -> None:
        del generation_id
        if stage == "built":
            raise StopBeforeValidation()

    original = SQLiteAnalyticsProjectionStore(
        projection_path,
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        crash_hook=stop_at_built,
        owner_id="copied-owner-id",
        lease_seconds=30,
    )
    with pytest.raises(StopBeforeValidation):
        pipeline_for(repositories, original).build_candidate("account-a")
    generation = original.database.generations("account-a")[0]
    assert generation.status == "building"

    copied = SQLiteAnalyticsProjectionStore(
        projection_path,
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        reconcile=False,
        owner_id=generation.owner_id,
        lease_seconds=30,
    )
    assert copied.build_owner.persisted_identity[:-1] == (
        generation.owner_id,
        generation.owner_pid,
        generation.owner_process_started_at,
        generation.owner_instance_nonce,
    )
    assert copied.build_owner.capability_digest != generation.owner_capability_digest

    with pytest.raises(ProjectionActivationConflict):
        copied.discard_generation(generation.generation_id)
    attacker_writer = SQLiteGraphGenerationWriter(
        copied.database,
        generation_id=generation.generation_id,
        partition_key=generation.account_ref,
        owner=copied.build_owner,
        lease_seconds=30,
    )
    with pytest.raises(GraphStoreError, match="graph_generation_ownership_lost"):
        attacker_writer.refresh()

    original_writer = SQLiteGraphGenerationWriter(
        original.database,
        generation_id=generation.generation_id,
        partition_key=generation.account_ref,
        owner=original.build_owner,
        lease_seconds=30,
    )
    original_writer.refresh()


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
def test_50000_node_stage_renews_short_writer_lease_through_validation(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(
        tmp_path / "analytics-projections.sqlite3",
        repositories,
        lease_seconds=0.5,
    )
    from app.analytics.graph_projection import RelationshipGraphProjector

    occurred_at = datetime.now(timezone.utc)
    nodes = [
        GraphNode(
            node_id=graph_id(validated_account_ref(account_ref("account-a")), "message", f"bulk-{index}"),
            partition_key=account_ref("account-a"),
            kind=GraphNodeKind.MESSAGE,
            occurred_at=occurred_at,
            properties={"character_count": 1},
        )
        for index in range(50_000)
    ]

    class BulkProjector(RelationshipGraphProjector):
        def batches(self, *args, **kwargs):
            yield nodes, []

    pipeline = AnalyticsPipeline(history_source_for(repositories), projections=store, graph_projector=BulkProjector())
    canonical = pipeline.source.account_read_model("account-a")
    artifact = pipeline._build("account-a", canonical, projection_generation=1)
    identity = canonical_identity(canonical)

    started = time.monotonic()
    generation_id = store.stage_artifact(
        artifact,
        creator_account_id="account-a",
        canonical_identity=identity,
    )
    assert time.monotonic() - started > store.lease_seconds
    generation = store.database.generation(generation_id)
    assert generation is not None and generation.status == "validated"
    assert generation.node_count == 50_000


@pytest.mark.parametrize("damage", ["null_local_intent", "missing", "cancelled"])
def test_startup_quarantines_active_generation_without_exact_witness(
    tmp_path: Path, damage: str
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    pipeline = pipeline_for(repositories, store)
    pipeline._uses_analysis_facts = False
    pipeline.project_account("account-a")
    active = store.database.active_generation("account-a")
    assert active is not None and repositories.database is not None

    if damage == "null_local_intent":
        with store.database.transaction() as connection:
            connection.execute("DROP TRIGGER projection_generation_witness_immutable")
            connection.execute(
                """
                UPDATE projection_generations SET activation_intent_id=NULL
                WHERE generation_id=?
                """,
                (active.generation_id,),
            )
    elif damage == "missing":
        with repositories.database.transaction() as connection:
            connection.execute(
                "DELETE FROM analytics_projection_activation_intents WHERE generation_id=?",
                (active.generation_id,),
            )
    else:
        with repositories.database.transaction() as connection:
            connection.execute(
                "DROP TRIGGER analytics_projection_activation_state_is_terminal"
            )
            connection.execute(
                """
                UPDATE analytics_projection_activation_intents
                SET state='cancelled', cancelled_at=? WHERE generation_id=?
                """,
                (datetime.now(timezone.utc).isoformat(), active.generation_id),
            )

    reopened = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    assert reopened.database.active_generation("account-a") is None
    assert reopened.get("account-a") is None


def test_tampered_pending_generation_is_cancelled_and_never_activated(
    tmp_path: Path,
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projections_path = tmp_path / "analytics-projections.sqlite3"
    prepare_empty_canonical(canonical_path)
    result = subprocess.run(
        [
            sys.executable,
            str(WORKER),
            "intent_reserved",
            str(canonical_path),
            str(projections_path),
            "--owned-graph",
        ],
        cwd=Path(__file__).parents[1],
        check=False,
        timeout=15,
    )
    assert result.returncode == 91
    repositories = prepare_empty_canonical(canonical_path)
    pending = repositories.projection_activation.pending()[0]
    database = ProjectionsDatabase(projections_path)
    with database.transaction() as connection:
        connection.execute("DROP TRIGGER graph_node_building_update")
        connection.execute(
            """
            UPDATE graph_nodes SET properties_json='{"character_count":999}'
            WHERE generation_id=? AND node_id=(
                SELECT MIN(node_id) FROM graph_nodes WHERE generation_id=?
            )
            """,
            (pending.generation_id, pending.generation_id),
        )
    reopened = make_store(projections_path, repositories)
    assert reopened.database.active_generation("account-a") is None
    assert reopened.get("account-a") is None
    witness = repositories.projection_activation.get(pending.generation_id)
    assert witness is not None and witness.state == "cancelled"


def test_active_rows_are_schema_immutable_and_digest_checked_on_read(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    pipeline = pipeline_for(repositories, store)
    pipeline._uses_analysis_facts = False
    pipeline.project_account("account-a")
    active = store.database.active_generation("account-a")
    assert active is not None
    statement = """
        UPDATE graph_nodes SET properties_json='{"character_count":999}'
        WHERE generation_id=? AND node_id=(
            SELECT MIN(node_id) FROM graph_nodes WHERE generation_id=?
        )
    """
    with store.database.transaction() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="projection_child_write_blocked"):
            connection.execute(statement, (active.generation_id, active.generation_id))
    with store.database.transaction() as connection:
        connection.execute("DROP TRIGGER graph_node_building_update")
        connection.execute(statement, (active.generation_id, active.generation_id))
    with pytest.raises(ProjectionValidationError):
        store.get("account-a")


def test_concurrent_generation_cas_prevents_delayed_replacement(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    pipeline = pipeline_for(repositories, store)
    pipeline.project_account("account-a")
    advance(repositories, 1)
    first = pipeline.build_candidate("account-a")
    delayed = pipeline.build_candidate("account-a")
    assert pipeline.publish_candidate(first).changed
    with pytest.raises(ProjectionActivationConflict, match="active generation changed"):
        pipeline.publish_candidate(delayed)
    active = store.database.active_generation("account-a")
    assert active is not None and active.canonical_revision == 1
    pipeline.discard_candidate(delayed)


def test_delayed_lower_revision_cannot_rollback_newer_generation(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    pipeline = pipeline_for(repositories, store)
    delayed_revision_zero = pipeline.build_candidate("account-a")
    advance(repositories, 1)
    current = pipeline.build_candidate("account-a")
    pipeline.publish_candidate(current)
    with pytest.raises(ProjectionActivationConflict, match="active generation changed"):
        pipeline.publish_candidate(delayed_revision_zero)
    active = store.database.active_generation("account-a")
    assert active is not None and active.canonical_revision == 1


def test_active_before_canonical_completion_is_retired_and_reservation_cancelled(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics-projections.sqlite3"
    store = make_store(path, repositories)
    pipeline = pipeline_for(repositories, store)
    candidate = pipeline.build_candidate("account-a")
    assert candidate.staged_generation_id is not None
    generation = store.database.generation(candidate.staged_generation_id)
    identity = identity_reader(repositories)("account-a")
    assert generation is not None and identity is not None
    with store.database.read() as connection:
        publication_digest = connection.execute(
            """
            SELECT scheduler_capability_digest FROM projection_publication_epochs
            WHERE publication_epoch=?
            """,
            (generation.publication_epoch,),
        ).fetchone()[0]
    intent = repositories.projection_activation.reserve(
        creator_account_id="account-a",
        account_ref=generation.account_ref,
        generation_id=generation.generation_id,
        canonical_identity=identity,
        projection_digest=generation.projection_digest or "",
        graph_digest=generation.graph_digest or "",
        pipeline_revision=generation.pipeline_revision,
        pipeline_config_digest=generation.pipeline_config_digest,
        pipeline_identity_digest=generation.pipeline_identity_digest,
        expected_previous_generation_id=generation.expected_active_generation_id,
        expected_previous_revision=generation.expected_active_revision,
        publication_epoch=generation.publication_epoch or "",
        writer_owner=store.build_owner,
        publication_capability_digest=publication_digest,
    )
    with store.database.transaction() as connection:
        connection.execute(
            """
            UPDATE projection_generations
            SET status='activation_pending', activation_intent_id=?, witness_sequence=?
            WHERE generation_id=?
            """,
            (intent.intent_id, intent.witness_sequence, generation.generation_id),
        )
        connection.execute(
            "UPDATE projection_generations SET status='active' WHERE generation_id=?",
            (generation.generation_id,),
        )

    reopened = make_store(path, repositories)
    cancelled = repositories.projection_activation.get(generation.generation_id)
    assert cancelled is not None and cancelled.state == "cancelled"
    assert repositories.projection_activation.pending() == []
    assert reopened.database.active_generation("account-a") is None
    assert pipeline_for(repositories, reopened).project_account("account-a").changed


def test_completed_witness_that_loses_local_epoch_is_cancelled_and_never_visible(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")

    class PausedAfterCompletion(RuntimeError):
        pass

    def checkpoint(stage: str, generation_id: str) -> None:
        del generation_id
        if stage == "canonical_completed":
            raise PausedAfterCompletion()

    store = SQLiteAnalyticsProjectionStore(
        tmp_path / "analytics-projections.sqlite3",
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        crash_hook=checkpoint,
    )
    pipeline = pipeline_for(repositories, store)
    candidate = pipeline.build_candidate("account-a")
    assert candidate.publication_epoch is not None
    with pytest.raises(PausedAfterCompletion):
        pipeline.publish_candidate(candidate)
    completed = repositories.projection_activation.get(
        candidate.staged_generation_id or ""
    )
    assert completed is not None and completed.state == "completed"

    pipeline.revoke_publication_epoch(
        candidate.publication_epoch,
        f"direct-pipeline-{id(pipeline):x}",
    )
    reopened = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    reconciled = repositories.projection_activation.get(completed.generation_id)
    assert reconciled is not None and reconciled.state == "cancelled"
    assert reopened.database.active_generation("account-a") is None
    assert reopened.get("account-a") is None


@pytest.mark.asyncio
async def test_publication_paused_after_open_check_cannot_activate_after_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    pipeline = pipeline_for(repositories, store)
    scheduler = InProcessProjectionScheduler(
        pipeline, worker_count=1, queue_capacity=2
    )
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    first_revocation_started = asyncio.Event()
    release_first_revocation = threading.Event()
    canonical_revoked = asyncio.Event()
    original_publish = pipeline.publish_candidate
    observed_candidates = []
    watchdog_seconds = 30
    close_task: asyncio.Task[bool] | None = None

    async def wait_for_barrier(event: asyncio.Event, name: str) -> None:
        # Real SQLite preparation is not the close deadline under test. Wait
        # for the observed transition without occupying a default-executor
        # thread needed by the scheduler's background revocation.
        try:
            await asyncio.wait_for(event.wait(), timeout=watchdog_seconds)
        except TimeoutError:
            pytest.fail(
                f"Timed out waiting for {name}; "
                f"scheduler state: {scheduler.state('account-a')}",
                pytrace=False,
            )

    def paused_publish(candidate):
        observed_candidates.append(candidate)
        loop.call_soon_threadsafe(entered.set)
        release.wait()
        return original_publish(candidate)

    revocations = 0
    original_revoke = repositories.projection_activation.revoke_publication_epoch

    def flaky_canonical_revoke(*args, **kwargs):
        nonlocal revocations
        revocations += 1
        if revocations == 1:
            loop.call_soon_threadsafe(first_revocation_started.set)
            release_first_revocation.wait()
            raise sqlite3.OperationalError("synthetic_canonical_revocation_failure")
        result = original_revoke(*args, **kwargs)
        loop.call_soon_threadsafe(canonical_revoked.set)
        return result

    try:
        await scheduler.start(recover=False)
        monkeypatch.setattr(pipeline, "publish_candidate", paused_publish)
        await scheduler.schedule("account-a", 0)
        await wait_for_barrier(entered, "publication after the open check")
        monkeypatch.setattr(
            repositories.projection_activation,
            "revoke_publication_epoch",
            flaky_canonical_revoke,
        )
        close_task = asyncio.create_task(scheduler.close(timeout=0.02))
        await wait_for_barrier(first_revocation_started, "first canonical revocation")
        assert not await close_task

        # Complete the synthetic late first failure only after the caller's hard
        # deadline. Persisted revocation must still receive its fail-closed retry.
        release_first_revocation.set()
        await wait_for_barrier(canonical_revoked, "persisted canonical revocation")
        assert revocations >= 2
        assert repositories.database is not None
        with repositories.database.read() as connection:
            canonical_epoch = connection.execute(
                "SELECT state FROM analytics_projection_publication_epochs WHERE publication_epoch=?",
                (observed_candidates[0].publication_epoch,),
            ).fetchone()
        assert canonical_epoch is not None and canonical_epoch["state"] == "revoked"
        assert store.database.active_generation("account-a") is None
    finally:
        release_first_revocation.set()
        try:
            if close_task is not None:
                await close_task
        finally:
            try:
                # Fence before releasing a late publisher, including when the
                # close task was absent or cancelled before its coroutine began.
                if not scheduler.closed:
                    await scheduler.close(timeout=0.02)
            finally:
                release.set()
                deadline = time.monotonic() + watchdog_seconds
                while scheduler.executor_thread_count and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                assert scheduler.executor_thread_count == 0
    assert store.database.active_generation("account-a") is None
    assert len(observed_candidates) == 1
    witnessed = repositories.projection_activation.get(
        observed_candidates[0].staged_generation_id
    )
    assert witnessed is None or witnessed.state == "cancelled"
    assert repositories.projection_activation.pending() == []


def test_verified_dead_owner_reclaims_live_lease_without_waiting_for_timeout(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")

    class StopAfterBuild(RuntimeError):
        pass

    def checkpoint(stage: str, generation_id: str) -> None:
        del generation_id
        if stage == "built":
            raise StopAfterBuild()

    path = tmp_path / "analytics-projections.sqlite3"
    store = SQLiteAnalyticsProjectionStore(
        path,
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        crash_hook=checkpoint,
        lease_seconds=3_600,
    )
    with pytest.raises(StopAfterBuild):
        pipeline_for(repositories, store).build_candidate("account-a")
    generation = store.database.generations("account-a")[0]
    assert generation.status == "building"
    with store.database.transaction() as connection:
        connection.execute(
            """
            UPDATE projection_generations
            SET owner_id='verified-dead-owner', owner_pid=2000000000
            WHERE generation_id=?
            """,
            (generation.generation_id,),
        )
    reopened = make_store(path, repositories, lease_seconds=3_600)
    assert reopened.database.generation(generation.generation_id) is None


async def _wait_for_lazy_projection(
    scheduler: InProcessProjectionScheduler,
    repositories: CanonicalRepositories,
    *,
    timeout: float = 5.0,
):
    account = history_source_for(repositories).account_read_model("account-a")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            projection = await scheduler.active_projection("account-a", account)
        except ProjectionStorageUnavailable:
            projection = None
        if projection is not None:
            return projection
        await asyncio.sleep(0.01)
    pytest.fail("lazy projection recovery did not publish in time")


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_open", [False, True])
async def test_failed_report_upgrade_reports_error_and_retries_original_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback_open: bool,
) -> None:
    from app.analytics.database import ReportUpgradeError
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.runtime import AnalyticsRuntime
    from app.services import insights_service
    from app.analytics.retention_store import RetentionBoundLazySQLiteAnalyticsProjectionStore
    from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture

    fixture = make_fixture(tmp_path)
    expected = fixture.pipeline.project_account(ACCOUNT).artifact.projection
    original_identity = fixture.stores.database.store_identity()[:3]
    fixture.stores.projections.close()
    path = tmp_path / "analytics.sqlite3"
    original_file = path.stat().st_ino
    store = RetentionBoundLazySQLiteAnalyticsProjectionStore(
        path, activation=fixture.repositories.projection_activation,
        canonical_identity_reader=fixture.source.read_identity, clock=lambda: NOW,
    )
    pipeline = AnalyticsPipeline(fixture.source, projections=store, clock=lambda: NOW)
    scheduler = InProcessProjectionScheduler(pipeline)
    runtime = AnalyticsRuntime(pipeline.source, pipeline, scheduler)
    loop = asyncio.get_running_loop()
    recovery_attempts: asyncio.Queue[bool] = asyncio.Queue()
    opens = 0
    failing = True
    real_open = store._open_store

    def open_store():
        nonlocal opens
        opens += 1
        if not failing:
            return real_open()
        if opens > 1:
            loop.call_soon_threadsafe(recovery_attempts.put_nowait, path.stat().st_ino == original_file
                                      if path.exists() else False)
        if fallback_open and opens == 1:
            raise OSError("fixture initial open failed")
        raise ReportUpgradeError("saved report migration incomplete")

    monkeypatch.setattr(store, "_open_store", open_store)
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda source=None: runtime)
    try:
        with pytest.raises(ProjectionStorageUnavailable):
            await scheduler._ensure_projection_storage()
        assert path.stat().st_ino == original_file
        for _ in range(3):
            with pytest.raises(ProjectionUnavailable) as read:
                await insights_service.active_projection(ACCOUNT)
            assert read.value.availability == "error"
            assert await asyncio.wait_for(recovery_attempts.get(), timeout=10)
        failing = False
        await scheduler._ensure_projection_storage()
        assert store.database.store_identity()[:3] == original_identity
        assert store.get(ACCOUNT) == expected
        assert path.stat().st_ino == original_file
        assert not list(tmp_path.glob(".*.quarantine*"))
    finally:
        assert await scheduler.close(timeout=5)


@pytest.mark.parametrize("fault", ("file_identity", "validated_reader", "live_identity"))
def test_operational_projection_open_retries_original_store(tmp_path, monkeypatch, fault):
    from app.analytics.database import _AnalyticsMigrationRunner
    from app.analytics.retention_store import RetentionBoundLazySQLiteAnalyticsProjectionStore
    from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture

    fixture = make_fixture(tmp_path)
    expected = fixture.pipeline.project_account(ACCOUNT).artifact.projection
    original_identity = fixture.stores.database.store_identity()[:3]
    fixture.stores.projections.close()
    path = tmp_path / "analytics.sqlite3"
    original_file = path.stat().st_ino
    store = RetentionBoundLazySQLiteAnalyticsProjectionStore(
        path, activation=fixture.repositories.projection_activation,
        canonical_identity_reader=fixture.source.read_identity, clock=lambda: NOW,
    )
    store.require_startup_validation()
    try:
        with monkeypatch.context() as inject:
            def fail(*args):
                raise OSError("fixture storage observation failed")

            if fault == "validated_reader":
                validate = _AnalyticsMigrationRunner._validate_database
                checked = False

                def observe(connection):
                    nonlocal checked
                    validate(connection)
                    checked = True

                def fail_reader(connection):
                    assert checked
                    fail()

                inject.setattr(_AnalyticsMigrationRunner, "_validate_database", staticmethod(observe))
                inject.setattr(SQLiteAnalyticsProjectionStore, "_read_startup_generations", staticmethod(fail_reader))
            else:
                if fault == "live_identity":
                    store.ensure_ready()
                inject.setattr(store, "_file_identity_for_path", fail)

            with pytest.raises(ProjectionStorageUnavailable):
                if fault == "live_identity":
                    store.get(ACCOUNT)
                else:
                    store.ensure_ready()
            assert path.stat().st_ino == original_file
            with pytest.raises(ProjectionStorageUnavailable):
                store.get(ACCOUNT)
        store.ensure_ready()
        assert store.database.store_identity()[:3] == original_identity
        assert store.get(ACCOUNT) == expected
        assert path.stat().st_ino == original_file
        assert not list(tmp_path.glob(".*.quarantine*"))
    finally:
        store.close()


@contextmanager
def opened_lazy_store(tmp_path):
    """An open lazy store, a pipeline that builds in it, and the failures it reports."""
    from app.analytics.retention_store import RetentionBoundLazySQLiteAnalyticsProjectionStore
    from tests.continuous_analytics_fixture import NOW, make_fixture

    fixture = make_fixture(tmp_path)
    fixture.stores.projections.close()
    store = RetentionBoundLazySQLiteAnalyticsProjectionStore(
        tmp_path / "analytics.sqlite3", activation=fixture.repositories.projection_activation,
        canonical_identity_reader=fixture.source.read_identity, clock=lambda: NOW,
    )
    reported = []
    store.set_failure_callback(reported.append)
    try:
        store.ensure_ready()
        yield store, AnalyticsPipeline(fixture.source, projections=store, clock=lambda: NOW), reported
    finally:
        store.close()


@pytest.mark.parametrize("step", [
    "_renew_on_connection", "_owned_transaction", "_quiesce_heartbeat_for_terminal_transition",
], ids=["first_renewal", "content", "validation"])
def test_build_waits_for_a_lock_that_another_connection_holds(tmp_path, monkeypatch, step):
    from tests.continuous_analytics_fixture import ACCOUNT

    run, waits = getattr(SQLiteGraphGenerationWriter, step), []
    with opened_lazy_store(tmp_path) as (store, pipeline, reported):
        opened = store._store
        with closing(store.database.open_detached(store.path)) as other:
            release = threading.Timer(0.5, other.rollback)

            def ask_for_the_lock(statement):
                if statement == "BEGIN IMMEDIATE" and not waits:
                    waits.append(other.in_transaction)
                    release.start()

            def meet_a_held_lock_once(writer, *args, **kwargs):
                if not waits:
                    other.execute("BEGIN IMMEDIATE")
                    # The lock is held until some time after this connection's own statement started.
                    writer._write_connection.set_trace_callback(ask_for_the_lock)
                return run(writer, *args, **kwargs)

            monkeypatch.setattr(SQLiteGraphGenerationWriter, step, meet_a_held_lock_once)
            try:
                pipeline.project_account(ACCOUNT)
            finally:
                if waits:
                    release.join()
        assert waits == [True]
        assert store._store is opened
        assert not reported


@pytest.mark.parametrize("step", ["_renew_on_connection", "_start_heartbeat"], ids=["renewed", "before_content"])
def test_cancelled_build_does_not_wait_for_a_second_lock(tmp_path, monkeypatch, step):
    from tests.continuous_analytics_fixture import ACCOUNT

    run, cancelled = getattr(SQLiteGraphGenerationWriter, step), threading.Event()
    with opened_lazy_store(tmp_path) as (store, pipeline, reported):
        opened = store._store
        with closing(store.database.open_detached(store.path)) as other:
            def cancel_and_hold_the_lock(*args, **kwargs):
                result = run(*args, **kwargs)
                if not cancelled.is_set():
                    cancelled.set()
                    other.execute("BEGIN IMMEDIATE")
                return result

            monkeypatch.setattr(SQLiteGraphGenerationWriter, step, cancel_and_hold_the_lock)
            with pytest.raises(ProjectionBuildCancelled):
                pipeline.build_candidate(ACCOUNT, cancellation_check=cancelled.is_set)
            assert other.in_transaction
        assert store._store is opened
        assert not reported


def test_every_failure_of_a_reopened_store_is_reported(tmp_path, monkeypatch):
    from tests.continuous_analytics_fixture import ACCOUNT

    def fail(*args):
        raise sqlite3.OperationalError("fixture disk error")

    with opened_lazy_store(tmp_path) as (store, _, reported):
        for failures in (1, 2):
            monkeypatch.setattr(store._store, "get", fail)
            for _ in range(2):
                with pytest.raises(ProjectionStorageUnavailable):
                    store.get(ACCOUNT)
            assert reported == [ACCOUNT] * failures
            # A bound reader can open the store again before the scheduler does.
            with store.lifecycle_store():
                pass


@pytest.mark.asyncio
async def test_refused_cleanup_after_the_store_closed_does_not_strand_the_account(tmp_path, monkeypatch):
    from tests.continuous_analytics_fixture import ACCOUNT, NOW

    second = f"{ACCOUNT}-second"

    def fail(*args):
        raise sqlite3.OperationalError("fixture disk error")

    with opened_lazy_store(tmp_path) as (store, pipeline, _):
        with pipeline.source.history.database.transaction() as db:
            db.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,1,?)",
                       (second, NOW.isoformat()))
        opened, build, discard, refused = store._store, pipeline.build_candidate, pipeline.discard_candidate, []

        def close_the_store_during_the_second_build(account, **kwargs):
            candidate = build(account, **kwargs)
            if account == second and store._store is opened:
                monkeypatch.setattr(opened, "get", fail)
                with pytest.raises(ProjectionStorageUnavailable):
                    store.get(ACCOUNT)
                with store.lifecycle_store():
                    pass
            return candidate

        def observed_discard(candidate):
            try:
                discard(candidate)
            except Exception as error:
                refused.append((candidate.creator_account_id, type(error)))
                raise

        monkeypatch.setattr(pipeline, "build_candidate", close_the_store_during_the_second_build)
        monkeypatch.setattr(pipeline, "discard_candidate", observed_discard)
        scheduler = InProcessProjectionScheduler(pipeline, worker_count=1)

        def readiness():
            return [scheduler.startup_readiness(account) for account in (ACCOUNT, second)]

        try:
            await scheduler.reconcile_once()
            workers = await asyncio.gather(*scheduler._workers, return_exceptions=True)
            assert refused == [(second, ProjectionActivationConflict)]
            assert readiness() == ["ready", "unavailable"]
            assert workers == [None] and not scheduler._work
            assert scheduler.state(second).reason_code == ProjectionStorageUnavailable.code

            await scheduler.reconcile_once()
            await asyncio.gather(*scheduler._workers)
            assert readiness() == ["ready", "ready"]
            assert scheduler.state(second).availability == AvailabilityStatus.AVAILABLE
            assert store.get(second) is not None
            assert not scheduler._work and len(refused) == 1
        finally:
            assert await scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("store_failed", [False, True], ids=["open_store", "failed_store"])
async def test_replaced_epochs_keep_no_canonical_connection_open(tmp_path, monkeypatch, store_failed):
    def scheduler_reopens(store):
        store.ensure_ready()

    def reader_reopens(store):
        with store.lifecycle_store():
            pass

    def refuse(*args):
        raise sqlite3.OperationalError("database is locked")

    with opened_lazy_store(tmp_path) as (store, pipeline, _):
        activation, open_epoch = store.activation, pipeline.open_publication_epoch
        path, revoke, epochs = activation.database.path, activation.revoke_publication_epoch, []

        def fail(reopen):
            store._mark_failed(store._store, None, quarantine=False)
            reopen(store)

        def fail_once_while_opening(*args, **kwargs):
            monkeypatch.setattr(pipeline, "open_publication_epoch", open_epoch)
            epoch = open_epoch(*args, **kwargs)
            fail(scheduler_reopens)
            return epoch

        monkeypatch.setattr(pipeline, "open_publication_epoch", fail_once_while_opening)
        scheduler = InProcessProjectionScheduler(pipeline, worker_count=1)
        try:
            for reopen, revocation in (
                (scheduler_reopens, revoke), (reader_reopens, revoke), (scheduler_reopens, refuse), (reader_reopens, revoke),
            ):
                epochs.append(await scheduler._ensure_publication_epoch())
                assert LocalSQLite.open_connection_count(path) == 1
                fail(reopen)
                monkeypatch.setattr(activation, "revoke_publication_epoch", revocation)
            epochs.append(await scheduler._ensure_publication_epoch())
            if store_failed:
                store._mark_failed(store._store, None, quarantine=False)
        finally:
            assert await scheduler.close()
        assert LocalSQLite.open_connection_count(path) == 0
        with activation.database.read() as connection:
            open_epochs = {row[0] for row in connection.execute(
                "SELECT publication_epoch FROM analytics_projection_publication_epochs WHERE state='open'")}
        assert open_epochs == {epochs[2]}


def test_initial_projection_file_change_retries_checked_open(tmp_path, monkeypatch):
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    make_store(path, repositories).close()
    lazy = LazySQLiteAnalyticsProjectionStore(
        path, activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
    )
    lazy.require_startup_validation()
    reconcile = SQLiteAnalyticsProjectionStore._reconcile_checked_startup
    candidates = []

    def replace_before_publication(candidate, rows):
        result = reconcile(candidate, rows)
        candidates.append(candidate)
        assert lazy.database is None
        if len(candidates) == 1:
            observe = candidate.database._restrict_permissions

            def changed_identity():
                device, inode = observe()
                return device, inode + 1

            monkeypatch.setattr(candidate.database, "_restrict_permissions", changed_identity)
        return result

    monkeypatch.setattr(SQLiteAnalyticsProjectionStore, "_reconcile_checked_startup", replace_before_publication)
    try:
        lazy.ensure_ready()
        assert len(candidates) == 2
        assert lazy.database is candidates[1].database
        assert not lazy.initial_validation_failed
        assert lazy.startup_readiness() == "ready"
    finally:
        lazy.close()


@pytest.mark.asyncio
async def test_deleted_projection_file_returns_unavailable_then_rebuilds_once(
    tmp_path: Path,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics-projections.sqlite3"
    stores = create_analytics_stores(
        "sqlite",
        projections_path=path,
        canonical_path=tmp_path / "canonical.sqlite3",
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        lazy=True,
    )
    assert isinstance(stores.projections, LazySQLiteAnalyticsProjectionStore)
    pipeline = AnalyticsPipeline(
        history_source_for(repositories),
        projections=stores.projections,
        graph=stores.graph,
    )
    scheduler = InProcessProjectionScheduler(pipeline, worker_count=2, queue_capacity=4)
    try:
        await scheduler.start(recover=True)
        await _wait_for_lazy_projection(scheduler, repositories)
        await scheduler.wait("account-a")
        current = stores.projections.database
        assert current is not None
        # Windows cannot unlink the scheduler's intentionally open WAL anchor.
        # Release only that idle handle to inject file loss while preserving the
        # scheduler and lazy store identity state exercised by recovery below.
        current.release_wal_anchor()
        assert current.open_connection_count(path) == 0
        build_count = 0
        original_build = pipeline._build

        def counted_build(*args, **kwargs):
            nonlocal build_count
            build_count += 1
            return original_build(*args, **kwargs)

        pipeline._build = counted_build  # type: ignore[method-assign]
        path.unlink()
        account = history_source_for(repositories).account_read_model("account-a")
        with pytest.raises(ProjectionStorageUnavailable):
            await scheduler.active_projection("account-a", account)
        await scheduler.request_recovery("account-a", account.view_revision)
        await scheduler.request_recovery("account-a", account.view_revision)
        projection = await _wait_for_lazy_projection(scheduler, repositories)
        assert projection.source_revision == account.view_revision
        assert build_count == 1
        assert stores.projections.recovery_count == 2
    finally:
        assert await scheduler.close(timeout=2)


@pytest.mark.asyncio
async def test_valid_empty_projection_file_replacement_is_quarantined_and_rebuilt_once(
    tmp_path: Path,
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    repositories = prepare_empty_canonical(canonical_path)
    path = tmp_path / "analytics-projections.sqlite3"
    stores = create_analytics_stores(
        "sqlite",
        projections_path=path,
        canonical_path=canonical_path,
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        lazy=True,
    )
    assert isinstance(stores.projections, LazySQLiteAnalyticsProjectionStore)
    pipeline = AnalyticsPipeline(
        history_source_for(repositories),
        projections=stores.projections,
        graph=stores.graph,
    )
    scheduler = InProcessProjectionScheduler(pipeline, worker_count=2, queue_capacity=4)
    try:
        await scheduler.start(recover=True)
        await _wait_for_lazy_projection(scheduler, repositories)
        await scheduler.wait("account-a")
        current = stores.projections.database
        assert current is not None
        # Keep the live scheduler/store identity, but release its idle WAL
        # anchor so Windows permits this deliberate external file replacement.
        current.release_wal_anchor()
        assert current.open_connection_count(path) == 0

        build_count = 0
        original_build = pipeline._build

        def counted_build(*args, **kwargs):
            nonlocal build_count
            build_count += 1
            return original_build(*args, **kwargs)

        pipeline._build = counted_build  # type: ignore[method-assign]
        replacement_path = tmp_path / "valid-empty-replacement.sqlite3"
        replacement = ProjectionsDatabase(replacement_path)
        for database in (current, replacement):
            with database.read() as connection:
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            assert database.open_connection_count(database.path) == 0
        for candidate in (
            Path(f"{path}-wal"),
            Path(f"{path}-shm"),
            Path(f"{replacement_path}-wal"),
            Path(f"{replacement_path}-shm"),
        ):
            candidate.unlink(missing_ok=True)
        os.replace(replacement_path, path)

        account = history_source_for(repositories).account_read_model("account-a")
        with pytest.raises(ProjectionStorageUnavailable):
            await scheduler.active_projection("account-a", account)
        await scheduler.request_recovery("account-a", account.view_revision)
        await scheduler.request_recovery("account-a", account.view_revision)
        recovered = await _wait_for_lazy_projection(scheduler, repositories)
        assert recovered.source_revision == account.view_revision
        assert build_count == 1
        assert stores.projections.recovery_count == 2
        assert len(list(path.parent.glob(f".{path.name}.*.quarantine"))) == 1
    finally:
        assert await scheduler.close(timeout=2)


@pytest.mark.asyncio
async def test_graph_digest_tamper_quarantines_projection_and_self_heals(
    tmp_path: Path,
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    repositories = prepare_empty_canonical(canonical_path)
    path = tmp_path / "analytics-projections.sqlite3"
    stores = create_analytics_stores(
        "sqlite",
        projections_path=path,
        canonical_path=canonical_path,
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        lazy=True,
    )
    assert isinstance(stores.projections, LazySQLiteAnalyticsProjectionStore)
    pipeline = AnalyticsPipeline(
        history_source_for(repositories),
        projections=stores.projections,
        graph=stores.graph,
    )
    pipeline._uses_analysis_facts = False
    scheduler = InProcessProjectionScheduler(pipeline, worker_count=2, queue_capacity=4)
    await scheduler.start(recover=True)
    await _wait_for_lazy_projection(scheduler, repositories)
    database = stores.projections.database
    assert database is not None
    with database.transaction() as connection:
        connection.execute("DROP TRIGGER graph_node_building_update")
        connection.execute(
            """
            UPDATE graph_nodes SET properties_json='{"character_count":999}'
            WHERE node_id=(SELECT MIN(node_id) FROM graph_nodes)
            """
        )
    account = history_source_for(repositories).account_read_model("account-a")
    with pytest.raises(ProjectionStorageUnavailable):
        await scheduler.active_projection("account-a", account)
    await scheduler.request_recovery("account-a", account.view_revision)
    recovered = await _wait_for_lazy_projection(scheduler, repositories, timeout=15.0)
    assert recovered.source_revision == account.view_revision
    assert stores.projections.recovery_count == 2
    assert list(path.parent.glob(f".{path.name}.*.quarantine"))
    assert await scheduler.close(timeout=2)


@pytest.mark.asyncio
async def test_non_sqlite_projection_file_cannot_block_canonical_readiness(
    tmp_path: Path,
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    repositories = prepare_empty_canonical(canonical_path)
    path = tmp_path / "analytics-projections.sqlite3"
    path.write_bytes(b"synthetic-not-a-sqlite-projection")
    assert history_source_for(repositories).account_read_model("account-a").view_revision == 0
    stores = create_analytics_stores(
        "sqlite",
        projections_path=path,
        canonical_path=canonical_path,
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
        lazy=True,
    )
    assert isinstance(stores.projections, LazySQLiteAnalyticsProjectionStore)
    scheduler = InProcessProjectionScheduler(
        AnalyticsPipeline(
            history_source_for(repositories),
            projections=stores.projections,
            graph=stores.graph,
        )
    )
    await scheduler.start(recover=True)
    projection = await _wait_for_lazy_projection(scheduler, repositories)
    assert projection.source_revision == 0
    rebuilt = path.read_bytes()
    assert rebuilt != b"synthetic-not-a-sqlite-projection"
    assert not rebuilt.startswith(b"SQLite format 3\x00")
    quarantines = list(path.parent.glob(f".{path.name}.*.quarantine"))
    assert quarantines and quarantines[0].read_bytes() == b"synthetic-not-a-sqlite-projection"
    assert await scheduler.close(timeout=2)


def test_retired_generation_gc_is_bounded_and_preserves_pending(
    tmp_path: Path, monkeypatch,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(
        tmp_path / "analytics-projections.sqlite3",
        repositories,
        rollback_retention=1,
        gc_batch_size=2,
    )
    pipeline = pipeline_for(repositories, store)
    pipeline.project_account("account-a")
    for revision in range(1, 5):
        advance(repositories, revision)
        pipeline.project_account("account-a")
    advance(repositories, 5)
    pending = pipeline.build_candidate("account-a")

    from app.analytics.database import (
        GENERATION_RETIREMENT_CACHE_KIB, generation_retirement_cache,
    )
    import app.analytics.sqlite_projection_store as projection_store_module
    observed_cache_sizes = []

    @contextmanager
    def observed_retirement_cache(connection):
        with generation_retirement_cache(connection):
            observed_cache_sizes.append(
                int(connection.execute("PRAGMA cache_size").fetchone()[0])
            )
            yield

    monkeypatch.setattr(
        projection_store_module, "generation_retirement_cache", observed_retirement_cache
    )
    store.rollback_retention = 0
    store.collect_garbage(account_ref("account-a"))

    assert observed_cache_sizes == [-GENERATION_RETIREMENT_CACHE_KIB]
    generations = store.database.generations("account-a")
    assert sum(item.status == "active" for item in generations) == 1
    assert sum(item.status == "validated" for item in generations) == 1
    assert sum(item.status == "retired" for item in generations) <= 1
    assert any(item.generation_id == pending.staged_generation_id for item in generations)
    pipeline.discard_candidate(pending)


def test_rollback_retention_does_not_keep_unvalidated_build(tmp_path):
    from app.persistence.backup import backup_projections_database, verify_backup

    repositories = prepare_empty_canonical(tmp_path / 'canonical.sqlite3')
    store = make_store(tmp_path / 'analytics.sqlite3', repositories, rollback_retention=1)
    pipeline = pipeline_for(repositories, store)
    pipeline.project_account('account-a')
    active = store.database.active_generation('account-a').generation_id
    advance(repositories, 1)
    interrupted = []

    def interrupt(phase, generation):
        if phase == 'built':
            interrupted.append(generation)
            raise RuntimeError('fixture_build_interrupted')

    store.crash_hook = interrupt
    try:
        with pytest.raises(RuntimeError, match='fixture_build_interrupted'):
            pipeline.build_candidate('account-a')
        assert len(interrupted) == 1
        store.discard_generation(interrupted[0])
        assert store.database.generation(interrupted[0]) is None
        assert store.database.active_generation('account-a').generation_id == active
        backup = tmp_path / 'analytics.backup'
        assert backup_projections_database(store.database, backup) == verify_backup(backup, expected_store='projections')
    finally:
        store.close()


def _fixture_identity(document: dict) -> dict:
    return {
        "connection_id": UUID(document["connection_id"]),
        "fencing_token": document["fencing_token"],
        "creator_account_id": document["creator_account_id"],
        "agent_installation_id": UUID(document["agent_installation_id"]),
        "agent_stream_id": UUID(document["agent_stream_id"]),
        "snapshot_id": UUID(document["snapshot_id"]),
    }


def seed_canonical_snapshot(history: HistoryRepository, fixture_name: str) -> str:
    """Write one fixture snapshot through the signer-v2 chunked canonical path."""
    document = json.loads(
        (FIXTURES / f"{fixture_name}.snapshot.json").read_text(encoding="utf-8")
    )
    identity = _fixture_identity(document)
    key = StreamKey(
        identity["creator_account_id"],
        identity["agent_installation_id"],
        identity["agent_stream_id"],
    )
    chats = document["chats"]
    messages = document["messages"]
    begin = IngestSnapshotBeginPayload(
        **identity,
        frame_kind="begin",
        through_seq=0,
        chunk_count=2,
        record_counts=SnapshotRecordCounts(
            chats=len(chats), messages=len(messages), coverage_evidence=0
        ),
        max_frame_bytes=524288,
    )
    assert history.begin_snapshot(key, begin).status == "accepted"
    chat_chunk = IngestSnapshotChunkPayload(
        **identity,
        frame_kind="chunk",
        chunk_index=0,
        entity_kind="chat",
        records=[
            {
                "tombstone": False,
                "chat": {
                    "record_kind": "full",
                    "chat_id": item["chat_id"],
                    "platform_user_id": item["platform_user_id"],
                    "display_name": item.get("display_name"),
                    "updated_at": item["updated_at"],
                },
            }
            for item in chats
        ],
    )
    assert history.add_snapshot_chunk(key, chat_chunk).status == "accepted"
    message_chunk = IngestSnapshotChunkPayload(
        **identity,
        frame_kind="chunk",
        chunk_index=1,
        entity_kind="message",
        records=[
            {
                "tombstone": False,
                "message": {
                    "message_id": item["message_id"],
                    "chat_id": item["chat_id"],
                    "sender_platform_user_id": item["sender_platform_user_id"],
                    "text": item["text"],
                    "sent_at": item["sent_at"],
                    "direction": item["direction"],
                },
            }
            for item in messages
        ],
    )
    assert history.add_snapshot_chunk(key, message_chunk).status == "accepted"
    commit = IngestSnapshotCommitPayload(**identity, frame_kind="commit", chunk_count=2)
    assert history.commit_snapshot(key, commit).status == "accepted"
    return identity["creator_account_id"]


@pytest.mark.asyncio
async def test_deleting_projections_allows_deterministic_canonical_rebuild(
    tmp_path: Path,
) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projections_path = tmp_path / "analytics-projections.sqlite3"
    repositories = create_canonical_repositories(
        "sqlite", canonical_path=canonical_path
    )
    creator_account_id = seed_canonical_snapshot(repositories.history, "creator-beta")

    def build() -> RebuildArtifact:
        stores = create_analytics_stores(
            "sqlite",
            projections_path=projections_path,
            activation=repositories.projection_activation,
            canonical_identity_reader=identity_reader(repositories),
        )
        return AnalyticsPipeline(
            history_source_for(repositories),
            projections=stores.projections,
            graph=stores.graph,
        ).rebuild_account(creator_account_id).artifact

    first = build()
    projections_path.unlink()
    rebuilt = build()
    assert rebuilt == first


def _trace_projection_startup(monkeypatch):
    statements = []
    original_connect = ProjectionsDatabase.connect

    def connect(database):
        connection = original_connect(database)
        connection.set_trace_callback(
            lambda sql: statements.append((database.path, connection, sql))
        )
        return connection

    monkeypatch.setattr(ProjectionsDatabase, "connect", connect)
    return statements


def _projection_startup_full_checks(statements, path):
    return [
        (connection, sql.strip().lower().rstrip(";"))
        for observed, connection, sql in statements
        if observed == path.resolve() and sql.strip().lower().rstrip(";")
        in {"pragma integrity_check", "pragma foreign_key_check"}
    ]


@pytest.mark.parametrize("mode", ["direct", "lazy", "factory", "factory_lazy"])
def test_ordinary_projection_open_uses_one_full_integrity_foreign_key_pair(
    tmp_path: Path, monkeypatch, mode: str,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    make_store(path, repositories).close()
    statements = _trace_projection_startup(monkeypatch)
    if mode == "lazy":
        store = LazySQLiteAnalyticsProjectionStore(
            path, activation=repositories.projection_activation,
            canonical_identity_reader=identity_reader(repositories),
            busy_timeout_ms=137,
        )
        store.ensure_ready()
    elif mode in {"factory", "factory_lazy"}:
        stores = create_analytics_stores(
            "sqlite", projections_path=path,
            canonical_path=tmp_path / "canonical.sqlite3",
            activation=repositories.projection_activation,
            canonical_identity_reader=identity_reader(repositories),
            busy_timeout_ms=137,
            lazy=mode == "factory_lazy",
        )
        store = stores.projections
        if mode == "factory_lazy":
            assert stores.database is None
            store.ensure_ready()
        else:
            assert stores.database is store.database
    else:
        store = make_store(path, repositories)
    try:
        checks = _projection_startup_full_checks(statements, path)
        assert [sql for _, sql in checks] == [
            "pragma integrity_check", "pragma foreign_key_check",
        ]
        assert checks[0][0] is checks[1][0]
        assert store.database is not None
        assert store.database.busy_timeout_ms == (5_000 if mode == "direct" else 137)
        assert store.database.open_connection_count(path) == 0
    finally:
        if mode == "factory":
            store.close_retention_scheduler()
        store.close()


def test_existing_projection_database_and_standalone_reconciliation_each_validate_fully(
    tmp_path: Path, monkeypatch,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    database = ProjectionsDatabase(path)
    statements = _trace_projection_startup(monkeypatch)
    store = SQLiteAnalyticsProjectionStore(
        database, activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
    )
    try:
        assert [sql for _, sql in _projection_startup_full_checks(statements, path)] == [
            "pragma integrity_check", "pragma foreign_key_check",
        ]
        statements.clear()
        assert store.reconcile_startup() == {
            "retired": 0, "activated": 0, "completed": 0, "cancelled": 0,
        }
        assert [sql for _, sql in _projection_startup_full_checks(statements, path)] == [
            "pragma integrity_check", "pragma foreign_key_check",
        ]
    finally:
        store.close()


def test_projection_path_open_with_live_handle_retains_full_validation_fallback(
    tmp_path: Path, monkeypatch,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    database = ProjectionsDatabase(path)
    statements = _trace_projection_startup(monkeypatch)
    with database.read():
        store = make_store(path, repositories)
        try:
            assert [sql for _, sql in _projection_startup_full_checks(statements, path)] == [
                "pragma integrity_check", "pragma foreign_key_check",
                "pragma integrity_check", "pragma foreign_key_check",
            ]
            assert database.open_connection_count(path) == 1
        finally:
            store.close()
    assert database.open_connection_count(path) == 0


def test_projection_recovery_writes_begin_after_validated_startup_snapshot_closes(
    tmp_path: Path, monkeypatch,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    first = make_store(path, repositories)
    pipeline_for(repositories, first).project_account("account-a")
    generation = first.database.active_generation("account-a")
    assert generation is not None
    first.close()
    advance(repositories, 1)
    with repositories.database.transaction() as db:
        db.execute("INSERT INTO deletion_barriers VALUES(?,?,?,?,?,?)",
                   ("account-a", "account", "account-a", 1, datetime.now(timezone.utc).isoformat(), "test"))
    retirements = []
    original_retire = SQLiteAnalyticsProjectionStore._retire

    def retire(store, generation_id, **kwargs):
        assert store.database.open_connection_count(path) == 0
        retirements.append(generation_id)
        return original_retire(store, generation_id, **kwargs)

    monkeypatch.setattr(SQLiteAnalyticsProjectionStore, "_retire", retire)
    statements = _trace_projection_startup(monkeypatch)
    reopened = make_store(path, repositories)
    try:
        assert generation.generation_id in retirements
        assert reopened.database.active_generation("account-a") is None
        assert reopened.database.generation(generation.generation_id).status == "retired"
        assert [sql for _, sql in _projection_startup_full_checks(statements, path)] == [
            "pragma integrity_check", "pragma foreign_key_check",
        ]
        assert reopened.database.open_connection_count(path) == 0
    finally:
        reopened.close()


@pytest.mark.parametrize("capture", ["file", "store"])
@pytest.mark.parametrize("cancelled", [False, True])
def test_lazy_startup_never_publishes_or_leaks_candidate_when_identity_capture_fails(
    tmp_path: Path, monkeypatch, capture: str, cancelled: bool,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    candidate = make_store(path, repositories)
    candidate.database.retain_wal_anchor()
    assert candidate.database.open_connection_count(path) == 1
    lazy = LazySQLiteAnalyticsProjectionStore(
        path, activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
    )
    closes = []
    original_close = candidate.close

    def close():
        closes.append(True)
        original_close()

    def fail(*args, **kwargs):
        if cancelled:
            raise asyncio.CancelledError()
        raise RuntimeError("final identity capture failed")

    monkeypatch.setattr(candidate, "close", close)
    monkeypatch.setattr(lazy, "_open_store", lambda: candidate)
    if capture == "file":
        monkeypatch.setattr(lazy, "_file_identity_for_path", fail)
    else:
        monkeypatch.setattr(candidate.database, "store_identity", fail)
    try:
        error = asyncio.CancelledError if cancelled else ProjectionStorageUnavailable
        with pytest.raises(error):
            lazy.ensure_ready()
        assert closes
        assert lazy.database is None
        assert lazy._file_identity is None and lazy._store_identity is None
        assert lazy.recovery_count == 0
        assert candidate.database.open_connection_count(path) == 0
    finally:
        original_close()
        lazy.close()


@pytest.mark.parametrize("cancelled", [False, True])
def test_retention_startup_failure_closes_timers_and_owned_handles(
    tmp_path: Path, monkeypatch, cancelled: bool,
) -> None:
    from app.analytics.retention_store import RetentionBoundSQLiteAnalyticsProjectionStore
    from app.persistence.database import LocalSQLite

    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    captured = []
    cancelled_timers = []

    class Timer:
        def cancel(self):
            cancelled_timers.append(True)

    def fail(store):
        captured.append(store)
        store.database.retain_wal_anchor()
        store._retention_timers["account-a"] = Timer()
        if cancelled:
            raise asyncio.CancelledError()
        raise RuntimeError("retention startup failed")

    monkeypatch.setattr(RetentionBoundSQLiteAnalyticsProjectionStore, "_arm_existing_retention", fail)
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        RetentionBoundSQLiteAnalyticsProjectionStore(
            path, activation=repositories.projection_activation,
            canonical_identity_reader=identity_reader(repositories),
        )
    assert len(captured) == 1
    assert cancelled_timers == [True]
    assert captured[0]._retention_closed
    assert not captured[0]._retention_timers
    assert LocalSQLite.open_connection_count(path) == 0


def test_unpublished_retention_candidate_closes_armed_timers(
    tmp_path: Path, monkeypatch,
) -> None:
    from app.analytics.retention_store import (
        RetentionBoundLazySQLiteAnalyticsProjectionStore,
        RetentionBoundSQLiteAnalyticsProjectionStore,
    )

    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    candidate = RetentionBoundSQLiteAnalyticsProjectionStore(
        path, activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
    )
    candidate.database.retain_wal_anchor()
    cancelled_timers = []

    class Timer:
        def cancel(self):
            cancelled_timers.append(True)

    candidate._retention_timers["account-a"] = Timer()
    lazy = RetentionBoundLazySQLiteAnalyticsProjectionStore(
        path, activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
    )

    def fail():
        raise RuntimeError("identity capture failed")

    monkeypatch.setattr(lazy, "_open_store", lambda: candidate)
    monkeypatch.setattr(lazy, "_file_identity_for_path", fail)
    try:
        with pytest.raises(ProjectionStorageUnavailable):
            lazy.ensure_ready()
        assert cancelled_timers == [True]
        assert candidate._retention_closed
        assert not candidate._retention_timers
        assert candidate.database.open_connection_count(path) == 0
        assert lazy.database is None
    finally:
        lazy.close()
        candidate.close()



@pytest.mark.parametrize("failure", [RuntimeError("startup read failed"), asyncio.CancelledError()])
def test_projection_startup_reader_failure_or_cancellation_closes_owned_connection(
    tmp_path: Path, monkeypatch, failure,
) -> None:
    from app.persistence.database import LocalSQLite

    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    make_store(path, repositories).close()
    readers = []

    def read(connection):
        readers.append(connection)
        raise failure

    monkeypatch.setattr(SQLiteAnalyticsProjectionStore, "_read_startup_generations", staticmethod(read))
    with pytest.raises(type(failure)):
        make_store(path, repositories)
    assert len(readers) == 1
    assert LocalSQLite.open_connection_count(path) == 0
    with pytest.raises(sqlite3.ProgrammingError):
        readers[0].execute("SELECT 1")


def test_standalone_projection_reconciliation_rejects_foreign_key_corruption(tmp_path: Path) -> None:
    from app.analytics.graph_store import GraphReferentialIntegrityError

    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    store = make_store(path, repositories)
    with store.database.transaction() as connection:
        connection.execute("CREATE TABLE startup_parent (id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE startup_child (parent_id REFERENCES startup_parent(id))")
    raw = store.database.open_detached(path)
    try:
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute("INSERT INTO startup_child VALUES (999)")
        raw.commit()
    finally:
        raw.close()
    try:
        with pytest.raises(GraphReferentialIntegrityError, match="foreign_key_invalid"):
            store.reconcile_startup()
        assert store.database.open_connection_count(path) == 0
    finally:
        store.close()


def test_lazy_startup_refuses_replacement_between_reconciliation_and_identity_capture(
    tmp_path: Path, monkeypatch,
) -> None:
    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    path = tmp_path / "analytics.sqlite3"
    candidate = make_store(path, repositories)
    opened_identity = candidate._opening_file_identity
    assert opened_identity is not None
    candidate.database.retain_wal_anchor()
    assert candidate.database.open_connection_count(path) == 1
    lazy = LazySQLiteAnalyticsProjectionStore(
        path, activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader(repositories),
    )
    closes = []
    original_close = candidate.close

    def close():
        closes.append(True)
        original_close()

    monkeypatch.setattr(candidate, "close", close)
    monkeypatch.setattr(lazy, "_open_store", lambda: candidate)
    monkeypatch.setattr(
        lazy, "_file_identity_for_path",
        lambda: (opened_identity[0], opened_identity[1] + 1),
    )
    try:
        with pytest.raises(ProjectionStorageUnavailable):
            lazy.ensure_ready()
        assert closes
        assert lazy.database is None
        assert lazy._file_identity is None and lazy._store_identity is None
        assert lazy.recovery_count == 0
        assert candidate.database.open_connection_count(path) == 0
    finally:
        original_close()
        lazy.close()



def _observe_startup_validation_cache(
    monkeypatch, path: Path, initial: int, *, restore_failure=False, validation_failure=None,
):
    from app.persistence.database import _TrackedConnection

    path = path.resolve()
    original_read = ProjectionsDatabase.read
    original_execute = _TrackedConnection.execute
    original_authorizer = _TrackedConnection.set_authorizer
    observed = {"checks": [], "handoffs": [], "closing_cache": [], "connections": []}
    restore_error = RuntimeError("synthetic cache restoration failed")

    @contextmanager
    def read(database):
        with original_read(database) as connection:
            if database.path != path:
                yield connection
                return
            original_execute(connection, f"PRAGMA cache_size={initial}")
            observed["connections"].append(connection)
            try:
                yield connection
            finally:
                observed["closing_cache"].append(
                    original_execute(connection, "PRAGMA cache_size").fetchone()[0])

    def execute(connection, sql, *args, **kwargs):
        normalized = sql.strip().lower().rstrip(";")
        if connection._tracked_path == path:
            if normalized in {"pragma integrity_check", "pragma foreign_key_check"}:
                observed["checks"].append((connection, normalized,
                    original_execute(connection, "PRAGMA cache_size").fetchone()[0],
                    original_execute(connection, "PRAGMA foreign_keys").fetchone()[0],
                    original_execute(connection, "PRAGMA synchronous").fetchone()[0]))
                if validation_failure is not None:
                    raise validation_failure
            if (restore_failure and normalized == f"pragma cache_size={initial}"
                    and any(row[0] is connection for row in observed["checks"])):
                raise restore_error
        return original_execute(connection, sql, *args, **kwargs)

    def set_authorizer(connection, callback):
        if connection._tracked_path == path and callback is not None:
            observed["handoffs"].append((connection,
                original_execute(connection, "PRAGMA cache_size").fetchone()[0],
                connection.in_transaction,
                original_execute(connection, "PRAGMA query_only").fetchone()[0]))
        return original_authorizer(connection, callback)

    monkeypatch.setattr(ProjectionsDatabase, "read", read)
    monkeypatch.setattr(_TrackedConnection, "execute", execute)
    monkeypatch.setattr(_TrackedConnection, "set_authorizer", set_authorizer)
    return observed, restore_error


@pytest.mark.parametrize("initial", [-4096, 800])
@pytest.mark.parametrize("mode", ["ordinary", "protected"])
def test_analytics_full_validation_scopes_cache_before_protected_reader(
    tmp_path: Path, monkeypatch, initial: int, mode: str,
) -> None:
    from app.analytics.database import STARTUP_VALIDATION_CACHE_KIB

    database = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    observed, _ = _observe_startup_validation_cache(monkeypatch, database.path, initial)
    readers = []

    def reader(connection):
        readers.append(connection)
        assert connection.in_transaction
        return connection.execute("SELECT COUNT(*) FROM projection_generations").fetchone()[0]

    if mode == "protected":
        assert database.migration_runner.run_with_validated_read(reader) == ([], 0)
        assert observed["handoffs"] == [(readers[0], initial, True, 1)]
    else:
        assert database.migration_runner.run() == []
        assert observed["handoffs"] == []
    assert [row[1] for row in observed["checks"]] == [
        "pragma integrity_check", "pragma foreign_key_check"]
    assert observed["checks"][0][0] is observed["checks"][1][0]
    assert [row[2:] for row in observed["checks"]] == [
        (-STARTUP_VALIDATION_CACHE_KIB, 1, 2)] * 2
    assert observed["closing_cache"] == [initial]
    assert database.open_connection_count(database.path) == 0


@pytest.mark.parametrize("mode", ["protected", "standalone"])
@pytest.mark.parametrize("corruption", ["integrity", "foreign_key"])
@pytest.mark.parametrize("restore_failure", [False, True])
def test_full_validation_rejects_actual_corruption_and_preserves_primary_failure(
    tmp_path: Path, monkeypatch, mode: str, corruption: str, restore_failure: bool,
) -> None:
    from app.analytics.database import STARTUP_VALIDATION_CACHE_KIB
    from app.analytics.graph_store import GraphReferentialIntegrityError
    from app.persistence.migrations import MigrationError

    path = tmp_path / "analytics.sqlite3"
    database = ProjectionsDatabase(path)
    store = None
    if mode == "standalone":
        repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
        store = SQLiteAnalyticsProjectionStore(
            database, activation=repositories.projection_activation,
            canonical_identity_reader=identity_reader(repositories))
    with database.transaction() as connection:
        connection.execute("CREATE TABLE cache_parent (id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE cache_child (value INTEGER CHECK(value > 0),"
                           " parent_id INTEGER REFERENCES cache_parent(id))")
    raw = database.open_detached(path)
    try:
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute("PRAGMA ignore_check_constraints=ON")
        raw.execute("INSERT INTO cache_child VALUES (?, ?)",
                    (0, None) if corruption == "integrity" else (1, 999))
        raw.commit()
    finally:
        raw.close()
    initial = 800
    observed, _ = _observe_startup_validation_cache(
        monkeypatch, path, initial, restore_failure=restore_failure)
    readers = []
    if mode == "protected":
        error_type = MigrationError
        message = "integrity check failed" if corruption == "integrity" else "foreign-key check failed"
        run = lambda: database.migration_runner.run_with_validated_read(readers.append)
    else:
        error_type = ProjectionValidationError if corruption == "integrity" else GraphReferentialIntegrityError
        message = "integrity_invalid" if corruption == "integrity" else "foreign_key_invalid"
        monkeypatch.setattr(store, "_read_startup_generations", readers.append)
        run = store.reconcile_startup
    try:
        with pytest.raises(error_type, match=message):
            run()
        assert readers == []
        assert observed["handoffs"] == []
        assert [row[1] for row in observed["checks"]] == (
            ["pragma integrity_check"] if corruption == "integrity" else
            ["pragma integrity_check", "pragma foreign_key_check"])
        assert all(row[2:] == (-STARTUP_VALIDATION_CACHE_KIB, 1, 2)
                   for row in observed["checks"])
        assert observed["closing_cache"] == [
            -STARTUP_VALIDATION_CACHE_KIB if restore_failure else initial]
        assert database.open_connection_count(path) == 0
    finally:
        if store is not None:
            store.close()


@pytest.mark.parametrize("restore_failure", [False, True])
def test_protected_full_validation_cancellation_never_reaches_reader(
    tmp_path: Path, monkeypatch, restore_failure: bool,
) -> None:
    from app.analytics.database import STARTUP_VALIDATION_CACHE_KIB

    database = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    cancelled = asyncio.CancelledError()
    observed, _ = _observe_startup_validation_cache(
        monkeypatch, database.path, -4096,
        restore_failure=restore_failure, validation_failure=cancelled)
    readers = []
    with pytest.raises(asyncio.CancelledError) as failure:
        database.migration_runner.run_with_validated_read(readers.append)
    assert failure.value is cancelled
    assert readers == []
    assert observed["handoffs"] == []
    assert observed["closing_cache"] == [
        -STARTUP_VALIDATION_CACHE_KIB if restore_failure else -4096]
    assert database.open_connection_count(database.path) == 0


@pytest.mark.parametrize("mode", ["protected", "standalone"])
def test_successful_full_pair_does_not_handoff_when_cache_restoration_fails(
    tmp_path: Path, monkeypatch, mode: str,
) -> None:
    path = tmp_path / "analytics.sqlite3"
    database = ProjectionsDatabase(path)
    store = None
    if mode == "standalone":
        repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
        store = SQLiteAnalyticsProjectionStore(
            database, activation=repositories.projection_activation,
            canonical_identity_reader=identity_reader(repositories))
    observed, restore_error = _observe_startup_validation_cache(
        monkeypatch, path, -4096, restore_failure=True)
    readers = []
    if mode == "protected":
        run = lambda: database.migration_runner.run_with_validated_read(readers.append)
    else:
        monkeypatch.setattr(store, "_read_startup_generations", readers.append)
        run = store.reconcile_startup
    try:
        with pytest.raises(RuntimeError) as failure:
            run()
        assert failure.value is restore_error
        assert [row[1] for row in observed["checks"]] == [
            "pragma integrity_check", "pragma foreign_key_check"]
        assert readers == []
        assert observed["handoffs"] == []
        assert database.open_connection_count(path) == 0
    finally:
        if store is not None:
            store.close()


@pytest.mark.parametrize("statement", ["PRAGMA cache_size=-16", "PRAGMA query_only=OFF", "COMMIT"])
def test_protected_reader_still_rejects_cache_and_snapshot_mutation(
    tmp_path: Path, monkeypatch, statement: str,
) -> None:
    from app.persistence.migrations import MigrationError

    database = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    observed, _ = _observe_startup_validation_cache(monkeypatch, database.path, 800)
    readers = []

    def reader(connection):
        readers.append(connection)
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute(statement)
        assert connection.in_transaction
        return connection.execute("SELECT COUNT(*) FROM projection_generations").fetchone()[0]

    with pytest.raises(MigrationError, match="reader changed its scope"):
        database.migration_runner.run_with_validated_read(reader)
    assert observed["handoffs"] == [(readers[0], 800, True, 1)]
    assert observed["closing_cache"] == [800]
    assert database.open_connection_count(database.path) == 0

def test_publication_heads_follow_committed_metrics_only(tmp_path):
    from app.analytics.publication_events import publication_heads

    repositories = prepare_empty_canonical(tmp_path / "canonical.sqlite3")
    store = make_store(tmp_path / "analytics-projections.sqlite3", repositories)
    pipeline = pipeline_for(repositories, store)
    pipeline._uses_analysis_facts = False
    changes = []
    before = publication_heads(store.database, "account-a", now=0)
    other = publication_heads(store.database, "other", now=0)
    with store.database.observe_commits(lambda: changes.append(publication_heads(store.database, "account-a", now=0))):
        pipeline.project_account("account-a")
    after = publication_heads(store.database, "account-a", now=0)
    assert before["metrics"] != after["metrics"]
    assert before["findings"] == after["findings"]
    assert other == publication_heads(store.database, "other", now=0)
    assert changes and changes[-1] == after
    assert len({row["metrics"] for row in changes}) <= 2
    assert not any("account-a" in item for item in after.values())
