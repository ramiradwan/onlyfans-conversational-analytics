"""UTC window totals and historical summary upgrades."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from itertools import groupby
import json
from struct import unpack

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.models.analytics import ConversationMetrics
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


# Migrations 47 and 52 backfill older layouts before migration 54 removes them.
def _timestamp(value):
    if value is not None:
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return None


def _instant(value):
    if value is None:
        return None
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or _timestamp(result) != value:
        raise ValueError("analysis_timestamp_invalid")
    return result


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
        yield [_timestamp(first), _timestamp(previous), head, tail, count, turns, opportunities,
               replied, delay, str(sum(exact(x) * n for x, n in scores.items())),
               str(sum(exact(x) * n for x, n in confidences.items())), topics]


def _encode(values):
    return json.dumps(list(_buckets(values)), sort_keys=True, separators=(",", ":"))


def _rows(db, generation, account, chat, start, end):
    """Read only the scalar inputs of a partial bucket, in publication order."""

    for row_id, sent, direction, score, confidence in db.execute("""
            SELECT row_id,sent_at,direction,sentiment_score,sentiment_confidence
            FROM selected_analysis_messages
            WHERE generation_id=? AND creator_account_id=? AND conversation_ref=?
              AND sent_at>=? AND sent_at<=? ORDER BY sent_at,stream_epoch,source_seq,message_id""",
            (generation, account, chat, _timestamp(start), _timestamp(end))):
        topics = db.execute("""SELECT c.taxonomy_or_type,c.label FROM analysis_mentions m
            JOIN analysis_concepts c USING(concept_id) WHERE m.fact_id=? AND m.kind=0
            ORDER BY m.occurrence""", (row_id,))
        yield _instant(sent), not direction, unpack(">d", score)[0], unpack(">d", confidence)[0], topics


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
