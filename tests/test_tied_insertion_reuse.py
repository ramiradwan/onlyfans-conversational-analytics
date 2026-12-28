"""One insertion into a short conversation leaves longer conversations alone."""

from datetime import timedelta

import pytest

from tests.continuous_analytics_fixture import NOW, advance, check_summary, cleanup, insert_message, make_fixture

pytestmark = [pytest.mark.ci_tier("integration")]


def insertion_fixture(path):
    f = make_fixture(path, conversations=3, messages=0, initial_revision=0)
    with f.repositories.database.transaction() as db:
        for chat, count in ((0, 1024), (1, 500), (2, 2)):
            for i in range(count):
                at = NOW - timedelta(hours=48) + timedelta(seconds=i)
                insert_message(db, f'chat-{chat}', f'input-{chat}-{i}', at, i)
    f.follow()
    with f.repositories.database.transaction() as db:
        insert_message(db, 'chat-1', 'visibility-ordinary-small', NOW - timedelta(microseconds=1), 2)
        advance(db)
    f.follow()
    return f


def test_tied_insertion_does_not_rebuild_unchanged_conversations(tmp_path, monkeypatch):
    from app.analytics.message_analysis.rows import MessageAnalyzer

    fixture = insertion_fixture(tmp_path)
    try:
        seen = []
        original = MessageAnalyzer.__call__

        def observe(self, account, message):
            seen.append(message["chat_id"])
            return original(self, account, message)

        monkeypatch.setattr(MessageAnalyzer, '__call__', observe)
        with fixture.repositories.database.transaction() as db:
            insert_message(db, 'chat-2', 'visibility-idle-small', NOW - timedelta(hours=48), 3)
            advance(db)
        check_summary(fixture)
        assert seen == ['chat-2']
    finally:
        cleanup(fixture)
