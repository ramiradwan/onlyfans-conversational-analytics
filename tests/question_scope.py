"""Independent candidate scan for comparing row-backed message selection."""

from datetime import datetime, timedelta, timezone

from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.opaque_refs import conversation_ref, message_ref
from app.analytics.query_canonical import CanonicalQuestionScope, LIVE_MESSAGE, removed_chats
from app.analytics.source_coverage import question_coverage
from app.persistence.deletion_scope import retention_utc_us
from app.analytics.query_contracts import utc_instant
from app.analytics.query_facts import QuestionConversation, QuestionMessage, imported_history_kind
from app.analytics.query_summary import DATE_TOLERANCE_DAYS
from app.persistence.retention import analysis_allowed_sql
from app.persistence.factory import create_canonical_repositories

ACCOUNT = "synthetic-question-owner"
NOW = datetime(2026, 9, 18, 12, tzinfo=timezone.utc)


def chat_database(tmp_path):
    """One saved conversation, without starting analysis."""
    database = create_canonical_repositories("sqlite", canonical_path=tmp_path/"canonical.sqlite3").database
    with database.transaction() as db:
        db.execute("""INSERT INTO account_heads(creator_account_id, canonical_revision, updated_at)
                      VALUES (?, 1, ?)""", (ACCOUNT, NOW.isoformat()))
        db.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,
            platform_user_id,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
            VALUES (?,'chat-0','full','synthetic-person','chat-hash',1,1,0,?)""", (ACCOUNT, NOW.isoformat()))
    return database


def insert_message(db, message_id, sent_at, sequence=0, *, text="Sample"):
    db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,
        sender_platform_user_id,text,sent_at,direction,content_hash,winning_stream_epoch,
        winning_source_seq,is_deleted,updated_at) VALUES (?,?,'chat-0','synthetic-person',?,?,?,'message-hash',1,?,0,?)""",
        (ACCOUNT, message_id, text, sent_at.isoformat(),
         "inbound" if sequence % 2 == 0 else "outbound", sequence, NOW.isoformat()))


class FullScanQuestionScope(CanonicalQuestionScope):
    def conversation_coverage(self, chat, question):
        through = self.reading.confirmed_through
        return question_coverage(self.coverage.conversation(chat), question, through)

    def _removed_activity(self, start, end, budget):
        """An erased message cannot supply evidence that activity fell."""
        rows = self.connection.execute(removed_chats(self.connection) + " LIMIT :limit", dict(
            account=self.account, low=retention_utc_us(start.isoformat()), high=retention_utc_us(end.isoformat()),
            limit=budget.limits.max_records - budget.records_examined + 1))
        gaps = {row[0] for row in rows}
        budget.consume(len(gaps))
        return gaps

    def conversations(self, question, budget):
        if question.plan.question == "no_later_creator_reply.v1":
            yield from reply_conversations(self, question, budget)
            return
        db, account = self.connection, self.account
        activity = question.plan.question == "participant_activity_decline.v1"
        cutoff = question.retention_cutoff_exclusive
        start = cutoff or question.plan.start
        gaps = set()
        if activity:
            start = max(cutoff + timedelta(microseconds=1), question.plan.start) if cutoff else question.plan.start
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
                """ + LIVE_MESSAGE + f" AND {analysis_allowed_sql(db)} ORDER BY m.sent_at,m.message_id LIMIT ?",
                (account, chat, start.isoformat(),
                 question.cutoff.isoformat(),
                 budget.limits.max_records - budget.records_examined + 1)).fetchall()
            budget.consume(len(records))
            messages = []
            for record in records:
                budget.check()
                at = utc_instant(record["sent_at"])
                if at > question.cutoff or at < start or (cutoff is not None and at <= cutoff):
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

    def reply_candidates(self, question, budget):
        rows = self.connection.execute("""SELECT chat_id FROM account_chats
            WHERE creator_account_id=? AND is_deleted=0 ORDER BY chat_id LIMIT ?""",
            (self.account, budget.limits.max_records - budget.records_examined + 1))
        for row in rows:
            budget.consume()
            yield row[0]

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


def reply_conversations(scope, question, budget):
    db, account = scope.connection, scope.account

    def records(chat, start, end):
        return db.execute('''SELECT m.message_id,m.sent_at,m.direction,
            m.sender_platform_user_id,c.platform_user_id,m.event_kind_json,julianday(m.sent_at) AS indexed_time
            FROM account_messages m JOIN account_chats c
              ON c.creator_account_id=m.creator_account_id AND c.chat_id=m.chat_id
            WHERE m.creator_account_id=? AND m.chat_id=? AND m.is_deleted=0 AND c.is_deleted=0
              AND julianday(m.sent_at)>=julianday(?)-?
              AND julianday(m.sent_at)<=julianday(?)+?''' + LIVE_MESSAGE + ' AND ' + analysis_allowed_sql(db) + '''
            ORDER BY julianday(m.sent_at) DESC,m.message_id LIMIT ?''',
            (account, chat, start.isoformat(), DATE_TOLERANCE_DAYS,
             end.isoformat(), DATE_TOLERANCE_DAYS,
             budget.limits.max_records - budget.records_examined + 1))

    def message(row, chat):
        ref = message_ref(account, chat, str(row['message_id']))
        scope.locations[ref] = EvidenceLocation(conversation_id=chat, message_id=str(row['message_id']))
        role = 'creator' if row['direction'] == 'outbound' else (
            'participant' if row['sender_platform_user_id'] == row['platform_user_id'] else 'unknown')
        return QuestionMessage(ref, utc_instant(row['sent_at']), role,
                               imported_history_kind(row['event_kind_json'], chat))

    cutoff = question.retention_cutoff_exclusive
    start = max(question.plan.start, cutoff) if cutoff is not None else question.plan.start
    for chat in scope.reply_candidates(question, budget):
        ref = conversation_ref(account, chat)
        if question.plan.filters.conversation_ref not in {None, ref}:
            continue
        selected = None
        for row in records(chat, start, min(question.plan.end, question.cutoff)):
            budget.consume()
            if imported_history_kind(row['event_kind_json'], chat) == 'system':
                continue
            at = utc_instant(row['sent_at'])
            if start <= at < question.plan.end and (cutoff is None or at > cutoff) and at <= question.cutoff:
                selected = row
                break
        if selected is None:
            continue
        latest, newest, indexed_end = [], None, None
        for row in records(chat, start, question.cutoff):
            budget.consume()
            if imported_history_kind(row['event_kind_json'], chat) == 'system':
                continue
            if indexed_end is not None and row['indexed_time'] < indexed_end - DATE_TOLERANCE_DAYS:
                break
            at = utc_instant(row['sent_at'])
            if at < start or (cutoff is not None and at <= cutoff) or at > question.cutoff:
                continue
            if indexed_end is None:
                indexed_end = row['indexed_time']
            if newest is None or at > newest:
                latest, newest = [row], at
            elif at == newest:
                latest.append(row)
        rows = {str(row['message_id']): row for row in [selected, *latest]}
        coverage = scope.conversation_coverage(chat, question)
        yield QuestionConversation(ref, tuple(message(row, chat) for row in rows.values()), coverage)
    scope.check(budget)
