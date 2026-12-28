"""The one way to the analysis rows, and the values that are added up from them."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from fractions import Fraction
from functools import cached_property
from hashlib import sha256
from statistics import median
from typing import Any, Iterator

from app.analytics.errors import AnalyticsError, CanonicalAccountNotFound, ProjectionUnavailable
from app.analytics.message_analysis.position import RESULT_RETENTION, at_head, continues, read_heads, read_position
from app.analytics.message_analysis.rows import (
    DAY_US, ENTITY, MILLION, SENTIMENTS, STATE, TOPIC, MessageAnalyzer, digest, microseconds, moment, reference,
)
from app.analytics.metrics import conversation_totals, creator_metrics, sample_coverage
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionLimitExceeded
from app.analytics.query_sql import bounded_sql
from app.analytics.summary_buckets import ConversationTotals, Responses, WindowTotals, rounded
from app.models.analytics import (
    AnalyticsWindow, AnalyzerProvenance, ConversationMetrics, CreatorMetrics, GraphProjectionSummary, WindowScope,
)
from app.persistence import sqlite_api
from app.persistence.database import LocalSQLite

# Later than any message.
NEVER = 1 << 62


class MessageAnalysisUnavailable(RuntimeError):
    """The rows can't answer now.

    ``absent``     the messages file doesn't have the account
    ``opening``    the analysis file isn't open yet
    ``behind``     a change of the messages hasn't reached the rows
    ``comparing``  the messages file was exchanged, and the rows are compared with it
    ``filling``    a message of the period isn't counted yet
    ``refused``    messages aren't counted, and the account may not analyze any
    ``expired``    a message that may no longer be shown hasn't been removed
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"message_analysis_{reason}")
        self.reason = reason

    def as_read_error(self) -> AnalyticsError:
        """Use the same availability for summaries and questions."""
        if self.reason == "absent":
            return CanonicalAccountNotFound()
        if self.reason == "refused":
            return ProjectionUnavailable(availability="error", reason_code="analytics_projection_not_admitted")
        if self.reason == "expired":
            return ProjectionUnavailable(reason_code="analytics_projection_expired")
        return ProjectionUnavailable(availability="building")


@contextmanager
def source_snapshot(database, budget=None):
    """Give every query on a pinned file the same deadline, including opening and closing witnesses."""
    if budget is None:
        with database.read_snapshot() as db:
            yield db
        return
    timeout = max(1, int(budget.remaining_seconds() * 1000))
    try:
        with database.read_snapshot(busy_timeout_ms=timeout) as db, bounded_sql(db, budget):
            yield db
    except sqlite_api.OperationalError:
        # A cold open can exhaust the deadline before the SQL progress handler exists.
        budget.check()
        raise


@contextmanager
def read_message_analysis(rows: LocalSQLite, messages: LocalSQLite, account: str, analyzer: MessageAnalyzer, *,
                          expired_at: datetime, admitted: Callable[[str], bool], budget=None) -> Iterator[MessageAnalysis]:
    """Hand out the rows of an account at the committed state of its messages, or refuse.

    Both files stay at that state until the block ends. Messages sent up to ``expired_at`` are never shown.
    """
    with source_snapshot(rows, budget) as db, source_snapshot(messages, budget) as source:
        head, position = read_heads(source, account).get(account), read_position(db, account)
        if head is None:
            raise MessageAnalysisUnavailable("absent")
        if position is not None and position["compared"] is not None:
            raise MessageAnalysisUnavailable("comparing")
        if position is None or not at_head(position, head):
            raise MessageAnalysisUnavailable("behind")
        state = MessageAnalysis(db, source, account, position, analyzer, admitted)
        if state.oldest <= microseconds(expired_at):
            raise MessageAnalysisUnavailable("expired")
        yield state


