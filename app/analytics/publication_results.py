"""Exact window totals and ordered latest replies carried by a publication."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
import json
from struct import Struct

from app.analytics.graph_analysis_facts import binary, instant, timestamp
from app.analytics.query_contracts import utc_instant
from app.analytics.source_coverage import conversation_through
from app.analytics.summary_buckets import ConversationTotals, Responses, WindowTotals, exact

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TICK = timedelta(microseconds=1)
# Prefix counts by descending time, followed by matching (time, conversation) keys.
_COUNT = Struct(">I")
_PREFIX = Struct(">qqII")
_MATCH = Struct(">q32s")
_UNKNOWN = -(1 << 63)
_PARTIAL = _UNKNOWN + 1


def _time(value):
    return (value - _EPOCH) // _TICK


def _through(raw, legacy=False):
    evidence = json.loads(raw)
    if evidence is None:
        return _UNKNOWN
    # Replay the original bytes only when verifying a pre-upgrade index.
    if legacy and evidence["state"] != "complete":
        return _PARTIAL
    through = conversation_through(evidence)
    return _time(through) if through else _PARTIAL


def _latest(rows, chat, coverage, legacy=False):
    for sent, binding in rows:
        if not binding:
            return None
        kind, role, _, _ = json.loads(binding)
        if kind == "system":
            continue
        tied = False
        for other, value in rows:
            if other != sent:
                break
            if not value:
                return None
            if json.loads(value)[0] != "system":
                tied = True
                break
        unknown = tied or kind not in {"message", "attachment"} or role not in {"participant", "creator"}
        return -_time(sent), chat, _through(coverage, legacy), unknown, not unknown and role == "participant"
    return ()


_COVERAGE = Struct(">q")


def _layout(raw):
    count, = _COUNT.unpack_from(raw)
    offset = _COUNT.size + count * _PREFIX.size
    matches = _PREFIX.unpack_from(raw, offset - _PREFIX.size)[3] if count else 0
    return offset, offset + matches * _MATCH.size


def _legacy(raw):
    return raw is not None and len(raw) == _layout(raw)[1]


def _pack_index(facts, matches, *, legacy=False):
    """Keep the original page offsets. Store non-cumulative coverage for edit replay."""
    prefixes, keys = bytearray(), bytearray()
    unknown, matched, through = 0, 0, (1 << 63) - 1
    varying = False
    for sent, coverage, uncertain, match in facts:
        through = min(through, coverage)
        varying |= through != coverage
        unknown += uncertain
        matched += match
        prefixes.extend(_PREFIX.pack(sent, through, unknown, matched))
    for sent, chat in matches:
        keys.extend(_MATCH.pack(sent, chat))
    if not legacy:
        keys.append(1)
        if varying:
            for _, coverage, _, _ in facts:
                keys.extend(_COVERAGE.pack(coverage))
    return _COUNT.pack(len(facts)) + prefixes + keys


def _encode_index(latest, *, legacy=False):
    if None in latest:
        return None
    rows = sorted(row for row in latest if row)
    facts = [(sent, coverage, uncertain, match) for sent, _, coverage, uncertain, match in rows]
    if not legacy:
        facts.sort()
    return _pack_index(facts, [(row[0], row[1]) for row in rows if row[4]], legacy=legacy)


def _edit_index(raw, edits):
    """Splice changed keys into the prior index and emit its cumulative counts."""
    offset, end = _layout(raw)
    view = memoryview(raw)
    matches = list(_MATCH.iter_unpack(view[offset:end]))
    facts = []
    unknown = matched = 0
    for i, (sent, through, u, m) in enumerate(_PREFIX.iter_unpack(view[_COUNT.size:offset])):
        if len(raw) > end + 1:
            through, = _COVERAGE.unpack_from(raw, end + 1 + i * _COVERAGE.size)
        facts.append((sent, through, u - unknown, m - matched))
        unknown, matched = u, m

    def change(items, key, adding):
        pos = bisect_left(items, key)
        if adding:
            items.insert(pos, key)
        elif pos == len(items) or items.pop(pos) != key:
            raise ValueError("analysis_reply_index_mismatch")

    for adding, row in edits:
        if row is None:
            return None
        if row:
            sent, chat, coverage, uncertain, match = row
            change(facts, (sent, coverage, uncertain, match), adding)
            if match:
                change(matches, (sent, chat), adding)
    return _pack_index(facts, matches)


def _encode_totals(totals, metrics):
    # A split bucket may have a topic but no occurrences before the midpoint.
    early = {key: count for key, count in totals.early.items() if count}
    return json.dumps([[(day.isoformat(), str(score), n) for day, (score, n) in sorted(totals.days.items())],
                       str(totals.confidence), totals.topics, totals.labels, early, vars(totals.responses),
                       totals.count, timestamp(totals.first), timestamp(totals.last),
                       ConversationTotals.from_metrics(metrics).model_dump()],
                      sort_keys=True, separators=(",", ":"))


def decode_totals(raw):
    days, confidence, topics, labels, early, responses, count, first, last, conversations = json.loads(raw)
    window = WindowTotals({date.fromisoformat(d): [Fraction(score), n] for d, score, n in days},
                          Fraction(confidence), Counter(topics), labels, Counter(early),
                          Responses(**responses), count, instant(first), instant(last))
    return window, ConversationTotals.model_validate(conversations)


def compute(db, owner, graph, projection, check):
    """Fold verified ordered inputs once, before the generation can be activated."""
    generation = owner["generation_id"]
    coverage = dict(db.execute("""SELECT conversation_ref,coverage FROM selected_analysis_metrics
                                  WHERE generation_id=?""", (generation,)))
    results = FullResults(projection.window, owner["legacy_coverage"])
    for metric in projection.conversation_metrics:
        chat = binary(metric.conversation_ref)
        results.add(metric, graph.rows[chat], coverage[chat], check)
    return results.finish(owner, projection.conversation_metrics)


class FullResults:
    """Fold a complete selection one conversation at a time."""

    def __init__(self, window, legacy_coverage):
        self.legacy_coverage = legacy_coverage
        self.latest = []
        self.totals = WindowTotals(first=window.start, last=window.end)
        self.midpoint = window.start + (window.end - window.start) / 2 if window.start else None
        self.scores, self.confidence = defaultdict(Counter), Counter()

    def add(self, metric, rows, coverage, check):
        check()
        chat = binary(metric.conversation_ref)
        totals = self.totals
        bindings = ((item.enrichment.sent_at, key[4]) for item, key in reversed(rows))
        self.latest.append(_latest(bindings, chat, coverage, self.legacy_coverage) if coverage else None)
        previous = None
        for index, (item, _) in enumerate(rows):
            if index % 256 == 0:
                check()
            message = item.enrichment
            at = message.sent_at
            self.scores[at.date()][message.sentiment.score] += 1
            self.confidence[message.sentiment.confidence] += 1
            inbound = message.direction.value == 'inbound'
            if previous is not None and previous[1] and not inbound:
                totals.responses.ticks += (at - previous[0]) // _TICK
            previous = at, inbound
            for topic in message.topic_entities.topics:
                key = topic.taxonomy_id
                totals.labels[key] = topic.label
                totals.topics[key] += 1
                if at <= self.midpoint:
                    totals.early[key] += 1
        totals.responses.chats += 1
        totals.responses.turns += metric.turn_count
        totals.responses.opportunities += metric.response_opportunity_count
        totals.responses.replied += metric.responded_count
        totals.count += metric.message_count

    def finish(self, owner, metrics):
        totals = self.totals
        totals.days = {day: [sum(exact(s)*n for s, n in values.items()), values.total()]
                       for day, values in self.scores.items()}
        totals.confidence = sum(exact(s)*n for s, n in self.confidence.items())
        return _encode_totals(totals, metrics), _encode_index(self.latest, legacy=_legacy(owner["reply_index"]))


def _shift_midpoint(parent, totals, old, new, check):
    """Move the previous selection's topic boundary before applying additions and removals."""
    if old is None or old == new or not totals.topics:
        return
    if new is None:
        totals.early.clear()
        return
    low, high = sorted((old, new))
    sign = 1 if new > old else -1

    def sent(row):
        return row[0].enrichment.sent_at

    for metric in parent.metrics:
        if not metric.topic_counts or metric.ended_at <= low or metric.started_at > high:
            continue
        check()
        rows = parent.rows[binary(metric.conversation_ref)]
        start = bisect_right(rows, low, key=sent)
        stop = bisect_right(rows, high, lo=start, key=sent)
        for i in range(start, stop):
            check()
            for topic in rows[i][0].enrichment.topic_entities.topics:
                totals.early[topic.taxonomy_id] += sign


