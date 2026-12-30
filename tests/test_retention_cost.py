"""Work budgets for canonical expiry, deletion and admission."""
from __future__ import annotations

import json
import os
import shutil
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import UUID

import pytest

from app.persistence import database, history, migrations
from app.persistence.database import CanonicalSQLite, ProjectionsSQLite
from app.persistence.history import HistoryRepository, ProjectionRepository, StreamKey
from app.persistence.migrations import MigrationRunner
from app.persistence.private_files import apply_private_file_security
from app.persistence.retention import CreatorVaultRetention
from app.services.retention_maintenance import RetentionMaintenance
from tests.test_history_v2 import ACCOUNT_ID, INSTALLATION_ID, STREAM_ID, begin, chat, chunk, commit, delta, raw_message

pytestmark = [pytest.mark.ci_tier("scale"), pytest.mark.slow]

END = datetime(2026, 9, 1, tzinfo=timezone.utc)
START = END - timedelta(days=30)
STREAM = StreamKey(ACCOUNT_ID, INSTALLATION_ID, STREAM_ID)
INTERVAL = 10
SIZES = (1000, 10000, 100000)


class FixedDate(datetime):
    @classmethod
    def now(cls, tz=None):
        assert tz is not None
        return START.astimezone(tz)


def _store(path):
    return CanonicalSQLite(path, encryption_key=bytes(range(32)))


def _delta(seq, size, now):
    parent = f"room-{(seq - 1) % (size // 20)}"
    item = raw_message(f"item-{seq}", parent, sent_at=now.isoformat())
    payload = delta(seq, {"type": "message.upsert", "message": item})
    return payload.model_copy(update={"event_id": UUID(int=seq, version=4)})


def _accept(result):
    assert result.status == "accepted"


def _seed(db, size, spacing):
    with patch.object(migrations, "datetime", FixedDate):
        MigrationRunner(db).run()
    repo = HistoryRepository(db)
    snapshot = UUID(int=1, version=4)
    now = START + spacing
    count = size // 20
    parts = (count + 99) // 100
    with patch.object(history, "utc_now", lambda: now):
        _accept(repo.begin_snapshot(STREAM, begin(snapshot, chunks=parts, chats=count, messages=0)))
        for part in range(parts):
            rows = []
            for index in range(part * 100, min(count, (part + 1) * 100)):
                record = chat(f"room-{index}")
                record["updated_at"] = now.isoformat()
                rows.append({"tombstone": False, "chat": record})
            _accept(repo.add_snapshot_chunk(STREAM, chunk(snapshot, part, "chat", rows)))
        _accept(repo.commit_snapshot(STREAM, commit(snapshot, parts)))
        # Share the setup commit only. Each change runs through the delta writer.
        with db.transaction() as cx, patch.object(db, "transaction", lambda: nullcontext(cx)):
            for seq in range(1, size + 1):
                now = START + spacing * seq
                _accept(repo.commit_delta(STREAM, _delta(seq, size, now)))
    # Model an already caught-up inbox at the start of the measurement.
    projection = ProjectionRepository(ProjectionsSQLite(db.path.with_name("unused.db"),
                                                        encryption_key=bytes(range(32))), repo)
    projection._activate_committed_projection(
        ACCOUNT_ID, target_revision=size + 1, generation_id="seed", read_revision=1,
        committed_at=END.isoformat(),
    )
    with db.read() as cx:
        assert cx.execute("PRAGMA cipher_version").fetchone()[0]
        for table, expected in {
            "account_messages": size, "account_chats": count, "archive_membership": size,
            "raw_ingest_events": size, "snapshot_uploads": 1, "committed_snapshots": 1,
            "snapshot_chunks": parts, "snapshot_message_records": 0, "snapshot_chat_records": 0,
            "deletion_barriers": 0,
        }.items():
            assert cx.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == expected, table
        assert cx.execute("SELECT count(*) FROM archive_membership a JOIN account_messages m "
                          "USING(creator_account_id,message_id) WHERE a.source_event_at=m.sent_at "
                          "AND a.working_purpose=1 AND a.vault_purpose=0").fetchone()[0] == size


class Meter:
    def __init__(self, record):
        self.trace = [] if record else None
        self.totals = {}
        self.case = None

    def add(self, sql, args=()):
        if self.trace is not None:
            self.trace.append((self.case, sql, args))

    @contextmanager
    def observe(self, db):
        connect = db.connect
        base = database._TrackedConnection
        meter = self

        class Measured(base):
            active = False

            def execute(self, sql, parameters=(), /):
                if self.active:
                    meter.add(sql, parameters)
                return super().execute(sql, parameters)

            def executemany(self, sql, parameters, /):
                if self.active:
                    parameters = list(parameters)
                    for args in parameters:
                        meter.add(sql, args)
                return super().executemany(sql, parameters)

            def commit(self):
                if self.active and self.in_transaction:
                    meter.add("COMMIT")
                return super().commit()

            def close(self):
                if self.active:
                    meter.totals[meter.case][1] += self.total_changes - self.initial
                    self.active = False
                return super().close()

        def measured():
            cx = connect()
            cx.initial = cx.total_changes
            cx.active = True
            if self.case:
                bucket = self.totals.setdefault(self.case, [0, 0])

                def count():
                    bucket[0] += interval
                    return 0

                interval = 100 if self.case == "absence" else INTERVAL
                cx.set_progress_handler(count, interval)
            else:
                self.totals.setdefault(None, [0, 0])
            return cx

        with patch.object(database, "_TrackedConnection", Measured), patch.object(db, "connect", measured):
            yield


