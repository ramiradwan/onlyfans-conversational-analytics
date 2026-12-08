"""Bounded optional findings, claims and immutable publication inputs."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from functools import lru_cache, partial
import hashlib
import json
import time
from uuid import uuid4

from app.analytics.errors import ProjectionUnavailable
from app.analytics.identity import CanonicalIdentity
from app.analytics.evidence_contracts import EvidenceMessage
from app.analytics.opaque_refs import account_ref, participant_ref
from app.analytics.nlp_record_validation import validate_source_bound_record
from app.nlp import v2
from app.nlp.contracts import SourceBinding
from app.nlp.profiles import TASK_CONTRACTS, read_profile

MAX_SOURCES = 4096
MAX_PENDING = 256
PAGE_SIZE = 64
MAX_JOB_SECONDS = 120
MAX_RECORD_STORAGE = 256 * 1024 * 1024
MAX_SNAPSHOT_STORAGE = 64 * 1024 * 1024
MAX_LOCATORS = 100_000
MAX_ACCOUNTS = 16
VERIFICATION_SECONDS = 30


def check_deadline(deadline):
    if time.monotonic() >= deadline:
        raise ValueError('nlp_findings_deadline')


def encoded(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def findings_scan_identity(revision, content_digest):
    return encoded(['exclude-supported-system.v1', revision, content_digest]).decode()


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


def inventory_digest(db, ref, deadline=None, *, check=None):
    deadline=time.monotonic()+VERIFICATION_SECONDS if deadline is None else deadline
    result = hashlib.sha256(b'nlp-source-inventory.v1\0')
    for row in db.execute('SELECT source_ref,source_version,speaker_ref FROM nlp_sources WHERE account_ref=? ORDER BY source_ref',(ref,)):
        check_deadline(deadline)
        if check is not None:
            check()
        raw = encoded(tuple(row))
        result.update(len(raw).to_bytes(8,'big'))
        result.update(raw)
    return result.hexdigest()


def effective_config(base_config, snapshot_id):
    return 'sha256:' + digest({'schema':'analytics-findings-input.v1',
        'base_config':base_config, 'snapshot':snapshot_id})


@dataclass(frozen=True)
class FrozenFindings:
    account_ref: str
    snapshot_id: str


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


def _record_parts(db, profile, profile_key, record_key, raw, *, decoded=None):
    """Read the fields from current bytes after verifying their record and full profile."""
    if raw is None or hashlib.sha256(raw).hexdigest() != record_key:
        raise ValueError('nlp_record_invalid')
    frame = bytes(raw)
    checks = getattr(db, 'record_checks', None)
    if checks is not None:
        keys, lock = checks
        key = (profile_key, record_key)
        with lock:
            known = key in keys
        if known and decoded is None:
            current = json.loads(frame)
            return current['source'], [task['result'] for task in current['tasks']]

    record = v2.read_profile_record(profile, frame)
    if decoded is not None:
        decoded[record_key] = record
    if checks is not None and not known:
        # A noncanonical older frame can omit defaults. It goes through its
        # original decoder each time, so result digests include those defaults.
        from app.nlp.profiles import canonical_bytes
        if frame == canonical_bytes(record):
            with lock:
                keys[key] = None
                if len(keys) > 16_384:
                    del keys[next(iter(keys))]
    return record.source.model_dump(mode='json'), [task.result.model_dump(mode='json') for task in record.tasks]


def checked_snapshot(db, binding, *, verify_records=True, deadline=None, decoded_records=None, verify_origins=True):
    """Verify immutable stored bytes, without granting live source access."""
    deadline = min(
        deadline if deadline is not None else float("inf"),
        time.monotonic() + VERIFICATION_SECONDS,
    )
    row = db.execute('SELECT document FROM nlp_snapshots WHERE account_ref=? AND snapshot_id=?',
        (binding.account_ref, binding.snapshot_id)).fetchone()
    if row is None or hashlib.sha256(bytes(row[0])).hexdigest() != binding.snapshot_id:
        raise ValueError('nlp_snapshot_invalid')
    value = json.loads(row[0])
    snapshot = v2.decode_snapshot(encoded(value['snapshot']))
    if snapshot.account_scope != binding.account_ref:
        raise ValueError('nlp_snapshot_invalid')
    if verify_origins:
        from app.analytics.nlp_contribution_origins import require_snapshot_origins
        require_snapshot_origins(db, binding.account_ref, value['records'], check=lambda: check_deadline(deadline))
    for task in snapshot.tasks:
        if digest(value['coverage'][task.task]) != task.coverage_sha256:
            raise ValueError('nlp_snapshot_coverage_invalid')
    seen=set()
    keys = value['records'] if verify_records else ()
    profile_key = snapshot.profile.identity_digest() if keys else None
    for start in range(0, len(keys), PAGE_SIZE):
        check_deadline(deadline)
        page = keys[start:start + PAGE_SIZE]
        records = db.execute('SELECT wanted.value,r.document FROM json_each(?) wanted '
                             'LEFT JOIN nlp_records r ON r.account_ref=? AND r.record_digest=wanted.value',
                             (json.dumps(page), binding.account_ref))
        for record_digest, raw in records:
            check_deadline(deadline)
            source, _ = _record_parts(db, snapshot.profile, profile_key, record_digest, raw, decoded=decoded_records)
            if source['account_scope'] != binding.account_ref or source['source_ref'] in seen:
                raise ValueError('nlp_snapshot_source_invalid')
            seen.add(source['source_ref'])
    return value


def require_current_snapshot(
    db, binding, canonical=None, *, verify_records=True, deadline=None
):
    """Fence local findings revisions; callers separately admit live sources."""
    require_erasure_idle(db, binding.account_ref)
    value = checked_snapshot(
        db, binding, verify_records=verify_records, deadline=deadline
    )
    state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?', (binding.account_ref,)).fetchone()
    snapshot = value['snapshot']
    if (state is None or state['mode'] in ('withdrawn','removed')
        or state['selection_epoch'] != value['selection_epoch']
        or state['completion_revision'] != snapshot['completion_revision']
        or state['availability_revision'] != snapshot['availability_revision']
        or state['inventory_digest'] != snapshot['source_validity_sha256']
        or read_profile(state['profile_json']).identity_digest() !=
            read_profile(encoded(snapshot['profile'])).identity_digest()

        or (canonical is not None and (canonical.revision != snapshot['canonical_revision']
            or canonical.content_digest != value['canonical_content_digest']))):
        raise ValueError('nlp_snapshot_stale')
    return value


def bind_generation(db, generation_id, binding, base_config, canonical):
    require_current_snapshot(db, binding, canonical, verify_records=False)
    db.execute('INSERT INTO nlp_generation_refs VALUES(?,?,?,?)',
        (generation_id,binding.account_ref,binding.snapshot_id,base_config))


def check_generation(
    db, generation, *, current=False, verify_records=True, deadline=None, decoded_records=None, verify_origins=True
):
    if db.execute('PRAGMA user_version').fetchone()[0] < 26:
        if '+nlp.snapshot.v1' in generation['pipeline_revision']:
            raise ValueError('nlp_generation_schema_missing')
        return
    row = db.execute('SELECT * FROM nlp_generation_refs WHERE generation_id=?',
        (generation['generation_id'],)).fetchone()
    if row is None:
        if '+nlp.snapshot.v1' in generation['pipeline_revision']:
            raise ValueError('nlp_generation_binding_missing')
        return
    if '+nlp.snapshot.v1' not in generation['pipeline_revision']:
        raise ValueError('nlp_generation_binding_unexpected')
    binding = FrozenFindings(row['account_ref'],row['snapshot_id'])
    if (row['account_ref'] != generation['creator_account_id'] or
        effective_config(row['base_config'],row['snapshot_id']) != generation['pipeline_config_digest']):
        raise ValueError('nlp_generation_binding_invalid')
    canonical = CanonicalIdentity(generation['canonical_revision'],generation['canonical_content_digest'])
    value = (
        require_current_snapshot(
            db, binding, canonical, verify_records=verify_records, deadline=deadline
        )
        if current
        else checked_snapshot(
            db, binding, verify_records=verify_records, deadline=deadline, decoded_records=decoded_records, verify_origins=verify_origins
        )
    )
    if (value['snapshot']['canonical_revision'] != canonical.revision or
            value['canonical_content_digest'] != canonical.content_digest):
        raise ValueError('nlp_generation_source_invalid')
    return value


def require_erasure_idle(db, ref):
    if (
        db.execute("PRAGMA user_version").fetchone()[0] >= 28
        and db.execute(
            "SELECT 1 FROM nlp_erasure_state WHERE account_ref=? AND phase!='complete'",
            (ref,),
        ).fetchone()
    ):
        raise ValueError("nlp_erasure_pending")


class FindingsRetracted(ProjectionUnavailable):
    """A findings-bound generation whose selection is no longer the account's current one."""

    def __init__(self):
        super().__init__(availability='building')


