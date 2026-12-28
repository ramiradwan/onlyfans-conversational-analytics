"""Bounded source selection within a gateway-owned canonical connection."""

from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property

from app.analytics.errors import ProjectionUnavailable
from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.opaque_refs import conversation_ref, message_ref
from app.analytics.query_contracts import utc_instant
from app.analytics.query_facts import QuestionConversation, QuestionMessage, imported_history_kind
from app.analytics.source_coverage import AcquisitionCoverage, question_coverage
from app.persistence.deletion_scope import covered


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

    def conversations(self, question, budget):
        if question.plan.question == "no_later_creator_reply.v1":
            from app.analytics.query_reply_source import reply_conversations
            yield from reply_conversations(self, question, budget)
            return
        db, account = self.connection, self.account
        activity = question.plan.question == "participant_activity_decline.v1"
        start = question.retention_cutoff_exclusive
        gaps = set()
        if activity:
            start = max(start + timedelta(microseconds=1), question.plan.start)
            if start <= question.plan.end:
                gaps = self._removed_activity(start, question.plan.end, budget)
        chats = set(self.activity_chats(question, budget))
        chats.update(gaps - {None})
        for chat in sorted(chats):
            cref = conversation_ref(account, chat)
            if question.plan.filters.conversation_ref not in {None, cref}:
                continue
            records = db.execute("""SELECT m.message_id,m.sent_at,m.direction,
                    m.sender_platform_user_id,c.platform_user_id,m.event_kind_json
                FROM account_messages AS m JOIN account_chats AS c
                  ON c.creator_account_id=m.creator_account_id AND c.chat_id=m.chat_id
                WHERE m.creator_account_id=? AND m.chat_id=?
                  AND m.is_deleted=0 AND c.is_deleted=0
                  AND julianday(m.sent_at)>=julianday(?)-0.00002
                  AND julianday(m.sent_at)<=julianday(?)+0.00002
                """ + LIVE_MESSAGE + " ORDER BY m.sent_at,m.message_id LIMIT ?",
                (account, chat, start.isoformat(),
                 question.cutoff.isoformat(),
                 budget.limits.max_records - budget.records_examined + 1)).fetchall()
            budget.consume(len(records))
            messages = []
            for record in records:
                budget.check()
                at = utc_instant(record["sent_at"])
                if not question.retention_cutoff_exclusive < at <= question.cutoff or at < start:
                    continue
                ref = message_ref(account, chat, str(record["message_id"]))
                self.locations[ref] = EvidenceLocation(conversation_id=chat,
                                                       message_id=str(record["message_id"]))
                role = "creator" if record["direction"] == "outbound" else (
                    "participant" if record["sender_platform_user_id"] == record["platform_user_id"] else "unknown")
                messages.append(QuestionMessage(ref, at, role,
                    imported_history_kind(record['event_kind_json'], chat)))
            coverage = self.conversation_coverage(chat, question)
            if coverage == "complete" and (chat in gaps or None in gaps):
                coverage = "partial"
            yield QuestionConversation(cref, tuple(messages), coverage, has_removed_activity=chat in gaps)
        self.check(budget)

    def _removed_activity(self, start, end, budget):
        """An erased message cannot supply evidence that activity fell."""
        rows = _removed_rows(self.connection, self.account, start.isoformat(), end.isoformat(),
                             budget.limits.max_records - budget.records_examined + 1)
        gaps = set()
        for chat, sent, removed in rows:
            budget.consume()
            # Without a send time, deletion after the start can affect either week.
            affects_window = start <= utc_instant(sent) <= end if sent is not None else utc_instant(removed) >= start
            if affects_window:
                gaps.add(chat)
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


def _removed_rows(db, account, start, end, limit):
    return db.execute(f"""
        WITH removed(chat_id, sent_at, removed_at) AS (
          SELECT chat_id, sent_at, updated_at FROM account_messages
            WHERE creator_account_id=:account AND is_deleted=1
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
        SELECT r.chat_id,r.sent_at,r.removed_at FROM removed r
          LEFT JOIN account_chats c ON c.creator_account_id=:account AND c.chat_id=r.chat_id
          WHERE julianday(coalesce(sent_at,removed_at)) >= julianday(:start)-0.00002
            AND (sent_at IS NULL OR julianday(sent_at) <= julianday(:end)+0.00002)
            AND (r.chat_id IS NULL OR (c.is_deleted=0 {LIVE_CHAT}))
          LIMIT :limit
        """, {"account": account, "start": start, "end": end,
              "limit": limit})
