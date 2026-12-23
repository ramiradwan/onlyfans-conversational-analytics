"""Invented private frames, retained data and owned-session failure cases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import hashlib
from io import BytesIO
import json
import os
import struct
import threading
import time
from types import SimpleNamespace

import pytest

from app.nlp import adapter, windows_host
from app.nlp.child_client import ChildClient
from app.nlp.child_protocol import (BootstrapResult, CloseResult, HostControl, HostStatus, OwnedLaunchError,
    decode_envelope, encode_envelope, payload_bytes, read_frame, write_frame)
from app.nlp.engine_provider import ProcessEngineProvider
from app.nlp.profiles import BASELINE_RESOURCE_POLICY
from app.nlp.retained_artifacts import retain_data
from app.nlp.v2 import _decode, WorkerRequest, WorkerInput, WorkerResponse
from tests.test_nlp_artifact_store import example, store, streams
from tests.test_nlp_processing_publication import ConformanceAdapter

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = pytest.mark.ci_tier('fast')
NONCE = 'a' * 32


@pytest.mark.parametrize('failure', ['status', 'cancelled'])
def test_failed_observation_retains_exact_drained_owner_after_launcher_removal(monkeypatch, failure):
    profile, _ = example()
    identity = profile.components[0].engine
    launcher = windows_host.NativeHostLauncher.__new__(windows_host.NativeHostLauncher)
    launcher._lock, launcher._owners = threading.Lock(), set()
    launcher._observed, launcher._stopping = identity, False
    launcher.monotonic = time.monotonic
    owners, closed = [], []

    def spawn(nonce, artifacts, check):
        check()
        status = BytesIO()
        write_frame(status, payload_bytes(HostStatus(schema='nlp-host-status.v1', channel_nonce=nonce, state='failed',
            reason='identity_mismatch', worker_pid=None, tree_drained=True, failure_stage='parent_access')))
        status.seek(0)
        resources = ExitStack()
        resources.callback(lambda: closed.append(True))
        owner = windows_host._HostOwner(nonce, resources, BytesIO(), status,
            BytesIO(), BytesIO(), BytesIO(), (), time.monotonic, launcher._finished)
        owner.process = SimpleNamespace(returncode=1, wait=lambda **kwargs: 1)
        launcher._owners.add(owner)
        owners.append(owner)
        owner.start()
        owner._reader.join(TEST_WAIT_SECONDS)
        assert not owner._reader.is_alive()
        return owner

    calls = []
    def check():
        calls.append(True)
        if owners and failure == 'cancelled':
            raise RuntimeError('invented cancellation detail')

    monkeypatch.setattr(launcher, '_spawn', spawn)
    with pytest.raises(OwnedLaunchError) as raised:
        launcher.observe(identity, timeout=1, check=check)
    owner = raised.value.owner
    assert owner is owners[0] and owner._closed and closed == [True]
    assert owner._terminal.state == 'failed' and owner._terminal.reason == 'identity_mismatch'
    assert owner._terminal.failure_stage == 'parent_access'
    assert owner._terminal.tree_drained and not owner._failure and not owner.graceful
    assert not owner._reader.is_alive() and all(not thread.is_alive() for thread in owner._writers)
    assert launcher._owners == set() and not launcher.current(identity)
    assert str(raised.value) == 'nlp_host_launch_failed' and raised.value.__cause__ is None
    assert 'invented cancellation detail' not in str(raised.value)
    assert owner.abort(0) and launcher.close(0)


def capabilities(profile):
    return tuple(adapter.AdapterCapability(adapter=c.adapter,
        task_contracts=tuple(t.task_contract for t in c.tasks),
        score_kinds=tuple(dict.fromkeys(t.score_policy.kind for t in c.tasks)),
        max_source_codepoints=c.max_source_codepoints, max_batch_items=c.max_batch_items,
        max_windows=c.max_windows, max_candidates=c.max_candidates,
        max_output_findings=c.max_output_findings,
        runtime_requirements_sha256=c.runtime_requirements.sha256) for c in profile.components)


class ChannelOwner:
    def __init__(self, profile, *, tail=b'', bad_bootstrap=False, cancellable=False,
                 cancellable_prepare=False):
        read, write = os.pipe()
        self.input = os.fdopen(read, 'rb', buffering=0)
        self.stdin = os.fdopen(write, 'wb', buffering=0)
        read, write = os.pipe()
        self.stdout = os.fdopen(read, 'rb', buffering=0)
        self.output = os.fdopen(write, 'wb', buffering=0)
        self.profile, self.tail = profile, tail
        self.bad_bootstrap, self.cancellable = bad_bootstrap, cancellable
        self.cancellable_prepare = cancellable_prepare
        self.allow_drain, self.graceful = True, True
        self.operations = []
        self.replies = []
        self.resident_health = 'unloaded'
        self.cancel_replied = threading.Event()
        self.entered = threading.Event()
        self.worker = threading.Thread(target=self._serve, daemon=False)
        self.worker.start()

    def reply(self, operation, payload):
        self.replies.append((operation, payload))
        write_frame(self.output, encode_envelope(operation, payload))

    def _serve(self):
        active = None
        try:
            while True:
                operation, body = decode_envelope(read_frame(self.input))
                request = json.loads(body)
                self.operations.append(operation)
                if operation == 'bootstrap':
                    self.reply(operation, BootstrapResult(channel_nonce=request['channel_nonce'],
                        profile_sha256='f' * 64 if self.bad_bootstrap else self.profile.identity_digest(),
                        outcome='bound', reason='none'))
                elif operation == 'handshake':
                    self.reply(operation, adapter.WorkerHandshake(request_id=request['request_id'],
                        engine=self.profile.components[0].engine, adapters=capabilities(self.profile)))
                elif operation == 'prepare':
                    if self.cancellable_prepare:
                        active = adapter.PrepareRequest.model_validate_json(body)
                        self.entered.set()
                    else:
                        self.resident_health = 'ready'
                        self.reply(operation, adapter.PreparationResult(**{k: request[k] for k in
                            ('request_id', 'profile_sha256', 'component_id', 'component_sha256')},
                            outcome='ready', reason='none'))
                elif operation == 'analyze':
                    active = WorkerRequest.model_validate_json(body)
                    self.resident_health = 'ready'
                    self.entered.set()
                    if not self.cancellable:
                        self.reply(operation, _decode(WorkerResponse,
                            ConformanceAdapter(self.profile)(active, lambda: False), 'response'))
                        active = None
                elif operation in ('cancel', 'unload'):
                    health = self.resident_health if operation == 'cancel' else 'unloaded'
                    if operation == 'cancel' and active is not None:
                        if isinstance(active, WorkerRequest):
                            health = 'ready'
                            self.reply('analyze', _decode(WorkerResponse,
                                ConformanceAdapter(self.profile)(active, lambda: False), 'response'))
                        else:
                            health = 'unloaded'
                            self.reply('prepare', adapter.PreparationResult(**{k: getattr(active, k) for k in
                                ('request_id', 'profile_sha256', 'component_id', 'component_sha256')},
                                outcome='cancelled', reason='cancelled'))
                        active = None
                    self.resident_health = health
                    self.reply(operation, adapter.LifecycleResult(operation=operation,
                        request_id=request['request_id'], profile_sha256=request['profile_sha256'],
                        component_sha256=request['component_sha256'],
                        target_request_id=request.get('target_request_id'),
                        outcome='completed', health=health))
                    if operation == 'cancel':
                        self.cancel_replied.set()
                elif operation == 'close':
                    self.reply(operation, CloseResult(request_id=request['request_id'], outcome='drained', reason='none'))
                    if self.tail:
                        self.output.write(self.tail)
                    return
                else:
                    return
        except (ValueError, EOFError, OSError):
            pass
        finally:
            self.input.close()
            self.output.close()

    def close(self, timeout):
        self.worker.join(timeout)
        if not self.worker.is_alive() and self.allow_drain:
            self.stdin.close()
            return True
        return False

    def abort(self, timeout):
        self.graceful = False
        self.stdin.close()
        self.worker.join(timeout)
        return not self.worker.is_alive() and self.allow_drain


@pytest.mark.parametrize('header', [b'', b'\x01', b'\x02\x00\x00\x00x', struct.pack('<I', 0),
    struct.pack('<I', 1_048_577)])
def test_frame_refuses_clean_eof_truncation_and_invalid_length(header):
    with pytest.raises((ValueError, EOFError)):
        read_frame(BytesIO(header))


@pytest.mark.parametrize('body', [b'{"channel":"nlp-child.v1","operation":"close","payload":{"x":1,"x":2}}',
    b'{"channel":"nlp-child.v1","operation":"unknown","payload":{}}',
    b'{"channel":"nlp-child.v1","operation":"close","payload":{},"extra":1}',
    b'\xff', b'[]'])
def test_envelope_rejects_malformed_and_ambiguous_dispatch(body):
    with pytest.raises(ValueError):
        decode_envelope(body)


def test_host_status_separates_physical_drain_from_failure():
    body = dict(schema='nlp-host-status.v1', channel_nonce=NONCE, state='failed',
        reason='worker_failure', worker_pid=123, tree_drained=True)
    assert _decode(HostStatus, json.dumps(body).encode(), 'host').tree_drained
    body.update(state='running', reason='none')
    with pytest.raises(ValueError):
        _decode(HostStatus, json.dumps(body).encode(), 'host')
    assert json.loads(payload_bytes(HostControl(channel_nonce=NONCE, operation='close')))['schema'] == 'nlp-host-control.v1'


@pytest.mark.parametrize('stage', ['parent_access', 'descriptor_validation', 'engine_selection', None])
def test_failed_host_stage_remains_closed_and_optional(stage):
    body = dict(schema='nlp-host-status.v1', channel_nonce=NONCE, state='failed',
        reason='identity_mismatch', worker_pid=None, tree_drained=True)
    assert _decode(HostStatus, json.dumps(body).encode(), 'host').failure_stage is None
    body['failure_stage'] = stage
    assert _decode(HostStatus, json.dumps(body).encode(), 'host').failure_stage == stage


@pytest.mark.parametrize('mutation', [dict(failure_stage='exception detail'), dict(failure_stage=1),
    dict(failure_stage={'path': 'untrusted'}), dict(state='ready', reason='none'),
    dict(state='drained', reason='none'),
    dict(state='running', reason='none', worker_pid=123, tree_drained=False)])
def test_host_stage_rejects_unknown_data_and_nonfailed_states(mutation):
    body = dict(schema='nlp-host-status.v1', channel_nonce=NONCE, state='failed',
        reason='identity_mismatch', worker_pid=None, tree_drained=True, failure_stage='parent_access')
    body.update(mutation)
    with pytest.raises(ValueError):
        _decode(HostStatus, json.dumps(body).encode(), 'host')


@pytest.mark.parametrize('tail', [b'\x01', struct.pack('<I', 2) + b'{}'])
def test_close_rejects_post_terminal_truncated_or_extra_frames(tail):
    profile, _ = example()
    owner = ChannelOwner(profile, tail=tail)
    client = ChildClient(profile, owner, NONCE)
    assert client.close(2)
    assert not client.graceful
    owner.stdout.close()


def test_delayed_close_is_graceful_and_concurrent_close_is_budgeted(monkeypatch):
    profile, _ = example()
    owner = ChannelOwner(profile)
    client = ChildClient(profile, owner, NONCE)
    reply_started = threading.Event()
    release_reply = threading.Event()
    reply = owner.reply

    def held_reply(operation, payload):
        if operation == 'close':
            reply_started.set()
            release_reply.wait()
        reply(operation, payload)

    monkeypatch.setattr(owner, 'reply', held_reply)
    try:
        with ThreadPoolExecutor(max_workers=2) as callers:
            closing = callers.submit(client.close, TEST_WAIT_SECONDS)
            try:
                assert reply_started.wait(TEST_WAIT_SECONDS)
                concurrent_close = callers.submit(client.close, 0)
                assert concurrent_close.result(timeout=TEST_WAIT_SECONDS) is False
                assert not closing.done()
            finally:
                release_reply.set()
            assert closing.result(timeout=TEST_WAIT_SECONDS) is True
        assert client.graceful
    finally:
        owner.stdout.close()


@pytest.mark.parametrize('flush_in_time', [True, False], ids=['flushed', 'deadline'])
def test_close_waits_for_the_final_write_within_its_deadline(monkeypatch, flush_in_time):
    profile, _ = example()
    owner = ChannelOwner(profile)
    client = ChildClient(profile, owner, NONCE)
    stream = owner.stdin
    finish_flush = threading.Event()
    flushed_while_open = []

    class FinalWrite:
        write = stream.write

        def close(self):
            stream.close()
            finish_flush.set()

        def flush(self):
            assert finish_flush.wait(6)
            flushed_while_open.append(not stream.closed)
            stream.flush()

    owner.stdin = FinalWrite()
    join = client._writer.join

    def finish_write_and_join(timeout):
        finish_flush.set()
        return join(timeout)

    if flush_in_time:
        monkeypatch.setattr(client._writer, 'join', finish_write_and_join)
    try:
        drained = client.close(2)
        if flush_in_time:
            assert drained
        else:
            assert not owner.graceful  # The physical owner was asked to abort.
            join(TEST_WAIT_SECONDS)
            assert client.close(3)
        assert flushed_while_open == [flush_in_time]
        assert client.graceful is flush_in_time
    finally:
        finish_flush.set()
        owner.stdout.close()


def test_retry_reaps_the_owner_without_sending_a_second_close(monkeypatch):
    profile, _ = example()
    owner = ChannelOwner(profile)
    client = ChildClient(profile, owner, NONCE)
    owner.allow_drain = False
    try:
        assert not client.close(2)
        owner.allow_drain = True
        monkeypatch.setattr(client, '_submit', lambda *a, **k: pytest.fail('second close frame'))
        assert client.close(2)
        assert not client.graceful
    finally:
        owner.stdout.close()


def test_cancel_ack_does_not_publish_completed_analysis():
    profile, _ = example()
    owner = ChannelOwner(profile, cancellable=True)
    client = ChildClient(profile, owner, NONCE)
    try:
        component = profile.components[0]
        text = 'A scarf and a printed brochure.'
        request = WorkerRequest(request_id='request', profile_sha256=profile.identity_digest(),
            component_id=component.component_id, component_sha256=component.identity_digest(),
            tasks=tuple(t.task for t in component.tasks), deadline_ms=1000,
            items=(WorkerInput(request_item_id='message', text=text, text_sha256=hashlib.sha256(text.encode()).hexdigest()),))
        with pytest.raises(ValueError, match='nlp_cancelled'):
            client.analyze(request, lambda: owner.entered.is_set())
        assert owner.cancel_replied.wait(TEST_WAIT_SECONDS)
        assert [operation for operation, _ in owner.replies] == ['bootstrap', 'analyze', 'cancel']
        terminal, ack = owner.replies[-2:]
        assert terminal[1].request_id == request.request_id
        assert ack[1].target_request_id == request.request_id and ack[1].health == 'ready'
        with client._condition:
            assert client._condition.wait_for(lambda: not client._pending or client._failed, timeout=TEST_WAIT_SECONDS)
        owner.cancellable = False
        recovered = _decode(WorkerResponse, client.analyze(request.model_copy(update={'request_id': 'after-cancel'}), lambda: False), 'response')
        assert recovered.request_id == 'after-cancel'
        late_cancel = adapter.CancelRequest(request_id='late-cancel', target_request_id='after-cancel',
            profile_sha256=request.profile_sha256, component_sha256=request.component_sha256)
        pending = client._submit('cancel', late_cancel,
            lambda body: adapter.validate_lifecycle(late_cancel, body))
        assert pending.event.wait(TEST_WAIT_SECONDS) and not pending.failed
        assert adapter.validate_lifecycle(late_cancel, pending.body).health == 'ready'
        assert client.healthy
        assert client.close(2)
    finally:
        client.close(2)
        owner.stdout.close()


def test_cancellation_during_preparation_settles_before_reprepare():
    profile, _ = example()
    owner = ChannelOwner(profile, cancellable_prepare=True)
    client = ChildClient(profile, owner, NONCE)
    try:
        component = profile.components[0]
        request = adapter.PrepareRequest(request_id='prepare-request', profile_sha256=profile.identity_digest(),
            component_id=component.component_id, component_sha256=component.identity_digest(),
            artifacts=tuple(a for a in profile.artifacts if a.artifact_id in component.artifact_ids
                or a.role in ('engine', 'runtime')), max_memory_bytes=profile.resources.transition_peak_memory_bytes,
            inference_threads=profile.resources.inference_threads)
        with pytest.raises(ValueError, match='nlp_cancelled'):
            client.prepare(request, cancelled=lambda: owner.entered.is_set())
        assert owner.cancel_replied.wait(TEST_WAIT_SECONDS)
        assert owner.operations == ['bootstrap', 'prepare', 'cancel']
        assert [operation for operation, _ in owner.replies] == ['bootstrap', 'prepare', 'cancel']
        terminal, ack = owner.replies[-2:]
        assert terminal[1].request_id == request.request_id
        assert terminal[1].outcome == terminal[1].reason == 'cancelled'
        assert ack[1].target_request_id == request.request_id and ack[1].health == 'unloaded'
        with client._condition:
            assert client._condition.wait_for(lambda: not client._pending or client._failed, timeout=TEST_WAIT_SECONDS)
        owner.cancellable_prepare = False
        recovered = _decode(adapter.PreparationResult,
            client.prepare(request.model_copy(update={'request_id': 'prepare-recovery'})), 'prepare')
        assert recovered.request_id == 'prepare-recovery' and recovered.outcome == 'ready'
        assert client.healthy
        assert client.close(2)
    finally:
        client.close(2)
        owner.stdout.close()


def test_retained_data_rechecks_members_and_holds_readonly_bytes(tmp_path):
    profile, payloads = example()
    available = store(tmp_path).stage(profile, streams(payloads))
    with retain_data(profile, available, lambda: None) as retained:
        assert {a.artifact.artifact_id for a in retained.artifacts} == set(payloads)
        assert [s.read() for s in retained.streams] == [payloads[a.artifact.artifact_id] for a in retained.artifacts]
        if os.name == 'nt':
            with pytest.raises(OSError):
                available.artifacts[0].path.write_bytes(b'changed')
    assert all(s.closed for s in retained.streams)
    with pytest.raises(ValueError):
        with retain_data(profile, replace(available, profile_sha256='0' * 64), lambda: None):
            pass


class Launcher:
    def __init__(self, profile, *, bad=False, drained=True):
        self.profile, self.bad, self.drained_value, self.owners = profile, bad, drained, []

    def current(self, identity):
        return identity == self.profile.components[0].engine

    def observe(self, identity, *, check, deadline):
        check()
        assert self.current(identity)

    def open(self, profile, files, nonce, check, *, deadline):
        check()
        owner = ChannelOwner(profile, bad_bootstrap=self.bad)
        owner.allow_drain = self.drained_value
        self.owners.append(owner)
        return owner

    def close(self, timeout):
        return all(not owner.worker.is_alive() and owner.allow_drain for owner in self.owners)


def test_provider_keeps_failed_bootstrap_owner_and_files_until_verified_join(tmp_path):
    profile, payloads = example()
    available = store(tmp_path).stage(profile, streams(payloads))
    launcher = Launcher(profile, bad=True, drained=False)
    provider = ProcessEngineProvider(launcher, resource_policy=BASELINE_RESOURCE_POLICY)
    with pytest.raises(ValueError):
        with provider.open(profile, available, lambda: None):
            pass
    assert not provider.drained(profile)
    assert provider.close(0) is False
    for owner in launcher.owners:
        owner.allow_drain = True
    assert provider.close(2)
    assert provider.drained(profile)
    for owner in launcher.owners:
        owner.stdout.close()


def test_provider_serializes_session_residency_and_releases_after_close(tmp_path):
    profile, payloads = example()
    available = store(tmp_path).stage(profile, streams(payloads))
    launcher = Launcher(profile)
    provider = ProcessEngineProvider(launcher, resource_policy=BASELINE_RESOURCE_POLICY)
    second, errors = threading.Event(), []

    def enter():
        try:
            with provider.open(profile, available, lambda: None):
                second.set()
        except BaseException as error:
            errors.append(type(error).__name__)

    with provider.open(profile, available, lambda: None):
        thread = threading.Thread(target=enter)
        thread.start()
        time.sleep(.06)
        assert len(launcher.owners) == 1 and not second.is_set()
    thread.join(TEST_WAIT_SECONDS)
    assert not thread.is_alive() and second.is_set() and not errors
    assert provider.drained(profile) and provider.close(2)
    for owner in launcher.owners:
        owner.stdout.close()


def test_provider_observes_without_data_and_rejects_preparation_only_analysis(monkeypatch):
    from app.nlp import engine_provider
    profile, _ = example()
    launcher = Launcher(profile)
    provider = ProcessEngineProvider(launcher, resource_policy=BASELINE_RESOURCE_POLICY, preparation_only=True)
    monkeypatch.setattr(engine_provider, 'retain_data', lambda *args: pytest.fail('data opened'))
    provider.observe(profile, lambda: None, deadline=time.monotonic() + 1)
    assert provider.current(profile.components[0].engine) and provider.drained(profile)
    with pytest.raises(AttributeError):
        provider.preparation_only = False
    client = SimpleNamespace(analyze=lambda *a, **k: pytest.fail('analysis transport used'))
    session = engine_provider._Session(profile, client, BASELINE_RESOURCE_POLICY, preparation_only=True)
    with pytest.raises(ValueError, match='nlp_preparation_only'):
        session.analyze(None, lambda: False)
    assert provider.close(1)


@pytest.mark.parametrize('failure', ['cancelled', 'deadline', 'resource'])
def test_provider_observation_admission_refuses_before_native_or_data_access(monkeypatch, failure):
    from app.nlp import engine_provider
    profile, _ = example()
    launcher = Launcher(profile)
    launcher.observe = lambda *a, **k: pytest.fail('Native observation started')
    monkeypatch.setattr(engine_provider, 'retain_data', lambda *a: pytest.fail('Data opened'))
    provider = ProcessEngineProvider(launcher, resource_policy=BASELINE_RESOURCE_POLICY)
    if failure == 'resource':
        profile = profile.model_copy(update={'resources':profile.resources.model_copy(update={
            'transition_peak_memory_bytes':BASELINE_RESOURCE_POLICY.transition_peak_memory_bytes+1})})
    def check():
        if failure == 'cancelled': raise ValueError('nlp_cancelled')
    with pytest.raises(ValueError):
        provider.observe(profile, check, deadline=time.monotonic()+(-1 if failure=='deadline' else 1))
    assert provider.drained(profile) and provider.close(1)


def test_provider_observation_serializes_with_open_and_counts_until_drain(tmp_path):
    profile, payloads = example()
    available = store(tmp_path).stage(profile, streams(payloads))
    launcher = Launcher(profile)
    entered, errors = threading.Event(), []
    original = launcher.observe
    def observe(*args, **kwargs):
        entered.set()
        return original(*args, **kwargs)
    launcher.observe = observe
    provider = ProcessEngineProvider(launcher, resource_policy=BASELINE_RESOURCE_POLICY)
    def run():
        try:
            provider.observe(profile, lambda: None, deadline=time.monotonic() + 2)
        except BaseException as error:
            errors.append(error)
    with provider.open(profile, available, lambda: None):
        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(.04)
        assert not entered.is_set() and not provider.drained(profile)
    thread.join(TEST_WAIT_SECONDS)
    assert entered.is_set() and not thread.is_alive() and not errors
    assert provider.drained(profile) and provider.close(1)
    for owner in launcher.owners:
        owner.stdout.close()


@pytest.mark.parametrize('abort_raises', [False, True])
def test_provider_retains_failed_observation_owner_until_physical_join(abort_raises):
    profile, _ = example()
    launcher = Launcher(profile)
    class Owner:
        joined = False
        def abort(self, timeout):
            if abort_raises and not self.joined:
                raise RuntimeError('synthetic abort failure')
            return self.joined
    owner = Owner()
    def observe(*args, **kwargs):
        raise OwnedLaunchError(owner)
    launcher.observe = observe
    provider = ProcessEngineProvider(launcher, resource_policy=BASELINE_RESOURCE_POLICY)
    with pytest.raises(OwnedLaunchError):
        provider.observe(profile, lambda: None, deadline=time.monotonic() + 1)
    assert not provider.current(profile.components[0].engine) and not provider.drained(profile)
    assert not provider.close(0)
    assert not provider.drained(profile)
    owner.joined = True
    assert provider.close(1) and provider.drained(profile)


def test_provider_shutdown_cancels_active_observation_without_stale_success():
    profile, _ = example()
    launcher = Launcher(profile)
    entered, errors = threading.Event(), []
    def observe(identity, *, check, deadline):
        entered.set()
        while True:
            check()
            time.sleep(.001)
    launcher.observe = observe
    provider = ProcessEngineProvider(launcher, resource_policy=BASELINE_RESOURCE_POLICY)
    def run():
        try:
            provider.observe(profile, lambda: None, deadline=time.monotonic() + 1)
        except BaseException as error:
            errors.append(error)
    thread = threading.Thread(target=run)
    thread.start()
    assert entered.wait(TEST_WAIT_SECONDS) and not provider.drained(profile)
    assert provider.close(1)
    thread.join(TEST_WAIT_SECONDS)
    assert errors and not thread.is_alive() and not provider.current(profile.components[0].engine)


@pytest.mark.parametrize('failure', ['spawn_deadline', 'drain_deadline', 'stopping'])
def test_native_observation_uses_one_deadline_and_never_caches_late_success(monkeypatch, failure):
    profile, _ = example()
    identity = profile.components[0].engine
    launcher = windows_host.NativeHostLauncher.__new__(windows_host.NativeHostLauncher)
    launcher._lock, launcher._owners = threading.Lock(), set()
    launcher._observed, launcher._stopping = identity, False
    clock = SimpleNamespace(now=0)
    launcher.monotonic = lambda: clock.now
    class Owner:
        graceful = True
        sent = []
        def send(self, request, deadline, check):
            check(); self.sent.append(deadline)
        def wait_for(self, state, deadline, check):
            check(); assert deadline == 1
        def close(self, timeout):
            assert timeout == 1
            if failure == 'drain_deadline': clock.now = 2
            if failure == 'stopping': launcher._stopping = True
            return True
        def abort(self, timeout):
            return True
    owner = Owner()
    def spawn(nonce, artifacts, check):
        assert artifacts == ()
        if failure == 'spawn_deadline': clock.now = 2
        return owner
    monkeypatch.setattr(launcher, '_spawn', spawn)
    with pytest.raises(OwnedLaunchError):
        launcher.observe(identity, deadline=1)
    assert launcher._observed is None and not launcher.current(identity)
    if failure == 'spawn_deadline': assert owner.sent == []

def test_foundry_generate_frame_accepts_only_bound_synthetic_indicators():
    from app.nlp.child_protocol import FoundryGenerationRequest, validate_generation

    request = FoundryGenerationRequest(request_id="case", profile_sha256="a" * 64,
        component_id="phi", component_sha256="b" * 64, case_id="length")
    response = dict(protocol="nlp-worker.v2", request_id=request.request_id,
        profile_sha256=request.profile_sha256, component_sha256=request.component_sha256,
        outcome="incomplete", samples=[dict(prompt_tokens=512, completion_tokens=64, output_sha256=None)])
    assert validate_generation(request, payload_bytes(response)).samples[0].output_sha256 is None

    for changed in (
        dict(request_id="another"),
        dict(samples=[dict(prompt_tokens=513, completion_tokens=64, output_sha256=None)]),
        dict(samples=[dict(prompt_tokens=512, completion_tokens=65, output_sha256=None)]),
        dict(samples=[dict(prompt_tokens=512, completion_tokens=63, output_sha256=None)]),
        dict(samples=[dict(prompt_tokens=512, completion_tokens=64, output_sha256=None, text="synthetic")]),
        dict(samples=response["samples"] * 2),
        dict(outcome="completed"),
    ):
        with pytest.raises(ValueError):
            validate_generation(request, payload_bytes(response | changed))


def test_ordinary_host_launch_omits_foundry_scope():
    from app.nlp.child_protocol import ArtifactHandle, HostLaunch

    profile, _ = example()
    frame = HostLaunch(channel_nonce=NONCE, profile_json="{}",
        artifacts=(ArtifactHandle(artifact=profile.artifacts[0], handle=4),))
    assert "foundry" not in json.loads(payload_bytes(frame))


def test_foundry_smoke_requires_two_complete_samples_and_cancel_cannot_complete():
    from app.nlp.child_protocol import FoundryGenerationRequest, validate_generation

    request = FoundryGenerationRequest(request_id="case", profile_sha256="a" * 64,
        component_id="phi", component_sha256="b" * 64, case_id="smoke")
    sample = dict(prompt_tokens=12, completion_tokens=1, output_sha256="c" * 64)
    response = dict(protocol=request.protocol, request_id=request.request_id,
        profile_sha256=request.profile_sha256, component_sha256=request.component_sha256,
        outcome="completed", samples=[sample, sample])
    assert len(validate_generation(request, payload_bytes(response)).samples) == 2
    with pytest.raises(ValueError):
        validate_generation(request, payload_bytes(response | {"samples": [sample]}))
    cancel = request.model_copy(update={"case_id": "cancel"})
    with pytest.raises(ValueError):
        validate_generation(cancel, payload_bytes(response))
    assert validate_generation(cancel, payload_bytes(response | {
        "outcome": "cancelled", "samples": [],
    })).outcome == "cancelled"



def test_foundry_boundary_requires_512_tokens_and_oversize_carries_no_sample():
    from app.nlp.child_protocol import FoundryGenerationRequest, validate_generation

    request = FoundryGenerationRequest(request_id="case", profile_sha256="a" * 64,
        component_id="phi", component_sha256="b" * 64, case_id="boundary")
    sample = dict(prompt_tokens=512, completion_tokens=64, output_sha256=None)
    response = dict(protocol=request.protocol, request_id=request.request_id,
        profile_sha256=request.profile_sha256, component_sha256=request.component_sha256,
        outcome="incomplete", samples=[sample])
    assert validate_generation(request, payload_bytes(response)).samples[0].prompt_tokens == 512
    with pytest.raises(ValueError):
        validate_generation(request, payload_bytes(response | {"samples": [sample | {"prompt_tokens": 511}]}))
    oversize = request.model_copy(update={"case_id": "oversize"})
    with pytest.raises(ValueError):
        validate_generation(oversize, payload_bytes(response))
    assert validate_generation(oversize, payload_bytes(response | {
        "outcome": "input_bound", "samples": [],
    })).outcome == "input_bound"
