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
from app.persistence.deletion_operations import ManagedDeletionOperations

PAGE_SIZE = 64
# Barriers read for one transaction of the erasure by key.
KEY_PAGE = 256
_REPORT_TABLES = ("nlp_report_findings", "nlp_report_sources", "nlp_report_state")


def _has_payload(db, ref):
    return any(db.execute(f'SELECT 1 FROM {table} WHERE account_ref=? LIMIT 1', (ref,)).fetchone()
               for table in ('nlp_accounts', 'nlp_jobs', 'nlp_sources', 'nlp_subjects',
                             'nlp_queue_positions', *_REPORT_TABLES))


def _has_source_rows(db, ref):
    """Rows that hold derived payload. A queue position names messages and is cleared when the erasure ends."""
    return any(db.execute(f'SELECT 1 FROM {table} WHERE account_ref=? LIMIT 1', (ref,)).fetchone()
               for table in ('nlp_jobs', 'nlp_sources', 'nlp_subjects', 'nlp_report_findings', 'nlp_report_sources'))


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


def erasure_place(db, account_id):
    """The stored place of an account's erasure: scan epoch, target, then values that grow as it moves forward."""
    row = db.execute("SELECT scan_epoch,target_revision,phase,cursor FROM nlp_erasure_state WHERE account_ref=?",
                     (account_ref(account_id),)).fetchone()
    if row is None:
        return None
    try:
        cursor = json.loads(row[3])
        place = (0, cursor["after"], "") if isinstance(cursor, dict) else (1, 0, str(cursor[1]) if cursor else "")
    except (ValueError, KeyError, IndexError):
        place = ()
    phase = ("scan", "erase", "complete").index(row[2]) if row[2] in ("scan", "erase", "complete") else -1
    return row[0], row[1], phase, *place


def moved_forward(before, after):
    """True when an account left the pending ones or its stored erasure advanced.

    Either argument is None when the places could not be read, which never counts. Within one scan epoch a later
    phase, barrier or message counts. A scan that started again has another epoch and does not count, so a source
    that keeps changing cannot make the worker run without its pause. After a completed record the erasure of a
    higher target counts once it is past that record's target or has verified a message.
    """
    if before is None or after is None:
        return False
    for account, earlier in before.items():
        if account not in after:
            return True
        later = after[account]
        if later is None:
            continue
        if earlier is None or (later[0] == earlier[0] and later[2:] > earlier[2:]):
            return True
        if earlier[2] == 2 and later[2] == 0 and later[3:] > (0, earlier[1], "") and later[3:] != (1, 0, ""):
            return True
    return False


