"""Synthetic inputs preserve real contracts and disposable-store ownership."""
import ast
import asyncio
import hashlib
import importlib.util
from functools import cache
from io import BytesIO
import json
from itertools import islice
from pathlib import Path
import socket
import struct
import sys
from types import SimpleNamespace

import pytest

from app.core.server_loop import server_loop_factory

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = pytest.mark.ci_tier('integration')

SOURCE = Path(__file__).resolve().parents[1]/'tools/e2e-capture/helpers/text_analysis_fixture.py'


@cache
def fixture_module():
    spec = importlib.util.spec_from_file_location('e2e_text_analysis_fixture', SOURCE)
    fixture = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = fixture
    spec.loader.exec_module(fixture)
    return fixture


def configuration(tmp_path):
    root = tmp_path/'ofca-text-analysis-inert'
    root.mkdir()
    return SimpleNamespace(auth_database_path=root/'auth.sqlite3', canonical_database_path=root/'canonical.sqlite3',
        projection_database_path=root/'projections.sqlite3', analytics_projection_database_path=root/'analytics-projections.sqlite3',
        websocket_auth_mode='local_session', identity_binding_source='verified_grants')


def profile(scenario):
    owner = fixture_module().FixtureOwner.__new__(fixture_module().FixtureOwner)
    owner.scenario = scenario
    return owner._profile()[0]


def request(selected, component):
    from app.nlp import v2
    return v2.WorkerRequest(request_id='fixture-request', profile_sha256=selected.identity_digest(),
        component_id=component.component_id, component_sha256=component.identity_digest(),
        tasks=tuple(task.task for task in component.tasks), deadline_ms=5000,
        items=tuple(v2.WorkerInput(request_item_id=row['message_id'], text=row['text'],
            text_sha256=hashlib.sha256(row['text'].encode()).hexdigest()) for row in fixture_module().source_fixture()['messages']))


def shutdown_listener_type(phases):
    entry = SOURCE.with_name('brain_entry.py')
    tree = ast.parse(entry.read_text(encoding='utf-8'), filename=str(entry))
    nodes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == '_ShutdownListener']
    assert len(nodes) == 1
    namespace = {'_shutdown_phase': phases.append, 'asyncio': asyncio, 'sys': sys,
                 'islice': islice, 'json': json}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(entry), 'exec'), namespace)
    return namespace['_ShutdownListener']


def loop_exception_observation_type():
    entry = SOURCE.with_name('brain_entry.py')
    tree = ast.parse(entry.read_text(encoding='utf-8'), filename=str(entry))
    nodes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == '_LoopExceptionObservation']
    assert len(nodes) == 1
    namespace = {'asyncio': asyncio, 'sys': sys, 'json': json}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(entry), 'exec'), namespace)
    return namespace['_LoopExceptionObservation']


def test_fixture_server_installs_after_canonical_admission(monkeypatch):
    from contextlib import nullcontext

    state = SimpleNamespace(admitted=False)
    events = []

    async def start_analytics():
        assert events[-1] == 'installed'
        events.append('analytics')

    async def start_history(cancel, *, analytics_after_bridge=None):
        assert analytics_after_bridge is True
        state.admitted = True
        application.new_transport(object())
        await application._start_durable_analytics()

    async def startup():
        state.history_startup = asyncio.create_task(application._start_durable_history(None))

    async def shutdown():
        state.runtime_shutdown_drained = True

    async def after_startup():
        assert events == ['installed', 'analytics']
        events.append('ready')

    async def close():
        events.append('closed')
        return True

    def install(*args):
        assert state.admitted, 'fixture installed before canonical admission'
        events.append('installed')
        return SimpleNamespace(after_startup=after_startup, refresh=SimpleNamespace(start=lambda: None), close=close)

    app = SimpleNamespace(state=state, router=SimpleNamespace(on_startup=[startup], on_shutdown=[shutdown]))
    application = SimpleNamespace(
        _start_durable_history=start_history, _start_durable_analytics=start_analytics,
        new_transport=lambda repositories: repositories, shutdown_event=shutdown,
        activate_runtime=lambda: None, start_grant_refresh=lambda: None,
    )

    class Server:
        def __init__(self, config):
            self.should_exit = False

        async def serve(self):
            for callback in app.router.on_startup:
                await callback()
            assert not state.history_startup.done(), 'fixture waited for history before listening'
            events.append('listening')
            await state.history_startup
            for callback in app.router.on_shutdown:
                await callback()

    class ControlReader:
        def __init__(self, *, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

        def is_alive(self):
            return False

        def join(self, **kwargs):
            pass

    monkeypatch.setitem(sys.modules, 'text_analysis_fixture', SimpleNamespace(
        install_fixture=install, read_stop=lambda stream, **kwargs: True))
    entry = SOURCE.with_name('brain_entry.py')
    tree = ast.parse(entry.read_text(encoding='utf-8'), filename=str(entry))
    nodes = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == '_serve_fixture']
    namespace = {
        'app': app, 'application': application, 'asyncio': asyncio, 'sys': SimpleNamespace(stdin=SimpleNamespace(buffer=None)),
        'threading': SimpleNamespace(Thread=ControlReader), 'uvicorn': SimpleNamespace(Config=lambda *args, **kwargs: None),
        '_FixtureServer': Server, 'uvicorn_loop': lambda: None, '_LoopExceptionObservation': nullcontext,
        '_fixture_paths': None, '_fixture_marker': None, '_shutdown_phase': lambda phase: None,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(entry), 'exec'), namespace)
    asyncio.run(namespace['_serve_fixture']('joint'))
    assert events == ['listening', 'installed', 'analytics', 'closed']


