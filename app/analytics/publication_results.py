"""Exact window totals and ordered latest replies carried by a publication."""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
import json
from struct import Struct

from app.analytics.graph_analysis_facts import binary, instant, timestamp
from app.analytics.query_contracts import utc_instant
from app.analytics.summary_buckets import Responses, WindowTotals, exact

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


def _through(raw):
    evidence = json.loads(raw)
    if evidence is None:
        return _UNKNOWN
    if evidence["state"] != "complete" or any(evidence[key] is None for key in
            ("inventory_ended_at", "closed_at", "history_started_at", "head_reconciled_through")):
        return _PARTIAL
    as_of = utc_instant(evidence["as_of"])
    return _time(as_of) if utc_instant(evidence["head_reconciled_through"]) >= as_of else _PARTIAL


def _latest(rows, chat, coverage):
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
        return -_time(sent), chat, _through(coverage), unknown, not unknown and role == "participant"
    return ()


def _encode_index(latest):
    if None in latest:
        return None
    prefixes, matches = bytearray(), bytearray()
    unknown, through = 0, (1 << 63) - 1
    for sent, chat, coverage, uncertain, match in sorted(row for row in latest if row):
        through = min(through, coverage)
        unknown += uncertain
        if match:
            matches.extend(_MATCH.pack(sent, chat))
        prefixes.extend(_PREFIX.pack(sent, through, unknown, len(matches) // _MATCH.size))
    return _COUNT.pack(len(prefixes) // _PREFIX.size) + prefixes + matches


def _encode_totals(totals):
    return json.dumps([[(day.isoformat(), str(score), n) for day, (score, n) in sorted(totals.days.items())],
                       str(totals.confidence), totals.topics, totals.labels, totals.early, vars(totals.responses),
                       totals.count, timestamp(totals.first), timestamp(totals.last)],
                      sort_keys=True, separators=(",", ":"))


def decode_totals(raw):
    days, confidence, topics, labels, early, responses, count, first, last = json.loads(raw)
    return WindowTotals({date.fromisoformat(d): [Fraction(score), n] for d, score, n in days},
                        Fraction(confidence), Counter(topics), labels, Counter(early),
                        Responses(**responses), count, instant(first), instant(last))


def compute(db, owner, graph, projection, check):
    """Fold verified ordered inputs once, before the generation can be activated."""
    generation = owner["generation_id"]
    coverage = dict(db.execute("""SELECT conversation_ref,coverage FROM selected_analysis_metrics
                                  WHERE generation_id=?""", (generation,)))
    latest = []
    window = projection.window
    totals = WindowTotals(first=window.start, last=window.end)
    midpoint = window.start + (window.end - window.start) / 2 if window.start else None
    scores, confidence = defaultdict(Counter), Counter()
    for metric in projection.conversation_metrics:
        check()
        chat = binary(metric.conversation_ref)
        rows = graph.rows[chat]
        latest.append(_latest(((item.enrichment.sent_at, key[4]) for item, key in reversed(rows)),
                              chat, coverage[chat]) if coverage[chat] else None)
        previous = None
        for index, (item, _) in enumerate(rows):
            if index % 256 == 0:
                check()
            message = item.enrichment
            at = message.sent_at
            scores[at.date()][message.sentiment.score] += 1
            confidence[message.sentiment.confidence] += 1
            inbound = message.direction.value == 'inbound'
            if previous is not None and previous[1] and not inbound:
                totals.responses.ticks += (at - previous[0]) // _TICK
            previous = at, inbound
            for topic in message.topic_entities.topics:
                key = topic.taxonomy_id
                totals.labels[key] = topic.label
                totals.topics[key] += 1
                if at <= midpoint:
                    totals.early[key] += 1
        totals.responses.chats += 1
        totals.responses.turns += metric.turn_count
        totals.responses.opportunities += metric.response_opportunity_count
        totals.responses.replied += metric.responded_count
        totals.count += metric.message_count
    totals.days = {day: [sum(exact(s)*n for s, n in values.items()), values.total()]
                   for day, values in scores.items()}
    totals.confidence = sum(exact(s)*n for s, n in confidence.items())
    return _encode_totals(totals), _encode_index(latest)


def verify(db, owner, projection, check):
    """Replay stored results from the independently checked intervals on full verification."""
    from app.analytics import summary_buckets
    from app.analytics.query_canonical import _published_chats

    if owner["window_totals"] is None:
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
        latest.append(_latest(((instant(sent), binding) for binding, _, sent in rows), chat, coverage)
                      if coverage else None)
    if (_encode_totals(totals), _encode_index(latest)) != (owner["window_totals"], owner["reply_index"]):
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


def reply_page(db, question, after, budget):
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
        history = ("unknown" if through == _UNKNOWN else
                   "partial" if question.selection_clipped_by_retention or through < _time(question.cutoff)
                   else "complete")
        return refs, evaluated, unknown, matching, history, more
