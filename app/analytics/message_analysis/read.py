"""The one way to the analysis rows, and the values of the Summary that are added up from them."""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from fractions import Fraction
from typing import Any, Iterator, NamedTuple

from app.analytics.enrichment import EnrichmentStage
from app.analytics.message_analysis.position import at_head, continues, read_heads, read_position
from app.analytics.message_analysis.rows import DAY_US, ENTITY, MILLION, SENTIMENTS, STATE, TOPIC, microseconds, moment
from app.analytics.metrics import creator_metrics
from app.analytics.opaque_refs import account_ref
from app.analytics.summary_buckets import ConversationTotals, Responses, WindowTotals, rounded
from app.models.analytics import AnalyticsWindow, AnalyzerProvenance, CreatorMetrics, GraphProjectionSummary, WindowScope
from app.persistence.database import LocalSQLite


class MessageAnalysisUnavailable(RuntimeError):
    """The rows can't answer now. The reason is ``absent``, ``behind``, ``comparing``, ``filling`` or ``expired``."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"message_analysis_{reason}")
        self.reason = reason


class Progress(NamedTuple):
    """How much of the filler's pass is done, and how many messages have no row although they should."""

    filling: str | None
    done: int
    total: int
    waiting: int
    failed: int
    repairs: int


class AccountValues(NamedTuple):
    creator: CreatorMetrics
    graph: GraphProjectionSummary
    analyzers: list[AnalyzerProvenance]
    window: AnalyticsWindow


@contextmanager
def read_message_analysis(rows: LocalSQLite, messages: LocalSQLite, account: str, *, expired_at: datetime,
                          ) -> Iterator[MessageAnalysis]:
    """Hand out the rows of an account at the committed state of its messages, or refuse.

    Both files stay at that state until the block ends. Messages sent up to ``expired_at`` are never shown.
    """
    with rows.read_snapshot() as db, messages.read_snapshot() as source:
        position = read_position(db, account)
        if position is None:
            raise MessageAnalysisUnavailable("absent")
        if position["compared"] is not None:
            raise MessageAnalysisUnavailable("comparing")
        head = read_heads(source, account).get(account)
        if head is None or not at_head(position, head):
            raise MessageAnalysisUnavailable("behind")
        state = MessageAnalysis(db, account, position)
        if state.first is not None and state.first <= microseconds(expired_at):
            raise MessageAnalysisUnavailable("expired")
        yield state


def message_analysis_follows(rows: LocalSQLite, messages: LocalSQLite, account: str) -> bool:
    """Whether every change that was committed before this call has reached the rows of this account."""
    with rows.read_snapshot() as db:
        position = read_position(db, account)
    if position is None:
        return True
    with messages.read_snapshot() as source:
        head = read_heads(source, account).get(account)
        return (head is not None and position["compared"] is None and position["applied"] >= head.revision
                and continues(source, position, head))


