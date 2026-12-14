"""Explicitly constructed background processing and frozen findings publication."""
from __future__ import annotations

from datetime import timedelta
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
import hashlib
import json
import time
from threading import Lock, current_thread
from typing import Literal
from uuid import uuid4

from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.identity import source_identity
from app.analytics.nlp_findings_store import (
    FrozenFindings, FindingsStore, MAX_LOCATORS, MAX_SOURCES, PAGE_SIZE,
    encoded, findings_scan_identity, source_binding,
)
from app.analytics.nlp_execution import require_findings_execution
from app.analytics.opaque_refs import account_ref
from app.analytics.pipeline import AnalyticsPipeline
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.nlp import v2
from app.nlp.profiles import read_profile
from app.persistence.database import ProcessingConnections

_EXECUTION = Lock()


@contextmanager
def execution_slot():
    """Acquire the shared nonblocking inference owner."""
    require_findings_execution()
    acquired = _EXECUTION.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            _EXECUTION.release()


def infer_component(profile, component, original, execute, *, cancelled, remaining_ms,
                    failure_policy: Literal["licensed_failed_tasks", "propagate"] = "propagate"):
    """Validate one component; only dispatch failures permit licensed fallback."""
    if failure_policy not in ('licensed_failed_tasks', 'propagate'):
        raise ValueError('nlp_failure_policy_invalid')
    if cancelled():
        return False
    remaining = min(120_000, remaining_ms())
    if remaining < 1:
        return False
    request = v2.WorkerRequest(request_id=uuid4().hex, profile_sha256=profile.identity_digest(),
        component_id=component.component_id, component_sha256=component.identity_digest(),
        tasks=tuple(task.task for task in component.tasks), deadline_ms=remaining,
        items=(v2.WorkerInput(request_item_id='message', text=original.text,
            text_sha256=hashlib.sha256(original.text.encode()).hexdigest()),))
    v2.validate_request(profile, request.model_dump_json().encode())
    failed = False
    try:
        response = v2.validate_response(profile, request, execute(request, cancelled))
        results = list(response.items[0].tasks)
    except Exception:
        if failure_policy == 'propagate':
            raise
        failed, results = True, []
    if cancelled():
        return False
    if failed:
        for task in component.tasks:
            payload = {'task': task.task, 'outcome': 'failed', 'reason': 'worker_failure',
                'coverage': {'source_codepoints': len(original.text), 'examined': [],
                    'excluded': ([{'start': 0, 'end': len(original.text)}] if original.text else []),
                    'limits_reached': []}, 'findings': []}
            results.append(v2.BoundTaskResult.model_validate_json(encoded(dict(
                component_id=component.component_id, component_sha256=component.identity_digest(),
                text_sha256=request.items[0].text_sha256, payload=payload))))
    return results


def infer_source(profile, original, execute, *, cancelled, remaining_ms, failure_policy: Literal["licensed_failed_tasks", "propagate"] = "licensed_failed_tasks"):
    """Validate sequential component results for one original source."""
    if failure_policy not in ('licensed_failed_tasks', 'propagate'):
        raise ValueError('nlp_failure_policy_invalid')
    results = []
    for component in profile.components:
        found = infer_component(profile,component,original,execute,cancelled=cancelled,
                                remaining_ms=remaining_ms,failure_policy=failure_policy)
        if found is False:
            return False
        results.extend(found)
    return results


@dataclass(slots=True)
class _CancellationState:
    error: Exception | None = None
    observed: bool = False
    full_runs: int = 0
    cheap_reads: int = 0


@dataclass(slots=True)
class _PendingSource:
    claim: object
    location: EvidenceLocation
    original: object
    work: object
    cancellation: _CancellationState
    results: list
    connections: ProcessingConnections | None = None


@dataclass(frozen=True, slots=True)
class _PublicationLimits:
    # Two units per source, two for scope entry, two for the final token check.
    max_records: int = 2 * MAX_LOCATORS + 4
    wall_clock_ms: int = 30_000


