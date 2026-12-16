"""Selected logical records for the graph query engine.

The in-memory fact source is the reference for parity tests and is not a production reader.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from typing import Callable, Protocol

from app.analytics.graph_constructors import (
    _OrderedAnalysisInput,
    conversation_records,
    conversation_timeline,
    counterpart_node,
    creator_node,
    graph_summary,
    message_precedes,
    message_records,
    participant_timelines,
)
from app.analytics.graph_store import GraphDirection, GraphStoreError
from app.models.analytics import (
    ConversationMetrics, GraphAlgorithmBounds, GraphEdge, GraphNode, GraphProjectionSummary, GraphTraversalBounds,
    MessageEnrichment,
)
from app.persistence.sqlite_api import Connection


class _LogicalRecordSource(Protocol):
    def read_prefix(
        self, connection: Connection, generation_id: str, partition: str,
        roots: Collection[str] | None = None, direction: GraphDirection = "both", *,
        node_ids: Collection[str] | None = None, edge_ids: Collection[str] | None = None,
        induced_nodes: set[str] | None = None, indexed_nodes: bool = False,
        limit: _RecordLimit | None = None,
    ) -> tuple[str, tuple[object, ...]]:
        """Bind graph_nodes and graph_edges to a selection on this read connection.

        Sources may narrow the relations using the query's selection hints.
        The reader still applies its own filters, ordering and limits.
        """
        ...


@dataclass(frozen=True, slots=True)
class _RecordLimit:
    count: int
    bounds: GraphTraversalBounds | GraphAlgorithmBounds
    check: Callable[[], None]
    relations: Collection[str] = ()
    seen_edges: Collection[str] = ()
    seen_nodes: Collection[str] | None = None
    julian_time: bool = False


@dataclass(frozen=True, slots=True)
class _FactConversation:
    metrics: ConversationMetrics
    messages: tuple[_OrderedAnalysisInput, ...]


def _record_relation(name: str, fields: tuple[str, ...]) -> str:
    columns = ",".join(fields)
    values = ",".join(f"json_extract(value,'$[{index}]')" for index in range(len(fields)))
    return f"{name}({columns}) AS (SELECT {values} FROM json_each(?))"


_FACT_PREFIX = "WITH " + ",".join((
    _record_relation("graph_nodes", (
        "generation_id", "creator_account_id", "node_id", "kind", "occurred_at", "properties_json",
    )),
    _record_relation("graph_edges", (
        "generation_id", "creator_account_id", "edge_id", "source_id", "target_id", "relation",
        "occurred_at", "sequence", "properties_json",
    )),
)) + " "


class _FactGraphRecords:
    """In-memory expansion of one selected generation for parity checks."""

    def __init__(self, partition: str, generation_id: str, conversations: Iterable[_FactConversation]):
        self._partition = partition
        self._generation_id = generation_id
        self._conversations = tuple(conversations)
        self._nodes: dict[str, GraphNode] = {}
        self._edges: dict[str, GraphEdge] = {}

        creator = creator_node(partition)
        self._nodes[creator.node_id] = creator
        for selected in self._conversations:
            metrics = selected.metrics
            if metrics.account_ref != partition:
                raise ValueError("graph_fact_account_mismatch")
            counterpart = counterpart_node(partition, metrics.participant_ref)
            self._nodes[counterpart.node_id] = counterpart
            conversation, participation = conversation_records(partition, metrics, creator.node_id, counterpart.node_id)
            if conversation.node_id in self._nodes:
                raise ValueError("graph_fact_conversation_duplicate")
            self._nodes[conversation.node_id] = conversation
            for edge in participation:
                self._add_edge(edge)

            previous = None
            for position, item in enumerate(selected.messages):
                enrichment = item.enrichment
                if (item.position != position or enrichment.account_ref != partition
                        or enrichment.conversation_ref != metrics.conversation_ref
                        or enrichment.participant_ref != metrics.participant_ref):
                    raise ValueError("graph_fact_selection_mismatch")
                nodes, edges = message_records(
                    partition, item, conversation.node_id, creator.node_id, counterpart.node_id,
                )
                for node in nodes:
                    if self._nodes.setdefault(node.node_id, node) != node:
                        raise ValueError("graph_node_identity_collision")
                for edge in edges:
                    self._add_edge(edge)
                current = (nodes[0].node_id, enrichment.sent_at)
                if previous is not None:
                    self._add_edge(message_precedes(partition, previous, current, position - 1))
                previous = current

        for participant, metrics in participant_timelines(item.metrics for item in self._conversations):
            for edge in conversation_timeline(partition, participant, metrics):
                self._add_edge(edge)

        self._incident: dict[str, list[GraphEdge]] = defaultdict(list)
        for edge in self._edges.values():
            self._incident[edge.source_id].append(edge)
            if edge.target_id != edge.source_id:
                self._incident[edge.target_id].append(edge)

    def _add_edge(self, edge: GraphEdge) -> None:
        if self._edges.setdefault(edge.edge_id, edge) != edge:
            raise ValueError("graph_edge_identity_collision")

    def enrichments(self) -> Iterator[MessageEnrichment]:
        for conversation in self._conversations:
            for row in conversation.messages:
                yield row.enrichment

    def summary(self, source_revision: int) -> GraphProjectionSummary:
        return graph_summary(self._partition, source_revision, self._nodes.values(), self._edges.values())

    def read_prefix(
        self, connection: Connection, generation_id: str, partition: str,
        roots: Collection[str] | None = None, direction: GraphDirection = "both", *,
        node_ids: Collection[str] | None = None, edge_ids: Collection[str] | None = None,
        induced_nodes: set[str] | None = None, indexed_nodes: bool = False,
        limit: _RecordLimit | None = None,
    ) -> tuple[str, tuple[object, ...]]:
        from app.analytics.sqlite_graph_store import _json, _trusted_edge_parameters, _trusted_node_parameters

        if partition != self._partition or generation_id != self._generation_id:
            raise GraphStoreError("graph_generation_changed")
        if roots is not None:
            incident = {
                edge.edge_id: edge for root in roots for edge in self._incident.get(root, ())
                if direction == "both" or (edge.target_id if direction == "incoming" else edge.source_id) == root
            }
            edge_ids = incident.keys()
            node_ids = set(roots)
            for edge in incident.values():
                node_ids.update((edge.source_id, edge.target_id))
        if induced_nodes is not None:
            edge_ids = {
                edge.edge_id for source in induced_nodes for edge in self._incident.get(source, ())
                if edge.source_id == source and edge.target_id in induced_nodes
            }

        node_keys = self._nodes if node_ids is None else node_ids
        edge_keys = self._edges if edge_ids is None else edge_ids
        nodes = [_trusted_node_parameters(generation_id, self._nodes[key])
                 for key in node_keys if key in self._nodes]
        edges = [_trusted_edge_parameters(generation_id, self._edges[key])
                 for key in edge_keys if key in self._edges]
        return _FACT_PREFIX, (_json(nodes), _json(edges))
