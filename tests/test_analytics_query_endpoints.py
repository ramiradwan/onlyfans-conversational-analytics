"""Exercise authenticated questions against real encrypted canonical storage."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from shutil import copyfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.factory import create_analytics_stores
from app.analytics.identity import canonical_identity
from app.analytics.pipeline import AnalyticsPipeline
from app.analytics.query_execution import QuestionBudget, QuestionLimits, QuestionLimitExceeded
from app.analytics.query_runtime import QuestionResources, PricingNotQualified
from app.analytics.runtime import AnalyticsRuntime
from app.analytics.scheduling import InProcessProjectionScheduler
from app.api.activation import require_activated_runtime
from app.api.dependencies import get_authenticated_account_session
from app.api.endpoints import insights
from app.api.security import csrf_token
from app.services import insights_service
from tests.kept_connections import connections_kept
from tests.test_analytics_evidence import _seed_repositories, policy, ACCOUNT, OTHER, LOCATION, NOW as FIXTURE_NOW

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]

SOURCE_NOW = datetime.now(timezone.utc).replace(microsecond=0)
NOW = SOURCE_NOW + timedelta(days=1)


class KnownSyntheticSource(HistoryAnalyticsSource):
    """Supply independently known event kinds for synthetic integration data."""

    @contextmanager
    def open_question_scope(self, account, budget):
        with super().open_question_scope(account, budget) as scope:
            original = scope.conversations
            def known(question, work):
                for conversation in original(question, work):
                    yield replace(conversation, messages=tuple(
                        replace(message, kind="message", language="en") for message in conversation.messages))
            scope.conversations = known
            yield scope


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
    indexed = getattr(request, "param", None) == "indexed"
    with stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET sent_at=?", ((SOURCE_NOW-timedelta(hours=1)).isoformat(),))
        if indexed:
            import json
            from tests.test_history_kind_adoption import synthetic_kind

            for chat in ("synthetic-chat-a", "synthetic-chat-b"):
                kind = synthetic_kind(conversation=chat)
                kind["context"]["account_id"] = ACCOUNT
                db.execute("UPDATE account_messages SET event_kind_json=? WHERE creator_account_id=? AND chat_id=?",
                           (json.dumps(kind), ACCOUNT, chat))
    source = (HistoryAnalyticsSource if indexed else KnownSyntheticSource)(stored.history)
    projection_schema = analytics_schema[2]
    copyfile(projection_schema, tmp_path / projection_schema.name)
    stores = create_analytics_stores("sqlite", projections_path=tmp_path / "analytics.sqlite3",
        activation=stored.projection_activation,
        canonical_identity_reader=lambda account: canonical_identity(source.account_read_model(account)),
        retention_clock=lambda: NOW)
    pipeline = AnalyticsPipeline(source, projections=stores.projections, clock=lambda: NOW)
    pipeline.project_account(ACCOUNT)
    resources = QuestionResources(source, pipeline, clock=lambda: NOW)
    scheduler = InProcessProjectionScheduler(pipeline)
    scheduler.request_recovery = AsyncMock()
    runtime = AnalyticsRuntime(source, pipeline, scheduler, resources)
    monkeypatch.setattr(insights_service, "analytics_runtime", lambda *args: runtime)
    app = FastAPI()
    app.include_router(insights.router)
    app.dependency_overrides[get_authenticated_account_session] = policy
    app.dependency_overrides[require_activated_runtime] = lambda: None
    with TestClient(app) as client:
        client.headers["x-csrf-token"] = csrf_token(policy())
        try:
            yield SimpleNamespace(source=source, stored=stored, pipeline=pipeline, resources=resources,
                                  scheduler=scheduler, client=client, app=app, stores=stores)
        finally:
            resources.close()
            scheduler.abort()
            stores.projections.close_retention_scheduler()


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


@pytest.mark.parametrize('stored', ['sqlite'], indirect=True)
def test_first_question_after_publication_near_trigger_recheck(ready, monkeypatch):
    x = ready
    now = [0.0]
    monkeypatch.setattr(x.source._tokens, '_clock', lambda: now[0])
    monkeypatch.setattr(x.stores.projections, 'canonical_identity_reader', x.source.read_identity)
    with x.stored.database.transaction() as db:
        db.execute('UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?',
                   (ACCOUNT,))
    candidate = x.pipeline.build_candidate(ACCOUNT)
    now[0] = 59.0
    assert x.pipeline.publish_candidate(candidate).changed
    now[0] = 61.0
    assert x.client.post('/api/v1/insights/questions', json=plan()).status_code == 200


def plan(**updates):
    return {"question": "no_later_creator_reply.v1", "timezone": "UTC",
            "start": (SOURCE_NOW-timedelta(days=1)).isoformat(), "end": SOURCE_NOW.isoformat(),
            "cutoff": NOW.isoformat(), **updates}


def test_token_identity_equals_the_canonical_read_model(ready):
    expected = canonical_identity(ready.source.account_read_model(ACCOUNT))
    with ready.source.open_question_scope(ACCOUNT, QuestionBudget(QuestionLimits())) as scope:
        assert scope.identity == expected


def test_query_to_source_round_trip(ready):
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["page"]["rows"]) == 2
    assert response.headers["cache-control"] == "no-store"
    reference = body["page"]["rows"][0]["evidence"][0]
    source = ready.client.post("/api/v1/insights/questions/evidence", json=reference)
    assert source.status_code == 200, source.text
    assert source.json()["text"] == "A\U0001f44b price \u20ac20"
    assert source.headers["cache-control"] == "no-store"
    assert "text" not in body["page"]["rows"][0]
    assert ready.client.delete("/api/v1/insights/questions/evidence").status_code == 204
    assert ready.client.post("/api/v1/insights/questions/evidence", json=reference).status_code == 404


def test_question_reuses_pinned_canonical_connection_for_evidence(ready, monkeypatch):
    original = ready.source.read_evidence_message
    scoped = []

    def observed(*args, **kwargs):
        scoped.append(
            getattr(ready.source._question_scope_local, "connection", None) is not None
        )
        return original(*args, **kwargs)

    monkeypatch.setattr(ready.source, "read_evidence_message", observed)
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    assert len(response.json()["page"]["rows"]) == 2
    assert scoped and all(scoped)


def test_production_source_preserves_missing_kind_as_undetermined(ready):
    ready.resources.source = HistoryAnalyticsSource(ready.stored.history)
    ready.resources.source.prepare_question_identity(ACCOUNT)
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    page = response.json()["page"]
    assert page["rows"] == [] and page["undetermined_conversation_count"] == 2
    assert page["coverage"]["history"] == "unknown"


def test_production_coverage_survives_publication_without_known_kinds(ready):
    from tests.analytics_coverage_fixture import seed_coverage

    with ready.stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, ("synthetic-chat-a", "synthetic-chat-b"), NOW)
    ready.pipeline.project_account(ACCOUNT)
    ready.resources.source = HistoryAnalyticsSource(ready.stored.history)
    ready.resources.source.prepare_question_identity(ACCOUNT)
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    page = response.json()["page"]
    assert page["rows"] == [] and page["undetermined_conversation_count"] == 2
    assert page["coverage"]["history"] == "complete"


def test_coverage_change_keeps_published_cursor_and_source_links(ready):
    from tests.analytics_coverage_fixture import seed_coverage

    with ready.stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, ("synthetic-chat-a", "synthetic-chat-b"), NOW)
    ready.pipeline.project_account(ACCOUNT)
    first = ready.client.post("/api/v1/insights/questions", json=plan(page_size=1)).json()
    assert first["page"]["coverage"]["history"] == "complete" and first["next_cursor"]
    reference = first["page"]["rows"][0]["evidence"][0]
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE coverage_members SET history_started_at=NULL WHERE creator_account_id=?", (ACCOUNT,))
    assert ready.client.post("/api/v1/insights/questions/evidence", json=reference).status_code == 200
    pinned = ready.client.post("/api/v1/insights/questions", json=plan(page_size=1, cursor=first["next_cursor"]))
    assert pinned.status_code == 200 and pinned.json()["page"]["coverage"]["history"] == "complete"
    ready.pipeline.project_account(ACCOUNT)
    assert ready.client.post("/api/v1/insights/questions", json=plan()).json()["page"]["coverage"]["history"] == "partial"


def test_pricing_gate_is_not_a_query_option(ready):
    response = ready.client.post("/api/v1/insights/questions", json=plan(question="pricing_discussions.v1"))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "analytics_pricing_not_qualified"
    definitions = ready.client.get("/api/v1/insights/questions").json()["questions"]
    assert definitions[1]["enabled"] is False
    ready.scheduler.request_recovery.assert_not_called()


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

    ready.resources.source = HistoryAnalyticsSource(ready.stored.history)
    ready.app.dependency_overrides[get_authenticated_account_session] = lambda: policy(account)
    ready.client.headers["x-csrf-token"] = csrf_token(policy(account))
    endpoint = "/api/v1/insights/questions"
    target = conversation_ref(account, chat)
    request = plan(question="participant_activity_decline.v1", start=(through - timedelta(days=14)).isoformat(),
                   end=through.isoformat(), cutoff=through.isoformat())

    def check_comparison(expected_revision):
        ready.pipeline.project_account(account)
        ready.resources.source.prepare_question_identity(account)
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
            detail = ready.client.post(endpoint + "/evidence", json=anchor)
            assert detail.status_code == 200, detail.text
            source = detail.json()
            assert source["location"] == {"conversation_id": chat, "message_id": message_id}
            assert source["direction"] == "inbound"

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
    ready.resources.source = HistoryAnalyticsSource(ready.stored.history)
    for owner in (account, other):
        ready.pipeline.project_account(owner)
        ready.resources.source.prepare_question_identity(owner)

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
        assert ready.client.post(endpoint + "/evidence", json=anchor).json()["text"] == message
    continuation = {**request, "cursor": first["next_cursor"]}
    second = ready.client.post(endpoint, json=continuation).json()
    row2 = second["page"]["rows"][0]
    assert (row2["earlier_messages"], row2["recent_messages"], len(row2["evidence"])) == (5, 0, 1)
    assert second["next_cursor"] is None
    use(other)
    assert ready.client.post(endpoint, json=request).json()["page"]["rows"] == []
    assert ready.client.post(endpoint + "/evidence", json=row["evidence"][0]).status_code == 404
    assert ready.client.post(endpoint, json=continuation).status_code == 422
    use(account)
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET is_deleted=1 WHERE creator_account_id=? AND message_id='orchard-8'", (account,))
        db.execute("UPDATE account_heads SET canonical_revision=2 WHERE creator_account_id=?", (account,))
    assert ready.client.post(endpoint + "/evidence", json=row["evidence"][0]).status_code == 404
    ready.pipeline.project_account(account)
    ready.resources.source.prepare_question_identity(account)
    updated = ready.client.post(endpoint, json=request).json()["page"]
    assert updated["total_matching_conversations"] == 1 and updated["undetermined_conversation_count"] == 2
    ready.scheduler.request_recovery.assert_not_awaited()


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
    ready.scheduler.request_recovery.assert_not_called()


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
        db.execute("UPDATE account_heads SET canonical_revision=8 WHERE creator_account_id=?", (ACCOUNT,))
    pinned = ready.client.post("/api/v1/insights/questions", json=plan(page_size=1, cursor=cursor))
    assert pinned.status_code == 200 and pinned.json()["page"] == second.json()["page"]


def test_changed_content_leaves_published_counts_available(ready):
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='synthetic edited source' WHERE creator_account_id=?", (ACCOUNT,))
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200
    assert "synthetic edited source" not in response.text


def test_query_does_not_materialize_an_account_or_run_analyzers(ready, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("unbounded or inference path")
    monkeypatch.setattr(ready.source, "account_read_model", forbidden)
    monkeypatch.setattr(ready.pipeline.enrichment, "enrich_conversation", forbidden)
    assert ready.client.post("/api/v1/insights/questions", json=plan()).status_code == 200


def test_missing_witness_never_becomes_an_empty_answer(ready, monkeypatch):
    monkeypatch.setattr(ready.stores.projections.activation, "get", lambda _: None)
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 503 and "rows" not in response.json()


def test_cross_account_evidence_is_refused_before_source_lookup(ready, monkeypatch):
    row = ready.client.post("/api/v1/insights/questions", json=plan()).json()["page"]["rows"][0]
    ready.app.dependency_overrides[get_authenticated_account_session] = lambda: policy(OTHER)
    ready.client.headers["x-csrf-token"] = csrf_token(policy(OTHER))
    def forbidden(*args):
        raise AssertionError("foreign evidence read")
    monkeypatch.setattr(ready.source, "read_evidence_message", forbidden)
    assert ready.client.post("/api/v1/insights/questions/evidence", json=row["evidence"][0]).status_code == 404
    ready.scheduler.request_recovery.assert_not_called()


def test_streamed_verification_stops_at_the_record_budget(ready):
    with pytest.raises(QuestionLimitExceeded):
        with ready.source.open_question_scope(ACCOUNT, QuestionBudget(QuestionLimits(max_records=1))):
            pytest.fail("oversized source was accepted")


def test_reader_capacity_is_bounded(ready):
    assert ready.resources._slots.acquire(False) and ready.resources._slots.acquire(False)
    try:
        assert ready.client.post("/api/v1/insights/questions", json=plan()).status_code == 503
    finally:
        ready.resources._slots.release()
        ready.resources._slots.release()


def test_canonical_change_during_a_query_suppresses_results(ready, monkeypatch):
    original = ready.source.read_evidence_message
    def changed(*args):
        record = original(*args)
        with ready.stored.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='synthetic concurrent edit' WHERE creator_account_id=?",
                       (ACCOUNT,))
        return record
    monkeypatch.setattr(ready.source, "read_evidence_message", changed)
    result = ready.client.post("/api/v1/insights/questions", json=plan())
    assert result.status_code in {404, 503}, result.text
    assert "rows" not in result.json() and "synthetic concurrent edit" not in result.text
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
    assert ready.client.post("/api/v1/insights/questions/evidence", json=reference).status_code == 503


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
    monkeypatch.setattr(registry, "_RUNTIMES", {1: SimpleNamespace(questions=ready.resources)})
    registry.invalidate_question_sources(ACCOUNT)
    assert ready.resources.evidence._entries
    ready.scheduler.request_recovery.assert_not_called()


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
    seed_message(db, sent_at=RETENTION_NOW-timedelta(days=31))
    calls = []
    maintenance = RetentionMaintenance(db, clock=lambda: RETENTION_NOW, on_source_change=calls.append)
    assert maintenance.run_once().expired_message_count == 1
    assert calls == [RETENTION_ACCOUNT]
    assert maintenance.run_once().expired_message_count == 0
    assert calls == [RETENTION_ACCOUNT]


def test_refresh_failure_does_not_disclose_storage_errors(ready):
    from app.persistence.retention import CreatorVaultRetention
    CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
    ready.scheduler.request_recovery.side_effect = RuntimeError("synthetic private failure")
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 503
    assert "synthetic private failure" not in response.text


def test_scope_uses_indexed_account_and_conversation_access(ready):
    with ready.stored.database.read() as db:
        rows = db.execute("EXPLAIN QUERY PLAN SELECT message_id FROM account_messages WHERE creator_account_id=? AND chat_id=? AND is_deleted=0",
                          (ACCOUNT, LOCATION.conversation_id)).fetchall()
    details = " ".join(str(row[3]) for row in rows)
    assert "SEARCH account_messages USING" in details
    assert any(f"INDEX {name} (" in details for name in ("account_messages_page", "account_messages_context"))
    assert "(creator_account_id=? AND chat_id=?)" in details


def test_pricing_handler_reads_published_topics_without_inference(ready, monkeypatch):
    from app.analytics.query_handlers import pricing_discussions
    from app.analytics.query_reader import PublishedQuestionReader
    from app.analytics.query_service import AnalyticsQuestionService, RegisteredQuestion

    def forbidden(*args, **kwargs):
        raise AssertionError("inference or full-graph materialization during read")
    monkeypatch.setattr(ready.pipeline.enrichment, "enrich_conversation", forbidden)
    monkeypatch.setattr(ready.pipeline.graph, "nodes", forbidden)
    monkeypatch.setattr(ready.pipeline.graph, "edges", forbidden)
    reader = PublishedQuestionReader(ready.source, ready.stores.projections, ACCOUNT,
        policy(), ready.resources.evidence, ready.pipeline.pipeline_revision,
        ready.pipeline.pipeline_config_digest)
    service = AnalyticsQuestionService(reader,
        [RegisteredQuestion("pricing_discussions.v1", "stored-topics.v1", pricing_discussions)],
        clock=lambda: NOW)
    result = service.execute(policy(), plan(question="pricing_discussions.v1"))
    assert len(result.page.rows) == 2
    assert result.page.coverage.analyzed_classification_count == 2
    assert all(row.reason == "pricing_discussion" for row in result.page.rows)
    assert ready.client.post("/api/v1/insights/questions",
        json=plan(question="pricing_discussions.v1")).status_code == 503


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
    result = RetentionMaintenance(stored.database, clock=lambda: FIXTURE_NOW+timedelta(days=31),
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
            winning_source_seq,is_deleted,updated_at)
            VALUES (?,'synthetic-reply',?,'synthetic-creator',
                '',?,'outbound','synthetic-reply-hash',1,2,0,?)""",
            (ACCOUNT, LOCATION.conversation_id, followup.isoformat(), SOURCE_NOW.isoformat()))
        db.execute("UPDATE account_heads SET canonical_revision=8 WHERE creator_account_id=?",
                   (ACCOUNT,))
    ready.pipeline.project_account(ACCOUNT)
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    assert response.status_code == 200, response.text
    page = response.json()["page"]
    assert len(page["rows"]) == expected_count
    assert page["undetermined_conversation_count"] == 0


