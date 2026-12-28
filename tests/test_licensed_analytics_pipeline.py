"""New analysis needs the account's stored authority, including during initial fill."""

import pytest

from app.analytics import runtime
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.message_analysis.rows import MessageAnalyzer
from app.core.config import settings
from app.persistence.factory import create_canonical_repositories
from app.security import analysis_authorization
from app.security.runtime_policy import RuntimeAuthorizationDenied
from tests.analytics_fixture_clock import fixture_clock
from tests.analytics_runtime_fixture import follow
from tests.test_analytics_backend_rework import seed_canonical_snapshot, snapshot

pytestmark = [pytest.mark.ci_tier("integration")]


def test_refusal_prevents_the_first_message_from_reaching_the_analyzer(monkeypatch, tmp_path):
    payload = snapshot("creator-beta")
    repositories = create_canonical_repositories("sqlite", canonical_path=tmp_path / "history.sqlite3")
    seed_canonical_snapshot(repositories.history, payload)
    checked = []

    def deny(store, account):
        checked.append(account)
        raise RuntimeAuthorizationDenied("Current analysis admission is required")

    monkeypatch.setattr(settings, "identity_binding_source", "verified_grants")
    monkeypatch.setattr(analysis_authorization, "require_stored_analysis_run", deny)
    monkeypatch.setattr(runtime, "_auth_store", lambda _: object())
    monkeypatch.setattr(runtime, "_utc_now", fixture_clock)
    monkeypatch.setattr(MessageAnalyzer, "__call__", lambda *_: pytest.fail("unlicensed analysis"))
    previous = runtime._DEFAULT_CONFIGURATION
    owned = runtime.configure_default_analytics_runtime(HistoryAnalyticsSource(repositories.history),
        backend="sqlite", projections_path=tmp_path / "rows.sqlite3")
    try:
        follow(owned)
        assert set(checked) == {payload.creator_account_id}
        with owned.rows.projections.database.read() as db:
            assert not db.execute("SELECT 1 FROM message_analysis").fetchone()
    finally:
        runtime.reset_analytics_runtimes()
        runtime._DEFAULT_CONFIGURATION = previous
