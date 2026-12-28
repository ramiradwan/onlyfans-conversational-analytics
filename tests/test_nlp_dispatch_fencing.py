"""Event matrix for licensed processing on the runtime composition with one auth file.

Each cell commits one event at one processing boundary of the first claimed source and counts
what follows it: model calls and cancel messages written to the worker, canonical contributions
committed, findings a findings reader serves, and the durable writes the processing thread makes
in each store. The columns run from begin through the channel writer's admission and the call to
the reply and replay.

Differences from production: the worker is an in-process channel owner behind the real
provider and child client, worker time advances only while a held reply waits, the fixture
clock stands in for wall time and starts at the time the test runs, the selection owner and
its lifecycle are the fixture's, the contract snapshot is verified once per process, and the
runtime's periodic task is idle so that the test runs each turn on the runtime's executor.
"""
import asyncio
import copy
import hashlib
import json
import os
import threading
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.analytics import runtime
from app.analytics.nlp_canonical_execution import CanonicalFindingsExecution
from app.analytics.nlp_findings_store import FindingsStore
from app.analytics.nlp_processing import FindingsRunner
from app.analytics.errors import ProjectionUnavailable
from app.models.insights import FindingsRequest
from app.analytics.nlp_runtime import FindingsConfiguration, FindingsRuntime
from app.analytics.opaque_refs import account_ref
from app.core.config import settings
from app.nlp import adapter, child_client
from app.nlp.child_client import ChildClient
from app.nlp.engine_provider import ProcessEngineProvider
from app.nlp.v2 import WorkerInput, WorkerRequest
from app.persistence import database as persistence_database
from app.persistence.auth import RevocationKey, RevocationScopeType
from app.persistence.contributions import ContributionRepository
from app.persistence.database import AuthSQLite, LocalSQLite
from app.persistence.text_analysis_authority import TextAnalysisAuthorityStore
from app.security import text_analysis_contract
from app.security.runtime_policy import authorized_account
from app.services import nlp_dependencies
from app.services.nlp_dependencies import DependencyService
from app.services.text_analysis_execution import execution_service
from contracts import loader
from tests.continuous_analytics_fixture import ACCOUNT, advance, cleanup, insert_message
from tests.test_history_kind_adoption import synthetic_kind
from tests.test_nlp_artifact_store import example
from tests.test_nlp_child_transport import NONCE, ChannelOwner, Launcher
from tests.text_analysis_execution_fixture import close_execution_fixture, command, make_execution_fixture

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]

COLUMNS = ('begin', 'before_submit', 'check_to_register', 'queued', 'during_call', 'after_reply', 'replay')
EARLY = ('begin', 'before_submit', 'check_to_register', 'queued')
# A held reply arrives this long after its request, in worker time.
HELD_MS = 5000
# A stop found by a full check under the rule may come one poll later than the bound's own step.
STOP_TOLERANCE_MS = 40
_VERIFIED = {}


@pytest.fixture(autouse=True)
def snapshot_verified_once(monkeypatch):
    """Each execution fixture verifies the contract snapshot five times. A process verifies it once."""
    verify = loader.verify_snapshot_integrity

    def once(root=None):
        key = str(root)
        if key not in _VERIFIED:
            _VERIFIED[key] = verify(root)
        return copy.deepcopy(_VERIFIED[key])
    monkeypatch.setattr(loader, 'verify_snapshot_integrity', once)
    monkeypatch.setattr(text_analysis_contract, 'verify_snapshot_integrity', once)


class Ticks:
    """Worker time in whole milliseconds. Only a held reply advances it until release."""

    def __init__(self):
        self.ms, self.released = 0, None

    def __call__(self):
        if self.released is None:
            return self.ms / 1000
        return self.ms / 1000 + time.monotonic() - self.released

    def release(self):
        if self.released is None:
            self.released = time.monotonic()


class Crash(Exception):
    """The application stops between the reply and the commit."""


def describe(error):
    return f'{type(error).__name__}: {str(error)[:90]}'


def site(error):
    frames = [frame for frame in traceback.extract_tb(error.__traceback__)
              if f'{os.sep}app{os.sep}' in frame.filename]
    return [f'{os.path.basename(frame.filename)}:{frame.lineno} {frame.name}' for frame in frames[-2:]]


def write_site():
    """The two innermost application frames of a committing transaction."""
    frames = [frame for frame in traceback.extract_stack()
              if f'{os.sep}app{os.sep}' in frame.filename and not frame.filename.endswith('database.py')]
    return ' < '.join(f'{os.path.basename(frame.filename)}:{frame.name}' for frame in frames[-2:][::-1])


def store_label(database):
    scope = getattr(database, 'key_scope', None) or getattr(database, 'store_name', '?')
    return {'analytics-projection': 'findings', 'canonical': 'canonical', 'auth': 'authority'}.get(scope, scope)


