"""Select range evidence and latest-message ties without loading a whole thread."""

import json

from app.analytics.errors import ProjectionUnavailable
from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.opaque_refs import conversation_ref, message_ref
from app.analytics.query_contracts import utc_instant
from app.analytics.query_facts import QuestionConversation, QuestionMessage
from app.analytics.query_facts import imported_history_kind
from app.analytics.source_coverage import question_coverage

# SQLite's date index is a coarse filter; Python verifies exact source instants.
DATE_TOLERANCE_DAYS = 0.00002


def reply_witnesses(scope, question, places):
    """Read one joined fact per candidate. An uncertain latest message needs the exact range read."""
    from app.analytics.query_canonical import LIVE_MESSAGE

    generation = scope.coverage.generation
    rows = scope.connection.execute("""
        SELECT m.chat_id,m.message_id,m.sent_at,m.direction,m.sender_platform_user_id,c.platform_user_id,
            m.event_kind_json,h.history_started_at,h.head_reconciled_through,
            (m.is_deleted=0 AND c.is_deleted=0 """ + LIVE_MESSAGE + """
             AND NOT EXISTS (SELECT 1 FROM account_messages newer
                 WHERE newer.creator_account_id=m.creator_account_id AND newer.chat_id=m.chat_id
                   AND newer.is_deleted=0
                   AND julianday(newer.sent_at)>=julianday(m.sent_at)-:tolerance
                   AND julianday(newer.sent_at)<=julianday(:cutoff)+:tolerance
                   AND newer.rowid<>m.rowid)) AS unique_latest
        FROM account_messages m JOIN account_chats c USING (creator_account_id,chat_id)
        LEFT JOIN coverage_members h ON h.creator_account_id=m.creator_account_id
             AND h.generation_id=:generation AND h.conversation_id=m.chat_id
        WHERE +m.creator_account_id=:account AND m.rowid IN (SELECT value FROM json_each(:places))""",
        dict(account=scope.account, places=json.dumps(places), cutoff=question.cutoff.isoformat(),
             tolerance=DATE_TOLERANCE_DAYS, generation=generation["generation_id"] if generation else None))
    seen = set()
    count = 0
    for row in rows:
        count += 1
        chat = row["chat_id"]
        # A chat can have both counted and failed messages. The time check covers both.
        if chat not in seen:
            seen.add(chat)
            yield chat, row if row["unique_latest"] else None
    if count != len(places):
        raise ProjectionUnavailable(availability="building")


def reply_conversations(scope, question, budget):
    from app.analytics.query_canonical import LIVE_MESSAGE

    db, account = scope.connection, scope.account

    def records(chat, start, end):
        return db.execute('''SELECT m.message_id,m.sent_at,m.direction,
            m.sender_platform_user_id,c.platform_user_id,m.event_kind_json,julianday(m.sent_at) AS indexed_time
            FROM account_messages m JOIN account_chats c
              ON c.creator_account_id=m.creator_account_id AND c.chat_id=m.chat_id
            WHERE m.creator_account_id=? AND m.chat_id=? AND m.is_deleted=0 AND c.is_deleted=0
              AND julianday(m.sent_at)>=julianday(?)-?
              AND julianday(m.sent_at)<=julianday(?)+?''' + LIVE_MESSAGE + '''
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

    for chat, witness in scope.reply_candidates(question, budget):
        ref = conversation_ref(account, chat)
        if question.plan.filters.conversation_ref not in {None, ref}:
            continue
        if witness is not None:
            latest = message(witness, chat)
            if (latest.kind != "system" and question.plan.start <= latest.sent_at < question.plan.end
                    and question.retention_cutoff_exclusive < latest.sent_at <= question.cutoff):
                generation = scope.coverage.generation
                proof = None if generation is None else dict(generation, history_started_at=witness["history_started_at"],
                                                            head_reconciled_through=witness["head_reconciled_through"])
                coverage = question_coverage(proof, question, scope.reading.confirmed_through)
                yield QuestionConversation(ref, (latest,), coverage)
                continue
        selected = None
        for row in records(chat, max(question.plan.start, question.retention_cutoff_exclusive),
                           min(question.plan.end, question.cutoff)):
            budget.consume()
            if imported_history_kind(row['event_kind_json'], chat) == 'system':
                continue
            at = utc_instant(row['sent_at'])
            if question.plan.start <= at < question.plan.end and question.retention_cutoff_exclusive < at <= question.cutoff:
                selected = row
                break
        if selected is None:
            continue
        latest, newest, indexed_end = [], None, None
        for row in records(chat, question.retention_cutoff_exclusive, question.cutoff):
            budget.consume()
            if imported_history_kind(row['event_kind_json'], chat) == 'system':
                continue
            if indexed_end is not None and row['indexed_time'] < indexed_end - DATE_TOLERANCE_DAYS:
                break
            at = utc_instant(row['sent_at'])
            if not question.retention_cutoff_exclusive < at <= question.cutoff:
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
