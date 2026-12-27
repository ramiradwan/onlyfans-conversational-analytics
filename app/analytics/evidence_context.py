"""Bounded context around a registered finding, on its exact source cut."""
from datetime import datetime, timedelta

from pydantic import ValidationError

from app.analytics.canonical_source import read_transaction_evidence
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.evidence_contracts import (
    MAX_EVIDENCE_CONTEXT_BYTES, EvidenceContextItem, EvidenceContextRequest, EvidenceLocation, EvidenceMessage,
    ResolvedEvidenceContext,
)
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS, historical_retention_cutoff
from app.analytics.nlp_report_read import _accept, _latest_admitted, read_report, report_cut
from app.analytics.query_execution import REPORT_READ_WALL_CLOCK_MS, QuestionBudget, QuestionLimits
from app.analytics.query_sql import bounded_sql
from app.models.question_evidence import ReportEvidenceReference, SourceSpan
from app.protocol.common import MessageObservation


def read_reply_target(connection, account_id, location, budget, *, now: datetime) -> EvidenceMessage | None:
    """Resolve one direct link using the caller's authorized canonical read transaction."""
    location = EvidenceLocation.model_validate(location)
    budget.consume()
    if connection.execute("PRAGMA user_version").fetchone()[0] < 36:
        return None
    row = connection.execute(
        """SELECT observation_json FROM message_observations
           WHERE creator_account_id=? AND message_id=?""", (account_id, location.message_id)
    ).fetchone()
    if row is None:
        return None
    try:
        reply = MessageObservation.model_validate_json(row[0]).reply
    except ValidationError:
        return None
    if reply[0] != "ref" or reply[1] == location.message_id:
        return None
    cutoff = historical_retention_cutoff(now)
    source = read_transaction_evidence(connection, account_id, location, budget)
    if source is None or not cutoff < source.sent_at <= now:
        return None
    target_location = EvidenceLocation(conversation_id=location.conversation_id, message_id=reply[1])
    # A connector reference cannot identify an independent import that reuses the same ID.
    target = read_transaction_evidence(connection, account_id, target_location, budget, ordinary_only=True)
    return target if target is not None and cutoff < target.sent_at <= now else None


def neighbors(db, source, account, location, request, now, budget, *, report=None):
    ref = request.reference
    visible_through = max(now, _latest_admitted(report, ref.account_ref, budget)) if report is not None else now
    locations, anchor, earlier, later = source.evidence_context_locations(
        db, account, location, request.before, request.after, budget,
        cutoff=historical_retention_cutoff(now), now=visible_through, report=report)
    if (not 1 <= len(locations) <= request.before + request.after + 1
            or not 0 <= anchor < len(locations) or locations[anchor] != location):
        raise EvidenceUnavailable()
    messages = []
    for index, loc in enumerate(locations):
        message = read_transaction_evidence(db, account, loc, budget, exclude_system=index == anchor)
        if message is None or message.source_revision < ref.source_revision:
            raise EvidenceUnavailable()
        if report is not None:
            row = report.execute("""SELECT source_version FROM nlp_report_sources
                WHERE account_ref=? AND message_id=? AND conversation_id=?""",
                (ref.account_ref, loc.message_id, loc.conversation_id)).fetchone()
            if row is None or "sha256:" + row[0] != message.reference().source_version_digest:
                raise EvidenceUnavailable()
        messages.append(message)
    target = None
    # Leave enough budget to recheck every visible item and both link endpoints.
    if request.include_reply and budget.records_examined + 2 * len(messages) + 11 <= budget.limits.max_records:
        target = read_reply_target(db, account, location, budget, now=now)
        if target is not None and target.source_revision < ref.source_revision:
            target = None
        if target is not None and report is not None:
            budget.consume()
            row = report.execute("""SELECT source_version FROM nlp_report_sources
                WHERE account_ref=? AND message_id=? AND conversation_id=?""",
                (ref.account_ref, target.location.message_id, location.conversation_id)).fetchone()
            if row is None or 'sha256:' + row[0] != target.reference().source_version_digest:
                target = None
    return messages, anchor, earlier, later, visible_through if report is not None else None, target


