"""Only the erasure owner issues a receipt for removed report payload."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from functools import partial
from itertools import count
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.analytics import nlp_erasure, nlp_findings_store
from app.analytics.nlp_erasure import FindingsErasure
from app.analytics.nlp_report_maintenance import ReportMaintenance
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionBudget
from app.persistence.deletion_operations import ManagedDeletionOperations
from app.services.derived_deletion import DerivedDeletionService
from app.services.retention_maintenance import RetentionMaintenance
from tests.continuous_analytics_fixture import ACCOUNT, advance, cleanup, make_fixture
from tests.test_knowledge_contributions import data
from tests.test_report_maintenance import (
    CHATS, MESSAGES, _insert_message, _message_update, authority_basis, dirty, drain, env, maintained, oracle,
)


pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]

TABLES = ('nlp_report_findings', 'nlp_report_sources', 'nlp_report_state')
REF = account_ref(ACCOUNT)


def counts(x):
    with x.f.stores.projections.database.read_snapshot() as db:
        return tuple(db.execute('SELECT count(*) FROM '+table+' WHERE account_ref=?', (REF,)).fetchone()[0]
                     for table in TABLES)


def owner(x):
    return FindingsErasure(x.f.source, x.f.stores.projections.database, clock=lambda: x.now)


def finish(x, *, whole):
    for _ in range(128):
        result = owner(x).step(ACCOUNT, 1, account_wide=int(whole))
        if result is not None:
            return result
    pytest.fail('erasure did not issue a receipt')


def test_report_only_payload_must_be_erased_before_a_receipt(env):
    x = env()
    drain(x)
    maintained(x, x.cut)
    assert all(counts(x))
    with x.f.stores.projections.database.transaction() as db:
        db.execute('DELETE FROM nlp_accounts WHERE account_ref=?', (REF,))
    assert owner(x).step(ACCOUNT, 1, account_wide=1) is None
    assert finish(x, whole=True)['account_revision'] == 1
    assert counts(x) == (0, 0, 0)
    with x.f.stores.projections.database.read_snapshot() as db:
        for table in ('nlp_subjects', 'nlp_subject_senders', 'nlp_report_findings'):
            assert db.execute(f'SELECT 1 FROM {table} WHERE account_ref=?', (REF,)).fetchone() is None
    assert owner(x).step(ACCOUNT, 1, account_wide=1)['account_revision'] == 1


@pytest.mark.parametrize('phase', ['active', 'finished'])
def test_report_apply_refuses_a_capture_across_erasure(env, monkeypatch, phase):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','b1',2,0)", (ACCOUNT,))
    pending = dirty(x)
    assert pending
    derive = x.maintenance._derive
    def interleave(*args):
        result = derive(*args)
        if phase == 'active':
            assert owner(x).step(ACCOUNT, 1, account_wide=0) is None
        else:
            finish(x, whole=False)
        return result
    monkeypatch.setattr(x.maintenance, '_derive', interleave)
    result = x.maintenance.run(ACCOUNT)
    assert result.outcome == 'refused'
    assert dirty(x) == pending


def test_scoped_erasure_removes_only_unmatched_report_bindings(env):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with x.repository.database.transaction() as db:
        _message_update('is_deleted', 1, 'b1')(db)
    with x.f.stores.projections.database.read_snapshot() as db:
        expected = [tuple(row) for row in db.execute(
            "SELECT * FROM nlp_report_sources WHERE account_ref=? AND message_id!='b1' ORDER BY message_id", (REF,))]
        literals = [tuple(row) for row in db.execute(
            "SELECT * FROM nlp_report_findings WHERE account_ref=? AND message_id!='b1' ORDER BY message_id,subject_id,span_start,span_end,category_id", (REF,))]
        assert literals
        assert db.execute("SELECT count(*) FROM nlp_report_findings WHERE account_ref=? AND message_id='b1'", (REF,)).fetchone()[0]
    assert finish(x, whole=False)
    with x.f.stores.projections.database.read_snapshot() as db:
        assert [tuple(row) for row in db.execute(
            'SELECT * FROM nlp_report_sources WHERE account_ref=? ORDER BY message_id', (REF,))] == expected
        assert db.execute("SELECT count(*) FROM nlp_report_findings WHERE account_ref=? AND message_id='b1'", (REF,)).fetchone()[0] == 0
        assert [tuple(row) for row in db.execute(
            'SELECT * FROM nlp_report_findings WHERE account_ref=? ORDER BY message_id,subject_id,span_start,span_end,category_id', (REF,))] == literals
        assert tuple(db.execute('SELECT phase,cursor FROM nlp_erasure_state WHERE account_ref=?',
                                (REF,)).fetchone()) == ('complete','[]')


def test_maintenance_observes_an_active_erasure_even_without_a_dirty_scope(env):
    x = env()
    drain(x)
    maintained(x, x.cut)
    assert not dirty(x)
    assert owner(x).step(ACCOUNT, 1, account_wide=0) is None
    outcome = x.maintenance.run(ACCOUNT)
    assert (outcome.outcome, outcome.reason) == ('refused', 'report_erasure_pending')


def test_apply_checks_the_exact_prior_publication(env, monkeypatch):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','b1',2,0)", (ACCOUNT,))
    pending = dirty(x)
    derive = x.maintenance._derive
    def interleave(*args):
        result = derive(*args)
        with x.f.stores.projections.database.transaction() as db:
            db.execute("UPDATE nlp_report_state SET publication_id='another-publication' WHERE account_ref=?", (REF,))
        return result
    monkeypatch.setattr(x.maintenance, '_derive', interleave)
    result = x.maintenance.run(ACCOUNT)
    assert (result.outcome, result.reason) == ('refused', 'report_state_changed')
    assert dirty(x) == pending


def test_interrupted_account_erasure_preserves_report_until_retry(env, monkeypatch):
    from app.analytics import nlp_erasure

    x = env()
    drain(x)
    maintained(x, x.cut)
    before = counts(x)
    for _ in range(128):
        assert owner(x).step(ACCOUNT, 1, account_wide=1) is None
        with x.f.stores.projections.database.read_snapshot() as db:
            if db.execute('SELECT phase FROM nlp_erasure_state WHERE account_ref=?', (REF,)).fetchone()[0] == 'erase':
                break
    else:
        pytest.fail('erase phase was not reached')
    remove = nlp_erasure._erase_account_report

    def interrupt(db, ref):
        assert not remove(db, ref)
        assert all(db.execute('SELECT 1 FROM ' + name + ' WHERE account_ref=?', (ref,)).fetchone() is None
                   for name in TABLES)
        raise RuntimeError('interrupted')
    with monkeypatch.context() as fault:
        fault.setattr(nlp_erasure, '_erase_account_report', interrupt)
        with pytest.raises(RuntimeError, match='interrupted'):
            owner(x).step(ACCOUNT, 1, account_wide=1)
    assert counts(x) == before
    receipt = finish(x, whole=True)
    assert counts(x) == (0, 0, 0)
    assert owner(x).step(ACCOUNT, 1, account_wide=1) == receipt


def test_committed_account_deletion_keeps_old_report_sources_erased(env):
    from app.persistence.retention import CreatorVaultRetention

    x = env()
    drain(x)
    maintained(x, x.cut)
    assert all(counts(x))
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.now)
    target = retention.delete_all(ACCOUNT)
    for _ in range(128):
        receipt = owner(x).step(ACCOUNT, target, account_wide=target)
        if receipt:
            break
    assert receipt and receipt['account_revision'] == target
    assert counts(x) == (0, 0, 0)
    maintained(x, x.cut)
    assert counts(x)[:2] == (0, 0)


def test_scoped_erasure_preserves_an_eligible_reimport(env):
    from datetime import timedelta
    from app.persistence.retention import CreatorVaultRetention
    from tests.test_report_maintenance import MESSAGES, oracle, report_rows

    x = env()
    drain(x)
    maintained(x, x.cut)
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    retention.delete_conversation(ACCOUNT, 'chat-a')
    retention.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='enable-import')
    x.f.clock.now += timedelta(seconds=1)
    retention.import_message(ACCOUNT, action_ref='reimport',
        conversation={'chat_id': 'chat-a', 'platform_user_id': 'fan-1'},
        message={'message_id': 'a1', 'chat_id': 'chat-a', 'sender_platform_user_id': 'fan-1',
                 'text': MESSAGES[0][3], 'sent_at': x.f.clock.now.isoformat(), 'direction': 'inbound'})
    cut = x.f.clock.now.timestamp()
    assert maintained(x, cut) == oracle(x, cut)
    rows = report_rows(x)
    assert {row[1]: row[7] for row in rows[0]}['a1'] == 'pending'
    assert finish(x, whole=False)
    assert report_rows(x) == rows


@pytest.mark.parametrize('table', TABLES)
def test_account_receipt_waits_for_each_report_table(env, table, monkeypatch):
    from app.analytics import nlp_erasure

    x = env()
    drain(x)
    maintained(x, x.cut)
    database = x.f.stores.projections.database
    def leave_one_table(db, ref):
        for name in TABLES:
            # The source FK cascades to occurrences. A retained finding needs its parent.
            if name != table and not (table == 'nlp_report_findings' and name == 'nlp_report_sources'):
                db.execute('DELETE FROM ' + name + ' WHERE account_ref=?', (ref,))
    with monkeypatch.context() as fault:
        fault.setattr(nlp_erasure, '_erase_account_report', leave_one_table)
        for _ in range(128):
            assert owner(x).step(ACCOUNT, 1, account_wide=1) is None
            with database.read_snapshot() as db:
                if db.execute("SELECT phase FROM nlp_erasure_state WHERE account_ref=?", (REF,)).fetchone()[0] == 'erase':
                    break
        for _ in range(3):
            assert owner(x).step(ACCOUNT, 1, account_wide=1) is None
        with database.transaction() as db:
            assert db.execute('SELECT 1 FROM ' + table + ' WHERE account_ref=?', (REF,)).fetchone()
            assert db.execute('SELECT receipt FROM nlp_erasure_state WHERE account_ref=?', (REF,)).fetchone()[0] is None
    assert finish(x, whole=True)
    assert counts(x) == (0, 0, 0)


def test_erasure_forgets_a_sweep_or_receipt_naming_the_removed_message(env):
    x = env()
    x.runner.reconcile(ACCOUNT, maximum=1)
    with x.f.stores.projections.database.read() as db:
        sweep = db.execute('SELECT sweep FROM nlp_queue_positions WHERE account_ref=?', (REF,)).fetchone()
        assert sweep and 'a1' in sweep[0]
    with x.repository.database.transaction() as db:
        _message_update('is_deleted', 1, 'a1')(db)
    assert finish(x, whole=False)
    with x.f.stores.projections.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_queue_positions WHERE account_ref=?', (REF,)).fetchone()
    assert x.runner.reconcile(ACCOUNT)
    with x.f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_sources WHERE message_id='a1'").fetchone()
        assert db.execute("SELECT 1 FROM nlp_sources WHERE message_id='a2'").fetchone()


def test_erasure_removes_the_rest_of_a_retired_multi_message_result(data):
    from uuid import uuid4
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from tests.test_nlp_recovery import prepare
    from app.persistence.retention import CreatorVaultRetention

    c, refs = prepare(data)
    f, repo, _, _, profile, _, _ = data
    c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    reports = ReportMaintenance(repo.database, f.stores.projections, clock=lambda: f.clock.now.timestamp())
    assert reports.run(ACCOUNT).findings == 4
    target = CreatorVaultRetention(repo.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    erasure = FindingsErasure(f.source, f.stores.projections.database, clock=lambda: f.clock.now)
    for _ in range(128):
        if erasure.step(ACCOUNT, target, account_wide=0):
            break
    else:
        pytest.fail('erasure did not issue a receipt')
    with f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_findings").fetchone()
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()


@pytest.fixture(params=['first', 'unfinished'])
def projection(request):
    """The inbox projection applies the deletion before the erasure, or misses its time limit."""
    return request.param


def erasure_service(f, projection='first'):
    """The runtime's order and step limit. It counts the erasure's steps and history reads, not its SQL work."""
    erasure = FindingsErasure(f.source, f.stores.projections.database, clock=lambda: f.clock.now)
    operations = ManagedDeletionOperations(f.repositories.database)
    work = dict(steps=0, pages=0, messages=0)

    def counted(name, call):
        def wrapper(*args, **kwargs):
            work[name] += 1
            return call(*args, **kwargs)
        return wrapper

    f.source.nlp_location_page = counted('pages', f.source.nlp_location_page)
    f.source.read_erasure_message = counted('messages', f.source.read_erasure_message)

    async def bridge(account):
        if projection == 'unfinished':
            raise asyncio.TimeoutError
        return f.repositories.projection.catch_up(account)

    f.repositories.projection.catch_up(ACCOUNT)
    # The step limit is the runtime's. The time limit is wider, so a loaded host does not end a pass early.
    service = DerivedDeletionService(operations, project_committed=bridge,
                                     reconcile_findings=counted('steps', erasure.step), budget_seconds=30)
    return operations, service, work


def erase(operations, service):
    """One pass of the deletion worker. True when it released the account."""
    asyncio.run(service.finish(ACCOUNT, background=True))
    return ACCOUNT not in operations.fenced_accounts()


def sweep(f):
    return RetentionMaintenance(f.repositories.database, clock=lambda: f.clock.now).run_once().expired_message_count


def expire_oldest(f):
    # The oldest messages in the report fixtures are 80 days old.
    f.clock.now += timedelta(days=10)
    return sweep(f)


def rows(f, table):
    with f.stores.projections.database.read() as db:
        return db.execute(f'SELECT count(*) FROM {table} WHERE account_ref=?', (REF,)).fetchone()[0]


def expire_one_per_sweep(tmp_path, schema, chats, projection):
    f = make_fixture(tmp_path / str(chats), conversations=chats, messages=20, schema=schema)
    try:
        # Every SQLite runtime keeps a report state row, with or without an enrolled analysis.
        report = ReportMaintenance(f.repositories.database, f.stores.projections,
                                   clock=lambda: f.clock.now.timestamp())
        assert report.run(ACCOUNT).outcome == 'applied'
        assert rows(f, 'nlp_report_state') == 1 and not rows(f, 'nlp_accounts')
        operations, service, work = erasure_service(f, projection)
        # The oldest message is eight days old and the next is a minute younger.
        f.clock.now += timedelta(days=82, seconds=30)
        released = []
        for _ in range(3):
            assert sweep(f) == 1
            # The pending deletion is durable. A new process reads the same fence.
            assert ACCOUNT in ManagedDeletionOperations(f.repositories.database).fenced_accounts()
            released.append(erase(operations, service))
            f.clock.now += timedelta(minutes=1)
        return released, work
    finally:
        cleanup(f)


def test_expiry_reads_no_history_whatever_its_size(tmp_path, analytics_schema, projection):
    small = expire_one_per_sweep(tmp_path, analytics_schema, 4, projection)
    large = expire_one_per_sweep(tmp_path, analytics_schema, 60, projection)
    assert small == large == ([True] * 3, dict(steps=3, pages=0, messages=0))


def test_enrolled_account_without_queued_sources_finishes_in_one_step(env, projection):
    x = env(messages=MESSAGES[:4])
    f = x.f
    assert rows(f, 'nlp_accounts') == 1 and not rows(f, 'nlp_sources')
    with f.stores.projections.database.read() as db:
        before = tuple(db.execute('SELECT admission_epoch,queue_epoch FROM nlp_accounts').fetchone())
    operations, service, work = erasure_service(f, projection)
    assert expire_oldest(f) == 1
    assert erase(operations, service)
    assert work == dict(steps=1, pages=0, messages=0)
    with f.stores.projections.database.read() as db:
        after = db.execute('SELECT admission_epoch,queue_epoch,scan_complete FROM nlp_accounts').fetchone()
        assert not db.execute('SELECT 1 FROM nlp_queue_positions').fetchone()
    # Work admitted before the expiry cannot complete after it.
    assert tuple(after) == (before[0] + 1, before[1] + 1, 0)
    drain(x)
    maintained(x, x.cut)
    with f.stores.projections.database.read() as db:
        assert {row[0] for row in db.execute('SELECT message_id FROM nlp_sources')} == {'a2', 'a3', 'a4'}


@asynccontextmanager
async def _deletion_worker(monkeypatch, tmp_path, erase=None, places=dict.fromkeys, *, hold_rest=False, swept=True):
    """The runtime's sweep and deletion workers over a store whose one message expires in the first sweep.

    No wait runs on real time. The sweep starts when the deletion worker has ended its startup passes and waits.
    A rest of the deletion worker ends at once, and its full pause ends only with a signal. The 30 s limits only end
    a run that hangs.
    """
    from app import bootstrap
    from app.analytics import runtime
    from app.persistence.factory import open_canonical_history
    from app.services import retention_maintenance

    database = open_canonical_history(tmp_path / 'canonical.sqlite3').database
    database.track_deletion_fences(frozenset())
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    with database.transaction() as db:
        db.execute('INSERT INTO account_heads(creator_account_id,updated_at) VALUES (?,?)', (ACCOUNT, stamp))
        db.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,display_name,
            content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
            VALUES (?,'chat','full','fan',NULL,'chat-hash',1,1,0,?)""", (ACCOUNT, stamp))
        db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,text,
            sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
            VALUES (?,'old','chat','fan','synthetic',?,'inbound','message-hash',1,1,0,?)""",
            (ACCOUNT, (now - timedelta(days=91)).isoformat(), stamp))
    operations = ManagedDeletionOperations(database)

    async def project(account_id):
        pass

    def receipt(account_id, revision, **kwargs):
        return dict(account_ref=account_ref(account_id), target_revision=revision, account_revision=0,
                    deletion_evidence=operations.evidence(account_id, revision), store_identity='synthetic-store')

    monkeypatch.setattr(bootstrap, 'transport_manager', SimpleNamespace(
        canonical_database=database, project_committed_state=project))
    monkeypatch.setattr(runtime, 'reconcile_findings_erasure',
                        receipt if erase is None else lambda *args, **kwargs: erase(receipt, *args, **kwargs))
    # Opening an unrelated projection store would signal this worker too.
    rebuild = Mock()
    monkeypatch.setattr(runtime, 'findings_erasure_places', places)
    monkeypatch.setattr(runtime, 'request_report_maintenance', rebuild)
    monkeypatch.setattr(runtime, 'invalidate_question_sources', lambda account: None)
    # The sweep waits for the inbox, so without one that has failed it never comes.
    monkeypatch.setattr(bootstrap.bridge_store, 'value', None)
    monkeypatch.setattr(bootstrap.bridge_store, 'failed', swept)
    waits, ended, changed, sweeps = [], [], asyncio.Event(), []

    async def sweep_interval(delay, *args):
        if asyncio.current_task().get_name() != 'retention-maintenance' or delay not in (0, 60):
            return await asyncio.sleep(delay, *args)
        sweeps.append(delay)
        # The first sweep follows the deletion worker's first wait. No later one comes.
        while len(sweeps) > 1 or not waits:
            changed.clear()
            await changed.wait()

    @asynccontextmanager
    async def controlled(timeout):
        waits.append(timeout)
        changed.set()
        if timeout < 60 and not hold_rest:
            ended.append('rest')
            raise asyncio.TimeoutError
        try:
            async with asyncio.timeout(30):
                yield
        except asyncio.TimeoutError:
            ended.append('time')
            raise
        ended.append('signal')

    monkeypatch.setattr(retention_maintenance, 'asyncio', SimpleNamespace(
        **vars(asyncio) | {'sleep': sweep_interval, 'timeout': controlled}))

    def acknowledged():
        with database.read() as db:
            return db.execute('SELECT 1 FROM derived_deletion_work WHERE creator_account_id=? '
                              'AND target_revision=1 AND completed_revision=1', (ACCOUNT,)).fetchone()

    async def waiting(number):
        """Return when the deletion worker has begun that many waits."""
        while len(waits) < number:
            changed.clear()
            await asyncio.wait_for(changed.wait(), 30)

    stopped = asyncio.Event()
    await retention_maintenance.start_default_retention_maintenance(startup_cancel=stopped.is_set)
    try:
        yield SimpleNamespace(acknowledged=acknowledged, waiting=waiting, waits=waits, ended=ended,
                              operations=operations, rebuild=rebuild)
    finally:
        stopped.set()
        assert await retention_maintenance.shutdown_default_retention_maintenance()


@pytest.mark.asyncio
async def test_sweep_that_expires_a_message_starts_the_erasure_at_once(monkeypatch, tmp_path):
    async with _deletion_worker(monkeypatch, tmp_path) as worker:
        await worker.waiting(1)
        # The startup passes are over and found nothing to erase.
        assert not worker.acknowledged()
        await worker.waiting(2)
        # The sweep's signal ended the full pause, and the pass after it released the account.
        assert worker.ended[0] == 'signal' and worker.waits[0] == 60 and worker.acknowledged()


def _scan_of(steps):
    """An erasure that needs the given number of steps and stores its place after each."""
    scan = SimpleNamespace(steps=0)

    def erase(receipt, account_id, revision, **kwargs):
        scan.steps += 1
        return receipt(account_id, revision) if scan.steps >= steps else None

    def places(accounts):
        return {account: (1, 1, 0, 1, 0, f'{scan.steps:06d}') for account in accounts}

    return scan, erase, places


@pytest.mark.asyncio
async def test_scan_over_several_passes_goes_on_without_the_full_pause(monkeypatch, tmp_path):
    # A pass has 16 steps, so the scan takes three.
    scan, erase, places = _scan_of(40)
    async with _deletion_worker(monkeypatch, tmp_path, erase, places) as worker:
        await worker.waiting(5)
        assert worker.acknowledged()
        waits = worker.waits
    # The sweep's signal ends the first pause. Each pass that moved forward is followed by a rest.
    assert scan.steps == 40 and waits[0] == waits[-1] == 60 and len(waits) == 5
    assert all(.25 <= rest < 60 for rest in waits[1:-1])


@pytest.mark.asyncio
async def test_removal_without_a_request_that_cleans_up_is_erased_at_once(monkeypatch, tmp_path):
    from app.persistence.retention import CreatorVaultRetention

    at = 0

    def erase(receipt, account_id, revision, **kwargs):
        nonlocal at
        at += 1
        if at < 3:
            raise ValueError('nlp_findings_deadline')
        return receipt(account_id, revision)

    def places(accounts):
        return {account: (1, 1, 0, 1, 0, f'{at:06d}') for account in accounts}

    async with _deletion_worker(monkeypatch, tmp_path, erase, places, swept=False) as worker:
        await worker.waiting(1)
        CreatorVaultRetention(worker.operations.database).delete_message(ACCOUNT, 'another')
        await worker.waiting(5)
        # The transaction ended the full pause. Two passes ran out of time and the third was the last, each with a rest.
        assert at == 3 and not worker.operations.fenced_accounts()
        worker.rebuild.assert_called_once_with(ACCOUNT, loop=asyncio.get_running_loop())
        assert worker.ended == ['signal'] + ['rest'] * 3 and [wait == 60 for wait in worker.waits] == [True] + [False] * 3 + [True]


@pytest.mark.asyncio
async def test_refused_acknowledgement_does_not_wake_the_worker_again(monkeypatch, tmp_path):
    def erase(receipt, account_id, revision, **kwargs):
        return receipt(account_id, revision) | dict(deletion_evidence='another history')

    async with _deletion_worker(monkeypatch, tmp_path, erase) as worker:
        await worker.waiting(2)
        # A signal of the pass itself would have ended this pause before it began.
        assert worker.ended == ['signal'] and worker.waits == [60, 60] and not worker.acknowledged()


@pytest.mark.parametrize('last_pass', ['raises', 'leaves work', 'ends before a removal'])
@pytest.mark.asyncio
async def test_work_that_the_startup_passes_missed_goes_on_at_once(monkeypatch, tmp_path, last_pass):
    from app.persistence.retention import CreatorVaultRetention
    from app.services.derived_deletion import DerivedDeletionService
    from app.services.retention_maintenance import STARTUP_DELETION_PASSES

    run_pending, passes = DerivedDeletionService.run_pending, []

    async def observed(service, *, startup_cancel=None):
        passes.append(startup_cancel is not None)
        if len(passes) != STARTUP_DELETION_PASSES:
            return await run_pending(service, startup_cancel=startup_cancel)
        finished = await run_pending(service, startup_cancel=startup_cancel)
        CreatorVaultRetention(service.operations.database).delete_message(ACCOUNT, 'another')
        if last_pass == 'raises':
            raise RuntimeError('synthetic')
        return finished and last_pass != 'leaves work'

    monkeypatch.setattr(DerivedDeletionService, 'run_pending', observed)
    async with _deletion_worker(monkeypatch, tmp_path, swept=False) as worker:
        await worker.waiting(2)
        assert not worker.operations.fenced_accounts() and passes[:STARTUP_DELETION_PASSES + 1] == [
            True] * STARTUP_DELETION_PASSES + [False]
        # Without a signal, only work that is known to be left makes the pause short.
        assert worker.ended[0] == ('signal' if last_pass == 'ends before a removal' else 'rest')


@pytest.mark.parametrize('place', ['unchanged', 'started again', 'not readable after the pass'])
@pytest.mark.asyncio
async def test_pass_that_did_not_move_forward_waits_the_full_pause(monkeypatch, tmp_path, place):
    scan, erase, _ = _scan_of(10 ** 9)

    def places(accounts):
        if place == 'not readable after the pass' and scan.steps:
            raise RuntimeError('store unavailable')
        # A scan that starts again has another epoch and another place in every pass.
        epoch, at = (1, '') if place == 'unchanged' else (scan.steps, f'{scan.steps:06d}')
        return {account: (epoch, 1, 0, 1, 0, at) for account in accounts}

    async with _deletion_worker(monkeypatch, tmp_path, erase, places) as worker:
        await worker.waiting(2)
        assert not worker.acknowledged()
        assert scan.steps == 16 and worker.waits == [60, 60]
        worker.rebuild.assert_not_called()


@pytest.mark.asyncio
async def test_closing_during_the_rest_ends_the_worker(monkeypatch, tmp_path):
    scan, erase, places = _scan_of(40)
    async with _deletion_worker(monkeypatch, tmp_path, erase, places, hold_rest=True) as worker:
        await worker.waiting(2)
        # The worker rests after its first pass. Leaving the block closes it and checks that it ended.
        assert worker.waits[1] < 60 and scan.steps == 16 and not worker.acknowledged()


@pytest.mark.asyncio
async def test_closing_as_an_erasure_signal_arrives_ends_the_worker(monkeypatch, tmp_path):
    from app.core.readiness import erasure_due

    delivered = asyncio.Event()
    async with _deletion_worker(monkeypatch, tmp_path, swept=False) as worker:
        await worker.waiting(1)
        # Close in the same turn that the signal wakes the worker.
        with erasure_due.listen(delivered.set):
            erasure_due.tell()
            async with asyncio.timeout(30):
                await delivered.wait()
    assert worker.waits == [60]


@pytest.mark.asyncio
async def test_closing_waits_for_a_read_of_the_places(monkeypatch, tmp_path):
    from threading import Event
    from app.services import retention_maintenance

    reading, release = Event(), Event()

    def places(accounts):
        reading.set()
        assert release.wait(30)
        return dict.fromkeys(accounts)

    async with _deletion_worker(monkeypatch, tmp_path, places=places):
        assert await asyncio.to_thread(reading.wait, 30)
        try:
            # The read is still open in its thread, so the stop does not report the worker as ended.
            assert not await retention_maintenance.shutdown_default_retention_maintenance(timeout=.05)
        finally:
            release.set()


def _collapse_scopes(x):
    with x.repository.database.transaction() as db:
        db.execute('UPDATE analytics_change_limits SET max_dirty=1')
        for index in (4, 6):
            _insert_message(db, x.now, index, *MESSAGES[index])
            advance(db)
    with x.repository.database.read() as db:
        assert {row[0] for row in db.execute(
            "SELECT consumer FROM analytics_dirty_scopes WHERE creator_account_id=? AND scope_kind='account'",
            (ACCOUNT,))} == {'findings', 'queue'}


def _pause(x):
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db, x.enrollment.enrollment_id, 'paused', policy=x.policy)
    maintained(x, x.cut)


def _remove_selection(x):
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO findings_selections SELECT 'other-installation',?,max(selection_version)+1,"
                   "'removed',NULL,NULL,NULL,NULL FROM findings_selections WHERE creator_account_id=?", (ACCOUNT, ACCOUNT))


# What the consumers have done when the erasure runs: before the expiry, then between the expiry and the erasure.
CONSUMER_STATES = {
    'caught-up': (None, ()),
    'processing': (None, ()),
    'queue-first': (None, ('queue',)),
    'report-first': (None, ('report',)),
    'both-first': (None, ('queue', 'report')),
    'account-scope-pending': (_collapse_scopes, ()),
    'paused': (_pause, ()),
    'selection-removed': (_remove_selection, ()),
}


@pytest.mark.parametrize('case', CONSUMER_STATES)
def test_expired_message_is_erased_by_key_in_every_consumer_state(env, case, projection):
    before, first = CONSUMER_STATES[case]
    x = env(messages=MESSAGES[:4])
    f = x.f
    if case == 'processing':
        assert x.runner.process_batch(ACCOUNT, maximum=1)
    else:
        drain(x)
    maintained(x, x.cut)
    if before:
        before(x)
    with f.stores.projections.database.read() as db:
        key = db.execute("SELECT source_ref FROM nlp_sources WHERE message_id='a1'").fetchone()[0]
        assert db.execute("SELECT 1 FROM nlp_report_sources WHERE message_id='a1'").fetchone()
        kept = {table: db.execute(f"SELECT count(*) FROM {table} WHERE message_id!='a1'").fetchone()[0]
                for table in ('nlp_sources', 'nlp_report_sources', 'nlp_report_findings')}
    operations, service, work = erasure_service(f, projection)
    assert expire_oldest(f) == 1
    for consumer in first:
        if consumer == 'queue':
            x.runner.reconcile(ACCOUNT)
        else:
            x.maintenance.run(ACCOUNT)
    assert erase(operations, service)
    # One step records the erasure and fences admitted work, the next erases. Neither reads the history.
    assert work == dict(steps=2, pages=0, messages=0)
    with f.stores.projections.database.read() as db:
        for table in ('nlp_sources', 'nlp_report_sources', 'nlp_report_findings'):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE message_id='a1'").fetchone()
            if not first:
                assert db.execute(f"SELECT count(*) FROM {table} WHERE message_id!='a1'").fetchone()[0] == kept[table]
        assert not db.execute('SELECT 1 FROM nlp_jobs WHERE source_ref=?', (key,)).fetchone()
    if case != 'selection-removed':
        drain(x)
    assert maintained(x, x.cut) == oracle(x, x.cut)


def test_erasure_by_key_leaves_discovery_in_its_place(env, projection):
    import json

    x = env()
    f = x.f
    x.runner.reconcile(ACCOUNT, maximum=1)

    def position():
        with f.stores.projections.database.read() as db:
            row = db.execute('SELECT sweep,receipts FROM nlp_queue_positions WHERE account_ref=?', (REF,)).fetchone()
            epoch = db.execute('SELECT progress_epoch FROM nlp_accounts WHERE account_ref=?', (REF,)).fetchone()[0]
            return row and (json.loads(row[0]), row[1]), epoch

    (started, _), epoch = position()
    assert started[3] == 'a1'
    operations, service, work = erasure_service(f, projection)
    assert expire_oldest(f) == 1
    assert erase(operations, service)
    assert work == dict(steps=2, pages=0, messages=0)
    (moved, receipts), _ = position()
    # The same discovery goes on, from a place that no longer names the message.
    assert moved == [*started[:3], '', *started[4:]] and 'a1' not in receipts
    drain(x)
    assert maintained(x, x.cut) == oracle(x, x.cut)
    assert position()[1] == epoch
    with f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_sources WHERE message_id='a1'").fetchone()
        assert db.execute("SELECT 1 FROM nlp_sources WHERE message_id='a3'").fetchone()


def test_later_deletions_follow_a_running_scan_without_restarting_it(env, monkeypatch, projection):
    from app.persistence.retention import CreatorVaultRetention

    x = env()
    f = x.f
    drain(x)
    maintained(x, x.cut)
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: f.clock.now)
    operations, service, work = erasure_service(f, projection)
    service.max_steps = 1
    # A deleted conversation needs the scan, which walks the messages in the order of their identifiers.
    retention.delete_conversation(ACCOUNT, 'chat-e')
    places, scans = {}, set()
    for _ in range(96):
        if erase(operations, service):
            break
        with f.stores.projections.database.read() as db:
            cursor, epoch = db.execute('SELECT cursor,scan_epoch FROM nlp_erasure_state').fetchone()
        place = json.loads(cursor)[1:2]
        if place:
            scans.add(epoch)
            for message in ('d1', 'a2', 'b1'):
                # Each is deleted once, ahead of the scan's place or behind it.
                if message not in places and (place[0] > message) is (message == 'a2'):
                    places[message] = place[0]
                    retention.delete_message(ACCOUNT, message)
                    break
    assert ACCOUNT not in operations.fenced_accounts()
    assert places['a2'] > 'a2' and places['d1'] < 'd1' and places['b1'] < 'b1'
    assert len(scans) == 1 and work['pages'] <= len(MESSAGES) + 4
    with f.stores.projections.database.read() as db:
        for table in ('nlp_sources', 'nlp_report_sources', 'nlp_report_findings'):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE message_id IN ('e1','a2','d1','b1')").fetchone()
        assert db.execute("SELECT 1 FROM nlp_report_sources WHERE message_id='c1'").fetchone()
    drain(x)
    assert maintained(x, x.cut) == oracle(x, x.cut)


def _shared_result(data):
    """A published result that two messages share, as a recovery selection reads it."""
    from uuid import uuid4
    from tests.test_nlp_recovery import prepare

    c, refs = prepare(data)
    f, repo, _, _, profile, _, _ = data
    c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    reports = ReportMaintenance(repo.database, f.stores.projections, clock=lambda: f.clock.now.timestamp())
    assert reports.run(ACCOUNT).findings == 4
    with f.stores.projections.database.read() as db:
        assert db.execute("SELECT count(DISTINCT message_id),count(DISTINCT contribution_id) FROM nlp_report_sources "
                          "WHERE status='record'").fetchone()[:] == (2, 1)
    return f, repo


def _erase_shared_result(f, repo, projection):
    from app.persistence.retention import CreatorVaultRetention

    operations, service, work = erasure_service(f, projection)
    CreatorVaultRetention(repo.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    # The stored result is not bound to one message, so the scan visits its other member.
    _finish_erasure(operations, service, 4)
    with f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_findings").fetchone()
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()


def test_shared_result_is_erased_with_its_other_members(data, projection):
    _erase_shared_result(*_shared_result(data), projection)


def test_shared_result_is_erased_after_the_selection_changed(data):
    from app.analytics.nlp_report_maintenance import effective_selection

    f, repo = _shared_result(data)
    # The account selects an enrollment and the report has not followed it when the message goes.
    with repo.database.transaction() as db:
        db.execute("INSERT INTO text_analysis_enrollments VALUES('later','installation','later',?,'principal',"
                   "x'7b7d',?,x'7b7d','enabled',0)", (ACCOUNT, '0' * 64))
        db.execute("UPDATE findings_selections SET selection_version=selection_version+1,enrollment_id='later',"
                   "recovery_intent=NULL,selection_binding=NULL")
        assert effective_selection(db, ACCOUNT, None)[0][2] == 'later'
    _erase_shared_result(f, repo, 'first')


def _second_result(data, monkeypatch, tmp_path):
    """Two more messages with a result of their own, sealed like the first."""
    from tests import test_knowledge_contributions as contributions
    from tests.continuous_analytics_fixture import insert_message
    from tests.test_nlp_recovery import _positive

    f, repo, _, _, profile, _, policy = data
    with f.repositories.database.transaction() as db:
        for index in (2, 3):
            insert_message(db, 'chat-0', f'm-0-{index}', f.clock.now - timedelta(days=8) + timedelta(minutes=index), index)
        advance(db)
    read = contributions.read_transaction_evidence

    def others(db, account, location, budget, *, now):
        return read(db, account, dict(location, message_id=f"m-0-{int(location['message_id'][-1]) + 2}"), budget, now=now)

    with monkeypatch.context() as shifted:
        shifted.setattr(contributions, 'read_transaction_evidence', others)
        second = next(contributions.make_data(tmp_path, fixture=f))
    second[5][:] = [_positive(profile, raw) for raw in second[5]]
    _, manifest = contributions.seal((f, repo, *second[2:6], policy))
    return second[2].contribution_id, contributions.record_digest(manifest)


def test_shared_result_behind_a_half_applied_report_is_erased_with_its_other_member(data, monkeypatch, tmp_path):
    from uuid import uuid4
    from app.persistence.retention import CreatorVaultRetention
    from tests.test_nlp_recovery import prepare

    # Two results of two messages each, so that the report stays available when one of them is retired.
    c, refs = prepare(data)
    f, repo, _, _, profile, _, _ = data
    c.begin(ACCOUNT, profile, (*refs, _second_result(data, monkeypatch, tmp_path)), intent=str(uuid4()))
    reports = ReportMaintenance(repo.database, f.stores.projections, clock=lambda: f.clock.now.timestamp())
    assert reports.run(ACCOUNT).findings == 8
    operations, service, work = erasure_service(f)
    CreatorVaultRetention(repo.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    # A later change of the other member puts its scope behind the deleted member's.
    with repo.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','m-0-1',2,0)", (ACCOUNT,))
    # The report maintenance applies one page, which holds only the deleted member.
    paged = ReportMaintenance(repo.database, f.stores.projections, clock=lambda: f.clock.now.timestamp(),
                              page=1)
    assert paged.run(ACCOUNT).more
    with f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE message_id='m-0-0'").fetchone()
        assert db.execute("SELECT 1 FROM nlp_report_sources WHERE message_id='m-0-1' AND status='record'").fetchone()
        assert tuple(db.execute('SELECT enrollment_id,complete FROM nlp_report_state').fetchone()) == (None, 0)
    # The deleted member's row no longer names the result, and the other member still holds it.
    _finish_erasure(operations, service, 6)
    with f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_findings WHERE message_id IN ('m-0-0','m-0-1')").fetchone()
        assert sorted(row[0] for row in db.execute(
            "SELECT message_id FROM nlp_report_sources WHERE status='record'")) == ['m-0-2', 'm-0-3']
    assert work['pages']


def _scan_in_progress(env, monkeypatch, projection='first'):
    """A deleted conversation, with the scan stopped after its first page."""
    from app.persistence.retention import CreatorVaultRetention

    x = env()
    drain(x)
    maintained(x, x.cut)
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    operations, service, work = erasure_service(x.f, projection)
    service.max_steps = 1
    retention.delete_conversation(ACCOUNT, 'chat-e')
    for _ in range(8):
        assert not erase(operations, service)
        if erasure_state(x.f)['cursor'] != '[]':
            return x, retention, operations, service
    pytest.fail('the scan did not start')


def _places(f):
    """What the deletion worker reads to decide whether a pass moved forward."""
    fenced = ManagedDeletionOperations(f.repositories.database).fenced_accounts()
    with f.stores.projections.database.read() as db:
        return {account: nlp_erasure.erasure_place(db, account) for account in fenced}


def erasure_state(f):
    with f.stores.projections.database.read() as db:
        return dict(db.execute('SELECT * FROM nlp_erasure_state WHERE account_ref=?', (REF,)).fetchone())


def _other_history(x):
    """The target barrier as another history of this store wrote it, at another time."""
    with x.repository.database.transaction() as db:
        assert db.execute("UPDATE deletion_barriers SET deleted_at='2000-01-01T00:00:00+00:00' WHERE deletion_revision="
                          "(SELECT target_revision FROM derived_deletion_work)").rowcount == 1


def _finish_erasure(operations, service, passes=64):
    for _ in range(passes):
        if erase(operations, service):
            return
    pytest.fail('the erasure did not finish')


def test_scan_starts_again_when_its_earlier_part_belongs_to_another_history(env, monkeypatch):
    x, retention, operations, service = _scan_in_progress(env, monkeypatch)
    before, places = erasure_state(x.f), _places(x.f)
    _other_history(x)
    # A later deletion alone would follow the scan by key and leave its place.
    retention.delete_message(ACCOUNT, 'd1')
    assert not erase(operations, service)
    after = erasure_state(x.f)
    # A scan that starts again is no step forward for the worker's pacing. Its next page is one.
    assert not nlp_erasure.moved_forward(places, _places(x.f))
    places = _places(x.f)
    assert not erase(operations, service) and nlp_erasure.moved_forward(places, _places(x.f))
    assert (after['scan_epoch'], after['cursor']) == (before['scan_epoch'] + 1, '[]')
    # The rest runs with the ordinary page and pass.
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 64)
    service.max_steps = 16
    _finish_erasure(operations, service)
    with x.f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE message_id IN ('e1','d1')").fetchone()
    drain(x)
    assert maintained(x, x.cut) == oracle(x, x.cut)


def test_more_later_deletions_than_one_page_start_the_scan_again(env, monkeypatch):
    x, retention, operations, service = _scan_in_progress(env, monkeypatch)
    before = erasure_state(x.f)
    monkeypatch.setattr(nlp_erasure, 'KEY_PAGE', 1, raising=False)
    for message in ('d1', 'd2'):
        retention.delete_message(ACCOUNT, message)
    assert not erase(operations, service)
    after = erasure_state(x.f)
    assert (after['scan_epoch'], after['cursor']) == (before['scan_epoch'] + 1, '[]')
    # The rest runs with the ordinary page and pass.
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 64)
    service.max_steps = 16
    _finish_erasure(operations, service)
    with x.f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE message_id IN ('e1','d1','d2')").fetchone()


# Old enough to expire in the first sweep.
BACKLOG = tuple(('chat-a', f'o{index}', 'fan-1' if index % 2 else 'fan-2', 'echo wave', 80, 'inbound', False)
                for index in range(8))


def _work_clock(monkeypatch):
    """A clock that moves by one each time the erasure reads it, so a pass allows the same work on every host."""
    ticks = count()

    def clock():
        return float(next(ticks))

    def check_deadline(deadline):
        if clock() >= deadline:
            raise ValueError('nlp_findings_deadline')

    monkeypatch.setattr(nlp_erasure, 'time', SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(nlp_erasure, 'check_deadline', check_deadline)
    return clock


def _opened(canonical, projections, clock):
    """The two stores as a new process opens them from their files."""
    from app.analytics.canonical_source import HistoryAnalyticsSource
    from app.analytics.factory import create_analytics_stores
    from app.persistence.factory import create_canonical_repositories

    repositories = create_canonical_repositories('sqlite', canonical_path=canonical)
    source = HistoryAnalyticsSource(repositories.history)
    stores = create_analytics_stores(projections_path=projections,
                                     canonical_database=repositories.database,
                                     retention_clock=lambda: clock.now)
    return SimpleNamespace(repositories=repositories, source=source, stores=stores, clock=clock)


def _restarted_service(f, clock, budget):
    """The worker of a new process: every connection and object it uses is opened from the files again."""
    opened = _opened(f.repositories.database.path, f.stores.projections.database.path, f.clock)
    operations, service, work = erasure_service(opened)
    service.monotonic, service.budget_seconds = clock, budget
    return opened, operations, service, work


def _derived_messages(f):
    with f.stores.projections.database.read() as db:
        return {table: sorted(row[0] for row in db.execute(f'SELECT message_id FROM {table} WHERE account_ref=?', (REF,)))
                for table in ('nlp_sources', 'nlp_report_sources', 'nlp_report_findings')}


def _backlog(env):
    x = env(messages=MESSAGES[1:6] + BACKLOG)
    drain(x)
    maintained(x, x.cut)
    return x


def test_backlog_larger_than_a_pass_moves_forward_in_every_pass(env, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention

    x = _backlog(env)
    f = x.f
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: f.clock.now)
    # An earlier deletion leaves a completed record, from which the backlog starts.
    retention.delete_message(ACCOUNT, 'a2')
    assert erase(*erasure_service(f)[:2])
    opened = []
    with monkeypatch.context() as limited:
        clock = _work_clock(limited)
        limited.setattr(nlp_erasure, 'KEY_PAGE', 3, raising=False)
        operations, service, work = erasure_service(f)
        service.monotonic, service.budget_seconds = clock, 8
        assert expire_oldest(f) == len(BACKLOG)
        left = [len(_derived_messages(f)['nlp_sources'])]
        try:
            for number in range(12):
                places = _places(f)
                released = erase(operations, service)
                left.append(len(_derived_messages(f)['nlp_sources']))
                # Every pass keeps what it erased before its deadline, and the worker's pacing sees that.
                assert left[-1] < left[-2] and nlp_erasure.moved_forward(places, _places(f))
                if released:
                    break
                assert erasure_state(f)['cursor'].startswith('{"after":')
                if number == 0:
                    # A deletion arrives between two passes, and the next pass runs in a new process.
                    retention.delete_message(ACCOUNT, 'b1')
                    opened.append(_restarted_service(f, clock, 8))
                    _, operations, service, again = opened[-1]
            # Neither process read the history.
            assert released and len(left) > 3 and not work['pages'] and again['steps'] and not again['pages']
        finally:
            for restarted, *_ in opened:
                restarted.stores.projections.close()
    assert _derived_messages(f)['nlp_sources'] == ['a3', 'a4']

    # A second analysed store takes the same deletions through the scan.
    scanned = _backlog(env)
    monkeypatch.setattr(nlp_erasure, '_has_source_rows', lambda *_: True)
    monkeypatch.setattr(FindingsErasure, '_erase_keys', lambda *_: None)
    operations, service, work = erasure_service(scanned.f)
    assert expire_oldest(scanned.f) == len(BACKLOG)
    for message in ('a2', 'b1'):
        CreatorVaultRetention(scanned.repository.database, clock=lambda: scanned.f.clock.now).delete_message(
            ACCOUNT, message)
    _finish_erasure(operations, service)
    assert work['pages'] and _derived_messages(scanned.f) == _derived_messages(f)
    for store in (x, scanned):
        drain(store)
        assert maintained(store, store.cut) == oracle(store, store.cut)


@pytest.mark.parametrize('target', ['same', 'higher'])
def test_erasure_by_key_goes_to_the_scan_when_its_earlier_part_belongs_to_another_history(env, monkeypatch, target):
    from app.persistence.retention import CreatorVaultRetention

    x = _backlog(env)
    f = x.f
    with monkeypatch.context() as limited:
        clock = _work_clock(limited)
        limited.setattr(nlp_erasure, 'KEY_PAGE', 3, raising=False)
        operations, service, _ = erasure_service(f)
        service.monotonic, service.budget_seconds = clock, 8
        assert expire_oldest(f) == len(BACKLOG)
        assert not erase(operations, service)
        before = erasure_state(f)
        assert before['cursor'].startswith('{"after":')
        _other_history(x)
        if target == 'higher':
            CreatorVaultRetention(x.repository.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'b1')
        revision, places = operations.target(ACCOUNT)[0], _places(f)
        assert FindingsErasure(f.source, f.stores.projections.database, clock=lambda: f.clock.now).step(
            ACCOUNT, revision, account_wide=0) is None
    # Giving the erasure by key up is no step forward for the worker's pacing.
    assert not nlp_erasure.moved_forward(places, _places(f))
    state = erasure_state(f)
    assert (state['identity'], state['cursor'], state['target_revision']) == ('', '[]', revision)
    # Nothing proves the part that was erased by key, so the scan takes the whole account.
    operations, service, work = erasure_service(f)
    _finish_erasure(operations, service)
    assert work['pages'] and erasure_state(f)['scan_epoch'] > before['scan_epoch']
    assert _derived_messages(f)['nlp_sources'] == ['a2', 'a3', 'a4'] + ['b1'] * (target == 'same')


class _DeleteLeavesRow:
    """A connection on which the deletes of one message's row in one table remove nothing."""

    def __init__(self, db, table, keys):
        self.db, self.table, self.keys = db, table, keys

    def execute(self, sql, params=()):
        if sql.startswith(f'DELETE FROM {self.table} ') and self.keys.intersection(params):
            return self.db.execute('SELECT 1 WHERE 0')
        return self.db.execute(sql, params)


