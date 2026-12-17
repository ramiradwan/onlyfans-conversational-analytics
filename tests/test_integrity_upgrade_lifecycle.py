"""Stores from before the optional integrity catalog rebuild through the scheduler."""
import pytest
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.factory import create_analytics_stores
from app.analytics.pipeline import AnalyticsPipeline
from app.analytics.scheduling import InProcessProjectionScheduler
from tests.continuous_analytics_fixture import ACCOUNT, NOW, cleanup, make_fixture
from tests.retired_graph_fixture import seed_retired_graph

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]

@pytest.mark.asyncio
async def test_legacy_startup_upgrades_once_without_changing_public_output(tmp_path, monkeypatch):
    f = make_fixture(tmp_path / "canonical", backend="memory")
    expected = f.pipeline.project_account(ACCOUNT).artifact
    with f.repositories.database.transaction() as db:
        db.execute("INSERT INTO findings_selections(installation_id,creator_account_id,selection_version,state,"
                   "profile_sha256,recovery_intent,selection_binding) VALUES('fixture',?,2,'selected',?,"
                   "'fixture-recovery',?)", (ACCOUNT, 'a' * 64, b'fixture-binding'))
        choice = tuple(db.execute('SELECT * FROM findings_selections').fetchone())
    database = seed_retired_graph(tmp_path / "analytics.sqlite3", version=20, account=ACCOUNT,
        identity=f.source.read_identity(ACCOUNT), activation=f.repositories.projection_activation, now=NOW, artifact=expected)
    with database.read() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 20
        old = db.execute("SELECT generation_id FROM projection_generations WHERE status='active'").fetchone()[0]
    f.source = HistoryAnalyticsSource(f.repositories.history)
    f.stores = create_analytics_stores('sqlite', projections_path=database.path,
        activation=f.repositories.projection_activation,
        canonical_identity_reader=f.source.read_identity, retention_clock=lambda: NOW, lazy=True)
    f.pipeline = AnalyticsPipeline(f.source, projections=f.stores.projections,
        enrichment=f.pipeline.enrichment, clock=lambda: NOW)

    obsolete_checks = []

    def obsolete_upgrade(*args):
        obsolete_checks.append(1)
        return False

    monkeypatch.setattr(AnalyticsPipeline, '_requires_integrity_upgrade', obsolete_upgrade, raising=False)
    scheduler = InProcessProjectionScheduler(f.pipeline, reconciliation_interval=30)
    try:
        await scheduler.start(recover=True)
        await scheduler.wait(ACCOUNT)
        store = f.stores.projections._store
        with store.database.read() as db:
            current, layout = db.execute("SELECT generation_id,graph_layout FROM projection_generations WHERE status='active'").fetchone()
            assert current != old and layout == 'analysis'
            assert not db.execute('SELECT 1 FROM projection_generations WHERE generation_id=?', (old,)).fetchone()
            assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert store.get_artifact(ACCOUNT) == expected
        assert await scheduler._projection_is_current(ACCOUNT, 1)
        assert not f.pipeline.build_candidate(ACCOUNT).requires_publication
        assert not obsolete_checks
        with f.repositories.database.read() as db:
            assert tuple(db.execute('SELECT * FROM findings_selections').fetchone()) == choice
    finally:
        assert await scheduler.close(timeout=10)
        cleanup(f)
