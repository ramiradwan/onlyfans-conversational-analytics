"""Typed analysis facts for selected publications."""

from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from itertools import groupby
import json
from struct import pack, unpack
from types import SimpleNamespace
from typing import get_args

from app.analytics.cancellation import check_cancelled
from app.analytics.enrichment_inputs import analyze_messages
from app.analytics.graph_digest import _json
from app.analytics.graph_constructors import (
    NodeRoute, _OrderedAnalysisInput, conversation_records, conversation_timeline, counterpart_node,
    creator_node, message_precedes, message_records, participant_timelines, stable_node_id,
)
from app.analytics.graph_schema import validate_edge_properties, validate_node_properties
from app.analytics.graph_store import GraphReferentialIntegrityError
from app.analytics.metrics import build_conversation_metrics
from app.analytics.opaque_refs import account_ref, conversation_ref, message_ref, participant_ref
from app.analytics.source_snapshot import SourceCatalog, conversation_digest, encoded
from app.canonical.read_models import AccountReadModel
from app.models.analytics import (
    AnalyticsProjection, ConversationMetrics, EngagementState, EntityType, GraphNodeKind, GraphProjectionSummary,
    MessageDirection, MessageEnrichment, SentimentLabel, TopicMention,
)


BLOCK_MESSAGES = 256
BLOCK_BYTES = 1 << 20
ANALYSIS_HASH_RECORD_LIMIT = 2_097_152
MIN_APPEND_PREFIX = 1024
LABELS = tuple(item.value for item in SentimentLabel)
STATES = tuple(item.value for item in EngagementState)
DIRECTIONS = (MessageDirection.INBOUND, MessageDirection.OUTBOUND)
TOPIC, ENTITY = 0, 1
NODE, EDGE = 0, 1
MESSAGE_FIELDS = (
    "message_ref", "source_ordinal", "sent_at", "direction", "character_count",
    "sentiment_label", "sentiment_score", "sentiment_confidence", "sentiment_evidence_count",
    "engagement_state", "engagement_confidence", "engagement_signal_count", "input_digest",
)
TOPIC_TAXONOMY = frozenset(get_args(TopicMention.model_fields['taxonomy_id'].annotation))


class FactEnrichment(SimpleNamespace):
    """Values used for hashing and metrics before a public message is requested."""

    def model_dump(self, *, mode):
        def dump(value):
            return vars(value) if isinstance(value, SimpleNamespace) else value.model_dump(mode=mode)

        document = vars(self).copy()
        if mode == 'json':
            document['sent_at'] = self.sent_at.isoformat().replace('+00:00', 'Z')
        document['sentiment'] = dump(self.sentiment)
        document['engagement'] = dump(self.engagement)
        document['topic_entities'] = dump(self.topic_entities) | {
            'topics': [dump(topic) for topic in self.topic_entities.topics],
            'entities': [dump(entity) for entity in self.topic_entities.entities],
        }
        return document


def binary(reference):
    return bytes.fromhex(reference.split(":", 1)[1])


def opaque(prefix, payload):
    return prefix + ":" + payload.hex()


def prefix(reference):
    return binary(reference)[:8]


def timestamp(value):
    if value is not None:
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return None


def instant(value):
    if value is None:
        return None
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or timestamp(result) != value:
        raise ValueError("analysis_timestamp_invalid")
    return result


@dataclass(frozen=True, slots=True)
class AnalysisConversation:
    metrics: ConversationMetrics
    input_digest: bytes
    cutoff: str
    rows: tuple[tuple[_OrderedAnalysisInput, bytes], ...]
    questions: tuple | None = None
    chat: str = ""
    sources: tuple = ()
    response_ticks: int = 0


@dataclass(frozen=True, slots=True)
class AnalysisGraph:
    account_ref: str
    counts: tuple[Counter, Counter]
    segments: tuple

    def summary(self, revision):
        return GraphProjectionSummary(account_ref=self.account_ref, source_revision=revision,
            node_count=sum(self.counts[NODE].values()), edge_count=sum(self.counts[EDGE].values()),
            node_counts_by_kind=dict(self.counts[NODE]), edge_counts_by_relation=dict(self.counts[EDGE]))