@dataclass(frozen=True, slots=True)
class _ReconciliationResult:
    complete: bool
    notification_revision: int

    def __bool__(self):
        return self.complete


class FrozenFindingsPipeline(AnalyticsPipeline):
    """A publication acknowledges only the notification frozen with its input."""
    def __init__(self, *args, notification_revision, on_published, dependency_guard=nullcontext, retained_anchor=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.notification_revision = notification_revision
        self._on_published = on_published
        self._dependency_guard = dependency_guard
        self.retained_anchor = retained_anchor

    def publish_candidate(self, candidate):
        with self._dependency_guard():
            run = super().publish_candidate(candidate)
            self._on_published()
            return run


class FindingsReadContext:
    """Source validation and reconstruction without execution dependencies."""
    def __init__(self, source, projections, *, authorize, clock, cancellation_check=None):
        self.source, self.projections = source, projections
        self.authorize, self.clock = authorize, clock
        self.cancellation_check = cancellation_check
        self.findings = FindingsStore(projections.database)

    def _processing_authorize(self, account, connections):
        if connections is not None and getattr(self, 'execution_service', None) is not None:
            return self.authorize(account, connections=connections)
        return self.authorize(account)

    def _dependency_admission(self, account_id):
        self.authorize(account_id)

    def _retain_enrollment(self, profile, allowance=None, *, connections=None):
        if getattr(self.dependencies, 'preparation_admission', None) is not None:
            return self.dependencies.retain(profile, binding=self.execution_binding, allowance=allowance,
                                            connections=connections)
        return self.dependencies.retain(profile, allowance=allowance)

    def _allowance(self):
        from app.services.nlp_dependencies import RecheckAllowance
        return RecheckAllowance(getattr(self.dependencies, 'monotonic', time.monotonic))

    def _budget(self):
        return QuestionBudget(QuestionLimits(max_records=100_000,wall_clock_ms=30_000),
                              cancellation_check=self.cancellation_check)

    def _read(self, account_id, location, budget):
        message = self.source.read_evidence_message(account_id, location, budget, exclude_system=True)
        if message is None or message.sent_at + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS) <= self.clock():
            return None
        return message

    def _publication_admission(self, account_id):
        self._admit_inventory(account_id)

    def _admit_inventory(self, account_id):
        """Validate live sources in bounded pages under one connection and deadline."""
        budget = QuestionBudget(_PublicationLimits(), cancellation_check=self.cancellation_check)
        self.authorize(account_id)
        self._dependency_admission(account_id)
        due, invalid, count = None, None, 0
        with self.source.open_question_scope(account_id, budget, verify_source_token=True,
                                              prepare_identity=True) as scope:
            canonical = scope.identity
            with self.projections.database.read() as db:
                cursor = db.execute('SELECT * FROM nlp_sources WHERE account_ref=? ORDER BY source_ref',
                    (self.findings.state(account_id)['account_ref'],))
                while page := cursor.fetchmany(PAGE_SIZE):
                    count += len(page)
                    if count > MAX_LOCATORS:
                        from app.analytics.query_execution import QuestionLimitExceeded
                        raise QuestionLimitExceeded()
                    self.authorize(account_id)
                    self._dependency_admission(account_id)
                    for row in page:
                        message = self._read(account_id, EvidenceLocation(
                            conversation_id=row['conversation_id'], message_id=row['message_id']), budget)
                        binding = source_binding(message) if message is not None else None
                        if (binding is None or binding.source_version != row['source_version']
                                or binding.speaker_ref != row['speaker_ref']):
                            invalid = row['source_ref']
                            break
                        expiry = message.sent_at + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)
                        due = expiry if due is None else min(due, expiry)
                    if invalid is not None:
                        break
        if invalid is not None:
            self.findings.invalidate_source(account_id, invalid)
            raise ValueError('nlp_source_invalid')
        self._cheap_publication_admission(account_id, due)
        budget.check()
        return canonical, due

    def _cheap_publication_admission(self, account_id, due):
        self.authorize(account_id)
        self._dependency_admission(account_id)
        if due is not None and due <= self.clock():
            raise ValueError('nlp_source_expired')

    def reconcile(self, account_id, *, maximum=MAX_SOURCES, connections=None):
        """Advance a bounded scan and select its notification revision."""
        if not 1 <= maximum <= MAX_SOURCES:
            raise ValueError('nlp_scan_limit')
        budget, count, complete = self._budget(),0,False
        self._processing_authorize(account_id, connections)
        with self.source.open_question_scope(account_id, budget, verify_source_token=True,
                                              prepare_identity=True) as scope:
            canonical = scope.identity
            state = self.findings.state(account_id, connections=connections)
            revision = state['notification_revision']
            identity = findings_scan_identity(canonical.revision, canonical.content_digest)
            complete = state['scan_identity']==identity and bool(state['scan_complete'])
            cursor = json.loads(state['scan_cursor']) if state['scan_identity']==identity else None
            while not complete and count < maximum:
                page=self.source.nlp_location_page(account_id,cursor,limit=min(PAGE_SIZE,maximum-count))
                sources=[]
                for location in page:
                    message=self._read(account_id,location,budget)
                    if message is not None:
                        sources.append((message,'live' if message.sent_at >= self.clock()-timedelta(days=1) else 'backfill'))
                epoch,expected_cursor=self.findings.reconcile_page(account_id,canonical,sources,cursor,complete=not page)
                scope.check(budget)
                next_cursor=([page[-1].conversation_id,page[-1].message_id] if page else cursor)
                revision = self.findings.finish_page(account_id, canonical, epoch, next_cursor, complete=not page,
                                                     expected_cursor=expected_cursor, check=budget.check)
                if not page:
                    complete = True
                    break
                cursor=next_cursor
                count+=len(page)
        budget.check()
        return _ReconciliationResult(complete, revision)

    def publish_literals(self, account_id, binding):
        """Seal only cached derivations under the existing live source owner."""
        from app.analytics.nlp_literals import publish
        if type(binding) is not FrozenFindings or binding.account_ref != account_ref(account_id):
            raise ValueError('nlp_literal_account_mismatch')
        budget = self._budget()
        self.authorize(account_id)
        with self.source.open_question_scope(account_id, budget, verify_source_token=True,
                                              prepare_identity=True) as scope:
            result = publish(self.projections.database, binding, canonical=scope.identity,
                             source_current=lambda: scope.check(budget), check=budget.check)
            scope.check(budget)
            return result

    def backfill_literals(self, account_id, binding, *, maximum=PAGE_SIZE):
        """Capture one bounded page of missing derivations without inference."""
        from app.analytics.nlp_findings_store import require_current_snapshot
        from app.analytics.nlp_literals import capture_record, supported, LiteralUnavailable
        if type(binding) is not FrozenFindings or binding.account_ref != account_ref(account_id):
            raise ValueError('nlp_literal_account_mismatch')
        if not 1 <= maximum <= PAGE_SIZE:
            raise ValueError('nlp_literal_backfill_limit')
        self.authorize(account_id)
        budget = self._budget()
        completed = 0
        with self.source.open_question_scope(account_id, budget, verify_source_token=True,
                                              prepare_identity=True) as scope:
            with self.projections.database.read() as db:
                if not supported(db):
                    raise LiteralUnavailable()
                value = require_current_snapshot(db, binding, scope.identity, verify_records=False)
                profile = read_profile(encoded(value['snapshot']['profile']))
                page = []
                for key in value['records']:
                    budget.check()
                    if not db.execute('SELECT 1 FROM nlp_literal_derivations WHERE account_ref=? AND record_digest=?',
                                      (binding.account_ref,key)).fetchone():
                        raw = db.execute('SELECT document FROM nlp_records WHERE account_ref=? AND record_digest=?',
                                         (binding.account_ref,key)).fetchone()
                        if raw is None or hashlib.sha256(bytes(raw[0])).hexdigest() != key:
                            raise ValueError('nlp_record_invalid')
                        record = v2.read_record(bytes(raw[0]))
                        location = db.execute('SELECT conversation_id,message_id FROM nlp_sources WHERE account_ref=? AND source_ref=?',
                                              (binding.account_ref,record.source.source_ref)).fetchone()
                        if location is None:
                            raise ValueError('nlp_source_invalid')
                        page.append((key,record,bytes(raw[0]),EvidenceLocation(conversation_id=location[0],message_id=location[1])))
                        if len(page) == maximum:
                            break
            for key,record,raw,location in page:
                budget.check()
                original = self._read(account_id,location,budget)
                if original is None or source_binding(original) != record.source:
                    raise ValueError('nlp_source_invalid')
                scope.check(budget)
                with self.projections.database.transaction() as db:
                    require_current_snapshot(db,binding,scope.identity,verify_records=False)
                    capture_record(db,profile,original,record,key,check=budget.check,record_bytes=raw)
                completed += 1
            scope.check(budget)
        return completed



