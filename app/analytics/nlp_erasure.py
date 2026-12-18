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
from app.analytics.query_execution import QuestionBudget, QuestionLimitExceeded, QuestionLimits
from app.analytics.validation_receipt import content_stamp
from app.persistence.committed_results import ResultReader
from app.persistence.deletion_operations import ManagedDeletionOperations, deletion_evidence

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


def _erase_report_range(db, ref, after, through, keep):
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
    if keep:
        bounds += " AND (message_id,source_ref,source_version,speaker_ref) != (?,?,?,?)"
        params.extend(keep)
    statuses = db.execute("DELETE FROM nlp_report_sources WHERE account_ref=? AND message_id IN "
        f"(SELECT message_id FROM nlp_report_sources WHERE {bounds} LIMIT ?) RETURNING status",
        (ref, *params, PAGE_SIZE)).fetchall()
    _publish_retraction(db, ref, statuses)
    if len(statuses) == PAGE_SIZE:
        return True
    if (db.execute("SELECT 1 FROM nlp_report_sources WHERE " + bounds + " LIMIT 1", params).fetchone()
            or db.execute("SELECT 1 FROM nlp_report_findings f WHERE " + window
                          + " AND NOT EXISTS(SELECT 1 FROM nlp_report_sources s WHERE s.account_ref=f.account_ref "
                            "AND s.message_id=f.message_id) LIMIT 1", params_in_window).fetchone()):
        raise ValueError("nlp_erasure_retry")
    return False


def _publish_retraction(db, ref, statuses):
    if statuses:
        db.execute("UPDATE nlp_report_state SET publication_id=?,publication_revision=publication_revision+1,"
                   "earliest_expiry=(SELECT min(valid_until) FROM nlp_report_sources WHERE account_ref=?),"
                   "invalid_count=invalid_count-? WHERE account_ref=?",
                   (uuid4().hex, ref, sum(row[0] == 'invalid' for row in statuses), ref))


