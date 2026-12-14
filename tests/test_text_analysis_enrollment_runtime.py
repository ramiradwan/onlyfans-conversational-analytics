"""Current canonical enrollment through the existing background runtime."""
import asyncio
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, contextmanager
import hashlib
import sys
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics import runtime
from app.analytics.nlp_runtime import FindingsConfiguration, FindingsRuntime
from app.analytics.licensed_pipeline import LicensedAnalyticsPipeline
from app.models.insights import FindingsRequest
from app.analytics.errors import ProjectionBuildCancelled, ProjectionCoordinatorClosed, ProjectionUnavailable
from app.analytics.nlp_processing import FindingsRunner
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionCancelled
from app.core.config import settings
from app.models.text_analysis_enrollment import EnrollmentBindingSuperseded
from app.security.analysis_authorization import clear_analysis_policies
from app.security.runtime_policy import authorized_account, RuntimeAuthorizationDenied
from app.services.text_analysis_execution import execution_service
from tests.continuous_analytics_fixture import ACCOUNT
from tests.text_analysis_execution_fixture import make_execution_fixture, close_execution_fixture, command

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


async def eventually(predicate,timeout=120):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.02)


def observe_failure(findings, error):
    # Cooperative cancellation and coordinator closure are expected only during shutdown.
    if type(error) in (ProjectionCoordinatorClosed, QuestionCancelled) and findings._stop.is_set():
        return
    if (type(error) is ProjectionUnavailable and error.availability == 'building'
            and error.reason_code is None):
        findings.observed_transients.append(error)
    else:
        findings.observed_failures.append(error)


@asynccontextmanager
async def configured_execution_runtime(x,path):
    assert x.dependencies.close()
    def baseline(account):
        policy=x.identity.owner.rebuild(x.identity.identity)
        authorized_account(policy,account)
    configuration=FindingsConfiguration(dependencies=x.construct_dependencies,authorize=baseline,
        execution=x.configuration,clock=lambda:x.f.clock.now,interval=.02)
    with runtime._RUNTIME_LOCK:
        previous_configuration=runtime._DEFAULT_CONFIGURATION
        owned=runtime.configure_default_analytics_runtime(x.source,backend='sqlite',projections_path=path,
            canonical_database=x.repository.database,activation=x.f.repositories.projection_activation,
            findings=configuration)
        owned_configuration=runtime._DEFAULT_CONFIGURATION
    try:
        owned.findings.observed_failures=[]
        owned.findings.observed_transients=[]
        original=owned.findings._turn
        def observed():
            try:
                return original()
            except Exception as error:
                observe_failure(owned.findings,error)
                raise
        owned.findings._turn=observed
        submit=owned.findings._executor.submit
        def observed_submit(*args,**kwargs):
            try:
                return submit(*args,**kwargs)
            except Exception as error:
                observe_failure(owned.findings,error)
                raise
        owned.findings._executor.submit=observed_submit
        await runtime.start_default_analytics_runtime()
        await eventually(lambda: execution_service() is not None)
        assert runtime.analytics_runtime().findings is owned.findings
        assert execution_service().dependencies is owned.findings._service
        yield owned,execution_service()
    finally:
        with runtime._RUNTIME_LOCK:
            assert runtime._DEFAULT_CONFIGURATION is owned_configuration, 'Execution fixture configuration owner changed'
            assert runtime._RUNTIMES.get(id(x.source)) is owned, 'Execution fixture runtime owner changed'
        assert await runtime.shutdown_default_analytics_runtime(timeout=15)
        with runtime._RUNTIME_LOCK:
            assert runtime._DEFAULT_CONFIGURATION is owned_configuration, 'Execution fixture configuration owner changed'
            assert execution_service() is None
            runtime._DEFAULT_CONFIGURATION=previous_configuration


