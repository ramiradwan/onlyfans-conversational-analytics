"""Observe processing and identify a matching report without reading its contents."""
from collections import Counter
import json

from app.analytics.canonical_source import incoming_participant_times
from app.analytics.nlp_findings_store import encoded, require_erasure_idle
from app.analytics.nlp_report_maintenance import ReportMaintenanceRefused
from app.analytics.nlp_report_read import ReportReadUnavailable, progress_publication
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.analytics.query_sql import bounded_sql
from app.analytics.historical_derivation import historical_retention_cutoff
from app.models.recurring_mentions import RecurringMentionsProgress
from app.nlp.profiles import read_profile


def observe(findings, canonical_db, account, token, enrollment, profile_sha256, store_id, cutoff):
    ref = account_ref(account)
    if token is None:
        raise ValueError("recurring_mentions_scan_unavailable")
    budget = QuestionBudget(QuestionLimits(max_records=100_000, wall_clock_ms=2_000))
    start = historical_retention_cutoff(cutoff)
    now = cutoff.timestamp()
    counts = Counter()
    with findings.database.read_snapshot() as db, bounded_sql(db, budget), bounded_sql(canonical_db, budget):
        require_erasure_idle(db, ref)
        try:
            pair, selection, pin = progress_publication(canonical_db, db, account, cutoff)
        except (ReportMaintenanceRefused, ReportReadUnavailable):
            raise ValueError("recurring_mentions_scan_unavailable") from None
        if selection[1:4] != ('selected', enrollment.enrollment_id, profile_sha256):
            raise ValueError("recurring_mentions_scan_unavailable")
        head = canonical_db.execute('SELECT queue_revision FROM analytics_change_heads WHERE creator_account_id=?',
                                    (account,)).fetchone()
        row = db.execute("""SELECT a.*,p.sweep,p.initialized,p.applied_revision
                            FROM nlp_accounts a JOIN nlp_enrollment_reconciliation e USING(account_ref)
                            JOIN nlp_queue_positions p USING(account_ref)
                            WHERE a.account_ref=? AND e.canonical_store_id=? AND e.enrollment_id=?
                              AND e.mode_version=? AND e.profile_sha256=? AND a.mode=?
                              AND p.store_id=(SELECT store_id FROM projection_store_identity WHERE singleton=1)
                              AND p.canonical_pair=? AND p.selection=? AND p.source_token=?""",
                         (ref, store_id, enrollment.enrollment_id, enrollment.mode_version,
                          profile_sha256, enrollment.state, encoded(pair).decode(), encoded(selection).decode(),
                          encoded([token.schema, token.value, token.revision]).decode())).fetchone()
        if head is None or row is None or read_profile(row["profile_json"]).identity_digest() != profile_sha256:
            raise ValueError("recurring_mentions_scan_unavailable")
        complete = bool(row["initialized"] and row["applied_revision"] == head[0])
        sweep = json.loads(row["sweep"])
        # During initial discovery count only the verified prefix of this account.
        through = sweep[3] if sweep and sweep[0] == 'account' else None
        if not complete and through is None:
            raise ValueError("recurring_mentions_scan_unavailable")
        cursor = db.execute("""
            SELECT s.conversation_id,s.message_id,j.state,j.expires_at,j.mention_outcome
            FROM nlp_sources s
            LEFT JOIN nlp_jobs j ON j.account_ref=s.account_ref AND j.source_ref=s.source_ref
                 AND j.source_version=s.source_version AND j.selection_epoch=?
            WHERE s.account_ref=? AND s.seen_epoch=? AND (? IS NULL OR s.message_id<=?)
            """, (row["selection_epoch"], ref, row["scan_epoch"], through, through))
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
                    if item["mention_outcome"] is None:
                        raise ValueError("recurring_mentions_outcome_unavailable")
                    counts[item["mention_outcome"]] += 1
                elif state == "abandoned":
                    counts["unreadable"] += 1
                elif state == "running" and item["expires_at"] is not None and item["expires_at"] > now:
                    counts["running"] += 1
                else:
                    counts["pending"] += 1
    return RecurringMentionsProgress(account_ref=ref, enrollment_id=enrollment.enrollment_id,
        profile_sha256=profile_sha256, source_revision=token.revision, mode=enrollment.state,
        scan_complete=complete, discovered=sum(counts.values()), pending=counts["pending"],
        running=counts["running"], assessed=counts["assessed"], partly_read=counts["partly_read"], unreadable=counts["unreadable"],
        current_publication_id=pin if complete else None)
