"""Typed analysis blocks for selected generations."""

from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from itertools import groupby
import json
from struct import pack, unpack

from app.analytics.cancellation import check_cancelled
from app.analytics.compact_graph import _json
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
    ConversationMetrics, EngagementState, GraphNodeKind, GraphProjectionSummary, MessageDirection,
    MessageEnrichment, SentimentLabel,
)


BLOCK_MESSAGES = 256
BLOCK_BYTES = 1 << 20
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


@dataclass(frozen=True, slots=True)
class AnalysisGraph:
    account_ref: str
    counts: tuple[Counter, Counter]
    segments: tuple

    def summary(self, revision):
        return GraphProjectionSummary(account_ref=self.account_ref, source_revision=revision,
            node_count=sum(self.counts[NODE].values()), edge_count=sum(self.counts[EDGE].values()),
            node_counts_by_kind=dict(self.counts[NODE]), edge_counts_by_relation=dict(self.counts[EDGE]))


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
    partition = account_ref(account_id)
    graph = GraphHashes()
    creator_node(partition, emit_node=graph.emit_node)
    facts, findings, metrics = [], [], []
    catalog = isinstance(snapshot, SourceCatalog)
    opener = getattr(pipeline.projections, "open_analysis_predecessor", None)
    reusable = (type(pipeline.enrichment) is EnrichmentStage
                and all(policy is not None for policy in pipeline.enrichment._input_policies))
    if reusable and reuse and pipeline.reuse_enrichment and pipeline.reuse_conversations and callable(opener):
        predecessor = opener(account_id, pipeline.pipeline_revision, pipeline.pipeline_config_digest, check)
    else:
        predecessor = nullcontext()
    message_local = reusable and all(
        not policy.preceding_messages and not policy.following_messages for policy in pipeline.enrichment._input_policies
    )
    with predecessor as load_previous:
        for chat in sorted(snapshot.digests if catalog else snapshot.conversations):
            check()
            previous = load_previous(conversation_ref(account_id, chat)) if load_previous is not None else None
            if (catalog and previous is not None and previous.input_digest == binary(snapshot.digests[chat])
                    and previous.metrics.started_at > cutoff >= instant(previous.cutoff)):
                fact = replace(previous, cutoff=timestamp(cutoff))
            else:
                raw = snapshot.conversation(chat) if catalog else snapshot.conversations[chat]
                content = snapshot.digests[chat] if catalog else conversation_digest(raw)
                conversations = pipeline._canonical_conversations(
                    AccountReadModel(view_revision=snapshot.view_revision, conversations={chat: raw}),
                    cancellation_check=cancellation,
                )
                if not conversations:
                    continue
                fact = analyze_conversation(pipeline, account_id, conversations[0], content, cutoff, cancellation,
                                            previous if message_local else None)
            facts.append(fact)
            findings.extend(item.enrichment for item, _ in fact.rows)
            metrics.append(fact.metrics)
            hash_conversation(graph, fact.metrics, fact.rows, check)
    for participant, group in participant_timelines(metrics):
        for _ in conversation_timeline(partition, participant, group, emit_edge=graph.emit_edge):
            check()
    return tuple(facts), findings, metrics, AnalysisGraph(partition, graph.counts, graph.finish(check))


def analyze_conversation(pipeline, account, conversation, content, cutoff, cancellation, previous):
    chat = conversation.conversation_id
    inputs, missing, results = [], [], {}
    prior = {}
    if previous is not None and previous.metrics.participant_ref == participant_ref(account, conversation.platform_user_id):
        prior = {item.enrichment.message_ref: (item.enrichment, digest) for item, digest in previous.rows}
    for message in conversation.messages:
        check_cancelled(cancellation)
        reference = message_ref(account, chat, message.message_id)
        digest = sha256(encoded(message.model_dump(mode="json")).encode()).digest()
        inputs.append((reference, digest, len(message.text)))
        old = prior.get(reference)
        if old is not None and old[1] == digest:
            results[reference] = old[0]
        else:
            missing.append(message)
    if missing:
        added = pipeline.enrichment.enrich_conversation(account, conversation.model_copy(update={"messages": missing}),
                                                      cancellation_check=cancellation)
        results.update((item.message_ref, item) for item in added)
    rows = tuple((_OrderedAnalysisInput(results[reference], length, position), digest)
                 for position, (reference, digest, length) in enumerate(inputs))
    metrics = build_conversation_metrics(account, conversation, [item.enrichment for item, _ in rows])
    return AnalysisConversation(metrics, binary(content), timestamp(cutoff), rows)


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
            message_precedes(account, previous, current, item.position - 1, emit_edge=graph.emit_edge)
        previous = current