def published(owned,service):
    if owned.findings.observed_failures:
        raise owned.findings.observed_failures[0]
    with service.dependencies.findings.database.read() as db:
        state = db.execute('SELECT complete,scan_complete,applied_change_revision FROM nlp_report_state '
                           'WHERE account_ref=?', (account_ref(ACCOUNT),)).fetchone()
        if state is None or not state[0] or not state[1]:
            return False
        completed = db.execute("SELECT count(*) FROM nlp_report_sources WHERE account_ref=? AND status='record'",
                               (account_ref(ACCOUNT),)).fetchone()[0]
    with service.repository.database.read() as db:
        heads = db.execute('SELECT change_revision,findings_applied_revision,dirty_count,queue_dirty_count '
                           'FROM analytics_change_heads WHERE creator_account_id=?', (ACCOUNT,)).fetchone()
    return completed == 2 and tuple(heads) == (state[2], state[2], 0, 0)


def canonical(x):
    with x.repository.database.read() as db:
        return [tuple(row) for row in db.execute('SELECT job_id,contribution_id FROM knowledge_contributions ORDER BY job_id')]


def verified_grants(monkeypatch,x):
    monkeypatch.setattr(settings,'identity_binding_source','verified_grants')
    monkeypatch.setattr(settings,'auth_database_path',x.auth.database.path)
    clear_analysis_policies()


@pytest.mark.parametrize('error', [
    RuntimeError('unexpected'), ValueError('unexpected'),
    ProjectionUnavailable(availability='unavailable'),
    ProjectionUnavailable(availability='error'),
    ProjectionUnavailable(availability='building',reason_code='unexpected'),
])
def test_runtime_observer_preserves_unexpected_failures(error):
    findings=SimpleNamespace(observed_failures=[],observed_transients=[])
    observe_failure(findings,error)
    assert findings.observed_failures == [error]
    assert not findings.observed_transients


def queued_enrollment_runtime(error):
    owned = object.__new__(FindingsRuntime)
    old, current = SimpleNamespace(creator_account_id=ACCOUNT), SimpleNamespace(creator_account_id=ACCOUNT)
    polled, bound = [], []
    def locators(**kwargs):
        polled.append(kwargs)
        return [old if len(polled) == 1 else current]
    def bind(locator):
        bound.append(locator)
        if locator is old:
            raise error
        return SimpleNamespace()
    owned._execution_service = SimpleNamespace(current_locators=locators, bind_current=bind)
    owned._locator_page, owned._after_account = deque(), ''
    owned._retract_inactive = lambda: None
    owned._enrollments = OrderedDict()
    owned.source = SimpleNamespace(account_exists=lambda account: False)
    return owned, old, current, polled, bound


def test_superseded_queued_locator_does_not_block_current_poll():
    owned, old, current, polled, bound = queued_enrollment_runtime(EnrollmentBindingSuperseded())
    assert owned._enrollment_turn() is None
    assert not owned._locator_page
    assert owned._enrollment_turn() is None
    assert len(bound) == 2 and bound[0] is old and bound[1] is current
    assert polled == [dict(after_account='', limit=64)] * 2


@pytest.mark.parametrize('error', [
    ValueError('unexpected'), ValueError('text_analysis_locator_stale'),
    RuntimeAuthorizationDenied('text_analysis_identity_unavailable'),
])
def test_enrollment_poll_preserves_unrelated_failures(error):
    owned, _, _, _, _ = queued_enrollment_runtime(error)
    with pytest.raises(type(error)) as caught:
        owned._enrollment_turn()
    assert caught.value is error


