"""A committed append changes only one analysis input and fences previous answers."""

from datetime import timedelta

import pytest

from app.analytics.errors import ProjectionUnavailable
from app.analytics.message_analysis import follow
from app.analytics.query_runtime import QuestionResources
from tests.continuous_analytics_fixture import ACCOUNT, NOW, advance, check_summary, cleanup, dominant_fixture, insert_message
from tests.test_analytics_evidence import policy

pytestmark = [pytest.mark.ci_tier("integration")]


def test_eligible_append_does_not_materialize_full_canonical_prefix(tmp_path, monkeypatch):
    f = dominant_fixture(tmp_path)
    try:
        f.follow()
        original = follow.read_messages
        seen = []

        def observe(*args, **kwargs):
            found = original(*args, **kwargs)
            seen.extend(m["message_id"] for m in found.values())
            return found

        monkeypatch.setattr(follow, "read_messages", observe)
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "stream-new-tail", NOW, 2)
            advance(db)
        check_summary(f)
        assert seen == ["stream-new-tail"]
    finally:
        cleanup(f)


def test_questions_refuse_previous_answer_until_append_is_analyzed(tmp_path):
    f = dominant_fixture(tmp_path)
    resources = QuestionResources(f.source, f.rows, clock=lambda: NOW)
    plan = dict(timezone="UTC", start=NOW - timedelta(days=1), end=NOW, cutoff=NOW,
                question="no_later_creator_reply.v1")
    try:
        f.follow()
        before = resources.execute(policy(ACCOUNT), plan).question.snapshot
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-1", "pending-tail", NOW, 2)
            advance(db)
        with pytest.raises(ProjectionUnavailable):
            resources.execute(policy(ACCOUNT), plan)
        f.follow()
        after = resources.execute(policy(ACCOUNT), plan).question.snapshot
        assert after.source_revision > before.source_revision
        assert after.source_message_count == before.source_message_count + 1
    finally:
        resources.close()
        cleanup(f)
