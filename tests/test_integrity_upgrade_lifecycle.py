"""Upgrade while retaining user choices and rebuilding only the disposable analysis."""

from datetime import timedelta

import pytest

from app.analytics.factory import create_analytics_stores
from app.analytics.graph_export import export_account

from tests.continuous_analytics_fixture import ACCOUNT, NOW, cleanup, make_fixture
from tests.retired_graph_fixture import seed_retired_graph

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]

def test_legacy_startup_upgrades_once_without_changing_public_output(tmp_path):
    f = make_fixture(tmp_path / "canonical", backend="memory")
    expected = export_account(ACCOUNT, f.source.account_read_model(ACCOUNT), cutoff=NOW-timedelta(days=90))
    with f.repositories.database.transaction() as db:
        db.execute("INSERT INTO findings_selections(installation_id,creator_account_id,selection_version,state,"
                   "profile_sha256,recovery_intent,selection_binding) VALUES('fixture',?,2,'selected',?,"
                   "'fixture-recovery',?)", (ACCOUNT, 'a' * 64, b'fixture-binding'))
        choice = tuple(db.execute('SELECT * FROM findings_selections').fetchone())
    database = seed_retired_graph(tmp_path / "analytics.sqlite3", version=20, account=ACCOUNT,
        identity=f.source.read_identity(ACCOUNT), now=NOW, artifact=expected)
    with database.read() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 20
        assert db.execute("SELECT generation_id FROM projection_generations WHERE status='active'").fetchone()[0]
    from tests.message_analysis_fixture import settle_rows

    f.stores.projections.close()
    f.stores = create_analytics_stores(projections_path=database.path, canonical_database=f.repositories.database,
                                       retention_clock=lambda: NOW, lazy=True)
    f.stores.projections.ensure_ready()
    try:
        current = f.stores.projections.database
        assert current.migration_runner.last_backup_path is not None
        settle_rows(f.repositories.database, current, lambda: NOW)
        with current.read() as db:
            assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='projection_generations'").fetchone()
            assert db.execute("SELECT count(*) FROM message_analysis").fetchone()[0] == expected.projection.creator_metrics.message_count
            assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert current.migration_runner.run() == []
        with f.repositories.database.read() as db:
            assert tuple(db.execute('SELECT * FROM findings_selections').fetchone()) == choice
    finally:
        cleanup(f)
