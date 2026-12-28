"""Typed domain models for deterministic conversational analytics projections."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import (
    AliasChoices,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from app.analytics.graph_identity import require_graph_id
from app.analytics.opaque_refs import require_opaque_ref, validated_account_ref
from app.analytics.graph_schema import (
    validate_edge_properties,
    validate_node_properties,
)
from app.models.question_evidence import AccountRef, ConversationRef, MessageRef, Sha256Digest


ParticipantRef = Annotated[str, Field(pattern=r"^p1:[0-9a-f]{64}$")]
TopicRef = Annotated[str, Field(pattern=r"^t1:[0-9a-f]{64}$")]
EntityRef = Annotated[str, Field(pattern=r"^x1:[0-9a-f]{64}$")]


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("graph_time_timezone_required")
    return value.astimezone(timezone.utc)


class AnalyticsModel(BaseModel):
    """Closed base model used by the derived analytics plane."""

    model_config = ConfigDict(
        extra="forbid",
        hide_input_in_errors=True,
        allow_inf_nan=False,
    )


class MessageDirection(str, Enum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class SentimentLabel(str, Enum):
    POSITIVE = "positive"
    NEUTRAL = "neutral"
    NEGATIVE = "negative"


class EngagementState(str, Enum):
    ACKNOWLEDGEMENT = "acknowledgement"
    COMMITMENT = "commitment"
    CONSTRAINT = "constraint"
    COORDINATION = "coordination"
    INFORMATION = "information"
    INQUIRY = "inquiry"
    MINIMAL = "minimal"
    TRANSACTIONAL = "transactional"


class EntityType(str, Enum):
    AMOUNT = "amount"
    HASHTAG = "hashtag"
    MENTION = "mention"
    URL = "url"


class AnalysisMode(str, Enum):
    """Truthful capability class for an analyzer or deterministic formula."""

    BASELINE = "baseline"
    MODEL = "model"


class CalibrationStatus(str, Enum):
    NOT_CALIBRATED = "not_calibrated"
    CALIBRATED = "calibrated"
    UNAVAILABLE = "unavailable"


class AvailabilityStatus(str, Enum):
    UNAVAILABLE = "unavailable"
    BUILDING = "building"
    ERROR = "error"
    AVAILABLE = "available"


class WindowScope(str, Enum):
    ALL_TIME = "all_time"
    REQUESTED = "requested"
    EFFECTIVE = "effective"


class AnalyticsWindow(AnalyticsModel):
    """Explicit time basis for a returned analytics slice."""

    scope: WindowScope
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None


class AnalyzerProvenance(AnalyticsModel):
    """Stable adapter identity plus truthful calibration and sample coverage."""

    analyzer_name: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    config_digest: Sha256Digest
    mode: AnalysisMode
    calibration_status: CalibrationStatus
    analyzed_sample_count: int = Field(default=0, ge=0)
    eligible_sample_count: int = Field(default=0, ge=0)
    sample_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    mean_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    unavailable_reason: str | None = None


class MetricProvenance(AnalyticsModel):
    """Stable identity for a deterministic aggregate or ranking formula."""

    metric_name: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    config_digest: Sha256Digest
    mode: AnalysisMode = AnalysisMode.BASELINE
    calibration_status: CalibrationStatus = CalibrationStatus.NOT_CALIBRATED
    sample_count: int = Field(default=0, ge=0)
    sample_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    unavailable_reason: str | None = None


class GraphNodeKind(str, Enum):
    PARTICIPANT = "participant"
    CONVERSATION = "conversation"
    MESSAGE = "message"
    TOPIC = "topic"
    ENTITY = "entity"
    AFFECT_STATE = "affect_state"
    ENGAGEMENT_STATE = "engagement_state"


class GraphRelation(str, Enum):
    PARTICIPATES_IN = "participates_in"
    CONTAINS = "contains"
    SENT = "sent"
    RECEIVED_BY = "received_by"
    EXPRESSES_AFFECT = "expresses_affect"
    HAS_ENGAGEMENT_STATE = "has_engagement_state"
    MENTIONS_TOPIC = "mentions_topic"
    MENTIONS_ENTITY = "mentions_entity"
    PRECEDES = "precedes"


class MessageAnalysisInput(AnalyticsModel):
    """Minimal canonical message view accepted by every analyzer seam."""

    creator_account_id: str = Field(min_length=1)
    conversation_id: str = Field(min_length=1)
    participant_id: str = Field(min_length=1)
    message_id: str = Field(min_length=1)
    text: str
    sent_at: AwareDatetime
    direction: MessageDirection


class SentimentResult(AnalyticsModel):
    label: SentimentLabel
    score: float = Field(ge=-1.0, le=1.0)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_count: int = Field(default=0, ge=0)
    analyzer_name: str = Field(min_length=1)
    analyzer_revision: str = Field(min_length=1)
    analyzer_config_digest: Sha256Digest
    analysis_mode: AnalysisMode
    calibration_status: CalibrationStatus


class TopicMention(AnalyticsModel):
    topic_ref: TopicRef
    taxonomy_id: Literal[
        "feedback", "greeting", "media", "pricing", "scheduling", "support"
    ]
    label: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_count: int = Field(default=0, ge=0)


class EntityMention(AnalyticsModel):
    entity_ref: EntityRef
    entity_type: EntityType
    confidence: float = Field(ge=0.0, le=1.0)


class TopicEntityResult(AnalyticsModel):
    topics: list[TopicMention] = Field(default_factory=list)
    entities: list[EntityMention] = Field(default_factory=list)
    analyzer_name: str = Field(min_length=1)
    analyzer_revision: str = Field(min_length=1)
    analyzer_config_digest: Sha256Digest
    analysis_mode: AnalysisMode
    calibration_status: CalibrationStatus


class EngagementResult(AnalyticsModel):
    state: EngagementState
    confidence: float = Field(ge=0.0, le=1.0)
    signal_count: int = Field(default=0, ge=0)
    analyzer_name: str = Field(min_length=1)
    analyzer_revision: str = Field(min_length=1)
    analyzer_config_digest: Sha256Digest
    analysis_mode: AnalysisMode
    calibration_status: CalibrationStatus


class MessageEnrichment(AnalyticsModel):
    account_ref: AccountRef
    conversation_ref: ConversationRef
    participant_ref: ParticipantRef
    message_ref: MessageRef
    # Retain the old wire shape only when reading a pre-v2 projection.
    source_ordinal: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    sent_at: AwareDatetime
    direction: MessageDirection
    sentiment: SentimentResult
    topic_entities: TopicEntityResult
    engagement: EngagementResult


class ConversationMetrics(AnalyticsModel):
    account_ref: AccountRef
    conversation_ref: ConversationRef
    participant_ref: ParticipantRef
    unread_count: int = Field(ge=0)
    started_at: AwareDatetime | None = None
    ended_at: AwareDatetime | None = None
    duration_seconds: float = Field(ge=0.0)
    message_count: int = Field(ge=0)
    inbound_message_count: int = Field(ge=0)
    outbound_message_count: int = Field(ge=0)
    turn_count: int = Field(ge=0)
    response_opportunity_count: int = Field(ge=0)
    responded_count: int = Field(ge=0)
    response_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    average_response_seconds: float | None = Field(default=None, ge=0.0)
    median_response_seconds: float | None = Field(default=None, ge=0.0)
    maximum_silence_seconds: float | None = Field(default=None, ge=0.0)
    average_sentiment_score: float | None = Field(default=None, ge=-1.0, le=1.0)
    sentiment_counts: dict[str, int] = Field(default_factory=dict)
    topic_counts: dict[str, int] = Field(default_factory=dict)
    entity_counts: dict[str, int] = Field(default_factory=dict)
    engagement_counts: dict[str, int] = Field(default_factory=dict)
    provenance: MetricProvenance
    window: AnalyticsWindow
    unavailable_reasons: dict[str, str] = Field(default_factory=dict)


class CreatorMetrics(AnalyticsModel):
    account_ref: AccountRef
    conversation_count: int = Field(ge=0)
    participant_count: int = Field(ge=0)
    message_count: int = Field(ge=0)
    inbound_message_count: int = Field(ge=0)
    outbound_message_count: int = Field(ge=0)
    active_from: AwareDatetime | None = None
    active_until: AwareDatetime | None = None
    average_messages_per_conversation: float | None = Field(default=None, ge=0.0)
    response_opportunity_count: int = Field(ge=0)
    responded_count: int = Field(ge=0)
    response_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    average_response_seconds: float | None = Field(default=None, ge=0.0)
    average_sentiment_score: float | None = Field(default=None, ge=-1.0, le=1.0)
    sentiment_counts: dict[str, int] = Field(default_factory=dict)
    topic_counts: dict[str, int] = Field(default_factory=dict)
    entity_counts: dict[str, int] = Field(default_factory=dict)
    engagement_counts: dict[str, int] = Field(default_factory=dict)
    provenance: MetricProvenance
    window: AnalyticsWindow
    unavailable_reasons: dict[str, str] = Field(default_factory=dict)


GraphScalar = StrictStr | StrictInt | FiniteFloat | StrictBool | None
GraphProperty = GraphScalar | list[GraphScalar]


class GraphNode(AnalyticsModel):
    """Engine-neutral property-graph node with a stable idempotency key."""

    node_id: str = Field(min_length=1)
    account_ref: AccountRef = Field(
        validation_alias=AliasChoices("account_ref", "partition_key")
    )
    kind: GraphNodeKind
    occurred_at: datetime | None = None
    properties: dict[str, Any] = Field(default_factory=dict)

    @field_validator("account_ref", mode="before")
    @classmethod
    def normalize_partition(cls, value: Any) -> str:
        return validated_account_ref(value)

    @model_validator(mode="after")
    def validate_graph_identity_and_properties(self) -> "GraphNode":
        require_graph_id(self.node_id, expected_kind=self.kind.value)
        require_opaque_ref(self.account_ref, "account")
        if self.occurred_at is not None:
            self.occurred_at = _utc_datetime(self.occurred_at)
        self.properties = validate_node_properties(self.kind.value, self.properties)
        return self

    @property
    def partition_key(self) -> str:
        """Internal compatibility name; serialized records expose account_ref."""

        return self.account_ref


class GraphEdge(AnalyticsModel):
    """Engine-neutral directed edge with a stable idempotency key."""

    edge_id: str = Field(min_length=1)
    account_ref: AccountRef = Field(
        validation_alias=AliasChoices("account_ref", "partition_key")
    )
    source_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    relation: GraphRelation
    occurred_at: datetime | None = None
    sequence: int | None = Field(default=None, ge=0)
    properties: dict[str, Any] = Field(default_factory=dict)

    @field_validator("account_ref", mode="before")
    @classmethod
    def normalize_partition(cls, value: Any) -> str:
        return validated_account_ref(value)

    @model_validator(mode="after")
    def validate_graph_identity_and_properties(self) -> "GraphEdge":
        require_graph_id(self.edge_id, expected_kind="edge")
        require_graph_id(self.source_id)
        require_graph_id(self.target_id)
        require_opaque_ref(self.account_ref, "account")
        if self.occurred_at is not None:
            self.occurred_at = _utc_datetime(self.occurred_at)
        self.properties = validate_edge_properties(self.relation.value, self.properties)
        return self

    @property
    def partition_key(self) -> str:
        """Internal compatibility name; serialized records expose account_ref."""

        return self.account_ref


class GraphProjectionSummary(AnalyticsModel):
    account_ref: AccountRef
    source_revision: int = Field(ge=0)
    node_count: int = Field(ge=0)
    edge_count: int = Field(ge=0)
    node_counts_by_kind: dict[str, int] = Field(default_factory=dict)
    edge_counts_by_relation: dict[str, int] = Field(default_factory=dict)


class AnalyticsProjection(AnalyticsModel):
    """Complete replayable projection of one canonical account revision."""

    schema_version: Literal["3"] = "3"
    availability: Literal[AvailabilityStatus.AVAILABLE] = AvailabilityStatus.AVAILABLE
    pipeline_revision: str = Field(min_length=1)
    pipeline_config_digest: Sha256Digest
    pipeline_identity_digest: Sha256Digest
    account_ref: AccountRef = Field(
        validation_alias=AliasChoices("account_ref", "creator_account_id")
    )
    source_revision: int = Field(ge=0)
    projection_generation: int = Field(ge=1)
    canonical_content_digest: Sha256Digest
    graph_digest: Sha256Digest
    analyzers: list[AnalyzerProvenance]
    window: AnalyticsWindow
    message_enrichments: list[MessageEnrichment]
    conversation_metrics: list[ConversationMetrics]
    creator_metrics: CreatorMetrics
    graph: GraphProjectionSummary
    projection_digest: Sha256Digest = Field(
        validation_alias=AliasChoices("projection_digest", "content_digest")
    )

    @property
    def content_digest(self) -> str:
        """Internal compatibility name for callers predating the public rename."""

        return self.projection_digest


class RebuildArtifact(AnalyticsModel):
    """Stable serialization returned by the analytics rebuild entry point."""

    projection: AnalyticsProjection
    nodes: list[GraphNode]
    edges: list[GraphEdge]


class CanonicalMessage(AnalyticsModel):
    """Validated analytics view of a canonical read-model message."""

    message_id: str
    source_ordinal: int = Field(ge=0)
    text: str
    sent_at: AwareDatetime
    direction: MessageDirection
    sentiment: str | None = None
    # The source identity includes this metadata. Only the question reader interprets it.
    event_kind: dict[str, object] | None = Field(default=None, exclude=True)
    sender_platform_user_id: str | None = Field(default=None, exclude=True)


class CanonicalAcquisitionCoverage(AnalyticsModel):
    """Retained acquisition facts used by bounded historical questions."""

    generation_id: StrictStr
    state: Literal["discovering", "backfilling", "complete", "partial", "superseded"]
    as_of: AwareDatetime
    inventory_ended_at: AwareDatetime | None
    closed_at: AwareDatetime | None
    history_started_at: AwareDatetime | None
    head_reconciled_through: AwareDatetime | None


class CanonicalConversation(AnalyticsModel):
    """Validated analytics view of a canonical read-model conversation."""

    conversation_id: str
    platform_user_id: str
    participant_missing: bool = Field(default=False, exclude=True)
    display_name: str | None = None
    unread_count: int = Field(default=0, ge=0)
    last_message_at: AwareDatetime | None = None
    messages: list[CanonicalMessage] = Field(default_factory=list)
    acquisition_coverage: CanonicalAcquisitionCoverage | None = None


def analytics_json_schema() -> dict[str, Any]:
    """Return the standalone projection schema for adapters and diagnostics."""

    return AnalyticsProjection.model_json_schema()