def test_fixture_owner_resolves_the_admitted_history_source(tmp_path, monkeypatch):
    from app import bootstrap
    from app.persistence.factory import create_canonical_repositories

    root = configuration(tmp_path).canonical_database_path.parent
    paths = SimpleNamespace(root=root, canonical=root/'canonical.sqlite3', auth=root/'auth.sqlite3')
    repositories = create_canonical_repositories('sqlite', canonical_path=paths.canonical)
    monkeypatch.setattr(bootstrap.canonical_store, 'value', repositories.history)
    monkeypatch.setattr(bootstrap, 'transport_manager', bootstrap._TransportReference())
    owner_type = fixture_module().FixtureOwner
    monkeypatch.setattr(owner_type, '_initialize', lambda self: None)
    monkeypatch.setattr(owner_type, '_configure', lambda self: None)
    main = SimpleNamespace(_findings_configuration=None, _grant_refresh=None)
    owner = owner_type(main, paths, 'joint', None)
    assert owner.source is bootstrap.history_source()


@pytest.mark.skipif(sys.platform != 'win32' or not hasattr(asyncio.Server, 'close_clients'),
                    reason='Windows socket-loop cleanup requires Server.close_clients')
@pytest.mark.parametrize('operation', ['reset', 'queued_write', 'cancel_waiter'])
def test_selected_loop_completes_owned_listener_after_peer_reset_or_queued_write(operation):
    phases = []
    listener_type = shutdown_listener_type(phases)

    async def run():
        loop = asyncio.get_running_loop()
        assert type(loop) is asyncio.SelectorEventLoop
        accepted, server_lost, client_lost = (loop.create_future() for _ in range(3))
        received = 0
        failures = []
        previous = loop.get_exception_handler()

        def observe(actual_loop, context):
            failures.append(context)
            if previous is None:
                actual_loop.default_exception_handler(context)
            else:
                previous(actual_loop, context)

        class ServerProtocol(asyncio.Protocol):
            def connection_made(self, transport):
                accepted.set_result(transport)

            def connection_lost(self, error):
                server_lost.set_result(error)

        class ClientProtocol(asyncio.Protocol):
            def connection_made(self, transport):
                transport.pause_reading()

            def data_received(self, data):
                nonlocal received
                received += len(data)

            def connection_lost(self, error):
                client_lost.set_result(error)

        server = await loop.create_server(ServerProtocol, '127.0.0.1', 0)
        peer = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client = None
        loop.set_exception_handler(observe)
        try:
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65_536)
            peer.setblocking(False)
            await asyncio.wait_for(loop.sock_connect(peer, server.sockets[0].getsockname()), TEST_WAIT_SECONDS)
            transport = await asyncio.wait_for(accepted, TEST_WAIT_SECONDS)
            if operation == 'reset':
                peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('HH', 1, 0))
                peer.close()
                assert isinstance(await asyncio.wait_for(server_lost, TEST_WAIT_SECONDS), ConnectionResetError)
                server.close()
                assert await asyncio.wait_for(listener_type(server).wait_closed(), TEST_WAIT_SECONDS) is None
            else:
                client, _ = await loop.create_connection(ClientProtocol, sock=peer)
                transport.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65_536)
                transport.write(b'x' * (4 * 1024 * 1024))
                transport.write(b'x' * (4 * 1024 * 1024))
                server.close()
                waiting = asyncio.create_task(listener_type(server).wait_closed())
                await asyncio.sleep(0)
                assert transport.is_closing() and not waiting.done() and not server_lost.done()
                if operation == 'cancel_waiter':
                    waiting.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await waiting
                    assert 'server_listener_wait_returned' not in phases
                client.resume_reading()
                if operation == 'cancel_waiter':
                    assert await asyncio.wait_for(listener_type(server).wait_closed(), TEST_WAIT_SECONDS) is None
                else:
                    assert await asyncio.wait_for(waiting, TEST_WAIT_SECONDS) is None
                assert await asyncio.wait_for(server_lost, TEST_WAIT_SECONDS) is None
                assert await asyncio.wait_for(client_lost, TEST_WAIT_SECONDS) is None
                assert received == 8 * 1024 * 1024
            assert not server.is_serving() and not failures
            assert phases[-1] == 'server_listener_wait_returned'
        finally:
            if client is not None:
                client.resume_reading()
                client.close()
            else:
                peer.close()
            server.close()
            server.close_clients()
            try:
                await asyncio.wait_for(server.wait_closed(), TEST_WAIT_SECONDS)
            finally:
                loop.set_exception_handler(previous)

    with asyncio.Runner(loop_factory=server_loop_factory()) as runner:
        runner.run(run())