@dataclass(frozen=True, slots=True)
class AnalysisArtifact:
    projection: AnalyticsProjection
    graph: AnalysisGraph
    facts: tuple[AnalysisConversation, ...]
    changes: object

    def projection_digest(self, *, check):
        from app.analytics.projection_encoding import enrichment_digest_components, projection_digest_from_components

        if self.changes.components is not None:
            return projection_digest_from_components(self.projection, self.changes.components, check=check)
        enrichments = (item.enrichment for fact in self.facts for item, _ in fact.rows)
        components = enrichment_digest_components(enrichments, check=check)
        return projection_digest_from_components(self.projection, components, check=check)


class HashBudgetExceeded(ValueError):
    pass


class GraphHashes:
    def __init__(self, *, materialize=False, start=0, stop=256, limit=None):
        self.buckets = (defaultdict(dict), defaultdict(dict))
        self.counts = (Counter(), Counter())
        self.records = ({}, {}) if materialize else None
        self.start, self.stop, self.limit = start, stop, limit
        self.size = 0

    def add(self, nodes, edges, endpoints=None):
        if endpoints is not None:
            endpoints = {node.node_id for node in nodes} | endpoints
            if any(edge.source_id not in endpoints or edge.target_id not in endpoints for edge in edges):
                raise GraphReferentialIntegrityError("analysis_graph_endpoint_absent")
        for family, records in ((NODE, nodes), (EDGE, edges)):
            for record in records:
                identity, category = ((record.node_id, record.kind) if family == NODE
                                      else (record.edge_id, record.relation))
                key = binary(identity)
                if self.start <= key[0] < self.stop:
                    self._add_hash(family, key, category.value, record.model_dump(mode="json"))
                    if self.records is not None:
                        self.records[family][identity] = record

    def _add_hash(self, family, key, category, payload):
        if not self.start <= key[0] < self.stop:
            return
        digest = sha256(_json(payload).encode()).digest()
        bucket = self.buckets[family][key[0]]
        if key in bucket:
            if bucket[key] != digest:
                raise ValueError("analysis_graph_identity_collision")
            return
        self.size += 1
        if self.limit is not None and self.size > self.limit:
            raise HashBudgetExceeded("analysis_graph_hash_budget_exceeded")
        bucket[key] = digest
        self.counts[family][category] += 1

    @staticmethod
    def _record_time(time):
        return time.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if time else None

    def emit_node(self, *, node_id, account_ref, kind, occurred_at=None, properties):
        self._add_hash(NODE, binary(node_id), kind.value, dict(
            node_id=node_id, account_ref=account_ref, kind=kind.value,
            occurred_at=self._record_time(occurred_at), properties=validate_node_properties(kind.value, properties)))
        return NodeRoute(node_id)

    def emit_edge(self, *, edge_id, account_ref, relation, source_id, target_id, occurred_at, sequence, properties):
        self._add_hash(EDGE, binary(edge_id), relation.value, dict(
            edge_id=edge_id, account_ref=account_ref, relation=relation.value, source_id=source_id, target_id=target_id,
            occurred_at=self._record_time(occurred_at), sequence=sequence,
            properties=validate_edge_properties(relation.value, properties)))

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
        return tuple(segments)


