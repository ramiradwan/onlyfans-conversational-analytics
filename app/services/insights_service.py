"""Account-bound reads from the analysis of committed messages."""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, time, timezone
from typing import TYPE_CHECKING

from app.analytics.errors import (
    CanonicalAccountNotFound,
    InvalidAnalyticsRequest,
    ProjectionBackpressure,
    ProjectionCoordinatorClosed,
    ProjectionStorageUnavailable,
    ProjectionUnavailable,
)
from app.analytics.message_analysis.read import MessageAnalysisUnavailable
from app.analytics.summary_buckets import ConversationTotals, rounded
from app.analytics.metrics import (
    CONVERSATION_METRICS_PROVENANCE,
    PRIORITY_SCORE_PROVENANCE,
)
from app.analytics.provenance import stable_config_digest
from app.models.analytics import (
    AnalysisMode,
    AnalyticsWindow,
    CalibrationStatus,
    MetricProvenance,
    WindowScope,
)
from app.models.insights import (
    AnalyticsUpdate,
    ResponseTimeMetricsResponse,
    SliceProvenance,
    SentimentTrendPoint,
    SentimentTrendResponse,
    TopicMetricsResponse,
)

if TYPE_CHECKING:
    from app.analytics.message_analysis.read import MessageAnalysis
    from app.analytics.runtime import AnalyticsRuntime


def analytics_runtime():
    from app.analytics.runtime import analytics_runtime as configured_runtime

    return configured_runtime()


RESPONSE_TIME_REVISION = "response_time.baseline.v2"
RESPONSE_TIME_PROVENANCE = MetricProvenance(
    metric_name="response_time",
    revision=RESPONSE_TIME_REVISION,
    config_digest=stable_config_digest(
        name="response_time",
        revision=RESPONSE_TIME_REVISION,
        config={
            "pairing": "latest_inbound_then_first_outbound",
            "turn_boundary": "direction_change",
            "silence_percentage": "unanswered_opportunity_share",
        },
    ),
    mode=AnalysisMode.BASELINE,
    calibration_status=CalibrationStatus.NOT_CALIBRATED,
)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise InvalidAnalyticsRequest(
            "analytics_timestamp_timezone_required",
            "Analytics timestamps must include a timezone.",
        )
    return value.astimezone(timezone.utc)


def _window(
    state: MessageAnalysis,
    start_date: datetime | None,
    end_date: datetime | None,
) -> AnalyticsWindow:
    start = _utc(start_date) if start_date is not None else None
    end = _utc(end_date) if end_date is not None else None
    if start is not None and end is not None and start > end:
        raise InvalidAnalyticsRequest(
            "analytics_date_range_invalid",
            "The analytics start must not be after the end.",
        )
    if start is None and end is None:
        return state.window
    return AnalyticsWindow(scope=WindowScope.REQUESTED, start=start, end=end)


def _effective_state_window(state: MessageAnalysis) -> AnalyticsWindow:
    return AnalyticsWindow(
        scope=WindowScope.EFFECTIVE,
        start=state.window.start,
        end=state.window.end,
    )


def _slice_provenance(
    state: MessageAnalysis,
    requested_window: AnalyticsWindow,
    *,
    sample_count: int,
    eligible_sample_count: int,
    effective_window: AnalyticsWindow,
) -> SliceProvenance:
    coverage = (
        round(sample_count / eligible_sample_count, 6)
        if eligible_sample_count
        else None
    )
    return SliceProvenance(
        account_ref=state.account_ref,
        requested_window=requested_window,
        effective_window=effective_window,
        sample_count=sample_count,
        eligible_sample_count=eligible_sample_count,
        sample_coverage=coverage,
        unavailable_reason=(
            None if eligible_sample_count else "no_eligible_samples"
        ),
        source_revision=state.source_revision,
    )


def _aggregate_conversation_provenance(totals: ConversationTotals) -> MetricProvenance:
    return CONVERSATION_METRICS_PROVENANCE.model_copy(
        update={
            "sample_count": totals.samples,
            "sample_coverage": totals.coverage,
            "unavailable_reason": None if totals.samples else "no_messages",
        }
    )