@pytest.mark.parametrize('table', ['nlp_sources', 'nlp_report_sources'])
def test_receipt_waits_for_a_source_row_that_a_delete_left(env, monkeypatch, table):
    from contextlib import contextmanager

    x = env(messages=MESSAGES[1:4] + BACKLOG[:2])
    f = x.f
    # One message is analysed. An old message without findings has a queue source and a report source.
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    maintained(x, x.cut)
    with f.stores.projections.database.read() as db:
        left = set(db.execute(
            "SELECT s.message_id,s.source_ref FROM nlp_report_sources s JOIN nlp_sources USING(account_ref,message_id) "
            "WHERE s.message_id IN ('o0','o1') AND NOT EXISTS(SELECT 1 FROM nlp_report_findings f "
            "WHERE f.message_id=s.message_id)").fetchone())
    write = FindingsErasure._write

    @contextmanager
    def leaving(self, state):
        with write(self, state) as db:
            yield _DeleteLeavesRow(db, table, left)

    operations, service, _ = erasure_service(f)
    assert expire_oldest(f) == 2
    with monkeypatch.context() as fault:
        fault.setattr(FindingsErasure, '_write', leaving)
        for _ in range(2):
            assert not erase(operations, service)
            assert erasure_state(f)['receipt'] is None and rows(f, table) == 5
    assert erase(operations, service)
    assert _derived_messages(f)['nlp_sources'] == _derived_messages(f)['nlp_report_sources'] == ['a2', 'a3', 'a4']


