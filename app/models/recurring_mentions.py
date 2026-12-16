"""Local saved report over incoming, source-backed literal mentions."""
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import Field, model_validator

from app.models.analytics import AnalyticsWindow
from app.models.question_evidence import (
    AccountRef, Count, FindingsPublication, PublicationId, QuestionRecord, ReportEvidenceReference, ReportRequest, Sha256Digest,
)


SubjectId = Annotated[int, Field(strict=True, ge=1, le=9_007_199_254_740_991)]
Cursor = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[a-zA-Z0-9_-]+$")]


class RecurringMentionsRequest(ReportRequest):
    subject_id: SubjectId | None = None
    expected_normalization_sha256: Sha256Digest | None = None
    row_cursor: Cursor | None = None
    row_limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 50
    evidence_cursor: Cursor | None = None
    evidence_limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 50

    @model_validator(mode="after")
    def pinned_selection(self):
        if (self.subject_id or self.row_cursor or self.evidence_cursor) and not self.expected_normalization_sha256:
            raise ValueError("A selected or paged report needs its original publication.")
        return self


class RecurringMention(QuestionRecord):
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


class MentionEvidence(QuestionRecord):
    subject_id: SubjectId
    literal_key: Annotated[str, Field(min_length=1, max_length=256)]
    assessment: Literal["complete", "partial"]
    reference: ReportEvidenceReference

    @model_validator(mode="after")
    def exact_span(self):
        if self.reference.span is None:
            raise ValueError("An exact source span is required.")
        return self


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


class RecurringMentionsReport(QuestionRecord):
    schema_version: Literal["analytics-recurring-mentions.v3"] = "analytics-recurring-mentions.v3"
    publication: FindingsPublication
    normalization_sha256: Sha256Digest | None
    subject_id: SubjectId | None
    requested_window: AnalyticsWindow
    effective_window: AnalyticsWindow
    availability: Literal["available", "unavailable"]
    unavailable_reason: Literal["task_not_declared", "not_prepared", "capacity"] | None
    coverage: MentionCoverage | None
    row_page: ReportPage[RecurringMention]
    evidence_page: ReportPage[MentionEvidence]
