
"""Read source-backed mentions and subjects from a saved publication."""
from hashlib import sha256
from math import isfinite
from time import monotonic

from app.analytics.canonical_source import (
    UnreadableEvidence, first_creator_evidence_location, read_transaction_evidence,
)
from app.analytics.errors import InvalidAnalyticsRequest
from app.analytics.evidence_contracts import MAX_EVIDENCE_CONTEXT_BYTES, EvidenceLocation, browser_span
from app.analytics.nlp_literal_read import literal_unavailable
from app.analytics.nlp_literals import POLICY
from app.analytics.nlp_report_read import (
    ReportReadUnavailable, _coverage, _cursor, _cursor_page, _fan_time, _instant, _invalid_cursor, _latest_admitted,
    _position, _publication, _ranked_subject, _read_pages, _seek, _subject_rows, read_page, read_report, report_cut,
)
from app.analytics.opaque_refs import participant_ref
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.models.analytics import AnalyticsWindow, WindowScope
from app.models.question_evidence import ReportEvidenceReference, SourceSpan
from app.models.recurring_mentions import ConversationSubjectsReport, RecurringMentionsExport, RecurringMentionsReport
from app.nlp.normalization import normalize_literal_key

CONVERSATION_SUBJECTS_WALL_CLOCK_MS = 12_000
CONVERSATION_SUBJECTS_RECORD_LIMIT = 70_000
NEXT_MESSAGE_LIMIT = 20
MENTIONS_PER_SUBJECT = 3
# Up to this many unread messages, the answer doesn't count the messages of the fan.
UNCOUNTED_MESSAGES = 5