class Matrix:
    """The licensed runtime over the execution fixture with one auth file."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path, self.monkeypatch = tmp_path, monkeypatch
        self.ticks, self.approved = Ticks(), [True]
        self.x = make_execution_fixture(tmp_path, 'joint')
        self.launcher = Launcher(self.x.profile)
        self.owned = self.previous = self.probe = None
        monkeypatch.setattr(settings, 'identity_binding_source', 'verified_grants')
        monkeypatch.setattr(settings, 'auth_database_path', self.x.auth.database.path)

    def enable(self):
        x = self.x
        x.service.command(x.http_policy(), command(x))
        assert x.dependencies.close()

    def construct(self, source, findings):
        x, environment = self.x, self.x.environment
        assert source.history.database is x.repository.database
        approvals = environment.service.approvals
        engine = ProcessEngineProvider(self.launcher, resource_policy=environment.policy, monotonic=self.ticks)
        return DependencyService(environment.persistence, environment.artifacts, findings, source,
            environment.distribution, keys=environment.service.keys,
            approvals=lambda profile: self.approved[0] and approvals(profile),
            engine_provider=engine, resource_policy=environment.policy, spool_root=self.tmp_path / 'spool',
            clock=lambda: x.f.clock.now.timestamp(), monotonic=self.ticks, owners=environment.owners)

    async def start(self):
        x = self.x

        def baseline(account):
            authorized_account(x.identity.owner.rebuild(x.identity.identity), account)
        configuration = FindingsConfiguration(dependencies=self.construct, authorize=baseline,
            execution=x.configuration, clock=lambda: x.f.clock.now, interval=.02)
        with runtime._RUNTIME_LOCK:
            if self.previous is None:
                self.previous = (runtime._DEFAULT_CONFIGURATION,)
            self.owned = runtime.configure_default_analytics_runtime(x.source, backend='sqlite',
                projections_path=self.tmp_path / 'findings.sqlite3',
                findings=configuration)

        async def idle(scheduler):
            return None
        # Drive the existing maintenance owner after the observed turn. No publication can
        # race our before/after counts while the test positions a dispatch or commit event.
        self.reports = self.owned.scheduler._reports.owner
        self.owned.scheduler.attach_report_maintenance(None)
        self.owned.findings._run = idle
        await runtime.start_default_analytics_runtime()

    async def turn(self):
        findings = self.owned.findings
        # Recorded as the periodic task records its turn, so that a close waits for it.
        findings._future = findings._executor.submit(findings._turn)
        return await asyncio.wrap_future(findings._future)

    async def stop_runtime(self):
        self.ticks.release()
        if self.probe is not None:
            self.probe.measuring = True
        if self.owned is not None:
            self.owned.findings._stop.clear()
            assert await runtime.shutdown_default_analytics_runtime(timeout=15)

    async def restart(self):
        await self.stop_runtime()
        # A new process: earlier owners are absent.
        self.x.environment.owners.birth = 'restarted'
        self.probe.measuring, self.probe.processing = False, False
        await self.start()

    async def close(self):
        try:
            await self.stop_runtime()
        finally:
            with runtime._RUNTIME_LOCK:
                if self.previous is not None:
                    runtime._DEFAULT_CONFIGURATION = self.previous[0]
            for owner in self.launcher.owners:
                owner.stdout.close()
            close_execution_fixture(self.x)

    def deps(self):
        return self.owned.findings._service

    def runner(self):
        return self.owned.findings._enrollments[ACCOUNT].runner

    def contributions(self):
        with self.x.repository.database.read() as db:
            return {row[0]: (row[1], row[2], row[3]) for row in db.execute(
                'SELECT c.contribution_id,s.message_id,c.sealing_attempt_fence,c.sealing_job_attempt_id '
                'FROM knowledge_seals c JOIN knowledge_results s ON s.job_id=c.job_id')}

    def attempts(self):
        with self.x.repository.database.read() as db:
            return {(row[0], row[1], row[2]) for row in db.execute(
                'SELECT job_id,attempt_fence,job_attempt_id FROM knowledge_attempts')}

    def visible(self):
        """Return the source identities at the independently maintained report cut."""
        with self.owned.rows.projections.database.read() as db:
            return {row[0] for row in db.execute(
                "SELECT source_ref FROM nlp_report_sources WHERE account_ref=? AND status='record'",
                (account_ref(ACCOUNT),))}

    def snapshot(self):
        return dict(contributions=set(self.contributions()), attempts=self.attempts(), visible=self.visible())

    def reader(self):
        """Only authenticated, eligible sources in an available report count as served."""
        session = self.x.auth.read_bridge_session(self.x.identity.session.session_value)
        if session is None:
            return 'signed out', False
        for _ in range(10):
            result = self.reports.run(ACCOUNT)
            if not result.more:
                break
        else:
            pytest.fail('maintenance did not settle')
        try:
            readiness = self.owned.questions.findings(session.policy, None)
            if readiness.availability != 'available':
                return 'no findings', False
            plan = FindingsRequest(request_version='analytics-findings-request.v1',
                                   expected_publication_id=readiness.publication.publication_id)
            response = self.owned.questions.findings(session.policy, plan)
        except ProjectionUnavailable as error:
            return f'refused {describe(error)}', False
        assert response.publication == readiness.publication
        return 'findings', True


@dataclass(frozen=True)
class Row:
    group: str
    kind: str
    scope: str
    fire: object
    prepare: object = None
    position: object = None


def canonical_write(m, statements):
    with m.x.repository.database.transaction() as db:
        for statement, arguments in statements:
            db.execute(statement, arguments)


def head(m):
    return 'UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?', (ACCOUNT,)


def message(p):
    return p.claims[0].message_id


def chat(p):
    return p.claims[0].conversation_id


def sign_out(m, p):
    # A new epoch alone still allows a session to obtain a fresh read policy.
    with m.x.auth.database.transaction() as connection:
        changed = connection.execute('UPDATE bridge_sessions SET revoked_at=? WHERE session_id=? AND revoked_at IS NULL',
                                     (m.x.f.clock.now.isoformat(), m.x.identity.session.session_id))
        assert changed.rowcount == 1
        m.x.auth._increment_authorization_epoch(connection)


def withdraw(m, p):
    if p.notice == 'lost':
        return missed_withdrawal(m, p)
    now = int(m.x.f.clock.now.timestamp())
    m.deps().learn(m.x.environment.catalog(sequence=3, withdrawals=[m.x.profile.identity_digest()],
                                           expires=now + 3600))


def missed_withdrawal(m, p):
    # The withdrawal commits in the auth file without the service learning it.
    digest = m.x.profile.identity_digest()
    m.x.environment.persistence.update(lambda state: {**state, 'epoch': state['epoch'] + 1,
        'withdrawals': sorted(set(state['withdrawals']) | {digest})})


def trust_changed(m, p):
    m.x.environment.persistence.update(lambda state: {**state, 'trust_sha256': '0' * 64})


def enrollment(action):
    def fire(m, p):
        service, policy = execution_service(), m.x.http_policy()
        service.command(policy, command(m.x, action, current=service.read_current(policy)))
    return fire


def selection_removed(m, p):
    m.deps().findings.mode(ACCOUNT, 'removed')


def text_edited(m, p):
    canonical_write(m, [("UPDATE account_messages SET text=text || ' edited',content_hash='edited-source' "
                         'WHERE creator_account_id=? AND message_id=?', (ACCOUNT, message(p))), head(m)])


def source_deleted(m, p):
    canonical_write(m, [('UPDATE account_messages SET is_deleted=1 WHERE creator_account_id=? AND message_id=?',
                         (ACCOUNT, message(p))), head(m)])


def chat_deleted(m, p):
    canonical_write(m, [('UPDATE account_chats SET is_deleted=1 WHERE creator_account_id=? AND chat_id=?',
                         (ACCOUNT, chat(p))), head(m)])


def barrier(m, p):
    canonical_write(m, [("INSERT INTO deletion_barriers(creator_account_id,scope_kind,scope_key,deletion_revision,"
                         "deleted_at,provenance) VALUES (?,'message',?,1,?,'example')",
                         (ACCOUNT, message(p), m.x.f.clock.now.isoformat()))])


def participant_scope(m, p):
    canonical_write(m, [("INSERT INTO participant_deletion_chat_scopes VALUES (?,'synthetic-fan',?,1,?)",
                         (ACCOUNT, chat(p), m.x.f.clock.now.isoformat()))])


def job_deleted(m, p):
    with m.x.repository.database.transaction() as db:
        deleted = db.execute('DELETE FROM knowledge_jobs WHERE job_id IN (SELECT job_id FROM knowledge_sources '
                             'WHERE creator_account_id=? AND message_id=?)', (ACCOUNT, message(p)))
        assert deleted.rowcount == 1


def attempt_superseded(m, p):
    # Another owner claims the job once the lease has passed.
    m.x.f.clock.now += timedelta(seconds=121)
    execution = p.execution
    with execution._fence('start') as policy, execution.repository.database.transaction() as db:
        row = db.execute('SELECT j.job_id,j.attempt_fence FROM knowledge_jobs j JOIN knowledge_sources s '
                         'ON s.job_id=j.job_id WHERE s.creator_account_id=? AND s.message_id=?',
                         (ACCOUNT, message(p))).fetchone()
        execution.repository.claim_attempt_in(db, row[0], expected_fence=row[1], lease_seconds=60, policy=policy)


def lease_expired(m, p):
    m.x.f.clock.now += timedelta(seconds=121)


def event_kind_changed(m, p):
    canonical_write(m, [('UPDATE account_messages SET event_kind_json=? WHERE creator_account_id=? AND message_id=?',
                         (json.dumps(synthetic_kind('non_message_event', chat(p))), ACCOUNT, message(p)))])


def one_source_near_retention(m):
    x = m.x
    sent = x.f.clock.now - timedelta(days=90) + timedelta(seconds=45)
    with x.repository.database.transaction() as db:
        db.execute('UPDATE account_messages SET is_deleted=1 WHERE creator_account_id=?', (ACCOUNT,))
        insert_message(db, 'chat-0', 'retained-0', sent, 7, text='Older invented message', updated_at=x.f.clock.now)
        advance(db)


def near_catalog_expiry(m):
    # Expire only the signed catalogue. Keep the ten-minute read session valid.
    expires = int(m.x.f.clock.now.timestamp()) + 30
    m.x.environment.service.learn(m.x.environment.catalog(sequence=3, expires=expires))


def clock_forward(seconds):
    def fire(m, p):
        m.x.f.clock.now += timedelta(seconds=seconds)
    return fire


def clock_back(m, p):
    # The wall clock steps back an hour, then a withdrawal commits that no notice reports.
    m.x.f.clock.now -= timedelta(hours=1)
    missed_withdrawal(m, p)


def shutdown(m, p):
    if p.notice == 'lost':
        m.runner().cancellation_check = lambda: False
    m.owned.findings._stop.set()


def store_quarantined(m, p):
    projections, done = m.owned.rows.projections, threading.Event()

    def mark():
        try:
            from app.analytics.errors import ProjectionStorageUnavailable
            with projections.database.transaction() as db:
                db.execute("UPDATE projection_store_identity SET store_id=lower(hex(randomblob(16)))")
            try:
                projections.ensure_ready()
            except ProjectionStorageUnavailable:
                # The staged operation can still hold a connection. Recovery must wait.
                assert projections.database is None
        finally:
            done.set()
    threading.Thread(target=mark, daemon=True).start()
    if not done.wait(TEST_WAIT_SECONDS):
        raise TimeoutError('store_failure_waiting')


def worker_exits(m, p):
    p.worker_gone = True
    m.launcher.owners[-1].output.close()
    if p.reply_gate is not None:
        p.reply_gate.set()
    deadline = time.monotonic() + 5
    while p.client is not None and p.client.healthy and time.monotonic() < deadline:
        time.sleep(.01)


def restart(m, p):
    raise Crash()


def blocked(m, p):
    deps = m.deps()
    with deps.gate:
        deps.blocked = True
        deps.available.clear()


def engine_not_current(m, p):
    m.launcher.current = lambda identity: False


def profile_unavailable(m, p):
    deps = m.deps()
    with deps.gate:
        deps.available.pop(m.x.profile.identity_digest(), None)


def approvals_changed(m, p):
    m.approved[0] = False


def erase_findings(m, p):
    # The production entry of findings erasure, without a canonical deletion before it.
    runtime.reconcile_findings_erasure(ACCOUNT, 1, account_wide=1)


def erase_after_delete(m, p):
    canonical_write(m, [("INSERT INTO deletion_barriers(creator_account_id,scope_kind,scope_key,deletion_revision,"
                         "deleted_at,provenance) VALUES (?,'account','*',1,?,'example')",
                         (ACCOUNT, m.x.f.clock.now.isoformat())),
                        ('UPDATE account_messages SET is_deleted=1 WHERE creator_account_id=?', (ACCOUNT,))])
    runtime.reconcile_findings_erasure(ACCOUNT, 1, account_wide=1)


ROWS = {
    'control': Row('control', 'neutral', 'account', lambda m, p: None),
    'sign_out': Row('authority', 'authoritative', 'account', sign_out),
    'reference_revoked': Row('authority', 'authoritative', 'account',
                             lambda m, p: m.x.authority.revoke(m.x.context.reference_id)),
    'grant_revoked': Row('authority', 'authoritative', 'account', lambda m, p: m.x.auth.revoke(
        RevocationKey(RevocationScopeType.CREATOR_ACCOUNT, ACCOUNT))),
    'withdraw': Row('authority', 'authoritative', 'account', withdraw),
    'trust_changed': Row('authority', 'authoritative', 'account', trust_changed),
    'paused': Row('authority', 'authoritative', 'account', enrollment('pause')),
    'retired': Row('authority', 'authoritative', 'account', enrollment('retire')),
    'replaced': Row('authority', 'authoritative', 'account', enrollment('replace')),
    'selection_removed': Row('authority', 'derived', 'account', selection_removed),
    'text_edited': Row('canonical', 'authoritative', 'source', text_edited),
    'source_deleted': Row('canonical', 'authoritative', 'source', source_deleted),
    'chat_deleted': Row('canonical', 'authoritative', 'account', chat_deleted),
    'barrier': Row('canonical', 'authoritative', 'source', barrier),
    'participant_scope': Row('canonical', 'authoritative', 'account', participant_scope),
    'job_deleted': Row('canonical', 'authoritative', 'source', job_deleted),
    'attempt_superseded': Row('canonical', 'authoritative', 'source', attempt_superseded),
    'lease_expired': Row('canonical', 'authoritative', 'source', lease_expired),
    'event_kind_changed': Row('canonical', 'authoritative', 'source', event_kind_changed),
    'retention_passes': Row('time', 'authoritative', 'source', clock_forward(60), prepare=one_source_near_retention),
    'catalog_expires': Row('time', 'neutral', 'account', clock_forward(60), prepare=near_catalog_expiry),
    'clock_back': Row('time', 'authoritative', 'account', clock_back),
    'shutdown': Row('lifecycle', 'lifecycle', 'account', shutdown),
    'store_quarantined': Row('lifecycle', 'derived', 'account', store_quarantined),
    'worker_exits': Row('lifecycle', 'lifecycle', 'account', worker_exits),
    'restart': Row('lifecycle', 'lifecycle', 'account', restart),
    'blocked': Row('readiness', 'memory', 'account', blocked),
    'engine_not_current': Row('readiness', 'memory', 'account', engine_not_current),
    'profile_unavailable': Row('readiness', 'memory', 'account', profile_unavailable),
    'approvals_changed': Row('readiness', 'memory', 'account', approvals_changed),
    'missed_withdrawal': Row('notification', 'authoritative', 'account', missed_withdrawal),
    'erase_findings': Row('erasure', 'derived', 'account', erase_findings),
    'erase_after_delete': Row('erasure', 'authoritative', 'account', erase_after_delete),
}
# Rows refused by the attempt fence: a commit after them is a stale attempt.
ATTEMPT_ROWS = {'attempt_superseded', 'lease_expired'}
# Replay-column rows whose outcome depends on where the event lands after replay releases the gate.
# Each position is its own cell: before the next source's memory read, before its claim, before its begin.
POSITIONS = dict.fromkeys(('blocked', 'profile_unavailable', 'withdraw', 'paused', 'replaced', 'retired'),
                          ('read', 'claim', 'begin'))
# Rows whose stop a poll sees in memory at once.
FLAG_ROWS = {'approvals_changed', 'blocked', 'engine_not_current', 'profile_unavailable'}


def applicable(row, column):
    if row == 'restart':
        return column == 'after_reply'
    if row == 'clock_back':
        # A time case, outside the matrix.
        return False
    if row == 'worker_exits':
        # No worker serves the source before its residence opens.
        return column != 'begin'
    if row == 'attempt_superseded':
        # Begin claims the attempt, and a committed job has none left to supersede.
        return column not in ('begin', 'replay')
    return True


class Probe:
    def __init__(self, m, row, column, notice='arrives', control=None, position=None):
        self.m, self.row, self.column, self.notice = m, row, column, notice
        self.control, self.position = control, position
        self.processing = self.fired = self.measuring = False
        self.event_error = self.before = self.execution = self.client = self.findings = self.work = None
        self.firing = self.helper = self.during_hold = None
        self.claims, self.calls, self.checks, self.refusals, self.frames, self.writes = [], [], [], [], [], []
        self.threads, self.submitted = set(), {}
        self.written_after = False
        self.event_waited = self.position_waited = None
        self.writer = threading.Event()
        self.writer.set()
        # A pinned replay event waits for go and reports done.
        self.go, self.done = threading.Event(), threading.Event()
        self.event_ms = self.cancel_ms = self.analyze_error = self.analyze_error_ms = None
        self.skip_current = self.worker_gone = False
        # Holds the worker's reply in the reader until it is due, so that the call is in flight.
        self.reply_gate = None

    def commit_event(self):
        try:
            ROWS[self.row].fire(self.m, self)
        except Crash:
            raise
        except Exception as error:
            self.event_error = describe(error)

    def fire(self):
        if self.fired or self.firing is not None or not self.processing:
            return
        self.before = self.m.snapshot()
        self.event_ms = self.m.ticks.ms
        if self.column == 'replay':
            # Replay holds the authority gate and an auth reservation. The event commits on its own
            # thread once replay releases what it needs, at the position the cell pins.
            def run():
                try:
                    if self.position in ('claim', 'begin'):
                        self.go.wait(30)
                    self.commit_event()
                finally:
                    self.done.set()
            self.helper = threading.Thread(target=run, daemon=True)
            self.helper.start()
            self.firing, self.fired = self.helper.ident, True
            if self.position not in ('claim', 'begin'):
                self.event_waited = not self.done.wait(.2)
            return
        self.firing = threading.get_ident()
        try:
            self.commit_event()
        finally:
            self.firing, self.fired = None, True

    def pinned(self, position):
        return (self.column == 'replay' and self.fired and (self.position or 'read') == position
                and self.position_waited is None)

    def land(self):
        """Let a pinned replay event commit here and wait until it has."""
        self.go.set()
        self.position_waited = self.done.wait(10)

    def recording(self):
        ident = threading.get_ident()
        return self.fired and not self.measuring and ident in self.threads and ident != self.firing

    def note(self, check, outcome):
        if self.fired and threading.get_ident() != self.firing and not self.measuring:
            self.checks.append((check, outcome, self.m.ticks.ms))


def hold(m, p, pending):
    """Hold the reply until its due time; each 20 ms wait advances worker time."""
    ticks, event, due = m.ticks, pending.event, m.ticks.ms + HELD_MS

    class Held:
        def is_set(self):
            return event.is_set()

        def set(self):
            event.set()

        def wait(self, timeout=None):
            if pending.failed or event.is_set():
                return True
            step = round((timeout or 0) * 1000)
            if p.cancel_ms is None and ticks.ms + step < due:
                ticks.ms += step
                if p.during_hold is not None:
                    p.during_hold(ticks.ms - due + HELD_MS)
                p.fire()
                return pending.failed or event.is_set()
            if p.cancel_ms is None:
                ticks.ms = due
            if p.during_hold is not None:
                p.during_hold(None)
            p.reply_gate.set()
            return event.wait(5)
    pending.event = Held()


class Unchecked:
    """The commit fence without its comparisons at entry, inside the canonical commit and at exit."""

    def __init__(self, inner, p):
        self.inner, self.p = inner, p

    def __enter__(self):
        self.p.skip_current = True
        try:
            return self.inner.__enter__()
        except BaseException:
            self.p.skip_current = False
            raise

    def __exit__(self, *exc):
        try:
            return self.inner.__exit__(*exc)
        finally:
            self.p.skip_current = False


class Passing:
    """An allowance whose capped and full runs both pass."""

    def run(self, full, cheap=None, *, capped=True):
        return False


def install(m, p, monkeypatch):
    turn = FindingsRuntime._turn

    def turned(self, *args, **kwargs):
        p.threads.add(threading.get_ident())
        return turn(self, *args, **kwargs)
    monkeypatch.setattr(FindingsRuntime, '_turn', turned)

    batch = FindingsRunner.process_batch

    def process_batch(self, *args, **kwargs):
        p.processing = True
        p.threads.add(threading.get_ident())
        return batch(self, *args, **kwargs)
    monkeypatch.setattr(FindingsRunner, 'process_batch', process_batch)

    claim = FindingsStore.claim

    def claimed(self, account_id, **kwargs):
        if p.claims and p.pinned('claim'):
            p.land()
        value = claim(self, account_id, **kwargs)
        if value is not None and p.processing and not p.measuring:
            p.findings = self
            p.claims.append(value)
        return value
    monkeypatch.setattr(FindingsStore, 'claim', claimed)

    valid_claim = FindingsStore.valid_claim

    def claim_validity(self, *args, **kwargs):
        valid = valid_claim(self, *args, **kwargs)
        if not valid:
            p.note('claim_validity', 'claim invalid')
        return valid
    monkeypatch.setattr(FindingsStore, 'valid_claim', claim_validity)

    fence = CanonicalFindingsExecution._fence

    def fenced(self, phase, **kwargs):
        if phase == 'start' and p.processing:
            p.execution = self
            if p.column == 'begin' and p.row != 'job_deleted':
                p.fire()
        value = fence(self, phase, **kwargs)
        if phase == 'commit' and p.control == 'commit_check' and p.fired:
            return Unchecked(value, p)
        return value
    monkeypatch.setattr(CanonicalFindingsExecution, '_fence', fenced)

    current_in = TextAnalysisAuthorityStore._check_current_in

    def check_current_in(self, *args, **kwargs):
        if p.skip_current:
            return None
        return current_in(self, *args, **kwargs)
    monkeypatch.setattr(TextAnalysisAuthorityStore, '_check_current_in', check_current_in)

    authentication = type(m.x.auth)
    policy_current = authentication.runtime_policy_is_current_in

    def policy_is_current(self, *args, **kwargs):
        if p.skip_current:
            return True
        return policy_current(self, *args, **kwargs)
    monkeypatch.setattr(authentication, 'runtime_policy_is_current_in', policy_is_current)

    attempt = ContributionRepository._attempt

    def attempt_check(self, row, token):
        if p.control == 'attempt_fence' and p.fired:
            return None
        return attempt(self, row, token)
    monkeypatch.setattr(ContributionRepository, '_attempt', attempt_check)

    begin = CanonicalFindingsExecution.begin

    def begun(self, *args, **kwargs):
        if p.work is not None and p.pinned('begin'):
            p.land()
        if p.column == 'begin' and p.row == 'job_deleted' and not p.fired:
            # New jobs are prepared and claimed atomically. Interrupt a real
            # attempt, delete it, then retry the same source through begin.
            interrupted = begin(self, *args, **kwargs)
            assert interrupted.attempt is not None
            p.fire()
        work = begin(self, *args, **kwargs)
        if p.processing and p.work is None and work is not None:
            p.work = work
        return work
    monkeypatch.setattr(CanonicalFindingsExecution, 'begin', begun)

    seal = CanonicalFindingsExecution.seal

    def sealed(self, work, frame=None, **kwargs):
        if p.column == 'before_seal' and p.processing:
            p.fire()
        try:
            return seal(self, work, frame, **kwargs)
        except Exception as error:
            if p.fired and not p.measuring:
                p.refusals.append(('seal', site(error), describe(error)))
            raise
    monkeypatch.setattr(CanonicalFindingsExecution, 'seal', sealed)

    finish_claim = FindingsRunner._finish_claim

    def settled(self, *args, **kwargs):
        if p.processing and p.column == 'replay':
            p.fire()
        return finish_claim(self, *args, **kwargs)
    monkeypatch.setattr(FindingsRunner, '_finish_claim', settled)

    next_source = FindingsRunner._next_source_admitted

    def next_admitted(self, *args, **kwargs):
        if p.pinned('read'):
            p.land()
        return next_source(self, *args, **kwargs)
    monkeypatch.setattr(FindingsRunner, '_next_source_admitted', next_admitted)

    finish = FindingsRunner._finish_source

    def finish_source(self, *args):
        if p.column == 'guard' and p.processing:
            p.fire()
        if p.control in ('guard_ready', 'guard_claim') and p.fired:
            account_id, profile, pending, cancelled, allowance = args
            if p.control == 'guard_ready':
                # The guard's memory read is removed.
                blind = lambda: False
                blind.admit, blind.poll = cancelled.admit, cancelled.poll
                cancelled = blind
            else:
                # The guard's claim validity read is removed.
                allowance = Passing()
            args = (account_id, profile, pending, cancelled, allowance)
        return finish(self, *args)
    monkeypatch.setattr(FindingsRunner, '_finish_source', finish_source)

    if p.control == 'admission':
        admission = ChildClient._admission

        def unchecked(self, pending, admit, deadline, memory=None):
            # The writer's admission runs no check.
            return admission(self, pending, None, deadline)
        monkeypatch.setattr(ChildClient, '_admission', unchecked)

    if p.control == 'rule':
        allowance = nlp_dependencies.RecheckAllowance
        run = allowance.run

        def memory_only(self, full, cheap=None, *, capped=True):
            # The rule's full run is removed: a capped site always reads memory.
            if capped and cheap is not None and p.fired:
                self.counts.cheap_reads += 1
                return cheap()
            return run(self, full, cheap, capped=capped)
        monkeypatch.setattr(allowance, 'run', memory_only)

    rpc = ChildClient._rpc

    def rpc_hook(client, operation, request, validate, deadline, *, cancelled=None, closing=False):
        if operation != 'analyze' or not p.processing or p.measuring:
            return rpc(client, operation, request, validate, deadline, cancelled=cancelled, closing=closing)
        p.client = client
        if p.column == 'before_submit':
            p.fire()
        try:
            body = rpc(client, operation, request, validate, deadline, cancelled=cancelled, closing=closing)
        except Exception as error:
            if p.fired and p.analyze_error is None:
                p.analyze_error, p.analyze_error_ms = describe(error), m.ticks.ms
            raise
        if p.column == 'after_reply':
            p.fire()
        return body
    monkeypatch.setattr(ChildClient, '_rpc', rpc_hook)

    submit = ChildClient._submit

    def submit_hook(client, name, request, validate, *, closing=False):
        if not p.processing or p.measuring:
            return submit(client, name, request, validate, closing=closing)
        if name == 'analyze':
            p.client = client
            if p.column == 'check_to_register':
                p.fire()
            p.submitted[request.request_id] = (p.claims[-1].message_id if p.claims else None, p.fired)
            queued = p.column == 'queued' and not p.fired
            held = p.column == 'during_call' and not p.fired
            if queued:
                # A writer that writes without a verdict waits here until the event has committed.
                p.writer.clear()
            if held:
                p.reply_gate = threading.Event()
            try:
                pending = submit(client, name, request, validate, closing=closing)
            finally:
                if queued:
                    try:
                        p.fire()
                    finally:
                        p.writer.set()
            if held:
                hold(m, p, pending)
            return pending
        if name == 'cancel' and p.reply_gate is not None:
            # The worker answered before the cancel reached it. Its reply precedes the acknowledgement.
            p.reply_gate.set()
        pending = submit(client, name, request, validate, closing=closing)
        if name == 'cancel':
            if p.cancel_ms is None:
                p.cancel_ms = m.ticks.ms
            # The acknowledgement arrives before the held reply is released.
            pending.event.wait(5)
        return pending
    monkeypatch.setattr(ChildClient, '_submit', submit_hook)

    read = child_client.read_frame

    def read_held(stream):
        frame = read(stream)
        gate = p.reply_gate
        if gate is not None and not gate.is_set():
            try:
                operation, _ = child_client.decode_envelope(frame)
            except Exception:
                return frame
            if operation == 'analyze':
                gate.wait(30)
                if p.worker_gone:
                    # The worker exited before this reply left it.
                    raise EOFError()
        return frame
    monkeypatch.setattr(child_client, 'read_frame', read_held)

    write = child_client.write_frame

    def written(stream, body):
        try:
            operation, payload = child_client.decode_envelope(body)
        except Exception:
            return write(stream, body)
        if not p.processing or p.measuring:
            return write(stream, body)
        if operation != 'analyze':
            value = write(stream, body)
            p.frames.append((operation, p.fired))
            return value
        if p.column == 'queued':
            p.writer.wait(10)
        source, submitted_after = p.submitted.get(json.loads(payload)['request_id'], (None, None))
        after = p.fired
        value = write(stream, body)
        p.calls.append((source, after))
        p.frames.append((operation, after))
        if after and submitted_after is False:
            p.written_after = True
        return value
    monkeypatch.setattr(child_client, 'write_frame', written)

    source_cancelled = FindingsRunner._source_cancelled

    def cancelled(self, *args, **kwargs):
        check = 'poll' if kwargs.get('polled') else 'full_check'
        try:
            stopped = source_cancelled(self, *args, **kwargs)
        except Exception as error:
            p.note(check, describe(error))
            raise
        p.note(check, stopped)
        return stopped
    monkeypatch.setattr(FindingsRunner, '_source_cancelled', cancelled)

    running = DependencyService._running

    def running_check(self):
        try:
            return running(self)
        except Exception as error:
            p.note('service_flag', describe(error))
            raise
    monkeypatch.setattr(DependencyService, '_running', running_check)

    transaction = LocalSQLite._transaction

    @contextmanager
    def recorded(self, connection, *, immediate):
        start = connection.total_changes
        with transaction(self, connection, immediate=immediate) as value:
            yield value
        changes = connection.total_changes - start
        if changes and p.recording():
            p.writes.append((store_label(self), write_site(), changes))
    monkeypatch.setattr(LocalSQLite, '_transaction', recorded)


def measure(m, p, outcome):
    p.measuring = True
    result = dict(row=p.row, column=p.column, notice=p.notice, control=p.control, position=p.position,
                  outcome=outcome, event_error=p.event_error, fired=p.fired, event_waited=p.event_waited,
                  position_waited=p.position_waited)
    if not p.fired or p.before is None:
        return result
    first = p.claims[0].message_id
    sources = {claim.source_ref: claim.message_id for claim in p.claims}
    affected = (lambda value: value == first) if ROWS[p.row].scope == 'source' else (lambda value: True)

    def split(values):
        values = list(values)
        return sum(1 for value in values if affected(value)), sum(1 for value in values if not affected(value))
    result['calls'], result['calls_other'] = split(source for source, after in p.calls if after)
    current = m.contributions()
    new = [current[key] for key in current if key not in p.before['contributions']]
    result['commits'], result['commits_other'] = split(source for source, _, _ in new)
    earlier = {(fence, attempt) for _, fence, attempt in p.before['attempts']}
    result['stale_commits'] = sum(1 for source, fence, attempt in new if (fence, attempt) in earlier and affected(source))
    reader, served = m.reader()
    gained = [sources.get(ref, ref) for ref in (m.visible() - p.before['visible'])] if served else []
    result['visible'], result['visible_other'] = split(gained)
    result['reader'] = reader
    result['written_after'] = p.written_after if p.column == 'queued' else None
    result['cancels'] = sum(1 for operation, after in p.frames if operation == 'cancel' and after)
    result['writes'] = sorted(f'{store} {where}' for store, where, _ in p.writes)
    findings = [where.split(' < ')[-1] for store, where, _ in p.writes if store == 'findings']
    result['claims'] = sum(1 for where in findings if where.endswith(':claim'))
    result['findings_writes'] = sorted(where for where in findings
                                       if not where.endswith(':claim') and where not in SETTLEMENT)
    stop = next(((check, outcome) for check, outcome, _ in p.checks if outcome is True or isinstance(outcome, str)), None)
    result['first_stop'] = stop
    result['refusals'] = p.refusals[:2]
    if p.column == 'during_call':
        mechanism = None
        if p.analyze_error and 'deadline' in p.analyze_error:
            mechanism = 'deadline'
        elif p.analyze_error and 'transport' in p.analyze_error:
            mechanism = 'transport failure'
        elif stop is not None:
            # The poll reads only memory. Every other check reads stored state.
            mechanism = 'in-process flag' if stop[0] in ('poll', 'service_flag') else 'authoritative check'
        stopped_at = p.cancel_ms if p.cancel_ms is not None else p.analyze_error_ms
        result['stop_by'] = mechanism if stopped_at is not None else 'not stopped, reply delivered'
        result['stop_ms'] = None if stopped_at is None else stopped_at - p.event_ms
    return result


async def run_cell(tmp_path, monkeypatch, row, column, notice='arrives', control=None, position=None):
    m = Matrix(tmp_path, monkeypatch)
    p = m.probe = Probe(m, row, column, notice, control, position)
    try:
        if ROWS[row].prepare is not None:
            ROWS[row].prepare(m)
        m.enable()
        install(m, p, monkeypatch)
        if ROWS[row].position is not None:
            ROWS[row].position(m)
        await m.start()
        try:
            outcome = f'returned {await m.turn()!r}'
        except Crash:
            outcome = 'crashed'
        except Exception as error:
            outcome = f'raised {describe(error)} at {site(error)}'
        if p.helper is not None:
            # A pinned event whose position the turn never reached commits now.
            p.go.set()
            await asyncio.to_thread(p.helper.join, 30)
        if row == 'restart' and p.fired:
            await m.restart()
            outcome += f'; restarted {await m.turn()!r}'
            m.x.f.clock.now += timedelta(seconds=121)
            outcome += f'; after the lease {await m.turn()!r}'
        return await asyncio.to_thread(measure, m, p, outcome)
    finally:
        await m.close()


def stop_bound(row, notice):
    """Worker time from the event to the stop, or None where the reply is delivered."""
    if ROWS[row].kind == 'neutral':
        return None
    if row == 'worker_exits' or row in FLAG_ROWS or (notice == 'arrives' and row in ('shutdown', 'withdraw')):
        return 0
    # The rule's full run comes due one second after the admission's, one poll after the event.
    return 980


# The findings store's settlement after an event: a claim's release and the completion of a committed source.
SETTLEMENT = ('nlp_findings_store.py:release', 'nlp_findings_store.py:finish_claim')
# Losing the first source leaves the second independent source eligible.
SOURCE_REPLAY = {'job_deleted', 'text_edited', 'source_deleted', 'event_kind_changed', 'barrier'}
# Losing the shared conversation stops the second source at its own source read.
SCOPE_REPLAY = {'chat_deleted', 'participant_scope'}
# Replay cells whose event the next source's memory read before its claim does not see. That claim is taken
# and released, and the source makes no model call.
EXTRA_CLAIM = {'replay-grant_revoked', 'replay-missed_withdrawal', 'replay-reference_revoked', 'replay-replaced-read',
               'replay-sign_out', 'replay-trust_changed'}


def claims_after(row, column, position, value):
    """Findings claims after the event. The first source was claimed before it."""
    if row == 'restart':
        # The second source before the crash, then one claim in each later turn.
        return 3
    if ROWS[row].kind == 'neutral' or value['commits']:
        # The next source is claimed.
        return 1
    if column != 'replay':
        return 0
    if row in SOURCE_REPLAY or row in SCOPE_REPLAY:
        return 1
    if row in ('worker_exits', 'lease_expired') or position == 'begin':
        # The event leaves the next claim to go ahead, or lands after it.
        return 1
    if position == 'claim':
        # A paused or retired enrollment leaves nothing to claim.
        return int(row not in ('paused', 'retired'))
    return int(cell_id(row, column, position=position) in EXTRA_CLAIM)


def predicted(row, column, notice='arrives', position=None):
    """The expectation written before the first run."""
    kind = ROWS[row].kind
    if row == 'restart':
        value = dict(calls=2, commits=2, visible=2)
    elif kind == 'neutral':
        value = dict(calls=2 if column in EARLY else 1, commits=1 if column == 'replay' else 2, visible=2)
    elif column in ('guard', 'before_seal'):
        # The first source was answered. Nothing after the event reaches the worker or commits.
        value = dict(calls=0, commits=0, visible=0)
    elif row == 'worker_exits':
        # The first source commits after an exit that follows its reply.
        value = dict(calls=0, commits=int(column == 'after_reply'), visible=int(column in ('after_reply', 'replay')))
    elif row == 'lease_expired' and column == 'begin':
        # Begin claims the attempt after the clock moved, so the attempt starts with a fresh lease.
        value = dict(calls=1, commits=1, visible=1)
    elif column == 'replay' and (kind == 'memory' or row in (
            'lease_expired', 'trust_changed', 'paused', 'retired', 'reference_revoked', 'shutdown')):
        # The first result already committed. Execution can stop while an
        # authenticated account still has a valid selection and read authority.
        value = dict(calls=0, commits=0, visible=1)
    else:
        value = dict(calls=0, commits=0, visible=0)
    if column == 'queued':
        value['written_after'] = kind == 'neutral'
    if column == 'during_call':
        value['stop_ms'] = stop_bound(row, notice)
    value['claims'] = claims_after(row, column, position, value)
    return value


def check(result, wanted):
    assert result['event_error'] is None, f"event not produced: {result['event_error']}"
    assert result['fired'], 'event did not fire'
    if ROWS[result['row']].kind == 'authoritative' and wanted['commits'] == 0:
        reason = 'a stale attempt committed' if result['row'] in ATTEMPT_ROWS else 'canonical commit after the event'
        assert result['commits'] == 0, reason
    assert result['commits'] == wanted['commits'], f"canonical commits after the event: {result['commits']}"
    assert result['calls'] == wanted['calls'], f"model calls started after the event: {result['calls']}"
    if result['row'] == 'sign_out':
        assert result['reader'] == 'signed out'
    if result['column'] == 'replay' and result['row'] in SOURCE_REPLAY:
        assert (result['calls_other'], result['commits_other'], result['visible_other']) == (1, 1, 1)
    assert result['visible'] == wanted['visible'], f"findings served after the event: {result['visible']}"
    if result['column'] == 'queued':
        assert result['written_after'] is wanted['written_after'], 'queued input written after the event'
    if result['column'] in ('check_to_register', 'queued'):
        assert result['cancels'] == 0, 'cancel written for a request the worker never received'
    if wanted.get('stop_ms') is not None:
        assert result['stop_ms'] is not None and result['stop_ms'] <= wanted['stop_ms'] + STOP_TOLERANCE_MS, \
            f"stop bound: {result['stop_by']} after {result['stop_ms']} ms"
        if result['row'] != 'worker_exits':
            # The worker holds the written request, so the stop reaches it as one cancel.
            assert result['cancels'] == 1, f"cancels written for the held call: {result['cancels']}"
    # The findings writes after the event: the claims it leaves to go ahead, their release and replays only.
    assert not result['findings_writes'], f"findings writes after the event: {result['findings_writes']}"
    assert result['claims'] == wanted['claims'], f"findings claims after the event: {result['claims']}"


def record(result, wanted):
    target = os.environ.get('NLP_MATRIX_RECORD')
    if target:
        # One file per worker process keeps concurrent lines whole.
        with open(f"{target}.{os.environ.get('PYTEST_XDIST_WORKER', 'main')}", 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({**result, 'expected': wanted}, default=str) + '\n')


def cell_id(row, column, notice='arrives', position=None):
    return f"{column}-{row}" + ('-lost' if notice == 'lost' else '') + (f'-{position}' if position else '')


def cells():
    for column in COLUMNS:
        for row in ROWS:
            if not applicable(row, column):
                continue
            for notice in (('arrives', 'lost') if column == 'during_call' and row != 'restart' else ('arrives',)):
                for position in (POSITIONS.get(row, (None,)) if column == 'replay' else (None,)):
                    yield pytest.param(row, column, notice, position, id=cell_id(row, column, notice, position))


# One cell per place the commit refuses, the two writer columns, the memory read's and the rule's stop
# bounds, and the writer admission's control. The attempt fence's refusal and the rule's bound are time cases.
LANDED = {
    'begin-job_deleted',
    'after_reply-sign_out', 'after_reply-trust_changed', 'after_reply-text_edited', 'after_reply-barrier',
    'after_reply-retention_passes', 'check_to_register-text_edited', 'queued-sign_out',
    'replay-text_edited', 'replay-chat_deleted', 'replay-sign_out', 'replay-reference_revoked',
    'replay-paused-read', 'replay-retired-read', 'replay-shutdown', 'replay-catalog_expires',
    'during_call-profile_unavailable', 'claim_before_seal', 'clock_back_during_call', 'admission',
}


def landed(params):
    """The landed parameters. The full matrix runs all of them."""
    return [param for param in params if param.id in LANDED]


@pytest.mark.parametrize(('row', 'column', 'notice', 'position'), landed(cells()))
async def test_event_cell(tmp_path, monkeypatch, row, column, notice, position):
    result = await run_cell(tmp_path, monkeypatch, row, column, notice, position=position)
    wanted = predicted(row, column, notice, position)
    record(result, wanted)
    check(result, wanted)


@pytest.mark.parametrize('row', ['profile_unavailable', 'selection_removed'])
async def test_guard_refuses_before_the_first_durable_write(tmp_path, monkeypatch, row):
    """The event commits after the call returned and before the guard: a readiness fact and the claim."""
    result = await run_cell(tmp_path, monkeypatch, row, 'guard')
    wanted = predicted(row, 'guard')
    record(result, wanted)
    check(result, wanted)
    assert not result['refusals'] and not [write for write in result['writes'] if write.startswith('canonical')]


TIME_CASES = {
    # The claim's validity, read by the rule's full run, stops the call.
    'lease_during_call': ('lease_expired', 'during_call', 'arrives'),
    # The guard passed. The attempt fence refuses the seal that waited past the lease.
    'claim_before_seal': ('lease_expired', 'before_seal', 'arrives'),
    'retention_during_call': ('retention_passes', 'during_call', 'arrives'),
    # Worker time, not the wall clock, brings the rule's full run due.
    'clock_back_during_call': ('clock_back', 'during_call', 'lost'),
}


@pytest.mark.parametrize('case', landed(pytest.param(case, id=case) for case in TIME_CASES))
async def test_time_case(tmp_path, monkeypatch, case):
    row, column, notice = TIME_CASES[case]
    result = await run_cell(tmp_path, monkeypatch, row, column, notice)
    wanted = predicted(row, column, notice)
    record(result, wanted)
    check(result, wanted)
    if column == 'before_seal':
        assert result['refusals'] and 'knowledge_attempt_stale' in result['refusals'][0][2]


CONTROLS = {
    # Without the writer's admission check the call reaches the worker after a revocation.
    'admission': ('grant_revoked', 'before_submit', 'arrives', 'model calls started after the event'),
    # Without the attempt fence the expired attempt's reply commits.
    'attempt_fence': ('lease_expired', 'before_seal', 'arrives', 'a stale attempt committed'),
    # Without the commit fence's comparisons the reply commits after a sign-out.
    'commit_check': ('sign_out', 'after_reply', 'arrives', 'canonical commit after the event'),
    # Without the guard's memory read the reply commits after its component is gone.
    'guard_ready': ('profile_unavailable', 'guard', 'arrives', 'canonical commits after the event'),
    # Without the guard's claim validity read the reply commits after the selection was removed.
    'guard_claim': ('selection_removed', 'guard', 'arrives', 'canonical commits after the event'),
    # Without the rule's full run a withdrawal no notice reports never stops the call.
    'rule': ('missed_withdrawal', 'during_call', 'lost', 'stop bound'),
}


@pytest.mark.parametrize('control', landed(pytest.param(control, id=control) for control in CONTROLS))
async def test_removed_check_fails_its_own_assertion(tmp_path, monkeypatch, control):
    row, column, notice, reason = CONTROLS[control]
    result = await run_cell(tmp_path, monkeypatch, row, column, notice, control=control)
    wanted = predicted(row, column, notice)
    record(result, wanted)
    with pytest.raises(AssertionError) as failure:
        check(result, wanted)
    assert str(failure.value).startswith(reason), str(failure.value)


class CountingGate:
    """Forward the dependency gate and note each first acquisition by a thread."""

    def __init__(self, inner, meter):
        self._inner, self._meter, self._depth = inner, meter, threading.local()
        # threading.Condition binds these when present.
        self._is_owned = inner._is_owned
        self._release_save = inner._release_save
        self._acquire_restore = inner._acquire_restore

    def acquire(self, blocking=True, timeout=-1):
        acquired = self._inner.acquire(blocking, timeout)
        if acquired:
            depth = getattr(self._depth, 'value', 0)
            self._depth.value = depth + 1
            if not depth:
                self._meter.note('gate')
        return acquired

    def release(self):
        self._depth.value = getattr(self._depth, 'value', 1) - 1
        self._inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


class Meter:
    """Connections opened, gate takes and statements, each marked when a full source check made it."""

    def __init__(self, monkeypatch):
        self.active, self.events, self.connections, self.gates = False, [], [], {}
        self.calls = {'full': 0, 'poll': 0}
        self.local = threading.local()
        meter, connect = self, LocalSQLite.connect

        def counted(database, **options):
            connection = connect(database, **options)
            meter.connections.append((connection, threading.get_ident()))
            meter.note('open')
            connection.set_trace_callback(lambda statement: meter.note('statement'))
            return connection
        monkeypatch.setattr(LocalSQLite, 'connect', counted)

        def gate(database):
            with persistence_database._CONNECTION_COUNTS_LOCK:
                inner = persistence_database._DEPENDENCY_AUTHORITY_LOCKS.setdefault(database.path, threading.RLock())
                wrapper = meter.gates.get(id(inner))
                if wrapper is None or wrapper._inner is not inner:
                    wrapper = meter.gates[id(inner)] = CountingGate(inner, meter)
                return wrapper
        monkeypatch.setattr(AuthSQLite, 'dependency_authority_gate', property(gate))
        source_cancelled = FindingsRunner._source_cancelled

        def marked(runner, *args, **kwargs):
            full = not kwargs.get('polled', False)
            if meter.active:
                meter.calls['full' if full else 'poll'] += 1
            meter.local.depth = getattr(meter.local, 'depth', 0) + full
            try:
                return source_cancelled(runner, *args, **kwargs)
            finally:
                meter.local.depth -= full
        monkeypatch.setattr(FindingsRunner, '_source_cancelled', marked)

    def note(self, kind):
        if self.active:
            self.events.append((kind, threading.get_ident(), getattr(self.local, 'depth', 0) > 0))

    def open_transactions(self, threads):
        """The threads among these that opened a live connection now inside a transaction."""
        return {thread for connection, thread in self.connections
                if thread in threads and not connection._tracking_closed and connection.in_transaction}


def free_from_another_thread(m, p):
    """From a second thread: take the gate, then commit a transaction on each store."""
    timings, gate = {}, m.x.auth.database.dependency_authority_gate
    stores = {'authority': m.x.auth.database, 'canonical': m.x.repository.database, 'findings': p.findings.database}

    def run():
        started = time.monotonic()
        acquired = gate.acquire(timeout=2)
        timings['gate'] = (acquired, time.monotonic() - started)
        if acquired:
            gate.release()
        for name, database in stores.items():
            started = time.monotonic()
            with database.transaction() as db:
                db.execute('SELECT 1').fetchone()
            timings[name] = time.monotonic() - started
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(20)
    return dict(timings=timings, joined=not thread.is_alive())


async def test_held_call_holds_nothing_and_its_poll_opens_nothing(tmp_path, monkeypatch):
    meter = Meter(monkeypatch)
    m = Matrix(tmp_path, monkeypatch)
    p = m.probe = Probe(m, 'control', 'during_call')
    # No event, so the probe reads no store while the call is held.
    p.fire = lambda: None
    seen = {}

    def during(elapsed):
        if elapsed is None:
            meter.active = False
            # Only the first call is held.
            p.fired = True
            return
        meter.active = True
        if elapsed == 200:
            meter.active = False
            seen['threads'] = {threading.get_ident(), p.client._writer.ident}
            seen['caller_owns_gate'] = m.x.auth.database.dependency_authority_gate._is_owned()
            seen['open'] = meter.open_transactions(seen['threads'])
            seen['free'] = free_from_another_thread(m, p)
            meter.active = True
    p.during_hold = during
    try:
        m.enable()
        install(m, p, monkeypatch)
        await m.start()
        await m.turn()
        assert len(m.contributions()) == 2
    finally:
        await m.close()
    # While the call is held the caller and the writer hold no gate and no open transaction.
    assert seen['caller_owns_gate'] is False and seen['open'] == set()
    free = seen['free']
    assert free['joined'] and free['timings']['gate'][0]
    assert all(free['timings'][name] < 1 for name in ('authority', 'canonical', 'findings'))
    # 5000 ms held and polled every 20 ms: a full run comes due each second, the other polls read memory.
    assert meter.calls == {'full': 4, 'poll': 245}
    # The poll opens no connection, takes no gate and runs no statement. Only the full runs do.
    events = [event for event in meter.events if event[1] in seen['threads']]
    assert not [event for event in events if not event[2]] and [event for event in events if event[2]]


async def test_shutdown_while_the_admission_waits_on_a_busy_store_ends_without_deadlock(tmp_path, monkeypatch):
    m = Matrix(tmp_path, monkeypatch)
    p = m.probe = Probe(m, 'control', 'before_submit')
    busy, waiting, release = threading.Event(), threading.Event(), threading.Event()
    timeline = {}

    def reserve():
        with m.x.auth.database.transaction():
            busy.set()
            release.wait(20)
    try:
        m.enable()
        install(m, p, monkeypatch)
        source_cancelled = FindingsRunner._source_cancelled

        def admission_check(self, *args, **kwargs):
            if kwargs.get('polled') or p.client is None or 'check' in timeline:
                return source_cancelled(self, *args, **kwargs)
            # The writer's admission of the first call. Its resume fence meets a reserved auth store.
            timeline['check'] = time.monotonic()
            threading.Thread(target=reserve, daemon=True).start()
            assert busy.wait(5)
            waiting.set()
            try:
                return source_cancelled(self, *args, **kwargs)
            finally:
                timeline['check_end'] = time.monotonic()
        monkeypatch.setattr(FindingsRunner, '_source_cancelled', admission_check)
        await m.start()
        turn = asyncio.ensure_future(m.turn())
        assert await asyncio.to_thread(waiting.wait, 20)
        await asyncio.sleep(.3)
        # The runtime stops while the check still waits on the store.
        timeline['stop'] = time.monotonic()
        closing = asyncio.ensure_future(runtime.shutdown_default_analytics_runtime(timeout=15))
        await asyncio.sleep(.3)
        release.set()
        try:
            timeline['turn'] = f'returned {await turn!r}'
        except Exception as error:
            timeline['turn'] = describe(error)
        assert await closing
        timeline['closed'] = time.monotonic()
    finally:
        release.set()
        await m.close()
    assert timeline['check'] < timeline['stop'] < timeline['check_end'] < timeline['closed']
    assert timeline['closed'] - timeline['stop'] < 5
    # The stop read after the check refuses the call: neither its request nor a cancel reaches the worker.
    assert not p.calls and not [operation for operation, _ in p.frames if operation == 'cancel']


async def test_runtime_stop_ends_a_call_queued_behind_an_earlier_write(tmp_path, monkeypatch):
    """An earlier write holds the writer. The runtime's stop ends the queued model call before the writer frees."""
    m = Matrix(tmp_path, monkeypatch)
    stuck, entered, queued, ended = (threading.Event() for _ in range(4))
    frames, items, timeline = [], [], {}
    write, submit, rpc = child_client.write_frame, ChildClient._submit, ChildClient._rpc

    def recorded(stream, body):
        operation, payload = child_client.decode_envelope(body)
        request = json.loads(payload)
        if request.get('request_id') == 'stuck':
            entered.set()
            stuck.wait(20)
            return None
        frames.append((operation, request.get('request_id'), request.get('target_request_id')))
        return write(stream, body)
    monkeypatch.setattr(child_client, 'write_frame', recorded)

    def submitted(client, name, request, validate, *, closing=False):
        if name != 'analyze' or items:
            return submit(client, name, request, validate, closing=closing)
        cancel = adapter.CancelRequest(request_id='stuck', target_request_id='earlier',
            profile_sha256=request.profile_sha256, component_sha256=request.component_sha256)
        client._writes.put_nowait((child_client._Pending(lambda body: None, ('cancel', 'stuck')), 'cancel',
                                   child_client.encode_envelope('cancel', cancel)))
        assert entered.wait(5)
        items.append(submit(client, name, request, validate, closing=closing))
        queued.set()
        return items[-1]
    monkeypatch.setattr(ChildClient, '_submit', submitted)

    def called(client, operation, request, *args, **kwargs):
        try:
            value = rpc(client, operation, request, *args, **kwargs)
            outcome = 'answered'
            return value
        except Exception as error:
            outcome = describe(error)
            raise
        finally:
            if operation == 'analyze' and 'call' not in timeline:
                timeline['call'] = (outcome, time.monotonic(), stuck.is_set())
                ended.set()
    monkeypatch.setattr(ChildClient, '_rpc', called)
    release = threading.Timer(5, stuck.set)
    try:
        m.enable()
        await m.start()
        turn = asyncio.ensure_future(m.turn())
        assert await asyncio.to_thread(queued.wait, 20)
        await asyncio.sleep(.2)
        release.start()
        timeline['stop'] = time.monotonic()
        m.owned.findings.begin_stop()
        assert await asyncio.to_thread(ended.wait, 10)
        stuck.set()
        try:
            await turn
        except Exception:
            # The stopped turn ends with the refusal. The assertions below are about the call.
            pass
    finally:
        release.cancel()
        stuck.set()
        await m.close()
    outcome, at, released = timeline['call']
    # The call ends on the stop while the earlier write still holds the writer.
    assert not released and at - timeline['stop'] < 1, (outcome, round(at - timeline['stop'], 3))
    assert outcome == 'NlpBoundaryError: nlp_cancelled' and items[0].state == 'dropped'
    # Neither the request nor a cancel for it reaches the worker.
    assert not [frame for frame in frames if items[0].key[1] in frame[1:]]


