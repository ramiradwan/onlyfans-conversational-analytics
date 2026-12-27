"""Configured background findings through the ordinary analytics lifecycle."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
import json
import threading

import pytest

from app.analytics import runtime
from app.analytics.errors import ProjectionCoordinatorClosed, ProjectionStorageUnavailable
from app.nlp.contracts import NlpBoundaryError
from app.services.nlp_dependencies import dependency_service
from tests.continuous_analytics_fixture import ACCOUNT, cleanup, make_fixture
from tests.test_nlp_dependencies import Environment

from tests.test_text_analysis_enrollment_runtime import (
    canonical, configured_execution_runtime, eventually, published, request_for, verified_grants,
)
from tests.text_analysis_execution_fixture import close_execution_fixture, command, make_execution_fixture

pytestmark = pytest.mark.ci_tier('integration')


async def recovered(scheduler, timeout=5):
    """Retry a refused recovery as the scheduler's loop does. Return the causes of the refusals."""
    causes = []
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    await scheduler._ensure_projection_storage()
                    return causes
                except ProjectionStorageUnavailable as error:
                    # The store raises this from None, so the cause is only in the context.
                    if error.__context__ is not None:
                        causes.append(repr(error.__context__))
                    await asyncio.sleep(.05)
    except TimeoutError:
        pytest.fail(f'projection storage did not recover in {timeout} s after refusals {causes}')


@asynccontextmanager
async def configured(tmp_path, monkeypatch, *, hook=None, setup=None):
    from app.analytics import licensed_pipeline
    x = make_execution_fixture(tmp_path, 'split')
    try:
        verified_grants(monkeypatch, x)
        monkeypatch.setattr(licensed_pipeline, 'require_stored_analysis_run', lambda store, account: None)
        x.service.command(x.http_policy(), command(x))
        e = x.environment
        if setup:
            setup(x)
        original_open = e.engine.open
        x.calls = []

        @contextmanager
        def observed(*args, **kwargs):
            with original_open(*args, **kwargs) as session:
                analyze = session.analyze

                def execute(request, cancelled, **bounds):
                    if getattr(cancelled, 'admit', cancelled)():
                        raise NlpBoundaryError('nlp_cancelled')
                    x.calls.append(request.component_id)
                    if hook:
                        hook(x, request, cancelled)
                    response = json.loads(analyze(request, cancelled, **bounds))
                    component = e.profile.component(request.component_id)
                    for task, descriptor in zip(response['items'][0]['tasks'], component.tasks):
                        payload = task['payload']
                        payload.update(outcome='assessed_findings', findings=[
                            {'topic_id': descriptor.enabled_ids[0]} if descriptor.task == 'message_topics'
                            else {'concept_id': descriptor.enabled_ids[0], 'span': {'start': 0, 'end': 6}}])
                    return json.dumps(response).encode()
                session.analyze = execute
                yield session

        e.engine.open = observed
        async with configured_execution_runtime(x, tmp_path / 'runtime.sqlite3') as (owned, service):
            x.owned, x.current = owned, service
            yield x
    finally:
        close_execution_fixture(x)


@pytest.mark.asyncio
async def test_configured_split_processing_publishes_through_runtime_and_reader(tmp_path, monkeypatch):
    async with configured(tmp_path, monkeypatch) as x:
        await eventually(lambda: published(x.owned, x.current))
        policy = x.http_policy()
        request = request_for(x.owned, policy)
        response = await asyncio.to_thread(x.owned.questions.findings, policy, request)
        assert {task.task for task in response.tasks} == {'message_topics', 'concept_mentions'}
        assert all(task.rows and task.complete_messages == 2 for task in response.tasks)
        assert len(x.calls) == 4
        # A cold engine does not invalidate saved findings or require a graph rebuild.
        with x.current.dependencies.gate:
            x.current.dependencies.available.clear()
        assert x.owned.questions.findings(policy, request) == response
        assert len(x.calls) == 4


@pytest.mark.asyncio
async def test_default_runtime_owns_no_optional_worker(tmp_path):
    f = make_fixture(tmp_path, conversations=1, messages=1)
    with runtime._RUNTIME_LOCK:
        previous = runtime._DEFAULT_CONFIGURATION
        owned = runtime.configure_default_analytics_runtime(f.source, backend='sqlite',
            projections_path=tmp_path/'analytics.sqlite3', canonical_path=tmp_path/'canonical.sqlite3',
            activation=f.repositories.projection_activation)
        configured = runtime._DEFAULT_CONFIGURATION
    try:
        await runtime.start_default_analytics_runtime()
        await owned.scheduler.wait(ACCOUNT)
        assert owned.findings is None
        assert dependency_service() is None
        assert owned.pipeline.projections.get(ACCOUNT) is not None
    finally:
        assert await runtime.shutdown_default_analytics_runtime(timeout=10)
        # Shutdown keeps the configuration so the next caller can reopen its stores.
        with runtime._RUNTIME_LOCK:
            assert runtime._DEFAULT_CONFIGURATION is configured
            runtime._DEFAULT_CONFIGURATION = previous
        cleanup(f)