def message_analysis_follows(rows: LocalSQLite, messages: LocalSQLite, account: str, revision: int) -> bool:
    """Whether the rows of this account are complete at this revision of the messages or a later one.

    A change is listed at its last revision, so rows that have only some of the changes can keep one that was removed before.
    """
    with rows.read_snapshot() as db:
        position = read_position(db, account)
    if position is None:
        return True
    with messages.read_snapshot() as source:
        head = read_heads(source, account).get(account)
        return (head is not None and position["compared"] is None and continues(source, position, head)
                and position["applied"] == position["revision"] >= min(revision, head.revision))


class MessageAnalysis:
    """The rows of one account at one state of the messages.

    The values over all messages are named like those of a projection. Without a licence, messages that wait for their
    analysis lower the coverage like those whose analysis failed.
    """

    def __init__(self, db, messages, account: str, position, analyzer: MessageAnalyzer, admitted: Callable[[str], bool]) -> None:
        self._db, self._position, self._analyzer = db, position, analyzer
        self._account_no = position["account_no"]
        self.messages = messages
        self.account_ref, self.source_revision = account_ref(account), position["revision"]
        self.first, self.last = self._edge(0, "ASC"), self._edge(NEVER, "DESC")
        missing = db.execute("SELECT min(at) FROM message_analysis_missing WHERE account_no=?", (self._account_no,)).fetchone()[0]
        # The oldest message, with or without a row.
        self.oldest = min(NEVER if at is None else at for at in (self.first, missing))
        self.window = AnalyticsWindow(scope=WindowScope.ALL_TIME, start=moment(self.first), end=moment(self.last))
        self.counted_from = self._counted_from(lambda: admitted(account))

    def _counted_from(self, admitted: Callable[[], bool]) -> int:
        """The moment from which on every message has been counted by this version of the analyzers."""
        position, since = self._position, None
        waiting = self._db.execute("SELECT max(at) FROM message_analysis_missing WHERE account_no=? AND failed=0",
                                   (self._account_no,)).fetchone()[0]
        version = self._db.execute("SELECT config_digest FROM message_analysis_analyzers WHERE analyzer_no=?",
                                   (position["analyzer_no"],)).fetchone()
        renewed = version is None or version[0] != self._analyzer.config_digest
        filling = renewed or position["filling"] is not None
        if (filling or waiting is not None) and not admitted():
            if filling:
                raise MessageAnalysisUnavailable("refused")
            waiting = None
        if filling:
            if renewed or position["fill_sent_at"] is None:
                return NEVER
            # The filler goes by the text of the time, and that doesn't order the fractions of a second.
            since = (microseconds(datetime.fromisoformat(position["fill_sent_at"])) // MILLION + 1) * MILLION
        return max(since or 0, 0 if waiting is None else waiting + 1)

    def require_filled(self, start: int | None) -> None:
        """Refuse a period in which a message isn't counted yet."""
        if (start or 0) < self.counted_from:
            raise MessageAnalysisUnavailable("filling")

    def question_source(self, only):
        """Bound the answer by all retained messages, even those the analyzer could not read."""
        self.require_filled(None)
        due = None if self.oldest == NEVER else moment(self.oldest) + RESULT_RETENTION
        # The count follows a conversation filter. The retention deadline spans the whole account.
        if only:
            count = self._db.execute("""SELECT coalesce((SELECT s.messages
                FROM message_analysis_chats c JOIN message_analysis_sums s
                  ON c.account_no=s.account_no AND s.scope=1 AND s.key=c.chat_no
                WHERE c.account_no=?1 AND c.conversation_ref=?2), 0)
                + (SELECT count(*) FROM message_analysis_missing
                   WHERE account_no=?1 AND conversation_ref=?2)""",
                (self._account_no, digest(only))).fetchone()[0]
        else:
            count = self._sums["messages"] + self._missing
        return count, due, moment(self._position["expired_at"]), self._position["mark"].hex()

    def question_places(self, start, end, only, budget, *, activity):
        """Locate a candidate in each chat on the pinned message file.

        A chat can have just failed messages. Use the same time or conversation indexes on both
        sets, then leave sender attribution, message kinds and exact evidence to the source.
        """
        params = dict(account=self._account_no, start=microseconds(start), end=microseconds(end),
                      limit=budget.limits.max_records - budget.records_examined + 1)
        restrict = ""
        if only:
            params["chat"] = digest(only)
            restrict = " AND c.conversation_ref=:chat"
        # Activity must examine every message. Stop at the first one beyond the remaining
        # budget, before reading bodies or sorting a large canonical range.
        if activity and not only and self._db.execute("""
                SELECT 1 FROM message_analysis WHERE account_no=:account AND at BETWEEN :start AND :end
                UNION ALL SELECT 1 FROM message_analysis_missing
                WHERE account_no=:account AND at BETWEEN :start AND :end LIMIT 1 OFFSET :limit-1""",
                params).fetchone():
            raise QuestionLimitExceeded()
        # Seek by chat and time instead of sorting every message in a long conversation.
        hits = self._db.execute(f"""
            SELECT (SELECT place FROM message_analysis m WHERE m.chat_no=c.chat_no
                    AND m.at BETWEEN :start AND :end ORDER BY m.at DESC LIMIT 1) AS hit
            FROM message_analysis_chats c WHERE c.account_no=:account {restrict} AND hit IS NOT NULL
            UNION ALL SELECT max(place) FROM message_analysis_missing c
            WHERE c.account_no=:account {restrict} AND at BETWEEN :start AND :end
            GROUP BY conversation_ref LIMIT :limit""", params)
        places = [row[0] for row in hits]
        budget.consume(len(places))
        return places

    @property
    def heads(self) -> dict[str, Any]:
        """A marker that moves with everything a complete answer depends on, and the days until every message is counted."""
        counted = () if self.counted_from else (self._sums["messages"], self._missing)
        position = [self._position[name] for name in ("epoch", "revision", "analyzer_no", "repairs")]
        return dict(metrics=sha256(repr((self.account_ref, *position, *counted)).encode()).hexdigest(), counting=self._counting)

    @property
    def _counting(self) -> dict[str, Any] | None:
        """The first UTC day from which on every message is counted, and the tone of each day since then."""
        if not self.counted_from or self.counted_from == NEVER:
            return dict(counted_from=None, days=[]) if self.counted_from else None
        first = -(-self.counted_from // DAY_US)
        return dict(counted_from=moment(first * DAY_US).isoformat(), days=[
            dict(date=moment(day * DAY_US).isoformat(), sentiment_score=rounded(score, MILLION * count), message_count=count)
            for day, score, count in self._db.execute("""SELECT key,score,messages FROM message_analysis_sums
                WHERE account_no=? AND scope=2 AND key>=? ORDER BY key""", (self._account_no, first))])

    @cached_property
    def _sums(self) -> Any:
        row = self._db.execute("SELECT * FROM message_analysis_sums WHERE account_no=? AND scope=0", (self._account_no,)).fetchone()
        return Counter() if row is None else dict(row)

    @cached_property
    def _missing(self) -> int:
        return self._failed(None, None)

    @cached_property
    def _people(self) -> tuple[int, int]:
        return tuple(self._db.execute("SELECT count(*),count(DISTINCT participant_ref) FROM message_analysis_chats WHERE account_no=?",
                                      (self._account_no,)).fetchone())

    def _labels(self, scope: int) -> dict[int, dict[int, Counter]]:
        labels: dict[int, dict[int, Counter]] = defaultdict(lambda: {TOPIC: Counter(), ENTITY: Counter(), STATE: Counter()})
        for key, kind, name, count in self._db.execute(
                "SELECT key,kind,name,mentions FROM message_analysis_label_sums WHERE account_no=? AND scope=?", (self._account_no, scope)):
            labels[key][kind][name] = count
        return labels

    @cached_property
    def analyzers(self) -> list[AnalyzerProvenance]:
        """The analyzers, with what they have analyzed once every message is counted."""
        if self.counted_from:
            return list(self._analyzer.stage._descriptors)
        sums, count = self._sums, self._sums["messages"]
        eligible = count + self._missing
        topics = self._db.execute("SELECT ifnull(sum(mentions),0) FROM message_analysis_label_sums WHERE account_no=? AND scope=0 AND kind=1",
                                  (self._account_no,)).fetchone()[0]
        samples = (count, sums["confidence"]), (topics, sums["topic_confidence"]), (count, sums["state_confidence"])
        return [descriptor.model_copy(update=dict(
            analyzed_sample_count=count, eligible_sample_count=eligible, sample_coverage=sample_coverage(count, self._missing),
            mean_confidence=rounded(confidence, MILLION * n) if n else None,
            unavailable_reason=None if eligible else "no_eligible_samples"))
            for descriptor, (n, confidence) in zip(self._analyzer.stage._descriptors, samples, strict=True)]

    @cached_property
    def creator_metrics(self) -> CreatorMetrics | None:
        """The values over all messages, once every message is counted."""
        if self.counted_from:
            return None
        sums, labels, (chats, people) = self._sums, self._labels(0)[0], self._people
        count, inbound = sums["messages"], sums["inbound"]
        return creator_metrics(
            self.account_ref, chats, people, self.window.start, self.window.end, count, inbound, count - inbound,
            sums["inbound_runs"], sums["crossings"], _sentiments(sums), labels[TOPIC], labels[ENTITY], labels[STATE],
            weighted_response_total=Fraction(sums["crossing_us"], MILLION), weighted_sentiment_total=Fraction(sums["score"], MILLION),
            missing=self._missing)

    @cached_property
    def conversation_metrics(self) -> list[ConversationMetrics]:
        """The values of each chat over all its counted messages."""
        db, own, labels = self._db, (self._account_no,), self._labels(1)
        missing = dict(db.execute("SELECT conversation_ref,count(*) FROM message_analysis_missing WHERE account_no=? GROUP BY 1", own).fetchall())
        times = {chat: values for chat, *values in db.execute("""SELECT chat_no,min(at),max(at),max(since_previous_us)
            FROM message_analysis WHERE +account_no=? GROUP BY chat_no""", own)}
        delays: dict[int, list[int]] = defaultdict(list)
        for chat, delay in db.execute("""SELECT chat_no,since_previous_us FROM message_analysis
                WHERE +account_no=? AND previous_inbound IS 1 AND NOT inbound""", own):
            delays[chat].append(delay)
        found = []
        for sums in db.execute("""SELECT s.*,c.conversation_ref,c.participant_ref FROM message_analysis_sums s
                JOIN message_analysis_chats c ON c.chat_no=s.key WHERE s.account_no=? AND s.scope=1 ORDER BY c.conversation_ref""", own):
            chat, count, inbound, replies = sums["key"], sums["messages"], sums["inbound"], delays[sums["key"]]
            first, last, silence = times[chat]
            found.append(conversation_totals(
                self.account_ref, reference("conversation", sums["conversation_ref"]), reference("participant", sums["participant_ref"]), 0,
                moment(first), moment(last), count, inbound, count - inbound, sums["runs"], sums["inbound_runs"], sums["crossings"],
                Fraction(sums["crossing_us"], MILLION), Fraction(median(replies)) / MILLION if replies else None,
                None if silence is None else Fraction(silence, MILLION), Fraction(sums["score"], MILLION * count), _sentiments(sums),
                *labels[chat].values(), missing=missing.get(sums["conversation_ref"], 0)))
        return found

    @cached_property
    def graph(self) -> GraphProjectionSummary | None:
        """The size of the relationship graph over all messages, once every message is counted."""
        if self.counted_from:
            return None
        messages, (chats, people) = self._sums["messages"], self._people
        subjects = """SELECT count(*),ifnull(sum(messages),0) FROM message_analysis_subjects
            WHERE account_no=? AND kind=?"""
        topics, topic_uses = self._db.execute(subjects, (self._account_no, TOPIC)).fetchone()
        entities, entity_uses = self._db.execute(subjects, (self._account_no, ENTITY)).fetchone()
        nodes = dict(affect_state=messages, conversation=chats, engagement_state=messages, entity=entities,
                     message=messages, participant=people + 1 if messages else 0, topic=topics)
        edges = dict(contains=messages, expresses_affect=messages, has_engagement_state=messages, mentions_entity=entity_uses,
                     mentions_topic=topic_uses, participates_in=2 * chats, precedes=messages - people, received_by=messages, sent=messages)
        nodes, edges = ({key: count for key, count in values.items() if count} for values in (nodes, edges))
        return GraphProjectionSummary(
            account_ref=self.account_ref, source_revision=self.source_revision, node_count=sum(nodes.values()),
            edge_count=sum(edges.values()), node_counts_by_kind=nodes, edge_counts_by_relation=edges)

    @cached_property
    def _conversations(self) -> ConversationTotals:
        """The coverage of the chats, each weighted by its counted messages."""
        count, covered = self._sums["messages"], self._sums["messages"]
        if self._missing:
            for messages, missing in self._db.execute("""SELECT s.messages,m.missing
                    FROM (SELECT conversation_ref,count(*) AS missing FROM message_analysis_missing WHERE account_no=?1 GROUP BY 1) m
                    JOIN message_analysis_chats c ON c.account_no=?1 AND c.conversation_ref=m.conversation_ref
                    JOIN message_analysis_sums s ON s.account_no=?1 AND s.scope=1 AND s.key=c.chat_no""", (self._account_no,)):
                covered -= messages * (1 - sample_coverage(messages, missing))
        return ConversationTotals(samples=count, coverage=round(covered / count, 6) if count else 0.0 if self._missing else None,
                                  all_model=not count and not self.counted_from)

    def window_totals(self, window: AnalyticsWindow) -> WindowTotals:
        """The values of a period, from the sums of its days and the rows at its ends."""
        # All time has the first and the last row as its ends, but a failed message can lie outside of them.
        ends = (None, None) if window.scope is WindowScope.ALL_TIME else (window.start, window.end)
        low, high = (None if end is None else microseconds(end) for end in ends)
        self.require_filled(low)
        totals = WindowTotals(failed=self._failed(low, high), conversations=self._conversations)
        first = None if self.first is None else self.first if low is None else self._edge(low, "ASC")
        last = None if self.last is None else self.last if high is None else self._edge(high, "DESC")
        if first is None or last is None or first > last:
            return totals
        # The days from start to stop count as a whole. Each part then adds messages, or takes away those outside the
        # period, whichever is less of its day.
        start, stop, parts = first // DAY_US, last // DAY_US + 1, []
        whole = first == self.first and last == self.last
        if not whole and last - first < DAY_US // 2:
            stop, parts = start, [(first, last, 1)]
        elif not whole:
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
        if whole:
            # Every chat starts in the window, so its first turn is already correct in the day sums.
            totals.responses.chats = self._people[0]
        else:
            self._leave_out_earlier(totals.responses, first, last)
        totals.first, totals.last = moment(first), moment(last)
        lower, upper = window.start or totals.first, window.end or totals.last
        self._add_topics(totals, start, stop, parts, microseconds(lower + (upper - lower) / 2))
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

    def _add_topics(self, totals: WindowTotals, start: int, stop: int, parts, middle: int) -> None:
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
        """How many messages of a counted period have no values."""
        return self._db.execute("SELECT count(*) FROM message_analysis_missing WHERE account_no=? AND at BETWEEN ? AND ?",
                                (self._account_no, low or 0, NEVER if high is None else high)).fetchone()[0]

    def _edge(self, at: int, order: str) -> int | None:
        row = self._db.execute(f"""SELECT at FROM message_analysis WHERE account_no=? AND at{'>=' if order == 'ASC' else '<='}?
            ORDER BY at {order} LIMIT 1""", (self._account_no, at)).fetchone()
        return row and row[0]


def _sentiments(sums: Any) -> Counter:
    return Counter({name: sums[name] for name in SENTIMENTS if sums[name]})