def test_later_page_cut_by_the_deadline_keeps_what_it_erased_and_starts_the_scan_again(env, monkeypatch):
    x, retention, operations, service = _scan_in_progress(env, monkeypatch)
    f = x.f
    before = erasure_state(f)
    for message in ('d1', 'd2'):
        target = retention.delete_message(ACCOUNT, message)
    with monkeypatch.context() as limited:
        clock = _work_clock(limited)
        # The time is up after the first of the two later messages.
        assert FindingsErasure(f.source, f.stores.projections.database, clock=lambda: f.clock.now).step(
            ACCOUNT, target, account_wide=0, deadline=clock() + 2) is None
    after = erasure_state(f)
    assert (after['target_revision'], after['scan_epoch'], after['cursor']) == (target, before['scan_epoch'] + 1, '[]')
    assert 'd1' not in _derived_messages(f)['nlp_sources'] and 'd2' in _derived_messages(f)['nlp_sources']
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 64)
    service.max_steps = 16
    _finish_erasure(operations, service)
    assert not {'d1', 'd2', 'e1'} & set(_derived_messages(f)['nlp_report_sources'])


def test_last_page_at_the_deadline_is_kept_and_the_next_pass_only_finishes(env, monkeypatch):
    x = _backlog(env)
    f = x.f
    operations, _, _ = erasure_service(f)
    assert expire_oldest(f) == len(BACKLOG)
    target = operations.target(ACCOUNT)[0]
    erasure = FindingsErasure(f.source, f.stores.projections.database, clock=lambda: f.clock.now)
    with monkeypatch.context() as limited:
        clock = _work_clock(limited)
        assert erasure.step(ACCOUNT, target, account_wide=0, deadline=clock() + 100) is None
        # The time is up when the last message of the only page is erased.
        assert erasure.step(ACCOUNT, target, account_wide=0, deadline=clock() + 1 + len(BACKLOG)) is None
    assert erasure_state(f)['cursor'] == '{"after":%d}' % target
    assert _derived_messages(f)['nlp_sources'] == ['a2', 'a3', 'a4', 'b1']
    monkeypatch.setattr(erasure.deletions, 'message_barriers', lambda *args, **kwargs: pytest.fail('page read'))
    assert erasure.step(ACCOUNT, target, account_wide=0)['target_revision'] == target


