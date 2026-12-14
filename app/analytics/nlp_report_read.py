"""Rank saved incoming phrases and return bounded pages at a single report cut."""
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
from app.analytics.opaque_refs import account_ref
from app.analytics.query_sql import bounded_sql
from app.models.analytics import AnalyticsWindow, WindowScope
from app.models.question_evidence import FindingsPublication, ReportEvidenceReference, SourceSpan
from app.nlp.profiles import AnalysisProfile
from app.persistence import sqlite_api
from app.persistence.database import SQLiteConfigurationError, capacity_values
from app.persistence.nlp_dependencies import DependencyPersistence
from app.security.runtime_policy import authorized_account
from app.security.text_analysis_identity import TextAnalysisIdentityOwner


MAX_REPORT_LITERALS = 32_768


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

    def fence(self):
        return self.pair, self.selection, self.scope, self.mode, self.safety, self.report_store


def _canonical(db, account, profiles):
    verify_tracking(db, None)
    capacity_values(db, 'canonical_capacity')
    pair = ReportMaintenance._pair(db)
    heads = db.execute('SELECT change_revision,safety_revision,findings_applied_revision,findings_store_id '
                       'FROM analytics_change_heads WHERE creator_account_id=?', (account,)).fetchone()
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


def _report_state(db, ref, canonical, now):
    try:
        require_erasure_idle(db, ref)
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
            or state['applied_safety_revision'] != canonical.safety or not state['complete']):
        raise ReportReadUnavailable('report_waiting_for_capture', maintain=True)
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
    """Carry the deadline through the worker and response serialization."""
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
        checks.append(check)


def read_report(resources, policy, budget, query, *, verify=None, evidence=False, recheck_publication=False):
    """Bracket one report cut with fresh account and authority observations.

    Only safety and selection changes invalidate the captured population. An
    append or a later publication can coexist with the point read here.
    """
    from app.analytics.licensed_pipeline import _auth_store
    from app.core.config import settings

    account = authorized_account(policy, None)
    ref = account_ref(account)
    profiles = {}
    canonical = resources.source.history.database
    try:
        budget.check()
        authentication = _auth_store(str(settings.auth_database_path.resolve()))
        with authentication.database.read_snapshot() as auth, bounded_sql(auth, budget):
            authority = _authority(authentication, auth, policy, resources.report_clock())
            with canonical.read_snapshot() as c, bounded_sql(c, budget):
                before = _canonical(c, account, profiles)
            _check_scope(authority, before)
        database = _report_database(resources, account, budget)
        with database.read_snapshot() as db, bounded_sql(db, budget):
            state = _report_state(db, ref, before, resources.report_clock())
            result = query(db, state, before)
        if database is not _report_database(resources, account, budget):
            raise ReportReadUnavailable('report_store_changed', maintain=True)
        if recheck_publication:
            # Context keeps its stronger second publication check after selecting neighbors.
            with database.read_snapshot() as db, bounded_sql(db, budget):
                if _report_state(db, ref, before, resources.report_clock())['publication_id'] != state['publication_id']:
                    raise EvidenceUnavailable()
        with canonical.read_snapshot() as c, bounded_sql(c, budget):
            after = _canonical(c, account, profiles)
            if before.fence() != after.fence() or state['applied_change_revision'] > after.change:
                raise ReportReadUnavailable('report_canonical_changed', maintain=True)
            if verify is not None:
                result = verify(c, account, state, result)
        with authentication.database.read_snapshot() as auth, bounded_sql(auth, budget):
            current = _authority(authentication, auth, policy, resources.report_clock())
            _check_scope(current, after)
            if current != authority:
                raise ReportReadUnavailable('report_policy_changed')
    except (sqlite_api.Error, SQLiteConfigurationError, ProjectionStorageUnavailable,
            ReportMaintenanceRefused, KeyError, TypeError, ValueError):
        raise ReportReadUnavailable('report_read_unavailable') from None
    budget.check()  # Closing the last authority snapshot is part of the read.
    _accept(resources, state['earliest_expiry'], evidence=evidence)
    return result