def _apply_message(totals, message, sign, midpoint):
    at = message.sent_at
    day = totals.days.setdefault(at.date(), [Fraction(), 0])
    day[0] += sign * exact(message.sentiment.score)
    day[1] += sign
    if not day[1]:
        del totals.days[at.date()]
    totals.confidence += sign * exact(message.sentiment.confidence)
    for topic in message.topic_entities.topics:
        key = topic.taxonomy_id
        totals.topics[key] += sign
        if sign > 0:
            totals.labels[key] = topic.label
        if midpoint is not None and at <= midpoint:
            totals.early[key] += sign


def advance(db, owner, transition, graph, projection, check):
    """Apply the verifier's actual closures and inserts to the last sealed publication."""
    from app.analytics.graph_analysis_order import key

    from app.analytics.validation_receipt import RECEIPT_HEADER, content_stamp, matches_summary, reply_proof

    previous = db.execute("""SELECT generation_id,window_totals,reply_index FROM analysis_publications
        WHERE seq=? AND creator_account_id=? AND published=1""", (owner["basis"], owner["creator_account_id"])).fetchone()
    if previous is None or not previous[1]:
        return None
    parent = db.execute("""SELECT * FROM projection_generations
        WHERE generation_id=? AND creator_account_id=? AND status='active'""",
        (previous[0], owner["creator_account_id"])).fetchone()
    # Private staging can advance the epoch. Check the complete receipt for
    # this active parent and compare its proof with the exact bytes to edit.
    if (parent is None or not matches_summary(db, parent, content_stamp(db))
            or parent["startup_receipt"][RECEIPT_HEADER:] != reply_proof(previous[2])):
        return compute(db, owner, graph, projection, check)
    totals, _ = decode_totals(previous[1])
    old = totals.first + (totals.last - totals.first) / 2 if totals.first else None
    totals.first, totals.last = projection.window.start, projection.window.end
    midpoint = totals.first + (totals.last - totals.first) / 2 if totals.first else None
    _shift_midpoint(transition.parent, totals, old, midpoint, check)
    edits = []
    for chat in transition.touched:
        for sign, generation, rows, metric, changes in (
                (-1, previous[0], transition.parent.rows, transition.old, transition.deleted[chat]),
                (1, owner["generation_id"], graph.rows, transition.new, transition.added[chat].values())):
            check()
            if chat not in metric:
                continue
            coverage, ticks = db.execute("""SELECT coverage,response_ticks FROM selected_analysis_metrics
                WHERE generation_id=? AND conversation_ref=?""", (generation, chat)).fetchone()
            messages = rows[chat]
            edits.append((sign > 0, _latest(((item.enrichment.sent_at, source[4])
                for item, source in reversed(messages)), chat, coverage) if coverage else None))
            value = metric[chat]
            totals.count += sign * value.message_count
            response = totals.responses
            response.chats += sign
            response.turns += sign * value.turn_count
            response.opportunities += sign * value.response_opportunity_count
            response.replied += sign * value.responded_count
            response.ticks += sign * int(ticks)
            for change in changes:
                check()
                order = (instant(change["sent_at"]), change["stream_epoch"], change["source_seq"], change["message_id"])
                pos = bisect_left(messages, order, key=key)
                if pos == len(messages) or key(messages[pos]) != order:
                    raise ValueError("analysis_publication_message_invalid")
                _apply_message(totals, messages[pos][0].enrichment, sign, midpoint)
    if any(n < 0 for n in (*totals.early.values(), *totals.topics.values())):
        raise ValueError("analysis_publication_topic_invalid")
    totals.early = +totals.early
    totals.topics = +totals.topics
    totals.labels = {key: totals.labels[key] for key in totals.topics}
    if previous[2] is None or _legacy(previous[2]) or "reading" not in json.loads(parent["canonical_high_water_json"]):
        # Reconstruct missing or legacy keys from the verified graph.
        latest = []
        for chat, coverage in db.execute("""SELECT conversation_ref,coverage FROM selected_analysis_metrics
                WHERE generation_id=?""", (owner["generation_id"],)):
            check()
            latest.append(_latest(((item.enrichment.sent_at, source[4])
                for item, source in reversed(graph.rows[chat])), chat, coverage) if coverage else None)
        index = _encode_index(latest)
    else:
        index = _edit_index(previous[2], edits)
    return _encode_totals(totals, projection.conversation_metrics), index


