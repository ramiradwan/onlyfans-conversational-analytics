"""Published SQLite findings, immutable filters and live source evidence."""

from contextlib import contextmanager
from uuid import uuid4
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from app.analytics.errors import InvalidAnalyticsRequest, ProjectionUnavailable
from app.analytics.evidence import EvidenceUnavailable
from app.models.insights import FindingsCategoryFilter, FindingsRequest
from app.nlp.profiles import AnalysisProfile
from tests.evidence_cards import card_item, post_card, read_card
from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture, cleanup, advance
from tests.test_history_kind_adoption import synthetic_kind
from tests.test_nlp_processing_publication import ConformanceAdapter, FIXTURES

pytestmark = pytest.mark.ci_tier("integration")


def report_snapshot(db):
    return {name: [tuple(row) for row in db.execute(f"SELECT * FROM {name} ORDER BY 1,2")]
            for name in ("nlp_report_state", "nlp_report_sources", "nlp_report_findings")}


class FixtureAdapter(ConformanceAdapter):
    def __call__(self, request, cancelled):
        response = json.loads(super().__call__(request, cancelled))
        number = int(request.items[0].text.rsplit("case", 1)[1])
        outcomes = {
            0: ("assessed_findings", "assessed_findings"),
            1: ("assessed_findings", "assessed_findings"),
            2: ("partial", "partial"),
            3: ("uncertain", "unsupported"),
            4: ("failed", "failed"),
            5: ("assessed_no_match", "uncertain"),
            6: ("unprocessed", "unprocessed"),
            7: ("unsupported", "assessed_no_match"),
        }
        for index, item in enumerate(response["items"][0]["tasks"]):
            payload = item["payload"]
            outcome = outcomes[number][index]
            payload["outcome"] = outcome
            if outcome == "partial":
                payload["coverage"].update(
                    examined=[{"start": 0, "end": 6}],
                    excluded=[{"start": 6, "end": len(request.items[0].text)}],
                )
            if outcome in ("assessed_findings", "partial"):
                if index == 0:
                    payload["findings"] = [
                        {"topic_id": c}
                        for c in self.profile.components[0].tasks[0].enabled_ids
                    ]
                else:
                    payload["findings"] = [
                        {
                            "concept_id": "concept.synthetic",
                            "span": {"start": 2, "end": 6},
                        }
                    ]
                    if outcome != "partial":
                        payload["findings"].append(
                            {
                                "concept_id": "concept.synthetic",
                                "span": {"start": 7, "end": 11},
                            }
                        )
        return json.dumps(response).encode()


class CategoryAdapter(FixtureAdapter):
    def __call__(self, request, cancelled):
        response = json.loads(super().__call__(request, cancelled))
        number = int(request.items[0].text.rsplit("case", 1)[1])
        topics = response["items"][0]["tasks"][0]["payload"]
        categories = {0: ["topic.synthetic"], 1: ["concept.synthetic"],
                      2: ["topic.partial"], 4: ["topic.synthetic", "topic.second"]}
        if number in categories:
            topics["outcome"] = "partial" if number == 2 else "assessed_findings"
            topics["findings"] = [{"topic_id": c} for c in categories[number]]
        return json.dumps(response).encode()


def make_ready(tmp_path, request, now=NOW):
    fixture = make_fixture(tmp_path, conversations=2, messages=4, now=now)
    with fixture.repositories.database.transaction() as db:
        rows = db.execute(
            "SELECT message_id FROM account_messages ORDER BY message_id"
        ).fetchall()
        for index, row in enumerate(rows):
            db.execute(
                "UPDATE account_messages SET text=? WHERE message_id=?",
                (f"😀 echo echo case{index}", row[0]),
            )
    document = json.loads((FIXTURES / "joint-profile.json").read_bytes())
    component = document["components"][0]
    component["tasks"][0]["enabled_ids"].append("topic.second")
    component["executed_labels"].append(
        {
            "task": "message_topics",
            "label_id": "topic.second",
            "description": "Other synthetic label",
        }
    )
    category_case = getattr(request, "param", None) == "categories"
    if category_case:
        for identifier in ("concept.synthetic", "topic.partial", "topic.zero", "topic.disabled"):
            component["executed_labels"].append({"task": "message_topics", "label_id": identifier,
                                                 "description": "Synthetic category"})
            if identifier != "topic.disabled":
                component["tasks"][0]["enabled_ids"].append(identifier)
    profile = AnalysisProfile.model_validate_json(json.dumps(document))
    factory = getattr(request, 'param', None)
    if not callable(factory):
        factory = CategoryAdapter if category_case else FixtureAdapter
    adapter = factory(profile)
    profile = adapter.profile

    from tests.test_report_maintenance import report_session, drain, maintained
    monkeypatch = request.getfixturevalue('monkeypatch')
    try:
        with report_session(fixture, adapter, tmp_path, monkeypatch) as x:
            drain(x)
            assert len(adapter.requests) == 8
            maintained(x, x.cut)
            publication = x.resources.findings(x.read_policy, None).publication
            plan = FindingsRequest(request_version='analytics-findings-request.v1',
                                   expected_publication_id=publication.publication_id)
            yield SimpleNamespace(fixture=fixture, runner=x.runner, resources=x.resources, profile=profile,
                                  request=plan, policy=x.read_policy, report=x, publication=publication)
    finally:
        cleanup(fixture)