@dataclass(frozen=True)
class ServedSelection:
    """The selection a findings-bound generation was frozen under."""
    account_ref: str
    selection_epoch: int
    profile_sha256: str


@lru_cache(maxsize=64)
def _profile_sha256(raw):
    return read_profile(raw).identity_digest()


def require_servable(selection, state, withdrawals):
    """Allow a findings-bound generation only while its selection is the account's current one.

    Every selection moves the epoch. The profile comparison also refuses a profile
    write that did not move it. The withdrawal set is read from the authority.
    """
    try:
        servable = (state is not None and state['profile_json'] is not None
            and state['mode'] not in ('withdrawn', 'removed')
            and state['selection_epoch'] == selection.selection_epoch
            and _profile_sha256(state['profile_json']) == selection.profile_sha256
            and selection.profile_sha256 not in withdrawals)
    except Exception:
        servable = False
    if not servable:
        raise FindingsRetracted()


# Entry reads the active generation, its frozen selection and the account row in one
# statement, so they come from one snapshot. The final read needs only the account row.
_SERVED_ACCOUNT = ('a.account_ref AS served_account,a.mode AS served_mode,'
                   'a.selection_epoch AS served_epoch,a.profile_json AS served_profile')
SERVED_ENTRY = ('SELECT g.*,r.snapshot_id AS served_snapshot,'
    "json_extract(CAST(s.document AS TEXT),'$.selection_epoch','$.snapshot.profile') AS served_selection,"
    + _SERVED_ACCOUNT + ' FROM projection_generations g '
    'LEFT JOIN nlp_generation_refs r ON r.generation_id=g.generation_id '
    'LEFT JOIN nlp_snapshots s ON s.account_ref=r.account_ref AND s.snapshot_id=r.snapshot_id '
    'LEFT JOIN nlp_accounts a ON a.account_ref=g.creator_account_id '
    "WHERE g.creator_account_id=? AND g.status='active'")
