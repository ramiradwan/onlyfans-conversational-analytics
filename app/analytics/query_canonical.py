"""Bounded source selection within a gateway-owned canonical connection."""

from datetime import timedelta
import json
from functools import cached_property
from itertools import islice

from app.analytics.errors import CanonicalAccountNotFound, ProjectionUnavailable
from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.opaque_refs import conversation_ref, message_ref
from app.analytics.query_contracts import utc_instant
from app.analytics.query_execution import QuestionLimitExceeded
from app.analytics.query_facts import QuestionConversation, QuestionMessage
from app.analytics.source_coverage import AcquisitionCoverage, question_coverage
from app.analytics.query_facts import imported_history_kind


class CanonicalQuestionScope:
    def __init__(self, connection, account, budget, *, published=False):
        self.published = published
        self.connection, self.account, self.budget = connection, account, budget
        self.token = connection.execute("PRAGMA data_version").fetchone()[0]
        row = connection.execute("SELECT canonical_revision FROM account_heads WHERE creator_account_id=?",
                                 (account,)).fetchone()
        if row is None:
            raise CanonicalAccountNotFound()
        self.revision = int(row[0])
        self.locations = {}
        self.check(budget)

    @cached_property
    def coverage(self):
        return AcquisitionCoverage(self.connection, self.account, consume=self.budget.consume)

    def check(self, budget):
        budget.check()
        if not self.published and self.connection.execute("PRAGMA data_version").fetchone()[0] != self.token:
            raise ProjectionUnavailable(availability="building")

    def require_non_system_sources(self, locations, budget):
        """Check saved evidence membership without fetching message bodies."""
        locations = iter(locations)
        remaining = budget.limits.max_records
        while page := tuple(islice(locations, 64)):
            budget.check()
            remaining -= len(page)
            if remaining < 0:
                raise QuestionLimitExceeded()
            expected = {location.message_id: location.conversation_id for location in page}
            slots = ','.join('?' for _ in expected)
            rows = self.connection.execute(
                f'SELECT message_id,chat_id,event_kind_json FROM account_messages '
                f'WHERE creator_account_id=? AND message_id IN ({slots})',
                (self.account, *expected))
            for message, chat, kind in rows:
                if expected.pop(message) != chat or imported_history_kind(kind, chat) == 'system':
                    raise ProjectionUnavailable(availability='building')
            if expected:
                raise ProjectionUnavailable(availability='building')

    def conversations(self, question, budget):
        if getattr(self, 'analytics', None) is not None:
            yield from published_conversations(self, question, budget)
            return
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
        candidates = db.execute("""SELECT DISTINCT m.chat_id
            FROM account_messages AS m JOIN account_chats AS c
              ON c.creator_account_id=m.creator_account_id AND c.chat_id=m.chat_id
            WHERE m.creator_account_id=? AND m.is_deleted=0 AND c.is_deleted=0
              AND julianday(m.sent_at)>=julianday(?)-0.00002
              AND julianday(m.sent_at)<=julianday(?)+0.00002
            ORDER BY m.chat_id LIMIT ?""",
            (account, question.plan.start.isoformat(), question.plan.end.isoformat(),
             budget.limits.max_records - budget.records_examined + 1)).fetchall()
        budget.consume(len(candidates))
        chats = {row[0] for row in candidates}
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
            coverage = question_coverage(self.coverage.conversation(chat), question)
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


LIVE_CHAT = """
    AND NOT EXISTS (SELECT 1 FROM entity_tombstones AS t
        WHERE t.creator_account_id=c.creator_account_id AND t.entity_kind='chat' AND t.entity_id=c.chat_id)
    AND NOT EXISTS (SELECT 1 FROM deletion_barriers AS b
        WHERE b.creator_account_id=c.creator_account_id
          AND ((b.scope_kind='account' AND b.scope_key='*')
            OR (b.scope_kind='conversation' AND b.scope_key=c.chat_id)
            OR (b.scope_kind='participant' AND b.scope_key=c.platform_user_id)))
    AND NOT EXISTS (SELECT 1 FROM participant_deletion_chat_scopes AS p
        WHERE p.creator_account_id=c.creator_account_id AND p.chat_id=c.chat_id)
"""

LIVE_MESSAGE = LIVE_CHAT + """
    AND NOT EXISTS (SELECT 1 FROM entity_tombstones AS t
        WHERE t.creator_account_id=m.creator_account_id AND t.entity_kind='message' AND t.entity_id=m.message_id)
    AND NOT EXISTS (SELECT 1 FROM deletion_barriers AS b
        WHERE b.creator_account_id=m.creator_account_id AND b.scope_kind='message' AND b.scope_key=m.message_id)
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
        )
        SELECT r.chat_id,r.sent_at,r.removed_at FROM removed r
          LEFT JOIN account_chats c ON c.creator_account_id=:account AND c.chat_id=r.chat_id
          WHERE julianday(coalesce(sent_at,removed_at)) >= julianday(:start)-0.00002
            AND (sent_at IS NULL OR julianday(sent_at) <= julianday(:end)+0.00002)
            AND (r.chat_id IS NULL OR (c.is_deleted=0 {LIVE_CHAT}))
          LIMIT :limit
        """, {"account": account, "start": start, "end": end,
              "limit": limit})


