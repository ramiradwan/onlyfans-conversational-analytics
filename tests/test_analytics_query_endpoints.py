"""Exercise authenticated questions against real encrypted canonical storage."""

import json
from datetime import datetime, timedelta, timezone
from shutil import copyfile
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.factory import create_analytics_stores
from app.analytics.errors import ProjectionUnavailable
from app.analytics.message_analysis.thread import MessageAnalysisFollower
from app.analytics.query_runtime import QuestionResources
from app.analytics.runtime import AnalyticsRuntime
from app.analytics.scheduling import InProcessProjectionScheduler
from app.api.activation import require_activated_runtime
from app.api.dependencies import get_authenticated_account_session
from app.api.endpoints import insights
from app.api.security import csrf_token
from app.services import insights_service
from tests.evidence_cards import card_item, post_card, read_card
from tests.kept_connections import connections_kept
from tests.message_analysis_fixture import settle_rows
from tests.test_history_kind_adoption import synthetic_kind
from tests.test_analytics_evidence import _seed_repositories, policy, ACCOUNT, OTHER, LOCATION, NOW as FIXTURE_NOW

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]

SOURCE_NOW = datetime.now(timezone.utc).replace(microsecond=0)
NOW = SOURCE_NOW + timedelta(days=1)


def event_kind(chat):
    kind = synthetic_kind(conversation=chat)
    kind["context"]["account_id"] = ACCOUNT
    return json.dumps(kind)


@pytest.fixture(params=["memory", "sqlite"])
def stored(request, tmp_path, analytics_schema):
    if request.param == "sqlite":
        for path in analytics_schema[:2]:
            copyfile(path, tmp_path / path.name)
    # The connections close before the files are deleted.
    with connections_kept():
        yield _seed_repositories(request.param, tmp_path)


@pytest.fixture
def ready(stored, tmp_path, monkeypatch, request, analytics_schema):
    with stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET sent_at=?", ((SOURCE_NOW-timedelta(hours=1)).isoformat(),))
        if getattr(request, "param", None) != "unknown":
            for chat in ("synthetic-chat-a", "synthetic-chat-b"):
                db.execute("UPDATE account_messages SET event_kind_json=? WHERE creator_account_id=? AND chat_id=?",
                           (event_kind(chat), ACCOUNT, chat))
    source = HistoryAnalyticsSource(stored.history)
    projection_schema = analytics_schema[2]
    copyfile(projection_schema, tmp_path / projection_schema.name)

    def clock():
        return NOW

    stores = create_analytics_stores(projections_path=tmp_path / "analytics.sqlite3",
                                     canonical_database=stored.database)
    rows = MessageAnalysisFollower(stored.database, stores.projections, lambda _: True, clock)

    def follow():
        settle_rows(stored.database, stores.projections.database, clock)

    follow()
    resources = QuestionResources(source, rows, clock=clock)
    scheduler = InProcessProjectionScheduler(rows)
    runtime = AnalyticsRuntime(source, rows, scheduler, resources)
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda *args: runtime)
    app = FastAPI()
    app.include_router(insights.router)
    app.dependency_overrides[get_authenticated_account_session] = policy
    app.dependency_overrides[require_activated_runtime] = lambda: None
    with TestClient(app) as client:
        client.headers["x-csrf-token"] = csrf_token(policy())
        try:
            yield SimpleNamespace(source=source, stored=stored, resources=resources,
                                  rows=rows, follow=follow, client=client, app=app, stores=stores)
        finally:
            assert rows.close(TEST_WAIT_SECONDS)
            resources.close()
            assert resources.wait_closed(TEST_WAIT_SECONDS)
            assert scheduler.abort()


@pytest.fixture
def forbid_schema_migrations(analytics_schema, monkeypatch):
    from app.persistence.migrations import MigrationRunner

    def unexpected_migration(*args, **kwargs):
        pytest.fail("The question fixture must use a copy of the initialized schema")

    monkeypatch.setattr(MigrationRunner, "_apply", unexpected_migration)


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_question_fixture_uses_initialized_schema(forbid_schema_migrations, ready):
    with ready.stored.database.read() as db:
        assert db.execute("SELECT COUNT(*) FROM account_messages").fetchone()[0] == 4


