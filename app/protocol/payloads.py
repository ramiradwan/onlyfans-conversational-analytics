"""Payload models for the single WebSocket protocol v2 schema."""

from __future__ import annotations

import json
from typing import Annotated, Literal, Union, get_args
from uuid import UUID

from pydantic import Field, TypeAdapter, field_validator, model_validator

from app.models.recurring_mentions import RecurringMentionsProgress

from .common import (
    AnalyticsView, CapabilityStatus, CommandAction, CommandError, CommandOutput,
    ConversationSummary, HealthSummary, HistoricalCoverage, LastPresenceObservation,
    LiveFreshness, MAX_SNAPSHOT_FRAME_BYTES, MAX_SNAPSHOT_RECORD_BYTES,
    MAX_SNAPSHOT_RECORDS_PER_CHUNK, NonEmptyString, NonNegativeInt, PositiveInt, ProjectionState,
    RawIngestChange, SnapshotChatRecord, SnapshotMessageRecordUnion, StateChange,
    StrictModel, Timestamp, CatchupFreshness,
)

AgentCapability = Literal[
    "capture.chats", "capture.messages", "capture.presence", "history.sync", "history.catchup.v1", "command.message.send", "signing.parameters.v1"
]
AgentCapabilityToken = Annotated[
    str, Field(strict=True, max_length=64, pattern=r"^[a-z][a-z0-9]*(\.[a-z][a-z0-9]*)+$")
]
BridgeCapability = Literal["state.snapshot", "state.delta", "presence.state", "message.page", "state.catchup_freshness", "state.catchup_freshness.v2", "companion.checkpoint", "bridge.heartbeat", "bridge.lifetime", "session.remaining", "startup.ready", "inbox.search", "inbox.window", "analytics.heads", "report.progress", "model.progress", "storage.heads", "text_analysis.heads"]


class AgentHelloPayload(StrictModel):
    auth_ticket: NonEmptyString
    agent_installation_id: UUID
    requested_creator_account_id: NonEmptyString
    capabilities: Annotated[list[AgentCapabilityToken], Field(min_length=1, max_length=32)]
    extension_version: NonEmptyString
    agent_stream_id: UUID
    delivery_contract: Literal["confirmed-baseline-v2"]
    last_acknowledged_source_seq: NonNegativeInt
    applied_config_revision: str | None

    @field_validator("capabilities")
    @classmethod
    def known_capabilities(cls, tokens: list[str]) -> list[str]:
        known = [token for token in tokens if token in get_args(AgentCapability)]
        if not known:
            raise ValueError("at least one known capability is required")
        return known


class LeaseParameters(StrictModel):
    heartbeat_interval_seconds: Annotated[int, Field(gt=0, le=300)]
    lease_timeout_seconds: Annotated[int, Field(gt=0, le=900)]


class AgentSessionPayload(StrictModel):
    connection_id: UUID
    fencing_token: NonEmptyString
    creator_account_id: NonEmptyString
    agent_installation_id: UUID
    agent_stream_id: UUID
    committed_source_seq: NonNegativeInt
    resume_action: Literal["resume", "snapshot_required"]
    pending_snapshot_id: UUID | None
    next_expected_chunk_index: NonNegativeInt
    required_config_revision: NonEmptyString
    reconnect_auth_ticket: NonEmptyString
    config_auth_ticket: NonEmptyString
    lease: LeaseParameters


InboxPlace = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{2})+$")]


class InboxPosition(StrictModel):
    start: InboxPlace
    selected: NonEmptyString | None
    # The conversation on the screen, which can differ from the selected one.
    shown: NonEmptyString | None = None


class BridgeHelloPayload(StrictModel):
    window: InboxPosition | None = Field(default=None, exclude_if=lambda value: value is None)
    auth_ticket: NonEmptyString
    bridge_session_id: UUID
    requested_creator_account_id: NonEmptyString
    capabilities: Annotated[list[BridgeCapability], Field(min_length=1)]
    client_version: NonEmptyString
    last_view_revision: NonNegativeInt | None


