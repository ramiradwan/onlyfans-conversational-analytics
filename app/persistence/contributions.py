"""Dormant canonical enrichment storage and authenticated recovery reads."""
from __future__ import annotations

import hashlib
import json
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta
from dataclasses import dataclass
from uuid import uuid4

from app.models.knowledge_contributions import (
    AttemptToken, ContributionManifest, JobSpec, MemberIdentity, SourceMemberSpec, SourceScopedJobSpec,
    inventory_digest, members_digest, record_digest,
)
from app.nlp import v2
from app.nlp.profiles import AnalysisProfile, SubsetAnalysisProfile, canonical_bytes, read_profile
from app.persistence.committed_results import (
    MAX_MEMBERS, CommittedValidation, ResultReader, load as _load, origin_scope, sha as _sha, validate_committed,
)
from app.persistence.database import capacity_values, retention_utc_us
from app.persistence.retention import PARTICIPANT_ANALYTICS_MAX_DAYS, account_retention
from app.persistence.findings_selection import remove_in
from app.persistence.seal_integrity import SealDigestInput, SealMember, seal_digest, verify_profile
from app.security.runtime_policy import RuntimePolicy, authorized_account

PAGE_SIZE = 64
MAX_SEAL_SAMPLE_AGE = 2


@dataclass(frozen=True, slots=True)
class ExecutionMember:
    state: str
    spec: JobSpec
    profile: AnalysisProfile | SubsetAnalysisProfile
    member: SourceMemberSpec
    attempt_fence: int
    job_attempt_id: str | None
    lease_expires_at: float | None
    staged_record: bytes | None


def _typed(model, value):
    return _load(model, canonical_bytes(value))


