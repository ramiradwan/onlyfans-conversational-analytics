"""Every exported graph kind is covered by the same closed property schema."""

import pytest

from app.analytics.graph_schema import NODE_PROPERTY_RULES, EDGE_PROPERTY_RULES
from app.models.analytics import GraphNode, GraphEdge, GraphNodeKind, GraphRelation

pytestmark = [pytest.mark.ci_tier('integration')]

ACCOUNT = "a1:" + "1" * 64
NODE = "g1:" + "2" * 64
EDGE = "e1:" + "3" * 64
TARGET = "g1:" + "4" * 64


NODE_CASES = [(kind.value, {}) for kind in GraphNodeKind] + [
    ("participant", {"role": role}) for role in ("creator", "counterpart")
] + [
    ("message", {"direction": direction, "character_count": 42, "source_ordinal": 0})
    for direction in ("inbound", "outbound")
] + [
    ("conversation", {"message_count": 3, "turn_count": 2,
        "average_sentiment_score": score, "response_coverage": 0.5})
    for score in (None, -1, -0.0, 0.0, 1.0)
] + [
    ("affect_state", {"label": "neutral", "score": score, "confidence": None})
    for score in (None, -0.0, 0.0, 0.25)
] + [
    ("topic", {"taxonomy_id": name, "label": name.capitalize()})
    for name in ("feedback", "greeting", "media", "pricing", "scheduling", "support")
] + [
    ("entity", {"entity_type": kind, "entity_ref": "x1:" + "5" * 64})
    for kind in ("amount", "hashtag", "mention", "url")
] + [("engagement_state", {"state": "information", "confidence": 1})]
EDGE_CASES = [(kind.value, {}) for kind in GraphRelation] + [
    ("precedes", {"scope": scope, "interval_seconds": value})
    for scope in ("message", "conversation") for value in (None, 0, -0.0, 0.001, 1e100)
] + [("mentions_topic", {"confidence": 0.5}), ("mentions_entity", {"confidence": None}),
     ("participates_in", {"role": "counterpart"})]

TIMES = [None, "2026-09-19T12:30:00.000000Z", "2026-09-19T12:30:00.123456Z",
         "2026-09-19T15:30:00.120000+03:00", "0001-01-01T00:00:00+00:00"]


@pytest.mark.parametrize("at", TIMES)
@pytest.mark.parametrize("kind,properties", NODE_CASES)
def test_graph_node_round_trip(kind, properties, at):
    node = GraphNode(node_id=NODE, account_ref=ACCOUNT, kind=kind, occurred_at=at, properties=properties)
    assert GraphNode.model_validate_json(node.model_dump_json()) == node


@pytest.mark.parametrize("at", TIMES)
@pytest.mark.parametrize("relation,properties", EDGE_CASES)
def test_graph_edge_round_trip(relation, properties, at):
    edge = GraphEdge(edge_id=EDGE, account_ref=ACCOUNT, source_id=NODE, target_id=TARGET, relation=relation,
                     occurred_at=at, sequence=2**40, properties=properties)
    assert GraphEdge.model_validate_json(edge.model_dump_json()) == edge


def test_shared_rule_tables_cover_every_public_kind():
    assert set(NODE_PROPERTY_RULES) == {kind.value for kind in GraphNodeKind}
    assert set(EDGE_PROPERTY_RULES) == {kind.value for kind in GraphRelation}


@pytest.mark.parametrize("kind,properties", [
    ("topic", {"taxonomy_id": "pricing", "label": "Greeting"}),
    ("message", {"character_count": True}), ("message", {"source_ordinal": -1}),
    ("message", {"direction": "unknown"}), ("affect_state", {"score": 2}),
    ("affect_state", {"score": float("nan")}),
    ("affect_state", {"confidence": float("inf")}),
    ("participant", {"role": ["creator"]}),
])
def test_invalid_node_properties_are_rejected(kind, properties):
    with pytest.raises(ValueError):
        GraphNode(account_ref=ACCOUNT, node_id=NODE, kind=kind, properties=properties)


@pytest.mark.parametrize("field,value", [
    ("edge_id", NODE), ("source_id", EDGE), ("target_id", "raw-message"),
    ("relation", "unknown"), ("sequence", -1), ("sequence", 1.5),
])
def test_invalid_edge_columns_are_rejected(field, value):
    data = dict(account_ref=ACCOUNT, edge_id=EDGE, source_id=NODE, target_id=TARGET, relation="precedes")
    data[field] = value
    with pytest.raises(ValueError):
        GraphEdge.model_validate(data)