def _random_messages(rng, count):
    def message(index):
        chat = rng.choice(('chat-a', 'chat-b', 'chat-c'))
        sender = rng.choice((CHATS[chat], 'creator'))
        return (chat, f'm{index:02d}', sender, rng.choice(('echo wave', 'ping', 'café echo')), rng.choice((2, 9, 80)),
                'outbound' if sender == 'creator' else 'inbound', False)
    return tuple(message(index) for index in range(count))


def _changed(f, kind, message, chat):
    """Change the message store, or move the clock past the age limit of the oldest messages."""
    from app.persistence.retention import CreatorVaultRetention

    retention = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now)
    if kind == 'expiry':
        f.clock.now += timedelta(days=11)
    elif kind == 'message':
        retention.delete_message(ACCOUNT, message)
    elif kind == 'conversation':
        retention.delete_conversation(ACCOUNT, chat)
    else:
        with f.repositories.database.transaction() as db:
            if kind == 'edit':
                _message_update('text', 'ping edited', message)(db)
            elif kind == 'removed':
                db.execute('DELETE FROM account_messages WHERE creator_account_id=? AND message_id=?', (ACCOUNT, message))
            else:
                _insert_message(db, f.clock.now, 1, chat, message + '-new', 'creator', 'echo', 1, 'outbound', False)
            advance(db)