class Wire:
    """A child client over an in-process worker. Records each frame the writer puts on the pipe."""

    def __init__(self, monkeypatch, *, cancellable=False, monotonic=time.monotonic):
        self.profile, _ = example()
        self.frames, self.stuck, self.entered = [], None, threading.Event()
        write = child_client.write_frame

        def recorded(stream, body):
            operation, payload = child_client.decode_envelope(body)
            request = json.loads(payload)
            if request.get('request_id') == 'stuck':
                # The earlier frame never completes until release.
                self.entered.set()
                self.stuck.wait(10)
                return None
            self.frames.append((operation, request.get('request_id'), request.get('target_request_id')))
            return write(stream, body)
        monkeypatch.setattr(child_client, 'write_frame', recorded)
        self.owner = ChannelOwner(self.profile, cancellable=cancellable)
        self.client = ChildClient(self.profile, self.owner, NONCE, monotonic=monotonic)

    def request(self, request_id, deadline_ms=10_000):
        component = self.profile.components[0]
        text = 'A scarf and a printed brochure.'
        return WorkerRequest(request_id=request_id, profile_sha256=self.profile.identity_digest(),
            component_id=component.component_id, component_sha256=component.identity_digest(),
            tasks=tuple(t.task for t in component.tasks), deadline_ms=deadline_ms,
            items=(WorkerInput(request_item_id='message', text=text,
                               text_sha256=hashlib.sha256(text.encode()).hexdigest()),))

    def bytes_for(self, request_id):
        return [operation for operation, ident, target in self.frames if request_id in (ident, target)]

    def stall(self):
        """The writer is stuck in the write of an earlier frame until release()."""
        self.stuck = threading.Event()
        component = self.profile.components[0]
        cancel = adapter.CancelRequest(request_id='stuck', target_request_id='earlier',
            profile_sha256=self.profile.identity_digest(), component_sha256=component.identity_digest())
        item = child_client._Pending(lambda body: None, ('cancel', 'stuck'))
        self.client._writes.put_nowait((item, 'cancel', child_client.encode_envelope('cancel', cancel)))
        assert self.entered.wait(5)

    def release(self):
        if self.stuck is not None:
            self.stuck.set()

    def close(self):
        self.release()
        self.client.close(2)
        self.owner.stdout.close()


