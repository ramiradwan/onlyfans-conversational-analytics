"""Upgrade and protect the analytics database after removing graph generations."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from app.analytics.database import ProjectionsDatabase
from app.persistence.migrations import MigrationChecksumError, load_migration_catalog
from app.persistence.private_files import _windows_acl_is_owner_only

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]

NOW = datetime.now(timezone.utc)


def sql_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_projection_database_uses_required_profile_and_lifecycle_schema(
    tmp_path: Path,
) -> None:
    database = ProjectionsDatabase(tmp_path / "projections.sqlite3")
    with database.read() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        triggers = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            )
        }
        assert {
            "message_analysis_added",
            "message_analysis_reordered",
            "message_analysis_leaving",
            "message_analysis_removed",
        } <= triggers


def test_populated_projection_v2_metric_upgrade_discards_legacy_rows_and_restarts(
    tmp_path: Path,
) -> None:
    path = tmp_path / "projections.sqlite3"
    legacy_catalog = tmp_path / "projection-v2-migrations"
    legacy_catalog.mkdir()
    source_catalog = Path(__file__).parents[1] / "app" / "analytics" / "sql"
    for name in ("0001_projection_store.sql", "0002_generation_lifecycle.sql"):
        shutil.copy2(source_catalog / name, legacy_catalog / name)

    legacy = ProjectionsDatabase(path, migrations_dir=legacy_catalog)
    generation_id = str(uuid4())
    epoch = str(uuid4())
    with legacy.transaction() as connection:
        connection.execute(
            """
            INSERT INTO projection_publication_epochs (
                publication_epoch, scheduler_owner_id, state, opened_at
            ) VALUES (?, 'legacy-owner', 'open', ?)
            """,
            (epoch, sql_time(NOW)),
        )
        connection.execute(
            """
            INSERT INTO projection_generations (
                generation_id, creator_account_id, status, schema_version,
                build_version, canonical_revision, canonical_content_digest,
                canonical_high_water_json, pipeline_revision,
                pipeline_config_digest, pipeline_identity_digest,
                projection_digest, graph_digest, node_count, edge_count,
                activation_intent_id, witness_sequence, publication_epoch,
                owner_id, owner_pid, owner_process_started_at,
                owner_instance_nonce, lease_expires_at, started_at,
                validated_at, activated_at
            ) VALUES (?, 'SYNTHETIC-LEGACY-ACCOUNT-704', 'active', 2,
                      'legacy', 7, ?, '{}', 'legacy', ?, ?, ?, ?, 0, 0,
                      'legacy-intent', 9, ?, 'legacy-owner', 1234,
                      'legacy-start', 'legacy-nonce', ?, ?, ?, ?)
            """,
            (
                generation_id,
                "sha256:" + "1" * 64,
                "sha256:" + "2" * 64,
                "sha256:" + "3" * 64,
                "sha256:" + "4" * 64,
                "sha256:" + "5" * 64,
                epoch,
                sql_time(NOW + timedelta(hours=1)),
                sql_time(NOW),
                sql_time(NOW),
                sql_time(NOW),
            ),
        )
        connection.execute(
            """
            INSERT INTO graph_algorithm_metrics (
                generation_id, creator_account_id, metric_kind, algorithm,
                parameter_hash, result_json, computed_at,
                activation_intent_id, witness_sequence, publication_epoch
            ) VALUES (?, 'SYNTHETIC-LEGACY-ACCOUNT-704', 'centrality',
                      'degree', 'legacy-parameters', '{}', ?,
                      'legacy-intent', 9, ?)
            """,
            (generation_id, sql_time(NOW), epoch),
        )

    upgraded = ProjectionsDatabase(path)
    backup_path = upgraded.migration_runner.last_backup_path
    assert backup_path is not None and backup_path.exists()
    with upgraded.open_detached(backup_path) as backup:
        assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert backup.execute(
            "SELECT COUNT(*) FROM graph_algorithm_metrics"
        ).fetchone()[0] == 1
    with upgraded.read() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == (
            load_migration_catalog(source_catalog)[-1].version
        )
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_fragments'").fetchone() is None
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='enrichment_reuse'").fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name IN ('graph_algorithm_metrics','projection_generations')"
        ).fetchone() is None
        identity = connection.execute(
            "SELECT schema_identity FROM projection_store_identity"
        ).fetchone()[0]
        assert identity == "projection-v4"

    restarted = ProjectionsDatabase(path)
    with restarted.read() as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_populated_projection_v1_metric_upgrade_through_v5_is_restart_safe(
    tmp_path: Path,
) -> None:
    path = tmp_path / "projections-v1.sqlite3"
    legacy_catalog = tmp_path / "projection-v1-migrations"
    legacy_catalog.mkdir()
    source_catalog = Path(__file__).parents[1] / "app" / "analytics" / "sql"
    shutil.copy2(
        source_catalog / "0001_projection_store.sql",
        legacy_catalog / "0001_projection_store.sql",
    )
    legacy = ProjectionsDatabase(path, migrations_dir=legacy_catalog)
    generation_id = str(uuid4())
    marker = "SYNTHETIC-LEGACY-V1-ACCOUNT-881"
    with legacy.transaction() as connection:
        connection.execute(
            """
            INSERT INTO projection_generations (
                generation_id,creator_account_id,status,schema_version,
                build_version,canonical_revision,canonical_content_digest,
                canonical_high_water_json,pipeline_revision,
                pipeline_config_digest,pipeline_identity_digest,
                projection_digest,graph_digest,node_count,edge_count,
                owner_id,lease_expires_at,started_at,validated_at,activated_at
            ) VALUES (?, ?, 'active', 1, 'legacy-v1', 3, ?, '{}',
                      'legacy-v1', ?, ?, ?, ?, 0, 0, 'legacy-owner', ?, ?, ?, ?)
            """,
            (
                generation_id,
                marker,
                "sha256:" + "1" * 64,
                "sha256:" + "2" * 64,
                "sha256:" + "3" * 64,
                "sha256:" + "4" * 64,
                "sha256:" + "5" * 64,
                sql_time(NOW + timedelta(hours=1)),
                sql_time(NOW),
                sql_time(NOW),
                sql_time(NOW),
            ),
        )
        connection.execute(
            """
            INSERT INTO graph_algorithm_metrics (
                generation_id,creator_account_id,metric_kind,algorithm,
                parameter_hash,result_json,computed_at
            ) VALUES (?, ?, 'community', 'label_propagation',
                      'legacy-v1-parameters', '{}', ?)
            """,
            (generation_id, marker, sql_time(NOW)),
        )

    upgraded = ProjectionsDatabase(path)
    backup_path = upgraded.migration_runner.last_backup_path
    assert backup_path is not None and backup_path.exists()
    with upgraded.open_detached(backup_path) as backup:
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 1
        assert backup.execute(
            "SELECT COUNT(*) FROM graph_algorithm_metrics"
        ).fetchone()[0] == 1
    with upgraded.read() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == (
            load_migration_catalog(source_catalog)[-1].version
        )
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_fragments'").fetchone() is None
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='enrichment_reuse'").fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name IN ('graph_algorithm_metrics','projection_generations')"
        ).fetchone() is None
    with ProjectionsDatabase(path).read() as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_migration_checksum_tamper_is_detected(tmp_path: Path) -> None:
    path = tmp_path / "projections.sqlite3"
    database = ProjectionsDatabase(path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE schema_migrations SET checksum='bad' WHERE version=1"
        )
    with pytest.raises(MigrationChecksumError):
        ProjectionsDatabase(path)


@pytest.mark.skipif(os.name != "nt", reason="Windows DACL semantics")
def test_windows_database_and_sidecars_have_verified_owner_only_dacls(
    tmp_path: Path,
) -> None:
    path = tmp_path / "projections.sqlite3"
    database = ProjectionsDatabase(path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE schema_migrations SET applied_at=applied_at WHERE version=1"
        )
        candidates = [path, Path(f"{path}-wal"), Path(f"{path}-shm")]
        assert all(candidate.exists() for candidate in candidates)
        assert all(_windows_acl_is_owner_only(candidate) for candidate in candidates)