def build_analysis(pipeline, account_id, snapshot, cutoff, cancellation, reuse):
    """Capture selected inputs while each checked canonical conversation is open."""
    from app.analytics.enrichment import EnrichmentStage

    check = lambda: check_cancelled(cancellation)
    pipeline.enrichment.validate_configuration()
    partition = account_ref(account_id)
    facts, findings, metrics = [], [], []
    catalog = isinstance(snapshot, SourceCatalog)
    opener = getattr(pipeline.projections, "open_analysis_predecessor", None)
    reusable = type(pipeline.enrichment) is EnrichmentStage
    if reusable and reuse and callable(opener):
        predecessor = opener(account_id, pipeline.reusable_analysis_outputs, check)
    else:
        predecessor = nullcontext()
    from app.analytics.graph_analysis_versions import Changes
    plan = Changes(timestamp(cutoff))
    with predecessor as binding:
        load_previous, reuse_outputs = binding or (None, (False,) * 3)
        points = None

        def derive(chat, previous):
            if points is not None and previous is not None:
                from app.analytics.graph_analysis_inputs import update_conversation
                updated = update_conversation(pipeline, account_id, snapshot, previous, points,
                                              cutoff, cancellation, check)
                if updated is not NotImplemented:
                    return updated
            if (catalog and previous is not None and all(reuse_outputs)
                    and previous.input_digest == binary(snapshot.digests[chat])
                    and previous.metrics.started_at > cutoff >= instant(previous.cutoff)):
                fact = replace(previous, cutoff=timestamp(cutoff))
            else:
                fact = (_append_analysis(pipeline, account_id, snapshot, chat, cutoff, cancellation, previous,
                                         reuse_outputs) if catalog else None)
                if fact is None:
                    raw = snapshot.conversation(chat) if catalog else snapshot.conversations[chat]
                    conversations = pipeline._canonical_conversations(
                        AccountReadModel(view_revision=snapshot.view_revision, conversations={chat: raw}),
                        cancellation_check=cancellation,
                    )
                    if not conversations:
                        return None
                    conversation = conversations[0]
                    content = (snapshot.digests[chat] if catalog
                               else conversation_digest(conversation.model_dump(mode="json")))
                    fact = analyze_conversation(pipeline, account_id, conversation, content, cutoff, cancellation,
                                                previous, reuse_outputs)
            if catalog and snapshot.question_db is not None:
                from app.analytics.query_facts import capture_questions
                fact = replace(fact, questions=capture_questions(
                    snapshot.question_db, account_id, chat, fact, check))
            return replace(fact, chat=chat)

        if load_previous:
            plan.parent = load_previous.generation
            if (catalog and all(reuse_outputs) and getattr(load_previous, "proof", None)
                    and cutoff >= instant(load_previous.retention_cutoff)):
                from app.analytics.graph_analysis_delta import changed_scopes
                from app.analytics.graph_analysis_reuse import build_from_parent

                scopes = changed_scopes(account_id, snapshot, load_previous.publication)
                if scopes is not None:
                    from app.analytics.graph_analysis_inputs import point_changes
                    points = point_changes(snapshot, account_id, load_previous.publication, check)
                if points is not None:
                    plan.continuous = True
                    plan.payloads = {}
                    try:
                        from app.analytics.graph_analysis_inputs import point_edit

                        def local(name, old):
                            return point_edit(pipeline, account_id, snapshot, name, old, points, cutoff,
                                              cancellation, check, load_previous.proof)
                        return build_from_parent(account_id, snapshot, load_previous, plan, scopes, derive, check, local)
                    except HashBudgetExceeded:
                        points = None
                        plan = Changes(timestamp(cutoff), parent=load_previous.generation)
        missing = dict(load_previous.metrics) if load_previous else {}
        for chat in sorted(snapshot.digests if catalog else snapshot.conversations):
            check()
            previous = load_previous(conversation_ref(account_id, chat)) if load_previous is not None else None
            if previous:
                missing.pop(previous.metrics.conversation_ref)
            fact = derive(chat, previous)
            if fact is None:
                if previous:
                    plan.visit(previous, None)
                continue
            plan.visit(previous, fact, reuse=all(reuse_outputs))
            facts.append(fact)
            findings.extend(item.enrichment for item, _ in fact.rows)
            metrics.append(fact.metrics)
        for ref in missing:
            check()
            previous = load_previous(ref)
            plan.visit(previous, None)
        plan.participants(partition, load_previous.metrics.values() if load_previous else (), metrics)
    return tuple(facts), findings, metrics, _bounded_candidate_graph(partition, facts, metrics, check), plan