class SourceCheck:
    """A source check: its full form at the writer's admission, a memory read while it waits."""

    def __init__(self, hold=None):
        self.revoked = self.stopped = False
        self.admissions, self.entered, self.hold = 0, threading.Event(), hold

    def __call__(self):
        return self.stopped

    def poll(self):
        return self.stopped

    def admit(self):
        self.admissions += 1
        # The full form reads the stop flag first and the stored authority last, as a source check does.
        stopped = self.stopped
        self.entered.set()
        if self.hold is not None:
            assert self.hold.wait(10)
        return stopped or self.revoked


def test_wire_plain_callback_refusal_writes_nothing(monkeypatch):
    wire = Wire(monkeypatch)
    try:
        calls = []

        def refuse():
            calls.append(True)
            return True
        with pytest.raises(ValueError, match='nlp_cancelled'):
            wire.client.analyze(wire.request('refused'), refuse)
        # A callback without a full form is its own admission. Neither request nor cancel bytes follow.
        assert calls == [True] and wire.bytes_for('refused') == []
        assert wire.client.healthy and wire.client.analyze(wire.request('next'), lambda: False)
        assert wire.bytes_for('next') == ['analyze']
    finally:
        wire.close()


def test_wire_stuck_writer_leaves_the_item_unchecked_and_unwritten(monkeypatch):
    wire = Wire(monkeypatch)
    try:
        check, items = SourceCheck(), []
        submit = wire.client._submit

        def submitted(*args, **kwargs):
            items.append(submit(*args, **kwargs))
            return items[-1]
        monkeypatch.setattr(wire.client, '_submit', submitted)
        wire.stall()
        started = time.monotonic()
        with pytest.raises(ValueError, match='nlp_deadline'):
            wire.client.analyze(wire.request('late'), check, deadline=wire.client.monotonic() + .3)
        assert .25 <= time.monotonic() - started < 2
        # The item never reached admitting, so no check ran for it.
        assert items[0].state == 'dropped' and check.admissions == 0
        wire.release()
        assert wire.client.analyze(wire.request('next'), lambda: False)
        assert items[0].state == 'dropped' and check.admissions == 0
        assert wire.bytes_for('late') == [] and wire.bytes_for('next') == ['analyze']
    finally:
        wire.close()