@pytest.mark.skipif(sys.implementation.name != 'cpython' or sys.version_info[:2] != (3, 13),
                    reason='Exact callback identities require CPython 3.13')
@pytest.mark.parametrize('callback', ['connection_lost', 'write', 'read'])
@pytest.mark.parametrize('delegation', ['prior', 'default'])
def test_loop_observation_classifies_actual_callback_and_delegates_original_context(callback, delegation, capsys, monkeypatch):
    from asyncio import proactor_events
    observation_type = loop_exception_observation_type()

    async def run():
        loop = asyncio.get_running_loop()
        calls = []
        original_default = loop.default_exception_handler

        def default(context):
            calls.append((loop, context))
            original_default(context)

        def prior(actual_loop, context):
            calls.append((actual_loop, context))

        monkeypatch.setattr(loop, 'default_exception_handler', default)
        previous = prior if delegation == 'prior' else None
        loop.set_exception_handler(previous)
        with observation_type(loop):
            if callback == 'connection_lost':
                failure = OSError(9, 'private callback detail')

                class Socket:
                    def fileno(self):
                        return 42

                    def shutdown(self, how):
                        raise failure

                receiver = SimpleNamespace(_called_connection_lost=False,
                    _protocol=SimpleNamespace(connection_lost=lambda error: None), _sock=Socket())
                function = proactor_events._ProactorBasePipeTransport._call_connection_lost
                args = (receiver, None)
                expected_kind, expected_errno = 'OSError', 9
            elif callback == 'write':
                future = loop.create_future()
                future.cancel()
                receiver = SimpleNamespace(_write_fut=future, _closing=True, _pending_write=1, _buffer=None)
                function = proactor_events._ProactorBaseWritePipeTransport._loop_writing
                args = (receiver, future)
                expected_kind, expected_errno = 'CancelledError', None
            else:
                receiver = SimpleNamespace(_read_fut=None, _closing=False)
                function = proactor_events._ProactorReadPipeTransport._loop_reading
                args = (receiver, object())
                expected_kind, expected_errno = 'AssertionError', None
            loop.call_soon(function, *args)
            await asyncio.sleep(0)
            assert len(calls) == 1 and calls[0][0] is loop
            context = calls[0][1]
            assert context['handle']._callback is function
            exception = context['exception']
            if callback == 'connection_lost':
                assert exception is failure
            traceback = exception.__traceback__
            while traceback.tb_frame.f_code is not function.__code__:
                traceback = traceback.tb_next
            record = json.loads(capsys.readouterr().out)
            assert record == {'schema': 'browser-fixture-loop-exception.v1', 'callback': callback,
                'kind': expected_kind, 'line_offset': traceback.tb_lineno - function.__code__.co_firstlineno,
                'errno': expected_errno, 'winerror': None}
            assert 'private' not in json.dumps(record) and 'Socket' not in json.dumps(record)
        assert loop.get_exception_handler() is previous

    asyncio.run(run())


def test_loop_observation_caps_unknown_callbacks_and_restores_handler_on_failure(capsys):
    observation_type = loop_exception_observation_type()

    async def run():
        loop = asyncio.get_running_loop()
        calls = []
        previous = lambda actual_loop, context: calls.append(context)
        loop.set_exception_handler(previous)
        failure = RuntimeError('private body detail')

        def unrelated():
            raise ValueError('private callback detail')

        unrelated.__name__ = '_loop_reading'
        unrelated.__qualname__ = '_ProactorReadPipeTransport._loop_reading'
        with pytest.raises(RuntimeError) as caught:
            with observation_type(loop):
                for _ in range(6):
                    loop.call_soon(unrelated)
                await asyncio.sleep(0)
                raise failure
        assert caught.value is failure and loop.get_exception_handler() is previous
        assert len(calls) == 6 and len({id(context) for context in calls}) == 6
        records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert records == [observation_type._unknown()] * 4
        assert 'private' not in json.dumps(records)

    asyncio.run(run())


def test_loop_observation_errors_do_not_replace_or_duplicate_delegation(capsys):
    observation_type = loop_exception_observation_type()

    async def run():
        loop = asyncio.get_running_loop()
        calls = []
        previous = lambda actual_loop, context: calls.append(context)
        loop.set_exception_handler(previous)

        def observation_failure(context):
            raise RuntimeError('private observation detail')

        context = {'exception': ValueError('private original detail')}
        with observation_type(loop) as observer:
            observer._classify = observation_failure
            loop.call_exception_handler(context)
        assert calls == [context] and calls[0] is context
        assert loop.get_exception_handler() is previous
        assert json.loads(capsys.readouterr().out) == observation_type._unknown()

    asyncio.run(run())