@pytest.fixture
def ready(tmp_path, request):
    yield from make_ready(tmp_path, request)


@pytest.mark.parametrize("elapsed_ms", [
    pytest.param(5_000 - 1, id="under-five-seconds"),
    pytest.param(5_000 + 1, id="over-five-seconds"),
])
def test_findings_report_read_time_budget(ready, monkeypatch, elapsed_ms):
    from app.analytics import query_execution

    tick = 0.0
    budget_type = query_execution.QuestionBudget
    snapshots = ready.resources.source.history.database
    read_snapshot = snapshots.read_snapshot

    def timed_budget(limits, *, cancellation_check):
        return budget_type(limits, cancellation_check=cancellation_check, monotonic=lambda: tick)

    @contextmanager
    def delayed_snapshot():
        nonlocal tick
        with read_snapshot() as db:
            tick = elapsed_ms / 1_000
            yield db

    monkeypatch.setattr(query_execution, "QuestionBudget", timed_budget)
    monkeypatch.setattr(snapshots, "read_snapshot", delayed_snapshot)
    if elapsed_ms > 5_000:
        with pytest.raises(query_execution.QuestionLimitExceeded):
            ready.resources.findings(ready.policy, ready.request)
    else:
        assert ready.resources.findings(ready.policy, ready.request).publication == ready.publication


def test_system_event_reclassification_invalidates_counts_until_maintenance(ready):
    from tests.test_report_maintenance import maintained
    with ready.fixture.repositories.database.transaction() as db:
        db.execute('UPDATE account_messages SET event_kind_json=? WHERE creator_account_id=? AND message_id=?',
                   (json.dumps(synthetic_kind('non_message_event')), ACCOUNT, 'm-0-0'))
        advance(db)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.findings(ready.policy, ready.request.model_copy(update={'evidence_offset': 100}))
    maintained(ready.report, ready.report.cut)
    publication = ready.resources.findings(ready.policy, None).publication
    assert publication != ready.publication
    plan = ready.request.model_copy(update={'expected_publication_id': publication.publication_id})
    response = ready.resources.findings(ready.policy, plan)
    assert [task.eligible_messages for task in response.tasks] == [7, 7]


def test_published_both_tasks_counts_coverage_labels_and_exact_repeated_spans(ready):
    response = ready.resources.findings(ready.policy, ready.request)
    topics, mentions = response.tasks
    assert topics.task == "message_topics" and mentions.task == "concept_mentions"
    assert topics.eligible_messages == mentions.eligible_messages == 8
    assert (
        topics.complete_messages,
        topics.partial_messages,
        topics.uncertain_messages,
        topics.failed_messages,
        topics.unsupported_messages,
        topics.pending_messages,
    ) == (3, 1, 1, 1, 1, 1)
    assert (
        mentions.complete_messages,
        mentions.partial_messages,
        mentions.uncertain_messages,
        mentions.failed_messages,
        mentions.unsupported_messages,
        mentions.pending_messages,
    ) == (3, 1, 1, 1, 1, 1)
    assert topics.rows[0].supporting_messages == 3
    assert topics.rows[0].complete_supporting_messages == 2
    assert topics.rows[0].share_of_complete_messages == 2 / 3
    assert (
        topics.rows[1].label_status == "id_only"
        and topics.rows[1].display_label == "topic.second"
    )
    assert topics.rows[0].label_status == "id_only"
    assert (
        mentions.rows[0].occurrences == 5 and mentions.rows[0].supporting_messages == 3
    )
    assert "text" not in response.model_dump_json()
    item = next(
        e
        for e in response.evidence_page.items
        if e.reference.span is not None and e.reference.span.start == 7
    )
    resolved = read_card(ready.resources, ready.policy, item.reference)
    assert resolved.anchor.text[7:11] == "echo"
    assert (resolved.anchor.browser_span.start, resolved.anchor.browser_span.end) == (8, 12)


