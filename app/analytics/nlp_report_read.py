"""Rank saved incoming phrases and return bounded pages at a single report cut."""
from base64 import urlsafe_b64decode, urlsafe_b64encode
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone

from app.analytics.canonical_source import read_report_evidence, read_transaction_evidence
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.historical_derivation import historical_retention_cutoff
from app.analytics.errors import InvalidAnalyticsRequest, ProjectionStorageUnavailable, ProjectionUnavailable
from app.analytics.nlp_findings_store import require_erasure_idle
from app.analytics.nlp_report_maintenance import (
    CONTRACT, COVERAGE, ReportMaintenance, ReportMaintenanceRefused, effective_selection, selected_profile, verify_tracking,
)
from app.analytics.opaque_refs import account_ref, conversation_ref
from app.analytics.query_sql import bounded_sql
from app.models.analytics import AnalyticsWindow, WindowScope
from app.models.question_evidence import FindingsPublication, ReportEvidenceReference, SourceSpan
from app.nlp.profiles import AnalysisProfile
from app.persistence import sqlite_api
from app.persistence.database import SQLiteConfigurationError, capacity_values
from app.persistence.nlp_dependencies import DependencyPersistence
from app.security.runtime_policy import authorized_account
from app.security.text_analysis_identity import TextAnalysisIdentityOwner




class ReportReadUnavailable(ProjectionUnavailable):
    def __init__(self, reason, *, maintain=False):
        self.maintain = maintain
        super().__init__(availability='building' if maintain else 'unavailable', reason_code=reason)
        self.code = reason


@dataclass(frozen=True, slots=True)
class CanonicalReport:
    pair: tuple
    selection: tuple
    scope: tuple | None
    mode: str | None
    profile: AnalysisProfile | None
    presentation: bytes | None
    recovery: dict | None
    change: int
    safety: int
    acknowledged: int
    report_store: str | None
    revision: int

    def fence(self):
        return self.pair, self.selection, self.scope, self.mode, self.report_store


def _canonical(db, account, profiles):
    verify_tracking(db, None)
    capacity_values(db, 'canonical_capacity')
    pair = ReportMaintenance._pair(db)
    heads = db.execute('SELECT change_revision,safety_revision,findings_applied_revision,findings_store_id,canonical_revision '
                       'FROM analytics_change_heads LEFT JOIN account_heads USING(creator_account_id) '
                       'WHERE creator_account_id=?', (account,)).fetchone()
    if heads is None:
        raise ReportReadUnavailable('report_waiting_for_capture')
    selection, row = effective_selection(db, account, pair.installation, capsule=True)
    profile, scope, _, recovery = selected_profile(db, account, selection, row, profiles)
    mode = presentation = None
    if profile is not None:
        mode = 'enabled' if row['mode'] == 'enabled' else 'paused'
        if recovery is None:
            presentation = row['selection_binding']
    return CanonicalReport(pair, selection, scope, mode, profile, presentation, recovery, *heads)


def _authority(authentication, db, policy, now):
    if not authentication.runtime_policy_is_current_in(db, policy, now=now):
        raise ReportReadUnavailable('report_policy_changed')
    identity = TextAnalysisIdentityOwner(authentication).capture_read_in(db, policy, require_installed_key=False)
    dependency = DependencyPersistence._authority(db)
    if (dependency['schema'] != 'nlp-dependency-authority.v1' or type(dependency['epoch']) is not int
            or dependency['epoch'] < 0 or type(dependency['withdrawals']) is not list):
        raise ReportReadUnavailable('report_policy_unavailable')
    store = db.execute('SELECT store_id FROM auth_store_identity WHERE singleton=1').fetchone()
    pair = db.execute('SELECT canonical_store_id,incarnation,installation_id,auth_store_id,valid '
                      'FROM authoritative_pair WHERE singleton=1').fetchone()
    if store is None or (pair is not None and (pair['valid'] != 1 or pair['auth_store_id'] != store[0])):
        raise ReportReadUnavailable('report_authority_pair_changed')
    return identity, store[0], tuple(pair)[:4] if pair else None, dependency


