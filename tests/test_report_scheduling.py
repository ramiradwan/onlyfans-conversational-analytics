"""Owned report work and scheduling under contention."""

import asyncio
from collections import Counter
import threading
from types import SimpleNamespace

import pytest

from app.analytics.nlp_report_maintenance import MaintenanceResult
from app.analytics import scheduling

pytestmark = pytest.mark.ci_tier('integration')


def _scheduler(**kwargs):
    pipeline = SimpleNamespace(set_projection_failure_callback=lambda callback: None,
                               close_projection_storage=lambda: None)
    return scheduling.InProcessProjectionScheduler(pipeline, **kwargs)


async def _eventually(predicate, timeout=10):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.01)


class Time:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, scheduler, seconds):
        self.now += seconds
        scheduler._reports.wake()


class Work:
    def __init__(self, names=()):
        self.names = list(names)
        self.runs, self.scans, self.threads = [], [], set()
        self.pending = set(names)
        self.outcome = lambda key: MaintenanceResult('applied', scopes=1, acknowledged=1)

    def run(self, key):
        self.threads.add(threading.get_ident())
        self.runs.append(key)
        result = self.outcome(key)
        if result.acknowledged or result.outcome == 'idle':
            self.pending.discard(key)
        return result

    def accounts_with_work(self, cursor=None, limit=None):
        self.threads.add(threading.get_ident())
        if limit is None:
            return sorted(self.pending)
        self.scans.append(cursor)
        start = cursor or 0
        names = self.names[start:start+limit]
        end = start+len(names)
        return SimpleNamespace(accounts=[key for key in names if key in self.pending],
                               cursor=end if end < len(self.names) else None)


def owned(work):
    scheduler = _scheduler()
    clock = Time()
    scheduler.attach_report_maintenance(work)
    scheduler._reports.clock = clock
    return scheduler, clock


async def quiet(scheduler):
    await _eventually(lambda: not scheduler.report_pending)


@pytest.mark.asyncio
async def test_busy_graph_and_report_owners_make_independent_progress():
    work = Work()
    scheduler = _scheduler()
    scheduler.attach_report_maintenance(work)
    release, graphs = threading.Event(), threading.Barrier(3)
    blocked = threading.Event()
    calls = []
    def graph():
        calls.append(threading.get_ident())
        graphs.wait(10)
        release.wait(10)

    def hold(key):
        blocked.wait(10)
        return MaintenanceResult('applied')

    work.outcome = hold
    try:
        tasks = [scheduler._executor.submit(graph) for _ in range(2)]
        await asyncio.to_thread(graphs.wait, 10)
        scheduler.request_report_maintenance('first')
        await asyncio.sleep(.1)
        assert work.runs == ['first']
        assert scheduler.report_thread_count == 1
        for _ in range(300):
            scheduler.request_report_maintenance('second')
        await scheduler.reconcile_reports()
        assert len(work.threads) == 1 and not work.threads.intersection(calls)
        assert scheduler.report_pending == 2 + 1
        release.set()
        for task in tasks:
            await asyncio.wrap_future(task)
        assert await scheduler._run_owned(lambda: True)
        blocked.set()
        await quiet(scheduler)
        assert work.runs == ['first','second']
        assert len(work.threads) == 1 and work.scans == [None]
    finally:
        blocked.set()
        release.set()
        assert await scheduler.close()


@pytest.mark.asyncio
async def test_completion_spacing_includes_requests_during_a_continuation():
    work = Work()
    scheduler, clock = owned(work)
    release = threading.Event()
    def result(key):
        if len(work.runs) == 1:
            release.wait(10)
            return MaintenanceResult('applied', complete=False, scopes=2, acknowledged=1)
        return MaintenanceResult('applied')
    work.outcome = result
    try:
        scheduler.request_report_maintenance('first')
        await _eventually(lambda: work.runs)
        for _ in range(50):
            scheduler.request_report_maintenance('first')
        scheduler.request_report_maintenance('second')
        clock.advance(scheduler, 12)
        release.set()
        await _eventually(lambda: len(work.runs) >= 3 and scheduler._reports.future is None)
        assert work.runs == ['first','second','first']
        assert scheduler.report_pending == 1
        # More commits during a read must neither publish immediately nor reset the deadline.
        clock.advance(scheduler, 1)
        scheduler.request_report_maintenance('first')
        clock.advance(scheduler, 1.99)
        await asyncio.sleep(.03)
        assert len(work.runs) == 3
        clock.advance(scheduler, .02)
        await quiet(scheduler)
        assert work.runs == ['first','second','first','first']
    finally:
        release.set()
        assert await scheduler.close()


