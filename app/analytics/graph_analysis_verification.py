"""Recompute generation identity from selected analysis facts."""

from collections import Counter, defaultdict
from hashlib import sha256
from statistics import mean

from app.analytics.graph_analysis_facts import (
    BLOCK_BYTES, BLOCK_MESSAGES, EDGE, NODE, binary, block_hasher, checked_mentions, decode_fact,
    decode_message_row, descriptor_values, expanded_message, fact_payload, header_records, instant,
    prefix, selected_block_payload, selection_hasher, timestamp,
)
from app.analytics.compact_graph import _json
from app.analytics.graph_constructors import conversation_timeline, creator_node, participant_timelines
from app.analytics.graph_store import GraphReferentialIntegrityError
from app.analytics.metrics import (
    ConversationMetricInput, build_conversation_metrics_from_bound_values, build_creator_metrics_from_bound_values,
)
from app.analytics.projection_encoding import projection_digest_from_components
from app.analytics.shared_graph import GRAPH_SEGMENT_ROOT_PIPELINE_REVISION, segment_root_digest
from app.models.analytics import AnalyticsProjection, GraphNodeKind, GraphRelation


_SELECTED = """SELECT s.*,b.block_id AS present,b.creator_account_id AS block_account,
       b.conversation_ref AS block_conversation,b.digest,b.schema_version,b.message_count,
       b.mention_count,b.fact_bytes,b.first_sent_at,b.last_sent_at
    FROM generation_analysis_blocks AS s LEFT JOIN analysis_blocks AS b USING(block_id)
    WHERE s.generation_id=? ORDER BY s.conversation_ordinal,s.block_ordinal"""
_MAX_HASH_RECORDS = 2_097_152


class _HashBudgetExceeded(ValueError):
    pass


def _require(condition, detail):
    if not condition:
        raise ValueError(detail)


class _GraphHashes:
    def __init__(self, *, materialize, start=0, stop=256):
        self.buckets = (defaultdict(dict), defaultdict(dict))
        self.counts = (Counter(), Counter())
        self.records = ({}, {}) if materialize else None
        self.start, self.stop = start, stop
        self.size = 0

    def add(self, nodes, edges, endpoints):
        endpoints = {node.node_id for node in nodes} | endpoints
        if any(edge.source_id not in endpoints or edge.target_id not in endpoints for edge in edges):
            raise GraphReferentialIntegrityError("analysis_graph_endpoint_absent")
        for family, records in ((NODE, nodes), (EDGE, edges)):
            for record in records:
                identity, category = ((record.node_id, record.kind) if family == NODE
                                      else (record.edge_id, record.relation))
                key = binary(identity)
                if not self.start <= key[0] < self.stop:
                    continue
                digest = sha256(_json(record.model_dump(mode="json")).encode()).digest()
                bucket = self.buckets[family][key[0]]
                if key in bucket:
                    _require(bucket[key] == digest, "analysis_graph_identity_collision")
                else:
                    self.size += 1
                    if self.records is None and self.size > _MAX_HASH_RECORDS:
                        raise _HashBudgetExceeded("analysis_graph_hash_budget_exceeded")
                    bucket[key] = digest
                    self.counts[family][category.value] += 1
                    if self.records is not None:
                        self.records[family][identity] = record

    def finish(self, check):
        segments = []
        for family, kind, domain in ((NODE, "node", b"g1:"), (EDGE, "edge", b"e1:")):
            for number, records in self.buckets[family].items():
                bucket = f"{number:02x}"
                digest = sha256(f"graph-segment.v1:{kind}:{bucket}".encode())
                for key in sorted(records):
                    check()
                    digest.update(domain + key.hex().encode() + b":" + records[key].hex().encode() + b"\n")
                segments.append((kind, bucket, digest.hexdigest(), len(records)))
        return segments


def _required_lookup_routes(slot, nodes, edges):
    for selector, node in enumerate(nodes):
        if node.kind in (GraphNodeKind.MESSAGE, GraphNodeKind.AFFECT_STATE, GraphNodeKind.ENGAGEMENT_STATE):
            yield slot, NODE, selector, prefix(node.node_id)

    first_selectors = {}
    for selector, edge in enumerate(edges):
        # A boundary edge depends on the selected predecessor.
        if slot or edge.relation != GraphRelation.PRECEDES:
            first_selectors.setdefault(edge.edge_id, selector)
    for edge_id, selector in first_selectors.items():
        yield slot, EDGE, selector, prefix(edge_id)


