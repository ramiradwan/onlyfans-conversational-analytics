"""Synthetic accounts whose messages change through the app's own code, and an independent analysis of them."""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from copy import copy, deepcopy
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from itertools import pairwise
import json
from math import inf
from random import Random
from shutil import copyfile
from statistics import median
from uuid import UUID, uuid4, uuid5

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.database import ProjectionsDatabase
from app.analytics.message_analysis.follow import MessageAnalysisWorker
from app.analytics.message_analysis.position import EXPIRY_MARGIN_US, RESULT_RETENTION
from app.analytics.message_analysis.read import MessageAnalysisUnavailable, read_message_analysis
from app.persistence.deletion_scope import DAY_US, microseconds, moment
from app.analytics.message_analysis.rows import MILLION, MessageAnalyzer, digest, read_rows
from app.analytics.opaque_refs import REF_PREFIXES, account_ref, conversation_ref, message_ref
from app.analytics.query_facts import imported_history_kind
from app.models.analytics import AnalyticsProjection
from app.persistence.database import CanonicalSQLite
from app.persistence.history import HistoryRepository, StreamKey
from app.persistence.migrations import MigrationRunner
from app.persistence.retention import CreatorVaultRetention
from app.protocol import AGENT_TO_BRAIN_ADAPTER
from app.services.insights_service import _analytics_update
from tests.kept_connections import connections_kept
from tests.summary_oracle import summary_from_export

NOW = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)
NAMESPACE = UUID("40000000-0000-4000-8000-000000000001")
OPENINGS = "hello there", "hey", "okay", "thanks a lot", "no problem at all", "i was wondering", "great", "sorry for the delay"
MIDDLES = ("the photo from yesterday looked great", "can you send the video tomorrow", "what is the price of the set",
           "i will check my calendar today", "there was an error with the link", "i am happy with the last upload",
           "it is not good that the file did not open", "a tip is on the way", "i cannot open it on this phone")
ENDINGS = "", "", " #weekend", " #music and more #music", " it was $25", " as @sample{n} said", " see https://example.test/{n}"


def stamp(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


class Account:
    def __init__(self, name: str) -> None:
        self.name, self.sequence = name, 1
        installation, stream = uuid5(NAMESPACE, name + "-installation"), uuid5(NAMESPACE, name + "-stream")
        self.key = StreamKey(name, installation, stream)
        self.identity = {"connection_id": str(uuid4()), "fencing_token": "fence", "creator_account_id": name,
                         "agent_installation_id": str(installation), "agent_stream_id": str(stream)}

    def frame(self, kind: str, document: dict):
        return AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps({
            "type": kind, "protocol_version": "2", "message_id": str(uuid4()), "payload": {**self.identity, **document}})).payload


def keep(database, path) -> None:
    """Copy a file that no connection has open. The last one has moved the whole log into it."""
    with database.exclusive_lifecycle(database.path):
        copyfile(database.path, path)


def without_flushing(database) -> None:
    """Leave writing to the disk to the system. A process that ends loses nothing by that, only a power failure would."""
    class Unflushed(type(database)):
        def connect(self, **options):
            connection = super().connect(**options)
            connection.execute("PRAGMA synchronous=OFF")
            return connection

    # A copy of the database opens its own connections too.
    database.__class__ = Unflushed


class Analyzer(MessageAnalyzer):
    """The app's analyzer, which gets no answer for messages that end like this."""

    def __init__(self, unlucky: str | None = None) -> None:
        super().__init__()
        self.unlucky, self.tried = unlucky, []

    def fails(self, text: str) -> bool:
        return self.unlucky is not None and text.endswith(self.unlucky)

    def __call__(self, account, message):
        row = super().__call__(account, message)
        if self.fails(message["text"]):
            self.tried.append(message["message_id"])
            raise ValueError("no answer")
        return row