@pytest.mark.parametrize("route", ["/questions", "/questions/evidence"])
def test_query_parameters_cannot_override_an_authenticated_request(ready, route):
    response = ready.client.post("/api/v1/insights" + route,
        params={"creator_account_id": OTHER}, json=plan())
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "analytics_question_invalid"
    assert OTHER not in response.text
    assert response.headers["cache-control"] == "no-store"
    ready.scheduler.request_recovery.assert_not_called()


@pytest.mark.parametrize("headers", [
    {"content-type": "text/plain"},
    {"content-type": "application/json", "content-encoding": "gzip"},
])
def test_unsupported_body_encoding_is_refused(ready, headers):
    response = ready.client.post("/api/v1/insights/questions",
        content=b"{}", headers=headers)
    assert response.status_code == 415
    assert response.headers["cache-control"] == "no-store"
    ready.scheduler.request_recovery.assert_not_called()


def test_cold_question_reads_the_publication_without_preparation(ready):
    response = ready.client.post("/api/v1/insights/questions", json=plan())
    ready.scheduler.request_recovery.assert_not_called()
    assert response.status_code == 200, response.text
    assert len(response.json()["page"]["rows"]) == 2


@pytest.fixture
def lazy_ready(ready):
    from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
    previous = ready.pipeline.projections
    store = LazySQLiteAnalyticsProjectionStore(previous.database.path,
        activation=ready.stored.projection_activation,
        canonical_identity_reader=lambda account: canonical_identity(ready.source.account_read_model(account)))
    store.ensure_ready()
    ready.pipeline.projections = store
    try:
        yield ready, store
    finally:
        ready.pipeline.projections = previous
        store.close()