def _exercise(db, case, size, spacing, meter):
    now = END
    retention = CreatorVaultRetention(db, clock=lambda: now)
    service = RetentionMaintenance(db, clock=lambda: now)
    repo = HistoryRepository(db)
    meter.case = case

    def append(seq):
        with patch.object(history, "utc_now", lambda: now):
            _accept(repo.commit_delta(STREAM, _delta(seq, size, now)))

    if case == "year":
        meter.case = None
        retention.set_policy(ACCOUNT_ID, "finite", finite_horizon_days=365, creator_action_ref="setup")
        meter.case = case
    if case == "absence":
        now += timedelta(days=7)
        assert service.run_once().expired_message_count == size * 7 // 30
    elif case in ("idle", "one", "ten", "year"):
        due = {"idle": 0, "one": 1, "ten": 10, "year": 10}[case]
        now += spacing * due + spacing / 4
        assert service.run_once().expired_message_count == (0 if case == "year" else due)
    elif case == "message":
        retention.delete_message(ACCOUNT_ID, "item-1")
    elif case == "conversation":
        retention.delete_conversation(ACCOUNT_ID, "room-0")
    elif case == "person":
        retention.delete_participant(ACCOUNT_ID, "fan-room-0")
    elif case == "insert":
        now += spacing / 2
        append(size + 1)
    else:
        assert case == "hour"
        arrived = 0
        for minute in range(1, 61):
            through = (size * minute) // 43200
            meter.case = None
            for index in range(arrived + 1, through + 1):
                now = END + index * spacing
                append(size + index)
            meter.case = case
            now = END + timedelta(minutes=minute)
            assert service.run_once().expired_message_count == through - arrived
            arrived = through
        meter.case = "aged_insert"
        now = END + (arrived + 1) * spacing
        append(size + arrived + 1)
        if size == 100000:
            meter.case = None
            with db.transaction() as cx:
                cx.executemany(
                    "INSERT INTO deletion_barriers VALUES (?,'message',?,?,?,'retention_expiry')",
                    [(ACCOUNT_ID, f"earlier-{i}", arrived + i, now.isoformat())
                     for i in range(1, 9 * arrived + 1)],
                )
            meter.case = "tenfold_insert"
            now += spacing
            append(size + arrived + 2)