def has_results(owner):
    """A missing pair permits legacy reads. A lone index violates the write contract."""
    if owner["window_totals"] is not None:
        return True
    if owner["reply_index"] is not None:
        raise ValueError("analysis_publication_results_invalid")
    return False


def verify(db, owner, projection, check):
    """Replay stored results from the independently checked intervals on full verification."""
    from app.analytics import summary_buckets
    from app.analytics.query_canonical import _published_chats

    if not has_results(owner):
        return
    generation, account = owner["generation_id"], owner["creator_account_id"]
    summaries = db.execute("""SELECT conversation_ref,summary FROM selected_analysis_metrics
                               WHERE generation_id=? ORDER BY chat_key""", (generation,))
    def checked():
        for row in summaries:
            check()
            yield row

    totals = summary_buckets.read(db, generation, account, checked(), projection.window)
    latest = []
    for chat, coverage, rows in _published_chats(db, generation, None, timestamp(totals.first), timestamp(totals.last)):
        check()
        latest.append(_latest(((instant(sent), binding) for binding, _, sent in rows),
                              chat, coverage, owner["legacy_coverage"]) if coverage else None)
    if (_encode_totals(totals, projection.conversation_metrics),
            _encode_index(latest, legacy=_legacy(owner["reply_index"]))) != (owner["window_totals"], owner["reply_index"]):
        raise ValueError("analysis_publication_results_invalid")