@pytest.mark.parametrize('lazy', [False, True])
def test_one_analytics_connection_per_question_with_two_live_checks(ready, lazy_ready, monkeypatch, lazy):
    item, lazy_store = lazy_ready
    store = lazy_store if lazy else ready.stores.projections
    ready.pipeline.projections = store
    database = store.database
    original = database.connect
    connections = []
    def counted():
        value = original();connections.append(value);return value
    monkeypatch.setattr(database, 'connect', counted)
    result = ready.resources.execute(policy(), plan())
    assert len(result.page.rows) == 2
    assert len(connections) == 1  # Initial and final statements, one owned autocommit connection.
    ready.resources.close()
    for connection in connections:
        with pytest.raises(Exception):connection.execute('SELECT 1')


def test_connection_cost_stays_inside_original_budget_without_duplicate_opens(lazy_ready, monkeypatch):
    ready, store = lazy_ready
    from app.analytics.query_service import AnalyticsQuestionService
    from app.analytics.query_reader import PublishedQuestionReader
    from app.analytics.query_service import RegisteredQuestion
    from app.analytics.query_handlers import no_later_creator_reply
    REPLY = RegisteredQuestion('no_later_creator_reply.v1', 'canonical.v2', no_later_creator_reply)
    now = [0.0]
    original = store.database.connect
    opens = []
    def delayed():
        # A deterministic model of the native trace's slow open, not a changed
        # production clock or relaxed one-second deadline.
        now[0] += 0.22;opens.append(now[0]);return original()
    monkeypatch.setattr(store.database, 'connect', delayed)
    reader = PublishedQuestionReader(ready.source, store, ACCOUNT, policy(),
        ready.resources.evidence, ready.pipeline.pipeline_revision, ready.pipeline.pipeline_config_digest)
    service = AnalyticsQuestionService(reader, [REPLY], clock=lambda: NOW,
        monotonic=lambda: now[0], limits=QuestionLimits(wall_clock_ms=1000))
    with store.database.nothing_kept():
        response = service.execute(policy(), plan())
    assert len(response.page.rows) == 2 and opens == [0.22]


