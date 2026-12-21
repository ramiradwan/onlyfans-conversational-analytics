"""Bound the work before and after a question source lookup."""

from unittest.mock import Mock

import pytest

from app.analytics.query_execution import QuestionBudget, QuestionCancelled, QuestionLimitExceeded, QuestionLimits
from app.analytics.query_identity import canonical_question_identity
from app.analytics.source_tokens import SourceToken, SourceTokens

pytestmark = [pytest.mark.ci_tier("fast")]


def test_cancelled_question_does_no_source_work():
    db = Mock()
    budget = QuestionBudget(QuestionLimits(), cancellation_check=lambda: True)
    with pytest.raises(QuestionCancelled):
        canonical_question_identity(db, "owner", 1, budget)
    db.execute.assert_not_called()


def test_question_budget_includes_both_token_and_head(monkeypatch):
    token = SourceToken(1, "0" * 32, 1)
    monkeypatch.setattr(SourceTokens, "token", lambda self, db, account: token)
    budget = QuestionBudget(QuestionLimits(max_records=1))
    with pytest.raises(QuestionLimitExceeded):
        canonical_question_identity(None, "owner", token.revision, budget)
    assert budget.records_examined == 2
