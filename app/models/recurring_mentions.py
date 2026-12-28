"""Local saved report over incoming, source-backed literal mentions."""
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import Field, model_validator

from app.models.analytics import AnalyticsWindow
from app.models.question_evidence import (
    AccountRef, Count, FindingsPublication, Instant, PublicationId, QuestionRecord, ReportEvidenceReference, ReportRequest, Sha256Digest, SourceId, SourceSpan,
)


REPORT_PAGE_LIMIT = 40
SpeakerRef = Annotated[str, Field(pattern=r"^p1:[0-9a-f]{64}$")]
SubjectId = Annotated[int, Field(strict=True, ge=1, le=9_007_199_254_740_991)]
Cursor = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[a-zA-Z0-9_-]+$")]


class RecurringMentionsRequest(ReportRequest):
    view: Literal["report", "export"] = "report"
    speaker_ref: SpeakerRef | None = None
    subject_id: SubjectId | None = None
    expected_normalization_sha256: Sha256Digest | None = None
    row_cursor: Cursor | None = None
    row_limit: Annotated[int, Field(strict=True, ge=1, le=100)] = REPORT_PAGE_LIMIT
    evidence_cursor: Cursor | None = None
    evidence_limit: Annotated[int, Field(strict=True, ge=1, le=100)] = REPORT_PAGE_LIMIT

    @model_validator(mode="after")
    def pinned_selection(self):
        if self.view == "report" and max(self.row_limit, self.evidence_limit) > REPORT_PAGE_LIMIT:
            raise ValueError("Too many messages for one page.")
        if self.speaker_ref is not None and (self.subject_id is None or self.view == "export"):
            raise ValueError("Earlier messages require a selected phrase.")
        if (self.subject_id or self.row_cursor or self.evidence_cursor) and not self.expected_normalization_sha256:
            raise ValueError("A selected or paged report needs its original publication.")
        return self


class ConversationSubjectsRequest(QuestionRecord):
    """One page of subjects, or the earlier messages of one subject from the cursor that the subject names."""

    request_version: Literal["analytics-findings-request.v1"]
    conversation_id: SourceId
    subject_id: SubjectId | None = None
    expected_normalization_sha256: Sha256Digest | None = None
    row_cursor: Cursor | None = None
    row_limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 20

    @model_validator(mode="after")
    def pinned_selection(self):
        if self.row_cursor is not None and self.expected_normalization_sha256 is None:
            raise ValueError("A paged report needs its original normalization.")
        if self.subject_id is not None and self.row_cursor is None:
            raise ValueError("Earlier messages of a subject need its cursor.")
        return self


class MentionSummary(QuestionRecord):
    subject_id: SubjectId
    literal_key: Annotated[str, Field(min_length=1, max_length=256)]
    supporting_senders: Annotated[int, Field(strict=True, ge=2)]
    supporting_messages: Count
    occurrences: Count

    @model_validator(mode="after")
    def distinct_support(self):
        if not self.supporting_senders <= self.supporting_messages <= self.occurrences:
            raise ValueError("Invalid recurring mention counts.")
        return self


class MentionReference(QuestionRecord):
    subject_id: SubjectId
    literal_key: Annotated[str, Field(min_length=1, max_length=256)]
    assessment: Literal["complete", "partial"]
    reference: ReportEvidenceReference

    @model_validator(mode="after")
    def exact_span(self):
        if self.reference.span is None:
            raise ValueError("An exact source span is required.")
        return self


class MentionEvidence(MentionReference):
    speaker_ref: SpeakerRef
    conversation_title: Annotated[str, Field(min_length=1, max_length=256, repr=False)]
    text: Annotated[str, Field(min_length=1, max_length=1026, repr=False)]
    passage_start: Count = Field(default=0, exclude_if=lambda value: value == 0)
    browser_span: SourceSpan
    additional_messages: Count
    stored_version_kept: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)


class RecurringMention(MentionSummary):
    preview: MentionEvidence


class MentionCoverage(QuestionRecord):
    eligible_messages: Count
    complete_messages: Count
    partial_messages: Count
    pending_messages: Count
    failed_messages: Count
    uncertain_messages: Count
    unsupported_messages: Count
    scan_complete: bool
    unrepresentable_occurrences: Count


ProgressCount = Annotated[int, Field(strict=True, ge=0, le=9_007_199_254_740_991)]


class RecurringMentionsProgress(QuestionRecord):
    schema_version: Literal["recurring-views-progress.v2"] = "recurring-views-progress.v2"
    account_ref: AccountRef
    enrollment_id: str
    profile_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    source_revision: ProgressCount
    mode: Literal["enabled", "paused"]
    scan_complete: bool
    discovered: ProgressCount
    pending: ProgressCount
    running: ProgressCount
    assessed: ProgressCount
    partly_read: ProgressCount = 0
    unreadable: ProgressCount
    current_publication_id: PublicationId | None

    @model_validator(mode="after")
    def coherent(self):
        if (self.pending + self.running + self.assessed + self.partly_read + self.unreadable != self.discovered
                or (not self.scan_complete and self.current_publication_id is not None)):
            raise ValueError("Invalid recurring mentions progress.")
        return self