@pytest.mark.skipif(not hasattr(asyncio.Server, 'close_clients'), reason='Server.close_clients requires Python 3.13')
@pytest.mark.parametrize('queued_writes', [False, True])
def test_listener_gracefully_closes_real_attached_client_before_waiting(queued_writes, capsys):
    phases = []
    listener_type = shutdown_listener_type(phases)

    async def run():
        loop = asyncio.get_running_loop()
        accepted = loop.create_future()
        server_lost = loop.create_future()
        client_lost = loop.create_future()
        paused = loop.create_future()
        received = 0

        class ServerProtocol(asyncio.Protocol):
            def connection_made(self, transport):
                accepted.set_result(transport)

            def connection_lost(self, error):
                server_lost.set_result(error)

            def pause_writing(self):
                if not paused.done():
                    paused.set_result(None)

        class ClientProtocol(asyncio.Protocol):
            def connection_made(self, transport):
                if queued_writes:
                    transport.pause_reading()

            def data_received(self, data):
                nonlocal received
                received += len(data)

            def connection_lost(self, error):
                client_lost.set_result(error)

        server = await loop.create_server(ServerProtocol, '127.0.0.1', 0)
        client = None
        try:
            address = server.sockets[0].getsockname()
            if queued_writes:
                peer = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65_536)
                    peer.setblocking(False)
                    await asyncio.wait_for(loop.sock_connect(peer, address), TEST_WAIT_SECONDS)
                    client, _ = await loop.create_connection(ClientProtocol, sock=peer)
                except BaseException:
                    peer.close()
                    raise
            else:
                client, _ = await loop.create_connection(ClientProtocol, address[0], address[1])
            transport = await asyncio.wait_for(accepted, TEST_WAIT_SECONDS)
            if queued_writes:
                transport.get_extra_info('socket').setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65_536)
                # The second write exercises queued-buffer flow control even if the first send completes immediately.
                transport.write(b'x' * (4 * 1024 * 1024))
                transport.write(b'x' * (4 * 1024 * 1024))
                await asyncio.wait_for(paused, TEST_WAIT_SECONDS)
            server.close()
            assert not server.is_serving() and not transport.is_closing()
            assert not server_lost.done()
            observed = listener_type(server)
            waiting = asyncio.create_task(observed.wait_closed())
            if queued_writes:
                await asyncio.sleep(0)
                assert transport.is_closing()
                assert not waiting.done() and not server_lost.done()
                observed._residual()
                residual = json.loads(capsys.readouterr().out)
                assert residual['schema'] == 'browser-fixture-listener-residual.v1'
                if sys.version_info[:2] == (3, 13):
                    assert residual['transports'] == 1
                    if sys.platform == 'win32':
                        assert residual['buffered'] in (0, 1)
                        assert residual == {'schema': 'browser-fixture-listener-residual.v1',
                            'transports': 1, 'closing': 1, 'pending_write': 1, 'buffered': residual['buffered'],
                            'closed_socket': 0, 'called_connection_lost': 0}
                else:
                    assert all(value is None for key, value in residual.items() if key != 'schema')
                client.resume_reading()
            result = await asyncio.wait_for(waiting, TEST_WAIT_SECONDS)
            assert result is None and transport.is_closing()
            assert server_lost.done() and server_lost.result() is None
            assert await asyncio.wait_for(client_lost, TEST_WAIT_SECONDS) is None
            assert received == (8 * 1024 * 1024 if queued_writes else 0)
            assert phases == ['server_listener_wait_entered', 'server_listener_wait_returned']
        finally:
            if client is not None:
                client.resume_reading()
                client.close()
            server.close()
            server.close_clients()
            await asyncio.wait_for(server.wait_closed(), TEST_WAIT_SECONDS)

    asyncio.run(run())


def test_listener_residual_unsupported_shape_has_only_unavailable_counts(capsys):
    shutdown_listener_type([])(object())._residual()
    value = json.loads(capsys.readouterr().out)
    assert value == {'schema': 'browser-fixture-listener-residual.v1', 'transports': None,
        'closing': None, 'pending_write': None, 'buffered': None, 'closed_socket': None,
        'called_connection_lost': None}


