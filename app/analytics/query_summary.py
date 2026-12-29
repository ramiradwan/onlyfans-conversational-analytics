"""Aggregate canonical metadata, then fetch only the requested page of evidence."""

from datetime import timedelta
from functools import lru_cache

from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.message_analysis.rows import DAY_US, microseconds, moment
from app.analytics.opaque_refs import conversation_ref, message_ref
from app.analytics.query_canonical import LIVE_MESSAGE, removed_chats
from app.analytics.query_contracts import (
    ACTIVITY_WEEK, ActivityQuestionRow, QuestionCoverage, QuestionPage, QuestionRow, activity_declined,
)
from app.analytics.query_execution import QuestionResultInvalid
from app.analytics.query_facts import imported_history_kind
from app.analytics.source_coverage import question_coverage
from app.persistence.retention import analysis_allowed_sql


# The date index is a coarse filter. Compare exact instants separately.
DATE_TOLERANCE_DAYS = 0.00002


def _role(document, chat, direction, sender, participant):
    kind = imported_history_kind(document, chat)
    if kind == "system":
        return None
    if kind != "message":
        return "unknown"
    if direction == "outbound":
        return "creator"
    return "participant" if sender == participant else "unknown"


def register_functions(db):
    db.create_function("question_role", 5, lru_cache(maxsize=1)(_role), deterministic=True)
    db.create_function("question_ref", 2, conversation_ref, deterministic=True)
    db.create_function("activity_declined", 2, activity_declined, deterministic=True)


def statement(db, activity):
    live = f"""m.creator_account_id=c.creator_account_id AND m.chat_id=c.chat_id
        AND m.is_deleted=0
        AND julianday(m.sent_at)<=julianday(:cutoff)+:tolerance
        AND retention_utc_us(m.sent_at) BETWEEN :low AND :high
        AND {analysis_allowed_sql(db)} {LIVE_MESSAGE}"""
    role = "question_role(m.event_kind_json,m.chat_id,m.direction,m.sender_platform_user_id,c.platform_user_id)"
    span = f"{live} AND julianday(m.sent_at)>=julianday(:start)-:tolerance"
    chats = """c.creator_account_id=:account AND c.is_deleted=0
               AND (:only IS NULL OR question_ref(:account,c.chat_id)=:only)"""
    if activity:
        facts = f"""SELECT m.chat_id,retention_utc_us(m.sent_at) sent,{role} role
            FROM account_chats c CROSS JOIN account_messages m WHERE {chats} AND {span}"""
        groups = """
            SELECT chat_id,count(*) messages,
                count(*) FILTER (WHERE role='participant' AND sent<:split) earlier,
                count(*) FILTER (WHERE role='participant' AND sent>=:split) recent,
                max(sent) FILTER (WHERE role='participant' AND sent<:split) first_at,
                min(sent) FILTER (WHERE role='participant' AND sent<:split) oldest,
                max(sent) FILTER (WHERE role='participant' AND sent>=:split) last_at,
                count(*)!=count(DISTINCT sent) OR max(role='unknown') uncertain
            FROM facts WHERE role IS NOT NULL GROUP BY chat_id
            UNION ALL
            SELECT g.chat_id,0,0,0,NULL,NULL,NULL,1 FROM gaps g
            WHERE g.chat_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM facts f WHERE f.chat_id=g.chat_id AND role IS NOT NULL)"""
        status = """CASE WHEN uncertain OR coverage!='complete' THEN 'unknown'
                         WHEN activity_declined(earlier,recent) AND oldest/:day!=first_at/:day THEN 'match'
                         ELSE 'other' END"""
    else:
        # Seek two non-system events in time order. Only the second instant
        # matters, because a tie leaves the last sender unknown.
        facts = f"""SELECT c.creator_account_id,c.chat_id,c.platform_user_id,
            (SELECT json_group_array(json_array(sent,role)) FROM (
                SELECT retention_utc_us(m.sent_at) sent,{role} role
                FROM account_messages m WHERE {span} AND role IS NOT NULL
                ORDER BY julianday(m.sent_at) DESC,sent DESC LIMIT 2
            )) latest FROM account_chats c WHERE {chats}"""
        groups = f"""
            SELECT c.chat_id,1 messages,NULL earlier,NULL recent,NULL first_at,
                json_extract(latest,'$[0][0]') last_at,json_extract(latest,'$[0][1]') role,
                json_extract(latest,'$[0][0]') IS json_extract(latest,'$[1][0]')
                    OR json_extract(latest,'$[0][1]')='unknown' uncertain
            FROM facts c WHERE last_at IS NOT NULL AND (last_at<:end OR EXISTS (
                SELECT 1 FROM account_messages m WHERE {span}
                  AND julianday(m.sent_at)<=julianday(:until)+:tolerance
                  AND retention_utc_us(m.sent_at)<:end AND {role} IS NOT NULL))"""
        status = """CASE WHEN uncertain THEN 'unknown' WHEN role='participant' THEN 'match' ELSE 'other' END"""

    gaps = removed_chats(db) if activity else "SELECT NULL AS chat_id WHERE 0"
    return f"""WITH gaps AS MATERIALIZED ({gaps}), facts AS MATERIALIZED ({facts}),
    grouped AS ({groups}), covered AS MATERIALIZED (
        SELECT g.*,question_ref(:account,g.chat_id) ref,
               question_coverage(missing.chat_id IS NOT NULL OR EXISTS (SELECT 1 FROM gaps WHERE chat_id IS NULL),
                                 h.history_started_at,h.head_reconciled_through) coverage
        FROM grouped g LEFT JOIN gaps missing USING(chat_id)
        LEFT JOIN coverage_members h ON h.creator_account_id=:account
             AND h.generation_id=:generation AND h.conversation_id=g.chat_id
        WHERE :only IS NULL OR question_ref(:account,g.chat_id)=:only
    ), classified AS MATERIALIZED (
        SELECT *,coalesce(last_at,first_at) newest,{status} status FROM covered
    ), totals AS (
        SELECT count(*) evaluated,count(*) FILTER (WHERE status='match') matches,
            count(*) FILTER (WHERE status='unknown') undetermined,max(coverage) history,
            sum(messages) messages FROM classified
    ), page AS (
        SELECT * FROM classified WHERE status='match'
          AND (:after IS NULL OR newest<:after OR (newest=:after AND ref>:ref))
        ORDER BY newest DESC,ref LIMIT :limit
    )
    SELECT * FROM totals LEFT JOIN page ON 1 ORDER BY newest DESC,ref"""