def _verify_block(db, selected, metrics, projection, descriptors, header_nodes, previous, graph, check):
    block_id = selected["block_id"]
    _require(selected["present"] == block_id and selected["schema_version"] == 1
             and selected["block_account"] == selected["creator_account_id"] == metrics.account_ref
             and selected["block_conversation"] == selected["conversation_ref"] == binary(metrics.conversation_ref)
             and selected["participant_ref"] == binary(metrics.participant_ref)
             and selected["conversation_prefix"] == prefix(header_nodes[2].node_id)
             and selected["participant_prefix"] == prefix(header_nodes[1].node_id)
             and selected["started_at"] == timestamp(metrics.started_at), "analysis_block_selection_invalid")
    cutoff = instant(selected["retention_cutoff"])
    digest = block_hasher(metrics, projection.pipeline_config_digest)
    mentions_by_slot = dict(checked_mentions(db, block_id, metrics.account_ref))
    endpoints = {node.node_id for node in header_nodes}
    size = mention_count = 0
    routes = []
    messages = []
    for slot, stored in enumerate(db.execute(
        "SELECT * FROM analysis_messages WHERE block_id=? ORDER BY slot", (block_id,),
    )):
        check()
        _require(stored["slot"] == slot < BLOCK_MESSAGES, "analysis_block_slot_invalid")
        row = decode_message_row(stored)
        mentions = mentions_by_slot.pop(slot, ())
        payload = fact_payload(row, mentions)
        digest.update(payload)
        size += len(payload)
        mention_count += len(mentions)
        item = decode_fact(metrics, descriptors, row, mentions, selected["first_sequence"] + slot)
        message = item.enrichment
        _require(message.sent_at > cutoff, "analysis_source_time_invalid")
        nodes, edges = expanded_message(metrics.account_ref, metrics, item, previous)
        routes.extend(_required_lookup_routes(slot, nodes, edges))
        graph.add(nodes, edges, endpoints | ({previous[0]} if previous is not None else set()))
        previous = (nodes[0].node_id, nodes[0].occurred_at)
        messages.append(message)
    stored_routes = [tuple(row) for row in db.execute(
        "SELECT slot,family,selector,prefix FROM analysis_lookup WHERE block_id=? ORDER BY slot,family,selector LIMIT ?",
        (block_id, len(routes) + 1),
    )]
    _require(stored_routes == routes, "analysis_lookup_coverage_invalid")
    _require(not mentions_by_slot and len(messages) == selected["message_count"]
             and selected["fact_bytes"] == size <= BLOCK_BYTES and selected["mention_count"] == mention_count
             and selected["digest"] == digest.digest()
             and selected["first_sent_at"] == (timestamp(messages[0].sent_at) if messages else None)
             and selected["last_sent_at"] == (timestamp(messages[-1].sent_at) if messages else None),
             "analysis_block_content_invalid")
    return messages, previous


def _verify_content(db, generation_id, projection, graph, check, *, materialize_projection):
    account = projection.account_ref
    metrics_rows = projection.conversation_metrics
    _require(len({item.conversation_ref for item in metrics_rows}) == len(metrics_rows)
             and all(item.account_ref == account for item in metrics_rows), "analysis_metrics_binding_invalid")
    graph.add([creator_node(account)], [], set())
    descriptors = descriptor_values(item.model_dump(mode="json") for item in projection.analyzers)
    selected = iter(db.execute(_SELECTED, (generation_id,)))
    selection = selection_hasher(generation_id, account)
    block = next(selected, None)
    enrichments, components = [], []
    confidence = (Counter(), Counter(), Counter())
    for ordinal, metrics in enumerate(metrics_rows):
        nodes, edges = header_records(metrics)
        graph.add(nodes, edges, set())
        previous, last_order, binding = None, None, None
        positions, block_ordinal, metric_inputs = 0, 0, []
        source_ordinals, message_refs = set(), set()
        digest = sha256()
        while block is not None and block["conversation_ordinal"] == ordinal:
            check()
            candidate = (block["input_digest"], block["retention_cutoff"])
            if binding is None:
                binding = candidate
            _require(candidate == binding and block["block_ordinal"] == block_ordinal
                     and block["first_sequence"] == positions and block["message_count"] > 0,
                     "analysis_block_order_invalid")
            selection.update(selected_block_payload(block))
            messages, previous = _verify_block(
                db, block, metrics, projection, descriptors, nodes, previous, graph, check,
            )
            for message in messages:
                key = (message.sent_at, message.source_ordinal)
                _require((last_order is None or last_order < key) and message.source_ordinal not in source_ordinals
                         and message.message_ref not in message_refs,
                         "analysis_message_order_invalid")
                last_order = key
                source_ordinals.add(message.source_ordinal)
                message_refs.add(message.message_ref)
                if positions:
                    digest.update(b"\n")
                digest.update(_json(message.model_dump(mode="json")).encode())
                positions += 1
                metric_inputs.append(ConversationMetricInput.from_enrichment(message))
                confidence[0][message.sentiment.confidence] += 1
                confidence[1].update(item.confidence for item in message.topic_entities.topics)
                confidence[2][message.engagement.confidence] += 1
            if materialize_projection:
                enrichments.extend(messages)
            block_ordinal += 1
            block = next(selected, None)
        _require(block_ordinal > 0 and positions == metrics.message_count
                 and metrics == build_conversation_metrics_from_bound_values(
                     account, metrics.conversation_ref, metrics.participant_ref, metrics.unread_count, metric_inputs,
                 ), "analysis_conversation_metrics_invalid")
        components.append((metrics.conversation_ref, positions, digest.hexdigest()))
    _require(block is None, "analysis_generation_coverage_invalid")
    creator = build_creator_metrics_from_bound_values(account, metrics_rows)
    _require(projection.creator_metrics == creator and projection.window == creator.window,
             "analysis_creator_metrics_invalid")
    count = creator.message_count
    for analyzer, samples in zip(projection.analyzers, confidence, strict=True):
        _require(analyzer.eligible_sample_count == analyzer.analyzed_sample_count == count
                 and analyzer.sample_coverage == (1.0 if count else None)
                 and analyzer.unavailable_reason == (None if count else "no_eligible_samples")
                 and analyzer.mean_confidence == (round(mean(samples.elements()), 6) if samples else None),
                 "analysis_provenance_invalid")

    for participant, group in participant_timelines(metrics_rows):
        endpoints = {header_records(item)[0][2].node_id for item in group}
        for edge in conversation_timeline(account, participant, group):
            check()
            graph.add([], [edge], endpoints)
    projection_digest = projection_digest_from_components(projection, components, check=check)
    if materialize_projection:
        projection = projection.model_copy(update={"message_enrichments": enrichments})
    return projection, projection_digest, selection.digest()