def _verified_reply(db, account, request, messages, anchor, target, now, budget):
    if target is None or not request.include_reply:
        return None
    current = read_reply_target(db, account, messages[anchor].location, budget, now=now)
    if (current is None or current.location != target.location
            or current.reference().source_version_digest != target.reference().source_version_digest):
        return None
    for index, message in enumerate(messages):
        if message.location == target.location:
            return index if index != anchor else None
    ref = ReportEvidenceReference(**target.reference().model_dump(exclude={"source_revision"}),
                                  source_revision=request.reference.source_revision,
                                  report_publication=request.expected_publication_id)
    return EvidenceContextItem(reference=ref, text=current.text, direction=current.direction,
                               stored_version_kept=current.stored_version_kept)


def verify_neighbors(db, account, request, page, now, budget):
    messages, anchor, earlier, later, visible_through, target = page
    cutoff = historical_retention_cutoff(now)
    items = []
    for index, observed in enumerate(messages):
        current = read_transaction_evidence(db, account, observed.location, budget, exclude_system=index == anchor)
        if (current is None or current.reference().source_version_digest != observed.reference().source_version_digest
                or not cutoff < observed.sent_at <= (visible_through or now)):
            raise EvidenceUnavailable()
        span = request.reference.span if index == anchor else None
        ref = ReportEvidenceReference(**observed.reference(span).model_dump(exclude={"source_revision"}),
                                      source_revision=request.reference.source_revision,
                                      report_publication=request.expected_publication_id)
        if index == anchor and ref != request.reference:
            raise EvidenceUnavailable()
        browser_span = None if span is None else SourceSpan(
            start=len(observed.text[:span.start].encode('utf-16-le')) // 2,
            end=len(observed.text[:span.end].encode('utf-16-le')) // 2)
        items.append(EvidenceContextItem(reference=ref, text=current.text, direction=current.direction,
                                         stored_version_kept=current.stored_version_kept, browser_span=browser_span))
    context = ResolvedEvidenceContext(reference=request.reference, checked_at=now,
        anchor_index=anchor, items=items, has_earlier_stored_items=earlier, has_later_stored_items=later)
    reply = _verified_reply(db, account, request, messages, anchor, target, now, budget)
    if reply is None:
        return context
    linked = context.model_copy(update={"reply_to": reply})
    if len(linked.model_dump_json().encode("utf-8")) > MAX_EVIDENCE_CONTEXT_BYTES:
        return context
    return ResolvedEvidenceContext.model_validate(linked)


def read_context(resources, policy, request, *, cancellation_check=None):
    account = resources._remember(policy)
    budget = QuestionBudget(QuestionLimits(max_records=128, wall_clock_ms=REPORT_READ_WALL_CLOCK_MS),
                            cancellation_check=lambda: resources._cancelled(account, cancellation_check))
    try:
        request = EvidenceContextRequest.model_validate(request)
        if request.expected_publication_id != request.reference.report_publication:
            raise EvidenceUnavailable()
        with resources.evidence.registered_report(policy, request.reference, budget) as entry:
            def select(db, state, selected):
                if (state['availability'] != 'available' or entry.source_cut != report_cut(state)
                        or request.expected_publication_id != request.reference.report_publication):
                    raise EvidenceUnavailable()
                with resources.source.history.database.read_snapshot() as c, bounded_sql(c, budget):
                    return neighbors(c, resources.source, account, entry.location, request,
                                     resources.report_clock(), budget, report=db)

            def verify(c, account, state, page):
                return verify_neighbors(c, account, request, page, resources.report_clock(), budget)

            result = read_report(resources, policy, budget, select, verify=verify, evidence_reference=request.reference,
                                 chats=lambda *_: {entry.location.conversation_id})
            oldest = min(item.reference.sent_at for item in result.items)
            if isinstance(result.reply_to, EvidenceContextItem):
                oldest = min(oldest, result.reply_to.reference.sent_at)
            expiry = min(entry.expires_at, oldest + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS))
            _accept(resources, expiry.timestamp(), evidence=True)
            return result
    except (ValueError, KeyError):
        raise EvidenceUnavailable() from None
