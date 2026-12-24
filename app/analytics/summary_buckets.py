"""UTC window contributions selected on the publication basis."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from fractions import Fraction
from itertools import groupby
import json
from struct import unpack

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.analytics.graph_analysis_facts import instant, timestamp
from app.models.analytics import ConversationMetrics, MessageDirection
from app.persistence import sqlite_api


_METRICS = TypeAdapter(list[ConversationMetrics])
_ORDERED_METRICS = """SELECT metrics FROM selected_analysis_metrics
    WHERE generation_id=? AND creator_account_id=? ORDER BY chat_key"""


class ConversationTotals(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    samples: int = Field(ge=0)
    coverage: float | None = Field(ge=0, le=1)
    all_model: bool

    @classmethod
    def from_metrics(cls, metrics):
        # Preserve publication order for the floating-point coverage sum.
        values = [item.provenance for item in metrics]
        samples = sum(item.sample_count for item in values)
        covered = sum(item.sample_count * (item.sample_coverage or 0.0) for item in values)
        return cls(samples=samples, coverage=round(covered / samples, 6) if samples else None,
                   all_model=all(item.mode == "model" and item.calibration_status == "calibrated"
                                 for item in values))


def exact(value):
    """Use the decimal value exposed by the analyzer, including exact ties."""
    return Fraction(str(value))


def rounded(numerator, denominator):
    return float(round(Fraction(numerator, denominator), 6))


def _ticks(delta):
    return delta // timedelta(microseconds=1)


@dataclass
class Responses:
    turns: int = 0
    opportunities: int = 0
    replied: int = 0
    ticks: int = 0
    chats: int = 0

    def join(self, previous, first, inbound):
        if previous is None:
            self.chats += 1
        elif previous[1] == inbound:
            self.turns -= 1
            self.opportunities -= inbound
        elif previous[1]:
            self.replied += 1
            self.ticks += _ticks(first - previous[0])


@dataclass
class WindowTotals:
    days: dict = field(default_factory=dict)
    confidence: Fraction = Fraction()
    topics: Counter = field(default_factory=Counter)
    labels: dict = field(default_factory=dict)
    early: Counter = field(default_factory=Counter)
    responses: Responses = field(default_factory=Responses)
    count: int = 0
    first: datetime | None = None
    last: datetime | None = None
    conversations: ConversationTotals | None = None
    failed: int = 0


def _values(messages):
    for message in messages:
        yield (message.sent_at, message.direction == MessageDirection.INBOUND,
               message.sentiment.score, message.sentiment.confidence,
               [(t.taxonomy_id, t.label) for t in message.topic_entities.topics])


def _buckets(values):
    """Minute runs join across boundaries. Second counts split a topic midpoint."""
    for _, group in groupby(values, lambda row: row[0].replace(second=0, microsecond=0)):
        first = previous = None
        turns = opportunities = replied = delay = count = 0
        scores, confidences, topics = Counter(), Counter(), {}
        for at, inbound, score, confidence, mentions in group:
            if first is None:
                first, head = at, inbound
            if previous is None or inbound != tail:
                turns += 1
                if inbound:
                    opportunities += 1
                elif previous is not None:
                    replied += 1
                    delay += _ticks(at - previous)
            previous, tail = at, inbound
            count += 1
            scores[score] += 1
            confidences[confidence] += 1
            for key, label in mentions:
                if key not in topics:
                    topics[key] = [label, {}, 0]
                record = topics[key]
                record[0] = label
                # A non-integral timestamp marks the second for a narrower query.
                second = str(at.second)
                record[1][second] = record[1].get(second, 0) + 1
                if at.microsecond:
                    record[2] |= 1 << at.second
        yield [timestamp(first), timestamp(previous), head, tail, count, turns, opportunities,
               replied, delay, str(sum(exact(x) * n for x, n in scores.items())),
               str(sum(exact(x) * n for x, n in confidences.items())), topics]


def _encode(values):
    return json.dumps(list(_buckets(values)), sort_keys=True, separators=(",", ":"))


def encode(messages):
    return _encode(_values(messages))


MINUTES = '{"minutes":1}'


def prepare(messages, count):
    from app.analytics.graph_analysis_order import MIN_ROWS

    if count < MIN_ROWS:
        return encode(messages)
    return {bucket[0][:16]: json.dumps(bucket, sort_keys=True, separators=(",", ":"))
            for bucket in _buckets(_values(messages))}


def edited_minutes(edit):
    from app.analytics.graph_analysis_order import minute

    keys = {minute(edit.before[i]) for i in edit.removed}
    keys.update(minute(edit.after[i]) for i in edit.inserted)
    return minute_replacements(edit.after, keys)


def minute_replacements(rows, keys):
    from bisect import bisect_left, bisect_right
    from app.analytics.graph_analysis_order import minute, message

    changes = {}
    for when in keys:
        start = bisect_left(rows, when, key=minute)
        end = bisect_right(rows, when, lo=start, key=minute)
        changes[timestamp(when)[:16]] = (encode(message(rows, i) for i in range(start, end))[1:-1]
                                        if start < end else None)
    return changes


def stage_minutes(db, account, seq, plan, replace_all, check):
    changes = {header[0]: header[-1] for header in plan.metrics if isinstance(header[-1], dict)}
    # Full replacements and removals must also close minutes no longer present.
    live = """SELECT conversation_ref,minute FROM analysis_minutes
        WHERE creator_account_id=? AND valid_to IS NULL"""
    if replace_all:
        previous = db.execute(live, (account,))
    else:
        previous = (row for family, (chat, *_) in plan.closes
                    if family == "metrics" and chat not in plan.minute_edits
                    for row in db.execute(live + " AND conversation_ref=?", (account, chat)))
    for chat, minute in previous:
        check()
        if minute not in changes.get(chat, {}):
            db.execute("INSERT INTO analysis_minutes VALUES (?,?,?,?,?,NULL)", (account, chat, minute, seq, seq))
    for chat, buckets in changes.items():
        for minute, value in buckets.items():
            check()
            db.execute("INSERT INTO analysis_minutes VALUES (?,?,?,?,?,?)", (account, chat, minute, seq, seq, value))


def _stored(db, generation, account, chat, window=None):
    query = """SELECT minute,bucket FROM selected_analysis_minutes
        WHERE generation_id=? AND creator_account_id=? AND conversation_ref=?"""
    args = [generation, account, chat]
    if window and window.start:
        query += " AND minute>=?"
        args.append(timestamp(window.start)[:16])
    if window and window.end:
        query += " AND minute<=?"
        args.append(timestamp(window.end)[:16])
    return db.execute(query + " ORDER BY minute", args)


def verify_minutes(db, header, messages):
    stored = _stored(db, header["generation_id"], header["creator_account_id"], header["conversation_ref"])
    count = 0
    if header["summary"] == MINUTES:
        for minute, bucket in _verified_minutes(messages):
            row = next(stored, None)
            if row is None or row[0] != minute or row[1] != json.dumps(bucket, sort_keys=True, separators=(",", ":")):
                raise ValueError("analysis_summary_invalid")
            count += 1
    else:
        verify(header["summary"], messages)
    if next(stored, None) is not None:
        raise ValueError("analysis_summary_invalid")
    return count


def verify_edit(header, rows, deleted, added, staged):
    """Derive affected keys from SQL, independently of the writer's positional edit."""
    from bisect import bisect_left, bisect_right

    keys = {r["sent_at"][:16] for r in deleted}
    keys.update(r["sent_at"][:16] for r in added)
    if header["summary"] != MINUTES or keys != staged.keys():
        raise ValueError("analysis_summary_invalid")

    def label(row):
        return timestamp(row[0].enrichment.sent_at)[:16]

    for key in keys:
        start = bisect_left(rows, key, key=label)
        end = bisect_right(rows, key, lo=start, key=label)
        expected = verified_summary(rows[i][0].enrichment for i in range(start, end))[1:-1]
        if staged[key] != (expected or None):
            raise ValueError("analysis_summary_invalid")


