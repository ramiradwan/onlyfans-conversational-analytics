"""Recheck the source cut and deletion owner on each bounded erasure page."""

from contextlib import contextmanager
from datetime import timedelta
import json
import shutil
from types import SimpleNamespace

import pytest

from app.analytics import nlp_erasure, nlp_findings_store
from app.analytics.graph_analysis_facts import binary
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionLimitExceeded
from app.persistence.history import StreamKey
from app.persistence.retention import CreatorVaultRetention
from tests import test_history_v2 as history_fixture
from tests.continuous_analytics_fixture import ACCOUNT, advance
from tests.test_findings_erasure import resources
from tests.test_report_maintenance import (
    MESSAGES, _insert_message, _reader, authority_basis, drain, env, maintained, oracle,
)

pytestmark = pytest.mark.ci_tier("integration")


def state(x):
    with x.f.stores.database.read() as db:
        return dict(db.execute('SELECT * FROM nlp_erasure_state WHERE account_ref=?', (account_ref(ACCOUNT),)).fetchone())


def step(x, revision):
    owner = nlp_erasure.FindingsErasure(x.f.source, x.f.stores.projections, clock=lambda: x.f.clock.now)
    return owner.step(ACCOUNT, revision, account_wide=0)


@pytest.fixture
def processed(env):
    x = env(messages=MESSAGES[:4])
    drain(x)
    maintained(x, x.cut)
    return x, CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)


@pytest.mark.parametrize('case', ['alone', 'arrival', 'two', 'retired', 'incremental'])
def test_normal_erasure_clears_fence_only_after_all_deleted_rows_are_gone(processed, monkeypatch, case):
    x, retention = processed
    erasure, operations, service = resources(x.f, max_steps=2)
    monkeypatch.setattr(erasure, '_scan', lambda *_: pytest.fail('unexpected history scan'))
    deleted = {'a1', 'a3'} if case == 'two' else {'a1'}
    if case == 'retired':
        x.f.pipeline.project_account(ACCOUNT)
        prior = x.f.stores.database.active_generation(ACCOUNT).generation_id
    if case == 'incremental':
        with x.repository.database.transaction() as db:
            _insert_message(db, x.now, 5, *MESSAGES[4])
            advance(db)
        drain(x)
        maintained(x, x.cut)
        deleted = {'b1'}

    def rows():
        with x.f.stores.database.read() as db:
            return {table: [tuple(row) for row in db.execute('SELECT * FROM ' + table)]
                    for table in ('nlp_report_findings', 'nlp_report_sources', 'nlp_sources', 'nlp_jobs')}

    before = rows()
    with x.f.stores.database.read() as db:
        keys = {key for message, key in db.execute('SELECT message_id,source_ref FROM nlp_sources')
                if message in deleted}
    assert len(keys) == len(deleted)
    for message in sorted(deleted):
        target = retention.delete_message(ACCOUNT, message)
    if case == 'arrival':
        with x.repository.database.transaction() as db:
            _insert_message(db, x.now, 5, *MESSAGES[4])
            advance(db)
    if case == 'retired':
        x.f.pipeline.project_account(ACCOUNT)
        with x.f.stores.database.read() as db:
            assert not db.execute('SELECT 1 FROM projection_generations WHERE generation_id=?', (prior,)).fetchone()
            assert not db.execute('SELECT 1 FROM analysis_messages WHERE message_ref=?',
                                  (binary(next(iter(keys))),)).fetchone()
    assert ACCOUNT in operations.fenced_accounts()
    assert service.reconcile(ACCOUNT)
    assert ACCOUNT not in operations.fenced_accounts()
    assert json.loads(state(x)['receipt'])['target_revision'] == target
    after = rows()
    for table, records in before.items():
        removed = deleted if table.startswith('nlp_report') else keys
        assert {row[1] for row in records} >= removed
        assert sorted(after[table]) == sorted(row for row in records if row[1] not in removed)
    with x.f.stores.database.read() as db:
        assert tuple(db.execute('SELECT initialized, receipts FROM nlp_queue_positions').fetchone()) == (1, '[]')
    if case == 'arrival':
        with x.repository.database.read() as db:
            assert db.execute("SELECT count(*) FROM analytics_dirty_scopes WHERE scope_key='b1'").fetchone()[0] == 2


@pytest.fixture
def pending(env):
    x = env(messages=MESSAGES[:4])
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    maintained(x, x.cut)
    with x.f.stores.database.read() as db:
        rows = db.execute('SELECT message_id,source_ref FROM nlp_report_sources '
                          'WHERE contribution_id IS NULL ORDER BY message_id LIMIT 2').fetchall()
    return x, CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now), rows


def force_scan(monkeypatch):
    # These tests exercise the scan with a deleted message, which the owner otherwise erases by key.
    monkeypatch.setattr(nlp_erasure, '_has_source_rows', lambda *_: True)
    monkeypatch.setattr(nlp_erasure.FindingsErasure, '_erase_keys', lambda *_: None)