@pytest.mark.parametrize('close_available', [True, False, None])
def test_listener_preserves_original_wait_arguments_result_and_fallback(close_available, monkeypatch):
    phases, calls = [], []
    listener_type = shutdown_listener_type(phases)
    result, argument, keyword, attribute = object(), object(), object(), object()

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()
        original_call_later = loop.call_later
        observations = []

        def call_later(delay, callback, *args, **kwargs):
            handle = original_call_later(delay, callback, *args, **kwargs)
            if getattr(callback, '__name__', None) == '_residual':
                assert delay == 5
                observations.append(handle)
            return handle

        monkeypatch.setattr(loop, 'call_later', call_later)

        class Listener:
            token = attribute

            async def wait_closed(self, *args, **kwargs):
                calls.append(('wait', args, kwargs))
                entered.set()
                await release.wait()
                return result

        original = Listener()
        if close_available is True:
            original.close_clients = lambda: calls.append(('close',))
        elif close_available is None:
            original.close_clients = None
        observed = listener_type(original)
        assert observed.token is attribute
        waiting = asyncio.create_task(observed.wait_closed(argument, selected=keyword))
        try:
            await asyncio.wait_for(entered.wait(), TEST_WAIT_SECONDS)
            assert not waiting.done()
            assert len(observations) == 1 and not observations[0].cancelled()
            assert phases == ['server_listener_wait_entered']
            expected = [('close',)] if close_available is True else []
            assert calls == expected + [('wait', (argument,), {'selected': keyword})]
        finally:
            release.set()
            returned = await asyncio.wait_for(waiting, TEST_WAIT_SECONDS)
        assert returned is result
        assert observations[0].cancelled()
        assert phases == ['server_listener_wait_entered', 'server_listener_wait_returned']

    asyncio.run(run())


@pytest.mark.parametrize('failing_method', ['close', 'wait'])
def test_listener_preserves_original_failure_without_return_phase(failing_method):
    phases, calls = [], []
    listener_type = shutdown_listener_type(phases)
    failure = RuntimeError('Listener unavailable')

    class Listener:
        def close_clients(self):
            calls.append('close')
            if failing_method == 'close':
                raise failure

        async def wait_closed(self):
            calls.append('wait')
            raise failure

    with pytest.raises(RuntimeError) as caught:
        asyncio.run(listener_type(Listener()).wait_closed())
    assert caught.value is failure
    assert calls == (['close'] if failing_method == 'close' else ['close', 'wait'])
    assert phases == ['server_listener_wait_entered']


@pytest.mark.parametrize('scenario', ['joint', 'split-partial', 'empty'])
def test_worker_frames_validate_against_real_component_and_original_unicode(scenario):
    from app.nlp import v2
    selected = profile(scenario)
    observed = {}
    for component in selected.components:
        original = request(selected, component)
        response = v2.validate_response(selected, original, fixture_module().worker_response(selected, scenario, original, lambda: False))
        for item in response.items:
            for task in item.tasks:
                observed.setdefault(task.payload.task, []).append(task.payload)
    topics, mentions = observed['message_topics'], observed['concept_mentions']
    if scenario == 'empty':
        assert all(task.outcome == 'assessed_no_match' and task.coverage.complete and not task.findings
                   for task in topics + mentions)
        return
    assert sum(finding.concept_id == 'concept.synthetic' for task in mentions for finding in task.findings) == 4
    assert sum(finding.concept_id == 'concept.secondary' for task in mentions for finding in task.findings) == 1
    assert all(task.coverage.complete for task in mentions)
    rows = fixture_module().source_fixture()['messages']
    for row, task in zip(rows, mentions):
        for finding in task.findings:
            assert row['text'][finding.span.start:finding.span.end] == (
                'café' if finding.concept_id == 'concept.synthetic' else 'tea')
    assert sum(finding.topic_id == 'topic.synthetic' for task in topics for finding in task.findings) == 2
    assert sum(finding.topic_id == 'topic.secondary' for task in topics for finding in task.findings) == 1
    assert all(task.outcome == ('partial' if scenario == 'split-partial' else 'assessed_findings') for task in topics)
    assert all(task.coverage.complete == (scenario != 'split-partial') for task in topics)
    expected = fixture_module().source_fixture()['scenarios'][scenario]
    assert expected['mentions']['additional_categories'] == 1
    assert expected['topic']['additional_categories'] == (None if scenario == 'split-partial' else 1)


def test_worker_refuses_unselected_source_and_cancellation():
    from app.nlp import v2
    selected = profile('joint')
    original = request(selected, selected.components[0])
    with pytest.raises(ValueError):
        fixture_module().worker_response(selected, 'joint', original, lambda: True)
    item = v2.WorkerInput(request_item_id='foreign', text='other', text_sha256=hashlib.sha256(b'other').hexdigest())
    with pytest.raises(ValueError):
        fixture_module().worker_response(selected, 'joint', original.model_copy(update={'items': (item,)}), lambda: False)


def test_disposable_root_refuses_existing_unmarked_store_and_foreign_paths(tmp_path):
    configured = configuration(tmp_path)
    configured.auth_database_path.write_bytes(b'preserved')
    with pytest.raises(ValueError):
        fixture_module().prepare_paths(configured, 'joint')
    assert configured.auth_database_path.read_bytes() == b'preserved'
    configured.canonical_database_path = tmp_path/'foreign.sqlite3'
    with pytest.raises(ValueError):
        fixture_module().validate_paths(configured, 'joint')
    assert not configured.canonical_database_path.exists()