def _rows(db, generation, account, chat, start, end):
    """Read only the scalar inputs of a partial bucket, in publication order."""
    from app.analytics.graph_analysis_versions import ORDER

    for row_id, sent, direction, score, confidence in db.execute("""
            SELECT row_id,sent_at,direction,sentiment_score,sentiment_confidence
            FROM selected_analysis_messages
            WHERE generation_id=? AND creator_account_id=? AND conversation_ref=?
              AND sent_at>=? AND sent_at<=? ORDER BY """ + ORDER,
            (generation, account, chat, timestamp(start), timestamp(end))):
        topics = db.execute("""SELECT c.taxonomy_or_type,c.label FROM analysis_mentions m
            JOIN analysis_concepts c USING(concept_id) WHERE m.fact_id=? AND m.kind=0
            ORDER BY m.occurrence""", (row_id,))
        yield instant(sent), not direction, unpack(">d", score)[0], unpack(">d", confidence)[0], topics


def backfill(db, row_id):
    """Choose one owner of this immutable interval, including retired and private rows."""
    owner = db.execute("""SELECT generation_id,creator_account_id,conversation_ref,metrics
        FROM selected_analysis_metrics WHERE row_id=? LIMIT 1""", (row_id,)).fetchone()
    if owner is None:
        return "[]"
    generation, account, chat, raw = owner
    metric = json.loads(raw)
    start, end = (datetime.fromisoformat(metric[key]) for key in ("started_at", "ended_at"))
    return _encode(_rows(db, generation, account, chat, start, end))


