"""Replay private intervals over the last independently verified selection."""

from collections import Counter, defaultdict
from bisect import bisect_left
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from heapq import merge
from itertools import pairwise
import json

from app.analytics import graph_analysis_versions as versions
from app.analytics.graph_analysis_facts import (
    EDGE, NODE, GraphHashes, binary, decode_message_row, expanded_message, fact_payload, header_records,
    prefix, selection_hasher, timestamp, instant,
)
from app.analytics.graph_constructors import conversation_timeline, message_precedes, stable_node_id
from app.analytics.graph_digest import _json
from app.analytics.opaque_refs import conversation_ref
from app.models.analytics import GraphNodeKind
from app.persistence.database import read_canonical_changes


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def changed_scopes(account, snapshot, previous):
    """Use only the canonical snapshot that supplied the witnessed identity."""
    db = snapshot.question_db
    cut = getattr(snapshot.identity_proof, "cut", None)
    if db is None or not cut:
        return None
    parent = previous.publication
    prior = json.loads(parent["canonical_high_water_json"]).get("cut")
    revision = parent["canonical_revision"]
    if (not prior or len(prior) != 10 or tuple(prior[:8]) != cut[:8]
            or cut[8] < prior[8] or cut[9] < prior[9]
            or db.execute("SELECT 1 FROM canonical_change_record WHERE creator_account_id=? "
                          "AND pending_from IS NOT NULL LIMIT 1", (account,)).fetchone()):
        return None
    position, scopes = read_canonical_changes(db, account, (bytes.fromhex(prior[0]), revision))
    if scopes is None or position[1] != snapshot.view_revision:
        return None
    changed = {key for scope, key in scopes if scope == "conversation"}
    if ("account", "") in scopes:
        # Barriers also stamp the account. A generation change affects every
        # header, while a changed coverage member has its own conversation stamp.
        from app.analytics.query_facts import input_header
        for chat, digest in previous.proof.headers.values():
            if chat not in changed:
                raw = snapshot.load_header(chat)
                if not raw or digest != input_header(raw):
                    changed.update(name for name, _ in previous.proof.headers.values())
                break
    return changed


class VerifiedGraph(GraphHashes):
    """A bounded, process-local proof. Share only buckets the child never mutates."""

    def __init__(self, *, limit):
        super().__init__(limit=limit)
        self.extra = Counter()
        self.segments = {}
        self.dirty = set()
        self.parts = {}
        self.selection = {}
        # Only the verifier populates these tuples, from its own selected SQL rows.
        self.rows = {}
        self.order = {}
        self.headers = {}
        self.metrics = ()
        self.descriptors = None

    def fork(self, *, hashes_only=False):
        child = VerifiedGraph(limit=self.limit)
        child.buckets = tuple(b.copy() for b in self.buckets)
        child.counts = tuple(c.copy() for c in self.counts)
        child.size = self.size
        child.extra = self.extra.copy()
        child.segments = self.segments.copy()
        if hashes_only:
            return child
        child.parts = self.parts.copy()
        child.selection = self.selection.copy()
        child.rows = self.rows.copy()
        child.order = self.order.copy()
        child.headers = self.headers.copy()
        return child

    def _touch(self, family, number):
        token = family, number
        if token not in self.dirty:
            self.buckets[family][number] = self.buckets[family][number].copy()
            self.dirty.add(token)

    def _add_hash(self, family, key, category, payload):
        if key in self.buckets[family][key[0]]:
            self.extra[family, key] += 1
        else:
            self._touch(family, key[0])
        super()._add_hash(family, key, category, payload)

    def remove(self, nodes, edges):
        for family, records in ((NODE, nodes), (EDGE, edges)):
            for record in records:
                ref, kind = ((record.node_id, record.kind) if family == NODE
                             else (record.edge_id, record.relation))
                key = binary(ref)
                digest = sha256(_json(record.model_dump(mode="json")).encode()).digest()
                require(self.buckets[family][key[0]].get(key) == digest, "analysis_parent_record_invalid")
                if self.extra[family, key]:
                    self.extra[family, key] -= 1
                    if not self.extra[family, key]:
                        del self.extra[family, key]
                    continue
                self._touch(family, key[0])
                del self.buckets[family][key[0]][key]
                self.size -= 1
                self.counts[family][kind.value] -= 1
                if not self.counts[family][kind.value]:
                    del self.counts[family][kind.value]

    def finish(self, check):
        changes = GraphHashes()
        for family, number in self.dirty:
            records = self.buckets[family][number]
            if records:
                changes.buckets[family][number] = records
            else:
                self.segments.pop((("node", "edge")[family], f"{number:02x}"), None)
        for part in changes.finish(check):
            self.segments[part[:2]] = part
        self.dirty.clear()
        return tuple(self.segments.values())


