"""One row per analyzed message: what it holds, where it comes from and how it enters the tables."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from typing import Any, Iterable, NamedTuple

from app.analytics.enrichment import EnrichmentStage
from app.analytics.enrichment_inputs import analyzer_policy
from app.analytics.opaque_refs import REF_PREFIXES, RefDomain, conversation_ref, participant_ref
from app.analytics.query_facts import imported_history_kind
from app.models.analytics import MessageAnalysisInput
from app.persistence.retention import analysis_allowed_sql

MILLION = 1_000_000
DAY_US = 86_400 * MILLION
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SENTIMENTS = {"positive": 1, "neutral": 0, "negative": -1}
TOPIC, ENTITY, STATE = 1, 2, 3

_MESSAGES = """SELECT m.rowid AS place,m.message_id,m.chat_id,m.text,m.sent_at,retention_utc_us(m.sent_at) AS at,m.direction,
    m.winning_stream_epoch AS stream_epoch,m.winning_source_seq AS source_seq,m.event_kind_json AS event_kind,
    c.platform_user_id AS participant
    FROM account_messages m JOIN account_chats c USING (creator_account_id,chat_id)
    WHERE +m.creator_account_id=? AND m.is_deleted=0 AND c.is_deleted=0 AND m.rowid IN (SELECT value FROM json_each(?))"""


class Mention(NamedTuple):
    kind: int
    subject_ref: bytes
    category: str
    label: str | None
    confidence: int


class Missing(NamedTuple):
    """A message without a row, because its analysis failed or has to wait."""

    conversation_ref: bytes
    at: int
    failed: bool


class Row(NamedTuple):
    """The values that depend on one message alone."""

    conversation_ref: bytes
    participant_ref: bytes
    at: int
    stream_epoch: int
    source_seq: int
    message_id: str
    inbound: int
    sentiment: int
    score: int
    confidence: int
    state: str
    state_confidence: int
    mentions: tuple[Mention, ...]


_VALUES = Row._fields[2:-1]


def microseconds(value: datetime) -> int:
    return (value - EPOCH) // timedelta(microseconds=1)


def moment(value: int | None) -> datetime | None:
    return None if value is None else EPOCH + timedelta(microseconds=value)


def digest(ref: str) -> bytes:
    """The stored form of an opaque reference."""
    return bytes.fromhex(ref[3:])


def reference(domain: RefDomain, stored: bytes) -> str:
    """The opaque reference that is stored in this form."""
    return f"{REF_PREFIXES[domain]}:{stored.hex()}"


def person(account: str, chat_id: str, participant: str | None) -> bytes:
    return digest(participant_ref(account, participant or f"placeholder:{chat_id}"))


def _millionths(value: float) -> int:
    return round(value * MILLION)


class MessageAnalyzer:
    """The configured analyzers for messages that are analyzed one at a time."""

    def __init__(self, stage: EnrichmentStage | None = None) -> None:
        self.stage = stage or EnrichmentStage()
        self._analyzers = self.stage.sentiment, self.stage.topics_entities, self.stage.engagement
        for policy in map(analyzer_policy, self._analyzers):
            if policy and (policy.preceding_messages or policy.following_messages):
                raise ValueError("message_analysis_needs_independent_messages")
        self.config_digest = self.stage.config_digest

    def __call__(self, account: str, message: Any) -> Row:
        """Analyze one message of the messages file."""
        item = MessageAnalysisInput(
            creator_account_id=account, conversation_id=message["chat_id"],
            participant_id=message["participant"] or f"placeholder:{message['chat_id']}",
            message_id=message["message_id"], text=message["text"], sent_at=message["sent_at"], direction=message["direction"])
        sentiment, found, engagement = (analyzer.analyze(item) for analyzer in self._analyzers)
        mentions = [Mention(TOPIC, digest(topic.topic_ref), topic.taxonomy_id, topic.label, _millionths(topic.confidence))
                    for topic in found.topics]
        mentions += [Mention(ENTITY, digest(entity.entity_ref), entity.entity_type.value, None, _millionths(entity.confidence))
                     for entity in found.entities]
        return Row(
            digest(conversation_ref(account, message["chat_id"])), person(account, message["chat_id"], message["participant"]),
            message["at"], message["stream_epoch"], message["source_seq"], message["message_id"],
            int(message["direction"] == "inbound"), SENTIMENTS[sentiment.label.value],
            _millionths(sentiment.score), _millionths(sentiment.confidence),
            engagement.state.value, _millionths(engagement.confidence), tuple(mentions))


def counts(event_kind: str | None, chat: str) -> bool:
    """Whether a message is one to count. System entries aren't."""
    return event_kind is None or imported_history_kind(event_kind, chat) != "system"


def read_messages(source, account: str, places: Iterable[int], cut: int) -> dict[int, Any]:
    """The messages to count that are at these row numbers now."""
    sql = _MESSAGES + f" AND retention_utc_us(m.sent_at)>? AND {analysis_allowed_sql(source)}"
    return {row["place"]: row for row in source.execute(sql, (account, json.dumps(list(places)), cut))
            if counts(row["event_kind"], row["chat_id"])}


