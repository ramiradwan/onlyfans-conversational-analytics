"""Dormant canonical enrichment storage and authenticated recovery reads."""
from __future__ import annotations

import hashlib
import json
import time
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
from app.persistence.database import capacity_values
from app.persistence.findings_selection import remove_in
from app.persistence.retention import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.security.runtime_policy import RuntimePolicy, authorized_account

MAX_MEMBERS = 4096
PAGE_SIZE = 64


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


def _load(model, raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('knowledge_duplicate_key')
            result[key] = value
        return result
    document = json.loads(raw, object_pairs_hook=unique)
    if model is JobSpec:
        version = document.get('schema_version') if isinstance(document, dict) else None
        if version == 'knowledge-job.v2':
            model = SourceScopedJobSpec
        elif version != 'knowledge-job.v1':
            raise ValueError('knowledge_job_version_invalid')
    return model.model_validate_json(raw)


def _typed(model, value):
    return _load(model, canonical_bytes(value))


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


# Both readers capture the whole ordered inventory and its producing attempts.
COMMITTED_SOURCE_FIELDS = """s.ordinal, s.creator_account_id AS source_account_id,
    s.conversation_id, s.message_id, s.source_ref AS stored_source_ref, s.document AS member,
    m.document AS record, m.identity, m.producing_attempt_fence, m.producing_job_attempt_id,
    a.job_id IS NOT NULL AS producer_exists"""
COMMITTED_SOURCE_JOINS = """LEFT JOIN knowledge_members AS m ON m.job_id=s.job_id AND m.ordinal=s.ordinal
    LEFT JOIN knowledge_attempts AS a ON a.job_id=m.job_id AND a.attempt_fence=m.producing_attempt_fence
        AND a.job_attempt_id=m.producing_job_attempt_id"""


@dataclass(frozen=True, slots=True)
class CommittedValidation:
    outcome: str
    reason: str | None = None
    manifest: ContributionManifest | None = None
    profile: AnalysisProfile | SubsetAnalysisProfile | None = None
    records: tuple = ()


def decode_committed_spec(raw):
    try:
        return _load(JobSpec, raw)
    except (TypeError, ValueError):
        return None


def validate_committed(job, spec, contribution, sources, live, *, scope, now, source_guard,
                       profile_sha256=None, expected_location=None):
    """Validate captured rows and source evidence without reading either store."""
    if sources is None:
        return CommittedValidation('not_readable', 'knowledge_read_unavailable')
    if spec is None or record_digest(spec) != job['spec_sha256'] or spec.job_id != job['job_id']:
        return CommittedValidation('invalid', 'knowledge_job_corrupt')
    if ((spec.creator_account_id, spec.installation_id, spec.organization_id) != scope
            or (job['creator_account_id'], job['installation_id']) != scope[:2]):
        return CommittedValidation('invalid', 'knowledge_scope_invalid')
    try:
        profile = read_profile(job['profile'])
    except (TypeError, ValueError):
        return CommittedValidation('invalid', 'knowledge_profile_corrupt')
    profile_digest = profile.identity_digest()
    if (profile_digest != spec.algorithm_profile_sha256
            or profile_sha256 is not None and profile_digest != profile_sha256):
        return CommittedValidation('invalid', 'knowledge_profile_corrupt')
    if contribution is None:
        return CommittedValidation('invalid', 'knowledge_contribution_unavailable')
    try:
        manifest = _load(ContributionManifest, contribution['manifest'])
    except (TypeError, ValueError):
        return CommittedValidation('invalid', 'knowledge_manifest_corrupt')
    if (job['state'] != 'committed' or record_digest(manifest) != contribution['manifest_sha256']
            or manifest.scope_sha256 != job['spec_sha256'] or manifest.job_id != spec.job_id
            or manifest.contribution_id != spec.contribution_id
            or manifest.contribution_id != contribution['contribution_id']
            or manifest.contribution_id != job['contribution_id']
            or manifest.profile_sha256 != profile_digest
            or manifest.attempt_fence != contribution['sealing_attempt_fence']
            or manifest.job_attempt_id != contribution['sealing_job_attempt_id']
            or manifest.source_valid_until != contribution['source_valid_until']):
        return CommittedValidation('invalid', 'knowledge_manifest_corrupt')
    try:
        members = tuple(_load(SourceMemberSpec, row['member']) for row in sources)
    except (TypeError, ValueError):
        return CommittedValidation('invalid', 'knowledge_inventory_invalid')
    if (len(members) != spec.input.source_count or inventory_digest(members) != spec.input.inventory_sha256
            or any(member.ordinal != ordinal or row['ordinal'] != ordinal
                   for ordinal, (member, row) in enumerate(zip(members, sources)))):
        return CommittedValidation('invalid', 'knowledge_inventory_invalid')
    if expected_location is not None and (
        len(members) != 1 or (members[0].location.conversation_id, members[0].location.message_id) != expected_location
    ):
        return CommittedValidation('invalid', 'knowledge_inventory_invalid')
    identities, captured = [], []
    for member, row in zip(members, sources):
        if (row['source_account_id'] != spec.creator_account_id
                or (member.location.conversation_id, member.location.message_id) !=
                   (row['conversation_id'], row['message_id'])
                or member.source.source_ref != row['stored_source_ref']):
            return CommittedValidation('invalid', 'knowledge_inventory_invalid')
        if row['record'] is None:
            return CommittedValidation('invalid', 'knowledge_member_missing')
        try:
            identity = _load(MemberIdentity, row['identity'])
            frame = bytes(row['record'])
        except (TypeError, ValueError):
            return CommittedValidation('invalid', 'knowledge_member_corrupt')
        if (identity.ordinal != member.ordinal or identity.source_member_sha256 != record_digest(member)
                or identity.record_sha256 != _sha(frame)
                or identity.producing_attempt_fence != row['producing_attempt_fence']
                or identity.producing_job_attempt_id != row['producing_job_attempt_id']):
            return CommittedValidation('invalid', 'knowledge_member_corrupt')
        if not row['producer_exists']:
            return CommittedValidation('invalid', 'knowledge_producer_invalid')
        identities.append(identity)
        captured.append((member, live.get((row['conversation_id'], row['message_id'])), frame))
    if (manifest.member_count != len(identities)
            or manifest.ordered_members_sha256 != members_digest(identities)):
        return CommittedValidation('invalid', 'knowledge_manifest_corrupt')
    expiry, records = [], []
    for (member, source, frame), identity in zip(captured, identities):
        if source is None:
            return CommittedValidation('superseded', 'knowledge_source_changed')
        current = source_guard.binding(source)
        if (source.account_id != spec.creator_account_id or member.source.account_scope != current.account_scope
                or member.source.source_ref != current.source_ref):
            return CommittedValidation('invalid', 'knowledge_inventory_invalid')
        if member.source.source_version != current.source_version:
            return CommittedValidation('superseded', 'knowledge_source_changed')
        if member.source != current or _sha(source.text.encode('utf-8')) != member.text_sha256:
            return CommittedValidation('invalid', 'knowledge_source_digest_mismatch')
        expiry.append(source.sent_at.timestamp() + PARTICIPANT_ANALYTICS_MAX_DAYS * 86400)
        if expiry[-1] <= now:
            return CommittedValidation('superseded', 'knowledge_source_expired')
        try:
            record = source_guard.record(profile, source, frame)
        except ValueError:
            return CommittedValidation('invalid', 'knowledge_member_corrupt')
        records.append((record, identity.record_sha256))
    if manifest.source_valid_until != min(expiry, default=None):
        return CommittedValidation('invalid', 'knowledge_manifest_corrupt')
    return CommittedValidation('valid', manifest=manifest, profile=profile, records=tuple(records))


def finding_ids(contribution_id, raw):
    """Stable identifiers derived from immutable source/task/occurrence coordinates."""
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
        return values['job_rows'], values['storage_units']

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
        profile = read_profile(bytes(row['profile']))
        if profile.identity_digest() != spec.algorithm_profile_sha256:
            raise ValueError('knowledge_profile_corrupt')
        return row, spec, profile

    def _sources(self, db, job_id):
        self._owned_connection(db)
        for row in db.execute('SELECT document FROM knowledge_sources WHERE job_id=? ORDER BY ordinal', (job_id,)):
            yield _load(SourceMemberSpec, row[0])

    def _source(self, db, spec, member, budget):
        self._owned_connection(db)
        self._budget()
        return self.source_guard.source(db, spec, member, budget, self.clock())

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
        stored = db.execute('SELECT document FROM knowledge_sources WHERE job_id=? AND ordinal=?',
                            (job_id, ordinal)).fetchone()
        if stored is None:
            raise ValueError('knowledge_member_missing')
        member = _load(SourceMemberSpec, stored[0])
        budget = self._budget()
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
        old = db.execute('SELECT * FROM knowledge_jobs WHERE job_id=? OR (installation_id=? AND request_id=?)',
                         (spec.job_id, spec.installation_id, spec.request_id)).fetchone()
        if old:
            if (bytes(old['spec']) != raw or bytes(old['profile']) != profile_raw
                    or list(self._sources(db, spec.job_id)) != members):
                raise ValueError('knowledge_intent_conflict')
            self._write_scope(db, spec, policy, 'prepare')
            return dict(old)
        self._write_scope(db, spec, policy, 'prepare')
        if initial_state == 'prepared' and not intent:
            raise ValueError('knowledge_prepared_context_required')
        if not scoped:
            self._current_input(db, spec, budget)
        jobs, used = self._capacity(db)
        if (jobs >= 4096
                or used + len(raw) + len(profile_raw) + sum(len(canonical_bytes(m)) for m in members) > self.max_storage_bytes):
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

    def _source_valid_until(self, db, job_id):
        self._owned_connection(db)
        from app.persistence.retention import PARTICIPANT_ANALYTICS_MAX_DAYS
        return min((datetime.fromisoformat(r[0]).timestamp() + PARTICIPANT_ANALYTICS_MAX_DAYS * 86400
                    for r in db.execute('SELECT m.sent_at FROM knowledge_sources s JOIN account_messages m '
                        'ON m.creator_account_id=s.creator_account_id AND m.message_id=s.message_id WHERE s.job_id=?',
                        (job_id,))), default=None)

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
        existing = db.execute('SELECT document,identity FROM knowledge_members WHERE job_id=? AND ordinal=?',
                              (token.job_id, ordinal)).fetchone()
        if existing:
            if bytes(existing[0]) != frame:
                raise ValueError('knowledge_member_conflict')
            return _load(MemberIdentity, existing[1])
        _, used = self._capacity(db)
        if used + len(frame) > self.max_storage_bytes:
            raise ValueError('knowledge_storage_full')
        identity = MemberIdentity(ordinal=ordinal, source_member_sha256=record_digest(member),
            record_sha256=_sha(frame), producing_attempt_fence=token.attempt_fence,
            producing_job_attempt_id=token.job_attempt_id)
        db.execute('INSERT INTO knowledge_members VALUES(?,?,?,?,?,?)',
                   (token.job_id, ordinal, frame, canonical_bytes(identity),
                    token.attempt_fence, token.job_attempt_id))
        return identity

    def _members(self, db, job_id, profile, spec, budget):
        identities = []
        sources = list(self._sources(db, job_id))
        if (inventory_digest(sources) != spec.input.inventory_sha256
                or [s.ordinal for s in sources] != list(range(spec.input.source_count))):
            raise ValueError('knowledge_inventory_invalid')
        for member in sources:
            source = self._source(db, spec, member, budget)
            row = db.execute('SELECT * FROM knowledge_members WHERE job_id=? AND ordinal=?', (job_id, member.ordinal)).fetchone()
            if row is None:
                raise ValueError('knowledge_member_missing')
            identity = _load(MemberIdentity, row['identity'])
            if (identity.ordinal != member.ordinal or identity.source_member_sha256 != record_digest(member)
                    or identity.record_sha256 != _sha(bytes(row['document']))
                    or identity.producing_attempt_fence != row['producing_attempt_fence']
                    or identity.producing_job_attempt_id != row['producing_job_attempt_id']):
                raise ValueError('knowledge_member_corrupt')
            if not db.execute('SELECT 1 FROM knowledge_attempts WHERE job_id=? AND attempt_fence=? AND job_attempt_id=?',
                              (job_id, identity.producing_attempt_fence, identity.producing_job_attempt_id)).fetchone():
                raise ValueError('knowledge_producer_invalid')
            self.source_guard.record(profile, source, bytes(row['document']))
            identities.append(identity)
        if len(identities) != spec.input.source_count:
            raise ValueError('knowledge_inventory_invalid')
        return identities

    def commit(self, token, *, policy):
        """Seal complete members; no projection write occurs in this transaction."""
        with self.database.transaction() as db:
            return self.commit_in(db, token, policy=policy)

    def commit_in(self, db, token, *, policy):
        """Seal complete members; no projection write occurs in this transaction."""
        self._transaction(db)
        _require_dormant_write(policy)
        token = _typed(AttemptToken, token)
        row, spec, profile = self._job(db, token.job_id, policy)
        self._write_scope(db, spec, policy, 'commit')
        intent = self._module_intent(db, spec.job_id)
        if intent and intent['authority_kind'] == 'preview':
            raise ValueError('knowledge_preview_output_required')
        existing = db.execute('SELECT * FROM knowledge_contributions WHERE job_id=?', (token.job_id,)).fetchone()
        if existing:
            if (existing['sealing_attempt_fence'] != token.attempt_fence
                    or existing['sealing_job_attempt_id'] != token.job_attempt_id):
                raise ValueError('knowledge_attempt_stale')
            self._verified(db, existing, policy)
            return _load(ContributionManifest, existing['manifest'])
        self._attempt(row, token)
        budget = self._budget()
        identities = self._members(db, token.job_id, profile, spec, budget)
        budget.check()
        valid_until = self._source_valid_until(db, spec.job_id)
        self._attempt(row, token)
        if valid_until is not None and valid_until <= self.clock():
            raise ValueError('knowledge_source_expired')
        manifest = ContributionManifest(contribution_id=spec.contribution_id, job_id=spec.job_id,
            attempt_fence=token.attempt_fence, job_attempt_id=token.job_attempt_id,
            scope_sha256=record_digest(spec), member_count=len(identities),
            ordered_members_sha256=members_digest(identities), profile_sha256=profile.identity_digest(),
            authorization_epoch=policy.authorization_epoch.value, source_valid_until=valid_until)
        db.execute('INSERT INTO knowledge_contributions VALUES(?,?,?,?,?,?,?)',
                   (spec.contribution_id, spec.job_id, canonical_bytes(manifest), record_digest(manifest),
                    token.attempt_fence, token.job_attempt_id, valid_until))
        db.execute("UPDATE knowledge_jobs SET state='committed',lease_expires_at=NULL,committed_at=? WHERE job_id=?",
                   (self.clock(), spec.job_id))
        return manifest

    def commit_preview_in(self, db, token, frame, *, policy):
        from app.persistence.text_analysis_jobs import TextAnalysisJobStore
        return TextAnalysisJobStore(self).commit_preview_in(db, token, frame, policy=policy)

    def finish_without_output_in(self, db, token, outcome, *, policy):
        from app.persistence.text_analysis_jobs import TextAnalysisJobStore
        return TextAnalysisJobStore(self).finish_without_output_in(db, token, outcome, policy=policy)

    @staticmethod
    def _committed_sources(db, job_id):
        return db.execute(f'SELECT {COMMITTED_SOURCE_FIELDS} FROM knowledge_sources AS s '
                          f'{COMMITTED_SOURCE_JOINS} WHERE s.job_id=? ORDER BY s.ordinal', (job_id,)).fetchall()

    def validate_sealed_execution_in(self, db, job_id, *, policy, context, location):
        self._owned_connection(db)
        self._scope(policy, context)
        job = db.execute('SELECT * FROM knowledge_jobs WHERE job_id=?', (job_id,)).fetchone()
        if job is None:
            return CommittedValidation('invalid', 'knowledge_job_unavailable'), None
        spec = decode_committed_spec(job['spec'])
        scope = (context.creator_account_id, context.installation_id, context.organization_id)
        contribution = db.execute('SELECT * FROM knowledge_contributions WHERE job_id=?', (job_id,)).fetchone()
        sources = self._committed_sources(db, job_id)
        live = {}
        if spec is not None and spec.creator_account_id == scope[0]:
            budget = self._budget()
            live[location] = self.source_guard.read_source(db, spec, location, budget)
            budget.check()
        result = validate_committed(job, spec, contribution, sources, live, scope=scope, now=self.clock(),
                                    source_guard=self.source_guard, profile_sha256=context.algorithm_profile_sha256,
                                    expected_location=location)
        return result, bytes(sources[0]['record']) if result.outcome == 'valid' else None

    def _verified(self, db, contribution, policy):
        self._owned_connection(db)
        job = db.execute('SELECT * FROM knowledge_jobs WHERE job_id=?', (contribution['job_id'],)).fetchone()
        if job is None:
            raise ValueError('knowledge_job_unavailable')
        spec = decode_committed_spec(job['spec'])
        live, scope = {}, None
        sources = self._committed_sources(db, job['job_id'])
        if spec is not None:
            self._scope(policy, spec)
            authority = policy.identity_authority
            scope = (spec.creator_account_id, authority.installation_id, authority.organization_id)
            budget = self._budget()
            for row in sources:
                location = (row['conversation_id'], row['message_id'])
                live[location] = self.source_guard.read_source(db, spec, location, budget)
        result = validate_committed(job, spec, contribution, sources, live, scope=scope,
                                    now=self.clock(), source_guard=self.source_guard)
        if spec is not None:
            budget.check()
        if result.outcome != 'valid':
            raise ValueError(result.reason)
        return result.manifest, spec, result.profile

    @contextmanager
    def read_committed(self, contribution_id, *, policy):
        """Hold the source snapshot through a bounded recovery operation."""
        with self.database.transaction() as db:
            contribution = db.execute('SELECT * FROM knowledge_contributions WHERE contribution_id=?', (contribution_id,)).fetchone()
            if contribution is None:
                raise ValueError('knowledge_contribution_unavailable')
            manifest, spec, profile = self._verified(db, contribution, policy)
            yield db, manifest, spec, profile
            self._verified(db, contribution, policy)

    def get_committed(self, contribution_id, *, policy):
        with self.read_committed(contribution_id, policy=policy) as (_, manifest, _, _):
            return manifest

    def export_document(self, contribution_id, *, policy):
        """Return exact result bytes and producer lineage under a verified manifest."""
        with self.read_committed(contribution_id, policy=policy) as (db, manifest, spec, profile):
            return {'manifest': manifest.model_dump(mode='json'), 'job': spec.model_dump(mode='json'),
                    'profile': profile.model_dump(mode='json'), 'members': [
                        {'identity': _load(MemberIdentity, r['identity']).model_dump(mode='json'),
                         'source': _load(SourceMemberSpec, r['source']).model_dump(mode='json'),
                         'finding_ids': finding_ids(spec.contribution_id, bytes(r['document'])),
                         'record_utf8': bytes(r['document']).decode('utf8')}
                        for r in db.execute('SELECT m.*,s.document AS source FROM knowledge_members m '
                          'JOIN knowledge_sources s USING(job_id,ordinal) WHERE m.job_id=? ORDER BY ordinal', (spec.job_id,))]}


def retire_scope(connection, account_id, scope_kind, scope_key):
    """Erase content in the source-deletion transaction, including stale locators."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_jobs'").fetchone():
        return
    durable = connection.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_seals'").fetchone()
    if scope_kind == 'account':
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='findings_selections'").fetchone():
            remove_in(connection, account_id)
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_enrollments'").fetchone():
            connection.execute("UPDATE text_analysis_enrollments SET state='retired' "
                               "WHERE creator_account_id=? AND state!='retired'", (account_id,))
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='text_analysis_account_current'").fetchone():
            connection.execute('UPDATE text_analysis_account_current SET enrollment_id=NULL, '
                'mode_version=CASE WHEN mode_version<9007199254740991 THEN mode_version+1 ELSE mode_version END '
                'WHERE creator_account_id=? AND enrollment_id IS NOT NULL', (account_id,))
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


def retire_expired(connection, now, account_id=None):
    """Conservatively erase whole contributions if any member expires."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_jobs'").fetchone():
        return
    from app.persistence.retention import PARTICIPANT_ANALYTICS_MAX_DAYS
    retention_period = timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)
    cutoff_time = now - retention_period
    cutoff = cutoff_time.isoformat()
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_seals'").fetchone():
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
