
"""Read source-backed mentions and subjects from a saved publication."""
from datetime import timedelta
from hashlib import sha256
from heapq import nlargest
from math import isfinite
from time import monotonic

from app.analytics.canonical_source import UnreadableEvidence, read_transaction_evidence
from app.analytics.errors import InvalidAnalyticsRequest
from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS, historical_retention_cutoff
from app.analytics.nlp_literal_read import literal_unavailable
from app.analytics.nlp_literals import POLICY
from app.analytics.nlp_report_read import (
    ReportReadUnavailable, _coverage, _cursor, _cursor_page, _fan_time, _instant, _invalid_cursor, _latest_admitted,
    _position, _publication, _read_pages, _seek, read_page, read_report, report_cut,
)
from app.analytics.opaque_refs import participant_ref
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.models.analytics import AnalyticsWindow, WindowScope
from app.models.question_evidence import ReportEvidenceReference, SourceSpan
from app.models.recurring_mentions import ConversationSubjectsReport, RecurringMentionsReport
from app.nlp.normalization import normalize_literal_key

CONVERSATION_SUBJECTS_WALL_CLOCK_MS = 12_000
CONVERSATION_SUBJECTS_RECORD_LIMIT = 70_000
NEXT_MESSAGE_LIMIT = 20
MENTIONS_PER_SUBJECT = 3
# Up to this many unread messages, the answer doesn't count the messages of the fan.
UNCOUNTED_MESSAGES = 5
RANKED_SUBJECTS = 2_000

_ROLLUP = (
    'SELECT subject_id,last_seen,occurrences,messages FROM nlp_subject_senders INDEXED BY nlp_subjects_by_sender '
    'WHERE account_ref=? AND speaker_ref=?'
)
_MENTIONS = (
    'SELECT f.sent_at,f.message_id,f.span_start,f.span_end,f.literal_key,'
    's.conversation_id,s.source_ref,s.source_version,s.valid_until '
    'FROM nlp_report_findings f INDEXED BY nlp_report_subject_fan '
    'CROSS JOIN nlp_report_sources s USING(account_ref,message_id) '
    'WHERE f.account_ref=? AND f.speaker_ref=? AND f.subject_id=? AND f.participant=1 AND f.subject_id IS NOT NULL'
)
_MENTION_ORDER = (('f.sent_at', True), ('f.message_id', False), ('f.span_start', False), ('f.span_end', False))
_LAST_SPAN = 9_007_199_254_740_991


def _literal_status(db, account, selected):
    if selected.profile is None:
        unavailable = 'not_prepared'
    elif not any(binding.task == 'concept_mentions' for binding in selected.profile.bindings):
        unavailable = 'task_not_declared'
    else:
        unavailable = literal_unavailable(db, account, selected.recovery)
    return unavailable, None if unavailable else 'sha256:' + POLICY.sha256


def read(resources, policy, request, budget):
    def query(db, state, selected):
        publication = _publication(state)
        cut = publication.cut_at
        ref = publication.account_ref
        unavailable, normalization = _literal_status(db, ref, selected)
        if request.expected_normalization_sha256 not in (None, normalization):
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'This selection is unavailable.')
        if unavailable:
            newest = _fan_time(db, ref)
            coverage, effective = None, AnalyticsWindow(scope=WindowScope.EFFECTIVE, start=None, end=None)
            rows = _cursor_page([], 0, request.row_limit, request.row_cursor, None)
            evidence = _cursor_page([], 0, request.evidence_limit, request.evidence_cursor, None)
        else:
            coverage, effective = _coverage(db, ref, state)
            newest = effective.end
            rows, evidence = _read_pages(db, ref, request, spellings=state.setdefault('spellings', []))
        period = AnalyticsWindow(scope=WindowScope.REQUESTED, start=historical_retention_cutoff(cut),
                                 end=max(cut, newest or cut))
        return dict(publication=publication, normalization_sha256=normalization, subject_id=request.subject_id,
                    requested_window=period, effective_window=effective,
                    availability='unavailable' if unavailable else 'available', unavailable_reason=unavailable,
                    coverage=coverage, row_page=rows, evidence=evidence.pop('items'), evidence_page=evidence)

    def present(page, hits, refs):
        items = [dict(subject_id=hit['subject_id'], literal_key=hit['literal_key'],
                      assessment=hit['assessment'], reference=ref)
                 for hit, ref in zip(hits, refs, strict=True)]
        return RecurringMentionsReport(**(page | {'evidence_page': page['evidence_page'] | {'items': items}}))

    return read_page(resources, policy, request, budget, query, present)