@pytest.mark.asyncio
async def test_ordinary_spacing_starts_when_the_worker_finishes():
    work = Work()
    scheduler, clock = owned(work)
    block = threading.Event()
    work.outcome = lambda key: (block.wait(10), MaintenanceResult('idle'))[1]
    try:
        scheduler.request_report_maintenance('one')
        await _eventually(lambda: work.runs)
        clock.advance(scheduler, 10)
        block.set()
        await quiet(scheduler)
        scheduler.request_report_maintenance('one')
        clock.advance(scheduler, .75)
        await asyncio.sleep(.03)
        assert work.runs == ['one']
        clock.advance(scheduler, .25)
        await quiet(scheduler)
        assert work.runs == ['one','one']
    finally:
        block.set()
        assert await scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['zero', 'refused', 'error', 'cancelled'])
async def test_retry_delay_survives_ticks_and_resets_after_progress(fault):
    work = Work(['bad'])
    scheduler, clock = owned(work)
    recovered = False
    def outcome(key):
        if recovered or key == 'other':
            return MaintenanceResult('applied', scopes=1, acknowledged=1)
        if fault == 'error':
            raise ValueError('unavailable')
        if fault == 'cancelled':
            raise asyncio.CancelledError()
        if fault == 'refused':
            return MaintenanceResult('refused')
        return MaintenanceResult('applied', scopes=3, acknowledged=0)
    work.outcome = outcome
    try:
        scheduler.request_report_maintenance('bad')
        scheduler.request_report_maintenance('other')
        await _eventually(lambda: 'other' in work.runs and scheduler._reports.future is None)
        assert scheduler.report_pending == 1
        for i, delay in enumerate([1,2,4,8,16,30,30],1):
            scheduler.request_report_maintenance('bad')
            clock.advance(scheduler, delay-.25)
            await scheduler.reconcile_reports()
            await _eventually(lambda: scheduler._reports.future is None)
            assert work.runs.count('bad') == i
            assert scheduler._reports.entries['bad'].due == clock()+.25
            clock.advance(scheduler, .25)
            await _eventually(lambda: work.runs.count('bad') > i and scheduler._reports.future is None)
        recovered = True
        clock.advance(scheduler, 30)
        await quiet(scheduler)
        recovered = False
        scheduler.request_report_maintenance('bad')
        clock.advance(scheduler, scheduling.REPORT_SPACING_SECONDS)
        await _eventually(lambda: work.runs.count('bad') == 10 and scheduler._reports.future is None)
        assert scheduler._reports.entries['bad'].due == clock()+1
    finally:
        assert await scheduler.close()


@pytest.mark.asyncio
async def test_overflow_resumes_beyond_two_pages_with_a_failing_hot_account():
    names = [str(n) for n in range(199)]
    work = Work(names)
    scheduler, clock = owned(work)
    held = threading.Event()
    def apply(key):
        held.wait(10)
        if key == '0':
            return MaintenanceResult('refused')
        return MaintenanceResult('applied', scopes=1, acknowledged=1)
    work.outcome = apply
    try:
        for key in names:
            scheduler.request_report_maintenance(key)
        for _ in range(200):
            scheduler.post_report_maintenance(asyncio.get_running_loop(), '0')
        assert len(scheduler._reports.entries) == 64
        held.set()
        for turn in range(5):
            await _eventually(lambda: scheduler._reports.future is None and not scheduler._reports.ready)
            assert len(scheduler._reports.entries) <= 64
            if turn == 0:
                assert len(work.runs) == 64 and not work.scans
            if not work.pending - {'0'}:
                break
            clock.advance(scheduler, 1)
        assert work.pending == {'0'}
        assert max(work.scans[1:]) >= 128
        assert all(n == 1 for k,n in Counter(work.runs).items() if k != '0')
        assert work.runs.count('0') <= 4
        assert len(work.threads) == 1
    finally:
        held.set()
        assert await scheduler.close()


@pytest.mark.asyncio
async def test_closing_owns_the_blocked_call_until_join_and_restart():
    held, closed = threading.Event(), threading.Event()
    work = Work(['retry','held','queued'])
    scheduler, clock = owned(work)
    scheduler.pipeline.close_projection_storage = closed.set
    def outcome(key):
        if key == 'held':
            held.wait(10)
        return MaintenanceResult('refused')
    work.outcome = outcome
    try:
        for name in work.names:
            scheduler.request_report_maintenance(name)
        await _eventually(lambda: 'held' in work.runs)
        assert not await scheduler.close(timeout=.015)
        assert scheduler.detached_worker_count == 1 and not closed.is_set()
        assert scheduler._reports.timer is None
        scheduler.request_report_maintenance('late')
        await scheduler.reconcile_reports()
        held.set()
        assert await scheduler.close()
        assert closed.is_set() and scheduler.detached_worker_count == 0
        assert work.runs == ['retry','held'] and not scheduler.report_pending
        assert scheduler.executor_thread_count == scheduler.report_thread_count == 0
    finally:
        held.set()
        await scheduler.close()
    scheduler, clock = owned(work)
    work.outcome = lambda key: MaintenanceResult('applied', scopes=1, acknowledged=1)
    try:
        await scheduler.reconcile_reports()
        await quiet(scheduler)
        assert not work.pending
    finally:
        assert await scheduler.close()


