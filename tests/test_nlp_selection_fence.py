"""A findings-bound generation is served only while its selection is the account's current one."""
import ast
import asyncio
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
import json
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics import nlp_findings_store, query_publication
from app.analytics.errors import ProjectionUnavailable
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.evidence_contracts import EvidenceContextRequest
from app.analytics.nlp_findings_store import SERVED_ENTRY, FindingsRetracted, served_selection
from app.analytics.nlp_navigation import NavigationRegistry
from app.analytics.opaque_refs import account_ref
from app.analytics.query_contracts import QuestionPlan
from app.core.config import settings
from app.models.insights import FindingsRequest
from app.models.nlp_literals import LiteralFindingsRequest
from app.models.recurring_mentions import RecurringMentionsRequest
from app.models.text_analysis_enrollment import CurrentEnrollment
from app.nlp.profiles import AnalysisProfile, read_profile
from app.persistence.nlp_dependencies import DependencyPersistence
from tests.continuous_analytics_fixture import ACCOUNT, NOW
from tests.test_nlp_navigation_read import descriptor, plan as grouped_plan, resources as navigation
from tests.test_nlp_observation_read import plan as observation_plan
from tests.test_nlp_processing_publication import fixture, runner  # noqa: F401
from tests.test_nlp_read_projection import ready  # noqa: F401

pytestmark = pytest.mark.ci_tier('integration')
ROOT = Path(__file__).resolve().parents[1]
EVENTS = ('withdrawn', 'removed', 'missing', 'other_selection', 'authority')


@pytest.fixture
def authority():
    """The test process's dependency authority, restored after the test."""
    from app.persistence.auth import SQLiteAuthenticationStore
    persistence = DependencyPersistence(SQLiteAuthenticationStore(settings.auth_database_path))
    saved = persistence.authority()

    def withdraw(digest):
        persistence.update(lambda state: {**state, 'withdrawals': sorted({*state['withdrawals'], digest})})
    try:
        yield SimpleNamespace(withdraw=withdraw)
    finally:
        persistence.update(lambda state: saved)


def other_profile(profile):
    document = profile.model_dump(mode='json')
    document['revision'] = 'other'
    other = AnalysisProfile.model_validate_json(json.dumps(document))
    assert other.identity_digest() != profile.identity_digest()
    return other


def delete_row(ready):
    connection = ready.fixture.stores.database.connect()
    try:
        # Only the row goes. Its dependent rows stay, so nothing but the missing row is compared.
        connection.execute('PRAGMA foreign_keys=OFF')
        connection.execute('DELETE FROM nlp_accounts WHERE account_ref=?', (account_ref(ACCOUNT),))
    finally:
        connection.close()


def retract(ready, event, authority):
    findings = ready.runner.findings
    if event == 'withdrawn':
        findings.withdraw_profile(ready.profile.identity_digest())
    elif event == 'removed':
        findings.mode(ACCOUNT, 'removed')
    elif event == 'missing':
        delete_row(ready)
    elif event == 'other_selection':
        findings.select(ACCOUNT, other_profile(ready.profile), preserve_previous=True)
    else:
        # The authority commits the withdrawal and the derived mode write never happens.
        authority.withdraw(ready.profile.identity_digest())


def summary(response):
    return tuple('%d/%d/%d' % (task.eligible_messages, task.complete_messages, task.pending_messages)
                 for task in response.tasks)


def bound_reference(ready, request=None):
    result = ready.resources.findings(ready.policy, request or ready.request)
    return next(item.reference for item in result.evidence_page.items
                if item.reference.span is not None and item.reference.span.start == 7)


def saved_insights(ready, bound, monkeypatch):
    from app.services.insights_service import _saved_projection_is_current
    account = ready.fixture.source.account_read_model(ACCOUNT)
    runtime = SimpleNamespace(pipeline=ready.fixture.pipeline, source=ready.fixture.source)
    assert _saved_projection_is_current(ready.projection, runtime, ACCOUNT, account, lambda: False)
    return ready.projection


def saved_metrics(ready, bound, monkeypatch):
    from app.services import insights_service
    runtime = SimpleNamespace(source=ready.fixture.source, pipeline=ready.fixture.pipeline)
    monkeypatch.setattr(insights_service, 'analytics_runtime', lambda: runtime)
    value = insights_service.saved_metrics(ACCOUNT)
    if value is None:
        raise LookupError('no saved metrics')
    return value


