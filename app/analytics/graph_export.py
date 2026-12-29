"""Whole-account analytics and graph construction from a single read model."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import ValidationError

from app.analytics.cancellation import CancellationCheck, check_cancelled
from app.analytics.enrichment import EnrichmentStage
from app.analytics.errors import CanonicalStateInvalid
from app.analytics.graph_constructors import graph_summary
from app.analytics.graph_digest import GRAPH_SEGMENT_ROOT_PIPELINE_REVISION, projection_graph_digest
from app.analytics.graph_projection import RelationshipGraphProjector
from app.analytics.historical_derivation import (
    HISTORICAL_DERIVATION_SCHEMA, PARTICIPANT_ANALYTICS_MAX_DAYS, source_time_is_authorized,
)
from app.analytics.identity import CanonicalIdentity, canonical_identity, pipeline_identity_digest
from app.analytics.metrics import build_conversation_metrics, build_creator_metrics
from app.analytics.opaque_refs import account_ref
from app.analytics.projection_encoding import projection_digest
from app.analytics.provenance import stable_config_digest
from app.analytics.query_facts import imported_history_kind
from app.canonical.read_models import AccountReadModel
from app.models.analytics import (
    AnalyticsProjection, AnalyticsWindow, AnalyzerProvenance, CanonicalConversation,
    ConversationMetrics, CreatorMetrics, GraphEdge, GraphNode, GraphProjectionSummary,
    MessageEnrichment, RebuildArtifact, WindowScope,
)


def base_revision(enrichment_revision: str) -> str:
    return (
        f"analytics.pipeline.v3+{enrichment_revision}"
        "+graph.relationship.v2+enrichment.units.v1"
        "+participant-message-kind.v1"
        f"+{GRAPH_SEGMENT_ROOT_PIPELINE_REVISION}"
    )


def configuration_digest(revision: str, enrichment_config_digest: str) -> str:
    return stable_config_digest(
        name="analytics_pipeline",
        revision=revision,
        config={
            "enrichment_config_digest": enrichment_config_digest,
            "graph_projector": "relationship_graph.v2",
            "question_facts": "published.v1",
            "graph_digest_policy": GRAPH_SEGMENT_ROOT_PIPELINE_REVISION,
            "timestamp_policy": "aware_utc_stable_source_order",
            "participant_retention_days": PARTICIPANT_ANALYTICS_MAX_DAYS,
            "retention_clock": "canonical_message_sent_at",
            "historical_derivation_provenance": HISTORICAL_DERIVATION_SCHEMA,
        },
    )


def canonical_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise CanonicalStateInvalid()
    return value.astimezone(timezone.utc)


def canonical_conversations(
    account: AccountReadModel,
    cutoff: datetime | None,
    *,
    cancellation_check: CancellationCheck | None = None,
) -> list[CanonicalConversation]:
    """Validate all source ordinals and times before selecting retained participant messages."""
    conversations = []
    for key in sorted(account.conversations):
        check_cancelled(cancellation_check)
        try:
            conversation = CanonicalConversation.model_validate(account.conversations[key])
        except ValidationError as error:
            raise CanonicalStateInvalid() from error
        if conversation.conversation_id != key:
            raise CanonicalStateInvalid()
        if conversation.last_message_at is not None:
            canonical_utc(conversation.last_message_at)
        messages = conversation.messages
        if sorted(m.source_ordinal for m in messages) != list(range(len(messages))):
            raise CanonicalStateInvalid()
        selected = []
        for message in messages:
            sent_at = canonical_utc(message.sent_at)
            if (
                imported_history_kind(message.event_kind, key) != "system"
                and source_time_is_authorized(sent_at, cutoff=cutoff)
            ):
                selected.append(message.model_copy(update={"sent_at": sent_at}))
        if selected:
            selected.sort(key=lambda message: (message.sent_at, message.source_ordinal))
            conversations.append(conversation.model_copy(update={
                "messages": selected, "last_message_at": selected[-1].sent_at,
            }))
    check_cancelled(cancellation_check)
    return conversations


def projection_header(
    account_id: str,
    identity: CanonicalIdentity,
    *,
    revision: str,
    config_digest: str,
    generation: int,
    analyzers: list[AnalyzerProvenance],
    creator_metrics: CreatorMetrics,
    conversation_metrics: list[ConversationMetrics],
    enrichments: list[MessageEnrichment],
    graph: GraphProjectionSummary,
    graph_digest: str,
) -> AnalyticsProjection:
    projection = AnalyticsProjection(
        pipeline_revision=revision,
        pipeline_config_digest=config_digest,
        pipeline_identity_digest="sha256:" + "0" * 64,
        account_ref=account_ref(account_id),
        source_revision=identity.revision,
        projection_generation=generation,
        canonical_content_digest=identity.content_digest,
        graph_digest=graph_digest,
        analyzers=analyzers,
        window=AnalyticsWindow(
            scope=WindowScope.ALL_TIME,
            start=creator_metrics.active_from,
            end=creator_metrics.active_until,
        ),
        message_enrichments=enrichments,
        conversation_metrics=conversation_metrics,
        creator_metrics=creator_metrics,
        graph=graph,
        projection_digest="sha256:" + "0" * 64,
    )
    return projection.model_copy(update={"pipeline_identity_digest": pipeline_identity_digest(projection)})


def export_account(account_id: str, account: AccountReadModel, *, cutoff: datetime | None) -> RebuildArtifact:
    """A standalone export is always the first build for its input."""
    enrichment = EnrichmentStage()
    revision = base_revision(enrichment.revision)
    return account_graph(
        account_id, account, cutoff=cutoff,
        enrichment=enrichment, graph_projector=RelationshipGraphProjector(),
        revision=revision if cutoff is None else f"{revision}+cut.{cutoff.date().isoformat()}",
        config_digest=configuration_digest(revision, enrichment.config_digest),
        generation=1,
    )


def account_graph(
    account_id: str,
    account: AccountReadModel,
    *,
    cutoff: datetime | None,
    enrichment: EnrichmentStage,
    graph_projector: RelationshipGraphProjector,
    revision: str,
    config_digest: str,
    generation: int,
    cancellation_check: CancellationCheck | None = None,
) -> RebuildArtifact:
    """Calculate the complete graph without opening or publishing to any store."""
    conversations = canonical_conversations(account, cutoff, cancellation_check=cancellation_check)
    enrichments = []
    metrics = []
    for conversation in conversations:
        check_cancelled(cancellation_check)
        items = enrichment.enrich_conversation(account_id, conversation, cancellation_check=cancellation_check)
        enrichments.extend(items)
        check_cancelled(cancellation_check)
        metrics.append(build_conversation_metrics(account_id, conversation, items))
    check_cancelled(cancellation_check)
    creator = build_creator_metrics(account_id, metrics)
    check_cancelled(cancellation_check)
    nodes, edges, summary = graph_projector.project(
        account_id, account.view_revision, conversations, enrichments, metrics,
        cancellation_check=cancellation_check,
    )
    check = lambda: check_cancelled(cancellation_check)
    check()
    projection = projection_header(
        account_id, canonical_identity(account),
        revision=revision, config_digest=config_digest, generation=generation,
        graph_digest=projection_graph_digest(revision, nodes, edges, check=check),
        analyzers=enrichment.provenance(enrichments), creator_metrics=creator,
        enrichments=enrichments, conversation_metrics=metrics, graph=summary,
    )
    projection = projection.model_copy(update={"projection_digest": projection_digest(projection, check=check)})
    check()
    return RebuildArtifact(projection=projection, nodes=nodes, edges=edges)


def graph_matches_projection(
    projection: AnalyticsProjection, nodes: list[GraphNode], edges: list[GraphEdge],
) -> bool:
    """Recheck the graph summary, partition, endpoints and digests before use."""
    partition = projection.account_ref
    node_ids = {node.node_id for node in nodes}
    return (
        len(node_ids) == len(nodes)
        and len({edge.edge_id for edge in edges}) == len(edges)
        and projection.graph == graph_summary(partition, projection.source_revision, nodes, edges)
        and projection.graph_digest == projection_graph_digest(projection.pipeline_revision, nodes, edges)
        and projection.pipeline_identity_digest == pipeline_identity_digest(projection)
        and projection.projection_digest == projection_digest(projection)
        and all(node.partition_key == partition for node in nodes)
        and all(edge.partition_key == partition and edge.source_id in node_ids and edge.target_id in node_ids
                for edge in edges)
    )