def reconcile_by_scan(x):
    _, operations, service = resources(x.f, max_steps=2)
    assert not service.reconcile(ACCOUNT)
    assert state(x)['identity'] and ACCOUNT in operations.fenced_accounts()
    for _ in range(12):
        if service.reconcile(ACCOUNT):
            break
    assert ACCOUNT not in operations.fenced_accounts()


def platform_delete(x, monkeypatch, other):
    history = x.f.repositories.history
    stream = StreamKey(ACCOUNT, history_fixture.INSTALLATION_ID, history_fixture.STREAM_ID)
    with x.repository.database.transaction() as db:
        history._ensure_stream(db, stream, x.now.isoformat())
        history._advance_checkpoint(db, stream, 0, x.now.isoformat())
    monkeypatch.setattr(history_fixture, 'ACCOUNT_ID', ACCOUNT)
    delta = history_fixture.delta(1, {'type': 'message.delete', 'message_id': other, 'chat_id': 'chat-a'})
    assert history.commit_delta(stream, delta).status == 'accepted'


def test_platform_deletion_beside_a_barrier_is_left_to_the_consumers(pending, tmp_path, monkeypatch):
    from app.analytics.nlp_report_read import ReportReadUnavailable

    x, retention, ((first, _), (other, key)) = pending
    publication, _ = _reader(x, tmp_path, monkeypatch)
    assert publication()
    platform_delete(x, monkeypatch, other)
    # Before any barrier exists, the read refuses the publication for the platform deletion alone.
    with pytest.raises(ReportReadUnavailable):
        publication()
    retention.delete_message(ACCOUNT, first)
    erasure, operations, service = resources(x.f, max_steps=2)
    monkeypatch.setattr(erasure, '_scan', lambda *_: pytest.fail('unexpected history scan'))
    assert service.reconcile(ACCOUNT)
    assert ACCOUNT not in operations.fenced_accounts()

    def remaining(message):
        with x.f.stores.database.read() as db:
            return [table for table in ('nlp_report_findings', 'nlp_report_sources', 'nlp_sources')
                    if db.execute(f'SELECT 1 FROM {table} WHERE message_id=?', (message,)).fetchone()]

    assert not remaining(first) and 'nlp_report_sources' in remaining(other)
    # The erasure left the platform deletion in place, and the read stays refused until the consumers apply it.
    with pytest.raises(ReportReadUnavailable):
        publication()
    drain(x)
    maintained(x, x.cut)
    assert not remaining(other) and publication()
    with x.f.stores.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_jobs WHERE source_ref=?', (key,)).fetchone()


@pytest.mark.parametrize('point', ['proof', 'finish', 'ack'])
@pytest.mark.parametrize('arrival', [False, True])
def test_canonical_changes_during_erasure(processed, monkeypatch, point, arrival):
    x, retention = processed
    erasure, operations, service = resources(x.f, max_steps=2)
    with x.f.stores.database.read() as db:
        key = db.execute("SELECT source_ref FROM nlp_sources WHERE message_id='a3'").fetchone()[0]
    target = retention.delete_message(ACCOUNT, 'a1')
    obj, attr = {'proof': (erasure, '_erase_keys'), 'finish': (erasure, '_finish'),
                 'ack': (operations, 'acknowledge')}[point]
    original = getattr(obj, attr)
    calls = []

    def interleave(*args, **kwargs):
        if point == 'proof':
            result = original(*args, **kwargs)
            assert result
        calls.append(point)
        if arrival:
            with x.repository.database.transaction() as db:
                _insert_message(db, x.now, 5, *MESSAGES[4])
                advance(db)
        else:
            platform_delete(x, monkeypatch, 'a3')
        assert operations.target(ACCOUNT) == (target, 0)
        return result if point == 'proof' else original(*args, **kwargs)

    with monkeypatch.context() as change:
        change.setattr(obj, attr, interleave)
        change.setattr(erasure, '_scan', lambda *_: pytest.fail('unexpected scan'))
        # Neither an arrival nor a platform deletion restarts the erasure of the barrier's message.
        assert service.reconcile(ACCOUNT)
    assert calls == [point]
    assert ACCOUNT not in operations.fenced_accounts()
    if arrival:
        with x.repository.database.read() as db:
            assert db.execute("SELECT count(*) FROM analytics_dirty_scopes WHERE scope_key='b1'").fetchone()[0] == 2
    else:
        with x.f.stores.database.read() as db:
            assert db.execute("SELECT 1 FROM nlp_report_sources WHERE message_id='a3'").fetchone()
        # The platform deletion goes with the consumers' next pass.
        drain(x)
        maintained(x, x.cut)
    with x.f.stores.database.read() as db:
        for table in ('nlp_report_findings', 'nlp_report_sources', 'nlp_sources'):
            assert bool(db.execute(f"SELECT 1 FROM {table} WHERE message_id='a3'").fetchone()) is arrival
        assert bool(db.execute('SELECT 1 FROM nlp_jobs WHERE source_ref=?', (key,)).fetchone()) is arrival