@pytest.mark.parametrize('error', [
    EnrollmentBindingSuperseded(), ValueError('unexpected'), ValueError('text_analysis_locator_stale'),
    RuntimeAuthorizationDenied('text_analysis_identity_unavailable'),
])
def test_superseded_binding_cancels_processing_before_leasing_storage(error):
    owned = object.__new__(FindingsRuntime)
    owned._stop = threading.Event()

    def authorize(binding, account, *, connections=None):
        assert binding is entry.binding and account == ACCOUNT and connections is None
        raise error

    owned._execution_service = SimpleNamespace(authorize_binding=authorize)
    entry = SimpleNamespace(binding=object(), runner=None)
    stale = isinstance(error, EnrollmentBindingSuperseded)
    with pytest.raises(ProjectionBuildCancelled if stale else type(error)) as caught:
        owned._authorize_enrollment(entry, ACCOUNT)
    if not stale:
        assert caught.value is error


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['joint','split'])
async def test_canonical_source_invalidation_retries_before_publication(tmp_path,kind,monkeypatch):
    x=make_execution_fixture(tmp_path,kind)
    verified_grants(monkeypatch,x)
    active=threading.local()
    invalidated=[]
    rejected=[]
    original_reconcile=FindingsRunner.reconcile
    original_scope=x.source.open_processing_scope

    def reconcile(runner,*args,**kwargs):
        active.reconciling=True
        try:
            return original_reconcile(runner,*args,**kwargs)
        finally:
            active.reconciling=False

    @contextmanager
    def source_scope(*args,**kwargs):
        injected=False
        try:
            with original_scope(*args,**kwargs) as scope:
                yield scope
                if getattr(active,'reconciling',False) and not invalidated:
                    assert not canonical(x)
                    with x.repository.database.transaction() as db:
                        db.execute("UPDATE account_messages SET text=text || ' updated',content_hash='updated-source' "
                                   'WHERE creator_account_id=? AND message_id=?',(ACCOUNT,'m-0-0'))
                        db.execute('UPDATE account_heads SET canonical_revision=canonical_revision+1 '
                                   'WHERE creator_account_id=?',(ACCOUNT,))
                    invalidated.append(scope.identity)
                    injected=True
        except ProjectionUnavailable as error:
            if injected:
                rejected.append(error)
            raise

    monkeypatch.setattr(FindingsRunner,'reconcile',reconcile)
    monkeypatch.setattr(x.source,'open_processing_scope',source_scope)
    try:
        first=x.service.command(x.http_policy(),command(x))
        reads=x.source.full_reads
        async with configured_execution_runtime(x,tmp_path/'retry-runtime.sqlite3') as (owned,service):
            await eventually(lambda: published(owned,service))
            assert len(invalidated) == len(rejected) == 1
            assert rejected[0] in owned.findings.observed_transients
            assert not owned.findings.observed_failures
            current=x.source.read_identity(ACCOUNT)
            assert current.revision == invalidated[0].revision+1
            with service.dependencies.findings.database.read() as db:
                report = db.execute('SELECT source_revision FROM nlp_report_state WHERE account_ref=?',
                                    (account_ref(ACCOUNT),)).fetchone()
                assert report[0] == current.revision
            assert not hasattr(owned.scheduler, 'request_findings')
            assert len(canonical(x)) == 2
            assert service.read_current(x.http_policy()).enrollment_id == first.current.enrollment_id
            assert len(owned.findings._enrollments) == 1
            assert service.dependencies is owned.findings._service
            assert service.dependencies.findings.state(ACCOUNT)['mode'] == 'enabled'
        assert x.source.full_reads == reads
    finally:
        close_execution_fixture(x)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['joint','split'])
async def test_before_first_child_projection_loss_discovers_canonical_enrollment_and_publishes(tmp_path,kind,monkeypatch):
    turns=[]
    original_batch=FindingsRunner.process_batch
    def batch(runner,account,**kwargs):
        turns.append(account)
        assert runner.canonical_execution is not None and runner.dependencies is runner.execution_service.dependencies
        return original_batch(runner,account,**kwargs)
    monkeypatch.setattr(FindingsRunner,'process_batch',batch)
    x=make_execution_fixture(tmp_path,kind)
    verified_grants(monkeypatch,x)
    try:
        first=x.service.command(x.http_policy(),command(x))
        assert not canonical(x)
        reads=x.source.full_reads
        async with configured_execution_runtime(x,tmp_path/'new-runtime.sqlite3') as (owned,service):
            assert type(owned.pipeline) is LicensedAnalyticsPipeline
            try:
                await eventually(lambda: published(owned,service))
            except TimeoutError:
                stacks=[]
                for frame in sys._current_frames().values():
                    calls=[]
                    while frame is not None:
                        if '/app/' in frame.f_code.co_filename.replace('\\','/'):
                            calls.append((frame.f_code.co_name,frame.f_lineno,frame.f_code.co_filename))
                        frame=frame.f_back
                    if calls:
                        stacks.append(calls)
                state=service.dependencies.findings.state(ACCOUNT)
                raise AssertionError(dict(state={key:state[key] for key in ('mode','queue_epoch','scan_complete')},
                    failure=owned.findings.failure,children=canonical(x),cached=len(owned.findings._enrollments),stacks=stacks)) from None
            assert turns and set(turns)=={ACCOUNT}
            assert len(canonical(x)) == 2
            assert service.read_current(x.http_policy()).enrollment_id == first.current.enrollment_id
            assert len(owned.findings._enrollments) <= 16
            assert owned.findings._executor is not None
            assert service.dependencies.findings.state(ACCOUNT)['mode'] == 'enabled'
        assert x.source.full_reads == reads
    finally:
        close_execution_fixture(x)


