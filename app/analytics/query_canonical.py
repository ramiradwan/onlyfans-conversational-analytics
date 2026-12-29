"""Bounded source selection within a gateway-owned canonical connection."""

from dataclasses import dataclass
from functools import cached_property

from app.analytics.errors import ProjectionUnavailable
from app.analytics.source_coverage import AcquisitionCoverage, question_coverage
from app.persistence.deletion_scope import covered, retention_utc_us


@dataclass(frozen=True)
class Reading:
    """Account progress is independent of the stored per-conversation evidence."""

    complete: bool = False
    confirmed_through: str | None = None


def reading(connection, account):
    # Detached restores can still read a catalog from before catch-up proof.
    if connection.execute("PRAGMA user_version").fetchone()[0] < 42:
        return Reading()
    row = connection.execute("""SELECT
            g.closed_at IS NOT NULL AND g.inventory_ended_at IS NOT NULL AND g.total=g.complete,
            c.confirmed_through
        FROM account_coverage_heads h JOIN reading_progress g
          ON g.creator_account_id=h.creator_account_id AND g.generation_id=h.active_generation_id
        LEFT JOIN message_catchup c ON c.creator_account_id=g.creator_account_id
        WHERE h.creator_account_id=?""", (account,)).fetchone()
    return Reading(bool(row[0]), row[1]) if row is not None else Reading()


class CanonicalQuestionScope:
    def __init__(self, connection, account, budget):
        self.connection, self.account, self.budget = connection, account, budget
        self.token = connection.execute("PRAGMA data_version").fetchone()[0]
        self.locations = {}
        self.check(budget)

    @cached_property
    def coverage(self):
        return AcquisitionCoverage(self.connection, self.account, consume=self.budget.consume)

    @cached_property
    def reading(self):
        self.budget.consume()
        return reading(self.connection, self.account)

    def conversation_coverage(self, chat, question):
        through = self.reading.confirmed_through
        return question_coverage(self.coverage.conversation(chat), question, through)

    def check(self, budget):
        budget.check()
        if self.connection.execute("PRAGMA data_version").fetchone()[0] != self.token:
            raise ProjectionUnavailable(availability="building")

    def _removed_activity(self, start, end, budget):
        """An erased message cannot supply evidence that activity fell."""
        rows = self.connection.execute(removed_chats(self.connection) + " LIMIT :limit", dict(
            account=self.account, low=retention_utc_us(start.isoformat()), high=retention_utc_us(end.isoformat()),
            limit=budget.limits.max_records - budget.records_examined + 1))
        gaps = {row[0] for row in rows}
        budget.consume(len(gaps))
        return gaps


_CHAT_PRESENT = """
    AND NOT EXISTS (SELECT 1 FROM entity_tombstones AS t
        WHERE t.creator_account_id=c.creator_account_id AND t.entity_kind='chat' AND t.entity_id=c.chat_id)
"""
LIVE_CHAT = _CHAT_PRESENT + f"""
    AND (NOT {covered("c", message=False)} OR EXISTS (
        SELECT 1 FROM account_messages m WHERE m.creator_account_id=c.creator_account_id AND m.chat_id=c.chat_id
        AND m.is_deleted=0 AND NOT {covered("m", message=True)}))
"""

# The chat list can add older profile metadata to a newer message's placeholder.
LIVE_MESSAGE = _CHAT_PRESENT + f"""
    AND NOT EXISTS (SELECT 1 FROM entity_tombstones AS t
        WHERE t.creator_account_id=m.creator_account_id AND t.entity_kind='message' AND t.entity_id=m.message_id)
    AND NOT {covered("m", message=True)}
"""


EXCLUDED_MESSAGES_SQL = """UNION ALL
    SELECT m.chat_id,m.sent_at,NULL FROM analysis_exclusions x
    JOIN account_messages m USING (creator_account_id,message_id) WHERE x.creator_account_id=:account"""


def removed_chats(db):
    """An undated removal after the start can affect either week."""
    exclusions = EXCLUDED_MESSAGES_SQL if db.execute("PRAGMA user_version").fetchone()[0] >= 48 else ""
    return f"""
        WITH removed(chat_id, sent_at, removed_at) AS (
          SELECT chat_id, sent_at, updated_at FROM account_messages
            WHERE creator_account_id=:account AND is_deleted=1
          {exclusions}
          UNION ALL
          SELECT coalesce(m.chat_id,t.chat_id),m.sent_at,t.deleted_at FROM entity_tombstones t
            LEFT JOIN account_messages m ON m.creator_account_id=t.creator_account_id AND m.message_id=t.entity_id
            WHERE t.creator_account_id=:account AND t.entity_kind='message'
          UNION ALL
          SELECT coalesce(m.chat_id,t.chat_id),m.sent_at,b.deleted_at FROM deletion_barriers b
            LEFT JOIN account_messages m ON m.creator_account_id=b.creator_account_id AND m.message_id=b.scope_key
            LEFT JOIN entity_tombstones t ON t.creator_account_id=b.creator_account_id
              AND t.entity_kind='message' AND t.entity_id=b.scope_key
            WHERE b.creator_account_id=:account AND b.scope_kind='message'
          UNION ALL
          SELECT CASE WHEN scope_kind='conversation' THEN scope_key END,NULL,deleted_at
            FROM deletion_barriers WHERE creator_account_id=:account AND scope_kind IN ('account','conversation')
          UNION ALL
          SELECT chat_id,NULL,deleted_at FROM participant_deletion_chat_scopes WHERE creator_account_id=:account
          UNION ALL
          -- An owned chat cannot locate this person's contributions to other
          -- conversations. An anonymous gap preserves no new associations.
          SELECT NULL,NULL,deleted_at FROM deletion_barriers
            WHERE creator_account_id=:account AND scope_kind='participant'
        )
        SELECT DISTINCT r.chat_id FROM removed r
          LEFT JOIN account_chats c ON c.creator_account_id=:account AND c.chat_id=r.chat_id
          WHERE :low<=:high AND retention_utc_us(coalesce(sent_at,removed_at))>=:low
            AND (sent_at IS NULL OR retention_utc_us(sent_at)<=:high)
            AND (r.chat_id IS NULL OR (c.is_deleted=0 {LIVE_CHAT}))"""
