"""Dependency binding, retirement and projection lease ownership."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
import threading

import pytest

from app.analytics.errors import ProjectionStorageUnavailable
from app.analytics.nlp_dependency_runtime import DependencyRuntime
from app.analytics.nlp_runtime import FindingsConfiguration, FindingsRuntime
from app.services import nlp_dependencies

pytestmark = pytest.mark.ci_tier('integration')


class Projections:
    def __init__(self):
        self.store = self.new_store('first')

    @staticmethod
    def new_store(name):
        return SimpleNamespace(name=name)

    @contextmanager
    def lifecycle_store(self, *, connections=None):
        assert connections is None
        yield self.store


class Service:
    def __init__(self, source, findings, events, *, gate=None):
        self.source, self.findings = source, findings
        self.gate = gate if gate is not None else threading.RLock()
        self.events = events
        self.drained = True
        self.start_error = None
        self.starts = 0

    def start(self):
        self.events.append('start')
        self.starts += 1
        if self.start_error is not None:
            raise self.start_error

    def close(self, timeout):
        self.events.append(('close', timeout, self.drained))
        return self.drained


@pytest.fixture(autouse=True)
def isolated_registration(monkeypatch):
    assert nlp_dependencies.dependency_service() is None
    monkeypatch.setattr(nlp_dependencies, '_service', None)
    yield
    nlp_dependencies.configure_dependency_service(None)


def setup_owner(*, gate=None):
    projections, source, events, services = Projections(), object(), [], []

    def factory(actual_source, findings):
        service = Service(actual_source, findings, events, gate=gate)
        services.append(service)
        return service

    return DependencyRuntime(source, projections, factory, gate=gate), projections, events, services


def test_one_service_registration_and_callback_order():
    owner, projections, events, services = setup_owner()

    def attach(binding):
        assert nlp_dependencies.dependency_service() is None
        assert binding.service is services[0]
        events.append('attach')

    binding = owner.bind(before_start=attach)
    assert owner.bind() is binding
    assert len(services) == services[0].starts == 1
    assert events == ['attach', 'start']
    assert nlp_dependencies.dependency_service() is services[0]
    other = DependencyRuntime(owner.source, projections, lambda *a: pytest.fail('duplicate factory'))
    with pytest.raises(ValueError, match='findings_dependency_owner_conflict'):
        other.bind()
    assert nlp_dependencies.dependency_service() is services[0]

    def detach():
        assert nlp_dependencies.dependency_service() is services[0]
        assert events[-1] == ('close', 2, True)
        events.append('detach')

    assert owner.close(2, before_clear=detach)
    assert events[-1] == 'detach'
    assert owner.store is owner.service is owner.binding is None
    assert nlp_dependencies.dependency_service() is None


def test_store_replacement_waits_for_drain_and_invalidates_old_leases():
    owner, projections, events, services = setup_owner()
    previous = owner.bind()
    with previous.findings.database.lease() as database:
        assert database.name == 'first'
    services[0].drained = False
    projections.store = projections.new_store('second')
    detached = []
    assert owner.bind(before_clear=lambda: detached.append(True)) is None
    assert len(services) == 1 and not detached
    assert owner.binding is previous
    assert nlp_dependencies.dependency_service() is services[0]
    with pytest.raises(ProjectionStorageUnavailable):
        with previous.findings.database.lease():
            pytest.fail('obsolete lease admitted')
    services[0].drained = True
    current = owner.bind(before_clear=lambda: detached.append(True))
    assert detached == [True] and len(services) == 2
    with current.findings.database.lease() as database:
        assert database.name == 'second'
    assert nlp_dependencies.dependency_service() is services[1]
    assert owner.close()


def test_failed_start_is_sticky_and_retained_until_drained():
    owner, projections, events, services = setup_owner()
    original = owner.factory

    def failing(*args):
        service = original(*args)
        service.start_error = RuntimeError('start failed')
        service.drained = False
        return service

    owner.factory = failing
    with pytest.raises(RuntimeError, match='start failed'):
        owner.bind()
    failed = owner.binding
    assert owner.bind() is None and services[0].starts == 1
    projections.store = projections.new_store('replacement')
    detached = []
    assert owner.bind(before_clear=lambda: detached.append(True)) is None
    assert owner.binding is failed and not detached and len(services) == 1
    assert nlp_dependencies.dependency_service() is None
    assert not owner.close(before_clear=lambda: detached.append(True))
    services[0].drained = True
    assert owner.close(before_clear=lambda: detached.append(True))
    assert detached == [True] and owner.binding is None


@pytest.mark.parametrize('invalid', ['source', 'findings', 'gate'])
def test_invalid_binding_retains_constructed_service_for_close(invalid):
    gate = threading.RLock()
    owner, projections, events, services = setup_owner(gate=gate)
    original = owner.factory

    def factory(*args):
        service = original(*args)
        if invalid == 'gate':
            service.gate = threading.RLock()
        else:
            setattr(service, invalid, object())
        return service

    owner.factory = factory
    with pytest.raises(ValueError, match=('gate_mismatch' if invalid == 'gate' else 'binding_invalid')):
        owner.bind()
    assert owner.service is services[0] and services[0].starts == 0
    assert owner.bind() is None and len(services) == 1
    assert owner.close() and owner.service is None


def test_close_error_retains_registration_and_blocks_replacement():
    owner, projections, events, services = setup_owner()
    previous = owner.bind()
    close = services[0].close

    def failed_close(timeout):
        raise RuntimeError('drain failed')

    services[0].close = failed_close
    projections.store = projections.new_store('replacement')
    detached = []
    with pytest.raises(RuntimeError, match='drain failed'):
        owner.bind(before_clear=lambda: detached.append(True))
    assert owner.binding is previous and len(services) == 1 and not detached
    assert nlp_dependencies.dependency_service() is services[0]
    services[0].close = close
    assert owner.close(before_clear=lambda: detached.append(True))
    assert detached == [True]


def test_foreign_registration_is_not_cleared(monkeypatch):
    owner, _, _, services = setup_owner()
    owner.bind()
    foreign = object()
    monkeypatch.setattr(nlp_dependencies, '_service', foreign)
    assert owner.close()
    assert nlp_dependencies.dependency_service() is foreign


@pytest.mark.asyncio
async def test_findings_shutdown_clears_failed_factory_binding_without_service():
    projections, source, attempts = Projections(), object(), []

    def failing(*args):
        attempts.append(True)
        raise RuntimeError('factory failed')

    configuration = FindingsConfiguration(dependencies=failing, authorize=lambda account: None)
    runtime = FindingsRuntime(source, projections, configuration, lambda account: None)
    with pytest.raises(RuntimeError, match='factory failed'):
        runtime._bind()
    assert runtime._store is projections.store and runtime._service is None
    assert not runtime._bind() and attempts == [True]
    assert await runtime.close(2)
    assert runtime._store is runtime._service is None
    assert runtime._joined


@pytest.mark.asyncio
async def test_open_pages_hear_once_when_binding_keeps_failing_and_when_it_succeeds(monkeypatch):
    from app.core import repeats
    from app.core.readiness import startup_owner

    monkeypatch.setattr(repeats, 'QUIET_SECONDS', .5)
    owner, projections, _, _ = setup_owner()
    factory, owner.factory = owner.factory, lambda *args: 1 / 0
    heard = asyncio.Event()
    try:
        with startup_owner.listen(heard.set):
            owner.start()
            await asyncio.sleep(.3)
            assert owner.failure and not heard.is_set()  # A short failure isn't shown.
            await asyncio.wait_for(heard.wait(), 5)
            assert owner.failing and not owner.bound
            heard.clear()
            owner.factory = factory  # The same store is bound again by itself.
            await asyncio.wait_for(heard.wait(), 5)
            assert owner.bound
            heard.clear()
            await asyncio.sleep(.3)  # The next turn finds the same store.
            assert not heard.is_set()
    finally:
        assert await owner.shutdown(5)


def test_before_start_error_retains_unstarted_service_and_does_not_retry():
    owner, _, events, services = setup_owner()
    callbacks = []

    def attach(binding):
        callbacks.append(binding)
        raise RuntimeError('attach failed')

    with pytest.raises(RuntimeError, match='attach failed'):
        owner.bind(before_start=attach)
    assert services[0].starts == 0 and owner.service is services[0]
    assert owner.bind(before_start=attach) is None
    assert len(callbacks) == len(services) == 1
    assert nlp_dependencies.dependency_service() is None
    assert owner.close()


def test_bound_database_has_every_attribute_its_callers_use():
    import ast
    from pathlib import Path
    from app.analytics.nlp_dependency_runtime import _BoundDatabase

    # Receivers that hold a findings store and the store's own methods.
    used = set()
    for path in sorted((Path(__file__).resolve().parents[1] / 'app').rglob('*.py')):
        tree = ast.parse(path.read_bytes(), filename=str(path))
        own = {id(node) for item in ast.walk(tree) if isinstance(item, ast.ClassDef) and item.name == 'FindingsStore'
               for node in ast.walk(item)}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute)
                    and node.value.attr == 'database'):
                continue
            receiver = node.value.value
            name = getattr(receiver, 'id', None) or getattr(receiver, 'attr', None)
            if name == 'findings' or (name == 'self' and id(node) in own):
                used.add(node.attr)
    assert {'read', 'read_snapshot', 'transaction'} <= used
    assert sorted(name for name in used if not hasattr(_BoundDatabase, name)) == []


@contextmanager
def lazy_projection_binding(tmp_path):
    """A real lazy projection store and a bound database over its current store."""
    from app.analytics.nlp_dependency_runtime import _BoundDatabase
    from app.analytics.factory import create_contribution_reader
    from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
    from app.persistence.factory import create_canonical_repositories

    repositories = create_canonical_repositories('sqlite', canonical_path=tmp_path / 'canonical.sqlite3')
    owner = LazySQLiteAnalyticsProjectionStore(tmp_path / 'analytics.sqlite3',
                                               contributions=create_contribution_reader(repositories.database),
                                               retry_backoff_seconds=0)
    try:
        owner.ensure_ready()
        with owner.lifecycle_store() as store:
            assert store is not None
        yield owner, store, _BoundDatabase(owner, store)
    finally:
        owner.close()


def store_lock_is_free(owner):
    """Whether a thread other than the caller can take the store lock now."""
    outcome = []

    def attempt():
        taken = owner._lock.acquire(blocking=False)
        if taken:
            owner._lock.release()
        outcome.append(taken)

    thread = threading.Thread(target=attempt)
    thread.start()
    thread.join(5)
    return outcome == [True]


def test_bound_snapshot_opens_its_connection_under_the_store_lock(tmp_path, monkeypatch):
    with lazy_projection_binding(tmp_path) as (owner, store, database):
        observed, original = [], store.read_snapshot

        @contextmanager
        def snapshot():
            observed.append(store_lock_is_free(owner))
            with original() as connection:
                observed.append(store_lock_is_free(owner))
                yield connection

        monkeypatch.setattr(store, 'read_snapshot', snapshot)
        with database.read_snapshot() as connection:
            observed.append(store_lock_is_free(owner))
            assert connection.execute('SELECT count(*) FROM sqlite_master').fetchone()[0]
    # Held before and after the connection opens, free while the read runs.
    assert observed == [False, False, True]


def test_bound_snapshot_holds_off_a_quarantine_and_never_recreates_a_quarantined_store(tmp_path, monkeypatch):
    from app.persistence.database import SQLiteConfigurationError

    with lazy_projection_binding(tmp_path) as (owner, store, database):
        path = owner.path
        before = (path.stat().st_dev, path.stat().st_ino)
        refused, workers, original = [], [], store.read_snapshot

        def unavailable():
            raise SQLiteConfigurationError('fictional reopen failure')

        def recover():
            store.store_identity = ("replaced",)
            try:
                owner.ensure_ready()
            except ProjectionStorageUnavailable:
                refused.append(sorted(item.name for item in tmp_path.glob(f'.{path.name}.*')))

        @contextmanager
        def snapshot():
            # A recovery starts as the connection is about to open. It runs at once unless the store lock is held.
            if not workers:
                workers.append(threading.Thread(target=recover))
                workers[0].start()
                workers[0].join(.5)
            with original() as connection:
                yield connection

        # A recovery that quarantines the store and then cannot reopen it leaves the store path empty.
        monkeypatch.setattr(owner, '_open_checked_store', unavailable)
        monkeypatch.setattr(store, 'read_snapshot', snapshot)
        with pytest.raises(ProjectionStorageUnavailable):
            with database.read_snapshot():
                workers[0].join(10)
                assert not workers[0].is_alive()
        # The recovery was refused while the snapshot was open. It moved nothing,
        # and the file at the store path is still the store's own.
        assert (refused, (path.stat().st_dev, path.stat().st_ino)) == ([[]], before)

        # With the read closed the quarantine completes. A later read is refused before it connects.
        with pytest.raises(ProjectionStorageUnavailable):
            owner.ensure_ready()
        assert not path.exists() and list(tmp_path.glob(f'.{path.name}.*.quarantine'))
        with pytest.raises(ProjectionStorageUnavailable):
            with database.read_snapshot():
                pass
        assert sorted(item.name for item in tmp_path.glob(f'{path.name}*')) == []


def test_before_clear_error_preserves_registration_for_close_retry():
    owner, _, events, services = setup_owner()
    binding = owner.bind()

    def detach():
        assert events[-1] == ('close', 0, True)
        raise RuntimeError('detach failed')

    with pytest.raises(RuntimeError, match='detach failed'):
        owner.close(before_clear=detach)
    assert owner.binding is binding and owner.service is services[0]
    assert nlp_dependencies.dependency_service() is services[0]
    cleared = []
    assert owner.close(before_clear=lambda: cleared.append(True))
    assert cleared == [True] and owner.store is None
    assert nlp_dependencies.dependency_service() is None


@pytest.mark.asyncio
async def test_retirement_callback_stop_prevents_replacement_factory():
    projections, services = Projections(), []
    source = object()

    def factory(actual, findings):
        service = Service(actual, findings, [])
        services.append(service)
        return service

    configuration = FindingsConfiguration(dependencies=factory, authorize=lambda account: None)
    runtime = FindingsRuntime(source, projections, configuration, lambda account: None)
    runtime._dependencies.bind()
    projections.store = projections.new_store('replacement')
    runtime._clear_binding = runtime.begin_stop
    assert not runtime._bind()
    assert len(services) == 1 and runtime._store is None
    assert nlp_dependencies.dependency_service() is None
    assert await runtime.close(2)
