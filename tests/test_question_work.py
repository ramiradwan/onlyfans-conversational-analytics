"""Bound the work before and after a question source lookup."""

from unittest.mock import MagicMock, Mock

import pytest

from app.analytics.query_execution import QuestionBudget, QuestionCancelled, QuestionLimitExceeded, QuestionLimits
from app.analytics.opaque_refs import account_ref
from app.analytics.query_reader import RowQuestionReader

pytestmark = [pytest.mark.ci_tier("fast")]


def test_cancelled_question_does_no_source_work():
    rows = Mock()
    reader = RowQuestionReader(Mock(), rows, "owner", Mock(), Mock(), None)
    budget = QuestionBudget(QuestionLimits(), cancellation_check=lambda: True)
    with pytest.raises(QuestionCancelled):
        with reader.open(account_ref("owner"), budget):
            pytest.fail("a cancelled question reached the handler")
    rows.snapshot.assert_not_called()


def test_question_budget_includes_both_token_and_head():
    source, rows = Mock(), MagicMock()
    rows.snapshot.return_value.__enter__.return_value = (Mock(), ())
    reader = RowQuestionReader(source, rows, "owner", Mock(), Mock(), None)
    budget = QuestionBudget(QuestionLimits(max_records=1))
    with pytest.raises(QuestionLimitExceeded):
        with reader.open(account_ref("owner"), budget):
            pytest.fail("an oversized read reached the handler")
    assert budget.records_examined == 2
    source.observed_token_in.assert_not_called()