@pytest.mark.parametrize('scenario', ['saved-only', 'unknown', None])
def test_unadmitted_selector_never_creates_marker(tmp_path, scenario):
    configured = configuration(tmp_path)
    with pytest.raises(ValueError):
        fixture_module().prepare_paths(configured, scenario)
    assert not tuple(configured.auth_database_path.parent.iterdir())


def test_incomplete_marker_is_private_and_not_restart_authority(tmp_path):
    from app.persistence.private_files import private_file_identity
    configured = configuration(tmp_path)
    paths, old = fixture_module().prepare_paths(configured, 'joint')
    assert old is None and private_file_identity(paths.root/fixture_module().MARKER, repair_permissions=False)
    original = (paths.root/fixture_module().MARKER).read_bytes()
    with pytest.raises(ValueError):
        fixture_module().prepare_paths(configured, 'joint')
    assert (paths.root/fixture_module().MARKER).read_bytes() == original


def test_restart_preflight_preserves_exact_marker_and_rejects_changed_scenario(tmp_path):
    configured = configuration(tmp_path)
    paths, _ = fixture_module().prepare_paths(configured, 'joint')
    for path in (paths.auth, paths.canonical, paths.projection, paths.analytics):
        path.write_bytes(b'retained')
    document = {'schema': 'e2e-text-analysis-store.v1', 'phase': 'ready', 'scenario': 'joint',
        'fixture_sha256': hashlib.sha256(fixture_module().SOURCE.read_bytes()).hexdigest(),
        'scope': {}, 'principal_id': 'principal', 'account_id': 'account', 'grant_reference_ids': [],
        'auth_store_id': 'auth', 'canonical_store_id': 'canonical', 'profile_sha256': 'a'*64, 'contexts': {}}
    fixture_module()._publish(paths.root/fixture_module().MARKER, document)
    before = {path: path.read_bytes() for path in paths.root.iterdir()}
    assert fixture_module().prepare_paths(configured, 'joint') == (paths, document)
    assert fixture_module().prepare_paths(configured, 'saved-only') == (paths, document)
    with pytest.raises(ValueError):
        fixture_module().prepare_paths(configured, 'empty')
    assert {path: path.read_bytes() for path in paths.root.iterdir()} == before


def test_frozen_and_non_test_settings_refuse_before_writing(tmp_path, monkeypatch):
    from app.core.config import settings
    fixture_module()
    configured = configuration(tmp_path)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    with pytest.raises(ValueError, match='findings_execution_unavailable'):
        fixture_module().prepare_paths(configured, 'joint')
    monkeypatch.delattr(sys, 'frozen')
    monkeypatch.setattr(settings, 'environment', 'production')
    with pytest.raises(ValueError, match='findings_execution_unavailable'):
        fixture_module().prepare_paths(configured, 'joint')
    assert not tuple(configured.auth_database_path.parent.iterdir())


@pytest.mark.parametrize('raw', [b'', b'stop', b'stop\r\n', b'start\n', b'stop\nextra', b'stop\nstop\n'])
def test_control_pipe_rejects_everything_except_exact_stop_and_eof(raw):
    assert not fixture_module().read_stop(BytesIO(raw))
    calls = []
    class Stream(BytesIO):
        def readline(self, size=-1):
            calls.append(('readline', size))
            return super().readline(size)
        def read(self, size=-1):
            calls.append(('read', size))
            return super().read(size)
    def observed():
        calls.append(('seen', None))
        raise RuntimeError('Observer unavailable')
    assert not fixture_module().read_stop(Stream(raw), command_seen=observed)
    assert calls == ([('readline', 6), ('seen', None), ('read', 1)]
                     if raw.startswith(b'stop\n') else [('readline', 6)])


def test_control_pipe_accepts_exact_stop_and_eof():
    assert fixture_module().read_stop(BytesIO(b'stop\n'))
    for raises in (False, True):
        calls = []
        class Stream(BytesIO):
            def readline(self, size=-1):
                calls.append(('readline', size))
                return super().readline(size)
            def read(self, size=-1):
                calls.append(('read', size))
                return super().read(size)
        def observed():
            calls.append(('seen', None))
            if raises:
                raise RuntimeError('Observer unavailable')
            return False
        assert fixture_module().read_stop(Stream(b'stop\n'), command_seen=observed)
        assert calls == [('readline', 6), ('seen', None), ('read', 1)]


