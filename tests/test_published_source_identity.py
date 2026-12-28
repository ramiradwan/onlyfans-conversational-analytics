"""Check that live rows and restored messages agree on their source."""

from unittest.mock import Mock

import pytest

from app.analytics.message_analysis.read import MessageAnalysisUnavailable
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.analytics.canonical_source import HistoryAnalyticsSource
from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture, cleanup

pytestmark = [pytest.mark.ci_tier('integration')]


def test_backup_reads_content_even_when_the_revision_is_unchanged(tmp_path, monkeypatch):
    from app.analytics import source_snapshot
    from app.persistence.backup import _canonical_high_water

    fixture = make_fixture(tmp_path)
    scan = Mock(wraps=source_snapshot.scan_identity)
    monkeypatch.setattr(source_snapshot, "scan_identity", scan)
    try:
        with fixture.repositories.database.transaction() as db:
            before = _canonical_high_water(db)
            assert db.execute("UPDATE account_messages SET text='Changed' WHERE message_id='m-0-0'").rowcount == 1
            after = _canonical_high_water(db)
            assert before["account_identities"][ACCOUNT]["revision"] == after["account_identities"][ACCOUNT]["revision"]
            assert before["account_identities"][ACCOUNT]["content_digest"] != after["account_identities"][ACCOUNT]["content_digest"]
        assert scan.call_count == 2
    finally:
        cleanup(fixture)


def test_question_after_trigger_recheck_uses_no_scan(tmp_path, monkeypatch):
    from app.analytics import source_snapshot
    from app.analytics.query_sql import source_snapshot as pinned

    f = make_fixture(tmp_path)
    now = [0.0]
    monkeypatch.setattr(f.source._tokens, "_clock", lambda: now[0])
    scan = Mock(wraps=source_snapshot.scan_identity)
    monkeypatch.setattr(source_snapshot, "scan_identity", scan)
    try:
        for clock in (0, 59, 61):
            now[0] = clock
            with pinned(f.repositories.database, QuestionBudget(QuestionLimits())) as db:
                token = f.source.observed_token_in(db, ACCOUNT)
                assert token is not None
                if not clock:
                    original = token
                else:
                    assert token == original
        scan.assert_not_called()
    finally:
        cleanup(f)


@pytest.mark.parametrize("change", ["text", "delete", "sender", "removal_time"])
def test_account_rows_refuse_a_different_source_at_the_same_revision(tmp_path, change):
    from app.persistence.database import finish_canonical_change_record

    f = make_fixture(tmp_path, conversations=1)
    try:
        if change == "removal_time":
            with f.repositories.database.transaction() as db:
                db.execute("UPDATE account_messages SET is_deleted=1 WHERE message_id='m-0-0'")
        f.follow()
        before = f.source.read_identity(ACCOUNT)
        count = f.rows.read(ACCOUNT, lambda state: state.question_source(None)[0])
        assert count == (2 if change == "removal_time" else 3)
        assignment = {
            "text": "text=text||'x'",
            "delete": "is_deleted=1",
            "sender": "sender_platform_user_id='other'",
            "removal_time": "sent_at='2026-09-11T00:00:00+00:00'",
        }[change]
        with f.repositories.database.transaction() as db:
            assert db.execute(f"UPDATE account_messages SET {assignment} WHERE message_id='m-0-0'").rowcount == 1
            finish_canonical_change_record(db, restored=True)
        after = f.source.read_identity(ACCOUNT)
        assert before.revision == after.revision
        with pytest.raises(MessageAnalysisUnavailable, match="behind"):
            with f.rows.snapshot(ACCOUNT):
                pytest.fail("rows from before the restore were accepted")
        f.follow()
        current = f.rows.read(ACCOUNT, lambda state: state.question_source(None)[0])
        assert current == count - int(change == "delete")
    finally:
        cleanup(f)