def test_publication_connection_timeout_does_not_quarantine_valid_store(lazy_ready, monkeypatch):
    ready, store = lazy_ready
    from app.analytics.query_service import AnalyticsQuestionService
    from app.analytics.query_reader import PublishedQuestionReader
    from app.analytics.query_service import RegisteredQuestion
    from app.analytics.query_handlers import no_later_creator_reply
    REPLY = RegisteredQuestion('no_later_creator_reply.v1', 'canonical.v2', no_later_creator_reply)
    now = [0.0];original = store.database.connect;opened_store = store._store
    def delayed():
        value=original();now[0] += 1.1;return value
    monkeypatch.setattr(store.database, 'connect', delayed)
    reader=PublishedQuestionReader(ready.source,store,ACCOUNT,policy(),ready.resources.evidence,
        ready.pipeline.pipeline_revision,ready.pipeline.pipeline_config_digest)
    service=AnalyticsQuestionService(reader,[REPLY],clock=lambda:NOW,monotonic=lambda:now[0])
    with store.database.nothing_kept(),pytest.raises(QuestionLimitExceeded):service.execute(policy(),plan())
    assert store._store is opened_store and not store._needs_recovery


def test_final_publication_still_rechecks_witness_on_the_request_connection(lazy_ready, monkeypatch):
    ready, store=lazy_ready
    _question_clock(monkeypatch)
    original=store.activation.get;seen=[]
    def changed(generation_id):
        seen.append(generation_id)
        return original(generation_id) if len(seen)==1 else None
    monkeypatch.setattr(store.activation,'get',changed)
    result=ready.client.post('/api/v1/insights/questions',json=plan())
    assert result.status_code==503 and 'rows' not in result.json()
    assert result.json()['detail']['code'] == 'analytics_projection_unavailable'
    assert len(seen) == 2 and seen[0] == seen[1]
    assert not ready.resources.evidence._entries


def test_final_publication_refuses_replaced_physical_file(lazy_ready, monkeypatch):
    ready,store=lazy_ready
    original=store.database._observe_private_files;seen=[]
    def changed():
        seen.append(True)
        observed=original()
        return observed if len(seen)==1 else ((-1,-1), *observed[1:])
    monkeypatch.setattr(store.database,'_observe_private_files',changed)
    from app.persistence import database
    assert store.path in database._SOUND
    result=ready.client.post('/api/v1/insights/questions',json=plan())
    assert result.status_code==503 and 'rows' not in result.json()
    assert not ready.resources.evidence._entries
    assert store._needs_recovery
    # A store that needs recovery gets no normal-close record.
    assert store.path not in database._SOUND



def test_missing_analytics_file_is_not_created_by_question(lazy_ready, tmp_path, monkeypatch):
    ready, store = lazy_ready
    missing = tmp_path / 'missing-analytics.sqlite3'
    store.path = missing
    def forbidden():
        raise AssertionError('query must not open/create a missing store')
    monkeypatch.setattr(store.database, 'connect', forbidden)
    result = ready.client.post('/api/v1/insights/questions', json=plan())
    assert result.status_code == 503 and not missing.exists()
    assert store._needs_recovery and not ready.resources.evidence._entries



def test_sql_interrupt_during_identity_read_remains_a_query_budget_error(lazy_ready, monkeypatch):
    ready, store = lazy_ready
    from app.analytics.query_service import AnalyticsQuestionService, RegisteredQuestion
    from app.analytics.query_reader import PublishedQuestionReader
    from app.analytics.query_handlers import no_later_creator_reply
    now=[0.0];opened=store._store
    def expired_identity(*, connection):
        now[0]=2.0
        connection.execute("WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x WHERE n<1000) SELECT sum(n) FROM x").fetchone()
        raise AssertionError('expired query was not interrupted')
    monkeypatch.setattr(store.database,'store_identity',expired_identity)
    reader=PublishedQuestionReader(ready.source,store,ACCOUNT,policy(),ready.resources.evidence,
        ready.pipeline.pipeline_revision,ready.pipeline.pipeline_config_digest)
    service=AnalyticsQuestionService(reader,[RegisteredQuestion('no_later_creator_reply.v1','canonical.v2',no_later_creator_reply)],
        clock=lambda:NOW,monotonic=lambda:now[0])
    with pytest.raises(QuestionLimitExceeded):service.execute(policy(),plan())
    assert store._store is opened and not store._needs_recovery


@pytest.mark.parametrize('lazy', [False, True])
@pytest.mark.parametrize('retained_cursor', [False, True])
def test_request_connection_observes_committed_changes_at_final_check(ready, lazy_ready, monkeypatch, lazy, retained_cursor):
    from app.analytics.query_reader import _QuestionSession
    item,lazy_store=lazy_ready
    store=lazy_store if lazy else ready.stores.projections
    ready.pipeline.projections=store
    held = []
    if retained_cursor:
        inner = store._store if lazy else store
        read_snapshot = inner.question_snapshot
        def retain(*args, **kwargs):
            connection = kwargs['connection']
            if not held:
                cursor = connection.execute('SELECT generation_id FROM projection_generations '
                    'UNION ALL SELECT generation_id FROM projection_generations')
                assert cursor.fetchone() is not None
                held.append(cursor)
                assert not connection.in_transaction
            return read_snapshot(*args, **kwargs)
        monkeypatch.setattr(inner, 'question_snapshot', retain)
    original=_QuestionSession.assert_current
    commits=[]
    def change_then_recheck(session,snapshot,budget):
        # A different connection commits while the request connection is open.
        # A pinned transaction/cached snapshot would wrongly hide this change.
        with store.database.transaction() as db:
            # The schema intentionally rejects metadata rewrites. Retirement
            # is a permitted committed state change and must be seen at exit.
            changed=db.execute("UPDATE projection_generations SET status='retired' WHERE generation_id=?",
                               (snapshot.generation_id,))
            assert changed.rowcount==1
        commits.append(True)
        return original(session,snapshot,budget)
    monkeypatch.setattr(_QuestionSession,'assert_current',change_then_recheck)
    response=ready.client.post('/api/v1/insights/questions',json=plan())
    assert response.status_code==503 and 'rows' not in response.json()
    assert commits==[True] and not ready.resources.evidence._entries
    for cursor in held:
        with pytest.raises(Exception): cursor.fetchone()


def test_discard_closes_idle_question_handles_and_revokes_evidence(lazy_ready):
    from app.persistence.database import LocalSQLite
    ready, store = lazy_ready
    answer = ready.resources.execute(policy(), plan())
    assert answer.page.rows
    assert LocalSQLite.open_connection_count(ready.stored.database.path) >= 1
    ready.resources.discard(ACCOUNT)
    assert ready.resources._connections.wait_closed(0)
    assert not ready.resources.evidence._entries


def test_publication_native_connection_reused_with_revoked_request_leases(lazy_ready,monkeypatch):
    ready,store=lazy_ready
    original=store.database.connect;connections=[]
    def opened():
        connection=original();connections.append(connection);return connection
    monkeypatch.setattr(store.database,'connect',opened)
    for _ in range(2):
        assert ready.client.post('/api/v1/insights/questions',json=plan()).status_code==200
    assert len(connections)==1
    ready.resources.close()
    for connection in connections:
        with pytest.raises(Exception):connection.execute('SELECT 1')


