"""Saved observation reads share admission and never request recovery."""
from unittest.mock import Mock

import pytest

from app.analytics import nlp_read_projection
from app.analytics.errors import ProjectionBackpressure, ProjectionStorageUnavailable, ProjectionUnavailable
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.nlp_report_read import ReportReadUnavailable
from app.analytics.query_execution import QuestionCancelled
from app.analytics.query_runtime import QuestionResources
from app.analytics.runtime import AnalyticsRuntime
from app.analytics.scheduling import InProcessProjectionScheduler
from app.analytics.source_tokens import publication_cut
from app.models.nlp_observations import ObservationLinksRequest
from app.security.local_sessions import build_runtime_policy
from app.security.runtime_policy import AuthContext
from app.services import insights_service
from tests.continuous_analytics_fixture import ACCOUNT, cleanup, make_fixture

pytestmark = pytest.mark.ci_tier('integration')


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    fixture = make_fixture(tmp_path)
    owner = QuestionResources(fixture.source, fixture.rows)
    scheduler = InProcessProjectionScheduler(fixture.rows)
    current = AnalyticsRuntime(fixture.source, fixture.rows, scheduler, owner)
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda: current)
    try:
        yield current
    finally:
        owner.close()
        assert owner.wait_closed()
        assert scheduler.abort()
        cleanup(fixture)


@pytest.fixture
def observation_policy():
    return build_runtime_policy(AuthContext('principal.synthetic', ACCOUNT, 'creator',
        platform_creator_id='platform.synthetic', session_id='session.synthetic'))


@pytest.fixture
def observation():
    return ObservationLinksRequest(request_version='analytics-findings-request.v1',
        expected_publication_id='123456781234412381234567890abcde',
        focus={'kind':'category','selection':{'task':'message_topics','category_id':'same'}})


def test_observation_owner_shares_slots_and_releases_on_refusal(
        observation_policy, observation, monkeypatch, runtime):
    owner = runtime.questions
    policy, request, result = observation_policy, observation, object()
    cancelled = Mock(return_value=False)
    calls = []

    def check_reserved_slot():
        assert owner._slots.acquire(blocking=False)
        try:
            assert not owner._slots.acquire(blocking=False)
        finally:
            owner._slots.release()

    def read(resources, actual_policy, actual_request, budget):
        assert resources is owner and actual_policy is policy and actual_request is request
        budget.check()
        cancelled.assert_called_once_with()
        check_reserved_slot()
        calls.append(True)
        return result

    monkeypatch.setattr(nlp_read_projection, 'read', read)
    assert owner.findings(policy, request, cancellation_check=cancelled) is result
    assert owner._slots.acquire(blocking=False) and owner._slots.acquire(blocking=False)
    try:
        with pytest.raises(ProjectionBackpressure):
            owner.findings(policy, request)
    finally:
        owner._slots.release()
        owner._slots.release()
    assert len(calls) == 1
    def refuse(*args, **kwargs):
        check_reserved_slot()
        raise ProjectionUnavailable()
    monkeypatch.setattr(nlp_read_projection, 'read', refuse)
    with pytest.raises(ProjectionUnavailable):
        owner.findings(policy, request)
    assert owner._slots.acquire(blocking=False) and owner._slots.acquire(blocking=False)
    owner._slots.release()
    owner._slots.release()


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "maintain"), [
    (None, False),
    (ProjectionUnavailable(building=True), False),
    (ProjectionStorageUnavailable(), False),
    (EvidenceUnavailable(), False),
    (ReportReadUnavailable("report_selection_changed"), False),
    (ReportReadUnavailable("report_selection_changed", maintain=True), True),
])
async def test_observation_service_only_wakes_maintenance_when_requested(
        observation_policy, observation, monkeypatch, error, maintain, runtime):
    result = object()
    owner = runtime.questions
    read_call = Mock(wraps=owner.findings)
    discard = Mock(wraps=owner.discard)
    install = Mock(wraps=owner.evidence._install)
    monkeypatch.setattr(owner.evidence, '_install', install)
    monkeypatch.setattr(owner, 'findings', read_call)
    monkeypatch.setattr(owner, 'discard', discard)

    def read(resources, policy, actual_request, budget):
        assert resources is owner and policy is observation_policy and actual_request is observation
        budget.check()
        with runtime.source.history.database.read_snapshot() as db:
            cut = publication_cut(db, ACCOUNT)
        assert cut is not None
        resources.evidence.bind_report(policy, [], resources.report_clock(), budget,
                                       resources.evidence.binding_epoch(), source_cut=cut)
        install.assert_not_called()
        if error is not None:
            raise error
        return result

    maintenance = Mock(wraps=runtime.scheduler.request_report_maintenance)
    monkeypatch.setattr(runtime.scheduler, "request_report_maintenance", maintenance)
    monkeypatch.setattr(nlp_read_projection, "read", read)
    if error is None:
        assert await insights_service.fetch_findings(observation_policy, observation) is result
        install.assert_called_once()
    else:
        with pytest.raises(type(error)) as raised:
            await insights_service.fetch_findings(observation_policy, observation)
        assert raised.value is error
        install.assert_not_called()
    discard.assert_not_called()
    read_call.assert_called_once()
    assert read_call.call_args.kwargs["cancellation_check"]() is True
    if maintain:
        maintenance.assert_called_once_with(ACCOUNT)
    else:
        maintenance.assert_not_called()
    assert runtime.rows._thread is None


@pytest.mark.asyncio
async def test_observation_service_rejects_closed_owner(observation_policy, observation, runtime):
    runtime.questions.close()
    with pytest.raises(ProjectionUnavailable):
        await insights_service.fetch_findings(observation_policy, observation)


@pytest.mark.asyncio
async def test_cancelled_observation_service_signals_abandoned_read(observation_policy, observation, monkeypatch, runtime):
    import asyncio
    from threading import Event

    started, release, finished, cancelled = Event(), Event(), Event(), Event()
    budgets = []

    def read(owner, policy, request, budget):
        budget.check()
        budgets.append(budget)
        started.set()
        try:
            assert release.wait(5)
            budget.check()
        except QuestionCancelled:
            cancelled.set()
            raise
        finally:
            finished.set()

    monkeypatch.setattr(nlp_read_projection, "read", read)
    task = asyncio.create_task(insights_service.fetch_findings(observation_policy, observation))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(QuestionCancelled):
            budgets[0].check()
        assert not runtime.questions.wait_closed(timeout=0)
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert cancelled.is_set()
    assert await asyncio.to_thread(runtime.questions.wait_closed)