def test_missing_declared_labels_never_substitute_an_unverified_catalogue(ready):
    from app.nlp.presentation import catalogue_resolver
    with pytest.raises(ValueError, match='nlp_presentation_identity'):
        catalogue_resolver(ready.profile, b'{}')


def test_shared_published_wire_fixture(ready, tmp_path):
    response = ready.resources.findings(ready.policy, ready.request)
    start = ready.fixture.clock.now - timedelta(days=8) + timedelta(minutes=2)
    comparison = ready.resources.findings(
        ready.policy,
        ready.request.model_copy(
            update={"start_date": start, "end_date": start + timedelta(minutes=2)}
        ),
    )
    item = next(
        e
        for e in response.evidence_page.items
        if e.reference.span is not None and e.reference.span.start == 7
    )
    resolved = read_card(ready.resources, ready.policy, item.reference)
    values = {
        "findings-response.v5.json": response.model_dump(mode="json"),
        "findings-comparison.v5.json": comparison.model_dump(mode="json"),
        "findings-evidence.v5.json": {
            "account_id": ACCOUNT,
            "resolved_evidence": resolved.model_dump(mode="json"),
        },
    }
    for name, value in values.items():
        target = tmp_path / name
        target.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(target)
    assert comparison.comparison.availability == "available"


def test_filter_comparison_boundary_conversation_and_zero_denominator(ready):
    from app.analytics.opaque_refs import conversation_ref

    start = ready.fixture.clock.now - timedelta(days=8) + timedelta(minutes=2)
    plan = ready.request.model_copy(
        update={
            "start_date": start,
            "end_date": start + timedelta(minutes=2),
            "conversation_ref": conversation_ref(ACCOUNT, "chat-0"),
            "conversation_limit": 1,
        }
    )
    response = ready.resources.findings(ready.policy, plan)
    assert [t.eligible_messages for t in response.tasks] == [2, 2]
    assert [t.complete_messages for t in response.tasks] == [0, 0]
    assert response.tasks[0].rows[0].partial_supporting_messages == 1
    assert response.tasks[0].rows[0].share_of_complete_messages is None
    assert response.comparison.availability == "available"
    assert [t.complete_messages for t in response.comparison.tasks] == [2, 2]
    assert response.comparison.requested_window.end == start
    assert response.comparison.requested_window.start == start - timedelta(minutes=2)
    assert all(e.reference.sent_at >= start for e in response.evidence_page.items)
    point = ready.resources.findings(
        ready.policy, plan.model_copy(update={"end_date": start})
    )
    assert (
        point.tasks[0].eligible_messages == 1 and point.tasks[0].partial_messages == 1
    )
    assert point.comparison.unavailable_reason == "zero_width_window"
    assert (
        ready.resources.findings(
            ready.policy, ready.request
        ).comparison.unavailable_reason
        == "unbounded_window"
    )
    outbound = ready.resources.findings(
        ready.policy, ready.request.model_copy(update={"direction": "outbound"})
    )
    assert (
        outbound.tasks[0].eligible_messages == 4
        and outbound.tasks[0].complete_messages == 2
    )


def test_mutable_jobs_and_source_index_cannot_change_published_counts(ready):
    before = ready.resources.findings(ready.policy, ready.request)
    with ready.fixture.stores.projections.database.transaction() as db:
        db.execute("DELETE FROM nlp_jobs")
        db.execute("DELETE FROM nlp_sources")
    assert ready.resources.findings(ready.policy, ready.request) == before


def test_scoped_report_omits_other_conversation_after_removal(ready):
    from app.analytics.opaque_refs import conversation_ref
    from app.persistence.retention import CreatorVaultRetention

    chat = conversation_ref(ACCOUNT, "chat-1")
    request = ready.request.model_copy(update={"conversation_ref": chat})
    before = ready.resources.findings(ready.policy, request)
    assert before.conversation_page.total == 2
    CreatorVaultRetention(ready.fixture.repositories.database, clock=lambda: ready.fixture.clock.now).delete_message(
        ACCOUNT, "m-0-0")
    after = ready.resources.findings(ready.policy, request)
    assert after.tasks == before.tasks
    assert [item.conversation_ref for item in after.conversation_page.items] == [chat]


