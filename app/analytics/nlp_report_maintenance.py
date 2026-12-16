"""Report maintenance for saved analysis results.

A run applies the dirty canonical scopes of one account to the report tables: one canonical read
snapshot, bounded derivation, one analytics write transaction and one canonical
acknowledgement. Ordinary work takes no dependency gate, authority reservation, graph lock or publication epoch.
It holds the analytics store lifecycle lease around its analytics reads and writes only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass
from itertools import islice
from typing import NamedTuple
from uuid import uuid4

from app.analytics import nlp_findings_store as storage, nlp_literals
from app.analytics.canonical_source import REPORT_EVIDENCE_RECORD_COST, read_report_evidence
from app.analytics.errors import ProjectionStorageUnavailable
from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.nlp_contribution_sources import ContributionSourceGuard
from app.analytics.nlp_findings_store import FindingsStore, encoded, source_binding
from app.analytics.opaque_refs import account_ref, conversation_ref
from app.analytics.query_execution import QuestionBudget, QuestionLimitExceeded, QuestionLimits
from app.models.knowledge_contributions import SourceMemberSpec
from app.models.text_analysis_jobs import EnrollmentIntent
from app.nlp.normalization import normalize_literal_key, subject_key
from app.nlp.profiles import read_profile
from app.persistence import sqlite_api
from app.persistence.contributions import (
    COMMITTED_SOURCE_FIELDS, COMMITTED_SOURCE_JOINS, MAX_MEMBERS, _load, decode_committed_spec, validate_committed,
)
from app.persistence.database import SQLiteConfigurationError, capacity_values
from app.persistence.text_analysis_jobs import TextAnalysisJobStore
from app.security.text_analysis_policy import decode_run_context

LOGGER = logging.getLogger(__name__)
TRACKING_SHA256 = 'b15a6a006486274374461445bee64bc65b1a20890b5d2e487be42c044c403d32'
CONTRACT = 'nlp-report.findings.v2'
PAGE = 256
READ_PAGE = 64
INCREMENTAL_RECORD_LIMIT = 100_000
RETENTION_SECONDS = PARTICIPANT_ANALYTICS_MAX_DAYS * 86400
COVERAGE = ('complete', 'partial', 'pending', 'failed', 'unsupported', 'uncertain')
MAX_RECOVERY_REFERENCES = 64


class CanonicalIdentity(NamedTuple):
    store_id: str
    incarnation: str
    installation: str | None
    auth_store_id: str | None


class ReportMaintenanceRefused(RuntimeError):
    """The argument is a fixed code. An earlier publication may already be durable."""


def tracking_digest(connection):
    """The digest of every tracking trigger and view, independent of line endings."""
    h = hashlib.sha256(b'analytics-change-tracking.v1\0')
    for name, sql in connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type IN ('trigger','view') "
            "AND name LIKE 'analytics\\_change\\_%' ESCAPE '\\' ORDER BY name"):
        h.update(name.encode('utf-8') + b'\0' + sql.replace('\r\n', '\n').encode('utf-8') + b'\0')
    return h.hexdigest()


def verify_tracking(connection, previous):
    version = connection.execute('PRAGMA schema_version').fetchone()[0]
    if previous is None or previous[0] != version:
        previous = (version, tracking_digest(connection))
    stored = connection.execute('SELECT tracking_sha256 FROM analytics_change_limits WHERE singleton=1').fetchone()
    if previous[1] != TRACKING_SHA256 or stored is None or stored[0] != TRACKING_SHA256:
        raise ReportMaintenanceRefused('report_tracking_changed')
    return previous


def reconstruction_record_limit(*, recovery=False):
    sources = storage.MAX_LOCATORS * (REPORT_EVIDENCE_RECORD_COST + storage.MAX_COMMITTED_CHILDREN_PER_MESSAGE)
    return sources + (3 * MAX_RECOVERY_REFERENCES * MAX_MEMBERS if recovery else 0)


class ReconstructionBudget:
    # Full reconstruction is bounded by the admitted population and cooperatively cancelled.
    def __init__(self, check_cancelled, *, recovery=False):
        self._check_cancelled = check_cancelled
        self._remaining = reconstruction_record_limit(recovery=recovery)

    def check(self):
        self._check_cancelled()

    def consume(self, count=1):
        self.check()
        self._remaining -= count
        if self._remaining < 0:
            raise QuestionLimitExceeded()


@dataclass(frozen=True, slots=True)
class MaintenanceResult:
    outcome: str
    reconstructed: bool = False
    complete: bool = True
    scopes: int = 0
    sources: int = 0
    findings: int = 0
    reason: str | None = None
    acknowledged: int = 0

    @property
    def more(self):
        return self.outcome == 'applied' and not self.complete


@dataclass(slots=True)
class Capture:
    cut: float
    heads: dict
    dirty: list
    complete: bool
    reconstruct: bool
    pair: CanonicalIdentity
    selection: tuple
    scope: tuple | None
    availability: tuple
    retract_messages: set
    retract_conversations: set
    tasks: dict
    participants: set
    live: dict
    children: dict
    budget: QuestionBudget | ReconstructionBudget
    recovery: dict | None
    related: dict
    prepared: tuple[list, list] | None = None


@dataclass(slots=True)
class Child:
    job: dict
    contribution: dict | None
    sources: list

    @classmethod
    def from_row(cls, row):
        contribution = None if row['sealed_id'] is None else {
            'contribution_id': row['sealed_id'], 'manifest': row['manifest'],
            'manifest_sha256': row['manifest_sha256'], 'source_valid_until': row['source_valid_until'],
            'sealing_attempt_fence': row['sealing_attempt_fence'],
            'sealing_job_attempt_id': row['sealing_job_attempt_id'],
        }
        return cls(row, contribution, [])


@dataclass(frozen=True, slots=True)
class InvalidResult:
    reason: str
    scope_revision: int


def effective_selection(connection, account_id, installation, *, capsule=False):
    """Choose the current row before interpreting its state."""
    columns = ',p.profile,s.selection_binding' if capsule else ''
    join = ' LEFT JOIN text_analysis_enrollment_capsules p ON p.enrollment_id=s.enrollment_id' if capsule else ''
    query = ('SELECT s.selection_version,s.state,s.enrollment_id,s.profile_sha256,e.state AS mode,'
             's.installation_id,e.context' + columns + ' FROM findings_selections s '
             'LEFT JOIN text_analysis_enrollments e ON e.enrollment_id=s.enrollment_id' + join +
             ' WHERE s.creator_account_id=? AND s.installation_id=')
    if installation is None:
        query += '(SELECT installation_id FROM analytics_change_selection_order WHERE creator_account_id=? LIMIT 1)'
        params = (account_id, account_id)
    else:
        query += '?'
        params = (account_id, installation)
    row = connection.execute(query, params).fetchone()
    if row is None:
        return (0, 'none', None, None, None), None
    version, owner = row['selection_version'], row['installation_id']
    if row['state'] != 'selected' or (row['enrollment_id'] is not None and row['mode'] not in ('enabled', 'paused', 'retired')):
        return (version, 'removed', None, None, owner), row
    return (version, 'selected', row['enrollment_id'], row['profile_sha256'], owner), row


def selected_profile(c, account_id, selection, row, profiles):
    if selection[1] != 'selected':
        return None, None, 'not_prepared', None
    recovery = None
    if selection[2] is None:
        try:
            recovery = json.loads(row['selection_binding'])
            refs = recovery['references']
            if (type(refs) is not list or not 1 <= len(refs) <= MAX_RECOVERY_REFERENCES
                    or not isinstance(recovery['organization'], str)
                    or any(type(pair) is not list or len(pair) != 2 or not all(isinstance(v, str) for v in pair)
                           for pair in refs) or len(dict(refs)) != len(refs)):
                raise ValueError()
        except (TypeError, KeyError, ValueError):
            raise ReportMaintenanceRefused('report_selection_unavailable') from None
        # A selection can outlive a retired origin. Only its surviving exact pins may supply the profile.
        first = c.execute(
            "SELECT j.profile FROM json_each(?) pin CROSS JOIN knowledge_contributions k "
            "ON k.contribution_id=json_extract(pin.value,'$[0]') AND k.manifest_sha256=json_extract(pin.value,'$[1]') "
            "JOIN knowledge_jobs j ON j.job_id=k.job_id WHERE j.creator_account_id=? AND j.installation_id=? "
            "AND j.state='committed' LIMIT 1", (encoded(refs).decode(), account_id, selection[4])).fetchone()
        if first is None:
            return None, None, 'recovery_origin_missing', recovery
        raw = bytes(first[0])
    else:
        if row['profile'] is None:
            return None, None, 'selection_capsule_missing', None
        raw = bytes(row['profile'])
    key = hashlib.sha256(raw).hexdigest()
    profile = profiles.get(key)
    if profile is None:
        try:
            profile = read_profile(raw)
        except (TypeError, ValueError):
            raise ReportMaintenanceRefused('report_selection_unavailable') from None
        profiles.clear()
        profiles[key] = profile
    if profile.identity_digest() != row['profile_sha256']:
        raise ReportMaintenanceRefused('report_selection_unavailable')
    if recovery is not None:
        return profile, (account_id, selection[4], recovery['organization']), None, recovery
    if row['selection_binding'] is None and any(a.format_id == 'nlp-presentation.v1' for a in profile.artifacts):
        raise ReportMaintenanceRefused('report_selection_unavailable')
    try:
        context = decode_run_context(bytes(row['context']))
    except (TypeError, ValueError):
        raise ReportMaintenanceRefused('report_selection_unavailable') from None
    if (context.creator_account_id, context.installation_id) != (account_id, row['installation_id']):
        raise ReportMaintenanceRefused('report_selection_unavailable')
    return profile, (account_id, row['installation_id'], context.organization_id), None, None

def _scan_complete(connection, ref, queue_revision, pair, selection, store_id):
    position = connection.execute('SELECT initialized,applied_revision,canonical_pair,selection,store_id '
                                  'FROM nlp_queue_positions WHERE account_ref=?', (ref,)).fetchone()
    return int(position is not None and position['initialized'] and position['applied_revision'] == queue_revision
               and position['canonical_pair'] == encoded(pair).decode()
               and position['selection'] == encoded(selection).decode() and position['store_id'] == store_id)


def _chunks(values, size=READ_PAGE):
    values = iter(values)
    while chunk := list(islice(values, size)):
        yield chunk


class Absence(NamedTuple):
    ref: str
    pair: CanonicalIdentity
    stamp: str
    owner: str
    publication: tuple | None
    position: dict | None
    batches: int = 0


class Inventory(NamedTuple):
    phase: str
    after: str = ''
    check: Absence | None = None


class DiscoveryPage(NamedTuple):
    accounts: list[str]
    cursor: Inventory | None


class ReportMaintenance:
    """Apply dirty scopes of one account. The caller never overlaps runs of one account."""

    def __init__(self, canonical, projections, *, clock=time.time, page=PAGE):
        if type(page) is not int or not 1 <= page <= 4096:
            raise ValueError('report_page_invalid')
        self.canonical, self.projections, self.clock, self.page = canonical, projections, clock, page
        self._tracking = None
        self._profiles = {}
        self.cancelled = lambda: False

    def _store(self):
        from app.analytics.sqlite_projection_store import SQLiteAnalyticsProjectionStore
        if isinstance(self.projections, SQLiteAnalyticsProjectionStore):
            return nullcontext(self.projections)
        return self.projections.lifecycle_store()

    def _check_cancelled(self):
        if self.cancelled():
            raise ReportMaintenanceRefused('report_cancelled')

    def run(self, account_id, *, commit_guard=nullcontext):
        ref = account_ref(account_id)
        try:
            try:
                self._check_cancelled()
                store_id, state, erasure = self._report_state(ref)
                capture = self._capture(account_id, store_id, state, erasure)
                if capture is None:
                    return MaintenanceResult('idle')
                sources, findings = self._derive(ref, capture)
            except (sqlite_api.Error, SQLiteConfigurationError, QuestionLimitExceeded):
                return MaintenanceResult('refused', reason='report_capture_unavailable')
            self._check_cancelled()
            # Explicit recovery also pins its initiating authority and source at commit.
            with commit_guard():
                self._apply(ref, capture, sources, findings, store_id, state, erasure)
            # Observe time spent publishing without changing the cut or extending any deadline.
            self.clock()
            for source in sources:
                if source[-2] is not None:
                    LOGGER.warning('report_contribution_invalid %s', source[-2])
            self._check_cancelled()
            if capture.dirty or capture.reconstruct:
                acknowledged = self._acknowledge(account_id, capture, store_id)
            else:
                acknowledged = 0
        except ProjectionStorageUnavailable:
            return MaintenanceResult('refused', reason='report_store_unavailable')
        except ReportMaintenanceRefused as error:
            return MaintenanceResult('refused', reason=error.args[0])
        return MaintenanceResult('applied', capture.reconstruct, capture.complete, len(capture.dirty),
                                 len(sources), len(findings), acknowledged=acknowledged)

    def accounts_with_work(self, cursor=None, limit=None):
        """One scheduler page, or drain the inventory for an explicit inspection."""
        if limit is None:
            accounts = []
            while True:
                page = self.accounts_with_work(cursor, 16)
                accounts.extend(page.accounts)
                if page.cursor is None:
                    return accounts
                cursor = page.cursor
        if not 1 <= limit <= 16:
            raise ValueError('report_inventory_limit')
        self._check_cancelled()
        if cursor is None or cursor.phase == 'heads':
            return self._head_page(cursor.after if cursor else '', limit)
        if cursor.phase == 'derived':
            return self._derived_page(cursor.after, limit)
        return self._absence_page(cursor, limit)

    def _head_page(self, after, limit):
        now = float(self.clock())
        with self.canonical.read_snapshot() as c:
            heads = c.execute('SELECT creator_account_id,dirty_count,findings_store_id,'
                              'change_revision,findings_applied_revision FROM analytics_change_heads '
                              'WHERE creator_account_id>? ORDER BY creator_account_id LIMIT ?', (after, limit+1)).fetchall()
            try:
                pair = self._pair(c)
            except ReportMaintenanceRefused:
                pair = None
        cursor = Inventory('heads', heads[limit-1][0]) if len(heads)>limit else Inventory('derived')
        heads = heads[:limit]
        if not heads:
            return DiscoveryPage([], cursor)
        work, erased = [], []
        with self._store() as store:
            if store is None:
                return DiscoveryPage([row[0] for row in heads if row[1]], cursor)
            with store.database.read_snapshot() as db:
                store_id = db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()[0]
                refs = [account_ref(row[0]) for row in heads]
                params = ','.join('?' for _ in refs)
                states = {row[0]:row for row in db.execute(
                    'SELECT account_ref,earliest_expiry,canonical_store_id,pair_incarnation,contract,'
                    f'queue_completion_revision,applied_change_revision FROM nlp_report_state WHERE account_ref IN ({params})',
                    refs)}
                for ref, (account, dirty, owner, revision, acknowledged) in zip(refs, heads):
                    state = states.get(ref)
                    if state is None and not dirty and owner == store_id and revision == acknowledged:
                        if db.execute("SELECT 1 FROM nlp_erasure_state WHERE account_ref=? AND phase='complete' "
                                      "AND covered_account_revision>0", (ref,)).fetchone():
                            erased.append(account)
                    if (dirty or owner != store_id or state is None or pair is None or tuple(state)[2:4] != pair[:2]
                            or state[4] != CONTRACT or state[5] is not None or state[6] > revision
                            or (state[1] is not None and state[1] <= now)):
                        work.append(account)
        if erased and pair is not None:
            with self.canonical.read_snapshot() as c:
                for account in erased:
                    if effective_selection(c, account, pair[2])[0][1] != 'selected':
                        work.remove(account)
        return DiscoveryPage(work, cursor)

    @staticmethod
    def _membership(c):
        return c.execute('SELECT membership_nonce FROM analytics_change_limits WHERE singleton=1').fetchone()[0]

    def _derived_page(self, after, limit):
        with self.canonical.read_snapshot() as c:
            try:
                pair = self._pair(c)
            except ReportMaintenanceRefused:
                return DiscoveryPage([], None)
            self._check_tracking(c, pair)
            stamp = self._membership(c)
        with self._store() as store:
            if store is None:
                return DiscoveryPage([], None)
            with store.database.read_snapshot() as db:
                owner = db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()[0]
                states = {row[0]: row for row in db.execute(
                    'SELECT account_ref,canonical_store_id,pair_incarnation,publication_id,publication_revision,'
                    'queue_completion_revision FROM nlp_report_state WHERE account_ref>? ORDER BY account_ref LIMIT ?',
                    (after, limit))}
                positions = {row['account_ref']: dict(row) for row in db.execute(
                    'SELECT * FROM nlp_queue_positions WHERE account_ref>? ORDER BY account_ref LIMIT ?', (after,limit))}
                refs = sorted(states.keys() | positions.keys())[:limit]
                for ref in refs:
                    state, position = states.get(ref), positions.get(ref)
                    if ((state and tuple(state)[1:3] == pair[:2])
                            or (position and position['canonical_pair'] == encoded(pair).decode())):
                        continue
                    check = Absence(ref, pair, stamp, owner, tuple(state)[3:] if state else None, position)
                    return DiscoveryPage([], Inventory('account_heads', '', check))
        return DiscoveryPage([], Inventory('derived', refs[-1]) if len(refs)==limit else None)

    def _absence_page(self, cursor, limit):
        # References are one way. Only a complete, stable walk of both key sets proves absence.
        check = cursor.check
        advance = DiscoveryPage([], Inventory('derived', check.ref))
        if cursor.phase != 'cleanup':
            with self.canonical.read_snapshot() as c:
                if self._pair(c) != check.pair or self._membership(c) != check.stamp:
                    return advance
                if cursor.phase not in ('account_heads', 'analytics_change_heads'):
                    raise ValueError('report_inventory_phase')
                rows = c.execute(f'SELECT creator_account_id FROM {cursor.phase} WHERE creator_account_id>? '
                                 'ORDER BY creator_account_id LIMIT ?', (cursor.after,limit)).fetchall()
                if any(account_ref(row[0]) == check.ref for row in rows):
                    return advance
                if len(rows) == limit:
                    return DiscoveryPage([], Inventory(cursor.phase, rows[-1][0], check))
                if cursor.phase == 'account_heads':
                    return DiscoveryPage([], Inventory('analytics_change_heads','',check))
        more = self._retract_orphans(check.pair, check.owner, check)
        return DiscoveryPage([], Inventory('cleanup','',more)) if more else advance

    def _retract_orphans(self, pair, store_id, check):
        with self.canonical.read_snapshot() as c:
            try:
                if self._pair(c) != pair or self._membership(c) != check.stamp:
                    return False
                self._check_tracking(c, pair)
            except ReportMaintenanceRefused:
                return False
        ref = check.ref
        with self._store() as store:
            if store is None:
                return False
            with store.database.transaction() as db:
                try:
                    if self._store_and_erasure(db, ref)[0] != store_id:
                        return False
                except ReportMaintenanceRefused:
                    return False
                current = db.execute('SELECT publication_id,publication_revision,queue_completion_revision '
                                     'FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
                queue = db.execute('SELECT * FROM nlp_queue_positions WHERE account_ref=?', (ref,)).fetchone()
                if ((tuple(current) if current else None) != check.publication
                        or (dict(queue) if queue else None) != check.position):
                    return False
                self._check_cancelled()
                from app.analytics.nlp_erasure import erase_report_payload
                if erase_report_payload(db, ref) or FindingsStore.retract_queue_page(db, ref, READ_PAGE):
                    return check._replace(batches=check.batches+1)
                db.execute('DELETE FROM nlp_report_state WHERE account_ref=?', (ref,))
                return False

    def _report_state(self, ref):
        with self._store() as store:
            if store is None:
                raise ReportMaintenanceRefused('report_store_unavailable')
            with store.database.read_snapshot() as db:
                store_id, erasure = self._store_and_erasure(db, ref)
                state = db.execute('SELECT * FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
        return store_id, None if state is None else dict(state), erasure

    @staticmethod
    def _store_and_erasure(db, ref):
        row = db.execute('SELECT s.store_id,e.phase,e.target_revision,e.scan_epoch,e.covered_account_revision '
                         'FROM projection_store_identity s LEFT JOIN nlp_erasure_state e ON e.account_ref=? '
                         'WHERE s.singleton=1', (ref,)).fetchone()
        if row is None:
            raise ReportMaintenanceRefused('report_store_unavailable')
        if row[1] not in (None, 'complete'):
            raise ReportMaintenanceRefused('report_erasure_pending')
        return row[0], tuple(row[1:])

    def _check_tracking(self, c, pair):
        cached = self._tracking
        self._tracking = (pair, verify_tracking(c, cached[1] if cached and cached[0] == pair else None))

    @staticmethod
    def _pair(c):
        row = c.execute('SELECT i.store_id,i.restore_incarnation,p.canonical_store_id,p.incarnation,'
                        'p.installation_id,p.auth_store_id,p.valid FROM knowledge_store_identity i '
                        'LEFT JOIN authoritative_pair p ON p.singleton=i.singleton WHERE i.singleton=1').fetchone()
        if row is not None and row[2] is None:
            if row[1] != '0'*32 and re.fullmatch('[0-9a-f]{32}', row[1]):
                return CanonicalIdentity(row[0], row[1], None, None)
        elif (row is not None and row[6] == 1 and row[2] == row[0]
              and all(re.fullmatch('[0-9a-f]{32}', row[index]) for index in (2, 3, 5))):
            return CanonicalIdentity(*tuple(row)[2:6])
        raise ReportMaintenanceRefused('report_pair_invalid')

    def _capture(self, account_id, store_id, state, erasure):
        """One canonical read snapshot."""
        cut = float(self.clock())
        with self.canonical.read_snapshot() as c:
            pair = self._pair(c)
            self._check_tracking(c, pair)
            heads = c.execute('SELECT change_revision,safety_revision,contribution_revision,dirty_count,'
                              'findings_applied_revision,findings_store_id,queue_revision,coalesce(canonical_revision,0) AS source_revision '
                              'FROM analytics_change_heads LEFT JOIN account_heads USING(creator_account_id) '
                              'WHERE creator_account_id=?', (account_id,)).fetchone()
            if heads is None:
                return None
            heads = dict(heads)
            dirty = [(row[0], row[1], row[2]) for row in c.execute(
                "SELECT scope_kind,scope_key,last_change_revision FROM analytics_dirty_scopes "
                "WHERE creator_account_id=? AND consumer='findings' ORDER BY last_change_revision LIMIT ?",
                (account_id, self.page + 1))]
            # Rows of another contract version are rebuilt rather than reused.
            lost = state is None or heads['findings_store_id'] != store_id or state['contract'] != CONTRACT
            # A restore gives the pair a new incarnation without a dirty scope.
            moved = not lost and (state['canonical_store_id'], state['pair_incarnation']) != pair[:2]
            expired = state is not None and state['earliest_expiry'] is not None and state['earliest_expiry'] <= cut
            ahead = state is not None and state['applied_change_revision'] > heads['change_revision']
            if not dirty and not expired and not lost and not moved and not ahead and state['queue_completion_revision'] is None:
                return None
            complete = len(dirty) <= self.page
            dirty = dirty[:self.page]
            # A pending account scope is applied first, whatever page the older scopes fill.
            account_scope = c.execute("SELECT 1 FROM analytics_dirty_scopes WHERE creator_account_id=? "
                                      "AND consumer='findings' AND scope_kind='account' AND scope_key='*'",
                                      (account_id,)).fetchone()
            selection, row = effective_selection(c, account_id, pair[2], capsule=True)
            profile, scope, unavailable, recovery = selected_profile(c, account_id, selection, row, self._profiles)
            reconstruct = (lost or moved or account_scope is not None
                or (state['selection_version'], state['selection_state'], state['enrollment_id'],
                    state['profile_sha256'], state['selection_installation_id']) != selection
                or ahead or (recovery is not None and (expired or profile is None)))
            if (state is None and erasure[-1] and selection[1] != 'selected' and not dirty
                    and heads['findings_store_id'] == store_id
                    and heads['findings_applied_revision'] == heads['change_revision']):
                return None
            if profile is None:
                availability = ('unavailable', unavailable)
            else:
                availability = ('available', None)
            messages = [key for kind, key, _ in dirty if kind == 'message']
            conversations = [key for kind, key, _ in dirty if kind == 'conversation']
            tasks = {b.task: next(t for t in profile.component(b.component_id).tasks if t.task == b.task)
                     for b in profile.bindings} if profile else {}
            locations = {}
            if not reconstruct and profile is not None:
                locations = self._incremental_locations(c, account_id, messages, conversations)
                reconstruct = locations is None
            if reconstruct:
                capture = Capture(cut, heads, dirty, True, True, pair, selection, scope, availability,
                                  set(messages), set(conversations), tasks, set(), {}, {},
                                  ReconstructionBudget(self._check_cancelled, recovery=recovery is not None), recovery, {})
                if profile is not None:
                    capture.prepared = self._rebuild_rows(c, account_id, capture)
                return capture

            budget = QuestionBudget(QuestionLimits(max_records=INCREMENTAL_RECORD_LIMIT, wall_clock_ms=30_000),
                                    cancellation_check=self.cancelled)
            live, participants = {}, set()
            for chunk in _chunks(locations.items()):
                batch, fans = self._live_sources(c, account_id, chunk, budget)
                live.update(batch)
                participants.update(fans)
            related = {}
            if recovery is not None and live:
                children, related = self._recovery_children(c, account_id, recovery, live, budget, False)
            else:
                children = self._children(c, selection[2], live, budget) if live else {}
        return Capture(cut, heads, dirty, complete, reconstruct, pair, selection, scope, availability,
                       set(messages), set(conversations), tasks, participants, live, children, budget, recovery, related)

    def _incremental_locations(self, c, account, messages, conversations):
        locations = {}
        for chunk in _chunks(messages):
            values = ','.join('(?)' for _ in chunk)
            # CROSS JOIN keeps the page as the outer loop, whatever the table estimates say.
            for row in c.execute(f'WITH wanted(id) AS (VALUES {values}) SELECT m.chat_id,m.message_id '
                                 'FROM wanted CROSS JOIN account_messages AS m '
                                 'ON m.creator_account_id=? AND m.message_id=wanted.id', (*chunk, account)):
                locations[row[1]] = row[0]
        # Reserve enough records for source lookup and the current child of each location.
        cost = REPORT_EVIDENCE_RECORD_COST + storage.MAX_COMMITTED_CHILDREN_PER_MESSAGE
        limit = INCREMENTAL_RECORD_LIMIT // cost
        for chat in conversations:
            self._check_cancelled()
            for row in c.execute('SELECT chat_id,message_id FROM account_messages '
                                 'WHERE creator_account_id=? AND chat_id=? AND is_deleted=0', (account, chat)):
                locations[row[1]] = row[0]
                if len(locations) > limit:
                    return None
        return locations

    @staticmethod
    def _live_sources(c, account, chunk, budget, *, after=None):
        locations = [EvidenceLocation(conversation_id=chat, message_id=message) for message, chat in chunk]
        results = read_report_evidence(c, account, locations, budget, after=after)
        return ({message: item for (_, message), (item, _) in results.items()},
                {message for (_, message), (_, participant) in results.items() if participant})

    def _rebuild_rows(self, c, account, capture):
        """Keep one page of canonical messages and the derived publication payload."""
        recovered = self._rebuild_recovered(c, account, capture) if capture.recovery is not None else {}
        ref = account_ref(account)
        sources, findings, record_bytes = [], [], 0
        for chunk in _chunks(c.execute('SELECT message_id,chat_id FROM account_messages '
                                       'WHERE creator_account_id=? AND is_deleted=0', (account,))):
            capture.live, capture.participants = self._live_sources(
                c, account, chunk, capture.budget, after=capture.cut - RETENTION_SECONDS)
            if not capture.live:
                continue
            if capture.recovery is None:
                capture.children = self._children(c, capture.selection[2], capture.live, capture.budget)
            batch, hits = self._derive_rows(ref, capture, recovered=recovered)
            if len(sources) + len(batch) > storage.MAX_LOCATORS:
                raise ReportMaintenanceRefused('report_locator_storage_limit')
            record_bytes += sum(row[-3] for row in batch)
            if record_bytes > storage.MAX_RECORD_STORAGE:
                raise ReportMaintenanceRefused('report_record_storage_limit')
            sources.extend(batch)
            findings.extend(hits)
        capture.live, capture.children, capture.participants = {}, {}, set()
        return sources, findings

    def _rebuild_recovered(self, c, account, capture):
        records, guard = {}, ContributionSourceGuard()
        for origin in capture.recovery['references']:
            recovery = dict(capture.recovery, references=(origin,))
            children, _ = self._recovery_children(c, account, recovery, {}, capture.budget, True)
            for child in children.values():
                live = {}
                locations = ((row['message_id'], row['conversation_id']) for row in child.sources)
                for chunk in _chunks(locations):
                    batch, _ = self._live_sources(c, account, chunk, capture.budget)
                    live.update(((item.location.conversation_id, key), item) for key, item in batch.items())
                self._read_recovered_child(capture, child, live, guard, records, {message for _, message in live})
        return records

    @staticmethod
    def _children(c, enrollment_id, live, budget, *, include_retired=False):
        enrollment = c.execute('SELECT meaning FROM text_analysis_enrollments WHERE enrollment_id=?',
                               (enrollment_id,)).fetchone()
        parameters = _load(EnrollmentIntent, enrollment[0]).parameters
        children = {}
        for chunk in _chunks(live):
            slots = []
            for message_id in chunk:
                budget.check()
                message = live[message_id]
                slot = TextAnalysisJobStore.child_slot(enrollment_id, source_binding(message),
                    hashlib.sha256(message.text.encode('utf-8')).hexdigest(), parameters)
                slots.extend((message_id, slot))
            values = ','.join('(?,?)' for _ in chunk)
            jobs = {}
            join = 'LEFT JOIN' if include_retired else 'CROSS JOIN'
            retired = " OR t.state='result_deleted'" if include_retired else ''
            disposition = ',t.state AS intent_state' if include_retired else ''
            for row in c.execute(f"""WITH wanted(id,slot) AS (VALUES {values})
                SELECT wanted.id AS report_message_id,j.job_id,j.state,j.creator_account_id,
                       j.installation_id,j.contribution_id,j.spec,j.spec_sha256,j.profile,t.terminal_reason{disposition},
                       k.contribution_id AS sealed_id,k.manifest,k.manifest_sha256,k.source_valid_until,
                       k.sealing_attempt_fence,k.sealing_job_attempt_id,{COMMITTED_SOURCE_FIELDS}
                  FROM wanted
                  CROSS JOIN text_analysis_intents AS t ON t.slot_sha256=wanted.slot
                  {join} knowledge_jobs AS j ON j.job_id=t.job_id
                  LEFT JOIN knowledge_contributions AS k ON k.job_id=j.job_id
                  LEFT JOIN knowledge_sources AS s ON s.job_id=j.job_id
                  {COMMITTED_SOURCE_JOINS}
                 WHERE t.enrollment_id=? AND t.authority_kind='license' AND (j.state IN ('committed','failed'){retired})
                 ORDER BY j.state,j.committed_at,j.job_id,s.ordinal""", (*slots, enrollment_id)):
                budget.consume()
                key = (row['report_message_id'], row['job_id'])
                child = jobs.get(key)
                if child is None:
                    child = jobs[key] = Child.from_row(row)
                    candidates = children.setdefault(key[0], [])
                    if len(candidates) >= storage.MAX_COMMITTED_CHILDREN_PER_MESSAGE:
                        raise ReportMaintenanceRefused('report_committed_child_limit')
                    candidates.append(child)
                if row['ordinal'] is not None:
                    if child.sources:
                        raise ReportMaintenanceRefused('report_child_source_limit')
                    child.sources.append(row)
        return children

    @staticmethod
    def _recovery_children(c, account, recovery, live, budget, reconstruct):
        # A recovered contribution can own multiple messages. Check every member of each
        # affected contribution together, without widening the set of rows being replaced.
        pins = dict(recovery['references'])
        if not reconstruct:
            touched = set()
            for chunk in _chunks(live):
                budget.check()
                touched.update(row[0] for row in c.execute(
                    "SELECT k.contribution_id FROM json_each(?) wanted CROSS JOIN knowledge_sources s "
                    "INDEXED BY knowledge_sources_erasure ON s.creator_account_id=? AND s.message_id=wanted.value "
                    "CROSS JOIN knowledge_contributions k ON k.job_id=s.job_id", (encoded(chunk).decode(), account)))
            pins = {key: value for key, value in pins.items() if key in touched}
        children, related = {}, {}
        if not pins:
            return {}, {}
        for row in c.execute(f'''SELECT j.job_id,j.state,j.creator_account_id,j.installation_id,
                j.contribution_id,j.spec,j.spec_sha256,j.profile,k.contribution_id AS sealed_id,
                k.manifest,k.manifest_sha256,k.source_valid_until,k.sealing_attempt_fence,k.sealing_job_attempt_id,
                {COMMITTED_SOURCE_FIELDS}
            FROM json_each(?) pin CROSS JOIN knowledge_contributions k
              ON k.contribution_id=pin.key AND k.manifest_sha256=pin.value
            CROSS JOIN knowledge_jobs j ON j.job_id=k.job_id
            LEFT JOIN knowledge_sources s ON s.job_id=j.job_id
            {COMMITTED_SOURCE_JOINS}
            WHERE j.creator_account_id=? ORDER BY k.contribution_id,s.ordinal''', (encoded(pins).decode(), account)):
            budget.consume()
            key = row['sealed_id']
            if key not in children:
                children[key] = Child.from_row(row)
            if row['ordinal'] is not None:
                children[key].sources.append(row)
                if row['message_id'] not in live:
                    related[row['message_id']] = row['conversation_id']
        extra = {}
        if not reconstruct:
            for chunk in _chunks(related.items()):
                locations = [EvidenceLocation(conversation_id=chat, message_id=key) for key, chat in chunk]
                for key, (message, _) in read_report_evidence(c, account, locations, budget).items():
                    extra[key] = message
        return children, extra

    @staticmethod
    def _read_recovered_child(capture, child, live, guard, records, wanted):
        capture.budget.check()
        validation = validate_committed(
            child.job, decode_committed_spec(child.job['spec']), child.contribution, child.sources, live,
            scope=capture.scope, now=capture.cut, source_guard=guard, profile_sha256=capture.selection[3])
        if validation.outcome == 'superseded':
            return
        if validation.outcome != 'valid':
            raise ReportMaintenanceRefused('report_recovery_invalid')
        for source, (record, digest) in zip(child.sources, validation.records, strict=True):
            key = source['message_id']
            if key not in wanted:
                continue
            if key in records:
                if records[key][1] != digest:
                    raise ReportMaintenanceRefused('report_recovery_conflict')
                continue
            records[key] = record.tasks, digest, validation.manifest, len(source['record'])

    def _derive(self, ref, capture):
        if capture.prepared is not None:
            return capture.prepared
        return self._derive_rows(ref, capture)

    def _derive_rows(self, ref, capture, *, recovered=None):
        sources, findings = [], []
        observed = {(kind, key): revision for kind, key, revision in capture.dirty}
        live = {(message.location.conversation_id, key): message for key, message in capture.live.items()}
        guard = ContributionSourceGuard()
        normalize = capture.recovery is None or capture.recovery.get('normalization') == nlp_literals.POLICY.sha256
        if recovered is None:
            recovered = {}
            if capture.recovery is not None:
                live.update(capture.related)
                for child in capture.children.values():
                    self._read_recovered_child(capture, child, live, guard, recovered, capture.live)
        for message_id, message in capture.live.items():
            capture.budget.check()
            conversation = message.location.conversation_id
            sent = message.sent_at.timestamp()
            valid_until = sent + RETENTION_SECONDS
            if valid_until <= capture.cut:
                continue
            binding = source_binding(message)
            status, record_bytes = 'pending', 0
            participant = message_id in capture.participants
            unrepresentable, contribution_id, record_sha = 0, None, None
            invalid, committed = None, recovered.get(message_id)
            for child in (() if capture.recovery is not None else capture.children.get(message_id, ())):
                if child.job['state'] == 'failed':
                    if self._current_failed(child, binding):
                        status = 'unsupported' if child.job['terminal_reason'] == 'unsupported_input' else 'failed'
                    continue
                result = self._validate_child(child, live, capture.scope, capture.cut, guard, capture.selection,
                                              (conversation, message_id))
                if result.outcome == 'superseded':
                    continue
                if result.outcome == 'not_readable':
                    raise ReportMaintenanceRefused('report_capture_unavailable')
                if result.outcome == 'valid':
                    record, digest = result.records[0]
                    committed = (record.tasks, digest, result.manifest, len(child.sources[0]['record']))
                    break
                revision = (capture.heads['change_revision'] if capture.reconstruct else
                            max(observed.get(('message', message_id), 0),
                                observed.get(('conversation', conversation), 0)))
                invalid = InvalidResult(result.reason, revision)
                break
            if committed is not None:
                record_tasks, record_sha, manifest, record_bytes = committed
                status, contribution_id = 'record', manifest.contribution_id
                valid_until = manifest.source_valid_until
                coverage = {}
                for task in record_tasks:
                    payload = task.result.payload
                    outcome = payload.outcome
                    assessment = 'complete' if outcome.startswith('assessed_') else 'pending' if outcome == 'unprocessed' else outcome
                    if assessment not in COVERAGE or payload.task not in capture.tasks:
                        raise ReportMaintenanceRefused('report_record_invalid')
                    coverage[payload.task] = assessment
                    for finding in payload.findings:
                        capture.budget.check()
                        if payload.task == 'message_topics':
                            findings.append((ref, message_id, -1, -1, finding.topic_id, payload.task, None, None, sent, binding.speaker_ref, int(participant)))
                            continue
                        start, end = finding.span.start, finding.span.end
                        key = normalize_literal_key(message.text[start:end]) if normalize else None
                        reason = ('policy_unavailable' if not normalize else 'empty_key' if not key
                                  else 'key_too_long' if len(key) > 256 else None)
                        if reason:
                            unrepresentable += 1
                        findings.append((ref, message_id, start, end, finding.concept_id, payload.task,
                                         None if reason else key, reason, sent, binding.speaker_ref, int(participant)))
                if coverage.keys() != set(capture.tasks):
                    raise ReportMaintenanceRefused('report_record_invalid')
            else:
                if invalid is not None:
                    status = 'invalid'
                coverage = dict.fromkeys(capture.tasks, 'pending' if invalid else status)
            sources.append((ref, message_id, conversation, binding.source_ref, binding.source_version,
                            binding.speaker_ref, sent, status, coverage.get('concept_mentions'), unrepresentable,
                            contribution_id, record_sha, valid_until, message.direction,
                            conversation_ref(message.account_id, conversation), int(participant),
                            coverage.get('message_topics'), record_bytes, invalid.reason if invalid else None,
                            invalid.scope_revision if invalid else None))
        capture.budget.check()
        return sources, findings

    @staticmethod
    def _validate_child(child, live, scope, cut, guard, selection, location):
        return validate_committed(child.job, decode_committed_spec(child.job['spec']), child.contribution,
                                  child.sources, live, scope=scope, now=cut, source_guard=guard,
                                  profile_sha256=selection[3], expected_location=location)

    @staticmethod
    def _current_failed(child, binding):
        try:
            (row,) = child.sources
            return _load(SourceMemberSpec, row['member']).source == binding
        except (TypeError, ValueError):
            return False

    def _apply(self, ref, capture, sources, findings, store_id, state, erasure):
        """One analytics write transaction."""
        prior = None if state is None else (state['publication_id'], state['publication_revision'])
        heads = capture.heads
        if capture.complete:
            applied = (heads['change_revision'], heads['safety_revision'], heads['contribution_revision'])
        elif state is not None and not capture.reconstruct:
            applied = (state['applied_change_revision'], state['applied_safety_revision'],
                       state['applied_contribution_revision'])
        else:
            applied = (0, 0, 0)
        with self._store() as store:
            if store is None:
                raise ReportMaintenanceRefused('report_store_unavailable')
            with store.database.transaction() as f:
                if self._store_and_erasure(f, ref) != (store_id, erasure):
                    raise ReportMaintenanceRefused('report_state_changed')
                current = f.execute('SELECT publication_id,publication_revision FROM nlp_report_state '
                                    'WHERE account_ref=?', (ref,)).fetchone()
                if (None if current is None else tuple(current)) != prior:
                    raise ReportMaintenanceRefused('report_state_changed')
                if state is None and erasure[-1] and capture.selection[1] != 'selected':
                    return
                invalid_count = sum(source[-2] is not None for source in sources)
                if capture.reconstruct:
                    f.execute('DELETE FROM nlp_report_sources WHERE account_ref=?', (ref,))
                else:
                    invalid_count += state['invalid_count']
                    keys = [(ref, message) for message in sorted(capture.retract_messages | set(capture.live))]
                    for key in keys:
                        invalid_count -= sum(row[0] == 'invalid' for row in f.execute(
                            'DELETE FROM nlp_report_sources WHERE account_ref=? AND message_id=? RETURNING status', key))
                    # Without statistics the planner prefers the account's primary-key range to these indexes.
                    for chat in sorted(capture.retract_conversations):
                        invalid_count -= sum(row[0] == 'invalid' for row in f.execute(
                            'DELETE FROM nlp_report_sources INDEXED BY nlp_report_sources_conversation '
                            'WHERE account_ref=? AND conversation_id=? RETURNING status', (ref, chat)))
                invalid_count -= sum(row[0] == 'invalid' for row in f.execute(
                    'DELETE FROM nlp_report_sources WHERE account_ref=? AND valid_until<=? RETURNING status',
                    (ref, capture.cut)))
                if (capture.selection[1] == 'selected' and (not state or state['selection_state'] != 'selected')
                        and storage.account_limit_reached(f, ref)):
                    raise ReportMaintenanceRefused('report_account_limit')
                self._insert(f, sources, findings)
                earliest = f.execute('SELECT min(valid_until) FROM nlp_report_sources WHERE account_ref=?',
                                     (ref,)).fetchone()[0]
                version, selection_state, enrollment_id, profile_sha256, installation_id = capture.selection
                scan_complete = (int(capture.complete) if capture.recovery is not None else
                                 _scan_complete(f, ref, heads['queue_revision'],
                                                capture.pair, capture.selection, store_id))
                f.execute('INSERT INTO nlp_report_state VALUES(?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL) '
                    'ON CONFLICT(account_ref) DO UPDATE SET publication_id=excluded.publication_id,'
                    'publication_revision=publication_revision+1,canonical_store_id=excluded.canonical_store_id,'
                    'pair_incarnation=excluded.pair_incarnation,selection_version=excluded.selection_version,'
                    'selection_state=excluded.selection_state,enrollment_id=excluded.enrollment_id,'
                    'profile_sha256=excluded.profile_sha256,cut_at=excluded.cut_at,'
                    'applied_change_revision=excluded.applied_change_revision,'
                    'applied_safety_revision=excluded.applied_safety_revision,'
                    'applied_contribution_revision=excluded.applied_contribution_revision,contract=excluded.contract,'
                    'availability=excluded.availability,unavailable_reason=excluded.unavailable_reason,'
                    'complete=excluded.complete,earliest_expiry=excluded.earliest_expiry,invalid_count=excluded.invalid_count,'
                    'selection_installation_id=excluded.selection_installation_id,source_revision=excluded.source_revision,'
                    'scan_complete=excluded.scan_complete,'
                    'queue_completion_revision=CASE '
                    'WHEN queue_completion_revision>? THEN queue_completion_revision ELSE NULL END',
                    (ref, uuid4().hex, capture.pair[0], capture.pair[1], version, selection_state, enrollment_id,
                     profile_sha256, capture.cut, *applied, CONTRACT, *capture.availability, int(capture.complete),
                     earliest, invalid_count, installation_id, heads['source_revision'], scan_complete,
                     heads['queue_revision']))
                self._check_cancelled()

    @staticmethod
    def _insert(db, sources, findings):
        try:
            used = capacity_values(db, 'analytics_capacity')
        except ValueError as error:
            raise ReportMaintenanceRefused('report_capacity_unavailable') from error
        if used['report_rows'] + len(sources) > storage.MAX_LOCATORS:
            raise ReportMaintenanceRefused('report_locator_storage_limit')
        committed = Counter((row[0], row[1]) for row in sources if row[7] == 'record')
        if any(count > storage.MAX_COMMITTED_CHILDREN_PER_MESSAGE for count in committed.values()):
            raise ReportMaintenanceRefused('report_committed_child_limit')
        if used['record_bytes'] + sum(row[-3] for row in sources) > storage.MAX_RECORD_STORAGE:
            raise ReportMaintenanceRefused('report_record_storage_limit')
        key_by_spelling = {row[6]: subject_key(row[6]) for row in findings if row[6] is not None}
        subjects = {}
        for (account, key) in dict.fromkeys((row[0], key_by_spelling[row[6]]) for row in findings if row[6] is not None):
            existing = db.execute('SELECT id FROM nlp_subjects WHERE account_ref=? AND key=?',
                                  (account, key)).fetchone()
            subjects[account, key] = existing[0] if existing else None
        size = (sum(len(row[6].encode()) for row in findings if row[6] is not None)
                + sum(len(key.encode()) for (_, key), identifier in subjects.items() if identifier is None))
        degrade = used['literal_bytes'] + size > nlp_literals.MAX_BYTES
        if not degrade:
            for (account, key), identifier in subjects.items():
                if identifier is None:
                    subjects[account, key] = db.execute(
                        'INSERT INTO nlp_subjects(account_ref,key) VALUES(?,?) RETURNING id', (account, key)
                    ).fetchone()[0]

        def resolved():
            for row in findings:
                exact = row[6]
                if exact is None:
                    yield (*row[:8], None, *row[8:])
                elif degrade:
                    yield (*row[:6], None, 'capacity', None, *row[8:])
                else:
                    yield (*row[:8], subjects[row[0], key_by_spelling[exact]], *row[8:])

        db.executemany('INSERT INTO nlp_report_sources VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', sources)
        db.executemany('INSERT INTO nlp_report_findings VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', resolved())

    def _acknowledge(self, account_id, capture, store_id):
        """The conditional canonical acknowledgement."""
        revision = capture.heads['change_revision']
        with self.canonical.transaction() as c:
            if self._pair(c) != capture.pair:
                raise ReportMaintenanceRefused('report_pair_changed')
            if capture.reconstruct:
                deleted = c.execute("DELETE FROM analytics_dirty_scopes WHERE creator_account_id=? AND consumer='findings' "
                          'AND last_change_revision<=?', (account_id, revision))
            else:
                deleted = c.executemany("DELETE FROM analytics_dirty_scopes WHERE creator_account_id=? AND consumer='findings' "
                              'AND scope_kind=? AND scope_key=? AND last_change_revision=?',
                              [(account_id, kind, key, changed) for kind, key, changed in capture.dirty])
            if capture.complete:
                c.execute('UPDATE analytics_change_heads SET findings_applied_revision=?,findings_store_id=? '
                          'WHERE creator_account_id=? AND findings_applied_revision<=?',
                          (revision, store_id, account_id, revision))
                if capture.selection[1] != 'selected':
                    c.execute('UPDATE analytics_change_heads SET queue_retirement_pending=1 '
                              'WHERE creator_account_id=? AND queue_dirty_count>0 AND NOT EXISTS('
                              'SELECT 1 FROM text_analysis_enrollments WHERE creator_account_id=? '
                              "AND state IN ('enabled','paused') AND installation_id=coalesce(?,installation_id))",
                              (account_id,account_id,capture.pair[2]))
            return deleted.rowcount
