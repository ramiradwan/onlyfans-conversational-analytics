"""Check source-time retention at the live read boundary and after cleanup."""

from datetime import timedelta, timezone

import pytest

from app.analytics.graph_export import export_account
from app.analytics.historical_derivation import (
    PARTICIPANT_ANALYTICS_MAX_DAYS, historical_retention_cutoff, source_time_is_authorized,
)
from app.analytics.message_analysis.position import EXPIRY_MARGIN_US, RESULT_RETENTION
from app.analytics.message_analysis.read import MessageAnalysisUnavailable
from app.analytics.message_analysis.thread import IDLE_SECONDS
from app.models.analytics import WindowScope
from app.persistence.retention import CreatorVaultRetention
from tests.continuous_analytics_fixture import (
    ACCOUNT, NOW, advance, check_summary, cleanup, insert_message, make_fixture, stored_ids,
)

pytestmark = [pytest.mark.ci_tier("integration")]

TICK = timedelta(microseconds=1)


@pytest.fixture
def history(tmp_path, analytics_schema):
    fixture = make_fixture(tmp_path, conversations=1, messages=0, schema=analytics_schema)
    yield fixture
    cleanup(fixture)


def test_rows_and_export_exclude_messages_at_or_beyond_ninety_days(history):
    assert RESULT_RETENTION == timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS) == timedelta(days=90)
    cutoff = historical_retention_cutoff(NOW)
    assert cutoff == NOW - RESULT_RETENTION
    margin = timedelta(microseconds=EXPIRY_MARGIN_US)
    assert timedelta(seconds=IDLE_SECONDS) < margin == timedelta(minutes=1)
    with history.repositories.database.transaction() as db:
        for index, delta in enumerate((-TICK, timedelta(), TICK, margin, margin + TICK)):
            insert_message(db, "chat-0", f"boundary-{index}", cutoff + delta)
        advance(db)
    # The export uses the exact cutoff. The follower retires rows a minute early.
    model = history.source.account_read_model(ACCOUNT)
    projection = export_account(ACCOUNT, model, cutoff=cutoff).projection
    assert [item.sent_at for item in projection.message_enrichments] == [
        cutoff + TICK, cutoff + margin, cutoff + margin + TICK,
    ]
    history.follow()
    assert stored_ids(history) == {"boundary-4"}
    with history.rows.snapshot(ACCOUNT) as (state, _):
        assert state.window.scope is WindowScope.ALL_TIME
        assert state.window.start == state.window.end == cutoff + margin + TICK
        assert state.creator_metrics.message_count == 1
        assert state.graph.node_counts_by_kind["message"] == 1


@pytest.mark.parametrize("mixed", [False, True])
def test_expiry_blocks_reads_until_only_permitted_rows_remain(history, mixed):
    sent = NOW - timedelta(days=89) + TICK
    recent = NOW - timedelta(days=1)
    with history.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "old", sent)
        if mixed:
            insert_message(db, "chat-0", "recent", recent)
        advance(db)
    check_summary(history)
    due = sent + timedelta(days=90)
    history.clock.now = due - TICK
    with history.rows.snapshot(ACCOUNT) as (state, _):
        assert state.question_source(None)[:2] == (1 + mixed, due)
        assert state.graph.node_counts_by_kind["message"] == 1 + mixed
    history.clock.now = due
    with pytest.raises(MessageAnalysisUnavailable, match="expired"), history.rows.snapshot(ACCOUNT):
        pytest.fail("answered from expired rows")
    check_summary(history)
    assert stored_ids(history) == ({"recent"} if mixed else set())
    with history.rows.snapshot(ACCOUNT) as (state, _):
        assert state.question_source(None)[:2] == (int(mixed), recent + timedelta(days=90) if mixed else None)
        assert state.creator_metrics.message_count == len(state.conversation_metrics) == int(mixed)
        if mixed:
            assert state.window.start == state.window.end == recent
            assert state.graph.node_counts_by_kind["message"] == 1
        else:
            assert state.graph.node_counts_by_kind == {"participant": 1}
            assert state.graph.edge_count == 0


@pytest.mark.parametrize("horizon", [90, 365])
def test_exact_source_deadline_survives_indexed_retention(history, horizon):
    database = history.repositories.database
    retention = CreatorVaultRetention(database, clock=lambda: history.clock.now)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=horizon, creator_action_ref="choose")
    sent = (NOW - timedelta(days=88) + timedelta(microseconds=123456)).astimezone(
        timezone(timedelta(hours=5, minutes=30)))
    with database.transaction() as db:
        insert_message(db, "chat-0", "oldest", sent)
        advance(db)
    history.follow()
    due = sent.astimezone(timezone.utc) + timedelta(days=90)
    with history.rows.snapshot(ACCOUNT) as (state, _):
        assert state.question_source(None)[:2] == (1, due)
    for us in (-1, 0, 1):
        instant = due + timedelta(microseconds=us)
        assert source_time_is_authorized(sent, cutoff=historical_retention_cutoff(instant)) is (us < 0)
        assert retention.enforce(ACCOUNT, now=instant) == (["oldest"] if horizon == 90 and us == 0 else [])
    history.clock.now = due
    history.follow()
    assert not stored_ids(history)
    with database.read() as db:
        assert bool(db.execute("SELECT 1 FROM account_messages WHERE message_id='oldest'").fetchone()) is (horizon == 365)


def test_analytics_workspace_persists_no_raw_message_text(history):
    marker = "private-marker-7f6d39b6"
    with history.repositories.database.transaction() as db:
        insert_message(db, "chat-0", "message", NOW - timedelta(days=1), text=marker)
        advance(db)
    history.follow()
    assert stored_ids(history) == {"message"}
    with history.stores.projections.database.read_snapshot() as db:
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'message_analysis*'"):
            for row in db.execute(f'SELECT * FROM "{table}"'):
                for value in row:
                    if isinstance(value, bytes):
                        assert marker.encode() not in value, table
                    if isinstance(value, str):
                        assert marker not in value, table