class World:
    """The two files, the app's writers, a clock and the worker under test."""

    def __init__(self, folder, accounts=("first",), *, seed=1, archive=False, working_days=90,
                 now=NOW, catalogs=(None, None), unlucky=None) -> None:
        self.random, self.now, self.archive, self.catalogs = Random(seed), now, archive, catalogs
        self.working_days = working_days
        self.analyzer = Analyzer(unlucky)
        self.accounts = [Account(name) for name in accounts]
        self.number, self.admitted = 0, True
        self.open(folder)
        for account in self.accounts:
            self.connect(account)

    def open(self, folder) -> None:
        self.folder, self.is_open = folder, False
        self.messages = CanonicalSQLite(folder / "canonical.sqlite3")
        without_flushing(self.messages)
        MigrationRunner(self.messages, migrations_dir=self.catalogs[0]).run()
        self.rows = ProjectionsDatabase(folder / "analytics-projections.sqlite3", migrations_dir=self.catalogs[1])
        without_flushing(self.rows)
        self.history = HistoryRepository(self.messages)
        self.retention = CreatorVaultRetention(self.messages, clock=lambda: self.now)
        self.worker = self.new_worker()

    def copy(self, folder) -> World:
        """The same accounts in files of their own."""
        folder.mkdir()
        for database in (self.messages, self.rows):
            keep(database, folder / database.path.name)
        other = copy(self)
        other.random, other.accounts = Random(self.number), deepcopy(self.accounts)
        other.analyzer = Analyzer(self.analyzer.unlucky)
        other.open(folder)
        return other

    def new_worker(self) -> MessageAnalysisWorker:
        return MessageAnalysisWorker(self.messages, self.rows, self.analyzer, lambda account: self.admitted, lambda: self.now)

    @contextmanager
    def opened(self):
        """Keep the connections open, as the app does."""
        if self.is_open:
            yield
            return
        with connections_kept():
            self.is_open = True
            try:
                yield
            finally:
                self.is_open = False

    def follow(self, limit=10_000) -> int:
        """Let the worker finish, or do at most this many groups."""
        with self.opened():
            for steps in range(limit):
                if self.worker.step() is None:
                    return steps
        assert limit < 10_000, "the worker doesn't come to rest"
        return limit

    def connect(self, account: Account) -> None:
        """An empty snapshot opens the stream."""
        snapshot = {"snapshot_id": str(uuid4())}
        for write, document in ((self.history.begin_snapshot, dict(
                frame_kind="begin", through_seq=1, chunk_count=0, max_frame_bytes=524288,
                record_counts=dict(chats=0, messages=0, coverage_evidence=0))),
                (self.history.commit_snapshot, dict(frame_kind="commit", chunk_count=0))):
            result = write(account.key, account.frame("ingest.snapshot", {**snapshot, **document}))
            assert result.status == "accepted", result
        if self.working_days == 30:
            with self.messages.transaction() as db:
                assert db.execute("UPDATE archive_policies SET working_days=30 WHERE creator_account_id=?",
                                  (account.name,)).rowcount == 1
        if self.archive:
            self.retention.set_policy(account.name, "finite", finite_horizon_days=365, creator_action_ref="archive")

    def send(self, account: Account, change: dict) -> None:
        result = self.history.commit_delta(account.key, account.frame("ingest.delta", dict(
            event_id=str(uuid4()), source_seq=account.sequence + 1, acquisition_origin="passive", change=change)))
        assert result.status == "accepted", result
        account.sequence += 1

    def text(self) -> str:
        random = self.random
        return f"{random.choice(OPENINGS)}, {random.choice(MIDDLES)}{random.choice(ENDINGS)}".replace("{n}", str(random.randrange(60)))

    def add_chat(self, account: Account) -> str:
        self.number += 1
        self.send(account, dict(type="chat.upsert", chat=dict(record_kind="full", chat_id=f"chat-{self.number}",
            platform_user_id=f"person-{self.number}", display_name="Sample", updated_at=stamp(self.now))))
        return f"chat-{self.number}"

    def add_message(self, account: Account, chat: str, when: datetime, *, inbound=True, text=None, kind=None, message_id=None) -> str:
        self.number += 1
        message_id = message_id or f"message-{self.number}"
        value = dict(message_id=message_id, chat_id=chat, text=text or self.text(), sent_at=stamp(when),
                     sender_platform_user_id="person" if inbound else account.name, direction="inbound" if inbound else "outbound")
        self.send(account, dict(type="message.upsert", message=value | ({"event_kind": event_kind(chat, kind, self.number)} if kind else {})))
        return message_id

    def fill(self, account: Account, messages: int, chats: int, *, days=None) -> None:
        with self.opened():
            names = [self.add_chat(account) for _ in range(chats)]
            for _ in range(messages):
                self.add_message(account, self.random.choice(names), self.moment(days or (100 if self.archive else 29)),
                                 inbound=self.random.random() < 0.6)

    def moment(self, days: float) -> datetime:
        when = self.now - timedelta(seconds=self.random.uniform(0, days * 86_400))
        return when.replace(microsecond=when.microsecond // 1000 * 1000)

    def pick(self, account: Account, table="account_messages"):
        with self.messages.read() as db:
            count = db.execute(f"SELECT count(*) FROM {table} WHERE creator_account_id=? AND is_deleted=0", (account.name,)).fetchone()[0]
            return db.execute(f"SELECT * FROM {table} WHERE creator_account_id=? AND is_deleted=0 ORDER BY rowid LIMIT 1 OFFSET ?",
                              (account.name, self.random.randrange(count))).fetchone() if count else None

    def age_changes(self, account: Account, *, keep=0) -> None:
        """Advance the mark horizon, leaving the last keep revisions in reach."""
        with self.messages.transaction() as db:
            db.execute("INSERT INTO canonical_change_requests VALUES (?,'account','')", (account.name,))
            db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+? WHERE creator_account_id=?",
                       (20_000 - keep, account.name))

    def cut(self) -> int:
        if not self.archive and self.working_days == 30:
            return microseconds(self.now - timedelta(days=30))
        return microseconds(self.now - RESULT_RETENTION) + EXPIRY_MARGIN_US

    @contextmanager
    def read(self, account: Account):
        with read_message_analysis(self.rows, self.messages, account.name, self.analyzer, now=self.now,
                                   admitted=lambda name: self.admitted) as values:
            yield values


