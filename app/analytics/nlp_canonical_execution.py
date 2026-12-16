"""Canonical licensed execution and sealed member reuse."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib

from app.analytics.nlp_findings_store import source_binding
from app.analytics.query_execution import QuestionLimitExceeded
from app.models.knowledge_contributions import (
    AttemptToken, SourceMemberSpec, SourceScopedInput, inventory_digest,
)
from app.models.text_analysis_jobs import SourceScopedPlan
from app.nlp.profiles import canonical_bytes
from app.persistence import sqlite_api
from app.persistence.contributions import ContributionRepository
from app.persistence.database import SQLiteConfigurationError
from app.persistence.text_analysis_authority import FixtureTextAnalysisLifecycle, TextAnalysisAuthorityStore
from app.persistence.text_analysis_installed import InstalledTextAnalysisRecords
from app.persistence.text_analysis_jobs import TextAnalysisJobStore
from app.security.text_analysis_policy import decode_run_context


@dataclass(frozen=True, slots=True)
class CanonicalWork:
    job_id: str
    contribution_id: str
    attempt: AttemptToken | None
    staged_record: bytes | None
    sealed: bool
    terminal_reason: str | None = None
    integrity_reason: str | None = None
    validated_record: object | None = None


class CanonicalFindingsExecution:
    """One exact licensed enrollment and its canonical write authority."""

    def __init__(self, repository, authority_store, *, enrollment_id, identity_policy,
                 current_evidence=None, lifecycle=None, fixture_only=False):
        if type(repository) is not ContributionRepository or type(authority_store) is not TextAnalysisAuthorityStore:
            raise ValueError('nlp_canonical_owner_invalid')
        self.repository = repository
        self.authority_store = authority_store
        self.jobs = TextAnalysisJobStore(repository)
        self.enrollment_id = enrollment_id
        self.policy = identity_policy
        self.evidence = current_evidence
        self.lifecycle = lifecycle
        self.fixture_only = fixture_only
        with repository.database.read() as db:
            _, enrollment = self.jobs.read_enrollment_in(db, enrollment_id, policy=identity_policy)
        self.context = decode_run_context(enrollment.run_context)
        self.parameters = enrollment.parameters
        if lifecycle is not None and (type(lifecycle) not in (FixtureTextAnalysisLifecycle, InstalledTextAnalysisRecords)
                or lifecycle.canonical_database is not repository.database):
            raise ValueError('nlp_canonical_owner_invalid')

    def _fence(self, phase, *, connections=None):
        return self.authority_store.transition_fence(self.policy, self.context, kind='license', phase=phase, connections=connections,
            evidence=self.evidence, lifecycle=self.lifecycle, fixture_only=self.fixture_only)

    def _reuse(self, db, receipt, original, policy):
        location = (original.location.conversation_id, original.location.message_id)
        try:
            result, record = self.repository.validate_sealed_execution_in(
                db, receipt.job_id, policy=policy, context=self.context, location=location)
        except (sqlite_api.Error, SQLiteConfigurationError, QuestionLimitExceeded):
            return None
        if result.outcome == 'valid':
            return CanonicalWork(receipt.job_id, receipt.contribution_id, None, record, True,
                                 validated_record=result.records[0][0])
        if result.outcome == 'invalid':
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'message',?,2,1)",
                       (self.context.creator_account_id, location[1]))
            return CanonicalWork(receipt.job_id, receipt.contribution_id, None, None, False,
                                 integrity_reason=result.reason)
        return None

    def begin(self, profile, original, *, lease_seconds, connections=None):
        if (original.account_id != self.context.creator_account_id
                or profile.identity_digest() != self.context.algorithm_profile_sha256):
            raise ValueError('nlp_canonical_selection_mismatch')
        member = SourceMemberSpec(ordinal=0, location=original.location.model_dump(), source=source_binding(original),
            source_revision=original.source_revision, text_sha256=hashlib.sha256(original.text.encode('utf-8')).hexdigest())
        with self.repository.database.transaction(connections=connections) as db:
            existing = self.jobs.find_child_in(db, self.enrollment_id, member, policy=self.policy)
            if existing is not None:
                if existing.state == 'result_deleted':
                    return None
                if existing.state == 'committed':
                    return self._reuse(db, existing, original, self.policy)
                if existing.state == 'failed':
                    self.repository.read_execution_member_in(db, existing.job_id, policy=self.policy)
                    if existing.terminal_reason not in ('unsupported_input', 'record_limit'):
                        raise ValueError('nlp_canonical_terminal_invalid')
                    return CanonicalWork(existing.job_id, existing.contribution_id, None, None, False, existing.terminal_reason)
        # Baseline replay above needs no execution authority. For new work reserve
        # active authority once. Each phase checks it again inside the same writer.
        plan = SourceScopedPlan(**self.parameters.model_dump(mode='python'), input=SourceScopedInput(
            canonical_revision=member.source_revision, inventory_sha256=inventory_digest((member,))))
        with self._fence('start', connections=connections) as policy, self.repository.database.transaction(connections=connections) as db:
            receipt = self.jobs.prepare_child_in(db, self.enrollment_id, plan, (member,),
                profile_bytes=canonical_bytes(profile), policy=policy)
            if receipt.state == 'failed':
                self.repository.read_execution_member_in(db, receipt.job_id, policy=policy)
                if receipt.terminal_reason not in ('unsupported_input', 'record_limit'):
                    raise ValueError('nlp_canonical_terminal_invalid')
                return CanonicalWork(receipt.job_id, receipt.contribution_id, None, None, False, receipt.terminal_reason)
            if receipt.state == 'result_deleted':
                return None
            if receipt.state == 'committed':
                return self._reuse(db, receipt, original, policy)
            self.jobs.activate_in(db, receipt.job_id, policy=policy)
            retained = self.repository.read_execution_member_in(db, receipt.job_id, policy=policy)
            if retained.lease_expires_at is not None and retained.lease_expires_at > self.repository.clock():
                return None
            token = self.repository.claim_attempt_in(db, receipt.job_id, expected_fence=retained.attempt_fence,
                lease_seconds=lease_seconds, policy=policy)
            return CanonicalWork(receipt.job_id, receipt.contribution_id, token, retained.staged_record, False)

    def check(self, work, *, connections=None):
        if work.sealed or work.attempt is None:
            raise ValueError('nlp_canonical_attempt_missing')
        with self._fence('resume', connections=connections) as policy, self.repository.database.transaction(connections=connections) as db:
            return self.repository.read_execution_member_in(db, work.job_id, policy=policy, attempt=work.attempt)

    def seal(self, work, frame=None, *, connections=None):
        if work.sealed:
            return
        if work.attempt is None:
            raise ValueError('nlp_canonical_attempt_missing')
        with self._fence('commit', connections=connections) as policy, self.repository.database.transaction(connections=connections) as db:
            if frame is not None:
                self.repository.stage_member_in(db, work.attempt, 0, frame, policy=policy)
            self.repository.commit_in(db, work.attempt, policy=policy)

    def finish_without_output(self, work, reason):
        if work.attempt is None:
            raise ValueError('nlp_canonical_attempt_missing')
        with self._fence('commit') as policy, self.repository.database.transaction() as db:
            return self.jobs.finish_licensed_without_output_in(db, work.attempt, reason=reason, policy=policy)
