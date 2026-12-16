"""Closed source references shared by questions and retained findings."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt, StrictStr, model_validator

Sha256Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
AccountRef = Annotated[str, Field(pattern=r"^a1:[0-9a-f]{64}$")]
ConversationRef = Annotated[str, Field(pattern=r"^c1:[0-9a-f]{64}$")]
MessageRef = Annotated[str, Field(pattern=r"^m1:[0-9a-f]{64}$")]
Count = Annotated[StrictInt, Field(ge=0)]
SourceId = Annotated[StrictStr, Field(min_length=1, max_length=512)]


def utc_instant(value: object) -> datetime:
    if isinstance(value, str) and len(value) <= 64:
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("question_timestamp_invalid") from None
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("question_timestamp_requires_offset")
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        raise ValueError("question_timestamp_invalid") from None


Instant = Annotated[datetime, BeforeValidator(utc_instant)]


class QuestionRecord(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )


PublicationId = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$")]


class FindingsPublication(QuestionRecord):
    """The cut offered by the saved report, independent of graph activation."""

    schema_version: Literal["analytics-findings-publication.v1"] = "analytics-findings-publication.v1"
    publication_id: PublicationId
    publication_revision: Annotated[StrictInt, Field(ge=1, le=9_007_199_254_740_991)]
    account_ref: AccountRef
    profile_sha256: Sha256Digest | None
    source_revision: Count
    cut_at: Instant


class SourceSpan(QuestionRecord):
    start: Count
    end: Count

    @model_validator(mode="after")
    def nonempty(self) -> SourceSpan:
        if self.start >= self.end:
            raise ValueError("question_span_invalid")
        return self


class QuestionEvidence(QuestionRecord):
    account_ref: AccountRef
    conversation_ref: ConversationRef
    message_ref: MessageRef
    source_revision: Count
    source_version_digest: Sha256Digest
    sent_at: Instant
    span: SourceSpan | None = None


class ReportEvidenceReference(QuestionEvidence):
    report_publication: PublicationId


class ReportRequest(QuestionRecord):
    request_version: Literal["analytics-findings-request.v1"]
    expected_publication_id: PublicationId