def grouped(ready, bound, monkeypatch):
    with navigation(ready, NavigationRegistry((descriptor(ready.profile),))) as owner:
        return owner.grouped_findings(ready.policy, grouped_plan(ready))


READERS = {
    'findings': lambda r, bound, m: r.resources.findings(r.policy, r.request),
    'literal': lambda r, bound, m: r.resources.literal_findings(
        r.policy, LiteralFindingsRequest(**r.request.model_dump())),
    'recurring_mentions': lambda r, bound, m: r.resources.literal_findings(r.policy, RecurringMentionsRequest(
        expected_generation=r.request.expected_generation,
        expected_projection_digest=r.request.expected_projection_digest)),
    'observation': lambda r, bound, m: r.resources.observation_links(r.policy, observation_plan(r)),
    'grouped': grouped,
    'evidence': lambda r, bound, m: r.resources.resolve(r.policy, bound),
    'context': lambda r, bound, m: r.resources.evidence_context(r.policy, EvidenceContextRequest(
        reference=bound, expected_generation=r.request.expected_generation,
        expected_projection_digest=r.request.expected_projection_digest)),
    'saved_insights': saved_insights,
    'saved_metrics': saved_metrics,
}


def assert_refused(call):
    with pytest.raises((ProjectionUnavailable, EvidenceUnavailable, LookupError)) as refused:
        call()
    if isinstance(refused.value, ProjectionUnavailable):
        assert refused.value.availability == 'building'
    return refused.value


@pytest.mark.parametrize('reader', list(READERS))
@pytest.mark.parametrize('event', EVENTS)
def test_reader_refuses_from_the_commit_without_a_publication(ready, authority, monkeypatch, event, reader):
    bound = bound_reference(ready)
    read = lambda: READERS[reader](ready, bound, monkeypatch)
    assert read()
    retract(ready, event, authority)
    refused = assert_refused(read)
    if reader in ('findings', 'literal', 'recurring_mentions', 'observation', 'grouped', 'saved_insights', 'context'):
        assert type(refused) is FindingsRetracted


def republish(ready, *, process=True):
    for _ in range(20 if process else 0):
        if not ready.runner.process_one(ACCOUNT):
            break
    run = ready.runner.publish_pending(ACCOUNT)
    assert run is not None and run.changed
    ready.fixture.source.prepare_question_identity(ACCOUNT)
    ready.projection = run.artifact.projection
    return FindingsRequest(expected_generation=run.artifact.projection.projection_generation,
                           expected_projection_digest=run.artifact.projection.projection_digest)


def enrollment(**changes):
    return CurrentEnrollment(installation_id='installation', creator_account_id=ACCOUNT, principal_id='principal',
                             mode_version=1, enrollment_id=str(uuid4()), state='enabled', capsule_available=True,
                             **changes)


def reconcile(findings, current, profile):
    return findings.reconcile_enrollment(ACCOUNT, canonical_store_id='canonical', current=current, profile=profile)


def answers(ready, bound, monkeypatch, readers):
    def answer(reader):
        try:
            READERS[reader](ready, bound, monkeypatch)
            return 'answers'
        except (ProjectionUnavailable, EvidenceUnavailable, LookupError, AssertionError) as error:
            return type(error).__name__
    return {reader: answer(reader) for reader in readers}


