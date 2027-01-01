"""Closed value objects for the single production protocol v2 schema."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Annotated, Literal, Union
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_serializer, model_validator
from pydantic.json_schema import SkipJsonSchema

PROTOCOL_VERSION = "2"
MAX_SNAPSHOT_RECORDS_PER_CHUNK = 100
MAX_SNAPSHOT_FRAME_BYTES = 512 * 1024
MAX_SNAPSHOT_RECORD_BYTES = 384 * 1024

NonNegativeInt = Annotated[int, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]
NonEmptyString = Annotated[str, Field(min_length=1)]


def _normalized_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must include a UTC offset")
    return value.astimezone(timezone.utc)


Timestamp = Annotated[datetime, AfterValidator(_normalized_utc)]


def _year_zero(value: str) -> datetime:
    # Year 2000 has the same leap days as year 0. Check the date and clock before clamping.
    datetime.fromisoformat("2000" + value[4:])
    return datetime.min.replace(tzinfo=timezone.utc)


_YearZero = Annotated[str, Field(pattern=r"^0000-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$"), AfterValidator(_year_zero)]
SiteTime = Timestamp | SkipJsonSchema[_YearZero]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RawChat(StrictModel):
    record_kind: Literal["placeholder", "full"]
    chat_id: NonEmptyString
    platform_user_id: NonEmptyString | None
    display_name: str | None
    updated_at: SiteTime | None

    @model_validator(mode="after")
    def full_chat_is_complete(self) -> "RawChat":
        if self.record_kind == "full" and (
            self.platform_user_id is None or self.updated_at is None
        ):
            raise ValueError("full chat records require platform_user_id and updated_at")
        return self


ObservationState = Literal["absent", "null", "unsupported", "conflict", "unavailable"]
ObservationSource = Literal["authenticated-history", "passive-history", "passive-message"]


class MessageObservation(StrictModel):
    """Bounded evidence on a single accepted message. A reference carries only an ID."""

    v: Annotated[int, Field(ge=1, le=1)]
    sources: Annotated[list[ObservationSource], Field(min_length=1, max_length=3)]
    basis: Literal["explicit", "flag", "participant", "page", "unknown"]
    media_count: Annotated[int, Field(ge=0, le=2_147_483_647)] | ObservationState
    is_from_queue: bool | ObservationState
    changed_at: Annotated[str, Field(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$"
    )] | ObservationState
    reply: Annotated[list[Annotated[str, Field(max_length=200)]], Field(min_length=1, max_length=2)]

    @model_validator(mode="after")
    def validate_evidence(self) -> "MessageObservation":
        if self.sources != sorted(set(self.sources)):
            raise ValueError("observation sources must be unique and sorted")
        if self.changed_at.endswith("Z"):
            datetime.fromisoformat(self.changed_at)
        if self.reply[0] == "ref":
            if len(self.reply) != 2 or not re.fullmatch(r"[a-zA-Z0-9_-]+", self.reply[1]):
                raise ValueError("invalid reply target")
        elif len(self.reply) != 1 or self.reply[0] not in (
            "absent", "null", "no-id", "null-id", "unsupported", "conflict", "unavailable"
        ):
            raise ValueError("invalid reply state")
        return self


class RawMessage(StrictModel):
    message_id: NonEmptyString
    chat_id: NonEmptyString
    sender_platform_user_id: NonEmptyString
    text: str
    sent_at: SiteTime
    direction: Literal["inbound", "outbound"]
    event_kind: dict[str, object] | None = Field(default=None, exclude_if=lambda value: value is None)
    observation: MessageObservation | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def evidence_is_bound_and_bounded(self) -> "RawMessage":
        if "observation" in self.model_fields_set:
            if self.observation is None or self.observation.reply == ["ref", self.message_id]:
                raise ValueError("missing observation or self-reference")
        if self.event_kind is not None:
            import json

            context = self.event_kind.get("context")
            if (not isinstance(context, dict)
                    or context.get("conversation_id") != self.chat_id
                    or not isinstance(context.get("account_id"), str)
                    or not context["account_id"]
                    or len(json.dumps(self.event_kind, allow_nan=False).encode("utf-8")) > 16384):
                raise ValueError("history kind binding or size is invalid")
        return self


class SnapshotChatValue(StrictModel):
    tombstone: Literal[False]
    chat: RawChat


class SnapshotChatTombstone(StrictModel):
    tombstone: Literal[True]
    chat_id: NonEmptyString


class SnapshotMessageValue(StrictModel):
    tombstone: Literal[False]
    message: RawMessage


class SnapshotMessageTombstone(StrictModel):
    tombstone: Literal[True]
    message_id: NonEmptyString
    chat_id: NonEmptyString


SnapshotChatRecord = Annotated[
    Union[SnapshotChatValue, SnapshotChatTombstone], Field(discriminator="tombstone")
]
SnapshotMessageRecordUnion = Annotated[
    Union[SnapshotMessageValue, SnapshotMessageTombstone], Field(discriminator="tombstone")
]


class ChatUpsertChange(StrictModel):
    type: Literal["chat.upsert"]
    chat: RawChat


class ChatDeleteChange(StrictModel):
    type: Literal["chat.delete"]
    chat_id: NonEmptyString


class MessageUpsertChange(StrictModel):
    type: Literal["message.upsert"]
    message: RawMessage


class MessageDeleteChange(StrictModel):
    type: Literal["message.delete"]
    message_id: NonEmptyString
    chat_id: NonEmptyString


class CoverageGenerationStarted(StrictModel):
    type: Literal["generation.started"]
    generation_id: UUID
    as_of: Timestamp
    authorization_revision: NonEmptyString


class CoverageInventoryMember(StrictModel):
    type: Literal["inventory.member"]
    generation_id: UUID
    conversation_id: NonEmptyString


class CoverageInventoryEnded(StrictModel):
    type: Literal["inventory.ended"]
    generation_id: UUID
    observed_at: Timestamp


class CoverageConversationHistoryStarted(StrictModel):
    type: Literal["conversation.history_started"]
    generation_id: UUID
    conversation_id: NonEmptyString
    earliest_observed_at: Timestamp | None
    observed_at: Timestamp


class CoverageConversationHeadReconciled(StrictModel):
    type: Literal["conversation.head_reconciled"]
    generation_id: UUID
    conversation_id: NonEmptyString
    reconciled_through: Timestamp | None
    unread_reason: Literal["refused", "gone"] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def withdrawal_only(self):
        if "unread_reason" in self.model_fields_set and (self.reconciled_through is not None or self.unread_reason is None):
            raise ValueError("unread_reason requires withdrawn head evidence")
        return self


class CoverageGenerationClosed(StrictModel):
    type: Literal["generation.closed"]
    generation_id: UUID
    closed_at: Timestamp


class CheckTargetHead(StrictModel):
    message_id: NonEmptyString | None = None
    sent_at: Timestamp | None = None


class CheckHead(StrictModel):
    chat_id: NonEmptyString
    head_message_id: NonEmptyString | None = None
    head_sent_at: Timestamp | None = None


class CheckCounts(StrictModel):
    list: NonNegativeInt
    messages: NonNegativeInt
    probes: NonNegativeInt


class CheckChatReconciled(StrictModel):
    type: Literal["check.chat_reconciled"]
    generation_id: UUID
    chat_id: NonEmptyString
    target_head: CheckTargetHead
    reached: Literal["boundary", "history_start"]
    final_source_seq: NonNegativeInt


class CheckInventoryClosed(StrictModel):
    type: Literal["check.inventory_closed"]
    generation_id: UUID
    strategy: Literal["timestamp", "probe", "mixed"]
    scanned: NonNegativeInt
    changed: NonNegativeInt
    movers: NonNegativeInt
    omitted_chat_count: NonNegativeInt | None = Field(default=None, exclude_if=lambda value: value is None)
    omitted_deferred_count: NonNegativeInt = Field(default=0, exclude_if=lambda value: value == 0)

    @model_validator(mode="after")
    def explicit_count(self):
        if "omitted_chat_count" in self.model_fields_set and self.omitted_chat_count is None:
            raise ValueError("omitted_chat_count must be a count")
        if "omitted_deferred_count" in self.model_fields_set and (
                self.omitted_chat_count is None or self.omitted_deferred_count > self.omitted_chat_count):
            raise ValueError("deferred omitted chats must be part of the omitted inventory")
        return self


class CheckCompleted(StrictModel):
    type: Literal["check.completed"]
    generation_id: UUID
    kind: Literal["catch_up", "canary"]
    final_source_seq: NonNegativeInt
    pages_read: NonNegativeInt
    counts: CheckCounts
    heads: Annotated[list[CheckHead], Field(max_length=100)] = Field(default_factory=list)

    @model_validator(mode="after")
    def canary_heads_only(self):
        if self.kind != "canary" and "heads" in self.model_fields_set:
            raise ValueError("heads are only valid for canaries")
        return self


class CheckAbandoned(StrictModel):
    type: Literal["check.abandoned"]
    generation_id: UUID
    reason: Literal["account_changed", "authorization_changed", "paused", "cursor_invalid", "retry_exhausted", "storage_lost"]


CoverageEvidence = Annotated[
    Union[
        CoverageGenerationStarted,
        CoverageInventoryMember,
        CoverageInventoryEnded,
        CoverageConversationHistoryStarted,
        CoverageConversationHeadReconciled,
        CoverageGenerationClosed,
        CheckChatReconciled,
        CheckInventoryClosed,
        CheckCompleted,
        CheckAbandoned,
    ],
    Field(discriminator="type"),
]


class CoverageObservedChange(StrictModel):
    type: Literal["coverage.observed"]
    evidence: CoverageEvidence


class DeliveryGapChange(StrictModel):
    type: Literal["delivery.gap"]
    reason: Literal["expired", "too_large"]
    discard_coverage_through_seq: Annotated[int, Field(gt=0, le=2**53 - 1)]


RawIngestChange = Annotated[
    Union[
        ChatUpsertChange,
        ChatDeleteChange,
        MessageUpsertChange,
        MessageDeleteChange,
        CoverageObservedChange,
        DeliveryGapChange,
    ],
    Field(discriminator="type"),
]


class MessageView(StrictModel):
    message_id: NonEmptyString
    text: str
    sent_at: Timestamp
    direction: Literal["inbound", "outbound"]
    sentiment: Literal["positive", "neutral", "negative", "unknown"] = "unknown"
    stored_version_kept: bool = Field(default=False, exclude_if=lambda value: not value)


class ConversationCoverage(StrictModel):
    status: Literal["unknown", "partial", "complete"]
    boundary: Literal["history_start"] | None
    earliest_available_at: Timestamp | None
    latest_acquired_at: Timestamp | None
    data_as_of: Timestamp | None
    reason_code: str | None


class ConversationSummary(StrictModel):
    conversation_id: NonEmptyString
    platform_user_id: str | None
    display_name: str | None
    unread_count: NonNegativeInt
    last_message_at: Timestamp | None
    latest_message: MessageView | None
    coverage: ConversationCoverage


class HistoricalCoverage(StrictModel):
    status: Literal["unknown", "partial", "complete"]
    phase: Literal[
        "not_started", "discovering", "backfilling", "paused", "repairing", "blocked", "complete"
    ]
    generation_id: UUID | None
    as_of: Timestamp | None
    discovered_conversations: NonNegativeInt | None
    complete_conversations: NonNegativeInt
    complete_as_of: Timestamp | None
    reason: str | None


class ProjectionState(StrictModel):
    status: Literal["pending", "current", "degraded", "unavailable"]
    canonical_revision: NonNegativeInt
    projected_revision: NonNegativeInt
    projected_at: Timestamp | None
    reason: str | None


class LiveFreshness(StrictModel):
    status: Literal["current", "delayed", "unknown"]
    last_observed_at: Timestamp | None
    last_committed_at: Timestamp | None
    expires_at: Timestamp | None
    pending_count: NonNegativeInt | None
    reason: str | None


class CatchupFreshness(StrictModel):
    status: Literal["paused", "checking", "never_checked", "behind", "current"]
    reason: Literal[
        "user_paused", "history_off", "consent_needed", "extension_offline", "no_onlyfans_tab",
        "onlyfans_sleeping", "account_changed", "applying_settings", "capture_off",
        "extension_outdated", "catch_up", "canary", "awaiting_check", "daily_cap",
        "check_incomplete", "not_observing", "chats_unreadable",
    ] | None
    gap_epoch: NonNegativeInt
    uncertain_since: Timestamp | None
    check_id: UUID | None
    last_closed_at: Timestamp | None
    observing_since: Timestamp | None
    evaluated_at: Timestamp
    proven_until: Timestamp | None = None
    unreadable_chats: NonNegativeInt | None = None

    @model_validator(mode="after")
    def progress_fields(self):
        if self.unreadable_chats is None:
            if self.model_fields_set & {"unreadable_chats", "proven_until"} or self.reason == "chats_unreadable":
                raise ValueError("reading progress requires an unreadable chat count")
        elif "proven_until" not in self.model_fields_set:
            raise ValueError("reading progress requires a cutoff")
        return self

    @model_serializer(mode="wrap")
    def negotiated_progress(self, serialize):
        value = serialize(self)
        if self.unreadable_chats is None:
            value.pop("unreadable_chats", None)
            value.pop("proven_until", None)
        return value


class AnalyticsRange(StrictModel):
    start: Timestamp | None
    end: Timestamp | None


class AnalyticsMetric(StrictModel):
    value: NonNegativeInt | None
    basis: Literal["complete", "synced_subset"]
    observed_range: AnalyticsRange
    complete_range: AnalyticsRange | None
    sample_size: NonNegativeInt
    as_of: Timestamp
    projection_revision: NonNegativeInt


class AnalyticsView(StrictModel):
    total_conversations: AnalyticsMetric
    total_messages: AnalyticsMetric
    inbound_messages: AnalyticsMetric
    outbound_messages: AnalyticsMetric


class ConversationUpsertChange(StrictModel):
    type: Literal["conversation.upsert"]
    conversation: ConversationSummary


class ConversationDeleteChange(StrictModel):
    type: Literal["conversation.delete"]
    conversation_id: NonEmptyString


class ConversationCoverageReplaceChange(StrictModel):
    type: Literal["conversation.coverage.replace"]
    conversation_id: NonEmptyString
    coverage: ConversationCoverage


class MessageTailUpsertChange(StrictModel):
    type: Literal["message.tail.upsert"]
    conversation_id: NonEmptyString
    message: MessageView


class MessageTailDeleteChange(StrictModel):
    type: Literal["message.tail.delete"]
    conversation_id: NonEmptyString
    message_id: NonEmptyString


class AnalyticsReplaceChange(StrictModel):
    type: Literal["analytics.replace"]
    analytics: AnalyticsView


class CoverageReplaceChange(StrictModel):
    type: Literal["coverage.replace"]
    coverage: HistoricalCoverage


class ProjectionReplaceChange(StrictModel):
    type: Literal["projection.replace"]
    projection: ProjectionState


class LiveFreshnessReplaceChange(StrictModel):
    type: Literal["live_freshness.replace"]
    live_freshness: LiveFreshness


class CatchupFreshnessReplaceChange(StrictModel):
    type: Literal["catchup_freshness.replace"]
    catchup_freshness: CatchupFreshness


StateChange = Annotated[
    Union[
        ConversationUpsertChange,
        ConversationDeleteChange,
        ConversationCoverageReplaceChange,
        MessageTailUpsertChange,
        MessageTailDeleteChange,
        AnalyticsReplaceChange,
        CoverageReplaceChange,
        ProjectionReplaceChange,
        LiveFreshnessReplaceChange,
        CatchupFreshnessReplaceChange,
    ],
    Field(discriminator="type"),
]


class HealthSummary(StrictModel):
    status: Literal["healthy", "degraded"]
    detail: str | None


class LastPresenceObservation(StrictModel):
    observation_id: NonNegativeInt
    observed_at: Timestamp


class CapabilityStatus(StrictModel):
    capability: Literal[
        "capture.chats", "capture.messages", "capture.presence", "history.sync",
        "history.catchup.v1", "signing.parameters.v1", "command.message.send",
    ]
    status: Literal["active", "degraded", "unsupported"]
    detail: str | None


class MessageSendAction(StrictModel):
    type: Literal["message.send"]
    conversation_id: NonEmptyString
    text: NonEmptyString
    media_url: str | None


CommandAction = Annotated[MessageSendAction, Field(discriminator="type")]


class CommandOutput(StrictModel):
    external_message_id: str | None


class CommandError(StrictModel):
    code: Literal["rejected", "deadline_exceeded", "platform_error", "execution_error"]
    detail: NonEmptyString
    retryable: bool


class CaptureRule(StrictModel):
    resource: Literal["chats", "messages", "presence"]
    url_pattern: NonEmptyString
    enabled: bool


class CapturePolicy(StrictModel):
    observation_interval_seconds: Annotated[int, Field(ge=5, le=3600)]
    rules: Annotated[list[CaptureRule], Field(min_length=1)]


class CommandPolicy(StrictModel):
    allowed_actions: list[Literal["message.send"]]
    max_text_length: PositiveInt
    require_idempotency: bool


class HistoryAcquisitionPolicy(StrictModel):
    enabled: bool
    consent_revision: NonEmptyString | None
    authorized_platform_creator_id: NonEmptyString | None
    recent_window_days: Annotated[int, Field(ge=1, le=365)]
    page_size: Annotated[int, Field(ge=1, le=100)]
    pages_per_wake: Annotated[int, Field(ge=1)]
    request_interval_ms: NonNegativeInt
    retry_limit: NonNegativeInt

    @model_validator(mode="after")
    def enabled_requires_authorization(self) -> "HistoryAcquisitionPolicy":
        if self.enabled and (
            not self.consent_revision or not self.authorized_platform_creator_id
        ):
            raise ValueError(
                "enabled history acquisition requires consent_revision and authorized_platform_creator_id"
            )
        return self
