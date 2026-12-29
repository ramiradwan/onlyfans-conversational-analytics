"""Source-time provenance for bounded historical analytics derivations."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from app.persistence.retention import PARTICIPANT_ANALYTICS_MAX_DAYS

ROLL_LEAD = timedelta(hours=1)
HISTORICAL_DERIVATION_SCHEMA = "historical-derivation.v1"
RETENTION_BASIS = "canonical_message_sent_at"


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("historical_derivation_time_timezone_required")
    return value.astimezone(timezone.utc)


def projection_boundary(now: datetime) -> datetime:
    """First UTC midnight strictly after the preparation interval."""
    return (_utc(now) + ROLL_LEAD).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)


def published_cutoff(revision: str) -> datetime | None:
    """Read the exact UTC cut recorded by a daily publication."""
    _, marker, day = revision.rpartition("+cut.")
    if marker:
        try:
            parsed = date.fromisoformat(day)
            if parsed.isoformat() == day:
                return datetime(parsed.year, parsed.month, parsed.day, tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def pipeline_rules(revision: str) -> str:
    return revision.rpartition("+cut.")[0] if published_cutoff(revision) is not None else revision


def same_pipeline(stored: str, expected: str) -> bool:
    """Allow a still-valid publication from the preceding cut or an earlier build."""
    return stored == expected or pipeline_rules(stored) == pipeline_rules(expected)


def historical_retention_cutoff(derived_at: datetime) -> datetime:
    """Return the working window for scores and the fixed exchange format."""

    return _utc(derived_at) - timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)


def source_time_is_authorized(source_at: datetime, *, cutoff: datetime | None) -> bool:
    """Admit source material only while its original event time remains in scope."""

    return cutoff is None or _utc(source_at) > _utc(cutoff)