def _mentions(db, account, fan, subject, position=None):
    """One mention from each of the newest messages, or from the ones before the message at the position."""
    for _ in range(MENTIONS_PER_SUBJECT):
        after = position and (*position, _LAST_SPAN, _LAST_SPAN)
        hit = next(_seek(db, _MENTIONS, (account, fan, subject), _MENTION_ORDER, after, 1), None)
        if hit is None:
            return
        yield hit
        position = hit['sent_at'], hit['message_id']


def _first_seen(db, account, fan, subject):
    return db.execute(
        'SELECT sent_at FROM nlp_report_findings INDEXED BY nlp_report_subject_fan WHERE account_ref=? AND speaker_ref=? '
        'AND subject_id=? AND participant=1 AND subject_id IS NOT NULL ORDER BY sent_at LIMIT 1',
        (account, fan, subject)).fetchone()[0]


def _most_raised(db, account, fan):
    """The one subject with the highest count. A fan with very many subjects gets none, so the read stays bounded."""
    rows = db.execute('SELECT occurrences,subject_id FROM nlp_subject_senders INDEXED BY nlp_subjects_by_sender '
                      'WHERE account_ref=? AND speaker_ref=? LIMIT ?', (account, fan, RANKED_SUBJECTS + 1)).fetchall()
    if not 1 < len(rows) <= RANKED_SUBJECTS:
        return None
    first, second = nlargest(2, map(tuple, rows))
    return first[1] if first[0] > second[0] else None


def _reading(db, account, fan, state):
    of_fan = ('SELECT count(*) FROM nlp_report_sources INDEXED BY nlp_report_sources_fan_coverage '
              'WHERE account_ref=? AND speaker_ref=? AND participant=1')
    unread = db.execute(of_fan + " AND coverage='pending'", (account, fan)).fetchone()[0]
    messages = db.execute(of_fan, (account, fan)).fetchone()[0] if unread > UNCOUNTED_MESSAGES else None
    return dict(complete=_unread_reason(db, account, fan, state) is None, unread=unread, messages=messages)


def _read_subjects(db, account, fan, cursor, limit):
    ranked = list(_seek(db, _ROLLUP, (account, fan), (('last_seen', True), ('subject_id', False)), cursor, limit + 1))
    items = [(row, list(_mentions(db, account, fan, row['subject_id']))) for row in ranked[:limit]]
    boundary = None
    if len(ranked) > limit:
        last = ranked[limit - 1]
        boundary = last['last_seen'], last['subject_id']
    return items, boundary


def _time_position(token, key, last):
    """Read a cursor that names its page, a time and the row at that time."""
    selected, stamp, row = _position(token, (str, str, last))
    try:
        sent_at = float.fromhex(stamp)
    except (ValueError, OverflowError):
        raise _invalid_cursor() from None
    if selected != key or not isfinite(sent_at) or sent_at.hex() != stamp:
        raise _invalid_cursor()
    return sent_at, row


def _subject_position(token, key):
    last_seen, subject = _time_position(token, key, int)
    if not 1 <= subject <= 9_007_199_254_740_991:
        raise _invalid_cursor()
    return last_seen, subject


def _unread_reason(db, account, fan, state):
    """Why some of the messages of the fan are not completely read. An answer without subjects gives this reason."""
    for order in ('ASC', 'DESC'):
        row = db.execute(
            'SELECT coverage,unrepresentable FROM nlp_report_sources INDEXED BY nlp_report_sources_fan_coverage '
            'WHERE account_ref=? AND speaker_ref=? AND participant=1 '
            f'ORDER BY coverage {order},unrepresentable {order} LIMIT 1',
            (account, fan),
        ).fetchone()
        if row is None:
            return 'assessment_incomplete'
        if tuple(row) != ('complete', 0) or not state['scan_complete']:
            return 'assessment_incomplete'
    return None


def _reference(message, state, span=None):
    original = message.reference(span)
    return ReportEvidenceReference(**original.model_dump(exclude={'source_revision'}),
        source_revision=state['source_revision'], report_publication=state['publication_id'])


