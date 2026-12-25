"""Account-bound reads from already activated analytics projections."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from statistics import mean

from app.analytics.summary_buckets import ConversationTotals, exact, rounded
from typing import TYPE_CHECKING

from app.analytics.errors import (
    CanonicalAccountNotFound,
    InvalidAnalyticsRequest,
    ProjectionBackpressure,
    ProjectionCoordinatorClosed,
    ProjectionStorageNotOpen,
    ProjectionStorageUnavailable,
    ProjectionUnavailable,
)
from app.analytics.historical_derivation import historical_retention_cutoff, same_pipeline
from app.analytics.metrics import (
    CONVERSATION_METRICS_PROVENANCE,
    PRIORITY_SCORE_PROVENANCE,
    priority_score,
)
from app.analytics.opaque_refs import conversation_ref, message_ref
from app.analytics.provenance import stable_config_digest
from app.canonical.read_models import AccountReadModel
from app.models.analytics import (
    AnalysisMode,
    AnalyticsProjection,
    AnalyticsWindow,
    CalibrationStatus,
    MessageDirection,
    MessageEnrichment,
    MetricProvenance,
    WindowScope,
)
from app.models.core import Message, UserRef
from app.models.graph import EngagementAction, ExtendedConversationNode, Topic
from app.models.insights import (
    AnalyticsUpdate,
    FullSyncResponse,
    ResponseTimeMetricsResponse,
    SliceProvenance,
    SentimentTrendPoint,
    SentimentTrendResponse,
    TopicMetricsCollection,
    TopicMetricsResponse,
)

if TYPE_CHECKING:
    from app.analytics.pipeline import CanonicalReadModelSource
    from app.analytics.runtime import AnalyticsRuntime


def analytics_runtime(source=None):
    from app.analytics.runtime import analytics_runtime as configured_runtime

    return configured_runtime(source)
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
    projection: AnalyticsProjection,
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
        return projection.window
    return AnalyticsWindow(scope=WindowScope.REQUESTED, start=start, end=end)


def _messages_in_window(
    projection: AnalyticsProjection,
    window: AnalyticsWindow,
) -> list[MessageEnrichment]:
    return [
        item
        for item in projection.message_enrichments
        if (window.start is None or item.sent_at >= window.start)
        and (window.end is None or item.sent_at <= window.end)
    ]


def _range_analyzer_provenance(
    projection: AnalyticsProjection,
    index: int,
    messages: list[MessageEnrichment],
):
    base = projection.analyzers[index]
    if index == 0:
        confidences = [item.sentiment.confidence for item in messages]
    elif index == 1:
        confidences = [
            topic.confidence
            for item in messages
            for topic in item.topic_entities.topics
        ]
    else:
        confidences = [item.engagement.confidence for item in messages]
    count = len(messages)
    return base.model_copy(
        update={
            "analyzed_sample_count": count,
            "eligible_sample_count": count,
            "sample_coverage": 1.0 if count else None,
            "mean_confidence": round(mean(confidences), 6) if confidences else None,
            "unavailable_reason": None if count else "no_eligible_samples",
        }
    )


def _effective_window(messages: list[MessageEnrichment]) -> AnalyticsWindow:
    ordered = sorted(
        messages,
        key=lambda item: item.sent_at,
    )
    return AnalyticsWindow(
        scope=WindowScope.EFFECTIVE,
        start=ordered[0].sent_at if ordered else None,
        end=ordered[-1].sent_at if ordered else None,
    )


def _effective_projection_window(projection: AnalyticsProjection) -> AnalyticsWindow:
    return AnalyticsWindow(
        scope=WindowScope.EFFECTIVE,
        start=projection.window.start,
        end=projection.window.end,
    )


def _slice_provenance(
    projection: AnalyticsProjection,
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
        account_ref=projection.account_ref,
        requested_window=requested_window,
        effective_window=effective_window,
        sample_count=sample_count,
        eligible_sample_count=eligible_sample_count,
        sample_coverage=coverage,
        unavailable_reason=(
            None if eligible_sample_count else "no_eligible_samples"
        ),
        source_revision=projection.source_revision,
        projection_generation=projection.projection_generation,
        projection_digest=projection.content_digest,
        canonical_content_digest=projection.canonical_content_digest,
        graph_digest=projection.graph_digest,
        pipeline_revision=projection.pipeline_revision,
        pipeline_config_digest=projection.pipeline_config_digest,
        pipeline_identity_digest=projection.pipeline_identity_digest,
    )


def _message_slice_provenance(
    projection: AnalyticsProjection,
    requested_window: AnalyticsWindow,
    messages: list[MessageEnrichment],
) -> SliceProvenance:
    return _slice_provenance(
        projection,
        requested_window,
        sample_count=len(messages),
        eligible_sample_count=len(messages),
        effective_window=_effective_window(messages),
    )


def _aggregate_conversation_provenance(totals: ConversationTotals) -> MetricProvenance:
    return CONVERSATION_METRICS_PROVENANCE.model_copy(
        update={
            "sample_count": totals.samples,
            "sample_coverage": totals.coverage,
            "unavailable_reason": None if totals.samples else "no_messages",
        }
    )


def _topic_metrics(
    messages: list[MessageEnrichment],
    window: AnalyticsWindow,
) -> list[TopicMetricsResponse]:
    counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for message in messages:
        for topic in message.topic_entities.topics:
            counts[topic.taxonomy_id] += 1
            labels[topic.taxonomy_id] = topic.label
    total = sum(counts.values())
    if not total:
        return []
    ordered_messages = sorted(
        messages,
        key=lambda item: item.sent_at,
    )
    lower = window.start or ordered_messages[0].sent_at
    upper = window.end or ordered_messages[-1].sent_at
    midpoint = lower + (upper - lower) / 2
    early: Counter[str] = Counter()
    for message in ordered_messages:
        if message.sent_at <= midpoint:
            early.update(topic.taxonomy_id for topic in message.topic_entities.topics)
    return _display_topics(counts, labels, early, lower, upper)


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


def _sentiment_trend(
    projection: AnalyticsProjection,
    messages: list[MessageEnrichment],
    window: AnalyticsWindow,
) -> SentimentTrendResponse:
    by_day: dict[date, list[float]] = defaultdict(list)
    for message in messages:
        by_day[_utc(message.sent_at).date()].append(message.sentiment.score)
    days = {day: (sum(map(exact, scores)), len(scores)) for day, scores in by_day.items()}
    count = len(messages)
    provenance = _sentiment_provenance(projection, count, count, sum(exact(m.sentiment.confidence) for m in messages))
    return _display_sentiment(projection, window, days, provenance, _message_slice_provenance(projection, window, messages))


def _sentiment_provenance(projection, count, eligible, confidence):
    return projection.analyzers[0].model_copy(update={
        "analyzed_sample_count": count, "eligible_sample_count": eligible,
        "sample_coverage": round(count / eligible, 6) if eligible else None,
        "mean_confidence": rounded(confidence, count) if count else None,
        "unavailable_reason": None if eligible else "no_eligible_samples",
    })


def _display_sentiment(projection, window, days, provenance, selected):
    return SentimentTrendResponse(
        account_ref=projection.account_ref,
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
        source_revision=projection.source_revision,
        projection_generation=projection.projection_generation,
        projection_digest=projection.content_digest,
        canonical_content_digest=projection.canonical_content_digest,
        graph_digest=projection.graph_digest,
        pipeline_revision=projection.pipeline_revision,
        pipeline_config_digest=projection.pipeline_config_digest,
        pipeline_identity_digest=projection.pipeline_identity_digest,
        range_provenance=selected,
    )


def _response_metrics(
    projection: AnalyticsProjection,
    messages: list[MessageEnrichment],
    window: AnalyticsWindow,
) -> ResponseTimeMetricsResponse:
    grouped: dict[str, list[MessageEnrichment]] = defaultdict(list)
    for message in messages:
        grouped[message.conversation_ref].append(message)
    delays: list[int] = []
    opportunities = 0
    turns: list[int] = []
    for conversation_id in sorted(grouped):
        ordered = sorted(
            grouped[conversation_id],
            key=lambda item: item.sent_at,
        )
        previous_direction = None
        pending_inbound_at = None
        conversation_turns = 0
        for message in ordered:
            if message.direction != previous_direction:
                conversation_turns += 1
                if message.direction == MessageDirection.INBOUND:
                    opportunities += 1
            if message.direction == MessageDirection.INBOUND:
                pending_inbound_at = message.sent_at
            elif pending_inbound_at is not None:
                delays.append((message.sent_at - pending_inbound_at) // timedelta(microseconds=1))
                pending_inbound_at = None
            previous_direction = message.direction
        turns.append(conversation_turns)
    return _display_response(projection, window, _message_slice_provenance(projection, window, messages),
                             opportunities, len(delays), sum(delays), sum(turns), len(turns))


def _display_response(projection, window, selected, opportunities, responded, ticks, turns, chats):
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
        account_ref=projection.account_ref,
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
        source_revision=projection.source_revision,
        projection_generation=projection.projection_generation,
        projection_digest=projection.content_digest,
        canonical_content_digest=projection.canonical_content_digest,
        graph_digest=projection.graph_digest,
        pipeline_revision=projection.pipeline_revision,
        pipeline_config_digest=projection.pipeline_config_digest,
        pipeline_identity_digest=projection.pipeline_identity_digest,
        range_provenance=selected,
        unavailable_reasons=unavailable_reasons,
    )


def _same_analysis(runtime, pipeline_revision, pipeline_config_digest) -> bool:
    return (same_pipeline(pipeline_revision, runtime.pipeline.pipeline_revision)
            and pipeline_config_digest == runtime.pipeline.pipeline_config_digest)


def _projection_is_current(
    projection: AnalyticsProjection | None,
    runtime: AnalyticsRuntime,
    source_revision: int,
) -> bool:
    return bool(
        projection is not None
        and projection.source_revision == source_revision
        and _same_analysis(runtime, projection.pipeline_revision, projection.pipeline_config_digest)
    )


async def _canonical_account(
    runtime: AnalyticsRuntime,
    creator_account_id: str,
) -> AccountReadModel:
    try:
        return await runtime.scheduler.canonical_account(creator_account_id)
    except (ProjectionBackpressure, ProjectionCoordinatorClosed) as error:
        raise ProjectionUnavailable(availability="unavailable") from error


def _read_published(runtime, account, consume, *, summary=False):
    read = getattr(runtime.pipeline.projections, "published_read", None)
    if read is None or not getattr(runtime.pipeline, "_uses_analysis_facts", False):
        return None

    def accept(projection, *args):
        if (not _same_analysis(runtime, projection.pipeline_revision, projection.pipeline_config_digest)
                or runtime.pipeline._expired(projection)):
            raise ProjectionUnavailable(availability="building")
        return consume(projection, *args)

    if consume is None:
        accept = None
    from app.analytics.query_publication import PublicationAdvanced

    try:
        if not summary:
            return read(account, accept)
        try:
            return read(account, accept, summary=True)
        except PublicationAdvanced:
            # Discard the assembled response. The replacement needs both live checks.
            return read(account, accept, summary=True)
    except ProjectionStorageUnavailable:
        return None


def summary_answers(runtime, account) -> bool:
    """Make the first checks of a summary read on its supported path, not all of them.

    Assembly, the closing checks and the fallback are left out, so the read can still refuse after a yes.
    """
    row = _read_published(runtime, account, None, summary=True)
    return row is not None and _same_analysis(runtime, row["pipeline_revision"], row["pipeline_config_digest"])


async def _published(runtime, account, consume, *, summary=False):
    run = getattr(getattr(runtime, "scheduler", None), "run_read", None)
    return await run(lambda: _read_published(runtime, account, consume, summary=summary)) if run else None


async def active_projection(
    creator_account_id: str,
    *,
    source: CanonicalReadModelSource | None = None,
) -> AnalyticsProjection:
    """Return current active state without mutating coordinator or projections."""

    runtime = analytics_runtime(source)
    if (published := await _published(runtime, creator_account_id, lambda value: value)) is not None:
        return published
    account = await _canonical_account(runtime, creator_account_id)
    try:
        projection = await runtime.scheduler.active_projection(
            creator_account_id, account
        )
    except ProjectionStorageUnavailable as error:
        await runtime.scheduler.request_recovery(
            creator_account_id, account.view_revision
        )
        raise ProjectionUnavailable(
            availability="building" if isinstance(error, ProjectionStorageNotOpen) else "error",
            reason_code=error.code,
        ) from error
    if _projection_is_current(projection, runtime, account.view_revision):
        return projection  # type: ignore[return-value]
    state = runtime.scheduler.state(
        creator_account_id,
        canonical_revision=account.view_revision,
    )
    raise ProjectionUnavailable(
        availability=state.availability.value,
        reason_code=state.reason_code,
    )


def saved_metrics(account_id: str) -> dict | None:
    """Read the existing account metrics without scheduling a build or recovery."""
    from app.analytics.identity import source_identity

    def metrics(projection):
        return projection.model_dump(mode="json", include={
            "source_revision", "projection_generation", "projection_digest",
            "creator_metrics", "conversation_metrics",
        })

    runtime = analytics_runtime()
    try:
        if (published := _read_published(runtime, account_id, metrics)) is not None:
            return published
    except ProjectionUnavailable:
        return None
    identity = source_identity(runtime.source, account_id)
    if identity is None:
        return None
    projection = runtime.pipeline.projections.get(account_id, canonical_identity=identity)
    if projection is None or runtime.pipeline._expired(projection):
        return None
    if not _projection_is_current(projection, runtime, identity.revision):
        return None
    result = metrics(projection)
    if (source_identity(runtime.source, account_id) != identity
            or runtime.pipeline._expired(projection)):
        return None
    return result


async def _aggregate(account, source, consume):
    result = await _published(analytics_runtime(source), account, consume)
    if result is not None:
        return result
    return consume(await active_projection(account, source=source))


async def fetch_topic_metrics(
    start_date: datetime | None,
    end_date: datetime | None,
    creator_account_id: str,
    *,
    source: CanonicalReadModelSource | None = None,
) -> TopicMetricsCollection:
    def aggregate(projection):
        window = _window(projection, start_date, end_date)
        messages = _messages_in_window(projection, window)
        return TopicMetricsCollection(
            account_ref=projection.account_ref,
            topics=_topic_metrics(messages, window),
            window=window,
            provenance=_range_analyzer_provenance(projection, 1, messages),
            source_revision=projection.source_revision,
            projection_generation=projection.projection_generation,
            projection_digest=projection.content_digest,
            canonical_content_digest=projection.canonical_content_digest,
            graph_digest=projection.graph_digest,
            pipeline_revision=projection.pipeline_revision,
            pipeline_config_digest=projection.pipeline_config_digest,
            pipeline_identity_digest=projection.pipeline_identity_digest,
            range_provenance=_message_slice_provenance(projection, window, messages),
        )

    return await _aggregate(creator_account_id, source, aggregate)


async def fetch_sentiment_trend(
    start_date: datetime | None,
    end_date: datetime | None,
    creator_account_id: str,
    *,
    source: CanonicalReadModelSource | None = None,
) -> SentimentTrendResponse:
    def aggregate(projection):
        window = _window(projection, start_date, end_date)
        return _sentiment_trend(
            projection,
            _messages_in_window(projection, window),
            window,
        )

    return await _aggregate(creator_account_id, source, aggregate)


async def fetch_response_time_metrics(
    start_date: datetime | None,
    end_date: datetime | None,
    creator_account_id: str,
    *,
    source: CanonicalReadModelSource | None = None,
) -> ResponseTimeMetricsResponse:
    def aggregate(projection):
        window = _window(projection, start_date, end_date)
        return _response_metrics(
            projection,
            _messages_in_window(projection, window),
            window,
        )

    return await _aggregate(creator_account_id, source, aggregate)


def _analytics_update_from_projection(
    projection: AnalyticsProjection,
    start_date: datetime | None,
    end_date: datetime | None,
    read_totals=None,
) -> AnalyticsUpdate:
    window = _window(projection, start_date, end_date)
    conversations = None
    if read_totals is None:
        selected = _messages_in_window(projection, window)
        sentiment = _sentiment_trend(projection, selected, window)
        response = _response_metrics(projection, selected, window)
        topics = _topic_metrics(selected, window)
        selected_provenance = _message_slice_provenance(projection, window, selected)
    else:
        totals = read_totals(window)
        conversations = totals.conversations
        eligible = totals.count + totals.failed
        selected_provenance = _slice_provenance(
            projection, window, sample_count=totals.count, eligible_sample_count=eligible,
            effective_window=AnalyticsWindow(scope=WindowScope.EFFECTIVE, start=totals.first, end=totals.last),
        )
        sentiment = _display_sentiment(projection, window, totals.days,
            _sentiment_provenance(projection, totals.count, eligible, totals.confidence), selected_provenance)
        delays = totals.responses
        response = _display_response(projection, window, selected_provenance, delays.opportunities,
            delays.replied, delays.ticks, delays.turns, delays.chats)
        topics = _display_topics(totals.topics, totals.labels, totals.early,
                                 window.start or totals.first, window.end or totals.last)
    all_time = projection.window
    effective_all_time = _effective_projection_window(projection)
    if conversations is None:
        conversations = ConversationTotals.from_metrics(projection.conversation_metrics)
    conversation_count = projection.creator_metrics.conversation_count
    message_count = projection.creator_metrics.message_count
    eligible_messages = projection.analyzers[0].eligible_sample_count
    slice_provenance = {
        "topics": selected_provenance,
        "sentiment_trend": selected_provenance,
        "response_time_metrics": selected_provenance,
        "priority_scores": _slice_provenance(
            projection,
            all_time,
            sample_count=conversation_count,
            eligible_sample_count=conversation_count,
            effective_window=effective_all_time,
        ),
        "unread_counts": _slice_provenance(
            projection,
            all_time,
            sample_count=conversation_count,
            eligible_sample_count=conversation_count,
            effective_window=effective_all_time,
        ),
        "conversation_metrics": _slice_provenance(
            projection,
            all_time,
            sample_count=message_count,
            eligible_sample_count=eligible_messages,
            effective_window=effective_all_time,
        ),
        "creator_metrics": _slice_provenance(
            projection,
            all_time,
            sample_count=projection.creator_metrics.message_count,
            eligible_sample_count=eligible_messages,
            effective_window=effective_all_time,
        ),
        "message_enrichments": _slice_provenance(
            projection,
            all_time,
            sample_count=message_count,
            eligible_sample_count=eligible_messages,
            effective_window=effective_all_time,
        ),
        "graph": _slice_provenance(
            projection,
            all_time,
            sample_count=projection.graph.node_count,
            eligible_sample_count=projection.graph.node_count,
            effective_window=effective_all_time,
        ),
    }
    return AnalyticsUpdate(
        topics=topics,
        sentiment_trend=sentiment,
        response_time_metrics=response,
        all_conversations_model=conversations.all_model,
        account_ref=projection.account_ref,
        source_revision=projection.source_revision,
        projection_generation=projection.projection_generation,
        projection_digest=projection.content_digest,
        canonical_content_digest=projection.canonical_content_digest,
        graph_digest=projection.graph_digest,
        pipeline_revision=projection.pipeline_revision,
        pipeline_config_digest=projection.pipeline_config_digest,
        pipeline_identity_digest=projection.pipeline_identity_digest,
        requested_window=window,
        slice_windows={
            "topics": window,
            "sentiment_trend": window,
            "response_time_metrics": window,
            "priority_scores": all_time,
            "unread_counts": all_time,
            "conversation_metrics": all_time,
            "creator_metrics": all_time,
            "message_enrichments": all_time,
            "graph": all_time,
        },
        slice_provenance=slice_provenance,
        analyzer_provenance=projection.analyzers,
        metric_provenance={
            "priority_scores": PRIORITY_SCORE_PROVENANCE.model_copy(
                update={
                    "sample_count": conversation_count,
                    "sample_coverage": 1.0 if conversation_count else None,
                    "unavailable_reason": None if conversation_count else "no_conversations",
                }
            ),
            "response_time_metrics": response.provenance,
            "conversation_metrics": _aggregate_conversation_provenance(conversations),
            "creator_metrics": projection.creator_metrics.provenance,
        },
        creator_metrics=projection.creator_metrics,
        graph=projection.graph,
    )


async def build_analytics_update(
    creator_account_id: str,
    start_date: datetime | None,
    end_date: datetime | None,
    *,
    source: CanonicalReadModelSource | None = None,
) -> AnalyticsUpdate:
    runtime = analytics_runtime() if source is None else analytics_runtime(source)
    result = await _published(runtime, creator_account_id,
        lambda projection, totals=None: _analytics_update_from_projection(projection, start_date, end_date, totals),
        summary=True)
    if result is not None:
        return result
    projection = await active_projection(creator_account_id, source=source)
    result = _analytics_update_from_projection(projection, start_date, end_date)
    first = projection.creator_metrics.active_from
    if first is not None and first <= historical_retention_cutoff(runtime.pipeline._retention_clock()):
        raise ProjectionUnavailable(reason_code="analytics_projection_expired")
    return result


def _conversations_from_snapshot(
    creator_account_id: str,
    account: AccountReadModel,
    projection: AnalyticsProjection,
) -> list[ExtendedConversationNode]:
    """Build compatibility conversations from one account/projection generation."""

    if account.view_revision != projection.source_revision:
        raise ProjectionUnavailable(availability="unavailable")
    metrics_by_id = {
        item.conversation_ref: item for item in projection.conversation_metrics
    }
    enrichments_by_message = {
        item.message_ref: item for item in projection.message_enrichments
    }
    results: list[ExtendedConversationNode] = []
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for conversation_id, conversation in sorted(account.conversations.items()):
        analytics_conversation_ref = conversation_ref(
            creator_account_id, conversation_id
        )
        # Canonical history can outlive the analytics retention window. Only
        # conversations represented in this projection belong in its snapshot.
        metrics = metrics_by_id.get(analytics_conversation_ref)
        if metrics is None:
            continue
        legacy_messages: list[Message] = []
        for raw in conversation.get("messages", []):
            enrichment = enrichments_by_message.get(
                message_ref(
                    creator_account_id,
                    conversation_id,
                    raw["message_id"],
                )
            )
            if enrichment is None:
                continue
            legacy_messages.append(
                Message(
                    id=raw["message_id"],
                    chat_id=conversation_id,
                    text=raw["text"],
                    created_at=raw["sent_at"],
                    is_inbound=raw["direction"] == "inbound",
                    sentimentScore=round(
                        (enrichment.sentiment.score + 1.0) / 2.0, 6
                    ),
                    topics=[
                        topic.label for topic in enrichment.topic_entities.topics
                    ],
                )
            )
        topic_labels: dict[str, str] = {}
        engagement_states: set[str] = set()
        for raw in conversation.get("messages", []):
            enrichment = enrichments_by_message.get(
                message_ref(
                    creator_account_id,
                    conversation_id,
                    raw["message_id"],
                )
            )
            if enrichment is None:
                continue
            topic_labels.update(
                {
                    topic.taxonomy_id: topic.label
                    for topic in enrichment.topic_entities.topics
                }
            )
            engagement_states.add(enrichment.engagement.state.value)
        results.append(
            ExtendedConversationNode(
                conversationId=conversation_id,
                analyticsRef=analytics_conversation_ref,
                startDate=metrics.started_at or epoch,
                endDate=metrics.ended_at,
                messageCount=metrics.message_count,
                averageResponseTime=(
                    metrics.average_response_seconds / 60.0
                    if metrics.average_response_seconds is not None
                    else None
                ),
                turns=metrics.turn_count,
                silencePercentage=(
                    round((1.0 - metrics.response_coverage) * 100.0, 6)
                    if metrics.response_coverage is not None
                    else None
                ),
                messages=legacy_messages,
                topics=[
                    Topic(topicId=topic_id, description=label, embedding=[])
                    for topic_id, label in sorted(topic_labels.items())
                ],
                actions=[
                    EngagementAction(
                        actionId=state,
                        name=state.replace("_", " ").title(),
                        embedding=[],
                        type="message_function",
                    )
                    for state in sorted(engagement_states)
                ],
                sentiment=metrics.average_sentiment_score,
                outcomes=[],
                priorityScore=priority_score(metrics),
                withUser=UserRef(
                    id=conversation["platform_user_id"],
                    displayName=conversation.get("display_name"),
                ),
            )
        )
    return results


def _same_projection_generation(
    expected: AnalyticsProjection,
    observed: AnalyticsProjection | None,
) -> bool:
    return bool(
        observed is not None
        and observed.source_revision == expected.source_revision
        and observed.projection_generation == expected.projection_generation
        and observed.content_digest == expected.content_digest
        and observed.canonical_content_digest == expected.canonical_content_digest
        and observed.graph_digest == expected.graph_digest
        and observed.pipeline_revision == expected.pipeline_revision
        and observed.pipeline_config_digest == expected.pipeline_config_digest
        and observed.pipeline_identity_digest == expected.pipeline_identity_digest
    )


async def fetch_conversations_for_account(
    creator_account_id: str,
    *,
    source: CanonicalReadModelSource | None = None,
) -> list[ExtendedConversationNode]:
    projection = await active_projection(creator_account_id, source=source)
    runtime = analytics_runtime(source)
    account = await _canonical_account(runtime, creator_account_id)
    if account.view_revision != projection.source_revision:
        state = runtime.scheduler.state(
            creator_account_id,
            canonical_revision=account.view_revision,
        )
        raise ProjectionUnavailable(
            availability=state.availability.value,
            reason_code=state.reason_code,
        )
    results = _conversations_from_snapshot(
        creator_account_id, account, projection
    )
    observed_account = await _canonical_account(runtime, creator_account_id)
    observed_projection = await runtime.scheduler.active_projection(
        creator_account_id, observed_account
    )
    if (
        observed_account.view_revision != account.view_revision
        or not _same_projection_generation(projection, observed_projection)
    ):
        raise ProjectionUnavailable(availability="unavailable")
    return results


async def get_full_snapshot(
    creator_account_id: str,
    *,
    source: CanonicalReadModelSource | None = None,
) -> FullSyncResponse:
    runtime = analytics_runtime(source)
    for _ in range(2):
        projection = await active_projection(creator_account_id, source=source)
        account = await _canonical_account(runtime, creator_account_id)
        if account.view_revision != projection.source_revision:
            continue
        conversations = _conversations_from_snapshot(
            creator_account_id, account, projection
        )
        analytics = _analytics_update_from_projection(projection, None, None)
        observed_account = await _canonical_account(runtime, creator_account_id)
        observed_projection = await runtime.scheduler.active_projection(
            creator_account_id, observed_account
        )
        if (
            observed_account.view_revision == account.view_revision
            and _same_projection_generation(projection, observed_projection)
        ):
            return FullSyncResponse(
                account_ref=projection.account_ref,
                conversations=conversations,
                analytics=analytics,
                conversation_window=projection.window,
                conversation_metric_provenance=analytics.metric_provenance["conversation_metrics"],
                conversation_range_provenance=_slice_provenance(
                    projection,
                    projection.window,
                    sample_count=analytics.slice_provenance["conversation_metrics"].sample_count,
                    eligible_sample_count=len(projection.message_enrichments),
                    effective_window=_effective_projection_window(projection),
                ),
            )
    raise ProjectionUnavailable(availability="unavailable")


async def _run_question_read(policy, value, *, evidence=False, findings=False, context=False):
    """Run bounded reads off the event loop and schedule only permitted recovery."""

    from contextlib import nullcontext
    from functools import partial
    from threading import Event
    import anyio
    from app.analytics.evidence import EvidenceUnavailable
    from app.security.runtime_policy import authorized_account

    account = authorized_account(policy, None)
    runtime = analytics_runtime()
    resources = runtime.questions
    if resources is None or resources.closed:
        raise ProjectionUnavailable()
    cancelled = Event()
    operation = (resources.evidence_context if context else
                 resources.findings if findings
                 else resources.resolve if evidence else partial(resources.execute, retry_advanced=True))
    try:
        with nullcontext() if evidence or findings or context else runtime.scheduler.question_read():
            return await anyio.to_thread.run_sync(
                partial(operation, policy, value, cancellation_check=cancelled.is_set),
                abandon_on_cancel=True)
    except (ProjectionUnavailable, ProjectionStorageUnavailable, EvidenceUnavailable) as error:
        if (findings or context
                or (evidence and isinstance(value, dict) and 'report_publication' in value)):
            if getattr(error, 'maintain', False) and not runtime.scheduler.closed:
                runtime.scheduler.request_report_maintenance(account)
            raise
        refresh = resources.take_refresh(account) or not isinstance(error, EvidenceUnavailable)
        if not refresh:
            raise
        state = runtime.scheduler.state(account)
        if not runtime.scheduler.closed and callable(getattr(runtime.source, "account_revision", None)):
            try:
                revision = await anyio.to_thread.run_sync(runtime.source.account_revision, account)
                if revision is not None:
                    await runtime.scheduler.request_recovery(account, revision)
            except Exception:
                # Recovery failure cannot make stale data readable or disclose source errors.
                pass
        if isinstance(error, ProjectionUnavailable):
            availability = state.availability.value
            if availability not in {"building", "error"}:
                availability = error.availability
            raise ProjectionUnavailable(availability=availability, reason_code=error.reason_code) from None
        raise
    finally:
        cancelled.set()


async def answer_question(policy, plan):
    return await _run_question_read(policy, plan)


async def fetch_findings(policy, request):
    return await _run_question_read(policy,request,findings=True)


async def rebuild_projection(policy):
    """Admit a bounded full rebuild for the authenticated account."""
    from functools import partial

    import anyio
    from app.core.config import settings
    from app.persistence.auth import SQLiteAuthenticationStore
    from app.security.analysis_authorization import (
        creator_rebuild_policy, creator_rebuild_scope, require_cached_analysis_run,
    )
    from app.security.runtime_policy import authorized_account, require_role

    require_role(policy, "creator")
    account = authorized_account(policy, None)

    def authorize():
        store = SQLiteAuthenticationStore(settings.auth_database_path)
        if policy.signed_object_reference_ids:
            creator_rebuild_policy(store, policy)
            return {"rebuild_scope": partial(creator_rebuild_scope, store, policy)}
        # A legacy session may only use an existing agent admission.
        require_cached_analysis_run(store, account)
        return {}

    options = await anyio.to_thread.run_sync(authorize)
    runtime = analytics_runtime()
    revision = await runtime.scheduler.canonical_revision(account)
    await runtime.scheduler.schedule(account, revision, retry_failed=True, force=True, **options)


async def resolve_question_evidence(policy, reference):
    return await _run_question_read(policy, reference, evidence=True)


async def resolve_evidence_context(policy, request):
    return await _run_question_read(policy, request, context=True)


def clear_question_evidence(policy):
    from app.security.runtime_policy import authorized_account

    runtime = analytics_runtime()
    if runtime.questions is not None:
        runtime.questions.discard(authorized_account(policy, None))