def _display_topics(counts, labels, early, lower, upper):
    total = sum(counts.values())
    results: list[TopicMetricsResponse] = []
    for topic_id, volume in sorted(
        counts.items(), key=lambda item: (-item[1], labels[item[0]], item[0])
    ):
        if lower == upper:
            trend = None
            trend_unavailable_reason = "insufficient_time_span"
        elif early[topic_id]:
            trend = rounded((volume - 2 * early[topic_id]) * 100, early[topic_id])
            trend_unavailable_reason = None
        else:
            trend = None
            trend_unavailable_reason = "zero_baseline_samples"
        results.append(
            TopicMetricsResponse(
                topic=labels[topic_id],
                volume=volume,
                percentage_of_total=rounded(volume * 100, total),
                trend=trend,
                trend_unavailable_reason=trend_unavailable_reason,
            )
        )
    return results


def _sentiment_provenance(state, count, eligible, confidence):
    return state.analyzers[0].model_copy(update={
        "analyzed_sample_count": count, "eligible_sample_count": eligible,
        "sample_coverage": round(count / eligible, 6) if eligible else None,
        "mean_confidence": rounded(confidence, count) if count else None,
        "unavailable_reason": None if eligible else "no_eligible_samples",
    })


def _display_sentiment(state, window, days, provenance, selected):
    return SentimentTrendResponse(
        account_ref=state.account_ref,
        trend=[
            SentimentTrendPoint(
                date=datetime.combine(day, time.min, tzinfo=timezone.utc),
                sentiment_score=rounded(score, count),
                message_count=count,
            )
            for day, (score, count) in sorted(days.items())
        ],
        window=window,
        provenance=provenance,
        source_revision=state.source_revision,
        range_provenance=selected,
    )


def _display_response(state, window, selected, opportunities, responded, ticks, turns, chats):
    coverage = rounded(responded, opportunities) if opportunities else None
    unavailable_reasons: dict[str, str] = {}
    if not responded:
        unavailable_reasons["average_handling_time_minutes"] = "no_responses"
    if not opportunities:
        unavailable_reasons["response_coverage"] = "no_response_opportunities"
        unavailable_reasons["silence_percentage"] = "no_response_opportunities"
    if not chats:
        unavailable_reasons["turns"] = "no_messages"
    return ResponseTimeMetricsResponse(
        account_ref=state.account_ref,
        average_handling_time_minutes=(
            rounded(ticks, responded * 60_000_000)
            if responded
            else None
        ),
        silence_percentage=(
            rounded((opportunities - responded) * 100, opportunities)
            if coverage is not None
            else None
        ),
        turns=rounded(turns, chats) if chats else None,
        response_coverage=coverage,
        response_opportunity_count=opportunities,
        responded_count=responded,
        window=window,
        provenance=RESPONSE_TIME_PROVENANCE.model_copy(
            update={
                "sample_count": opportunities,
                "sample_coverage": coverage,
                "unavailable_reason": (
                    None if opportunities else "no_response_opportunities"
                ),
            }
        ),
        source_revision=state.source_revision,
        range_provenance=selected,
        unavailable_reasons=unavailable_reasons,
    )


def _read_rows(rows, account, consume):
    try:
        return rows.read(account, consume)
    except MessageAnalysisUnavailable as error:
        raise error.as_read_error() from error


def saved_metrics(account_id: str) -> dict | None:
    """Read account metrics only when the rows can answer for the entire account."""

    def metrics(state):
        if state.creator_metrics is None:
            raise ProjectionUnavailable(availability="building")
        return {
            "source_revision": state.source_revision,
            "creator_metrics": state.creator_metrics.model_dump(mode="json"),
            "conversation_metrics": [item.model_dump(mode="json") for item in state.conversation_metrics],
        }

    try:
        return _read_rows(analytics_runtime().rows, account_id, metrics)
    except (ProjectionUnavailable, CanonicalAccountNotFound):
        return None


def _analytics_update(
    state: MessageAnalysis, start_date: datetime | None, end_date: datetime | None,
) -> AnalyticsUpdate:
    window = _window(state, start_date, end_date)
    totals = state.window_totals(window)
    eligible = totals.count + totals.failed
    selected = _slice_provenance(
        state, window, sample_count=totals.count, eligible_sample_count=eligible,
        effective_window=AnalyticsWindow(scope=WindowScope.EFFECTIVE, start=totals.first, end=totals.last),
    )
    sentiment = _display_sentiment(state, window, totals.days,
        _sentiment_provenance(state, totals.count, eligible, totals.confidence), selected)
    delays = totals.responses
    response = _display_response(state, window, selected, delays.opportunities,
        delays.replied, delays.ticks, delays.turns, delays.chats)
    topics = _display_topics(totals.topics, totals.labels, totals.early,
                             window.start or totals.first, window.end or totals.last)
    return _display_update(state, window, totals.conversations, selected, sentiment, response, topics)