def _before_cutoff(db, question, newer, budget):
    """Re-evaluate at most one page of conversations with later observations."""
    from app.analytics.query_canonical import _published_chats

    plan = question.plan
    if newer > plan.page_size or plan.end != question.cutoff:
        return None
    generation = question.snapshot.generation_id
    end = timestamp(plan.end)
    chats = set()
    rows = db.execute("""SELECT conversation_ref,question,sent_at FROM selected_analysis_messages
        WHERE creator_account_id=? AND valid_to IS NULL AND generation_id=? AND sent_at>=?
        ORDER BY sent_at,message_id LIMIT ?""",
        (question.snapshot.account_ref, generation, end, plan.page_size + 1))
    for i, (chat, binding, sent) in enumerate(rows):
        budget.consume()
        if i >= plan.page_size or not binding or sent == end:
            return None
        if json.loads(binding)[0] != "system":
            chats.add(chat)
    if len(chats) != newer:
        return None

    def checked(messages):
        for binding, _, sent in messages:
            budget.consume()
            yield instant(sent), binding

    start = max(plan.start, question.retention_cutoff_exclusive + _TICK)
    restored = []
    for chat, coverage, messages in _published_chats(db, generation, tuple(chats), timestamp(start), end):
        budget.consume()
        latest = _latest(checked(messages), chat, coverage)
        if latest is None:
            return None
        if latest:
            restored.append(latest)
    return restored