class BridgeSessionPayload(StrictModel):
    binding: NonEmptyString | None = Field(default=None, exclude_if=lambda value: value is None)
    connection_id: UUID
    bridge_session_id: UUID
    creator_account_id: NonEmptyString
    negotiated_protocol_version: Literal["2"]
    server_version: NonEmptyString
    heartbeat_interval_seconds: Annotated[int, Field(gt=0, le=300)] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    session_remaining_seconds: NonNegativeInt | None = Field(default=None, exclude_if=lambda value: value is None)


class BridgeHeartbeatPayload(StrictModel):
    """The frame itself says that the connection lives."""


class AgentHeartbeatPayload(StrictModel):
    connection_id: UUID
    fencing_token: NonEmptyString
    creator_account_id: NonEmptyString
    applied_config_revision: str | None
    health: HealthSummary


class SnapshotRequirements(StrictModel):
    include_chats: Literal[True]
    include_messages: Literal[True]
    include_coverage_evidence: Literal[False]
    max_records_per_chunk: Literal[100]
    max_frame_bytes: Literal[524288]


class SyncRequiredPayload(StrictModel):
    connection_id: UUID
    creator_account_id: NonEmptyString
    reason: Literal["unknown_stream", "missing_checkpoint", "sequence_gap", "local_reset", "invariant_failed"]
    expected_agent_stream_id: UUID | None
    expected_next_source_seq: NonNegativeInt
    pending_snapshot_id: UUID | None
    next_expected_chunk_index: NonNegativeInt
    snapshot: SnapshotRequirements


class SnapshotRecordCounts(StrictModel):
    chats: NonNegativeInt
    messages: NonNegativeInt
    coverage_evidence: NonNegativeInt


class SnapshotIdentity(StrictModel):
    connection_id: UUID
    fencing_token: NonEmptyString
    creator_account_id: NonEmptyString
    agent_installation_id: UUID
    agent_stream_id: UUID
    snapshot_id: UUID


class IngestSnapshotBeginPayload(SnapshotIdentity):
    frame_kind: Literal["begin"]
    through_seq: NonNegativeInt
    chunk_count: NonNegativeInt
    record_counts: SnapshotRecordCounts
    max_frame_bytes: Literal[524288]
    replaces_snapshot_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    discard_coverage_through_seq: NonNegativeInt | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_repair(self) -> "IngestSnapshotBeginPayload":
        for field in ("replaces_snapshot_id", "discard_coverage_through_seq"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        if self.replaces_snapshot_id == self.snapshot_id:
            raise ValueError("replacement requires a new snapshot ID")
        if self.discard_coverage_through_seq is not None:
            if self.discard_coverage_through_seq < self.through_seq:
                raise ValueError("coverage cutoff is behind the repair checkpoint")
            if self.record_counts.coverage_evidence:
                raise ValueError("repair snapshots cannot supply coverage evidence")
        return self


class IngestSnapshotChunkPayload(SnapshotIdentity):
    frame_kind: Literal["chunk"]
    chunk_index: NonNegativeInt
    entity_kind: Literal["chat", "message", "coverage_evidence"]
    records: list[dict]

    @model_validator(mode="after")
    def validate_records(self) -> "IngestSnapshotChunkPayload":
        if not 1 <= len(self.records) <= MAX_SNAPSHOT_RECORDS_PER_CHUNK:
            raise ValueError("snapshot chunks require 1..100 records")
        if self.entity_kind == "chat":
            adapter = TypeAdapter(list[SnapshotChatRecord])
        elif self.entity_kind == "message":
            adapter = TypeAdapter(list[SnapshotMessageRecordUnion])
        else:
            from .common import CoverageEvidence

            adapter = TypeAdapter(list[CoverageEvidence])
        # The records arrive as JSON. Validate in JSON mode so strict timestamp
        # fields can parse their RFC 3339 representation before UTC normalization.
        validated = adapter.validate_json(json.dumps(self.records))
        normalized = [item.model_dump(mode="json", exclude_unset=True) for item in validated]
        for record in normalized:
            size = len(json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))
            if size > MAX_SNAPSHOT_RECORD_BYTES:
                raise ValueError("individual snapshot record exceeds 384 KiB")
        self.records = normalized
        return self


