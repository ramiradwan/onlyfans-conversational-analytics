"""Local source records and versioned references for analytics evidence."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal, Protocol

from pydantic import Field, StrictStr, model_validator
from pydantic_core import PydanticCustomError

from app.analytics.opaque_refs import account_ref, conversation_ref, message_ref
from app.analytics.query_contracts import (
    Count, Instant, QuestionEvidence, QuestionRecord, SourceSpan,
)
from app.analytics.query_execution import QuestionBudget
from app.models.question_evidence import PublicationId, ReportEvidenceReference, SourceId

MAX_EVIDENCE_TEXT_CHARS = 65_536
MAX_EVIDENCE_CONTEXT_BYTES = 1_048_576


class EvidenceLocation(QuestionRecord):
    conversation_id: SourceId = Field(repr=False)
    message_id: SourceId = Field(repr=False)


class EvidenceMessage(QuestionRecord):
    account_id: SourceId = Field(repr=False)
    location: EvidenceLocation = Field(repr=False)
    source_revision: Count
    text: Annotated[StrictStr, Field(max_length=MAX_EVIDENCE_TEXT_CHARS, repr=False)]
    sent_at: Instant
    direction: Literal["inbound", "outbound"]
    sender_id: SourceId = Field(repr=False)
    upstream_updated_at: Instant | None = None
    content_hash: Annotated[StrictStr, Field(min_length=1, max_length=128, repr=False)]
    stream_epoch: Count
    source_sequence: Count
    source_state_token: Annotated[StrictStr, Field(max_length=128)] | None = Field(default=None, repr=False)
    stored_version_kept: bool = Field(default=False, strict=True)

    def reference(self, span: SourceSpan | None = None) -> QuestionEvidence:
        """Describe this exact message version without copying its text."""

        payload = self.model_dump(mode="json", exclude={"source_revision", "source_state_token", "stored_version_kept"})
        encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(b"ofca:evidence-message:v1\0" + encoded).hexdigest()
        return QuestionEvidence(
            account_ref=account_ref(self.account_id),
            conversation_ref=conversation_ref(self.account_id, self.location.conversation_id),
            message_ref=message_ref(self.account_id, self.location.conversation_id,
                                    self.location.message_id),
            source_revision=self.source_revision,
            source_version_digest="sha256:" + digest,
            sent_at=self.sent_at,
            span=span,
        )


EvidenceReference = ReportEvidenceReference | QuestionEvidence


class EvidenceContextRequest(QuestionRecord):
    request_version: Literal["analytics-findings-request.v1"]
    reference: EvidenceReference
    expected_publication_id: PublicationId | None = None
    before: Annotated[int, Field(strict=True, ge=0, le=5)] = 5
    after: Annotated[int, Field(strict=True, ge=0, le=5)] = 5
    include_reply: Annotated[bool, Field(strict=True)] = False

    @model_validator(mode="after")
    def matches_publication(self):
        if self.expected_publication_id != getattr(self.reference, "report_publication", None):
            raise ValueError("evidence_context_publication_invalid")
        return self


def browser_span(text: str, span: SourceSpan | None) -> SourceSpan | None:
    if span is None:
        return None
    if span.end > len(text):
        raise ValueError("evidence_context_span_invalid")
    return SourceSpan(start=len(text[:span.start].encode("utf-16-le")) // 2,
                      end=len(text[:span.end].encode("utf-16-le")) // 2)


class EvidenceContextItem(QuestionRecord):
    reference: EvidenceReference
    text: Annotated[StrictStr, Field(max_length=MAX_EVIDENCE_TEXT_CHARS, repr=False)]
    direction: Literal["inbound", "outbound"]
    browser_span: SourceSpan | None = None
    stored_version_kept: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)


class ResolvedEvidenceContext(QuestionRecord):
    schema_version: Literal["analytics-evidence-context.v3"] = "analytics-evidence-context.v3"
    reference: EvidenceReference
    location: EvidenceLocation = Field(repr=False)
    conversation_title: Annotated[StrictStr, Field(min_length=1, repr=False)]
    checked_at: Instant
    expires_at: Instant
    anchor_index: Annotated[int, Field(strict=True, ge=0, le=10)]
    items: Annotated[tuple[EvidenceContextItem, ...], Field(min_length=1, max_length=11)]
    has_earlier_stored_items: bool
    has_later_stored_items: bool
    # Reuse an existing row whenever the original is already in the window.
    reply_to: Annotated[int, Field(strict=True, ge=0, le=10)] | EvidenceContextItem | None = Field(
        default=None, exclude_if=lambda value: value is None)

    @property
    def anchor(self) -> EvidenceContextItem:
        return self.items[self.anchor_index]

    @model_validator(mode="after")
    def coherent_context(self):
        if self.expires_at <= self.checked_at:
            raise ValueError("evidence_context_expired")
        if self.anchor_index >= len(self.items) or self.anchor.reference != self.reference:
            raise ValueError("evidence_context_anchor_invalid")
        if isinstance(self.reply_to, int) and (
                self.reply_to >= len(self.items) or self.reply_to == self.anchor_index):
            raise ValueError("evidence_context_reply_invalid")
        seen, previous = set(), None
        rows = self.items + ((self.reply_to,) if isinstance(self.reply_to, EvidenceContextItem) else ())
        for index, item in enumerate(rows):
            ref = item.reference
            if (getattr(ref, "report_publication", None) != getattr(self.reference, "report_publication", None)
                    or ref.account_ref != self.reference.account_ref
                    or ref.conversation_ref != self.reference.conversation_ref
                    or ref.source_revision != self.reference.source_revision
                    or ref.message_ref in seen
                    or (index < len(self.items) and previous is not None and ref.sent_at < previous)):
                raise ValueError("evidence_context_source_invalid")
            seen.add(ref.message_ref)
            previous = ref.sent_at
            span = ref.span
            if index != self.anchor_index and span is not None:
                raise ValueError("evidence_context_neighbor_span")
            if item.browser_span != browser_span(item.text, span):
                raise ValueError("evidence_context_span_invalid")
        if len(self.model_dump_json().encode("utf-8")) > MAX_EVIDENCE_CONTEXT_BYTES:
            raise PydanticCustomError("evidence_context_byte_limit", "Evidence context too large")
        return self


class EvidenceSource(Protocol):
    def read_evidence_message(
        self, account_id: str, location: EvidenceLocation, budget: QuestionBudget, *, now: Instant,
    ) -> EvidenceMessage | None: ...