class FindingsErasure:
    def __init__(self, source, projections, *, clock):
        self.source = source
        self.database = projections.database
        # Every write of the erasure uses this transaction. None may touch a row of a publication.
        self.transaction = projections.proof_keeping_transaction
        self.deletions = ManagedDeletionOperations(source.history.database)

        def utc_clock():
            value = clock()
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("nlp_erasure_clock_invalid")
            return value.astimezone(timezone.utc)

        self.clock = utc_clock

    @contextmanager
    def _write(self, state):
        with self.transaction() as db:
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
        # A scan or an erasure by key that has started keeps its place when the target moves.
        if state is None or (state["target_revision"] < target_revision
                             and (state["phase"] == "complete" or account_wide or not state["identity"])):
            # Serialize even an empty account with writers before issuing its receipt.
            with self.transaction() as db:
                current = db.execute("SELECT * FROM nlp_erasure_state WHERE account_ref=?", (ref,)).fetchone()
                if (dict(current) if current else None) != state:
                    return None
                if content_stamp(db) is None:
                    raise ValueError("nlp_erasure_guards_invalid")
                check_deadline(deadline)
                empty = not _has_payload(db, ref)
                phase = "complete" if empty else ("erase" if account_wide else "scan")
                receipt = None
                identity, cursor = "", "[]"
                if phase == "scan" and _has_source_rows(db, ref):
                    page, evidence, earlier, start = self.deletions.message_barriers(
                        account_id, target_revision, limit=1, recorded=state["target_revision"] if state else None)
                    # The erasure by key starts only where this store's own record proves the earlier part.
                    if page is not None and self._proves(state, stamp[0], earlier, start):
                        identity, cursor = evidence, encoded(dict(after=start)).decode()
                if empty:
                    covered = max(covered, int(account_wide))
                    receipt = self._receipt(db, ref, target_revision, covered,
                                            self.deletions.evidence(account_id, target_revision))
                db.execute(
                    "INSERT INTO nlp_erasure_state(account_ref,target_revision,account_wide,phase,receipt,"
                    "covered_account_revision,identity,cursor) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(account_ref) DO UPDATE SET "
                    "target_revision=excluded.target_revision,account_wide=excluded.account_wide,phase=excluded.phase,"
                    "identity=excluded.identity,cursor=excluded.cursor,due_at=NULL,receipt=excluded.receipt,"
                    "covered_account_revision=excluded.covered_account_revision",
                    (ref, target_revision, int(account_wide), phase, encoded(receipt).decode() if receipt else None, covered,
                     identity, cursor),
                )
                if not empty:
                    db.execute(
                        "UPDATE nlp_accounts SET admission_epoch=admission_epoch+1,"
                        "queue_epoch=queue_epoch+1 WHERE account_ref=?", (ref,))
                    if phase == "scan" and not _has_source_rows(db, ref):
                        # Without derived payload there is nothing to keep or remove, whatever the barriers name.
                        return self._finish(
                            db, dict(account_ref=ref, target_revision=target_revision, account_wide=0,
                                     covered_account_revision=covered), deadline,
                            self.deletions.evidence(account_id, target_revision))
                return receipt
        if state["target_revision"] < target_revision:
            paged = state["cursor"].startswith("{")
            with self._write(state) as db:
                page, identity, earlier, _ = self.deletions.message_barriers(
                    account_id, target_revision, limit=KEY_PAGE, after=state["target_revision"],
                    recorded=state["target_revision"])
                # What is done counts only while the recorded target still belongs to this history.
                same = earlier == state["identity"]
                if paged:
                    # Another history leaves the earlier part unproven, which is the scan's work.
                    restart = "" if same else ",cursor='[]',scan_epoch=scan_epoch+1,due_at=NULL"
                    identity = identity if same else ""
                else:
                    # One page of later messages follows a running scan by key and leaves its place.
                    follow = same and page is not None and page[-1][0] == target_revision
                    if follow:
                        # A page that the deadline cut keeps what it erased, and the scan covers the rest.
                        erased = self._erase_keys(db, account_id, ref, page, deadline)
                        follow = erased is not None and len(erased) == len(page)
                    restart = "" if follow else ",phase='scan',cursor='[]',scan_epoch=scan_epoch+1,due_at=NULL"
                db.execute("UPDATE nlp_accounts SET admission_epoch=admission_epoch+1,queue_epoch=queue_epoch+1 "
                           "WHERE account_ref=?", (ref,))
                db.execute("UPDATE nlp_erasure_state SET target_revision=?,identity=?,receipt=NULL" + restart
                           + " WHERE account_ref=?", (target_revision, identity, ref))
            return None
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
            if state["cursor"].startswith("{"):
                return self._erase_pages(account_id, state, deadline)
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
    def _proves(state, store, earlier, start):
        """True when the record shows that this store erased everything before the start in the present history."""
        if state is None:
            # Nothing was acknowledged before, by this store or by another.
            return start == 0
        if state["phase"] != "complete" or not state["receipt"]:
            return False
        receipt = json.loads(state["receipt"])
        return receipt.get("store_identity") == store and receipt.get("deletion_evidence") == earlier

    @staticmethod
    def _forget_in_position(db, ref, messages):
        """Drop the erased messages from the queue position without moving discovery back to its start."""
        row = db.execute('SELECT sweep,receipts FROM nlp_queue_positions WHERE account_ref=?', (ref,)).fetchone()
        if row is None:
            return
        try:
            sweep, receipts = json.loads(row[0]), json.loads(row[1])
            readable = (isinstance(receipts, list) and all(isinstance(item, list) and len(item) == 3 for item in receipts)
                        and (sweep is None or (isinstance(sweep, list) and len(sweep) == 6)))
        except ValueError:
            readable = False
        if not readable:
            # A position that cannot be read is rebuilt, as after a scan.
            db.execute('DELETE FROM nlp_queue_positions WHERE account_ref=?', (ref,))
            db.execute('UPDATE nlp_accounts SET scan_complete=0 WHERE account_ref=?', (ref,))
            return
        messages = set(messages)
        kept = [item for item in receipts if item[0] != 'message' or item[1] not in messages]
        named = sweep is not None and sweep[3] in messages
        if named:
            # The sweep resumes after the nearest remaining source and visits the keys between again.
            scope, params = (('', (ref, sweep[3])) if sweep[0] == 'account' else
                             (' AND conversation_id=?', (ref, sweep[3], sweep[1])))
            sweep[3] = db.execute('SELECT max(message_id) FROM nlp_sources WHERE account_ref=? AND message_id<?' + scope,
                                  params).fetchone()[0] or ''
        if named or kept != receipts:
            db.execute('UPDATE nlp_queue_positions SET sweep=?,receipts=? WHERE account_ref=?',
                       (encoded(sweep).decode(), encoded(kept).decode(), ref))

    def _erase_pages(self, account, state, deadline):
        """Erase by key the messages that the unfinished barriers name, whatever the consumers have applied.

        Each transaction takes the next barriers in revision order and records the last one it finished, so a pass
        keeps the pages it committed. A barrier of another scope, a message that is in the store again, a result that
        several messages share or another history hands the account to the scan.
        """
        ref, target = state['account_ref'], state['target_revision']
        while True:
            with self._write(state) as db:
                after = json.loads(state['cursor'])['after']
                if after != target and not _has_source_rows(db, ref):
                    return self._finish(db, state, deadline, self.deletions.evidence(account, target))
                page, identity, _, _ = ((), self.deletions.evidence(account, target), None, None) if after == target \
                    else self.deletions.message_barriers(account, target, limit=KEY_PAGE, after=after)
                if identity != state['identity']:
                    # The earlier pages were read from another history.
                    db.execute("UPDATE nlp_erasure_state SET identity='',cursor='[]',scan_epoch=scan_epoch+1,due_at=NULL "
                               "WHERE account_ref=?", (ref,))
                    return None
                if after == target:
                    # The last page is stored. Ending the erasure needs no further read of the barriers.
                    return self._finish(db, state, deadline, identity, keyed=True)
                erased = self._erase_keys(db, account, ref, page, deadline) if page else None
                if erased is None:
                    db.execute("UPDATE nlp_erasure_state SET identity=?,cursor='[]',scan_epoch=scan_epoch+1,due_at=NULL "
                               "WHERE account_ref=?", (identity, ref))
                    return None
                self._forget_in_position(db, ref, erased)
                position = encoded(dict(after=page[len(erased) - 1][0])).decode()
                db.execute('UPDATE nlp_erasure_state SET identity=?,cursor=? WHERE account_ref=?',
                           (identity, position, ref))
            state.update(identity=identity, cursor=position)
            if time.monotonic() >= deadline:
                return None

    def _erase_keys(self, db, account, ref, page, deadline):
        """Erase the rows of the page's messages in order and return the messages erased.

        A job is written from its locator and removed with it, so the two locators give every job key. A job whose
        locators are both gone is not found here. The deadline ends the work after a whole revision, so the page's
        first revision is always erased. None is returned, before anything is removed, when a stored result is not
        known to belong to one message.
        """
        located, results = [], set()
        for _, message in page:
            keys = {row[0] for row in db.execute(
                'SELECT source_ref FROM nlp_sources INDEXED BY nlp_queue_message WHERE account_ref=? AND message_id=?',
                (ref, message))}
            for key, contribution in db.execute('SELECT source_ref,contribution_id FROM nlp_report_sources '
                                                'WHERE account_ref=? AND message_id=?', (ref, message)):
                keys.add(key)
                results.add(contribution)
            located.append((message, keys))
        # A report without an enrollment can hold a result of several messages. While it is half applied, the row
        # that named the result here may be gone and another member's row still there.
        report = db.execute('SELECT enrollment_id,complete FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
        behind = (report is not None and report[0] is None and not report[1] and db.execute(
            'SELECT 1 FROM nlp_report_sources WHERE account_ref=? LIMIT 1', (ref,)).fetchone())
        if behind or not self.deletions.single_source(account, results - {None}):
            return None
        erased, statuses = [], []
        for index, (message, keys) in enumerate(located):
            for key in keys:
                db.execute('DELETE FROM nlp_jobs WHERE account_ref=? AND source_ref=?', (ref, key))
                db.execute('DELETE FROM nlp_sources WHERE account_ref=? AND source_ref=?', (ref, key))
            statuses.extend(db.execute(
                'DELETE FROM nlp_report_sources WHERE account_ref=? AND message_id=? RETURNING status', (ref, message)))
            db.execute('DELETE FROM nlp_sources INDEXED BY nlp_queue_message WHERE account_ref=? AND message_id=?',
                       (ref, message))
            # A delete that removed nothing leaves the barrier unfinished.
            if (any(db.execute(f'SELECT 1 FROM {table} WHERE account_ref=? AND source_ref=?', (ref, key)).fetchone()
                    for key in keys for table in ('nlp_jobs', 'nlp_sources'))
                    or any(db.execute(f'SELECT 1 FROM {table} WHERE account_ref=? AND message_id=? LIMIT 1',
                                      (ref, message)).fetchone()
                           for table in ('nlp_sources INDEXED BY nlp_queue_message', 'nlp_report_sources',
                                         'nlp_report_findings'))):
                raise ValueError('nlp_erasure_retry')
            erased.append(message)
            if time.monotonic() >= deadline and page[index][0] != page[min(index + 1, len(page) - 1)][0]:
                break
        _publish_retraction(db, ref, statuses)
        return erased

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
        safety = self.deletions.safety(account_id)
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
            if not self._checkpoint(account_id, state, cursor, location, message, next_limit, deadline, safety):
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

    def _checkpoint(self, account_id, state, cursor, location, message, limit, deadline, safety):
        ref = state["account_ref"]
        due = state["due_at"]
        keep = None
        if message is not None:
            expires = (message.sent_at + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)).astimezone(timezone.utc)
            if expires > self.clock():
                binding = source_binding(message)
                keep = (location.message_id, binding.source_ref, binding.source_version, binding.speaker_ref)
                due = min(due, expires.isoformat()) if due else expires.isoformat()
        # A deletion or edit since the page was read leaves the scan in place and reads the page again.
        if (self.deletions.evidence(account_id, state["target_revision"]) != state["identity"]
                or self.deletions.safety(account_id) != safety or (due and due <= self.clock().isoformat())):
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

    def _finish(self, db, state, deadline, identity, *, keyed=False):
        ref = state["account_ref"]
        # After a scan a sweep or an unacknowledged receipt can name a message the scan removed.
        if not keyed:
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
            if not keyed:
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