class Changes:
    """Random changes of every kind the app has."""

    WEIGHTS = dict(arrive=30, late=20, new_chat=3, edit_kind=8, platform_delete=6, delete_message=6, platform_delete_chat=1,
                   delete_conversation=2, delete_participant=1, expire=8, rename=3, age_changes=5, bring_back=8)

    def __init__(self, world: World) -> None:
        self.world, self.random, self.made, self.removed = world, world.random, Counter(), []
        self.first = self.random.sample(list(self.WEIGHTS), len(self.WEIGHTS))

    def step(self) -> str:
        """Every kind comes early once, in any order."""
        name = self.random.choices(list(self.WEIGHTS), self.WEIGHTS.values())[0]
        if self.first and self.random.random() < 0.5:
            name = self.first[-1]
        account = self.random.choice(self.world.accounts)
        if self.world.pick(account) is None:
            name = "arrive"
        made = getattr(self, name)(account) is None
        self.made[name] += made
        if made and self.first and name == self.first[-1]:
            self.first.pop()
        elif self.first:
            self.first.insert(0, self.first.pop())
        return name

    def _chat(self, account) -> str:
        found = self.world.pick(account, "account_chats")
        return found["chat_id"] if found else self.world.add_chat(account)

    def arrive(self, account):
        self.world.add_message(account, self._chat(account), self.world.now, inbound=self.random.random() < 0.5)

    def late(self, account):
        """Also at the same moment as another message."""
        when = datetime.fromisoformat(self.world.pick(account)["sent_at"]) if self.random.random() < 0.4 else self.world.moment(
            95 if self.world.archive else 29)
        self.world.add_message(account, self._chat(account), when, inbound=self.random.random() < 0.5)

    def new_chat(self, account):
        self.world.add_chat(account)

    def edit_kind(self, account):
        """The one change the app allows on a stored message. It can also turn a message into a system entry."""
        row = self.world.pick(account)
        if row["lifecycle_origin"] != "ordinary":
            return False
        self.world.add_message(
            account, row["chat_id"], datetime.fromisoformat(row["sent_at"]), text=row["text"], inbound=row["direction"] == "inbound",
            message_id=row["message_id"], kind="non_message_event" if self.random.random() < 0.4 else "human_message")

    def _remember(self, row):
        self.removed.append((row["creator_account_id"], row["chat_id"], row["direction"]))
        return row

    def platform_delete(self, account):
        row = self._remember(self.world.pick(account))
        self.world.send(account, dict(type="message.delete", chat_id=row["chat_id"], message_id=row["message_id"]))

    def platform_delete_chat(self, account):
        self.world.send(account, dict(type="chat.delete", chat_id=self._chat(account)))

    def delete_message(self, account):
        self.world.retention.delete_message(account.name, self._remember(self.world.pick(account))["message_id"])

    def delete_conversation(self, account):
        row = self._remember(self.world.pick(account))
        self.world.retention.delete_conversation(account.name, row["chat_id"])

    def delete_participant(self, account):
        chat = self.world.pick(account, "account_chats")
        self.world.retention.delete_participant(account.name, chat["platform_user_id"] or f"placeholder:{chat['chat_id']}")

    def expire(self, account):
        """A sweep removes what is due in one or more transactions, and may be interrupted between them."""
        self.world.now += timedelta(seconds=self.random.uniform(60, 7_200), days=self.random.choice((0, 0, 3)))
        for each in self.world.accounts:
            finished = False
            while not finished and self.random.random() < 0.9:
                finished = self.world.retention.enforce_within(each.name, self.random.choice((0, inf)))[1]
                self.made["unfinished_sweep"] += not finished
                if self.random.random() < 0.3:
                    self.world.follow(self.random.randrange(1, 4))

    def rename(self, account):
        """A chat turns out to be another person's, or the same person's as another chat."""
        chat, other = self._chat(account), self.world.pick(account, "account_chats")
        person = other["platform_user_id"] if self.random.random() < 0.6 else None
        with self.world.messages.transaction() as db:
            db.execute("UPDATE account_chats SET platform_user_id=? WHERE creator_account_id=? AND chat_id=?", (person, account.name, chat))

    def age_changes(self, account):
        self.world.age_changes(account, keep=self.random.randrange(3))

    def bring_back(self, account):
        """The creator imports a new message in a chat that lost one."""
        found = [entry for entry in self.removed if entry[0] == account.name]
        if not self.world.archive or not found:
            return False
        name, chat, direction = self.random.choice(found)
        with self.world.messages.read() as db:
            if db.execute("SELECT 1 FROM account_chats WHERE creator_account_id=? AND chat_id=? AND is_deleted", (name, chat)).fetchone():
                return False
        self.world.now += timedelta(seconds=1)
        self.world.retention.import_message(
            name, action_ref=str(uuid4()), conversation=dict(chat_id=chat, platform_user_id="person-back"),
            message=dict(message_id=f"import-{self.made['bring_back']}", chat_id=chat, sender_platform_user_id="person",
                         text=self.world.text(), sent_at=stamp(self.world.now), direction=direction))