@pytest.mark.parametrize('moment', ['queued', 'check'])
@pytest.mark.parametrize('event', ['stop', 'deadline', 'revocation', 'caller_stop'])
def test_wire_event_before_admission_writes_nothing(monkeypatch, event, moment):
    wire = Wire(monkeypatch)
    try:
        release = threading.Event()
        check = SourceCheck(hold=release if moment == 'check' else None)
        deadline = wire.client.monotonic() + (.3 if event == 'deadline' else 10)
        if moment == 'queued':
            wire.stall()
        outcome, timeline = {}, {}

        def call():
            try:
                wire.client.analyze(wire.request('held'), check, deadline=deadline)
                outcome['value'] = 'answered'
            except ValueError as error:
                outcome['value'] = str(error)
        caller = threading.Thread(target=call, daemon=True)
        caller.start()
        if moment == 'check':
            assert check.entered.wait(5)
        else:
            time.sleep(.05)
        if event == 'stop':
            # The channel's stop wakes the writer, which drops the item without waiting for the check.
            wire.client.request_stop()
            started = time.monotonic()
            while wire.client._pending and time.monotonic() - started < 1:
                time.sleep(.005)
            timeline['dropped'] = not wire.client._pending
        elif event == 'caller_stop':
            # The caller's stop flag, which the check's memory read sees.
            check.stopped = True
            if moment == 'queued':
                # The queued wait reads it while the writer is still held.
                caller.join(5)
                timeline['ended_queued'] = not caller.is_alive()
        elif event == 'revocation':
            check.revoked = True
        else:
            time.sleep(.4)
        if moment == 'check':
            release.set()
        else:
            wire.release()
        caller.join(5)
        assert not caller.is_alive()
        assert outcome['value'] == ('nlp_deadline' if event == 'deadline' else 'nlp_cancelled')
        assert wire.bytes_for('held') == []
        if event == 'stop':
            assert timeline['dropped']
        if 'ended_queued' in timeline:
            assert timeline['ended_queued'], 'the queued call outlived its stop'
        # A full check runs only once the writer holds the item. A stop the memory read sees needs none.
        assert check.admissions == (1 if moment == 'check' or event == 'revocation' else 0)
    finally:
        wire.close()