def plan(**updates):
    return {"question": "no_later_creator_reply.v1", "timezone": "UTC",
            "start": (SOURCE_NOW-timedelta(days=1)).isoformat(), "end": SOURCE_NOW.isoformat(),
            "cutoff": NOW.isoformat(), **updates}


def test_query_to_source_round_trip(ready):
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["page"]["rows"]) == 2
    assert set(body["question"]["snapshot"]) == {
        "account_ref", "source_revision", "source_message_count", "retention_due_at", "source_snapshot_digest",
    }
    assert body["question"]["cutoff"] == NOW.isoformat().replace("+00:00", "Z")
    assert response.headers["cache-control"] == "no-store"
    reference = body["page"]["rows"][0]["evidence"][0]
    source = post_card(ready.client, reference)
    assert source.status_code == 200, source.text
    assert card_item(source)["text"] == "A\U0001f44b price \u20ac20"
    card = source.json()
    assert card["schema_version"] == "analytics-evidence-context.v3"
    assert card["conversation_title"] == "Fan synthetic-participant"
    assert card["location"] == LOCATION.model_dump()
    assert card_item(source)["reference"] == reference
    assert source.headers["cache-control"] == "no-store"
    assert "text" not in body["page"]["rows"][0]
    assert ready.client.delete("/api/v1/insights/questions/evidence").status_code == 204
    assert post_card(ready.client, reference).status_code == 404


def test_question_reuses_pinned_canonical_connection_for_evidence(ready, monkeypatch):
    from app.analytics import canonical_source

    original = canonical_source.read_transaction_evidence
    connections = []

    def observed(connection, *args, **kwargs):
        assert connection.in_transaction
        connections.append(connection)
        return original(connection, *args, **kwargs)

    monkeypatch.setattr(canonical_source, "read_transaction_evidence", observed)
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    assert len(response.json()["page"]["rows"]) == 2
    assert len(connections) == 2 and connections[0] is connections[1]


@pytest.mark.parametrize("ready", ["unknown"], indirect=True)
def test_production_source_preserves_missing_kind_as_undetermined(ready):
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    page = response.json()["page"]
    assert page["rows"] == [] and page["undetermined_conversation_count"] == 2
    assert page["coverage"]["history"] == "unknown"


@pytest.mark.parametrize("ready", ["unknown"], indirect=True)
def test_coverage_survives_missing_event_kinds(ready):
    from tests.analytics_coverage_fixture import seed_coverage

    with ready.stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, ("synthetic-chat-a", "synthetic-chat-b"), NOW)
    ready.follow()
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    page = response.json()["page"]
    assert page["rows"] == [] and page["undetermined_conversation_count"] == 2
    assert page["coverage"]["history"] == "complete"


def test_coverage_change_revokes_cursor_and_keeps_exact_source_links(ready):
    from tests.analytics_coverage_fixture import seed_coverage

    with ready.stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, ("synthetic-chat-a", "synthetic-chat-b"), NOW)
    ready.follow()
    first = ready.client.post("/api/v1/insights/questions", json=plan(page_size=1)).json()
    assert first["page"]["coverage"]["history"] == "complete" and first["next_cursor"]
    reference = first["page"]["rows"][0]["evidence"][0]
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE coverage_members SET history_started_at=NULL WHERE creator_account_id=?", (ACCOUNT,))
    assert post_card(ready.client, reference).status_code == 200
    ready.follow()
    stale = ready.client.post("/api/v1/insights/questions", json=plan(page_size=1, cursor=first["next_cursor"]))
    assert stale.status_code == 422 and stale.json()["detail"]["code"] == "analytics_question_cursor_stale"
    assert ready.client.post("/api/v1/insights/questions", json=plan()).json()["page"]["coverage"]["history"] == "partial"


