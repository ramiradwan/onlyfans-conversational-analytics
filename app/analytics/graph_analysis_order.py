"""Ordered inputs retained by the verifier for edits within a long conversation."""

from bisect import bisect_left, bisect_right, insort
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import json

from app.analytics.graph_analysis_facts import binary, fact_payload, timestamp
from app.analytics.graph_digest import _json
from app.analytics.metrics import conversation_totals

# Below this size the complete conversation fits in a single small batch.
MIN_ROWS = 64
TICK = timedelta(microseconds=1)


def key(row):
    return row[0].enrichment.sent_at, *row[1][:3]


def message(rows, i):
    return rows[i][0].enrichment


def minute(row):
    return row[0].enrichment.sent_at.replace(second=0, microsecond=0)


def locator(row):
    return json.loads(row[1][4])[2]


def input_leaf(row):
    return sha256(fact_payload((binary(row[0].enrichment.message_ref),), row[1])).digest()


def output_leaf(row):
    return sha256(_json(row[0].enrichment.model_dump(mode="json")).encode()).digest()


def adjacent(rows, i):
    right = message(rows, i)
    left = message(rows, i-1) if i else None
    return left, right


def delay(left, right):
    if left is not None and left.direction.value == "inbound" and right.direction.value == "outbound":
        return (right.sent_at - left.sent_at).total_seconds()
    return 0.0


def _patch(values, removed, added, value, width=1):
    """Splice disjoint ranges using old offsets for removals and final offsets for inserts."""
    if not removed and not added:
        return values
    start, pieces = 0, []
    for i in removed:
        pieces.append(values[start:i*width])
        start = (i+1)*width
    pieces.append(values[start:])
    packed = isinstance(values, bytes)

    def join(parts):
        if packed:
            return b"".join(parts)
        if len(parts) == 1:
            return parts[0]
        if len(parts) == 2:
            return parts[0] + parts[1]
        result = []
        for part in parts:
            result.extend(part)
        return tuple(result)

    retained = join(pieces)
    start, pieces = 0, []
    for offset, i in enumerate(added):
        end = (i-offset)*width
        pieces.append(retained[start:end])
        pieces.append(value(i) if packed else (value(i),))
        start = end
    pieces.append(retained[start:])
    return join(pieces)


@dataclass(frozen=True)
class Edit:
    before: tuple
    after: tuple
    removed: tuple
    inserted: tuple
    old_ends: set
    new_ends: set

    def patch(self, values, function, width=1):
        return _patch(values, self.removed, self.inserted, function, width)


def splice(rows, removed, additions):
    removed = tuple(sorted(removed))
    changes = {key(rows[i]) for i in removed}
    retained = _patch(rows, removed, (), None)
    inserted = []
    incoming = sorted(additions, key=key)
    for i, row in enumerate(incoming):
        order = key(row)
        changes.add(order)
        inserted.append(bisect_left(retained, order, key=key) + i)
    inserted = tuple(inserted)
    by_index = dict(zip(inserted, incoming, strict=True))
    after = _patch(retained, (), inserted, by_index.__getitem__)
    if not after:
        raise ValueError("analysis_conversation_empty")

    def ends(selection):
        indices = set()
        for order in changes:
            index = bisect_left(selection, order, key=key)
            if index < len(selection):
                indices.add(index)
                if key(selection[index]) == order and index + 1 < len(selection):
                    indices.add(index + 1)
        return indices

    for i in inserted:
        if ((i and key(after[i-1]) >= key(after[i])) or
                (i+1 < len(after) and key(after[i]) >= key(after[i+1]))):
            raise ValueError("analysis_message_order_invalid")
    return Edit(rows, after, removed, inserted, ends(rows), ends(after))