def _stored_rows(f):
    """Every row the erasure can change, without the values that depend on the number of commits.

    These are the report's publication and the scan's place, which passes over removed rows a page at a time.
    """
    with f.stores.projections.database.read() as db:
        stored = {table: [dict(row) for row in db.execute(f'SELECT * FROM {table}')] for table in (
            'nlp_accounts', 'nlp_jobs', 'nlp_sources', 'nlp_subjects', 'nlp_queue_positions', 'nlp_erasure_state', *TABLES)}
    for row in stored['nlp_report_state']:
        del row['publication_id'], row['publication_revision']
    for row in stored['nlp_erasure_state']:
        del row['cursor']
    return {table: sorted(map(repr, found)) for table, found in stored.items()}


def _share_result(db, message, other):
    """Bind a message's report rows to another message's stored result, as a recovery selection binds several."""
    shared = db.execute('SELECT contribution_id FROM nlp_report_sources WHERE message_id=?', (other,)).fetchone()[0]
    kept = []
    for table in ('nlp_report_sources', 'nlp_report_findings'):
        names = [row[1] for row in db.execute(f'PRAGMA table_info({table})')]
        kept.append((table, names, [dict(zip(names, row)) for row in db.execute(
            f'SELECT {",".join(names)} FROM {table} WHERE message_id=?', (message,))]))
    db.execute('DELETE FROM nlp_report_sources WHERE message_id=?', (message,))
    for table, names, found in kept:
        for row in found:
            if 'contribution_id' in row:
                row['contribution_id'] = shared
            db.execute(f'INSERT INTO {table}({",".join(names)}) VALUES({",".join("?" * len(names))})', tuple(row.values()))


