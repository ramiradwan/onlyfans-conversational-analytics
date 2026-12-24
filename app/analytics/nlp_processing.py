"""Bounded processing of canonical enrollment work."""
from __future__ import annotations

from datetime import timedelta
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import time
from threading import Lock, current_thread
from uuid import uuid4

from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.nlp_findings_store import (
    FindingsStore, MAX_SOURCES, mention_outcome, source_binding,
)
from app.analytics.nlp_execution import require_findings_execution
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


def infer_component(profile, component, original, execute, *, cancelled, remaining_ms):
    """Preserve typed task failures. A failed dispatch supplies no result."""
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
    response = v2.validate_response(profile, request, execute(request, cancelled))
    if cancelled():
        return False
    return response.items[0].tasks


def infer_source(profile, original, execute, *, cancelled, remaining_ms):
    """Validate sequential component results for one original source."""
    results = []
    for component in profile.components:
        found = infer_component(profile,component,original,execute,cancelled=cancelled,
                                remaining_ms=remaining_ms)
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
    original: object
    work: object
    cancellation: _CancellationState
    results: list
    connections: ProcessingConnections
    done: bool = False


# The native session accepts 256 request IDs. Reserve one each for the handshake,
# preparation, cancellation, unload and close. Each source uses one analysis request.
MENTION_RESIDENCE_SOURCES = 256 - 5
# Residence age after which no further source is admitted.
NEXT_SOURCE_SECONDS = 90