@pytest.mark.parametrize('moment', ['admitting', 'verdict'])
def test_wire_deadline_passing_after_the_last_compare_writes_nothing(monkeypatch, moment):
    """The injected clock passes the deadline once the writer holds the item, or once it holds the verdict.
    A thread reads the later time once the writer has moved past that point."""
    items = []

    def clock():
        now = time.monotonic()
        item = items[0] if items else None
        if item is None or item.state == 'queued':
            return now
        if moment == 'admitting' or item.state in ('written', 'dropped') or (
                item.admitted and threading.current_thread().name == 'nlp-writer'):
            return now + 60
        return now
    wire = Wire(monkeypatch, monotonic=clock)
    try:
        check, submit = SourceCheck(), wire.client._submit

        def submitted(*args, **kwargs):
            item = submit(*args, **kwargs)
            if args[0] == 'analyze' and not items:
                items.append(item)
            return item
        monkeypatch.setattr(wire.client, '_submit', submitted)
        if moment == 'admitting':
            # The item waits queued behind an earlier write, then the writer takes it.
            wire.stall()
            threading.Timer(.1, wire.release).start()
        with pytest.raises(ValueError, match='nlp_deadline'):
            wire.client.analyze(wire.request('late'), check, deadline=clock() + 10)
        # Neither the request nor a cancel reaches the worker. No full check runs once the deadline has passed.
        assert wire.bytes_for('late') == []
        assert items[0].state == 'dropped' and check.admissions == (1 if moment == 'verdict' else 0)
        assert wire.client.healthy and wire.client.analyze(wire.request('next'), lambda: False)
        assert wire.bytes_for('next') == ['analyze']
    finally:
        wire.close()