@pytest.fixture
def still_clock(monkeypatch):
    """The work of a step takes no time, so a slow host cannot end a page early."""
    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(nlp_erasure, 'time', clock)
    monkeypatch.setattr(nlp_findings_store, 'time', clock)
    monkeypatch.setattr(nlp_erasure, 'QuestionBudget', partial(QuestionBudget, monotonic=clock.monotonic))


@pytest.fixture
def copied(env, tmp_path, still_clock):
    """Copies of one analysed history that starts a scan, each opened from its own files."""
    import shutil

    made = []

    def analyse(messages, *changes, shared=()):
        x = env(messages=messages)
        drain(x)
        maintained(x, x.cut)
        with x.f.stores.projections.database.transaction() as db:
            for message, other in shared:
                _share_result(db, message, other)
        for change in changes:
            _changed(x.f, *change)
        cleanup(x.f)
        paths = [x.repository.database.path, x.f.stores.projections.path]

        def copy():
            folder = tmp_path / f'copy{len(made)}'
            folder.mkdir()
            for path in paths:
                assert not path.with_name(path.name + '-wal').exists()
                shutil.copyfile(path, folder / path.name)
            made.append(_opened(*(folder / path.name for path in paths), SimpleNamespace(now=x.f.clock.now)))
            return made[-1]
        return copy
    yield analyse
    for f in made:
        f.stores.projections.close()


def _scan_step(f, target=None):
    erasure = FindingsErasure(f.source, f.stores.projections.database, clock=lambda: f.clock.now)
    return erasure.step(ACCOUNT, target or erasure.deletions.target(ACCOUNT)[0], account_wide=0)