def test_live_delete_and_expiry_revoke_summary_and_registered_evidence(ready):
    from app.persistence.retention import CreatorVaultRetention

    response = ready.resources.findings(ready.policy, ready.request)
    reference = response.evidence_page.items[0].reference
    CreatorVaultRetention(
        ready.fixture.repositories.database, clock=lambda: ready.fixture.clock.now
    ).delete_all(ACCOUNT)
    with pytest.raises(EvidenceUnavailable):
        read_card(ready.resources, ready.policy, reference)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.findings(ready.policy, ready.request)


def test_expired_generation_does_not_return_saved_findings(ready):
    ready.fixture.clock.now += timedelta(days=100)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.findings(ready.policy, ready.request)


@pytest.mark.parametrize("category_filtered", [False, True])
def test_full_source_capacity_is_counted_once_across_tasks_comparison_and_evidence(
    ready, category_filtered,
):
    from app.analytics.nlp_read_projection import aggregate_categories, _labels
    from app.analytics.query_execution import QuestionBudget, QuestionLimits
    from app.analytics.nlp_report_read import _canonical
    from app.analytics.opaque_refs import account_ref

    with ready.fixture.repositories.database.read() as db:
        labels = _labels(_canonical(db, ACCOUNT, {}))
    budget = QuestionBudget(QuestionLimits(max_records=100_000, wall_clock_ms=5000), monotonic=lambda: 0)
    plan = ready.request.model_copy(update={
        'start_date': ready.fixture.clock.now - timedelta(days=9), 'end_date': ready.fixture.clock.now,
        'evidence_limit': 2, 'category_filter': FindingsCategoryFilter(task='message_topics',
            category_id='topic.synthetic') if category_filtered else None})
    # Expand only the synthetic population for this query. The two displayed locators stay bounded.
    with ready.fixture.stores.projections.database.read() as source:
        columns = [row[1] for row in source.execute('PRAGMA table_info(nlp_report_sources)')]
        rows = [tuple(row) for row in source.execute('SELECT * FROM nlp_report_sources')]
        findings = [tuple(row) for row in source.execute('SELECT * FROM nlp_report_findings')]
        schema = [row[0] for row in source.execute("SELECT sql FROM sqlite_master WHERE "
            "tbl_name IN ('nlp_report_sources','nlp_report_findings') AND sql IS NOT NULL AND type IN ('table','index') "
            "ORDER BY type DESC")]
    from app.persistence import sqlite_api
    from contextlib import closing
    with closing(sqlite_api.connect(':memory:')) as db:
        db.row_factory = sqlite_api.Row
        for ddl in schema:
            db.execute(ddl)
        db.executemany('INSERT INTO nlp_report_sources VALUES(' + ','.join('?' for _ in columns) + ')', rows)
        db.executemany('INSERT INTO nlp_report_findings VALUES(' + ','.join('?' for _ in findings[0]) + ')', findings)
        projected = ','.join("printf('additional-%06d',i)" if k in ('message_id', 'source_ref')
                             else 's.' + k for k in columns)
        db.execute(f"""WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<99992)
            INSERT INTO nlp_report_sources SELECT {projected} FROM n CROSS JOIN nlp_report_sources s
            WHERE s.message_id='m-0-3'""")
        state = dict(account_ref=account_ref(ACCOUNT), scan_complete=True)
        result = aggregate_categories(db, state, ready.profile, labels, plan, budget)
        assert [t['eligible_messages'] for t in result['tasks']] == [100_000, 100_000]
        assert result['comparison']['availability'] == 'available'
        assert len(result['evidence']) == 2 and result['evidence_total'] > 2
        assert budget.records_examined <= 2


@pytest.fixture
def api(ready, monkeypatch, tmp_path):
    from tests.test_recurring_report_route import report_client
    with report_client(ready.report, tmp_path / 'http.sqlite3', monkeypatch) as (client, scheduled, _):
        yield client, scheduled