def publication(db, generation):
    account = generation["creator_account_id"]
    row = db.execute("""SELECT * FROM analysis_publications
        WHERE generation_id=? AND creator_account_id=?""", (generation["generation_id"], account)).fetchone()
    require(row, "analysis_publication_invalid")
    if row["published"]:
        require(row["basis"] == row["seq"], "analysis_basis_invalid")
    else:
        require(row["seq"] > row["basis"], "analysis_sequence_invalid")
    if generation["status"] == "building":
        require(not row["published"], "analysis_publication_invalid")
        parent = db.execute("""SELECT seq FROM analysis_publications WHERE generation_id=?
            AND creator_account_id=? AND published=1""", (generation["expected_active_generation_id"], account)).fetchone()
        require(row["basis"] == (parent[0] if parent else 0), "analysis_basis_invalid")
    return dict(row, legacy_coverage="reading" not in json.loads(generation["canonical_high_water_json"]))


def closures(db, owner):
    for family, identity in db.execute("SELECT family,row_id FROM analysis_closures WHERE seq=?", (owner["seq"],)):
        require(family in versions._KEYS, "analysis_closure_invalid")
        row = db.execute(f"""SELECT * FROM analysis_{family} WHERE row_id=? AND creator_account_id=?
            AND valid_to IS NULL""", (identity, owner["creator_account_id"])).fetchone()
        require(row, "analysis_closure_invalid")
        yield family, row


