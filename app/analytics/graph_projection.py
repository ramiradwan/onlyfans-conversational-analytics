"""Project enriched conversations into a privacy-preserving relationship graph."""

from __future__ import annotations

from collections import defaultdict

from app.analytics.cancellation import CancellationCheck, check_cancelled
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
    stable_edge_id as stable_edge_id,
    stable_node_id as stable_node_id,
)
from app.analytics.opaque_refs import account_ref, conversation_ref, message_ref, participant_ref
from app.models.analytics import (
    CanonicalConversation,
    ConversationMetrics,
    GraphEdge,
    GraphNode,
    GraphNodeKind,
    MessageEnrichment,
)


class RelationshipGraphProjector:
    """Build message-level temporal and relationship-dynamics graph records."""

    def project(self, creator_account_id, source_revision, conversations, enrichments,
                metrics, *, cancellation_check=None):
        nodes, edges = {}, {}
        for batch_nodes, batch_edges in self.batches(creator_account_id, source_revision,
                conversations, enrichments, metrics, cancellation_check=cancellation_check):
            for records, target, name in ((batch_nodes, nodes, "node_id"), (batch_edges, edges, "edge_id")):
                for record in records:
                    key = getattr(record, name)
                    if key in target and target[key] != record:
                        raise ValueError("graph_record_identity_collision")
                    target[key] = record
        return self._summarize(account_ref(creator_account_id), source_revision, nodes, edges, cancellation_check)

    def batches(
        self,
        creator_account_id: str,
        source_revision: int,
        conversations: list[CanonicalConversation],
        enrichments: list[MessageEnrichment],
        metrics: list[ConversationMetrics],
        *,
        cancellation_check: CancellationCheck | None = None,
        _sequence_start: int = 0,
    ):
        from app.core.lifecycle_receipts import startup_count
        startup_count('canonical_graph_batches')
        check_cancelled(cancellation_check)
        partition_ref = account_ref(creator_account_id)
        nodes: dict[str, GraphNode] = {}
        edges: dict[str, GraphEdge] = {}
        metrics_by_conversation = {
            item.conversation_ref: item for item in metrics
        }
        enrichments_by_conversation: dict[
            str, list[MessageEnrichment]
        ] = defaultdict(list)
        for enrichment in enrichments:
            check_cancelled(cancellation_check)
            enrichments_by_conversation[enrichment.conversation_ref].append(
                enrichment
            )

        creator = creator_node(partition_ref)
        nodes[creator.node_id] = creator
        for conversation in sorted(conversations, key=lambda item: item.conversation_id):
            check_cancelled(cancellation_check)
            conversation_opaque_ref = conversation_ref(creator_account_id, conversation.conversation_id)
            participant_opaque_ref = participant_ref(creator_account_id, conversation.platform_user_id)
            counterpart = counterpart_node(partition_ref, participant_opaque_ref)
            nodes.setdefault(counterpart.node_id, counterpart)
            header, participation = conversation_records(
                partition_ref, metrics_by_conversation[conversation_opaque_ref],
                creator.node_id, counterpart.node_id,
            )
            nodes[header.node_id] = header
            for edge in participation:
                self._add_edge(edges, edge)

            message_inputs = {
                message_ref(
                    creator_account_id,
                    conversation.conversation_id,
                    item.message_id,
                ): item
                for item in conversation.messages
            }
            ordered_enrichments = sorted(
                enrichments_by_conversation[conversation_opaque_ref],
                key=lambda item: (item.sent_at, message_inputs[item.message_ref].source_ordinal),
            )
            previous_message = None
            for local_position, enrichment in enumerate(ordered_enrichments):
                check_cancelled(cancellation_check)
                raw_message = message_inputs[enrichment.message_ref]
                position = _sequence_start + local_position
                row = _OrderedAnalysisInput(enrichment, len(raw_message.text), position)
                message_nodes, message_edges = message_records(
                    partition_ref, row, header.node_id, creator.node_id, counterpart.node_id,
                )
                for node in message_nodes:
                    if node.kind in (GraphNodeKind.TOPIC, GraphNodeKind.ENTITY):
                        nodes.setdefault(node.node_id, node)
                    else:
                        nodes[node.node_id] = node
                for edge in message_edges:
                    self._add_edge(edges, edge)
                message = (message_nodes[0].node_id, enrichment.sent_at)
                if previous_message is not None:
                    self._add_edge(edges, message_precedes(partition_ref, previous_message, message))
                previous_message = message
                if (local_position + 1) % 128 == 0:
                    yield list(nodes.values()), list(edges.values())
                    nodes.clear()
                    edges.clear()

        self._conversation_edges(edges, partition_ref, metrics, cancellation_check)
        if nodes or edges:
            yield list(nodes.values()), list(edges.values())

    def _conversation_edges(self, edges, partition_ref, metrics, cancellation_check):
        for participant, items in participant_timelines(metrics):
            check_cancelled(cancellation_check)
            for edge in conversation_timeline(partition_ref, participant, items):
                self._add_edge(edges, edge)

    @staticmethod
    def _summarize(partition_ref, source_revision, nodes, edges, cancellation_check):
        ordered_nodes = [nodes[key] for key in sorted(nodes)]
        ordered_edges = [edges[key] for key in sorted(edges)]
        check_cancelled(cancellation_check)
        summary = graph_summary(partition_ref, source_revision, ordered_nodes, ordered_edges)
        return ordered_nodes, ordered_edges, summary

    def compose(self, account_id, source_revision, fragments, metrics, *, cancellation_check=None):
        """Union conversation-local graphs and rebuild participant timelines."""

        partition = account_ref(account_id)
        creator = creator_node(partition)
        nodes = {creator.node_id: creator}
        edges = {}
        for fragment in fragments:
            check_cancelled(cancellation_check)
            for index, node in enumerate(fragment.nodes):
                if index % 256 == 0:
                    check_cancelled(cancellation_check)
                if node.node_id in nodes and nodes[node.node_id] != node:
                    raise ValueError("graph_node_identity_collision")
                nodes[node.node_id] = node
            for index, edge in enumerate(fragment.edges):
                if index % 256 == 0:
                    check_cancelled(cancellation_check)
                if edge.edge_id in edges and edges[edge.edge_id] != edge:
                    raise ValueError("graph_edge_identity_collision")
                edges[edge.edge_id] = edge
        self._conversation_edges(edges, partition, metrics, cancellation_check)
        return self._summarize(partition, source_revision, nodes, edges, cancellation_check)

    @staticmethod
    def _add_edge(edges: dict[str, GraphEdge], edge: GraphEdge) -> None:
        edge_id = edge.edge_id
        existing = edges.get(edge_id)
        if existing is not None and existing != edge:
            raise ValueError("graph_edge_identity_collision")
        edges[edge_id] = edge