def event_kind(chat: str, kind: str, number: int) -> dict:
    return {"schema": "connector-history-kind/v1", "mapping_version": "onlyfans-event-kind/0.2.0", "evidence_standard": "client-parity",
            "evidence_state": "supported", "client_pin_set_version": "onlyfans-client-parity-pins/2026-10-04.1", "kind": kind,
            "rule_id": {"human_message": "CP-H1", "non_message_event": "CP-S1"}[kind], "source_kind_evidence": {"availability": "available"},
            "context": {"account_id": "synthetic", "generation_id": str(number), "method": "GET", "conversation_id": chat,
                        "endpoint": "/api2/v2/chats/{id}/messages", "surface": "native-rest-message-page"}}


def published(world: World, account: Account) -> tuple[AnalyticsProjection, list[tuple[str, int]]]:
    """The full analysis of the messages that are to be shown, and the chat and time of each one whose analysis fails."""
    from app.analytics.graph_export import export_account

    model = HistoryAnalyticsSource(world.history).account_read_model(account.name)
    failed = []
    for chat, conversation in model.conversations.items():
        answered = [message for message in conversation["messages"] if not world.analyzer.fails(message["text"])]
        failed += [(conversation_ref(account.name, chat), microseconds(datetime.fromisoformat(message["sent_at"])))
                   for message in conversation["messages"]
                   if message not in answered and imported_history_kind(message.get("event_kind"), chat) != "system"]
        conversation["messages"] = [message | dict(source_ordinal=number) for number, message in enumerate(answered)]
    projection = export_account(account.name, model, cutoff=moment(world.cut())).projection
    failed = [(chat, at) for chat, at in failed if at > world.cut()]
    return _with_failed(projection, failed), failed


