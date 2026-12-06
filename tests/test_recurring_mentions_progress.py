"""Progress scopes and refusals with local fictional data and real durable grants."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json

from fastapi import FastAPI
import pytest

from app.analytics.nlp_processing import FindingsRunner
from app.api.endpoints import paid_insights
from app.security.runtime_policy import RuntimeAuthorizationDenied
from tests.continuous_analytics_fixture import ACCOUNT, advance, insert_message
from tests.test_history_kind_adoption import synthetic_kind
from tests.test_nlp_processing_publication import ConformanceAdapter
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
        execution_ready=lambda _profile: True, adapter=ConformanceAdapter(x.profile),
        clock=lambda: x.f.clock.now, lease_clock=lambda: x.f.clock.now.timestamp(), canonical_execution=owner)


def read(x):
    return x.service.read_recurring_mentions_progress(x.http_policy(), ACCOUNT)


def test_progress_observes_only_eligible_inbound_messages_without_publication(scope):
    x = scope
    work = runner(x)
    work.reconcile(ACCOUNT, maximum=1)
    first = read(x)
    assert first.discovered == first.pending == 1 and not first.scan_complete
    work.reconcile(ACCOUNT)
    current = read(x)
    assert current.discovered == current.pending == 2 and current.scan_complete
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
    for _ in range(5):
        if read(x).assessed == 1:
            break
        work.process_one(ACCOUNT)
    done = read(x)
    assert done.pending == done.running == 0
    assert done.assessed == done.unreadable == 1 and done.discovered == 2
    assert done.notification_revision > done.acknowledged_revision
    work.findings.acknowledge(ACCOUNT, done.notification_revision - 1)
    assert read(x).acknowledged_revision == done.acknowledged_revision


def test_partly_read_messages_can_still_support_a_saved_phrase(scope):
    x = scope
    work = runner(x)
    work.reconcile(ACCOUNT)
    original = work.adapter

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

    work.adapter = partial
    while work.process_one(ACCOUNT):
        pass
    result = read(x)
    assert result.partly_read == result.discovered == 2
    assert result.pending == result.running == result.assessed == result.unreadable == 0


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
        assert result.json()["schema_version"] == "recurring-views-progress.v1"
        assert result.json()["discovered"] == 2
        assert client.get(PATH, params={"account": "other"}).status_code == 422
        assert client.get(PATH, headers={"sec-fetch-site": "cross-site"}).status_code == 422
        with pytest.raises(RuntimeAuthorizationDenied):
            x.service.read_recurring_mentions_progress(x.http_policy(), "another-fictional-account")
        with x.repository.database.transaction() as db:
            db.execute("DELETE FROM account_messages WHERE message_id='a-customer'")
            advance(db)
        assert client.get(PATH).status_code == 503
        work.reconcile(ACCOUNT)
        assert client.get(PATH).json()["discovered"] == 1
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