def test_pricing_gate_is_not_a_query_option(ready):
    response = ready.client.post("/api/v1/insights/questions", json=plan(question="pricing_discussions.v1"))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "analytics_pricing_not_qualified"
    definitions = ready.client.get("/api/v1/insights/questions").json()["questions"]
    assert definitions[1]["enabled"] is False


def test_activity_keeps_six_to_three_and_both_sources_after_final_creator_reply(ready):
    from app.analytics.opaque_refs import conversation_ref
    from tests.activity_question_fixture import seed_activity_inbox

    account, chat = "fictional-last-reply", "orchard"
    through = SOURCE_NOW - timedelta(days=1)
    with ready.stored.database.transaction() as db:
        seed_activity_inbox(db, account, through)
        # Leave room for a later creator reply inside the same comparison window.
        updated = db.execute("""UPDATE account_messages SET sent_at=?
                                WHERE creator_account_id=? AND message_id='orchard-8'""",
                             ((through - timedelta(hours=1)).isoformat(), account))
        assert updated.rowcount == 1

    ready.app.dependency_overrides[get_authenticated_account_session] = lambda: policy(account)
    ready.client.headers["x-csrf-token"] = csrf_token(policy(account))
    endpoint = "/api/v1/insights/questions"
    target = conversation_ref(account, chat)
    request = plan(question="participant_activity_decline.v1", start=(through - timedelta(days=14)).isoformat(),
                   end=through.isoformat(), cutoff=through.isoformat())

    def check_comparison(expected_revision):
        ready.follow()
        overview = ready.client.post(endpoint, json=request)
        assert overview.status_code == 200, overview.text
        all_chats = overview.json()["page"]
        assert all_chats["total_matching_conversations"] == 2
        assert {r["conversation_ref"] for r in all_chats["rows"]} == {target, conversation_ref(account, "harbor")}
        response = ready.client.post(endpoint, json={**request, "filters": {"conversation_ref": target}})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["question"]["snapshot"]["source_revision"] == expected_revision
        page = result["page"]
        assert page["total_matching_conversations"] == 1 and page["undetermined_conversation_count"] == 0
        row, = page["rows"]
        assert (row["earlier_messages"], row["recent_messages"]) == (6, 3)
        for anchor, message_id in zip(row["evidence"], ("orchard-8", "orchard-5"), strict=True):
            detail = post_card(ready.client, anchor)
            assert detail.status_code == 200, detail.text
            source = detail.json()
            assert source["location"] == {"conversation_id": chat, "message_id": message_id}
            assert source["items"][source["anchor_index"]]["direction"] == "inbound"

    check_comparison(1)
    with ready.stored.database.transaction() as db:
        inserted = db.execute("""INSERT INTO account_messages(
            creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,direction,
            content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at,event_kind_json)
            SELECT creator_account_id,'orchard-reply',chat_id,creator_account_id,'See you then.',?,'outbound',
                   'fixture-reply',winning_stream_epoch,winning_source_seq+1,0,updated_at,event_kind_json
            FROM account_messages WHERE creator_account_id=? AND message_id='orchard-8'""",
            ((through - timedelta(minutes=15)).isoformat(), account))
        assert inserted.rowcount == 1
        db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?", (account,))
    check_comparison(2)