def _append_analysis(pipeline, account, snapshot, chat, cutoff, cancellation, previous, reuse_outputs):
    if (previous is None or len(previous.rows) < MIN_APPEND_PREFIX or not all(reuse_outputs)
            or not previous.metrics.started_at > cutoff >= instant(previous.cutoff)
            or any(policy.preceding_messages or policy.following_messages for policy in pipeline.enrichment._input_policies)):
        return None
    count = len(previous.rows)
    raw = snapshot.appended_tail(chat, count, opaque('sha256', previous.input_digest))
    if raw is None:
        return None
    conversations = pipeline._canonical_conversations(
        AccountReadModel(view_revision=snapshot.view_revision, conversations={chat: raw}),
        cancellation_check=cancellation, first_ordinal=count,
    )
    if not conversations:
        return None
    conversation = conversations[0]
    if (conversation.messages[0].sent_at < previous.metrics.ended_at
            or participant_ref(account, conversation.platform_user_id) != previous.metrics.participant_ref):
        return None
    content = snapshot.digests[chat]
    tail = analyze_conversation(pipeline, account, conversation, content, cutoff, cancellation, None, ())
    item, digest = tail.rows[0]
    rows = previous.rows + ((replace(item, position=count), digest),)
    metrics = build_conversation_metrics(account, conversation, [item.enrichment for item, _ in rows])
    return replace(tail, metrics=metrics, rows=rows, sources=previous.sources + tail.sources)


def _bounded_candidate_graph(partition, facts, metrics, check):
    ranges = [(0, 256)]
    counts = (Counter(), Counter())
    segments = []
    while ranges:
        start, stop = ranges.pop()
        graph = GraphHashes(start=start, stop=stop, limit=ANALYSIS_HASH_RECORD_LIMIT)
        try:
            creator_node(partition, emit_node=graph.emit_node)
            for fact in facts:
                hash_conversation(graph, fact.metrics, fact.rows, check)
            for participant, group in participant_timelines(metrics):
                for _ in conversation_timeline(partition, participant, group, emit_edge=graph.emit_edge):
                    check()
        except HashBudgetExceeded:
            if stop - start == 1:
                raise
            midpoint = (start + stop) // 2
            ranges.extend(((midpoint, stop), (start, midpoint)))
            continue
        for total, current in zip(counts, graph.counts, strict=True):
            total.update(current)
        segments.extend(graph.finish(check))
    return AnalysisGraph(partition, counts, tuple(segments))