# Sources one worker residence may run when concept mentions is the profile's only task.
# Each source sends one analysis request, so a full residence with setup, one cancel and
# teardown uses at most 69 of the native session's 256 request ids.
MENTION_RESIDENCE_SOURCES = 64
# Residence age after which no further source is admitted.
NEXT_SOURCE_SECONDS = 90


class FindingsRunner(FindingsReadContext):
    """Providers and background scheduling require explicit runtime configuration.

    Authorization raises on refusal. Execution readiness returns a boolean for
    the exact profile; it cannot confer authorization or release qualification.
    The adapter honors request deadlines and polls the cancellation callback.
    """
    def __init__(self, source, projections, *, authorize, execution_ready, adapter,
                 clock, enrichment=None, lease_clock=time.time, dependencies=None, label_resolver=None,
                 cancellation_check=None, canonical_execution=None, execution_service=None, execution_binding=None):
        if canonical_execution is not None:
            from app.analytics.nlp_canonical_execution import CanonicalFindingsExecution
            if type(canonical_execution) is not CanonicalFindingsExecution:
                raise ValueError('nlp_canonical_owner_invalid')
        self.canonical_execution = canonical_execution
        if execution_service is not None or execution_binding is not None:
            from app.services.text_analysis_execution import TextAnalysisExecutionService, LicensedFindingsBinding
            if (type(execution_service) is not TextAnalysisExecutionService or type(execution_binding) is not LicensedFindingsBinding
                    or execution_binding.execution is not canonical_execution):
                raise ValueError('nlp_execution_binding_invalid')
        self.execution_service, self.execution_binding = execution_service, execution_binding
        self.source, self.projections = source, projections
        self.authorize, self.execution_ready, self.adapter = authorize, execution_ready, adapter
        self.clock, self.enrichment = clock, enrichment
        self.dependencies = dependencies
        self.label_resolver = label_resolver
        self.cancellation_check = cancellation_check
        self.findings = FindingsStore(projections.database,clock=lease_clock)

    def _dependency_admission(self, account_id):
        if self.dependencies is not None:
            profile = read_profile(self.findings.state(account_id)['profile_json'])
            if self.execution_service is not None:
                self.execution_service.authorize_binding(self.execution_binding, account_id)
                state = self.dependencies.persistence.authority()
                if state['trust_sha256'] is None or profile.identity_digest() in state['withdrawals']:
                    raise ValueError('nlp_recovery_authority_unavailable')
                return
            if not self.dependencies.ready(profile):
                raise ValueError('nlp_dependency_unavailable')

    def process_one(self, account_id):
        require_findings_execution()
        if self.dependencies is None or self.canonical_execution is not None:
            return self._process_one(account_id)
        self.authorize(account_id)
        profile = read_profile(self.findings.state(account_id)['profile_json'])
        if not self.dependencies.ready(profile):
            return False
        with self.dependencies.retain(profile) as execute:
            return self._process_one(account_id, bound_adapter=execute if self.adapter is None else self.adapter,
                                     expected_profile=profile.identity_digest())

    def _prepare_source(self, account_id, state, profile, claim, *, turn_deadline=None, connections=None):
        """Return independently admitted source work, or an already handled outcome."""
        if claim.selection_epoch != state['selection_epoch'] or claim.admission_epoch != state['admission_epoch']:
            return None, False
        location = EvidenceLocation(conversation_id=claim.conversation_id,message_id=claim.message_id)
        original = self._read(account_id,location,self._budget())
        if original is None or source_binding(original).source_version != claim.source_version:
            # The inventory write follows the authorization and the checks a source start runs.
            self.authorize(account_id)
            if self.canonical_execution is not None:
                if not self._ready(profile):
                    return None, False
                with self.canonical_execution._fence('start'):
                    pass
            self.findings.invalidate_source(account_id,claim.source_ref)
            return None, False
        work = None
        if self.canonical_execution is not None:
            lease_seconds = min(120, int(claim.expires_at-self.findings.clock()))
            if turn_deadline is not None:
                lease_seconds = min(lease_seconds, int(turn_deadline-time.monotonic()))
            if lease_seconds < 1:
                return None, False
            work = self.canonical_execution.begin(profile, original, lease_seconds=lease_seconds, connections=connections)
            if work is None:
                return None, False
            self._budget().check()
            if work.terminal_reason is not None:
                self.authorize(account_id)
                self.findings.abandon(claim, work.terminal_reason)
                return None, True
            if work.sealed or work.staged_record is not None:
                if not work.sealed:
                    self.canonical_execution.seal(work, connections=connections)
                self._replay_canonical(work, claim)
                return None, True
        if any(len(original.text)>component.max_source_codepoints for component in profile.components):
            if work is not None:
                self.canonical_execution.finish_without_output(work, 'unsupported_input')
            self.findings.abandon(claim,'unsupported_input')
            return None, True
        return _PendingSource(claim, location, original, work, _CancellationState(), [], connections), False

    def _source_cancelled(self, account_id, profile, pending, *, polled=False):
        connections = pending.connections
        if connections is not None and connections.thread is not current_thread():
            connections = None
        cancellation = pending.cancellation
        if polled:
            # The memory read: the stop flags and the readiness facts this process holds.
            cancellation.cheap_reads += 1
        else:
            cancellation.full_runs += 1
            self._processing_authorize(account_id, connections)
        if cancellation.observed:
            return True
        try:
            if self.cancellation_check is not None and self.cancellation_check():
                cancellation.observed = True
                return True
        except Exception as error:
            cancellation.error = error
            raise
        if polled:
            return not self._resident(profile)
        stopped = not self.findings.valid_claim(pending.claim, connections=connections) or not self._ready(profile, connections=connections)
        if not stopped and pending.work is not None:
            self.canonical_execution.check(pending.work, connections=connections)
        return stopped

    def _resident(self, profile):
        return self.dependencies is None or self.dependencies.resident(profile)

    def _ready(self, profile, *, connections=None):
        # The runtime's readiness is the dependency service's own, so it is read once.
        if connections is not None and self.execution_service is not None and self.execution_ready == self.dependencies.ready:
            return self.dependencies.ready(profile, connections=connections)
        return self.execution_ready(profile) and (self.dependencies is None
            or self.execution_ready == self.dependencies.ready or self.dependencies.ready(profile))

    def _source_check(self, account_id, profile, pending, turn_deadline=None):
        """A source's stop check. Its poll reads memory. With canonical work a call reads memory too and the
        full form runs at the writer's admission. Without it a call runs in full."""
        expired = lambda: turn_deadline is not None and time.monotonic() >= turn_deadline
        polled = lambda: self._source_cancelled(account_id, profile, pending, polled=True) or expired()
        full = lambda: self._source_cancelled(account_id, profile, pending) or expired()
        if pending.work is None:
            full.poll = polled
            return full
        polled.poll, polled.admit = polled, full
        return polled

    def _remaining_ms(self, pending, *, turn_deadline=None):
        value = min(120_000, int((pending.claim.expires_at-self.findings.clock())*1000))
        if pending.work is not None:
            value = min(value, int((pending.work.attempt.lease_expires_at-self.canonical_execution.repository.clock())*1000))
        if turn_deadline is not None:
            value = min(value, int((turn_deadline-time.monotonic())*1000))
        return value

    def _finish_source(self, account_id, profile, pending, cancelled, allowance):
        if pending.cancellation.error is not None:
            self.authorize(account_id)
            raise pending.cancellation.error
        if pending.work is not None:
            latest = pending.original
        else:
            if cancelled():
                return False
            latest = self._read(account_id,pending.location,self._budget())
            if latest is None or source_binding(latest) != source_binding(pending.original):
                self.findings.invalidate_source(account_id,pending.claim.source_ref)
                return False
        # Dispatch order may differ; saved task order remains the exact profile order.
        order = {binding.task:index for index,binding in enumerate(profile.bindings)}
        results = sorted(pending.results, key=lambda result:order[result.payload.task])
        record_model = v2.SubsetEnrichmentRecord if profile.schema_version == 'nlp-profile.v3' else v2.EnrichmentRecord
        record = record_model(source=source_binding(latest),profile=profile,
            analyzed_at=self.clock().strftime('%Y-%m-%dT%H:%M:%SZ'),
            tasks=tuple(v2.StoredTask(source=source_binding(latest),profile_sha256=profile.identity_digest(),result=r) for r in results))
        try:
            frame = v2.encode_record(record)
        except ValueError:
            frame = None
        if pending.work is not None:
            # One guard right before the first durable write. The seal compares the source and the attempt itself.
            # Memory is read again after the claim's validity. A stop, lost readiness or the turn deadline during
            # that read ends the source.
            if cancelled() or allowance.run(cancelled.admit,
                                            lambda: not self.findings.valid_claim(pending.claim, connections=pending.connections) or cancelled()):
                return False
        if frame is None:
            if pending.work is not None:
                self.canonical_execution.finish_without_output(pending.work, 'record_limit')
            self.findings.abandon(pending.claim,'record_limit')
            return True
        if pending.work is not None:
            if pending.connections is None:
                self.canonical_execution.seal(pending.work, frame)
            else:
                self.canonical_execution.seal(pending.work, frame, connections=pending.connections)
            self._replay_canonical(pending.work, pending.claim)
            return True
        return self.findings.complete(pending.claim,profile,latest,frame)

    def _process_one(self, account_id, *, bound_adapter=None, expected_profile=None):
        """Perform one bounded job; projection reads never call this method."""
        require_findings_execution()
        if not _EXECUTION.acquire(blocking=False):
            return False
        claim = None
        try:
            self.authorize(account_id)
            self.reconcile(account_id)
            state = self.findings.state(account_id)
            profile = read_profile(state['profile_json'])
            if expected_profile is not None and profile.identity_digest() != expected_profile:
                return False
            if state['mode'] != 'enabled' or (self.canonical_execution is None and not self.execution_ready(profile)):
                return False
            claim = self.findings.claim(account_id)
            if claim is None:
                return False
            pending, handled = self._prepare_source(account_id,state,profile,claim)
            if pending is None:
                return handled
            if pending.work is not None and not self.execution_ready(profile):
                return False
            cancelled = self._source_check(account_id, profile, pending)
            allowance = self._allowance() if pending.work is not None else None
            if pending.work is not None and self.dependencies is not None:
                if not self.dependencies.ready(profile):
                    return False
                with self._retain_enrollment(profile, allowance) as retained_adapter:
                    results = self._infer_components(profile,pending.original,claim,cancelled,
                        self.adapter if self.adapter is not None else retained_adapter,pending.cancellation,work=pending.work)
            else:
                results = self._infer_components(profile,pending.original,claim,cancelled,bound_adapter,
                                                 pending.cancellation,work=pending.work)
            if pending.cancellation.error is not None:
                self.authorize(account_id)
                raise pending.cancellation.error
            if results is False:
                return False
            pending.results.extend(results)
            return self._finish_source(account_id,profile,pending,cancelled,allowance)
        finally:
            try:
                if claim is not None:
                    self.findings.release(claim)
            finally:
                _EXECUTION.release()

    def _next_source_admitted(self, account_id, profile, allowance, *, resident, yield_check=None, connections=None):
        """Read memory before the next claim. The full check runs here only when the allowance has run out."""
        if self.cancellation_check is not None and self.cancellation_check():
            return False
        # A waiting turn ends the residence between sources, never inside one.
        if yield_check is not None and yield_check():
            return False
        if not resident:
            return True

        def full():
            self._processing_authorize(account_id, connections)
            return not self._ready(profile, connections=connections)
        return not allowance.run(full, lambda: not self._resident(profile))

    def process_batch(self, account_id, *, maximum=2, yield_check=None):
        """Execute consecutive licensed sources under one bounded worker residence."""
        require_findings_execution()
        if type(maximum) is not int or not 1 <= maximum <= MENTION_RESIDENCE_SOURCES:
            raise ValueError('nlp_turn_limit')
        if self.canonical_execution is None or self.dependencies is None:
            raise ValueError('nlp_canonical_owner_missing')
        if not _EXECUTION.acquire(blocking=False):
            return False
        try:
            execution = self.canonical_execution
            findings = self.findings.database
            with ProcessingConnections(execution.authority_store.database, execution.repository.database,
                                       getattr(findings, 'processing_owner', findings)) as connections:
                return self._process_batch(account_id, maximum, yield_check, connections)
        finally:
            _EXECUTION.release()

    def _process_batch(self, account_id, maximum, yield_check, connections):
        completed, last_component, execute, claim = False, None, None, None
        try:
            self._processing_authorize(account_id, connections)
            self.reconcile(account_id, connections=connections)
            selected = self.findings.state(account_id, connections=connections)
            profile = read_profile(selected['profile_json'])
            if len(profile.components) != 1 or [task.task for task in profile.bindings] != ['concept_mentions']:
                maximum = min(maximum, 2)
            started = time.monotonic()
            turn_deadline = started + 120
            allowance = self._allowance()
            if selected['mode'] != 'enabled':
                return completed
            with ExitStack() as residence:
                for index in range(maximum):
                    if maximum > 2 and index and time.monotonic() >= started + NEXT_SOURCE_SECONDS:
                        break
                    # Each claim is compared with the selection this residence started with.
                    if not index:
                        # The stop flag before the first claim. Later claims read it with the rest.
                        if self.cancellation_check is not None and self.cancellation_check():
                            return completed
                    elif not self._next_source_admitted(account_id, profile, allowance,
                                                        resident=execute is not None, yield_check=yield_check, connections=connections):
                        return completed
                    # The admission callback can cross the claim cutoff.
                    now = time.monotonic()
                    if maximum > 2 and index and now >= started + NEXT_SOURCE_SECONDS:
                        break
                    remaining = int(turn_deadline-now)
                    if remaining < 1:
                        return completed
                    claim = self.findings.claim(account_id, connections=connections, deadline_seconds=120 if index==0 else min(120,remaining))
                    if claim is None:
                        return completed
                    settled = False
                    try:
                        pending, handled = self._prepare_source(account_id,selected,profile,claim,
                                                               turn_deadline=turn_deadline, connections=connections)
                        if pending is None:
                            completed = completed or handled
                            if handled:
                                settled = True
                                continue
                            return completed
                        # Memory, and before the worker scope opens the claim's validity.
                        if not self._resident(profile) or execute is None and not self.findings.valid_claim(claim, connections=connections):
                            return completed
                        if execute is None:
                            retained = residence.enter_context(self._retain_enrollment(profile, allowance, connections=connections))
                            execute = self.adapter if self.adapter is not None else retained
                        # Preserve an already prepared component across the source boundary.
                        components = sorted(profile.components,
                            key=lambda component:(component.component_id != last_component,
                                any(task.task=='message_topics' for task in component.tasks)))
                        cancelled = self._source_check(account_id, profile, pending, turn_deadline)
                        for component in components:
                            if time.monotonic() >= turn_deadline or cancelled():
                                return completed
                            results = infer_component(profile,component,pending.original,execute,cancelled=cancelled,
                                remaining_ms=lambda:self._remaining_ms(pending,turn_deadline=turn_deadline))
                            if results is False:
                                return completed
                            pending.results.extend(results)
                            last_component = component.component_id
                        if not self._finish_source(account_id,profile,pending,cancelled,allowance):
                            return completed
                        completed = settled = True
                    finally:
                        if settled:
                            self.findings.release(claim)
                            claim = None
            return completed
        finally:
            if claim is not None:
                self.findings.release(claim)

    def _replay_canonical(self, work, claim):
        guard = self.execution_service.retained_visibility(self.execution_binding) if self.execution_service is not None else nullcontext()
        with guard:
            self.findings.release(claim)
            return self.canonical_execution.replay(work, self.findings)


    def _infer_components(self, profile, original, claim, cancelled, bound_adapter, cancellation, *, work=None):
        def remaining():
            value = min(120_000, int((claim.expires_at-self.findings.clock())*1000))
            if work is not None:
                value = min(value, int((work.attempt.lease_expires_at-self.canonical_execution.repository.clock())*1000))
            return value
        def check(form=None):
            stopped = (form or cancelled)()
            if cancellation.error is not None:
                self.authorize(original.account_id)
                raise cancellation.error
            return stopped
        check.poll = lambda: check(cancelled.poll)
        if hasattr(cancelled, 'admit'):
            check.admit = lambda: check(cancelled.admit)
        return infer_source(profile, original, self.adapter if bound_adapter is None else bound_adapter,
                            cancelled=check, remaining_ms=remaining)

    def frozen_pipeline(self, account_id):
        """Revalidate live eligibility before freezing immutable publication input."""
        self.authorize(account_id)
        revision = self.reconcile(account_id).notification_revision
        canonical, due = self._admit_inventory(account_id)
        profile = read_profile(self.findings.state(account_id)['profile_json'])
        resolver = self.label_resolver
        if resolver is None:
            if self.dependencies is not None:
                resolver = self.dependencies.presentation_resolver(profile)
            else:
                from app.nlp.presentation import load_resolver
                resolver = load_resolver(profile)
        frozen=self.findings.freeze(account_id,canonical,label_resolver=resolver)
        retained_anchor = (self.canonical_execution.retained_anchor(self.findings, frozen)
                           if self.execution_service is not None else False)
        def published():
            self.findings.acknowledge(account_id,revision)
            from app.analytics.nlp_literals import LiteralUnavailable, LiteralIntegrityError
            try:
                self.publish_literals(account_id, frozen)
            except (LiteralUnavailable, LiteralIntegrityError):
                pass
        return FrozenFindingsPipeline(self.source,projections=self.projections,enrichment=self.enrichment,
            clock=self.clock,nlp_findings=frozen,nlp_authorize=lambda:self._cheap_publication_admission(account_id,due),
            nlp_admit=lambda:self._publication_admission(account_id),
            on_published=published, notification_revision=revision,
            retained_anchor=retained_anchor,
            dependency_guard=(lambda:self.execution_service.retained_visibility(self.execution_binding))
                if self.execution_service is not None else
                (lambda:self.dependencies.publication(profile)) if self.dependencies is not None else nullcontext)

    async def notify_scheduler(self, scheduler, account_id):
        """Redeliver durable input changes until scheduler publication acknowledges."""
        state=self.findings.state(account_id)
        if state['acknowledged_revision']==state['notification_revision']:
            return False
        await scheduler.request_findings(account_id,source_identity(self.source,account_id).revision,
                                         state['notification_revision'])
        return True

    def publish_pending(self, account_id):
        """Acknowledge only completed publication; restart redelivers lost notices."""
        state=self.findings.state(account_id)
        if state['acknowledged_revision']==state['notification_revision']:
            return None
        pipeline=self.frozen_pipeline(account_id)
        candidate=pipeline.build_candidate(account_id)
        self.authorize(account_id)
        return pipeline.publish_candidate(candidate)