@pytest.mark.parametrize('change', ['pause', 'enrollment_pause', 'completed_source'])
def test_pause_and_a_completed_source_keep_serving(ready, monkeypatch, change):
    findings = ready.runner.findings
    current = enrollment()
    assert reconcile(findings, current, ready.profile)
    ready.request = republish(ready)
    # Literal reads compare their own publication token, which a completed source moves on both trees.
    readers = [reader for reader in READERS
               if change != 'completed_source' or reader not in ('literal', 'recurring_mentions')]
    bound = bound_reference(ready)
    read = lambda: summary(ready.resources.findings(ready.policy, ready.request))
    served = read()
    assert answers(ready, bound, monkeypatch, readers) == dict.fromkeys(readers, 'answers')
    before = findings.state(ACCOUNT)
    if change == 'pause':
        findings.mode(ACCOUNT, 'paused')
    elif change == 'enrollment_pause':
        assert reconcile(findings, current.model_copy(update={'mode_version': 2, 'state': 'paused'}), ready.profile)
    else:
        with findings.database.read() as db:
            source = db.execute("SELECT source_ref FROM nlp_jobs WHERE account_ref=? AND state='done' "
                                'ORDER BY source_ref LIMIT 1', (account_ref(ACCOUNT),)).fetchone()[0]
        assert findings.retry(ACCOUNT, source)
        for _ in range(4):
            if not ready.runner.process_one(ACCOUNT):
                break
    after = findings.state(ACCOUNT)
    if change == 'completed_source':
        assert after['completion_revision'] > before['completion_revision']
        assert after['availability_revision'] > before['availability_revision']
    else:
        assert after['mode'] == 'paused' and after['admission_epoch'] > before['admission_epoch']
    assert after['selection_epoch'] == before['selection_epoch']
    assert answers(ready, bound, monkeypatch, readers) == dict.fromkeys(readers, 'answers')
    assert read() == served


def outcome(read):
    """The served task counts, or 'refused' when the read answers that findings are being prepared."""
    try:
        return summary(read())
    except FindingsRetracted:
        return 'refused'


@pytest.mark.parametrize('removed', [False, True], ids=['reselected', 'removed_then_reselected'])
def test_same_profile_selection_serves_only_its_own_publication(ready, removed):
    old = lambda: ready.resources.findings(ready.policy, ready.request)
    assert outcome(old) == ('8/3/1', '8/3/1')
    if removed:
        ready.runner.findings.mode(ACCOUNT, 'removed')
        assert outcome(old) == 'refused'
    ready.runner.findings.select(ACCOUNT, ready.profile)
    # The stored generation is unchanged and its profile is the selected one. Its selection is not.
    assert outcome(old) == 'refused'
    request = republish(ready, process=False)
    assert outcome(lambda: ready.resources.findings(ready.policy, request)) == ('8/0/8', '8/0/8')
    assert_refused(old)


def test_reference_bound_under_an_earlier_selection_never_opens(ready):
    reference = bound_reference(ready)
    assert ready.resources.resolve(ready.policy, reference).text
    ready.runner.findings.mode(ACCOUNT, 'removed')
    ready.runner.findings.select(ACCOUNT, ready.profile)
    request = republish(ready, process=False)
    assert ready.resources.findings(ready.policy, request).tasks
    with pytest.raises(EvidenceUnavailable):
        ready.resources.resolve(ready.policy, reference)


@pytest.mark.parametrize('event', EVENTS)
def test_commit_between_the_entry_and_final_reads_refuses(ready, authority, monkeypatch, event):
    store = ready.fixture.stores.projections
    original = store.question_publications
    applied = []

    @contextmanager
    def interleaved(*args, **kwargs):
        with original(*args, **kwargs) as publication:
            def read(*values):
                return publication(*values)

            def findings(snapshot):
                result = publication.findings(snapshot)
                retract(ready, event, authority)
                applied.append(event)
                return result
            read.findings = findings
            read.fence = publication.fence
            yield read

    monkeypatch.setattr(store, 'question_publications', interleaved)
    refused = assert_refused(lambda: ready.resources.findings(ready.policy, ready.request))
    assert applied == [event] and type(refused) is FindingsRetracted


@pytest.mark.parametrize('event', EVENTS)
def test_commit_during_an_evidence_open_refuses(ready, authority, monkeypatch, event):
    reference = bound_reference(ready)
    resolver = ready.resources.evidence
    original = resolver._read_exact
    applied, paused = [], [0.0]

    def interleaved(*args, **kwargs):
        result = original(*args, **kwargs)
        if not applied:
            started = time.monotonic()
            retract(ready, event, authority)
            # The time spent committing the event does not count against the open's own time limit.
            paused[0] += time.monotonic() - started
            applied.append(event)
        return result

    monkeypatch.setattr(resolver, '_monotonic', lambda: time.monotonic() - paused[0])
    monkeypatch.setattr(resolver, '_read_exact', interleaved)
    with pytest.raises(EvidenceUnavailable):
        ready.resources.resolve(ready.policy, reference)
    assert applied == [event]