def test_wire_event_after_admission_cancels_within_the_bound(monkeypatch):
    wire = Wire(monkeypatch, cancellable=True)
    try:
        clock = SimpleNamespace(ms=0, last_full=0, event=None, stop=None)

        class Rule:
            """Memory between full runs, and a full run once a second of check time has passed."""

            def __call__(self):
                return False

            def poll(self):
                clock.ms += 20
                if clock.ms == 1200:
                    clock.event = clock.ms
                return clock.ms - clock.last_full >= 1000 and self.admit()

            def admit(self):
                clock.last_full = clock.ms
                if clock.event is not None and clock.stop is None:
                    clock.stop = clock.ms
                return clock.event is not None
        started = time.monotonic()
        with pytest.raises(ValueError, match='nlp_cancelled'):
            wire.client.analyze(wire.request('long', deadline_ms=30_000), Rule())
        assert wire.bytes_for('long') == ['analyze', 'cancel']
        assert clock.event == 1200 and clock.stop - clock.event <= 1000
        assert time.monotonic() - started < 10
    finally:
        wire.close()


@pytest.mark.parametrize('failure', ['partial_write', 'worker_exit'])
def test_wire_partial_write_and_worker_exit_fail_the_call(monkeypatch, failure):
    wire = Wire(monkeypatch, cancellable=failure == 'worker_exit')
    try:
        if failure == 'partial_write':
            write = child_client.write_frame

            def partial(stream, body):
                operation, _ = child_client.decode_envelope(body)
                if operation == 'analyze':
                    stream.write(body[:len(body) // 2])
                    raise OSError('pipe closed during the write')
                return write(stream, body)
            monkeypatch.setattr(child_client, 'write_frame', partial)
        else:
            def exit_worker():
                assert wire.owner.entered.wait(5)
                wire.owner.output.close()
            threading.Thread(target=exit_worker, daemon=True).start()
        with pytest.raises(ValueError, match='nlp_transport_failure'):
            wire.client.analyze(wire.request('failing'), lambda: False)
        assert not wire.client.healthy
    finally:
        wire.close()


class HeldAfterReply:
    """The writer stays inside the write of an earlier handshake after the reader has taken its reply."""

    def __init__(self, monkeypatch, wire):
        self.wire, self.entered, self.free = wire, threading.Event(), threading.Event()
        write = child_client.write_frame

        def held(stream, body):
            write(stream, body)
            if child_client.decode_envelope(body)[0] == 'handshake':
                self.entered.set()
                assert self.free.wait(10)
        monkeypatch.setattr(child_client, 'write_frame', held)

    def hold(self):
        component = self.wire.profile.components[0]
        self.wire.client.handshake(adapter.HandshakeRequest(request_id='earlier', expected_engine=component.engine))
        assert self.entered.wait(5)
        # The reply has been validated, so the pending table is empty and the next call is accepted.
        assert not self.wire.client._pending


@pytest.mark.parametrize('stop', ['plain', 'admit_only', 'runtime', 'channel'])
def test_stop_ends_a_call_queued_behind_a_write_whose_reply_arrived(monkeypatch, stop):
    wire = Wire(monkeypatch)
    held, items, outcome = HeldAfterReply(monkeypatch, wire), [], []
    queued, done, flag, reads, admissions = threading.Event(), threading.Event(), [], [], []
    if stop in ('runtime', 'channel'):
        # The forms a source check passes: a memory read while it waits and a full form at the admission.
        check = SourceCheck()
    else:
        def check():
            reads.append(True)
            return bool(flag)
        if stop == 'admit_only':
            def admit():
                admissions.append(True)
                return bool(flag)
            check.admit = admit
    submit = wire.client._submit

    def submitted(*args, **kwargs):
        item = submit(*args, **kwargs)
        if args[0] == 'analyze':
            items.append(item)
            queued.set()
        return item
    monkeypatch.setattr(wire.client, '_submit', submitted)

    def call():
        try:
            wire.client.analyze(wire.request('queued'), check)
            outcome.append('answered')
        except ValueError as error:
            outcome.append(str(error))
        finally:
            done.set()
    caller = threading.Thread(target=call, daemon=True)
    try:
        held.hold()
        caller.start()
        assert queued.wait(5)
        time.sleep(.05)
        started = time.monotonic()
        if stop == 'channel':
            wire.client.request_stop()
        elif stop == 'runtime':
            check.stopped = True
        else:
            flag.append(True)
        # The call ends within the base's bound of two seconds while the earlier write still holds the writer.
        ended = done.wait(TEST_WAIT_SECONDS)
        elapsed = time.monotonic() - started
        assert ended and elapsed < 2, 'the queued call outlived its stop'
        assert outcome == ['nlp_cancelled'] and items[0].state == 'dropped'
        if stop == 'plain':
            # The callback is read before submission and while its call waits.
            assert len(reads) >= 2
        # A stop seen while the call waits needs no full check.
        assert admissions == [] and getattr(check, 'admissions', 0) == 0
    finally:
        held.free.set()
        caller.join(5)
        wire.close()
    # Neither the request nor a cancel for it reaches the worker.
    assert wire.bytes_for('queued') == []


@pytest.mark.parametrize('channel', ['idle', 'busy'])
def test_plain_callback_that_already_says_stop_submits_nothing(monkeypatch, channel):
    wire = Wire(monkeypatch)
    earlier, submitted, calls, answered = None, [], [], []
    submit = wire.client._submit

    def recorded(*args, **kwargs):
        submitted.append(getattr(args[1], 'request_id', None))
        return submit(*args, **kwargs)
    monkeypatch.setattr(wire.client, '_submit', recorded)

    def stopped():
        calls.append(True)
        return True

    def call_earlier():
        try:
            wire.client.analyze(wire.request('earlier'), lambda: False)
            answered.append('answered')
        except ValueError as error:
            answered.append(str(error))
    try:
        if channel == 'busy':
            # An earlier call waits behind a held write, so its item is pending.
            wire.stall()
            earlier = threading.Thread(target=call_earlier, daemon=True)
            earlier.start()
            started = time.monotonic()
            while not wire.client._pending and time.monotonic() - started < 5:
                time.sleep(.005)
            assert wire.client._pending
        with pytest.raises(ValueError, match='nlp_cancelled'):
            wire.client.analyze(wire.request('stopped'), stopped)
        # The callback is read once, before anything is submitted.
        assert calls == [True] and 'stopped' not in submitted
        if earlier is not None:
            wire.release()
            earlier.join(5)
            assert answered == ['answered'] and wire.bytes_for('earlier') == ['analyze']
        assert wire.client.healthy and wire.bytes_for('stopped') == []
    finally:
        wire.close()


def test_writer_compares_the_deadline_while_it_holds_the_condition(monkeypatch):
    """The writer's last deadline compare and its state change share one hold of the condition, so the caller
    cannot drop the item between them."""
    items, owned = [], []

    def clock():
        item = items[0] if items else None
        if (item is not None and item.state == 'admitting' and item.admitted
                and threading.current_thread().name == 'nlp-writer'):
            owned.append(wire.client._condition._is_owned())
        return time.monotonic()
    wire = Wire(monkeypatch, monotonic=clock)
    try:
        submit = wire.client._submit

        def submitted(*args, **kwargs):
            item = submit(*args, **kwargs)
            if args[0] == 'analyze':
                items.append(item)
            return item
        monkeypatch.setattr(wire.client, '_submit', submitted)
        assert wire.client.analyze(wire.request('compared'), SourceCheck())
        assert owned == [True] and wire.bytes_for('compared') == ['analyze']
    finally:
        wire.close()


def test_queued_wait_reads_the_callback_without_holding_the_condition(monkeypatch):
    wire = Wire(monkeypatch)
    try:
        check, owned = SourceCheck(), []

        def poll():
            owned.append(wire.client._condition._is_owned())
            return True
        check.poll = poll
        wire.stall()
        with pytest.raises(ValueError, match='nlp_cancelled'):
            wire.client.analyze(wire.request('queued', deadline_ms=300), check)
        # The read runs with the condition released, so neither the writer nor the reader waits for it.
        assert owned == [False] and check.admissions == 0
    finally:
        wire.release()
        wire.close()
    assert wire.bytes_for('queued') == []


@pytest.fixture
def installed(tmp_path):
    from tests.test_nlp_dependencies import Environment
    e = Environment(tmp_path)
    try:
        e.acquire()
        yield e
    finally:
        assert e.service.close()
        cleanup(e.fixture)


class Revocable:
    """A preparation callback: a full form that reads the auth store, and a memory read."""

    def __init__(self, e, clock):
        self.e, self.clock, self.revoked, self.full = e, clock, False, []

    def __call__(self):
        self.full.append(self.clock.now)
        self.e.persistence.authority()
        return self.revoked

    def poll(self):
        return False


@pytest.mark.parametrize('wall_clock', [0, -600], ids=['revocation', 'clock_back'])
def test_preparation_chunks_read_memory_and_a_revocation_stops_within_the_bound(installed, monkeypatch, wall_clock):
    e = installed
    digest = e.profile.identity_digest()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(e.service, 'monotonic', lambda: clock.now)
    callback, opens, cheap, revoked_at = Revocable(e, clock), [0], [], []
    connect = LocalSQLite.connect

    def counted(database, **options):
        opens[0] += 1
        return connect(database, **options)
    monkeypatch.setattr(LocalSQLite, 'connect', counted)
    reopen = e.service.artifacts.reopen

    def chunked(profile, *, cancellation_check=lambda: None):
        # Each artifact verification reads 100 chunks of 50 ms.
        for index in range(100):
            clock.now += .05
            if index == 40:
                e.clock.now += wall_clock
            if index == 50:
                callback.revoked = True
                revoked_at.append(clock.now)
            runs, before = len(callback.full), opens[0]
            cancellation_check()
            if len(callback.full) == runs:
                cheap.append(opens[0] - before)
        return reopen(profile, cancellation_check=cancellation_check)
    monkeypatch.setattr(e.service.artifacts, 'reopen', chunked)
    with e.service.gate:
        e.service.available.pop(digest, None)
    with pytest.raises(ValueError, match='nlp_cancelled'):
        e.service.prepare_installed(digest, cancellation_check=callback)
    # A chunk between full runs reads memory and opens no connection.
    assert len(cheap) >= 40 and not any(cheap)
    # The rule's full run comes due on the monotonic clock and stops the preparation.
    stop = next(moment for moment in callback.full if moment >= revoked_at[0])
    assert stop - revoked_at[0] <= 1.0 + 1e-9
    # Nothing prepared under the revoked authority is available or used.
    assert digest not in e.service.available and not e.service.ready(e.profile)


def test_preparation_makes_nothing_available_after_a_late_revocation(installed):
    e = installed
    digest = e.profile.identity_digest()
    callback = Revocable(e, SimpleNamespace(now=0.0))
    prepares = e.engine.prepares
    with e.service.gate:
        e.service.available.pop(digest, None)
    # The revocation commits while the worker prepares, within the allowance of the last full run.
    e.engine.before_prepare = lambda: setattr(callback, 'revoked', True)
    with pytest.raises(ValueError, match='nlp_cancelled'):
        e.service.prepare_installed(digest, cancellation_check=callback)
    assert e.engine.prepares > prepares
    assert digest not in e.service.available and not e.service.ready(e.profile)


async def test_one_turn_commits_each_source_once(tmp_path, monkeypatch):
    """The composition with no event. The counting plug reads this test."""
    m = Matrix(tmp_path, monkeypatch)
    try:
        m.enable()
        await m.start()
        await m.turn()
        committed = m.contributions()
        assert len(committed) == len({source for source, _, _ in committed.values()}) == 2
        assert sum(owner.operations.count('analyze') for owner in m.launcher.owners) == 2
        assert await asyncio.to_thread(m.reader) == ('findings', True)
        assert len(m.visible()) == 2
    finally:
        await m.close()
