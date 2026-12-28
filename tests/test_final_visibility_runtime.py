"""A reply to the newest inbound message contributes to response metrics."""

import pytest

from tests.continuous_analytics_fixture import NOW, advance, check_summary, cleanup, dominant_fixture, insert_message

pytestmark = [pytest.mark.ci_tier("integration")]


def test_new_response_sample_matches_independent_metrics(tmp_path):
    f = dominant_fixture(tmp_path)
    try:
        f.follow()
        # First add an inbound tail so the next outbound tail creates a response-time sample.
        with f.repositories.database.transaction() as db:
            insert_message(db,'chat-0','inbound-boundary',NOW,2)
            advance(db)
        f.follow()
        with f.repositories.database.transaction() as db:
            insert_message(db,'chat-0','outbound-response',NOW.replace(microsecond=1),3)
            advance(db)
        check_summary(f)
    finally:
        cleanup(f)