def test_request_connection_closes_on_handler_failure(lazy_ready,monkeypatch):
    ready,store=lazy_ready
    from app.analytics.query_reader import _QuestionSession
    original=store.database.connect;connections=[]
    def opened():
        connection=original();connections.append(connection);return connection
    monkeypatch.setattr(store.database,'connect',opened)
    def stop(*args,**kwargs):raise QuestionLimitExceeded()
    monkeypatch.setattr(_QuestionSession,'conversations',stop)
    with pytest.raises(QuestionLimitExceeded):ready.resources.execute(policy(),plan())
    assert len(connections)==1 and not ready.resources.evidence._entries
    with pytest.raises(Exception):connections[0].execute('SELECT 1')
    assert not store._needs_recovery



def test_final_live_file_permission_check_is_not_skipped(lazy_ready,monkeypatch):
    ready,store=lazy_ready
    from app.persistence.private_files import PrivateFileSecurityError
    original=store.database._observe_private_files;checks=[]
    def permissions():
        checks.append(True)
        if len(checks)>1:raise PrivateFileSecurityError('live permissions cannot be secured')
        return original()
    monkeypatch.setattr(store.database,'_observe_private_files',permissions)
    response=ready.client.post('/api/v1/insights/questions',json=plan())
    assert len(checks)==2 and response.status_code==503 and 'rows' not in response.json()
    assert not ready.resources.evidence._entries



def test_publication_uses_each_fresh_permission_identity_without_duplicate_stat(lazy_ready,monkeypatch):
    from pathlib import Path
    from app.persistence import database as persistence
    ready,store=lazy_ready
    original_exists=Path.exists;observe=persistence.private_file_identity
    probes=[];identities=[]
    def exists(path):
        if path is store.path:probes.append(True)
        return original_exists(path)
    def identity(path, **kwargs):
        value=observe(path, **kwargs)
        if path == store.path:identities.append(value)
        return value
    def duplicate_stat():raise AssertionError('security already returned this boundary file identity')
    monkeypatch.setattr(Path,'exists',exists)
    monkeypatch.setattr(persistence,'private_file_identity',identity)
    monkeypatch.setattr(store,'_file_identity_for_path',duplicate_stat)
    answer=ready.resources.execute(policy(),plan())
    assert len(answer.page.rows)==2
    assert len(probes)==1  # Still prevent creating a missing file before opening.
    assert len(identities)==2 and identities==[store._file_identity]*2


@pytest.mark.parametrize('boundary',[1,2])
def test_live_file_observation_time_is_in_original_question_budget(lazy_ready, monkeypatch, boundary):
    from app.persistence import database as persistence
    from app.analytics.query_service import AnalyticsQuestionService,RegisteredQuestion
    from app.analytics.query_reader import PublishedQuestionReader
    from app.analytics.query_handlers import no_later_creator_reply
    ready,store=lazy_ready;db=store.database;original=persistence.private_file_identity
    now=[0.0];seen=[];connections=[];connect=db.connect
    def opened():
        value=connect();connections.append(value);return value
    def identity(path,**kwargs):
        value=original(path,**kwargs)
        if path==store.path:
            seen.append(value)
            if len(seen)==boundary:now[0]+=1.1
        return value
    monkeypatch.setattr(persistence,'private_file_identity',identity)
    monkeypatch.setattr(db,'connect',opened)
    reader=PublishedQuestionReader(ready.source,store,ACCOUNT,policy(),ready.resources.evidence,
        ready.pipeline.pipeline_revision,ready.pipeline.pipeline_config_digest)
    service=AnalyticsQuestionService(reader,[RegisteredQuestion('no_later_creator_reply.v1','canonical.v2',no_later_creator_reply)],
        clock=lambda:NOW,monotonic=lambda:now[0],limits=QuestionLimits(wall_clock_ms=1000))
    with pytest.raises(QuestionLimitExceeded):service.execute(policy(),plan())
    assert len(seen)==boundary and not store._needs_recovery
    assert not ready.resources.evidence._entries
    for connection in connections:
        with pytest.raises(Exception):connection.execute('SELECT 1')


def test_live_permission_identities_are_not_reused_between_questions(lazy_ready, monkeypatch):
    from app.persistence import database as persistence
    ready,store=lazy_ready;original=persistence.private_file_identity;seen=[]
    def identity(path,**kwargs):
        value=original(path,**kwargs)
        if path==store.path:seen.append(value)
        return value
    monkeypatch.setattr(persistence,'private_file_identity',identity)
    for _ in range(2):assert ready.resources.execute(policy(),plan()).page.rows
    assert len(seen)==4


LONG_READ = ("WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x WHERE n<100000) "
             "SELECT sum(n) FROM x")


def _question_clock(patch):
    """Give request budgets a clock that the test moves past their deadline."""
    from functools import partial
    from app.analytics import query_runtime
    now = [0.0]
    patch.setattr(query_runtime, 'AnalyticsQuestionService',
                  partial(query_runtime.AnalyticsQuestionService, monotonic=lambda: now[0]))
    return now


def _stopped_read(connection, start, seen):
    """Run a long read and call start once SQLite is executing it."""
    from app.persistence import sqlite_api
    connection.set_trace_callback(lambda statement: start() if 'RECURSIVE' in statement else None)
    try:
        connection.execute(LONG_READ).fetchone()
    except sqlite_api.OperationalError as error:
        seen.append(error.sqlite_errorname)
        raise
    finally:
        connection.set_trace_callback(None)
    raise AssertionError('the read was not interrupted')


def _watched(lazy_ready):
    ready, store = lazy_ready
    told = []
    store.set_failure_callback(told.append)
    return ready, store, store._store, told


def _outcome(response, ready, store, opened, told):
    return (response.status_code, response.json()['detail']['code'], store._store is opened,
            store._needs_recovery, len(told), ready.scheduler.request_recovery.await_count)


def _malformed_page_error(path):
    """Return the binding's own error for a damaged table page in a scratch file."""
    from app.persistence import sqlite_api
    db = sqlite_api.connect(str(path))
    db.execute('CREATE TABLE t(x)')
    db.executemany('INSERT INTO t VALUES (?)', [('x' * 500,)] * 50)
    db.commit()
    db.close()
    damaged = bytearray(path.read_bytes())
    damaged[4096:4112] = b'\xff' * 16
    path.write_bytes(bytes(damaged))
    db = sqlite_api.connect(str(path))
    try:
        db.execute('SELECT count(*) FROM t').fetchone()
    except sqlite_api.DatabaseError as error:
        return error
    finally:
        db.close()
    raise AssertionError('the damaged page was read')


def test_budget_stopped_canonical_read_does_not_mark_the_store(lazy_ready, monkeypatch):
    from app.analytics.query_reader import _QuestionSession
    ready, store, opened, told = _watched(lazy_ready)
    seen = []
    with monkeypatch.context() as patch:
        now = _question_clock(patch)
        def expire():
            now[0] = 2.0
        def stopped(session, question, budget):
            _stopped_read(session.scope.connection, expire, seen)
        patch.setattr(_QuestionSession, 'conversations', stopped)
        response = ready.client.post('/api/v1/insights/questions', json=plan())
    assert seen == ['SQLITE_INTERRUPT']
    assert _outcome(response, ready, store, opened, told) == (
        503, 'analytics_question_limit_exceeded', True, False, 0, 0)
    answer = ready.client.post('/api/v1/insights/questions', json=plan())
    assert answer.status_code == 200 and len(answer.json()['page']['rows']) == 2


