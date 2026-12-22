"""Observe processing and identify a matching report without reading its contents."""
import hashlib
import json

from app.analytics.nlp_findings_store import encoded, require_erasure_idle
from app.analytics.nlp_report_maintenance import ReportMaintenanceRefused
from app.analytics.nlp_report_read import ReportReadUnavailable, progress_publication
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.analytics.query_sql import bounded_sql
from app.models.recurring_mentions import RecurringMentionsProgress
from app.nlp.profiles import read_profile


def progress_counts(db, row, now):
    ref = row["account_ref"]
    if row["progress_epoch"] <= 0 or db.execute(
        "SELECT 1 FROM nlp_sources INDEXED BY nlp_queue_expiry WHERE account_ref=? AND queue_valid_until<=? LIMIT 1",
        (ref, now),
    ).fetchone():
        raise ValueError("recurring_mentions_scan_unavailable")
    if row["progress_unknown"]:
        raise ValueError("recurring_mentions_outcome_unavailable")
    running = db.execute("""
        SELECT 1 FROM nlp_jobs j INDEXED BY nlp_one_running_job
        CROSS JOIN nlp_sources s ON s.account_ref=j.account_ref AND s.source_ref=j.source_ref
        WHERE j.state='running' AND j.expires_at>? AND j.account_ref=? AND j.selection_epoch=?
          AND j.source_version=s.source_version AND s.seen_epoch=? AND s.progress_epoch=? LIMIT 1
        """, (now, ref, row["selection_epoch"], row["scan_epoch"], row["progress_epoch"])).fetchone()
    counts = dict(assessed=row["progress_assessed"], partly_read=row["progress_partial"],
                  unreadable=row["progress_unreadable"], running=int(bool(running)))
    counts["pending"] = row["progress_total"] - sum(counts.values())
    if min(counts.values()) < 0:
        raise ValueError("recurring_mentions_scan_unavailable")
    return counts


def observe(findings, canonical_db, account, token, enrollment, profile_sha256, store_id, cutoff):
    ref = account_ref(account)
    if token is None:
        raise ValueError("recurring_mentions_scan_unavailable")
    budget = QuestionBudget(QuestionLimits(max_records=100_000, wall_clock_ms=2_000))
    now = cutoff.timestamp()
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
        signatures = {name: hashlib.sha256(sql.encode()).hexdigest() for name, sql in db.execute(
            "SELECT name,sql FROM sqlite_master WHERE name GLOB 'nlp_progress_*'")}
        digest = hashlib.sha256(json.dumps(signatures, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if (digest != '2f9f994b505548cd098dc50b3fdc8502f93658eee6e73094b9fe2b96e765e90f'
                or (through is not None and sweep[5] != head[0])):
            raise ValueError("recurring_mentions_scan_unavailable")
        counts = progress_counts(db, row, now)
    return RecurringMentionsProgress(account_ref=ref, enrollment_id=enrollment.enrollment_id,
        profile_sha256=profile_sha256, source_revision=token.revision, mode=enrollment.state,
        scan_complete=complete, discovered=sum(counts.values()), pending=counts["pending"],
        running=counts["running"], assessed=counts["assessed"], partly_read=counts["partly_read"], unreadable=counts["unreadable"],
        current_publication_id=pin if complete else None)