class IngestSnapshotCommitPayload(SnapshotIdentity):
    frame_kind: Literal["commit"]
    chunk_count: NonNegativeInt


IngestSnapshotPayload = Annotated[
    Union[IngestSnapshotBeginPayload, IngestSnapshotChunkPayload, IngestSnapshotCommitPayload],
    Field(discriminator="frame_kind"),
]


class IngestDeltaPayload(StrictModel):
    connection_id: UUID
    fencing_token: NonEmptyString
    creator_account_id: NonEmptyString
    agent_installation_id: UUID
    event_id: UUID
    agent_stream_id: UUID
    source_seq: Annotated[int, Field(gt=0)]
    acquisition_origin: Literal["passive", "signer"]
    change: RawIngestChange
    check_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_change(self) -> "IngestDeltaPayload":
        if self.change.type == "delivery.gap":
            if "check_id" in self.model_fields_set:
                raise ValueError("a delivery gap cannot count towards a check")
            if self.change.discard_coverage_through_seq < self.source_seq:
                raise ValueError("the coverage fence must include the missing delivery")
        if self.change.type == "message.upsert" and self.change.message.observation is not None:
            sources = self.change.message.observation.sources
            if len(sources) != 1 or (sources[0] == "authenticated-history") != (self.acquisition_origin == "signer"):
                raise ValueError("message observation source differs from acquisition origin")
        return self


class SnapshotProgress(StrictModel):
    snapshot_id: UUID
    next_expected_chunk_index: NonNegativeInt
    committed: bool


class IngestAckPayload(StrictModel):
    connection_id: UUID
    creator_account_id: NonEmptyString
    agent_stream_id: UUID
    snapshot_id: UUID | None
    committed_source_seq: NonNegativeInt
    snapshot_progress: SnapshotProgress | None


class IngestRejectedPayload(StrictModel):
    connection_id: UUID
    creator_account_id: NonEmptyString
    rejected_message_id: UUID
    event_id: UUID | None
    code: Literal[
        "invalid_payload", "identity_conflict", "stale_fence", "sequence_gap", "invariant_failed",
        "chunk_conflict", "snapshot_incomplete", "frame_too_large"
    ]
    retryable: bool
    detail: NonEmptyString


class InboxWindow(StrictModel):
    start: InboxPlace
    rank: InboxPlace | None = Field(default=None, exclude_if=lambda value: value is None)
    total: NonNegativeInt
    unread: NonNegativeInt
    generation: NonEmptyString | None
    revision: NonNegativeInt
    selected: ConversationSummary | None
    previous: InboxPlace | None
    next: InboxPlace | None


class RemovalsPayload(StrictModel):
    """The removals before the list or the states of a frame were read.

    After the count `removed_since`, every conversation that lost messages is named with the count of its last removal.
    """

    removals: NonNegativeInt | None = Field(default=None, exclude_if=lambda value: value is None)
    removed_since: NonNegativeInt | None = Field(default=None, exclude_if=lambda value: value is None)
    removed: dict[NonEmptyString, Annotated[int, Field(gt=0)]] | None = Field(
        default=None, exclude_if=lambda value: value is None)


class StateSnapshotPayload(RemovalsPayload):
    window: InboxWindow | None = Field(default=None, exclude_if=lambda value: value is None)
    creator_account_id: NonEmptyString
    view_revision: NonNegativeInt
    generated_at: Timestamp
    conversations: list[ConversationSummary]
    analytics: AnalyticsView
    coverage: HistoricalCoverage
    projection: ProjectionState
    live_freshness: LiveFreshness
    catchup_freshness: CatchupFreshness | None = None


class StateDeltaPayload(StrictModel):
    creator_account_id: NonEmptyString
    view_revision: Annotated[int, Field(gt=0)]
    committed_at: Timestamp
    changes: Annotated[list[StateChange], Field(min_length=1, max_length=100)]


class ReportWatchPayload(StrictModel):
    connection_id: UUID
    bridge_session_id: UUID
    creator_account_id: NonEmptyString
    active: bool