def read_page(resources, policy, request, budget, query, present):
    """Check only the displayed locations, in bounded batches on the closing snapshot."""
    epoch = resources.evidence.binding_epoch()

    def pinned(db, state, selected):
        if request.expected_publication_id != state['publication_id']:
            raise ReportReadUnavailable('report_publication_changed')
        return query(db, state, selected)

    def verify(c, account, state, page):
        hits = page.pop('evidence')
        locations = [EvidenceLocation(conversation_id=h['conversation_id'], message_id=h['message_id']) for h in hits]
        live = {}
        for start in range(0, len(locations), 64):
            live.update(read_report_evidence(c, account, locations[start:start + 64], budget))
        bindings = []
        for hit, loc in zip(hits, locations, strict=True):
            budget.check()
            current = live.get((loc.conversation_id, loc.message_id))
            if current is None or ('phrase_id' in hit.keys() and not current[1]):
                raise ReportReadUnavailable('report_evidence_changed', maintain=True)
            message = current[0]
            span = (None if hit['span_start'] == hit['span_end'] == -1 else
                    SourceSpan(start=hit['span_start'], end=hit['span_end']))
            original = message.reference(span)
            if ((span is not None and span.end > len(message.text)) or original.message_ref != hit['source_ref']
                    or original.source_version_digest != 'sha256:' + hit['source_version']):
                raise ReportReadUnavailable('report_evidence_changed', maintain=True)
            reference = ReportEvidenceReference(**original.model_dump(exclude={'source_revision'}),
                source_revision=state['source_revision'], report_publication=state['publication_id'])
            bindings.append((reference, loc, _instant(hit['valid_until'])))
        return page, hits, bindings

    page, hits, bindings = read_report(resources, policy, budget, pinned, verify=verify)
    try:
        response = present(page, hits, [ref for ref, _, _ in bindings])
    except (ValueError, KeyError, TypeError):
        raise ReportReadUnavailable('report_invalid') from None
    resources.evidence.bind_report(policy, bindings, resources.report_clock(), budget, epoch)
    return response


def resolve_report(resources, policy, reference, *, cancellation_check):
    def exact(ref, location, budget):
        def pinned(db, state, selected):
            if (ref.report_publication != state['publication_id'] or ref.source_revision != state['source_revision']
                    or state['availability'] != 'available'):
                raise EvidenceUnavailable()

        def verify(c, account, state, _):
            message = read_transaction_evidence(c, account, location, budget, exclude_system=True)
            now = resources.report_clock()
            if (message is None or (ref.span is not None and ref.span.end > len(message.text))
                    or not historical_retention_cutoff(now) < ref.sent_at <= now):
                raise EvidenceUnavailable()
            expected = message.reference(ref.span).model_copy(update={'source_revision': ref.source_revision})
            if expected.model_dump() != ref.model_dump(exclude={'report_publication'}):
                raise EvidenceUnavailable()
            return message

        return read_report(resources, policy, budget, pinned, verify=verify, evidence=True)

    return resources.evidence.resolve(policy, reference, report_read=exact, cancellation_check=cancellation_check)


def _publication(state):
    profile = state['profile_sha256']
    return FindingsPublication(account_ref=state['account_ref'], publication_id=state['publication_id'],
        publication_revision=state['publication_revision'], source_revision=state['source_revision'],
        profile_sha256='sha256:' + profile if profile else None, cut_at=_instant(state['cut_at']))


def readiness(db, state, selected):
    from app.analytics.nlp_read_projection import report_coverage
    from app.models.insights import FindingsReadiness

    coverage = {}
    if selected.profile is not None:
        window = 's.account_ref=:account', {'account': state['account_ref']}
        coverage, _ = report_coverage(db, window, selected.profile, bool(state['scan_complete']))
    return FindingsReadiness(publication=_publication(state), availability=state['availability'],
                             processing_mode=selected.mode, coverage=tuple(coverage.values()),
                             unavailable_reason=None if selected.profile is not None else 'not_prepared')


# A message span can carry multiple categories. Only qualifying incoming
# participant messages get a phrase ID when the source is validated.
# Start at the phrase index even on fresh stores without planner statistics.
_RANKED = """
WITH occurrences AS (
 SELECT DISTINCT f.phrase_id,f.literal_key,f.message_id,f.span_start,f.span_end,s.speaker_ref
 FROM nlp_report_findings f INDEXED BY nlp_report_phrase
 CROSS JOIN nlp_report_sources s USING(account_ref,message_id)
 WHERE f.account_ref=? AND f.phrase_id IS NOT NULL AND s.participant=1 AND s.sent_at>? AND s.sent_at<=?
), ranked AS (
 SELECT phrase_id,literal_key,count(DISTINCT speaker_ref) AS senders,
        count(DISTINCT message_id) AS messages,count(*) AS occurrences
 FROM occurrences GROUP BY phrase_id,literal_key HAVING senders>=2
)
"""
_ORDER = 'senders DESC,messages DESC,literal_key'