def message_day(source, account: str, start: datetime, end: datetime | None, order: str) -> date | None:
    """The first or the last UTC day of a period on which there is a message to count."""
    low = start.astimezone(timezone.utc).isoformat()[:19]
    high = "~" if end is None else end.astimezone(timezone.utc).isoformat()[:19] + "~"
    for sent_at, kind, chat in source.execute(f"""SELECT m.sent_at,m.event_kind_json,m.chat_id
            FROM account_messages m JOIN account_chats c USING (creator_account_id,chat_id)
            WHERE m.creator_account_id=? AND m.is_deleted=0 AND +c.is_deleted=0 AND m.sent_at BETWEEN ? AND ?
              AND {analysis_allowed_sql(source)}
            ORDER BY m.sent_at {order}""", (account, low, high)):
        at = datetime.fromisoformat(sent_at)
        if start <= at and (end is None or at <= end) and counts(kind, chat):
            return at.astimezone(timezone.utc).date()
    return None


def read_rows(db, places: Iterable[int]) -> dict[int, tuple[int, int, Row]]:
    """The stored rows at these row numbers, each with its account and analyzer version."""
    wanted = json.dumps(list(places))
    mentions: dict[int, list[Mention]] = {}
    for place, *values in db.execute("""SELECT x.place,s.kind,s.subject_ref,s.category,s.label,x.confidence
            FROM message_analysis_mentions x JOIN message_analysis_subjects s USING (subject_no)
            WHERE x.place IN (SELECT value FROM json_each(?)) ORDER BY x.place,x.occurrence""", (wanted,)):
        mentions.setdefault(place, []).append(Mention(*values))
    return {place: (account_no, analyzer_no, Row(*values, tuple(mentions.get(place, ()))))
            for place, account_no, analyzer_no, *values in db.execute(
                f"""SELECT m.place,m.account_no,m.analyzer_no,c.conversation_ref,c.participant_ref,
                {','.join('m.' + name for name in _VALUES)} FROM message_analysis m JOIN message_analysis_chats c USING (chat_no)
                WHERE m.place IN (SELECT value FROM json_each(?))""", (wanted,))}


def remove(db, account_no: int, place: int) -> None:
    """Take back what this account has at a row number."""
    db.execute("DELETE FROM message_analysis WHERE place=? AND account_no=?", (place, account_no))
    db.execute("DELETE FROM message_analysis_missing WHERE place=? AND account_no=?", (place, account_no))


def put(db, account_no: int, analyzer_no: int, place: int, row: Row) -> None:
    """Store the analysis of the message that has this row number now. The triggers keep every sum."""
    clear(db, place)
    chat = db.execute("SELECT chat_no,participant_ref FROM message_analysis_chats WHERE account_no=? AND conversation_ref=?",
                      (account_no, row.conversation_ref)).fetchone()
    if chat is None:
        chat = db.execute("""INSERT INTO message_analysis_chats(account_no,conversation_ref,participant_ref)
            VALUES (?,?,?) RETURNING chat_no,participant_ref""", (account_no, row.conversation_ref, row.participant_ref)).fetchone()
    elif chat[1] != row.participant_ref:
        set_person(db, account_no, row.conversation_ref, row.participant_ref)
    key = chat[0], row.at, row.stream_epoch, row.source_seq, row.message_id, place
    before = db.execute("""SELECT inbound,at FROM message_analysis
        WHERE chat_no=? AND (at,stream_epoch,source_seq,message_id,place)<(?,?,?,?,?)
        ORDER BY at DESC,stream_epoch DESC,source_seq DESC,message_id DESC,place DESC LIMIT 1""", key).fetchone()
    if row.mentions:
        db.executemany("""INSERT INTO message_analysis_subjects(account_no,kind,subject_ref,category,label)
            VALUES (?,?,?,?,?) ON CONFLICT(account_no,subject_ref) DO NOTHING""",
            ((account_no, *mention[:4]) for mention in row.mentions))
        db.executemany("""INSERT INTO message_analysis_mentions VALUES (?,?,(
            SELECT subject_no FROM message_analysis_subjects WHERE account_no=? AND subject_ref=?),?)""",
            ((place, occurrence, account_no, mention.subject_ref, mention.confidence)
             for occurrence, mention in enumerate(row.mentions)))
    db.execute(f"""INSERT INTO message_analysis(place,account_no,chat_no,analyzer_no,{','.join(_VALUES)},
            previous_inbound,since_previous_us) VALUES (?,?,?,?{',?' * len(_VALUES)},?,?)""",
        (place, account_no, chat[0], analyzer_no, *row[2:-1], before and before[0], before and row.at - before[1]))


def clear(db, place: int) -> None:
    """Free a row number, whoever had it before."""
    db.execute("DELETE FROM message_analysis WHERE place=?", (place,))
    db.execute("DELETE FROM message_analysis_mentions WHERE place=?", (place,))
    db.execute("DELETE FROM message_analysis_missing WHERE place=?", (place,))


def mark_missing(db, account_no: int, place: int, message: Missing) -> None:
    clear(db, place)
    db.execute("INSERT INTO message_analysis_missing VALUES (?,?,?,?,?)", (place, account_no, *message))


def set_person(db, account_no: int, chat: bytes, participant: bytes) -> None:
    db.execute("""UPDATE message_analysis_chats SET participant_ref=? WHERE account_no=? AND conversation_ref=?
        AND participant_ref IS NOT ?""", (participant, account_no, chat, participant))