def fetch_page(scope, question, after, budget):
    plan = question.plan
    db, account = scope.connection, scope.account
    activity = plan.question == "participant_activity_decline.v1"
    start = plan.start
    if question.retention_cutoff_exclusive is not None:
        start = max(start, question.retention_cutoff_exclusive + timedelta(microseconds=1))
    generation = scope.coverage.generation
    through = scope.reading.confirmed_through

    @lru_cache(maxsize=32)
    def history_coverage(began, reconciled):
        proof = None if generation is None else dict(generation, history_started_at=began,
                                                    head_reconciled_through=reconciled)
        return question_coverage(proof, question, through)

    def coverage(missing, began, reconciled):
        value = history_coverage(began, reconciled)
        return "partial" if missing and value == "complete" else value

    register_functions(db)
    db.create_function("question_coverage", 3, coverage)
    params = dict(account=account, start=start.isoformat(), cutoff=question.cutoff.isoformat(), until=plan.end.isoformat(),
                  low=microseconds(start), high=microseconds(question.cutoff), end=microseconds(plan.end),
                  split=microseconds(plan.end - ACTIVITY_WEEK), day=DAY_US, tolerance=DATE_TOLERANCE_DAYS,
                  generation=generation["generation_id"] if generation else None,
                  only=plan.filters.conversation_ref, after=microseconds(after.evidence_at) if after else None,
                  ref=after.conversation_ref if after else None,
                  limit=min(plan.page_size + 1, budget.limits.max_records - budget.records_examined + 1))
    page = db.execute(statement(db, activity), params).fetchall()
    budget.consume(len(page))
    budget.aggregate_count = page[0]["evaluated"]
    return page


def answer(scope, question, after, budget):
    plan = question.plan
    db, account = scope.connection, scope.account
    activity = plan.question == "participant_activity_decline.v1"
    page = fetch_page(scope, question, after, budget)
    stats = page[0]

    def evidence(chat, sent):
        at = moment(sent)
        budget.consume()
        row = db.execute(f"""SELECT m.message_id FROM account_messages m
            JOIN account_chats c USING (creator_account_id,chat_id)
            WHERE m.creator_account_id=? AND m.chat_id=? AND m.is_deleted=0 AND c.is_deleted=0
              AND julianday(m.sent_at)=julianday(?) AND retention_utc_us(m.sent_at)=?
              AND {analysis_allowed_sql(db)} {LIVE_MESSAGE}
              AND question_role(m.event_kind_json,m.chat_id,m.direction,m.sender_platform_user_id,c.platform_user_id)
                  ='participant' LIMIT 1""", (account, chat, at.isoformat(), sent)).fetchone()
        if row is None:
            raise QuestionResultInvalid()
        ref = message_ref(account, chat, row[0])
        location = EvidenceLocation(conversation_id=chat, message_id=row[0])
        return scope.evidence(location, ref, at, budget)

    rows = []
    for row in page[:plan.page_size]:
        if row["chat_id"] is None:
            break
        references = tuple(evidence(row["chat_id"], at) for at in (row["last_at"], row["first_at"]) if at is not None)
        fields = dict(account_ref=question.account_ref, conversation_ref=row["ref"], evidence=references,
                      latest_evidence_at=moment(row["newest"]), coverage=row["coverage"])
        rows.append(ActivityQuestionRow(**fields, reason="participant_activity_decline",
                                        earlier_messages=row["earlier"], recent_messages=row["recent"])
                    if activity else QuestionRow(**fields, reason="no_later_creator_reply"))
    scope.check(budget)
    history = stats["history"] or "unknown"
    if history == "complete" and not plan.filters.conversation_ref and not scope.reading.complete:
        history = "partial"
    return QuestionPage(rows=tuple(rows), evaluated_conversation_count=stats["evaluated"],
                        total_matching_conversations=stats["matches"], undetermined_conversation_count=stats["undetermined"],
                        coverage=QuestionCoverage(history=history, ordering="inferred" if stats["messages"] else "unknown"),
                        has_more=len(page) > plan.page_size)
