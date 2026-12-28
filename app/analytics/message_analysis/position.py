"""How far the rows of an account have followed the messages file, and what one group of work changes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, NamedTuple

from app.analytics.message_analysis.rows import MILLION, Missing, Row, digest
from app.analytics.opaque_refs import account_ref

RESULT_RETENTION = timedelta(days=90)
# Rows leave this long before their time, so a follower that looks twice a minute is never late.
EXPIRY_MARGIN_US = 60 * MILLION


class Head(NamedTuple):
    """One state of an account in the messages file."""

    account: str
    epoch: bytes
    revision: int
    mark: bytes


def read_heads(source, account: str | None = None) -> dict[str, Head]:
    return {row[0]: Head(*row) for row in source.execute("""SELECT h.creator_account_id,e.epoch,h.canonical_revision,m.mark
        FROM account_heads h JOIN canonical_change_epochs e USING (creator_account_id)
        JOIN canonical_revision_marks m ON m.creator_account_id=h.creator_account_id AND m.revision=h.canonical_revision
        WHERE ?1 IS NULL OR h.creator_account_id=?1""", (account,))}


def read_position(db, account: str) -> Any | None:
    return db.execute("SELECT * FROM message_analysis_accounts WHERE account_ref=?", (digest(account_ref(account)),)).fetchone()


def continues(source, position, head: Head) -> bool:
    """Verify both the snapshot and the history needed to finish applying it.

    Halfway through a group the mark can be current but the applied changes far
    behind. A jump in revisions can leave applied between two marks.
    """
    return position["epoch"] == head.epoch and source.execute(
        """SELECT 1 FROM canonical_revision_marks WHERE creator_account_id=?1 AND revision=?2 AND mark=?3
           AND EXISTS (SELECT 1 FROM canonical_revision_marks WHERE creator_account_id=?1 AND revision<=?4)""",
        (head.account, position["revision"], position["mark"], position["applied"])).fetchone() is not None


def at_head(position, head: Head) -> bool:
    """Whether the rows are exactly at this state of the messages."""
    return (position["epoch"], position["revision"], position["mark"], position["applied"], position["compared"]) == (
        head.epoch, head.revision, head.mark, head.revision, None)


def places_of(db, query: str, *values) -> list[int]:
    return [row[0] for row in db.execute(query, values)]


Outcome = Row | Missing | None


@dataclass
class Work:
    """An account in this round. One that has left the messages file has no head."""

    head: Head | None
    position: Any
    now: int

    @property
    def account_no(self) -> int:
        return self.position["account_no"]

    @property
    def cut(self) -> int:
        """Messages sent up to this moment have no row."""
        return self.now - RESULT_RETENTION // timedelta(microseconds=1) + EXPIRY_MARGIN_US


@dataclass
class Group:
    """Outcomes for row numbers of one account, and the account's position once they are applied.

    An outcome is a row to store, None to remove what is there, or Missing for a message that gets no row yet. A
    transaction that takes too long leaves out the last ones. ``position`` and ``committed`` therefore get the number of
    applied outcomes, and ``committed`` also the stored position.
    """

    work: Work
    outcomes: list[tuple[int | None, Outcome]] = field(default_factory=list)
    position: Callable[[int], dict[str, Any]] = lambda count: {}
    committed: Callable[[int, tuple | None], None] = lambda count, stored: None
    also: Callable[[Any], None] = lambda db: None
    can_rest: bool = False
    filling: bool = False