_ROLLUP = (
    'SELECT subject_id,last_seen,occurrences,messages FROM nlp_subject_senders INDEXED BY nlp_subjects_by_sender '
    'WHERE account_ref=? AND speaker_ref=?'
)
_FANS = (
    'SELECT speaker_ref,messages,last_seen FROM nlp_subject_senders WHERE subject_id=? AND account_ref=?'
)
_MENTIONS = (
    'SELECT 1 AS recurring_subject,f.subject_id,f.speaker_ref,f.sent_at,f.message_id,f.span_start,f.span_end,f.literal_key,'
    's.conversation_id,s.source_ref,s.source_version,s.valid_until,s.coverage AS assessment '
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


def _fan_page(db, account, subject, request):
    """Select the latest distinct message per sender, or earlier messages for one sender."""
    limit, cursor, fan = request.evidence_limit, request.evidence_cursor, request.speaker_ref
    if subject is None:
        if cursor is not None:
            raise _invalid_cursor()
        return _cursor_page([], 0, limit, cursor, None)
    identifier, total = subject['id'], subject['senders']
    params = identifier, account

    def sender(key):
        row = db.execute(_FANS + ' AND speaker_ref=?', (*params, key)).fetchone()
        if row is None:
            raise _invalid_cursor()
        return row

    items, boundary = [], None
    if fan is None:
        after = None
        if cursor is not None:
            selected, previous = _position(cursor, (int, str))
            if selected != identifier:
                raise _invalid_cursor()
            after = (sender(previous)['speaker_ref'],)
        for row in _seek(db, _FANS, params, (('speaker_ref', False),), after, limit + 1):
            if len(items) == limit:
                boundary = _cursor([identifier, items[-1]['speaker_ref']])
                break
            hit = next(_mentions(db, account, row['speaker_ref'], identifier), None)
            if hit is None or row['last_seen'] != hit['sent_at']:
                raise ReportReadUnavailable('report_evidence_changed', maintain=True)
            items.append(dict(hit, additional_messages=row['messages'] - 1))
    else:
        total = sender(fan)['messages'] - 1
        if cursor is None:
            latest = next(_mentions(db, account, fan, identifier), None)
            if latest is None:
                raise ReportReadUnavailable('report_evidence_changed', maintain=True)
            position = latest['sent_at'], latest['message_id']
        else:
            selected, speaker, source_ref = _position(cursor, (int, str, str))
            if selected != identifier or speaker != fan:
                raise _invalid_cursor()
            position = db.execute(
                'SELECT s.sent_at,s.message_id FROM nlp_report_sources s INDEXED BY nlp_report_source_ref '
                'CROSS JOIN nlp_report_findings f INDEXED BY nlp_report_subject_fan USING(account_ref,message_id) '
                'WHERE s.account_ref=? AND s.source_ref=? AND f.speaker_ref=? AND f.subject_id=? '
                'AND f.sent_at=s.sent_at AND f.participant=1 AND f.subject_id IS NOT NULL LIMIT 1',
                (account, source_ref, fan, identifier)).fetchone()
            if position is None:
                raise _invalid_cursor()
        for hit in _mentions(db, account, fan, identifier, tuple(position), limit=limit + 1):
            if len(items) == limit:
                boundary = _cursor([identifier, fan, items[-1]['source_ref']])
                break
            items.append(dict(hit, additional_messages=0))
    return _cursor_page(items, total, limit, cursor, boundary)


def _passage(text, span):
    """Keep the original reference in source coordinates and the visible mark in UTF-16."""
    start, end = span.start, span.end
    if end - start > 1024:
        # A normalized key has at most 256 characters. Outside whitespace
        # can make its original span arbitrarily long.
        surface = text[start:end]
        start += len(surface) - len(surface.lstrip())
        end = start + len(surface.strip())
    width = max(512, end - start)
    offset = max(0, min(start - (width - (end - start)) // 2, len(text) - width))
    prefix = '…' if offset else ''
    suffix = '…' if offset + width < len(text) else ''
    passage = prefix + text[offset:offset + width] + suffix
    visible = SourceSpan(start=start - offset + len(prefix), end=end - offset + len(prefix))
    return dict(text=passage, passage_start=offset, browser_span=browser_span(passage, visible))


def read(resources, policy, request, budget):
    display = request.view == 'report'

    def query(db, state, selected):
        publication = _publication(state)
        cut = publication.cut_at
        ref = publication.account_ref
        unavailable, normalization = _literal_status(db, ref, selected)
        if request.expected_normalization_sha256 not in (None, normalization):
            raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'This selection is unavailable.')
        subject_id, previews = request.subject_id, []
        if unavailable:
            newest = _fan_time(db, ref)
            coverage, effective = None, AnalyticsWindow(scope=WindowScope.EFFECTIVE, start=None, end=None)
            rows = _cursor_page([], 0, request.row_limit, request.row_cursor, None)
            evidence = _cursor_page([], 0, request.evidence_limit, request.evidence_cursor, None)
        else:
            coverage, effective = _coverage(db, ref, state)
            newest = effective.end
            if display:
                rows, _ = _subject_rows(db, ref, request, previews)
                if subject_id is None and rows['items']:
                    subject_id = rows['items'][0]['subject_id']
                subject = _ranked_subject(db, ref, subject_id) if subject_id is not None else None
                evidence = _fan_page(db, ref, subject, request)
            else:
                rows, evidence = _read_pages(db, ref, request, spellings=state.setdefault('spellings', []))
        period = AnalyticsWindow(scope=WindowScope.REQUESTED, start=state['retention'].analysis_cutoff(cut),
                                 end=max(cut, newest or cut))
        page = dict(publication=publication, normalization_sha256=normalization, subject_id=subject_id,
                    requested_window=period, effective_window=effective,
                    availability='unavailable' if unavailable else 'available', unavailable_reason=unavailable,
                    coverage=coverage, row_page=rows, evidence=previews + evidence.pop('items'), evidence_page=evidence)
        if display:
            expires = state['earliest_expiry']
            page.update(speaker_ref=request.speaker_ref, expires_at=_instant(expires) if expires is not None else None)
        return page

    def present(page, hits, refs):
        items = []
        for hit, ref in zip(hits, refs, strict=True):
            item = dict(subject_id=hit['subject_id'], literal_key=hit['literal_key'],
                        assessment=hit['assessment'], reference=ref)
            if display:
                name = hit['conversation_title']
                item.update(_passage(hit['text'], ref.span), speaker_ref=hit['speaker_ref'],
                            conversation_title=name if len(name) <= 256 else name[:255] + '…',
                            additional_messages=hit['additional_messages'], stored_version_kept=hit['stored_version_kept'])
            items.append(item)
        if display:
            rows = page['row_page']['items']
            for row, preview in zip(rows, items[:len(rows)], strict=True):
                row['preview'] = preview
            items = items[len(rows):]
        page['evidence_page']['items'] = items
        if not display:
            return RecurringMentionsExport(**page)
        result = RecurringMentionsReport(**page)
        if len(result.model_dump_json().encode('utf-8')) > MAX_EVIDENCE_CONTEXT_BYTES:
            raise ValueError('report_byte_limit')
        return result

    return read_page(resources, policy, request, budget, query, present, messages=display)


def _mentions(db, account, fan, subject, position=None, *, limit=MENTIONS_PER_SUBJECT):
    """One mention from each of the newest messages, or from the ones before the message at the position."""
    for _ in range(limit):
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
        db, account, location, 0, NEXT_MESSAGE_LIMIT, budget, cutoff=state['retention'].analysis_cutoff(now), now=through,
        report=report if advanced else None)
    if anchor != 0 or not 1 <= len(locations) <= NEXT_MESSAGE_LIMIT + 1 or locations[0] != location:
        raise ReportReadUnavailable('report_evidence_changed', maintain=True)
    message = read_transaction_evidence(db, account, location, budget, incoming_participant=True, now=now)
    span = SourceSpan(start=hit['span_start'], end=hit['span_end'])
    if (message is None or message.direction != 'inbound' or participant_ref(account, message.sender_id) != fan
            or span.end > len(message.text) or message.sent_at != _instant(hit['sent_at'])
            or normalize_literal_key(message.text[span.start:span.end]) != hit['literal_key']):
        raise ReportReadUnavailable('report_evidence_changed', maintain=True)
    reference = _reference(message, state, span)
    if reference.message_ref != hit['source_ref'] or reference.source_version_digest != 'sha256:' + hit['source_version']:
        raise ReportReadUnavailable('report_evidence_changed', maintain=True)
    expiry = _instant(hit['valid_until']) if hit['valid_until'] is not None else None
    bindings.append((reference, location, expiry))

    following = {'state': 'not_within' if len(locations) > NEXT_MESSAGE_LIMIT else 'none_yet', 'reference': None}
    next_location = first_creator_evidence_location(db, account, locations[1:], budget)
    if next_location is not None:
        candidate = read_transaction_evidence(db, account, next_location, budget, distinguish_unreadable=True, now=now)
        if candidate is None:
            raise ReportReadUnavailable('report_evidence_changed', maintain=True)
        if isinstance(candidate, UnreadableEvidence):
            following = {'state': 'unreadable', 'reference': None}
        else:
            next_reference = _reference(candidate, state)
            saved = report.execute(
                'SELECT source_version FROM nlp_report_sources WHERE account_ref=? AND message_id=? AND conversation_id=?',
                (state['account_ref'], next_location.message_id, next_location.conversation_id)).fetchone()
            if saved is None or next_reference.source_version_digest != 'sha256:' + saved[0]:
                raise ReportReadUnavailable('report_evidence_changed', maintain=True)
            bindings.append((next_reference, next_location,
                             state['retention'].analysis_due(candidate.sent_at)))
            following = {'state': 'found', 'reference': next_reference}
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
        rows, boundary = [], None
        reading = dict(complete=False, unread=0, messages=None, paused=selected.mode == 'paused') if cursor is None else None
        if unavailable is None:
            if reading:
                reading.update(_reading(db, account, fan, state))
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
                     conversations=sorted(state['chats']), reading=reading),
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