def _scan_place(f):
    with f.stores.projections.database.read() as db:
        row = db.execute('SELECT scan_epoch,phase,cursor FROM nlp_erasure_state').fetchone()
    return tuple(row) if row else None


def _start_scan(f):
    """Take the steps before the first page: the record of the target, then its evidence."""
    while (_scan_place(f) or (0,))[0] == 0:
        assert _scan_step(f) is None
    assert _scan_place(f)[1:] == ('scan', '[]')


def _scan_to_the_end(f, before_step=lambda: None, target=None):
    """Return the stored rows when the comparison ends and when the erasure ends."""
    marked = None
    for _ in range(300):
        before_step()
        earlier = _scan_place(f)
        try:
            receipt = _scan_step(f, target)
        except ValueError as error:
            assert str(error) == 'nlp_erasure_source_changed' and _scan_place(f) == earlier
            continue
        if _scan_place(f)[1] == 'erase' and earlier[1] == 'scan':
            marked = _stored_rows(f)
        if receipt:
            return marked, _stored_rows(f), receipt
    pytest.fail('the erasure did not finish')


@pytest.mark.parametrize('inside', [False, True])
@pytest.mark.parametrize('kind', ['edit', 'removed', 'arrival', 'message', 'conversation', 'expiry'])
def test_pages_leave_what_a_scan_of_single_messages_leaves(copied, monkeypatch, kind, inside):
    from random import Random
    from app.analytics.query_execution import QuestionLimitExceeded

    rng = Random(f'{kind}-{inside}')
    messages = _random_messages(rng, 14)
    names = [row[1] for row in messages]
    edited, removed, target = rng.sample(names, 3)
    copy = copied(messages, ('edit', edited, None), ('removed', removed, None), ('conversation', None, 'chat-c'),
                  *[('expiry', None, None)] * (kind != 'expiry'), shared=[rng.sample(names, 2) for _ in range(3)])

    # Pages of a random size, some cut by a read that runs out of time. The history changes between two pages, or
    # inside one, before a random read.
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', rng.choice((3, 5, 64)))
    f, at = copy(), rng.randrange(1, sum(row[0] != 'chat-c' for row in messages) - 1)
    read, places, reads = f.source.read_erasure_message, [], 0

    def change():
        if not places and reads >= at:
            places.append(_scan_place(f))
            _changed(f, kind, target, 'chat-a')

    def random_read(*args, **kwargs):
        nonlocal reads
        if inside:
            change()
        reads += 1
        if rng.random() < .2:
            raise QuestionLimitExceeded()
        return read(*args, **kwargs)

    f.source.read_erasure_message = random_read
    paged = _scan_to_the_end(f, before_step=lambda: inside or change())
    kept = _derived_messages(f)
    assert kept['nlp_sources'] == kept['nlp_report_sources']

    # One message at a time, with the same change before the page in which it arrived.
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    single, place = copy(), places.pop()

    def change_at_the_same_place():
        if not places and _scan_place(single) == place:
            places.append(place)
            _changed(single, kind, target, 'chat-a')

    assert _scan_to_the_end(single, before_step=change_at_the_same_place) == paged and places


@pytest.mark.parametrize('point', ['between', 'read', 'write'])
def test_a_stopped_scan_goes_on_after_its_last_page(copied, monkeypatch, point):
    from contextlib import contextmanager

    class Stopped(Exception):
        pass

    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 3)
    messages = tuple(('chat-a' if index % 3 else 'chat-b', f'm{index:02d}', 'creator', 'echo', 2, 'outbound', False)
                     for index in range(12))
    copy = copied(messages, ('conversation', None, 'chat-b'))
    expected, f = _scan_to_the_end(copy()), copy()
    _start_scan(f)
    assert _scan_step(f) is None
    before, reads = (_scan_place(f), _stored_rows(f)), []
    read, write = f.source.read_erasure_message, FindingsErasure._write

    def stopped_read(*args, **kwargs):
        reads.append(1)
        if len(reads) == 2:
            raise Stopped
        return read(*args, **kwargs)

    @contextmanager
    def stopped_write(self, state):
        with write(self, state) as db:
            yield db
            raise Stopped

    with monkeypatch.context() as stop:
        if point == 'read':
            stop.setattr(f.source, 'read_erasure_message', stopped_read)
        elif point == 'write':
            stop.setattr(FindingsErasure, '_write', stopped_write)
        if point != 'between':
            with pytest.raises(Stopped):
                _scan_step(f)
    # Nothing of the page is stored. Stores opened again from the files end the scan as one that was not stopped.
    assert (_scan_place(f), _stored_rows(f)) == before
    f.stores.projections.close()
    restarted = _opened(f.repositories.database.path, f.stores.projections.path, f.clock)
    try:
        assert _scan_to_the_end(restarted)[1:] == expected[1:]
    finally:
        restarted.stores.projections.close()


def test_erasure_page_reads_the_same_snapshot_as_its_safety_and_locations(tmp_path, monkeypatch):
    f = make_fixture(tmp_path, conversations=1, messages=2)
    try:
        erasure = FindingsErasure(f.source, f.stores.projections.database, clock=lambda: f.clock.now)
        history = f.repositories.database
        safety = erasure.deletions.safety(ACCOUNT)
        locations, read = f.source.nlp_location_page, f.source.read_erasure_message
        before = f.source.erasure_source_identity(ACCOUNT)
        versions = []

        def change_after_locations(*args, **kwargs):
            found = locations(*args, **kwargs)
            with history.transaction() as writer:
                writer.execute("UPDATE account_messages SET text='replaced' WHERE message_id='m-0-1'")
            return found

        def observe(*args, **kwargs):
            message = read(*args, **kwargs)
            versions.append((message.location.message_id, message.source_state_token, message.text == "replaced"))
            return message

        monkeypatch.setattr(f.source, "nlp_location_page", change_after_locations)
        monkeypatch.setattr(f.source, "read_erasure_message", observe)
        with history.shared_reads():
            seen, page = erasure._read_page(ACCOUNT, REF, None, nlp_erasure.time.monotonic() + 5, 2)
            assert seen == safety and len(page) == 2
            assert versions == [("m-0-0", before, False), ("m-0-1", before, False)]
            assert erasure.deletions.safety(ACCOUNT) != safety
            assert f.source.erasure_source_identity(ACCOUNT) != before
    finally:
        cleanup(f)


def test_erasure_evidence_requires_its_own_transaction_and_restores_the_handler(tmp_path, monkeypatch):
    from app.analytics.evidence import EvidenceUnavailable
    from app.analytics.query_execution import QuestionCancelled, QuestionLimits

    f = make_fixture(tmp_path, conversations=1, messages=1)
    try:
        history = f.repositories.database
        location, = f.source.nlp_location_page(ACCOUNT)
        read = partial(f.source.read_erasure_message, ACCOUNT, location, now=f.clock.now)
        budget = QuestionBudget(QuestionLimits())
        with history.read() as db, pytest.raises(ValueError, match="canonical_snapshot_required"):
            read(budget, connection=db)
        with f.stores.projections.database.read_snapshot() as db, pytest.raises(ValueError, match="canonical_snapshot_required"):
            read(budget, connection=db)

        callbacks = []
        cancelled = False
        with history.read_snapshot() as db:
            install = db.set_progress_handler

            def observe(callback, frequency):
                callbacks.append((callback is not None, frequency))

                def interrupt():
                    nonlocal cancelled
                    cancelled = True
                    return callback()

                install(interrupt if callback else None, 1 if callback else 0)

            with monkeypatch.context() as fault:
                fault.setattr(db, "set_progress_handler", observe)
                with pytest.raises(QuestionCancelled):
                    read(QuestionBudget(QuestionLimits(), cancellation_check=lambda: cancelled), connection=db)
            assert callbacks == [(True, 100), (False, 0)] and db.in_transaction
            assert read(QuestionBudget(QuestionLimits()), connection=db) is not None

        with history.transaction() as db:
            db.execute("DROP TRIGGER analytics_source_token_account_messages_update")
        with history.read_snapshot() as db, pytest.raises(EvidenceUnavailable):
            read(QuestionBudget(QuestionLimits()), connection=db)
    finally:
        cleanup(f)


def test_connections_and_transactions_of_a_step_do_not_grow_with_its_page(copied, monkeypatch):
    from contextlib import contextmanager
    from app.persistence.database import LocalSQLite

    messages = tuple(('chat-b' if index == 11 else 'chat-a', f'm{index:02d}', 'creator', 'echo', 2, 'outbound', False)
                     for index in range(12))
    copy = copied(messages, ('conversation', None, 'chat-b'))
    connect, transaction, work = LocalSQLite.connect, LocalSQLite._transaction, []

    def counted_connect(self, *args, **kwargs):
        work.append((self.store_name, 'connection'))
        return connect(self, *args, **kwargs)

    @contextmanager
    def counted_transaction(self, *args, **kwargs):
        work.append((self.store_name, 'transaction'))
        with transaction(self, *args, **kwargs) as db:
            yield db

    pages = {}
    for size in (1, 5, 10):
        monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', size)
        f = copy()
        _start_scan(f)
        with monkeypatch.context() as counting:
            counting.setattr(LocalSQLite, 'connect', counted_connect)
            counting.setattr(LocalSQLite, '_transaction', counted_transaction)
            assert _scan_step(f) is None
        assert json.loads(_scan_place(f)[2]) == ['chat-a', f'm{size - 1:02d}']
        pages[size], work[:] = sorted(work), []
    assert pages[1] == pages[5] == pages[10]
    assert [kind for _, kind in pages[1]].count('transaction') == 1


