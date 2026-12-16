"""Explicit current-view reconstruction from immutable canonical findings."""
from __future__ import annotations

from base64 import b64encode
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
import hashlib
import json
import time
from uuid import UUID

from app.analytics.nlp_findings_store import FindingsStore, encoded
from app.analytics.nlp_report_maintenance import ReportMaintenance
from app.analytics.nlp_report_read import _canonical, _publication, _report_state
from app.nlp.presentation import frozen_labels
from app.analytics.opaque_refs import account_ref
from app.nlp.profiles import read_profile
from app.persistence.contributions import ContributionRepository
from app.persistence.committed_results import RecoveryMember
from app.models.knowledge_contributions import record_digest
from app.persistence.findings_selection import select_in
from app.persistence.nlp_dependencies import DependencyPersistence
from app.security.runtime_policy import RuntimePolicy, authorized_account


@dataclass(frozen=True)
class RecoveryTicket:
    account: str
    intent: str
    profile: bytes
    references: tuple[tuple[str, str], ...]
    authority: tuple
    selection: str
    source_token: str
    presentation: bytes | None
    normalization: bytes | None
    decision: tuple
    phase: str = 'pending'


def _binding(references, presentation, normalization, organization):
    # At most 64 UUID/digest pairs, 64 KiB of original labels and one policy
    # fingerprint. The immutable contribution supplies the profile bytes.
    return encoded({
        'references': references, 'organization': organization,
        'presentation': None if presentation is None else b64encode(presentation).decode('ascii'),
        'normalization': None if normalization is None else hashlib.sha256(normalization).hexdigest(),
    })


def _choice(db, account, installation):
    return db.execute(
        "SELECT s.*,i.store_id,coalesce(p.incarnation,i.restore_incarnation) AS incarnation,"
        "e.state AS execution_state FROM findings_selections s "
        "JOIN knowledge_store_identity i ON i.singleton=1 "
        "LEFT JOIN authoritative_pair p ON p.singleton=i.singleton "
        "LEFT JOIN text_analysis_enrollments e ON e.enrollment_id=s.enrollment_id "
        "WHERE s.creator_account_id=? AND s.installation_id=? "
        "AND (p.singleton IS NULL OR (p.valid=1 AND p.installation_id=s.installation_id "
        "AND p.canonical_store_id=i.store_id))", (account, installation),
    ).fetchone()


def _decision(row):
    return row['store_id'], row['incarnation'], row['installation_id'], row['selection_version']


def _resolver(profile, raw):
    if raw is None:
        return None
    if type(raw) is not bytes or len(raw) > 65536:
        raise ValueError('nlp_recovery_presentation_invalid')
    labels = json.loads(raw)
    def resolve(identity):
        matches = [item for item in labels if all(item.get(k) == v for k, v in identity.items())]
        if len(matches) != 1:
            raise ValueError('nlp_recovery_presentation_invalid')
        if matches[0].get('label_status') == 'id_only':
            return None
        return {**identity, 'display_label': matches[0]['display_label']}
    if frozen_labels(profile, resolve) != labels:
        raise ValueError('nlp_recovery_presentation_invalid')
    return resolve


