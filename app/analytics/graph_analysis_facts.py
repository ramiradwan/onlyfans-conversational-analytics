"""Typed analysis blocks for selected generations."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from itertools import groupby
import json
from struct import pack, unpack

from app.analytics.cancellation import check_cancelled
from app.analytics.compact_graph import CompactGraph
from app.analytics.graph_constructors import (
    _OrderedAnalysisInput, conversation_records, conversation_timeline, counterpart_node,
    creator_node, message_precedes, message_records, participant_timelines, stable_node_id,
)
from app.analytics.graph_schema import validate_node_properties
from app.analytics.metrics import build_conversation_metrics
from app.analytics.opaque_refs import account_ref, message_ref
from app.analytics.source_snapshot import SourceCatalog, conversation_digest, encoded
from app.canonical.read_models import AccountReadModel
from app.models.analytics import (
    ConversationMetrics, EngagementState, GraphNodeKind, MessageDirection, MessageEnrichment, SentimentLabel,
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


def build_analysis(pipeline, account_id, snapshot, cutoff, cancellation):
    """Capture selected inputs while each checked canonical conversation is open."""

    check = lambda: check_cancelled(cancellation)
    partition = account_ref(account_id)
    graph = CompactGraph(partition)
    graph.add((creator_node(partition),), (), check=check)
    facts, findings, metrics = [], [], []
    catalog = isinstance(snapshot, SourceCatalog)
    for chat in sorted(snapshot.digests if catalog else snapshot.conversations):
        check()
        raw = snapshot.conversation(chat) if catalog else snapshot.conversations[chat]
        content = snapshot.digests[chat] if catalog else conversation_digest(raw)
        conversations = pipeline._canonical_conversations(
            AccountReadModel(view_revision=snapshot.view_revision, conversations={chat: raw}),
            cancellation_check=cancellation,
        )
        for conversation in conversations:
            enriched = pipeline.enrichment.enrich_conversation(account_id, conversation, cancellation_check=cancellation)
            counts = build_conversation_metrics(account_id, conversation, enriched)
            rows = []
            for position, (message, result) in enumerate(zip(conversation.messages, enriched, strict=True)):
                check()
                if message_ref(account_id, chat, message.message_id) != result.message_ref:
                    raise ValueError("analysis_message_mismatch")
                digest = sha256(encoded(message.model_dump(mode="json")).encode()).digest()
                rows.append((_OrderedAnalysisInput(result, len(message.text), position), digest))
            facts.append(AnalysisConversation(counts, binary(content), timestamp(cutoff), tuple(rows)))
            findings.extend(enriched)
            metrics.append(counts)
            for nodes, edges in pipeline.graph_projector.batches(
                account_id, snapshot.view_revision, conversations, enriched, [counts], cancellation_check=cancellation,
            ):
                graph.add(nodes, edges, check=check)
    for participant, group in participant_timelines(metrics):
        graph.add((), conversation_timeline(partition, participant, group), check=check)
    return tuple(facts), findings, metrics, graph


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


def expanded_message(account, metrics, item, previous):
    header_id = stable_node_id(account, GraphNodeKind.CONVERSATION, metrics.conversation_ref)
    creator_id = stable_node_id(account, GraphNodeKind.PARTICIPANT, account)
    counterpart_id = stable_node_id(account, GraphNodeKind.PARTICIPANT, metrics.participant_ref)
    nodes, edges = message_records(account, item, header_id, creator_id, counterpart_id)
    if previous is not None:
        edges.append(message_precedes(account, previous, (nodes[0].node_id, nodes[0].occurred_at), item.position - 1))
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
        nodes, edges = expanded_message(account, metrics, item, previous)
        previous = (nodes[0].node_id, nodes[0].occurred_at)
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


def header_records(metrics):
    account = metrics.account_ref
    creator = creator_node(account)
    counterpart = counterpart_node(account, metrics.participant_ref)
    conversation, edges = conversation_records(account, metrics, creator.node_id, counterpart.node_id)
    return [creator, counterpart, conversation], edges
