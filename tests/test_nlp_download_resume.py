"""Durable partial data remains a cache beneath signed artifact verification."""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.services.nlp_distribution import BLOCK_BYTES, ProfileDistribution
from app.services import nlp_dependencies
from app.nlp.release_catalog import DependencyRejected
from tests.continuous_analytics_fixture import cleanup
from tests.test_nlp_artifact_store import example, profile_from
from tests.test_nlp_dependencies import Environment

pytestmark = pytest.mark.ci_tier('integration')


def arrange_interruption(tmp_path):
    def profile(kind):
        original, payloads = example(kind)
        document = original.model_dump(mode='json')
        target = next(a for a in document['artifacts'] if a['role'] == 'weights')
        raw = b'invented bytes ' * 14000
        payloads[target['artifact_id']] = raw
        target.update(size_bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        document['resources']['temporary_bytes'] = 4 * 1024 * 1024
        return profile_from(document), payloads

    env = Environment(tmp_path, profile_factory=profile)
    asset = next(a for a in env.profile.artifacts if a.role == 'weights')
    relative = 'data/' + asset.sha256
    raw = env.objects[relative]
    state = SimpleNamespace(mode='range', requests=[], first=True)

    class Interrupted(httpx.SyncByteStream):
        def __iter__(self):
            yield raw[:BLOCK_BYTES]
            raise httpx.ReadError('interrupted')

    def respond(request):
        path = request.url.path.removeprefix('/nlp/')
        if path != relative:
            return httpx.Response(200, stream=httpx.ByteStream(env.objects[path]))
        state.requests.append(request.headers.get('range'))
        if state.first:
            state.first = False
            return httpx.Response(200, stream=Interrupted())
        if state.mode == 'always':
            raise httpx.ReadError('still interrupted')
        if state.mode == 'ignore':
            return httpx.Response(200, stream=httpx.ByteStream(raw))
        assert request.headers['range'] == f'bytes={BLOCK_BYTES}-'
        total = len(raw) + (1 if state.mode == 'wrong_total' else 0)
        remaining = raw[BLOCK_BYTES:]
        if state.mode == 'bad_hash':
            remaining = b'!' * len(remaining)
        return httpx.Response(206, headers={'Content-Range': f'bytes {BLOCK_BYTES}-{len(raw)-1}/{total}'},
                              stream=httpx.ByteStream(remaining))

    env.distribution = ProfileDistribution('https://example.invalid/nlp/', transport=httpx.MockTransport(respond))
    env.service.distribution = env.distribution
    return env, state, asset, raw


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    monkeypatch.setattr(nlp_dependencies, 'TRANSFER_RETRY_DELAYS', ())
    env, state, asset, raw = arrange_interruption(tmp_path)
    try:
        operation_id = env.acquire()
        op = env.service._operation(operation_id)
        assert op['state'] == 'interrupted' and not env.service.ready(env.profile)
        observation = env.service.observation(operation_id)
        assert observation['transfer_issue'] == 'connection'
        assert BLOCK_BYTES <= observation['saved_bytes'] < observation['total_bytes']
        partial = op['partials'][asset.artifact_id]
        assert partial['bytes'] == BLOCK_BYTES
        assert partial['sha256'] == hashlib.sha256(raw[:BLOCK_BYTES]).hexdigest()
        name = hashlib.sha256(asset.artifact_id.encode()).hexdigest() + '.part'
        path = env.service.spool / operation_id / name
        assert path.read_bytes() == raw[:BLOCK_BYTES]
        yield env, state, operation_id, path, raw
    finally:
        assert env.service.close()
        cleanup(env.fixture)


@pytest.mark.parametrize('action', ['complete', 'cancel', 'pause', 'exhaust', 'hash'])
def test_approved_transfer_retries_only_the_same_connection_failure(tmp_path, monkeypatch, action):
    env, state, _, _ = arrange_interruption(tmp_path)
    if action == 'exhaust':
        state.mode = 'always'
    if action == 'hash':
        state.mode = 'bad_hash'
    assert nlp_dependencies.TRANSFER_RETRY_DELAYS[:3] == (2, 8, 30)
    assert set(nlp_dependencies.TRANSFER_RETRY_DELAYS[3:]) == {60}
    delays = (.05, .08, .1) if action == 'exhaust' else (.7, 1, 2)
    monkeypatch.setattr(nlp_dependencies, 'TRANSFER_RETRY_DELAYS', delays)
    try:
        plan = env.service.plan(env.profile.profile_id, env.profile.revision)
        operation = env.service.acquire(env.profile.profile_id, env.profile.revision, plan_id=plan['operation_id'])
        if action in ('complete', 'cancel', 'pause'):
            deadline = time.monotonic() + 8
            while not (observation := env.service.observation(operation))['retry_scheduled']:
                assert time.monotonic() < deadline
                time.sleep(.01)
            assert observation['state'] == 'interrupted' and observation['in_flight']
            assert observation['transfer_issue'] == 'connection'
            with pytest.raises(DependencyRejected, match='nlp_acquisition_busy'):
                env.service.resume(operation)
            if action == 'complete':
                previous = dict(env.service._operation(operation), id=uuid4().hex,
                                state='interrupted', in_flight=False)
                env.persistence.operation(previous)
                env.service.pause(previous['id'])
            if action != 'complete':
                env.service.pause(operation, cancel=action == 'cancel')
                env.service.pause(operation, cancel=action == 'cancel')
        env.service.thread.join(10)
        assert not env.service.thread.is_alive()
        result = env.service.observation(operation)
        assert result['id'] == operation and not result['retry_scheduled'] and not result['in_flight']
        expected = {'complete': ('complete', 2), 'cancel': ('cancelled', 1), 'pause': ('paused', 1),
                    'exhaust': ('interrupted', 4), 'hash': ('interrupted', 2)}
        assert (result['state'], len(state.requests)) == expected[action]
        assert state.requests[1:] == [f'bytes={BLOCK_BYTES}-'] * (len(state.requests) - 1)
        if action == 'cancel':
            assert not (env.service.spool / operation).exists()
        if action == 'hash':
            assert result['transfer_issue'] is None
    finally:
        assert env.service.close()
        cleanup(env.fixture)


def resume(env, operation_id):
    env.service.resume(operation_id)
    env.service.thread.join(10)
    assert not env.service.thread.is_alive()
    return env.service._operation(operation_id)


@pytest.mark.parametrize('mode', ['range', 'ignore'])
def test_reopen_rehashes_prefix_and_handles_range_or_full_restart(interrupted, mode):
    env, state, operation_id, path, raw = interrupted
    assert env.service.close()
    env.owners.birth = 'two'
    env.service = env.construct()
    env.service.start()
    assert state.requests == [None]
    assert env.service.observation(operation_id)['state'] == 'interrupted'
    state.mode = mode
    # A tail not included in the durable checkpoint is never reused.
    with path.open('ab') as stream:
        stream.write(b'uncommitted')
    assert resume(env, operation_id)['state'] == 'complete'
    finished = env.service.observation(operation_id)
    assert finished['saved_bytes'] == finished['total_bytes']
    assert finished['transfer_issue'] is None
    assert state.requests == [None, f'bytes={BLOCK_BYTES}-']
    available = env.artifacts.reopen(env.profile)
    assert any(a.path.read_bytes() == raw for a in available.artifacts)
    assert not path.exists()


@pytest.mark.parametrize(("mode", "short_by"), [("range", 0), ("ignore", 0), ("range", 1)])
def test_resume_uses_remaining_space_in_reviewed_download(interrupted, monkeypatch, mode, short_by):
    env, state, operation_id, _, raw = interrupted
    state.mode = mode
    budget = env.service._operation(operation_id)["plan_costs"]["acquisition_temporary_bytes"]
    reserve = 32768
    env.artifacts.limits = replace(env.artifacts.limits, minimum_free_bytes=reserve)

    def usage(path):
        roots = (env.service.spool, env.artifacts.root)
        assert path in roots
        used = sum(file.stat().st_size for root in roots for file in root.rglob("*") if file.is_file())
        return SimpleNamespace(free=reserve + budget - short_by - used)

    monkeypatch.setattr("shutil.disk_usage", usage)
    operation = resume(env, operation_id)
    if short_by:
        assert operation["state"] == "interrupted"
        assert env.service.observation(operation_id)['transfer_issue'] == 'disk_space'
        assert state.requests == [None]
        assert not env.service.ready(env.profile)
    else:
        assert operation["state"] == "complete"
        assert state.requests == [None, f"bytes={BLOCK_BYTES}-"]
        available = env.artifacts.reopen(env.profile)
        assert any(asset.path.read_bytes() == raw for asset in available.artifacts)


@pytest.mark.parametrize('mutation', ['prefix', 'binding', 'length'])
def test_changed_prefix_or_manifest_binding_is_refused_before_request(interrupted, mutation):
    env, state, operation_id, path, raw = interrupted
    if mutation == 'prefix':
        with path.open('r+b') as stream:
            stream.write(b'!')
    elif mutation == 'length':
        with path.open('r+b') as stream:
            stream.truncate(1)
    else:
        op = env.service._operation(operation_id)
        next(iter(op['partials'].values()))['artifact_sha256'] = '0' * 64
        env.persistence.operation(op)
    assert resume(env, operation_id)['state'] == 'interrupted'
    assert state.requests == [None]
    assert not env.service.ready(env.profile)


@pytest.mark.parametrize('mode', ['wrong_total', 'bad_hash'])
def test_invalid_range_or_final_digest_cannot_publish(interrupted, mode):
    env, state, operation_id, path, raw = interrupted
    state.mode = mode
    op = resume(env, operation_id)
    assert op['state'] == 'interrupted'
    assert not env.service.ready(env.profile)
    assert not env.artifacts.root.exists() or not list(env.artifacts.root.iterdir())
    if mode == 'bad_hash':
        assert path.stat().st_size == 0
        assert next(iter(op['partials'].values()))['bytes'] == 0


def test_cancel_discards_only_owned_partial_cache(interrupted):
    env, _, operation_id, path, _ = interrupted
    env.service.pause(operation_id, cancel=True)
    op = env.service._operation(operation_id)
    assert op['state'] == 'cancelled' and op['partials'] == {}
    assert not path.parent.exists()


def test_restart_journal_survives_interruption_before_old_prefix_truncation(interrupted, monkeypatch):
    env, state, operation_id, path, _ = interrupted
    state.mode = 'ignore'
    original = env.persistence.operation
    interrupted_once = False

    def save(value):
        nonlocal interrupted_once
        original(value)
        partials = value.get('partials', {})
        if (not interrupted_once and value['id'] == operation_id and value['state'] == 'running'
                and partials and next(iter(partials.values()))['bytes'] == 0):
            interrupted_once = True
            raise OSError('interrupted after zero checkpoint')

    monkeypatch.setattr(env.persistence, 'operation', save)
    op = resume(env, operation_id)
    assert interrupted_once and op['state'] == 'interrupted'
    assert next(iter(op['partials'].values()))['bytes'] == 0
    assert path.stat().st_size == BLOCK_BYTES
    monkeypatch.setattr(env.persistence, 'operation', original)
    assert resume(env, operation_id)['state'] == 'complete'
    assert state.requests == [None, f'bytes={BLOCK_BYTES}-', None]


def test_stream_only_transport_can_restart_without_appending(interrupted):
    env, state, operation_id, _, _ = interrupted
    assert env.service.close()
    env.owners.birth = 'two'
    env.distribution = SimpleNamespace(stream=env.distribution.stream)
    env.service = env.construct()
    env.service.start()
    state.mode = 'ignore'
    assert env.service.resume_granularity == 'verified_files_current_file_restarts'
    assert resume(env, operation_id)['state'] == 'complete'
    assert state.requests == [None, None]


def test_spool_accounting_reuses_snapshot_but_rechecks_files(interrupted, monkeypatch):
    env, _, _, path, _ = interrupted
    _, operations = env.persistence.acquisition_snapshot()
    expected = sum(p.stat().st_size for p in path.parent.iterdir())

    def reread():
        pytest.fail('spool accounting opened another journal read')

    monkeypatch.setattr(env.persistence, 'operations', reread)
    assert env.service._spool_used(operations) == expected
    with path.open('ab') as stream:
        stream.write(b'tail')
    assert env.service._spool_used(operations) == expected + 4
    foreign = path.parent / ('f' * 64 + '.part')
    foreign.write_bytes(b'foreign')
    try:
        with pytest.raises(DependencyRejected, match='nlp_spool_changed'):
            env.service._spool_used(operations)
    finally:
        foreign.unlink()


def test_spool_snapshot_cannot_hide_a_new_directory_or_changed_identity(interrupted, monkeypatch):
    from app.services import nlp_dependencies as dependencies
    env, _, _, path, _ = interrupted
    _, operations = env.persistence.acquisition_snapshot()
    foreign = env.service.spool / ('e' * 32)
    foreign.mkdir()
    try:
        with pytest.raises(DependencyRejected, match='nlp_spool_foreign'):
            env.service._spool_used(operations)
    finally:
        foreign.rmdir()
    original = dependencies.private_file_identity

    def changed(candidate, **kwargs):
        identity = original(candidate, **kwargs)
        return (identity[0], identity[1] + 1) if candidate == path else identity

    monkeypatch.setattr(dependencies, 'private_file_identity', changed)
    with pytest.raises(DependencyRejected, match='nlp_spool_changed'):
        env.service._spool_used(operations)


@pytest.mark.parametrize('change', ['pause', 'cancel', 'withdraw', 'expire', 'stop'])
@pytest.mark.parametrize('transport_checks', [True, False])
def test_state_change_during_body_read_prevents_another_spool_write(interrupted, change, transport_checks):
    env, _, operation_id, path, raw = interrupted
    asset = next(a for a in env.profile.artifacts if a.role == 'weights')
    relative = 'data/' + asset.sha256
    mutated = False

    class Changed(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal mutated
            mutated = True
            if change in ('pause', 'cancel'):
                env.service.pause(operation_id, cancel=change == 'cancel')
            elif change == 'withdraw':
                env.service.learn(env.catalog(sequence=2, withdrawals=[env.profile.identity_digest()]))
            elif change == 'expire':
                env.clock.now = 2000
            else:
                env.service.stopping.set()
            yield raw[BLOCK_BYTES:]

    def respond(request):
        name = request.url.path.removeprefix('/nlp/')
        if name != relative:
            return httpx.Response(200, stream=httpx.ByteStream(env.objects[name]))
        assert request.headers['range'] == f'bytes={BLOCK_BYTES}-'
        return httpx.Response(206, headers={
            'Content-Range': f'bytes {BLOCK_BYTES}-{len(raw)-1}/{len(raw)}'}, stream=Changed())

    if transport_checks:
        env.service.distribution = ProfileDistribution('https://example.invalid/nlp/',
            transport=httpx.MockTransport(respond))
    else:
        @contextmanager
        def unchecked_stream(*args, **kwargs):
            yield BLOCK_BYTES, iter(Changed())
        env.service.distribution = SimpleNamespace(stream_artifact=unchecked_stream)
    op = resume(env, operation_id)
    assert mutated and op['state'] != 'complete'
    assert not env.service.ready(env.profile)
    if change == 'cancel':
        assert op['state'] == 'cancelled' and not path.exists()
    else:
        assert path.read_bytes() == raw[:BLOCK_BYTES]
        assert op['partials'][asset.artifact_id]['bytes'] == BLOCK_BYTES


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('change', ['pause', 'cancel', 'withdraw', 'expire', 'stop'])
def test_state_change_at_eof_prevents_verification_and_staging(interrupted, monkeypatch, legacy, change):
    env, _, operation_id, path, raw = interrupted
    asset = next(a for a in env.profile.artifacts if a.role == 'weights')
    relative = 'data/' + asset.sha256
    mutated = False
    stages = []

    def stage(*args, **kwargs):
        stages.append(True)
        pytest.fail('changed authority reached artifact staging')

    monkeypatch.setattr(env.artifacts, 'stage', stage)

    class Changed(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal mutated
            yield raw if legacy else raw[BLOCK_BYTES:]
            mutated = True
            if change in ('pause', 'cancel'):
                env.service.pause(operation_id, cancel=change == 'cancel')
            elif change == 'withdraw':
                env.service.learn(env.catalog(sequence=2, withdrawals=[env.profile.identity_digest()]))
            elif change == 'expire':
                env.clock.now = 2000
            else:
                env.service.stopping.set()

    def respond(request):
        name = request.url.path.removeprefix('/nlp/')
        if name != relative:
            return httpx.Response(200, stream=httpx.ByteStream(env.objects[name]))
        if legacy:
            assert 'range' not in request.headers
            return httpx.Response(200, stream=Changed())
        assert request.headers['range'] == f'bytes={BLOCK_BYTES}-'
        return httpx.Response(206, headers={
            'Content-Range': f'bytes {BLOCK_BYTES}-{len(raw)-1}/{len(raw)}'}, stream=Changed())

    distribution = ProfileDistribution('https://example.invalid/nlp/', transport=httpx.MockTransport(respond))
    env.service.distribution = SimpleNamespace(stream=distribution.stream) if legacy else distribution
    op = resume(env, operation_id)
    assert mutated and op['state'] != 'complete' and not stages
    assert asset.artifact_id not in op['verified']
    assert env.engine.prepares == 0 and not env.service.ready(env.profile)
    if change == 'cancel':
        assert op['state'] == 'cancelled' and not path.exists()
    else:
        assert path.read_bytes() == raw
        assert op['partials'][asset.artifact_id]['bytes'] == len(raw)

def test_download_continues_when_space_returns(tmp_path, monkeypatch):
    env, state, _, _ = arrange_interruption(tmp_path)
    monkeypatch.setattr(nlp_dependencies, 'TRANSFER_RETRY_DELAYS', (.01, .01, .01))
    try:
        plan = env.service.plan(env.profile.profile_id, env.profile.revision)
        original = nlp_dependencies.shutil.disk_usage
        checks = []

        def space(path):
            if path == env.service.spool and not checks:
                checks.append(path)
                return SimpleNamespace(free=0)
            return original(path)

        monkeypatch.setattr('shutil.disk_usage', space)
        operation = env.service.acquire(env.profile.profile_id, env.profile.revision, plan_id=plan['operation_id'])
        env.service.thread.join(10)
        assert env.service.observation(operation)['state'] == 'complete'
        assert state.requests == [None, f'bytes={BLOCK_BYTES}-']
    finally:
        assert env.service.close()
        cleanup(env.fixture)

@pytest.mark.parametrize("clears", [True, False])
def test_interrupted_transfer_reconciles_until_approval_expires(tmp_path, monkeypatch, clears):
    env, state, _, _ = arrange_interruption(tmp_path)
    service = env.service
    tick = [0]
    state.mode = 'always'

    def wait(seconds):
        tick[0] = tick[0] + seconds if tick[0] else nlp_dependencies.ACQUISITION_SECONDS - 6
        if clears and tick[0] > nlp_dependencies.ACQUISITION_SECONDS - 6:
            state.mode = 'range'

    origin = time.monotonic()
    monkeypatch.setattr(service, 'monotonic', lambda: origin + tick[0])
    monkeypatch.setattr(service._retry_wakeup, 'wait', wait)
    try:
        operation = env.acquire()
        result = service.observation(operation)
        if clears:
            assert result['state'] == 'complete'
            assert tick[0] < nlp_dependencies.ACQUISITION_SECONDS
        else:
            assert tick[0] == nlp_dependencies.ACQUISITION_SECONDS
            assert not result['in_flight'] and not result['retry_scheduled']
            assert result['state'] == 'interrupted'
            state.mode = 'range'
            assert resume(env, operation)['state'] == 'complete'
        assert state.requests[1:] == [f'bytes={BLOCK_BYTES}-'] * (len(state.requests) - 1)
    finally:
        assert service.close()
        cleanup(env.fixture)

def test_download_continues_after_space_returns_during_staging(tmp_path, monkeypatch):
    env, state, _, _ = arrange_interruption(tmp_path)
    monkeypatch.setattr(nlp_dependencies, 'TRANSFER_RETRY_DELAYS', (.01, .01, .01))
    try:
        poll = env.artifacts._poll
        checks = []

        def space(check, root_id, *, writing=0):
            if writing and not checks:
                checks.append(writing)
                raise nlp_dependencies.ArtifactStoreError('artifact_store_disk_reserve')
            return poll(check, root_id, writing=writing)

        monkeypatch.setattr(env.artifacts, '_poll', space)
        operation = env.acquire()
        assert len(checks) == 1
        assert env.service.observation(operation)['state'] == 'complete'
        assert state.requests == [None, f'bytes={BLOCK_BYTES}-']
    finally:
        assert env.service.close()
        cleanup(env.fixture)