@pytest.mark.parametrize('platform', [False, True])
def test_restored_history_with_a_later_barrier_time_is_erased_again(processed, tmp_path, monkeypatch, platform):
    x, retention = processed
    canonical = x.repository.database.path
    assert not canonical.with_name(canonical.name + '-wal').exists()
    shutil.copyfile(canonical, tmp_path / canonical.name)
    if platform:
        platform_delete(x, monkeypatch, 'a3')
    target = retention.delete_message(ACCOUNT, 'a2' if platform else 'a3')
    for _ in range(16):
        foreign = step(x, target)
        if foreign:
            break
    assert foreign
    assert not canonical.with_name(canonical.name + '-wal').exists()
    shutil.copyfile(tmp_path / canonical.name, canonical)
    # The clock moves before the second history deletes, so its target barrier has another time. Two histories
    # whose target barriers have the same scope and time are not told apart.
    x.f.clock.now += timedelta(seconds=1)
    if platform:
        platform_delete(x, monkeypatch, 'a1')
    assert retention.delete_message(ACCOUNT, 'a2' if platform else 'a1') == target
    assert json.loads(state(x)['receipt']) == foreign
    _, operations, service = resources(x.f)
    assert not service.reconcile(ACCOUNT)
    assert ACCOUNT in operations.fenced_accounts() and state(x)['receipt'] is None
    assert service.reconcile(ACCOUNT)
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_findings WHERE message_id='a1'").fetchone()


def test_arrivals_through_receipt_replay_leave_the_proof_valid(processed, monkeypatch):
    x, retention = processed
    erasure, operations, service = resources(x.f)
    target = retention.delete_message(ACCOUNT, 'a1')
    monkeypatch.setattr(erasure, '_scan', lambda *_: pytest.fail('arrival restarted erasure'))
    assert erasure.step(ACCOUNT, target, account_wide=0) is None
    receipt = erasure.step(ACCOUNT, target, account_wide=0)
    assert receipt
    with x.repository.database.transaction() as db:
        db.execute('UPDATE analytics_change_limits SET max_dirty=3')
    for i in range(100):
        x.f.clock.now += timedelta(milliseconds=600)
        with x.repository.database.transaction() as db:
            chat, _, *rest = MESSAGES[4]
            _insert_message(db, x.f.clock.now, i, chat, f'arrival-{i}', *rest)
            advance(db)
    assert erasure.step(ACCOUNT, target, account_wide=0) == receipt
    assert service.reconcile(ACCOUNT)
    assert ACCOUNT not in operations.fenced_accounts()


def test_receipt_replay_requires_same_projection_store(processed):
    x, retention = processed
    target = retention.delete_message(ACCOUNT, 'a1')
    erasure, operations, service = resources(x.f)
    for _ in range(32):
        receipt = erasure.step(ACCOUNT, target, account_wide=0)
        if receipt:
            break
    assert receipt and ACCOUNT in operations.fenced_accounts()
    with x.f.stores.database.transaction() as db:
        db.execute('UPDATE projection_store_identity SET store_id=lower(hex(randomblob(16)))')
    assert not service.reconcile(ACCOUNT)
    assert ACCOUNT in operations.fenced_accounts()
    with x.f.stores.database.transaction() as db:
        db.execute('UPDATE projection_store_identity SET store_id=?', (receipt['store_identity'],))
    assert service.reconcile(ACCOUNT)


def test_retained_job_blocks_the_tracked_receipt(processed, monkeypatch):
    x, retention = processed
    erasure, operations, service = resources(x.f, max_steps=2)
    retention.delete_message(ACCOUNT, 'a1')
    write = erasure._write

    @contextmanager
    def refuse_job_delete(current):
        with write(current) as db:
            db.execute('CREATE TEMP TRIGGER retain_job BEFORE DELETE ON nlp_jobs BEGIN SELECT RAISE(IGNORE); END')
            yield db

    with monkeypatch.context() as fault:
        fault.setattr(erasure, '_write', refuse_job_delete)
        with pytest.raises(ValueError, match='nlp_erasure_retry'):
            service.reconcile(ACCOUNT)
    assert ACCOUNT in operations.fenced_accounts() and state(x)['receipt'] is None
    assert service.reconcile(ACCOUNT)


def test_account_erasure_sweeps_all_pages(processed, monkeypatch):
    x, retention = processed
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    erasure, operations, service = resources(x.f, max_steps=1)
    monkeypatch.setattr(erasure, '_erase_pages', lambda *_: pytest.fail('message shortcut'))
    target = retention.delete_all(ACCOUNT)
    assert not service.reconcile(ACCOUNT) and state(x)['phase'] == 'erase'
    assert not service.reconcile(ACCOUNT) and ACCOUNT in operations.fenced_accounts()
    for _ in range(64):
        if service.reconcile(ACCOUNT):
            break
    assert ACCOUNT not in operations.fenced_accounts()
    assert json.loads(state(x)['receipt'])['account_revision'] == target
    with x.f.stores.database.read() as db:
        assert not nlp_erasure._has_payload(db, account_ref(ACCOUNT))


