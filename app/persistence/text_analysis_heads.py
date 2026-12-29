"""One marker for the state behind an account's text-analysis answers."""
import hashlib
import json

from app.persistence.database import held_answers, retention_utc_us
from app.persistence.retention import account_retention


def _deadlines(raw):
    """Return the times after which a stored operation is answered differently."""
    record = json.loads(raw)
    replies = [json.loads(record[name]["body"]) for name in ("entry", "decision", "authorized", "latest") if record.get(name)]
    times = [record.get("operation_expires_at"), record.get("confirmation_expires_at"),
             *(reply.get("expires_at") for reply in replies)]
    return [retention_utc_us(value) for value in times if value]


def _access(authentication):
    """Keep the store-wide part of the marker until the next commit. Compare deadlines on every call."""
    answers = held_answers(authentication.database.path).current()
    if "analysis" in answers:
        return answers["analysis"]
    with authentication.database.read_snapshot() as db:
        state, times = [authentication.read_epoch(db).value], []
        for sql in ("SELECT flow_id,version,data FROM text_analysis_native_acquisitions WHERE journal_id IN "
                    "(SELECT max(journal_id) FROM text_analysis_native_acquisitions GROUP BY scope_sha256,kind)",
                    "SELECT flow_id,version,metadata FROM text_analysis_reissue_operations"):
            operations = db.execute(sql).fetchall()
            state.append([(flow, version) for flow, version, _ in operations])
            times += [time for *_, raw in operations for time in _deadlines(raw)]
    answers["analysis"] = state, times
    return state, times


def text_analysis_head(canonical, authentication, account, *, now, services=(), schedule=None):
    """Fingerprint what the answers are read from. `schedule` gets the seconds until a known time changes one.

    `canonical` is an open read of the message store, `authentication` the access store.
    """
    def rows(db, sql, *values):
        return [tuple(row) for row in db.execute(sql, values)]

    # The account index also holds every licensed job. A saved preview ends with its oldest message, whose time its
    # scope keeps: a changed message removes the preview.
    previews = rows(canonical, "SELECT i.job_id,i.state,CASE i.state WHEN 'committed' THEN "
                               "(SELECT json_extract(CAST(document AS TEXT),'$.scope.earliest') "
                               "FROM text_analysis_preview_capsules WHERE job_id=i.job_id) END "
                               "FROM text_analysis_intents i INDEXED BY text_analysis_intents_preview "
                               "WHERE i.authority_kind='preview' AND i.creator_account_id=?", account)
    retention = account_retention(canonical, account)
    times = [retention_utc_us(earliest) + retention.preview_days * 86_400_000_000
             for *_, earliest in previews if earliest]
    state = [
        retention.revision, retention.shared,
        rows(canonical, "SELECT c.mode_version,e.enrollment_id,e.state FROM text_analysis_account_current c "
                        "LEFT JOIN text_analysis_enrollments e USING(enrollment_id) WHERE c.creator_account_id=?", account),
        # These rows are only ever added.
        rows(canonical, "SELECT count(*) FROM text_analysis_client_intents WHERE creator_account_id=?", account),
        previews,
        rows(canonical, "SELECT reference_id,state FROM text_analysis_preview_admissions"),
    ]
    access, deadlines = _access(authentication)
    state.extend(access)
    times.extend(deadlines)
    now = retention_utc_us(now.isoformat())
    if schedule and any(time > now for time in times):
        schedule((min(time for time in times if time > now) - now) / 1_000_000)
    state += [sum(time <= now for time in times), services]
    return hashlib.sha256(json.dumps(state).encode()).hexdigest()