@pytest.mark.parametrize(('steps', 'phase'), [(0, 'scan'), (1, 'scan'), (4, 'erase')])
def test_a_scan_of_the_earlier_version_starts_again(copied, monkeypatch, steps, phase):
    messages = tuple(('chat-b' if index == 5 else 'chat-a', f'm{index:02d}', 'creator', 'echo', 2, 'outbound', False)
                     for index in range(6))
    f = copied(messages, ('conversation', None, 'chat-b'))()
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 2)
    _start_scan(f)
    for _ in range(steps):
        assert _scan_step(f) is None
    epoch, reached, cursor = _scan_place(f)
    assert reached == phase
    _changed(f, 'removed', 'm04', 'chat-a')
    with f.stores.projections.database.transaction() as db:
        # That version stored its page limit in the place, and it could mark a message after the place. That message
        # is gone since.
        db.execute("UPDATE nlp_sources SET erasure_seen_epoch=? WHERE message_id='m04'", (epoch,))
        db.execute('UPDATE nlp_erasure_state SET cursor=?', (json.dumps([*(json.loads(cursor) or ['', '']), 2]),))
    _scan_to_the_end(f)
    kept = _derived_messages(f)
    assert kept['nlp_sources'] == kept['nlp_report_sources'] == ['m00', 'm01', 'm02', 'm03']


def test_every_step_over_removed_messages_moves_the_place(copied, monkeypatch):
    messages = tuple(('chat-b' if 1 <= index < 9 else 'chat-a', f'm{index:02d}', 'creator', 'echo', 2, 'outbound', False)
                     for index in range(10))
    f = copied(messages, ('conversation', None, 'chat-b'))()
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 3)
    _start_scan(f)
    completed = {ACCOUNT: (0, 0, 2, 1, 0, '')}
    before, seen = _places(f), []
    assert not nlp_erasure.moved_forward(completed, before)
    while _scan_step(f) is None:
        after = _places(f)
        assert nlp_erasure.moved_forward(before, after) and nlp_erasure.moved_forward(completed, after)
        before, place = after, json.loads(_scan_place(f)[2])
        seen.append(place[-1])
        assert len(seen) < 20
    # A step removes at most a page of rows, and the next one starts after the last of them. The last phase has eight
    # jobs and eight sources to remove and counts its pages.
    assert seen == ['m03', 'm06', 'm09', 'm09', 1, 2, 3, 4]


def _recorded_reads(f, before_read=lambda number: None):
    """Return a list that receives the message of each evidence read."""
    read, reads = f.source.read_erasure_message, []

    def recorded(account, location, *args, **kwargs):
        reads.append(location.message_id)
        before_read(len(reads))
        return read(account, location, *args, **kwargs)

    f.source.read_erasure_message = recorded
    return reads


def _deletions_during_reads(f, every):
    """Accept a platform deletion of a message the store never had, which changes only the safety revision."""
    from app.persistence.history import HistoryRepository

    def delete(number):
        if number % every == 0:
            with f.repositories.database.transaction() as db:
                assert HistoryRepository._delete_entity(db, ACCOUNT, 'message', f'unseen-{number}', 'chat-a', 1, number,
                                                        None, f.clock.now.isoformat())
                advance(db)

    return _recorded_reads(f, delete)


def test_a_scan_ends_while_unrelated_deletions_arrive_during_every_second_read(copied):
    messages = tuple(('chat-b' if index == 6 else 'chat-a', f'm{index:02d}', 'creator', 'echo', 2, 'outbound', False)
                     for index in range(7))
    copy = copied(messages, ('conversation', None, 'chat-b'))
    expected, f = _scan_to_the_end(copy()), copy()
    _deletions_during_reads(f, 2)
    assert _scan_to_the_end(f) == expected


@pytest.mark.parametrize(('size', 'expected'), [(1, ['m00']), (3, ['m00', 'm01', 'm02', 'm00'])])
def test_a_page_that_an_unrelated_deletion_outdated_is_read_once_more_with_one_message(
        copied, monkeypatch, size, expected):
    messages = tuple(('chat-b' if index == 4 else 'chat-a', f'm{index:02d}', 'creator', 'echo', 2, 'outbound', False)
                     for index in range(5))
    f = copied(messages, ('conversation', None, 'chat-b'))()
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', size)
    _start_scan(f)
    before, reads = (_scan_place(f), _stored_rows(f)), _deletions_during_reads(f, 1)
    with pytest.raises(ValueError, match='^nlp_erasure_source_changed$'):
        _scan_step(f)
    assert (_scan_place(f), _stored_rows(f), reads) == (*before, expected)


def test_messages_after_a_cut_page_are_compared_again(copied, monkeypatch):
    messages = tuple(('chat-b' if 1 <= index < 4 else 'chat-a', f'm{index:02d}', 'creator', 'echo', 2, 'outbound', False)
                     for index in range(6))
    f = copied(messages, ('conversation', None, 'chat-b'))()
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 3)
    _start_scan(f)
    reads = _recorded_reads(f)
    # The page holds the three remaining messages, and the three rows removed between them end it at the third.
    assert _scan_step(f) is None and json.loads(_scan_place(f)[2])[1] == 'm03'
    assert reads == ['m00', 'm04', 'm05']
    _changed(f, 'removed', 'm05', 'chat-a')
    _scan_to_the_end(f)
    kept = _derived_messages(f)
    assert kept['nlp_sources'] == kept['nlp_report_sources'] == ['m00', 'm04']


def _step_with_a_change(f, monkeypatch, when, change, target=None):
    """Compare a page, with a change while it waits for the writer or after its commit."""
    write = FindingsErasure._write

    def waiting(self, state):
        change()
        return write(self, state)

    with monkeypatch.context() as wait:
        if when == 'waiting':
            wait.setattr(FindingsErasure, '_write', waiting)
        try:
            assert _scan_step(f, target) is None
        except ValueError as error:
            assert str(error) == 'nlp_erasure_source_changed' and when == 'waiting'
    if when == 'committed':
        change()


@pytest.mark.parametrize('when', ['waiting', 'committed'])
def test_an_expiry_after_the_place_does_not_start_the_scan_again(copied, monkeypatch, when):
    messages = tuple(('chat-b' if 1 <= index < 4 else 'chat-a', f'm{index:02d}', 'creator', 'echo',
                      80 if index == 5 else 2, 'outbound', False) for index in range(6))
    f = copied(messages, ('conversation', None, 'chat-b'))()
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 3)
    _start_scan(f)
    epoch, reads = _scan_place(f)[0], _recorded_reads(f)
    # The page also holds the last message, which expires first. The removed rows end the page before it.
    _step_with_a_change(f, monkeypatch, when, lambda: _changed(f, 'expiry', None, None))
    assert json.loads(_scan_place(f)[2])[1] == 'm03' and reads == ['m00', 'm04', 'm05']
    _scan_to_the_end(f)
    kept = _derived_messages(f)
    assert kept['nlp_sources'] == kept['nlp_report_sources'] == ['m00', 'm04']
    assert _scan_place(f)[0] == epoch


@pytest.fixture
def shared_by_two(tmp_path, still_clock):
    """A stored result of two messages, of which the second expires first, and a scan about to read the first."""
    from app.persistence.retention import CreatorVaultRetention
    from tests.test_knowledge_contributions import make_data

    f = make_fixture(tmp_path, conversations=2, messages=2)
    with f.repositories.database.transaction() as db:
        _message_update('sent_at', (f.clock.now - timedelta(days=9)).isoformat(), 'm-0-1')(db)
        advance(db)
    for made in make_data(tmp_path, fixture=f):
        _shared_result(made)
        CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_conversation(ACCOUNT, 'chat-1')
        _start_scan(f)
        yield f


def _expire_the_second(f):
    """Move the clock past the age limit of the second message, which is a day older than the first."""
    from app.persistence.retention import PARTICIPANT_ANALYTICS_MAX_DAYS

    f.clock.now += timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS - 9, seconds=1)


@pytest.mark.parametrize('when', ['waiting', 'committed'])
@pytest.mark.parametrize('kind', ['expiry', 'edit', 'platform-deletion', 'deletion'])
def test_a_shared_result_that_ends_during_a_scan_goes_with_both_messages(shared_by_two, monkeypatch, kind, when):
    from app.persistence.retention import CreatorVaultRetention

    f = shared_by_two
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    # The scan goes on with this target after a later deletion, to see the end of the earlier erasure. The worker would
    # move to the later target before its next step.
    target = ManagedDeletionOperations(f.repositories.database).target(ACCOUNT)[0]

    def change():
        if kind == 'expiry':
            _expire_the_second(f)
        elif kind == 'deletion':
            CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-1')
        else:
            with f.repositories.database.transaction() as db:
                _message_update(*(('text', 'Thanks edited') if kind == 'edit' else ('is_deleted', 1)), 'm-0-1')(db)
                advance(db)

    _step_with_a_change(f, monkeypatch, when, change, target)
    place = _scan_place(f)[2]
    _scan_to_the_end(f, target=target)
    with f.stores.projections.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
    # A page whose result ended before the commit stores nothing.
    assert place == ('["chat-0","m-0-0"]' if when == 'committed' else '[]')


def test_a_shared_result_that_expires_before_the_receipt_starts_the_scan_again(shared_by_two, monkeypatch):
    f = shared_by_two
    while _scan_place(f)[1] == 'scan':
        assert _scan_step(f) is None
    # The last step waits for the writer while the second message reaches the age limit.
    _step_with_a_change(f, monkeypatch, 'waiting', lambda: _expire_the_second(f))
    _scan_to_the_end(f)
    with f.stores.projections.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