def finding_ids(contribution_id, raw, *, record=None):
    """Stable identifiers derived from immutable source/task/occurrence coordinates."""
    if record is None:
        record = v2.read_record(raw)
    result = []
    for task in record.tasks:
        for finding in task.result.payload.findings:
            value = finding.model_dump(mode='json')
            coordinates = [contribution_id, record.source.source_ref, task.result.payload.task,
                           value.get('topic_id', value.get('concept_id')), value.get('span')]
            encoded = json.dumps(coordinates, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')
            result.append(_sha(b'knowledge-finding.v1\0' + encoded))
    return result


def _require_dormant_write(policy=None):
    from app.persistence.text_analysis_authority import TextAnalysisTransitionFence
    from app.core.optional_execution import installed_execution_release, require_optional_execution
    fence = getattr(policy, 'text_analysis_fence', None)
    if type(fence) is not TextAnalysisTransitionFence or fence.fixture_only or installed_execution_release() is None:
        require_optional_execution()
    elif not fence.is_current(policy, fence._context_sha256, phase=fence._phase):
        raise ValueError('text_analysis_transition_fence_missing')


class ContributionRepository:
    """Persist scoped findings and resolve retained evidence against current sources."""

    def __init__(self, database, *, source_guard=None, clock=time.time, max_storage_bytes=256 * 1024 * 1024):
        if type(max_storage_bytes) is not int or not 1 <= max_storage_bytes <= 256 * 1024 * 1024:
            raise ValueError('knowledge_storage_limit_invalid')
        self.database, self.clock, self.max_storage_bytes = database, clock, max_storage_bytes
        self.source_guard = source_guard

    def _budget(self, *, wall_clock_ms=None):
        if self.source_guard is None:
            raise ValueError('knowledge_source_guard_unavailable')
        if wall_clock_ms is None:
            return self.source_guard.budget()
        if type(wall_clock_ms) is not int or not 1 <= wall_clock_ms <= 30_000:
            raise ValueError('knowledge_validation_budget_invalid')
        return self.source_guard.budget(wall_clock_ms=wall_clock_ms)

    def _scope(self, policy, spec):
        if type(policy) is not RuntimePolicy:
            raise ValueError('knowledge_policy_invalid')
        authorized_account(policy, spec.creator_account_id)
        if policy.expires_at is not None and policy.expires_at.timestamp() <= self.clock():
            raise ValueError('knowledge_policy_expired')
        authority = policy.identity_authority
        if (authority is None or authority.organization_id != spec.organization_id
                or authority.installation_id != spec.installation_id):
            raise ValueError('knowledge_scope_invalid')

    @staticmethod
    def _capacity(db):
        values = capacity_values(db, 'canonical_capacity')
        return values['job_rows'], values['storage_units'] - values['exempt_bytes']

    @staticmethod
    def _scan_capacity(db):
        return db.execute('SELECT count(*) FROM knowledge_jobs').fetchone()[0], ContributionRepository._storage(db)

    @classmethod
    def _scan_durable_capacity(cls, db):
        active_jobs, active_bytes, terminal_bytes = db.execute("""
            WITH documents AS (
                SELECT job_id,length(spec)+length(profile) AS bytes FROM knowledge_jobs
                UNION ALL SELECT job_id,length(document) FROM knowledge_sources
                UNION ALL SELECT job_id,length(document) FROM knowledge_members
            ), sizes AS (SELECT job_id,sum(bytes) AS bytes FROM documents GROUP BY job_id)
            SELECT count(CASE WHEN j.state IN ('prepared','pending','running') THEN 1 END),
                   coalesce(sum(CASE WHEN j.state IN ('prepared','pending','running')
                       THEN sizes.bytes+coalesce(length(i.context),0) END),0),
                   coalesce(sum(CASE WHEN j.state IN ('committed','failed') AND i.authority_kind IS NOT 'preview'
                       THEN sizes.bytes END),0)
            FROM knowledge_jobs j JOIN sizes USING(job_id) LEFT JOIN text_analysis_intents i USING(job_id)
            """).fetchone()
        history = db.execute("SELECT coalesce(sum(length(context)),0) FROM text_analysis_intents "
                             "WHERE authority_kind='license' AND state IN ('committed','failed','result_deleted')"
                             ).fetchone()[0]
        compact = sum(db.execute(f'SELECT coalesce(sum(length({column})),0) FROM {table}').fetchone()[0]
                      for table, column in (
                          ('knowledge_result_profiles', 'document'), ('knowledge_seals', 'spec_z'),
                          ('knowledge_results', 'payload'), ('knowledge_jobs', 'retry_sha256'),
                      ))
        return dict(live_jobs=active_jobs, live_bytes=active_bytes,
                    exempt_bytes=terminal_bytes + history, compact_bytes=compact)

    @classmethod
    def _scan_all_capacity(cls, db):
        jobs, storage = cls._scan_capacity(db)
        return dict(job_rows=jobs, storage_units=storage, **cls._scan_durable_capacity(db))

    @classmethod
    def verify_capacity_in(cls, db):
        if capacity_values(db, 'canonical_capacity') != cls._scan_all_capacity(db):
            raise ValueError('knowledge_capacity_mismatch')

    def audit_capacity(self):
        with self.database.transaction() as db:
            if capacity_values(db, 'canonical_capacity') == self._scan_all_capacity(db):
                return True
            db.execute('UPDATE canonical_capacity SET audit_failed=1')
            return False

    def recompute_capacity(self):
        with self.database.transaction() as db:
            jobs, units = self._scan_capacity(db)
            db.executemany('UPDATE canonical_capacity SET value=?, audit_failed=0 WHERE name=?',
                           ((jobs, 'job_rows'), (units, 'storage_units')))
            db.execute('UPDATE knowledge_meter SET live_jobs=:live_jobs, live_bytes=:live_bytes, '
                       'exempt_bytes=:exempt_bytes, compact_bytes=:compact_bytes WHERE singleton=1',
                       self._scan_durable_capacity(db))
            self.verify_capacity_in(db)
            return jobs, units

    @staticmethod
    def _storage(db):
        columns = [('knowledge_jobs', 'spec'), ('knowledge_jobs', 'profile'),
                   ('knowledge_sources', 'document'), ('knowledge_members', 'document')]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_intents'").fetchone():
            columns += [('text_analysis_enrollments', 'meaning'), ('text_analysis_enrollments', 'context'),
                        ('text_analysis_intents', 'context'), ('text_analysis_intents', 'confirmation'),
                        ('text_analysis_intents', 'preview_selection_policy'),
                        ('text_analysis_preview_outputs', 'document')]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_enrollment_capsules'").fetchone():
            columns += [(table, column) for table, names in (
                ('text_analysis_enrollment_capsules', ('enrollment_id', 'profile', 'profile_bytes_sha256',
                    'identity', 'identity_sha256', 'capsule_sha256')),
                ('text_analysis_account_current', ('installation_id', 'creator_account_id', 'principal_id',
                    'mode_version', 'enrollment_id')),
                ('text_analysis_enrollment_commands', ('installation_id', 'command_key', 'creator_account_id',
                    'principal_id', 'meaning', 'meaning_sha256', 'receipt')),
            ) for column in names]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_preview_requests'").fetchone():
            columns += [(table, column) for table, names in (
                ('text_analysis_preview_requests', ('job_id', 'request', 'request_sha256')),
                ('text_analysis_preview_capsules', ('job_id', 'document', 'document_sha256')),
            ) for column in names]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='authoritative_pair'").fetchone():
            columns += [('authoritative_pair', column) for column in
                        ('singleton', 'auth_store_id', 'canonical_store_id', 'installation_id', 'incarnation', 'valid')]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_client_intents'").fetchone():
            columns += [('text_analysis_client_intents', column) for column in
                        ('installation_id', 'organization_id', 'creator_account_id', 'principal_id',
                         'kind', 'intent_key', 'body', 'body_sha256', 'retained_at')]
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='findings_selections'").fetchone():
            columns += [('findings_selections', column) for column in
                        ('installation_id', 'creator_account_id', 'selection_version', 'state', 'profile_sha256',
                         'enrollment_id', 'recovery_intent', 'selection_binding')]
        return sum(db.execute(f'SELECT COALESCE(sum(CASE WHEN typeof({column})=\'integer\' '
                              f'THEN 8 ELSE length({column}) END),0) FROM {table}').fetchone()[0]
                   for table, column in columns)

    def _job(self, db, job_id, policy):
        self._owned_connection(db)
        row = db.execute('SELECT * FROM knowledge_jobs WHERE job_id=?', (job_id,)).fetchone()
        if row is None:
            raise ValueError('knowledge_job_unavailable')
        spec = _load(JobSpec, row['spec'])
        if record_digest(spec) != row['spec_sha256']:
            raise ValueError('knowledge_job_corrupt')
        self._scope(policy, spec)
        if (row['job_id'], row['contribution_id'], row['creator_account_id'], row['installation_id']) != (
                spec.job_id, spec.contribution_id, spec.creator_account_id, spec.installation_id):
            raise ValueError('knowledge_job_corrupt')
        profile = (self._stored_profile(db, row['terminal_profile']) if row['terminal_profile'] is not None
                   else read_profile(bytes(row['profile'])))
        if profile.identity_digest() != spec.algorithm_profile_sha256:
            raise ValueError('knowledge_profile_corrupt')
        return row, spec, profile

    @staticmethod
    def _stored_profile(db, digest):
        row = db.execute('SELECT document FROM knowledge_result_profiles WHERE digest=?', (digest,)).fetchone()
        if row is None:
            raise ValueError('knowledge_profile_corrupt')
        return verify_profile(row[0], digest)

    def _intern_profile(self, db, profile):
        digest, raw = profile.identity_digest(), canonical_bytes(profile)
        row = db.execute('SELECT document FROM knowledge_result_profiles WHERE digest=?', (digest,)).fetchone()
        if row is None:
            db.execute('INSERT INTO knowledge_result_profiles VALUES(?,?)', (digest, raw))
        elif verify_profile(row[0], digest) != profile:
            raise ValueError('knowledge_profile_corrupt')
        return digest

    def _sources(self, db, job_id):
        self._owned_connection(db)
        for row in db.execute('SELECT document FROM knowledge_sources WHERE job_id=? ORDER BY ordinal', (job_id,)):
            yield _load(SourceMemberSpec, row[0])

    def _source(self, db, spec, member, budget):
        self._owned_connection(db)
        self._budget()
        return self.source_guard.source(db, spec, member, budget, self.clock())

    def _terminal_source(self, db, spec, budget):
        self._owned_connection(db)
        rows = db.execute('SELECT * FROM knowledge_sources WHERE job_id=? ORDER BY ordinal LIMIT 2',
                          (spec.job_id,)).fetchall()
        if len(rows) != 1 or spec.input.source_count != 1:
            raise ValueError('text_analysis_licensed_child_required')
        row = rows[0]
        member = _load(SourceMemberSpec, row['document'])
        if member.ordinal != 0 or inventory_digest((member,)) != spec.input.inventory_sha256:
            raise ValueError('knowledge_inventory_invalid')
        source = self._source(db, spec, member, budget)
        if (row['ordinal'] != member.ordinal or row['creator_account_id'] != source.account_id
                or row['conversation_id'] != source.location.conversation_id
                or row['message_id'] != source.location.message_id or row['participant_id'] != source.sender_id
                or row['source_ref'] != member.source.source_ref):
            raise ValueError('knowledge_inventory_invalid')
        return member, source

    def read_execution_member_in(self, db, job_id, ordinal=0, *, policy, attempt=None):
        """Read and validate one retained member without changing execution state."""
        self._owned_connection(db)
        if type(ordinal) is not int or not 0 <= ordinal < MAX_MEMBERS:
            raise ValueError('knowledge_member_invalid')
        row, spec, profile = self._job(db, job_id, policy)
        if attempt is not None:
            attempt = _typed(AttemptToken, attempt)
            if attempt.job_id != job_id:
                raise ValueError('knowledge_attempt_stale')
            self._write_scope(db, spec, policy, 'resume')
            self._attempt(row, attempt)
        budget = self._budget()
        if row['state'] == 'failed' and ordinal == 0:
            member, source = self._terminal_source(db, spec, budget)
        else:
            stored = db.execute('SELECT document FROM knowledge_sources WHERE job_id=? AND ordinal=?',
                                (job_id, ordinal)).fetchone()
            if stored is None:
                raise ValueError('knowledge_member_missing')
            member = _load(SourceMemberSpec, stored[0])
            source = self._source(db, spec, member, budget)
        staged = db.execute('SELECT * FROM knowledge_members WHERE job_id=? AND ordinal=?', (job_id, ordinal)).fetchone()
        raw = None
        if staged is not None:
            raw = bytes(staged['document'])
            identity = _load(MemberIdentity, staged['identity'])
            if (identity.ordinal != ordinal or identity.source_member_sha256 != record_digest(member)
                    or identity.record_sha256 != _sha(raw)
                    or identity.producing_attempt_fence != staged['producing_attempt_fence']
                    or identity.producing_job_attempt_id != staged['producing_job_attempt_id']
                    or not db.execute('SELECT 1 FROM knowledge_attempts WHERE job_id=? AND attempt_fence=? AND job_attempt_id=?',
                        (job_id, identity.producing_attempt_fence, identity.producing_job_attempt_id)).fetchone()):
                raise ValueError('knowledge_member_corrupt')
            self.source_guard.record(profile, source, raw)
        budget.check()
        return ExecutionMember(row['state'], spec, profile, member, row['attempt_fence'],
            row['job_attempt_id'], row['lease_expires_at'], raw)

    def _current_input(self, db, spec, budget):
        self._owned_connection(db)
        self._budget()
        self.source_guard.current_input(db, spec, budget)

    def _owned_connection(self, db):
        if not self.database.owns_connection(db):
            raise ValueError('knowledge_connection_unowned')

    def _transaction(self, db):
        self._owned_connection(db)
        if not db.in_transaction:
            raise ValueError('knowledge_transaction_required')

    def _immediate_transaction(self, db):
        self._transaction(db)
        if not db._immediate_writer:
            raise ValueError('knowledge_immediate_transaction_required')

    def _module_intent(self, db, job_id):
        self._owned_connection(db)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_intents'").fetchone():
            return None
        return db.execute('SELECT * FROM text_analysis_intents WHERE job_id=?', (job_id,)).fetchone()

    def _write_scope(self, db, spec, policy, phase):
        intent = self._module_intent(db, spec.job_id)
        if intent is None:
            from app.core.optional_execution import require_optional_execution
            require_optional_execution()
            if spec.capability.capability_id == 'text-analysis':
                raise ValueError('knowledge_module_intent_required')
            return
        from app.security.text_analysis_policy import (
            capability_binding, decode_run_context, require_text_analysis,
            require_text_analysis_fence,
        )
        context = decode_run_context(bytes(intent['context']))
        if phase != 'prepare' and intent['enrollment_id'] is not None:
            enrollment = db.execute('SELECT state FROM text_analysis_enrollments WHERE enrollment_id=?',
                                    (intent['enrollment_id'],)).fetchone()
            if enrollment is None or enrollment['state'] != 'enabled':
                raise ValueError('text_analysis_enrollment_unavailable')
        if phase == 'prepare' and policy.text_analysis_fence is None:
            reference = require_text_analysis(policy, context, kind=intent['authority_kind'], phase=phase)
        else:
            reference = require_text_analysis_fence(policy, context, kind=intent['authority_kind'], phase=phase,
                                                    canonical_database=self.database, canonical_connection=db)
        if (spec.capability != capability_binding(reference, context)
                or spec.creator_account_id != context.creator_account_id
                or spec.organization_id != context.organization_id
                or spec.installation_id != context.installation_id
                or spec.algorithm_profile_sha256 != context.algorithm_profile_sha256
                or spec.algorithm_artifacts_sha256 != context.algorithm_artifacts_sha256
                or spec.policy_identity_sha256 != context.policy_identity_sha256
                or record_digest(spec) != intent['spec_sha256']):
            raise ValueError('knowledge_module_binding_invalid')
        if intent['authority_kind'] == 'preview' and phase in ('resume', 'commit'):
            from app.persistence.text_analysis_jobs import TextAnalysisJobStore
            TextAnalysisJobStore._admission(db, intent, spec.job_id, allow_spent=phase == 'commit')

    def create_job(self, spec, sources, *, profile_bytes, policy):
        """The owning caller persists all request UUIDs before this call."""
        with self.database.transaction() as db:
            return self.create_job_in(db, spec, sources, profile_bytes=profile_bytes, policy=policy)

    def create_job_in(self, db, spec, sources, *, profile_bytes, policy, initial_state='pending'):
        self._transaction(db)
        if initial_state not in ('prepared', 'pending'):
            raise ValueError('knowledge_initial_state_invalid')
        _require_dormant_write(policy)
        spec = _typed(JobSpec, spec)
        self._scope(policy, spec)
        profile = read_profile(profile_bytes)
        if profile.identity_digest() != spec.algorithm_profile_sha256:
            raise ValueError('knowledge_profile_mismatch')
        if spec.input.source_count > MAX_MEMBERS:
            raise ValueError('knowledge_source_limit')
        members = []
        for value in sources:
            if len(members) >= MAX_MEMBERS:
                raise ValueError('knowledge_source_limit')
            members.append(_typed(SourceMemberSpec, value))
        if (len(members) != spec.input.source_count or [m.ordinal for m in members] != list(range(len(members)))
                or any(m.source_revision != spec.input.canonical_revision for m in members)
                or len({m.source.source_ref for m in members}) != len(members)
                or inventory_digest(members) != spec.input.inventory_sha256):
            raise ValueError('knowledge_inventory_invalid')
        raw, profile_raw, budget = canonical_bytes(spec), canonical_bytes(profile), self._budget()
        if len(raw) > 16384 or len(profile_raw) > 1048576:
            raise ValueError('knowledge_document_limit')
        intent = self._module_intent(db, spec.job_id)
        scoped = type(spec) is SourceScopedJobSpec
        if scoped and (not intent or intent['authority_kind'] != 'license' or intent['enrollment_id'] is None):
            raise ValueError('knowledge_source_scope_invalid')
        if scoped and db.execute('PRAGMA user_version').fetchone()[0] < 22:
            raise ValueError('knowledge_source_scope_schema')
        if intent and initial_state != 'prepared':
            raise ValueError('knowledge_module_prepare_required')
        retired = db.execute('SELECT 1 FROM knowledge_retired_intents WHERE installation_id=? AND request_id=?',
                             (spec.installation_id, spec.request_id)).fetchone()
        if retired:
            raise ValueError('knowledge_intent_retired')
        reader = ResultReader(db)
        existing = reader.locate(spec.job_id, by_job=True, budget=budget)
        if existing is None:
            existing = reader.locate(spec.contribution_id, budget=budget)
        if existing is not None:
            seal = self._verify_result(db, reader, existing, policy).capture.seal
            if (seal.spec != spec or seal.profile != profile
                    or tuple(member.source for member in seal.members) != tuple(members)):
                raise ValueError('knowledge_intent_conflict')
            self._write_scope(db, spec, policy, 'prepare')
            if seal.compact:
                return dict(existing.header, state='committed')
        old = db.execute('SELECT * FROM knowledge_jobs WHERE job_id=? OR (installation_id=? AND request_id=?)',
                         (spec.job_id, spec.installation_id, spec.request_id)).fetchone()
        if old:
            _, old_spec, old_profile = self._job(db, old['job_id'], policy)
            if (old_spec != spec or old_profile != profile
                    or list(self._sources(db, spec.job_id)) != members):
                raise ValueError('knowledge_intent_conflict')
            self._write_scope(db, spec, policy, 'prepare')
            return dict(old)
        self._write_scope(db, spec, policy, 'prepare')
        if initial_state == 'prepared' and not intent:
            raise ValueError('knowledge_prepared_context_required')
        if not scoped:
            self._current_input(db, spec, budget)
        proposed = len(raw) + len(profile_raw) + sum(len(canonical_bytes(member)) for member in members)
        values = capacity_values(db, 'canonical_capacity')
        if intent and intent['authority_kind'] == 'preview':
            within_budget = values['storage_units'] - values['exempt_bytes'] + proposed <= self.max_storage_bytes
        else:
            context_bytes = len(intent['context']) if intent else 0
            within_budget = values['live_bytes'] + proposed + context_bytes <= self.max_storage_bytes
        if values['live_jobs'] >= 4096 or not within_budget:
            raise ValueError('knowledge_storage_full')
        checked = [(m, self._source(db, spec, m, budget)) for m in members]
        if scoped and checked[0][1].source_revision < spec.input.canonical_revision:
            raise ValueError('knowledge_input_changed')
        db.execute('INSERT INTO knowledge_jobs(job_id,installation_id,request_id,contribution_id,creator_account_id,'
                   'spec,spec_sha256,profile,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (spec.job_id, spec.installation_id, spec.request_id, spec.contribution_id,
                    spec.creator_account_id, raw, _sha(raw), profile_raw, initial_state, self.clock()))
        for member, source in checked:
            db.execute('INSERT INTO knowledge_sources VALUES(?,?,?,?,?,?,?,?)',
                       (spec.job_id, member.ordinal, spec.creator_account_id,
                        member.location.conversation_id, member.location.message_id, source.sender_id,
                        member.source.source_ref, canonical_bytes(member)))
        return dict(db.execute('SELECT * FROM knowledge_jobs WHERE job_id=?', (spec.job_id,)).fetchone())

    def claim_attempt(self, job_id, *, expected_fence, lease_seconds, policy):
        with self.database.transaction() as db:
            return self.claim_attempt_in(db, job_id, expected_fence=expected_fence, lease_seconds=lease_seconds, policy=policy)

    def claim_attempt_in(self, db, job_id, *, expected_fence, lease_seconds, policy):
        self._transaction(db)
        _require_dormant_write(policy)
        if (type(expected_fence) is not int or expected_fence < 0 or type(lease_seconds) is not int
                or not 1 <= lease_seconds <= 120):
            raise ValueError('knowledge_lease_invalid')
        row, spec, _ = self._job(db, job_id, policy)
        self._write_scope(db, spec, policy, 'resume')
        if (row['state'] not in ('pending', 'running') or row['attempt_fence'] != expected_fence
                or (row['lease_expires_at'] is not None and row['lease_expires_at'] > self.clock())):
            raise ValueError('knowledge_attempt_conflict')
        if expected_fence >= 1024:
            raise ValueError('knowledge_attempt_limit')
        budget = self._budget()
        for member in self._sources(db, job_id):
            self._source(db, spec, member, budget)
        token = AttemptToken(job_id=job_id, attempt_fence=expected_fence + 1,
                             job_attempt_id=str(uuid4()), lease_expires_at=float(self.clock() + lease_seconds))
        db.execute('INSERT INTO knowledge_attempts VALUES(?,?,?,?)',
                   (job_id, token.attempt_fence, token.job_attempt_id, self.clock()))
        db.execute("UPDATE knowledge_jobs SET state='running',attempt_fence=?,job_attempt_id=?,lease_expires_at=? WHERE job_id=?",
                   (token.attempt_fence, token.job_attempt_id, token.lease_expires_at, job_id))
        return token

    def _attempt(self, row, token):
        if (row['state'] != 'running' or row['attempt_fence'] != token.attempt_fence
                or row['job_attempt_id'] != token.job_attempt_id or row['lease_expires_at'] != token.lease_expires_at
                or token.lease_expires_at <= self.clock()):
            raise ValueError('knowledge_attempt_stale')

    @staticmethod
    def _active_claim(db, token):
        row = db.execute('SELECT claimed_at FROM knowledge_active_attempts WHERE job_id=? AND attempt_fence=? '
                         'AND job_attempt_id=? AND lease_expires_at=?',
                         (token.job_id, token.attempt_fence, token.job_attempt_id, token.lease_expires_at)).fetchone()
        if row is None:
            raise ValueError('knowledge_attempt_stale')
        return row[0]

    @staticmethod
    def _claim_time(token, claimed_at, now, reason):
        if not claimed_at <= now < token.lease_expires_at:
            raise ValueError(reason)

    def _source_valid_until(self, db, job_id, *, preview=False):
        self._owned_connection(db)
        row = db.execute('SELECT m.creator_account_id,min(retention_utc_us(m.sent_at)) '
                         'FROM knowledge_sources s JOIN account_messages m '
                         'USING(creator_account_id,message_id) WHERE s.job_id=?', (job_id,)).fetchone()
        if row[1] is None:
            return None
        retention = account_retention(db, row[0])
        days = retention.preview_days if preview else retention.source_days
        # Before migration 49 the signed manifest always used a 90-day
        # issue period. Reading it still requires a live source.
        if not preview and db.execute("PRAGMA user_version").fetchone()[0] < 49:
            days = PARTICIPANT_ANALYTICS_MAX_DAYS
        return None if days is None else row[1] / 1_000_000 + days * 86_400

    def stage_member(self, token, ordinal, frame, *, policy):
        with self.database.transaction() as db:
            return self.stage_member_in(db, token, ordinal, frame, policy=policy)

    def stage_member_in(self, db, token, ordinal, frame, *, policy):
        self._transaction(db)
        _require_dormant_write(policy)
        token = _typed(AttemptToken, token)
        if type(ordinal) is not int or not 0 <= ordinal < MAX_MEMBERS:
            raise ValueError('knowledge_member_invalid')
        row, spec, profile = self._job(db, token.job_id, policy)
        self._write_scope(db, spec, policy, 'resume')
        intent = self._module_intent(db, spec.job_id)
        if intent and intent['authority_kind'] == 'preview':
            raise ValueError('knowledge_preview_output_required')
        self._attempt(row, token)
        member_row = db.execute('SELECT document FROM knowledge_sources WHERE job_id=? AND ordinal=?',
                                (token.job_id, ordinal)).fetchone()
        if member_row is None:
            raise ValueError('knowledge_member_missing')
        member = _load(SourceMemberSpec, member_row[0])
        budget = self._budget()
        source = self._source(db, spec, member, budget)
        self.source_guard.record(profile, source, frame)
        budget.check()
        self._attempt(row, token)
        existing = db.execute('SELECT * FROM knowledge_members WHERE job_id=? AND ordinal=?',
                              (token.job_id, ordinal)).fetchone()
        if existing:
            if bytes(existing['document']) != frame:
                raise ValueError('knowledge_member_conflict')
            return self._producer(db, token, member, existing)
        if capacity_values(db, 'canonical_capacity')['live_bytes'] + len(frame) > self.max_storage_bytes:
            raise ValueError('knowledge_storage_full')
        identity = MemberIdentity(ordinal=ordinal, source_member_sha256=record_digest(member),
            record_sha256=_sha(frame), producing_attempt_fence=token.attempt_fence,
            producing_job_attempt_id=token.job_attempt_id)
        db.execute('INSERT INTO knowledge_members VALUES(?,?,?,?,?,?)',
                   (token.job_id, ordinal, frame, canonical_bytes(identity),
                    token.attempt_fence, token.job_attempt_id))
        return identity

    @staticmethod
    def _producer(db, token, member, row):
        identity = _load(MemberIdentity, row['identity'])
        if (identity.ordinal != row['ordinal'] or identity.ordinal != member.ordinal
                or identity.source_member_sha256 != record_digest(member)
                or identity.record_sha256 != _sha(row['document'])
                or identity.producing_attempt_fence != row['producing_attempt_fence']
                or identity.producing_job_attempt_id != row['producing_job_attempt_id']):
            raise ValueError('knowledge_member_corrupt')
        if identity.producing_attempt_fence > token.attempt_fence or not db.execute(
            'SELECT 1 FROM knowledge_attempts WHERE job_id=? AND attempt_fence=? AND job_attempt_id=?',
            (token.job_id, identity.producing_attempt_fence, identity.producing_job_attempt_id)
        ).fetchone():
            raise ValueError('knowledge_producer_invalid')
        return identity

    def _promotion_members(self, db, token, spec, profile, budget):
        sources = list(self._sources(db, token.job_id))
        if ([source.ordinal for source in sources] != list(range(spec.input.source_count))
                or inventory_digest(sources) != spec.input.inventory_sha256
                or len({source.source.source_ref for source in sources}) != len(sources)):
            raise ValueError('knowledge_inventory_invalid')
        staged = db.execute('SELECT * FROM knowledge_members WHERE job_id=? ORDER BY ordinal', (token.job_id,)).fetchall()
        if len(staged) != len(sources):
            raise ValueError('knowledge_member_missing')
        members, frames, live = [], [], {}
        for member, row in zip(sources, staged, strict=True):
            identity = self._producer(db, token, member, row)
            source = self._source(db, spec, member, budget)
            record = self.source_guard.record(profile, source, row['document'])
            frame = v2.encode_record(record, reference_profile=True)
            location = (member.location.conversation_id, member.location.message_id)
            members.append(SealMember(**dict(identity.model_dump(), record_sha256=_sha(frame)),
                creator_account_id=spec.creator_account_id, conversation_id=location[0], message_id=location[1],
                participant_id=source.sender_id, source_ref=member.source.source_ref,
                source_version=member.source.source_version, source_revision=member.source_revision,
                text_sha256=member.text_sha256))
            frames.append(frame)
            live[location] = source
        return tuple(members), frames, live

    def _require_fresh_seal(self, token, sealed_at):
        now = self.clock()
        if not sealed_at <= now < sealed_at + MAX_SEAL_SAMPLE_AGE:
            raise ValueError('knowledge_sealing_time_invalid')
        if now >= token.lease_expires_at:
            raise ValueError('knowledge_sealing_time_invalid')

    def commit(self, token, *, policy):
        """Seal complete members and return the original manifest."""
        with self.database.transaction() as db:
            return self.commit_in(db, token, policy=policy)

    def commit_in(self, db, token, *, policy, return_capture=False):
        self._immediate_transaction(db)
        _require_dormant_write(policy)
        token = _typed(AttemptToken, token)
        reader, budget = ResultReader(db), self._budget()
        existing = reader.locate(token.job_id, by_job=True, budget=budget)
        if existing is not None:
            result = self._verify_result(db, reader, existing, policy)
            seal = result.capture.seal
            self._write_scope(db, seal.spec, policy, 'commit')
            if (seal.manifest.attempt_fence != token.attempt_fence
                    or seal.manifest.job_attempt_id != token.job_attempt_id):
                raise ValueError('knowledge_attempt_stale')
            return result if return_capture else result.manifest
        row, spec, profile = self._job(db, token.job_id, policy)
        self._write_scope(db, spec, policy, 'commit')
        intent = self._module_intent(db, spec.job_id)
        if intent and intent['authority_kind'] == 'preview':
            raise ValueError('knowledge_preview_output_required')
        self._attempt(row, token)
        receipts = reader._receipts(spec.job_id, spec.contribution_id)
        if len(receipts) != int(intent is not None) or (intent is not None and (
                intent['state'] != 'running' or intent['contribution_id'] != spec.contribution_id
                or intent['installation_id'] != spec.installation_id
                or intent['creator_account_id'] != spec.creator_account_id)):
            raise ValueError('knowledge_receipt_invalid')
        capacity_values(db, 'canonical_capacity')
        claimed_at = self._active_claim(db, token)
        members, frames, live = self._promotion_members(db, token, spec, profile, budget)
        valid_until = self._source_valid_until(db, spec.job_id)
        manifest = ContributionManifest(contribution_id=spec.contribution_id, job_id=spec.job_id,
            attempt_fence=token.attempt_fence, job_attempt_id=token.job_attempt_id,
            scope_sha256=record_digest(spec), member_count=len(members),
            ordered_members_sha256=members_digest(members), profile_sha256=profile.identity_digest(),
            authorization_epoch=policy.authorization_epoch.value, source_valid_until=valid_until)
        self._write_scope(db, spec, policy, 'commit')
        self._attempt(row, token)
        spec_z = zlib.compress(row['spec'])
        budget.check()
        try:
            self._intern_profile(db, profile)
            # Intern the profile before sampling sealed_at, which the digest includes.
            sealed_at = self.clock()
            self._claim_time(token, claimed_at, sealed_at, 'knowledge_sealing_time_invalid')
            if valid_until is not None and valid_until <= sealed_at:
                raise ValueError('knowledge_source_expired')
            seal = SealDigestInput(job_id=spec.job_id, contribution_id=spec.contribution_id,
                installation_id=spec.installation_id, organization_id=spec.organization_id,
                creator_account_id=spec.creator_account_id, account_ref=self.source_guard.account_ref(spec.creator_account_id),
                spec_sha256=manifest.scope_sha256, profile_sha256=manifest.profile_sha256,
                authorization_epoch=manifest.authorization_epoch, sealing_attempt_fence=token.attempt_fence,
                sealing_job_attempt_id=token.job_attempt_id, member_count=len(members),
                manifest_sha256=record_digest(manifest), source_valid_until=valid_until,
                created_at=row['created_at'], sealed_at=sealed_at, members=members)
            digest = seal_digest(seal)
            header = dict(seal.model_dump(exclude={'members'}), spec_z=spec_z, seal_sha256=digest)
            if db.execute("PRAGMA user_version").fetchone()[0] >= 49:
                header['issued_days'] = account_retention(db, spec.creator_account_id).source_days
            self._require_fresh_seal(token, sealed_at)
            db.execute(f'INSERT INTO knowledge_seals ({",".join(header)}) VALUES ({",".join("?" for _ in header)})',
                       tuple(header.values()))
            for member, frame in zip(members, frames, strict=True):
                budget.check()
                self._require_fresh_seal(token, sealed_at)
                db.execute('INSERT INTO knowledge_results (job_id,ordinal,creator_account_id,conversation_id,message_id,'
                           'participant_id,source_ref,source_version,source_revision,text_sha256,source_member_sha256,'
                           'record_sha256,producing_attempt_fence,producing_job_attempt_id,payload) '
                           'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (spec.job_id, member.ordinal, member.creator_account_id, member.conversation_id,
                            member.message_id, member.participant_id, member.source_ref, member.source_version,
                            member.source_revision, member.text_sha256, member.source_member_sha256, member.record_sha256,
                            member.producing_attempt_fence, member.producing_job_attempt_id, frame))
            rows = reader.capture_promotion(spec.job_id, budget)
            result = validate_committed(rows, live, scope=origin_scope(spec), now=self.clock(),
                                        source_guard=self.source_guard)
            if (result.outcome != 'valid' or result.manifest != manifest or rows.origin.proof.seal != seal
                    or any(m.frame != frame for m, frame in zip(result.capture.seal.members, frames, strict=True))):
                raise ValueError(result.reason or 'knowledge_promotion_mismatch')
            budget.check()
            self._finish_promotion(db, row, token, spec, policy, intent, valid_until, digest)
        except BaseException:
            db._mark_rollback_only()
            raise
        return result if return_capture else result.manifest

    def _finish_promotion(self, db, row, token, spec, policy, intent, valid_until, digest):
        self._scope(policy, spec)
        self._write_scope(db, spec, policy, 'commit')
        self._attempt(row, token)
        self._claim_time(token, self._active_claim(db, token), self.clock(), 'knowledge_attempt_stale')
        if valid_until is not None and valid_until <= self.clock():
            raise ValueError('knowledge_source_expired')
        if intent is not None and db.execute(
            "UPDATE text_analysis_intents SET state='committed' WHERE job_id=? AND contribution_id=? "
            "AND state='running' AND authority_kind='license' AND spec_sha256=?",
            (token.job_id, spec.contribution_id, row['spec_sha256'])
        ).rowcount != 1:
            raise ValueError('knowledge_receipt_invalid')
        removed = db.execute("DELETE FROM knowledge_jobs WHERE job_id=? AND state='running' AND attempt_fence=? "
                             "AND job_attempt_id=? AND lease_expires_at=?",
                             (token.job_id, token.attempt_fence, token.job_attempt_id, token.lease_expires_at))
        if (removed.rowcount != 1 or any(db.execute(f'SELECT 1 FROM {table} WHERE job_id=? LIMIT 1', (token.job_id,)).fetchone()
                for table in ('knowledge_jobs', 'knowledge_sources', 'knowledge_members', 'knowledge_attempts'))
                or not db.execute('SELECT 1 FROM knowledge_seals WHERE job_id=? AND seal_sha256=?',
                                  (token.job_id, digest)).fetchone()):
            raise ValueError('knowledge_promotion_cleanup_failed')
        capacity_values(db, 'canonical_capacity')

    def commit_preview_in(self, db, token, frame, *, policy):
        from app.persistence.text_analysis_jobs import TextAnalysisJobStore
        return TextAnalysisJobStore(self).commit_preview_in(db, token, frame, policy=policy)

    def finish_without_output_in(self, db, token, outcome, *, policy):
        from app.persistence.text_analysis_jobs import TextAnalysisJobStore
        return TextAnalysisJobStore(self).finish_without_output_in(db, token, outcome, policy=policy)

    def validate_sealed_execution_in(self, db, job_id, *, policy, context, location):
        self._owned_connection(db)
        self._scope(policy, context)
        reader = ResultReader(db)
        origin = reader.locate(job_id, by_job=True)
        scope = (context.creator_account_id, context.installation_id, context.organization_id)
        rows = reader.capture(origin, limit=1)
        if rows.spec is not None and (policy.identity.principal_id != context.principal_id or any(
            getattr(rows.spec, field) != getattr(context, field)
            for field in ('algorithm_artifacts_sha256', 'policy_identity_sha256')
        )):
            return CommittedValidation('invalid', 'knowledge_module_binding_invalid'), None
        live = {}
        if rows.spec is not None and rows.spec.creator_account_id == scope[0]:
            budget = self._budget()
            live[location] = self.source_guard.read_source(db, rows.spec, location, budget, self.clock())
            budget.check()
        result = validate_committed(rows, live, scope=scope, now=self.clock(), source_guard=self.source_guard,
                                    profile_sha256=context.algorithm_profile_sha256, expected_location=location)
        return result, result.capture.seal.members[0].frame if result.outcome == 'valid' else None

    def _verify_result(self, db, reader, origin, policy):
        self._owned_connection(db)
        if origin is None or origin.error is not None:
            raise ValueError(origin.error if origin else 'knowledge_contribution_unavailable')
        budget = self._budget()
        rows = reader.capture(origin)
        scope, live = None, {}
        if rows.spec is not None:
            self._scope(policy, rows.spec)
            scope = (rows.spec.creator_account_id, policy.identity_authority.installation_id,
                     policy.identity_authority.organization_id)
            for location in rows.locations:
                live[location] = self.source_guard.read_source(db, rows.spec, location, budget, self.clock())
        result = validate_committed(rows, live, scope=scope, now=self.clock(), source_guard=self.source_guard)
        budget.check()
        if result.outcome != 'valid':
            raise ValueError(result.reason)
        return result

    def _verified(self, db, contribution_id, policy):
        reader = ResultReader(db)
        return self._verify_result(db, reader, reader.locate(contribution_id), policy)

    def read_sealed_plan_in(self, db, job_id, *, policy):
        self._owned_connection(db)
        reader = ResultReader(db)
        result = self._verify_result(db, reader, reader.locate(job_id, by_job=True), policy)
        seal = result.capture.seal
        return seal.spec, seal.profile, tuple(member.source for member in seal.members)

    @contextmanager
    def read_validated(self, contribution_id, *, policy):
        """Hold the source snapshot through a bounded recovery operation."""
        with self.database.transaction() as db:
            reader = ResultReader(db)
            yield db, self._verify_result(db, reader, reader.locate(contribution_id), policy)
            self._verify_result(db, reader, reader.locate(contribution_id), policy)

    @contextmanager
    def read_committed(self, contribution_id, *, policy):
        with self.read_validated(contribution_id, policy=policy) as (db, result):
            seal = result.capture.seal
            yield db, seal.manifest, seal.spec, seal.profile

    def get_committed(self, contribution_id, *, policy):
        with self.read_committed(contribution_id, policy=policy) as (_, manifest, _, _):
            return manifest

    def export_document(self, contribution_id, *, policy):
        """Return exact result bytes and producer lineage under a verified manifest."""
        with self.read_validated(contribution_id, policy=policy) as (_, result):
            seal = result.capture.seal
            return {'manifest': seal.manifest.model_dump(mode='json'), 'job': seal.spec.model_dump(mode='json'),
                    'profile': seal.profile.model_dump(mode='json'), 'members': [
                        {'identity': MemberIdentity.model_validate(
                             member.identity.model_dump(include=set(MemberIdentity.model_fields))).model_dump(mode='json'),
                         'source': member.source.model_dump(mode='json'),
                         'finding_ids': finding_ids(contribution_id, member.frame, record=record),
                         'record_utf8': member.frame.decode('utf8')}
                        for member, (record, _) in zip(seal.members, result.records, strict=True)]}