def analyze_conversation(pipeline, account, conversation, content, cutoff, cancellation, previous, reuse_outputs):
    chat = conversation.conversation_id
    participant = participant_ref(account, conversation.platform_user_id)
    account_key, chat_key = account_ref(account), conversation_ref(account, chat)
    ordered = sorted(conversation.messages, key=lambda message: (message.sent_at, message.source_ordinal))
    previous_rows = (previous.rows if previous is not None and previous.metrics.participant_ref == participant else ())
    prior = {item.enrichment.message_ref: position for position, (item, _) in enumerate(previous_rows)}
    inputs, matched = [], []
    for message in ordered:
        check_cancelled(cancellation)
        reference = message_ref(account, chat, message.message_id)
        document = message.model_dump(mode='json')
        document.pop('source_ordinal')
        digest = sha256(encoded(document).encode()).digest()
        inputs.append((reference, digest, len(message.text)))
        position = prior.get(reference)
        if position is not None:
            item, old_digest = previous_rows[position]
            position = position if digest == old_digest else None
        matched.append(position)

    stage = pipeline.enrichment

    def reuse_at(index):
        position = matched[index]
        if position is None:
            return (None,) * 3
        old = previous_rows[position][0].enrichment
        outputs = (old.sentiment, old.topic_entities, old.engagement)
        return tuple(value if reuse and _same_context(matched, index, position, len(previous_rows), policy) else None
                     for value, reuse, policy in zip(outputs, reuse_outputs, stage._input_policies, strict=True))

    analyzed = analyze_messages(account, conversation, ordered,
        (stage.sentiment, stage.topics_entities, stage.engagement), stage._descriptors, cancellation,
        reuse=reuse_at if previous_rows else None)
    rows = []
    verified_prefix = 0
    for position, ((message, outputs), (reference, digest, length)) in enumerate(zip(analyzed, inputs, strict=True)):
        sentiment, topics, engagement = outputs
        if position == verified_prefix and matched[position] == position:
            old_item, old_digest = previous_rows[position]
            old = old_item.enrichment
            if (digest == old_digest and length == old_item.character_count
                    and sentiment is old.sentiment and topics is old.topic_entities and engagement is old.engagement):
                rows.append(previous_rows[position])
                verified_prefix += 1
                continue
        result = FactEnrichment(account_ref=account_key, conversation_ref=chat_key, participant_ref=participant,
            message_ref=reference, sent_at=message.sent_at,
            direction=message.direction, sentiment=sentiment, topic_entities=topics, engagement=engagement)
        rows.append((_OrderedAnalysisInput(result, length, position), digest))
    metrics = build_conversation_metrics(account, conversation, [item.enrichment for item, _ in rows])
    return AnalysisConversation(metrics, binary(content), timestamp(cutoff), tuple(rows), chat=chat,
        sources=tuple((0, 0, m.message_id, None) for m in ordered))


def _same_context(matched, index, position, previous_count, policy):
    before, after = policy.preceding_messages, policy.following_messages
    if not before and not after:
        return True
    if (min(index, before) != min(position, before)
            or min(len(matched) - index - 1, after) != min(previous_count - position - 1, after)):
        return False
    return all(matched[neighbor] == position + neighbor - index
               for neighbor in range(max(0, index - before), min(len(matched), index + after + 1)))


def hash_conversation(graph, metrics, rows, check):
    account = metrics.account_ref
    header, _ = header_records(metrics, emit_node=graph.emit_node, emit_edge=graph.emit_edge)
    creator, counterpart, conversation = header
    previous = None
    for item, _ in rows:
        check()
        nodes, _ = message_records(
            account, item, conversation.node_id, creator.node_id, counterpart.node_id,
            emit_node=graph.emit_node, emit_edge=graph.emit_edge,
        )
        current = (nodes[0].node_id, item.enrichment.sent_at)
        if previous is not None:
            message_precedes(account, previous, current, emit_edge=graph.emit_edge)
        previous = current


def encode_fact(item, input_digest):
    enrichment = item.enrichment
    sentiment, engagement = enrichment.sentiment, enrichment.engagement
    row = (
        binary(enrichment.message_ref), item.position, timestamp(enrichment.sent_at),
        DIRECTIONS.index(enrichment.direction), item.character_count, LABELS.index(sentiment.label),
        pack(">d", sentiment.score), pack(">d", sentiment.confidence), sentiment.evidence_count,
        STATES.index(engagement.state), pack(">d", engagement.confidence), engagement.signal_count, input_digest,
    )
    mentions = tuple(
        (TOPIC, ordinal, binary(topic.topic_ref), topic.taxonomy_id, topic.label,
         pack(">d", topic.confidence), topic.evidence_count)
        for ordinal, topic in enumerate(enrichment.topic_entities.topics)
    ) + tuple(
        (ENTITY, ordinal, binary(entity.entity_ref), entity.entity_type.value, None,
         pack(">d", entity.confidence), None)
        for ordinal, entity in enumerate(enrichment.topic_entities.entities)
    )
    return row, mentions


def fact_payload(row, mentions):
    return json.dumps((row, mentions), separators=(",", ":"), ensure_ascii=False, default=bytes.hex).encode()


