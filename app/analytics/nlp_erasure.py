"""Restartable erasure of source-bound findings without executing analysis."""

from contextlib import contextmanager
from datetime import timedelta, timezone
import json
import time
from uuid import uuid4

from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.nlp_findings_store import (
    encoded,
    source_binding,
    check_deadline,
)
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.analytics.validation_receipt import content_stamp
from app.persistence.committed_results import ResultReader

PAGE_SIZE = 64
_REPORT_TABLES = ("nlp_report_findings", "nlp_report_sources", "nlp_report_state")


def _has_payload(db, ref):
    return any(db.execute(f'SELECT 1 FROM {table} WHERE account_ref=? LIMIT 1', (ref,)).fetchone()
               for table in ('nlp_accounts', 'nlp_jobs', 'nlp_sources', 'nlp_subjects',
                             'nlp_queue_positions', *_REPORT_TABLES))


def _erase_account_report(db, ref):
    if erase_report_payload(db, ref):
        return True
    db.execute("DELETE FROM nlp_report_state WHERE account_ref=?", (ref,))
    return False


def erase_report_payload(db, ref):
    # Delete bounded pages, including any interrupted payload without a parent.
    for table, keys in (("nlp_report_findings", "message_id,span_start,span_end,category_id"),
                        ("nlp_report_sources", "message_id")):
        result = db.execute(f"DELETE FROM {table} WHERE (account_ref,{keys}) IN "
                            f"(SELECT account_ref,{keys} FROM {table} WHERE account_ref=? LIMIT ?)", (ref, PAGE_SIZE))
        if result.rowcount == PAGE_SIZE:
            return True
    return False


def _erase_report_range(db, ref, after, through, live, retired):
    """The scan and the report share message order. Missing keys can span many pages."""
    bounds = "account_ref=?"
    params = [ref]
    if after is not None:
        bounds += " AND message_id>?"
        params.append(after)
    if through is not None:
        bounds += " AND message_id<=?"
        params.append(through)
    window = bounds
    params_in_window = tuple(params)
    keep = [row for row in live if row[0] not in retired]
    if keep:
        values = ",".join("(?,?,?,?)" for _ in keep)
        bounds += f" AND (message_id,source_ref,source_version,speaker_ref) NOT IN (VALUES {values})"
        params.extend(value for row in keep for value in row)
    statuses = db.execute("DELETE FROM nlp_report_sources WHERE account_ref=? AND message_id IN "
        f"(SELECT message_id FROM nlp_report_sources WHERE {bounds} LIMIT ?) RETURNING status",
        (ref, *params, PAGE_SIZE)).fetchall()
    if statuses:
        db.execute("UPDATE nlp_report_state SET publication_id=?,publication_revision=publication_revision+1,"
                   "earliest_expiry=(SELECT min(valid_until) FROM nlp_report_sources WHERE account_ref=?),"
                   "invalid_count=invalid_count-? WHERE account_ref=?",
                   (uuid4().hex, ref, sum(row[0] == 'invalid' for row in statuses), ref))
    if len(statuses) == PAGE_SIZE:
        return True
    if (db.execute("SELECT 1 FROM nlp_report_sources WHERE " + bounds + " LIMIT 1", params).fetchone()
            or db.execute("SELECT 1 FROM nlp_report_findings f WHERE " + window
                          + " AND NOT EXISTS(SELECT 1 FROM nlp_report_sources s WHERE s.account_ref=f.account_ref "
                            "AND s.message_id=f.message_id) LIMIT 1", params_in_window).fetchone()):
        raise ValueError("nlp_erasure_retry")
    return False