@pytest.mark.parametrize('event', EVENTS)
def test_generation_without_findings_still_answers_bounded_questions(ready, authority, monkeypatch, event):
    from app.analytics import sqlite_projection_store
    # The generation is stamped on the fixture's clock, which the question service also reads.
    monkeypatch.setattr(sqlite_projection_store, '_now', lambda: ready.fixture.clock.now)
    result = ready.fixture.pipeline.rebuild_account(ACCOUNT)
    assert result.changed and '+nlp.snapshot.v1' not in result.artifact.projection.pipeline_revision
    ready.fixture.source.prepare_question_identity(ACCOUNT)
    question = lambda: ready.resources.execute(ready.policy, QuestionPlan(
        question='no_later_creator_reply.v1', timezone='UTC', start=NOW - timedelta(days=9), end=NOW, cutoff=NOW))
    before = question()
    retract(ready, event, authority)
    assert question().page == before.page


def test_validation_and_store_open_ignore_the_selection(ready):
    from app.analytics.nlp_findings_store import check_generation
    from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
    from app.analytics.sqlite_projection_store import recompute_generation
    f = ready.fixture
    store = f.stores.projections
    generation = f.stores.database.active_generation(ACCOUNT).generation_id

    def validated():
        with f.stores.database.read() as db:
            row = db.execute('SELECT * FROM projection_generations WHERE generation_id=?', (generation,)).fetchone()
            check_generation(db, row)
            return recompute_generation(db, generation)

    values, projection = validated(), store.get(ACCOUNT)
    ready.runner.findings.withdraw_profile(ready.profile.identity_digest())
    assert ready.runner.findings.state(ACCOUNT)['mode'] == 'withdrawn'
    assert validated() == values
    assert store.get(ACCOUNT) == projection
    path = f.stores.database.path
    identity = path.stat().st_ino
    reopened = LazySQLiteAnalyticsProjectionStore(path, activation=f.repositories.projection_activation,
                                                  canonical_identity_reader=f.source.read_identity)
    try:
        with reopened.lifecycle_store() as opened:
            assert opened is not None and opened.get(ACCOUNT) == projection
    finally:
        reopened.close()
    assert path.stat().st_ino == identity
    assert not list(path.parent.glob('*quarantine*'))


@contextmanager
def counting(monkeypatch):
    from app.persistence.database import LocalSQLite
    opens, statements = Counter(), Counter()
    configure, caller = LocalSQLite._configure_cipher, threading.get_ident()

    def counted(self, connection):
        configure(self, connection)
        if threading.get_ident() != caller:
            return
        name = type(self).__name__
        opens[name] += 1

        def trace(_, name=name):
            statements[name] += 1
        connection.set_trace_callback(trace)
    with monkeypatch.context() as patched:
        patched.setattr(LocalSQLite, '_configure_cipher', counted)
        yield opens, statements


def added(fenced, plain):
    return {name: fenced[name] - plain[name] for name in fenced | plain if fenced[name] != plain[name]}


def test_fence_statements_and_connection_opens_per_request(ready, monkeypatch):
    from app.persistence.auth import SQLiteAuthenticationStore
    auth = SQLiteAuthenticationStore(settings.auth_database_path).database
    with counting(monkeypatch) as (_, setup):
        with auth.read():
            pass
        with ready.fixture.stores.database.read():
            pass
    per_open = {name: count + 1 for name, count in setup.items()}

    def measure():
        ready.resources._connections.invalidate()
        with counting(monkeypatch) as (opens, statements):
            ready.resources.findings(ready.policy, ready.request)
        request = (opens, statements)
        reference = bound_reference(ready)
        with counting(monkeypatch) as (opens, statements):
            ready.resources.resolve(ready.policy, reference)
        return request, (opens, statements)

    measure()
    fenced = measure()
    with monkeypatch.context() as unfenced:
        unfenced.setattr(query_publication.PublicationFence, 'check', lambda self, row: None)
        unfenced.setattr(query_publication.PublicationFence, 'evidence_fence', lambda self: None)
        plain = measure()
    (request_opens, request_statements), (open_opens, open_statements) = [
        (added(f[0], p[0]), added(f[1], p[1])) for f, p in zip(fenced, plain)]
    # Each request reads the withdrawal set twice, each on its own authority connection. The generation and
    # account row come from the statements the request already makes.
    assert request_opens == {'AuthSQLite': 2}
    assert request_statements == {'AuthSQLite': 2 * per_open['AuthSQLite']}
    # Each evidence open rechecks the account row and the withdrawal set at its start and its end.
    analytics = type(ready.fixture.stores.database).__name__
    assert open_opens == {'AuthSQLite': 2, analytics: 2}
    assert open_statements == {'AuthSQLite': 2 * per_open['AuthSQLite'], analytics: 2 * per_open[analytics]}