class MessageAnalysis:
    """The rows of one account at one state of the messages."""

    def __init__(self, db, account: str, position) -> None:
        self._db, self._account, self._position = db, account, position
        self._account_no = position["account_no"]
        self.first, self.last = self._edge(0, "ASC"), self._edge(1 << 62, "DESC")

    def progress(self) -> Progress:
        found = dict(self._db.execute("SELECT failed,count(*) FROM message_analysis_missing WHERE account_no=? GROUP BY failed",
                                      (self._account_no,)).fetchall())
        position = self._position
        return Progress(position["filling"], position["fill_done"], position["fill_total"],
                        found.get(0, 0), found.get(1, 0), position["repairs"])

    def require_filled(self, start: int | None) -> None:
        """Refuse a period in which a message hasn't been looked at yet, or not with this version of the analyzers."""
        position = self._position
        if position["filling"] is not None and (position["fill_sent_at"] is None or start is None
                or start <= microseconds(datetime.fromisoformat(position["fill_sent_at"]))) or self.progress().waiting:
            raise MessageAnalysisUnavailable("filling")

    def account_values(self, stage: EnrichmentStage) -> AccountValues:
        """The values over all messages, from the account's own sums."""
        self.require_filled(None)
        db, account_no = self._db, self._account_no
        reference = account_ref(self._account)
        sums = db.execute("SELECT * FROM message_analysis_sums WHERE account_no=? AND scope=0", (account_no,)).fetchone()
        labels: dict[int, Counter] = {TOPIC: Counter(), ENTITY: Counter(), STATE: Counter()}
        for kind, name, count in db.execute("SELECT kind,name,mentions FROM message_analysis_label_sums WHERE account_no=? AND scope=0",
                                            (account_no,)):
            labels[kind][name] = count
        chats, people = db.execute("SELECT count(*),count(DISTINCT participant_ref) FROM message_analysis_chats WHERE account_no=?",
                                   (account_no,)).fetchone()
        subjects = {kind: (count, messages) for kind, count, messages in db.execute(
            "SELECT kind,count(*),sum(messages) FROM message_analysis_subjects WHERE account_no=? GROUP BY kind", (account_no,))}
        count, inbound, crossings, crossing_us, score = (
            sums[name] if sums else 0 for name in ("messages", "inbound", "crossings", "crossing_us", "score"))
        first, last = moment(self.first), moment(self.last)
        eligible = count + self._failed(None, None)
        coverage = round(count / eligible, 6) if eligible else None
        creator = creator_metrics(
            reference, chats, people, first, last, count, inbound, count - inbound,
            sums["inbound_runs"] if sums else 0, crossings,
            Counter({name: sums[name] for name in SENTIMENTS if sums and sums[name]}), labels[TOPIC], labels[ENTITY], labels[STATE],
            weighted_response_total=Fraction(crossing_us, MILLION), weighted_sentiment_total=Fraction(score, MILLION),
            coverage=coverage)
        samples = count, sum(labels[TOPIC].values()), count
        confidences = (sums[name] if sums else 0 for name in ("confidence", "topic_confidence", "state_confidence"))
        analyzers = [descriptor.model_copy(update=dict(
            analyzed_sample_count=count, eligible_sample_count=eligible, sample_coverage=coverage,
            mean_confidence=rounded(confidence, MILLION * n) if n else None,
            unavailable_reason=None if eligible else "no_eligible_samples"))
            for descriptor, n, confidence in zip(stage._descriptors, samples, confidences, strict=True)]
        return AccountValues(creator, _graph(reference, self._position["revision"], count, chats, people, subjects), analyzers,
                             AnalyticsWindow(scope=WindowScope.ALL_TIME, start=first, end=last))

    def window_totals(self, window: AnalyticsWindow) -> WindowTotals:
        """The values of a period, from the sums of its days and the rows at its ends."""
        # All time has the first and the last row as its ends, but a failed message can lie outside of them.
        ends = (None, None) if window.scope is WindowScope.ALL_TIME else (window.start, window.end)
        low, high = (None if end is None else microseconds(end) for end in ends)
        self.require_filled(low)
        totals = WindowTotals(failed=self._failed(low, high))
        count = self._db.execute("SELECT ifnull(sum(messages),0) FROM message_analysis_sums WHERE account_no=? AND scope=0",
                                 (self._account_no,)).fetchone()[0]
        totals.conversations = ConversationTotals(
            samples=count, coverage=round(count / (count + self._failed(None, None)), 6) if count else None, all_model=not count)
        first = None if self.first is None else self.first if low is None else self._edge(low, "ASC")
        last = None if self.last is None else self.last if high is None else self._edge(high, "DESC")
        if first is None or last is None or first > last:
            return totals
        # The days from start to stop count as a whole. Each part then adds messages, or takes away those outside the
        # period, whichever is less of its day.
        start, stop, parts = first // DAY_US, last // DAY_US + 1, []
        if last - first < DAY_US // 2:
            stop, parts = start, [(first, last, 1)]
        else:
            if first % DAY_US > DAY_US // 2:
                start += 1
                parts.append((first, start * DAY_US - 1, 1))
            else:
                parts.append((start * DAY_US, first - 1, -1))
            if last % DAY_US < DAY_US // 2:
                stop -= 1
                parts.append((stop * DAY_US, last, 1))
            else:
                parts.append((last + 1, stop * DAY_US - 1, -1))
        self._add_sums(totals, start, stop, parts)
        self._leave_out_earlier(totals.responses, first, last)
        totals.first, totals.last = moment(first), moment(last)
        lower, upper = window.start or totals.first, window.end or totals.last
        self._add_topics(totals, start, stop, parts, first, microseconds(lower + (upper - lower) / 2))
        return totals

    def _add_sums(self, totals: WindowTotals, start: int, stop: int, parts) -> None:
        found = self._db.execute("""SELECT key,messages,runs,inbound_runs,crossings,crossing_us,score,confidence
            FROM message_analysis_sums WHERE account_no=? AND scope=2 AND key>=? AND key<?""",
            (self._account_no, start, stop)).fetchall()
        for a, b, sign in parts:
            rows = self._db.execute(f"""SELECT at/{DAY_US},count(*),sum(previous_inbound IS NOT inbound),
                    sum(inbound AND previous_inbound IS NOT 1),sum(previous_inbound IS 1 AND NOT inbound),
                    sum(CASE WHEN previous_inbound IS 1 AND NOT inbound THEN since_previous_us ELSE 0 END),
                    sum(score),sum(confidence)
                FROM message_analysis WHERE account_no=? AND at BETWEEN ? AND ? GROUP BY 1""",
                (self._account_no, a, b))
            found += [(day, *(sign * value for value in values)) for day, *values in rows]
        days: dict[int, list[int]] = {}
        confidences, responses = 0, Responses()
        for day, messages, runs, inbound_runs, crossings, crossing_us, score, confidence in found:
            values = days.setdefault(day, [0, 0])
            values[0] += score
            values[1] += messages
            confidences += confidence
            responses.turns += runs
            responses.opportunities += inbound_runs
            responses.replied += crossings
            responses.ticks += crossing_us
        totals.days = {date(1970, 1, 1) + timedelta(days=day): (Fraction(score, MILLION), messages)
                       for day, (score, messages) in days.items()}
        totals.count = sum(messages for _, messages in days.values())
        totals.confidence, totals.responses = Fraction(confidences, MILLION), responses

    def _leave_out_earlier(self, responses: Responses, first: int, last: int) -> None:
        """The first message of each chat in the period starts anew, whatever came before the period."""
        runs, inbound_runs, crossings, crossing_us, chats = self._db.execute("""SELECT
                ifnull(sum(previous_inbound IS inbound),0),ifnull(sum(previous_inbound IS 1 AND inbound),0),
                ifnull(sum(previous_inbound IS 1 AND NOT inbound),0),
                ifnull(sum(CASE WHEN previous_inbound IS 1 AND NOT inbound THEN since_previous_us END),0),count(*)
            FROM message_analysis WHERE account_no=? AND at BETWEEN ? AND ?
                AND (previous_inbound IS NULL OR at-since_previous_us<?)""", (self._account_no, first, last, first)).fetchone()
        responses.turns += runs
        responses.opportunities += inbound_runs
        responses.replied -= crossings
        responses.ticks -= crossing_us
        responses.chats = chats

    def _add_topics(self, totals: WindowTotals, start: int, stop: int, parts, first: int, middle: int) -> None:
        """Count the topics of the period, and those of its first half for the trend."""
        db, account_no, split = self._db, self._account_no, middle // DAY_US
        for name, count, early in db.execute("""SELECT name,sum(mentions),sum(CASE WHEN key<? THEN mentions ELSE 0 END)
                FROM message_analysis_label_sums WHERE account_no=? AND scope=2 AND key>=? AND key<? AND kind=1 GROUP BY name""",
                (split, account_no, start, stop)):
            totals.topics[name] += count
            totals.early[name] += early

        def between(a, b):
            return db.execute("""SELECT s.category,count(*),sum(m.at<=?) FROM message_analysis m
                CROSS JOIN message_analysis_mentions x USING (place) CROSS JOIN message_analysis_subjects s USING (subject_no)
                WHERE m.account_no=? AND m.at BETWEEN ? AND ? AND s.kind=1 GROUP BY s.category""", (middle, account_no, a, b))

        for a, b, sign in parts:
            for name, count, early in between(a, b):
                totals.topics[name] += sign * count
                totals.early[name] += sign * early
        totals.topics = +totals.topics
        if start <= split < stop:
            for name, count, _ in between(split * DAY_US, middle):
                totals.early[name] += count
        totals.labels = dict(db.execute("SELECT category,label FROM message_analysis_subjects WHERE account_no=? AND kind=1",
                                        (account_no,)).fetchall())

    def _failed(self, low: int | None, high: int | None) -> int:
        """How many messages of a period have no values because their analysis failed."""
        return self._db.execute("SELECT count(*) FROM message_analysis_missing WHERE account_no=? AND failed AND at BETWEEN ? AND ?",
                                (self._account_no, low or 0, 1 << 62 if high is None else high)).fetchone()[0]

    def _edge(self, at: int, order: str) -> int | None:
        row = self._db.execute(f"""SELECT at FROM message_analysis WHERE account_no=? AND at{'>=' if order == 'ASC' else '<='}?
            ORDER BY at {order} LIMIT 1""", (self._account_no, at)).fetchone()
        return row and row[0]


def _graph(reference: str, revision: int, messages: int, chats: int, people: int, subjects: Any) -> GraphProjectionSummary:
    """The size of the relationship graph over the same messages."""
    topics, topic_uses = subjects.get(TOPIC, (0, 0))
    entities, entity_uses = subjects.get(ENTITY, (0, 0))
    nodes = dict(affect_state=messages, conversation=chats, engagement_state=messages, entity=entities,
                 message=messages, participant=people + 1 if messages else 0, topic=topics)
    edges = dict(contains=messages, expresses_affect=messages, has_engagement_state=messages, mentions_entity=entity_uses,
                 mentions_topic=topic_uses, participates_in=2 * chats, precedes=messages - people, received_by=messages, sent=messages)
    nodes, edges = ({key: count for key, count in values.items() if count} for values in (nodes, edges))
    return GraphProjectionSummary(account_ref=reference, source_revision=revision, node_count=sum(nodes.values()),
                                  edge_count=sum(edges.values()), node_counts_by_kind=nodes, edge_counts_by_relation=edges)