def test_signed_identity_setup_leaves_credential_and_session_to_browser(tmp_path, monkeypatch):
    from app.persistence.auth import SQLiteAuthenticationStore
    from app.security.text_analysis_identity import TextAnalysisIdentityOwner
    from app.security.webauthn import configured_webauthn_authority_port
    from app.security.runtime_policy import RuntimePolicy
    from app.security.hosted_grants import HostedGrantClient
    verified_inputs = {}
    original_verify = HostedGrantClient._verify_bundle
    def verified_bundle(client, tokens, **context):
        result = original_verify(client, tokens, **context)
        verified_inputs.update({kind: hashlib.sha256(token.encode('ascii')).hexdigest()
                                for kind, token in tokens.items()})
        return result
    monkeypatch.setattr(HostedGrantClient, '_verify_bundle', verified_bundle)
    owner = fixture_module().FixtureOwner.__new__(fixture_module().FixtureOwner)
    owner.auth = SQLiteAuthenticationStore(tmp_path/'auth.sqlite3')
    owner.identity_owner = TextAnalysisIdentityOwner(owner.auth)
    cases = json.loads((SOURCE.parents[3]/'contracts/text-analysis-authority-v1/signed-cases.json').read_bytes())
    case = next(row for row in cases if row['case_id'] == 'license-accepted')
    owner.scope = {name: case['payload'][name] for name in
        ('organization_id', 'installation_id', 'installation_key_id', 'installation_key_jkt')}
    owner.account = fixture_module().source_fixture()['account_id']
    owner._seed_identity()
    baseline = owner._baseline()
    assert set(baseline.identity_authority.grant_reference_ids) == set(owner.grant_ids)
    grants = owner.auth.verified_grants()
    assert len(grants) == 3
    assert set(verified_inputs) == {'installation_grant', 'membership_snapshot', 'creator_account_binding'}
    assert {grant.reference_id for grant in grants} == set(owner.grant_ids)
    assert {grant.grant_type: grant.grant_digest for grant in grants} == verified_inputs
    for grant in grants:
        if grant.grant_type == 'membership_snapshot':
            assert grant.compact_jws is None
        else:
            assert grant.compact_jws is not None
            assert hashlib.sha256(grant.compact_jws.encode('ascii')).hexdigest() == grant.grant_digest
    assert len(owner.auth.authorized_account_bindings()) == 1
    with owner.auth.database.read() as db:
        assert not db.execute('SELECT 1 FROM webauthn_credentials').fetchone()
        assert not db.execute('SELECT 1 FROM bridge_sessions').fetchone()
    assert baseline.identity.principal_id == owner.principal
    # The real first-registration authority sees the complete stored tuple.
    port = configured_webauthn_authority_port(owner.auth)
    decision = port.registration_authority(RuntimePolicy(identity=None, authorization_epoch=owner.auth.read_epoch()))
    assert decision.authority is not None
    assert decision.authority.creator_account_id == owner.account
    assert decision.authority.principal_id == owner.principal
    assert decision.authority.installation_id == owner.scope['installation_id']
    assert decision.authority.role == 'creator'
    assert set(decision.authority.grant_reference_ids) == set(owner.grant_ids)


def test_real_artifact_installation_does_not_open_engine(tmp_path):
    from app.persistence.auth import SQLiteAuthenticationStore
    from app.persistence.nlp_dependencies import DependencyPersistence
    from app.nlp.profiles import artifact_closure_digest
    owner = fixture_module().FixtureOwner.__new__(fixture_module().FixtureOwner)
    owner.scenario = 'joint'
    owner.paths = SimpleNamespace(root=tmp_path)
    owner.auth = SQLiteAuthenticationStore(tmp_path/'auth.sqlite3')
    owner._install_data()
    available = owner.artifacts.reopen(owner.profile)
    stored, closure, state = DependencyPersistence(owner.auth).profiles()[0]
    assert stored == owner.profile and state == 'available'
    assert closure == available.data_closure_sha256 == artifact_closure_digest(tuple(
        artifact for artifact in stored.artifacts if artifact.role in ('weights', 'tokenizer', 'configuration')))
    assert not hasattr(owner, 'engine')


def test_fixture_transport_never_opens_network():
    with pytest.raises(RuntimeError, match='text_analysis_fixture_network_unavailable'):
        fixture_module().NoNetwork().request('POST', '/anything')