def block_hasher(metrics, config):
    return sha256(b"analysis-block.v1\0" + binary(metrics.account_ref) + binary(metrics.conversation_ref)
                  + binary(metrics.participant_ref) + binary(config))


def selection_hasher(generation, account):
    return sha256(b"analysis-selection.v1\0" + generation.encode("ascii") + binary(account))


def selected_block_payload(row):
    fields = ("conversation_ref", "conversation_ordinal", "participant_ref", "input_digest",
              "retention_cutoff", "block_ordinal", "first_sequence")
    extra = row["question_facts"] if "question_facts" in row.keys() else None
    return fact_payload(tuple(row[name] for name in fields), (row["digest"],)) + (extra or "").encode()


def message_identity(account, row):
    return (stable_node_id(account, GraphNodeKind.MESSAGE, opaque("m1", row[0])), instant(row[2]))


def expanded_message(account, metrics, item, previous, *, routes_only=False):
    header_id = stable_node_id(account, GraphNodeKind.CONVERSATION, metrics.conversation_ref)
    creator_id = stable_node_id(account, GraphNodeKind.PARTICIPANT, account)
    counterpart_id = stable_node_id(account, GraphNodeKind.PARTICIPANT, metrics.participant_ref)
    nodes, edges = message_records(account, item, header_id, creator_id, counterpart_id, routes_only=routes_only)
    if previous is not None:
        edges.append(message_precedes(account, previous, (nodes[0].node_id, item.enrichment.sent_at),
                                      item.position - 1 if getattr(item.enrichment, "source_ordinal", None) is not None else None,
                                      routes_only=routes_only))
    return nodes, edges


def lookup_entries(nodes, edges):
    for family, records in ((NODE, nodes[:3]), (EDGE, edges)):
        seen = set()
        for selector, record in enumerate(records):
            reference = record.node_id if family == NODE else record.edge_id
            if reference not in seen:
                seen.add(reference)
                yield family, selector, prefix(reference)


def write_analysis(writer, conversations, config, check, changes, *, stats):
    from app.analytics.graph_analysis_versions import write_versions
    write_versions(writer, conversations, changes, check, stats)


def descriptor_values(analyzers):
    return tuple({
        "analyzer_name": analyzer["analyzer_name"], "analyzer_revision": analyzer["revision"],
        "analyzer_config_digest": analyzer["config_digest"], "analysis_mode": analyzer["mode"],
        "calibration_status": analyzer["calibration_status"],
    } for analyzer in analyzers)


def checked_mentions(db, block_id, account, slot=None):
    clause = "" if slot is None else "AND m.slot=?"
    parameters = (block_id,) if slot is None else (block_id, slot)
    rows = db.execute(
        f"""SELECT m.slot,m.kind,m.occurrence,c.reference,c.taxonomy_or_type,c.label,
                   m.confidence,m.evidence_count,c.creator_account_id,c.kind,c.node_prefix
            FROM analysis_mentions AS m LEFT JOIN analysis_concepts AS c USING(concept_id)
            WHERE m.block_id=? {clause} ORDER BY m.slot,m.kind,m.occurrence""", parameters,
    )
    for key, group in groupby(rows, key=lambda row: row[0]):
        yield key, checked_mention_rows((tuple(row)[1:] for row in group), account)


def checked_mention_rows(rows, account):
    total = 0
    ordinal = [0, 0]
    mentions = []
    for row in rows:
        total += 1
        if total > BLOCK_BYTES // 64:
            raise ValueError("analysis_mention_budget_exceeded")
        kind, index, ref, taxonomy, label, confidence, evidence, owner, concept_kind, node_prefix = row
        if owner != account or concept_kind != kind or index != ordinal[kind]:
            raise ValueError("analysis_mention_binding_invalid")
        topic = kind == TOPIC
        identity = stable_node_id(account, GraphNodeKind.TOPIC if topic else GraphNodeKind.ENTITY,
                                  opaque("t1" if topic else "x1", ref))
        if topic:
            validate_node_properties("topic", {"taxonomy_id": taxonomy, "label": label})
        else:
            validate_node_properties("entity", {"entity_type": taxonomy, "entity_ref": opaque("x1", ref)})
        if node_prefix != prefix(identity):
            raise ValueError("analysis_concept_lookup_invalid")
        mentions.append((kind, index, ref, taxonomy, label, confidence, evidence))
        ordinal[kind] += 1
    return tuple(mentions)


