"""Read one checked message card for a finding, question or preview."""
from datetime import datetime, timedelta

from pydantic import ValidationError

from app.analytics.canonical_source import UnreadableEvidence, read_transaction_evidence
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.evidence_contracts import (
    EvidenceContextItem, EvidenceContextRequest, EvidenceLocation, EvidenceMessage,
    ResolvedEvidenceContext, browser_span,
)
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS, historical_retention_cutoff
from app.analytics.nlp_report_read import _accept, _latest_admitted, read_report, report_cut
from app.analytics.query_execution import QuestionLimitExceeded
from app.analytics.query_sql import source_snapshot
from app.models.question_evidence import ReportEvidenceReference
from app.persistence.database import inbox_title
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
    # Each visible message costs two records on each snapshot. Leave room
    # for the chat title and both checks of the original before seeking.
    reserve = 4 * (request.before + 1 + request.after) + 1 + (11 if request.include_reply else 0)
    try:
        locations, anchor, earlier, later = source.evidence_context_locations(
            db, account, location, request.before, request.after, budget, reserve=reserve,
            cutoff=historical_retention_cutoff(now), now=visible_through, report=report)
    except QuestionLimitExceeded:
        budget.check()  # A timeout or cancellation still aborts the read.
        locations, anchor, earlier, later = (location,), 0, False, False
    if (not 1 <= len(locations) <= request.before + request.after + 1
            or not 0 <= anchor < len(locations) or locations[anchor] != location):
        raise EvidenceUnavailable()

    def read(loc):
        message = read_transaction_evidence(db, account, loc, budget, exclude_system=loc == location,
                                            distinguish_unreadable=loc != location)
        if isinstance(message, UnreadableEvidence):
            return None
        if message is None or message.source_revision < ref.source_revision:
            raise EvidenceUnavailable()
        if report is not None:
            row = report.execute("""SELECT source_version FROM nlp_report_sources
                WHERE account_ref=? AND message_id=? AND conversation_id=?""",
                (ref.account_ref, loc.message_id, loc.conversation_id)).fetchone()
            if row is None or "sha256:" + row[0] != message.reference().source_version_digest:
                raise EvidenceUnavailable()
        return message

    messages = [read(loc) for loc in locations]
    if None in messages:
        messages, anchor = [messages[anchor]], 0
    target = None
    if request.include_reply:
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
    return _item(current, request)


def _item(message, request, span=None):
    ref = message.reference(span).model_copy(update={"source_revision": request.reference.source_revision})
    if request.expected_publication_id is not None:
        ref = ReportEvidenceReference(**ref.model_dump(), report_publication=request.expected_publication_id)
    return EvidenceContextItem(reference=ref, text=message.text, direction=message.direction,
                               stored_version_kept=message.stored_version_kept,
                               browser_span=browser_span(message.text, span))


def verify_neighbors(db, account, request, page, now, budget):
    messages, anchor, earlier, later, visible_through, target = page
    cutoff = historical_retention_cutoff(now)
    items = []
    for index, observed in enumerate(messages):
        current = read_transaction_evidence(db, account, observed.location, budget, exclude_system=index == anchor)
        if (current is None or current.source_revision < request.reference.source_revision
                or current.reference().source_version_digest != observed.reference().source_version_digest
                or not cutoff < observed.sent_at <= (visible_through or now)):
            raise EvidenceUnavailable()
        span = request.reference.span if index == anchor else None
        item = _item(current, request, span)
        if index == anchor and item.reference != request.reference:
            raise EvidenceUnavailable()
        items.append(item)
    location = messages[anchor].location
    budget.consume()
    chat = db.execute("""SELECT display_name, platform_user_id FROM account_chats
        WHERE creator_account_id=? AND chat_id=? AND is_deleted=0""",
        (account, location.conversation_id)).fetchone()
    if chat is None:
        raise EvidenceUnavailable()
    reply = _verified_reply(db, account, request, messages, anchor, target, now, budget)
    fields = dict(reference=request.reference, checked_at=now, location=location,
                  conversation_title=inbox_title(chat),
                  has_earlier_stored_items=earlier, has_later_stored_items=later)
    try:
        return ResolvedEvidenceContext(**fields, anchor_index=anchor, items=items, reply_to=reply)
    except ValidationError as error:
        if error.errors(include_input=False)[0]['type'] != 'evidence_context_byte_limit':
            raise
    # Only the optional surroundings can be dropped. Keep the checked original.
    if isinstance(reply, int):
        reply = items[reply]
    return ResolvedEvidenceContext(**fields, anchor_index=0, items=[items[anchor]], reply_to=reply)


def read_context(resources, policy, request, *, cancellation_check=None):
    account = resources._remember(policy)
    budget = resources.evidence.budget(lambda: resources._cancelled(account, cancellation_check), max_records=128)
    try:
        request = EvidenceContextRequest.model_validate(request)
        with resources.evidence.registered(policy, request.reference, budget) as entry:
            def select(db, state, selected):
                if state['availability'] != 'available' or entry.source_cut != report_cut(state):
                    raise EvidenceUnavailable()
                with source_snapshot(resources.source.history.database, budget) as c:
                    return neighbors(c, resources.source, account, entry.location, request,
                                     resources.report_clock(), budget, report=db)

            def verify(c, account, state, page):
                return verify_neighbors(c, account, request, page, resources.report_clock(), budget)

            if isinstance(request.reference, ReportEvidenceReference):
                result = read_report(resources, policy, budget, select, verify=verify,
                                     evidence_reference=request.reference,
                                     chats=lambda *_: {entry.location.conversation_id})
            else:
                with resources.evidence.question_snapshot(entry, account, budget) as c:
                    page = neighbors(c, resources.source, account, entry.location, request,
                                     resources.report_clock(), budget)
                with resources.evidence.question_snapshot(entry, account, budget) as c:
                    result = verify(c, account, None, page)
            oldest = min(item.reference.sent_at for item in result.items)
            if isinstance(result.reply_to, EvidenceContextItem):
                oldest = min(oldest, result.reply_to.reference.sent_at)
            expiry = min(entry.expires_at, oldest + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS))
            _accept(resources, expiry.timestamp(), evidence=True)
            return result
    except (ValueError, KeyError):
        raise EvidenceUnavailable() from None
