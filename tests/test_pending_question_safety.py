"""Pending reads preserve validation and never establish a ready generation."""
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from app.analytics.query_reader import PublishedQuestionReader
from app.analytics.query_service import AnalyticsQuestionService,RegisteredQuestion
from app.analytics.query_runtime import QuestionResources
from app.analytics.errors import InvalidAnalyticsRequest,ProjectionUnavailable
from app.analytics.query_execution import QuestionCancelled,QuestionResultInvalid
from app.analytics.query_cursor import InvalidQuestionCursor
from tests.test_analytics_question_service import policy,plan,NOW,ACCOUNT

pytestmark = [pytest.mark.ci_tier("fast")]


def service(pending):
    source=SimpleNamespace(open_question_scope=Mock(side_effect=AssertionError('source read')))
    evidence=SimpleNamespace(clear_account=Mock())
    reader=PublishedQuestionReader(source,None,ACCOUNT,policy(),evidence,'revision','digest',preparing=pending)
    engine=AnalyticsQuestionService(reader,[RegisteredQuestion('no_later_creator_reply.v1','canonical.v1',lambda *args:None)],clock=lambda:NOW)
    return engine,source,evidence


def test_preparing_response_follows_request_and_cursor_validation():
    engine,source,evidence=service(lambda account:True)
    with pytest.raises(InvalidAnalyticsRequest):engine.execute(policy(),plan(timezone='invalid'))
    with pytest.raises(InvalidQuestionCursor):engine.execute(policy(),plan(cursor='broken'))
    with pytest.raises(QuestionCancelled):engine.execute(policy(),plan(),cancellation_check=lambda:True)
    with pytest.raises(ProjectionUnavailable) as result:engine.execute(policy(),plan())
    assert result.value.code=='analytics_projection_building'
    source.open_question_scope.assert_not_called()
    evidence.clear_account.assert_called_once()


def test_foreign_account_is_rejected_before_read_or_pending_notice():
    pending=Mock(return_value=True);engine,source,evidence=service(pending)
    with pytest.raises(QuestionResultInvalid):engine.execute(policy('another'),plan())
    pending.assert_not_called();source.open_question_scope.assert_not_called()


def test_pending_cannot_supply_an_answer_after_update_ends():
    flag=[True];engine,source,evidence=service(lambda account:flag[0])
    with pytest.raises(ProjectionUnavailable):engine.execute(policy(),plan())
    flag[0]=False
    with pytest.raises(QuestionResultInvalid):engine.execute(policy(),plan())
    source.open_question_scope.assert_called_once()


@pytest.mark.parametrize('force_requested', [0, 1])
@pytest.mark.parametrize('condition', [
    'closed', 'publication_closed', 'cancelled', 'no_epoch', 'no_work',
    'not_attempted', 'no_cancellation',
])
def test_scheduler_pending_notice_ends_with_ownership(condition, force_requested):
    from app.analytics.scheduling import InProcessProjectionScheduler,_AccountWork,_CancellationToken
    scheduler = InProcessProjectionScheduler(Mock())
    scheduler._publication_epoch='epoch';scheduler._scheduler_owner_id='owner'
    work = _AccountWork(
        requested_revision=2, attempted_revision=2, cancellation=_CancellationToken(),
        force_requested=force_requested,
    )
    scheduler._work = {ACCOUNT: work}
    assert scheduler._pending_question_state(ACCOUNT)==('owner','epoch',2)
    if condition=='closed':
        assert scheduler.abort() and scheduler.closed
        assert work.cancellation.cancelled()
    elif condition=='publication_closed':scheduler._publication_closed.set()
    elif condition=='cancelled':work.cancellation.cancel()
    elif condition=='no_epoch':scheduler._publication_epoch=None
    elif condition=='no_work':scheduler._work.clear()
    elif condition=='not_attempted':work.attempted_revision=None
    else:work.cancellation=None
    assert scheduler._pending_question_state(ACCOUNT) is None
    if condition == 'publication_closed':
        scheduler._publication_closed.clear()
    assert scheduler.abort()
