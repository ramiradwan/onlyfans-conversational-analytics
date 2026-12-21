"""Frozen SQL reference for reconstruction from selected analysis facts."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import cache
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.graph_algorithm_fixture import seed_legacy_metric

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.enrichment import EnrichmentStage
from app.analytics.exchange_codec import decode_exchange, encode_exchange
from app.analytics.factory import create_analytics_stores
from app.analytics.graph_projection import RelationshipGraphProjector, stable_node_id
from app.analytics.identity import pipeline_identity_digest
from app.analytics.metrics import build_conversation_metrics, build_creator_metrics
from app.analytics.opaque_refs import account_ref, message_ref, topic_ref
from app.analytics.pipeline import AnalyticsPipeline
from app.analytics.projection_encoding import projection_digest, projection_document
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.analytics.graph_digest import materialized_segment_root, projection_graph_digest
from app.analytics.sqlite_graph_store import SQLiteGraphReader
from app.models.analytics import (
    AnalyticsWindow, CanonicalConversation, CanonicalMessage, EngagementState, GraphAlgorithmBounds,
    GraphNodeKind, GraphRelation, GraphTraversalBounds, SentimentLabel, WindowScope,
)
from app.persistence.backup import backup_projections_database, verify_backup
from app.persistence.factory import create_canonical_repositories
from tests.test_history_kind_adoption import synthetic_kind
from tools.analytics_exchange_fixtures import SyntheticSource
from tools.analytics_exchange_local import bundle_from_artifact


pytestmark = [pytest.mark.ci_tier("integration")]
BASE = "9de9d529c656a91343af51da40159ea79589379e"
NOW = datetime(2026, 9, 18, 12, tzinfo=timezone.utc)
CUTOFF = NOW - timedelta(days=90)
FIRST = CUTOFF + timedelta(seconds=1)
REVISION = 7
SEQUENCE = 1
SEED = 419
ACCOUNT = "synthetic-graph-reference"
OTHER = "synthetic-graph-other"
EMPTY = "synthetic-graph-empty"
LONG = "studio"
PROSE = (
    "Hello! The price and cost are $7, including $7 for #map #map.",
    "Thanks for the helpful feedback.",
    "I cannot resolve this error.",
    "Are you available to schedule tomorrow?",
    "I will send the image.",
    "Where does this path end?",
    "The garden gate is wooden.",
    "",
)
EXCLUDED = {"old", "boundary", "m003"}
REFERENCE = Path(__file__).with_name("fixtures") / "graph_logical_records.json"


class FrozenGraphPipeline(AnalyticsPipeline):
    """Keep the original evaluation cut and revision for byte comparisons with BASE."""

    @staticmethod
    def _configuration_digest(revision, enrichment_config_digest):
        from app.analytics.pipeline import (
            GRAPH_SEGMENT_ROOT_PIPELINE_REVISION, HISTORICAL_DERIVATION_SCHEMA,
            PARTICIPANT_ANALYTICS_MAX_DAYS, stable_config_digest,
        )
        return stable_config_digest(name="analytics_pipeline", revision=revision, config={
            "enrichment_config_digest": enrichment_config_digest,
            "graph_projector": "relationship_graph.v2",
            "graph_digest_policy": GRAPH_SEGMENT_ROOT_PIPELINE_REVISION,
            "timestamp_policy": "aware_utc_stable_source_order",
            "participant_retention_days": PARTICIPANT_ANALYTICS_MAX_DAYS,
            "retention_clock": "canonical_message_sent_at",
            "historical_derivation_provenance": HISTORICAL_DERIVATION_SCHEMA,
        })

    def _build_cutoff(self):
        return CUTOFF

    @property
    def pipeline_revision(self):
        return self._base_revision


def source_rows(*, frozen=False):
    long = [("old", CUTOFF - timedelta(microseconds=1), PROSE[0]),
            ("boundary", CUTOFF, PROSE[0])]
    for index in range(263):
        # A filtered event separates two retained messages with the same time.
        at = NOW if index == 262 else FIRST + timedelta(minutes=2 if index == 4 else index)
        if index == 3:
            at = FIRST + timedelta(minutes=2)
        long.append((f"m{index:03}", at, PROSE[index % len(PROSE)]))
    rows = {
        ACCOUNT: {
            LONG: ("gardener", long),
            "workshop": ("gardener", [("first", FIRST, PROSE[0]), ("last", FIRST + timedelta(hours=5), PROSE[1])]),
            "market": ("gardener", [("open", FIRST + timedelta(hours=3), PROSE[2])]),
            "trail": ("guide", [("gate", NOW, PROSE[6])]),
        },
        OTHER: {LONG: ("gardener", [("m000", FIRST, PROSE[0]), ("m001", NOW, PROSE[7])])},
        EMPTY: {},
    }
    if not frozen:
        # Keep the same eligible messages when exercising the current UTC selector.
        for chats in rows.values():
            for _, messages in chats.values():
                messages[:] = [(key, at + timedelta(hours=12) if FIRST <= at < NOW else at, text)
                               for key, at, text in messages]
    return rows


@pytest.fixture(scope="module")
def reference(tmp_path_factory):
    yield from build_reference(tmp_path_factory.mktemp("graph-reference"), layout="owned")


def build_reference(directory, *, rows=None, project=True, migrations_dir=None, legacy_version=None, layout="analysis", **pipeline_options):
    owned = layout == "owned"
    repositories = create_canonical_repositories("sqlite", canonical_path=directory / "canonical.sqlite3")
    pipeline_type = FrozenGraphPipeline if rows is None else AnalyticsPipeline
    if rows is None:
        rows = source_rows(frozen=True)
    now = NOW.isoformat()
    with repositories.database.transaction() as db:
        for account, conversations in rows.items():
            db.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,?,?)",
                       (account, REVISION, now))
            for chat, (participant, messages) in conversations.items():
                db.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,
                    platform_user_id,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
                    VALUES (?,?,'full',?,'fictional-chat',1,1,0,?)""", (account, chat, participant, now))
                for ordinal, (key, at, text) in enumerate(messages):
                    outbound = ordinal % 2 == 1
                    kind = synthetic_kind("non_message_event" if key == "m003" else "human_message", chat)
                    db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,
                        sender_platform_user_id,text,sent_at,direction,content_hash,winning_stream_epoch,
                        winning_source_seq,is_deleted,updated_at,event_kind_json) VALUES (?,?,?,?,?,?,?,
                        'fictional-message',1,?,0,?,?)""",
                        (account, key, chat, account if outbound else participant, text, at.isoformat(),
                         "outbound" if outbound else "inbound", ordinal, now, json.dumps(kind)))
        if pipeline_type is FrozenGraphPipeline:
            # The frozen byte signatures predate source tokens. Exercise the
            # original content binding for both copies of this fixture.
            db.execute("DELETE FROM analytics_source_tokens")
    source = HistoryAnalyticsSource(repositories.history)
    options = dict(activation=repositories.projection_activation, canonical_identity_reader=source.read_identity)
    path = directory / "analytics.sqlite3"
    if legacy_version is not None:
        from tests.retired_graph_fixture import seed_retired_graph

        pipeline = AnalyticsPipeline(source, clock=lambda: NOW)
        artifacts = {}
        for account in rows:
            artifacts[account] = pipeline.project_account(account).artifact
            database = seed_retired_graph(path, version=legacy_version, account=account,
                identity=source.read_identity(account), activation=repositories.projection_activation, now=NOW,
                artifact=artifacts[account])
        projections = SimpleNamespace(database=database, activation=repositories.projection_activation,
                                      close=database.release_wal_anchor)
        yield SimpleNamespace(directory=directory, source=source, artifacts=artifacts, rows=rows,
            pipeline=pipeline, stores=SimpleNamespace(database=database, projections=projections))
        return
    if migrations_dir is None:
        stores = create_analytics_stores("sqlite", projections_path=path, retention_clock=lambda: NOW, **options)
    else:
        from app.analytics.database import ProjectionsDatabase
        from app.analytics.factory import AnalyticsStores
        from app.analytics.retention_store import RetentionBoundSQLiteAnalyticsProjectionStore

        database = ProjectionsDatabase(path, migrations_dir=migrations_dir)
        projections = RetentionBoundSQLiteAnalyticsProjectionStore(database, clock=lambda: NOW, **options)
        stores = AnalyticsStores(projections, projections.graph, database)
    try:
        pipeline = pipeline_type(source, projections=stores.projections, clock=lambda: NOW, **pipeline_options)
        caller = pipeline_type(source, clock=lambda: NOW) if owned else None
        artifacts = {}
        for account in rows if project else ():
            if caller is None and migrations_dir is not None and not (migrations_dir / "0046_message_versions.sql").exists():
                from unittest.mock import patch
                from tests.retired_graph_fixture import seed_analysis_blocks
                with patch("app.analytics.sqlite_projection_store.write_analysis", seed_analysis_blocks):
                    pipeline.project_account(account)
            elif caller is None:
                pipeline.project_account(account)
            else:
                artifact = caller.project_account(account).artifact
                stores.projections.replace_artifact(artifact, creator_account_id=account,
                                                    canonical_identity=source.read_identity(account))
            artifacts[account] = stores.projections.get_artifact(account)
            assert artifacts[account].projection.projection_generation == SEQUENCE
        yield SimpleNamespace(directory=directory, source=source, stores=stores, artifacts=artifacts,
                              rows=rows, pipeline=pipeline)
    finally:
        stores.projections.close_retention_scheduler()


@pytest.fixture(scope="module")
def expected():
    result = json.loads(REFERENCE.read_bytes())
    assert result["base"] == BASE
    return result


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


def records(values):
    return [value.model_dump(mode="json") for value in values]


def signature(values):
    return {"count": len(values), "sha256": digest(records(values))}


def node_id(account, chat, key):
    return stable_node_id(account_ref(account), GraphNodeKind.MESSAGE, message_ref(account, chat, key))


def graph_signatures(nodes, edges):
    return {
        "nodes": signature(nodes), "edges": signature(edges),
        "node_ids": digest([item.node_id for item in nodes]),
        "edge_ids": digest([item.edge_id for item in edges]),
        "kinds": dict(Counter(item.kind.value for item in nodes)),
        "relations": dict(Counter(item.relation.value for item in edges)),
        "segment_root": materialized_segment_root(nodes, edges),
    }


def projection_signatures(projection):
    return {
        "document": sha256(projection_document(projection).encode()).hexdigest(),
        "source": projection.canonical_content_digest,
        "configuration": projection.pipeline_config_digest,
        "identity": projection.pipeline_identity_digest,
        "projection": projection.projection_digest,
        "graph": projection.graph_digest,
        "summary": digest(projection.graph.model_dump(mode="json")),
        "messages": signature(projection.message_enrichments),
        "conversations": signature(projection.conversation_metrics),
        "creator": digest(projection.creator_metrics.model_dump(mode="json")),
        "provenance": signature(projection.analyzers),
    }


def section_signatures(nodes, edges, enrichments):
    enrichments = tuple(enrichments)

    def related(relation, scope=None):
        return [edge for edge in edges if edge.relation == relation and
                (scope is None or edge.properties.get("scope") == scope)]

    result = {relation.value: signature(related(relation)) for relation in (
        GraphRelation.SENT, GraphRelation.RECEIVED_BY, GraphRelation.CONTAINS,
        GraphRelation.PARTICIPATES_IN,
    )}
    preceding = related(GraphRelation.PRECEDES, "message")
    boundary_source = node_id(ACCOUNT, LONG, "m256")
    result.update(
        message_precedes=signature(preceding),
        conversation_precedes=signature(related(GraphRelation.PRECEDES, "conversation")),
        cross_block=signature([edge for edge in preceding if edge.source_id == boundary_source]),
        sequence=digest([(edge.target_id, edge.sequence) for edge in related(GraphRelation.CONTAINS)]),
        affects=signature([item for item in nodes if item.kind == GraphNodeKind.AFFECT_STATE]),
        engagement=signature([item for item in nodes if item.kind == GraphNodeKind.ENGAGEMENT_STATE]),
        affect_edges=signature(related(GraphRelation.EXPRESSES_AFFECT)),
        engagement_edges=signature(related(GraphRelation.HAS_ENGAGEMENT_STATE)),
        topic_edges=signature(related(GraphRelation.MENTIONS_TOPIC)),
        entity_edges=signature(related(GraphRelation.MENTIONS_ENTITY)),
        topics=digest([records(item.topic_entities.topics) for item in enrichments]),
        entities=digest([records(item.topic_entities.entities) for item in enrichments]),
    )
    return result


def bounded_answers(reader):
    partition = account_ref(ACCOUNT)
    creator = stable_node_id(partition, GraphNodeKind.PARTICIPANT, partition)
    first, later = (node_id(ACCOUNT, LONG, key) for key in ("m002", "m004"))
    bounds = GraphTraversalBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=2, max_results=3, max_visited=12, max_queue=8,
        max_edges_examined=7, wall_clock_ms=30000)
    instant = bounds.model_copy(update={"start_time": FIRST + timedelta(minutes=2),
                                        "end_time": FIRST + timedelta(minutes=2),
                                        "include_timeless": False})
    return {
        "neighborhood": reader.neighborhood(partition, creator, bounds=bounds),
        "incoming": reader.neighborhood(partition, creator, bounds=bounds, direction="incoming"),
        "degree": reader.degree(partition, creator, bounds=bounds, direction="outgoing"),
        "paths": reader.find_paths(partition, first, later, bounds=instant,
                                   relations={GraphRelation.PRECEDES}),
        "undirected": reader.find_paths(partition, later, first, bounds=instant, directed=False,
                                        relations={GraphRelation.PRECEDES}),
    }


def algorithm_answers(reader):
    partition = account_ref(ACCOUNT)
    bounds = GraphAlgorithmBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=2, max_nodes=2000, max_edges=5000, wall_clock_ms=30000)
    rooted = bounds.model_copy(update={"root_node_id": node_id(ACCOUNT, LONG, "m002"),
                                       "max_nodes": 20, "max_edges": 25})
    return {
        "degree": reader.compute_centrality(partition, algorithm="degree", bounds=bounds, seed=SEED),
        "betweenness": reader.compute_centrality(partition, algorithm="betweenness", bounds=rooted,
                                                 seed=SEED, parameters={"sample_size": 7}),
        "connected": reader.detect_communities(partition, algorithm="connected_components", bounds=bounds, seed=SEED),
        "louvain": reader.detect_communities(partition, algorithm="louvain", bounds=rooted, seed=SEED),
    }


def answers_signature(answers):
    return {key: digest(value.model_dump(mode="json")) for key, value in answers.items()}


def pricing_signature(reference):
    store = reference.stores.projections
    budget = QuestionBudget(QuestionLimits(), monotonic=lambda: 0.0)
    snapshot, _, _ = store.question_snapshot(ACCOUNT, reference.source.read_identity(ACCOUNT), budget)
    references = [message_ref(ACCOUNT, LONG, key) for key, _, _ in reference.rows[ACCOUNT][LONG][1]]
    prices = store.question_pricing(ACCOUNT, snapshot, references, budget)
    assert [prices.get(ref, "missing") for ref in references[:4]] == ["missing", "missing", "positive", "negative"]
    return {"counts": dict(Counter(prices.get(ref, "missing") for ref in references)),
            "sha256": digest(prices), "examined": budget.records_examined}


def fact_pricing_digest(nodes, edges, reference):
    selected = {node.node_id for node in nodes if node.kind == GraphNodeKind.MESSAGE}
    pricing = stable_node_id(account_ref(ACCOUNT), GraphNodeKind.TOPIC, topic_ref(ACCOUNT, "pricing"))
    positive = {edge.source_id for edge in edges
                if edge.relation == GraphRelation.MENTIONS_TOPIC and edge.target_id == pricing}
    return digest({message_ref(ACCOUNT, LONG, key): "positive" if candidate in positive else "negative"
                   for key, _, _ in reference.rows[ACCOUNT][LONG][1]
                   if (candidate := node_id(ACCOUNT, LONG, key)) in selected})


def exchange_bytes(artifact, reference):
    messages = []
    for chat, (_, rows) in reference.rows[ACCOUNT].items():
        for ordinal, (key, at, _) in enumerate(rows):
            if chat == LONG and key in EXCLUDED:
                continue
            messages.append(dict(id=key, account=ACCOUNT, conversation=chat, at=at.isoformat(),
                role="creator" if ordinal % 2 else "participant", kind="message", order=ordinal,
                ordering="source", deleted=False, pricing="missing", language=None,
                version=1, finding_version=None))
    source = SyntheticSource(dict(id="graph-reference", account=ACCOUNT, now=NOW.isoformat(),
                                  source_revision=REVISION, messages=messages, coverage="unknown"))
    raw = encode_exchange(bundle_from_artifact(source, artifact))
    assert encode_exchange(decode_exchange(raw, now=NOW)) == raw
    return raw


def frozen_content(source, account):
    from app.analytics.identity import model_content_identity

    model = source.account_read_model(account)
    for chat in model.conversations.values():
        for message in chat["messages"]:
            message.pop("sender_platform_user_id")
    return model_content_identity(model).content_digest


def frozen_projection(projection, reference, account):
    # The byte fixture predates sender identity. Verify today's digest before translating it.
    assert projection.projection_digest == projection_digest(projection)
    projection = projection.model_copy(update={"canonical_content_digest": frozen_content(reference.source, account)})
    projection.projection_digest = projection_digest(projection)
    return projection


def reference_signatures(reference):
    reader = reference.stores.graph
    artifact = reference.artifacts[ACCOUNT]
    return {
        "base": BASE,
        "accounts": [dict(graph=graph_signatures(reader.nodes(item.projection.account_ref),
                                                 reader.edges(item.projection.account_ref)),
                          projection=projection_signatures(frozen_projection(item.projection, reference, account)))
                     for account, item in reference.artifacts.items()],
        "sections": section_signatures(artifact.nodes, artifact.edges, artifact.projection.message_enrichments),
        "bounded": answers_signature(bounded_answers(reader)),
        "algorithms": answers_signature(algorithm_answers(reader)),
        "pricing": pricing_signature(reference),
        "exchange": sha256(exchange_bytes(artifact.model_copy(update={
            "projection": frozen_projection(artifact.projection, reference, ACCOUNT)}), reference)).hexdigest(),
    }


def test_frozen_sql_reference(reference, expected):
    signatures = reference_signatures(reference)
    assert signatures == {key: expected[key] for key in signatures}
    artifact = reference.artifacts[ACCOUNT]
    assert artifact.projection.graph.node_counts_by_kind["message"] == 266
    assert {item.sentiment.label for item in artifact.projection.message_enrichments} == set(SentimentLabel)
    assert {item.engagement.state for item in artifact.projection.message_enrichments} == set(EngagementState)
    assert {topic.taxonomy_id for item in artifact.projection.message_enrichments
            for topic in item.topic_entities.topics} == {"feedback", "greeting", "media", "pricing", "scheduling", "support"}
    assert any(not item.topic_entities.topics and item.sentiment.evidence_count == 0
               for item in artifact.projection.message_enrichments)
    assert expected["sections"]["cross_block"]["count"] == 1


def test_frozen_projection_backup_verifies(reference):
    path = reference.directory / "graph-reference.backup"
    manifest = backup_projections_database(reference.stores.database, path)
    assert verify_backup(path, expected_store="projections") == manifest


def fact_reader(reference, account):
    from app.analytics.graph_constructors import _OrderedAnalysisInput
    from app.analytics.graph_logical_records import _FactConversation

    # Select from the frozen source rows independently of the projector and its persisted records.
    stage = EnrichmentStage()
    raw = reference.source.account_read_model(account)
    conversations = []
    for chat, conversation_data in raw.conversations.items():
        conversation = CanonicalConversation.model_validate(conversation_data)
        messages = [item for item in conversation.messages if chat != LONG or item.message_id not in EXCLUDED]
        messages.sort(key=lambda item: (item.sent_at, item.source_ordinal))
        conversation = conversation.model_copy(update={"messages": messages})
        enrichments = stage.enrich_conversation(account, conversation)
        metrics = build_conversation_metrics(account, conversation, enrichments)
        ordered = tuple(_OrderedAnalysisInput(enrichment, len(message.text), index)
                        for index, (message, enrichment) in enumerate(zip(messages, enrichments, strict=True)))
        conversations.append(_FactConversation(metrics, ordered))
    reader, snapshot = fact_reader_for(reference.stores.graph, account_ref(account), conversations)
    return reader, snapshot, [item.metrics for item in conversations]


def fact_reader_for(sql, partition, conversations):
    from app.analytics.graph_logical_records import _FactGraphRecords

    snapshot = _FactGraphRecords(partition, sql._active_generation_id(partition), conversations)
    reader = SQLiteGraphReader(sql.database, active_generation_resolver=sql._active_resolver,
                               _logical_records=snapshot)
    return reader, snapshot


def reconstructed_projection(header, account, snapshot, metrics, nodes, edges):
    enrichments = list(snapshot.enrichments())
    creator = build_creator_metrics(account, metrics)
    projection = header.model_copy(update={
        "graph": snapshot.summary(header.source_revision),
        "message_enrichments": enrichments,
        "conversation_metrics": metrics,
        "creator_metrics": creator,
        "analyzers": EnrichmentStage().provenance(enrichments),
        "window": AnalyticsWindow(scope=WindowScope.ALL_TIME, start=creator.active_from, end=creator.active_until),
        "graph_digest": projection_graph_digest(header.pipeline_revision, nodes, edges),
    })
    projection = projection.model_copy(update={"pipeline_identity_digest": pipeline_identity_digest(projection)})
    return projection.model_copy(update={"projection_digest": projection_digest(projection)})


def test_complete_artifact_matches_base(reference, expected):
    for index, (account, artifact) in enumerate(reference.artifacts.items()):
        reader, snapshot, metrics = fact_reader(reference, account)
        partition = account_ref(account)
        nodes, edges = reader.nodes(partition), reader.edges(partition)
        assert graph_signatures(nodes, edges) == expected["accounts"][index]["graph"]
        assert records(nodes) == records(artifact.nodes)
        assert records(edges) == records(artifact.edges)
        assert reader.partition_revision(partition) == REVISION
        assert reader.get_node(partition, nodes[0].node_id) == nodes[0]
        if edges:
            assert reader.get_edge(partition, edges[0].edge_id) == edges[0]
        assert reader.get_node(partition, node_id(account, LONG, "absent")) is None
        projection = reconstructed_projection(artifact.projection, account, snapshot, metrics, nodes, edges)
        projection = frozen_projection(projection, reference, account)
        assert projection_signatures(projection) == expected["accounts"][index]["projection"]
        if account == ACCOUNT:
            assert fact_pricing_digest(nodes, edges, reference) == expected["pricing"]["sha256"]
            expanded = artifact.model_copy(update={"nodes": nodes, "edges": edges, "projection": projection})
            assert sha256(exchange_bytes(expanded, reference)).hexdigest() == expected["exchange"]


@pytest.fixture(scope="module")
def fact_sections(reference):
    # Import the new source in the test path so the base SQL oracle remains runnable.
    @cache
    def describe():
        reader, snapshot, _ = fact_reader(reference, ACCOUNT)
        partition = account_ref(ACCOUNT)
        return section_signatures(reader.nodes(partition), reader.edges(partition), snapshot.enrichments())
    return describe


def test_message_precedes_matches_base(fact_sections, expected):
    assert fact_sections()["message_precedes"] == expected["sections"]["message_precedes"]


def test_filtered_sequence_matches_base(fact_sections, expected):
    assert fact_sections()["sequence"] == expected["sections"]["sequence"]


def test_cross_block_precedes(reference, fact_sections, expected):
    artifact = reference.artifacts[ACCOUNT]
    reader = reference.stores.graph
    partition = artifact.projection.account_ref
    sql = section_signatures(reader.nodes(partition), reader.edges(partition), artifact.projection.message_enrichments)
    assert sql["cross_block"] == expected["sections"]["cross_block"]
    assert fact_sections()["cross_block"] == expected["sections"]["cross_block"]


def test_sent_matches_base(fact_sections, expected):
    assert fact_sections()["sent"] == expected["sections"]["sent"]


def test_received_by_matches_base(fact_sections, expected):
    assert fact_sections()["received_by"] == expected["sections"]["received_by"]


def test_contains_matches_base(fact_sections, expected):
    assert fact_sections()["contains"] == expected["sections"]["contains"]


def test_conversation_precedes_matches_base(fact_sections, expected):
    assert fact_sections()["conversation_precedes"] == expected["sections"]["conversation_precedes"]


def test_participates_in_matches_base(fact_sections, expected):
    assert fact_sections()["participates_in"] == expected["sections"]["participates_in"]


def test_affect_records_match_base(fact_sections, expected):
    actual = fact_sections()
    assert actual["affects"] == expected["sections"]["affects"]
    assert actual["affect_edges"] == expected["sections"]["affect_edges"]


def test_engagement_records_match_base(fact_sections, expected):
    actual = fact_sections()
    assert actual["engagement"] == expected["sections"]["engagement"]
    assert actual["engagement_edges"] == expected["sections"]["engagement_edges"]


def test_topic_enrichment_and_edge_parity(fact_sections, expected):
    actual = fact_sections()
    assert actual["topics"] == expected["sections"]["topics"]
    assert actual["topic_edges"] == expected["sections"]["topic_edges"]


def test_entity_occurrence_and_graph_parity(fact_sections, expected):
    actual = fact_sections()
    assert actual["entities"] == expected["sections"]["entities"]
    assert actual["entity_edges"] == expected["sections"]["entity_edges"]


def test_bounded_answers_match_base(reference, expected):
    reader, _, _ = fact_reader(reference, ACCOUNT)
    sql = bounded_answers(reference.stores.graph)
    assert sql["neighborhood"].truncated
    assert answers_signature(bounded_answers(reader)) == answers_signature(sql) == expected["bounded"]


def test_algorithms_match_base(reference, expected):
    reader, _, _ = fact_reader(reference, ACCOUNT)
    assert (answers_signature(algorithm_answers(reader)) ==
            answers_signature(algorithm_answers(reference.stores.graph)) == expected["algorithms"])


@pytest.mark.parametrize("algorithm", ["degree", "connected_components"])
@pytest.mark.parametrize("first", ["sql", "facts"])
def test_algorithm_caches_are_isolated(reference, algorithm, first):
    partition = account_ref(ACCOUNT)
    sql = reference.stores.graph
    facts, _ = fact_reader_for(sql, partition, ())
    bounds = GraphAlgorithmBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=1, max_nodes=2_000, max_edges=5_000, wall_clock_ms=30_000)
    seed = SEED + (1 if first == "sql" else 2)

    def run(reader):
        calculate = reader.compute_centrality if algorithm == "degree" else reader.detect_communities
        return calculate(partition, bounds=bounds, seed=seed, algorithm=algorithm)

    readers = {"sql": sql, "facts": facts}
    counts = {"sql": reference.artifacts[ACCOUNT].projection.graph.node_count, "facts": 1}
    order = (first, "facts" if first == "sql" else "sql")
    results = {}
    for name in order:
        results[name] = run(readers[name])
        if name == "sql":
            seed_legacy_metric(sql.database, partition, results[name])
    assert {name: result.node_count for name, result in results.items()} == counts
    assert results["sql"].parameter_hash == results["facts"].parameter_hash
    with sql.database.read() as connection:
        rows = connection.execute("SELECT result_json FROM graph_algorithm_metrics WHERE creator_account_id=? "
                                  "AND algorithm=? AND parameter_hash=?",
                                  (partition, algorithm, results["sql"].parameter_hash)).fetchall()
    assert [json.loads(row[0]) for row in rows] == [results["sql"].model_dump(mode="json")]


def direct_conversation(name, times):
    return CanonicalConversation(conversation_id=name, platform_user_id="shared-counterpart",
        messages=[CanonicalMessage(message_id=f"m-{index}", source_ordinal=index, text=PROSE[index],
                                   sent_at=timestamp, direction="inbound" if index == 0 else "outbound")
                  for index, timestamp in enumerate(times)])


def direct_facts(conversations):
    stage = EnrichmentStage()
    findings, metrics = [], []
    for conversation in conversations:
        selected = stage.enrich_conversation(ACCOUNT, conversation)
        findings.extend(selected)
        metrics.append(build_conversation_metrics(ACCOUNT, conversation, selected))
    return findings, metrics


def graph_and_summary_signature(nodes, edges, summary):
    return {"graph": graph_signatures(nodes, edges), "summary": digest(summary.model_dump(mode="json"))}


def direct_dst_signature():
    helsinki = ZoneInfo("Europe/Helsinki")
    conversation = direct_conversation("clock-change", [
        datetime(2026, 3, 29, 2, 30, tzinfo=helsinki), datetime(2026, 3, 29, 4, 30, tzinfo=helsinki),
    ])
    findings, metrics = direct_facts([conversation])
    nodes, edges, summary = RelationshipGraphProjector().project(ACCOUNT, REVISION, [conversation], findings, metrics)
    intervals = [edge.properties["interval_seconds"] for edge in edges if edge.relation == GraphRelation.PRECEDES]
    return {"intervals": intervals, **graph_and_summary_signature(nodes, edges, summary)}


def test_direct_projection_preserves_dst_interval(expected):
    actual = direct_dst_signature()
    assert actual["intervals"] == [7200.0]
    assert actual == expected["additional"]["dst"]


def tied_input_signature():
    conversations = [direct_conversation("earlier-key", [FIRST, FIRST]), direct_conversation("later-key", [FIRST])]
    findings, metrics = direct_facts(conversations)
    metrics.sort(key=lambda item: item.conversation_ref, reverse=True)
    nodes, edges, _ = RelationshipGraphProjector().project(
        ACCOUNT, REVISION, list(reversed(conversations)), list(reversed(findings)), metrics,
    )
    sections = section_signatures(nodes, edges, findings)
    return {key: sections[key] for key in ("message_precedes", "conversation_precedes")}


def test_reversed_tied_inputs_match_base(expected):
    assert tied_input_signature() == expected["additional"]["reversed_ties"]


def fractional_conversations():
    return [direct_conversation("first", [FIRST, FIRST + timedelta(milliseconds=125)]),
            direct_conversation("later", [FIRST + timedelta(milliseconds=875)]),
            direct_conversation("without-messages", [])]


def timeline_interval_signature():
    conversations = fractional_conversations()
    findings, metrics = direct_facts(conversations)
    _, edges, _ = RelationshipGraphProjector().project(ACCOUNT, REVISION, conversations, findings, metrics)
    ordered = sorted((edge for edge in edges if edge.properties.get("scope") == "conversation"),
                     key=lambda edge: edge.occurred_at is None)
    assert len(ordered) == 2
    assert ordered[0].properties["interval_seconds"] == 0.75
    assert ordered[1].occurred_at is None and "interval_seconds" not in ordered[1].properties
    return signature(ordered)


def test_fractional_interval_and_missing_start_match_base(expected):
    assert timeline_interval_signature() == expected["additional"]["timeline_intervals"]


def fragment_composition_signature():
    projector = RelationshipGraphProjector()
    fragments, metrics = [], []
    for conversation in fractional_conversations():
        findings, counts = direct_facts([conversation])
        nodes, edges, _ = projector.project(ACCOUNT, REVISION, [conversation], findings, counts)
        fragments.append(SimpleNamespace(nodes=nodes, edges=edges))
        metrics.extend(counts)
    return graph_and_summary_signature(*projector.compose(ACCOUNT, REVISION, fragments, metrics))


def test_fragment_composition_matches_base(expected):
    assert fragment_composition_signature() == expected["additional"]["composition"]


def incremental_signature(path, *, insertion):
    from tests.continuous_analytics_fixture import ACCOUNT as owner, advance, cleanup, insert_message
    from tests.test_dominant_append_reuse import dominant_fixture
    from tests.test_tied_insertion_reuse import insertion_fixture

    fixture = insertion_fixture(path) if insertion else dominant_fixture(path)
    try:
        if not insertion:

            fixture.pipeline.project_account(owner)
        calls = [analyzer.calls for analyzer in fixture.analyzers]
        with fixture.repositories.database.transaction() as connection:
            if insertion:
                insert_message(connection, "chat-1", "visibility-idle-small", NOW - timedelta(microseconds=1), 2)
            else:
                insert_message(connection, "chat-0", "new-last-message", NOW, 2)
            advance(connection)
        artifact = fixture.pipeline.project_account(owner).artifact
        observed = [analyzer.calls - previous for analyzer, previous in zip(fixture.analyzers, calls, strict=True)]
        limit = 2 if insertion else 1
        assert all(0 < count <= limit for count in observed), observed
        # Recompute the historical signature with its original content binding and revision.
        revision = fixture.pipeline._base_revision
        projection = artifact.projection.model_copy(update={
            "canonical_content_digest": frozen_content(fixture.source, owner),
            "pipeline_revision": revision,
            "pipeline_config_digest": FrozenGraphPipeline._configuration_digest(
                revision, fixture.pipeline.enrichment.config_digest),
        })
        projection.pipeline_identity_digest = pipeline_identity_digest(projection)
        projection.projection_digest = projection_digest(projection)
        return {"graph": graph_signatures(artifact.nodes, artifact.edges),
                "projection": projection_signatures(projection)}
    finally:
        cleanup(fixture)


def test_append_output_matches_base(tmp_path, expected):
    assert incremental_signature(tmp_path, insertion=False) == expected["additional"]["append"]


def test_insertion_output_matches_base(tmp_path, expected):
    assert incremental_signature(tmp_path, insertion=True) == expected["additional"]["insertion"]


def test_projection_digests_are_recomputed(reference, expected):
    reader, snapshot, metrics = fact_reader(reference, ACCOUNT)
    partition = account_ref(ACCOUNT)
    header = reference.artifacts[ACCOUNT].projection.model_copy(update={
        key: "sha256:" + "0" * 64 for key in ("graph_digest", "pipeline_identity_digest", "projection_digest")
    })
    projection = reconstructed_projection(header, ACCOUNT, snapshot, metrics,
                                          reader.nodes(partition), reader.edges(partition))
    assert projection_signatures(frozen_projection(projection, reference, ACCOUNT)) == expected["accounts"][0]["projection"]