@dataclass(frozen=True)
class Order:
    locations: dict
    inputs: bytes
    outputs: bytes
    scores: tuple
    replies: tuple
    silences: tuple
    delays: tuple
    ticks: int
    minutes: dict

    def update(self, edit, encode, *, leaves=None):
        old, new = edit.before, edit.after
        locations = self.locations.copy()
        changed = set()
        for i in edit.removed:
            locations.pop(locator(old[i]))
            changed.add(minute(old[i]))
        for i in edit.inserted:
            if locator(new[i]) in locations:
                raise ValueError("analysis_duplicate_locator")
            locations[locator(new[i])] = key(new[i])
            changed.add(minute(new[i]))
        minutes = self.minutes.copy()
        for when in changed:
            start = bisect_left(new, when, key=minute)
            end = bisect_right(new, when, key=minute)
            label = timestamp(when)[:16]
            if start == end:
                minutes.pop(label)
            else:
                minutes[label] = encode(message(new, i) for i in range(start, end))[1:-1]

        replies = list(edit.patch(self.replies, lambda _: 0.0))
        silences, delays = list(self.silences), list(self.delays)
        ticks = self.ticks
        for sign, rows, indices in ((-1, old, edit.old_ends), (1, new, edit.new_ends)):
            for i in indices:
                left, right = adjacent(rows, i)
                if sign > 0:
                    replies[i] = delay(left, right)
                if left is None:
                    continue
                elapsed = (right.sent_at - left.sent_at) // TICK
                reply = left.direction.value == "inbound" and right.direction.value == "outbound"
                if reply:
                    ticks += sign * elapsed
                for values in ((silences, delays) if reply else (silences,)):
                    if sign > 0:
                        insort(values, elapsed)
                    elif values.pop(bisect_left(values, elapsed)) != elapsed:
                        raise ValueError("analysis_interval_invalid")
        if leaves is None:
            leaves = (edit.patch(self.inputs, lambda i: input_leaf(new[i]), 32),
                      edit.patch(self.outputs, lambda i: output_leaf(new[i]), 32))
        return Order(locations, *leaves,
                     edit.patch(self.scores, lambda i: message(new, i).sentiment.score),
                     tuple(replies), tuple(silences), tuple(delays), ticks, minutes)

    def summary(self):
        return "[" + ",".join(self.minutes[k] for k in sorted(self.minutes)) + "]"

    def middle(self):
        n = len(self.delays)
        return (self.delays[(n-1)//2], self.delays[n//2]) if n else None

    def metrics(self, rows, old, unread, counts, distributions):
        # Preserve Python's ordered sums, including its rounding at half units.
        mid = self.middle()
        return conversation_totals(old.account_ref, old.conversation_ref, old.participant_ref,
            unread, message(rows, 0).sent_at, message(rows, -1).sent_at,
            counts["message_count"], counts["inbound_message_count"], counts["outbound_message_count"],
            counts["turn_count"], counts["response_opportunity_count"], counts["responded_count"],
            sum(self.replies), sum((t*TICK).total_seconds() for t in mid)/2 if mid else None,
            (self.silences[-1]*TICK).total_seconds() if self.silences else None,
            sum(self.scores)/len(rows), **{name: +values for name, values in distributions.items()})


def remember(graph, chat, header, inputs, outputs):
    rows = graph.rows[chat]
    if len(rows) < MIN_ROWS or not all(k[4] for _, k in rows):
        return
    locations = {locator(row): key(row) for row in rows}
    if len(locations) != len(rows):
        return
    silences, delays, replies = [], [], [0.0]
    for i in range(1, len(rows)):
        left, right = adjacent(rows, i)
        elapsed = (right.sent_at - left.sent_at) // TICK
        silences.append(elapsed)
        replies.append(delay(left, right))
        if left.direction.value == "inbound" and right.direction.value == "outbound":
            delays.append(elapsed)
    minutes = {b[0][:16]: json.dumps(b, sort_keys=True, separators=(",", ":"))
               for b in json.loads(header["summary"])}
    graph.order[chat] = Order(locations, bytes(inputs), bytes(outputs),
        tuple(item.enrichment.sentiment.score for item, _ in rows), tuple(replies),
        tuple(sorted(silences)), tuple(sorted(delays)), sum(delays), minutes)