class ModelProgressPayload(StrictModel):
    creator_account_id: NonEmptyString
    sampled_at: Timestamp
    sequence: Annotated[int, Field(gt=0)]
    status: Literal["current", "inactive", "denied", "error"]
    value: dict | None

    @model_validator(mode="after")
    def check_progress(self):
        if (self.status == "current") != (self.value is not None):
            raise ValueError("Invalid progress")
        return self


class ReportProgressPayload(ModelProgressPayload):
    status: Literal["current", "inactive", "denied", "error", "invalidated"]
    value: RecurringMentionsProgress | None


class InboxSearchPayload(StrictModel):
    connection_id: UUID
    bridge_session_id: UUID
    creator_account_id: NonEmptyString
    query: str | None
    unread: bool
    after: NonEmptyString | None


class InboxResultPayload(StrictModel):
    creator_account_id: NonEmptyString
    items: Annotated[list[ConversationSummary], Field(max_length=50)]
    total: NonNegativeInt
    more: bool


class StateResyncPayload(StrictModel):
    window: InboxPosition | None = Field(default=None, exclude_if=lambda value: value is None)
    connection_id: UUID
    bridge_session_id: UUID
    creator_account_id: NonEmptyString
    last_applied_view_revision: NonNegativeInt
    reason: Literal["revision_gap", "invalid_delta", "reconnect", "manual", "window"]


class PresenceObservedPayload(StrictModel):
    connection_id: UUID
    fencing_token: NonEmptyString
    creator_account_id: NonEmptyString
    observation_id: NonNegativeInt
    observed_at: Timestamp
    online_platform_user_ids: list[NonEmptyString]


class PresenceStatePayload(StrictModel):
    creator_account_id: NonEmptyString
    freshness: Literal["current", "unknown"]
    online_platform_user_ids: list[NonEmptyString]
    server_received_at: Timestamp | None
    expires_at: Timestamp | None
    last_observation: LastPresenceObservation | None


class FullPresentationIntent(StrictModel):
    request_id: UUID
    journey_id: UUID
    disclosure_bundle_id: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class CaptureControlReceipt(StrictModel):
    operation_id: UUID
    action: Literal["pause", "resume"]
    previous_consent_epoch: UUID
    outcome: Literal["applied", "refused"]


class CaptureControlStatus(StrictModel):
    owner_scope: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    consent_epoch: UUID
    policy_revision: Annotated[str, Field(pattern=r"^[0-9]{1,10}$")]
    capture: Literal["active", "paused"]
    receipt: CaptureControlReceipt | None


class BrowserSurfacePayload(StrictModel):
    """The browser extension's own state, as its authenticated session last reported it."""

    capture: Literal["active", "paused", "off"]
    site_access: Literal["granted", "needs_approval", "reload_required"]
    history_permission: Literal["granted", "missing"]
    legal_review_required: bool
    reported_at: Timestamp
    history_error_code: Literal["identity_required", "unsupported_revision", "history_unavailable", "history_dependency_wait", "software_update_required"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    full_intent: FullPresentationIntent | None = Field(default=None, exclude_if=lambda value: value is None)
    capture_control: CaptureControlStatus | None = Field(default=None, exclude_if=lambda value: value is None)
    capture_control_supported: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)


class AgentStatePayload(StrictModel):
    creator_account_id: NonEmptyString
    status: Literal["connected", "stale", "disconnected"]
    agent_installation_id: UUID | None
    connection_id: UUID | None
    # Null for an account that holds no Agent configuration, which is the state
    # of an account this installation has not authorized.
    required_config_revision: NonEmptyString | None
    applied_config_revision: str | None
    required_history_settings_revision: NonNegativeInt
    applied_history_settings_revision: NonNegativeInt | None
    last_heartbeat_at: Timestamp | None
    degraded_reason: str | None
    # Null while no authenticated extension session is open for the account.
    browser: BrowserSurfacePayload | None


class CompanionStatePayload(StrictModel):
    """Change notice for the account's companion pairing state.

    It carries no pairing identifiers or codes. Bridge reads the details through
    the authenticated pairing endpoints, which keep their per-session scope.
    """

    creator_account_id: NonEmptyString
    revision: NonNegativeInt
    view_revision: NonNegativeInt | None = Field(default=None, exclude_if=lambda value: value is None)
    changed_at: Timestamp


