"""Independent candidate scan for comparing row-backed message selection."""

from datetime import datetime, timezone

from app.analytics.query_canonical import CanonicalQuestionScope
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