class FindingsRunner:
    """Providers and background scheduling require explicit runtime configuration.

    Authorization raises on refusal. Execution readiness returns a boolean for
    the exact profile; it cannot confer authorization or release qualification.
    The adapter honors request deadlines and polls the cancellation callback.
    """
    def __init__(self, source, projections, *, authorize, clock, dependencies, canonical_execution,
                 lease_clock=time.time, cancellation_check=None, execution_service=None, execution_binding=None):
        from app.analytics.nlp_canonical_execution import CanonicalFindingsExecution
        if type(canonical_execution) is not CanonicalFindingsExecution or dependencies is None:
            raise ValueError('nlp_canonical_owner_invalid')
        self.canonical_execution = canonical_execution
        if execution_service is not None or execution_binding is not None:
            from app.services.text_analysis_execution import TextAnalysisExecutionService, LicensedFindingsBinding
            if (type(execution_service) is not TextAnalysisExecutionService or type(execution_binding) is not LicensedFindingsBinding
                    or execution_binding.execution is not canonical_execution):
                raise ValueError('nlp_execution_binding_invalid')
        self.execution_service, self.execution_binding = execution_service, execution_binding
        self.source = source
        self.authorize = authorize
        self.clock = clock
        self.dependencies = dependencies
        self.cancellation_check = cancellation_check
        # Called with the account after each source of a residence commits. It must not block.
        self.source_committed = None
        # Returns the conversations of the account that are open now. Their fans are read first.
        self.open_conversations = lambda account: ()
        self.findings = FindingsStore(projections.database, clock=lease_clock, source=source)
        self._queue_changes = None

    def _processing_authorize(self, account, connections):
        if connections is not None and self.execution_service is not None:
            return self.authorize(account, connections=connections)
        return self.authorize(account)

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

    def reconcile(self, account_id, *, maximum=MAX_SOURCES, connections=None):
        """Apply one bounded portion of the enrolled queue's outstanding changes."""
        if not 1 <= maximum <= MAX_SOURCES:
            raise ValueError('nlp_scan_limit')
        self._processing_authorize(account_id, connections)
        if self._queue_changes is None:
            from app.analytics.nlp_queue_changes import QueueChanges
            self._queue_changes = QueueChanges(self.source, self.findings, self.clock)
        return self._queue_changes.reconcile(
            account_id, self.canonical_execution.enrollment_id, self._budget(), maximum,
            connections=connections, notify=self.source_committed)

    def _prepare_source(self, account_id, state, profile, claim, *, turn_deadline, connections):
        """Return pending work, whether it was handled, and whether the claim was marked done."""
        if claim.selection_epoch != state['selection_epoch'] or claim.admission_epoch != state['admission_epoch']:
            return None, False, False
        location = EvidenceLocation(conversation_id=claim.conversation_id,message_id=claim.message_id)
        original = self._read(account_id,location,self._budget())
        if original is None or source_binding(original).source_version != claim.source_version:
            # Report lost authority even when this source has changed. Only
            # reconciliation may replace the inventory. Finally releases the claim.
            self._processing_authorize(account_id, connections)
            if self._ready(profile, connections=connections):
                with self.canonical_execution._fence('start', connections=connections):
                    pass
            return None, False, False
        lease_seconds = min(120, int(claim.expires_at-self.findings.clock()))
        lease_seconds = min(lease_seconds, int(turn_deadline-time.monotonic()))
        if lease_seconds < 1:
            return None, False, False
        work = self.canonical_execution.begin(profile, original, lease_seconds=lease_seconds, connections=connections)
        if work is None:
            return None, False, False
        self._budget().check()
        if work.integrity_reason is not None:
            self._notify_source_committed(account_id)
            self.authorize(account_id)
            self.findings.contain_invalid(claim, work.integrity_reason)
            return None, True, False
        if work.terminal_reason is not None:
            self.authorize(account_id)
            self.findings.abandon(claim, work.terminal_reason)
            return None, True, False
        if work.sealed or work.staged_record is not None:
            frame, record = self.canonical_execution.seal(work, connections=connections)
            if not work.sealed:
                self._notify_source_committed(account_id)
            return None, True, self._finish_claim(claim, frame, record, connections=connections)
        if any(len(original.text)>component.max_source_codepoints for component in profile.components):
            self.canonical_execution.finish_without_output(work, 'unsupported_input')
            self._notify_source_committed(account_id)
            self.findings.abandon(claim,'unsupported_input')
            return None, True, False
        return _PendingSource(claim, original, work, _CancellationState(), [], connections=connections), False, False

    def _source_cancelled(self, account_id, profile, pending, *, polled=False):
        connections = pending.connections
        if connections.thread is not current_thread():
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
            return not self.dependencies.resident(profile)
        stopped = not self.findings.valid_claim(pending.claim, connections=connections) or not self._ready(profile, connections=connections)
        if not stopped:
            self.canonical_execution.check(pending.work, connections=connections)
        return stopped

    def _ready(self, profile, *, connections=None):
        if connections is not None and self.execution_service is not None:
            return self.dependencies.ready(profile, connections=connections)
        return self.dependencies.ready(profile)

    def _source_check(self, account_id, profile, pending, turn_deadline):
        """Poll resident state in memory and run the full check at writer admission."""
        expired = lambda: time.monotonic() >= turn_deadline
        polled = lambda: self._source_cancelled(account_id, profile, pending, polled=True) or expired()
        full = lambda: self._source_cancelled(account_id, profile, pending) or expired()
        polled.poll, polled.admit = polled, full
        return polled

    def _remaining_ms(self, pending, *, turn_deadline):
        value = min(120_000, int((pending.claim.expires_at-self.findings.clock())*1000))
        value = min(value, int((pending.work.attempt.lease_expires_at-self.canonical_execution.repository.clock())*1000))
        value = min(value, int((turn_deadline-time.monotonic())*1000))
        return value

    def _finish_source(self, account_id, profile, pending, cancelled, allowance):
        if pending.cancellation.error is not None:
            self.authorize(account_id)
            raise pending.cancellation.error
        latest = pending.original
        # Dispatch order may differ; saved task order remains the exact profile order.
        order = {binding.task:index for index,binding in enumerate(profile.bindings)}
        results = sorted(pending.results, key=lambda result:order[result.payload.task])
        record_model = v2.SubsetEnrichmentRecord if profile.schema_version == 'nlp-profile.v3' else v2.EnrichmentRecord
        binding = source_binding(latest)
        digest = profile.identity_digest()
        record = record_model(source=binding, profile=profile,
            analyzed_at=self.clock().strftime('%Y-%m-%dT%H:%M:%SZ'),
            tasks=tuple(v2.StoredTask(source=binding, profile_sha256=digest, result=r) for r in results))
        try:
            frame = v2.encode_record(record)
        except ValueError:
            frame = None
        # One guard right before the first durable write. The seal compares the source and the attempt itself.
        # Memory is read again after the claim's validity. A stop, lost readiness or the turn deadline during
        # that read ends the source.
        if cancelled() or allowance.run(cancelled.admit,
                                        lambda: not self.findings.valid_claim(pending.claim, connections=pending.connections) or cancelled()):
            return False
        if frame is None:
            self.canonical_execution.finish_without_output(pending.work, 'record_limit')
            self._notify_source_committed(account_id)
            self.findings.abandon(pending.claim,'record_limit')
            return True
        frame, record = self.canonical_execution.seal(pending.work, frame, connections=pending.connections)
        self._notify_source_committed(account_id)
        pending.done = self._finish_claim(pending.claim, frame, record, connections=pending.connections)
        return True

    def _notify_source_committed(self, account_id):
        if self.source_committed is not None:
            self.source_committed(account_id)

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
        return not allowance.run(full, lambda: not self.dependencies.resident(profile))

    def _processing_connections(self):
        execution = self.canonical_execution
        findings = self.findings.database
        return ProcessingConnections(execution.authority_store.database, execution.repository.database,
                                     getattr(findings, 'processing_owner', findings))

    def process_batch(self, account_id, *, maximum=2, yield_check=None):
        """Execute consecutive licensed sources under one bounded worker residence."""
        require_findings_execution()
        if type(maximum) is not int or not 1 <= maximum <= MENTION_RESIDENCE_SOURCES:
            raise ValueError('nlp_turn_limit')
        if not _EXECUTION.acquire(blocking=False):
            return False
        try:
            with self._processing_connections() as connections:
                return self._process_batch(account_id, maximum, yield_check, connections)
        finally:
            _EXECUTION.release()

    def _process_batch(self, account_id, maximum, yield_check, connections):
        completed, last_component, execute, claim = False, None, None, None
        try:
            self._processing_authorize(account_id, connections)
            if not self.reconcile(account_id, connections=connections):
                return False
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
                                                        resident=execute is not None, yield_check=yield_check,
                                                        connections=connections):
                        return completed
                    # The admission callback can cross the claim cutoff.
                    now = time.monotonic()
                    if maximum > 2 and index and now >= started + NEXT_SOURCE_SECONDS:
                        break
                    remaining = int(turn_deadline-now)
                    if remaining < 1:
                        return completed
                    claim = self.findings.claim(account_id, connections=connections, deadline_seconds=120 if index==0 else min(120,remaining),
                                                open_conversations=self.open_conversations(account_id))
                    if claim is None:
                        return completed
                    settled = done = False
                    try:
                        pending, handled, done = self._prepare_source(account_id,selected,profile,claim,
                                                                     turn_deadline=turn_deadline, connections=connections)
                        if pending is None:
                            completed = completed or handled
                            if handled:
                                settled = True
                                continue
                            return completed
                        # Memory, and before the worker scope opens the claim's validity.
                        if not self.dependencies.resident(profile) or execute is None and not self.findings.valid_claim(claim, connections=connections):
                            return completed
                        if execute is None:
                            execute = residence.enter_context(
                                self._retain_enrollment(profile, allowance, connections=connections))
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
                        done = pending.done
                        completed = settled = True
                    finally:
                        if settled:
                            if not done:
                                self.findings.release(claim)
                            claim = None
            return completed
        finally:
            if claim is not None:
                self.findings.release(claim)

    def _finish_claim(self, claim, frame, record=None, *, connections=None):
        if frame is None:
            raise ValueError('nlp_canonical_record_missing')
        if record is None:
            record = v2.read_record(frame)
        return self.findings.finish_claim(claim, mention_outcome(record),
                                          connections=connections)