def _dependencies(chat, messages, pairs, ranks):
    delays = Counter()
    for before, current in zip(messages, messages[1:]):
        elapsed = (current.sent_at - before.sent_at) // timedelta(microseconds=1)
        reply = before.direction.value == 'inbound' and current.direction.value == 'outbound'
        if reply:
            delays[elapsed] += 1
        pairs.add((chat, current.message_ref, before.message_ref, before.sent_at, current.sent_at, int(reply)))
    for delay, count in delays.items():
        for level in range(11):
            ranks[chat, level, delay // (64 ** (10 - level))] += count
    return delays


def _identity(account, message):
    return stable_node_id(account, GraphNodeKind.MESSAGE, message.message_ref), message.sent_at


def stored_key(row):
    return tuple(row[name] for name in (
        "stream_epoch", "source_seq", "message_id", "skipped", "question", "input_digest"))


def _replay(previous, removed, incoming, parent, check):
    """Walk SQL cut points in order and copy the verified runs between them."""
    from app.analytics.graph_analysis_order import Edit

    def order(row):
        return row[0].enrichment.sent_at, *row[1][:3]

    inserted = {order(row): row for row in incoming}
    require(len(inserted) == len(incoming), "analysis_message_order_invalid")
    cuts = set(inserted) | {order(previous[i]) for i in removed}
    after, added, old_ends, new_ends = [], [], set(), set()
    inputs, outputs = bytearray(), bytearray()

    def retain(start, end):
        after.extend(previous[start:end])
        inputs.extend(parent.inputs[32*start:32*end])
        outputs.extend(parent.outputs[32*start:32*end])

    start = 0
    for point in sorted(cuts):
        check()
        i = bisect_left(previous, point, lo=start, key=order)
        retain(start, i)
        old_ends.add(i)
        new_ends.add(len(after))
        if i < len(previous) and order(previous[i]) == point:
            require(i in removed, "analysis_message_order_invalid")
            i += 1
            old_ends.add(i)
        if point in inserted:
            item, source = inserted[point]
            added.append(len(after))
            after.append((item, source))
            inputs.extend(sha256(fact_payload((binary(item.enrichment.message_ref),), source)).digest())
            outputs.extend(sha256(_json(item.enrichment.model_dump(mode="json")).encode()).digest())
            new_ends.add(len(after))
        start = i
    retain(start, len(previous))
    old_ends.discard(len(previous))
    new_ends.discard(len(after))
    require(after and len(after) == len(previous) + len(incoming) - len(removed),
            "analysis_generation_coverage_invalid")
    edit = Edit(previous, tuple(after), tuple(sorted(removed)), tuple(added), old_ends, new_ends)
    return edit, (bytes(inputs), bytes(outputs))


class Transition:
    """Derive the logical selection from stored inserts and closures, never the writer's plan."""

    def __init__(self, db, owner, parent, check):
        self.parent = parent
        self.old = {binary(m.conversation_ref): m for m in parent.metrics}
        self.metric_rows = {}
        self.touched = set()
        self.links = [set(), set()]
        self.ranks = [Counter(), Counter()]
        self.removed = set()
        self.closed = set()
        self.deleted = defaultdict(list)
        self.added = defaultdict(dict)
        self.generation = owner["generation_id"]
        self.account = account = owner["creator_account_id"]
        seq = owner["seq"]
        for sign, rows in enumerate((closures(db, owner), (
                (family, row) for family in versions._KEYS for row in db.execute(
                    f"SELECT * FROM analysis_{family} WHERE valid_from=? AND valid_to=?", (seq, seq))))):
            seen = set()
            for family, row in rows:
                check()
                chat = row["conversation_ref"]
                key = tuple(row[name] for name in versions._KEYS[family].split(","))
                require(row["creator_account_id"] == account and (family, key) not in seen,
                        "analysis_duplicate_key")
                seen.add((family, key))
                if family == "relationships":
                    self.links[sign].add(tuple(row)[4:])
                    if row["kind"] == 1:
                        continue
                self.touched.add(chat)
                if family == "metrics":
                    require((chat in self.old) == (not sign or chat in self.metric_rows),
                            "analysis_metrics_binding_invalid")
                    self.metric_rows[chat] = row if sign else None
                if family == "ranks":
                    self.ranks[sign][key] = row["samples"]
                elif family == "messages":
                    if sign:
                        self.added[chat][key[0]] = row
                        live = db.execute("""SELECT row_id FROM analysis_messages
                            WHERE creator_account_id=? AND message_ref=? AND valid_to IS NULL""", (account, *key))
                        require(all(ref[0] in self.closed for ref in live), "analysis_duplicate_message")
                    else:
                        self.closed.add(row["row_id"])
                        self.deleted[chat].append(row)
                        self.removed.add(key[0])
        self.minutes = defaultdict(dict)
        self.split = db.execute("PRAGMA user_version").fetchone()[0] >= 50
        if self.split:
            for chat, minute, value in db.execute("""SELECT conversation_ref,minute,bucket
                    FROM analysis_minutes WHERE valid_from=? AND valid_to=?""", (seq, seq)):
                require(chat in self.metric_rows, "analysis_summary_invalid")
                self.minutes[chat][minute] = value
        self.expected_links = [set(), set()]
        self.expected_ranks = [Counter(), Counter()]
        self.pairs = [set(), set()]
        cutoff = owner["retention_cutoff"]
        require(not db.execute("""SELECT 1 FROM analysis_messages m WHERE creator_account_id=?
            AND valid_to IS NULL AND sent_at<=? AND NOT EXISTS(SELECT 1 FROM analysis_closures x
            WHERE x.seq=? AND x.family='messages' AND x.row_id=m.row_id) LIMIT 1""",
            (account, cutoff, seq)).fetchone(), "analysis_source_time_invalid")

    def projection(self, header):
        """Resolve the metric selection from verified membership and actual SQL intervals."""
        from app.models.analytics import ConversationMetrics

        require(not header.conversation_metrics, "analysis_duplicate_metrics")
        retained = ((self.parent.headers[chat][0], metric) for chat, metric in self.old.items()
                    if chat not in self.metric_rows)
        inserted = []
        for chat, row in self.metric_rows.items():
            if row is not None:
                metric = ConversationMetrics.model_validate_json(row["metrics"])
                require(binary(metric.conversation_ref) == chat, "analysis_metrics_binding_invalid")
                inserted.append((row["chat_key"], metric))
        metrics = []
        previous = None
        for key, metric in merge(retained, sorted(inserted, key=lambda x: x[0]), key=lambda x: x[0]):
            require(previous is None or previous < key, "analysis_metrics_binding_invalid")
            previous = key
            metrics.append(metric)
        return header.model_copy(update={"conversation_metrics": metrics})

    def prepare(self, db, graph, metrics):
        self.new = {binary(m.conversation_ref): m for m in metrics}
        require(self.touched <= self.old.keys() | self.new.keys(), "analysis_generation_coverage_invalid")
        self.participants = set()
        for chat in self.touched:
            if chat in self.new:
                self.participants.add(self.new[chat].participant_ref)
            old = self.old.get(chat)
            if old is None:
                continue
            self.participants.add(old.participant_ref)
            previous = graph.rows.pop(chat)
            require(len(previous) == old.message_count, "analysis_parent_mismatch")
            graph.parts.pop(chat)
            graph.order.pop(chat, None)
            graph.selection.pop(chat)
            graph.headers.pop(chat)
            graph.remove(*header_records(old))
            if self.local(chat):
                continue
            messages = [item.enrichment for item, _ in previous]
            _dependencies(chat, messages, self.pairs[0], self.expected_ranks[0])
            if chat not in self.new:
                require(not self.added[chat] and all(binary(m.message_ref) in self.removed for m in messages),
                        "analysis_generation_coverage_invalid")
                self._remove_messages(graph, old, previous, set())
                if self.split:
                    require(not db.execute("""SELECT 1 FROM selected_analysis_minutes WHERE generation_id=?
                        AND creator_account_id=? AND conversation_ref=? LIMIT 1""",
                        (self.generation, self.account, chat)).fetchone(), "analysis_summary_invalid")
        removed = {self.old[k].conversation_ref for k in self.metric_rows if k in self.old}
        added = [self.new[k] for k in self.metric_rows if k in self.new]

        def updated(index, key):
            return list(merge((entry for entry in index if entry[-1] not in removed),
                              sorted(key(m) for m in added)))

        graph.starts = updated(self.parent.starts, lambda m: (m.started_at, m.conversation_ref))
        graph.ends = updated(self.parent.ends, lambda m: (m.ended_at, m.conversation_ref))
        graph.timeline = updated(self.parent.timeline, lambda m: (m.participant_ref, m.started_at, m.conversation_ref))
        kept = ((ref, item) for ref, item in self.parent.by_ref.items() if ref not in removed)
        graph.by_ref = dict(merge(kept, sorted((item.conversation_ref, item) for item in added)))
        require(len(graph.by_ref) == len(metrics) and
                all(a < b for a, b in pairwise(graph.by_ref)), "analysis_metrics_binding_invalid")

        # A participant bridge can end in an otherwise untouched conversation.
        timelines = []
        for selection in (self.parent, graph):
            links = {}
            for (participant, _, prev), (owner, start, ref) in pairwise(selection.timeline):
                if participant == owner and participant in self.participants:
                    left, right = selection.by_ref[prev], selection.by_ref[ref]
                    links[participant, prev, ref, left.ended_at, start] = (left, right)
            timelines.append(links)
        for sign, links in enumerate(timelines):
            for key in links.keys() - timelines[1-sign].keys():
                participant, prev, ref, end, start = key
                pair = links[key]
                edge, = conversation_timeline(self.account, participant, pair)
                if sign:
                    graph.add([], [edge], {header_records(item)[0][2].node_id for item in pair})
                else:
                    graph.remove([], [edge])
                elapsed = max(0, (start - end) // timedelta(microseconds=1))
                self.expected_links[sign].add((binary(ref), 1, binary(ref), binary(prev), elapsed, 0,
                                               prefix(edge.edge_id)))

    def local(self, chat):
        return (chat in self.parent.order and chat in self.new
                and self.old[chat].participant_ref == self.new[chat].participant_ref
                and all(row["question"] for row in self.added[chat].values()))

    def check_edit(self, db, metric, header, graph, cutoff, descriptors, check, decode, routes):
        """Reconstruct cuts from live SQL closures and private inserts, never from a candidate."""
        from app.analytics.graph_analysis_order import MIN_ROWS, adjacent, key, message
        from app.analytics import summary_buckets

        chat = binary(metric.conversation_ref)
        parent = self.parent.order[chat]
        previous = self.parent.rows[chat]
        removed, incoming = set(), []
        for row in self.deleted[chat]:
            check()
            source = stored_key(row)
            i = bisect_left(previous, (instant(row["sent_at"]), *source[:3]), key=key)
            require(i < len(previous) and i not in removed and previous[i][1] == source and
                    binary(message(previous, i).message_ref) == row["message_ref"], "analysis_parent_mismatch")
            removed.add(i)
        for row in self.added[chat].values():
            check()
            require(row["skipped"] == 0, "analysis_message_order_invalid")
            item = decode(metric, descriptors, decode_message_row(row),
                          versions.read_mentions(db, row["row_id"], self.account), 0)
            require(item.enrichment.sent_at > cutoff, "analysis_source_time_invalid")
            incoming.append((item, stored_key(row)))
        edit, leaves = _replay(previous, removed, incoming, parent, check)
        require(len(edit.after) == metric.message_count and message(edit.after, 0).sent_at > cutoff,
                "analysis_generation_coverage_invalid")
        order = parent.update(edit, leaves=leaves)
        if parent.split:
            summary_buckets.verify_edit(header, edit.after, self.deleted[chat], self.added[chat].values(),
                                        self.minutes[chat])
        else:
            messages = [item.enrichment for item, _ in edit.after]
            if self.split:
                summary_buckets.verify_minutes(db, header, messages)
                order = replace(order, split=header["summary"] == summary_buckets.MINUTES)
            else:
                summary_buckets.verify(header["summary"], messages)
        old = self.old[chat]
        local = tuple(c.copy() for c in self.parent.parts[chat][1])
        counts = Counter({name: getattr(old, name) for name in (
            "turn_count", "inbound_message_count", "outbound_message_count", "response_opportunity_count")})
        counts["message_count"] = len(edit.after)
        distributions = {name: Counter(getattr(old, name)) for name in
                         ("sentiment_counts", "topic_counts", "entity_counts", "engagement_counts")}
        endpoints = {node.node_id for node in header_records(metric)[0]}
        changed_ranks = set()
        for side, rows, indices, ends in ((0, previous, edit.removed, edit.old_ends),
                                         (1, edit.after, edit.inserted, edit.new_ends)):
            sign = 1 if side else -1
            for i in indices:
                m = message(rows, i)
                counts[m.direction.value + "_message_count"] += sign
                distributions["sentiment_counts"][m.sentiment.label.value] += sign
                distributions["engagement_counts"][m.engagement.state.value] += sign
                local[0][m.sentiment.confidence] += sign
                local[2][m.engagement.confidence] += sign
                for t in m.topic_entities.topics:
                    distributions["topic_counts"][t.taxonomy_id] += sign
                    local[1][t.confidence] += sign
                for e in m.topic_entities.entities:
                    distributions["entity_counts"][e.entity_type.value] += sign
            for i in ends:
                check()
                left, right = adjacent(rows, i)
                if left is None or left.direction != right.direction:
                    counts["turn_count"] += sign
                    if right.direction.value == "inbound":
                        counts["response_opportunity_count"] += sign
                predecessor = _identity(self.account, left) if left else None
                if left:
                    ranks = Counter()
                    _dependencies(chat, (left, right), self.pairs[side], ranks)
                    changed_ranks.update(ranks)
                nodes, edges = expanded_message(self.account, metric if side else old, rows[i][0], predecessor)
                if side:
                    if i in edit.inserted:
                        routes(db, self.added[chat][binary(right.message_ref)], nodes, edges)
                    graph.add(nodes, edges, endpoints | ({predecessor[0]} if left else set()))
                else:
                    graph.remove(nodes, edges)
        for rank in changed_ranks:
            _, level, bucket = rank
            width = 64 ** (10 - level)
            for side, values in enumerate((parent.delays, order.delays)):
                count = bisect_left(values, (bucket+1)*width) - bisect_left(values, bucket*width)
                if count:
                    self.expected_ranks[side][rank] = count
        counts["responded_count"] = len(order.delays)
        require(metric == order.metrics(edit.after, old, metric.unread_count, counts, distributions),
                "analysis_conversation_metrics_invalid")
        require(header["response_ticks"] == str(order.ticks), "analysis_response_total_invalid")
        require(versions.middle(db, header["generation_id"], self.account, chat, len(order.delays))
                == order.middle(), "analysis_median_invalid")
        graph.rows[chat] = edit.after
        if len(edit.after) >= MIN_ROWS:
            graph.order[chat] = order
        graph.selection[chat] = versions.header_payload(header, sha256(order.inputs))
        component = metric.conversation_ref, len(edit.after), sha256(order.outputs).hexdigest()
        graph.parts[chat] = component, local
        return component, local

    def _remove_messages(self, graph, metric, previous, kept):
        for index, (item, _) in enumerate(previous):
            if index not in kept:
                left = _identity(self.account, previous[index-1][0].enrichment) if index else None
                graph.remove(*expanded_message(self.account, metric, item, left))

    def messages(self, db, metric, header, graph, cutoff, descriptors, check, decode, routes):
        account, chat = self.account, binary(metric.conversation_ref)
        previous = self.parent.rows.get(chat, ())
        rows = []
        for i, (item, key) in enumerate(previous):
            if i != item.position:
                item = replace(item, position=i)
            if binary(item.enrichment.message_ref) in self.removed:
                continue
            require(self.old[chat].participant_ref == metric.participant_ref, "analysis_participant_changed")
            rows.append(((timestamp(item.enrichment.sent_at), *key[:3]), key, item, None))
        for row in self.added[chat].values():
            key = stored_key(row)
            rows.append(((row["sent_at"], *key[:3]), key, None, row))
        rows.sort(key=lambda x: x[0])
        proof, kept, retained = sha256(), set(), set()
        items = []
        for index, (order, key, old, row) in enumerate(rows):
            check()
            require(key[3] == 0 and (not index or order > rows[index-1][0]), "analysis_message_order_invalid")
            if row is not None:
                item = decode(metric, descriptors, decode_message_row(row),
                              versions.read_mentions(db, row["row_id"], account), index)
            else:
                i = old.position
                if (not i and not index) or (i and index and
                        (items[-1][0].enrichment.message_ref, items[-1][0].enrichment.sent_at) ==
                        (previous[i-1][0].enrichment.message_ref, previous[i-1][0].enrichment.sent_at)):
                    kept.add(index)
                    retained.add(i)
                item = old if index == i else replace(old, position=index)
            require(item.enrichment.sent_at > cutoff, "analysis_source_time_invalid")
            proof.update(sha256(fact_payload((binary(item.enrichment.message_ref),), key)).digest())
            items.append((item, key))
        if previous:
            self._remove_messages(graph, self.old[chat], previous, retained)
        endpoints = {node.node_id for node in header_records(metric)[0]}
        for index, (item, _) in enumerate(items):
            if index in kept:
                continue
            check()
            left = _identity(account, items[index-1][0].enrichment) if index else None
            nodes, edges = expanded_message(account, metric, item, left)
            row = rows[index][3]
            if row is not None:
                routes(db, row, nodes, edges)
            graph.add(nodes, edges, endpoints | ({left[0]} if left else set()))
        graph.rows[chat] = tuple(items)
        result = [item.enrichment for item, _ in items]
        delays = _dependencies(chat, result, self.pairs[1], self.expected_ranks[1])
        total = sum(value * count for value, count in delays.items())
        if delays:
            ordered = sorted(delays.elements())
            count = len(ordered)
            require(versions.middle(db, header["generation_id"], account, chat, count) ==
                    (ordered[(count-1)//2], ordered[count//2]), "analysis_median_invalid")
        require(header["response_ticks"] == str(total), "analysis_response_total_invalid")
        graph.selection[chat] = versions.header_payload(header, proof)
        return result

    def finish(self, graph, owner):
        for sign, pairs in enumerate(self.pairs):
            for chat, ref, prev, start, end, reply in pairs - self.pairs[1-sign]:
                left = stable_node_id(self.account, GraphNodeKind.MESSAGE, prev), start
                right = stable_node_id(self.account, GraphNodeKind.MESSAGE, ref), end
                route = message_precedes(self.account, left, right, routes_only=True)
                elapsed = (end - start) // timedelta(microseconds=1)
                self.expected_links[sign].add((chat, 0, binary(ref), binary(prev), elapsed, reply,
                                               prefix(route.edge_id)))
        for expected, actual, reason in ((self.expected_links, self.links, "analysis_adjacency_invalid"),
                                        (self.expected_ranks, self.ranks, "analysis_rank_invalid")):
            before, after = map(set, expected)
            if expected is self.expected_ranks:
                before, after = (set(counts.items()) for counts in expected)
                actual = [set(counts.items()) for counts in actual]
            removed, added = actual
            if expected is self.expected_links:
                # A direction edit can replace an identical stored edge. Compare net changes
                # only after checking unique keys and resolving every closure to a live row.
                removed, added = removed - added, added - removed
                before, after = before - after, after - before
            require(removed <= before and added <= after and before - removed == after - added
                    and not (before - removed) & added, reason)
        fingerprint = sha256()
        for metric in graph.metrics:
            fingerprint.update(graph.selection[binary(metric.conversation_ref)])
        digest = selection_hasher(owner["generation_id"], self.account)
        digest.update(owner["retention_cutoff"].encode())
        digest.update(fingerprint.digest())
        return digest.digest()
