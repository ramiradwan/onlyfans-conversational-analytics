"""Upgrade populated analysis facts through the historical backfills and retire them."""

import json

import pytest

from app.analytics.database import ProjectionsDatabase
from app.persistence.backup import backup_projections_database, restore_backup, verify_backup
from tests.retired_graph_fixture import earlier_catalog, seed_legacy_summary

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.mark.parametrize("version", [46, 49, 50, 51])
def test_upgrades_run_the_original_backfills_before_retirement(tmp_path, version):
    path = tmp_path / "source.sqlite3"
    seed_legacy_summary(path, version=version)
    checkpoint = ProjectionsDatabase(path, migrations_dir=earlier_catalog(tmp_path, 52))
    with checkpoint.read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 52
        if version == 46:
            buckets = json.loads(db.execute("SELECT summary FROM analysis_metrics").fetchone()[0])
            assert len(buckets) == 1 and buckets[0][4] == 1
        else:
            raw, replies = db.execute("SELECT window_totals,reply_index FROM analysis_publications").fetchone()
            assert json.loads(raw)[9] == {"samples": 1, "coverage": 1.0, "all_model": False}
            assert replies == bytes(8)
    with ProjectionsDatabase(path).read() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='analysis_metrics'").fetchone()


@pytest.mark.parametrize("version", [46, 49, 50, 51])
def test_restore_upgrades_the_verified_file_without_publishing_old_totals(tmp_path, version):
    source = seed_legacy_summary(tmp_path / "source.sqlite3", version=version)
    backup, target = tmp_path / "source.backup", tmp_path / "restored.sqlite3"
    with source.read() as db:
        identity, = db.execute("SELECT store_id FROM projection_store_identity").fetchone()
    manifest = backup_projections_database(source, backup)
    assert manifest.schema_version == version
    assert verify_backup(backup, expected_store="projections") == manifest
    assert restore_backup(backup, target, expected_store="projections") == manifest
    with ProjectionsDatabase(target).read() as db:
        assert db.execute("SELECT store_id FROM projection_store_identity").fetchone()[0] == identity
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='analysis_publications'").fetchone()
        assert not db.execute("SELECT 1 FROM message_analysis").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert verify_backup(backup, expected_store="projections") == manifest