SERVED_FINAL = ('SELECT g.*,' + _SERVED_ACCOUNT + ' FROM projection_generations g '
    'LEFT JOIN nlp_accounts a ON a.account_ref=g.creator_account_id '
    "WHERE g.creator_account_id=? AND g.status='active'")


def served_selection(row):
    """The selection of a SERVED_ENTRY row's generation, or None when it carries no findings.

    A findings generation without a readable binding is unavailable.
    """
    findings = '+nlp.snapshot.v1' in row['pipeline_revision']
    if not findings and row['served_snapshot'] is None:
        return None
    try:
        epoch, profile = json.loads(row['served_selection'])
        selection = ServedSelection(row['creator_account_id'], epoch, _profile_sha256(encoded(profile)))
    except Exception:
        raise ProjectionUnavailable() from None
    if not findings or type(epoch) is not int:
        raise ProjectionUnavailable()
    return selection


def served_state(row):
    """The account row a SERVED_ENTRY or SERVED_FINAL statement read."""
    if row['served_account'] is None:
        return None
    return {'mode': row['served_mode'], 'selection_epoch': row['served_epoch'],
            'profile_json': row['served_profile']}


def authority_withdrawals():
    """The dependency authority's withdrawal set, read without its gate.

    An unreadable authority serves no findings-bound generation.
    """
    from app.analytics.licensed_pipeline import _auth_store
    from app.core.config import settings
    from app.persistence.nlp_dependencies import DependencyPersistence
    try:
        with _auth_store(str(settings.auth_database_path.resolve())).database.read() as db:
            return frozenset(DependencyPersistence._authority(db)['withdrawals'])
    except Exception:
        raise FindingsRetracted() from None