def test_api_publication_fence_filters_and_existing_unicode_evidence(api, ready):
    client, scheduler = api
    query = ready.request.model_dump(mode="json", exclude_none=True)
    response = client.get("/api/v1/insights/findings", params=query)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["requested_window"]["start"] is None
    evidence = next(
        item["reference"]
        for item in response.json()["evidence_page"]["items"]
        if item["reference"]["span"] and item["reference"]["span"]["start"] == 7
    )
    resolved = post_card(client, evidence)
    assert resolved.status_code == 200, resolved.text
    assert card_item(resolved)["text"][7:11] == "echo"
    mismatch = client.get(
        "/api/v1/insights/findings", params={**query, "expected_publication_id": uuid4().hex}
    )
    assert (
        mismatch.status_code == 503
        and mismatch.json()["detail"]["code"] == "report_publication_changed"
    )
    assert mismatch.headers["cache-control"] == "no-store"
    assert not scheduler
    for extra in (
        {"account_id": "other"},
        {"direction": "sideways"},
        {"evidence_limit": 101},
    ):
        assert (
            client.get(
                "/api/v1/insights/findings", params={**query, **extra}
            ).status_code
            == 422
        )
    duplicate = list(query.items()) + [("direction", "all")]
    assert client.get("/api/v1/insights/findings", params=duplicate).status_code == 422


def test_read_slot_and_shutdown_refuse_findings_without_execution(ready):
    from app.analytics.errors import ProjectionBackpressure

    assert ready.resources._slots.acquire(blocking=False)
    assert ready.resources._slots.acquire(blocking=False)
    try:
        with pytest.raises(ProjectionBackpressure):
            ready.resources.findings(ready.policy, ready.request)
    finally:
        ready.resources._slots.release()
        ready.resources._slots.release()
    ready.resources.close()
    assert ready.resources.wait_closed()
    with pytest.raises(ProjectionUnavailable):
        ready.resources.findings(ready.policy, ready.request)


@pytest.mark.parametrize("ready", ["categories"], indirect=True)
def test_category_pages_preserve_population_and_filter_before_pagination(ready):
    from app.analytics.opaque_refs import conversation_ref, message_ref

    start = ready.fixture.clock.now - timedelta(days=8)
    plan = ready.request.model_copy(update={"start_date": start, "end_date": start + timedelta(hours=2)})
    full = ready.resources.findings(ready.policy, plan)
    selected = plan.model_copy(update={
        "category_filter": FindingsCategoryFilter(task="message_topics", category_id="topic.synthetic"),
        "evidence_limit": 1, "evidence_offset": 1,
        "conversation_limit": 1, "conversation_offset": 1,
    })
    response = ready.resources.findings(ready.policy, selected)
    assert response.schema_version == "analytics-findings.v5"
    assert response.category_filter == selected.category_filter
    assert response.tasks == full.tasks
    assert response.comparison == full.comparison
    assert response.effective_window == full.effective_window
    assert response.tasks[0].complete_messages == 4
    assert response.tasks[0].rows[0].share_of_complete_messages == 1 / 2
    chats = sorted(conversation_ref(ACCOUNT, f"chat-{i}") for i in range(2))
    assert response.conversation_page.total == 2
    assert [(c.conversation_ref, c.eligible_messages) for c in response.conversation_page.items] == [(chats[1], 4)]
    expected = sorted(message_ref(ACCOUNT, f"chat-{i}", f"m-{i}-0") for i in range(2))
    assert response.evidence_page.total == 2
    assert [e.reference.message_ref for e in response.evidence_page.items] == [expected[1]]
    assert all(e.task == "message_topics" and e.category_id == "topic.synthetic" for e in response.evidence_page.items)

    conversation = selected.model_copy(update={"conversation_ref": chats[0], "conversation_offset": 0, "evidence_offset": 0})
    narrowed = ready.resources.findings(ready.policy, conversation)
    original = ready.resources.findings(ready.policy, conversation.model_copy(update={"category_filter": None}))
    assert narrowed.tasks == original.tasks and narrowed.comparison == original.comparison
    assert narrowed.effective_window == original.effective_window
    assert narrowed.conversation_page.total == 2
    assert all(e.reference.conversation_ref == chats[0] for e in narrowed.evidence_page.items)


