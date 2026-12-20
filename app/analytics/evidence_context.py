"""Bounded context around a registered finding, on its exact source cut."""
from datetime import timedelta

from app.analytics.canonical_source import read_transaction_evidence
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.evidence_contracts import EvidenceContextItem, EvidenceContextRequest, ResolvedEvidenceContext
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS, historical_retention_cutoff
from app.analytics.nlp_report_read import _accept, _latest_admitted, read_report
from app.analytics.query_execution import REPORT_READ_WALL_CLOCK_MS, QuestionBudget, QuestionLimits
from app.analytics.query_sql import bounded_sql
from app.models.question_evidence import ReportEvidenceReference, SourceSpan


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
    return messages, anchor, earlier, later, visible_through if report is not None else None


def verify_neighbors(db, account, request, page, now, budget):
    messages, anchor, earlier, later, visible_through = page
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
        items.append(EvidenceContextItem(reference=ref, text=observed.text,
                                         direction=observed.direction, browser_span=browser_span))
    return ResolvedEvidenceContext(reference=request.reference, checked_at=now,
        anchor_index=anchor, items=items, has_earlier_stored_items=earlier, has_later_stored_items=later)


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
                if (state['availability'] != 'available' or request.expected_publication_id != state['publication_id']
                        or request.reference.source_revision != state['source_revision']):
                    raise EvidenceUnavailable()
                with resources.source.history.database.read_snapshot() as c, bounded_sql(c, budget):
                    return neighbors(c, resources.source, account, entry.location, request,
                                     resources.report_clock(), budget, report=db)

            def verify(c, account, state, page):
                return verify_neighbors(c, account, request, page, resources.report_clock(), budget)

            result = read_report(resources, policy, budget, select, verify=verify,
                                 evidence_reference=request.reference, conversation=request.reference.conversation_ref)
            oldest = min(item.reference.sent_at for item in result.items)
            expiry = min(entry.expires_at, oldest + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS))
            _accept(resources, expiry.timestamp(), evidence=True)
            return result
    except (ValueError, KeyError):
        raise EvidenceUnavailable() from None