def _mention(db, source, account, fan, state, hit, now, budget, bindings, *, through, report, advanced):
    location = EvidenceLocation(conversation_id=hit['conversation_id'], message_id=hit['message_id'])
    locations, anchor, _, _ = source.evidence_context_locations(
        db, account, location, 0, NEXT_MESSAGE_LIMIT, budget, cutoff=historical_retention_cutoff(now), now=through,
        report=report if advanced else None)
    if anchor != 0 or not 1 <= len(locations) <= NEXT_MESSAGE_LIMIT + 1 or locations[0] != location:
        raise ReportReadUnavailable('report_evidence_changed', maintain=True)
    message = read_transaction_evidence(db, account, location, budget, incoming_participant=True)
    span = SourceSpan(start=hit['span_start'], end=hit['span_end'])
    if (message is None or message.direction != 'inbound' or participant_ref(account, message.sender_id) != fan
            or span.end > len(message.text) or message.sent_at != _instant(hit['sent_at'])
            or normalize_literal_key(message.text[span.start:span.end]) != hit['literal_key']):
        raise ReportReadUnavailable('report_evidence_changed', maintain=True)
    reference = _reference(message, state, span)
    if reference.message_ref != hit['source_ref'] or reference.source_version_digest != 'sha256:' + hit['source_version']:
        raise ReportReadUnavailable('report_evidence_changed', maintain=True)
    expiry = _instant(hit['valid_until'])
    bindings.append((reference, location, expiry))

    following = {'state': 'not_within' if len(locations) > NEXT_MESSAGE_LIMIT else 'none_yet', 'reference': None}
    for next_location in locations[1:]:
        candidate = read_transaction_evidence(
            db, account, next_location, budget, exclude_system=True, distinguish_unreadable=True)
        if candidate is not None and candidate.direction == 'outbound' and candidate.sender_id == account:
            if isinstance(candidate, UnreadableEvidence):
                following = {'state': 'unreadable', 'reference': None}
                break
            next_reference = _reference(candidate, state)
            saved = report.execute(
                'SELECT source_version FROM nlp_report_sources WHERE account_ref=? AND message_id=? AND conversation_id=?',
                (state['account_ref'], next_location.message_id, next_location.conversation_id)).fetchone()
            if saved is None or next_reference.source_version_digest != 'sha256:' + saved[0]:
                raise ReportReadUnavailable('report_evidence_changed', maintain=True)
            bindings.append((next_reference, next_location,
                             candidate.sent_at + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)))
            following = {'state': 'found', 'reference': next_reference}
            break
    return dict(reference=reference, sent_at=message.sent_at, literal_key=hit['literal_key'], next=following)