@pytest.mark.parametrize('start', ['withdrawn', 'removed'])
@pytest.mark.parametrize('target', ['enabled', 'paused'])
def test_mode_write_never_leaves_withdrawn_or_removed(ready, start, target):
    findings = ready.runner.findings
    if start == 'withdrawn':
        findings.withdraw_profile(ready.profile.identity_digest())
    else:
        findings.mode(ACCOUNT, 'removed')
    before = findings.state(ACCOUNT)
    with pytest.raises(ValueError, match='nlp_account_unavailable'):
        findings.mode(ACCOUNT, target)
    assert findings.state(ACCOUNT) == before


class _Rollback(Exception):
    pass


@pytest.mark.parametrize('start', ['withdrawn', 'removed'])
@pytest.mark.parametrize('mode', ['enabled', 'paused'])
def test_selection_moves_the_epoch_in_the_transaction_that_leaves_withdrawn_or_removed(ready, start, mode):
    findings = ready.runner.findings
    if start == 'withdrawn':
        findings.withdraw_profile(ready.profile.identity_digest())
    else:
        findings.mode(ACCOUNT, 'removed')
    ref, before = account_ref(ACCOUNT), findings.state(ACCOUNT)
    inside = {}
    with pytest.raises(_Rollback):
        with findings.database.transaction() as db:
            findings._select_in(db, ref, read_profile(ready.profile.model_dump_json()), mode=mode)
            inside.update(db.execute('SELECT mode,selection_epoch FROM nlp_accounts WHERE account_ref=?',
                                     (ref,)).fetchone())
            inside['ledger'] = db.execute('SELECT selection_epoch FROM nlp_epoch_ledger WHERE account_ref=?',
                                          (ref,)).fetchone()[0]
            raise _Rollback()
    epoch = before['selection_epoch'] + 1
    assert inside == {'mode': mode, 'selection_epoch': epoch, 'ledger': epoch}
    assert findings.state(ACCOUNT) == before
    findings.select(ACCOUNT, ready.profile, mode=mode)
    after = findings.state(ACCOUNT)
    assert (after['mode'], after['selection_epoch']) == (mode, epoch)


@pytest.mark.parametrize('start', ['withdrawn', 'removed'])
def test_enrollment_leaves_withdrawn_or_removed_only_by_a_new_selection(ready, start):
    findings = ready.runner.findings
    current = enrollment()
    assert reconcile(findings, current, ready.profile)
    if start == 'withdrawn':
        findings.withdraw_profile(ready.profile.identity_digest())
    else:
        findings.mode(ACCOUNT, 'removed')
    left = findings.state(ACCOUNT)
    for state in ('enabled', 'paused'):
        with pytest.raises(ValueError, match='nlp_enrollment_projection_unavailable'):
            reconcile(findings, current.model_copy(update={'mode_version': 2, 'state': state}), ready.profile)
        assert findings.state(ACCOUNT) == left
    retired = current.model_copy(update={'mode_version': 3, 'enrollment_id': None, 'state': 'retired',
                                         'capsule_available': False})
    assert reconcile(findings, retired, None)
    assert findings.state(ACCOUNT) == left
    assert reconcile(findings, current.model_copy(update={'mode_version': 4, 'enrollment_id': str(uuid4())}),
                     ready.profile)
    after = findings.state(ACCOUNT)
    assert (after['mode'], after['selection_epoch']) == ('enabled', left['selection_epoch'] + 1)