def _with_failed(projection: AnalyticsProjection, failed: list[tuple[str, int]]) -> AnalyticsProjection:
    """Failed messages count as eligible ones in their chat and in the account, and averages are rounded once.

    A generation adds up the averages of an account from the rounded averages of its chats.
    """
    messages, chats, lost = projection.message_enrichments, defaultdict(list), Counter(chat for chat, _ in failed)
    for message in messages:
        chats[message.conversation_ref].append(message)
    confidences = ([message.sentiment.confidence for message in messages],
                   [topic.confidence for message in messages for topic in message.topic_entities.topics],
                   [message.engagement.confidence for message in messages])
    return projection.model_copy(update=dict(
        creator_metrics=_metrics_with_failed(projection.creator_metrics, messages, len(failed)),
        conversation_metrics=[_metrics_with_failed(metrics, chats[metrics.conversation_ref], lost[metrics.conversation_ref])
                              for metrics in projection.conversation_metrics],
        analyzers=[analyzer.model_copy(update=dict(
            eligible_sample_count=len(messages) + len(failed), sample_coverage=_coverage(len(messages), len(failed)),
            mean_confidence=_average(list(map(_millionths, values))), unavailable_reason=None if messages or failed else "no_eligible_samples"))
            for analyzer, values in zip(projection.analyzers, confidences, strict=True)]))


def _metrics_with_failed(metrics, messages, lost: int):
    replies = [microseconds(after.sent_at) - microseconds(before.sent_at) for before, after in pairwise(messages)
               if before.conversation_ref == after.conversation_ref and (before.direction, after.direction) == ("inbound", "outbound")]
    values = dict(average_sentiment_score=_average([_millionths(message.sentiment.score) for message in messages]),
                  average_response_seconds=_average(replies),
                  provenance=metrics.provenance.model_copy(update=dict(sample_coverage=_coverage(len(messages), lost))))
    if hasattr(metrics, "median_response_seconds"):
        values["median_response_seconds"] = _average([Fraction(median(replies))]) if replies else None
    return metrics.model_copy(update=values)


def expected_summary(projection: AnalyticsProjection, failed: list[tuple[str, int]], start, end) -> dict:
    """The Summary of the full analysis, with the failed messages of the period as eligible ones."""
    found = summary_from_export(projection, start, end).model_dump()
    slices, analyzed = found["slice_provenance"], found["slice_provenance"]["topics"]["sample_count"]
    lost = sum((start is None or at >= microseconds(start)) and (end is None or at <= microseconds(end)) for _, at in failed)
    for provenance in (found["sentiment_trend"]["provenance"], found["sentiment_trend"]["range_provenance"],
                       found["response_time_metrics"]["range_provenance"],
                       *(slices[name] for name in ("topics", "sentiment_trend", "response_time_metrics"))) if lost else ():
        provenance.update(eligible_sample_count=analyzed + lost, unavailable_reason=None, sample_coverage=_coverage(analyzed, lost))
    if failed and not projection.message_enrichments:
        found["metric_provenance"]["conversation_metrics"]["sample_coverage"] = 0.0
    return found


def _coverage(analyzed: int, lost: int) -> float | None:
    return round(analyzed / (analyzed + lost), 6) if analyzed or lost else None


def _average(millionths: list) -> float | None:
    return float(round(Fraction(sum(millionths)) / (MILLION * len(millionths)), 6)) if millionths else None


def differences(left, right, path=""):
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(left.keys() | right.keys(), key=str):
            yield from differences(left.get(key, "missing"), right.get(key, "missing"), f"{path}.{key}")
    elif isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
        for index, pair in enumerate(zip(left, right)):
            yield from differences(*pair, f"{path}[{index}]")
    elif left != right:
        yield path, left, right


