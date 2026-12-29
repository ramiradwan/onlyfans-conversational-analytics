"""Reconcile licensed queue locators from canonical source changes."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import logging

from app.analytics.canonical_source import incoming_participant_times, read_transaction_evidence
from app.analytics.errors import ProjectionUnavailable
from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.nlp_findings_store import PAGE_SIZE, encoded, mention_outcome, require_erasure_idle, source_binding
from app.analytics.nlp_contribution_sources import ContributionSourceGuard
from app.persistence.retention import account_retention
from app.security.text_analysis_policy import decode_run_context
from app.analytics.nlp_report_maintenance import ReportMaintenance, effective_selection, verify_tracking
from app.analytics.opaque_refs import account_ref


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Sweep:
    kind: str
    key: str
    revision: int
    cursor: str
    reset: bool
    through: int = 0

    def value(self):
        return [self.kind, self.key, self.revision, self.cursor, self.reset, self.through]


@dataclass(frozen=True)
class Settlement:
    source_ref: str
    version: str
    state: str
    terminal: str = ''
    invalid: str | None = None
    outcome: str | None = None

    def values(self):
        return [self.source_ref, self.version, self.state, self.terminal, self.invalid, self.outcome]


@dataclass(frozen=True)
class QueuePage:
    pair: tuple
    selection: tuple
    revision: int
    token: object
    sweep: Sweep | None
    completed: bool
    initialized: bool
    receipts: tuple
    sources: dict
    expired: tuple
    visited: int = 0
    applied: bool = False
    covered: int | None = None
    settlement: tuple[Settlement, ...] = ()
    incoming: frozenset = frozenset()


class QueueChanges:
    def __init__(self, source, findings, clock, *, after_inactive=None):
        self.after_inactive = after_inactive
        self.last_inactive = None
        self.source, self.findings, self.clock = source, findings, clock
        self.canonical = source.history.database
        self._tracking = None
        self.next_expiry = None

    def _local(self, ref, now, limit, *, connections=None):
        with self.findings.database.read(connections=connections) as db:
            owner = db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()[0]
            row = db.execute('SELECT * FROM nlp_queue_positions WHERE account_ref=?', (ref,)).fetchone()
            state = db.execute('SELECT selection_epoch,admission_epoch,mode,queue_epoch,progress_epoch '
                               'FROM nlp_accounts WHERE account_ref=?', (ref,)).fetchone()
            if state is None:
                raise ValueError('nlp_account_missing')
            position = dict(row) if row is not None else None
            active = json.loads(position['sweep']) if position else None
            sweep = Sweep(*active) if active else None
            old = ()
            if sweep is not None:
                if sweep.kind == 'account':
                    old = tuple(r[0] for r in db.execute(
                        'SELECT DISTINCT message_id FROM nlp_sources INDEXED BY nlp_queue_message '
                        'WHERE account_ref=? AND message_id>? ORDER BY message_id LIMIT ?',
                        (ref, sweep.cursor, limit+1)))
                else:
                    old = tuple(r[0] for r in db.execute(
                        'SELECT DISTINCT message_id FROM nlp_sources INDEXED BY nlp_queue_conversation '
                        'WHERE account_ref=? AND conversation_id=? AND message_id>? ORDER BY message_id LIMIT ?',
                        (ref, sweep.key, sweep.cursor, limit+1)))
            expiry = db.execute('SELECT queue_valid_until FROM nlp_sources INDEXED BY nlp_queue_expiry '
                                'WHERE account_ref=? AND queue_valid_until IS NOT NULL '
                                'ORDER BY queue_valid_until LIMIT 1', (ref,)).fetchone()
            due = ()
            if expiry is not None and expiry[0] <= now:
                due = tuple(r[0] for r in db.execute(
                    'SELECT source_ref FROM nlp_sources INDEXED BY nlp_queue_expiry WHERE account_ref=? '
                    'AND queue_valid_until<=? ORDER BY queue_valid_until,source_ref LIMIT ?', (ref, now, limit)))
            return owner, position, state, sweep, old, due, expiry[0] if expiry else None

    @staticmethod
    def _encode(value):
        return encoded(value).decode()

    def _capture(self, scope, account, owner, position, sweep, old, due, limit, now, enrollment, budget, rebuild):
        db = scope.connection
        pair = ReportMaintenance._pair(db)
        floor = self._tracking if self._tracking and self._tracking[0] == pair else None
        self._tracking = (pair, verify_tracking(db, floor[1] if floor else None))
        selection, selected = effective_selection(db, account, pair[2])
        if selection[1] == 'selected' and selection[2] != enrollment:
            raise ProjectionUnavailable(availability='building')
        heads = db.execute('SELECT queue_revision,queue_ack_revision,queue_dirty_count,queue_store_id '
                           'FROM analytics_change_heads WHERE creator_account_id=?', (account,)).fetchone()
        if heads is None:
            raise ProjectionUnavailable(availability='building')
        revision = heads['queue_revision']
        token = scope.token
        same = (position is not None and position['canonical_pair'] == self._encode(pair)
                and position['selection'] == self._encode(selection) and position['store_id'] == owner)
        if selection[1] == 'none':
            if same and not position['initialized'] and position['source_token'] == self._encode([token.schema,token.value,token.revision]):
                return None
            return QueuePage(pair,selection,revision,token,None,False,False,(),{},(),covered=0)
        initialized = bool(same and position['initialized'])
        if initialized and (position['applied_revision'] > revision
                or position['applied_revision'] < heads['queue_ack_revision']):
            same = initialized = False
        dirty = tuple(tuple(row) for row in db.execute(
            "SELECT scope_kind,scope_key,last_change_revision FROM analytics_dirty_scopes "
            "WHERE creator_account_id=? AND consumer='queue' ORDER BY last_change_revision LIMIT ?", (account, limit+1)))
        if len(dirty) != min(heads['queue_dirty_count'],limit+1):
            raise ProjectionUnavailable(availability='building')
        account_row = db.execute("SELECT last_change_revision FROM analytics_dirty_scopes WHERE creator_account_id=? "
                                 "AND consumer='queue' AND scope_kind='account' AND scope_key='*'", (account,)).fetchone()
        account_revision = account_row[0] if account_row is not None else 0
        if same:
            previous = tuple(tuple(value) for value in json.loads(position['receipts']))
            pending = set(dirty)
            if account_revision:
                pending.add(('account','*',account_revision))
            receipts = tuple(value for value in previous if value in pending)
            if receipts:
                return QueuePage(pair, selection, position['applied_revision'], token, sweep, False, initialized,
                                 receipts, {}, (), applied=True)

        if not same or rebuild or (account_revision and (sweep is None or
                (sweep.kind,sweep.revision) != ('account',account_revision))):
            restart = Sweep('account', '*', account_revision, '', not same or bool(sweep and sweep.reset), revision)
            return QueuePage(pair, selection, revision, token, restart, False, False, (), {}, (), covered=0)

        if sweep is not None:
            if sweep.kind == 'conversation':
                current = db.execute("SELECT last_change_revision FROM analytics_dirty_scopes WHERE creator_account_id=? "
                    "AND consumer='queue' AND scope_kind='conversation' AND scope_key=?", (account, sweep.key)).fetchone()
                if current is None or current[0] != sweep.revision:
                    changed = Sweep('conversation',sweep.key,current[0],'',False) if current else None
                    return QueuePage(pair, selection, revision, token, changed, False, initialized, (), {}, ())
                query = ('SELECT message_id,chat_id FROM account_messages INDEXED BY account_messages_queue_conversation '
                         'WHERE creator_account_id=? AND chat_id=? AND message_id>? ORDER BY message_id LIMIT ?')
                args = (account,sweep.key,sweep.cursor,limit+1)
            else:
                query = ('SELECT message_id,chat_id FROM account_messages WHERE creator_account_id=? AND message_id>? '
                         'ORDER BY message_id LIMIT ?')
                args = (account,sweep.cursor,limit+1)
            live = dict(db.execute(query,args))
            keys = sorted(live.keys() | set(old))
            done = len(keys) <= limit
            keys = keys[:limit]
            sources = self._derive(db, account, selection, enrollment, keys, live, budget, now)
            settlement = self._settle(db, sources, account, selection, selected, now, budget)
            next_sweep = None if done else Sweep(sweep.kind,sweep.key,sweep.revision,keys[-1],sweep.reset,sweep.through)
            receipts = ((sweep.kind,sweep.key,sweep.revision),) if done and sweep.revision else ()
            complete = done and heads['queue_dirty_count'] == len(receipts)
            return QueuePage(pair, selection, revision, token, next_sweep, complete, initialized or complete,
                             receipts, sources, due, len(keys), covered=sweep.through if done and sweep.kind=='account' else None,
                             settlement=settlement)

        covered = tuple(entry for entry in dirty[:limit] if entry[2] <= position['covered_revision'])
        if covered:
            return QueuePage(pair, selection, position['applied_revision'], token, None, False, initialized,
                             covered, {}, (), applied=True)
        messages = tuple(entry for entry in dirty[:limit] if entry[0] == 'message')
        if not messages and dirty:
            kind,key,stamp = dirty[0]
            return QueuePage(pair, selection, revision, token, Sweep(kind,key,stamp,'',False), False,
                             initialized, (), {}, ())
        live = {}
        keys = [key for _,key,_ in messages]
        if keys:
            values = ','.join('(?)' for _ in keys)
            live = dict(db.execute(f'WITH wanted(id) AS (VALUES {values}) SELECT m.message_id,m.chat_id '
                                   'FROM wanted CROSS JOIN account_messages AS m '
                                   'ON m.creator_account_id=? AND m.message_id=wanted.id', (*keys,account)))
        sources = self._derive(db, account, selection, enrollment, keys, live, budget, now)
        complete = heads['queue_dirty_count'] == len(messages)
        if (complete and not messages and not due and initialized and position['applied_revision'] == revision
                and position['source_token'] == self._encode([token.schema,token.value,token.revision])
                and heads['queue_store_id'] == owner and heads['queue_ack_revision'] == revision):
            return None
        return QueuePage(pair, selection, revision, token, None, complete, initialized or complete,
                         messages, sources, due, len(keys))

    @staticmethod
    def _derive(db, account, selection, enrollment, keys, locations, budget, now):
        result = dict.fromkeys(keys)
        if selection[1] != 'selected' or selection[2] != enrollment:
            return result
        for key in keys:
            chat = locations.get(key)
            if chat is None:
                continue
            message = read_transaction_evidence(db, account, EvidenceLocation(conversation_id=chat,message_id=key),
                                                budget, exclude_system=True, now=datetime.fromtimestamp(now, timezone.utc))
            if message is not None:
                result[key] = message
        return result

    @staticmethod
    def _settle(db, sources, account, selection, selected, now, budget):
        messages = {key: value for key, value in sources.items() if value is not None}
        if not messages:
            return ()
        context = decode_run_context(bytes(selected['context']))
        if (context.creator_account_id, context.installation_id) != (account, selection[4]):
            raise ProjectionUnavailable(availability='building')
        scope = account, selection[4], context.organization_id
        live = {(message.location.conversation_id, key): message for key, message in messages.items()}
        children = ReportMaintenance._children(db, selection[2], messages, budget, include_retired=True)
        guard = ContributionSourceGuard()
        marks = []
        for key, matches in children.items():
            message = messages[key]
            binding = source_binding(message)
            source = binding.source_ref, binding.source_version
            child, = matches
            job = child.job
            if job['intent_state'] == 'result_deleted' and child.result is None:
                # The exact slot is retired. It has no work locator.
                sources[key] = None
            elif job['state'] == 'failed' and child.result is None:
                if (job['terminal_reason'] not in ('unsupported_input', 'record_limit')
                        or not ReportMaintenance._current_failed(child, binding)):
                    raise ProjectionUnavailable(availability='building')
                marks.append(Settlement(*source, 'abandoned', terminal=job['terminal_reason']))
            else:
                result = ReportMaintenance._validate_child(child, live, scope, now, guard, selection,
                                                            (message.location.conversation_id, key))
                if result.outcome == 'valid':
                    record, _ = result.records[0]
                    marks.append(Settlement(*source, 'done', outcome=mention_outcome(record)))
                elif result.outcome == 'invalid':
                    marks.append(Settlement(*source, 'abandoned', invalid=result.reason))
                elif result.outcome == 'not_readable':
                    raise ProjectionUnavailable(availability='building')
        return tuple(marks)

    @staticmethod
    def _mark_page(db, state, page):
        if not page.settlement:
            return False
        return db.execute("""
            INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,
                                 state,lane,terminal_reason,integrity_reason,mention_outcome)
            SELECT s.account_ref,s.source_ref,s.source_version,?,?,json_extract(m.value,'$[2]'),s.lane,
                   json_extract(m.value,'$[3]'),json_extract(m.value,'$[4]'),json_extract(m.value,'$[5]')
              FROM json_each(?) m CROSS JOIN nlp_sources s
             WHERE s.account_ref=? AND s.source_ref=json_extract(m.value,'$[0]')
               AND s.source_version=json_extract(m.value,'$[1]') AND s.seen_epoch=?
            ON CONFLICT(account_ref,source_ref) DO UPDATE SET state=excluded.state,
                terminal_reason=excluded.terminal_reason,
                integrity_reason=excluded.integrity_reason,mention_outcome=excluded.mention_outcome
            WHERE nlp_jobs.state='pending' AND nlp_jobs.source_version=excluded.source_version
              AND nlp_jobs.selection_epoch=excluded.selection_epoch AND nlp_jobs.admission_epoch=excluded.admission_epoch
        """, (state['selection_epoch'], state['admission_epoch'], encoded([mark.values() for mark in page.settlement]).decode(),
              state['account_ref'], state['scan_epoch'])).rowcount > 0

    def _apply(self, account, ref, owner, position, expected_state, previous_sweep, page, now, deadlines, *, connections=None):
        with self.findings.database.transaction(connections=connections) as db:
            require_erasure_idle(db,ref)
            state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=? AND '
                               '(SELECT store_id FROM projection_store_identity WHERE singleton=1)=?', (ref, owner)).fetchone()
            current = db.execute('SELECT * FROM nlp_queue_positions WHERE account_ref=?',(ref,)).fetchone()
            if (state is None or tuple(state[k] for k in ('selection_epoch','admission_epoch','mode','queue_epoch','progress_epoch'))
                    != tuple(expected_state) or (dict(current) if current is not None else None) != position):
                raise ProjectionUnavailable(availability='building')
            if page.sweep and page.sweep.kind == 'account' and not page.sweep.cursor:
                db.execute("UPDATE nlp_accounts SET progress_epoch=max(abs(progress_epoch),queue_epoch)+1,progress_total=0,"
                           "progress_assessed=0,progress_partial=0,progress_unreadable=0,progress_unknown=0 "
                           "WHERE account_ref=?", (ref,))
            changed = self.findings.apply_queue_page(db, state, page.sources, page.expired, now,
                incoming=page.incoming, deadlines=deadlines,
                conversation=previous_sweep.key if previous_sweep and previous_sweep.kind=='conversation' else None,
                reset=bool(previous_sweep and previous_sweep.reset))
            changed |= self._mark_page(db, state, page)
            complete = int(page.initialized)
            if changed or state['scan_complete'] != complete:
                db.execute("UPDATE nlp_accounts SET scan_complete=?,"
                           'queue_epoch=queue_epoch+1 '
                           'WHERE account_ref=?', (complete,ref))
            token = page.token
            applied = page.revision if page.completed else position['applied_revision'] if position else 0
            if page.selection[1] == 'none' or not page.initialized:
                applied = 0
            covered = page.covered if page.covered is not None else position['covered_revision'] if position else 0
            db.execute('INSERT INTO nlp_queue_positions VALUES(?,?,?,?,?,?,?,?,?,?,?) '
                       'ON CONFLICT(account_ref) DO UPDATE SET canonical_pair=excluded.canonical_pair,selection=excluded.selection,'
                       'store_id=excluded.store_id,applied_revision=excluded.applied_revision,source_revision=excluded.source_revision,'
                       'source_token=excluded.source_token,initialized=excluded.initialized,covered_revision=excluded.covered_revision,'
                       'sweep=excluded.sweep,receipts=excluded.receipts',
                       (ref,self._encode(page.pair),self._encode(page.selection),owner,applied,token.revision,
                        self._encode([token.schema,token.value,token.revision]),complete,covered,
                        self._encode(page.sweep.value() if page.sweep is not None else None),self._encode(page.receipts)))
            if page.completed or (position is not None and position['initialized'] != complete):
                self._request_report_completion(db,ref,page.revision,int(complete and applied == page.revision))
            if complete and (changed or not (position and position['initialized'])):
                self.findings._fill(db,ref)

    @staticmethod
    def _request_report_completion(db, ref, revision, complete):
        db.execute('UPDATE nlp_report_state SET queue_completion_revision=? '
                   'WHERE account_ref=? AND scan_complete<>?', (revision,ref,complete))

    def _acknowledge(self, account, owner, page):
        with self.canonical.transaction() as db:
            if ReportMaintenance._pair(db) != page.pair:
                raise ProjectionUnavailable(availability='building')
            removed = 0
            if page.receipts:
                removed = db.executemany("DELETE FROM analytics_dirty_scopes WHERE creator_account_id=? AND consumer='queue' "
                               'AND scope_kind=? AND scope_key=? AND last_change_revision=?',
                               [(account,*entry) for entry in page.receipts]).rowcount
            if page.completed or page.applied:
                db.execute('UPDATE analytics_change_heads SET queue_store_id=?,queue_ack_revision=? '
                           'WHERE creator_account_id=? AND queue_revision=? AND queue_dirty_count=0',
                           (owner,page.revision,account,page.revision))

            return removed

    def next_inactive(self, installation):
        with self.canonical.read_snapshot() as db:
            query = ('SELECT creator_account_id,queue_revision FROM analytics_change_heads '
                     'INDEXED BY analytics_inactive_queue_work WHERE queue_retirement_pending=1 ')
            order = 'ORDER BY creator_account_id LIMIT 1'
            row = None
            if self.after_inactive is not None:
                row = db.execute(query+'AND creator_account_id>? '+order,(self.after_inactive,)).fetchone()
            if row is None:
                row = db.execute(query+order).fetchone()
            self.last_inactive = row[0] if row is not None else None
            if row is None:
                return None
            account, revision = row
            active = db.execute("SELECT 1 FROM text_analysis_enrollments WHERE installation_id=? AND creator_account_id=? "
                                "AND state IN ('enabled','paused')", (installation,account)).fetchone()
            return None if active else (account,revision,ReportMaintenance._pair(db))

    def retract_inactive(self, account, revision, pair):
        ref = account_ref(account)
        with self.findings.database.transaction() as db:
            try:
                require_erasure_idle(db,ref)
            except ValueError as error:
                if error.args == ('nlp_erasure_pending',):
                    return False
                raise
            store_id = db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()[0]
            if self.findings.retract_queue_page(db, ref, PAGE_SIZE):
                return False
        return store_id

    def acknowledge_inactive(self, account, revision, pair, store_id):
        with self.canonical.transaction() as db:
            if ReportMaintenance._pair(db) != pair:
                return False
            ready = db.execute('SELECT 1 FROM analytics_change_heads WHERE creator_account_id=? AND queue_revision=? '
                               'AND findings_store_id=? AND findings_applied_revision=change_revision AND dirty_count=0',
                               (account,revision,store_id)).fetchone()
            if ready is None:
                return False
            db.execute("DELETE FROM analytics_dirty_scopes WHERE creator_account_id=? AND consumer='queue' "
                       'AND last_change_revision<=?', (account,revision))
            cleared = db.execute('UPDATE analytics_change_heads SET queue_store_id=?,queue_ack_revision=?,queue_retirement_pending=0 '
                       'WHERE creator_account_id=? AND queue_revision=? AND queue_dirty_count=0 AND dirty_count=0',
                       (store_id,revision,account,revision))
            return cleared.rowcount == 1

    def reconcile(self, account, enrollment, budget, maximum, *, connections=None, notify=None):
        ref = account_ref(account)
        count = 0
        with self.source.open_processing_scope(account, budget) as scope:
            while count < maximum:
                cut = self.clock().timestamp()
                limit = min(PAGE_SIZE,maximum-count)
                owner, position, state, sweep, old, due, expiry = self._local(ref,cut,limit,connections=connections)
                with scope.read():
                    retention = account_retention(scope.connection, account)
                    page = self._capture(scope,account,owner,position,sweep,old,due,limit,cut,enrollment,budget,
                                         state['progress_epoch'] <= 0)
                    if page and page.sources:
                        locations = [(m.location.conversation_id, key) for key, m in page.sources.items() if m]
                        if locations:
                            budget.consume(len(locations))
                            incoming = incoming_participant_times(scope.connection, account, locations)
                            page = replace(page, incoming=frozenset(key for _, key in incoming))
                self.next_expiry = expiry
                if page is None:
                    return bool(position and position['initialized'])
                if page.applied:
                    self._acknowledge(account,owner,page)
                    continue
                deadlines = {key: due.timestamp() for key, message in page.sources.items()
                             if message is not None and (due := retention.analysis_due(message.sent_at)) is not None}
                self._apply(account, ref, owner, position, state, sweep, page, cut, deadlines, connections=connections)
                if page.selection[1] == 'none':
                    if position is None or position['selection'] != self._encode(page.selection):
                        LOGGER.warning('analytics_queue_event reason_code=not_prepared')
                    return False
                if deadlines:
                    self.next_expiry = min(deadlines.values()) if expiry is None else min(expiry, *deadlines.values())
                if page.receipts or page.completed:
                    self._acknowledge(account,owner,page)
                if notify is not None and (page.completed or page.expired):
                    notify(account)
                count += max(page.visited,len(page.expired))
                if page.completed and not page.expired:
                    return page.initialized
        return page.initialized