def test_source_seed_queues_real_projection_work_without_opening_engine(tmp_path, monkeypatch):
    from threading import Lock
    from app.persistence.factory import create_canonical_repositories

    configured = configuration(tmp_path)
    repositories = create_canonical_repositories('sqlite', canonical_path=configured.canonical_database_path,
                                                 projection_path=configured.projection_database_path)
    owner = fixture_module().FixtureOwner.__new__(fixture_module().FixtureOwner)
    owner.canonical, owner.account, owner.scenario = repositories.database, fixture_module().source_fixture()['account_id'], 'joint'
    owner._lock = Lock()
    owner.prepare_count = owner.analyze_count = 0
    owner.engine = owner._engine()
    def unavailable(*args, **kwargs):
        pytest.fail('Conversation projection opened an Engine')
    monkeypatch.setattr(owner.engine, 'open', unavailable)
    owner._seed_sources()
    with repositories.database.read() as db:
        assert [tuple(row) for row in db.execute(
            'SELECT creator_account_id,canonical_revision,work_kind,conversation_id,completed_at FROM projection_work'
        )] == [(owner.account, 1, 'reseed', None, None)]
        assert not db.execute('SELECT 1 FROM projection_activation_intents').fetchone()
    assert repositories.projection.pending_accounts() == [owner.account]
    assert repositories.projection.state(owner.account)['reason'] == 'projection_missing'
    assert repositories.projection.catch_up(owner.account) is not None
    snapshot = repositories.projection.window_snapshot(owner.account)
    assert snapshot is not None and snapshot['creator_account_id'] == owner.account
    assert snapshot['view_revision'] > 0 and len(snapshot['conversations']) == 2
    assert snapshot['projection']['status'] == 'current'
    assert snapshot['projection']['canonical_revision'] == snapshot['projection']['projected_revision'] == 1
    activated = repositories.projection.active_generation(owner.account)
    assert activated is not None
    with repositories.database.read() as db:
        assert db.execute('SELECT completed_at FROM projection_work').fetchone()[0] is not None
        assert tuple(db.execute('SELECT state,generation_id,target_canonical_revision FROM projection_activation_intents').fetchone()) == (
            'activated', activated['generation_id'], 1)
        assert not db.execute('SELECT 1 FROM knowledge_jobs').fetchone()
    with repositories.projection.database.read() as db:
        actual = [tuple(row) for row in db.execute(
            'SELECT message_id,text,direction,sentiment FROM projection_messages ORDER BY message_id')]
        expected = sorted((row['message_id'], row['text'], row['direction'], 'unknown')
                          for row in fixture_module().source_fixture()['messages'])
        assert actual == sorted(expected * 2)
        assert [tuple(row) for row in db.execute(
            'SELECT projection_slot,COUNT(*) FROM projection_messages GROUP BY projection_slot ORDER BY projection_slot'
        )] == [(0, len(expected)), (1, len(expected))]
    assert owner.prepare_count == owner.analyze_count == owner.engine.prepares == 0
    assert not owner.engine.events
    assert repositories.projection.pending_accounts() == []
    assert repositories.projection.catch_up(owner.account) is None
    reopened = create_canonical_repositories('sqlite', canonical_path=configured.canonical_database_path,
                                             projection_path=configured.projection_database_path)
    assert reopened.projection.active_generation(owner.account) == activated
    assert reopened.projection.state(owner.account) == snapshot['projection']
    assert reopened.projection.catch_up(owner.account) is None


@pytest.mark.asyncio
async def test_seeded_store_opens_without_admission_for_new_analysis(tmp_path, monkeypatch):
    from app.analytics import licensed_pipeline
    from app.analytics.canonical_source import HistoryAnalyticsSource
    from app.analytics.factory import create_analytics_stores
    from app.analytics.identity import source_identity
    from app.analytics.scheduling import InProcessProjectionScheduler
    from app.models.analytics import AvailabilityStatus
    from app.persistence.factory import create_canonical_repositories

    configured = configuration(tmp_path)
    monkeypatch.setattr(licensed_pipeline, 'settings', configured)
    repositories = create_canonical_repositories('sqlite', canonical_path=configured.canonical_database_path,
                                                 projection_path=configured.projection_database_path)
    owner = fixture_module().FixtureOwner.__new__(fixture_module().FixtureOwner)
    owner.canonical = repositories.database
    owner.account = fixture_module().source_fixture()['account_id']
    owner._seed_sources()
    repositories.projection.catch_up(owner.account)
    source = HistoryAnalyticsSource(repositories.history)
    stores = create_analytics_stores(
        'sqlite', projections_path=configured.analytics_projection_database_path,
        canonical_database=owner.canonical, activation=repositories.projection_activation,
        canonical_identity_reader=lambda account: source_identity(source, account), lazy=True,
    )
    pipeline = licensed_pipeline.LicensedAnalyticsPipeline(source, projections=stores.projections, graph=stores.graph)
    scheduler = InProcessProjectionScheduler(pipeline, reconciliation_interval=0)
    try:
        await scheduler.start()
        result = await scheduler.wait(owner.account)
        assert stores.projections.startup_readiness() == 'ready'
        assert result.availability != AvailabilityStatus.AVAILABLE
        assert scheduler.startup_readiness(owner.account) == 'ready'
        assert result.reason_code == 'analytics_projection_not_admitted'
        assert stores.projections.database.active_generation(owner.account) is None
        await scheduler.schedule(owner.account, 1, force=True)
        await scheduler.wait(owner.account)
        assert scheduler.startup_readiness(owner.account) == 'unavailable'
    finally:
        assert await scheduler.close()