@pytest.mark.asyncio
async def test_all_delayed_accounts_resume_discovery_on_the_timer():
    work = Work([str(n) for n in range(130)])
    scheduler, clock = owned(work)
    calls = Counter()
    def retry_once(key):
        calls[key]+=1
        if calls[key]==1:
            return MaintenanceResult('applied', scopes=1, acknowledged=0)
        return MaintenanceResult('applied', scopes=1, acknowledged=1)
    work.outcome=retry_once
    try:
        for name in work.names:
            scheduler.request_report_maintenance(name)
        for turn in range(12):
            await _eventually(lambda: scheduler._reports.future is None)
            if not scheduler.report_pending:
                break
            assert len(scheduler._reports.entries)<=64
            assert scheduler._reports.timer is not None
            if turn==0:
                assert len(calls)==64 and not work.scans
                assert all(slot.state=='waiting' for slot in scheduler._reports.entries.values())
            timer=scheduler._reports.timer
            clock.now+=1
            timer._run()
            timer.cancel()
        assert len(calls)==130 and set(calls.values())=={2}
        assert not scheduler.report_pending
    finally:
        assert await scheduler.close()


@pytest.mark.asyncio
async def test_failed_inventory_and_notification_flood_keep_one_wake(monkeypatch):
    work=Work(['one'])
    scheduler,clock=owned(work)
    seen=[]
    def broken(cursor, limit):
        seen.append(1)
        raise ValueError('inventory_busy')
    try:
        with monkeypatch.context() as broken_page:
            broken_page.setattr(work,'accounts_with_work',broken)
            await scheduler.reconcile_reports()
            await _eventually(lambda: scheduler._reports.future is None)
            for _ in range(200):
                await scheduler.reconcile_reports()
            assert len(seen)==1 and scheduler.report_pending==1
        clock.advance(scheduler,1)
        await quiet(scheduler)
        assert work.runs==['one']
        posted=[]
        loop=SimpleNamespace(call_soon_threadsafe=posted.append)
        for _ in range(300):
            scheduler.post_report_maintenance(loop,'other')
        assert len(posted)==1
        posted.pop()()
        await quiet(scheduler)
        assert work.runs==['one','other']
    finally:
        assert await scheduler.close()


@pytest.mark.asyncio
async def test_discovery_cannot_hide_a_timed_out_owner(monkeypatch):
    from app.analytics import runtime
    work=Work(['key'])
    scheduler,clock=owned(work)
    held,entered,closed=threading.Event(),threading.Event(),threading.Event()
    scheduler.pipeline.close_projection_storage=closed.set
    discover=work.accounts_with_work
    def block(*args):
        entered.set()
        held.wait(10)
        return discover(*args)
    work.accounts_with_work=block
    old=runtime.AnalyticsRuntime(object(),scheduler.pipeline,scheduler)
    try:
        await scheduler.reconcile_reports()
        assert await asyncio.to_thread(entered.wait, 6)
        assert not runtime._abort_runtime(old)
        assert not closed.is_set() and scheduler.detached_worker_count==1
        held.set()
        await _eventually(lambda: scheduler._reports.future is None)
        assert runtime._abort_runtime(old)
        assert closed.is_set() and not work.runs
    finally:
        held.set()
        await scheduler.close()


@pytest.mark.asyncio
async def test_report_work_observes_spacing_only_after_publication(monkeypatch):
    work = Work()
    scheduler, clock = owned(work)
    delays = []
    complete = scheduler._reports._complete

    def observe(key, result, completed):
        complete(key, result, completed)
        delays.append(scheduler._reports.entries[key].due - completed)

    monkeypatch.setattr(scheduler._reports, "_complete", observe)
    try:
        for index, result in enumerate((MaintenanceResult('idle'),
                MaintenanceResult('applied', reconstructed=True, complete=False),
                MaintenanceResult('applied', scopes=1, acknowledged=1))):
            work.outcome = lambda key: result
            scheduler.request_report_maintenance('account')
            clock.advance(scheduler, 1)
            await _eventually(lambda: len(work.runs) == index+1 and scheduler._reports.future is None
                              and len(delays) == index+1)
            assert delays[-1] == (scheduling.REPORT_SPACING_SECONDS if result.acknowledged else 1)
        assert not hasattr(scheduler, 'request_findings')
        assert not hasattr(scheduler, 'generation_pipeline')
    finally:
        assert await scheduler.close()