def windows(random: Random, now: datetime, days: float, moments):
    """All time, whole days and arbitrary moments, with open and closed ends, and ends between two messages of a day."""
    def day(back):
        return now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=back)

    def any_moment():
        return now - timedelta(seconds=random.uniform(-3_600, days * 86_400))
    yield None, None
    for back in (1, 7):
        yield day(back), day(0) - timedelta(milliseconds=1)
    yield day(7), None
    yield None, any_moment()
    start = any_moment()
    yield start, start + timedelta(minutes=20)
    for _ in range(3):
        yield tuple(sorted((any_moment(), any_moment())))
    pairs = [(a, b) for a, b in pairwise(sorted(moments)) if a < b and a // DAY_US == b // DAY_US]
    late = [a for a, _ in pairs if a % DAY_US > DAY_US // 2]
    early = [b for _, b in pairs if b % DAY_US < DAY_US // 2]
    for at in random.sample(late, min(2, len(late))):
        yield moment(at) - timedelta(days=2), moment(at)
    for at in random.sample(early, min(2, len(early))):
        yield moment(at), moment(at) + timedelta(days=2)


def summary(values, start, end) -> dict:
    """The Summary as the app hands it out, from the rows."""
    return _analytics_update(values, start, end).model_dump()


def stored_rows(world: World, account: Account | None = None) -> dict:
    with world.rows.read_snapshot() as db:
        places = [row[0] for row in db.execute("SELECT place FROM message_analysis")]
        accounts = {row[0]: row[1] for row in db.execute("SELECT account_no,account_ref FROM message_analysis_accounts")}
        found = {place: (accounts[number], row) for place, (number, _, row) in read_rows(db, places).items()}
    if account is None:
        return found
    return {place: row for place, (owner, row) in found.items() if owner == digest(account_ref(account.name))}


def expected_rows(projection: AnalyticsProjection) -> list:
    """Rows in the form of ``comparable``, from the full analysis."""
    found = []
    for message in projection.message_enrichments:
        subjects = message.topic_entities
        found.append((message.message_ref, message.conversation_ref, message.participant_ref,
                      microseconds(message.sent_at), int(message.direction == "inbound"),
                      message.sentiment.label.value, *map(_millionths, (message.sentiment.score, message.sentiment.confidence)),
                      message.engagement.state.value, _millionths(message.engagement.confidence),
                      tuple((topic.topic_ref, topic.taxonomy_id, _millionths(topic.confidence)) for topic in subjects.topics)
                      + tuple((entity.entity_ref, entity.entity_type.value, _millionths(entity.confidence)) for entity in subjects.entities)))
    return sorted(found)


def comparable(rows: dict, canonical, account: str) -> list:
    """Bind each stored result to its own canonical message, even when timestamps tie."""
    references = {}
    for place, chat, message, epoch, sequence in canonical.execute(
            "SELECT rowid,chat_id,message_id,winning_stream_epoch,winning_source_seq FROM account_messages "
            "WHERE creator_account_id=? AND is_deleted=0", (account,)):
        if place in rows:
            row = rows[place]
            if (row.message_id, row.stream_epoch, row.source_seq) != (message, epoch, sequence):
                raise ValueError("analysis_message_changed")
            references[place] = message_ref(account, chat, message)
    if len(references) != len(rows):
        raise ValueError("orphan_analysis_message")
    labels = {1: "positive", 0: "neutral", -1: "negative"}

    def reference(domain, value):
        return f"{REF_PREFIXES[domain]}:{value.hex()}"
    return sorted((
        references[place], reference("conversation", row.conversation_ref), reference("participant", row.participant_ref),
        row.at, row.inbound,
        labels[row.sentiment], row.score, row.confidence, row.state, row.state_confidence,
        tuple((reference({1: "topic", 2: "entity"}[mention.kind], mention.subject_ref), mention.category, mention.confidence)
              for mention in row.mentions)) for place, row in rows.items())


def _millionths(value: float) -> int:
    return round(value * MILLION)


SUMS = ("messages", "inbound", "runs", "inbound_runs", "crossings", "crossing_us", "score", "confidence", "topic_confidence",
        "state_confidence", "positive", "neutral", "negative")


def sums_of(rows: dict) -> tuple[dict, dict]:
    """Every sum over these rows, without the tables' own definitions: per account, chat and day, and the labels of each."""
    chats = defaultdict(list)
    for place, row in rows.items():
        chats[row.conversation_ref].append((row.at, row.stream_epoch, row.source_seq, row.message_id, place))
    sums, labels = defaultdict(Counter), Counter()
    for chat, order in chats.items():
        before = None
        for key in sorted(order):
            row = rows[key[-1]]
            values = Counter(messages=1, inbound=row.inbound, score=row.score, confidence=row.confidence,
                             state_confidence=row.state_confidence)
            values["topic_confidence"] = sum(mention.confidence for mention in row.mentions if mention.kind == 1)
            values[{1: "positive", 0: "neutral", -1: "negative"}[row.sentiment]] = 1
            if before is None or before.inbound != row.inbound:
                values["runs"] = 1
                values["inbound_runs"] = row.inbound
            if before is not None and before.inbound and not row.inbound:
                values["crossings"], values["crossing_us"] = 1, row.at - before.at
            for scope in (0, None), (1, chat), (2, row.at // 86_400_000_000):
                for name, value in values.items():
                    sums[scope][name] += value
                labels[(*scope, 3, row.state)] += 1
                for mention in row.mentions:
                    labels[(*scope, mention.kind, mention.category)] += 1
            before = row
    return {key: tuple(values[name] for name in SUMS) for key, values in sums.items()}, dict(labels)


def stored_sums(world: World) -> dict[bytes, tuple[dict, dict]]:
    with world.rows.read_snapshot() as db:
        return read_sums(db)


def read_sums(db) -> dict[bytes, tuple[dict, dict]]:
    chats = dict(db.execute("SELECT chat_no,conversation_ref FROM message_analysis_chats").fetchall())
    accounts = dict(db.execute("SELECT account_no,account_ref FROM message_analysis_accounts").fetchall())

    def key(scope, value):
        return scope, {0: lambda: None, 1: lambda: chats[value], 2: lambda: value}[scope]()
    found = {reference: ({}, {}) for reference in accounts.values()}
    for row in db.execute(f"SELECT account_no,scope,key,{','.join(SUMS)} FROM message_analysis_sums"):
        found[accounts[row[0]]][0][key(row[1], row[2])] = tuple(row)[3:]
    for account, scope, value, kind, name, count in db.execute("SELECT * FROM message_analysis_label_sums"):
        found[accounts[account]][1][(*key(scope, value), kind, name)] = count
    return found


def check_equal(world: World) -> None:
    """Rows, sums, the Summary and the values of each chat equal a new analysis of every message."""
    with world.opened():
        _check_equal(world)


def _check_equal(world: World) -> None:
    stored = stored_sums(world)
    for account in world.accounts:
        projection, failed = published(world, account)
        rows = stored_rows(world, account)
        expected = expected_rows(projection)
        with world.messages.read_snapshot() as canonical:
            assert comparable(rows, canonical, account.name) == expected
        assert stored[digest(account_ref(account.name))] == sums_of(rows)
        with world.read(account) as values:
            for start, end in windows(world.random, world.now, 95 if world.archive else 30, [row.at for row in rows.values()]):
                wrong = list(differences(summary(values, start, end), expected_summary(projection, failed, start, end)))
                assert not wrong, (start, end, wrong[:3])
            wrong = list(differences(*({metrics.conversation_ref: metrics.model_dump() for metrics in found}
                                       for found in (values.conversation_metrics, projection.conversation_metrics))))
            assert not wrong, wrong[:3]


def check_nothing_removed_is_shown(world: World) -> int:
    """Whatever the reader hands out belongs to a message that is there now, and a complete answer counts each of them."""
    shown, oldest = 0, microseconds(world.now - (RESULT_RETENTION if world.archive else timedelta(days=world.working_days)))
    with world.opened():
        for account in world.accounts:
            try:
                with world.read(account) as values:
                    counted = None if values.counted_from else values.analyzers[0].eligible_sample_count
            except MessageAnalysisUnavailable:
                continue
            rows = stored_rows(world, account)
            with world.messages.read() as db:
                present = {row[0]: row[1] for row in db.execute(
                    "SELECT rowid,message_id FROM account_messages WHERE creator_account_id=? AND is_deleted=0", (account.name,))}
                times = [at for at, chat, kind in db.execute("""SELECT retention_utc_us(m.sent_at),m.chat_id,m.event_kind_json
                    FROM account_messages m JOIN account_chats c USING (creator_account_id,chat_id)
                    WHERE m.creator_account_id=? AND m.is_deleted=0 AND c.is_deleted=0""", (account.name,))
                    if kind is None or imported_history_kind(kind, chat) != "system"]
            assert all(present.get(place) == row.message_id for place, row in rows.items())
            assert all(row.at > oldest for row in rows.values())
            # In their last minute messages leave one after the other.
            assert counted is None or sum(at > world.cut() for at in times) <= counted <= sum(at > oldest for at in times)
            shown += 1
    return shown


def settle_rows(messages, rows, clock):
    """Catch the real worker up with a small seeded inbox, without racing a thread."""
    worker = MessageAnalysisWorker(messages, rows, MessageAnalyzer(), lambda _: True, clock)
    for _ in range(1_000):
        if worker.step() is None:
            return
    raise AssertionError("analysis worker did not come to rest")
