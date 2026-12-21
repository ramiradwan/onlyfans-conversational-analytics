"""Question reads must keep verifying the source trigger definitions."""

import pytest

from app.analytics.source_tokens import SourceTokens
from tests.continuous_analytics_fixture import ACCOUNT, cleanup, make_fixture

pytestmark = [pytest.mark.ci_tier("integration")]


def test_question_trigger_checks_have_a_fixed_deadline(tmp_path):
    fixture = make_fixture(tmp_path)
    now = [0]
    source = fixture.source
    source._tokens = SourceTokens(monotonic=lambda: now[0])
    try:
        with fixture.repositories.database.read() as db:
            checks = []
            db.set_trace_callback(lambda sql: checks.append(1) if "SELECT name,sql FROM sqlite_master" in sql else None)
            first = source._tokens.token(db, ACCOUNT)
            assert first and len(checks) == 1
            now[0] = 59
            assert source._tokens.token(db, ACCOUNT) == first
            assert len(checks) == 1
            now[0] = 60
            assert source._tokens.token(db, ACCOUNT) == first
            assert len(checks) == 2
            db.execute("BEGIN")
            db.execute("DROP TRIGGER analytics_source_token_account_messages_update")
            assert source._tokens.token(db, ACCOUNT) is None
            assert len(checks) == 3
            db.rollback()
            assert source._tokens.token(db, ACCOUNT) == first
            assert len(checks) == 4
    finally:
        cleanup(fixture)
