"""Analysis stays bound to original send times and the current canonical history."""

from datetime import timedelta

import pytest

from app.analytics.message_analysis.backup import analysis_high_water, analysis_pair_matches
from app.analytics.message_analysis.rows import MessageAnalyzer
from app.persistence.backup import backup_canonical_database
from tests.continuous_analytics_fixture import (
    ACCOUNT, NOW, advance, check_summary, cleanup, insert_message, reopen_fixture,
)
from tests.test_analytics_retention import history  # noqa: F401

pytestmark = [pytest.mark.ci_tier("integration")]


def _assert_only_source(fixture, sent_at):
    projection = check_summary(fixture).projection
    assert [item.sent_at for item in projection.message_enrichments] == [sent_at]
    with fixture.rows.snapshot(ACCOUNT) as (state, _):
        assert state.window.start == state.window.end == sent_at
        assert state.creator_metrics.message_count == 1
        assert state.graph.node_counts_by_kind["message"] == 1
        assert state.question_source(None)[:2] == (1, sent_at + timedelta(days=90))
    with fixture.stores.projections.database.read_snapshot() as rows:
        positions = analysis_high_water(rows)
    with fixture.repositories.database.read_snapshot() as source:
        assert len(positions) == 1 and analysis_pair_matches(source, positions)


def test_historical_ingestion_of_old_message_does_not_start_new_retention_period(history):
    recent = NOW - timedelta(days=3)
    with history.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "recent", recent)
        advance(db)
    _assert_only_source(history, recent)
    with history.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "historical", NOW - timedelta(days=120))
        advance(db)
    _assert_only_source(history, recent)


@pytest.mark.parametrize("next_day", [False, True])
def test_reanalysis_does_not_refresh_source_time_retention_due_at(history, monkeypatch, next_day):
    sent = NOW - timedelta(days=89) + timedelta(microseconds=1)
    with history.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "source", sent)
        advance(db)
    _assert_only_source(history, sent)
    history.clock.now += timedelta(hours=12 if next_day else 6)
    calls = []
    analyze = MessageAnalyzer.__call__

    def observe(self, account, message):
        calls.append(message["message_id"])
        return analyze(self, account, message)

    monkeypatch.setattr(MessageAnalyzer, "__call__", observe)
    with history.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='Support' WHERE message_id='source'")
        advance(db)
    _assert_only_source(history, sent)
    # Midnight also runs the daily comparison against the live message.
    assert calls == (["source", "source"] if next_day else ["source"])


def test_regeneration_after_projection_loss_uses_only_authorized_source_material(history, tmp_path):
    recent = NOW - timedelta(days=2)
    with history.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "historical", NOW - timedelta(days=140))
        insert_message(db, "chat-0", "recent", recent)
        advance(db)
    _assert_only_source(history, recent)
    directory = tmp_path / "recreated"
    directory.mkdir()
    backup_canonical_database(history.repositories.database, directory / "canonical.sqlite3")
    assert not (directory / "analytics.sqlite3").exists()
    fresh = reopen_fixture(directory, NOW)
    try:
        _assert_only_source(fresh, recent)
    finally:
        cleanup(fresh)
