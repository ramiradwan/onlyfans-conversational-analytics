"""Selection mirrors and bounded claims for the enrolled findings queue."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import time
from uuid import uuid4

from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.evidence_contracts import EvidenceMessage
from app.analytics.opaque_refs import account_ref, participant_ref
from app.persistence.database import capacity_values
from app.persistence.findings_selection import remove_in
from app.nlp.contracts import SourceBinding
from app.nlp.profiles import read_profile

MAX_SOURCES = 4096
MAX_PENDING = 256
PAGE_SIZE = 64
MAX_JOB_SECONDS = 120
MAX_RECORD_STORAGE = 256 * 1024 * 1024
MAX_SNAPSHOT_STORAGE = 64 * 1024 * 1024
MAX_LOCATORS = 100_000
MAX_ACCOUNTS = 16


def account_limit_reached(db, ref):
    # A recovered selection can be rebuilt before the queue mirror exists.
    accounts = db.execute(
        'SELECT account_ref FROM nlp_accounts WHERE account_ref<>? UNION '
        "SELECT account_ref FROM nlp_report_state WHERE selection_state='selected' AND account_ref<>? LIMIT ?",
        (ref, ref, MAX_ACCOUNTS))
    return len(accounts.fetchall()) >= MAX_ACCOUNTS


def check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise ValueError('nlp_findings_deadline')


def encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def mention_outcome(record):
    # Keep one small progress value in the existing queue receipt. It is never a serving input.
    for task in record.tasks:
        payload = task.result.payload
        if payload.task == 'concept_mentions':
            if payload.outcome in ('assessed_findings', 'assessed_no_match'):
                return 'assessed'
            if payload.outcome == 'partial':
                return 'partly_read'
            return 'pending' if payload.outcome == 'unprocessed' else 'unreadable'
    return None


def source_binding(source):
    try:
        if type(source) is not EvidenceMessage:
            raise ValueError()
        source=EvidenceMessage.model_validate(source.model_dump(mode='python',warnings=False))
        json.dumps(source.model_dump(mode='json'),ensure_ascii=False).encode('utf-8',errors='strict')
        ref = source.reference()
        return SourceBinding(account_scope=ref.account_ref, source_ref=ref.message_ref,
            source_version=ref.source_version_digest.removeprefix('sha256:'),
            speaker_ref=participant_ref(source.account_id, source.sender_id))
    except Exception:
        raise ValueError('nlp_source_invalid') from None


@dataclass(frozen=True)
class Claim:
    account_ref: str
    source_ref: str
    source_version: str
    selection_epoch: int
    admission_epoch: int
    owner: str
    conversation_id: str
    message_id: str
    expires_at: float


def require_erasure_idle(db, ref):
    if (
        db.execute("PRAGMA user_version").fetchone()[0] >= 28
        and db.execute(
            "SELECT 1 FROM nlp_erasure_state WHERE account_ref=? AND phase!='complete'",
            (ref,),
        ).fetchone()
    ):
        raise ValueError("nlp_erasure_pending")


class FindingsStore:
    def __init__(self, database, *, clock=time.time, source=None):
        self.database, self.clock, self.source = database, clock, source

    def selection_token(self, account_id):
        with self.database.read() as db:
            return self._selection_token(db, account_ref(account_id))

    @staticmethod
    def _selection_token(db, ref):
        state = db.execute('SELECT selection_epoch,admission_epoch FROM nlp_accounts WHERE account_ref=?', (ref,)).fetchone()
        ledger = db.execute('SELECT selection_epoch FROM nlp_epoch_ledger WHERE account_ref=?', (ref,)).fetchone()
        erasure = db.execute('SELECT target_revision,account_wide,phase,covered_account_revision FROM nlp_erasure_state WHERE account_ref=?', (ref,)).fetchone()
        store = db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()
        return {'store': store[0], 'state': list(state) if state else None,
                'ledger': ledger[0] if ledger else None, 'erasure': list(erasure) if erasure else None}

    def select(self, account_id, profile, *, mode='enabled', expected=None, preserve_previous=False, intent=None):
        if mode not in ('enabled','paused','withdrawn','removed'):
            raise ValueError('nlp_mode_invalid')
        profile = read_profile(profile.model_dump_json())
        ref = account_ref(account_id)
        with self.database.transaction() as db:
            self._select_in(db, ref, profile, mode=mode, expected=expected, preserve_previous=preserve_previous, intent=intent)

    def _select_in(self, db, ref, profile, *, mode, expected=None, preserve_previous=False, intent=None):
        require_erasure_idle(db, ref)
        if expected is not None and self._selection_token(db, ref) != expected:
            raise ValueError('nlp_selection_stale')
        state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
        ledger = db.execute(
            "SELECT selection_epoch FROM nlp_epoch_ledger WHERE account_ref=?",
            (ref,),
        ).fetchone()
        epoch = (
            max(
                state["selection_epoch"] if state else 0, ledger[0] if ledger else 0
            )
            + 1
        )
        db.execute(
            "INSERT INTO nlp_epoch_ledger VALUES(?,?) ON CONFLICT(account_ref) DO UPDATE SET selection_epoch=excluded.selection_epoch",
            (ref, epoch),
        )
        if state is None:
            if (capacity_values(db, 'analytics_capacity')['account_rows'] >= MAX_ACCOUNTS
                    or account_limit_reached(db, ref)):
                raise ValueError('nlp_account_limit')
            db.execute(
                "INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,?,?,?)",
                (ref, profile.model_dump_json(), epoch, mode),
            )
        else:
            if (preserve_previous and
                    read_profile(state['profile_json']).identity_digest() != profile.identity_digest()):
                db.execute('UPDATE nlp_accounts SET previous_profile_json=profile_json WHERE account_ref=?', (ref,))
            db.execute(
                "UPDATE nlp_accounts SET profile_json=?,selection_epoch=?,"
                "admission_epoch=admission_epoch+1,"
                "queue_epoch=queue_epoch+1,mode=? WHERE account_ref=?",
                (profile.model_dump_json(), epoch, mode, ref),
            )
            db.execute('DELETE FROM nlp_jobs WHERE account_ref=?',(ref,))
        if intent is not None:
            db.execute('UPDATE nlp_accounts SET dependency_intent=? WHERE account_ref=?', (intent, ref))
        db.execute('INSERT INTO nlp_literal_accounts SELECT ?,? WHERE NOT EXISTS '
                   '(SELECT 1 FROM nlp_literal_accounts WHERE account_ref=?)', (ref, uuid4().hex, ref))

    def selection_completed(self, account_id, intent, digest):
        with self.database.read() as db:
            row = db.execute('SELECT dependency_intent,profile_json FROM nlp_accounts WHERE account_ref=?', (account_ref(account_id),)).fetchone()
        return bool(row and row['dependency_intent'] == intent and
                    read_profile(row['profile_json']).identity_digest() == digest)

    def reconcile_enrollment(self, account_id, *, canonical_store_id, current, profile):
        from app.models.text_analysis_enrollment import CurrentEnrollment
        if (type(current) is not CurrentEnrollment or current.creator_account_id != account_id
                or type(canonical_store_id) is not str or not 1 <= len(canonical_store_id) <= 512):
            raise ValueError('nlp_enrollment_binding_invalid')
        current = CurrentEnrollment.model_validate(current.model_dump())
        if current.enrollment_id is None:
            if profile is not None or current.state != 'retired':
                raise ValueError('nlp_enrollment_binding_invalid')
            profile_sha = None
        else:
            if profile is None or not current.capsule_available or current.state not in ('enabled', 'paused'):
                raise ValueError('nlp_enrollment_profile_unavailable')
            profile = read_profile(profile.model_dump_json())
            profile_sha = profile.identity_digest()
        binding = digest({'current': current.model_dump(), 'profile': profile_sha})
        ref = account_ref(account_id)
        with self.database.transaction() as db:
            require_erasure_idle(db, ref)
            old = db.execute('SELECT * FROM nlp_enrollment_reconciliation WHERE account_ref=?', (ref,)).fetchone()
            if old is not None:
                if old['canonical_store_id'] != canonical_store_id or old['mode_version'] > current.mode_version:
                    raise ValueError('nlp_enrollment_reconciliation_stale')
                if old['mode_version'] == current.mode_version:
                    if old['binding_sha256'] != binding:
                        raise ValueError('nlp_enrollment_reconciliation_conflict')
                    return False
                if (old['enrollment_id'] == current.enrollment_id and current.enrollment_id is not None
                        and old['profile_sha256'] != profile_sha):
                    raise ValueError('nlp_enrollment_reconciliation_conflict')
            state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?', (ref,)).fetchone()
            if current.enrollment_id is None:
                if state is not None and state['mode'] in ('enabled', 'paused'):
                    self._mode_in(db, ref, 'paused')
            elif old is not None and old['enrollment_id'] == current.enrollment_id:
                if state is None or read_profile(state['profile_json']).identity_digest() != profile_sha:
                    raise ValueError('nlp_enrollment_projection_changed')
                if state['mode'] in ('removed', 'withdrawn'):
                    raise ValueError('nlp_enrollment_projection_unavailable')
                self._mode_in(db, ref, current.state)
            else:
                self._select_in(db, ref, profile, mode=current.state, preserve_previous=True)
            db.execute('INSERT INTO nlp_enrollment_reconciliation VALUES(?,?,?,?,?,?) '
                'ON CONFLICT(account_ref) DO UPDATE SET enrollment_id=excluded.enrollment_id,'
                'mode_version=excluded.mode_version,profile_sha256=excluded.profile_sha256,binding_sha256=excluded.binding_sha256',
                (ref, canonical_store_id, current.enrollment_id, current.mode_version, profile_sha, binding))
            return True

    def selected_profiles(self):
        """Referenced current/rollback closures; callers separately fence retention."""
        with self.database.read() as db:
            rows = db.execute('SELECT account_ref,profile_json,previous_profile_json,mode FROM nlp_accounts').fetchall()
        return [dict(row) for row in rows]

    def withdraw_profile(self, profile_sha256):
        with self.database.transaction() as db:
            for row in db.execute('SELECT account_ref,profile_json,mode FROM nlp_accounts').fetchall():
                if (row['mode'] not in ('withdrawn', 'removed') and
                        read_profile(row['profile_json']).identity_digest() == profile_sha256):
                    db.execute("UPDATE nlp_accounts SET mode='withdrawn',admission_epoch=admission_epoch+1,"
                        'queue_epoch=queue_epoch+1 '
                        'WHERE account_ref=?', (row['account_ref'],))
                    db.execute('DELETE FROM nlp_jobs WHERE account_ref=?', (row['account_ref'],))

    def mode(self, account_id, mode):
        if mode not in ('enabled','paused','withdrawn','removed'):
            raise ValueError('nlp_mode_invalid')
        if mode == 'removed' and self.source is not None:
            # Commit the veto first. Losing the scheduling mirror cannot undo it.
            with self.source.history.database.transaction() as db:
                remove_in(db, account_id)
        with self.database.transaction() as db:
            self._mode_in(db, account_ref(account_id), mode)

    @staticmethod
    def _mode_in(db, ref, mode):
        require_erasure_idle(db, ref)
        state = db.execute('SELECT mode FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
        if state is None:
            raise ValueError('nlp_account_missing')
        if state[0] == mode:
            return
        if state[0] in ('withdrawn', 'removed') and mode not in ('withdrawn', 'removed'):
            # Only a new selection leaves these modes, so the selection epoch always moves.
            raise ValueError('nlp_account_unavailable')
        invalidates = mode in ('withdrawn','removed') or state[0] in ('withdrawn','removed')
        db.execute('UPDATE nlp_accounts SET mode=?,admission_epoch=admission_epoch+1,'
            'queue_epoch=queue_epoch+? '
            'WHERE account_ref=?',(mode,int(invalidates),ref))
        db.execute("UPDATE nlp_jobs SET state='pending',owner=NULL,expires_at=NULL WHERE account_ref=? AND state='running'",(ref,))
    def state(self, account_id, *, connections=None):
        with self.database.read(connections=connections) as db:
            row = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(account_ref(account_id),)).fetchone()
            if row is None:
                raise ValueError('nlp_account_missing')
            return dict(row)

    def retry(self, account_id, source_ref):
        """An explicit retry invalidates current availability, never old manifests."""
        ref=account_ref(account_id)
        with self.database.transaction() as db:
            require_erasure_idle(db, ref)
            state=db.execute('SELECT mode FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
            if state is None or state[0]!='enabled':
                raise ValueError('nlp_retry_unavailable')
            pending=db.execute("SELECT count(*) FROM nlp_jobs INDEXED BY nlp_jobs_active_lane WHERE account_ref=? AND state IN ('pending','running')",(ref,)).fetchone()[0]
            if pending>=MAX_PENDING:
                raise ValueError('nlp_queue_full')
            changed=db.execute("UPDATE nlp_jobs SET state='pending',record_digest=NULL,mention_outcome=NULL,owner=NULL,expires_at=NULL,recoveries=0,terminal_reason='' "
                "WHERE account_ref=? AND source_ref=? AND state IN ('done','abandoned') "
                "AND integrity_reason IS NULL",(ref,source_ref)).rowcount
            if changed:
                db.execute('UPDATE nlp_accounts SET queue_epoch=queue_epoch+1 WHERE account_ref=?',(ref,))
            return bool(changed)

    def abandon(self, claim, reason):
        if reason not in ('unsupported_input','interrupted','record_limit'):
            raise ValueError('nlp_terminal_reason_invalid')
        with self.database.transaction() as db:
            if not self._valid_claim(db,claim):
                raise ValueError('nlp_claim_stale')
            db.execute("UPDATE nlp_jobs SET state='abandoned',terminal_reason=?,expires_at=NULL WHERE account_ref=? AND source_ref=?",
                (reason,claim.account_ref,claim.source_ref))
            db.execute('UPDATE nlp_accounts SET queue_epoch=queue_epoch+1 WHERE account_ref=?',(claim.account_ref,))

    def contain_invalid(self, claim, reason):
        with self.database.transaction() as db:
            if not self._valid_claim(db, claim):
                raise ValueError('nlp_claim_stale')
            db.execute("UPDATE nlp_jobs SET state='abandoned',terminal_reason='',integrity_reason=?,"
                       "owner=NULL,expires_at=NULL,record_digest=NULL WHERE account_ref=? AND source_ref=?",
                       (reason, claim.account_ref, claim.source_ref))
            db.execute('UPDATE nlp_accounts SET queue_epoch=queue_epoch+1 WHERE account_ref=?',(claim.account_ref,))

    def apply_queue_page(self, db, state, sources, expired, cut, *, conversation, reset):
        ref = state['account_ref']
        changed = False
        remaining = 0
        for key in expired:
            if db.execute('SELECT 1 FROM nlp_sources WHERE account_ref=? AND source_ref=? AND queue_valid_until<=?',
                          (ref,key,cut)).fetchone():
                self._delete_queue_source(db,ref,key)
                changed = True
        for key, message in sources.items():
            binding = source_binding(message) if message is not None else None
            existing = db.execute('SELECT source_ref,source_version,speaker_ref,seen_epoch,queue_valid_until '
                                  'FROM nlp_sources INDEXED BY nlp_queue_message WHERE account_ref=? AND message_id=?',
                                  (ref,key)).fetchall() if binding is not None or conversation is None else db.execute(
                'SELECT source_ref,source_version,speaker_ref,seen_epoch,queue_valid_until FROM nlp_sources '
                'INDEXED BY nlp_queue_conversation WHERE account_ref=? AND conversation_id=? AND message_id=?',
                (ref,conversation,key)).fetchall()
            old = None
            for row in existing:
                if binding is not None and row['source_ref'] == binding.source_ref:
                    old = row
                else:
                    self._delete_queue_source(db,ref,row['source_ref'])
                    changed = True
            if binding is None:
                continue
            if binding.account_scope != ref:
                raise ValueError('nlp_scan_page_invalid')
            expires = message.sent_at.timestamp() + PARTICIPANT_ANALYTICS_MAX_DAYS*86400
            version_changed = old is None or tuple(old)[1:3] != (binding.source_version,binding.speaker_ref)
            if old is not None and (version_changed or reset):
                changed |= bool(db.execute('DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?',
                                           (ref,binding.source_ref)).rowcount)
            if not version_changed and old['seen_epoch'] == state['scan_epoch'] and old['queue_valid_until'] == expires:
                continue
            if old is None:
                # The writer owns this page. Recheck at the limit because
                # deleting expired or displaced locators can release capacity.
                if remaining <= 0:
                    remaining = MAX_LOCATORS - capacity_values(db, 'analytics_capacity')['source_rows']
                    if remaining <= 0:
                        raise ValueError('nlp_locator_storage_limit')
                remaining -= 1
            lane = 'live' if message.sent_at.timestamp() >= cut-86400 else 'backfill'
            fields = (binding.source_version,binding.speaker_ref,state['scan_epoch'],lane,self._source_metadata(message),expires)
            if old is None:
                db.execute('INSERT INTO nlp_sources(source_version,speaker_ref,seen_epoch,lane,read_metadata,queue_valid_until,'
                           'account_ref,source_ref,conversation_id,message_id) VALUES(?,?,?,?,?,?,?,?,?,?)',
                           (*fields,ref,binding.source_ref,message.location.conversation_id,key))
            else:
                db.execute('UPDATE nlp_sources SET source_version=?,speaker_ref=?,seen_epoch=?,lane=?,read_metadata=?,'
                           'queue_valid_until=? WHERE account_ref=? AND source_ref=?', (*fields,ref,binding.source_ref))
            changed = True
        return changed

    @staticmethod
    def _delete_queue_source(db, ref, key):
        db.execute('DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?',(ref,key))
        db.execute('DELETE FROM nlp_sources WHERE account_ref=? AND source_ref=?',(ref,key))

    @classmethod
    def retract_queue_page(cls, db, ref, limit):
        # The position is the recovery anchor until both locator and job tables are empty.
        for table in ('nlp_jobs', 'nlp_sources'):
            removed = db.execute(f'DELETE FROM {table} WHERE account_ref=? AND source_ref IN '
                                 f'(SELECT source_ref FROM {table} WHERE account_ref=? LIMIT ?)',
                                 (ref, ref, limit)).rowcount
            if removed == limit:
                return True
        cls._forget_position(db, ref)
        return False

    @staticmethod
    def _forget_position(db, ref):
        db.execute('DELETE FROM nlp_queue_positions WHERE account_ref=?',(ref,))
        db.execute("UPDATE nlp_accounts SET scan_complete=0,"
                   'queue_epoch=queue_epoch+1 '
                   'WHERE account_ref=? AND NOT EXISTS(SELECT 1 FROM nlp_sources WHERE account_ref=?)', (ref,ref))

    @staticmethod
    def _source_metadata(source):
        return encoded({'reference': source.reference().model_dump(mode='json'),
                        'direction': source.direction, 'location': source.location.model_dump(mode='json')}).decode()

    def _fill(self, db, ref):
        try:
            require_erasure_idle(db, ref)
        except ValueError:
            return
        state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
        if state is None:
            raise ValueError('nlp_account_missing')
        pending = db.execute("SELECT count(*) FROM nlp_jobs INDEXED BY nlp_jobs_active_lane WHERE account_ref=? AND state IN ('pending','running')",(ref,)).fetchone()[0]
        for lane in ('live','backfill'):
            waiting=db.execute('SELECT s.source_ref FROM nlp_sources s INDEXED BY nlp_sources_unqueued '
                'WHERE account_ref=? AND seen_epoch=? AND lane=? AND has_job=0 '
                'ORDER BY source_ref LIMIT 1',(ref,state['scan_epoch'],lane)).fetchone()
            represented=db.execute("SELECT 1 FROM nlp_jobs INDEXED BY nlp_jobs_active_lane WHERE account_ref=? AND lane=? AND state IN ('pending','running') LIMIT 1",(ref,lane)).fetchone()
            if waiting is not None and represented is None:
                if pending>=MAX_PENDING:
                    victim=db.execute("SELECT source_ref FROM nlp_jobs INDEXED BY nlp_jobs_pending_source WHERE account_ref=? AND lane!=? AND state='pending' ORDER BY source_ref DESC LIMIT 1",(ref,lane)).fetchone()
                    if victim is None:
                        continue
                    db.execute('DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?',(ref,victim[0]))
                    pending-=1
                db.execute("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,state,lane) "
                    "SELECT account_ref,source_ref,source_version,?,?,'pending',lane FROM nlp_sources WHERE account_ref=? AND source_ref=?",
                    (state['selection_epoch'],state['admission_epoch'],ref,waiting['source_ref']))
                pending+=1
        missing = db.execute('SELECT s.* FROM nlp_sources s INDEXED BY nlp_sources_unqueued '
            'WHERE account_ref=? AND seen_epoch=? AND has_job=0 '
            'ORDER BY lane DESC,source_ref LIMIT ?',(ref,state['scan_epoch'],max(0,MAX_PENDING-pending))).fetchall()
        db.executemany("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,state,lane) VALUES(?,?,?,?,?,'pending',?)",
            [(ref,r['source_ref'],r['source_version'],state['selection_epoch'],state['admission_epoch'],r['lane']) for r in missing])

    def has_pending_work(self, account_id, *, connections=None):
        with self.database.read(connections=connections) as db:
            return db.execute("SELECT 1 FROM nlp_jobs INDEXED BY nlp_jobs_active_lane WHERE account_ref=? "
                              "AND state IN ('pending','running') LIMIT 1", (account_ref(account_id),)).fetchone() is not None

    def claim(self, account_id, *, deadline_seconds=MAX_JOB_SECONDS, connections=None):
        if not 1 <= deadline_seconds <= MAX_JOB_SECONDS:
            raise ValueError('nlp_deadline_invalid')
        ref, now = account_ref(account_id), self.clock()
        with self.database.transaction(connections=connections) as db:
            try:
                require_erasure_idle(db, ref)
            except ValueError:
                return None
            expired = db.execute("SELECT * FROM nlp_jobs INDEXED BY nlp_one_running_job WHERE state='running' AND expires_at<=?",(now,)).fetchall()
            for row in expired:
                db.execute("UPDATE nlp_jobs SET state=?,terminal_reason=?,recoveries=recoveries+1,owner=NULL,expires_at=NULL WHERE account_ref=? AND source_ref=?",
                    ('pending' if row['recoveries'] == 0 else 'abandoned',
                     '' if row['recoveries']==0 else 'interrupted',row['account_ref'],row['source_ref']))
            for ref_changed in {r['account_ref'] for r in expired}:
                db.execute('UPDATE nlp_accounts SET queue_epoch=queue_epoch+1 WHERE account_ref=?',(ref_changed,))
            self._fill(db,ref)
            if db.execute("SELECT 1 FROM nlp_jobs INDEXED BY nlp_one_running_job WHERE state='running'").fetchone():
                return None
            state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=? AND NOT EXISTS('
                               'SELECT 1 FROM nlp_queue_positions WHERE account_ref=nlp_accounts.account_ref AND initialized=0)',
                               (ref,)).fetchone()
            if state is None or state['mode'] != 'enabled':
                return None
            lane = 'backfill' if state['live_claims'] >= 3 else 'live'
            row = db.execute("SELECT j.*,s.conversation_id,s.message_id FROM nlp_jobs j INDEXED BY nlp_jobs_pending_source CROSS JOIN nlp_sources s USING(account_ref,source_ref) "
                "WHERE j.account_ref=? AND j.state='pending' ORDER BY (j.lane=? ) DESC,j.source_ref LIMIT 1",(ref,lane)).fetchone()
            if row is None:
                return None
            owner = uuid4().hex
            db.execute("UPDATE nlp_jobs SET state='running',owner=?,expires_at=?,admission_epoch=? WHERE account_ref=? AND source_ref=?",
                (owner,now+deadline_seconds,state['admission_epoch'],ref,row['source_ref']))
            db.execute('UPDATE nlp_accounts SET live_claims=? WHERE account_ref=?',
                (state['live_claims']+1 if row['lane']=='live' else 0,ref))
            return Claim(ref,row['source_ref'],row['source_version'],state['selection_epoch'],state['admission_epoch'],
                owner,row['conversation_id'],row['message_id'],now+deadline_seconds)

    def valid_claim(self, claim, *, connections=None):
        with self.database.read(connections=connections) as db:
            return self._valid_claim(db,claim)

    def release(self, claim):
        """Release a cancelled, still-live claim without changing saved findings."""
        with self.database.transaction() as db:
            db.execute("UPDATE nlp_jobs SET state='pending',owner=NULL,expires_at=NULL "
                "WHERE account_ref=? AND source_ref=? AND state='running' AND owner=? AND expires_at>?",
                (claim.account_ref,claim.source_ref,claim.owner,self.clock()))

    def finish_claim(self, claim, record_digest, outcome, *, connections=None):
        """Mark a still-owned claim done with the digest of its committed canonical record."""
        with self.database.transaction(connections=connections) as db:
            if not self._valid_claim(db, claim):
                return False
            changed = db.execute("UPDATE nlp_jobs SET state='done',record_digest=?,mention_outcome=?,owner=NULL,expires_at=NULL,"
                "terminal_reason='' WHERE account_ref=? AND source_ref=? AND state='running' AND owner=? AND expires_at>?",
                (record_digest,outcome,claim.account_ref,claim.source_ref,claim.owner,self.clock())).rowcount
            if changed:
                db.execute('UPDATE nlp_accounts SET queue_epoch=queue_epoch+1 '
                    'WHERE account_ref=?',(claim.account_ref,))
            return bool(changed)

    def _valid_claim(self, db, claim):
        try:
            require_erasure_idle(db, claim.account_ref)
        except ValueError:
            return False
        row = db.execute("SELECT j.*,a.mode,a.selection_epoch AS epoch,a.admission_epoch AS admission FROM nlp_jobs j "
            'JOIN nlp_accounts a USING(account_ref) WHERE j.account_ref=? AND j.source_ref=?',
            (claim.account_ref,claim.source_ref)).fetchone()
        return bool(row and row['state']=='running' and row['owner']==claim.owner and row['expires_at']>self.clock()
            and row['mode']=='enabled' and row['epoch']==claim.selection_epoch and row['admission']==claim.admission_epoch
            and row['source_version']==claim.source_version)