class RecoveryCoordinator:
    """Own no worker; callers explicitly advance bounded recovery pages."""
    def __init__(self, repository, authority, source, projections, *, policy, clock,
                 cancellation_check=None, deadline=None):
        if type(repository) is not ContributionRepository or type(authority) is not DependencyPersistence:
            raise ValueError('nlp_recovery_owner_required')
        if type(policy) is not RuntimePolicy or source.history.database is not repository.database:
            raise ValueError('nlp_recovery_owner_mismatch')
        self.repository, self.authority, self.source = repository, authority, source
        self.projections, self.policy, self.clock = projections, policy, clock
        self.cancelled, self.deadline = cancellation_check, deadline
        self.findings = FindingsStore(projections.database, source=source)

    def check(self):
        if self.cancelled is not None and self.cancelled():
            raise ValueError('nlp_recovery_cancelled')
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise ValueError('nlp_recovery_deadline')

    def _stop_requested(self):
        return ((self.policy.expires_at is not None and self.policy.expires_at <= self.clock())
                or (self.cancelled is not None and self.cancelled())
                or (self.deadline is not None and time.monotonic() >= self.deadline))

    def authorize(self, account):
        self.check()
        authorized_account(self.policy, account)
        if self.authority.read_epoch() != self.policy.authorization_epoch.value:
            raise ValueError('nlp_recovery_read_authority_changed')
        if self.policy.expires_at is not None and self.policy.expires_at <= self.clock():
            raise ValueError('nlp_recovery_read_expired')

    def _records(self, account, profile, references):
        """Preflight the whole pinned selection before permitting publication."""
        if (type(references) is not tuple or not 1 <= len(references) <= 64
                or any(type(r) is not tuple or len(r) != 2 or any(type(v) is not str for v in r) for r in references)
                or len({r[0] for r in references}) != len(references)):
            raise ValueError('nlp_recovery_references_invalid')
        records = {}
        for contribution, expected in sorted(references):
            self.authorize(account)
            with self.repository.read_validated(contribution, policy=self.policy) as (_, result):
                seal = result.capture.seal
                if (record_digest(seal.manifest) != expected
                        or seal.manifest.profile_sha256 != profile.identity_digest()):
                    raise ValueError('nlp_recovery_manifest_changed')
                for member, (record, _) in zip(seal.members, result.records, strict=True):
                    self.check()
                    if record.source.account_scope != account_ref(account):
                        raise ValueError('nlp_recovery_account_mismatch')
                    key = record.source.source_ref
                    candidate = RecoveryMember(seal, member, record)
                    if key in records:
                        if not records[key].matches(candidate):
                            raise ValueError('nlp_recovery_result_conflict')
                        continue
                    records[key] = candidate
                    if len(records) > 100000:
                        raise ValueError('nlp_recovery_record_limit')
        return records

    def _selection(self, account):
        return encoded(self.findings.selection_token(account)).decode()

    def _current_owner(self, account, references):
        for contribution, _ in references:
            try:
                with self.repository.read_committed(contribution, policy=self.policy) as (db, manifest, spec, _):
                    self.authorize(account)
                    if spec.creator_account_id != account:
                        raise ValueError('nlp_recovery_account_mismatch')
                    current = db.execute('SELECT enrollment_id FROM text_analysis_account_current '
                        'WHERE installation_id=? AND creator_account_id=?', (spec.installation_id, account)).fetchone()
                    if current is None or current['enrollment_id'] is None:
                        continue
                    intent = db.execute('SELECT enrollment_id FROM text_analysis_intents WHERE job_id=? '
                        'AND contribution_id=? AND installation_id=? AND creator_account_id=?',
                        (manifest.job_id, contribution, spec.installation_id, account)).fetchone()
                    if intent is None or intent['enrollment_id'] != current['enrollment_id']:
                        raise ValueError('nlp_recovery_current_owner_conflict')
            except ValueError:
                self.authorize(account)
                raise

    @contextmanager
    def visibility(self, ticket):
        self.authorize(ticket.account)
        profile = read_profile(ticket.profile)
        with self.authority.recovery_visibility(profile.identity_digest(), expected=ticket.authority):
            self.authorize(ticket.account)
            self._current_owner(ticket.account, ticket.references)
            self._check_selection(ticket)
            if self.source.erasure_source_identity(ticket.account) != ticket.source_token:
                raise ValueError('nlp_recovery_source_changed')
            yield
            self._current_owner(ticket.account, ticket.references)
            self._check_selection(ticket)
            self.authorize(ticket.account)

    @contextmanager
    def commit_guard(self, ticket):
        with self.visibility(ticket):
            with self.source.dependency_selection_guard(ticket.account, ticket.source_token):
                self.authorize(ticket.account)
                yield

    def _bind(self, db, account, digest, intent, binding):
        installation = self.policy.identity_authority.installation_id
        row = _choice(db, account, installation)
        if row is not None:
            if row['state'] == 'removed':
                if row['recovery_intent'] == intent:
                    raise ValueError('nlp_recovery_intent_stale')
            elif row['profile_sha256'] != digest:
                raise ValueError('nlp_recovery_profile_conflict')
            elif row['enrollment_id'] is not None:
                # Reconstructing the current owner does not replace its selection.
                if row['execution_state'] not in ('paused', 'retired'):
                    raise ValueError('nlp_recovery_selection_busy')
                return _decision(row)
            elif row['recovery_intent'] == intent:
                if row['selection_binding'] != binding:
                    raise ValueError('nlp_recovery_intent_conflict')
                return _decision(row)
        select_in(db, installation, account, digest, intent=intent, binding=binding)
        if self.repository._capacity(db)[1] > self.repository.max_storage_bytes:
            raise ValueError('knowledge_storage_full')
        row = _choice(db, account, installation)
        if row is None:
            raise ValueError('nlp_recovery_selection_changed')
        return _decision(row)

    def _check_selection(self, ticket):
        self.check()
        if type(ticket) is not RecoveryTicket or ticket.phase not in ('pending', 'complete'):
            raise ValueError('nlp_recovery_ticket_invalid')
        from app.analytics.nlp_literals import _POLICY_BYTES
        if ticket.normalization is not None and ticket.normalization != _POLICY_BYTES:
            raise ValueError('nlp_recovery_normalization_invalid')
        _resolver(read_profile(ticket.profile), ticket.presentation)
        installation = self.policy.identity_authority.installation_id
        with self.repository.database.read() as db:
            row = _choice(db, ticket.account, installation)
        if (row is None or row['state'] != 'selected' or _decision(row) != ticket.decision
                or row['profile_sha256'] != read_profile(ticket.profile).identity_digest()
                or (row['enrollment_id'] is None and (
                    row['recovery_intent'] != ticket.intent
                    or row['selection_binding'] != _binding(ticket.references, ticket.presentation, ticket.normalization,
                                                       self.policy.identity_authority.organization_id)))
                or (row['enrollment_id'] is not None and row['execution_state'] not in ('paused', 'retired'))):
            raise ValueError('nlp_recovery_selection_changed')
        state = self.findings.state(ticket.account)
        if (self._selection(ticket.account) != ticket.selection or state['mode'] != 'paused'
                or read_profile(state['profile_json']).identity_digest() != read_profile(ticket.profile).identity_digest()):
            raise ValueError('nlp_recovery_selection_changed')

    def begin(self, account, profile, references, *, intent, presentation=None, normalization=None):
        self.authorize(account)
        if type(intent) is not str or str(UUID(intent)) != intent or UUID(intent).version != 4:
            raise ValueError('nlp_recovery_intent_invalid')
        profile = read_profile(profile.model_dump_json())
        _resolver(profile, presentation)
        from app.analytics.nlp_literals import _POLICY_BYTES
        if normalization is not None and type(normalization) is not bytes:
            raise ValueError('nlp_recovery_normalization_invalid')
        # Unsupported original policy makes only the supplementary view unavailable.
        normalization = normalization if normalization == _POLICY_BYTES else None
        self._records(account, profile, references)
        token = self.source.erasure_source_identity(account)
        with self.authority.recovery_visibility(profile.identity_digest()) as barrier:
            self.authorize(account)
            self._current_owner(account, references)
            with self.source.dependency_selection_guard(account, token) as db:
                current = self.findings.selection_token(account)
                try:
                    state = self.findings.state(account)
                except ValueError as error:
                    if str(error) != 'nlp_account_missing':
                        raise
                    state = None
                if state is not None and state['mode'] == 'enabled':
                    raise ValueError('nlp_recovery_selection_busy')
                if state is not None and state['mode'] == 'withdrawn':
                    raise ValueError('nlp_profile_withdrawn')
                if state is not None and state['mode'] == 'removed' and state['dependency_intent'] == intent:
                    raise ValueError('nlp_recovery_intent_stale')
                if (state is not None and state['mode'] != 'removed'
                        and read_profile(state['profile_json']).identity_digest() != profile.identity_digest()):
                    raise ValueError('nlp_recovery_profile_conflict')
                self.authorize(account)
                decision = self._bind(db, account, profile.identity_digest(), intent,
                                      _binding(references, presentation, normalization,
                                               self.policy.identity_authority.organization_id))
            if state is None or state['mode'] == 'removed':
                self.authorize(account)
                self.findings.select(account, profile, mode='paused', expected=current, intent=intent)
            ticket = RecoveryTicket(account, intent, profile.model_dump_json().encode(), references,
                barrier, self._selection(account), token, presentation, normalization, decision)
            self._check_selection(ticket)
        return ticket


    def step(self, ticket, *, limit=64):
        if type(limit) is not int or not 1 <= limit <= 64:
            raise ValueError('nlp_recovery_page_invalid')
        with self.visibility(ticket):
            if ticket.phase == 'complete':
                return ticket
        reports = ReportMaintenance(self.repository.database, self.projections,
                                    clock=lambda: self.clock().timestamp(), page=limit)
        reports.cancelled = self._stop_requested
        result = reports.run(ticket.account, commit_guard=partial(self.commit_guard, ticket))
        self.authorize(ticket.account)
        if result.outcome not in ('idle', 'applied'):
            raise ValueError('nlp_recovery_incomplete')
        return ticket if result.more else replace(ticket, phase='complete')

    def finish(self, ticket):
        if ticket.phase != 'complete':
            raise ValueError('nlp_recovery_incomplete')
        with self.visibility(ticket):
            profile = read_profile(ticket.profile)
            records = self._records(ticket.account, profile, ticket.references)
        expected = {key: value.member.identity.record_sha256 for key, value in records.items()}
        ref = account_ref(ticket.account)
        with self.commit_guard(ticket):
            with self.repository.database.read_snapshot() as c:
                selected = _canonical(c, ticket.account, {})
            with self.projections.database.read_snapshot() as db:
                state = _report_state(db, ref, selected, self.clock())
                actual = dict(db.execute("SELECT source_ref,record_sha256 FROM nlp_report_sources "
                                         "WHERE account_ref=? AND status='record'", (ref,)))
                if state['availability'] != 'available' or actual != expected:
                    raise ValueError('nlp_recovery_record_conflict')
                from app.analytics.nlp_literal_read import literal_unavailable
                literals = (ticket.normalization is not None
                            and any(binding.task == 'concept_mentions' for binding in profile.bindings)
                            and literal_unavailable(db, ref, selected.recovery) is None)
                self.authorize(ticket.account)
                return {'publication': _publication(state),
                        'literal_availability': 'current' if literals else 'unavailable'}
