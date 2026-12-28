"""Independent Summary totals from the offline export, without row storage or SQL."""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from app.analytics.summary_buckets import ConversationTotals, exact
from app.models.analytics import AnalyticsProjection, AnalyticsWindow, MessageDirection, MessageEnrichment, WindowScope
from app.models.insights import AnalyticsUpdate, ResponseTimeMetricsResponse, SentimentTrendResponse, SliceProvenance, TopicMetricsResponse
from app.services.insights_service import (
    _display_response, _display_sentiment, _display_topics, _display_update,
    _sentiment_provenance, _slice_provenance, _utc, _window,
)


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


def summary_from_export(
    projection: AnalyticsProjection, start_date: datetime | None, end_date: datetime | None,
) -> AnalyticsUpdate:
    window = _window(projection, start_date, end_date)
    selected = _messages_in_window(projection, window)
    return _display_update(
        projection, window, ConversationTotals.from_metrics(projection.conversation_metrics),
        _message_slice_provenance(projection, window, selected),
        _sentiment_trend(projection, selected, window), _response_metrics(projection, selected, window),
        _topic_metrics(selected, window),
    )
