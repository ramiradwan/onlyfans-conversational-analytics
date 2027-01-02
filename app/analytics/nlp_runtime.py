"""Explicit ownership of optional background findings and publication."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from functools import partial
import threading
import time
from typing import Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.text_analysis_selection import FixtureTextAnalysisExecutionConfiguration
    from app.services.text_analysis_execution import LicensedFindingsBinding
    from app.services.text_analysis_preview_selection import FixtureTextAnalysisPreviewConfiguration

from app.analytics.errors import (
    ProjectionBuildCancelled, ProjectionStorageUnavailable,
)
from app.analytics.nlp_findings_store import MAX_ACCOUNTS
from app.analytics.nlp_dependency_runtime import DependencyRuntime
from app.analytics.nlp_processing import MENTION_RESIDENCE_SOURCES, FindingsRunner
from app.analytics.nlp_execution import require_findings_execution
from app.analytics.query_execution import QuestionCancelled
from app.analytics.scheduling import _OwnedBoundedExecutor
from app.core import failure_report
from app.core.readiness import look_again
from app.core.repeats import Repeats
from app.models.text_analysis_enrollment import EnrollmentBindingSuperseded
from app.nlp.profiles import read_profile

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class FindingsConfiguration:
    dependencies: Callable
    authorize: Callable
    clock: Callable = lambda: datetime.now(timezone.utc)
    interval: float = .25
    execution: FixtureTextAnalysisExecutionConfiguration | None = None
    preview: FixtureTextAnalysisPreviewConfiguration | None = None

    def __post_init__(self):
        from app.core.optional_execution import installed_execution_release
        from app.services.installed_findings_configuration import InstalledExecutionConfiguration, InstalledPreviewConfiguration
        released = installed_execution_release()
        if released is not None and (type(self.execution) is not InstalledExecutionConfiguration
                or type(self.preview) is not InstalledPreviewConfiguration or self.execution.release != released):
            raise ValueError('findings_execution_configuration_invalid')
        if not all(callable(value) for value in (self.dependencies, self.authorize, self.clock)):
            raise ValueError('findings_configuration_invalid')
        if type(self.interval) not in (int, float) or not .01 <= self.interval <= 60:
            raise ValueError('findings_interval_invalid')
        if self.execution is not None:
            from app.services.text_analysis_selection import FixtureTextAnalysisExecutionConfiguration
            if type(self.execution) not in (FixtureTextAnalysisExecutionConfiguration, InstalledExecutionConfiguration):
                raise ValueError('findings_execution_configuration_invalid')
        if self.preview is not None:
            from app.services.text_analysis_preview_selection import FixtureTextAnalysisPreviewConfiguration
            if type(self.preview) not in (FixtureTextAnalysisPreviewConfiguration, InstalledPreviewConfiguration):
                raise ValueError('findings_preview_configuration_invalid')
        if self.preview is not None and self.execution is not None:
            if self.preview.authentication is not self.execution.authentication:
                raise ValueError('findings_authority_owner_mismatch')


@dataclass
class _EnrollmentRunner:
    key: tuple
    binding: LicensedFindingsBinding
    runner: FindingsRunner
    completed: bool = False


class FindingsRuntime:
    def __init__(self, source, projections, configuration, authorize, *, open_conversations=None):
        require_findings_execution()
        self.source, self.projections = source, projections
        self._open_conversations = open_conversations or (lambda account: ())
        self.configuration, self.authorize_account = configuration, authorize
        self._stop = threading.Event()
        self._wake = asyncio.Event()
        self._retry_failed_binding = False
        self._repeats = Repeats()
        self._executor = _OwnedBoundedExecutor(max_workers=1, max_tasks=1,
            thread_name_prefix='analytics-findings')
        self._task = None
        self._future = None
        self._closing = None
        authority = configuration.execution or configuration.preview
        self._gate = (authority.authentication.database.dependency_authority_gate if authority is not None else None)
        self._dependencies = DependencyRuntime(source, projections, configuration.dependencies, gate=self._gate)
        self._execution_service = None
        self._enrollments = OrderedDict()
        self._locator_page = deque()
        self._after_account = ''
        self._after_inactive = None
        self._preview_service = None
        self._native_acquisition = None
        self._preview_owner = None
        self._preview_page = deque()
        self._after_preview = ''
        self._preview_stalled = False
        self._prefer_preview = True
        self._preparation_attempts = set()
        self._failed = False
        self._joined = False
        self._report_loop = None
        self._report_scheduler = None
        self.failure = None

    @property
    def _service(self):
        return self._dependencies.service

    @property
    def _store(self):
        return self._dependencies.store

    @property
    def bound(self) -> bool:
        return self._dependencies.bound and not self._failed and not self._stop.is_set()

    @property
    def failing(self) -> bool:
        """Whether the binding has failed for long enough to be shown."""
        return not self.bound and self._repeats.lasts

    def start(self, scheduler):
        if self._task is None and not self._stop.is_set():
            self._report_loop, self._report_scheduler = asyncio.get_running_loop(), scheduler
            self._task = asyncio.create_task(self._run(scheduler), name='analytics-findings')

    def wake(self):
        self._wake.set()

    def begin_stop(self):
        self._stop.set()
        self._report_scheduler = self._report_loop = None
        self._wake.set()

    def _retire(self):
        return self._dependencies.close(0, before_clear=self._clear_binding)

    def _clear_binding(self):
        if self._native_acquisition is not None:
            from app.services.text_analysis_native_acquisition import (
                configure_native_text_analysis_acquisition, native_text_analysis_acquisition,
            )
            if native_text_analysis_acquisition() is self._native_acquisition:
                configure_native_text_analysis_acquisition(None)
            self._native_acquisition = None
        if self._execution_service is not None:
            from app.services.text_analysis_execution import execution_service, configure_execution_service

            if execution_service() is self._execution_service:
                configure_execution_service(None)
            if getattr(self._service, 'execution_owner', None) is self._execution_service:
                self._service.execution_owner = None
        if self._preview_service is not None:
            from app.services.text_analysis_preview import preview_service, configure_preview_service
            if preview_service() is self._preview_service:
                configure_preview_service(None)
        self._preview_service = self._preview_owner = None
        self._preview_page.clear()
        self._after_preview = ''
        self._preview_stalled = False
        self._preparation_attempts.clear()
        self._execution_service = None
        self._enrollments.clear()
        self._locator_page.clear()
        self._after_account = ''
        self._after_inactive = None

    def _bind(self, *, retry_failed=False):
        from app.services.installed_findings_configuration import InstalledExecutionConfiguration
        if self._store is None and type(self.configuration.execution) is InstalledExecutionConfiguration:
            if self.configuration.execution.installation_id() is None:
                return False
        try:
            with self.projections.lifecycle_store() as store:
                current_store = store
        except ProjectionStorageUnavailable:
            current_store = None
        if current_store is None:
            if self._store is not None:
                self._retire()
            return False
        if current_store is self._store and not (self._failed and retry_failed):
            return not self._failed
        if not self._retire() or self._stop.is_set():
            return False
        self._failed = True
        try:
            binding = self._dependencies.bind(before_start=self._bind_consumers)
            if binding is None:
                return False
            if self.configuration.execution is not None:
                from app.services.text_analysis_execution import configure_execution_service
                configure_execution_service(self._execution_service)
            if self._preview_service is not None:
                from app.services.text_analysis_preview import configure_preview_service
                configure_preview_service(self._preview_service)
            if self._native_acquisition is not None:
                from app.services.text_analysis_native_acquisition import configure_native_text_analysis_acquisition
                configure_native_text_analysis_acquisition(self._native_acquisition)
        except Exception as error:
            self._record_failure()
            self._repeats.failed()
            failure_report.report("analytics", "analytics_unavailable", error)
            look_again()
            raise
        self._failed = False
        self.failure = None
        self._repeats.succeeded()
        look_again()
        return True

    def _bind_consumers(self, binding):
        service = binding.service
        if self.configuration.execution is not None:
            from app.services.text_analysis_execution import execution_service
            if execution_service() is not None:
                raise ValueError('findings_execution_owner_conflict')
            self._execution_service = self.configuration.execution.bind(self.source, service)
        if self.configuration.preview is not None:
            from app.services.text_analysis_preview import preview_service
            from app.analytics.nlp_preview_execution import PreviewComputeOwner
            if preview_service() is not None:
                raise ValueError('findings_preview_owner_conflict')
            self._preview_service = self.configuration.preview.bind(self.source, service)
            self._preview_owner = PreviewComputeOwner(self._preview_service, service, self.source,
                clock=self.configuration.clock, cancellation_check=self._stop.is_set)
        from app.services.installed_findings_configuration import InstalledExecutionConfiguration
        if type(self.configuration.execution) is InstalledExecutionConfiguration:
            from app.services.text_analysis_native_acquisition import native_text_analysis_acquisition
            if native_text_analysis_acquisition() is not None:
                raise ValueError('findings_acquisition_owner_conflict')
            self._native_acquisition = self.configuration.execution.acquisition(
                self._preview_service.selection.installed_authorities)

    def _turn(self):
        if self._stop.is_set() or not self._bind(retry_failed=self._retry_failed_binding):
            return
        if self._preview_service is not None:
            self._prefer_preview = not self._prefer_preview
            if (self._execution_service is None or not self._prefer_preview) and self._preview_turn():
                return
        if self._execution_service is not None:
            self._enrollment_turn()

    def _preview_turn(self):
        if not self._preview_page:
            page = self._preview_service.pending_locators(after_job=self._after_preview, limit=64)
            self._after_preview = page[-1].job_id if len(page) == 64 else ''
            self._preview_page.extend(page)
        if not self._preview_page:
            self._preview_stalled = False
            return False
        started = time.monotonic()
        locator = self._preview_page.popleft()
        self._preview_stalled = True
        binding = self._preview_service.bind_pending(locator)
        self._preview_stalled = self._preview_owner.run(binding, started_at=started) is None
        return True

    def _preview_pending(self):
        # After a failed start, pending previews wait for the next preview turn.
        if self._preview_stalled:
            return False
        # An empty page costs one bounded read. The next preview turn pages the queue as before.
        return bool(self._preview_page) or bool(self._preview_service.pending_locators(limit=1))

    def _authorize_enrollment(self, entry, account, *, connections=None):
        if self._stop.is_set():
            raise QuestionCancelled()
        try:
            self._execution_service.authorize_binding(entry.binding, account, connections=connections)
        except EnrollmentBindingSuperseded:
            raise ProjectionBuildCancelled() from None
        with entry.runner.findings.database.lease(connections=connections):
            pass

    def _enrollment_turn(self):
        try:
            self._retract_inactive()
            return self._current_enrollment_turn()
        except (EnrollmentBindingSuperseded, ProjectionBuildCancelled):
            return None

    def _retract_inactive(self):
        from app.analytics.nlp_queue_changes import QueueChanges

        service = self._execution_service
        queue = QueueChanges(self.source,self._dependencies.binding.findings,self.configuration.clock,after_inactive=self._after_inactive)
        installation = service.selection.installation_id
        if queue.next_inactive(installation) is None:
            self._after_inactive = queue.last_inactive
            return
        with service.dependencies.gate:
            retired = queue.next_inactive(installation)
            self._after_inactive = queue.last_inactive
            if retired is None:
                return
            account, revision, pair = retired
            self._enrollments.pop(account,None)
            self._locator_page = deque(locator for locator in self._locator_page if locator.creator_account_id != account)
            store_id = queue.retract_inactive(account, revision, pair)
        if store_id and not queue.acknowledge_inactive(account, revision, pair, store_id):
            self._source_committed(account)

    def _current_enrollment_turn(self):
        service = self._execution_service
        if not self._locator_page:
            page = service.current_locators(after_account=self._after_account, limit=64)
            self._after_account = page[-1].creator_account_id if len(page) == 64 else ''
            self._locator_page.extend(page)
        if not self._locator_page:
            return None
        locator = self._locator_page.popleft()
        binding = service.bind_current(locator)
        account = locator.creator_account_id
        if not self.source.account_exists(account):
            self._enrollments.pop(account, None)
            return None
        key = (locator.enrollment_id, locator.mode_version, binding.capsule.capsule_sha256)
        entry = self._enrollments.get(account)
        if entry is None or entry.key != key:
            runner = FindingsRunner(self.source, self._dependencies.binding.findings.database, authorize=partial(service.authorize_binding, binding),
                dependencies=self._service,
                clock=self.configuration.clock, cancellation_check=self._stop.is_set,
                canonical_execution=binding.execution, execution_service=service, execution_binding=binding)
            entry = _EnrollmentRunner(key, binding, runner)
            runner.authorize = lambda account, connections=None: self._authorize_enrollment(entry, account, connections=connections)
            runner.source_committed = self._source_committed
            runner.open_conversations = self._open_conversations
            self._enrollments[account] = entry
        else:
            entry.binding = binding
            entry.runner.execution_binding = binding
            entry.runner.canonical_execution = binding.execution
        self._enrollments.move_to_end(account)
        while len(self._enrollments) > MAX_ACCOUNTS:
            self._enrollments.popitem(last=False)
        runner = entry.runner
        runner.authorize(account)
        state = runner.findings.state(account)
        profile = read_profile(state['profile_json'])
        if (profile != binding.profile or state['mode'] not in ('enabled', 'paused')
                or profile.identity_digest() in self._service.persistence.authority()['withdrawals']):
            return
        enabled = binding.current.state == 'enabled'
        cold = enabled and not self._service.ready(binding.profile)
        if cold:
            # Complete the bounded inventory pass before deciding whether a worker is needed.
            with runner._processing_connections() as connections:
                if (not runner.reconcile(account, connections=connections)
                        or not runner.findings.has_pending_work(account, connections=connections)):
                    return
        if not enabled:
            runner.reconcile(account, maximum=64)
            return
        try:
            digest = binding.profile.identity_digest()
            if cold and digest not in self._preparation_attempts and len(self._preparation_attempts) < 64:
                self._preparation_attempts.add(digest)
                def cancelled():
                    runner.authorize(account)
                    with binding.execution._fence('prepare'):
                        pass
                    return self._stop.is_set()
                cancelled.poll = self._stop.is_set
                self._service.prepare_installed(digest, cancellation_check=cancelled)
            waiting = {} if self._preview_service is None else {'yield_check': self._preview_pending}
            # Calls stay short until one completes a source, so a new entry publishes its first results early.
            maximum = MENTION_RESIDENCE_SOURCES if entry.completed else 2
            if runner.process_batch(account, maximum=maximum, **waiting):
                entry.completed = True
        except ValueError:
            runner.authorize(account)
            with service.retained_visibility(binding):
                pass
            self.failure = 'findings_execution_unavailable'

    def _source_committed(self, account):
        # Each committed source asks for a spaced report run, so a long residence does not delay visibility.
        loop, scheduler = self._report_loop, self._report_scheduler
        if loop is None or scheduler is None:
            return
        try:
            scheduler.post_report_maintenance(loop, account)
        except RuntimeError:
            # The loop has closed. The reconcile tick finds the scopes after a restart.
            pass

    async def _run(self, scheduler):
        while not self._stop.is_set():
            self._retry_failed_binding = self._wake.is_set() or self._repeats.due
            self._wake.clear()
            try:
                self._future = self._executor.submit(self._turn)
                await asyncio.shield(asyncio.wrap_future(self._future))
            except Exception:
                self._record_failure()
            if not self._stop.is_set():
                try:
                    now = self.configuration.clock().timestamp()
                    deadlines = [entry.runner._queue_changes.next_expiry for entry in self._enrollments.values()
                                 if entry.runner._queue_changes is not None and
                                 entry.runner._queue_changes.next_expiry is not None]
                    timeout = min((due-now for due in deadlines if due > now), default=self.configuration.interval)
                    await asyncio.wait_for(self._wake.wait(), min(timeout,self.configuration.interval))
                except TimeoutError:
                    pass

    def _record_failure(self):
        first, self.failure = self.failure is None, 'findings_unavailable'
        if first:
            LOGGER.warning('analytics_findings_event reason_code=processing_unavailable')

    def abort(self):
        self.begin_stop()
        if self._task is not None and not self._task.done():
            return False
        return self._finish_close(0)

    def _finish_close(self, timeout):
        if self._joined:
            return True
        if self._future is not None and not self._future.done():
            return False
        if self._service is None and self._store is None and self._closing is None:
            self._executor.begin_shutdown()
            self._executor.join()
            self._joined = True
            return True
        if self._closing is None:
            self._closing = self._executor.submit(lambda: self._retire_with_timeout(timeout))
        if not self._closing.done():
            return False
        try:
            drained = self._closing.result()
        except Exception:
            drained = False
        self._closing = None
        if not drained:
            return False
        self._executor.begin_shutdown()
        self._executor.join()
        self._joined = True
        return True

    def _retire_with_timeout(self, timeout):
        return self._dependencies.close(timeout, before_clear=self._clear_binding)

    async def close(self, timeout):
        self.begin_stop()
        deadline = time.monotonic() + max(0, timeout)
        while True:
            if (self._task is None or self._task.done()) and self._finish_close(
                    max(0, deadline - time.monotonic())):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(min(.01, max(0, deadline-time.monotonic())))
