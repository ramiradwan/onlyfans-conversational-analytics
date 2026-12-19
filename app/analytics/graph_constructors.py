"""Pure construction of the logical relationship graph from selected facts."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime

from app.analytics.graph_identity import graph_id
from app.analytics.opaque_refs import validated_account_ref
from app.models.analytics import (
    ConversationMetrics,
    GraphEdge,
    GraphNode,
    GraphNodeKind,
    GraphProjectionSummary,
    GraphProperty,
    GraphRelation,
    MessageDirection,
    MessageEnrichment,
)


@dataclass(frozen=True, slots=True)
class _OrderedAnalysisInput:
    enrichment: MessageEnrichment
    character_count: int
    position: int


@dataclass(frozen=True, slots=True)
class NodeRoute:
    node_id: str


@dataclass(frozen=True, slots=True)
class EdgeRoute:
    edge_id: str
    relation: GraphRelation


def stable_node_id(partition_key: str, kind: GraphNodeKind, external_key: str) -> str:
    """Return a fixed-format graph-node reference."""
    return graph_id(validated_account_ref(partition_key), kind.value, external_key)


def stable_edge_id(
    partition_key: str,
    relation: GraphRelation,
    source_id: str,
    target_id: str,
    qualifier: str = "",
) -> str:
    return graph_id(
        validated_account_ref(partition_key), "edge", relation.value, source_id, target_id, qualifier,
    )


def _edge(
    account: str,
    relation: GraphRelation,
    source_id: str,
    target_id: str,
    *,
    qualifier: str,
    occurred_at: datetime | None = None,
    sequence: int | None = None,
    properties: dict[str, GraphProperty] | None = None,
    emit_edge=None,
) -> GraphEdge:
    return (emit_edge or GraphEdge)(
        edge_id=stable_edge_id(account, relation, source_id, target_id, qualifier),
        account_ref=account, source_id=source_id, target_id=target_id, relation=relation,
        occurred_at=occurred_at, sequence=sequence, properties=properties or {},
    )


def _participant_node(account: str, reference: str, role: str, emit_node=None) -> GraphNode:
    return (emit_node or GraphNode)(
        node_id=stable_node_id(account, GraphNodeKind.PARTICIPANT, reference),
        account_ref=account, kind=GraphNodeKind.PARTICIPANT, properties={"role": role},
    )


def creator_node(account: str, *, emit_node=None) -> GraphNode:
    return _participant_node(account, account, "creator", emit_node)


def counterpart_node(account: str, reference: str, *, emit_node=None) -> GraphNode:
    return _participant_node(account, reference, "counterpart", emit_node)


def conversation_records(
    account: str, metrics: ConversationMetrics, creator_id: str, counterpart_id: str,
    *, emit_node=None, emit_edge=None,
) -> tuple[GraphNode, tuple[GraphEdge, ...]]:
    node = (emit_node or GraphNode)(
        node_id=stable_node_id(account, GraphNodeKind.CONVERSATION, metrics.conversation_ref),
        account_ref=account, kind=GraphNodeKind.CONVERSATION, occurred_at=metrics.started_at,
        properties={
            "message_count": metrics.message_count,
            "turn_count": metrics.turn_count,
            "average_sentiment_score": metrics.average_sentiment_score,
            "response_coverage": metrics.response_coverage,
        },
    )
    edges = tuple(
        _edge(account, GraphRelation.PARTICIPATES_IN, actor_id, node.node_id,
              qualifier=role, properties={"role": role}, emit_edge=emit_edge)
        for actor_id, role in ((creator_id, "creator"), (counterpart_id, "counterpart"))
    )
    return node, edges


def message_records(
    account: str, item: _OrderedAnalysisInput, conversation_id: str, creator_id: str, counterpart_id: str,
    *, routes_only: bool = False, emit_node=None, emit_edge=None,
) -> tuple[list, list]:
    make_node = emit_node or GraphNode
    enrichment = item.enrichment
    reference = enrichment.message_ref
    sent_at = enrichment.sent_at

    def node(kind: GraphNodeKind, properties: dict[str, GraphProperty]) -> GraphNode | NodeRoute:
        identity = stable_node_id(account, kind, reference)
        if routes_only:
            return NodeRoute(identity)
        return make_node(node_id=identity, account_ref=account,
                         kind=kind, occurred_at=sent_at, properties=properties)

    def edge(relation: GraphRelation, source: str, target: str, *, qualifier: str = reference,
             properties: dict[str, GraphProperty] | None = None) -> GraphEdge | EdgeRoute:
        if routes_only:
            return EdgeRoute(stable_edge_id(account, relation, source, target, qualifier), relation)
        return _edge(account, relation, source, target, qualifier=qualifier,
                     occurred_at=sent_at, sequence=item.position if getattr(enrichment, "source_ordinal", None) is not None else None,
                     properties=properties, emit_edge=emit_edge)

    message = node(GraphNodeKind.MESSAGE, {
        "direction": enrichment.direction.value,
        **({"source_ordinal": enrichment.source_ordinal} if getattr(enrichment, "source_ordinal", None) is not None else {}),
        "character_count": item.character_count,
    })
    affect = node(GraphNodeKind.AFFECT_STATE, {
        "label": enrichment.sentiment.label.value,
        "score": enrichment.sentiment.score,
        "confidence": enrichment.sentiment.confidence,
    })
    engagement = node(GraphNodeKind.ENGAGEMENT_STATE, {
        "state": enrichment.engagement.state.value,
        "confidence": enrichment.engagement.confidence,
    })
    message_id = message.node_id
    inbound = enrichment.direction == MessageDirection.INBOUND
    sender_id = counterpart_id if inbound else creator_id
    recipient_id = creator_id if inbound else counterpart_id
    nodes = [message, affect, engagement]
    edges = [
        edge(GraphRelation.CONTAINS, conversation_id, message_id),
        edge(GraphRelation.SENT, sender_id, message_id),
        edge(GraphRelation.RECEIVED_BY, message_id, recipient_id),
        edge(GraphRelation.EXPRESSES_AFFECT, message_id, affect.node_id),
        edge(GraphRelation.HAS_ENGAGEMENT_STATE, message_id, engagement.node_id),
    ]
    for topic in enrichment.topic_entities.topics:
        topic_id = stable_node_id(account, GraphNodeKind.TOPIC, topic.topic_ref)
        if not routes_only:
            nodes.append(make_node(node_id=topic_id, account_ref=account, kind=GraphNodeKind.TOPIC,
                                   properties={"taxonomy_id": topic.taxonomy_id, "label": topic.label}))
        edges.append(edge(GraphRelation.MENTIONS_TOPIC, message_id, topic_id,
                          qualifier=topic.topic_ref, properties={"confidence": topic.confidence}))
    for entity in enrichment.topic_entities.entities:
        entity_id = stable_node_id(account, GraphNodeKind.ENTITY, entity.entity_ref)
        if not routes_only:
            nodes.append(make_node(node_id=entity_id, account_ref=account, kind=GraphNodeKind.ENTITY,
                                   properties={"entity_type": entity.entity_type.value, "entity_ref": entity.entity_ref}))
        edges.append(edge(GraphRelation.MENTIONS_ENTITY, message_id, entity_id,
                          qualifier=entity.entity_ref, properties={"confidence": entity.confidence}))
    return nodes, edges


def message_precedes(account: str, previous: tuple[str, datetime], current: tuple[str, datetime],
                     previous_position: int | None = None, *, routes_only: bool = False, emit_edge=None) -> GraphEdge | EdgeRoute:
    previous_id, previous_sent_at = previous
    current_id, sent_at = current
    if routes_only:
        relation = GraphRelation.PRECEDES
        return EdgeRoute(stable_edge_id(account, relation, previous_id, current_id, "message"), relation)
    interval = max(0.0, (sent_at - previous_sent_at).total_seconds())
    return _edge(account, GraphRelation.PRECEDES, previous_id, current_id,
                 qualifier="message", occurred_at=sent_at, sequence=previous_position,
                 properties={"scope": "message", "interval_seconds": round(interval, 6)}, emit_edge=emit_edge)


def participant_timelines(metrics: Iterable[ConversationMetrics]) -> list[tuple[str, list[ConversationMetrics]]]:
    grouped = defaultdict(list)
    for item in metrics:
        grouped[item.participant_ref].append(item)
    return sorted(grouped.items())


def conversation_timeline(account: str, participant: str,
                          metrics: Iterable[ConversationMetrics], *, emit_edge=None) -> Iterator[GraphEdge]:
    ordered = sorted(metrics, key=lambda item: (item.started_at is None, item.started_at, item.conversation_ref))
    for left, right in zip(ordered, ordered[1:]):
        properties: dict[str, GraphProperty] = {"scope": "conversation"}
        if left.ended_at and right.started_at:
            interval = max(0.0, (right.started_at - left.ended_at).total_seconds())
            properties["interval_seconds"] = round(interval, 6)
        yield _edge(
            account, GraphRelation.PRECEDES,
            stable_node_id(account, GraphNodeKind.CONVERSATION, left.conversation_ref),
            stable_node_id(account, GraphNodeKind.CONVERSATION, right.conversation_ref),
            qualifier=participant, occurred_at=right.started_at, properties=properties, emit_edge=emit_edge,
        )


def graph_summary(account: str, revision: int, nodes: Collection[GraphNode],
                  edges: Collection[GraphEdge]) -> GraphProjectionSummary:
    return GraphProjectionSummary(
        account_ref=account, source_revision=revision, node_count=len(nodes), edge_count=len(edges),
        node_counts_by_kind=dict(sorted(Counter(node.kind.value for node in nodes).items())),
        edge_counts_by_relation=dict(sorted(Counter(edge.relation.value for edge in edges).items())),
    )