def _display_update(state, window, conversations, selected_provenance, sentiment, response, topics):
    all_time = state.window
    effective_all_time = _effective_state_window(state)
    selected_slices = "topics", "sentiment_trend", "response_time_metrics"
    slice_windows = dict.fromkeys(selected_slices, window)
    slice_provenance = dict.fromkeys(selected_slices, selected_provenance)
    metric_provenance = {"response_time_metrics": response.provenance}
    creator = state.creator_metrics
    if creator is not None:
        chats, messages = creator.conversation_count, creator.message_count
        nodes, eligible_messages = state.graph.node_count, state.analyzers[0].eligible_sample_count
        for name, sample_count, eligible_count in (
            ("priority_scores", chats, chats),
            ("unread_counts", chats, chats),
            ("conversation_metrics", messages, eligible_messages),
            ("creator_metrics", messages, eligible_messages),
            ("message_enrichments", messages, eligible_messages),
            ("graph", nodes, nodes),
        ):
            slice_windows[name] = all_time
            slice_provenance[name] = _slice_provenance(
                state, all_time, sample_count=sample_count, eligible_sample_count=eligible_count,
                effective_window=effective_all_time,
            )
        metric_provenance |= {
            "priority_scores": PRIORITY_SCORE_PROVENANCE.model_copy(
                update={
                    "sample_count": chats,
                    "sample_coverage": 1.0 if chats else None,
                    "unavailable_reason": None if chats else "no_conversations",
                }
            ),
            "conversation_metrics": _aggregate_conversation_provenance(conversations),
            "creator_metrics": creator.provenance,
        }
    return AnalyticsUpdate(
        topics=topics,
        sentiment_trend=sentiment,
        response_time_metrics=response,
        all_conversations_model=conversations.all_model,
        account_ref=state.account_ref,
        source_revision=state.source_revision,
        requested_window=window,
        slice_windows=slice_windows,
        slice_provenance=slice_provenance,
        analyzer_provenance=[] if creator is None else state.analyzers,
        metric_provenance=metric_provenance,
        creator_metrics=creator,
        graph=state.graph,
    )


async def build_analytics_update(
    creator_account_id: str,
    start_date: datetime | None,
    end_date: datetime | None,
    runtime: AnalyticsRuntime | None = None,
) -> AnalyticsUpdate:
    runtime = runtime or analytics_runtime()

    def summary(state):
        return _analytics_update(state, start_date, end_date)

    try:
        return await runtime.scheduler.run_read(lambda: _read_rows(runtime.rows, creator_account_id, summary))
    except ProjectionUnavailable as error:
        with suppress(ProjectionBackpressure, ProjectionCoordinatorClosed):
            error.days = await runtime.scheduler.run_read(
                lambda: runtime.rows.days(creator_account_id, start_date, end_date))
        raise


async def _run_question_read(policy, value, *, evidence=False, findings=False, context=False):
    """Cancel abandoned reads and wake report maintenance when its inputs are behind."""
    from functools import partial
    from threading import Event
    import anyio
    from app.analytics.evidence import EvidenceUnavailable
    from app.security.runtime_policy import authorized_account

    account = authorized_account(policy, None)
    runtime = analytics_runtime()
    resources = runtime.questions
    operation = (resources.evidence_context if context else
                 resources.findings if findings else resources.resolve if evidence else resources.execute)
    cancelled = Event()
    try:
        return await anyio.to_thread.run_sync(
            partial(operation, policy, value, cancellation_check=cancelled.is_set),
            abandon_on_cancel=True)
    except (ProjectionUnavailable, ProjectionStorageUnavailable, EvidenceUnavailable) as error:
        if getattr(error, "maintain", False) and not runtime.scheduler.closed:
            runtime.scheduler.request_report_maintenance(account)
        raise
    finally:
        cancelled.set()


async def answer_question(policy, plan):
    return await _run_question_read(policy, plan)


async def fetch_findings(policy, request):
    return await _run_question_read(policy,request,findings=True)


async def resolve_question_evidence(policy, reference):
    return await _run_question_read(policy, reference, evidence=True)


async def resolve_evidence_context(policy, request):
    return await _run_question_read(policy, request, context=True)


def clear_question_evidence(policy):
    from app.security.runtime_policy import authorized_account

    runtime = analytics_runtime()
    runtime.questions.discard(authorized_account(policy, None))