class FindingsErasure:
    def __init__(self, source, projections, *, clock):
        self.source = source
        self.database = projections.database

        def utc_clock():
            value = clock()
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("nlp_erasure_clock_invalid")
            return value.astimezone(timezone.utc)

        self.clock = utc_clock

    @contextmanager
    def _write(self, state):
        with self.database.transaction() as db:
            row = db.execute(
                "SELECT * FROM nlp_erasure_state WHERE account_ref=?",
                (state["account_ref"],),
            ).fetchone()
            if content_stamp(db) is None:
                raise ValueError("nlp_erasure_guards_invalid")
            if row is None or dict(row) != state:
                raise ValueError("nlp_erasure_retry")
            yield db

    def step(self, account_id, target_revision, *, account_wide, deadline=None, acknowledge_absence=None):
        deadline = deadline if deadline is not None else time.monotonic() + 5.0
        check_deadline(deadline)
        ref = account_ref(account_id)
        with self.database.read() as db:
            if content_stamp(db) is None:
                raise ValueError("nlp_erasure_guards_invalid")
            row = db.execute("SELECT * FROM nlp_erasure_state WHERE account_ref=?", (ref,)).fetchone()
            state = dict(row) if row else None
        if state and state["target_revision"] > target_revision:
            raise ValueError("nlp_erasure_target_changed")
        covered = state["covered_account_revision"] if state else 0
        if int(account_wide) <= covered:
            account_wide = 0
        if state is None or state["target_revision"] < target_revision:
            # Serialize even an empty account with writers before issuing its receipt.
            with self.database.transaction() as db:
                current = db.execute("SELECT * FROM nlp_erasure_state WHERE account_ref=?", (ref,)).fetchone()
                if (dict(current) if current else None) != state:
                    return None
                if content_stamp(db) is None:
                    raise ValueError("nlp_erasure_guards_invalid")
                check_deadline(deadline)
                empty = not _has_payload(db, ref)
                phase = "complete" if empty else ("erase" if account_wide else "scan")
                receipt = None
                if empty:
                    covered = max(covered, int(account_wide))
                    receipt = self._receipt(db, ref, target_revision, covered)
                db.execute(
                    "INSERT INTO nlp_erasure_state(account_ref,target_revision,account_wide,phase,receipt,covered_account_revision) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(account_ref) DO UPDATE SET "
                    "target_revision=excluded.target_revision,account_wide=excluded.account_wide,phase=excluded.phase,"
                    "identity='',cursor='[]',due_at=NULL,receipt=excluded.receipt,"
                    "covered_account_revision=excluded.covered_account_revision",
                    (ref, target_revision, int(account_wide), phase, encoded(receipt).decode() if receipt else None, covered),
                )
                if not empty:
                    db.execute(
                        "UPDATE nlp_accounts SET admission_epoch=admission_epoch+1,"
                        "queue_epoch=queue_epoch+1 WHERE account_ref=?", (ref,))
                return receipt
        if state["phase"] == "complete":
            return json.loads(state["receipt"])
        if state["account_wide"] != int(account_wide):
            raise ValueError("nlp_erasure_target_changed")
        if state["phase"] == "scan":
            self._scan(account_id, state, deadline)
            return None
        if state["phase"] != "erase":
            raise ValueError("nlp_erasure_guards_invalid")
        return self._erase(account_id, state, deadline)

    @staticmethod
    def _receipt(db, ref, target, covered):
        store = db.execute("SELECT store_id FROM projection_store_identity WHERE singleton=1").fetchone()[0]
        return dict(account_ref=ref, target_revision=target, store_identity=store, account_revision=covered)

    def _retired_members(self, account, ref, live):
        # A still-live sibling may have lost its entire multi-message contribution.
        if not live:
            return set()
        with self.database.read() as db:
            records = dict(db.execute(
                "SELECT message_id,contribution_id FROM nlp_report_sources WHERE account_ref=? "
                "AND message_id IN (SELECT value FROM json_each(?)) AND contribution_id IS NOT NULL",
                (ref, encoded([row[0] for row in live]).decode())))
        if not records:
            return set()
        remaining = set()
        with self.source.history.database.read_snapshot() as db:
            reader = ResultReader(db)
            now = self.clock().timestamp()
            for identifier in set(records.values()):
                origin = reader.locate(identifier)
                if (origin is not None and origin.error is None and origin.scope[0] == account
                        and (origin.compact or origin.job['state'] == 'committed')
                        and origin.expiry is not None and origin.expiry > now):
                    remaining.add(identifier)
        return {key for key, contribution in records.items() if contribution not in remaining}

    def _scan(self, account_id, state, deadline):
        identity = self.source.erasure_source_identity(account_id)
        ref = state["account_ref"]
        if identity != state["identity"] or (
            state["due_at"] and state["due_at"] <= self.clock().isoformat()
        ):
            check_deadline(deadline)
            with self._write(state) as db:
                db.execute(
                    "UPDATE nlp_erasure_state SET identity=?,cursor='[]',scan_epoch=scan_epoch+1,due_at=NULL WHERE account_ref=?",
                    (identity, ref),
                )
            return
        cursor = json.loads(state["cursor"]) or None
        page = self.source.nlp_location_page(account_id, cursor, limit=PAGE_SIZE)
        budget = QuestionBudget(
            QuestionLimits(max_records=PAGE_SIZE * 3, wall_clock_ms=5000)
        )
        live = []
        due = state["due_at"]
        for location in page:
            message = self.source.read_evidence_message(account_id, location, budget, exclude_system=True)
            if message is None:
                continue
            expires = (
                message.sent_at + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)
            ).astimezone(timezone.utc)
            if expires <= self.clock():
                continue
            binding = source_binding(message)
            live.append(
                (location.message_id, binding.source_ref, binding.source_version, binding.speaker_ref)
            )
            due = min(due, expires.isoformat()) if due else expires.isoformat()
        retired = self._retired_members(account_id, ref, live)
        if self.source.erasure_source_identity(account_id) != identity or (
            due and due <= self.clock().isoformat()
        ):
            raise ValueError("nlp_erasure_source_changed")
        check_deadline(deadline)
        with self._write(state) as db:
            # Remove a retired sibling before its last report binding disappears,
            # even if this sparse range needs more than one deletion page.
            for message, key, version, speaker in live:
                if message in retired:
                    db.execute("DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?", (ref, key))
                    db.execute("DELETE FROM nlp_sources WHERE account_ref=? AND source_ref=?", (ref, key))
                    continue
                db.execute(
                    "UPDATE nlp_sources SET erasure_seen_epoch=? WHERE account_ref=? AND source_ref=? AND source_version=? AND speaker_ref=?",
                    (state["scan_epoch"], ref, key, version, speaker),
                )
            if _erase_report_range(db, ref, cursor[1] if cursor else None,
                                   page[-1].message_id if page else None, live, retired):
                return
            next_cursor = (
                encoded([page[-1].conversation_id, page[-1].message_id]).decode()
                if page
                else state["cursor"]
            )
            db.execute(
                "UPDATE nlp_erasure_state SET cursor=?,due_at=?,phase=? WHERE account_ref=?",
                (next_cursor, due, "scan" if page else "erase", ref),
            )

    def _erase(self, account_id, state, deadline):
        ref = state["account_ref"]
        check_deadline(deadline)
        if not state["account_wide"]:
            identity = self.source.erasure_source_identity(account_id)
            if identity != state["identity"] or (
                state["due_at"] and state["due_at"] <= self.clock().isoformat()
            ):
                with self._write(state) as db:
                    db.execute(
                        "UPDATE nlp_erasure_state SET phase='scan',identity='' WHERE account_ref=?",
                        (ref,),
                    )
                return None
        with self._write(state) as db:
            if state["account_wide"] and _erase_account_report(db, ref):
                return None
            for table, stale in (
                ("nlp_jobs", "NOT EXISTS(SELECT 1 FROM nlp_sources s WHERE s.account_ref=nlp_jobs.account_ref "
                             "AND s.source_ref=nlp_jobs.source_ref AND s.source_version=nlp_jobs.source_version "
                             "AND s.erasure_seen_epoch=?)"),
                ("nlp_sources", "erasure_seen_epoch!=?"),
            ):
                check_deadline(deadline)
                test, args = ("1", ()) if state["account_wide"] else (stale, (state["scan_epoch"],))
                removed = db.execute(
                    f"DELETE FROM {table} WHERE account_ref=? AND source_ref IN "
                    f"(SELECT source_ref FROM {table} WHERE account_ref=? AND {test} LIMIT ?)",
                    (ref, ref, *args, PAGE_SIZE))
                if removed.rowcount == PAGE_SIZE:
                    return None
            # A sweep or an unacknowledged receipt can name a deleted message.
            db.execute("DELETE FROM nlp_queue_positions WHERE account_ref=?", (ref,))
            if state["account_wide"]:
                db.execute(
                    "INSERT INTO nlp_epoch_ledger SELECT account_ref,selection_epoch FROM nlp_accounts WHERE account_ref=? "
                    "ON CONFLICT(account_ref) DO UPDATE SET selection_epoch=max(selection_epoch,excluded.selection_epoch)",
                    (ref,),
                )
                db.execute("DELETE FROM nlp_accounts WHERE account_ref=?", (ref,))
                if _has_payload(db, ref):
                    return None
            else:
                db.execute(
                    "UPDATE nlp_jobs SET state='pending',owner=NULL,expires_at=NULL WHERE account_ref=? AND state='running'",
                    (ref,),
                )
                db.execute(
                    "UPDATE nlp_accounts SET scan_complete=0 "
                    "WHERE account_ref=?", (ref,))
            check_deadline(deadline)
            covered = max(state["covered_account_revision"], state["account_wide"])
            receipt = self._receipt(db, ref, state["target_revision"], covered)
            db.execute(
                "UPDATE nlp_erasure_state SET phase='complete',cursor='[]',identity='',due_at=NULL,"
                "receipt=?,covered_account_revision=? WHERE account_ref=?",
                (encoded(receipt).decode(), covered, ref),
            )
        return receipt