def reply_page(db, question, after, budget, reading):
    """Seek matching keys, merging any bounded corrections before pagination."""
    read = getattr(db, "reply_index", None)
    if read is None or question.plan.filters.conversation_ref:
        return None
    if db.execute("PRAGMA user_version").fetchone()[0] < 49:
        return None
    row = db.execute("""SELECT seq FROM analysis_publications
        WHERE generation_id=? AND published=1 AND reply_index IS NOT NULL""",
        (question.snapshot.generation_id,)).fetchone()
    if not row:
        return None
    with read(row[0]) as fetch:
        def entry(layout, offset, i):
            budget.consume()
            return layout.unpack(fetch(offset + i * layout.size, layout.size))

        count, = entry(_COUNT, 0, 0)
        matches = _COUNT.size + _PREFIX.size * count

        def prefix(i):
            return entry(_PREFIX, _COUNT.size, i)

        def bisect(n, include):
            low, high = 0, n
            while low < high:
                mid = (low + high) // 2
                if include(mid):
                    low = mid + 1
                else:
                    high = mid
            return low

        start = max(_time(question.plan.start), _time(question.retention_cutoff_exclusive) + 1)
        evaluated = bisect(count, lambda i: -prefix(i)[0] >= start)
        _, through, unknown, total = prefix(evaluated-1) if evaluated else (0, _UNKNOWN, 0, 0)
        end = _time(question.plan.end)
        skip, newer, restored = 0, 0, []
        if evaluated and -prefix(0)[0] >= end:
            newer = bisect(evaluated, lambda i: -prefix(i)[0] >= end)
            restored = _before_cutoff(db, question, newer, budget)
            if restored is None:
                return None
            _, minimum, uncertain, skip = prefix(newer-1)
            unknown += sum(row[3] for row in restored) - uncertain
            # A cumulative minimum cannot be subtracted. If its witness may
            # have left the window, prove it survives or use the interval reader.
            if evaluated == newer:
                through = min((row[2] for row in restored), default=_UNKNOWN)
            elif minimum == through and len(restored) < newer and not any(r[2] == through for r in restored):
                if skip == total:
                    return None
                witness = entry(_MATCH, matches, skip)[1]
                budget.consume()
                coverage = db.execute("""SELECT coverage FROM selected_analysis_metrics
                    WHERE generation_id=? AND conversation_ref=?""",
                    (question.snapshot.generation_id, witness)).fetchone()
                if not coverage or _through(coverage[0]) != through:
                    return None
            evaluated += len(restored) - newer

        # Charge every represented conversation in addition to lookups and evidence.
        budget.consume(evaluated)
        offset = skip
        corrections = [row[:2] for row in restored if row[4]]
        matching = total - skip + len(corrections)
        if after is not None:
            marker = -_time(after.evidence_at), binary(after.conversation_ref)
            offset = max(skip, bisect(total, lambda i: entry(_MATCH, matches, i) <= marker))
            corrections = [key for key in corrections if key > marker]
        stop = min(total, offset + question.plan.page_size)
        keys = [entry(_MATCH, matches, i) for i in range(offset, stop)]
        refs = tuple(chat for _, chat in sorted(keys + corrections)[:question.plan.page_size])
        more = stop < total or len(keys) + len(corrections) > len(refs)
        if through > _PARTIAL and reading.confirmed_through:
            through = max(through, _time(utc_instant(reading.confirmed_through)))
        history = ("unknown" if through == _UNKNOWN else
                   "partial" if not reading.complete or question.selection_clipped_by_retention
                   or through < _time(question.cutoff)
                   else "complete")
        return refs, evaluated, unknown, matching, history, more