def _retire_account_settings(connection, account_id):
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='findings_selections'").fetchone():
        remove_in(connection, account_id)
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_enrollments'").fetchone():
        connection.execute("UPDATE text_analysis_enrollments SET state='retired' "
                           "WHERE creator_account_id=? AND state!='retired'", (account_id,))
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_account_current'").fetchone():
        connection.execute('UPDATE text_analysis_account_current SET enrollment_id=NULL, '
            'mode_version=CASE WHEN mode_version<9007199254740991 THEN mode_version+1 ELSE mode_version END '
            'WHERE creator_account_id=? AND enrollment_id IS NOT NULL', (account_id,))


def retire_restored_account(connection, account_id):
    """The barrier already checked every source. Retire work with no locator too."""
    _retire_account_settings(connection, account_id)
    connection.execute("""INSERT INTO knowledge_retiring
        SELECT k.job_id FROM knowledge_seals k WHERE k.creator_account_id=?
        AND NOT EXISTS (SELECT 1 FROM knowledge_result_locations r
            WHERE r.job_id=k.job_id AND r.creator_account_id=k.creator_account_id)""", (account_id,))
    connection.execute("""DELETE FROM knowledge_jobs AS j WHERE j.creator_account_id=?
        AND NOT EXISTS (SELECT 1 FROM knowledge_sources s
            WHERE s.job_id=j.job_id AND s.creator_account_id=j.creator_account_id)""", (account_id,))