def _checked_number(raw, minimum=0.0):
    value = unpack('>d', raw)[0]
    if not minimum <= value <= 1.0:
        raise ValueError('analysis_numeric_fact_invalid')
    return value


def fact_values(metrics, descriptors, row, mentions, position):
    (reference, ordinal, sent_at, direction, length, label, score, sentiment_confidence, evidence,
     state, engagement_confidence, signals, _) = row
    if (ordinal is not None and ordinal < 0) or min(evidence, signals, length) < 0 or not (
        0 <= direction < len(DIRECTIONS) and 0 <= label < len(LABELS) and 0 <= state < len(STATES)
    ):
        raise ValueError('analysis_message_fact_invalid')
    sentiment, topics, engagement = descriptors
    topic_values, entity_values = [], []
    for kind, _, ref, taxonomy, name, confidence, count in mentions:
        value = _checked_number(confidence)
        if kind == TOPIC:
            if taxonomy not in TOPIC_TAXONOMY or not name:
                raise ValueError('analysis_topic_fact_invalid')
            topic_values.append(SimpleNamespace(topic_ref=opaque("t1", ref), taxonomy_id=taxonomy, label=name,
                                                confidence=value, evidence_count=count))
        else:
            entity_values.append(SimpleNamespace(entity_ref=opaque("x1", ref), entity_type=EntityType(taxonomy),
                                                 confidence=value))
    result = FactEnrichment(
        account_ref=metrics.account_ref, conversation_ref=metrics.conversation_ref,
        participant_ref=metrics.participant_ref, message_ref=opaque("m1", reference),
        **({"source_ordinal": ordinal} if ordinal is not None else {}),
        sent_at=instant(sent_at), direction=DIRECTIONS[direction],
        sentiment=SimpleNamespace(**sentiment, label=SentimentLabel(LABELS[label]), score=_checked_number(score, -1),
                                  confidence=_checked_number(sentiment_confidence), evidence_count=evidence),
        engagement=SimpleNamespace(**engagement, state=EngagementState(STATES[state]),
                                   confidence=_checked_number(engagement_confidence), signal_count=signals),
        topic_entities=SimpleNamespace(**topics, topics=topic_values, entities=entity_values),
    )
    return _OrderedAnalysisInput(result, length, position)


def decode_fact(metrics, descriptors, row, mentions, position):
    item = fact_values(metrics, descriptors, row, mentions, position)
    return replace(item, enrichment=MessageEnrichment.model_validate(item.enrichment.model_dump(mode='python')))


def decode_message_row(row, ordinal=None):
    if "skipped" in row.keys():
        return (row["message_ref"], ordinal, *(row[name] for name in MESSAGE_FIELDS[2:]))
    return tuple(row[name] for name in MESSAGE_FIELDS)


def header_records(metrics, *, emit_node=None, emit_edge=None):
    account = metrics.account_ref
    creator = creator_node(account, emit_node=emit_node)
    counterpart = counterpart_node(account, metrics.participant_ref, emit_node=emit_node)
    conversation, edges = conversation_records(
        account, metrics, creator.node_id, counterpart.node_id, emit_node=emit_node, emit_edge=emit_edge,
    )
    return [creator, counterpart, conversation], edges


def read_verified_conversation(db, generation, metrics, descriptors, check, *, materialize=True, proof=None):
    """Materialize one conversation inside its already verified read snapshot."""
    from app.analytics.graph_analysis_versions import read_conversation
    return read_conversation(db, generation, metrics, descriptors, check, materialize=materialize, proof=proof)
