"""Progress scopes and refusals with local fictional data and real durable grants."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import json
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
import pytest

from app.analytics.nlp_processing import FindingsRunner
from app.api.endpoints import paid_insights
from app.security.runtime_policy import RuntimeAuthorizationDenied
from tests.continuous_analytics_fixture import ACCOUNT, advance, insert_message
from tests.test_history_kind_adoption import synthetic_kind
from tests.test_nlp_processing_publication import ConformanceAdapter, FixtureDependencies
from tests.test_text_analysis_enrollment_runtime import verified_grants
from tests.text_analysis_execution_fixture import (
    close_execution_fixture, command, execution_http_client, make_execution_fixture,
)

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
PATH = "/api/v1/nlp/recurring-views/progress"


@pytest.fixture
def scope(tmp_path, monkeypatch):
    x = make_execution_fixture(tmp_path)
    try:
        verified_grants(monkeypatch, x)
        with x.repository.database.transaction() as db:
            db.execute("DELETE FROM account_messages WHERE creator_account_id=?", (ACCOUNT,))
            now = x.f.clock.now
            for mid, when in (
                ("a-customer", now - timedelta(days=2)),
                ("b-customer", now - timedelta(days=1)),
                ("c-sender-mismatch", now),
                ("d-outgoing", now),
                ("e-system", now),
                ("f-future", now + timedelta(hours=1)),
                ("g-expired", now - timedelta(days=90)),
            ):
                insert_message(db, "chat-0", mid, when, text="Fictional studio workshop message.")
            db.execute("UPDATE account_messages SET sender_platform_user_id='other-fan' WHERE message_id='c-sender-mismatch'")
            db.execute("UPDATE account_messages SET direction='outbound' WHERE message_id='d-outgoing'")
            db.execute("UPDATE account_messages SET event_kind_json=? WHERE message_id='e-system'",
                       (json.dumps(synthetic_kind("non_message_event")),))
            advance(db)
        yield x
    finally:
        close_execution_fixture(x)


def runner(x):
    x.service.command(x.http_policy(), command(x))
    owner = x.service.bind_current(x.service.current_locators()[0]).execution
    return FindingsRunner(x.source, x.f.stores.projections, authorize=lambda _account: None,
        dependencies=FixtureDependencies(ConformanceAdapter(x.profile)),
        clock=lambda: x.f.clock.now, lease_clock=lambda: x.f.clock.now.timestamp(), canonical_execution=owner)


def read(x):
    return x.service.read_recurring_mentions_progress(x.http_policy(), ACCOUNT)


@contextmanager
def bound_runtime(x):
    """The runtime's own binding over the fixture's projection file, without its background loop."""
    from app.analytics.factory import create_analytics_stores
    from app.analytics.nlp_runtime import FindingsConfiguration, FindingsRuntime
    from app.services.text_analysis_execution import execution_service

    assert x.dependencies.close()
    x.f.stores.projections.close()
    stores = create_analytics_stores("sqlite", projections_path=x.f.stores.database.path,
        canonical_database=x.repository.database, activation=x.f.repositories.projection_activation,
        canonical_identity_reader=x.source.read_identity, lazy=True, retention_clock=lambda: x.f.clock.now)
    configuration = FindingsConfiguration(dependencies=x.construct_dependencies, authorize=lambda _account: None,
        execution=x.configuration, clock=lambda: x.f.clock.now)
    owner = FindingsRuntime(x.source, SimpleNamespace(projections=stores.projections, enrichment=None),
                            configuration, lambda _account: None)
    try:
        assert owner._bind()
        binding = owner._dependencies.binding
        assert binding.findings.database is binding.projections.database
        yield SimpleNamespace(runtime=owner, binding=binding, store=stores.projections, service=execution_service())
    finally:
        assert owner._retire() and owner.abort()
        stores.projections.close()


def bound_read(bound, x):
    return bound.service.read_recurring_mentions_progress(x.http_policy(), ACCOUNT)


def test_progress_through_the_bound_runtime_matches_the_standalone_read(scope):
    x = scope
    runner(x).reconcile(ACCOUNT)
    expected = read(x)
    assert expected.discovered == expected.pending == 3
    with bound_runtime(x) as bound:
        assert bound.service.dependencies.findings is bound.binding.findings
        assert bound_read(bound, x) == expected
        assert read(x) == expected


@contextmanager
def held_elsewhere(enter, *, seconds=5, until=lambda: False):
    """Another thread enters enter() and stays until until() is true, the seconds pass or the block ends."""
    entered, leave, state = threading.Event(), threading.Event(), {"released": False}

    def hold():
        with enter():
            entered.set()
            deadline = time.monotonic() + seconds
            while not leave.is_set() and not until() and time.monotonic() < deadline:
                time.sleep(.01)
            state["released"] = True

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert entered.wait(5)
        yield state
    finally:
        leave.set()
        holder.join(10)


def test_bound_progress_waits_for_the_store_lock_and_never_for_the_gate(scope, monkeypatch):
    from app.analytics import recurring_mentions_progress
    from app.analytics.query_execution import QuestionBudget, QuestionLimitExceeded

    x = scope
    runner(x).reconcile(ACCOUNT)
    expected = read(x)
    budgets, errors, statements = [], [], []

    class RecordedBudget(QuestionBudget):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            budgets.append(self)

    def observe(*args, original=recurring_mentions_progress.observe):
        try:
            return original(*args)
        except Exception as error:
            errors.append(error)
            raise

    def spent():
        if not budgets:
            return False
        try:
            budgets[-1].check()
        except QuestionLimitExceeded:
            return True
        return False

    monkeypatch.setattr(recurring_mentions_progress, "QuestionBudget", RecordedBudget)
    monkeypatch.setattr(recurring_mentions_progress, "observe", observe)
    app = FastAPI()
    app.include_router(paid_insights.router)
    with bound_runtime(x) as bound, execution_http_client(x, service=bound.service, app=app) as client:
        database = bound.binding.store.database
        original = database.read_snapshot

        @contextmanager
        def traced():
            with original() as connection:
                connection.set_trace_callback(statements.append)
                yield connection

        monkeypatch.setattr(database, "read_snapshot", traced)
        # The gate stays held while the read answers.
        with held_elsewhere(lambda: bound.binding.service.gate) as gate:
            assert bound_read(bound, x) == expected
            assert not gate["released"]
        # A short store lock hold delays the read, which answers once the lock is free.
        with held_elsewhere(bound.store.lifecycle_store, seconds=.5) as lock:
            assert bound_read(bound, x) == expected
            assert lock["released"]
        assert statements and not errors
        # A store lock hold that outlasts the budget. The read is refused before its first statement.
        budgets.clear()
        statements.clear()
        with held_elsewhere(bound.store.lifecycle_store, seconds=10, until=spent):
            result = client.get(PATH)
        assert result.status_code == 503 and result.headers["cache-control"] == "no-store"
        assert result.json()["detail"] == {"code": "recurring_mentions_progress_unavailable"}
        assert [type(error) for error in errors] == [QuestionLimitExceeded]
        assert len(budgets) == 1 and statements == []


@pytest.mark.parametrize("change", ["close", "swap"])
def test_bound_progress_is_unavailable_when_the_store_changes_during_the_read(scope, monkeypatch, change):
    from app.analytics import recurring_mentions_progress
    from app.analytics.errors import ProjectionStorageUnavailable

    x = scope
    runner(x).reconcile(ACCOUNT)
    reading, resume, observed = threading.Event(), threading.Event(), {}
    original = recurring_mentions_progress.incoming_participant_times

    def paused(*args):
        reading.set()
        observed["resumed"] = resume.wait(10)
        return original(*args)

    def lifecycle(owner, store):
        if not reading.wait(10):
            return
        if change == "close":
            owner.close()
        else:
            owner._mark_failed(store, None, quarantine=True)
            try:
                owner.ensure_ready()
            except ProjectionStorageUnavailable:
                observed["recovery"] = "refused"
        resume.set()

    app = FastAPI()
    app.include_router(paid_insights.router)
    with bound_runtime(x) as bound, execution_http_client(x, service=bound.service, app=app) as client:
        assert client.get(PATH).status_code == 200
        monkeypatch.setattr(recurring_mentions_progress, "incoming_participant_times", paused)
        worker = threading.Thread(target=lifecycle, args=(bound.store, bound.binding.store))
        worker.start()
        try:
            result = client.get(PATH)
        finally:
            resume.set()
            worker.join(15)
        assert result.status_code == 503 and result.headers["cache-control"] == "no-store"
        assert result.json()["detail"] == {"code": "recurring_mentions_progress_unavailable"}
        # The lifecycle operation finished while the read waited inside its snapshot.
        # A blocked operation would leave the read to resume only when its wait expires.
        assert observed["resumed"] is True
        if change == "swap":
            # Recovery cannot move the file under an open read. It is refused and retried.
            assert observed["recovery"] == "refused"
            deadline = time.monotonic() + 10
            while True:
                try:
                    bound.store.ensure_ready()
                    break
                except ProjectionStorageUnavailable:
                    assert time.monotonic() < deadline
                    time.sleep(.05)
            with bound.store.lifecycle_store() as replacement:
                assert replacement is not None and replacement is not bound.binding.store
            assert client.get(PATH).status_code == 503


@pytest.mark.parametrize("failure", [None, "closed", "recovering", "replaced", "erasing",
                                     "configuration", "database", "os"])
def test_http_progress_through_the_bound_runtime(scope, monkeypatch, failure):
    from app.analytics.errors import ProjectionStorageUnavailable
    from app.analytics.opaque_refs import account_ref
    from app.persistence import sqlite_api
    from app.persistence.database import SQLiteConfigurationError

    x = scope
    runner(x).reconcile(ACCOUNT)
    expected = read(x).model_dump(mode="json")
    injected = {"configuration": SQLiteConfigurationError("fictional"),
                "database": sqlite_api.DatabaseError("fictional"), "os": OSError("fictional")}
    app = FastAPI()
    app.include_router(paid_insights.router)
    with bound_runtime(x) as bound, execution_http_client(x, service=bound.service, app=app) as client:
        owner, store = bound.store, bound.binding.store
        raised = ProjectionStorageUnavailable
        if failure == "closed":
            owner.close()
        elif failure in ("recovering", "replaced"):
            owner._mark_failed(store, None, quarantine=True)
            if failure == "replaced":
                owner.ensure_ready()
        elif failure == "erasing":
            with bound.binding.findings.database.transaction() as db:
                db.execute("INSERT INTO nlp_erasure_state(account_ref,target_revision,account_wide,phase) "
                           "VALUES(?,1,0,'index')", (account_ref(ACCOUNT),))
            raised = ValueError
        elif failure is not None:
            def refused():
                raise injected[failure]

            monkeypatch.setattr(store.database, "read_snapshot", refused)
            raised = type(injected[failure])
        # An exception the endpoint does not answer would leave the client call here, as a server error.
        result = client.get(PATH)
        if failure is not None:
            with pytest.raises(raised):
                bound_read(bound, x)
    assert result.headers["cache-control"] == "no-store"
    if failure is None:
        assert result.status_code == 200 and result.json() == expected
    else:
        assert result.status_code == 503
        assert result.json()["detail"] == {"code": "recurring_mentions_progress_unavailable"}


def test_progress_observes_only_eligible_inbound_messages_without_publication(scope):
    x = scope
    work = runner(x)
    work.reconcile(ACCOUNT, maximum=1)
    first = read(x)
    assert first.discovered == first.pending == 1 and not first.scan_complete
    work.reconcile(ACCOUNT)
    current = read(x)
    assert current.discovered == current.pending == 3 and current.scan_complete
    assert current.source_revision == x.source.account_revision(ACCOUNT)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with x.dependencies.gate:
            assert pool.submit(read, x).result(timeout=8) == current
    assert x.f.stores.projections.get(ACCOUNT) is None


def test_progress_assessed_and_abandoned_partition(scope):
    x = scope
    work = runner(x)
    work.reconcile(ACCOUNT)
    for _ in range(5):
        claim = work.findings.claim(ACCOUNT)
        assert claim is not None
        work.findings.abandon(claim, "unsupported_input")
        if read(x).unreadable == 1:
            break
    assert read(x).unreadable == 1
    while work.process_batch(ACCOUNT, maximum=1):
        pass
    done = read(x)
    assert done.pending == done.running == 0
    assert done.assessed == 2 and done.unreadable == 1 and done.discovered == 3
    assert done.current_publication_id is None


def test_progress_offers_only_the_current_acknowledged_report(scope, monkeypatch):
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from tests.test_report_maintenance import Lifecycle

    x = scope
    work = runner(x)
    work.reconcile(ACCOUNT)
    owner = ReportMaintenance(x.repository.database, Lifecycle(x.f.stores.projections),
                              clock=lambda: x.f.clock.now.timestamp())
    assert owner.run(ACCOUNT).outcome == 'applied'
    first = read(x).current_publication_id
    assert first
    assert work.process_batch(ACCOUNT, maximum=1)
    assert read(x).current_publication_id is None
    with monkeypatch.context() as patch:
        patch.setattr(owner, '_acknowledge', lambda *args: 0)
        assert owner.run(ACCOUNT).outcome == 'applied'
        assert read(x).current_publication_id is None
    assert owner.run(ACCOUNT).outcome == 'applied'
    second = read(x).current_publication_id
    assert second and second != first
    with x.f.stores.database.read() as db:
        assert db.execute('SELECT publication_id FROM nlp_report_state').fetchone()[0] == second


def test_partly_read_messages_can_still_support_a_saved_phrase(scope):
    x = scope
    work = runner(x)
    work.reconcile(ACCOUNT)
    original = work.dependencies.adapter

    def partial(request, cancelled):
        response = json.loads(original(request, cancelled))
        for item in response["items"]:
            for task in item["tasks"]:
                payload = task["payload"]
                if payload["task"] == "concept_mentions":
                    payload.update(outcome="partial", reason="limit_reached")
                    payload["coverage"]["excluded"] = payload["coverage"]["examined"]
                    payload["coverage"]["examined"] = []
        return json.dumps(response).encode()

    work.dependencies.adapter = partial
    while work.process_batch(ACCOUNT, maximum=1):
        pass
    result = read(x)
    assert result.partly_read == result.discovered == 3
    assert result.pending == result.running == result.assessed == result.unreadable == 0
    work.dependencies.adapter = lambda *a, **k: pytest.fail("repeated inference")
    with work.findings.database.transaction() as db:
        db.execute("DELETE FROM nlp_queue_positions")
    with pytest.raises(ValueError):
        read(x)
    work.reconcile(ACCOUNT)
    recovered = read(x)
    assert recovered.partly_read == 3 and recovered.scan_complete
    assert x.f.stores.projections.get(ACCOUNT) is None


def test_http_progress_access_and_changed_scan_refusal(scope):
    x = scope
    app = FastAPI()
    app.include_router(paid_insights.router)
    with execution_http_client(x, app=app) as client:
        assert client.get(PATH).status_code == 404
        work = runner(x)
        assert client.get(PATH).status_code == 503
        work.reconcile(ACCOUNT)
        result = client.get(PATH)
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert result.json()["schema_version"] == "recurring-views-progress.v2"
        assert result.json()["discovered"] == 3
        assert client.get(PATH, params={"account": "other"}).status_code == 422
        assert client.get(PATH, headers={"sec-fetch-site": "cross-site"}).status_code == 422
        with pytest.raises(RuntimeAuthorizationDenied):
            x.service.read_recurring_mentions_progress(x.http_policy(), "another-fictional-account")
        with x.repository.database.transaction() as db:
            db.execute("DELETE FROM account_messages WHERE message_id='a-customer'")
            advance(db)
        assert client.get(PATH).status_code == 503
        work.reconcile(ACCOUNT)
        assert client.get(PATH).json()["discovered"] == 2
        x.authority.revoke(x.reference.reference_id)
        assert client.get(PATH).status_code == 403
        client.cookies.clear()
        assert client.get(PATH).status_code == 401


@pytest.mark.parametrize("change", ["edit", "license"])
def test_progress_drops_an_observation_when_the_selected_scope_changes(scope, monkeypatch, change):
    from app.analytics import recurring_mentions_progress

    x = scope
    runner(x).reconcile(ACCOUNT)
    original = recurring_mentions_progress.observe

    def observe(*args):
        result = original(*args)
        if change == "license":
            x.authority.revoke(x.reference.reference_id)
        else:
            with x.repository.database.transaction() as db:
                db.execute("DELETE FROM account_messages WHERE message_id='a-customer'")
                advance(db)
        return result

    monkeypatch.setattr(recurring_mentions_progress, "observe", observe)
    with pytest.raises(RuntimeAuthorizationDenied if change == "license" else ValueError):
        read(x)


@pytest.mark.parametrize(("case", "status", "code"), [
    ("unbound", 503, "recurring_mentions_progress_unavailable"),
    ("unbound_denied", 403, "recurring_mentions_account_unavailable"),
    ("no_enrollment", 404, "recurring_mentions_progress_unavailable"),
])
def test_http_progress_without_a_bound_service_is_unavailable(scope, monkeypatch, case, status, code):
    from dataclasses import replace
    from app.security.runtime_policy import AuthorizationEpoch
    from app.services.text_analysis_execution import configure_execution_service

    x = scope
    app = FastAPI()
    app.include_router(paid_insights.router)
    with execution_http_client(x, app=app) as client:
        if case != "no_enrollment":
            runner(x).reconcile(ACCOUNT)
            assert client.get(PATH).status_code == 200
            configure_execution_service(None)
        if case == "unbound_denied":
            admitted = paid_insights.get_runtime_policy

            def changed(request):
                policy = admitted(request)
                return replace(policy, authorization_epoch=AuthorizationEpoch(policy.authorization_epoch.value + 1))

            # The session's authorization changes after admission, so the check after the read refuses it.
            monkeypatch.setattr(paid_insights, "get_runtime_policy", changed)
        result = client.get(PATH)
    assert result.status_code == status and result.headers["cache-control"] == "no-store"
    assert result.json()["detail"] == {"code": code}


def test_future_saved_mention_matches_progress_and_report_for_automatic_opening(scope):
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from app.analytics.nlp_report_read import _coverage, _read_pages
    from app.analytics.opaque_refs import account_ref
    from tests.test_report_maintenance import Lifecycle, _insert_chat, _subject_page_request

    x = scope
    now = x.f.clock.now
    with x.repository.database.transaction() as db:
        db.execute("DELETE FROM account_messages WHERE message_id NOT IN ('a-customer','f-future')")
        _insert_chat(db, now, 'future-chat', 'second-correspondent')
        db.execute("UPDATE account_messages SET chat_id='future-chat',sender_platform_user_id='second-correspondent' "
                   "WHERE message_id='f-future'")
        db.execute("UPDATE account_messages SET text='echo'")
        advance(db)
    work = runner(x)
    original = work.dependencies.adapter

    def mentions(request, cancelled):
        response = json.loads(original(request, cancelled))
        for item in response['items']:
            for task in item['tasks']:
                payload = task['payload']
                if payload['task'] == 'concept_mentions':
                    payload.update(outcome='assessed_findings', findings=[{
                        'concept_id': 'concept.synthetic', 'span': {'start': 0, 'end': 4},
                    }])
        return json.dumps(response).encode()

    work.dependencies.adapter = mentions
    while work.process_batch(ACCOUNT, maximum=1):
        pass
    owner = ReportMaintenance(x.repository.database, Lifecycle(x.f.stores.projections), clock=lambda: now.timestamp())
    status = owner.run(ACCOUNT)
    assert (status.outcome, status.sources, status.findings) == ('applied', 2, 2)
    app = FastAPI()
    app.include_router(paid_insights.router)
    with execution_http_client(x, app=app) as client:
        observed = client.get(PATH)
        assert observed.status_code == 200
        progress = observed.json()
    ref = account_ref(ACCOUNT)
    with x.f.stores.database.read_snapshot() as db:
        state = db.execute('SELECT * FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
        coverage, window = _coverage(db, ref, state)
        ranking, evidence = _read_pages(db, ref, _subject_page_request(subject_id=None))
    assert progress['scan_complete'] and coverage['scan_complete']
    assert progress['current_publication_id'] == state['publication_id']
    assert progress['source_revision'] == state['source_revision']
    assert progress['discovered'] == progress['assessed'] == coverage['complete_messages'] == 2
    assert progress['pending'] == progress['running'] == coverage['pending_messages'] == 0
    assert progress['partly_read'] == coverage['partial_messages'] == 0
    assert ranking['items'][0]['supporting_senders'] == evidence['total'] == 2
    assert window.end.timestamp() == evidence['items'][0]['sent_at'] > state['cut_at']
    assert x.f.clock.now == now