def read_conversation_subjects(resources, policy, request, *, cancellation_check):
    # Six fresh snapshots and up to 300 bounded source neighborhoods share one budget.
    budget = QuestionBudget(QuestionLimits(max_records=CONVERSATION_SUBJECTS_RECORD_LIMIT,
                                           wall_clock_ms=CONVERSATION_SUBJECTS_WALL_CLOCK_MS),
                            monotonic=monotonic, cancellation_check=cancellation_check)
    fan = None
    publication = None
    epoch = resources.evidence.binding_epoch()

    def selected_participant(db, account):
        row = db.execute('SELECT platform_user_id FROM account_chats '
                         'WHERE creator_account_id=? AND chat_id=? AND is_deleted=0',
                         (account, request.conversation_id)).fetchone()
        if row is not None and row[0] and row[0].strip() and row[0] != account:
            return participant_ref(account, row[0])
        return None

    def prepare(db, account):
        nonlocal fan
        fan = selected_participant(db, account)

    def saved_fan(db, account, chat):
        return db.execute('SELECT speaker_ref FROM nlp_report_sources INDEXED BY nlp_report_sources_conversation '
                          'WHERE account_ref=? AND conversation_id=? AND participant=1 LIMIT 1', (account, chat)).fetchone()

    def chats(canonical, db, account, state, safety):
        """The subjects and counts of a fan cover all conversations with this fan, also a removed one until its rows go."""
        if fan is None:
            return {request.conversation_id}
        current = canonical.execute(
            'SELECT b.chat_id FROM account_chats a JOIN account_chats b USING(creator_account_id,platform_user_id) '
            'WHERE a.creator_account_id=? AND a.chat_id=? AND b.is_deleted=0', (account, request.conversation_id))
        # A conversation that left the fan after the report raised the safety revision and has a change record since then.
        changed = () if safety == state['applied_safety_revision'] else canonical.execute(
            "SELECT DISTINCT scope_key FROM canonical_change_record WHERE creator_account_id=? "
            "AND pending_from IS NULL AND revision>? AND scope='conversation'", (account, state['source_revision']))
        return {request.conversation_id, *(chat for chat, in current),
                *(chat for chat, in changed if (saved_fan(db, state['account_ref'], chat) or [None])[0] == fan)}

    def seen(db, state, order):
        rows = [db.execute('SELECT sent_at FROM nlp_report_sources INDEXED BY nlp_report_sources_conversation '
                           'WHERE account_ref=? AND conversation_id=? AND speaker_ref=? AND participant=1 '
                           f'ORDER BY sent_at {order} LIMIT 1', (state['account_ref'], chat, fan)).fetchone()
                for chat in state['chats']]
        return [row[0] for row in rows if row]

    def query(db, state, selected):
        nonlocal publication
        publication = db
        account = state['account_ref']
        unavailable, normalization = _literal_status(db, account, selected)
        if request.expected_normalization_sha256 not in (None, normalization):
            raise _invalid_cursor()

        # A page belongs to its conversation and to the saved rows, also after a removal took other rows away.
        def page(*selection):
            return sha256(repr((request.conversation_id, report_cut(state), *selection)).encode()).hexdigest()

        def earlier_cursor(db, account, subject, hits):
            last = (hits[-1]['sent_at'], hits[-1]['message_id']) if hits else None
            if last is None or next(_mentions(db, account, fan, subject, last), None) is None:
                return None
            return _cursor([page(subject), last[0].hex(), last[1]])

        key, cursor = page(), None
        if request.subject_id is not None:
            cursor = _time_position(request.row_cursor, page(request.subject_id), str)
        elif request.row_cursor is not None:
            cursor = _subject_position(request.row_cursor, key)
        if unavailable is None:
            if fan is None:
                unavailable = 'participant_unavailable'
            elif db.execute('SELECT 1 FROM nlp_report_sources INDEXED BY nlp_report_sources_conversation '
                            'WHERE account_ref=? AND conversation_id=? LIMIT 1',
                            (account, request.conversation_id)).fetchone() is None:
                unavailable = 'no_saved_sources'
            else:
                saved = saved_fan(db, account, request.conversation_id)
                if saved is None:
                    unavailable = 'assessment_incomplete'
                elif saved[0] != fan:
                    raise ReportReadUnavailable('report_selection_changed', maintain=True)
        rows, boundary, most = [], None, None
        reading = dict(complete=False, unread=0, messages=None, paused=selected.mode == 'paused') if cursor is None else None
        if unavailable is None:
            if reading:
                reading.update(_reading(db, account, fan, state))
            most = _most_raised(db, account, fan)
            if request.subject_id is None:
                rows, boundary = _read_subjects(db, account, fan, cursor, request.row_limit)
            else:
                row = db.execute('SELECT subject_id,last_seen,occurrences,messages FROM nlp_subject_senders '
                                 'WHERE subject_id=? AND speaker_ref=? AND account_ref=?',
                                 (request.subject_id, fan, account)).fetchone()
                hits = list(_mentions(db, account, fan, request.subject_id, cursor))
                rows = [(row, hits)] if row is not None and hits else []
            if cursor is None and not rows:
                unavailable = _unread_reason(db, account, fan, state)
        if cursor is not None and (unavailable or request.subject_id is not None and not rows):
            raise _invalid_cursor()
        subjects = [(row, hits, _first_seen(db, account, fan, row['subject_id']),
                     earlier_cursor(db, account, row['subject_id'], hits)) for row, hits in rows]

        effective = AnalyticsWindow(scope=WindowScope.EFFECTIVE)
        expires, through, next_cursor = None, None, None
        if unavailable is None:
            effective = AnalyticsWindow(scope=WindowScope.EFFECTIVE, start=_instant(min(seen(db, state, 'ASC'))),
                                        end=_instant(max(seen(db, state, 'DESC'))))
            through = _latest_admitted(db, account, budget)
            if state['earliest_expiry'] is not None:
                expires = _instant(state['earliest_expiry'])
            if boundary is not None:
                next_cursor = _cursor([key, boundary[0].hex(), boundary[1]])
        return (dict(publication=_publication(state), normalization_sha256=None if unavailable else normalization,
                     effective_window=effective, expires_at=expires,
                     availability='unavailable' if unavailable else 'available', unavailable_reason=unavailable,
                     conversations=sorted(state['chats']), reading=reading, most_raised=most),
                subjects, next_cursor, through)

    def verify(db, account, state, result):
        if selected_participant(db, account) != fan:
            raise ReportReadUnavailable('report_selection_changed', maintain=True)
        page, subjects, cursor, admitted = result
        now = resources.report_clock()
        through = max(now, admitted) if admitted is not None else now
        advanced = db.execute("SELECT canonical_revision FROM account_heads WHERE creator_account_id=?",
                              (account,)).fetchone()[0] != state['source_revision']
        bindings, items = [], []
        for row, hits, first, earlier in subjects:
            if not hits or request.subject_id is None and row['last_seen'] != hits[0]['sent_at']:
                raise ReportReadUnavailable('report_invalid', maintain=True)
            mentions = [_mention(db, resources.source, account, fan, state, hit, now, budget, bindings,
                                 through=through, report=publication, advanced=advanced) for hit in hits]
            items.append(dict(subject_id=row['subject_id'], label=mentions[0]['literal_key'],
                              occurrences=row['occurrences'], messages=row['messages'],
                              first_seen=_instant(first), last_seen=_instant(row['last_seen']),
                              mentions=mentions, earlier=earlier))
        report = ConversationSubjectsReport(
            **page, row_page=dict(items=items, next_cursor=cursor, has_more=cursor is not None))
        return report, bindings, report_cut(state)

    report, bindings, cut = read_report(resources, policy, budget, query, prepare=prepare, verify=verify, chats=chats)
    resources.evidence.bind_report(policy, bindings, resources.report_clock(), budget, epoch, source_cut=cut)
    return report