@pytest.mark.asyncio
async def test_shutdown_retains_blocked_owner_and_does_not_lock_projections(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def block(e, request, cancelled):
        entered.set()
        assert release.wait(8)
    try:
        async with configured(tmp_path, monkeypatch, hook=block) as e:
            await eventually(entered.is_set)
            async with asyncio.timeout(2):
                assert await e.owned.scheduler.canonical_revision(ACCOUNT) == 1
            assert not await runtime.shutdown_default_analytics_runtime(timeout=.03)
            assert runtime._RUNTIMES[id(e.f.source)] is e.owned
            assert dependency_service() is e.current.dependencies
            assert not e.owned.scheduler.closed
            previous_configuration = runtime._DEFAULT_CONFIGURATION
            previous_startup = runtime._STARTUP_TASK
            with pytest.raises(ProjectionCoordinatorClosed):
                runtime.configure_default_analytics_runtime(e.f.source, backend='sqlite',
                    projections_path=tmp_path/'runtime.sqlite3', canonical_database=e.repository.database,
                    activation=e.f.repositories.projection_activation,
                    findings=replace(previous_configuration.findings, interval=.03))
            assert runtime._DEFAULT_CONFIGURATION is previous_configuration
            assert runtime._STARTUP_TASK is previous_startup
            runtime.reset_analytics_runtimes()
            assert runtime._RUNTIMES[id(e.f.source)] is e.owned
            with pytest.raises(ProjectionCoordinatorClosed):
                runtime.configure_default_analytics_runtime(object(), backend='memory')
            release.set()
            assert not canonical(e)
        assert len(e.calls) == 1
        assert dependency_service() is None
        assert e.owned.findings._joined
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['authorization', 'selection', 'withdrawal'])
async def test_change_during_first_component_prevents_later_dispatch(tmp_path, monkeypatch, change):
    entered, release = threading.Event(), threading.Event()

    def block(x, request, cancelled):
        entered.set()
        assert release.wait(12)

    try:
        async with configured(tmp_path, monkeypatch, hook=block) as x:
            await eventually(entered.is_set)
            service = x.current
            pending = x.owned.findings._future
            if change == 'authorization':
                with x.auth.database.transaction() as db:
                    x.auth._increment_authorization_epoch(db)
            elif change == 'selection':
                service.command(x.http_policy(), command(x, 'pause', current=service.read_current(x.http_policy())))
            else:
                service.dependencies.learn(x.environment.catalog(sequence=3, withdrawals=[x.profile.identity_digest()],
                                           expires=int(x.f.clock.now.timestamp()) + 3600))
            release.set()
            await eventually(pending.done)
            x.owned.findings.begin_stop()
            assert len(x.calls) == 1
            assert not canonical(x)
            with service.dependencies.findings.database.read() as db:
                assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
                assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()
    finally:
        release.set()


def test_account_pages_cover_registry_in_order_and_bound_queries(tmp_path):
    f = make_fixture(tmp_path, conversations=1, messages=1)
    try:
        with f.repositories.database.transaction() as db:
            for i in range(70):
                db.execute('INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES(?,?,?)',
                    (f'page-{i:03}', i, f.clock.now.isoformat()))
        collected, after = [], None
        while True:
            page = f.source.account_revision_page(after=after, limit=7)
            assert len(page) <= 7
            if not page:
                break
            collected.extend(page)
            after = page[-1][0]
        assert collected == f.source.account_revisions()
        assert f.source.account_revision_page(after=after, limit=64) == []
        assert f.source.account_revision_page(after='zz-end') == []
    finally:
        cleanup(f)


@pytest.mark.parametrize('arguments', [{'limit': True}, {'limit': 0}, {'limit': 65}, {'limit': 1.5},
    {'after': ''}, {'after': 1}, {'after': 'x'*1025}])
def test_account_pages_reject_invalid_arguments(tmp_path, arguments):
    f = make_fixture(tmp_path, conversations=1, messages=1)
    try:
        with pytest.raises(ValueError, match='analytics_account_page_invalid'):
            f.source.account_revision_page(**arguments)
    finally:
        cleanup(f)