@pytest.mark.asyncio
async def test_selection_after_account_erasure_never_reuses_the_erased_epoch(fixture):
    from tests.test_findings_erasure import delete_all, drain, resources as erasure
    r, profile, _ = runner(fixture)
    assert r.process_one(ACCOUNT) and r.process_one(ACCOUNT)
    assert r.publish_pending(ACCOUNT).changed
    ref = account_ref(ACCOUNT)
    with fixture.stores.database.read() as db:
        erased = served_selection(db.execute(SERVED_ENTRY, (ref,)).fetchone())
    assert erased is not None
    _, _, service = erasure(fixture, max_steps=1)
    operation = delete_all(fixture)
    fixture.repositories.projection.catch_up(ACCOUNT)
    await drain(service, operation)
    with fixture.stores.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_accounts').fetchone()[0] == 0
        assert db.execute('SELECT selection_epoch FROM nlp_epoch_ledger WHERE account_ref=?',
                          (ref,)).fetchone()[0] == erased.selection_epoch
    r.findings.select(ACCOUNT, profile)
    state = r.findings.state(ACCOUNT)
    assert state['selection_epoch'] == erased.selection_epoch + 1
    assert state['mode'] == 'enabled' and read_profile(state['profile_json']).identity_digest() == erased.profile_sha256
    with pytest.raises(FindingsRetracted):
        nlp_findings_store.require_servable(erased, state, frozenset())


def test_profile_column_refuses_null_and_an_unreadable_profile_is_not_served(ready):
    ref = account_ref(ACCOUNT)
    with pytest.raises(Exception, match='NOT NULL'):
        with ready.fixture.stores.database.transaction() as db:
            db.execute('UPDATE nlp_accounts SET profile_json=NULL WHERE account_ref=?', (ref,))
    assert ready.resources.findings(ready.policy, ready.request).tasks
    with ready.fixture.stores.database.transaction() as db:
        db.execute("UPDATE nlp_accounts SET profile_json='{}' WHERE account_ref=?", (ref,))
    assert type(assert_refused(lambda: ready.resources.findings(ready.policy, ready.request))) is FindingsRetracted


# Every statement that writes nlp_accounts.mode, profile_json or selection_epoch, inserts or deletes an
# nlp_accounts row, or writes the epoch ledger.
SELECTION_WRITERS = {
    ('app/analytics/nlp_findings_store.py', 'FindingsStore._select_in'),
    ('app/analytics/nlp_findings_store.py', 'FindingsStore.withdraw_profile'),
    ('app/analytics/nlp_findings_store.py', 'FindingsStore._mode_in'),
    ('app/analytics/nlp_erasure.py', 'FindingsErasure._erase'),
    ('app/analytics/sql/0028_nlp_erasure.sql', None),
}
_SELECTION_WRITE = re.compile(
    r'\b(?:insert|replace)\s+(?:or\s+\w+\s+)?into\s+(?:nlp_accounts|nlp_epoch_ledger)\b'
    r'|\bupdate\s+(?:or\s+\w+\s+)?nlp_epoch_ledger\b'
    r'|\bdelete\s+from\s+(?:nlp_accounts|nlp_epoch_ledger)\b'
    r'|\bupdate\s+(?:or\s+\w+\s+)?nlp_accounts\s+set\b(?:(?!\bwhere\b).)*?'
    r'(?:(?<![\w.])(?:mode|profile_json|selection_epoch)\s*=|\{\})',
    re.IGNORECASE | re.DOTALL)