def encode_fact(item, input_digest):
    enrichment = item.enrichment
    sentiment, engagement = enrichment.sentiment, enrichment.engagement
    row = (
        binary(enrichment.message_ref), enrichment.source_ordinal, timestamp(enrichment.sent_at),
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
    return fact_payload(tuple(row[name] for name in fields), (row["digest"],))


def message_identity(account, row):
    return (stable_node_id(account, GraphNodeKind.MESSAGE, opaque("m1", row[0])), instant(row[2]))


def expanded_message(account, metrics, item, previous, *, routes_only=False):
    header_id = stable_node_id(account, GraphNodeKind.CONVERSATION, metrics.conversation_ref)
    creator_id = stable_node_id(account, GraphNodeKind.PARTICIPANT, account)
    counterpart_id = stable_node_id(account, GraphNodeKind.PARTICIPANT, metrics.participant_ref)
    nodes, edges = message_records(account, item, header_id, creator_id, counterpart_id, routes_only=routes_only)
    if previous is not None:
        edges.append(message_precedes(account, previous, (nodes[0].node_id, item.enrichment.sent_at),
                                      item.position - 1, routes_only=routes_only))
    return nodes, edges


def lookup_entries(nodes, edges):
    for family, records in ((NODE, nodes[:3]), (EDGE, edges)):
        seen = set()
        for selector, record in enumerate(records):
            reference = record.node_id if family == NODE else record.edge_id
            if reference not in seen:
                seen.add(reference)
                yield family, selector, prefix(reference)


def _blocks(conversation, check):
    block, size = [], 0
    for item, input_digest in conversation.rows:
        check()
        row, mentions = encode_fact(item, input_digest)
        payload = fact_payload(row, mentions)
        if len(payload) > BLOCK_BYTES:
            raise ValueError("analysis_message_exceeds_block_budget")
        if len(block) == BLOCK_MESSAGES or size + len(payload) > BLOCK_BYTES:
            yield block
            block, size = [], 0
        block.append((item, row, mentions, payload))
        size += len(payload)
    yield block


def write_analysis(writer, conversations, config, check):
    account, generation = writer.partition_key, writer.generation_id
    selection = selection_hasher(generation, account)
    for ordinal, conversation in enumerate(conversations):
        metrics = conversation.metrics
        if metrics.account_ref != account:
            raise ValueError("analysis_account_mismatch")
        cref = binary(metrics.conversation_ref)
        participant = binary(metrics.participant_ref)
        for block_ordinal, block in enumerate(_blocks(conversation, check)):
            check()
            digest = block_hasher(metrics, config)
            for _, _, _, payload in block:
                digest.update(payload)
            identity = digest.digest()
            first_sequence = block[0][0].position if block else 0
            selection.update(fact_payload(
                (cref, ordinal, participant, conversation.input_digest, conversation.cutoff,
                 block_ordinal, first_sequence), (identity,),
            ))
            with writer._owned_transaction() as db:
                existing = db.execute(
                    "SELECT block_id FROM analysis_blocks WHERE creator_account_id=? AND digest=?",
                    (account, identity),
                ).fetchone()
                if existing is None:
                    block_id = db.execute(
                        """INSERT INTO analysis_blocks(owner_generation,creator_account_id,conversation_ref,
                               digest,schema_version,message_count,mention_count,fact_bytes,first_sent_at,last_sent_at)
                           VALUES (?,?,?,?,1,?,?,?,?,?)""",
                        (generation, account, cref, identity, len(block), sum(len(x[2]) for x in block),
                         sum(len(x[3]) for x in block), block[0][1][2] if block else None,
                         block[-1][1][2] if block else None),
                    ).lastrowid
                    _insert_block(db, block_id, block, generation, account, metrics, check)
                else:
                    block_id = existing[0]
                db.execute(
                    """INSERT INTO generation_analysis_blocks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (generation, account, cref, ordinal, participant,
                     prefix(stable_node_id(account, GraphNodeKind.CONVERSATION, metrics.conversation_ref)),
                     prefix(stable_node_id(account, GraphNodeKind.PARTICIPANT, metrics.participant_ref)),
                     timestamp(metrics.started_at), conversation.input_digest, conversation.cutoff,
                     block_ordinal, first_sequence, block_id),
                )
    with writer._owned_transaction() as db:
        db.execute("UPDATE projection_generations SET analysis_selection_digest=? WHERE generation_id=?",
                   (selection.digest(), generation))


def _insert_block(db, block_id, block, generation, account, metrics, check):
    previous = None
    db.executemany("INSERT INTO analysis_messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   ((block_id, slot, *row) for slot, (_, row, _, _) in enumerate(block)))
    routes = []
    for slot, (item, _, mentions, _) in enumerate(block):
        check()
        for kind, ordinal, ref, taxonomy, label, confidence, evidence in mentions:
            existing = db.execute(
                """SELECT concept_id,taxonomy_or_type,label FROM analysis_concepts
                   WHERE creator_account_id=? AND kind=? AND reference=?""", (account, kind, ref),
            ).fetchone()
            if existing is not None:
                if (existing[1], existing[2]) != (taxonomy, label):
                    raise ValueError("analysis_concept_collision")
                concept = existing[0]
            else:
                identity = stable_node_id(account, GraphNodeKind.TOPIC if kind == TOPIC else GraphNodeKind.ENTITY,
                                          opaque("t1" if kind == TOPIC else "x1", ref))
                concept = db.execute(
                    "INSERT INTO analysis_concepts VALUES (NULL,?,?,?,?,?,?,?)",
                    (generation, account, kind, ref, prefix(identity), taxonomy, label),
                ).lastrowid
            db.execute("INSERT INTO analysis_mentions VALUES (?,?,?,?,?,?,?)",
                       (block_id, slot, kind, ordinal, concept, confidence, evidence))
        nodes, edges = expanded_message(account, metrics, item, previous, routes_only=True)
        previous = (nodes[0].node_id, item.enrichment.sent_at)
        routes.extend((block_id, slot, *route) for route in lookup_entries(nodes, edges))
    db.executemany("INSERT INTO analysis_lookup VALUES (?,?,?,?,?)", routes)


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
    total = 0
    for key, group in groupby(rows, key=lambda row: row[0]):
        ordinal = [0, 0]
        mentions = []
        for row in group:
            total += 1
            if total > BLOCK_BYTES // 64:
                raise ValueError("analysis_mention_budget_exceeded")
            _, kind, index, ref, taxonomy, label, confidence, evidence, owner, concept_kind, node_prefix = row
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
        yield key, tuple(mentions)


def decode_fact(metrics, descriptors, row, mentions, position):
    (reference, ordinal, sent_at, direction, length, label, score, sentiment_confidence, evidence,
     state, engagement_confidence, signals, _) = row
    sentiment, topics, engagement = descriptors
    topic_values, entity_values = [], []
    for kind, _, ref, taxonomy, name, confidence, count in mentions:
        value = unpack(">d", confidence)[0]
        if kind == TOPIC:
            topic_values.append(dict(topic_ref=opaque("t1", ref), taxonomy_id=taxonomy, label=name,
                                     confidence=value, evidence_count=count))
        else:
            entity_values.append(dict(entity_ref=opaque("x1", ref), entity_type=taxonomy, confidence=value))
    result = MessageEnrichment(
        account_ref=metrics.account_ref, conversation_ref=metrics.conversation_ref,
        participant_ref=metrics.participant_ref, message_ref=opaque("m1", reference),
        source_ordinal=ordinal, sent_at=instant(sent_at), direction=DIRECTIONS[direction],
        sentiment=dict(sentiment, label=LABELS[label], score=unpack(">d", score)[0],
                       confidence=unpack(">d", sentiment_confidence)[0], evidence_count=evidence),
        engagement=dict(engagement, state=STATES[state], confidence=unpack(">d", engagement_confidence)[0],
                        signal_count=signals),
        topic_entities=dict(topics, topics=topic_values, entities=entity_values),
    )
    return _OrderedAnalysisInput(result, length, position)


def decode_message_row(row):
    return tuple(row[name] for name in MESSAGE_FIELDS)


def header_records(metrics, *, emit_node=None, emit_edge=None):
    account = metrics.account_ref
    creator = creator_node(account, emit_node=emit_node)
    counterpart = counterpart_node(account, metrics.participant_ref, emit_node=emit_node)
    conversation, edges = conversation_records(
        account, metrics, creator.node_id, counterpart.node_id, emit_node=emit_node, emit_edge=emit_edge,
    )
    return [creator, counterpart, conversation], edges


def read_verified_conversation(db, generation, metrics, descriptors, check):
    """Materialize one conversation inside its already verified read snapshot."""
    blocks = db.execute(
        """SELECT s.*,b.creator_account_id AS block_account,b.conversation_ref AS block_conversation
           FROM generation_analysis_blocks AS s JOIN analysis_blocks AS b USING(block_id)
           WHERE s.generation_id=? AND s.conversation_ref=? ORDER BY s.block_ordinal""",
        (generation, binary(metrics.conversation_ref)),
    )
    rows = []
    binding = None
    for block in blocks:
        if (block["creator_account_id"] != metrics.account_ref or block["block_account"] != metrics.account_ref
                or block["block_conversation"] != block["conversation_ref"]):
            raise ValueError("analysis_block_selection_invalid")
        binding = (block["input_digest"], block["retention_cutoff"])
        mentions = dict(checked_mentions(db, block["block_id"], metrics.account_ref))
        for row in db.execute("SELECT * FROM analysis_messages WHERE block_id=? ORDER BY slot",
                              (block["block_id"],)):
            check()
            item = decode_fact(metrics, descriptors, decode_message_row(row), mentions.get(row["slot"], ()), len(rows))
            rows.append((item, row["input_digest"]))
    if binding is None or len(rows) != metrics.message_count:
        raise ValueError("analysis_conversation_coverage_invalid")
    return AnalysisConversation(metrics, *binding, tuple(rows))
