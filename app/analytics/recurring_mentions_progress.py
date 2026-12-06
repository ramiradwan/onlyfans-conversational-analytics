"""Observe current recurring-mentions work without opening a publication."""
from collections import Counter

from app.analytics.canonical_source import incoming_participant_times
from app.analytics.nlp_findings_store import findings_scan_identity, require_erasure_idle
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.analytics.query_sql import bounded_sql
from app.analytics.recurring_mentions import recurring_mentions_start
from app.models.recurring_mentions import RecurringMentionsProgress
from app.nlp.profiles import read_profile


def observe(findings, canonical_db, account, identity, enrollment, profile_sha256, store_id, cutoff):
    ref = account_ref(account)
    if identity is None:
        raise ValueError("recurring_mentions_scan_unavailable")
    scan = findings_scan_identity(identity.revision, identity.content_digest)
    budget = QuestionBudget(QuestionLimits(max_records=100_000, wall_clock_ms=2_000))
    start = recurring_mentions_start(cutoff)
    now = cutoff.timestamp()
    counts = Counter()
    with findings.database.read_snapshot() as db, bounded_sql(db, budget), bounded_sql(canonical_db, budget):
        require_erasure_idle(db, ref)
        row = db.execute("""SELECT a.* FROM nlp_accounts a JOIN nlp_enrollment_reconciliation e USING(account_ref)
                            WHERE a.account_ref=? AND e.canonical_store_id=? AND e.enrollment_id=?
                              AND e.mode_version=? AND e.profile_sha256=? AND a.mode=? AND a.scan_identity=?""",
                         (ref, store_id, enrollment.enrollment_id, enrollment.mode_version,
                          profile_sha256, enrollment.state, scan)).fetchone()
        if row is None or read_profile(row["profile_json"]).identity_digest() != profile_sha256:
            raise ValueError("recurring_mentions_scan_unavailable")
        cursor = db.execute("""
            SELECT s.conversation_id,s.message_id,j.state,j.expires_at,
                   CASE WHEN j.state='done' THEN (
                     SELECT json_extract(t.value,'$.result.payload.outcome')
                     FROM json_each(CAST(r.document AS TEXT), '$.tasks') t
                     WHERE json_extract(t.value,'$.result.payload.task')='concept_mentions'
                   ) END AS outcome
            FROM nlp_sources s
            LEFT JOIN nlp_jobs j ON j.account_ref=s.account_ref AND j.source_ref=s.source_ref
                 AND j.source_version=s.source_version AND j.selection_epoch=?
            LEFT JOIN nlp_records r ON r.account_ref=j.account_ref AND r.record_digest=j.record_digest
            WHERE s.account_ref=? AND s.seen_epoch=?
            """, (row["selection_epoch"], ref, row["scan_epoch"]))
        while batch := cursor.fetchmany(64):
            budget.consume(len(batch))
            times = incoming_participant_times(canonical_db, account,
                tuple((item["conversation_id"], item["message_id"]) for item in batch))
            for item in batch:
                date = times.get((item["conversation_id"], item["message_id"]))
                if date is None or not start < date <= cutoff:
                    continue
                state = item["state"]
                if state == "done":
                    outcome = item["outcome"]
                    if outcome is None:
                        raise ValueError("recurring_mentions_outcome_unavailable")
                    if outcome in ("assessed_findings", "assessed_no_match"):
                        counts["assessed"] += 1
                    elif outcome == "partial":
                        counts["partly_read"] += 1
                    elif outcome == "unprocessed":
                        counts["pending"] += 1
                    else:
                        counts["unreadable"] += 1
                elif state == "abandoned":
                    counts["unreadable"] += 1
                elif state == "running" and item["expires_at"] is not None and item["expires_at"] > now:
                    counts["running"] += 1
                else:
                    counts["pending"] += 1
    return RecurringMentionsProgress(account_ref=ref, enrollment_id=enrollment.enrollment_id,
        profile_sha256=profile_sha256, source_revision=identity.revision, mode=enrollment.state,
        scan_complete=bool(row["scan_complete"]), discovered=sum(counts.values()), pending=counts["pending"],
        running=counts["running"], assessed=counts["assessed"], partly_read=counts["partly_read"], unreadable=counts["unreadable"],
        notification_revision=row["notification_revision"], acknowledged_revision=row["acknowledged_revision"])