def retire_scope(connection, account_id, scope_kind, scope_key):
    """Erase content in the source-deletion transaction, including stale locators."""
    if not connection.execute("PRAGMA main.table_info(knowledge_jobs)").fetchone():
        return
    durable = connection.execute("PRAGMA main.table_info(knowledge_seals)").fetchone()
    if scope_kind == 'account':
        _retire_account_settings(connection, account_id)
        if durable:
            connection.execute('INSERT INTO knowledge_retiring SELECT job_id FROM knowledge_seals '
                               'WHERE creator_account_id=?', (account_id,))
        connection.execute('DELETE FROM knowledge_jobs WHERE creator_account_id=?', (account_id,))
        return
    column = {'message': 'message_id', 'conversation': 'conversation_id', 'participant': 'participant_id'}.get(scope_kind)
    if column is None:
        raise ValueError('knowledge_retirement_scope_invalid')
    if durable:
        connection.execute(f'INSERT INTO knowledge_retiring SELECT DISTINCT job_id FROM knowledge_result_locations '
                           f'WHERE creator_account_id=? AND {column}=?', (account_id, scope_key))
    connection.execute(f'DELETE FROM knowledge_jobs WHERE job_id IN (SELECT job_id FROM knowledge_sources '
                       f'WHERE creator_account_id=? AND {column}=?)', (account_id, scope_key))