class FindingsStore:
    def __init__(self, database, *, clock=time.time):
        self.database, self.clock = database, clock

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
            if db.execute('SELECT count(*) FROM nlp_accounts').fetchone()[0] >= MAX_ACCOUNTS:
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
                "admission_epoch=admission_epoch+1,availability_revision=availability_revision+1,"
                "notification_revision=notification_revision+1,mode=? WHERE account_ref=?",
                (profile.model_dump_json(), epoch, mode, ref),
            )
            db.execute('DELETE FROM nlp_jobs WHERE account_ref=?',(ref,))
        if intent is not None:
            db.execute('UPDATE nlp_accounts SET dependency_intent=? WHERE account_ref=?', (intent, ref))
        from app.analytics.nlp_literals import ensure_namespace, LiteralUnavailable
        try:
            ensure_namespace(db, ref)
        except LiteralUnavailable:
            pass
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
                        'availability_revision=availability_revision+1,notification_revision=notification_revision+1 '
                        'WHERE account_ref=?', (row['account_ref'],))
                    db.execute('DELETE FROM nlp_jobs WHERE account_ref=?', (row['account_ref'],))

    def mode(self, account_id, mode):
        if mode not in ('enabled','paused','withdrawn','removed'):
            raise ValueError('nlp_mode_invalid')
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
            'availability_revision=availability_revision+?,notification_revision=notification_revision+? '
            'WHERE account_ref=?',(mode,int(invalidates),int(invalidates),ref))
        db.execute("UPDATE nlp_jobs SET state='pending',owner=NULL,expires_at=NULL WHERE account_ref=? AND state='running'",(ref,))
    def state(self, account_id):
        with self.database.read() as db:
            row = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(account_ref(account_id),)).fetchone()
            if row is None:
                raise ValueError('nlp_account_missing')
            return dict(row)

    def invalidate_source(self, account_id, source_ref):
        ref=account_ref(account_id)
        with self.database.transaction() as db:
            db.execute('DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?',(ref,source_ref))
            changed=db.execute('DELETE FROM nlp_sources WHERE account_ref=? AND source_ref=?',(ref,source_ref)).rowcount
            if changed:
                db.execute('UPDATE nlp_accounts SET inventory_digest=?,availability_revision=availability_revision+1,'
                    'notification_revision=notification_revision+1 WHERE account_ref=?',(inventory_digest(db,ref),ref))

    def retry(self, account_id, source_ref):
        """An explicit retry invalidates current availability, never old manifests."""
        ref=account_ref(account_id)
        with self.database.transaction() as db:
            require_erasure_idle(db, ref)
            state=db.execute('SELECT mode FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
            if state is None or state[0]!='enabled':
                raise ValueError('nlp_retry_unavailable')
            pending=db.execute("SELECT count(*) FROM nlp_jobs WHERE account_ref=? AND state IN ('pending','running')",(ref,)).fetchone()[0]
            if pending>=MAX_PENDING:
                raise ValueError('nlp_queue_full')
            changed=db.execute("UPDATE nlp_jobs SET state='pending',record_digest=NULL,owner=NULL,expires_at=NULL,recoveries=0,terminal_reason='' "
                "WHERE account_ref=? AND source_ref=? AND state IN ('done','abandoned')",(ref,source_ref)).rowcount
            if changed:
                db.execute('UPDATE nlp_accounts SET availability_revision=availability_revision+1,'
                    'notification_revision=notification_revision+1 WHERE account_ref=?',(ref,))
            return bool(changed)

    def abandon(self, claim, reason):
        if reason not in ('unsupported_input','interrupted','record_limit'):
            raise ValueError('nlp_terminal_reason_invalid')
        with self.database.transaction() as db:
            if not self._valid_claim(db,claim):
                raise ValueError('nlp_claim_stale')
            db.execute("UPDATE nlp_jobs SET state='abandoned',terminal_reason=?,expires_at=NULL WHERE account_ref=? AND source_ref=?",
                (reason,claim.account_ref,claim.source_ref))
            db.execute('UPDATE nlp_accounts SET availability_revision=availability_revision+1,'
                'notification_revision=notification_revision+1 WHERE account_ref=?',(claim.account_ref,))

    def reconcile_page(self, account_id, canonical, sources, cursor, *, complete):
        """Commit one bounded page; unfinished scans never claim full coverage."""
        if len(sources) > PAGE_SIZE:
            raise ValueError('nlp_page_limit')
        ref = account_ref(account_id)
        identity = findings_scan_identity(canonical.revision, canonical.content_digest)
        with self.database.transaction() as db:
            require_erasure_idle(db, ref)
            state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
            if state is None:
                raise ValueError('nlp_account_missing')
            if state['scan_identity'] != identity:
                if cursor is not None:
                    raise ValueError('nlp_scan_restart_required')
                db.execute('UPDATE nlp_accounts SET scan_identity=?,scan_epoch=scan_epoch+1,scan_complete=0,'
                    "scan_cursor='[]',availability_revision=availability_revision+1,notification_revision=notification_revision+1 WHERE account_ref=?",(identity,ref))
                state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
            expected = json.loads(state['scan_cursor'])
            if list(cursor or ()) != expected:
                raise ValueError('nlp_scan_cursor_stale')
            last = cursor
            inventory_changed = False
            source_count = None
            for source,lane in sources:
                binding = source_binding(source)
                location = [source.location.conversation_id,source.location.message_id]
                if binding.account_scope != ref or lane not in ('live','backfill') or (last and location[1] <= last[1]):
                    raise ValueError('nlp_scan_page_invalid')
                old = db.execute('SELECT source_version,speaker_ref FROM nlp_sources WHERE account_ref=? AND source_ref=?',(ref,binding.source_ref)).fetchone()
                if not old:
                    if source_count is None:
                        source_count = db.execute('SELECT count(*) FROM nlp_sources').fetchone()[0]
                    if source_count >= MAX_LOCATORS:
                        raise ValueError('nlp_locator_storage_limit')
                    source_count += 1
                changed = old is None or tuple(old) != (binding.source_version, binding.speaker_ref)
                inventory_changed = inventory_changed or changed
                if old and changed:
                    db.execute('DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?',(ref,binding.source_ref))
                db.execute(
                    "INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,conversation_id,message_id,seen_epoch,lane) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(account_ref,source_ref) "
                    "DO UPDATE SET source_version=excluded.source_version,speaker_ref=excluded.speaker_ref,"
                    "conversation_id=excluded.conversation_id,message_id=excluded.message_id,seen_epoch=excluded.seen_epoch,lane=excluded.lane",
                    (
                        ref,
                        binding.source_ref,
                        binding.source_version,
                        binding.speaker_ref,
                        *location,
                        state["scan_epoch"],
                        lane,
                    ),
                )
                if db.execute('PRAGMA user_version').fetchone()[0] >= 30:
                    metadata = encoded({'reference': source.reference().model_dump(mode='json'),
                        'direction': source.direction, 'location': source.location.model_dump(mode='json')})
                    db.execute('UPDATE nlp_sources SET read_metadata=? WHERE account_ref=? AND source_ref=?',
                               (metadata.decode(), ref, binding.source_ref))
                last = location
            if inventory_changed:
                # A partial inventory is sealed only when a snapshot needs it.
                # Cursor-only progress leaves retained generations unchanged.
                db.execute("UPDATE nlp_accounts SET inventory_digest='',availability_revision=availability_revision+1,"
                    'notification_revision=notification_revision+1 WHERE account_ref=?', (ref,))
            # The caller's cursor includes excluded/expired rows too.
            return state['scan_epoch'],state['scan_cursor']

    def finish_page(self, account_id, canonical, epoch, cursor, *, complete, expected_cursor, check=None):
        ref = account_ref(account_id)
        with self.database.transaction() as db:
            require_erasure_idle(db, ref)
            state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
            identity = findings_scan_identity(canonical.revision, canonical.content_digest)
            if state['scan_epoch'] != epoch or state['scan_identity'] != identity or state['scan_cursor'] != expected_cursor:
                raise ValueError('nlp_scan_stale')
            if check is not None:
                check()
            removed = 0
            if complete:
                db.execute('DELETE FROM nlp_jobs WHERE account_ref=? AND NOT EXISTS('
                    'SELECT 1 FROM nlp_sources s WHERE s.account_ref=nlp_jobs.account_ref '
                    'AND s.source_ref=nlp_jobs.source_ref AND s.seen_epoch=?)',(ref,epoch))
                removed = db.execute('DELETE FROM nlp_sources WHERE account_ref=? AND seen_epoch!=?',(ref,epoch)).rowcount
            inventory = state['inventory_digest']
            if complete and (removed or not inventory):
                inventory = inventory_digest(db,ref,check=check)
            changed = inventory != state['inventory_digest'] or bool(complete) != bool(state['scan_complete'])
            revision = db.execute('UPDATE nlp_accounts SET scan_cursor=?,scan_complete=?,inventory_digest=?,'
                'availability_revision=availability_revision+?,notification_revision=notification_revision+? '
                'WHERE account_ref=? RETURNING notification_revision',
                (encoded(cursor or []).decode(),int(complete),inventory,int(changed),int(changed),ref)).fetchone()[0]
            self._fill(db,ref)
            if check is not None:
                check()
            return revision

    def _fill(self, db, ref):
        try:
            require_erasure_idle(db, ref)
        except ValueError:
            return
        state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
        if state is None:
            raise ValueError('nlp_account_missing')
        pending = db.execute("SELECT count(*) FROM nlp_jobs WHERE account_ref=? AND state IN ('pending','running')",(ref,)).fetchone()[0]
        for lane in ('live','backfill'):
            waiting=db.execute('SELECT s.source_ref FROM nlp_sources s WHERE account_ref=? AND seen_epoch=? AND lane=? '
                'AND NOT EXISTS(SELECT 1 FROM nlp_jobs j WHERE j.account_ref=s.account_ref AND j.source_ref=s.source_ref) '
                'ORDER BY source_ref LIMIT 1',(ref,state['scan_epoch'],lane)).fetchone()
            represented=db.execute("SELECT 1 FROM nlp_jobs WHERE account_ref=? AND lane=? AND state IN ('pending','running') LIMIT 1",(ref,lane)).fetchone()
            if waiting is not None and represented is None:
                if pending>=MAX_PENDING:
                    victim=db.execute("SELECT source_ref FROM nlp_jobs WHERE account_ref=? AND lane!=? AND state='pending' ORDER BY source_ref DESC LIMIT 1",(ref,lane)).fetchone()
                    if victim is None:
                        continue
                    db.execute('DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?',(ref,victim[0]))
                    pending-=1
                db.execute("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,state,lane) "
                    "SELECT account_ref,source_ref,source_version,?,?,'pending',lane FROM nlp_sources WHERE account_ref=? AND source_ref=?",
                    (state['selection_epoch'],state['admission_epoch'],ref,waiting['source_ref']))
                pending+=1
        missing = db.execute('SELECT s.* FROM nlp_sources s WHERE account_ref=? AND seen_epoch=? AND NOT EXISTS('
            'SELECT 1 FROM nlp_jobs j WHERE j.account_ref=s.account_ref AND j.source_ref=s.source_ref) '
            'ORDER BY lane DESC,source_ref LIMIT ?',(ref,state['scan_epoch'],max(0,MAX_PENDING-pending))).fetchall()
        db.executemany("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,state,lane) VALUES(?,?,?,?,?,'pending',?)",
            [(ref,r['source_ref'],r['source_version'],state['selection_epoch'],state['admission_epoch'],r['lane']) for r in missing])

    def claim(self, account_id, *, deadline_seconds=MAX_JOB_SECONDS):
        if not 1 <= deadline_seconds <= MAX_JOB_SECONDS:
            raise ValueError('nlp_deadline_invalid')
        ref, now = account_ref(account_id), self.clock()
        with self.database.transaction() as db:
            try:
                require_erasure_idle(db, ref)
            except ValueError:
                return None
            expired = db.execute("SELECT * FROM nlp_jobs WHERE state='running' AND expires_at<=?",(now,)).fetchall()
            for row in expired:
                db.execute("UPDATE nlp_jobs SET state=?,terminal_reason=?,recoveries=recoveries+1,owner=NULL,expires_at=NULL WHERE account_ref=? AND source_ref=?",
                    ('pending' if row['recoveries'] == 0 else 'abandoned',
                     '' if row['recoveries']==0 else 'interrupted',row['account_ref'],row['source_ref']))
            for ref_changed in {r['account_ref'] for r in expired}:
                db.execute('UPDATE nlp_accounts SET availability_revision=availability_revision+1,notification_revision=notification_revision+1 WHERE account_ref=?',(ref_changed,))
            self._fill(db,ref)
            if db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone():
                return None
            state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
            if state is None or state['mode'] != 'enabled':
                return None
            lane = 'backfill' if state['live_claims'] >= 3 else 'live'
            row = db.execute("SELECT j.*,s.conversation_id,s.message_id FROM nlp_jobs j JOIN nlp_sources s USING(account_ref,source_ref) "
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

    def valid_claim(self, claim):
        with self.database.read() as db:
            return self._valid_claim(db,claim)

    def release(self, claim):
        """Release a cancelled, still-live claim without changing saved findings."""
        with self.database.transaction() as db:
            db.execute("UPDATE nlp_jobs SET state='pending',owner=NULL,expires_at=NULL "
                "WHERE account_ref=? AND source_ref=? AND state='running' AND owner=? AND expires_at>?",
                (claim.account_ref,claim.source_ref,claim.owner,self.clock()))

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

    def complete(self, claim, profile, source, frame):
        record = validate_source_bound_record(profile,source,frame)
        if (record.source.source_ref != claim.source_ref or record.source.source_version != claim.source_version
                or record.source.account_scope != claim.account_ref):
            raise ValueError('nlp_claim_source_mismatch')
        raw = record.model_dump_json().encode()
        key = hashlib.sha256(raw).hexdigest()
        with self.database.transaction() as db:
            row = db.execute('SELECT * FROM nlp_jobs WHERE account_ref=? AND source_ref=?',
                (claim.account_ref,claim.source_ref)).fetchone()
            if (row and row['state']=='done' and row['record_digest']==key and row['owner']==claim.owner
                    and row['selection_epoch']==claim.selection_epoch):
                return False
            if not self._valid_claim(db,claim):
                raise ValueError('nlp_claim_stale')
            state = db.execute('SELECT profile_json FROM nlp_accounts WHERE account_ref=?',(claim.account_ref,)).fetchone()
            if read_profile(state[0]).identity_digest()!=profile.identity_digest():
                raise ValueError('nlp_profile_stale')
            if db.execute('SELECT COALESCE(sum(length(document)),0) FROM nlp_records').fetchone()[0] + len(raw) > MAX_RECORD_STORAGE:
                raise ValueError('nlp_record_storage_limit')
            db.execute('INSERT OR IGNORE INTO nlp_records VALUES(?,?,?)',(claim.account_ref,key,raw))
            from app.analytics.nlp_literals import capture_record, LiteralUnavailable, LiteralIntegrityError
            try:
                capture_record(db, profile, source, record, key)
            except (LiteralUnavailable, LiteralIntegrityError):
                pass
            db.execute("UPDATE nlp_jobs SET state='done',record_digest=?,expires_at=NULL WHERE account_ref=? AND source_ref=?",
                (key,claim.account_ref,claim.source_ref))
            db.execute('UPDATE nlp_accounts SET completion_revision=completion_revision+1,'
                'notification_revision=notification_revision+1 WHERE account_ref=?',(claim.account_ref,))
            self._fill(db,claim.account_ref)
        return True

    def freeze(self, account_id, canonical, *, label_resolver=None):
        ref = account_ref(account_id)
        deadline=time.monotonic()+VERIFICATION_SECONDS
        state = self.state(account_id)
        if not state['scan_complete'] and not state['inventory_digest']:
            # The writer lock seals exactly the current partial inventory.
            # Subsequent source changes clear it and advance visibility before
            # the snapshot's existing revision checks can accept publication.
            with self.database.transaction() as db:
                require_erasure_idle(db, ref)
                current = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
                if current is not None and not current['scan_complete'] and not current['inventory_digest']:
                    db.execute('UPDATE nlp_accounts SET inventory_digest=? WHERE account_ref=?',
                        (inventory_digest(db,ref,deadline),ref))
        with self.database.read() as db, getattr(db, 'origin_snapshot', nullcontext)(partial(check_deadline, deadline)):
            db.execute('BEGIN')
            require_erasure_idle(db, ref)
            state = db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
            if state is None or state['mode'] in ('withdrawn','removed'):
                raise ValueError('nlp_findings_unavailable')
            profile = read_profile(state['profile_json'])
            eligible = db.execute('SELECT count(*) FROM nlp_sources WHERE account_ref=?',(ref,)).fetchone()[0]
            if inventory_digest(db,ref,deadline) != state['inventory_digest']:
                raise ValueError('nlp_inventory_invalid')
            rows = db.execute("SELECT r.record_digest,r.document,j.source_ref,j.source_version,s.speaker_ref "
                "FROM nlp_jobs j JOIN nlp_sources s USING(account_ref,source_ref) JOIN nlp_records r USING(account_ref,record_digest) "
                "WHERE j.account_ref=? AND j.state='done' AND j.source_version=s.source_version AND j.selection_epoch=? "
                "ORDER BY j.source_ref",(ref,state['selection_epoch']))
            profile_key = profile.identity_digest()
            hashes={b.task:hashlib.sha256(b'nlp-task-results.v1\0') for b in profile.bindings}
            assessed={b.task:0 for b in profile.bindings}
            keys=[]
            from app.analytics.nlp_contribution_origins import live_origin_page
            while page := rows.fetchmany(PAGE_SIZE):
                origins = live_origin_page(db, ref, [row['record_digest'] for row in page],
                                           lambda: check_deadline(deadline))
                for row in page:
                    check_deadline(deadline)
                    if not origins.get(row['record_digest'], True):
                        continue
                    if len(keys)>=100_000:
                        raise ValueError('nlp_snapshot_record_limit')
                    source, results = _record_parts(db, profile, profile_key, row['record_digest'], row['document'])
                    if source != dict(account_scope=ref, source_ref=row['source_ref'],
                                      source_version=row['source_version'], speaker_ref=row['speaker_ref']):
                        raise v2.NlpBoundaryError('nlp_source_binding_mismatch')
                    keys.append(row['record_digest'])
                    for result in results:
                        raw_task = encoded(result)
                        task_name = result['payload']['task']
                        hashes[task_name].update(len(raw_task).to_bytes(8, 'big'))
                        hashes[task_name].update(raw_task)
                        assessed[task_name] += int(result['payload']['outcome'].startswith('assessed_'))
            abandoned=db.execute("SELECT count(*) FROM nlp_jobs WHERE account_ref=? AND state='abandoned'",(ref,)).fetchone()[0]
            tasks=[]
            coverage={}
            for binding in profile.bindings:
                missing=eligible-len(keys)
                availability=('partial' if assessed[binding.task]<len(keys) or abandoned else
                    'pending' if missing or not state['scan_complete'] else 'current')
                coverage[binding.task]={'eligible':eligible,'completed':len(keys),'assessed':assessed[binding.task],
                    'missing':missing,'scan_complete':bool(state['scan_complete']),
                    'terminal_reasons':{r[0]:r[1] for r in db.execute("SELECT terminal_reason,count(*) FROM nlp_jobs WHERE account_ref=? AND state='abandoned' GROUP BY terminal_reason",(ref,))}}
                tasks.append(v2.TaskSnapshot(task=binding.task,task_contract=TASK_CONTRACTS[binding.task],
                    component_sha256=profile.component(binding.component_id).identity_digest(),availability=availability,
                    completion_revision=state['completion_revision'],availability_revision=state['availability_revision'],
                    findings_sha256=hashes[binding.task].hexdigest(),
                    coverage_sha256=digest(coverage[binding.task])))
            snapshot_model = v2.SubsetEnrichmentSnapshot if profile.schema_version == 'nlp-profile.v3' else v2.EnrichmentSnapshot
            snapshot=snapshot_model(account_scope=ref,canonical_revision=canonical.revision,
                completion_revision=state['completion_revision'],availability_revision=state['availability_revision'],
                profile=profile,source_validity_sha256=state['inventory_digest'],tasks=tuple(tasks))
            value = {'snapshot':snapshot.model_dump(mode='json'),'selection_epoch':state['selection_epoch'],
                'canonical_content_digest':canonical.content_digest,'records':keys,'coverage':coverage}
            source_pages = []
            if db.execute('PRAGMA user_version').fetchone()[0] >= 30:
                sources = []
                key_positions = {key:index for index,key in enumerate(keys)}
                for row in db.execute('SELECT s.*,j.state AS job_state,j.record_digest,j.terminal_reason '
                    'FROM nlp_sources s LEFT JOIN nlp_jobs j ON j.account_ref=s.account_ref AND j.source_ref=s.source_ref '
                    'AND j.source_version=s.source_version AND j.selection_epoch=? '
                    'WHERE s.account_ref=? ORDER BY s.source_ref', (state['selection_epoch'],ref)):
                    check_deadline(deadline)
                    if not row['read_metadata']:
                        sources = None
                        break
                    metadata = json.loads(row['read_metadata'])
                    # The global revision is the exact canonical publication;
                    # the independently admitted message-version digest is unchanged.
                    position = key_positions.get(row['record_digest'],-1)
                    status = 'record' if position >= 0 else ('unsupported' if row['terminal_reason'] == 'unsupported_input'
                        else 'failed' if row['job_state'] == 'abandoned' else 'pending')
                    sources.append([metadata['location']['conversation_id'],metadata['location']['message_id'],
                        metadata['reference']['sent_at'],metadata['direction'],row['source_version'],row['speaker_ref'],position,status])
                if sources is not None:
                    from app.analytics.nlp_read_projection import frozen_labels, pack_source_pages
                    header, source_pages = pack_source_pages(sources,check=lambda:check_deadline(deadline))
                    if header is not None:
                        value['read_inventory'] = {'schema_version':'nlp-source-status.v1',
                            'processing_mode':state['mode'],'scan_complete':bool(state['scan_complete']),
                            **header,'labels':frozen_labels(profile,label_resolver)}
            document=encoded(value)
            if len(document) > 8 * 1024 * 1024 and 'read_inventory' in value:
                value.pop('read_inventory')
                source_pages = []
                document = encoded(value)
            if len(document) > 8 * 1024 * 1024:
                raise ValueError('nlp_snapshot_size_limit')
            key=hashlib.sha256(document).hexdigest()
        with self.database.transaction() as db:
            require_erasure_idle(db, ref)
            current=db.execute('SELECT * FROM nlp_accounts WHERE account_ref=?',(ref,)).fetchone()
            fields=('selection_epoch','completion_revision','availability_revision','inventory_digest','scan_complete')
            if current is None or current['mode'] in ('withdrawn','removed') or any(current[k]!=state[k] for k in fields):
                raise ValueError('nlp_snapshot_stale')
            exists=db.execute('SELECT 1 FROM nlp_snapshots WHERE account_ref=? AND snapshot_id=?',(ref,key)).fetchone()
            used = db.execute('SELECT COALESCE(sum(length(document)),0) FROM nlp_snapshots').fetchone()[0]
            supports_pages = db.execute('PRAGMA user_version').fetchone()[0] >= 30
            if supports_pages:
                used += db.execute('SELECT COALESCE(sum(length(document)),0) FROM nlp_snapshot_source_pages').fetchone()[0]
            if not exists and used + len(document) + sum(map(len,source_pages)) > MAX_SNAPSHOT_STORAGE and 'read_inventory' in value:
                # Optional read metadata cannot make otherwise admissible core input fail.
                value.pop('read_inventory')
                source_pages = []
                document = encoded(value)
                key = hashlib.sha256(document).hexdigest()
                exists = db.execute('SELECT 1 FROM nlp_snapshots WHERE account_ref=? AND snapshot_id=?',(ref,key)).fetchone()
            if not exists and used + len(document) > MAX_SNAPSHOT_STORAGE:
                raise ValueError('nlp_snapshot_storage_limit')
            db.execute('INSERT OR IGNORE INTO nlp_snapshots VALUES(?,?,?)',(ref,key,document))
            if supports_pages and not exists:
                db.executemany('INSERT INTO nlp_snapshot_source_pages(account_ref,snapshot_id,ordinal,document) VALUES(?,?,?,?)',
                    [(ref,key,index,page) for index,page in enumerate(source_pages)])
            elif supports_pages and source_pages:
                stored = db.execute('SELECT ordinal,document FROM nlp_snapshot_source_pages WHERE account_ref=? AND snapshot_id=? ORDER BY ordinal',(ref,key)).fetchall()
                if [(r[0],bytes(r[1])) for r in stored] != list(enumerate(source_pages)):
                    raise ValueError('nlp_read_page_invalid')
        return FrozenFindings(ref,key)

    def acknowledge(self, account_id, notification_revision):
        with self.database.transaction() as db:
            db.execute('UPDATE nlp_accounts SET acknowledged_revision=? WHERE account_ref=? AND notification_revision=?',
                (notification_revision,account_ref(account_id),notification_revision))