def _check_scope(authority, canonical):
    identity, _, pair, dependency = authority
    if (canonical.pair.auth_store_id is not None or pair is not None) and canonical.pair != pair:
        raise ReportReadUnavailable('report_policy_scope_changed')
    if ((canonical.selection[4] is not None and canonical.selection[4] != identity.installation_id)
            or (canonical.scope is not None and canonical.scope !=
                (identity.creator_account_id, identity.installation_id, identity.organization_id))
            or canonical.selection[3] in dependency['withdrawals']):
        raise ReportReadUnavailable('report_policy_scope_changed')


def _report_database(resources, account, budget):
    projections = resources.pipeline.projections
    lifecycle = getattr(projections, 'lifecycle_store', None)
    if lifecycle is None:
        return projections.question_connection_database(account, budget)
    with lifecycle(budget=budget) as store:
        if store is None:
            raise ReportReadUnavailable('report_store_unavailable', maintain=True)
        return store.database


@contextmanager
def _report_snapshot(resources, account, budget):
    projections = resources.pipeline.projections
    snapshot = getattr(projections, 'report_read_snapshot', None)
    if callable(snapshot):
        with snapshot() as db, bounded_sql(db, budget):
            yield db
        return
    database = _report_database(resources, account, budget)
    with database.read_snapshot() as db, bounded_sql(db, budget):
        yield db
    if database is not _report_database(resources, account, budget):
        raise ReportReadUnavailable('report_store_changed', maintain=True)


def report_cut(state):
    """Identify the saved rows. A new report changes it. A retraction keeps it and only takes rows away."""
    return state['source_revision'], state['applied_change_revision'], state['cut_at']


def _earliest_expiry(db, state):
    """Return the earliest expiry in the conversations of a scoped read."""
    # A result of an enrollment belongs to one message, so the oldest message expires first. Others can expire sooner.
    order = 'sent_at' if state['enrollment_id'] else 'valid_until'
    rows = [db.execute('SELECT valid_until FROM nlp_report_sources INDEXED BY nlp_report_sources_conversation '
                       f'WHERE account_ref=? AND conversation_id=? ORDER BY {order} LIMIT 1',
                       (state['account_ref'], chat)).fetchone() for chat in state['chats']]
    return min((row[0] for row in rows if row), default=None)


