"""Bounded source selection within a gateway-owned canonical connection."""

from datetime import timedelta
import json
from functools import cached_property
from itertools import groupby, islice
from operator import itemgetter

from app.analytics.errors import CanonicalAccountNotFound, ProjectionUnavailable
from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.opaque_refs import conversation_ref, message_ref
from app.analytics.query_contracts import utc_instant
from app.analytics.query_execution import QuestionLimitExceeded
from app.analytics.query_facts import QuestionConversation, QuestionMessage
from app.analytics.query_publication import reading
from app.analytics.source_coverage import AcquisitionCoverage, question_coverage
from app.analytics.query_facts import imported_history_kind
from app.persistence.deletion_scope import covered


class CanonicalQuestionScope:
    def __init__(self, connection, account, budget, *, published=False):
        self.published = published
        self.cut = None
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

    @cached_property
    def reading(self):
        self.budget.consume()
        return reading(self.connection, self.account, publication=getattr(self, "pinned", None),
                       recorded=getattr(self, "recorded_reading", None))

    def conversation_coverage(self, chat, question):
        through = self.reading.confirmed_through
        return question_coverage(self.coverage.conversation(chat), question, through)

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

    def reply_candidates(self, question, budget):
        rows = self.connection.execute("""SELECT chat_id FROM account_chats
            WHERE creator_account_id=? AND is_deleted=0 ORDER BY chat_id LIMIT ?""",
            (self.account, budget.limits.max_records - budget.records_examined + 1))
        for row in rows:
            budget.consume()
            yield row[0], None

    def activity_chats(self, question, budget):
        db, account = self.connection, self.account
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
        yield from (row[0] for row in candidates)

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


def capture_removals(db, account):
    from app.analytics.query_execution import QuestionLimits

    limit = QuestionLimits().max_records + 1
    rows = _removed_rows(db, account, "0001-01-01", "9999-12-31", limit)
    return [(conversation_ref(account, chat) if chat else None, sent, removed)
            for chat, sent, removed in rows]


def removals_match(db, account, watermark):
    """Compare activity evidence including duplicate rows, independent of SQL order."""
    from collections import Counter

    recorded = watermark.get("removals", [])
    return (isinstance(recorded, list)
            and all(isinstance(row, list) and len(row) == 3 for row in recorded)
            and Counter(map(tuple, recorded)) == Counter(capture_removals(db, account)))


def retained_membership(analytics, generation, account, budget=None):
    """Check only the pinned conversation's source locators after a safety change."""
    from app.analytics.graph_analysis_facts import binary
    from app.analytics.opaque_refs import message_ref

    def present(db, key, ref):
        rows = analytics.execute("""SELECT question,message_ref FROM selected_analysis_messages
            WHERE generation_id=? AND conversation_ref=?""", (generation, binary(ref)))
        # A graph without analysis rows cannot prove that its messages survived.
        found = False
        while group := rows.fetchmany(128):
            found = True
            if budget:
                budget.check()
                budget.consume(len(group))
            if any(not question for question, _ in group):
                return False
            slots = {json.loads(question)[2]: reference for question, reference in group}
            if len(slots) != len(group):
                return False
            ids = ','.join('?' for _ in slots)
            for loc, message in db.execute(f"""SELECT m.rowid,m.message_id FROM account_messages m
                    JOIN account_chats c USING(creator_account_id,chat_id)
                    WHERE m.creator_account_id=? AND m.chat_id=? AND m.rowid IN ({ids})
                    AND m.is_deleted=0 AND c.is_deleted=0""" + LIVE_MESSAGE, (account, key, *slots)):
                if slots.pop(loc) != binary(message_ref(account, key, message)):
                    return False
            if slots:
                return False
        return found
    return present


def _published_chats(db, generation, only, start, cutoff):
    """Fetch the newest row and its tie check in the same statement as coverage."""
    bounds = (generation, start, cutoff)
    if isinstance(only, tuple):
        restriction = " AND c.conversation_ref IN (" + ",".join("?" for _ in only) + ")"
        keys = only
    else:
        restriction = " AND c.conversation_ref=?4" if only else ""
        keys = (only,) if only else ()
    chats = db.execute("""
        SELECT c.row_id,c.conversation_ref,c.coverage,m.question,m.message_ref,m.sent_at
        FROM selected_analysis_metrics c
        LEFT JOIN analysis_messages m ON m.row_id IN (
            SELECT row_id FROM selected_analysis_messages
            WHERE generation_id=?1 AND conversation_ref=c.conversation_ref
                AND sent_at>=?2 AND sent_at<=?3
            ORDER BY sent_at DESC,stream_epoch DESC,source_seq DESC,message_id DESC LIMIT 2)
        WHERE c.generation_id=?1""" + restriction + """
        ORDER BY c.conversation_ref,c.row_id,m.sent_at DESC,m.stream_epoch DESC,m.source_seq DESC,m.message_id DESC
        """, (*bounds, *keys))
    # groupby can request another row after the lease closes its exhausted cursor.
    for _, group in groupby((row for row in chats), itemgetter(0)):
        first = next(group)
        yield first[1], first[2], _published_rows(db, bounds, first, group)


def _published_rows(db, bounds, first, group):
    if first[4] is None:
        return
    yield first[3:]
    second = next(group, None)
    if second is None:
        return
    yield second[3:]
    # Ties, system rows, later replies and activity can require more of the same pinned range.
    yield from db.execute("""
        SELECT question,message_ref,sent_at FROM selected_analysis_messages
        WHERE generation_id=?1 AND conversation_ref=?4 AND sent_at>=?2 AND sent_at<=?3
        ORDER BY sent_at DESC,stream_epoch DESC,source_seq DESC,message_id DESC LIMIT -1 OFFSET 2
        """, (*bounds, first[1]))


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
        keys = binary(only) if only else getattr(scope, 'reply_refs', None)
        chats = _published_chats(db, snapshot.generation_id, keys,
                                 timestamp(start), timestamp(question.cutoff))
        for chat, data, rows in chats:
            budget.consume()
            ref = opaque('c1', chat)
            pending.discard(ref)
            messages, selected, latest = [], False, None
            if not data:
                raise ProjectionUnavailable(availability='building')
            coverage = json.loads(data)
            for binding, key, sent in rows:
                budget.consume()
                at = utc_instant(sent)
                if at <= question.retention_cutoff_exclusive:
                    continue
                if question.plan.question == 'no_later_creator_reply.v1' and selected and latest != at:
                    break
                if not binding:
                    raise ProjectionUnavailable(availability='building')
                kind, role, rowid, version = json.loads(binding)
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
            status = question_coverage(coverage, question, scope.reading.confirmed_through)
            if status == "complete" and (ref in removed or None in gaps):
                status = "partial"
            yield QuestionConversation(ref, tuple(reversed(messages)), status, ref in removed)
        for ref in pending:
            if only is None or only == ref:
                yield QuestionConversation(ref, (), "partial", True)