def test_activity_catalog_reader_and_sources_are_account_bound(ready):
    from tests.activity_question_fixture import seed_activity_inbox

    account, other = "fictional-first", "fictional-second"
    through = SOURCE_NOW - timedelta(days=1)
    request = plan(question="participant_activity_decline.v1", start=(through-timedelta(days=14)).isoformat(),
                   end=through.isoformat(), cutoff=through.isoformat(), page_size=1)
    with ready.stored.database.transaction() as db:
        seed_activity_inbox(db, account, through)
        seed_activity_inbox(db, other, through, steady=True)
    ready.follow()

    def use(owner):
        ready.app.dependency_overrides[get_authenticated_account_session] = lambda: policy(owner)
        ready.client.headers["x-csrf-token"] = csrf_token(policy(owner))

    endpoint = "/api/v1/insights/questions"
    use(account)
    assert any(q["question"] == request["question"] and q["enabled"]
               for q in ready.client.get(endpoint).json()["questions"])
    answer = ready.client.post(endpoint, json=request)
    assert answer.status_code == 200, answer.text
    first = answer.json()
    page = first["page"]
    assert page["total_matching_conversations"] == 2
    assert page["evaluated_conversation_count"] == 4 and page["undetermined_conversation_count"] == 1
    row = page["rows"][0]
    assert (row["earlier_messages"], row["recent_messages"], row["coverage"]) == (6, 3, "complete")
    assert "Fictional orchard" not in answer.text
    for anchor, message in zip(row["evidence"], ("Fictional orchard note 8", "Fictional orchard note 5"), strict=True):
        assert card_item(post_card(ready.client, anchor))["text"] == message
    continuation = {**request, "cursor": first["next_cursor"]}
    second = ready.client.post(endpoint, json=continuation).json()
    row2 = second["page"]["rows"][0]
    assert (row2["earlier_messages"], row2["recent_messages"], len(row2["evidence"])) == (5, 0, 1)
    assert second["next_cursor"] is None
    use(other)
    assert ready.client.post(endpoint, json=request).json()["page"]["rows"] == []
    assert post_card(ready.client, row["evidence"][0]).status_code == 404
    assert ready.client.post(endpoint, json=continuation).status_code == 422
    use(account)
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET is_deleted=1 WHERE creator_account_id=? AND message_id='orchard-8'", (account,))
        db.execute("UPDATE account_heads SET canonical_revision=2 WHERE creator_account_id=?", (account,))
    assert post_card(ready.client, row["evidence"][0]).status_code == 404
    ready.follow()
    updated = ready.client.post(endpoint, json=request).json()["page"]
    assert updated["total_matching_conversations"] == 1 and updated["undetermined_conversation_count"] == 2


@pytest.mark.parametrize("update", [
    {"creator_account_id": OTHER}, {"gremlin": "g.V()"}, {"page_size": 0},
    {"page_size": 201}, {"page_size": True}, {"timezone": "../UTC"},
    {"start": "2026-09-18"}, {"end": "2030-01-01T00:00:00Z"},
    {"filters": {"account": OTHER}}, {"question": "unsupported.v1"},
])
def test_invalid_request_does_not_echo_input(ready, update):
    response = ready.client.post("/api/v1/insights/questions", json=plan(**update))
    assert response.status_code == 422, response.text
    assert "g.V()" not in response.text and OTHER not in response.text
    assert response.headers["cache-control"] == "no-store"


def test_csrf_and_activation_are_required(ready):
    assert ready.client.post("/api/v1/insights/questions", json=plan(),
        headers={"x-csrf-token": "invalid"}).status_code == 403
    from fastapi import HTTPException
    def inactive():
        raise HTTPException(403, "Activation is required")
    ready.app.dependency_overrides[require_activated_runtime] = inactive
    assert ready.client.post("/api/v1/insights/questions", json=plan()).status_code == 403


@pytest.mark.parametrize("body,status", [(b'{"question":"one","question":"two"}', 422),
    (b'{invalid', 422), (b'x'*16385, 413)])
def test_request_body_is_bounded_and_unambiguous(ready, body, status):
    assert ready.client.post("/api/v1/insights/questions", content=body,
        headers={"content-type":"application/json"}).status_code == status


def test_real_pagination_and_source_invalidation(ready):
    first = ready.client.post("/api/v1/insights/questions", json=plan(page_size=1)).json()
    cursor = first["next_cursor"]
    assert cursor is not None
    second = ready.client.post("/api/v1/insights/questions", json=plan(page_size=1, cursor=cursor))
    assert second.status_code == 200, second.text
    assert second.json()["next_cursor"] is None
    assert first["page"]["rows"][0]["conversation_ref"] != second.json()["page"]["rows"][0]["conversation_ref"]
    with ready.stored.database.transaction() as db:
        _append_reply(db)
    continuation = plan(page_size=1, cursor=cursor)
    behind = ready.client.post("/api/v1/insights/questions", json=continuation)
    assert behind.status_code == 503 and "page" not in behind.json()
    ready.follow()
    stale = ready.client.post("/api/v1/insights/questions", json=continuation)
    assert stale.status_code == 422 and stale.json()["detail"]["code"] == "analytics_question_cursor_stale"