def _selected(db, generation, account, chat, buckets, window):
    for bucket in buckets:
        first = instant(bucket[0])
        last = first if bucket[0] == bucket[1] else instant(bucket[1])
        if first == last:
            if (window.start is None or window.start <= first) and (window.end is None or first <= window.end):
                yield first, last, bucket
            continue
        start, end = max(window.start or first, first), min(window.end or last, last)
        if start > end:
            continue
        if start == first and end == last:
            yield first, last, bucket
        else:
            for part in _buckets(_rows(db, generation, account, chat, start, end)):
                yield instant(part[0]), instant(part[1]), part


def _add_topics(db, generation, account, totals, midpoint, chat, first, last, topics):
    split = first <= midpoint < last
    partial_second = split and any(flags & (1 << midpoint.second) for _, _, flags in topics.values())
    for key, (label, seconds, _) in topics.items():
        volume = sum(seconds.values())
        totals.topics[key] += volume
        totals.labels[key] = label
        if last <= midpoint:
            totals.early[key] += volume
        elif split:
            stop = midpoint.second if partial_second else midpoint.second + 1
            totals.early[key] += sum(n for sec, n in seconds.items() if int(sec) < stop)
    if partial_second:
        start = max(first, midpoint.replace(microsecond=0))
        for *_, mentions in _rows(db, generation, account, chat, start, midpoint):
            totals.early.update(key for key, _ in mentions)


def _weighted_sum(counts):
    return sum(Fraction(value) * n for value, n in counts.items())


def read(db, generation, account, summaries, window):
    totals = WindowTotals()
    selected = []
    midpoint = None
    if window.start is not None and window.end is not None:
        midpoint = window.start + (window.end - window.start) / 2
    confidence_counts, scores = Counter(), {}
    for chat, raw in summaries:
        previous = None
        buckets = ((json.loads(value) for _, value in _stored(db, generation, account, chat, window))
                   if raw == MINUTES else json.loads(raw))
        for first, last, bucket in _selected(db, generation, account, chat, buckets, window):
            _, _, head, tail, count, turns, opportunities, replied, delay, score, confidence, topics = bucket
            if totals.first is None or first < totals.first:
                totals.first = first
            if totals.last is None or last > totals.last:
                totals.last = last
            totals.count += count
            confidence_counts[confidence] += 1
            date = first.date()
            if date not in scores:
                scores[date] = [Counter(), 0]
            day = scores[date]
            day[0][score] += 1
            day[1] += count
            response = totals.responses
            response.join(previous, first, head)
            response.turns += turns
            response.opportunities += opportunities
            response.replied += replied
            response.ticks += delay
            previous = last, tail
            if topics and midpoint is not None:
                _add_topics(db, generation, account, totals, midpoint, chat, first, last, topics)
            elif topics:
                selected.append((chat, first, last, topics))
    totals.confidence = _weighted_sum(confidence_counts)
    totals.days = {date: [_weighted_sum(values), n] for date, (values, n) in scores.items()}
    if selected:
        lower, upper = window.start or totals.first, window.end or totals.last
        midpoint = lower + (upper - lower) / 2
        for chat, first, last, topics in selected:
            _add_topics(db, generation, account, totals, midpoint, chat, first, last, topics)
    return totals