def test_budget_stopped_analytics_read_does_not_mark_the_store(lazy_ready, monkeypatch):
    ready, store, opened, told = _watched(lazy_ready)
    identity, calls, seen = store.database.store_identity, [], []
    with monkeypatch.context() as patch:
        now = _question_clock(patch)
        def expire():
            now[0] = 2.0
        def stopped(*, connection):
            calls.append(True)
            if len(calls) == 1:
                return identity(connection=connection)
            _stopped_read(connection, expire, seen)
        patch.setattr(store.database, 'store_identity', stopped)
        response = ready.client.post('/api/v1/insights/questions', json=plan())
    assert len(calls) == 2 and seen == ['SQLITE_INTERRUPT']
    assert _outcome(response, ready, store, opened, told) == (
        503, 'analytics_question_limit_exceeded', True, False, 0, 0)
    answer = ready.client.post('/api/v1/insights/questions', json=plan())
    assert answer.status_code == 200 and len(answer.json()['page']['rows']) == 2


@pytest.mark.parametrize('expired', [False, True])
def test_malformed_analytics_read_still_marks_the_store(lazy_ready, monkeypatch, tmp_path, expired):
    ready, store, opened, told = _watched(lazy_ready)
    error = _malformed_page_error(tmp_path / 'damaged.sqlite3')
    assert error.sqlite_errorname == 'SQLITE_CORRUPT'
    snapshot, calls = opened.question_snapshot, []
    with monkeypatch.context() as patch:
        now = _question_clock(patch)
        def malformed(*args, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                return snapshot(*args, **kwargs)
            now[0] = 2.0 if expired else 0.0
            raise error
        patch.setattr(opened, 'question_snapshot', malformed)
        response = ready.client.post('/api/v1/insights/questions', json=plan())
    assert len(calls) == 2
    assert _outcome(response, ready, store, opened, told) == (
        503, 'analytics_projection_storage_unavailable', False, True, 1, 1)


def test_identity_mismatch_during_a_question_still_marks_the_store(lazy_ready, monkeypatch):
    ready, store, opened, told = _watched(lazy_ready)
    identity, calls = store.database.store_identity, []
    def replaced(*, connection):
        calls.append(True)
        observed = identity(connection=connection)
        return observed if len(calls) == 1 else (observed[0], 'replaced-store', *observed[2:])
    with monkeypatch.context() as patch:
        _question_clock(patch)
        patch.setattr(store.database, 'store_identity', replaced)
        response = ready.client.post('/api/v1/insights/questions', json=plan())
    assert len(calls) == 2
    assert _outcome(response, ready, store, opened, told) == (
        503, 'analytics_projection_storage_unavailable', False, True, 1, 1)


@pytest.mark.parametrize('cause, answer', [
    ('cancelled', 'analytics_question_cancelled'),
    ('unexplained', 'analytics_question_result_invalid'),
], ids=['cancelled', 'unexplained'])
def test_interruption_with_budget_left_is_not_a_storage_failure(lazy_ready, monkeypatch, cause, answer):
    from app.analytics.query_reader import _QuestionSession
    ready, store, opened, told = _watched(lazy_ready)
    seen = []
    def evict():
        ready.resources._policies.pop(ACCOUNT, None)
    def stopped(session, question, budget):
        connection = session.scope.connection
        # Cancelled: another request evicts the account during the read and a later
        # one admits it again before the store's handler runs. Unexplained: something
        # other than the budget interrupts the read, so no error is saved.
        start = evict if cause == 'cancelled' else connection._native.interrupt
        try:
            _stopped_read(connection, start, seen)
        finally:
            ready.resources._remember(policy())
    with monkeypatch.context() as patch:
        _question_clock(patch)
        patch.setattr(_QuestionSession, 'conversations', stopped)
        response = ready.client.post('/api/v1/insights/questions', json=plan())
    assert seen == ['SQLITE_INTERRUPT']
    assert _outcome(response, ready, store, opened, told) == (503, answer, True, False, 0, 0)
    later = ready.client.post('/api/v1/insights/questions', json=plan())
    assert later.status_code == 200 and len(later.json()['page']['rows']) == 2


def test_budget_stopped_read_outside_an_sql_scope_raises_the_budget_error(lazy_ready):
    # No enclosing SQL scope translates this interruption, so the store's handler reports it.
    _, store, opened, told = _watched(lazy_ready)
    now, seen = [0.0], []
    budget = QuestionBudget(QuestionLimits(), monotonic=lambda: now[-1])
    def stop():
        try:
            budget.check()
        except QuestionLimitExceeded:
            return 1
        return 0
    database = store.question_connection_database(ACCOUNT, budget)
    with pytest.raises(QuestionLimitExceeded):
        with store.question_publications(ACCOUNT, budget), database.read() as connection:
            connection.set_progress_handler(stop, 100)
            _stopped_read(connection, lambda: now.append(2.0), seen)
    assert seen == ['SQLITE_INTERRUPT']
    assert (store._store is opened, store._needs_recovery, len(told)) == (True, False, 0)

@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.parametrize("advance_clock,damage", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("ready", ["indexed"], indirect=True)
async def test_question_reselects_after_append_with_one_budget(ready, monkeypatch, advance_clock, damage):
    from app.analytics import publication_results, sqlite_projection_store
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.query_reader import _QuestionSession

    pages = []
    read = publication_results.reply_page

    def indexed(*args):
        page = read(*args)
        assert page is not None
        pages.append(page)
        return page

    monkeypatch.setattr(publication_results, "reply_page", indexed)
    with ready.stored.database.transaction() as db:
        _append_reply(db)
    replacement = ready.pipeline.build_candidate(ACCOUNT)
    original = _QuestionSession.assert_current
    budgets = []
    now = [NOW]
    monkeypatch.setattr(ready.resources, "clock", lambda: now[0])

    def publish(session, snapshot, budget):
        budgets.append(budget)
        if len(budgets) == 1:
            if advance_clock:
                now[0] += timedelta(seconds=1)
                monkeypatch.setattr(sqlite_projection_store, "_now", lambda: now[0])
            ready.pipeline.publish_candidate(replacement)
            if damage:
                with ready.stores.database.transaction() as db:
                    db.execute("UPDATE projection_generations SET startup_receipt=zeroblob(40) WHERE status='active'")
        original(session, snapshot, budget)

    monkeypatch.setattr(_QuestionSession, "assert_current", publish)
    _question_clock(monkeypatch)
    if damage:
        with pytest.raises(ProjectionUnavailable):
            await insights_service.answer_question(policy(), plan(cutoff=None))
        assert [page[3] for page in pages] == [2]
        return
    newest = await insights_service.answer_question(policy(), plan(cutoff=None))
    assert newest.question.cutoff == NOW
    assert newest.question.snapshot.source_revision == replacement.source_revision
    assert len(budgets) == 2 and budgets[0] is budgets[1]
    assert [page[3] for page in pages] == [2, 1]
    assert newest.page.total_matching_conversations == 1


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_published_flow_keeps_question_until_retirement(ready, monkeypatch):
    from app.analytics.query_reader import _QuestionSession

    first = ready.resources.execute(policy(), plan())
    before = first.question.snapshot
    ref = first.page.rows[0].evidence[0]
    ready.resources._pending_questions = SimpleNamespace(is_pending=lambda _: True)
    with ready.stored.database.transaction() as db:
        _append_reply(db)
    original = _QuestionSession.assert_current

    replacement = ready.pipeline.build_candidate(ACCOUNT)

    def publish(session, snapshot, budget):
        ready.pipeline.publish_candidate(replacement)
        original(session, snapshot, budget)

    from app.analytics.errors import ProjectionUnavailable
    observed = ready.resources.execute(policy(), plan())
    assert observed.question.snapshot == before and observed.page == first.page
    assert ready.resources.resolve(policy(), ref).reference == ref
    with monkeypatch.context() as patch:
        patch.setattr(_QuestionSession, "assert_current", publish)
        _question_clock(patch)
        with pytest.raises(ProjectionUnavailable):
            ready.resources.execute(policy(), plan())
    with pytest.raises(EvidenceUnavailable):
        ready.resources.resolve(policy(), ref)
    newest = ready.resources.execute(policy(), plan())
    assert newest.question.snapshot.source_revision == before.source_revision + 1
    assert newest.page.total_matching_conversations == 1


def _append_reply(db):
    db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,
        sender_platform_user_id,text,sent_at,direction,content_hash,winning_stream_epoch,
        winning_source_seq,updated_at)
        VALUES (?,'extra','synthetic-chat-a','self','reply',?,'outbound','extra',1,3,?)""",
        (ACCOUNT, (SOURCE_NOW - timedelta(minutes=5)).isoformat(), SOURCE_NOW.isoformat()))


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_behind_build_publishes_only_its_start_revision(ready, monkeypatch):
    original = ready.pipeline._build
    seen = []

    def advance_during_build(*args, **kwargs):
        result = original(*args, **kwargs)
        if not seen:
            with ready.stored.database.transaction() as db:
                _append_reply(db)
            seen.append(True)
        return result

    start = ready.source.account_revision(ACCOUNT)
    monkeypatch.setattr(ready.pipeline, "_build", advance_during_build)
    candidate = ready.pipeline.build_candidate(ACCOUNT, force=True)
    assert candidate.source_revision == start and candidate.attempts == 1
    assert ready.pipeline.publish_candidate(candidate).changed
    assert ready.resources.execute(policy(), plan()).question.snapshot.source_revision == start


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_scoped_deletion_fences_the_pinned_generation(ready, monkeypatch):
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.opaque_refs import conversation_ref
    from app.analytics.query_reader import _QuestionSession
    from app.persistence.retention import CreatorVaultRetention

    a, b = [plan(filters={"conversation_ref": conversation_ref(ACCOUNT, "synthetic-chat-" + key)})
            for key in ("a", "b")]
    ref = ready.resources.execute(policy(), a).page.rows[0].evidence[0]
    previous = ready.resources.execute(policy(), b)
    original = _QuestionSession.assert_current

    def delete(session, snapshot, budget):
        CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
        original(session, snapshot, budget)

    with monkeypatch.context() as patch:
        patch.setattr(_QuestionSession, "assert_current", delete)
        with pytest.raises(ProjectionUnavailable):
            ready.resources.execute(policy(), a)
    with pytest.raises(EvidenceUnavailable):
        ready.resources.resolve(policy(), ref)
    for request in (a, plan()):
        with pytest.raises(ProjectionUnavailable):
            ready.resources.execute(policy(), request)
    assert ready.client.get("/api/v1/insights/full").status_code == 503
    assert ready.resources.execute(policy(), b).page == previous.page
    ready.pipeline.project_account(ACCOUNT)
    assert not ready.resources.execute(policy(), a).page.rows
    assert ready.client.get("/api/v1/insights/full").status_code == 200


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_edit_keeps_counts_and_refuses_old_text_until_replaced(ready):
    first = ready.resources.execute(policy(), plan())
    ref = first.page.rows[0].evidence[0]
    prior = ready.resources.resolve(policy(), ref)
    before = ready.client.get("/api/v1/insights/full").json()
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET text=? WHERE creator_account_id=? AND message_id=?",
                   ("changed", ACCOUNT, prior.location.message_id))
    with pytest.raises(EvidenceUnavailable):
        ready.resources.resolve(policy(), ref)
    stale = ready.resources.execute(policy(), plan())
    assert stale.page == first.page and prior.text not in stale.model_dump_json()
    with pytest.raises(EvidenceUnavailable):
        ready.resources.resolve(policy(), stale.page.rows[0].evidence[0])
    summary = ready.client.get("/api/v1/insights/full")
    assert summary.status_code == 200 and summary.json() == before
    ready.pipeline.project_account(ACCOUNT)
    updated = ready.resources.execute(policy(), plan())
    assert updated.question.snapshot.source_revision > first.question.snapshot.source_revision
    current = updated.page.rows[0].evidence[0]
    assert current.source_version_digest != ref.source_version_digest
    assert ready.resources.resolve(policy(), current).text == "changed"


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_pinned_expiry_or_restore_at_return(ready, monkeypatch):
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.query_reader import _QuestionSession
    from app.persistence.database import finish_canonical_change_record

    original = _QuestionSession.assert_current

    def expire(session, snapshot, budget):
        ready.resources.clock = lambda: snapshot.retention_due_at
        original(session, snapshot, budget)

    with monkeypatch.context() as patch:
        patch.setattr(_QuestionSession, "assert_current", expire)
        with pytest.raises(ProjectionUnavailable):
            ready.resources.execute(policy(), plan())
    ready.resources.clock = lambda: NOW
    with ready.stored.database.transaction() as db:
        finish_canonical_change_record(db, restored=True)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.execute(policy(), plan())


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_cut_roll_during_activation_redoes_the_candidate(ready, monkeypatch):
    from app.analytics.pipeline import ProjectionCutChanged

    store = ready.stores.projections
    pipeline = ready.pipeline
    candidate = pipeline.build_candidate(ACCOUNT, force=True)
    clock = pipeline._retention_clock

    def advance(stage, generation):
        if stage == "canonical_completed":
            monkeypatch.setattr(pipeline, "_retention_clock", lambda: clock() + timedelta(days=1))

    monkeypatch.setattr(store, "crash_hook", advance)
    with pytest.raises(ProjectionCutChanged):
        pipeline.publish_candidate(candidate)
    pipeline.discard_candidate(candidate)
    retry = pipeline.build_candidate(ACCOUNT, force=True)
    assert retry.pipeline_revision != candidate.pipeline_revision
    assert pipeline.publish_candidate(retry).changed


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_deletion_after_build_cannot_activate(ready):
    from app.analytics.errors import CanonicalRevisionChanged
    from app.persistence.projection_activation import ProjectionActivationConflict
    from app.persistence.retention import CreatorVaultRetention

    candidate = ready.pipeline.build_candidate(ACCOUNT, force=True)
    CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
    with pytest.raises((CanonicalRevisionChanged, ProjectionActivationConflict)):
        ready.pipeline.publish_candidate(candidate)
    ready.pipeline.discard_candidate(candidate)


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_findings_survive_rebuild_admission(ready, monkeypatch):
    import asyncio
    from app.analytics import nlp_report_read, recurring_mentions, runtime

    owner = AnalyticsRuntime(ready.source, ready.pipeline, ready.scheduler, ready.resources)
    monkeypatch.setattr(runtime, "analytics_runtime", lambda source: owner)
    reference = ready.resources.execute(policy(), plan()).page.rows[0].evidence[0]

    assert recurring_mentions.read_report is nlp_report_read.read_report

    def admit(resources, session, budget, query):
        asyncio.run(runtime.request_projection_rebuild(ACCOUNT, source=ready.source))
        budget.check()
        return True

    monkeypatch.setattr(nlp_report_read, "read_report", admit)
    assert ready.resources.findings(policy(), None)
    assert ready.resources.resolve(policy(), reference).reference == reference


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
def test_deletion_during_build_retries_from_clean_snapshot(ready, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention

    original = ready.pipeline._build
    attempts = []

    def remove(account, snapshot, **options):
        attempts.append(snapshot.view_revision)
        if len(attempts) == 1:
            CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
        return original(account, snapshot, **options)

    monkeypatch.setattr(ready.pipeline, "_build", remove)
    candidate = ready.pipeline.build_candidate(ACCOUNT, force=True)
    assert attempts == [candidate.source_revision - 1, candidate.source_revision]
    assert ready.pipeline.publish_candidate(candidate).changed
    assert ready.resources.execute(policy(), plan()).page.total_matching_conversations == 1


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_deletion_while_a_summary_is_assembled(ready, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention
    from app.services import insights_service

    original = insights_service._analytics_update_from_projection

    def remove(*args):
        data = original(*args)
        CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
        return data

    monkeypatch.setattr(insights_service, "_analytics_update_from_projection", remove)
    assert ready.client.get("/api/v1/insights/full").status_code == 503


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_deletion_blocks_saved_totals(ready):
    from app.persistence.retention import CreatorVaultRetention

    assert ready.client.get("/api/v1/insights/full").status_code == 200
    CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
    assert ready.client.get("/api/v1/insights/full").status_code == 503


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.parametrize("step", ["witness", "evidence"])
def test_closing_removal_after_last_lookup(ready, monkeypatch, step):
    _question_clock(monkeypatch)
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.query_reader import _QuestionSession
    from app.persistence.retention import CreatorVaultRetention

    original = _QuestionSession.assert_current
    first = ready.resources.execute(policy(), plan(page_size=1))
    quoted = ready.resources.resolve(policy(), first.page.rows[0].evidence[0])
    other = "synthetic-m2" if quoted.location.message_id == "synthetic-m1" else "synthetic-m1"
    removed = []

    def close(session, snapshot, budget):
        target, method = ((ready.stores.projections.activation, "get") if step == "witness"
                          else (ready.source, "read_evidence_message"))
        lookup = getattr(target, method)

        def remove(*args, **kwargs):
            result = lookup(*args, **kwargs)
            if not removed:
                CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, other)
                removed.append(True)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(target, method, remove)
            original(session, snapshot, budget)

    monkeypatch.setattr(_QuestionSession, "assert_current", close)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.execute(policy(), plan(page_size=1))
    assert removed


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.parametrize("activity", [False, True])
def test_scoped_question_count_keeps_account_deadline(ready, activity):
    from app.analytics.opaque_refs import conversation_ref
    from app.persistence.retention import CreatorVaultRetention

    with ready.stored.database.transaction() as db:
        db.execute("UPDATE account_messages SET sent_at=? WHERE creator_account_id=? AND message_id=?",
                   ((SOURCE_NOW - timedelta(hours=5)).isoformat(), ACCOUNT, "synthetic-m1"))
    ready.pipeline.project_account(ACCOUNT)
    full = ready.resources.execute(policy(), plan(page_size=1))
    assert full.next_cursor and full.question.snapshot.source_message_count == 2
    second = ready.resources.execute(policy(), plan(page_size=1, cursor=full.next_cursor))
    assert second.question.snapshot == full.question.snapshot
    CreatorVaultRetention(ready.stored.database, clock=lambda: NOW).delete_message(ACCOUNT, "synthetic-m1")
    request = plan(page_size=1, filters={"conversation_ref": conversation_ref(ACCOUNT, "synthetic-chat-b")})
    if activity:
        request.update(question="participant_activity_decline.v1", start=(NOW - timedelta(days=14)).isoformat(),
                       end=NOW.isoformat())
    scoped = ready.resources.execute(policy(), request).question.snapshot
    assert scoped.retention_due_at == full.question.snapshot.retention_due_at
    assert scoped.source_message_count == 1


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.parametrize("surface", ["question", "quote", "summary", "closing_witness"])
def test_purged_publication_refuses(ready, monkeypatch, surface):
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.opaque_refs import account_ref
    from app.analytics.query_reader import _QuestionSession

    store = ready.stores.projections
    store.rollback_retention = 0
    _question_clock(monkeypatch)
    first = ready.resources.execute(policy(), plan())
    before = first.question.snapshot.generation_id
    replacement = ready.pipeline.build_candidate(ACCOUNT, force=True)

    def replace_generation():
        ready.pipeline.publish_candidate(replacement)
        store.collect_garbage(account_ref(ACCOUNT))
        assert store.database.generation(before) is None

    if surface == "quote":
        replace_generation()
        with pytest.raises(EvidenceUnavailable):
            ready.resources.resolve(policy(), first.page.rows[0].evidence[0])
    elif surface == "summary":
        with pytest.raises(ProjectionUnavailable):
            store.published_read(ACCOUNT, lambda projection: (replace_generation(), projection)[1])
    else:
        original = _QuestionSession.assert_current

        get = store.activation.get
        switched = False

        def replace_after_witness(*args, **kwargs):
            nonlocal switched
            witness = get(*args, **kwargs)
            if not switched:
                switched = True
                replace_generation()
            return witness

        def purge(*args):
            if surface == "closing_witness":
                monkeypatch.setattr(store.activation, "get", replace_after_witness)
            else:
                replace_generation()
            original(*args)

        monkeypatch.setattr(_QuestionSession, "assert_current", purge)
        with pytest.raises(ProjectionUnavailable):
            ready.resources.execute(policy(), plan())
        assert switched == (surface == "closing_witness")


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_saved_metrics_during_append(ready):
    previous = insights_service.saved_metrics(ACCOUNT)
    assert previous is not None
    with ready.stored.database.transaction() as db:
        _append_reply(db)
    assert insights_service.saved_metrics(ACCOUNT) == previous


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
def test_question_reports_publication_instant(ready):
    from app.analytics.query_contracts import utc_instant
    snapshot = ready.resources.execute(policy(), plan()).question.snapshot
    with ready.stores.database.read() as db:
        activated, = db.execute("SELECT activated_at FROM projection_generations WHERE generation_id=?",
                                (snapshot.generation_id,)).fetchone()
    assert snapshot.derived_at == utc_instant(activated)
