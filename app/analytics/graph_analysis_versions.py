"""Message and aggregate intervals for a witnessed analytics publication."""

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import timedelta
from hashlib import sha256
from itertools import pairwise
import json

from app.analytics.graph_constructors import participant_timelines, stable_edge_id, stable_node_id
from app.analytics.graph_analysis_facts import (
    binary, expanded_message, fact_payload, fact_values, opaque, prefix,
    selection_hasher, timestamp,
)
from app.analytics.source_snapshot import encoded
from app.models.analytics import ConversationMetrics, GraphNodeKind, GraphRelation, MessageDirection


ORDER = "sent_at,stream_epoch,source_seq,message_id"
# Python's full datetime range spans fewer than 2**59 microseconds.
LEVELS = 10


def ticks(left, right):
    delta = right - left
    return max(0, (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds)


def prefixes(value):
    if not 0 <= value < 1 << (6 * LEVELS):
        raise ValueError("analysis_delay_out_of_range")
    for level in range(LEVELS + 1):
        yield level, value >> (6 * (LEVELS - level))


def middle(db, generation, account, chat, count):
    """Select both middle observations with at most 64 children per level."""
    def select(index):
        parent = 0
        for level in range(1, LEVELS + 1):
            for bucket, n in db.execute("""
                SELECT bucket,samples FROM selected_analysis_ranks
                WHERE generation_id=? AND creator_account_id=? AND conversation_ref=? AND level=?
                AND bucket BETWEEN ? AND ? ORDER BY bucket""",
                (generation, account, chat, level, parent * 64, parent * 64 + 63)):
                if index < n:
                    parent = bucket
                    break
                index -= n
            else:
                raise ValueError("analysis_rank_missing")
        return parent
    return (select((count - 1) // 2), select(count // 2)) if count else None


def metadata(fact):
    metric = fact.metrics
    account = metric.account_ref
    return (binary(metric.conversation_ref), binary(metric.participant_ref),
            prefix(stable_node_id(account, GraphNodeKind.CONVERSATION, metric.conversation_ref)),
            prefix(stable_node_id(account, GraphNodeKind.PARTICIPANT, metric.participant_ref)),
            timestamp(metric.started_at), fact.chat, fact.input_digest, metric.model_dump_json(),
            encoded(fact.questions[0]) if fact.questions else None)


def message_keys(fact):
    bindings = fact.questions[1] if fact.questions else fact.sources
    for (item, digest), (epoch, seq, key, question) in zip(fact.rows, bindings, strict=True):
        # The former signed skip slot is reserved for v1 stores.
        yield item.enrichment.message_ref, (epoch, seq, key, 0, encoded(question) if question else None, digest), item


def _same_outputs(current, previous):
    return (current.sentiment is previous.sentiment
            and current.topic_entities is previous.topic_entities
            and current.engagement is previous.engagement)


def _same_pair(old_left, old, left, item):
    if old_left is None or left is None:
        return old_left is left
    return (old_left.message_ref == left.message_ref
            and old_left.sent_at == left.sent_at and old_left.direction == left.direction
            and old.enrichment.sent_at == item.enrichment.sent_at
            and old.enrichment.direction == item.enrichment.direction)


def adjacency(left, right):
    return (left.message_ref, ticks(left.sent_at, right.sent_at),
            int(left.direction == MessageDirection.INBOUND and right.direction == MessageDirection.OUTBOUND))


def relationship(account, chat, kind, target, previous, elapsed, reply, qualifier):
    node = GraphNodeKind.CONVERSATION if kind else GraphNodeKind.MESSAGE
    edge = stable_edge_id(account, GraphRelation.PRECEDES, stable_node_id(account, node, previous),
                          stable_node_id(account, node, target), qualifier)
    return chat, kind, binary(target), binary(previous), elapsed, reply, prefix(edge)


def timelines(metrics):
    for participant, group in participant_timelines(metrics):
        for left, right in pairwise(sorted(group, key=lambda x: (x.started_at, x.conversation_ref))):
            yield right.conversation_ref, (left.conversation_ref, ticks(left.ended_at, right.started_at), participant)


class _Totals:
    """Apply changes to the previously verified integer contributions."""

    def __init__(self, previous):
        self.counts = Counter()
        self.distributions = {}
        if previous:
            for field in ("message_count", "inbound_message_count", "outbound_message_count",
                          "turn_count", "response_opportunity_count", "responded_count"):
                self.counts[field] = getattr(previous.metrics, field)
        for field in ("sentiment_counts", "topic_counts", "entity_counts", "engagement_counts"):
            self.distributions[field] = Counter(getattr(previous.metrics, field) if previous else ())

    def message(self, item, sign):
        self.counts["message_count"] += sign
        self.counts[item.direction.value + "_message_count"] += sign
        self.distributions["sentiment_counts"][item.sentiment.label.value] += sign
        self.distributions["engagement_counts"][item.engagement.state.value] += sign
        for topic in item.topic_entities.topics:
            self.distributions["topic_counts"][topic.taxonomy_id] += sign
        for entity in item.topic_entities.entities:
            self.distributions["entity_counts"][entity.entity_type.value] += sign

    def turn(self, left, item, sign):
        if left is None or left.direction != item.direction:
            self.counts["turn_count"] += sign
            if item.direction == MessageDirection.INBOUND:
                self.counts["response_opportunity_count"] += sign
            elif left is not None:
                self.counts["responded_count"] += sign

    def apply(self, metric):
        values = {name: dict(sorted((k, n) for k, n in counts.items() if n))
                  for name, counts in self.distributions.items()}
        updated = metric.model_copy(update={**self.counts, **values})
        if updated != metric:
            raise ValueError("analysis_contributions_invalid")
        return updated


@dataclass
class Changes:
    """The candidate holds only replacements and keys to close alongside the full proof."""
    cutoff: str
    parent: str | None = None
    continuous: bool = False
    partial: bool = False
    closes: list = field(default_factory=list)
    messages: list = field(default_factory=list)
    metrics: list = field(default_factory=list)
    minute_edits: set = field(default_factory=set)
    edges: list = field(default_factory=list)
    ranks: Counter = field(default_factory=Counter)
    fingerprint: object = field(default_factory=sha256)
    payloads: dict | None = None
    components: list | None = None
    creator: object | None = None

    def visit(self, old, new, *, reuse=True):
        from app.analytics.graph_analysis_order import minute

        # A move can change two window contributions without changing any aggregate.
        changed_minutes = set()
        metric = (new or old).metrics
        chat = binary(metric.conversation_ref)
        # Match the two complete input proofs before planning local dependencies.
        before = {ref: (key, item) for ref, key, item in message_keys(old)} if old else {}
        total = old.response_ticks if old else 0
        totals = _Totals(old) if new and (not old or old.rows is not new.rows) else None
        if totals:
            if old:
                totals.turn(None, old.rows[0][0].enrichment, -1)
            totals.turn(None, new.rows[0][0].enrichment, 1)
        if new:
            proof = sha256()
            previous = None
            for ref, key, item in message_keys(new):
                proof.update(sha256(fact_payload((binary(ref),), key)).digest())
                seen = before.pop(ref, None)
                if (not reuse or not seen or key != seen[0] or old.metrics.participant_ref != metric.participant_ref
                        or not _same_outputs(item.enrichment, seen[1].enrichment)):
                    if old and reuse:
                        changed_minutes.add(minute(new.rows[item.position]))
                        if seen:
                            changed_minutes.add(minute(old.rows[seen[1].position]))
                    if seen:
                        self.closes.append(("messages", (binary(ref),)))
                    if totals:
                        if seen:
                            totals.message(seen[1].enrichment, -1)
                        totals.message(item.enrichment, 1)
                    self.messages.append((new.metrics, item, key))
                old_item = seen[1] if seen else None
                left = old.rows[old_item.position - 1][0].enrichment if old_item and old_item.position else None
                if not _same_pair(left, old_item, previous, item):
                    if totals and left is not None:
                        totals.turn(left, old_item.enrichment, -1)
                    if totals and previous is not None:
                        totals.turn(previous, item.enrichment, 1)
                    total += self.change_pair(metric.account_ref, chat, ref, left, old_item, previous, item)
                previous = item.enrichment
        for ref, (_, item) in before.items():
            if new and reuse:
                changed_minutes.add(minute(old.rows[item.position]))
            self.closes.append(("messages", (binary(ref),)))
            if totals:
                totals.message(item.enrichment, -1)
            if item.position:
                left = old.rows[item.position - 1][0].enrichment
                if totals:
                    totals.turn(left, item.enrichment, -1)
                total += self.change_pair(metric.account_ref, chat, ref, left, item, None, None)
        if new:
            if totals:
                new = replace(new, metrics=totals.apply(new.metrics))
            header = (*metadata(new), str(total))
            payload = fact_payload(header, (proof.digest(),))
            if self.payloads is None:
                self.fingerprint.update(payload)
            else:
                self.payloads[chat] = payload
        if (old is None or new is None or not reuse or changed_minutes
                or metadata(old) != header[:-1] or old.response_ticks != total):
            if old:
                self.closes.append(("metrics", (chat,)))
            if new:
                from app.analytics.summary_buckets import minute_replacements, prepare
                if old and old.split_minutes and reuse:
                    self.minute_edits.add(chat)
                    summary = minute_replacements(new.rows, changed_minutes)
                else:
                    summary = prepare((item.enrichment for item, _ in new.rows), len(new.rows))
                self.metrics.append((*header, summary))

    def change_pair(self, account, chat, ref, old_left, old, left, item):
        delta = 0
        if old_left is not None:
            self.closes.append(("relationships", (0, binary(ref))))
            _, elapsed, reply = adjacency(old_left, old.enrichment)
            if reply:
                self.ranks[chat, elapsed] -= 1
                delta -= elapsed
        if left is not None:
            current = adjacency(left, item.enrichment)
            self.edges.append(relationship(account, chat, 0, ref, *current, "message"))
            if current[2]:
                self.ranks[chat, current[1]] += 1
                delta += current[1]
        return delta

    def participants(self, account, old, new):
        prior = dict(timelines(old))
        for ref, values in timelines(new):
            if prior.get(ref) == values:
                del prior[ref]
            else:
                left, elapsed, participant = values
                self.edges.append(relationship(account, binary(ref), 1, ref, left, elapsed, 0, participant))
        for ref in prior:
            self.closes.append(("relationships", (1, binary(ref))))

    def digest(self, generation, account):
        digest = selection_hasher(generation, account)
        digest.update(self.cutoff.encode())
        digest.update(self.fingerprint.digest())
        return digest.digest()


def hydrate(db, generation, projection):
    if db.execute("PRAGMA user_version").fetchone()[0] < 46:
        return projection
    if projection.conversation_metrics:
        raise ValueError("analysis_duplicate_metrics")
    metrics = []
    for ref, document in db.execute("""SELECT conversation_ref,metrics FROM selected_analysis_metrics
            WHERE generation_id=? ORDER BY chat_key""", (generation,)):
        metric = ConversationMetrics.model_validate_json(document)
        if binary(metric.conversation_ref) != ref:
            raise ValueError("analysis_metrics_binding_invalid")
        metrics.append(metric)
    return projection.model_copy(update={"conversation_metrics": metrics})


def header_payload(row, proof):
    header = tuple(row[name] for name in (
        "conversation_ref", "participant_ref", "conversation_prefix", "participant_prefix",
        "started_at", "chat_key", "input_digest", "metrics", "coverage", "response_ticks"))
    return fact_payload(header, (proof.digest(),))


def selection_digest(db, generation, account, check=lambda: None):
    digest = selection_hasher(generation, account)
    owner = db.execute("""SELECT p.retention_cutoff,g.pipeline_revision FROM analysis_publications p
                          JOIN projection_generations g USING(generation_id,creator_account_id)
                          WHERE p.generation_id=? AND p.creator_account_id=?""", (generation, account)).fetchone()
    if not owner:
        raise ValueError("analysis_publication_invalid")
    digest.update(owner[0].encode())
    fingerprint = sha256()
    for row in db.execute("""SELECT conversation_ref,participant_ref,conversation_prefix,participant_prefix,
            started_at,chat_key,input_digest,metrics,coverage,response_ticks FROM selected_analysis_metrics
            WHERE generation_id=? ORDER BY chat_key""", (generation,)):
        check()
        proof = sha256()
        for item in db.execute("""SELECT message_ref,stream_epoch,source_seq,message_id,skipped,question,input_digest
                FROM selected_analysis_messages WHERE generation_id=? AND creator_account_id=?
                AND conversation_ref=? ORDER BY """ + ORDER, (generation, account, row["conversation_ref"])):
            check()
            data = fact_payload((item[0],), tuple(item)[1:])
            proof.update(sha256(data).digest() if "graph.relationship.v2" in owner[1] else data)
        fingerprint.update(header_payload(row, proof))
    digest.update(fingerprint.digest())
    return digest.digest()


def message_rows(db, generation, account, chat):
    return db.execute("""SELECT * FROM selected_analysis_messages
        WHERE generation_id=? AND creator_account_id=? AND conversation_ref=? ORDER BY """ + ORDER,
        (generation, account, chat))


def detached_metrics(metric, **updates):
    """Keep the verifier's mutable fields private, sharing only scalar values."""
    return metric.model_copy(update={
        **{key: value.copy() for key, value in vars(metric).items() if isinstance(value, dict)},
        "provenance": metric.provenance.model_copy(), "window": metric.window.model_copy(), **updates,
    })


def _detached(item):
    # The builder must not be able to mutate the verifier's retained evidence.
    from types import SimpleNamespace
    from app.analytics.graph_analysis_facts import FactEnrichment

    original = item.enrichment
    value = FactEnrichment(**vars(original))
    value.sentiment = SimpleNamespace(**vars(original.sentiment))
    value.engagement = SimpleNamespace(**vars(original.engagement))
    topics = original.topic_entities
    value.topic_entities = SimpleNamespace(**vars(topics))
    value.topic_entities.topics = [SimpleNamespace(**vars(t)) for t in topics.topics]
    value.topic_entities.entities = [SimpleNamespace(**vars(t)) for t in topics.entities]
    return replace(item, enrichment=value)


def read_conversation(db, generation, metric, descriptors, check, *, materialize, proof=None):
    from app.analytics.graph_analysis_facts import AnalysisConversation, decode_fact, decode_message_row
    chat = binary(metric.conversation_ref)
    header = db.execute("""SELECT s.*,g.retention_cutoff FROM selected_analysis_metrics s
        JOIN analysis_publications g USING(generation_id,creator_account_id)
        WHERE s.generation_id=? AND s.creator_account_id=? AND s.conversation_ref=?""",
        (generation, metric.account_ref, chat)).fetchone()
    if not header:
        raise ValueError("analysis_conversation_coverage_invalid")
    rows, sources = [], []
    decode = decode_fact if materialize else fact_values
    if proof:
        for item, key in proof.rows[chat]:
            check()
            rows.append((replace(_detached(item), position=len(rows)), key[-1]))
            sources.append((*key[:3], json.loads(key[4]) if key[4] else None))
    for row in () if proof else message_rows(db, generation, metric.account_ref, chat):
        check()
        mentions = read_mentions(db, row["row_id"], metric.account_ref)
        item = decode(metric, descriptors, decode_message_row(row), mentions, len(rows))
        rows.append((item, row["input_digest"]))
        sources.append((row["stream_epoch"], row["source_seq"], row["message_id"],
                        json.loads(row["question"]) if row["question"] else None))
    if len(rows) != metric.message_count:
        raise ValueError("analysis_conversation_coverage_invalid")
    from app.analytics.summary_buckets import MINUTES
    coverage = header["coverage"]
    return AnalysisConversation(detached_metrics(metric) if proof else metric, header["input_digest"], header["retention_cutoff"],
        tuple(rows), questions=(json.loads(coverage), tuple(sources)) if coverage else None,
        chat=header["chat_key"], sources=tuple(sources), response_ticks=int(header["response_ticks"]),
        split_minutes="summary" in header.keys() and header["summary"] == MINUTES)


def read_mentions(db, row_id, account):
    from app.analytics.graph_analysis_facts import checked_mention_rows
    return checked_mention_rows(db.execute("""
        SELECT m.kind,m.occurrence,c.reference,c.taxonomy_or_type,c.label,m.confidence,
               m.evidence_count,c.creator_account_id,c.kind,c.node_prefix
        FROM analysis_mentions m LEFT JOIN analysis_concepts c USING(concept_id)
        WHERE m.fact_id=? ORDER BY m.kind,m.occurrence""", (row_id,)), account)


def insert_message(db, seq, generation, account, metric, item, key):
    from app.analytics.graph_analysis_facts import encode_fact, lookup_entries
    *binding, digest = key
    row, mentions = encode_fact(item, digest)
    values = (account, seq, seq, binary(metric.conversation_ref), row[0], row[2],
              *binding[:-1], *row[3:], binding[-1])
    fact_id = db.execute("INSERT INTO analysis_messages VALUES (NULL," +
        ",".join("?" for _ in values) + ")", values).lastrowid
    for kind, ordinal, ref, taxonomy, label, confidence, evidence in mentions:
        identity = stable_node_id(account, GraphNodeKind.ENTITY if kind else GraphNodeKind.TOPIC,
                                  opaque("x1" if kind else "t1", ref))
        shared = (prefix(identity), taxonomy, label)
        existing = db.execute("""SELECT concept_id,node_prefix,taxonomy_or_type,label FROM analysis_concepts
            WHERE creator_account_id=? AND kind=? AND reference=?""", (account, kind, ref)).fetchone()
        if existing:
            if tuple(existing)[1:] != shared:
                raise ValueError("analysis_concept_collision")
            concept = existing[0]
        else:
            concept = db.execute("INSERT INTO analysis_concepts VALUES (NULL,?,?,?,?,?,?,?)",
                (generation, account, kind, ref, *shared)).lastrowid
        db.execute("INSERT INTO analysis_mentions VALUES (?,?,?,?,?,?)",
                   (fact_id, kind, ordinal, concept, confidence, evidence))
    nodes, edges = expanded_message(account, metric, item, None, routes_only=True)
    db.executemany("INSERT INTO analysis_lookup VALUES (?,?,?,?)",
                   ((fact_id, *route) for route in lookup_entries(nodes, edges)))


_KEYS = {"messages": "message_ref", "metrics": "conversation_ref",
         "relationships": "kind,target", "ranks": "conversation_ref,level,bucket"}


def _maintained_metrics(db, account, generation, seq, plan):
    """Use retained extremes and both order statistics, with main's rounding."""
    incoming = {}
    for chat, kind, _, _, elapsed, _, _ in plan.edges:
        if not kind:
            incoming[chat] = max(incoming.get(chat, 0), elapsed)
    for header in plan.metrics:
        chat = header[0]
        metric = ConversationMetrics.model_validate_json(header[7])
        surviving = None
        if plan.parent:
            surviving = db.execute("""SELECT elapsed FROM analysis_relationships AS r INDEXED BY analysis_extreme
                WHERE creator_account_id=? AND conversation_ref=? AND kind=0 AND valid_to IS NULL
                AND NOT EXISTS(SELECT 1 FROM analysis_closures
                    WHERE seq=? AND family='relationships' AND row_id=r.row_id)
                ORDER BY elapsed DESC LIMIT 1""", (account, chat, seq)).fetchone()
        longest = incoming.get(chat)
        if surviving:
            longest = max(longest or 0, surviving[0])
        maximum = None if longest is None else round(timedelta(microseconds=longest).total_seconds(), 6)
        pair = middle(db, generation, account, chat, metric.responded_count)
        median = None if not pair else round(sum(timedelta(microseconds=t).total_seconds() for t in pair) / 2, 6)
        if (maximum, median) != (metric.maximum_silence_seconds, metric.median_response_seconds):
            raise ValueError("analysis_maintained_metrics_invalid")
        yield header


def remove_generations(db, now):
    """Remove every generation in one short transaction. Their versions stay for ``remove_left_versions``."""
    db.execute("UPDATE projection_generations SET status='retired',retired_at=? WHERE status<>'retired'", (timestamp(now),))
    collectors = db.execute("""SELECT name,sql FROM sqlite_schema WHERE type='trigger'
        AND name IN ('analysis_collect','analysis_empty','analysis_minutes_collect') ORDER BY rowid""").fetchall()
    # They would remove all versions in this transaction, and that can take a minute.
    for name, _ in collectors:
        db.execute(f"DROP TRIGGER {name}")
    for table in ("graph_owned_edges", "graph_owned_nodes", "projection_generations"):
        db.execute(f"DELETE FROM {table}")
    for _, sql in collectors:
        db.execute(sql)


# Clear one family per transaction. Lookup and mentions can go first because
# no publication can see them. Include their empty trees again when clearing
# messages so SQLite never needs a foreign key action per message.
_VERSION_FAMILIES = (
    ("analysis_lookup",), ("analysis_mentions", "analysis_concepts"),
    ("analysis_lookup", "analysis_mentions", "analysis_messages"),
    ("analysis_metrics",), ("analysis_relationships",), ("analysis_ranks",), ("analysis_minutes",),
)


def _version_schema(db):
    """Only the reviewed version tables, their indexes and triggers can be recreated."""
    names = json.dumps([table for family in _VERSION_FAMILIES for table in family])
    definitions = [tuple(row) for row in db.execute("""
        SELECT type,name,tbl_name,sql FROM main.sqlite_schema
        WHERE tbl_name IN (SELECT value FROM json_each(?)) AND sql IS NOT NULL
        ORDER BY type='table' DESC,rowid""", (names,))]
    # A new column, index or trigger requires reviewing what a whole-tree clear would discard.
    if sha256(json.dumps(sorted(definitions)).encode()).hexdigest() != (
            "e2968341df4a27954937945789fc43af9d43995ded68ee96bb50f771bf70932a"):
        raise ValueError("analysis_version_schema_changed")
    if db.execute("""SELECT 1 FROM main.sqlite_schema s,pragma_foreign_key_list(s.name,'main') f
        WHERE s.type='table' AND s.name NOT IN (SELECT value FROM json_each(?1))
        AND f."table" COLLATE NOCASE IN (SELECT value FROM json_each(?1)) LIMIT 1""", (names,)).fetchone():
        raise ValueError("analysis_versions_referenced")
    return definitions


def _left_family(db):
    if db.execute("""SELECT 1 FROM main.projection_generations
            UNION ALL SELECT 1 FROM main.analysis_publications LIMIT 1""").fetchone():
        return None
    for family in _VERSION_FAMILIES:
        if any(db.execute(f"SELECT 1 FROM main.{table} LIMIT 1").fetchone() for table in family):
            return family
    return None


def remove_left_versions(database, *, stopped=None):
    """Clear one obsolete family, leaving the rest of the analytics file in place."""
    # An idle worker must not compete with another writer.
    with database.read_snapshot() as db:
        if _left_family(db) is None:
            return False
    with database.transaction() as db:
        # A publication may have returned or another worker may have advanced.
        family = _left_family(db)
        if family is None:
            return False
        definitions = _version_schema(db)
        # A tree clear is one SQLite instruction. Check for shutdown between trees.
        indexes = [name for kind, name, table, _ in definitions if kind == "index" and table in family]
        for kind, names in (("INDEX", indexes), ("TABLE", family)):
            for name in names:
                if stopped is not None and stopped.is_set():
                    raise InterruptedError
                db.execute(f"DROP {kind} main.{name}")
        for _, _, table, sql in definitions:
            if table in family:
                db.execute(sql)
        if stopped is not None and stopped.is_set():
            raise InterruptedError
        # Dropping the trees skips the per-row content triggers. Record the change once.
        if db.execute("UPDATE main.generation_content_epoch SET value=value+1 WHERE singleton=1").rowcount != 1:
            raise ValueError("analysis_content_epoch_missing")
        return True


def write_versions(writer, conversations, plan, check, stats):
    account, generation = writer.partition_key, writer.generation_id
    check()
    with writer._owned_transaction() as db:
        parent = db.execute("""SELECT expected_active_generation_id FROM projection_generations
            WHERE generation_id=?""", (generation,)).fetchone()[0]
        current = db.execute("SELECT seq FROM analysis_publications WHERE generation_id=? AND published=1",
                             (parent,)).fetchone()
        basis = current[0] if current else 0
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version >= 53 and not db.execute(
                "SELECT 1 FROM analysis_publications WHERE creator_account_id=? LIMIT 1", (account,)).fetchone():
            # What ``remove_generations`` left would stay for good once the account has a publication again.
            for table in ("messages", "metrics", "relationships", "ranks", "minutes"):
                db.execute(f"DELETE FROM analysis_{table} WHERE creator_account_id=?", (account,))
        seq = db.execute("""INSERT INTO analysis_publications(generation_id,creator_account_id,basis,retention_cutoff)
            VALUES (?,?,?,?)""", (generation, account, basis, plan.cutoff)).lastrowid
        if plan.parent != parent:
            plan = Changes(plan.cutoff)
            for fact in conversations:
                check()
                plan.visit(None, fact)
            plan.participants(account, (), [f.metrics for f in conversations])
        replace_all = plan.parent is None
        if replace_all:
            for family in _KEYS:
                db.execute(f"""INSERT INTO analysis_closures SELECT ?,?,row_id FROM analysis_{family}
                    WHERE creator_account_id=? AND valid_to IS NULL""", (seq, family, account))
        for family, key in plan.closes:
            check()
            cursor = db.execute(f"""INSERT INTO analysis_closures SELECT ?,?,row_id FROM analysis_{family}
                WHERE creator_account_id=? AND valid_to IS NULL AND ({_KEYS[family]})=({','.join('?' for _ in key)})""",
                (seq, family, account, *key))
            if cursor.rowcount != 1:
                raise ValueError("analysis_predecessor_changed")
        for metric, item, key in plan.messages:
            check()
            insert_message(db, seq, generation, account, metric, item, key)
        for payload in plan.edges:
            check()
            db.execute("INSERT INTO analysis_relationships VALUES (NULL,?,?,?,?,?,?,?,?,?,?)",
                       (account, seq, seq, *payload))
        ranks = Counter()
        for (chat, delay), diff in plan.ranks.items():
            if diff:
                for level, bucket in prefixes(delay):
                    ranks[chat, level, bucket] += diff
        for key, diff in ranks.items():
            if not diff:
                continue
            check()
            old = None if replace_all else db.execute("""SELECT row_id,samples FROM analysis_ranks
                WHERE creator_account_id=? AND conversation_ref=? AND level=? AND bucket=? AND valid_to IS NULL""",
                (account, *key)).fetchone()
            if old:
                db.execute("INSERT INTO analysis_closures VALUES (?,'ranks',?)", (seq, old[0]))
                diff += old[1]
            if diff:
                db.execute("INSERT INTO analysis_ranks VALUES (NULL,?,?,?,?,?,?,?)", (account, seq, seq, *key, diff))
        from app.analytics.summary_buckets import MINUTES, stage_minutes

        if version >= 50:
            stage_minutes(db, account, seq, plan, replace_all, check)
        for header in _maintained_metrics(db, account, generation, seq, plan):
            check()
            if version >= 47:
                if isinstance(header[-1], dict):
                    summary = MINUTES if version >= 50 else "[" + ",".join(header[-1].values()) + "]"
                    header = (*header[:-1], summary)
                db.execute("INSERT INTO analysis_metrics VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (account, seq, seq, *header))
            else:
                db.execute("INSERT INTO analysis_metrics VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (account, seq, seq, *header[:-1]))
        db.execute("UPDATE projection_generations SET analysis_selection_digest=? WHERE generation_id=?",
                   (plan.digest(generation, account), generation))
        writer.write_stats(transaction=db, **stats)