@pytest.mark.parametrize('delays', [(1.9,), (2.5,), (0.05, 1.9), (0.05, 2.5)])
def test_scan_checkpoints_before_a_blocking_read(processed, monkeypatch, delays):
    x, retention = processed
    target = retention.delete_message(ACCOUNT, 'a3')
    force_scan(monkeypatch)
    assert step(x, target) is None and step(x, target) is None
    _, operations, service = resources(x.f, budget_seconds=2, max_steps=1)
    read = x.f.source.read_evidence_message
    elapsed = 0
    attempts = []
    budget = nlp_erasure.QuestionBudget
    clock = SimpleNamespace(monotonic=lambda: elapsed)

    def slow(account, location, limits, **kwargs):
        nonlocal elapsed
        if attempts:
            saved = json.loads(state(x)['cursor'])
            assert saved and saved[1] == attempts[-1]
        attempts.append(location.message_id)
        elapsed += delays[len(attempts) - 1]
        return read(account, location, limits, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(nlp_erasure, 'time', clock)
        fault.setattr(nlp_findings_store, 'time', clock)
        fault.setattr(nlp_erasure, 'QuestionBudget', lambda limits: budget(limits, monotonic=clock.monotonic))
        fault.setattr(service, 'monotonic', clock.monotonic)
        fault.setattr(x.f.source, 'read_evidence_message', slow)
        assert not service.reconcile(ACCOUNT)
    assert ACCOUNT in operations.fenced_accounts()
    saved = state(x)
    cursor = json.loads(saved['cursor'])
    assert saved['phase'] == 'scan' and 1 <= cursor[2] < nlp_erasure.PAGE_SIZE
    if delays[0] == 2.5:
        assert not cursor[1]
        assert saved['receipt'] and json.loads(saved['receipt'])['error_code'] == 'nlp_findings_deadline'
    else:
        assert cursor[1] == attempts[0]
    resumed = []

    def record(account, location, *args, **kwargs):
        resumed.append(location.message_id)
        return read(account, location, *args, **kwargs)

    monkeypatch.setattr(x.f.source, 'read_evidence_message', record)
    for _ in range(20):
        if service.reconcile(ACCOUNT):
            break
    assert ACCOUNT not in operations.fenced_accounts()
    assert resumed[0] == ('a1' if delays[0] == 2.5 else 'a2')
    assert 'error_code' not in json.loads(state(x)['receipt'])


@pytest.mark.parametrize('timeout', [False, True])
def test_slow_first_read_only_advances_verified_evidence(processed, monkeypatch, timeout):
    x, retention = processed
    target = retention.delete_message(ACCOUNT, 'a3')
    force_scan(monkeypatch)
    assert step(x, target) is None and step(x, target) is None
    owner, operations, _ = resources(x.f)
    elapsed = 0
    attempts = []
    read = x.f.source.read_evidence_message
    budget = nlp_erasure.QuestionBudget
    clock = SimpleNamespace(monotonic=lambda: elapsed)

    def slow(account, location, limits, **kwargs):
        nonlocal elapsed
        attempts.append(location.message_id)
        elapsed += 2.5 if timeout and len(attempts) == 1 else 1.6
        limits.check()
        return read(account, location, limits, **kwargs)

    monkeypatch.setattr(nlp_erasure, 'time', clock)
    monkeypatch.setattr(nlp_findings_store, 'time', clock)
    monkeypatch.setattr(nlp_erasure, 'QuestionBudget', lambda limits: budget(limits, monotonic=clock.monotonic))
    monkeypatch.setattr(x.f.source, 'read_evidence_message', slow)
    if timeout:
        assert owner.step(ACCOUNT, target, account_wide=0, deadline=2) is None
        cursor = json.loads(state(x)['cursor'])
        assert not cursor[1] and 0 < cursor[2] < nlp_erasure.PAGE_SIZE
    deadline = elapsed + 2
    assert owner.step(ACCOUNT, target, account_wide=0, deadline=deadline) is None
    cursor = json.loads(state(x)['cursor'])
    assert elapsed < deadline and cursor[1] == attempts[0] and cursor[2] == 1
    assert ACCOUNT in operations.fenced_accounts()


@pytest.mark.parametrize('interrupt', [False, True])
def test_slow_evidence_commits_a_prefix_and_shrinks_the_next_page(processed, monkeypatch, interrupt):
    x, retention = processed
    target = retention.delete_message(ACCOUNT, 'a3')
    force_scan(monkeypatch)
    assert step(x, target) is None and step(x, target) is None
    elapsed = 0
    limits = []
    page, read = x.f.source.nlp_location_page, x.f.source.read_evidence_message

    def record_limit(*args, limit):
        limits.append(limit)
        return page(*args, limit=limit)

    def slow(*args, **kwargs):
        nonlocal elapsed
        elapsed += 0.4
        if interrupt and len(limits) == 1 and elapsed >= 0.8:
            raise QuestionLimitExceeded()
        return read(*args, **kwargs)

    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(nlp_erasure, 'time', clock)
    monkeypatch.setattr(nlp_findings_store, 'time', clock)
    monkeypatch.setattr(x.f.source, 'read_evidence_message', slow)
    monkeypatch.setattr(x.f.source, 'nlp_location_page', record_limit)
    for _ in range(2):
        deadline = elapsed + 1
        before = state(x)['cursor']
        owner = nlp_erasure.FindingsErasure(x.f.source, x.f.stores.projections, clock=lambda: x.now)
        assert owner.step(ACCOUNT, target, account_wide=0, deadline=deadline) is None
        assert elapsed < deadline and before != state(x)['cursor']
    assert limits[1] < limits[0]
    for _ in range(10):
        if step(x, target):
            break
    assert state(x)['phase'] == 'complete'
    with x.f.stores.database.read() as db:
        for table in ('nlp_report_sources', 'nlp_sources'):
            assert {r[0] for r in db.execute('SELECT message_id FROM ' + table)} == {'a1', 'a2', 'a4'}


@pytest.fixture
def scan(env, monkeypatch):
    x = env(messages=MESSAGES[:4])
    drain(x)
    maintained(x, x.cut)
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    target = retention.delete_message(ACCOUNT, 'a3')
    force_scan(monkeypatch)
    assert step(x, target) is None
    assert step(x, target) is None
    assert state(x)['phase'] == 'scan' and state(x)['identity']
    return x, target, retention


def test_page_change_cannot_advance_a_stale_scan(scan, monkeypatch):
    x, target, retention = scan
    before = state(x)
    page = x.f.source.nlp_location_page

    def change(*args, **kwargs):
        rows = page(*args, **kwargs)
        retention.delete_message(ACCOUNT, 'a2')
        return rows

    monkeypatch.setattr(x.f.source, 'nlp_location_page', change)
    with pytest.raises(ValueError, match='nlp_erasure_source_changed'):
        step(x, target)
    assert state(x) == before


def test_late_page_cannot_supersede_a_newer_deletion(scan, monkeypatch):
    x, target, retention = scan
    page = x.f.source.nlp_location_page

    def supersede(*args, **kwargs):
        rows = page(*args, **kwargs)
        assert step(x, target + 1) is None
        return rows

    monkeypatch.setattr(x.f.source, 'nlp_location_page', supersede)
    with pytest.raises(ValueError, match='nlp_erasure_retry'):
        step(x, target)
    current = state(x)
    assert current['target_revision'] == target + 1 and current['cursor'] == '[]' and current['receipt'] is None


def test_expiry_restarts_a_partial_scan_and_preserves_surviving_support(scan):
    x, target, _ = scan
    assert step(x, target) is None
    before = state(x)
    assert before['cursor'] != '[]' and before['due_at']
    x.f.clock.now += timedelta(days=11)
    assert step(x, target) is None
    after = state(x)
    assert after['cursor'] == '[]' and after['scan_epoch'] == before['scan_epoch'] + 1
    for _ in range(32):
        if step(x, target):
            break
    else:
        pytest.fail('erasure retry did not finish')
    with x.f.stores.database.read() as db:
        for table in ('nlp_report_sources', 'nlp_sources'):
            assert {r[0] for r in db.execute('SELECT message_id FROM ' + table)} == {'a2', 'a4'}
        assert not db.execute("SELECT 1 FROM nlp_report_findings WHERE message_id IN ('a1','a3')").fetchone()
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('fault', [None, 'queue-revision', 'findings-revision', 'contribution-revision',
                                   'queue-store', 'report-pair', 'selection', 'receipts-false',
                                   'receipts-null', 'receipts-invalid', 'sweep-false', 'sweep-invalid'])
def test_message_erasure_by_key_ignores_the_consumers_state(env, monkeypatch, fault):
    x = env(messages=MESSAGES[:4])
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    maintained(x, x.cut)
    with x.f.stores.database.read() as db:
        reports = list(db.execute('SELECT message_id,contribution_id FROM nlp_report_sources ORDER BY message_id'))
    deleted = next(row[0] for row in reports if row[1] is None)
    expected = [tuple(row) for row in reports if row[0] != deleted]
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    target = retention.delete_message(ACCOUNT, deleted)
    owner = nlp_erasure.FindingsErasure(x.f.source, x.f.stores.projections, clock=lambda: x.f.clock.now)
    assert owner.step(ACCOUNT, target, account_wide=0, startup=True) is None
    if fault:
        mutations = {
            'queue-revision': "UPDATE nlp_queue_positions SET applied_revision=applied_revision-1",
            'findings-revision': "UPDATE nlp_report_state SET applied_change_revision=applied_change_revision-1",
            'contribution-revision': "UPDATE nlp_report_state SET applied_contribution_revision=applied_contribution_revision-1",
            'queue-store': "UPDATE nlp_queue_positions SET store_id='other'",
            'report-pair': "UPDATE nlp_report_state SET pair_incarnation='other'",
            'selection': "UPDATE nlp_report_state SET selection_version=selection_version+1",
            'receipts-false': "UPDATE nlp_queue_positions SET receipts='false'",
            'receipts-null': "UPDATE nlp_queue_positions SET receipts='null'",
            'receipts-invalid': "UPDATE nlp_queue_positions SET receipts='['",
            'sweep-false': "UPDATE nlp_queue_positions SET sweep='false'",
            'sweep-invalid': "UPDATE nlp_queue_positions SET sweep='['",
        }
        with x.f.stores.database.transaction() as db:
            db.execute(mutations[fault])
    old_scan = owner._scan
    scans = []

    def scan(account, state, deadline):
        scans.append(1)
        return old_scan(account, state, deadline)

    monkeypatch.setattr(owner, '_scan', scan)
    receipt = owner.step(ACCOUNT, target, account_wide=0, startup=True)
    assert not scans and receipt['target_revision'] == target, 'a consumer state sent the erasure to the scan'
    with x.f.stores.database.read() as db:
        assert [tuple(row) for row in db.execute(
            'SELECT message_id,contribution_id FROM nlp_report_sources ORDER BY message_id'
        )] == expected
        assert not db.execute('SELECT 1 FROM nlp_sources WHERE message_id=?', (deleted,)).fetchone()
        # A position that cannot be read is dropped, so discovery starts again.
        unreadable = bool(fault) and fault.startswith(('receipts', 'sweep'))
        assert bool(db.execute('SELECT 1 FROM nlp_queue_positions').fetchone()) is not unreadable


@pytest.mark.parametrize('action', ['expiry', 'message', 'conversation', 'participant'])
def test_retention_receipt_binds_the_target_barrier(processed, action):
    from app.analytics.nlp_report_maintenance import verify_tracking
    from app.persistence.deletion_operations import deletion_evidence

    x, retention = processed
    erasure, operations, _ = resources(x.f)
    database = x.repository.database

    def safety(db):
        return tuple(db.execute(
            "SELECT safety_revision,safety_identity FROM analytics_change_heads WHERE creator_account_id=?",
            (ACCOUNT,)).fetchone())

    with database.read() as db:
        previous_revision, previous_identity = safety(db)
        chat, participant = db.execute(
            "SELECT c.chat_id,c.platform_user_id FROM account_chats c JOIN account_messages m "
            "USING(creator_account_id,chat_id) WHERE m.creator_account_id=? AND m.message_id='a1'",
            (ACCOUNT,)).fetchone()
    if action == 'expiry':
        assert retention.enforce(ACCOUNT) == ['a1']
    elif action == 'message':
        retention.delete_message(ACCOUNT, 'a1')
    elif action == 'conversation':
        retention.delete_conversation(ACCOUNT, chat)
    else:
        retention.delete_participant(ACCOUNT, participant)

    target, wide = operations.target(ACCOUNT, pending_only=True)
    with database.transaction() as db:
        revision, identity = safety(db)
        assert revision > previous_revision
        assert len(identity) == 16 and identity != previous_identity
        assert not db.execute("SELECT 1 FROM account_messages WHERE message_id='a1'").fetchone()
        assert {r[0] for r in db.execute(
            "SELECT consumer FROM analytics_dirty_scopes WHERE creator_account_id=? AND change_flags&8",
            (ACCOUNT,))} == {'findings', 'queue'}
        verify_tracking(db, None)
        # A proof for the same target differs when the target barrier has another time. Equal times give equal proofs.
        evidence = deletion_evidence(db, ACCOUNT, target)
        db.execute("SAVEPOINT other_history")
        db.execute("UPDATE deletion_barriers SET deleted_at='2000-01-01T00:00:00+00:00' "
                   "WHERE creator_account_id=? AND deletion_revision=?", (ACCOUNT, target))
        stale_evidence = deletion_evidence(db, ACCOUNT, target)
        db.execute("ROLLBACK TO other_history")
        db.execute("RELEASE other_history")
        # A later change of the account leaves the proof valid.
        db.execute("SAVEPOINT later_change")
        db.execute("UPDATE analytics_change_heads SET safety_revision=safety_revision+1,safety_identity=randomblob(16) "
                   "WHERE creator_account_id=?", (ACCOUNT,))
        assert deletion_evidence(db, ACCOUNT, target) == evidence != stale_evidence
        db.execute("ROLLBACK TO later_change")
        db.execute("RELEASE later_change")

    for _ in range(16):
        receipt = erasure.step(ACCOUNT, target, account_wide=wide)
        if receipt is not None:
            break
    assert receipt and receipt['deletion_evidence'] == operations.evidence(ACCOUNT, target)
    stale = dict(receipt, deletion_evidence=stale_evidence)
    assert not operations.acknowledge(ACCOUNT, target, receipt['store_identity'], json.dumps(stale))
    assert operations.target(ACCOUNT, pending_only=True) == (target, wide)
    assert operations.acknowledge(ACCOUNT, target, receipt['store_identity'], json.dumps(receipt))
    assert operations.target(ACCOUNT, pending_only=True) is None


def test_expiry_receipt_waits_for_canonical_and_derived_removal(processed, monkeypatch):
    x, retention = processed
    erasure, operations, service = resources(x.f, max_steps=2)
    database = x.repository.database
    with database.transaction() as db:
        now = x.f.clock.now.isoformat()
        db.execute("INSERT INTO ingest_streams VALUES (?,'installation','stream',?)", (ACCOUNT, now))
        db.execute("INSERT INTO raw_ingest_events VALUES (?,'installation','stream','event',1,'passive',?,?,?,?)",
                   (ACCOUNT, now, 'fingerprint', json.dumps({'nested': [{'message_id': 'a1'}]}), now))
        assert db.execute("SELECT 1 FROM raw_ingest_events").fetchone()
    with x.f.stores.database.read() as db:
        source = db.execute("SELECT source_ref FROM nlp_sources WHERE message_id='a1'").fetchone()[0]
        assert db.execute("SELECT 1 FROM nlp_jobs WHERE source_ref=?", (source,)).fetchone()

    purge, acknowledge, write = retention._purge_scope, operations.acknowledge, erasure._write
    observed = []

    def during_purge(db, account, kind, key):
        assert (kind, key) == ('message', 'a1')
        assert db.execute("SELECT 1 FROM account_messages WHERE message_id=?", (key,)).fetchone()
        assert db.execute("SELECT 1 FROM deletion_barriers WHERE scope_key=?", (key,)).fetchone()
        # A separate reader cannot see the target in the middle of the canonical pass.
        assert operations.target(account, pending_only=True) is None
        service.reconcile(account)
        assert not observed
        observed.append('purging')
        purge(db, account, kind, key)

    def at_ack(*args):
        with database.read() as db:
            for table, field in (('account_messages', 'message_id'), ('archive_membership', 'message_id'),
                                 ('raw_event_references', 'scope_key')):
                assert not db.execute(f"SELECT 1 FROM {table} WHERE {field}='a1'").fetchone()
            assert not db.execute("SELECT 1 FROM raw_ingest_events WHERE event_id='event'").fetchone()
        with x.f.stores.database.read() as db:
            for table in ('nlp_report_findings', 'nlp_report_sources', 'nlp_sources'):
                assert not db.execute(f"SELECT 1 FROM {table} WHERE message_id='a1'").fetchone()
            assert not db.execute("SELECT 1 FROM nlp_jobs WHERE source_ref=?", (source,)).fetchone()
        observed.append('acknowledged')
        return acknowledge(*args)

    @contextmanager
    def retain_one_job(current):
        with write(current) as db:
            db.execute("CREATE TEMP TRIGGER keep_job BEFORE DELETE ON nlp_jobs BEGIN SELECT RAISE(IGNORE); END")
            yield db

    monkeypatch.setattr(operations, 'acknowledge', at_ack)
    monkeypatch.setattr(retention, '_purge_scope', during_purge)
    assert retention.enforce(ACCOUNT) == ['a1']
    with monkeypatch.context() as fault:
        fault.setattr(erasure, '_write', retain_one_job)
        with pytest.raises(ValueError, match='nlp_erasure_retry'):
            service.reconcile(ACCOUNT)
    assert observed == ['purging'] and state(x)['receipt'] is None
    assert operations.target(ACCOUNT, pending_only=True)
    assert service.reconcile(ACCOUNT)
    assert observed == ['purging', 'acknowledged']
    assert operations.target(ACCOUNT, pending_only=True) is None


def derived(x):
    with x.f.stores.database.read() as db:
        return {table: sorted(row[0] for row in db.execute(f'SELECT message_id FROM {table}'))
                for table in ('nlp_sources', 'nlp_report_sources')}


def acknowledge_elsewhere(operations, target):
    """Another analytics file finished the target, so the canonical store counts it as acknowledged."""
    receipt = dict(target_revision=target, store_identity='another-store', account_revision=0,
                   deletion_evidence=operations.evidence(ACCOUNT, target))
    assert operations.acknowledge(ACCOUNT, target, 'another-store', json.dumps(receipt))


def finish_and_follow(x, service, operations, deleted, *, same_history=True):
    """End the erasure, then run the consumers. The rows are those a scan of the present history leaves."""
    for _ in range(24):
        if service.reconcile(ACCOUNT):
            break
    assert ACCOUNT not in operations.fenced_accounts()
    live = sorted(row[1] for row in MESSAGES[:4] if row[1] not in deleted)
    assert not set(deleted) & {message for rows in derived(x).values() for message in rows}
    drain(x)
    report = maintained(x, x.cut)
    assert derived(x)['nlp_sources'] == live
    if same_history:
        assert report == oracle(x, x.cut)
        assert derived(x)['nlp_report_sources'] == live
    else:
        # The scan removes. A message that only the other history had erased comes back with its next change.
        assert set(derived(x)['nlp_report_sources']) <= set(live)


def test_restored_history_that_passed_the_recorded_target_is_scanned(processed, tmp_path):
    x, retention = processed
    canonical = x.repository.database.path
    assert not canonical.with_name(canonical.name + '-wal').exists()
    shutil.copyfile(canonical, tmp_path / canonical.name)
    _, operations, service = resources(x.f)
    recorded = retention.delete_message(ACCOUNT, 'a3')
    assert service.reconcile(ACCOUNT)
    assert not canonical.with_name(canonical.name + '-wal').exists()
    shutil.copyfile(tmp_path / canonical.name, canonical)
    # The older copy deletes another message at the recorded revision, and that deletion counts as acknowledged.
    x.f.clock.now += timedelta(seconds=1)
    assert retention.delete_message(ACCOUNT, 'a1') == recorded
    acknowledge_elsewhere(operations, recorded)
    assert retention.delete_message(ACCOUNT, 'a2') > recorded
    epoch = state(x)['scan_epoch']
    # The record's receipt is of another history, so its earlier part is not proven and the scan covers it.
    finish_and_follow(x, service, operations, {'a1', 'a2'}, same_history=False)
    assert state(x)['scan_epoch'] > epoch


@pytest.mark.parametrize('record', ['none', 'behind'])
def test_analytics_store_behind_the_acknowledged_revision_erases_the_barriers_between(processed, monkeypatch, record):
    x, retention = processed
    erasure, operations, service = resources(x.f)
    deleted = {'a1', 'a2'}
    if record == 'behind':
        retention.delete_message(ACCOUNT, 'a3')
        assert service.reconcile(ACCOUNT)
        deleted.add('a3')
    # A deletion that this analytics store never erased counts as acknowledged in the canonical store.
    acknowledge_elsewhere(operations, retention.delete_message(ACCOUNT, 'a1'))
    retention.delete_message(ACCOUNT, 'a2')
    if record == 'behind':
        # The store's own record proves the part before it, and the erasure by key starts there.
        monkeypatch.setattr(erasure, '_scan', lambda *_: pytest.fail('unexpected history scan'))
    finish_and_follow(x, service, operations, deleted)


def test_due_time_in_the_erase_phase_starts_the_scan_of_another_history_again(processed, tmp_path):
    x, retention = processed
    canonical = x.repository.database.path
    assert not canonical.with_name(canonical.name + '-wal').exists()
    shutil.copyfile(canonical, tmp_path / canonical.name)
    target = retention.delete_message(ACCOUNT, 'a3')
    while step(x, target) is None:
        pass
    assert not canonical.with_name(canonical.name + '-wal').exists()
    shutil.copyfile(tmp_path / canonical.name, canonical)
    x.f.clock.now += timedelta(seconds=1)
    assert retention.delete_message(ACCOUNT, 'a1') == target
    with pytest.raises(ValueError, match='nlp_erasure_source_changed'):
        step(x, target)
    for _ in range(24):
        assert step(x, target) is None
        if state(x)['phase'] == 'erase':
            break
    before = state(x)
    assert before['phase'] == 'erase' and before['due_at']
    # Every kept source passes its age limit before the sweep of stale rows.
    x.f.clock.now += timedelta(days=90)
    assert step(x, target) is None and step(x, target) is None
    after = state(x)
    assert after['phase'] == 'scan' and after['scan_epoch'] == before['scan_epoch'] + 1
    assert not after['cursor'].startswith('{')
    for _ in range(24):
        if step(x, target):
            break
    assert json.loads(state(x)['receipt'])['target_revision'] == target
    assert derived(x)['nlp_sources'] == []


def test_evidence_covers_every_barrier_at_the_target_revision(processed):
    from app.persistence.deletion_operations import deletion_evidence

    x, retention = processed
    retention.delete_message(ACCOUNT, 'a1')
    target = retention.delete_message(ACCOUNT, 'a2')
    with x.repository.database.transaction() as db:
        # A restore can merge a barrier at a revision that another barrier already has.
        db.execute("UPDATE deletion_barriers SET deletion_revision=? WHERE scope_key='a1'", (target,))
        evidence = deletion_evidence(db, ACCOUNT, target)
        for message in ('a1', 'a2'):
            db.execute('SAVEPOINT other_history')
            db.execute("UPDATE deletion_barriers SET deleted_at='2000-01-01T00:00:00+00:00' WHERE scope_key=?", (message,))
            assert deletion_evidence(db, ACCOUNT, target) != evidence
            db.execute('ROLLBACK TO other_history')
            db.execute('RELEASE other_history')
        assert deletion_evidence(db, ACCOUNT, target) == evidence