def _check(db, case, size):
    expected = {"idle": 0, "one": 1, "ten": 10, "message": 1, "conversation": 20,
                "person": 20, "year": 0, "insert": -1, "hour": -2 if size == 100000 else -1, "absence": size * 7 // 30}[case]
    barriers = {"one": 1, "ten": 10, "message": 1, "conversation": 1,
                "person": 1, "hour": (10 if size == 100000 else 1) * (size // 720), "absence": size * 7 // 30}.get(case, 0)
    with db.read() as cx:
        for table in ("account_messages", "archive_membership"):
            assert cx.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == size - expected
        raw = size - (10 if case == "year" else expected)
        assert cx.execute("SELECT count(*) FROM raw_ingest_events").fetchone()[0] == raw
        assert cx.execute("SELECT count(*) FROM deletion_barriers").fetchone()[0] == barriers


def _copy(db, path):
    apply_private_file_security(shutil.copyfile(db.path, path))
    copy = _store(path)
    copy.track_deletion_fences(frozenset())
    return copy


def _matched_work(db, root, size, spacing):
    # Compare identical cleanup work separately from the account's own arrival rate.
    seed = _copy(db, root / "matched.db")
    with seed.transaction() as cx:
        cx.execute("DELETE FROM snapshot_uploads")
        cx.execute("DELETE FROM committed_snapshots")
        cx.execute("DELETE FROM analytics_dirty_scopes")
    meter = Meter(False)
    for case in ("one", "ten", "year", "message", "conversation", "person", "hour"):
        trial = _copy(seed, root / "trial.db")
        with meter.observe(trial):
            if case == "hour":
                meter.case = case
                service = RetentionMaintenance(trial, clock=lambda: now)
                for minute in range(60):
                    now = END + spacing - timedelta(minutes=59 - minute)
                    assert service.run_once().expired_message_count == int(minute == 59)
            else:
                _exercise(trial, case, size, spacing, meter)
        if case != "hour":
            _check(trial, case, size)
    meter.totals.pop(None, None)
    return meter.totals


@pytest.fixture(scope="module")
def samples(tmp_path_factory):
    results = {}

    def run(size):
        if size in results:
            return results[size]
        root = tmp_path_factory.mktemp(f"expiry-{size}")
        db = _store(root / "seed.db")
        spacing = (END - START) / size
        from tests.test_creator_vault_retention import legacy_account

        _seed(db, size, spacing)
        # Keep the 30-day workload and its measured budgets comparable across upgrades.
        legacy_account(db, ACCOUNT_ID)
        record = os.environ.get("RETENTION_COST_TRACE") == "1"
        if record:
            with db.read() as cx:
                cx.execute("ATTACH DATABASE ? AS replica KEY ''", (str(root / "source.db"),))
                cx.execute("SELECT sqlcipher_export('replica')").fetchall()
                cx.execute("DETACH DATABASE replica")
        meter = Meter(record)
        times = {}
        cases = ["idle", "one", "ten", "message", "conversation", "person", "insert", "year", "hour"]
        cases.append("absence")
        for case in cases:
            if record and size == 100000 and case in ("ten", "message", "absence"):
                times[case] = []
                for _ in range(1 if case == "absence" else 3):
                    trial = _copy(db, root / "trial.db")
                    start = perf_counter()
                    _exercise(trial, case, size, spacing, Meter(False))
                    times[case].append(perf_counter() - start)
                    _check(trial, case, size)
            trial = _copy(db, root / "trial.db")
            meter.add("RESET", (case,))
            with meter.observe(trial):
                _exercise(trial, case, size, spacing, meter)
            _check(trial, case, size)
        meter.totals.pop(None, None)
        matched = _matched_work(db, root, size, spacing)
        if record:
            (root / "trace.json").write_text(json.dumps({
                "size": size, "statements": meter.trace, "encrypted": meter.totals, "times": times,
                "matched": matched,
            }), encoding="utf-8")
        results[size] = {**meter.totals, "matched": matched}
        return results[size]

    return run


@pytest.mark.parametrize("size", [pytest.param(n, marks=pytest.mark.xdist_group(str(n))) for n in SIZES])
@pytest.mark.parametrize("case", ["idle", "one", "ten", "hour", "message", "conversation", "person",
                                  "year", "insert", "aged_insert"])
def test_canonical_work_budget(samples, size, case):
    steps, writes = samples(size)[case]
    # Charge for the actual expired cohort, including its variable number of chunks.
    extra_chunks = (size + 1999) // 2000 - 1 if case in ("one", "ten", "year", "hour") else 0
    # Per-pass setup is paid once even if multiple messages expire together.
    arrivals = size // 720
    hour = 60 * 5280 + 11400 * min(arrivals, 60) + 6200 * max(arrivals - 60, 0)
    bounds = {"idle": 5320, "one": 16590, "ten": 73000, "message": 11880,
              "conversation": 34560, "person": 35080, "year": 7400,
              "insert": 4060, "aged_insert": 4060, "hour": hour}
    passes = 60 if case == "hour" else 1
    changes = {"one": 1, "ten": 10, "hour": size // 720, "message": 1, "conversation": 20,
               "person": 20, "year": 10, "insert": 1, "aged_insert": 1}.get(case, 0)
    limit = (bounds[case] + 148 * extra_chunks) * 1.03
    assert 0 < steps <= limit, (case, size, steps, limit)
    assert writes <= 2 * passes + 35 * changes + extra_chunks


@pytest.mark.xdist_group("100000")
def test_insert_is_independent_of_prior_expiries(samples):
    totals = samples(100000)
    fresh, aged, tenfold = (totals[case] for case in ("insert", "aged_insert", "tenfold_insert"))
    assert aged[1] == tenfold[1] == fresh[1] == 23
    assert max(fresh[0], aged[0], tenfold[0]) <= 1.03 * min(fresh[0], aged[0], tenfold[0])


@pytest.mark.parametrize("size", [pytest.param(n, marks=pytest.mark.xdist_group(str(n))) for n in SIZES])
def test_seven_day_catch_up(samples, size):
    steps, writes = samples(size)["absence"]
    count = size * 7 // 30
    assert 0 < steps < 6500 * count
    assert 0 < writes < 40 * count


@pytest.mark.parametrize("size", [pytest.param(n, marks=pytest.mark.xdist_group(str(n))) for n in SIZES])
def test_equal_work_budget(samples, size):
    matched = samples(size)["matched"]
    baseline = {"one": 16480, "ten": 74070, "year": 7170, "message": 12000,
                "conversation": 37190, "person": 37710, "hour": 328000}
    for case, steps in baseline.items():
        assert 0 < matched[case][0] <= steps * 1.03, (case, matched[case], steps)