def capture_removals(db, account):
    from app.analytics.query_execution import QuestionLimits

    limit = QuestionLimits().max_records + 1
    rows = _removed_rows(db, account, "0001-01-01", "9999-12-31", limit)
    return [(conversation_ref(account, chat) if chat else None, sent, removed)
            for chat, sent, removed in rows]


def retained_membership(analytics, generation, account, budget=None):
    """Check only the pinned conversation's source locators after a safety change."""
    from app.analytics.graph_analysis_facts import binary
    from app.analytics.opaque_refs import message_ref

    def present(db, key, ref):
        blocks = analytics.execute("""SELECT block_id,question_facts FROM generation_analysis_blocks
            WHERE generation_id=? AND conversation_ref=?""", (generation, binary(ref)))
        for block, facts in blocks:
            if not facts:
                return False
            if budget:
                budget.check()
            rows = json.loads(facts)[1]
            if budget:
                budget.consume(len(rows))
            slots = {row[2]: slot for slot, row in enumerate(rows)}
            refs = dict(analytics.execute("SELECT slot,message_ref FROM analysis_messages WHERE block_id=?", (block,)))
            if len(slots) != len(refs):
                return False
            ids = ','.join('?' for _ in slots)
            for loc, message in db.execute(f"""SELECT m.rowid,m.message_id FROM account_messages m
                    JOIN account_chats c USING(creator_account_id,chat_id)
                    WHERE m.creator_account_id=? AND m.chat_id=? AND m.rowid IN ({ids})
                    AND m.is_deleted=0 AND c.is_deleted=0""" + LIVE_MESSAGE, (account, key, *slots)):
                if refs[slots.pop(loc)] != binary(message_ref(account, key, message)):
                    return False
            if slots:
                return False
        return True
    return present


def published_conversations(scope, question, budget):
    from app.analytics.graph_analysis_facts import binary, opaque, timestamp
    from app.analytics.query_sql import bounded_sql

    db, snapshot = scope.analytics, question.snapshot
    activity = question.plan.question == "participant_activity_decline.v1"
    only = question.plan.filters.conversation_ref
    start = max(question.plan.start, question.retention_cutoff_exclusive)
    end = question.plan.end
    gaps = set()
    if activity:
        for ref, sent, at in scope.removals:
            budget.consume()
            if (start <= utc_instant(sent) <= end if sent else utc_instant(at) >= start):
                gaps.add(ref)
    removed = gaps - {None}
    pending = set(removed)
    with bounded_sql(db, budget):
        chats = db.execute("""SELECT conversation_ref FROM generation_analysis_blocks
            WHERE generation_id=? AND block_ordinal=0""" + (" AND conversation_ref=?" if only else ""),
            (snapshot.generation_id, binary(only)) if only else (snapshot.generation_id,))
        for (chat,) in chats:
            budget.consume()
            ref = opaque('c1', chat)
            pending.discard(ref)
            messages, selected, latest = [], False, None
            coverage = None
            blocks = db.execute("""SELECT s.block_id,s.question_facts FROM generation_analysis_blocks s
                JOIN analysis_blocks b USING(block_id)
                WHERE s.generation_id=? AND s.conversation_ref=? AND b.last_sent_at>=?
                  AND b.first_sent_at<=? ORDER BY s.block_ordinal DESC""",
                (snapshot.generation_id, chat, timestamp(start), timestamp(question.cutoff)))
            for block, data in blocks:
                budget.check()
                if not data:
                    raise ProjectionUnavailable(availability='building')
                coverage, bindings = json.loads(data)
                rows = db.execute("""SELECT slot,message_ref,sent_at FROM analysis_messages
                    WHERE block_id=? AND sent_at>=? AND sent_at<=? ORDER BY slot DESC""",
                    (block, timestamp(start), timestamp(question.cutoff)))
                done = False
                for slot, key, sent in rows:
                    budget.consume()
                    at = utc_instant(sent)
                    if at <= question.retention_cutoff_exclusive:
                        continue
                    if question.plan.question == 'no_later_creator_reply.v1' and selected and latest != at:
                        done = True
                        break
                    kind, role, rowid, version = bindings[slot]
                    if kind == 'system':
                        continue
                    latest = latest or at
                    if at < end or activity and at == end:
                        selected = True
                    elif question.plan.question == 'no_later_creator_reply.v1' and latest != at:
                        continue
                    reference = opaque("m1", key)
                    scope.locations[reference] = (ref, rowid, version)
                    messages.append(QuestionMessage(reference, at, role, kind))
                if done:
                    break
            status = question_coverage(coverage, question)
            if status == "complete" and (ref in removed or None in gaps):
                status = "partial"
            yield QuestionConversation(ref, tuple(reversed(messages)), status, ref in removed)
        for ref in pending:
            if only is None or only == ref:
                yield QuestionConversation(ref, (), "partial", True)
