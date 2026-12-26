"""E2E entry with explicit synthetic installation and text-analysis fixtures."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
from itertools import islice
from pathlib import Path


def _startup_phase(phase):
    if phase not in {"entry_started", "uvicorn_imported", "endpoints_imported",
                     "main_imported", "helpers_installed", "uvicorn_entered"}:
        return
    try:
        print(json.dumps({"schema": "browser-startup-phase/v1", "phase": phase},
                         separators=(",", ":")), flush=True)
    except (OSError, ValueError):
        pass


_startup_phase("entry_started")
PRODUCT_ROOT = Path(__file__).resolve().parents[3]
HELPER_ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(PRODUCT_ROOT), str(HELPER_ROOT)]


def _selection(arguments):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--text-analysis-fixture', choices=('joint', 'split-partial', 'empty', 'saved-only'))
    if arguments and (len(arguments) != 2 or arguments[0] != '--text-analysis-fixture'):
        parser.error('Expected one explicit fixture selection')
    return parser.parse_args(arguments).text_analysis_fixture


_selected_fixture = _selection(sys.argv[1:]) if __name__ == '__main__' else None

import uvicorn  # noqa: E402
from uvicorn import server as uvicorn_server  # noqa: E402
from app.core.server_loop import server_loop_factory, uvicorn_loop  # noqa: E402

_startup_phase("uvicorn_imported")
if _selected_fixture is not None:
    from app.core.config import settings
    from text_analysis_fixture import prepare_paths
    _fixture_paths, _fixture_marker = prepare_paths(settings, _selected_fixture)
from app.api.endpoints import companion_pairing, companion_session  # noqa: E402
_startup_phase("endpoints_imported")
from app.core.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app import main as application  # noqa: E402
_startup_phase("main_imported")
from app.persistence.auth import SQLiteAuthenticationStore  # noqa: E402
from app.persistence.catchup import CatchupLedger  # noqa: E402
from app.security.companion_pairing import CompanionPairingService  # noqa: E402
from catchup_diagnostics import install_catchup_diagnostics  # noqa: E402
from pairing_fixture import SyntheticPairingAuthority  # noqa: E402
from session_diagnostics import install_session_diagnostics  # noqa: E402


SYNTHETIC_PROVIDER_NAME = "E2E Synthetic Installation Key Provider"
_original_pairing_service = companion_pairing.companion_pairing_service


def _e2e_pairing_service() -> CompanionPairingService:
    store = SQLiteAuthenticationStore(settings.auth_database_path)
    reference = store.installation_key_reference()
    if reference is None or reference.provider_name != SYNTHETIC_PROVIDER_NAME:
        return _original_pairing_service()
    return CompanionPairingService(store, SyntheticPairingAuthority(reference))


companion_pairing.companion_pairing_service = _e2e_pairing_service
install_session_diagnostics(companion_session)
install_catchup_diagnostics(CatchupLedger)
if os.environ.get("E2E_HOLD_PROGRESS") == "1":
    from app.provisioning.progress_reporting import configured_runtime_onboarding_progress
    async def hold_progress():
        return None

    configured_runtime_onboarding_progress().start = hold_progress
    configured_runtime_onboarding_progress().flush = lambda: None
    from app.security.companion_session_authority import ProtectedCompanionSession

    release_echo = settings.auth_database_path.with_name(".release-configuration-echo")
    record_initial_configuration = ProtectedCompanionSession.record_initial_configuration

    def hold_initial_configuration(self, current=None):
        # A later heartbeat still carries the extension's applied revision.
        if not release_echo.is_file():
            return False
        return record_initial_configuration(self, current)

    ProtectedCompanionSession.record_initial_configuration = hold_initial_configuration
_startup_phase("helpers_installed")


def _shutdown_phase(phase):
    if phase not in {"command_seen", "control_validated", "control_rejected", "server_shutdown_entered",
                     "application_shutdown_entered", "application_shutdown_returned", "server_returned",
                     "owner_close_returned", "fixture_coroutine_returning", "event_loop_returned",
                     "server_tasks_wait_entered", "server_waiting_connections", "server_waiting_tasks",
                     "server_listener_wait_entered", "server_listener_wait_returned", "server_tasks_wait_returned"}:
        return
    try:
        print(json.dumps({"schema": "browser-fixture-shutdown-phase.v1", "phase": phase},
                         separators=(",", ":")), flush=True)
    except (OSError, ValueError):
        pass


class _ShutdownLogger:
    def __init__(self, original):
        self._original = original

    def __getattr__(self, name):
        return getattr(self._original, name)

    def info(self, message, *args, **kwargs):
        if type(message) is str:
            if message == "Waiting for connections to close. (CTRL+C to force quit)":
                _shutdown_phase("server_waiting_connections")
            elif message == "Waiting for background tasks to complete. (CTRL+C to force quit)":
                _shutdown_phase("server_waiting_tasks")
        return self._original.info(message, *args, **kwargs)


class _ShutdownListener:
    def __init__(self, original):
        self._original = original

    def __getattr__(self, name):
        return getattr(self._original, name)

    def _residual(self):
        names = ('transports', 'closing', 'pending_write', 'buffered', 'closed_socket',
                 'called_connection_lost')
        counts = dict.fromkeys(names)
        try:
            if sys.version_info[:2] == (3, 13) and type(self._original) is asyncio.Server:
                clients = tuple(islice(self._original._clients, 4097))
                if len(clients) <= 4096:
                    counts['transports'] = len(clients)
                    readers = {
                        'closing': lambda transport: transport._closing,
                        'pending_write': lambda transport: transport._write_fut is not None,
                        'buffered': lambda transport: bool(transport._buffer),
                        'closed_socket': lambda transport: transport._sock is None or transport._sock.fileno() == -1,
                        'called_connection_lost': lambda transport: transport._called_connection_lost,
                    }
                    for name, read in readers.items():
                        values = []
                        for transport in clients:
                            if type(transport).__module__ != 'asyncio.proactor_events':
                                break
                            try:
                                value = read(transport)
                            except Exception:
                                break
                            if type(value) is not bool:
                                break
                            values.append(value)
                        if len(values) == len(clients):
                            counts[name] = sum(values)
        except Exception:
            counts = dict.fromkeys(names)
        try:
            print(json.dumps({'schema': 'browser-fixture-listener-residual.v1', **counts},
                             separators=(',', ':')), flush=True)
        except Exception:
            # Diagnostic collection cannot change listener completion.
            pass

    async def wait_closed(self, *args, **kwargs):
        _shutdown_phase("server_listener_wait_entered")
        close_clients = getattr(self._original, "close_clients", None)
        if callable(close_clients):
            close_clients()
        observation = asyncio.get_running_loop().call_later(5, self._residual)
        try:
            result = await self._original.wait_closed(*args, **kwargs)
        finally:
            observation.cancel()
        _shutdown_phase("server_listener_wait_returned")
        return result


class _FixtureServer(uvicorn.Server):
    async def shutdown(self, sockets=None):
        _shutdown_phase("server_shutdown_entered")
        original_logger = uvicorn_server.logger
        original_servers = self.servers
        original_listeners = tuple(original_servers)
        listeners = [_ShutdownListener(listener) for listener in original_listeners]
        try:
            uvicorn_server.logger = _ShutdownLogger(original_logger)
            original_servers[:] = listeners
            return await super().shutdown(sockets=sockets)
        finally:
            original_servers[:] = original_listeners
            self.servers = original_servers
            uvicorn_server.logger = original_logger

    async def _wait_tasks_to_complete(self):
        _shutdown_phase("server_tasks_wait_entered")
        result = await super()._wait_tasks_to_complete()
        _shutdown_phase("server_tasks_wait_returned")
        return result


class _LoopExceptionObservation:
    def __init__(self, loop):
        self._loop = loop
        self._count = 0
        self._codes = ()
        if sys.implementation.name == 'cpython' and sys.version_info[:2] == (3, 13):
            try:
                from asyncio import proactor_events
                self._codes = (
                    (proactor_events._ProactorBasePipeTransport._call_connection_lost.__code__, 'connection_lost'),
                    (proactor_events._ProactorBaseWritePipeTransport._loop_writing.__code__, 'write'),
                    (proactor_events._ProactorReadPipeTransport._loop_reading.__code__, 'read'),
                )
            except (ImportError, AttributeError):
                pass

    @staticmethod
    def _unknown():
        return {'schema': 'browser-fixture-loop-exception.v1', 'callback': 'other',
                'kind': 'other', 'line_offset': None, 'errno': None, 'winerror': None}

    def _classify(self, context):
        record = self._unknown()
        exception = context.get('exception') if type(context) is dict else None
        kinds = {OSError: 'OSError', ConnectionResetError: 'ConnectionResetError',
                 ConnectionAbortedError: 'ConnectionAbortedError', BrokenPipeError: 'BrokenPipeError',
                 PermissionError: 'PermissionError', TimeoutError: 'TimeoutError',
                 ValueError: 'ValueError', RuntimeError: 'RuntimeError', AssertionError: 'AssertionError',
                 KeyError: 'KeyError', AttributeError: 'AttributeError', TypeError: 'TypeError',
                 asyncio.CancelledError: 'CancelledError', asyncio.InvalidStateError: 'InvalidStateError'}
        kind = kinds.get(type(exception))
        if kind is None:
            return record
        traceback = exception.__traceback__
        match = None
        for _ in range(32):
            if traceback is None:
                break
            code = traceback.tb_frame.f_code
            callback = next((name for original, name in self._codes if code is original), None)
            if callback is not None:
                offset = traceback.tb_lineno - code.co_firstlineno
                if match is not None or not 0 <= offset <= 512:
                    return record
                match = (callback, offset)
            traceback = traceback.tb_next
        if traceback is not None or match is None:
            return record
        record.update(callback=match[0], kind=kind, line_offset=match[1])
        for name in ('errno', 'winerror'):
            value = getattr(exception, name, None)
            if type(value) is int and 0 <= value <= 2_147_483_647:
                record[name] = value
        return record

    def _handle(self, loop, context):
        try:
            if self._count < 4:
                self._count += 1
                try:
                    record = self._classify(context)
                except BaseException:
                    record = self._unknown()
                print(json.dumps(record, separators=(',', ':')), flush=True)
        except BaseException:
            pass
        if self._previous is None:
            loop.default_exception_handler(context)
        else:
            self._previous(loop, context)

    def __enter__(self):
        self._previous = self._loop.get_exception_handler()
        self._installed = self._handle
        self._loop.set_exception_handler(self._installed)
        return self

    def __exit__(self, *exception):
        if self._loop.get_exception_handler() is self._installed:
            self._loop.set_exception_handler(self._previous)
        return False


async def _serve_fixture(selected):
    from text_analysis_fixture import install_fixture, read_stop
    callbacks = app.router.on_shutdown
    positions = [index for index, callback in enumerate(callbacks) if callback is application.shutdown_event]
    if len(positions) != 1:
        raise RuntimeError('text_analysis_fixture_shutdown_handler_unavailable')
    original_shutdown = callbacks[positions[0]]
    original_history = application._start_durable_history
    original_transport = application.new_transport
    original_activate = application.activate_runtime
    original_refresh = application.start_grant_refresh
    owner = None

    async def start_fixture_history(cancel):
        await original_history(cancel, analytics_after_bridge=True)

    def fixture_transport(repositories):
        nonlocal owner
        owner = install_fixture(application, _fixture_paths, selected, _fixture_marker)
        original_activate()
        owner.refresh.start()
        return original_transport(repositories)

    async def observed_shutdown(*args, **kwargs):
        _shutdown_phase("application_shutdown_entered")
        result = await original_shutdown(*args, **kwargs)
        _shutdown_phase("application_shutdown_returned")
        return result
    callbacks[positions[0]] = observed_shutdown
    application._start_durable_history = start_fixture_history
    application.new_transport = fixture_transport
    application.activate_runtime = application.start_grant_refresh = lambda: None
    server = _FixtureServer(uvicorn.Config(app, host='127.0.0.1', port=17871,
        workers=1, access_log=False, log_level='warning', loop=uvicorn_loop()))
    command = {'valid': False}
    def stop_reader():
        try:
            command['valid'] = read_stop(sys.stdin.buffer, command_seen=lambda: _shutdown_phase("command_seen"))
        except (OSError, ValueError):
            command['valid'] = False
        finally:
            _shutdown_phase("control_validated" if command['valid'] else "control_rejected")
            server.should_exit = True
    reader = threading.Thread(target=stop_reader, name='browser-fixture-control', daemon=True)
    reader.start()
    drained = False
    with _LoopExceptionObservation(asyncio.get_running_loop()):
        try:
            await server.serve()
            _shutdown_phase("server_returned")
        finally:
            callbacks[positions[0]] = original_shutdown
            application._start_durable_history = original_history
            application.new_transport = original_transport
            application.activate_runtime = original_activate
            application.start_grant_refresh = original_refresh
            drained = owner is not None and await owner.close()
            _shutdown_phase("owner_close_returned")
            reader.join(timeout=1)
    if (reader.is_alive() or not command['valid'] or not drained
            or not getattr(app.state, 'runtime_shutdown_drained', False)):
        try:
            print(json.dumps({'schema': 'browser-fixture-shutdown-failure.v1',
                'reader_alive': bool(reader.is_alive()), 'stop_valid': bool(command['valid']),
                'owner_drained': bool(drained),
                'runtime_drained': bool(getattr(app.state, 'runtime_shutdown_drained', False))},
                separators=(",", ":")), flush=True)
        except (OSError, ValueError):
            pass
        raise RuntimeError('text_analysis_fixture_shutdown_failed')
    _shutdown_phase("fixture_coroutine_returning")


if __name__ == "__main__":
    _startup_phase("uvicorn_entered")
    if _selected_fixture is None:
        uvicorn.run(
            app,
            host="127.0.0.1",
            port=17871,
            workers=1,
            access_log=False,
            log_level="warning",
            loop=uvicorn_loop(),
        )
    else:
        with asyncio.Runner(loop_factory=server_loop_factory()) as runner:
            runner.run(_serve_fixture(_selected_fixture))
        _shutdown_phase("event_loop_returned")
