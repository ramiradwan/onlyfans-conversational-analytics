"""Compare the offline graph and analytics document against a frozen SQL reference."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.enrichment import EnrichmentStage
from app.analytics.exchange_codec import decode_exchange, encode_exchange
from app.analytics.graph_projection import RelationshipGraphProjector, stable_node_id
from app.analytics.metrics import build_conversation_metrics
from app.analytics.opaque_refs import account_ref, message_ref, topic_ref
from app.analytics.graph_export import account_graph, base_revision, graph_matches_projection
from app.analytics.projection_encoding import projection_digest, projection_document
from app.analytics.graph_digest import materialized_segment_root
from app.models.analytics import (
    CanonicalConversation, CanonicalMessage, EngagementState,
    GraphNodeKind, GraphRelation, SentimentLabel,
)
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


def frozen_configuration(revision, enrichment_config_digest):
    from app.analytics.graph_digest import GRAPH_SEGMENT_ROOT_PIPELINE_REVISION
    from app.analytics.historical_derivation import HISTORICAL_DERIVATION_SCHEMA, PARTICIPANT_ANALYTICS_MAX_DAYS
    from app.analytics.provenance import stable_config_digest
    return stable_config_digest(name="analytics_pipeline", revision=revision, config={
        "enrichment_config_digest": enrichment_config_digest,
        "graph_projector": "relationship_graph.v2",
        "graph_digest_policy": GRAPH_SEGMENT_ROOT_PIPELINE_REVISION,
        "timestamp_policy": "aware_utc_stable_source_order",
        "participant_retention_days": PARTICIPANT_ANALYTICS_MAX_DAYS,
        "retention_clock": "canonical_message_sent_at",
        "historical_derivation_provenance": HISTORICAL_DERIVATION_SCHEMA,
    })


def source_rows():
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
    return rows


@pytest.fixture(scope="module")
def reference(tmp_path_factory):
    directory = tmp_path_factory.mktemp("graph-reference")
    repositories = create_canonical_repositories("sqlite", canonical_path=directory / "canonical.sqlite3")
    rows = source_rows()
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
    source = HistoryAnalyticsSource(repositories.history)
    stage = EnrichmentStage()
    revision = base_revision(stage.revision)
    artifacts = {}
    for account in rows:
        artifacts[account] = account_graph(
            account, source.account_read_model(account), cutoff=CUTOFF, enrichment=stage,
            graph_projector=RelationshipGraphProjector(), revision=revision, generation=SEQUENCE,
            config_digest=frozen_configuration(revision, stage.config_digest),
        )
    return SimpleNamespace(source=source, artifacts=artifacts, rows=rows)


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
    artifact = reference.artifacts[ACCOUNT]
    return {
        "base": BASE,
        "accounts": [dict(graph=graph_signatures(item.nodes, item.edges),
                          projection=projection_signatures(frozen_projection(item.projection, reference, account)))
                     for account, item in reference.artifacts.items()],
        "sections": section_signatures(artifact.nodes, artifact.edges, artifact.projection.message_enrichments),
        "exchange": sha256(exchange_bytes(artifact.model_copy(update={
            "projection": frozen_projection(artifact.projection, reference, ACCOUNT)}), reference)).hexdigest(),
    }


def test_frozen_sql_reference(reference, expected):
    for item in reference.artifacts.values():
        assert graph_matches_projection(item.projection, item.nodes, item.edges)
    signatures = reference_signatures(reference)
    assert signatures == {key: expected[key] for key in signatures}
    artifact = reference.artifacts[ACCOUNT]
    assert fact_pricing_digest(artifact.nodes, artifact.edges, reference) == expected["pricing"]["sha256"]
    assert artifact.projection.graph.node_counts_by_kind["message"] == 266
    assert {item.sentiment.label for item in artifact.projection.message_enrichments} == set(SentimentLabel)
    assert {item.engagement.state for item in artifact.projection.message_enrichments} == set(EngagementState)
    assert {topic.taxonomy_id for item in artifact.projection.message_enrichments
            for topic in item.topic_entities.topics} == {"feedback", "greeting", "media", "pricing", "scheduling", "support"}
    assert any(not item.topic_entities.topics and item.sentiment.evidence_count == 0
               for item in artifact.projection.message_enrichments)
    assert expected["sections"]["cross_block"]["count"] == 1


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


def test_complete_graph_matches_base_fragment_composition(expected):
    conversations = fractional_conversations()
    findings, metrics = direct_facts(conversations)
    graph = RelationshipGraphProjector().project(ACCOUNT, REVISION, conversations, findings, metrics)
    assert graph_and_summary_signature(*graph) == expected["additional"]["composition"]