class StartupPayload(RemovalsPayload):
    binding: NonEmptyString
    inbox: Literal["ready", "starting", "unavailable"]
    findings: Literal["ready", "starting", "unavailable"]
    # Left out while only a question to the store tells it. A page keeps the state it knew.
    analytics: Literal["ready", "starting", "unavailable"] | None = Field(default=None, exclude_if=lambda value: value is None)
    # Analytics or the report is unavailable, and the program tries again by itself.
    retrying: bool = Field(default=False, exclude_if=lambda value: not value)
    # The startup work that a starting store waits for, by the name `startup_step` was given. A page shows
    # the names it has words for.
    steps: dict[Literal["inbox", "findings", "analytics"], NonEmptyString] = Field(
        default_factory=dict, exclude_if=lambda value: not value)


class CountedDay(StrictModel):
    date: Timestamp
    sentiment_score: float = Field(ge=-1, le=1)
    message_count: PositiveInt


class CountingPayload(StrictModel):
    """The UTC day from which on every message is counted, and the days since then that have messages."""

    # The `removals` of the startup state that the days reflect.
    removals: NonNegativeInt
    counted_from: Timestamp | None
    days: list[CountedDay]


class PublicationHeads(StrictModel):
    # Left out while it isn't known what the Summary can answer.
    metrics: str | None = Field(default=None, exclude_if=lambda value: value is None)
    findings: str
    # Only while messages are still counted.
    counting: CountingPayload | None = Field(default=None, exclude_if=lambda value: value is None)
    disk_full: bool = Field(default=False, exclude_if=lambda value: not value)


class StorageHeads(StrictModel):
    history: NonEmptyString
    vault: NonEmptyString | None
    text_analysis: NonEmptyString | None = Field(default=None, exclude_if=lambda value: value is None)


class SystemStatePayload(StrictModel):
    storage: StorageHeads | None = Field(default=None, exclude_if=lambda value: value is None)
    publications: PublicationHeads | None = Field(default=None, exclude_if=lambda value: value is None)
    startup: StartupPayload | None = Field(default=None, exclude_if=lambda value: value is None)
    creator_account_id: NonEmptyString
    processing_mode: Literal["processing_snapshot", "realtime", "resyncing"]
    readiness: Literal["ready", "degraded", "unavailable"]
    updated_at: Timestamp
    detail: str | None


class ProtocolErrorPayload(StrictModel):
    code: Literal[
        "unsupported_version", "wrong_role", "pre_handshake", "identity_conflict",
        "validation_failed", "unauthorized", "internal_error"
    ]
    related_message_id: UUID | None
    retryable: bool
    fatal: bool
    detail: NonEmptyString


class ConfigAvailablePayload(StrictModel):
    connection_id: UUID
    creator_account_id: NonEmptyString
    required_config_revision: NonEmptyString
    digest: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class ConfigAppliedPayload(StrictModel):
    connection_id: UUID
    fencing_token: NonEmptyString
    creator_account_id: NonEmptyString
    config_revision: NonEmptyString
    digest: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    outcome: Literal["applied", "degraded", "rejected"]
    capabilities: Annotated[list[CapabilityStatus], Field(min_length=1)]


class CommandExecutePayload(StrictModel):
    connection_id: UUID
    fencing_token: NonEmptyString
    creator_account_id: NonEmptyString
    command_id: UUID
    deadline: Timestamp
    idempotency_policy: Literal["deduplicate"]
    action: CommandAction


class CommandResultPayload(StrictModel):
    connection_id: UUID
    fencing_token: NonEmptyString
    creator_account_id: NonEmptyString
    command_id: UUID
    result_id: UUID
    status: Literal["accepted", "succeeded", "failed"]
    completed_at: Timestamp
    output: CommandOutput | None
    error: CommandError | None


class CommandResultAckPayload(StrictModel):
    connection_id: UUID
    creator_account_id: NonEmptyString
    command_id: UUID
    result_id: UUID
    recorded_at: Timestamp