def test_legacy_canonical_digest_restores_and_reconciles_with_saved_rows(tmp_path, monkeypatch):
    from app.analytics.factory import create_analytics_stores
    from app.analytics.identity import canonical_identity
    from app.analytics.message_analysis.thread import MessageAnalysisFollower
    from app.persistence import backup
    from app.persistence.factory import create_canonical_repositories
    from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
    from tests.continuous_analytics_fixture import legacy_model
    from tests.message_analysis_fixture import settle_rows

    f = make_fixture(tmp_path, conversations=1)
    canonical, projections = tmp_path / "source.backup", tmp_path / "rows.backup"
    try:
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_chats SET platform_user_id=NULL")
        f.follow()
        identity = canonical_identity(legacy_model(f.source))
        with monkeypatch.context() as patch:
            patch.setattr(backup.HistoryAnalyticsSource, "_untracked_identity", staticmethod(lambda *_: identity))
            manifest = backup.backup_canonical_database(f.repositories.database, canonical)
        backup.backup_projections_database(f.stores.projections.database, projections)
    finally:
        cleanup(f)
    assert backup.verify_backup(canonical) == manifest
    messages, rows = tmp_path / "restored.sqlite3", tmp_path / "restored-rows.sqlite3"
    restore_backup_pair_with_deletion_barriers(
        canonical, messages, projections_backup=projections, projections_destination=rows, now=NOW)
    restored = create_canonical_repositories("sqlite", canonical_path=messages)
    stores = create_analytics_stores(canonical_database=restored.database, projections_path=rows)
    follower = MessageAnalysisFollower(restored.database, stores.projections, lambda _: True, lambda: NOW)
    try:
        with pytest.raises(MessageAnalysisUnavailable, match="behind"):
            with follower.snapshot(ACCOUNT):
                pytest.fail("unreconciled rows after a restore")
        settle_rows(restored.database, stores.projections.database, lambda: NOW)
        assert follower.read(ACCOUNT, lambda state: state.creator_metrics.message_count) == 3
    finally:
        assert follower.close(1)
        stores.projections.close()


def test_missing_participant_is_distinct_from_placeholder(tmp_path):
    f = make_fixture(tmp_path, conversations=1)
    try:
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_chats SET platform_user_id=NULL")
            db.execute("UPDATE account_messages SET sender_platform_user_id='placeholder:chat-0'")
            missing = HistoryAnalyticsSource(connection=db).account_read_model(ACCOUNT).conversations["chat-0"]
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_chats SET platform_user_id='placeholder:chat-0'")
            named = HistoryAnalyticsSource(connection=db).account_read_model(ACCOUNT).conversations["chat-0"]
        assert missing["participant_missing"] is True
        assert not named.get("participant_missing")
        assert missing["platform_user_id"] == named["platform_user_id"]
        assert named["messages"][0]["sender_platform_user_id"] == named["platform_user_id"]
    finally:
        cleanup(f)


def test_pinned_conversation_does_not_mix_revisions(tmp_path):
    f = make_fixture(tmp_path, conversations=1)
    try:
        database = f.repositories.database
        with database.read_snapshot() as db:
            original = HistoryAnalyticsSource(connection=db).account_read_model(ACCOUNT).conversations["chat-0"]
            with database.transaction() as writer:
                writer.execute("UPDATE account_messages SET text=text||'x' WHERE message_id='m-0-0'")
            assert HistoryAnalyticsSource(connection=db).account_read_model(ACCOUNT).conversations["chat-0"] == original
        with database.read_snapshot() as db:
            assert HistoryAnalyticsSource(connection=db).account_read_model(ACCOUNT).conversations["chat-0"] != original
    finally:
        cleanup(f)


def test_supplied_autocommit_model_reads_one_revision(tmp_path):
    from tests.continuous_analytics_fixture import advance

    f = make_fixture(tmp_path, conversations=1)
    try:
        database = f.repositories.database
        expected = f.source.account_read_model(ACCOUNT)
        writes = []

        def change(sql):
            if "SELECT chat_id,message_id,text" in sql and not writes:
                with database.transaction() as writer:
                    writer.execute("UPDATE account_messages SET text=text||'x'")
                    advance(writer)
                writes.append(True)

        with database.read() as db:
            source = HistoryAnalyticsSource(connection=db)
            db.set_trace_callback(change)
            model = source.account_read_model(ACCOUNT)
            db.set_trace_callback(None)
            assert writes and not db.in_transaction
            assert model == expected
            assert source.account_read_model(ACCOUNT).view_revision == expected.view_revision + 1
    finally:
        cleanup(f)