def test_query_does_not_materialize_an_account_or_run_analyzers(ready, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("unbounded or inference path")
    from app.analytics.message_analysis.rows import MessageAnalyzer
    from app.analytics.message_analysis.follow import MessageAnalysisWorker
    monkeypatch.setattr(MessageAnalyzer, "__call__", forbidden)
    monkeypatch.setattr(MessageAnalysisWorker, "step", forbidden)
    assert ready.client.post("/api/v1/insights/questions", json=plan()).status_code == 200


def test_missing_witness_never_becomes_an_empty_answer(ready, monkeypatch):
    monkeypatch.setattr(ready.source, "observed_token_in", lambda *_: None)
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 503 and "rows" not in response.json()


def test_cross_account_evidence_is_refused_before_source_lookup(ready, monkeypatch):
    row = ready.client.post("/api/v1/insights/questions", json=plan()).json()["page"]["rows"][0]
    ready.app.dependency_overrides[get_authenticated_account_session] = lambda: policy(OTHER)
    ready.client.headers["x-csrf-token"] = csrf_token(policy(OTHER))
    def forbidden(*args):
        raise AssertionError("foreign evidence read")
    monkeypatch.setattr(ready.source, "read_evidence_message", forbidden)
    assert post_card(ready.client, row["evidence"][0]).status_code == 404


def test_missing_removal_fence_refuses_even_an_empty_page(ready, monkeypatch):
    from app.analytics.message_analysis import thread
    from app.analytics.opaque_refs import conversation_ref

    request = plan(filters={"conversation_ref": conversation_ref(ACCOUNT, "absent")})
    assert not ready.resources.execute(policy(), request).page.rows
    monkeypatch.setattr(thread, "publication_cut", lambda *_: None)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.execute(policy(), request)


def test_reader_capacity_is_bounded(ready):
    assert ready.resources._slots.acquire(False) and ready.resources._slots.acquire(False)
    try:
        assert ready.client.post("/api/v1/insights/questions", json=plan()).status_code == 503
    finally:
        ready.resources._slots.release()
        ready.resources._slots.release()


def test_canonical_change_during_a_query_suppresses_results(ready, monkeypatch):
    from app.analytics import canonical_source

    original = canonical_source.read_transaction_evidence
    changed = []

    def change(*args, **kwargs):
        record = original(*args, **kwargs)
        if not changed:
            with ready.stored.database.transaction() as db:
                db.execute("UPDATE account_messages SET text='synthetic concurrent edit' WHERE creator_account_id=?",
                           (ACCOUNT,))
            changed.append(True)
        return record

    monkeypatch.setattr(canonical_source, "read_transaction_evidence", change)
    result = ready.client.post("/api/v1/insights/questions", json=plan())
    assert changed and result.status_code == 503, result.text
    assert "page" not in result.json() and "synthetic concurrent edit" not in result.text
    assert not ready.resources.evidence._entries


def test_source_expiry_cannot_be_revived_by_an_old_cutoff(ready):
    ready.resources.clock = lambda: NOW + timedelta(days=91)
    result = ready.client.post("/api/v1/insights/questions", json=plan())
    assert result.status_code == 503 and "rows" not in result.json()


def test_closing_runtime_invalidates_bound_source_references(ready):
    result = ready.client.post("/api/v1/insights/questions", json=plan()).json()
    reference = result["page"]["rows"][0]["evidence"][0]
    ready.resources.close()
    assert not ready.resources.evidence._entries
    assert post_card(ready.client, reference).status_code == 503


def test_origin_and_authenticated_account_are_required(ready, monkeypatch):
    import app.api.security as security
    from fastapi import HTTPException
    monkeypatch.setattr(security, "_development_context_allowed", lambda: False)
    result = ready.client.post("/api/v1/insights/questions", json=plan(),
                              headers={"origin": "https://unrelated.invalid"})
    assert result.status_code == 403
    def denied():
        raise HTTPException(401, "Authentication is required")
    ready.app.dependency_overrides[get_authenticated_account_session] = denied
    assert ready.client.get("/api/v1/insights/questions").status_code == 401


def test_source_change_hook_keeps_unrelated_navigation(ready, monkeypatch):
    from app.analytics import runtime as registry
    ready.client.post("/api/v1/insights/questions", json=plan())
    assert ready.resources.evidence._entries
    monkeypatch.setattr(registry, "_RUNTIME", SimpleNamespace(questions=ready.resources))
    registry.invalidate_question_sources(ACCOUNT)
    assert ready.resources.evidence._entries


def test_openapi_describes_closed_question_and_evidence_bodies(ready):
    schema = ready.app.openapi()
    operation = schema["paths"]["/api/v1/insights/questions"]["post"]
    body = operation["requestBody"]["content"]["application/json"]["schema"]
    assert body["additionalProperties"] is False
    assert set(body["properties"]["question"]["enum"]) == {
        "no_later_creator_reply.v1", "pricing_discussions.v1", "participant_activity_decline.v1",
    }


def test_retention_cleanup_notifies_only_accounts_with_expired_sources(tmp_path):
    from tests.test_retention_maintenance import database, seed_message, NOW as RETENTION_NOW, ACCOUNT as RETENTION_ACCOUNT
    from app.services.retention_maintenance import RetentionMaintenance
    db = database(tmp_path / "retained.sqlite3")
    seed_message(db, sent_at=RETENTION_NOW-timedelta(days=91))
    calls = []
    maintenance = RetentionMaintenance(db, clock=lambda: RETENTION_NOW, on_source_change=calls.append)
    assert maintenance.run_once().expired_message_count == 1
    assert calls == [RETENTION_ACCOUNT]
    assert maintenance.run_once().expired_message_count == 0
    assert calls == [RETENTION_ACCOUNT]


def test_read_failure_does_not_disclose_storage_errors(ready, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic private failure")
    monkeypatch.setattr(ready.rows, "snapshot", fail)
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code >= 500
    assert "synthetic private failure" not in response.text
    assert not ready.resources.evidence._entries and ready.resources.wait_closed(0)


def test_scope_uses_indexed_account_and_conversation_access(ready):
    with ready.stored.database.read() as db:
        rows = db.execute("EXPLAIN QUERY PLAN SELECT message_id FROM account_messages WHERE creator_account_id=? AND chat_id=? AND is_deleted=0",
                          (ACCOUNT, LOCATION.conversation_id)).fetchall()
    details = " ".join(str(row[3]) for row in rows)
    assert "SEARCH account_messages USING" in details
    assert any(f"INDEX {name} (" in details for name in ("account_messages_page", "account_messages_context"))
    assert "(creator_account_id=? AND chat_id=?)" in details


def test_locator_cleanup_does_not_hold_the_resource_lock(monkeypatch):
    from threading import Event, Thread
    resources = QuestionResources(None, None)
    resources._remember(policy())
    workers = []
    original = resources.evidence.clear_account

    def clear(value):
        acquired = Event()

        def acquire():
            with resources._lock:
                acquired.set()

        worker = Thread(target=acquire)
        workers.append(worker)
        worker.start()
        worker.join(timeout=TEST_WAIT_SECONDS)
        assert not worker.is_alive()
        assert acquired.is_set()
        original(value)

    monkeypatch.setattr(resources.evidence, "clear_account", clear)
    try:
        resources._remember(policy(OTHER))
        resources.close()
        assert len(workers) == 2
    finally:
        for worker in workers:
            worker.join(timeout=TEST_WAIT_SECONDS)


def test_cache_notification_failure_does_not_stop_retention(stored):
    from app.services.retention_maintenance import RetentionMaintenance
    def failed(account):
        raise RuntimeError("synthetic private notification failure")
    result = RetentionMaintenance(stored.database, clock=lambda: FIXTURE_NOW+timedelta(days=91),
                                  on_source_change=failed).run_once()
    assert result.expired_message_count == 4


@pytest.mark.parametrize("offset,expected_count", [
    (timedelta(hours=2), 1),
    (timedelta(days=1), 1),
    (timedelta(days=1, microseconds=1), 2),
])
def test_canonical_followup_honors_selection_and_cutoff(ready, offset, expected_count):
    followup = SOURCE_NOW + offset
    with ready.stored.database.transaction() as db:
        db.execute("""INSERT INTO account_messages(
            creator_account_id,message_id,chat_id,sender_platform_user_id,
            text,sent_at,direction,content_hash,winning_stream_epoch,
            winning_source_seq,is_deleted,updated_at,event_kind_json)
            VALUES (?,'synthetic-reply',?,'synthetic-creator',
                '',?,'outbound','synthetic-reply-hash',1,2,0,?,?)""",
            (ACCOUNT, LOCATION.conversation_id, followup.isoformat(), SOURCE_NOW.isoformat(), event_kind(LOCATION.conversation_id)))
        db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?",
                   (ACCOUNT,))
    ready.follow()
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    page = response.json()["page"]
    assert len(page["rows"]) == expected_count
    assert page["undetermined_conversation_count"] == 0


@pytest.mark.parametrize("route", ["/questions", "/questions/evidence/context"])
def test_query_parameters_cannot_override_an_authenticated_request(ready, route):
    response = ready.client.post("/api/v1/insights" + route,
        params={"creator_account_id": OTHER}, json=plan())
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "analytics_question_invalid"
    assert OTHER not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("headers", [
    {"content-type": "text/plain"},
    {"content-type": "application/json", "content-encoding": "gzip"},
])
def test_unsupported_body_encoding_is_refused(ready, headers):
    response = ready.client.post("/api/v1/insights/questions",
        content=b"{}", headers=headers)
    assert response.status_code == 415
    assert response.headers["cache-control"] == "no-store"


def _append_reply(db):
    db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,
        sender_platform_user_id,text,sent_at,direction,content_hash,winning_stream_epoch,
        winning_source_seq,updated_at,event_kind_json)
        VALUES (?,'extra','synthetic-chat-a','self','reply',?,'outbound','extra',1,3,?,?)""",
        (ACCOUNT, (SOURCE_NOW - timedelta(minutes=5)).isoformat(), SOURCE_NOW.isoformat(), event_kind("synthetic-chat-a")))


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_scoped_deletion_fences_the_source_before_following(ready):
    from app.analytics.opaque_refs import conversation_ref
    from app.persistence.retention import CreatorVaultRetention

    a, b = [plan(filters={"conversation_ref": conversation_ref(ACCOUNT, f"synthetic-chat-{chat}")}) for chat in "ab"]
    ref = ready.resources.execute(policy(), a).page.rows[0].evidence[0]
    previous = ready.resources.execute(policy(), b)
    CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
    with pytest.raises(EvidenceUnavailable):
        read_card(ready.resources, policy(), ref)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.execute(policy(), b)
    assert ready.client.get("/api/v1/insights/full").status_code == 503
    ready.follow()
    assert not ready.resources.execute(policy(), a).page.rows
    other = ready.resources.execute(policy(), b)
    assert other.page.rows[0].evidence[0].message_ref == previous.page.rows[0].evidence[0].message_ref
    assert ready.client.get("/api/v1/insights/full").status_code == 200


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_replaced_source_never_displays_new_text_as_old_evidence(ready):
    first = ready.resources.execute(policy(), plan())
    ref = first.page.rows[0].evidence[0]
    prior = read_card(ready.resources, policy(), ref)
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET text=? WHERE creator_account_id=? AND message_id=?",
                   ("changed", ACCOUNT, prior.location.message_id))
    with pytest.raises(EvidenceUnavailable):
        read_card(ready.resources, policy(), ref)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.execute(policy(), plan())
    assert ready.client.get("/api/v1/insights/full").status_code == 503
    ready.follow()
    updated = ready.resources.execute(policy(), plan())
    assert updated.question.snapshot.source_revision > first.question.snapshot.source_revision
    current = updated.page.rows[0].evidence[0]
    assert current.source_version_digest != ref.source_version_digest
    assert read_card(ready.resources, policy(), current).anchor.text == "changed"


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_findings_read_keeps_existing_question_evidence(ready, monkeypatch):
    from app.analytics import nlp_report_read, recurring_mentions

    reference = ready.resources.execute(policy(), plan()).page.rows[0].evidence[0]
    assert recurring_mentions.read_report is nlp_report_read.read_report

    def read(resources, session, budget, query):
        budget.check()
        return True

    monkeypatch.setattr(nlp_report_read, "read_report", read)
    assert ready.resources.findings(policy(), None)
    assert read_card(ready.resources, policy(), reference).reference == reference


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_session_change_before_summary_returns(ready, monkeypatch):
    from app.api import security
    from app.core.config import settings

    ready.app.dependency_overrides.pop(get_authenticated_account_session)
    ready.client.cookies.set(settings.bridge_session_cookie_name, "synthetic")
    active = [policy()]
    monkeypatch.setattr(security, "connection_runtime_policy", lambda request: active[0])
    original = insights_service.build_analytics_update

    async def switched(*args):
        result = await original(*args)
        active[0] = policy(OTHER)
        return result

    monkeypatch.setattr(insights_service, "build_analytics_update", switched)
    assert ready.client.get("/api/v1/insights/full").status_code == 401


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_deletion_while_a_summary_is_assembled(ready, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention
    from app.services import insights_service

    original = insights_service._analytics_update

    def remove(*args):
        data = original(*args)
        CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
        return data

    monkeypatch.setattr(insights_service, "_analytics_update", remove)
    assert ready.client.get("/api/v1/insights/full").status_code == 503


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_deletion_blocks_saved_totals(ready):
    from app.persistence.retention import CreatorVaultRetention

    assert ready.client.get("/api/v1/insights/full").status_code == 200
    CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
    assert ready.client.get("/api/v1/insights/full").status_code == 503


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.parametrize("activity", [False, True])
def test_scoped_question_count_keeps_account_deadline(ready, activity):
    from app.analytics.opaque_refs import conversation_ref

    with ready.stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET sent_at=? WHERE creator_account_id=? AND message_id=?",
                   ((SOURCE_NOW - timedelta(hours=5)).isoformat(), ACCOUNT, "synthetic-m1"))
    ready.follow()
    full = ready.resources.execute(policy(), plan(page_size=1))
    assert full.next_cursor and full.question.snapshot.source_message_count == 2
    second = ready.resources.execute(policy(), plan(page_size=1, cursor=full.next_cursor))
    assert second.question.snapshot == full.question.snapshot
    request = plan(page_size=1, filters={"conversation_ref": conversation_ref(ACCOUNT, "synthetic-chat-b")})
    if activity:
        request.update(question="participant_activity_decline.v1", start=(NOW - timedelta(days=14)).isoformat(),
                       end=NOW.isoformat())
    scoped = ready.resources.execute(policy(), request).question.snapshot
    assert scoped.retention_due_at == full.question.snapshot.retention_due_at
    assert scoped.source_message_count == 1


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_saved_metrics_require_rows_for_the_latest_append(ready):
    previous = insights_service.saved_metrics(ACCOUNT)
    assert previous is not None
    with ready.stored.database.transaction() as db:
        _append_reply(db)
    assert insights_service.saved_metrics(ACCOUNT) is None
    ready.follow()
    current = insights_service.saved_metrics(ACCOUNT)
    assert current["source_revision"] > previous["source_revision"]
    assert current["creator_metrics"]["message_count"] == previous["creator_metrics"]["message_count"] + 1