def _text(node):
    """The static text of a string expression. Parts only known at run time read as {}."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return ''.join(part.value if isinstance(part, ast.Constant) else '{}' for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else '{}') + (right if right is not None else '{}')
    return None


def _python_writers(path, relative):
    found = set()

    def visit(node, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = scope + (node.name,)
        text = _text(node)
        if text is not None and _SELECTION_WRITE.search(text):
            found.add((relative, '.'.join(scope) or None))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)
    visit(ast.parse(path.read_text(encoding='utf-8')), ())
    return found


def test_selection_writers_are_the_listed_functions():
    found = set()
    for top in ('app', 'tools'):
        for path in sorted((ROOT / top).rglob('*')):
            relative = path.relative_to(ROOT).as_posix()
            if path.suffix == '.py':
                found |= _python_writers(path, relative)
            elif path.suffix == '.sql' and _SELECTION_WRITE.search(path.read_text(encoding='utf-8')):
                found.add((relative, None))
    assert found == SELECTION_WRITERS


# Base analytics come back after a withdrawal or a removal, composed as in production.

BOUND_SECONDS = 60


@pytest.fixture
def composed(tmp_path, monkeypatch):
    from app.analytics import licensed_pipeline, runtime
    from tests.test_text_analysis_enrollment_runtime import verified_grants
    from tests.text_analysis_execution_fixture import close_execution_fixture, command, make_execution_fixture
    x = make_execution_fixture(tmp_path, 'joint')
    try:
        verified_grants(monkeypatch, x)
        # Stands in for an agent session that cached a current analysis admission for this account.
        monkeypatch.setattr(licensed_pipeline, 'require_cached_analysis_run', lambda store, account: None)
        scheduler = runtime.InProcessProjectionScheduler

        def notices_only(pipeline, **options):
            # Without the periodic reconciliation only a runtime notice publishes within the bound.
            return scheduler(pipeline, **{**options, 'reconciliation_interval': 3600})
        monkeypatch.setattr(runtime, 'InProcessProjectionScheduler', notices_only)
        x.service.command(x.http_policy(), command(x))
        yield x
    finally:
        close_execution_fixture(x)


def active_generation(owned):
    store = owned.findings._dependencies.store
    if store is None:
        return None
    ref = account_ref(ACCOUNT)
    with store.database.read() as db:
        row = db.execute("SELECT pipeline_revision FROM projection_generations "
                         "WHERE creator_account_id=? AND status='active'", (ref,)).fetchone()
        state = db.execute('SELECT notification_revision,acknowledged_revision FROM nlp_accounts '
                           'WHERE account_ref=?', (ref,)).fetchone()
    return (row is not None and '+nlp.snapshot.v1' in row[0], state is not None and state[0] == state[1])


@asynccontextmanager
async def held_turns(owned):
    """Hold the runtime's turns once its publication is acknowledged and nothing is scheduled. Yields the turn."""
    from tests.test_text_analysis_enrollment_runtime import eventually
    turns = threading.Lock()
    turn = owned.findings._turn

    def gated():
        with turns:
            return turn()
    owned.findings._turn = gated
    settled = lambda: ACCOUNT not in owned.scheduler._work and active_generation(owned) == (True, True)
    for _ in range(50):
        await eventually(settled)
        await asyncio.to_thread(turns.acquire)
        if settled():
            break
        turns.release()
    else:
        raise AssertionError('the runtime did not settle')
    try:
        yield turn
    finally:
        turns.release()