def _require_literal_capacity(db, account):
    over = db.execute(
        'SELECT EXISTS(SELECT 1 FROM nlp_report_findings INDEXED BY nlp_report_phrase '
        'WHERE account_ref=? AND phrase_id IS NOT NULL LIMIT 1 OFFSET ?)', (account, MAX_REPORT_LITERALS)).fetchone()[0]
    if over:
        raise ReportReadUnavailable('report_capacity_exceeded')


def _read_pages(db, window, request):
    ranked = db.execute(_RANKED + f"""
        , page AS (SELECT * FROM ranked ORDER BY {_ORDER} LIMIT ? OFFSET ?)
        SELECT page.*,total FROM (SELECT count(*) AS total FROM ranked)
        LEFT JOIN page ON 1=1 ORDER BY {_ORDER}
        """, (*window, request.row_limit, request.row_offset)).fetchall()
    evidence_filter = 'AND r.phrase_id=?' if request.phrase_id is not None else ''
    evidence_params = (request.phrase_id,) if request.phrase_id is not None else ()
    evidence_order = f'{_ORDER},source_ref,span_start,span_end'
    evidence = db.execute(_RANKED + f"""
        , exact AS MATERIALIZED (
           SELECT r.phrase_id,r.literal_key,r.senders,r.messages,s.source_ref,s.message_id,
                  s.conversation_id,f.span_start,f.span_end,s.coverage AS assessment,s.source_version,s.valid_until
           FROM ranked r CROSS JOIN nlp_report_findings f INDEXED BY nlp_report_phrase
             ON f.account_ref=? AND f.phrase_id=r.phrase_id
           CROSS JOIN nlp_report_sources s ON s.account_ref=f.account_ref AND s.message_id=f.message_id
           WHERE s.participant=1 AND s.sent_at>? AND s.sent_at<=? {evidence_filter}
           GROUP BY r.phrase_id,s.source_ref,f.span_start,f.span_end
        ), page AS (SELECT * FROM exact ORDER BY {evidence_order} LIMIT ? OFFSET ?)
        SELECT page.*,total FROM (SELECT count(*) AS total FROM exact) LEFT JOIN page ON 1=1
        ORDER BY {evidence_order}
        """, (*window, *window, *evidence_params, request.evidence_limit, request.evidence_offset)).fetchall()
    if request.phrase_id is not None and evidence[0]['total'] == 0:
        raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'This phrase is unavailable in this report.')
    rows = [dict(phrase_id=r['phrase_id'], literal_key=r['literal_key'], supporting_senders=r['senders'],
                 supporting_messages=r['messages'], occurrences=r['occurrences']) for r in ranked if r['phrase_id']]
    return rows, ranked[0]['total'], [row for row in evidence if row['phrase_id']], evidence[0]['total']


def _coverage(db, window, state):
    counts = dict.fromkeys((f'{name}_messages' for name in COVERAGE), 0)
    first, last = [], []
    unrepresentable = 0
    for kind, n, low, high, skipped in db.execute(
        'SELECT coverage,count(*),min(sent_at),max(sent_at),sum(unrepresentable) FROM nlp_report_sources '
        'WHERE account_ref=? AND participant=1 AND sent_at>? AND sent_at<=? GROUP BY coverage', window
    ):
        counts[f'{kind}_messages'] = n
        first.append(low)
        last.append(high)
        unrepresentable += skipped
    counts.update(eligible_messages=sum(counts.values()), unrepresentable_occurrences=unrepresentable,
                  scan_complete=bool(state['scan_complete']))
    effective = AnalyticsWindow(scope=WindowScope.EFFECTIVE,
                                start=_instant(min(first)) if first else None,
                                end=_instant(max(last)) if last else None)
    return counts, effective


def _instant(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def _page(items, total, offset, limit):
    if offset > total:
        raise InvalidAnalyticsRequest('analytics_findings_request_invalid', 'The selected page is unavailable.')
    return dict(items=items, total=total, offset=offset, limit=limit, has_more=offset + len(items) < total)