T = TypeVar("T")


class ReportPage(QuestionRecord, Generic[T]):
    cursor: Cursor | None
    next_cursor: Cursor | None
    limit: Annotated[int, Field(ge=1, le=100)]
    total: Count
    has_more: bool
    items: Annotated[tuple[T, ...], Field(max_length=100)]


class ReportPageWithoutTotal(QuestionRecord, Generic[T]):
    items: Annotated[tuple[T, ...], Field(max_length=100)]
    next_cursor: Cursor | None
    has_more: bool

    @model_validator(mode="after")
    def coherent_cursor(self):
        if self.has_more != (self.next_cursor is not None) or (self.has_more and not self.items):
            raise ValueError("Invalid next page.")
        return self


class ConversationSubjectNext(QuestionRecord):
    state: Literal["found", "none_yet", "not_within", "unreadable"]
    reference: ReportEvidenceReference | None

    @model_validator(mode="after")
    def found_reference(self):
        if (self.state == "found") != (self.reference is not None):
            raise ValueError("Invalid following message.")
        return self


class ConversationSubjectMention(QuestionRecord):
    reference: ReportEvidenceReference
    sent_at: Instant
    literal_key: Annotated[str, Field(min_length=1, max_length=256)]
    next: ConversationSubjectNext

    @model_validator(mode="after")
    def exact_span(self):
        if self.reference.span is None or self.sent_at != self.reference.sent_at:
            raise ValueError("An exact source span and time are required.")
        return self


class ConversationSubject(QuestionRecord):
    subject_id: SubjectId
    label: Annotated[str, Field(min_length=1, max_length=256)]
    occurrences: Count
    messages: Count
    first_seen: Instant
    last_seen: Instant
    mentions: Annotated[tuple[ConversationSubjectMention, ...], Field(min_length=1, max_length=3)]
    # Where the messages before these mentions begin.
    earlier: Cursor | None

    @model_validator(mode="after")
    def coherent_counts(self):
        if not (1 <= self.messages <= self.occurrences and len(self.mentions) <= self.occurrences):
            raise ValueError("Invalid subject counts.")
        if any(not self.first_seen <= mention.sent_at <= self.last_seen for mention in self.mentions):
            raise ValueError("Invalid subject times.")
        return self


class ConversationReading(QuestionRecord):
    """How far the messages of this fan have been read."""

    complete: bool
    unread: Count
    # Counted only while more than a few messages are unread.
    messages: Count | None
    # The unread messages wait until the creator resumes the work.
    paused: bool

    @model_validator(mode="after")
    def coherent_counts(self):
        if self.complete and self.unread or self.messages is not None and self.unread > self.messages:
            raise ValueError("Invalid message counts.")
        return self


class RecurringPublication(QuestionRecord):
    publication: FindingsPublication
    normalization_sha256: Sha256Digest | None
    subject_id: SubjectId | None
    requested_window: AnalyticsWindow
    effective_window: AnalyticsWindow
    availability: Literal["available", "unavailable"]
    unavailable_reason: Literal["task_not_declared", "not_prepared", "capacity"] | None
    coverage: MentionCoverage | None


class RecurringMentionsExport(RecurringPublication):
    schema_version: Literal["analytics-recurring-export.v1"] = "analytics-recurring-export.v1"
    row_page: ReportPage[MentionSummary]
    evidence_page: ReportPage[MentionReference]


class RecurringMentionsReport(RecurringPublication):
    schema_version: Literal["analytics-recurring-mentions.v4"] = "analytics-recurring-mentions.v4"
    speaker_ref: SpeakerRef | None
    expires_at: Instant | None
    row_page: ReportPage[RecurringMention]
    evidence_page: ReportPage[MentionEvidence]


class ConversationSubjectsReport(QuestionRecord):
    schema_version: Literal["analytics-conversation-subjects.v1"] = "analytics-conversation-subjects.v1"
    publication: FindingsPublication
    normalization_sha256: Sha256Digest | None
    effective_window: AnalyticsWindow
    expires_at: Instant | None
    availability: Literal["available", "unavailable"]
    unavailable_reason: Literal[
        "task_not_declared", "not_prepared", "capacity",
        "participant_unavailable", "no_saved_sources", "assessment_incomplete",
    ] | None
    # The conversations that the subjects and counts cover.
    conversations: Annotated[tuple[SourceId, ...], Field(min_length=1)]
    # Only the first page of the subjects has it.
    reading: ConversationReading | None
    row_page: ReportPageWithoutTotal[ConversationSubject]