async def wait_for_base_publication(owned):
    started = time.monotonic()
    while time.monotonic() - started < BOUND_SECONDS and active_generation(owned) != (False, True):
        await asyncio.sleep(.05)
    assert active_generation(owned) == (False, True), 'no generation without findings within the bound'
    return round(time.monotonic() - started, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('event', ['withdraw', 'remove', 'withdraw_derived_write_fails'])
async def test_base_analytics_return_after_withdrawal_or_removal(composed, tmp_path, monkeypatch, record_property,
                                                                 event):
    from app.services import insights_service
    from tests.test_text_analysis_enrollment_runtime import configured_execution_runtime, eventually, published
    x = composed
    async with configured_execution_runtime(x, tmp_path / 'runtime.sqlite3') as (owned, service):
        await eventually(lambda: published(owned, service))
        policy = x.http_policy()
        async with held_turns(owned):
            # No turn straddles the event and no publication is in flight when it commits.
            x.source.prepare_question_identity(ACCOUNT)
            projection = owned.pipeline.projections.get(ACCOUNT)
            request = FindingsRequest(expected_generation=projection.projection_generation,
                                      expected_projection_digest=projection.projection_digest)
            assert owned.questions.findings(policy, request).tasks
            if event == 'remove':
                service.dependencies.findings.mode(ACCOUNT, 'removed')
            else:
                if event == 'withdraw_derived_write_fails':
                    def failing(digest):
                        raise ValueError('synthetic_derived_write_failure')
                    monkeypatch.setattr(service.dependencies.findings, 'withdraw_profile', failing)
                try:
                    service.dependencies.learn(x.environment.catalog(
                        sequence=3, withdrawals=[x.profile.identity_digest()],
                        expires=int(x.f.clock.now.timestamp()) + 3600))
                except ValueError as error:
                    assert str(error) == 'synthetic_derived_write_failure'
            # Until the replacement is published, base and findings reads answer that analytics are being prepared.
            with pytest.raises(ProjectionUnavailable) as base:
                await insights_service.active_projection(ACCOUNT)
            assert base.value.availability == 'building'
            assert_refused(lambda: owned.questions.findings(policy, request))
        record_property('seconds_to_publication', await wait_for_base_publication(owned))
        replacement = await insights_service.active_projection(ACCOUNT)
        assert '+nlp.snapshot.v1' not in replacement.pipeline_revision
        assert_refused(lambda: owned.questions.findings(policy, request))
        with pytest.raises(ProjectionUnavailable):
            owned.questions.findings(policy, FindingsRequest(
                expected_generation=replacement.projection_generation,
                expected_projection_digest=replacement.projection_digest))
        assert not owned.findings.observed_failures


@pytest.mark.asyncio
async def test_turn_reads_the_stored_profile_before_its_mode_check(composed, tmp_path):
    from app.services import insights_service
    from tests.test_text_analysis_enrollment_runtime import configured_execution_runtime, eventually, published
    x = composed
    async with configured_execution_runtime(x, tmp_path / 'runtime.sqlite3') as (owned, service):
        await eventually(lambda: published(owned, service))
        policy, ref = x.http_policy(), account_ref(ACCOUNT)
        database = service.dependencies.findings.database
        async with held_turns(owned) as turn:
            x.source.prepare_question_identity(ACCOUNT)
            projection = owned.pipeline.projections.get(ACCOUNT)
            request = FindingsRequest(expected_generation=projection.projection_generation,
                                      expected_projection_digest=projection.projection_digest)
            service.dependencies.findings.mode(ACCOUNT, 'removed')
            # The turn never reads a null profile: the column refuses it.
            with pytest.raises(Exception, match='NOT NULL'):
                with database.transaction() as db:
                    db.execute('UPDATE nlp_accounts SET profile_json=NULL WHERE account_ref=?', (ref,))
            with database.read() as db:
                stored = db.execute('SELECT profile_json FROM nlp_accounts WHERE account_ref=?', (ref,)).fetchone()[0]
            with database.transaction() as db:
                db.execute("UPDATE nlp_accounts SET profile_json='{}' WHERE account_ref=?", (ref,))
            # An unreadable profile fails the turn before its mode check, so a removed account sends no notice.
            with pytest.raises(ValueError) as failed:
                await asyncio.to_thread(turn)
            frames = [entry.name for entry in failed.traceback]
            assert frames[frames.index('_current_enrollment_turn') + 1] == 'read_profile'
            # Publication reads the profile first too, so no notice could have replaced the generation.
            with pytest.raises(ValueError):
                await asyncio.to_thread(owned.findings._generation_pipeline, ACCOUNT)
            with pytest.raises(ProjectionUnavailable) as base:
                await insights_service.active_projection(ACCOUNT)
            assert base.value.availability == 'building'
            assert_refused(lambda: owned.questions.findings(policy, request))
            with database.transaction() as db:
                db.execute('UPDATE nlp_accounts SET profile_json=? WHERE account_ref=?', (stored, ref))
        # Once the profile reads again, the next turn's notice brings base analytics back.
        await wait_for_base_publication(owned)
        assert '+nlp.snapshot.v1' not in (await insights_service.active_projection(ACCOUNT)).pipeline_revision
        assert_refused(lambda: owned.questions.findings(policy, request))


def test_publication_read_without_its_fence_binds_no_reference():
    with pytest.raises(AttributeError, match="'fence'"):
        query_publication.evidence_fence(lambda account, identity, budget: None)
    with pytest.raises(AttributeError, match="'fence'"):
        query_publication.evidence_fence(None)


def test_no_reference_is_bound_before_the_entry_read():
    fence = query_publication.PublicationFence(None)
    with pytest.raises(ValueError, match='publication_scope_binding_changed'):
        fence.evidence_fence()
