"""Deterministic source diagnostics. These fixtures are never licensed ingestion."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
import time

from app.analytics.historical_derivation import historical_retention_cutoff
from tools import analytics_qualification as q


class Journal:
    def __init__(self, directory: Path, process: str):
        self.directory, self.process, self.index = directory, process, 0

    def save(self, label: str, value: dict):
        self.index += 1
        q.write_once(self.directory / f"{self.index:05}-{label}.json",
                     {"process_instance": self.process, "observed": q.stamp(), "value": value})


def layout(size: int, index: int):
    return (0, index) if index < size // 2 else (1 + (index - size // 2) % 100, (index - size // 2) // 100)


def question_plan(manifest: dict, case: str, *, clock: datetime | None = None) -> dict:
    from app.analytics.opaque_refs import conversation_ref
    ACCOUNT = "synthetic-continuous-owner"
    clock = clock or datetime.fromisoformat(manifest["fixture"]["evaluation_clock"])
    return {"question": "no_later_creator_reply.v1", "timezone": "UTC", "page_size": 50,
            "start": (clock - timedelta(hours=48)).isoformat(), "end": clock.isoformat(),
            "cutoff": clock.isoformat(), "filters": {
                "conversation_ref": conversation_ref(ACCOUNT, "chat-0")} if case == "empty" else {}}


def _digests(rows, summary, conversations, content):
    def encoded(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode()

    measured = hashlib.sha256()
    for row in rows:
        measured.update(encoded(row) + b"\n")
    chats = {item.conversation_ref: item.model_dump(mode="json") for item in conversations}
    return {"rows_digest": "sha256:" + measured.hexdigest(),
            "summary_digest": "sha256:" + hashlib.sha256(encoded((summary, chats))).hexdigest(),
            "canonical_content_digest": content}


def expected_digests(source, account, clock):
    """Recompute all messages from canonical history without touching the stored analysis."""
    from app.analytics.graph_export import export_account
    from app.analytics.identity import model_content_identity
    from tests.message_analysis_fixture import _with_failed, expected_rows, expected_summary
    model = source.account_read_model(account)
    content = model_content_identity(model).content_digest
    export = export_account(account, model, cutoff=historical_retention_cutoff(clock))
    expected = _with_failed(export.projection, [])
    return _digests(expected_rows(expected), expected_summary(expected, [], None, None),
                    expected.conversation_metrics, content)


def check_row_integrity(connection):
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("oracle_foreign_key_failure")
    if connection.execute("SELECT 1 FROM message_analysis_missing LIMIT 1").fetchone():
        raise ValueError("oracle_missing_analysis")
    # Row tables have no SQL foreign keys. Sums and row content are checked separately.
    if connection.execute("""
        SELECT 1 FROM message_analysis m
        LEFT JOIN message_analysis_chats c USING(account_no,chat_no)
        LEFT JOIN message_analysis_analyzers a USING(analyzer_no)
        WHERE c.chat_no IS NULL OR a.analyzer_no IS NULL
        UNION ALL SELECT 1 FROM message_analysis_mentions r
        LEFT JOIN message_analysis m USING(place)
        LEFT JOIN message_analysis_subjects s USING(account_no,subject_no)
        WHERE m.place IS NULL OR s.subject_no IS NULL
        UNION ALL SELECT 1 FROM message_analysis_subjects WHERE messages<=0
        UNION ALL SELECT 1 FROM message_analysis_chats c WHERE NOT EXISTS (
            SELECT 1 FROM message_analysis m WHERE m.chat_no=c.chat_no)
        LIMIT 1""").fetchone():
        raise ValueError("oracle_orphan_content")
    for table in ("message_analysis", "message_analysis_subjects", "message_analysis_sums",
                  "message_analysis_label_sums"):
        if connection.execute(f"SELECT 1 FROM {table} WHERE account_no NOT IN "
                              "(SELECT account_no FROM message_analysis_accounts) LIMIT 1").fetchone():
            raise ValueError("oracle_orphan_content")


def stored_digests(source, account, state):
    """Read both pinned files. Check the stored identities and sums before hashing the answer."""
    from app.analytics.message_analysis.rows import digest, read_rows
    from tests.message_analysis_fixture import comparable, read_sums, summary, sums_of
    state.require_filled(None)
    db = state._db
    check_row_integrity(db)
    places = [r[0] for r in db.execute("SELECT place FROM message_analysis WHERE account_no=?", (state._account_no,))]
    found = read_rows(db, places)
    if state._missing or len(found) != len(places) or any(
            owner != state._account_no or version != state._position["analyzer_no"]
            for owner, version, row in found.values()):
        raise ValueError("incomplete_analysis_rows")
    rows = {place: values[2] for place, values in found.items()}
    if read_sums(db)[digest(state.account_ref)] != sums_of(rows):
        raise ValueError("analysis_sums_mismatch")
    content = source._untracked_identity(state.messages, account).content_digest
    return _digests(comparable(rows, state.messages, account), summary(state, None, None), state.conversation_metrics, content)


class Workload:
    def __init__(self, directory: Path, manifest: dict, size: int, *, reopen=False,
                 question_case: str | None = None, known_kinds=False):
        from tests.continuous_analytics_fixture import ACCOUNT, make_fixture, insert_message, reopen_fixture
        from tests.message_analysis_fixture import event_kind
        self.account, self.manifest, self.size = ACCOUNT, manifest, size
        self.clock = datetime.fromisoformat(manifest["fixture"]["evaluation_clock"])
        if reopen:
            self.f = reopen_fixture(directory, self.clock)
        else:
            self.f = make_fixture(directory, conversations=101, messages=0, initial_revision=0, now=self.clock)
            with self.f.repositories.database.transaction() as db:
                for index in range(size):
                    chat, local = layout(size, index)
                    at = self.clock - timedelta(hours=48) + timedelta(seconds=index * 48 * 3600 / size)
                    insert_message(db, f"chat-{chat}", f"matrix-input-{index}", at, index)
                    if question_case:
                        count = size // 2 if chat == 0 else (size - size // 2 - chat) // 100 + 1
                        # Alternate within each conversation. Small threads end with a participant.
                        inbound = (local % 2 == (count - 1) % 2) if chat else local % 2 == 0
                        db.execute("UPDATE account_messages SET direction=? WHERE creator_account_id=? AND message_id=?",
                                   ("inbound" if inbound else "outbound", ACCOUNT, f"matrix-input-{index}"))
                if question_case == "tied_time":
                    last = size // 2 + ((size - size // 2 - 1) // 100) * 100
                    db.execute("UPDATE account_messages SET sent_at=(SELECT sent_at FROM account_messages WHERE creator_account_id=? AND message_id=?) WHERE creator_account_id=? AND message_id=?",
                               (ACCOUNT, f"matrix-input-{last}", ACCOUNT, f"matrix-input-{last - 100}"))
                if known_kinds:
                    for number in range(101):
                        chat = f"chat-{number}"
                        db.execute("UPDATE account_messages SET event_kind_json=? WHERE creator_account_id=? AND chat_id=?",
                                   (json.dumps(event_kind(chat, "human_message", 1)), ACCOUNT, chat))
        self.closed = False

    def wait_current(self):
        """Wait for a complete read at the committed revision, independent of the visible query."""
        from app.analytics.message_analysis.read import MessageAnalysisUnavailable
        from app.analytics.query_reader import question_snapshot
        target = self.counts()
        deadline = time.monotonic() + self.manifest["limits"]["whole_worker_seconds"]
        while time.monotonic() < deadline:
            try:
                with self.f.rows.snapshot(self.account) as (state, cut):
                    token = self.f.source.observed_token_in(state.messages, self.account)
                    if token is None:
                        raise ValueError("untracked_question_source")
                    snapshot, _ = question_snapshot(state, token, cut, None)
                    if (state._missing or token.revision != target["revision"] or
                            snapshot.source_revision != target["revision"] or
                            snapshot.source_message_count != target["messages"]):
                        raise ValueError("rows_not_current")
                return {"source_snapshot_digest": snapshot.source_snapshot_digest,
                        "source_revision": snapshot.source_revision, "at": time.monotonic(), "checked_current": True}
            except MessageAnalysisUnavailable as error:
                if error.reason not in {"opening", "behind", "filling", "comparing"}:
                    raise
                time.sleep(self.manifest["measurement"]["visibility_poll_seconds"])
        raise ValueError("row_catchup_timeout")

    def pending_rows(self):
        def pending(state):
            state.require_filled(None)
            return state._missing
        return self.f.rows.read(self.account, pending, timeout=0)

    def counts(self):
        with self.f.repositories.database.read() as db:
            revision = db.execute("SELECT canonical_revision FROM account_heads WHERE creator_account_id=?", (self.account,)).fetchone()[0]
            count = db.execute("SELECT COUNT(*) FROM account_messages WHERE creator_account_id=? AND is_deleted=0", (self.account,)).fetchone()[0]
        return {"messages": count, "revision": revision}

    def add(self, chat=1, name="matrix-live-first"):
        from tests.continuous_analytics_fixture import insert_message, advance
        with self.f.repositories.database.transaction() as db:
            insert_message(db, f"chat-{chat}", name, self.clock - timedelta(microseconds=1), 2)
            advance(db)
        return time.monotonic()

    def edit(self):
        from tests.continuous_analytics_fixture import advance
        with self.f.repositories.database.transaction() as db:
            for index in range(100):
                cursor = db.execute("UPDATE account_messages SET text=? WHERE creator_account_id=? AND message_id=?",
                    (f"Synthetic changed support {index}", self.account, f"matrix-input-{index}"))
                if cursor.rowcount != 1:
                    raise ValueError("edit_fixture_missing")
            advance(db)
        return time.monotonic()

    def delete(self):
        from app.persistence.retention import CreatorVaultRetention
        deletion = CreatorVaultRetention(self.f.repositories.database, clock=lambda: self.clock)
        for index in range(100, 200):
            deletion.delete_message(self.account, f"matrix-input-{index}")
        return time.monotonic()

    def verify(self, baseline=None):
        """A sealed baseline supplies the independent calculation only for unchanged input."""
        from tools.analytics_qualification_progress import VerificationTimer
        timer = VerificationTimer(getattr(self, "qualification_progress", None))
        with timer.phase("resolve_source"):
            counts = self.counts()
        with timer.phase("canonical_reference"):
            if baseline is None:
                expected = expected_digests(self.f.source, self.account, self.clock)
                evidence = {"reference_mode": "independent_rebuild"}
            else:
                if counts != baseline["source_counts"]:
                    raise ValueError("prepared_reference_source_changed")
                expected = baseline["verification"]["expected"]
                evidence = {"reference_mode": "verified_baseline", "canonical_rescanned": True,
                            "baseline_manifest_sha256": q.digest(baseline)}
        with timer.phase("persisted_rows"):
            with self.f.rows.snapshot(self.account) as (state, _):
                actual = stored_digests(self.f.source, self.account, state)
        with timer.phase("compare"):
            if baseline is not None and actual["canonical_content_digest"] != expected["canonical_content_digest"]:
                raise ValueError("prepared_reference_source_changed")
            if expected != actual or counts["revision"] != state.source_revision:
                raise ValueError("independent_rebuild_mismatch" if baseline is None else "prepared_reference_persisted_mismatch")
        return {"independent_rebuild_equal": True, "persisted_content_revalidated": True, "no_unpermitted_orphans": True,
                "expected": expected, "actual": actual, "verification_timings": timer.result(), **evidence}

    def close_for_snapshot(self):
        """Seal only this synthetic fixture after all its owned work has closed."""
        from contextlib import ExitStack
        store = self.f.stores.projections
        databases = (self.f.repositories.database, self.f.repositories.projection_database, store.database)
        self.close()
        with ExitStack() as locks:
            for database in databases:
                locks.enter_context(database.exclusive_lifecycle(database.path))
            for database in databases:
                with database.read() as connection:
                    checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if checkpoint[0] != 0:
                        raise ValueError("fixture_snapshot_checkpoint_busy")
                if database.open_connection_count(database.path):
                    raise ValueError("fixture_snapshot_connections_open")
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = Path(str(database.path) + suffix)
                    if not sidecar.exists():
                        continue
                    if suffix != "-shm" and sidecar.stat().st_size:
                        raise ValueError("fixture_snapshot_uncheckpointed_data")
                    sidecar.unlink()

    def close(self):
        from tests.continuous_analytics_fixture import cleanup
        if not self.closed:
            cleanup(self.f)
            self.closed = True