def verify_analysis(db, generation, projection_row, check, *, materialize_graph, materialize_projection):
    from app.analytics.sqlite_projection_store import verify_generation_values

    account, generation_id = generation["creator_account_id"], generation["generation_id"]
    header = AnalyticsProjection.model_validate_json(projection_row["document_json"])
    _require(header.account_ref == account and header.graph.account_ref == account
             and header.graph.source_revision == header.source_revision
             and not header.message_enrichments and len(header.analyzers) == 3
             and GRAPH_SEGMENT_ROOT_PIPELINE_REVISION in header.pipeline_revision
             and projection_row["source_revision"] == header.source_revision
             and projection_row["pipeline_revision"] == header.pipeline_revision
             and projection_row["pipeline_config_digest"] == header.pipeline_config_digest,
             "analysis_projection_header_invalid")
    _require(db.execute(
        "SELECT 1 FROM projection_publication_epochs WHERE publication_epoch=?", (generation["publication_epoch"],),
    ).fetchone() is not None, "analysis_epoch_missing")
    for table in ("graph_owned_nodes", "graph_owned_edges", "generation_graph_segments",
                  "conversation_graph_refs", "conversation_enrichment_refs"):
        _require(db.execute(f"SELECT 1 FROM {table} WHERE generation_id=? LIMIT 1",
                            (generation_id,)).fetchone() is None, "analysis_layout_mixed")

    ranges = [(0, 256)]
    segments, node_counts, edge_counts = [], Counter(), Counter()
    projection, projection_digest, nodes, edges = None, None, [], []
    while ranges:
        start, stop = ranges.pop()
        graph = _GraphHashes(materialize=materialize_graph, start=start, stop=stop)
        try:
            checked, digest, selection_digest = _verify_content(
                db, generation_id, header, graph, check,
                materialize_projection=materialize_projection and projection is None,
            )
        except _HashBudgetExceeded:
            if stop - start == 1:
                raise
            midpoint = (start + stop) // 2
            ranges.extend(((midpoint, stop), (start, midpoint)))
            continue
        if projection is None:
            projection, projection_digest = checked, digest
        else:
            _require(projection_digest == digest, "analysis_projection_changed")
        _require(selection_digest == generation["analysis_selection_digest"], "analysis_selection_digest_invalid")
        node_counts.update(graph.counts[NODE])
        edge_counts.update(graph.counts[EDGE])
        segments.extend(graph.finish(check))
        if graph.records is not None:
            nodes, edges = ([value for _, value in sorted(records.items())] for records in graph.records)
    graph_digest = segment_root_digest(segments, check=check)
    stats = db.execute("SELECT * FROM graph_partition_stats WHERE generation_id=? AND creator_account_id=?",
                       (generation_id, account)).fetchone()
    node_count, edge_count = sum(node_counts.values()), sum(edge_counts.values())
    _require(stats is not None and stats["source_revision"] == projection.source_revision
             and stats["node_count"] == projection.graph.node_count == node_count
             and stats["edge_count"] == projection.graph.edge_count == edge_count
             and stats["graph_digest"] == projection.graph_digest == graph_digest
             and projection.graph.node_counts_by_kind == node_counts and projection.graph.edge_counts_by_relation == edge_counts
             and projection_digest == projection_row["content_digest"] == projection.projection_digest,
             "analysis_generation_digest_invalid")
    values = dict(projection=projection, projection_digest=projection_digest, graph_digest=graph_digest,
                  node_count=node_count, edge_count=edge_count, nodes=nodes, edges=edges)
    verify_generation_values(generation, values)
    return values
