"""Runtime-owned question execution, evidence bindings, and expiry cleanup."""

import asyncio
from collections import OrderedDict
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import secrets
from threading import RLock, BoundedSemaphore
from time import monotonic

from app.analytics.errors import AnalyticsError, ProjectionStorageUnavailable, ProjectionUnavailable
from app.analytics.evidence import EvidenceResolver, EvidenceUnavailable
from app.analytics.query_handlers import no_later_creator_reply, participant_activity_decline
from app.analytics.query_reader import PublishedQuestionReader, RowQuestionReader
from app.analytics.query_service import AnalyticsQuestionService, RegisteredQuestion
from app.models.question_evidence import ReportEvidenceReference, utc_instant
from app.security.runtime_policy import authorized_account


class PricingNotQualified(AnalyticsError):
    code = "analytics_pricing_not_qualified"
    public_message = "Pricing discussions are not available yet."


class QuestionResources:
    READ_SLOTS = 2

    def __init__(self, source, pipeline, *, clock=lambda: datetime.now(timezone.utc),
                 findings_navigation=None):
        from app.analytics.nlp_navigation import NavigationRegistry

        if findings_navigation is not None and not isinstance(findings_navigation, NavigationRegistry):
            raise ValueError('findings_navigation_invalid')
        self._findings_navigation = (NavigationRegistry() if findings_navigation is None
                                     else findings_navigation)
        self.source, self.pipeline, self.clock = source, pipeline, clock
        self._pending_questions = getattr(pipeline, '_pending_questions', None)
        self.secret = secrets.token_bytes(32)
        self.evidence = EvidenceResolver(source, clock=clock, request_refresh=self._request_refresh,
                                         projections=getattr(pipeline, "projections", None))
        self._policies = OrderedDict()
        self._refresh_requests = set()
        self._lock = RLock()
        self._slots = BoundedSemaphore(self.READ_SLOTS)
        self._maintenance = None
        self._report_time = None
        from app.analytics.question_connections import QuestionConnectionPool
        self._connections = QuestionConnectionPool()
        self.closed = False

    def report_clock(self):
        observed = utc_instant(self.clock())
        with self._lock:
            if self._report_time is None or observed > self._report_time:
                self._report_time = observed
            return self._report_time

    @property
    def findings_navigation(self):
        return self._findings_navigation

    def _remember(self, policy):
        account = authorized_account(policy, None)
        discarded = []
        with self._lock:
            if self.closed:
                raise ProjectionUnavailable()
            for other, previous in list(self._policies.items()):
                if other != account and previous.identity.principal_id == policy.identity.principal_id:
                    discarded.append(previous)
                    self._policies.pop(other)
                    self._refresh_requests.discard(other)
            self._policies[account] = policy
            self._policies.move_to_end(account)
            while len(self._policies) > 32:
                removed, previous = self._policies.popitem(last=False)
                self._refresh_requests.discard(removed)
                discarded.append(previous)
        for previous in discarded:
            self.evidence.clear_account(previous)
        if discarded:
            self._connections.invalidate()
        return account

    @contextmanager
    def _read_slot(self):
        from app.analytics.errors import ProjectionBackpressure

        with self._lock:
            if self.closed:
                raise ProjectionUnavailable()
            if not self._slots.acquire(blocking=False):
                raise ProjectionBackpressure()
        try:
            yield
        finally:
            self._slots.release()

    def execute(self, policy, request, *, cancellation_check=None, retry_advanced=False):
        with self._read_slot():
            with self.evidence.registrations():
                return self._execute(policy, request, cancellation_check=cancellation_check,
                                     retry_advanced=retry_advanced)

    def _execute(self, policy, request, *, cancellation_check=None, retry_advanced=False):
        from app.analytics.query_contracts import QuestionPlan
        from app.analytics.errors import InvalidAnalyticsRequest

        account = self._remember(policy)
        try:
            plan = QuestionPlan.model_validate(request)
        except (ValueError, TypeError):
            raise InvalidAnalyticsRequest("analytics_question_invalid", "The question or its filters are invalid.") from None
        if plan.question == "pricing_discussions.v1":
            raise PricingNotQualified()
        rows = self.pipeline.message_analysis
        capability = "observed_token_in" if rows is not None else "open_question_scope"
        if not callable(getattr(self.source, capability, None)):
            raise ProjectionUnavailable(reason_code="analytics_question_source_unavailable")
        if rows is not None:
            reader = RowQuestionReader(self.source, rows, account, policy, self.evidence, plan.filters.conversation_ref)
        else:
            reader = PublishedQuestionReader(self.source, self.pipeline.projections, account,
                policy, self.evidence, self.pipeline.pipeline_revision, self.pipeline.pipeline_config_digest,
                preparing=self._pending_questions.is_pending if self._pending_questions is not None else None,
                conversation=plan.filters.conversation_ref,
                connections=self._connections if (
                    callable(getattr(self.source, 'use_question_connection', None))
                    and callable(getattr(self.pipeline.projections, 'question_connection_database', None))
                    and callable(getattr(self.pipeline.projections.activation, 'read_scope', None))) else None)
        service = AnalyticsQuestionService(reader,
            [RegisteredQuestion("no_later_creator_reply.v1", "canonical.client-parity.v1", no_later_creator_reply),
             RegisteredQuestion("participant_activity_decline.v1", "two-weeks.utc.v1", participant_activity_decline)],
            cursor_secret=self.secret, clock=lambda: self.clock())
        return service.execute(policy, plan, cancellation_check=lambda: self._cancelled(account, cancellation_check),
                               retry_advanced=retry_advanced)

    def resolve(self, policy, reference, *, cancellation_check=None):
        with self._read_slot():
            account = self._remember(policy)
            def cancelled():
                return self._cancelled(account, cancellation_check)
            if isinstance(reference, ReportEvidenceReference) or (isinstance(reference, dict) and 'report_publication' in reference):
                from app.analytics.nlp_report_read import resolve_report
                return resolve_report(self, policy, reference, cancellation_check=cancelled)
            return self.evidence.resolve(policy, reference, cancellation_check=cancelled)

    def _cancelled(self, account, external):
        with self._lock:
            unavailable = self.closed or account not in self._policies
        return unavailable or (external is not None and external())

    def findings(self, policy, request, *, cancellation_check=None):
        """Use the existing read slots, cancellation and evidence owner."""
        from app.analytics import nlp_read_projection, recurring_mentions
        from app.analytics.nlp_report_read import read_report, readiness
        from app.analytics.query_execution import REPORT_READ_WALL_CLOCK_MS, QuestionBudget, QuestionLimits
        from app.models.recurring_mentions import ConversationSubjectsRequest, RecurringMentionsRequest

        with self._read_slot():
            with self.evidence.registrations():
                account = self._remember(policy)
                def cancelled():
                    return self._cancelled(account, cancellation_check)

                if isinstance(request, ConversationSubjectsRequest):
                    return recurring_mentions.read_conversation_subjects(self, policy, request, cancellation_check=cancelled)
                budget = QuestionBudget(QuestionLimits(wall_clock_ms=REPORT_READ_WALL_CLOCK_MS),
                                        cancellation_check=cancelled)
                if request is None:
                    return read_report(self, policy, budget, readiness)
                if isinstance(request, RecurringMentionsRequest):
                    return recurring_mentions.read(self, policy, request, budget)
                return nlp_read_projection.read(self, policy, request, budget)

    def evidence_context(self, policy, request, *, cancellation_check=None):
        """Read a registered source neighborhood within the saved-read limits."""
        from app.analytics.evidence_context import read_context

        with self._read_slot():
            return read_context(self, policy, request, cancellation_check=cancellation_check)

    def _request_refresh(self, account):
        with self._lock:
            if account in self._policies:
                self._refresh_requests.add(account)

    def take_refresh(self, account):
        with self._lock:
            pending = account in self._refresh_requests
            self._refresh_requests.discard(account)
            return pending

    def discard(self, account):
        with self._lock:
            policy = self._policies.pop(account, None)
            self._refresh_requests.discard(account)
        if policy is not None:
            self.evidence.clear_account(policy)
            self._connections.invalidate()

    def start(self):
        if self._maintenance is None and not self.closed:
            self._maintenance = asyncio.create_task(self._maintain(), name="analytics-evidence-expiry")

    async def _maintain(self):
        while not self.closed:
            await asyncio.sleep(30)
            self.evidence.expire()

    def close(self):
        with self._lock:
            self.closed = True
            policies = list(self._policies.values())
            self._policies.clear()
            self._refresh_requests.clear()
        try:
            self._connections.close()
        finally:
            for policy in policies:
                self.evidence.clear_account(policy)
            if self._maintenance is not None and not self._maintenance.done():
                loop = self._maintenance.get_loop()
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self._maintenance.cancel)

    def wait_closed(self, timeout=5.0):
        # Cancellation can leave a worker holding snapshots outside the publication pool.
        deadline = monotonic() + max(0, timeout)
        with ExitStack() as drained:
            for _ in range(self.READ_SLOTS):
                if not self._slots.acquire(timeout=max(0, deadline - monotonic())):
                    return False
                drained.callback(self._slots.release)
            return self._connections.wait_closed(max(0, deadline - monotonic()))