@pytest.mark.asyncio
async def test_replaced_store_invalidates_inference_and_bound_graph(tmp_path, monkeypatch, record_property):
    entered, release = threading.Event(), threading.Event()
    def block(e, request, cancelled):
        entered.set()
        assert release.wait(8)
    try:
        async with configured(tmp_path, monkeypatch, hook=block) as e:
            await eventually(entered.is_set)
            owner = e.owned.pipeline.projections
            previous_runner = e.owned.findings._enrollments[ACCOUNT].runner
            previous_service = e.current.dependencies
            previous = e.owned.findings._dependencies.binding.projections
            owner._mark_failed(previous.database.store, None, quarantine=True)
            record_property('recovery_refusals', await recovered(e.owned.scheduler))
            with pytest.raises(ProjectionStorageUnavailable):
                previous.graph.partition_revision('unused')
            with pytest.raises(ProjectionStorageUnavailable):
                with previous_runner.findings.database.read():
                    pytest.fail('obsolete owner admitted')
            release.set()
            await eventually(lambda: dependency_service() not in (None, previous_service))
            assert previous_service.stopping.is_set()
            assert not canonical(e)
            assert e.owned.findings._store is not previous.database.store
    finally:
        release.set()


@pytest.mark.parametrize('kind', ['before_access', 'once', 'exception', 'swallowed_exception'])
def test_preparation_cancellation_never_publishes_readiness(tmp_path, monkeypatch, kind):
    e = Environment(tmp_path, 'split')
    e.selected()
    e.service.available.clear()
    error = RuntimeError('cancel_callback_error')
    trigger = [kind == 'before_access']
    def cancelled():
        if trigger[0]:
            trigger[0] = False
            if kind in ('exception', 'swallowed_exception'):
                raise error
            return True
        return False
    if kind == 'before_access':
        monkeypatch.setattr(e.artifacts, 'reopen', lambda *a, **k: pytest.fail('artifact access after cancellation'))
    else:
        def prepared(profile, available, check, *, deadline):
            trigger[0] = True
            if kind == 'once':
                with pytest.raises(ValueError, match='nlp_cancelled'):
                    check()
            elif kind == 'swallowed_exception':
                with pytest.raises(RuntimeError) as swallowed:
                    check()
                assert swallowed.value is error
            else:
                check()
        monkeypatch.setattr(e.service, '_prepare', prepared)
    try:
        with pytest.raises(RuntimeError if kind in ('exception', 'swallowed_exception') else ValueError) as caught:
            e.service.prepare_installed(e.profile.identity_digest(), cancellation_check=cancelled)
        if kind in ('exception', 'swallowed_exception'):
            assert caught.value is error
        assert not e.service.ready(e.profile)
        assert not e.service.pins
    finally:
        assert e.service.close()
        cleanup(e.fixture)


@pytest.mark.asyncio
async def test_failed_preparation_is_not_repeated_and_baseline_remains_available(tmp_path, monkeypatch):
    def fail(x):
        def error():
            raise ValueError('prepare_failed')
        x.environment.engine.before_prepare = error
    async with configured(tmp_path, monkeypatch, setup=fail) as x:
        await eventually(lambda: x.owned.findings.failure == 'findings_execution_unavailable')
        before = x.environment.engine.prepares
        first = x.owned.findings._future
        await eventually(lambda: x.owned.findings._future is not first)
        assert x.environment.engine.prepares == before
        assert not x.calls
        await x.owned.scheduler.wait(ACCOUNT)
        assert x.owned.pipeline.projections.get(ACCOUNT).pipeline_revision == x.owned.pipeline.pipeline_revision


def test_main_rejected_configuration_preserves_retained_configuration(monkeypatch):
    import app.main as main
    before = main._findings_configuration
    with pytest.raises(ValueError, match='findings_configuration_invalid'):
        main.configure_analytics_runtime(findings=object())
    assert main._findings_configuration is before
    def refused(*args, **kwargs):
        raise ProjectionCoordinatorClosed()
    monkeypatch.setattr(runtime, 'configure_default_analytics_runtime', refused)
    with pytest.raises(ProjectionCoordinatorClosed):
        main.configure_analytics_runtime(findings=object())
    assert main._findings_configuration is before


@pytest.mark.asyncio
async def test_each_claim_gets_the_conversations_that_are_open_at_that_time(tmp_path, monkeypatch):
    from app.analytics.nlp_findings_store import FindingsStore
    configure, claim, claims = runtime.configure_default_analytics_runtime, FindingsStore.claim, []
    asked = []

    def open_conversations(account):
        asked.append(account)
        return f'chat-{len(asked)}',

    def observed(self, *args, **kwargs):
        claims.append(kwargs['open_conversations'])
        return claim(self, *args, **kwargs)

    monkeypatch.setattr(runtime, 'configure_default_analytics_runtime',
                        lambda *args, **kwargs: configure(*args, **kwargs, open_conversations=open_conversations))
    monkeypatch.setattr(FindingsStore, 'claim', observed)
    async with configured(tmp_path, monkeypatch) as x:
        await eventually(lambda: published(x.owned, x.current))
    assert claims and claims == [(f'chat-{index + 1}',) for index in range(len(claims))]
    assert set(asked) == {ACCOUNT}