@pytest.mark.parametrize("ready", ["categories"], indirect=True)
def test_category_partial_zero_and_same_identifier_in_other_task(ready):
    from app.analytics.opaque_refs import conversation_ref, message_ref

    full = ready.resources.findings(ready.policy, ready.request)
    def read(task, identifier):
        return ready.resources.findings(ready.policy, ready.request.model_copy(update={
            "category_filter": FindingsCategoryFilter(task=task, category_id=identifier)}))
    partial = read("message_topics", "topic.partial")
    assert [(e.reference.message_ref, e.assessment) for e in partial.evidence_page.items] == [(message_ref(ACCOUNT, "chat-0", "m-0-2"), "partial")]
    assert [(c.conversation_ref, c.eligible_messages) for c in partial.conversation_page.items] == [(conversation_ref(ACCOUNT, "chat-0"), 4)]
    zero = read("message_topics", "topic.zero")
    assert zero.evidence_page.total == zero.conversation_page.total == 0
    assert zero.tasks == partial.tasks == full.tasks
    assert zero.comparison == partial.comparison == full.comparison
    for identifier, chat in (("topic.partial", "chat-0"), ("topic.second", "chat-1")):
        for offset in (0, 1):
            page = ready.resources.findings(ready.policy, ready.request.model_copy(update={
                "category_filter": FindingsCategoryFilter(task="message_topics", category_id=identifier),
                "conversation_limit": 1, "conversation_offset": offset})).conversation_page
            assert page.total == 1
            assert [c.conversation_ref for c in page.items] == ([conversation_ref(ACCOUNT, chat)] if offset == 0 else [])
            assert all(c.eligible_messages == 4 for c in page.items)
    topic = read("message_topics", "concept.synthetic")
    mentions = read("concept_mentions", "concept.synthetic")
    assert [e.reference.message_ref for e in topic.evidence_page.items] == [message_ref(ACCOUNT, "chat-0", "m-0-1")]
    assert mentions.evidence_page.total == 5
    assert all(e.task == "concept_mentions" and e.reference.span is not None for e in mentions.evidence_page.items)
    for identifier in ("topic.disabled", "unknown"):
        with pytest.raises(InvalidAnalyticsRequest):
            read("message_topics", identifier)


def test_category_endpoint_pairs_strict_queries_and_response_version(api, ready):
    client, _ = api
    query = ready.request.model_dump(mode="json", exclude_none=True)
    pair = {"category_task": "message_topics", "category_id": "topic.synthetic"}
    response = client.get("/api/v1/insights/findings", params={**query, **pair})
    assert response.status_code == 200, response.text
    assert response.json()["schema_version"] == "analytics-findings.v5"
    assert response.json()["category_filter"] == {"task": pair["category_task"], "category_id": pair["category_id"]}
    assert len(response.json()["task_availability"]) == 2
    assert client.get("/api/v1/insights/findings", params=query).json()["schema_version"] == "analytics-findings.v5"
    for extra in ({"category_task": "message_topics"}, {"category_id": "topic.synthetic"},
                  {**pair, "category_task": "unknown"}, {**pair, "category_id": "unknown"},
                  {**pair, "unexpected": "value"}):
        invalid = client.get("/api/v1/insights/findings", params={**query, **extra})
        assert invalid.status_code == 422, invalid.text
        assert invalid.json()["detail"]["code"] == "analytics_findings_request_invalid"
    for key in pair:
        duplicate = list({**query, **pair}.items()) + [(key, pair[key])]
        assert client.get("/api/v1/insights/findings", params=duplicate).status_code == 422


@pytest.mark.parametrize("interruption", ["cancel", "deadline"])
def test_category_filter_observes_shared_budget_after_summary(ready, monkeypatch, interruption):
    from app.analytics import nlp_read_projection as projection
    from app.analytics.query_execution import QuestionBudget, QuestionCancelled, QuestionLimitExceeded, QuestionLimits

    interrupted = False
    summarize = projection.report_summary
    def complete_summary(*args, **kwargs):
        nonlocal interrupted
        result = summarize(*args, **kwargs)
        interrupted = True
        return result
    monkeypatch.setattr(projection, "report_summary", complete_summary)
    budget = QuestionBudget(QuestionLimits(max_records=100_000, wall_clock_ms=5000),
        cancellation_check=lambda: interrupted and interruption == "cancel",
        monotonic=lambda: 6 if interrupted and interruption == "deadline" else 0)
    monkeypatch.setattr("app.analytics.query_execution.QuestionBudget", lambda *args, **kwargs: budget)
    plan = ready.request.model_copy(update={"category_filter":
        FindingsCategoryFilter(task="message_topics", category_id="topic.synthetic")})
    error = QuestionCancelled if interruption == "cancel" else QuestionLimitExceeded
    with pytest.raises(error):
        ready.resources.findings(ready.policy, plan)
    assert not ready.resources.evidence._entries