def _report_state(db, ref, canonical, now, *, chats=None):
    try:
        require_erasure_idle(db, ref, scoped=chats is not None)
    except ValueError:
        raise ReportReadUnavailable('report_erasure_pending') from None
    capacity_values(db, 'analytics_capacity')
    store = db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()
    row = db.execute('SELECT * FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
    if row is None or store is None or row['contract'] != CONTRACT:
        raise ReportReadUnavailable('report_waiting_for_capture', maintain=True)
    state = dict(row)
    if (state['selection_version'], state['selection_state'], state['enrollment_id'],
            state['profile_sha256'], state['selection_installation_id']) != canonical.selection:
        raise ReportReadUnavailable('report_selection_changed', maintain=True)
    if ((state['canonical_store_id'], state['pair_incarnation']) != canonical.pair[:2]
            or store[0] != canonical.report_store or state['applied_change_revision'] < canonical.acknowledged
            or (state['applied_safety_revision'] != canonical.safety
                and (not state.get('source_cut') or state['source_revision'] == canonical.revision))
            or not state['complete']):
        raise ReportReadUnavailable('report_waiting_for_capture', maintain=True)
    if chats is not None:
        state['chats'] = chats(state)
        state['earliest_expiry'] = _earliest_expiry(db, state)
    if state['earliest_expiry'] is not None and state['earliest_expiry'] <= now.timestamp():
        raise ReportReadUnavailable('report_expired', maintain=True)
    if state['cut_at'] > now.timestamp() or state['applied_change_revision'] > canonical.change:
        raise ReportReadUnavailable('report_cut_ahead')
    if (state['availability'] == 'available') != (canonical.profile is not None):
        raise ReportReadUnavailable('report_selection_changed', maintain=True)
    return state


def progress_publication(canonical_db, db, account, now):
    """Offer a pin only when the report and its acknowledgement have caught up with this scan."""
    canonical = _canonical(canonical_db, account, {})
    pin = None
    if canonical.change == canonical.acknowledged and canonical.profile is not None:
        try:
            state = _report_state(db, account_ref(account), canonical, now)
        except ReportReadUnavailable:
            pass
        else:
            if state['scan_complete']:
                pin = state['publication_id']
    return canonical.pair, canonical.selection, pin


_acceptance = ContextVar('report_acceptance', default=None)


@contextmanager
def check_response_expiry():
    """Carry response checks through the worker and serialization."""
    checks = []
    token = _acceptance.set(checks)
    try:
        yield
        for check in checks:
            check()
    finally:
        _acceptance.reset(token)


def _accept(resources, deadline, *, evidence):
    if deadline is None:
        return

    def check():
        if resources.report_clock().timestamp() >= deadline:
            if evidence:
                raise EvidenceUnavailable()
            raise ReportReadUnavailable('report_expired', maintain=True)

    check()
    checks = _acceptance.get()
    if checks is not None:
        # Context can add another expiry after the report read.
        checks.insert(0, check)


def _check_removals(db, canonical, account, state, conversation, budget, *, opening, exact_evidence):
    from app.analytics.query_canonical import LIVE_MESSAGE
    from app.analytics.query_facts import imported_history_kind
    from app.analytics.source_tokens import check_published_cut

    def present(c, chat, ref):
        rows = db.execute("SELECT message_id FROM nlp_report_sources WHERE account_ref=? AND conversation_id=?",
                          (state["account_ref"], chat))
        for (message,) in rows:
            budget.consume()
            live = c.execute("""SELECT m.event_kind_json FROM account_messages m JOIN account_chats c USING(creator_account_id,chat_id)
                    WHERE m.creator_account_id=? AND m.chat_id=? AND m.message_id=?
                    AND c.is_deleted=0 AND m.is_deleted=0""" + LIVE_MESSAGE, (account, chat, message)).fetchone()
            if live is None or imported_history_kind(live[0], chat) == 'system':
                return False
        return True

    try:
        if state.get("source_cut"):
            cut = json.loads(state["source_cut"])
            changed = check_published_cut(canonical, account, state["source_revision"], cut,
                                          conversation=conversation, budget=budget, membership=present,
                                          exact_evidence=exact_evidence)
            if conversation and changed:
                state['restrict_navigation'] = True
        else:
            safety = canonical.execute("SELECT safety_revision FROM analytics_change_heads WHERE creator_account_id=?",
                                       (account,)).fetchone()
            if not safety or state["applied_safety_revision"] != safety[0]:
                raise ProjectionUnavailable()
    except ProjectionUnavailable:
        reason = "report_waiting_for_capture" if opening else "report_canonical_changed"
        raise ReportReadUnavailable(reason, maintain=True) from None


def read_report(resources, policy, budget, query, *, prepare=None, verify=None, evidence_reference=None,
                conversation=None, chats=None):
    """Bracket one report cut with fresh account and authority observations.

    Appends can coexist with the selected publication until it retires.

    `chats` selects the conversations that a scoped read covers. Only their removals and their expiry
    refuse it, so it also works while the messages of other conversations are being erased. A removal is
    committed before its messages are erased, so the last check for removals comes after the last look at the report.
    """
    from app.analytics.licensed_pipeline import _auth_store
    from app.core.config import settings

    account = authorized_account(policy, None)
    ref = account_ref(account)
    profiles = {}
    canonical = resources.source.history.database
    checks = _acceptance.get()
    check_registration = None
    if evidence_reference is not None and checks is not None:
        check_registration = resources.evidence.report_registration_check(evidence_reference)
    try:
        budget.check()
        authentication = _auth_store(str(settings.auth_database_path.resolve()))
        with authentication.database.read_snapshot() as auth, bounded_sql(auth, budget):
            authority = _authority(authentication, auth, policy, resources.report_clock())
        with _report_snapshot(resources, account, budget) as db:
            with canonical.read_snapshot() as c, bounded_sql(c, budget):
                before = _canonical(c, account, profiles)
                _check_scope(authority, before)
                if prepare is not None:
                    prepare(c, account)
                state = _report_state(db, ref, before, resources.report_clock(),
                                      chats=chats and (lambda state: chats(c, db, account, state, before.safety)))
                if chats is not None:
                    conversation = {conversation_ref(account, chat) for chat in state['chats']}
                _check_removals(db, c, account, state, conversation, budget, opening=True,
                                exact_evidence=evidence_reference is not None)
            result = query(db, state, before)
            with (_report_snapshot(resources, account, budget) as closing,
                  canonical.read_snapshot() as c, bounded_sql(c, budget)):
                current = closing.execute("""SELECT r.* FROM nlp_report_state r, projection_store_identity
                        WHERE account_ref=? AND complete=1 AND singleton=1 AND store_id=?""",
                                          (ref, before.report_store)).fetchone()
                after = _canonical(c, account, profiles)
                if before.fence() != after.fence() or state['applied_change_revision'] > after.change:
                    raise ReportReadUnavailable('report_canonical_changed', maintain=True)
                _check_removals(db, c, account, state, conversation, budget, opening=False,
                                exact_evidence=evidence_reference is not None)
                if verify is not None:
                    result = verify(c, account, state, result)
                require_erasure_idle(closing, ref, scoped=chats is not None)
                if current is None or (current['publication_id'] != state['publication_id'] if chats is None else
                                       report_cut(current) != report_cut(state)):
                    _accept(resources, state['earliest_expiry'], evidence=evidence_reference is not None)
                    if evidence_reference is not None:
                        raise EvidenceUnavailable()
                    raise ReportReadUnavailable('report_publication_changed')
        with authentication.database.read_snapshot() as auth, bounded_sql(auth, budget):
            current = _authority(authentication, auth, policy, resources.report_clock())
            _check_scope(current, after)
            if current != authority:
                raise ReportReadUnavailable('report_policy_changed')
    except (sqlite_api.Error, SQLiteConfigurationError, ProjectionStorageUnavailable,
            ReportMaintenanceRefused, KeyError, TypeError, ValueError):
        raise ReportReadUnavailable('report_read_unavailable') from None
    budget.check()  # Closing the last authority snapshot is part of the read.
    if check_registration is not None:
        def check_invalidation():
            try:
                with canonical.read_snapshot(existing_only=True) as c:
                    c.execute('PRAGMA busy_timeout=0')
                    live = c.execute(
                        'SELECT safety_revision FROM analytics_change_heads WHERE creator_account_id=?', (account,)
                    ).fetchone()
            except (sqlite_api.Error, SQLiteConfigurationError):
                raise EvidenceUnavailable() from None
            if live is None or live[0] != after.safety:
                raise EvidenceUnavailable()
            check_registration()

        checks.append(check_invalidation)
    _accept(resources, state['earliest_expiry'], evidence=evidence_reference is not None)
    return result


def read_page(resources, policy, request, budget, query, present):
    """Check only the displayed locations, in bounded batches on the closing snapshot."""
    epoch = resources.evidence.binding_epoch()
    report = None

    def pinned(db, state, selected):
        nonlocal report
        report = db
        if request.expected_publication_id != state['publication_id']:
            raise ReportReadUnavailable('report_publication_changed')
        return query(db, state, selected)

    def verify(c, account, state, page):
        if state.get('restrict_navigation') and 'conversation_page' in page:
            from app.analytics.nlp_read_projection import _conversations
            page['conversation_page'] = _conversations(report, state['account_ref'], request, all_conversations=False)
        hits = page.pop('evidence')
        spellings = state.pop('spellings', [])
        checked = [*hits, *spellings]
        locations = [EvidenceLocation(conversation_id=h['conversation_id'], message_id=h['message_id']) for h in checked]
        live = {}
        for start in range(0, len(locations), 64):
            live.update(read_report_evidence(c, account, locations[start:start + 64], budget))
        bindings = []
        for index, (hit, loc) in enumerate(zip(checked, locations, strict=True)):
            budget.check()
            current = live.get((loc.conversation_id, loc.message_id))
            if current is None or ('recurring_subject' in hit.keys() and not current[1]):
                raise ReportReadUnavailable('report_evidence_changed', maintain=True)
            message = current[0]
            span = (None if hit['span_start'] == hit['span_end'] == -1 else
                    SourceSpan(start=hit['span_start'], end=hit['span_end']))
            original = message.reference(span)
            if ((span is not None and span.end > len(message.text)) or original.message_ref != hit['source_ref']
                    or original.source_version_digest != 'sha256:' + hit['source_version']):
                raise ReportReadUnavailable('report_evidence_changed', maintain=True)
            if index >= len(hits):
                from app.nlp.normalization import normalize_literal_key
                if span is None or normalize_literal_key(message.text[span.start:span.end]) != hit['literal_key']:
                    raise ReportReadUnavailable('report_evidence_changed', maintain=True)
                continue
            reference = ReportEvidenceReference(**original.model_dump(exclude={'source_revision'}),
                source_revision=state['source_revision'], report_publication=state['publication_id'])
            bindings.append((reference, loc, _instant(hit['valid_until'])))
        return page, hits, bindings, report_cut(state)

    page, hits, bindings, cut = read_report(resources, policy, budget, pinned, verify=verify,
        conversation=getattr(request, "conversation_ref", None))
    try:
        response = present(page, hits, [ref for ref, _, _ in bindings])
    except (ValueError, KeyError, TypeError):
        raise ReportReadUnavailable('report_invalid') from None
    resources.evidence.bind_report(policy, bindings, resources.report_clock(), budget, epoch, source_cut=cut)
    return response


def resolve_report(resources, policy, reference, *, cancellation_check):
    def exact(ref, entry, budget):
        location = entry.location

        def pinned(db, state, selected):
            if entry.source_cut != report_cut(state) or state['availability'] != 'available':
                raise EvidenceUnavailable()

        def verify(c, account, state, _):
            message = read_transaction_evidence(c, account, location, budget, exclude_system=True)
            now = resources.report_clock()
            if (message is None or (ref.span is not None and ref.span.end > len(message.text))
                    or ref.sent_at <= historical_retention_cutoff(now)):
                raise EvidenceUnavailable()
            expected = message.reference(ref.span).model_copy(update={'source_revision': ref.source_revision})
            if expected.model_dump() != ref.model_dump(exclude={'report_publication'}):
                raise EvidenceUnavailable()
            return message

        return read_report(resources, policy, budget, pinned, verify=verify, evidence_reference=ref,
                           chats=lambda *_: {location.conversation_id})

    return resources.evidence.resolve(policy, reference, report_read=exact, cancellation_check=cancellation_check)


def _publication(state):
    profile = state['profile_sha256']
    return FindingsPublication(account_ref=state['account_ref'], publication_id=state['publication_id'],
        publication_revision=state['publication_revision'], source_revision=state['source_revision'],
        profile_sha256='sha256:' + profile if profile else None, cut_at=_instant(state['cut_at']))


def readiness(db, state, selected):
    from app.analytics.nlp_read_projection import report_readiness_coverage
    from app.models.insights import FindingsReadiness

    coverage = {}
    if selected.profile is not None:
        coverage = report_readiness_coverage(db, state['account_ref'], selected.profile, bool(state['scan_complete']))
    return FindingsReadiness(publication=_publication(state), availability=state['availability'],
                             processing_mode=selected.mode, coverage=tuple(coverage.values()),
                             unavailable_reason=None if selected.profile is not None else 'not_prepared')



_RANKING = 'SELECT id,senders,messages,occurrences,key FROM nlp_subjects WHERE account_ref=? AND senders>=2'
_EVIDENCE = (
    'SELECT 1 AS recurring_subject,f.subject_id,f.sent_at,f.message_id,f.span_start,f.span_end,f.literal_key,s.source_ref,'
    's.conversation_id,s.coverage AS assessment,s.source_version,s.valid_until '
    'FROM nlp_report_findings f INDEXED BY nlp_report_subject_evidence CROSS JOIN nlp_report_sources s USING(account_ref,message_id) '
    'WHERE f.account_ref=? AND f.subject_id=? AND f.participant=1 AND f.subject_id IS NOT NULL'
)


def _invalid_cursor():
    return InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The selected page is unavailable.')


def _cursor(values):
    return urlsafe_b64encode(json.dumps(values, separators=(',', ':')).encode()).decode().rstrip('=')


def _position(token, pattern):
    try:
        values = json.loads(urlsafe_b64decode(token + '=' * (-len(token) % 4)))
        if (type(values) is not list or len(values) != len(pattern)
                or any(type(value) is not kind for value, kind in zip(values, pattern, strict=True))
                or _cursor(values) != token):
            raise ValueError
        return values
    except (ValueError, TypeError, RecursionError):
        raise _invalid_cursor() from None


def _seek(db, query, params, fields, after, limit):
    order = ','.join(field + (' DESC' if descending else '') for field, descending in fields)
    if after is None:
        yield from db.execute(f'{query} ORDER BY {order} LIMIT ?', (*params, limit))
        return

    # Seek the remaining part of each tie group before crossing its leading key.
    for index in reversed(range(len(fields))):
        field, descending = fields[index]
        equal = ''.join(f' AND {prefix}=?' for prefix, _ in fields[:index])
        comparison = '<' if descending else '>'
        sql = f'{query}{equal} AND {field}{comparison}? ORDER BY {order} LIMIT ?'
        for row in db.execute(sql, (*params, *after[:index + 1], limit)):
            yield row
            limit -= 1
        if limit == 0:
            return


def _ranked_subject(db, account, identifier):
    if not 1 <= identifier <= 9_007_199_254_740_991:
        raise _invalid_cursor()
    row = db.execute(_RANKING + ' AND id=?', (account, identifier)).fetchone()
    if row is None:
        raise _invalid_cursor()
    return row


def _ranked(db, account, after, limit):
    fields = (('senders', True), ('messages', True), ('key', False))
    position = tuple(after[column] for column, _ in fields) if after is not None else None
    return _seek(db, _RANKING.replace('FROM nlp_subjects', 'FROM nlp_subjects INDEXED BY nlp_subject_ranking'), (account,), fields, position, limit)


def _evidence(db, account, subject, position, limit):
    fields = (('f.sent_at', True), ('f.message_id', False), ('f.span_start', False), ('f.span_end', False))
    for _ in range(limit):
        hit = next(_seek(db, _EVIDENCE, (account, subject), fields, position, 1), None)
        if hit is None:
            return
        yield hit
        position = (hit['sent_at'], hit['message_id'], hit['span_start'], hit['span_end'])


def _display_spelling(db, account, subject, spellings):
    hit = next(_evidence(db, account, subject, None, 1), None)
    if hit is None:
        raise ReportReadUnavailable('report_evidence_changed', maintain=True)
    if spellings is not None:
        spellings.append(hit)
    return hit['literal_key']


def _evidence_position(db, account, token, selected):
    if token is None:
        return selected, None
    subject, source, start, end = _position(token, (int, str, int, int))
    cursor_subject = _ranked_subject(db, account, subject)
    if selected is not None and selected['id'] != subject:
        raise _invalid_cursor()
    location = db.execute('SELECT sent_at,message_id FROM nlp_report_sources INDEXED BY nlp_report_source_ref '
                          'WHERE account_ref=? AND source_ref=?', (account, source)).fetchone()
    if location is None or not 0 <= start < end <= 131_072:
        raise _invalid_cursor()
    position = (*location, start, end)
    if db.execute(
        'SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_subject_evidence '
        'WHERE account_ref=? AND subject_id=? AND participant=1 AND subject_id IS NOT NULL '
        'AND sent_at=? AND message_id=? AND span_start=? AND span_end=? LIMIT 1', (account, subject, *position)
    ).fetchone() is None:
        raise _invalid_cursor()
    return cursor_subject, position


def _evidence_hits(db, account, selected, subject, position, limit):
    if subject is not None:
        for hit in _evidence(db, account, subject['id'], position, limit):
            yield hit
            limit -= 1
    if selected is None and limit:
        for ranked in _ranked(db, account, subject, limit):
            for hit in _evidence(db, account, ranked['id'], None, limit):
                yield hit
                limit -= 1
            if limit == 0:
                return


def _cursor_page(items, total, limit, cursor, next_cursor):
    return dict(items=items, total=total, limit=limit, cursor=cursor, next_cursor=next_cursor,
                has_more=next_cursor is not None)


def _read_pages(db, account, request, *, spellings=None):
    total = db.execute('SELECT recurring,occurrences FROM nlp_subject_totals WHERE account_ref=?', (account,)).fetchone()
    recurring, occurrences = total if total is not None else (0, 0)
    after = None
    if request.row_cursor is not None:
        identifier, = _position(request.row_cursor, (int,))
        after = _ranked_subject(db, account, identifier)
    ranked = list(_ranked(db, account, after, request.row_limit + 1))
    rows = [dict(subject_id=r['id'], literal_key=_display_spelling(db, account, r['id'], spellings),
                 supporting_senders=r['senders'], supporting_messages=r['messages'], occurrences=r['occurrences'])
            for r in ranked[:request.row_limit]]
    rank_cursor = _cursor([rows[-1]['subject_id']]) if len(ranked) > request.row_limit else None

    selected = None if request.subject_id is None else _ranked_subject(db, account, request.subject_id)
    subject, position = _evidence_position(db, account, request.evidence_cursor, selected)
    hits = list(_evidence_hits(db, account, selected, subject, position, request.evidence_limit + 1))
    evidence_cursor = None
    if len(hits) > request.evidence_limit:
        hits.pop()
        last = hits[-1]
        evidence_cursor = _cursor([last['subject_id'], last['source_ref'], last['span_start'], last['span_end']])
    if selected is not None:
        occurrences = selected['occurrences']
    return (_cursor_page(rows, recurring, request.row_limit, request.row_cursor, rank_cursor),
            _cursor_page(hits, occurrences, request.evidence_limit, request.evidence_cursor, evidence_cursor))


def _coverage(db, account, state):
    counts = dict.fromkeys((f'{name}_messages' for name in COVERAGE), 0)
    unrepresentable = 0
    for kind, messages, skipped in db.execute(
        'SELECT coverage,messages,unrepresentable FROM nlp_report_fan_coverage WHERE account_ref=?', (account,)
    ):
        counts[f'{kind}_messages'] = messages
        unrepresentable += skipped
    counts.update(eligible_messages=sum(counts.values()), unrepresentable_occurrences=unrepresentable,
                  scan_complete=bool(state['scan_complete']))
    return counts, AnalyticsWindow(scope=WindowScope.EFFECTIVE, start=_fan_time(db, account, newest=False), end=_fan_time(db, account))


def _fan_time(db, account, *, newest=True):
    order = 'DESC' if newest else 'ASC'
    row = db.execute('SELECT sent_at FROM nlp_report_sources INDEXED BY nlp_report_fan_time '
                     f'WHERE account_ref=? AND participant=1 ORDER BY sent_at {order} LIMIT 1', (account,)).fetchone()
    return _instant(row[0]) if row else None


def _latest_admitted(db, account_ref, budget):
    budget.consume()
    row = db.execute('SELECT sent_at FROM nlp_report_sources INDEXED BY nlp_report_sources_time '
                     'WHERE account_ref=? ORDER BY sent_at DESC LIMIT 1', (account_ref,)).fetchone()
    if row is None:
        raise ReportReadUnavailable('report_evidence_changed', maintain=True)
    return _instant(row[0])


def _instant(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def _page(items, total, offset, limit):
    if offset > total:
        raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The selected page is unavailable.')
    return dict(items=items, total=total, offset=offset, limit=limit, has_more=offset + len(items) < total)