@pytest.mark.asyncio
async def test_inventory_and_preparation_final_check_use_consistent_lock_order(tmp_path, monkeypatch):
    from tests.test_text_analysis_enrollment_runtime import held_turns
    async with configured(tmp_path, monkeypatch) as x:
        await eventually(lambda: published(x.owned, x.current))
        async with held_turns(x.owned):
            runner = x.owned.findings._enrollments[ACCOUNT].runner
            service = x.current.dependencies
            database = runner.findings.database
            assert database.gate is service.gate
            owner = database.owner
            lifecycle = owner.lifecycle_store
            phases = []
            stage = threading.local()

            @contextmanager
            def checked(*args, **kwargs):
                if hasattr(stage, 'name'):
                    assert service.gate._is_owned()
                    phases.append(stage.name)
                with lifecycle(*args, **kwargs) as current:
                    yield current
            monkeypatch.setattr(owner, 'lifecycle_store', checked)

            def run():
                stage.name = 'inventory'
                assert runner.reconcile(ACCOUNT)
                stage.name = 'preparation'
                service.prepare_installed(x.profile.identity_digest(),
                                          cancellation_check=lambda: runner.authorize(ACCOUNT) or False)

            await asyncio.to_thread(run)
            assert set(phases) == {'inventory', 'preparation'}


@pytest.mark.asyncio
@pytest.mark.parametrize('refused', [False, True])
async def test_selected_accounts_rotate_after_a_bounded_or_refused_turn(tmp_path, monkeypatch, refused):
    from app.analytics.errors import ProjectionBuildCancelled
    from app.analytics.nlp_processing import FindingsRunner
    from app.analytics.nlp_runtime import FindingsRuntime
    from tests.test_text_analysis_identity import make_identity_fixture

    other = 'second-account'
    attempts, completed = [], []

    def setup(x):
        with x.repository.database.transaction() as db:
            for table in ('account_heads', 'account_chats', 'account_messages'):
                columns = [row[1] for row in db.execute(f'PRAGMA table_info({table})')]
                copied = ','.join('?' if name == 'creator_account_id' else name for name in columns)
                db.execute(f'INSERT INTO {table}({",".join(columns)}) SELECT {copied} FROM {table} '
                           'WHERE creator_account_id=?', (other, ACCOUNT))
        identity = make_identity_fixture(tmp_path / 'second', scope=x.identity.scope, creator_account_id=other,
                                         principal_id=x.context.principal_id, authentication=x.auth, now=x.f.clock.now,
                                         additional_accounts=(ACCOUNT,), reuse_credential=True, grant_id_offset=10)
        context = replace(x.context, creator_account_id=other, principal_id=identity.identity.principal_id)
        selection = replace(x.selection.selections[0], context=context)
        x.configuration = replace(x.configuration, selection=replace(
            x.selection, selections=x.selection.selections + (selection,)))
        service = x.service
        service.selection = x.configuration.selection
        policy = identity.policy
        service.command(policy, command(x, current=service.read_current(policy)))

    original = FindingsRunner.reconcile

    def scan(self, account, **kwargs):
        if not attempts or account != attempts[-1]:
            attempts.append(account)
            if refused and len(attempts) == 1:
                raise ProjectionBuildCancelled()
        return original(self, account, **kwargs)

    batch = FindingsRunner.process_batch

    def bounded(self, account, **kwargs):
        kwargs['maximum'] = 1
        result = batch(self, account, **kwargs)
        if result:
            completed.append(account)
        return result

    monkeypatch.setattr(FindingsRunner, 'reconcile', scan)
    monkeypatch.setattr(FindingsRunner, 'process_batch', bounded)
    built, turn = threading.Event(), FindingsRuntime._enrollment_turn
    # The turns start after both builds, so no build can replace the store under them.
    monkeypatch.setattr(FindingsRuntime, '_enrollment_turn', lambda self: turn(self) if built.is_set() else None)
    async with configured(tmp_path, monkeypatch, setup=setup) as x:
        state = x.owned.scheduler.state
        await eventually(lambda: all(state(account).availability == 'available' for account in (ACCOUNT, other)))
        built.set()
        await eventually(lambda: len(completed) >= 4 or bool(x.owned.findings.observed_failures))
        if x.owned.findings.observed_failures:
            raise x.owned.findings.observed_failures[0]
        assert attempts[:2] == [other, ACCOUNT]
        assert completed == ([ACCOUNT, other] if refused else [other, ACCOUNT]) * 2
        assert len(canonical(x)) == 4 and len(x.calls) == 8