class FindingsErasure:
    def __init__(self, source, projections, *, clock):
        self.source = source
        self.database = projections.database
        self.deletions = ManagedDeletionOperations(source.history.database)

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

    def step(self, account_id, target_revision, *, account_wide, deadline=None, acknowledge_absence=None,
             startup=False):
        deadline = deadline if deadline is not None else time.monotonic() + 5.0
        check_deadline(deadline)
        ref = account_ref(account_id)
        with self.database.read_snapshot() as db:
            stamp = content_stamp(db)
            if stamp is None:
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
                    receipt = self._receipt(db, ref, target_revision, covered,
                                            self.deletions.evidence(account_id, target_revision))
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
            receipt = json.loads(state["receipt"])
            identity = self.deletions.evidence(account_id, target_revision)
            if (receipt.get("store_identity") == stamp[0]
                    and receipt.get("deletion_evidence") == identity):
                return receipt
            # A different history can also invalidate earlier message coverage.
            with self._write(state) as db:
                db.execute(
                    "UPDATE nlp_erasure_state SET phase=?,account_wide=?,identity=?,cursor='[]',"
                    "scan_epoch=scan_epoch+1,due_at=NULL,receipt=NULL WHERE account_ref=?",
                    ("erase" if account_wide else "scan", int(account_wide), identity, ref))
            raise ValueError("nlp_erasure_source_changed")
        if state["account_wide"] != int(account_wide):
            raise ValueError("nlp_erasure_target_changed")
        if state["phase"] == "scan":
            if not state["identity"] and state["cursor"] == "[]":
                receipt = self._erase_tracked_message(account_id, state, deadline)
                if receipt is not None:
                    return receipt
            with self.source.history.database.shared_reads():
                self._scan(account_id, state, deadline)
            return None
        if state["phase"] != "erase":
            raise ValueError("nlp_erasure_guards_invalid")
        return self._erase(account_id, state, deadline)

    @staticmethod
    def _receipt(db, ref, target, covered, evidence):
        store = db.execute("SELECT store_id FROM projection_store_identity WHERE singleton=1").fetchone()[0]
        return dict(account_ref=ref, target_revision=target, store_identity=store,
                    account_revision=covered, deletion_evidence=evidence)

    @staticmethod
    def _queue_covered(queue):
        # A completed incremental page can still hold its acknowledged receipts.
        applied, covered = queue['applied_revision'], queue['covered_revision']
        if applied == covered:
            return queue['receipts'] == '[]'
        try:
            receipts = json.loads(queue['receipts'])
        except ValueError:
            return False
        return (isinstance(receipts, list) and bool(receipts)
                and all(isinstance(item, list) and len(item) == 3 and item[0] == 'message'
                        and isinstance(item[1], str) and type(item[2]) is int
                        and covered < item[2] <= applied for item in receipts)
                and receipts[-1][2] == applied)

    def _tracked_message(self, account, target, store, report, queue, projection):
        from app.analytics.nlp_report_maintenance import CONTRACT, ReportMaintenance, effective_selection, verify_tracking

        with self.source.history.database.read_snapshot() as db:
            verify_tracking(db, None)
            pair = ReportMaintenance._pair(db)
            selection, _ = effective_selection(db, account, pair[2])
            heads = db.execute("SELECT * FROM analytics_change_heads WHERE creator_account_id=?", (account,)).fetchone()
            work = db.execute(
                "SELECT completed_revision FROM derived_deletion_work WHERE creator_account_id=? AND target_revision=?",
                (account, target),
            ).fetchone()
            # Recovery selections can bind several messages to one result.
            if heads is None or work is None or selection[2] is None:
                return None
            if (not report['complete'] or report['invalid_count'] or report['availability'] != 'available'
                    or report['contract'] != CONTRACT or report['queue_completion_revision'] is not None
                    or (report['canonical_store_id'], report['pair_incarnation']) != pair[:2]
                    or (report['selection_version'], report['selection_state'], report['enrollment_id'],
                        report['profile_sha256'], report['selection_installation_id']) != selection
                    or report['applied_change_revision'] != heads['findings_applied_revision']
                    or not queue['initialized'] or queue['sweep'] != 'null' or not self._queue_covered(queue)
                    or queue['canonical_pair'] != encoded(pair).decode()
                    or queue['selection'] != encoded(selection).decode()
                    or queue['applied_revision'] != heads['queue_ack_revision']
                    or queue['store_id'] != store or heads['queue_store_id'] != store
                    or heads['findings_store_id'] != store or heads['queue_retirement_pending']):
                return None
            messages = []
            revision = work[0]
            contribution_revision = report['applied_contribution_revision']
            for stamp, kind, message in db.execute(
                    """SELECT deletion_revision,scope_kind,scope_key FROM deletion_barriers
                       WHERE creator_account_id=? AND deletion_revision>? AND deletion_revision<=?
                       ORDER BY deletion_revision""", (account, revision, target)):
                revision += 1
                if stamp != revision or kind != 'message' or db.execute(
                        "SELECT 1 FROM account_messages WHERE creator_account_id=? AND message_id=? AND is_deleted=0",
                        (account, message)).fetchone():
                    return None
                for consumer, applied, head in (
                    ('findings', heads['findings_applied_revision'], heads['change_revision']),
                    ('queue', heads['queue_ack_revision'], heads['queue_revision']),
                ):
                    if not db.execute(
                            """SELECT 1 FROM analytics_dirty_scopes WHERE creator_account_id=? AND consumer=?
                               AND scope_kind='message' AND scope_key=? AND last_change_revision>?
                               AND last_change_revision<=? AND change_flags&8""",
                            (account, consumer, message, applied, head)).fetchone():
                        return None
                child = projection.execute(
                    "SELECT contribution_id FROM nlp_report_sources WHERE account_ref=? AND message_id=?",
                    (report['account_ref'], message)).fetchone()
                if child and child[0] is not None:
                    if not db.execute(
                            """SELECT 1 FROM text_analysis_intents WHERE contribution_id=? AND creator_account_id=?
                               AND enrollment_id=? AND state='result_deleted'""",
                            (child[0], account, selection[2])).fetchone():
                        return None
                    # Retirement records both the child and its contribution.
                    contribution_revision += 2
                messages.append(message)
            if revision != target or contribution_revision != heads['contribution_revision']:
                return None
            # Each distinct barrier proved one safety scope per consumer above.
            safety_count = db.execute(
                "SELECT count(*) FROM analytics_dirty_scopes WHERE creator_account_id=? AND change_flags&8",
                (account,)).fetchone()[0]
            if safety_count != 2 * len(messages):
                return None
            return (messages, deletion_evidence(db, account, target)) if messages else None

    def _erase_tracked_message(self, account, state, deadline):
        """Retract only the message barriers covered by both consumers."""
        from app.analytics.nlp_report_maintenance import ReportMaintenanceRefused

        ref = state['account_ref']
        with self.database.read_snapshot() as db:
            store = db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()[0]
            report = db.execute('SELECT * FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
            queue = db.execute('SELECT * FROM nlp_queue_positions WHERE account_ref=?', (ref,)).fetchone()
            if report is None or queue is None:
                return None
            report, queue = dict(report), dict(queue)
            try:
                proof = self._tracked_message(account, state['target_revision'], store, report, queue, db)
            except ReportMaintenanceRefused:
                return None
        if not proof:
            return None
        messages, identity = proof
        if identity != self.deletions.evidence(account, state['target_revision']):
            raise ValueError('nlp_erasure_source_changed')
        check_deadline(deadline)
        with self._write(state) as db:
            current_report = db.execute('SELECT * FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
            current_queue = db.execute('SELECT * FROM nlp_queue_positions WHERE account_ref=?', (ref,)).fetchone()
            if (dict(current_report or ()) != report or dict(current_queue or ()) != queue
                    or db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()[0] != store):
                return None
            job_keys = []
            for message in messages:
                check_deadline(deadline)
                params = (ref, message)
                keys = db.execute(
                    'SELECT source_ref FROM nlp_sources INDEXED BY nlp_queue_message WHERE account_ref=? AND message_id=? '
                    'UNION SELECT source_ref FROM nlp_report_sources WHERE account_ref=? AND message_id=?',
                    (*params, *params)).fetchall()
                if not keys:
                    return None
                job_keys.extend(keys)
            for key, in job_keys:
                check_deadline(deadline)
                db.execute('DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?', (ref, key))
                if db.execute('SELECT 1 FROM nlp_jobs WHERE account_ref=? AND source_ref=?', (ref, key)).fetchone():
                    raise ValueError('nlp_erasure_retry')
            statuses = []
            for message in messages:
                check_deadline(deadline)
                params = (ref, message)
                statuses.extend(db.execute(
                    'DELETE FROM nlp_report_sources WHERE account_ref=? AND message_id=? RETURNING status', params))
                db.execute('DELETE FROM nlp_sources INDEXED BY nlp_queue_message WHERE account_ref=? AND message_id=?', params)
                if any(db.execute(f'SELECT 1 FROM {table} WHERE account_ref=? AND message_id=? LIMIT 1', params).fetchone()
                       for table in ('nlp_report_findings', 'nlp_report_sources', 'nlp_sources')):
                    raise ValueError('nlp_erasure_retry')
            _publish_retraction(db, ref, statuses)
            if identity != self.deletions.evidence(account, state['target_revision']):
                raise ValueError('nlp_erasure_source_changed')
            return self._finish(db, state, deadline, identity, tracked=True)

    def _retired_member(self, db, account, ref, member):
        # A still-live sibling may have lost its entire multi-message contribution.
        row = db.execute("SELECT contribution_id FROM nlp_report_sources WHERE account_ref=? AND message_id=?",
                         (ref, member)).fetchone()
        if not row or row[0] is None:
            return False
        with self.source.history.database.read_snapshot() as canonical:
            origin = ResultReader(canonical).locate(row[0])
            return not (origin is not None and origin.error is None and origin.scope[0] == account
                        and (origin.compact or origin.job['state'] == 'committed')
                        and origin.expiry is not None and origin.expiry > self.clock().timestamp())

    def _scan(self, account_id, state, deadline):
        identity = self.deletions.evidence(account_id, state["target_revision"])
        ref = state["account_ref"]
        if identity != state["identity"] or (
            state["due_at"] and state["due_at"] <= self.clock().isoformat()
        ):
            check_deadline(deadline)
            with self._write(state) as db:
                db.execute(
                    "UPDATE nlp_erasure_state SET identity=?,cursor='[]',scan_epoch=scan_epoch+1,due_at=NULL,receipt=NULL WHERE account_ref=?",
                    (identity, ref),
                )
            return
        position = json.loads(state["cursor"])
        cursor = position[:2] or None
        limit = min(PAGE_SIZE, position[2]) if len(position) > 2 else PAGE_SIZE
        page = self.source.nlp_location_page(account_id, cursor, limit=limit)
        read_until = (time.monotonic() + deadline) / 2
        for verified, location in enumerate(page or (None,)):
            remaining = deadline - time.monotonic()
            # Only the first read can use the full remaining budget.
            reserve = min(0.1, remaining / 4) if verified else 0
            read_ms = min(5000, int((remaining - reserve) * 1000))
            message = None
            if location:
                try:
                    if read_ms < 1:
                        raise QuestionLimitExceeded()
                    budget = QuestionBudget(QuestionLimits(max_records=3, wall_clock_ms=read_ms))
                    message = self.source.read_evidence_message(account_id, location, budget, exclude_system=True)
                except QuestionLimitExceeded:
                    self._read_timeout(state, cursor, verified or max(1, limit // 2))
                    return
            slow = time.monotonic() >= read_until
            next_limit = verified + 1 if slow else limit
            if not self._checkpoint(account_id, state, cursor, location, message, next_limit, deadline):
                return
            if slow or time.monotonic() >= read_until:
                return
            cursor = [location.conversation_id, location.message_id]

    def _read_timeout(self, state, cursor, limit):
        # Record the failed attempt without advancing the verified range.
        retry = encoded([*(cursor or ("", "")), limit]).decode()
        refusal = encoded(dict(error_code="nlp_findings_deadline")).decode()
        with self._write(state) as db:
            db.execute("UPDATE nlp_erasure_state SET cursor=?,receipt=? WHERE account_ref=?",
                       (retry, refusal, state["account_ref"]))

    def _checkpoint(self, account_id, state, cursor, location, message, limit, deadline):
        ref = state["account_ref"]
        due = state["due_at"]
        keep = None
        if message is not None:
            expires = (message.sent_at + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)).astimezone(timezone.utc)
            if expires > self.clock():
                binding = source_binding(message)
                keep = (location.message_id, binding.source_ref, binding.source_version, binding.speaker_ref)
                due = min(due, expires.isoformat()) if due else expires.isoformat()
        if self.deletions.evidence(account_id, state["target_revision"]) != state["identity"] or (
            due and due <= self.clock().isoformat()
        ):
            raise ValueError("nlp_erasure_source_changed")
        if time.monotonic() >= deadline:
            self._read_timeout(state, cursor, 1)
            return False
        with self._write(state) as db:
            # Remove a retired sibling before its last report binding disappears.
            if keep:
                member, key, version, speaker = keep
                if self._retired_member(db, account_id, ref, member):
                    db.execute("DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?", (ref, key))
                    db.execute("DELETE FROM nlp_sources WHERE account_ref=? AND source_ref=?", (ref, key))
                    keep = None
                else:
                    db.execute(
                        "UPDATE nlp_sources SET erasure_seen_epoch=? WHERE account_ref=? AND source_ref=? "
                        "AND source_version=? AND speaker_ref=?",
                        (state["scan_epoch"], ref, key, version, speaker),
                    )
            if _erase_report_range(db, ref, cursor[1] if cursor else None,
                                   location.message_id if location else None, keep):
                return False
            position = (encoded([location.conversation_id, location.message_id, limit]).decode()
                        if location else state["cursor"])
            db.execute(
                "UPDATE nlp_erasure_state SET cursor=?,due_at=?,phase=?,receipt=NULL WHERE account_ref=?",
                (position, due, "scan" if location else "erase", ref),
            )
        state.update(cursor=position, due_at=due, receipt=None)
        return location is not None

    def _erase(self, account_id, state, deadline):
        ref = state["account_ref"]
        check_deadline(deadline)
        identity = self.deletions.evidence(account_id, state["target_revision"])
        if not state["account_wide"]:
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
            return self._finish(db, state, deadline, identity)

    def _finish(self, db, state, deadline, identity, *, tracked=False):
        ref = state["account_ref"]
        # A sweep or an unacknowledged receipt can name a deleted message.
        if tracked:
            db.execute("UPDATE nlp_queue_positions SET receipts='[]',covered_revision=applied_revision "
                       "WHERE account_ref=? AND receipts!='[]'", (ref,))
        else:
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
                "UPDATE nlp_jobs INDEXED BY nlp_one_running_job SET state='pending',owner=NULL,expires_at=NULL "
                "WHERE account_ref=? AND state='running'",
                (ref,),
            )
            if not tracked:
                db.execute("UPDATE nlp_accounts SET scan_complete=0 WHERE account_ref=?", (ref,))
        check_deadline(deadline)
        covered = max(state["covered_account_revision"], state["account_wide"])
        receipt = self._receipt(db, ref, state["target_revision"], covered, identity)
        db.execute(
            "UPDATE nlp_erasure_state SET phase='complete',cursor='[]',identity='',due_at=NULL,"
            "receipt=?,covered_account_revision=? WHERE account_ref=?",
            (encoded(receipt).decode(), covered, ref),
        )
        return receipt