def storage_high_water(connection):
    """Bind exact canonical result, staging and attempt bytes in backup metadata."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_jobs'").fetchone():
        return None
    digest = hashlib.sha256(b'knowledge-storage.v1\0')
    count = 0
    tables = ['knowledge_store_identity', 'knowledge_retirement_epochs',
                  'knowledge_jobs', 'knowledge_attempts', 'knowledge_sources', 'knowledge_members',
                  'knowledge_contributions', 'knowledge_retired_intents']
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_intents'").fetchone():
        tables += ['text_analysis_enrollments', 'text_analysis_intents',
                   'text_analysis_preview_admissions', 'text_analysis_preview_outputs']
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_enrollment_capsules'").fetchone():
        tables += ['text_analysis_enrollment_capsules', 'text_analysis_account_current',
                   'text_analysis_enrollment_commands']
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_preview_requests'").fetchone():
        tables += ['text_analysis_preview_requests', 'text_analysis_preview_capsules']
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='authoritative_pair'").fetchone():
        tables += ['authoritative_pair']
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_client_intents'").fetchone():
        tables += ['text_analysis_client_intents']
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='findings_selections'").fetchone():
        tables.append('findings_selections')
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_seals'").fetchone():
        tables += ['knowledge_result_profiles', 'knowledge_seals', 'knowledge_results']
    for table in tables:
        for row in connection.execute(f'SELECT * FROM {table} ORDER BY 1,2'):
            value = [v.hex() if type(v) is bytes else v for v in row]
            raw = json.dumps([table, value], ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii')
            digest.update(len(raw).to_bytes(8, 'big'))
            digest.update(raw)
            count += 1
    return {'rows': count, 'sha256': digest.hexdigest()}


def _retire_archive_results(connection, now, account, source_sweep):
    retention = account_retention(connection, account)
    if retention.preview_days != retention.source_days:
        # A preview is an operational sample. Only visit preview requests,
        # even when this account has years of licensed results.
        end = now - timedelta(days=retention.preview_days)
        connection.execute("""DELETE FROM knowledge_jobs WHERE job_id IN (
            SELECT i.job_id FROM text_analysis_intents i INDEXED BY text_analysis_intents_preview
            CROSS JOIN knowledge_sources s ON s.job_id=i.job_id
            CROSS JOIN account_messages m USING(creator_account_id,message_id)
            WHERE i.authority_kind='preview' AND i.creator_account_id=?
            AND retention_utc_us(m.sent_at)<=?)""", (account, retention_utc_us(end.isoformat())))
    cutoff = retention.analysis_cutoff(now)
    if cutoff is None or (source_sweep and retention.shared):
        # Message deletion in this transaction already retires each linked result.
        return
    # Issued deadlines cannot be used after the archive period changes.
    # Seek the original send times. Never alter a sealed result in place.
    for working, vault in ((0, 0), (0, 1), (1, 0), (1, 1)):
        values = (account, working, vault, retention_utc_us(cutoff.isoformat()))
        due = """SELECT DISTINCT r.job_id FROM archive_membership a INDEXED BY archive_membership_due
                 CROSS JOIN {} r USING(creator_account_id,message_id)
                 WHERE a.creator_account_id=? AND a.working_purpose=? AND a.vault_purpose=?
                 AND retention_utc_us(a.source_event_at)<=?"""
        connection.execute('INSERT INTO knowledge_retiring ' + due.format('knowledge_results'), values)
        connection.execute('DELETE FROM knowledge_jobs WHERE job_id IN (' + due.format('knowledge_sources') + ')', values)


def retire_expired(connection, now, account_id=None, *, source_sweep=False):
    """Retire one-message jobs and indivisible older proofs as soon as any input expires."""
    if not connection.execute("PRAGMA main.table_info(knowledge_jobs)").fetchone():
        return
    if connection.execute('PRAGMA user_version').fetchone()[0] >= 49:
        if account_id is None:
            for (account,) in connection.execute("SELECT creator_account_id FROM account_heads"):
                retire_expired(connection, now, account, source_sweep=source_sweep)
            return
        # The gate can close after a longer period was selected. Even if that
        # choice has since changed, issued deadlines no longer describe the account.
        if connection.execute("SELECT 1 FROM archive_policies WHERE creator_account_id=? AND policy_revision>0",
                              (account_id,)).fetchone():
            _retire_archive_results(connection, now, account_id, source_sweep)
            return
    retention_period = timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)
    cutoff_time = now - retention_period
    cutoff = cutoff_time.isoformat()
    if connection.execute("PRAGMA main.table_info(knowledge_seals)").fetchone():
        scope = '' if account_id is None else 'creator_account_id=?4 AND '
        # Keep candidates whose source and cutoff round to the same SQLite millisecond.
        deadline = cutoff_time.timestamp() + retention_period.total_seconds()
        values = (deadline + 0.002, deadline - 0.001, cutoff)
        connection.execute(
            'INSERT INTO knowledge_retiring SELECT job_id FROM knowledge_seals k WHERE '
            f'{scope}source_valid_until<=?1 AND (source_valid_until<?2 OR EXISTS('
            'SELECT 1 FROM knowledge_result_locations r JOIN account_messages m USING(creator_account_id,message_id) '
            'WHERE r.job_id=k.job_id AND julianday(m.sent_at)<=julianday(?3)))',
            values if account_id is None else (*values, account_id),
        )
    connection.execute('DELETE FROM knowledge_jobs WHERE job_id IN ('
        'SELECT s.job_id FROM knowledge_sources s JOIN account_messages m '
        'ON m.creator_account_id=s.creator_account_id AND m.message_id=s.message_id '
        'WHERE julianday(m.sent_at)<=julianday(?) AND (? IS NULL OR m.creator_account_id=?))', (cutoff, account_id, account_id))


def reconcile_restored(connection, now):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_jobs'").fetchone():
        return
    retire_expired(connection, now)
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_seals'").fetchone():
        connection.execute('DELETE FROM knowledge_jobs WHERE job_id IN (SELECT job_id FROM knowledge_seals)')
    connection.execute("UPDATE knowledge_jobs SET state='pending',job_attempt_id=NULL,lease_expires_at=NULL WHERE state='running'")
    ContributionRepository.verify_capacity_in(connection)