@pytest.mark.asyncio
async def test_enrollment_turn_offers_the_mention_residence_limit(tmp_path,monkeypatch):
    offered=[]
    original_batch=FindingsRunner.process_batch
    def batch(runner,account,**kwargs):
        offered.append((kwargs,None))
        offered[-1]=(kwargs,original_batch(runner,account,**kwargs))
        return offered[-1][1]
    monkeypatch.setattr(FindingsRunner,'process_batch',batch)
    x=make_execution_fixture(tmp_path,'joint')
    verified_grants(monkeypatch,x)
    try:
        x.service.command(x.http_policy(),command(x))
        async with configured_execution_runtime(x,tmp_path/'limit-runtime.sqlite3') as (owned,service):
            await eventually(lambda: published(owned,service) and len(offered) >= 2)
            # Without a preview service the turn passes no yield check.
            assert owned.findings._preview_service is None
            calls=list(offered)
            # The first call completes both sources under the short limit. Later calls offer the residence.
            assert calls[0]==({'maximum':2},True) and all(kwargs=={'maximum':251} for kwargs,_ in calls[1:])
            assert len(canonical(x)) == 2
    finally:
        close_execution_fixture(x)


@pytest.mark.asyncio
async def test_paused_projection_loss_replays_without_profile_cache_engine_or_module(tmp_path,monkeypatch):
    x=make_execution_fixture(tmp_path)
    verified_grants(monkeypatch,x)
    try:
        x.service.command(x.http_policy(),command(x))
        async with configured_execution_runtime(x,tmp_path/'first-runtime.sqlite3') as (owned,service):
            await eventually(lambda: published(owned,service))
            current=service.read_current(x.http_policy())
            service.command(x.http_policy(),command(x,'pause',current=current))
            saved=canonical(x)
            with x.repository.database.read() as db:
                originals=[hashlib.sha256(bytes(r[0])).hexdigest() for r in db.execute('SELECT document FROM knowledge_members ORDER BY job_id')]
        x.authority.revoke(x.reference.reference_id)
        with x.auth.database.transaction() as db:
            db.execute('DELETE FROM nlp_dependency_profiles')
        def absent(*args,**kwargs):
            pytest.fail('Retained replay opened an Engine')
        monkeypatch.setattr(x.environment.engine,'open',absent)
        async with configured_execution_runtime(x,tmp_path/'paused-runtime.sqlite3') as (owned,service):
            await eventually(lambda: published(owned,service))
            assert canonical(x) == saved
            assert service.dependencies.findings.state(ACCOUNT)['mode'] == 'paused'
            with service.dependencies.findings.database.read() as db:
                derived = sorted(r[0] for r in db.execute("SELECT record_sha256 FROM nlp_report_sources "
                                                          "WHERE status='record'"))
                assert derived == sorted(originals)
                assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state <> 'done'").fetchone()
    finally:
        close_execution_fixture(x)


