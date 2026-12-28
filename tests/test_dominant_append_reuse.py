"""Only changed inputs should invoke the analyzer, including ties and late edits."""
from datetime import timedelta

import pytest

from app.analytics.message_analysis.rows import MessageAnalyzer
from tests.continuous_analytics_fixture import (
    ACCOUNT, NOW, advance, check_summary, cleanup, dominant_fixture, insert_message, reopen_fixture,
)

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.fixture
def analyzed(monkeypatch):
    original = MessageAnalyzer.__call__
    ids = []

    def observe(self, account, message):
        ids.append(message['message_id'])
        return original(self, account, message)

    monkeypatch.setattr(MessageAnalyzer, '__call__', observe)
    return ids


@pytest.mark.parametrize('mutation', ['edit', 'late', 'delete', 'participant'])
def test_prefix_changes_match_complete_conversation_work(tmp_path, mutation, analytics_schema):
    f = dominant_fixture(tmp_path, analytics_schema, size=48)
    try:
        f.follow()
        with f.repositories.database.transaction() as db:
            if mutation == 'edit':
                db.execute("UPDATE account_messages SET text='Changed prefix' WHERE message_id='dominant-0'")
            elif mutation == 'late':
                insert_message(db, 'chat-0', 'late-message', NOW - timedelta(days=1), 2)
            elif mutation == 'delete':
                db.execute("DELETE FROM account_messages WHERE message_id='dominant-0'")
            else:
                db.execute("UPDATE account_chats SET platform_user_id='different-participant' WHERE chat_id='chat-0'")
            insert_message(db, 'chat-0', 'new-last-message', NOW, 2)
            advance(db)
        check_summary(f)
    finally:
        cleanup(f)


@pytest.mark.parametrize('text', ['Hello, can you help tomorrow?', 'Bad service https://example.test/help $12'])
def test_append_changed_topics_and_sentiment_keep_full_rebuild_semantics(tmp_path, text, analytics_schema, analyzed):
    f = dominant_fixture(tmp_path, analytics_schema, size=48)
    try:
        f.follow()
        analyzed.clear()
        with f.repositories.database.transaction() as db:
            insert_message(db, 'chat-0', 'different-finding', NOW, 3, text=text)
            advance(db)
        check_summary(f)
        assert analyzed == ['different-finding']
    finally:
        cleanup(f)


def test_expired_prefix_cannot_use_append_reuse(tmp_path, analytics_schema):
    f = dominant_fixture(tmp_path, analytics_schema, size=48)
    try:
        f.follow()
        f.clock.now = NOW + timedelta(days=91)
        with f.repositories.database.transaction() as db:
            insert_message(db, 'chat-0', 'retained-new-message', f.clock.now, 2)
            advance(db)
        assert len(check_summary(f).projection.message_enrichments) == 1
    finally:
        cleanup(f)


def test_tied_timestamp_append_preserves_canonical_order(tmp_path, analytics_schema, analyzed):
    f = dominant_fixture(tmp_path, analytics_schema, size=48)
    try:
        with f.repositories.database.transaction() as db:
            insert_message(db, 'chat-0', 'a-tied-tail', NOW, 2)
            advance(db)
        f.follow()
        analyzed.clear()
        with f.repositories.database.transaction() as db:
            insert_message(db, 'chat-0', 'z-tied-tail', NOW, 2)
            advance(db)
        check_summary(f)
        assert analyzed == ['z-tied-tail']
    finally:
        cleanup(f)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("size", [
    96,
    pytest.param(1024, marks=[pytest.mark.slow, pytest.mark.ci_tier("scale")]),
])
def test_one_append_analyzes_only_the_new_input(tmp_path, analytics_schema, restart, size, analyzed):
    f = dominant_fixture(tmp_path, analytics_schema, size=size)
    try:
        f.follow()
        if restart:
            cleanup(f)
            f = reopen_fixture(tmp_path, NOW)
        analyzed.clear()
        with f.repositories.database.transaction() as db:
            insert_message(db, 'chat-0', 'new-last-message', NOW, size)
            advance(db)
        check_summary(f)
        assert analyzed == ['new-last-message']
    finally:
        cleanup(f)


@pytest.mark.parametrize("size,position", [
    (3, 1), (260, 258), (32, 1),
    pytest.param(514, 1, marks=[pytest.mark.slow, pytest.mark.ci_tier("scale")]),
])
def test_deletion_does_not_repeat_surviving_analysis(tmp_path, analytics_schema, analyzed, size, position):
    from app.persistence.retention import CreatorVaultRetention

    f = dominant_fixture(tmp_path, analytics_schema, size=size)
    try:
        f.follow()
        analyzed.clear()
        CreatorVaultRetention(f.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, f"dominant-{position}")
        check_summary(f)
        assert analyzed == []
    finally:
        cleanup(f)