def _verified_minutes(messages):
    """Derive each slice independently from the verifier's ordered selection."""
    from itertools import pairwise
    for minute, group in groupby(messages, lambda m: timestamp(m.sent_at)[:16]):
        items = list(group)
        inbound = [m.direction == MessageDirection.INBOUND for m in items]
        turns = [inbound[0]] + [right for left, right in pairwise(inbound) if left != right]
        replies = [right.sent_at - left.sent_at for left, right in pairwise(items)
                   if left.direction == MessageDirection.INBOUND and right.direction == MessageDirection.OUTBOUND]
        labels, counts, fractional = {}, {}, {}
        for item in items:
            for t in item.topic_entities.topics:
                key = t.taxonomy_id
                labels[key] = t.label
                counts.setdefault(key, Counter())[str(item.sent_at.second)] += 1
                if item.sent_at.microsecond:
                    fractional.setdefault(key, set()).add(item.sent_at.second)
        topics = {key: (label, counts[key], sum(2 ** sec for sec in fractional.get(key, ())))
                  for key, label in labels.items()}
        yield minute, [timestamp(items[0].sent_at), timestamp(items[-1].sent_at),
                       inbound[0], inbound[-1], len(items), len(turns), sum(turns), len(replies),
                       sum(t // timedelta(microseconds=1) for t in replies),
                       str(sum(exact(m.sentiment.score) for m in items)),
                       str(sum(exact(m.sentiment.confidence) for m in items)), topics]


def verified_summary(messages):
    return json.dumps([bucket for _, bucket in _verified_minutes(messages)], sort_keys=True, separators=(",", ":"))


def verify(raw, messages):
    if raw != verified_summary(messages):
        raise ValueError("analysis_summary_invalid")


def _read_metrics(db, owner):
    # Each immutable metric is one non-null JSON value. Cross the SQLite
    # boundary once and validate every item with the same model.
    try:
        count, data = db.execute(f"""SELECT count(*),
            CAST('[' || coalesce(group_concat(metrics), '') || ']' AS BLOB)
            FROM ({_ORDERED_METRICS})""", owner).fetchone()
    except sqlite_api.DataError:
        # A complete response can exceed SQLite's single-value limit.
        return [ConversationMetrics.model_validate_json(row[0])
                for row in db.execute(_ORDERED_METRICS, owner)]
    metrics = _METRICS.validate_json(data)
    if len(metrics) != count:
        raise ValueError("analysis_metrics_binding_invalid")
    return metrics


def extend_totals(raw, metrics):
    # Keep every existing byte subject to the same exact publication check.
    if not raw.endswith("]"):
        raise ValueError("analysis_publication_results_invalid")
    totals = ConversationTotals.from_metrics(metrics)
    return raw[:-1] + "," + json.dumps(totals.model_dump(), sort_keys=True, separators=(",", ":")) + "]"


def backfill_conversation_totals(db, generation, account, raw):
    try:
        metrics = _read_metrics(db, (generation, account))
    except ValidationError:
        # Clear only this generation's totals instead of failing the migration.
        # Verification reads the same damaged row and refuses the generation.
        return None
    return extend_totals(raw, metrics)


def consume_summary(db, generation, consume):
    """Keep the compact header, buckets and any edge queries on one active basis."""
    from app.analytics.projection_verification import read_projection_model
    from app.analytics.publication_results import decode_totals
    generation_id = generation["generation_id"]
    account = generation["creator_account_id"]
    owner = generation_id, account
    raw = db.execute("SELECT document_json FROM analytics_projections WHERE generation_id=? AND creator_account_id=?",
                     owner).fetchone()
    projection = read_projection_model(raw[0])
    sealed = None
    if db.execute("PRAGMA user_version").fetchone()[0] >= 49:
        sealed = db.execute("""SELECT window_totals FROM analysis_publications
            WHERE generation_id=? AND creator_account_id=? AND published=1""", owner).fetchone()
    if sealed and sealed[0] is not None:
        default, conversations = decode_totals(sealed[0])
    else:
        default, conversations = None, ConversationTotals.from_metrics(_read_metrics(db, owner))

    def totals(window):
        if default is not None and window.start == projection.window.start and window.end == projection.window.end:
            result = default
        else:
            summaries = db.execute("""SELECT conversation_ref,summary FROM selected_analysis_metrics
                WHERE generation_id=? AND creator_account_id=? ORDER BY chat_key""", owner)
            result = read(db, generation_id, account, summaries, window)
        result.conversations = conversations
        return result

    return consume(projection, totals)
