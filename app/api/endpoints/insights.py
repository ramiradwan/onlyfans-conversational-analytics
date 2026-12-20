"""Session-bound HTTP access to active canonical analytics projections."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse, StreamingResponse
import asyncio
import anyio

from app.analytics.publication_events import publication_events
from app.analytics.evidence_contracts import EvidenceContextRequest, ResolvedEvidence, ResolvedEvidenceContext
from app.analytics.query_contracts import QuestionEvidence, QuestionPlan, QuestionResult
from app.api.security import get_runtime_policy, verify_csrf_token, verify_same_origin


from app.analytics.errors import (
    AnalyticsError,
    CanonicalAccountNotFound,
    InvalidAnalyticsRequest,
    ProjectionUnavailable,
)
from app.api.activation import require_activated_runtime
from app.api.dependencies import (
    account_bound_to_session,
    get_analytics_account_session,
    get_authenticated_account_session,
    get_scoped_analytics_session,
)
from app.models.analytics import AnalyticsProjection
from app.security.runtime_policy import RuntimePolicy
from app.models.insights import (
    AnalyticsErrorResponse,
    AnalyticsUpdate,
    ResponseTimeMetricsResponse,
    SentimentTrendResponse,
    TopicMetricsCollection,
    FindingsReadiness,
    FindingsRequest,
    GroupedFindingsRequest,
    FindingsResponse,
)
from app.services import insights_service
from app.models.nlp_literals import LITERAL_OFFSET_CEILING, LiteralFindingsRequest, LiteralFindingsResponse
from app.models.question_evidence import ReportEvidenceReference, SourceId
from app.models.recurring_mentions import (
    ConversationSubjectsReport, ConversationSubjectsRequest, RecurringMentionsReport, RecurringMentionsRequest,
)
from app.models.nlp_observations import ObservationLinksRequest, ObservationLinksResponse


router = APIRouter(
    prefix="/api/v1/insights",
    tags=["Insights"],
    dependencies=[Depends(require_activated_runtime)],
)

PROTECTED_ERROR_RESPONSES = {
    status: {"model": AnalyticsErrorResponse}
    for status in (404, 422, 503)
}


class AnalyticsPublicationResponse(StreamingResponse):
    """Send invalidations, never findings, under the current account session."""

    def __init__(self, account, authorize, *, events=publication_events):
        self.account, self.authorize, self.events = account, authorize, events
        self.listener = None
        self.headers_for_stream = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        super().__init__(self.frames(), media_type="text/event-stream", headers=self.headers_for_stream)

    async def __call__(self, scope, receive, send):
        self.listener = self.events.subscribe(self.account)
        if self.listener is None:
            await JSONResponse({}, status_code=429, headers=self.headers_for_stream)(scope, receive, send)
            return
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.events.unsubscribe(self.listener)

    async def frames(self):
        signal = self.listener[2]
        try:
            while True:
                for event in signal.take():
                    await anyio.to_thread.run_sync(self.authorize)
                    yield f"event: {event}\ndata: {{}}\n\n"
                while not signal.is_set():
                    try:
                        await asyncio.wait_for(signal.wait(), 15)
                    except TimeoutError:
                        await anyio.to_thread.run_sync(self.authorize)
                        yield ": keepalive\n\n"
        except HTTPException:
            return


@router.get("/events", include_in_schema=False)
async def analytics_publications(request: Request,
        policy: RuntimePolicy = Depends(get_authenticated_account_session)):
    account = account_bound_to_session(policy, None)
    if request.url.query or request.headers.get("sec-fetch-site") not in (None, "same-origin"):
        raise HTTPException(403, "Request is not authorized")

    def authorize():
        require_activated_runtime()
        current = get_runtime_policy(request)
        if current.identity != policy.identity or account_bound_to_session(current, None) != account:
            raise HTTPException(401, "Session changed")

    return AnalyticsPublicationResponse(account, authorize)


def _timestamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as error:
        raise InvalidAnalyticsRequest(
            "analytics_timestamp_invalid",
            "An analytics timestamp is invalid.",
        ) from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InvalidAnalyticsRequest(
            "analytics_timestamp_timezone_required",
            "Analytics timestamps must include a timezone.",
        )
    return parsed


def _analytics_http_error(error: AnalyticsError) -> HTTPException:
    if isinstance(error, CanonicalAccountNotFound):
        status_code = 404
        availability = "unavailable"
    elif isinstance(error, ProjectionUnavailable):
        status_code = 503
        availability = error.availability
    elif isinstance(error, InvalidAnalyticsRequest):
        status_code = 422
        availability = "unavailable"
    else:
        status_code = 503
        availability = "unavailable"
    detail: dict[str, str | bool] = {
        "code": error.code,
        "message": error.public_message,
        "availability": availability,
    }
    if isinstance(error, ProjectionUnavailable):
        detail["retryable"] = error.retryable
    return HTTPException(status_code=status_code, detail=detail)


def _request_context(
    policy: RuntimePolicy,
    creator_account_id: str | None,
    start_date: str | None,
    end_date: str | None,
) -> tuple[str, datetime | None, datetime | None]:
    account_id = account_bound_to_session(policy, creator_account_id)
    return account_id, _timestamp(start_date), _timestamp(end_date)


@router.get(
    "/topics",
    response_model=TopicMetricsCollection,
    operation_id="getTopics",
    responses=PROTECTED_ERROR_RESPONSES,
)
async def get_topic_metrics(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    creator_account_id: str | None = Query(None),
    policy: RuntimePolicy = Depends(
        get_analytics_account_session, scope="function"
    ),
) -> TopicMetricsCollection:
    try:
        account_id, start, end = _request_context(
            policy, creator_account_id, start_date, end_date
        )
        return await insights_service.fetch_topic_metrics(start, end, account_id)
    except AnalyticsError as error:
        raise _analytics_http_error(error) from error


@router.get(
    "/sentiment-trend",
    response_model=SentimentTrendResponse,
    operation_id="getSentimentTrend",
    responses=PROTECTED_ERROR_RESPONSES,
)
async def get_sentiment_trend(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    creator_account_id: str | None = Query(None),
    policy: RuntimePolicy = Depends(
        get_analytics_account_session, scope="function"
    ),
) -> SentimentTrendResponse:
    try:
        account_id, start, end = _request_context(
            policy, creator_account_id, start_date, end_date
        )
        return await insights_service.fetch_sentiment_trend(start, end, account_id)
    except AnalyticsError as error:
        raise _analytics_http_error(error) from error


@router.get(
    "/response-time",
    response_model=ResponseTimeMetricsResponse,
    operation_id="getResponseTimeMetrics",
    responses=PROTECTED_ERROR_RESPONSES,
)
async def get_response_time_metrics(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    creator_account_id: str | None = Query(None),
    policy: RuntimePolicy = Depends(
        get_analytics_account_session, scope="function"
    ),
) -> ResponseTimeMetricsResponse:
    try:
        account_id, start, end = _request_context(
            policy, creator_account_id, start_date, end_date
        )
        return await insights_service.fetch_response_time_metrics(
            start, end, account_id
        )
    except AnalyticsError as error:
        raise _analytics_http_error(error) from error


@router.get(
    "/full",
    response_model=AnalyticsUpdate,
    operation_id="getFullAnalytics",
    responses=PROTECTED_ERROR_RESPONSES,
)
async def get_full_analytics(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    creator_account_id: str | None = Query(None),
    policy: RuntimePolicy = Depends(
        get_analytics_account_session, scope="function"
    ),
) -> AnalyticsUpdate:
    try:
        account_id, start, end = _request_context(
            policy, creator_account_id, start_date, end_date
        )
        return await insights_service.build_analytics_update(
            account_id, start, end
        )
    except AnalyticsError as error:
        raise _analytics_http_error(error) from error


@router.get(
    "/projection",
    response_model=AnalyticsProjection,
    operation_id="getAnalyticsProjection",
    responses=PROTECTED_ERROR_RESPONSES,
)
async def get_projection(
    creator_account_id: str | None = Query(None),
    policy: RuntimePolicy = Depends(
        get_analytics_account_session, scope="function"
    ),
) -> AnalyticsProjection:
    account_id = account_bound_to_session(policy, creator_account_id)
    try:
        return await insights_service.active_projection(account_id)
    except AnalyticsError as error:
        raise _analytics_http_error(error) from error



async def get_findings(request: Request, response: Response,
        request_version: str = Query(...), expected_publication_id: str = Query(...),
        start_date: str | None = None, end_date: str | None = None,
        direction: str = Query('all',pattern=r'^(all|inbound|outbound)$'),
        evidence_offset: int = Query(0,ge=0,le=1_000_000), evidence_limit: int = Query(50,ge=1,le=100),
        conversation_ref: str | None = Query(None,pattern=r'^c1:[0-9a-f]{64}$'),
        conversation_offset: int = Query(0,ge=0,le=100_000), conversation_limit: int = Query(50,ge=1,le=100),
        category_task: str | None = None, category_id: str | None = None,
        view: str | None = Query(None, pattern=r'^grouped$'),
        expected_navigation_sha256: str | None = Query(None, pattern=r'^sha256:[0-9a-f]{64}$'),
        policy: RuntimePolicy = Depends(get_scoped_analytics_session, scope="function")):
    account_bound_to_session(policy,None)
    response.headers['Cache-Control'] = 'no-store'
    allowed = {'request_version','expected_publication_id','start_date','end_date','direction',
               'evidence_offset','evidence_limit','conversation_ref','conversation_offset','conversation_limit',
               'category_task','category_id','view','expected_navigation_sha256'}
    try:
        if any(key not in allowed or len(request.query_params.getlist(key)) != 1 for key in request.query_params):
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid','The findings request is invalid.')
        if (category_task is None) != (category_id is None):
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid','The findings request is invalid.')
        if view is None and expected_navigation_sha256 is not None:
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid','The findings request is invalid.')
        request_model = GroupedFindingsRequest if view == 'grouped' else FindingsRequest
        navigation = {} if view is None else {'view': view, 'expected_navigation_sha256': expected_navigation_sha256}
        plan = request_model(request_version=request_version,
            expected_publication_id=expected_publication_id,start_date=_timestamp(start_date),end_date=_timestamp(end_date),
            direction=direction,evidence_offset=evidence_offset,evidence_limit=evidence_limit,
            conversation_ref=conversation_ref,conversation_offset=conversation_offset,conversation_limit=conversation_limit,
            category_filter=None if category_task is None else {'task':category_task,'category_id':category_id}, **navigation)
        return await insights_service.fetch_findings(policy,plan)
    except AnalyticsError as error:
        failure = _analytics_http_error(error)
        failure.headers = {'Cache-Control':'no-store'}
        raise failure from None
    except (ValueError,TypeError):
        raise HTTPException(422,detail={'code':'analytics_findings_request_invalid',
            'message':'The findings request is invalid.','availability':'unavailable'},
            headers={'Cache-Control':'no-store'}) from None


async def get_literal_findings(request: Request, response: Response,
        request_version: str = Query(...), expected_publication_id: str = Query(...),
        start_date: str | None = None, end_date: str | None = None,
        direction: str = Query('all', pattern=r'^(all|inbound|outbound)$'),
        evidence_offset: int = Query(0, ge=0, le=LITERAL_OFFSET_CEILING), evidence_limit: int = Query(50, ge=1, le=100),
        conversation_ref: str | None = Query(None, pattern=r'^c1:[0-9a-f]{64}$'),
        category_task: str | None = None, category_id: str | None = None,
        row_offset: int = Query(0, ge=0, le=LITERAL_OFFSET_CEILING), row_limit: int = Query(50, ge=1, le=100),
        subject_id: int | None = Query(None, ge=1, le=9_007_199_254_740_991), filter_category_id: str | None = None,
        expected_normalization_sha256: str | None = Query(None, pattern=r'^sha256:[0-9a-f]{64}$'),
        policy: RuntimePolicy = Depends(get_scoped_analytics_session, scope="function")):
    account_bound_to_session(policy, None)
    response.headers['Cache-Control'] = 'no-store'
    allowed = {'request_version', 'expected_publication_id', 'start_date', 'end_date', 'direction',
               'evidence_offset', 'evidence_limit', 'conversation_ref', 'category_task', 'category_id',
               'row_offset', 'row_limit', 'subject_id', 'filter_category_id', 'expected_normalization_sha256'}
    try:
        category = category_id if subject_id is not None else None
        filter_id = filter_category_id if subject_id is not None or filter_category_id is not None else category_id
        if (any(key not in allowed or len(request.query_params.getlist(key)) != 1 for key in request.query_params)
                or (category_task is None) != (filter_id is None)
                or (subject_id is None and category_id is not None and filter_category_id is not None)):
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The findings request is invalid.')
        plan = LiteralFindingsRequest(request_version=request_version,
            expected_publication_id=expected_publication_id,
            start_date=_timestamp(start_date), end_date=_timestamp(end_date), direction=direction,
            evidence_offset=evidence_offset, evidence_limit=evidence_limit, conversation_ref=conversation_ref,
            category_filter=None if category_task is None else {'task': category_task, 'category_id': filter_id},
            row_offset=row_offset, row_limit=row_limit, subject_id=subject_id, category_id=category,
            expected_normalization_sha256=expected_normalization_sha256)
        return await insights_service.fetch_findings(policy, plan)
    except AnalyticsError as error:
        failure = _analytics_http_error(error)
        failure.headers = {'Cache-Control': 'no-store'}
        raise failure from None
    except (ValueError, TypeError):
        raise HTTPException(422, detail={'code': 'analytics_findings_request_invalid',
            'message': 'The findings request is invalid.', 'availability': 'unavailable'},
            headers={'Cache-Control': 'no-store'}) from None


async def recurring_mentions(request: Request, response: Response,
        request_version: str = Query(...), expected_publication_id: str = Query(...),
        subject_id: int | None = Query(None, ge=1, le=9_007_199_254_740_991),
        expected_normalization_sha256: str | None = Query(None, pattern=r'^sha256:[0-9a-f]{64}$'),
        row_cursor: str | None = Query(None, max_length=512), row_limit: int = Query(50, ge=1, le=100),
        evidence_cursor: str | None = Query(None, max_length=512), evidence_limit: int = Query(50, ge=1, le=100),
        policy: RuntimePolicy = Depends(get_analytics_account_session, scope="function")):
    account_bound_to_session(policy, None)
    headers = {'Cache-Control': 'no-store'}
    response.headers.update(headers)
    try:
        params = request.query_params
        if any(key not in RecurringMentionsRequest.model_fields or len(params.getlist(key)) != 1 for key in params):
            raise ValueError('invalid_report_parameters')
        plan = RecurringMentionsRequest(request_version=request_version,
            expected_publication_id=expected_publication_id, subject_id=subject_id,
            expected_normalization_sha256=expected_normalization_sha256, row_cursor=row_cursor, row_limit=row_limit,
            evidence_cursor=evidence_cursor, evidence_limit=evidence_limit)
        return await insights_service.fetch_findings(policy, plan)
    except AnalyticsError as error:
        failure = _analytics_http_error(error)
        failure.headers = headers
        raise failure from None
    except (TypeError, ValueError):
        raise HTTPException(422, detail={'code': 'analytics_findings_request_invalid',
            'message': 'The report request is invalid.', 'availability': 'unavailable'}, headers=headers) from None


async def conversation_subjects(request: Request, response: Response,
        request_version: str = Query(...), expected_publication_id: str = Query(...),
        conversation_id: SourceId = Query(...),
        row_cursor: str | None = Query(None, max_length=512), row_limit: int = Query(20, ge=1, le=100),
        expected_normalization_sha256: str | None = Query(None, pattern=r'^sha256:[0-9a-f]{64}$'),
        policy: RuntimePolicy = Depends(get_analytics_account_session, scope="function")):
    account_bound_to_session(policy, None)
    headers = {'Cache-Control': 'no-store'}
    response.headers.update(headers)
    try:
        params = request.query_params
        if any(key not in ConversationSubjectsRequest.model_fields or len(params.getlist(key)) != 1 for key in params):
            raise ValueError('invalid_report_parameters')
        plan = ConversationSubjectsRequest(
            request_version=request_version, expected_publication_id=expected_publication_id,
            conversation_id=conversation_id, row_cursor=row_cursor, row_limit=row_limit,
            expected_normalization_sha256=expected_normalization_sha256)
        return await insights_service.fetch_findings(policy, plan)
    except AnalyticsError as error:
        failure = _analytics_http_error(error)
        failure.headers = headers
        raise failure from None
    except (TypeError, ValueError):
        raise HTTPException(422, detail={'code': 'analytics_findings_request_invalid',
            'message': 'The report request is invalid.', 'availability': 'unavailable'}, headers=headers) from None


class _ProtectedFindingsReadRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def protected(request: Request):
            from app.analytics.nlp_report_read import check_response_expiry

            try:
                with check_response_expiry():
                    return await handler(request)
            except AnalyticsError as error:
                raise _question_failure(error) from None
            except RequestValidationError:
                raise HTTPException(422, detail={'code': 'analytics_findings_request_invalid',
                    'message': 'The findings request is invalid.', 'availability': 'unavailable'},
                    headers={'Cache-Control': 'no-store'}) from None

        return protected


async def findings_publication(request: Request, response: Response,
                               policy: RuntimePolicy = Depends(get_analytics_account_session, scope="function")):
    account_bound_to_session(policy, None)
    response.headers['Cache-Control'] = 'no-store'
    if request.query_params:
        raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The findings request is invalid.')
    return await insights_service.fetch_findings(policy, None)


router.add_api_route('/findings', get_findings, methods=['GET'],
                     response_model=FindingsResponse, operation_id='fetchTaskFindings',
                     responses=PROTECTED_ERROR_RESPONSES, route_class_override=_ProtectedFindingsReadRoute)


router.add_api_route('/findings/literals', get_literal_findings, methods=['GET'],
                     response_model=LiteralFindingsResponse, operation_id='fetchLiteralFindings',
                     responses=PROTECTED_ERROR_RESPONSES, route_class_override=_ProtectedFindingsReadRoute)


router.add_api_route('/findings/publication', findings_publication, methods=['GET'],
                     response_model=FindingsReadiness, operation_id='fetchFindingsPublication',
                     responses=PROTECTED_ERROR_RESPONSES, route_class_override=_ProtectedFindingsReadRoute)


router.add_api_route('/findings/recurring-mentions', recurring_mentions, methods=['GET'],
                     response_model=RecurringMentionsReport, operation_id='fetchRecurringMentions',
                     responses=PROTECTED_ERROR_RESPONSES, route_class_override=_ProtectedFindingsReadRoute)


router.add_api_route('/findings/conversation-subjects', conversation_subjects, methods=['GET'],
                     response_model=ConversationSubjectsReport, operation_id='fetchConversationSubjects',
                     responses=PROTECTED_ERROR_RESPONSES, route_class_override=_ProtectedFindingsReadRoute)


async def get_observation_links(request: Request, response: Response,
        request_version: str = Query(...), expected_publication_id: str = Query(...),
        start_date: str | None = None, end_date: str | None = None,
        direction: str = Query('all', pattern=r'^(all|inbound|outbound)$'),
        evidence_offset: int = Query(0, ge=0, le=1_000_000),
        evidence_limit: int = Query(50, ge=1, le=100),
        conversation_ref: str | None = Query(None, pattern=r'^c1:[0-9a-f]{64}$'),
        category_task: str | None = None, category_id: str | None = None,
        subject_id: int | None = Query(None, ge=1, le=9_007_199_254_740_991),
        expected_normalization_sha256: str | None = Query(None, pattern=r'^sha256:[0-9a-f]{64}$'),
        expected_view_sha256: str | None = Query(None, pattern=r'^sha256:[0-9a-f]{64}$'),
        policy: RuntimePolicy = Depends(get_scoped_analytics_session, scope="function")):
    account_bound_to_session(policy, None)
    response.headers['Cache-Control'] = 'no-store'
    allowed = {'request_version', 'expected_publication_id', 'start_date', 'end_date',
               'direction', 'evidence_offset', 'evidence_limit', 'conversation_ref',
               'category_task', 'category_id', 'subject_id', 'expected_normalization_sha256',
               'expected_view_sha256'}
    try:
        if (any(key not in allowed or len(request.query_params.getlist(key)) != 1
                for key in request.query_params)
                or category_id is None
                or (category_task is not None) == (subject_id is not None)):
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The findings request is invalid.')
        focus = ({'kind': 'literal', 'subject_id': subject_id, 'category_id': category_id} if subject_id is not None else
                 {'kind': 'category', 'selection': {'task': category_task, 'category_id': category_id}})
        plan = ObservationLinksRequest(request_version=request_version,
            expected_publication_id=expected_publication_id,
            start_date=_timestamp(start_date), end_date=_timestamp(end_date), direction=direction,
            conversation_ref=conversation_ref, evidence_offset=evidence_offset, evidence_limit=evidence_limit,
            expected_normalization_sha256=expected_normalization_sha256,
            expected_view_sha256=expected_view_sha256, focus=focus)
        return await insights_service.fetch_findings(policy, plan)
    except AnalyticsError as error:
        failure = _analytics_http_error(error)
        failure.headers = {'Cache-Control': 'no-store'}
        raise failure from None
    except (ValueError, TypeError):
        raise HTTPException(422, detail={'code': 'analytics_findings_request_invalid',
            'message': 'The findings request is invalid.', 'availability': 'unavailable'},
            headers={'Cache-Control': 'no-store'}) from None


router.add_api_route('/findings/observations', get_observation_links, methods=['GET'],
    response_model=ObservationLinksResponse, operation_id='fetchObservationLinks',
                     responses=PROTECTED_ERROR_RESPONSES, route_class_override=_ProtectedFindingsReadRoute)


def _question_schema(model):
    from pydantic import TypeAdapter
    schema = TypeAdapter(model).json_schema()
    definitions = schema.pop("$defs", {})

    def expand(value):
        if isinstance(value, dict):
            if "$ref" in value:
                return expand(definitions[value["$ref"].split("/")[-1]])
            return {key: expand(item) for key, item in value.items()}
        if isinstance(value, list):
            return [expand(item) for item in value]
        return value

    return {"requestBody": {"required": True, "content": {
        "application/json": {"schema": expand(schema)}}}}


def _question_parameters(request):
    if request.query_params:
        raise HTTPException(422, detail="Question filters must be in the request body.")


async def _question_body(request):
    import asyncio
    import json

    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
        raise HTTPException(415, detail="Use an application/json request.")
    if request.headers.get("content-encoding", "identity") != "identity":
        raise HTTPException(415, detail="Compressed requests are not supported.")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_field")
            result[key] = value
        return result

    async def read():
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 16384:
                raise HTTPException(413, detail="The question request is too large.")
            body.extend(chunk)
        return json.loads(body, object_pairs_hook=unique_object)

    try:
        return await asyncio.wait_for(read(), timeout=2)
    except (ValueError, UnicodeError, RecursionError, TimeoutError):
        raise HTTPException(422, detail="The question request is invalid.") from None


def _question_failure(error):
    from app.analytics.evidence import EvidenceUnavailable
    if isinstance(error, HTTPException):
        if error.status_code == 422:
            return _question_failure(InvalidAnalyticsRequest(
                "analytics_question_invalid", "The question request is invalid."))
        error.headers = {**(error.headers or {}), "Cache-Control": "no-store"}
        return error
    if isinstance(error, EvidenceUnavailable):
        return HTTPException(404, detail={"code": error.code, "message": error.public_message,
            "availability": "unavailable"}, headers={"Cache-Control": "no-store"})
    result = _analytics_http_error(error)
    result.headers = {"Cache-Control": "no-store"}
    return result


@router.get("/questions", operation_id="getAnalyticsQuestions", responses=PROTECTED_ERROR_RESPONSES)
def get_questions(response: Response, policy: RuntimePolicy = Depends(get_analytics_account_session, scope="function")):
    account_bound_to_session(policy, None)
    response.headers["Cache-Control"] = "no-store"
    return {"questions": [
        {"question": "no_later_creator_reply.v1", "enabled": True,
         "limitations": ["Message types and history coverage may be unknown."]},
        {"question": "pricing_discussions.v1", "enabled": False,
         "reason": "analytics_pricing_not_qualified"},
        {"question": "participant_activity_decline.v1", "enabled": True,
         "limitations": ["Both weeks need complete saved history and identifiable message senders and types."]}]}


@router.post("/questions", response_model=QuestionResult, operation_id="answerAnalyticsQuestion",
             responses=PROTECTED_ERROR_RESPONSES, openapi_extra=_question_schema(QuestionPlan))
async def answer_question(request: Request, response: Response,
                          policy: RuntimePolicy = Depends(get_scoped_analytics_session, scope="function")):
    response.headers["Cache-Control"] = "no-store"
    try:
        verify_same_origin(request)
        verify_csrf_token(policy, request.headers.get("x-csrf-token"))
        _question_parameters(request)
        return await insights_service.answer_question(policy, await _question_body(request))
    except (AnalyticsError, HTTPException) as error:
        raise _question_failure(error) from None


@router.post("/rebuild", status_code=202, operation_id="rebuildAnalytics",
             responses=PROTECTED_ERROR_RESPONSES)
async def rebuild_projection(request: Request, response: Response,
                             policy: RuntimePolicy = Depends(get_analytics_account_session, scope="function")):
    from app.api.security import require_creator
    from app.security.runtime_policy import RuntimeAuthorizationDenied

    response.headers["Cache-Control"] = "no-store"
    try:
        require_creator(policy)
        verify_same_origin(request)
        verify_csrf_token(policy, request.headers.get("x-csrf-token"))
        if request.query_params or await _question_body(request) != {}:
            raise HTTPException(422, detail="The rebuild request must be empty.")
        await insights_service.rebuild_projection(policy)
        return {"availability": "building"}
    except RuntimeAuthorizationDenied:
        raise HTTPException(403, detail="Analysis is not available for this session.",
                            headers={"Cache-Control": "no-store"}) from None
    except (AnalyticsError, HTTPException) as error:
        raise _question_failure(error) from None


async def resolve_evidence(request: Request, response: Response,
                           policy: RuntimePolicy = Depends(get_scoped_analytics_session, scope="function")):
    response.headers["Cache-Control"] = "no-store"
    try:
        verify_same_origin(request)
        verify_csrf_token(policy, request.headers.get("x-csrf-token"))
        _question_parameters(request)
        return await insights_service.resolve_question_evidence(policy, await _question_body(request))
    except (AnalyticsError, HTTPException) as error:
        raise _question_failure(error) from None


router.add_api_route("/questions/evidence", resolve_evidence, methods=["POST"], response_model=ResolvedEvidence,
                     operation_id="resolveAnalyticsEvidence", responses=PROTECTED_ERROR_RESPONSES,
                     openapi_extra=_question_schema(QuestionEvidence | ReportEvidenceReference),
                     route_class_override=_ProtectedFindingsReadRoute)


async def resolve_evidence_context(request: Request, response: Response,
                                   policy: RuntimePolicy = Depends(get_scoped_analytics_session, scope="function")):
    response.headers["Cache-Control"] = "no-store"
    try:
        verify_same_origin(request)
        verify_csrf_token(policy, request.headers.get("x-csrf-token"))
        _question_parameters(request)
        value = EvidenceContextRequest.model_validate(await _question_body(request))
        return await insights_service.resolve_evidence_context(policy, value)
    except (AnalyticsError, HTTPException) as error:
        raise _question_failure(error) from None
    except (ValueError, TypeError):
        raise _question_failure(InvalidAnalyticsRequest(
            "analytics_findings_request_invalid", "The findings request is invalid.")) from None


router.add_api_route("/questions/evidence/context", resolve_evidence_context, methods=["POST"],
                     response_model=ResolvedEvidenceContext, operation_id="resolveAnalyticsEvidenceContext",
                     responses=PROTECTED_ERROR_RESPONSES, openapi_extra=_question_schema(EvidenceContextRequest),
                     route_class_override=_ProtectedFindingsReadRoute)


@router.delete("/questions/evidence", status_code=204, operation_id="clearAnalyticsEvidence",
               responses=PROTECTED_ERROR_RESPONSES)
def clear_evidence(request: Request, policy: RuntimePolicy = Depends(get_analytics_account_session, scope="function")):
    try:
        verify_same_origin(request)
        verify_csrf_token(policy, request.headers.get("x-csrf-token"))
        _question_parameters(request)
        insights_service.clear_question_evidence(policy)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    except (AnalyticsError, HTTPException) as error:
        raise _question_failure(error) from None