@pytest.mark.asyncio
async def test_canonical_owner_is_installed_before_delayed_legacy_selection_restart(tmp_path):
    x=make_execution_fixture(tmp_path)
    try:
        x.service.command(x.http_policy(),command(x))
        x.service.command(x.http_policy(),command(x,'pause'))
        findings=x.dependencies.findings
        epoch=findings.state(ACCOUNT)['selection_epoch']
        key=uuid4().hex
        x.dependencies.persistence.operation(dict(id=key,kind='select',state='pending',account=ACCOUNT,
            source_token=x.source.erasure_source_identity(ACCOUNT),expected=findings.selection_token(ACCOUNT),
            profile=x.profile.identity_digest()))
        path=x.f.stores.database.path
        x.f.stores.projections.close()
        async with configured_execution_runtime(x,path) as (_,service):
            operation=next(op for op in service.dependencies.persistence.operations() if op['id'] == key)
            assert operation['state'] == 'refused'
            state=service.dependencies.findings.state(ACCOUNT)
            assert state['mode'] == 'paused' and state['selection_epoch'] == epoch
    finally:
        close_execution_fixture(x)


@pytest.mark.asyncio
async def test_enrollment_without_retained_record_never_authorizes_starter(tmp_path,monkeypatch):
    x=make_execution_fixture(tmp_path)
    verified_grants(monkeypatch,x)
    try:
        x.service.command(x.http_policy(),command(x))
        x.service.command(x.http_policy(),command(x,'pause'))
        async with configured_execution_runtime(x,tmp_path/'unanchored.sqlite3') as (owned,service):
            await eventually(lambda: ACCOUNT in owned.findings._enrollments)
            assert type(owned.pipeline) is LicensedAnalyticsPipeline
            assert owned.scheduler.pipeline is owned.pipeline
            with pytest.raises(RuntimeAuthorizationDenied):
                owned.scheduler.pipeline.build_candidate(ACCOUNT)
            assert not canonical(x)
    finally:
        close_execution_fixture(x)


@pytest.mark.parametrize('stopped', [False, True])
@pytest.mark.parametrize('error', [ProjectionCoordinatorClosed(), QuestionCancelled(), RuntimeError('unexpected')])
def test_runtime_observer_preserves_active_failures_and_accepts_expected_stop(stopped, error):
    findings = SimpleNamespace(observed_failures=[], observed_transients=[], _stop=threading.Event())
    if stopped:
        findings._stop.set()
    observe_failure(findings, error)
    expected = [] if stopped and type(error) in (ProjectionCoordinatorClosed, QuestionCancelled) else [error]
    assert findings.observed_failures == expected
    assert not findings.observed_transients


@pytest.fixture
def composed(tmp_path, monkeypatch):
    from app.analytics import licensed_pipeline, runtime
    from tests.text_analysis_execution_fixture import close_execution_fixture, command, make_execution_fixture
    x = make_execution_fixture(tmp_path, 'joint')
    try:
        verified_grants(monkeypatch, x)
        # Stands in for an agent session that cached a current analysis admission for this account.
        monkeypatch.setattr(licensed_pipeline, 'require_cached_analysis_run', lambda store, account: None)
        scheduler = runtime.InProcessProjectionScheduler

        def notices_only(pipeline, **options):
            # Without the periodic reconciliation only a runtime notice publishes within the bound.
            return scheduler(pipeline, **{**options, 'reconciliation_interval': 3600})
        monkeypatch.setattr(runtime, 'InProcessProjectionScheduler', notices_only)
        x.service.command(x.http_policy(), command(x))
        yield x
    finally:
        close_execution_fixture(x)


def active_generation(owned):
    store = owned.findings._dependencies.store
    with store.database.read() as db:
        row = db.execute("SELECT generation_id,pipeline_revision FROM projection_generations "
                         "WHERE creator_account_id=? AND status='active'", (account_ref(ACCOUNT),)).fetchone()
    if row is not None:
        assert row[1] == owned.pipeline.pipeline_revision
        return row[0]


@asynccontextmanager
async def held_turns(owned):
    """Hold the runtime's turns once its publication is acknowledged and nothing is scheduled. Yields the turn."""
    turns = threading.Lock()
    turn = owned.findings._turn

    def gated():
        with turns:
            return turn()
    owned.findings._turn = gated
    settled = lambda: ACCOUNT not in owned.scheduler._work and active_generation(owned) is not None and not owned.scheduler.report_pending
    for _ in range(50):
        await eventually(settled)
        await asyncio.to_thread(turns.acquire)
        if settled():
            break
        turns.release()
    else:
        raise AssertionError('the runtime did not settle')
    try:
        yield turn
    finally:
        turns.release()


def request_for(owned, policy):
    reference = owned.questions.findings(policy, None).publication
    return FindingsRequest(request_version='analytics-findings-request.v1',
                           expected_publication_id=reference.publication_id)


async def unchanged_graph(owned, before):
    from app.services import insights_service
    current = await insights_service.active_projection(ACCOUNT)
    assert active_generation(owned) == before
    assert current.pipeline_revision == owned.pipeline.pipeline_revision
    assert ACCOUNT not in owned.scheduler._work


@pytest.mark.asyncio
@pytest.mark.parametrize('event', ['withdraw', 'remove', 'withdraw_derived_write_fails'])
async def test_withdrawal_or_removal_blocks_reports_without_rebuilding_graph(composed, tmp_path, monkeypatch, event):
    x = composed
    async with configured_execution_runtime(x, tmp_path / 'runtime.sqlite3') as (owned, service):
        await eventually(lambda: published(owned, service))
        policy = x.http_policy()
        async with held_turns(owned):
            # No turn straddles the event and no publication is in flight when it commits.
            x.source.prepare_question_identity(ACCOUNT)
            before = active_generation(owned)
            request = request_for(owned, policy)
            report = owned.questions.findings(policy, request)
            assert report.tasks and all(task.eligible_messages == 2 for task in report.tasks)
            if event == 'remove':
                service.dependencies.findings.mode(ACCOUNT, 'removed')
            else:
                if event == 'withdraw_derived_write_fails':
                    def failing(digest):
                        raise ValueError('synthetic_derived_write_failure')
                    monkeypatch.setattr(service.dependencies.findings, 'withdraw_profile', failing)
                try:
                    service.dependencies.learn(x.environment.catalog(
                        sequence=3, withdrawals=[x.profile.identity_digest()],
                        expires=int(x.f.clock.now.timestamp()) + 3600))
                except ValueError as error:
                    assert str(error) == 'synthetic_derived_write_failure'
            with pytest.raises(ProjectionUnavailable):
                owned.questions.findings(policy, request)
            await unchanged_graph(owned, before)
        await unchanged_graph(owned, before)
        with pytest.raises(ProjectionUnavailable):
            owned.questions.findings(policy, request)
        assert not owned.findings.observed_failures


@pytest.mark.asyncio
async def test_turn_reads_the_stored_profile_before_its_mode_check(composed, tmp_path):
    x = composed
    async with configured_execution_runtime(x, tmp_path / 'runtime.sqlite3') as (owned, service):
        await eventually(lambda: published(owned, service))
        policy, ref = x.http_policy(), account_ref(ACCOUNT)
        database = service.dependencies.findings.database
        async with held_turns(owned) as turn:
            x.source.prepare_question_identity(ACCOUNT)
            before = active_generation(owned)
            request = request_for(owned, policy)
            service.dependencies.findings.mode(ACCOUNT, 'removed')
            # The turn never reads a null profile: the column refuses it.
            with pytest.raises(Exception, match='NOT NULL'):
                with database.transaction() as db:
                    db.execute('UPDATE nlp_accounts SET profile_json=NULL WHERE account_ref=?', (ref,))
            with database.read() as db:
                stored = db.execute('SELECT profile_json FROM nlp_accounts WHERE account_ref=?', (ref,)).fetchone()[0]
            with database.transaction() as db:
                db.execute("UPDATE nlp_accounts SET profile_json='{}' WHERE account_ref=?", (ref,))
            # An unreadable profile fails the turn before its mode check, so a removed account sends no notice.
            with pytest.raises(ValueError) as failed:
                await asyncio.to_thread(turn)
            frames = [entry.name for entry in failed.traceback]
            assert frames[frames.index('_current_enrollment_turn') + 1] == 'read_profile'
            await unchanged_graph(owned, before)
            with pytest.raises(ProjectionUnavailable):
                owned.questions.findings(policy, request)
            with database.transaction() as db:
                db.execute('UPDATE nlp_accounts SET profile_json=? WHERE account_ref=?', (stored, ref))
        await unchanged_graph(owned, before)
        with pytest.raises(ProjectionUnavailable):
            owned.questions.findings(policy, request)
