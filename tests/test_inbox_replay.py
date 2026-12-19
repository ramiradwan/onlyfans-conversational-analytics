"""Inbox replay costs and equivalence at durable boundaries."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from shutil import copyfile
from uuid import uuid4

import pytest

from app.persistence.backup import backup_canonical_database
from app.persistence.database import PROJECTION_KEY_SCOPE, ProjectionsSQLite, _TrackedConnection
from app.persistence.factory import create_canonical_repositories, open_bridge_repositories, open_canonical_history
from app.persistence.migrations import CANONICAL_MIGRATIONS_DIR, MigrationRunner
from app.persistence.retention import CreatorVaultRetention
from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
from tests.test_projection_v2 import (
    ACCOUNT, STREAM, chat, commit_message_delta, commit_seed, envelope, identity, raw_message,
)

pytestmark = pytest.mark.ci_tier("integration")
NOW = datetime(2026, 8, 1, tzinfo=timezone.utc)


def _open(root):
    return create_canonical_repositories(
        "sqlite", canonical_path=root / "canonical.sqlite3", projection_path=root / "inbox.sqlite3",
    )


def _slots(repo):
    with repo.projection_database.read() as db:
        return [tuple(r) for r in db.execute(
            "SELECT projection_slot,projected_revision,read_revision FROM projection_accounts "
            "WHERE creator_account_id=? ORDER BY projection_slot", (ACCOUNT,),
        )]


def _rows(repo, slot):
    with repo.projection_database.read() as db:
        rows = {}
        for table, order in (
            ("projection_messages", "conversation_id,sent_at DESC,message_id DESC"),
            ("projection_message_analysis", "message_id"),
            ("projection_lpg_nodes", "node_id"),
            ("projection_lpg_edges", "edge_id"),
            ("conversation_summaries", "conversation_id"),
        ):
            rows[table] = [tuple(row)[2:] for row in db.execute(
                f"SELECT * FROM {table} WHERE creator_account_id=? AND projection_slot=? ORDER BY {order}",
                (ACCOUNT, slot),
            )]
        totals = json.loads(db.execute(
            "SELECT document_json FROM projection_analytics WHERE creator_account_id=? AND projection_slot=?",
            (ACCOUNT, slot),
        ).fetchone()[0])
        for metric in totals.values():
            metric.pop("as_of")
        return rows, totals


def _check(repo, expected):
    slots = _slots(repo)
    assert len(slots) == 2
    latest = repo.projection.active_generation(ACCOUNT)
    assert sorted(s[2] for s in slots) == [latest["read_revision"] - 1, latest["read_revision"]]
    for slot, projected, read in slots:
        assert _rows(repo, slot) == expected[projected]
        if read == latest["read_revision"]:
            assert projected == latest["projected_revision"]
    with repo.projection_database.read() as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def _reference(repo, root, index):
    # A separate canonical copy and empty projection force a full build.
    dest = root / str(index)
    dest.mkdir()
    backup_canonical_database(repo.database, dest / "canonical.sqlite3")
    other = _open(dest)
    with other.database.transaction() as db:
        CreatorVaultRetention._queue_reseed(db, ACCOUNT, NOW.isoformat())
    before = CreatorVaultRetention(repo.database).barriers(ACCOUNT)
    assert CreatorVaultRetention(other.database).barriers(ACCOUNT) == before
    snapshot = other.projection.catch_up(ACCOUNT)
    actual = repo.projection.snapshot(ACCOUNT)
    assert snapshot["coverage"] == actual["coverage"]
    assert snapshot["conversations"] == actual["conversations"]
    active = max(_slots(other), key=lambda s: s[2])
    return _rows(other, active[0])


def _append(repo, key, seq, record):
    commit_message_delta(repo, key, sequence=seq, origin="passive", message=record)


def test_rebuild_seeds_both_slots_and_releases_keys(tmp_path):
    repo = _open(tmp_path)
    key = commit_seed(repo, messages=[raw_message("initial")])
    repo.projection.catch_up(ACCOUNT)
    assert _slots(repo) == [(0, 1, 1), (1, 1, 0)]
    assert _rows(repo, 0) == _rows(repo, 1)
    _append(repo, key, 1, raw_message("next"))
    repo.projection.catch_up(ACCOUNT)
    with repo.database.read() as db:
        assert [json.loads(row[0]) for row in db.execute(
            "SELECT message_ids FROM projection_work WHERE message_ids IS NOT NULL"
        )] == [["next"]]
    CreatorVaultRetention(repo.database).delete_message(ACCOUNT, "next")
    repo.projection.catch_up(ACCOUNT)
    assert _rows(repo, 0) == _rows(repo, 1)
    with repo.database.read() as db:
        assert db.execute("SELECT COUNT(*) FROM projection_work WHERE message_ids IS NOT NULL OR erase=1").fetchone()[0] == 0


def _bounded(tmp_path, monkeypatch, size):
    repo = _open(tmp_path)
    key = commit_seed(repo, messages=[raw_message(str(i)) for i in range(size)])
    repo.projection.catch_up(ACCOUNT)
    repo = _open(tmp_path)
    seen = []
    calls = []
    original = repo.projection.pipeline.project
    execute = _TrackedConnection.execute

    def track(conversations, messages):
        seen.extend(m.message_id for m in messages)
        return original(conversations, messages)

    def sql(conn, statement, *args):
        calls.append(" ".join(statement.upper().split()))
        return execute(conn, statement, *args)

    monkeypatch.setattr(repo.projection.pipeline, "project", track)
    monkeypatch.setattr(_TrackedConnection, "execute", sql)
    _append(repo, key, 1, raw_message("new"))
    repo.projection.catch_up(ACCOUNT)
    assert seen == ["new"]
    assert not any("SUM(DIRECTION" in q or "FROM PROJECTION_MESSAGES AS ORIGINAL" in q for q in calls)
    assert any("UPDATE PROJECTION_WORK INDEXED BY PROJECTION_WORK_PENDING" in q for q in calls)
    seen.clear()
    _append(repo, key, 2, raw_message("other"))
    repo.projection.catch_up(ACCOUNT)
    assert sorted(seen) == ["new", "other"]
    seen.clear()
    CreatorVaultRetention(repo.database).delete_message(ACCOUNT, "0")
    repo.projection.catch_up(ACCOUNT)
    assert set(seen) <= {"other"}
    assert _rows(repo, 0) == _rows(repo, 1)


def test_message_work_is_keyed_on_restart(tmp_path, monkeypatch):
    _bounded(tmp_path, monkeypatch, 12)


@pytest.mark.slow
@pytest.mark.parametrize("size", [10000, 50000])
def test_large_conversation_replay(tmp_path, monkeypatch, size):
    if not os.environ.get("INBOX_SCALE"):
        pytest.skip("Set INBOX_SCALE for the fixed larger fixtures")
    _bounded(tmp_path, monkeypatch, size)


@pytest.mark.parametrize("seed", [
    11,
    pytest.param(29, marks=[pytest.mark.slow, pytest.mark.ci_tier("scale")]),
    pytest.param(101, marks=[pytest.mark.slow, pytest.mark.ci_tier("scale")]),
])
def test_random_replay_matches_full_build(tmp_path, seed):
    rng = random.Random(seed)
    repo = _open(tmp_path)
    records = [raw_message(f"m{i}", f"chat-{i}") for i in range(1, 8)]
    records[5].update(sent_at="2026-06-01T10:00:00Z")
    records.append(dict(raw_message("guest"), sender_platform_user_id="guest"))
    key = commit_seed(repo, chats=[chat(f"chat-{i}") for i in range(1, 8)], messages=records)
    repo.projection.catch_up(ACCOUNT)
    expected = {1: _reference(repo, tmp_path, 0)}
    _check(repo, expected)
    sequence = 0
    operations = ["append", "edit", "message", "conversation", "participant", "guest", "expiry", "restore"]
    rng.shuffle(operations)
    for index, op in enumerate(operations, 1):
        vault = CreatorVaultRetention(repo.database, clock=lambda: NOW + timedelta(seconds=index))
        if op == "append":
            for j in range(rng.randrange(2, 6)):
                sequence += 1
                msg = raw_message(f"new{j}", rng.choice(["chat-1", "chat-7"]))
                msg.update(direction=rng.choice(["inbound", "outbound"]))
                _append(repo, key, sequence, msg)
        elif op == "edit":
            sequence += 1
            _append(repo, key, sequence, dict(records[1], event_kind={
                "context": {"conversation_id": "chat-2", "account_id": ACCOUNT},
            }))
        elif op == "message":
            vault.delete_message(ACCOUNT, "m3")
        elif op == "conversation":
            vault.delete_conversation(ACCOUNT, "chat-4")
        elif op == "participant":
            vault.delete_participant(ACCOUNT, "fan-chat-5")
        elif op == "guest":
            vault.delete_participant(ACCOUNT, "guest")
        elif op == "expiry":
            assert vault.enforce(ACCOUNT) == ["m6"]
        else:
            backup = tmp_path / "restore.sqlite3"
            backup_canonical_database(repo.database, backup)
            vault.delete_message(ACCOUNT, "m7")
            restore_backup_pair_with_deletion_barriers(
                backup, repo.database.path, projections_destination=tmp_path / "unused.sqlite3", now=NOW,
            )
            repo = _open(tmp_path)
        if rng.randrange(2):
            repo = _open(tmp_path)
        result = repo.projection.catch_up(ACCOUNT)
        assert result is not None
        rev = result["projection"]["projected_revision"]
        expected[rev] = _reference(repo, tmp_path, index)
        _check(repo, expected)


def test_upstream_delete_scrubs_both_slots(tmp_path):
    repo = _open(tmp_path)
    key = commit_seed(repo, messages=[raw_message("erase"), raw_message("keep")])
    repo.projection.catch_up(ACCOUNT)
    _append(repo, key, 1, raw_message("third"))
    repo.projection.catch_up(ACCOUNT)
    change = {"type": "message.delete", "message_id": "erase", "chat_id": "chat-1"}
    payload = envelope("ingest.delta", dict(identity(STREAM), event_id=str(uuid4()), source_seq=2,
                                            acquisition_origin="passive", change=change))
    assert repo.history.commit_delta(key, payload).status == "accepted"
    with pytest.raises(LookupError):
        repo.projection.message_rows(ACCOUNT, "chat-1", before=None, limit=1)
    repo.projection.catch_up(ACCOUNT)
    assert _rows(repo, 0) == _rows(repo, 1)
    assert all(r[1] != "erase" for r in _rows(repo, 0)[0]["projection_messages"])


_STOP = """
import os, sys
from pathlib import Path
from app.persistence.database import CanonicalSQLite, _TrackedConnection
from app.persistence.history import HistoryRepository, ProjectionRepository

root, account, phase = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def halt():
    os._exit(73)

if phase.startswith("migration-"):
    original = _TrackedConnection.executescript
    def trace(self, script):
        def observe(query):
            if phase[10:] in ' '.join(query.split()):
                halt()
        self.set_trace_callback(observe)
        return original(self, script)
    _TrackedConnection.executescript = trace
    ProjectionRepository.open_database(root / 'inbox.sqlite3')
    if phase == 'migration-done':
        halt()
else:
    repo = ProjectionRepository.create(root / 'inbox.sqlite3',
        HistoryRepository(CanonicalSQLite(root / 'canonical.sqlite3')))
    commit = _TrackedConnection.commit
    number = 0
    def stop(self):
        global number
        number += 1
        if phase == f'before-{number}':
            halt()
        commit(self)
        if phase == f'after-{number}':
            halt()
    _TrackedConnection.commit = stop
    if phase == 'material':
        repo._write_conversation_summaries = lambda *a, **kw: halt()
    if phase == 'snapshot':
        repo.snapshot = lambda account: halt()
    repo.catch_up(account)
"""


def _crash(root, phase):
    child = subprocess.run([sys.executable, "-B", "-c", _STOP, str(root), ACCOUNT, phase],
                           timeout=45, capture_output=True)
    assert child.returncode == 73, (phase, child.returncode)


def _copy_stores(source, target):
    assert not list(source.glob("*.sqlite3-*"))
    for name in ("canonical.sqlite3", "inbox.sqlite3"):
        copyfile(source / name, target / name)


@pytest.fixture(scope="module")
def replay_seed(tmp_path_factory):
    root = tmp_path_factory.mktemp("replay")
    repo = _open(root)
    key = commit_seed(repo, chats=[chat("chat-1"), chat("chat-2")],
                      messages=[raw_message("initial"), raw_message("survivor", "chat-2")])
    repo.projection.catch_up(ACCOUNT)
    _append(repo, key, 1, raw_message("extra"))
    repo.projection.catch_up(ACCOUNT)
    return root, key, _reference(repo, root, 2)


@pytest.mark.parametrize("operation", ["append", "message", "conversation"])
@pytest.mark.parametrize("phase", [
    "before-1", "after-1", "material", "before-2", "after-2", "before-3", "after-3", "snapshot",
])
def test_stop_during_replay(tmp_path, replay_seed, phase, operation):
    root, key, previous = replay_seed
    _copy_stores(root, tmp_path)
    repo = _open(tmp_path)
    expected = {}
    if operation == "append":
        expected[2] = previous
        _append(repo, key, 2, raw_message("additional"))
    elif operation == "conversation":
        CreatorVaultRetention(repo.database).delete_conversation(ACCOUNT, "chat-1")
    else:
        CreatorVaultRetention(repo.database).delete_message(ACCOUNT, "initial")
    _crash(tmp_path, phase)
    repo = _open(tmp_path)
    if operation == "append":
        assert repo.projection.active_generation(ACCOUNT)["read_revision"] == (
            3 if phase in ("after-3", "snapshot") else 2
        )
    elif phase not in ("after-3", "snapshot"):
        assert not repo.projection.snapshot(ACCOUNT)["conversations"]
    if operation != "append" and phase in ("after-2", "before-3", "after-3", "snapshot"):
        with repo.projection_database.read() as db:
            assert not db.execute("SELECT 1 FROM projection_messages WHERE message_id='initial'").fetchall()
            if operation == "conversation":
                assert not db.execute("SELECT 1 FROM conversation_summaries WHERE conversation_id='chat-1'").fetchall()
    repo.projection.catch_up(ACCOUNT)
    assert not repo.projection.pending_accounts()
    assert _slots(repo) == [(0, 3, 3), (1, 2 if operation == "append" else 3, 2)]
    expected[3] = _reference(repo, tmp_path, 0)
    _check(repo, expected)


def test_interrupted_account_erasure_reuses_next_read_revision(tmp_path):
    repo = _open(tmp_path)
    commit_seed(repo, messages=[raw_message("initial")])
    repo.projection.catch_up(ACCOUNT)
    CreatorVaultRetention(repo.database).delete_all(ACCOUNT)
    _crash(tmp_path, "after-2")

    repo = _open(tmp_path)
    assert _slots(repo) == [(0, 2, 1), (1, 2, 2)]
    result = repo.projection.catch_up(ACCOUNT)
    assert result["view_revision"] == 2
    assert not repo.projection.pending_accounts()
    assert _slots(repo) == [(0, 2, 1), (1, 2, 2)]
    assert _rows(repo, 0) == _rows(repo, 1)
    assert not any(_rows(repo, 0)[0].values())


def _legacy(tmp_path, *, canonical_catalog=None):
    catalog = tmp_path / "legacy"
    catalog.mkdir()
    for path in CANONICAL_MIGRATIONS_DIR.with_name("projection_sql").glob("000[12]_*.sql"):
        copyfile(path, catalog / path.name)
    history = open_canonical_history(tmp_path / "canonical.sqlite3", migrations_dir=canonical_catalog)
    old = ProjectionsSQLite(tmp_path / "inbox.sqlite3", key_scope=PROJECTION_KEY_SCOPE)
    MigrationRunner(old, migrations_dir=catalog).run()
    repo = open_bridge_repositories(history, old.path, verified_database=old)
    return repo, old


def test_legacy_replay_removes_moved_message_before_rebuild(tmp_path, monkeypatch):
    # Schema 32 uses main's original projection_work insert without message identifiers.
    catalog = tmp_path / "canonical"
    catalog.mkdir()
    for path in CANONICAL_MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:4]) <= 32:
            copyfile(path, catalog / path.name)
    repo, _ = _legacy(tmp_path, canonical_catalog=catalog)
    key = commit_seed(repo, chats=[chat("chat-1"), chat("chat-2")],
                      messages=[raw_message("first"), raw_message("moving", "chat-2")])
    repo.projection.catch_up(ACCOUNT)
    _append(repo, key, 1, raw_message("extra"))
    repo.projection.catch_up(ACCOUNT)

    repo = _open(tmp_path)
    assert _slots(repo) == [(0, 1, 1), (1, 2, 2)]
    times = iter(NOW + timedelta(seconds=i) for i in range(10))
    vault = CreatorVaultRetention(repo.database, clock=lambda: next(times))
    vault.set_policy(ACCOUNT, "finite", creator_action_ref="import", finite_horizon_days=30)
    vault.delete_message(ACCOUNT, "moving")
    vault.import_message(ACCOUNT, action_ref="move", conversation=chat("chat-1"), message=raw_message("moving"))
    monkeypatch.setattr("app.persistence.history.CONVERSATION_BATCH_SIZE", 1)
    result = repo.projection.catch_up(ACCOUNT)
    assert result["analytics"]["total_messages"]["value"] == 3
    _check(repo, {result["projection"]["projected_revision"]: _reference(repo, tmp_path, 0)})


def test_recreated_conversation_counts_import_once(tmp_path):
    repo = _open(tmp_path)
    key = commit_seed(repo, chats=[chat("chat-1"), chat("chat-2")],
                      messages=[raw_message("first"), raw_message("keep", "chat-2")])
    repo.projection.catch_up(ACCOUNT)
    times = iter(NOW + timedelta(seconds=i) for i in range(10))
    vault = CreatorVaultRetention(repo.database, clock=lambda: next(times))
    vault.set_policy(ACCOUNT, "finite", creator_action_ref="import", finite_horizon_days=30)
    deletion = envelope("ingest.delta", {
        **identity(STREAM), "event_id": str(uuid4()), "source_seq": 1,
        "acquisition_origin": "passive", "change": {"type": "chat.delete", "chat_id": "chat-1"},
    })
    assert repo.history.commit_delta(key, deletion).status == "accepted"
    vault.delete_conversation(ACCOUNT, "chat-1")
    for count in (2, 3, 4):
        vault.import_message(ACCOUNT, action_ref=str(count), conversation=chat("chat-1"),
                             message=raw_message(f"new-{count}"))
        snapshot = repo.projection.catch_up(ACCOUNT)
        assert snapshot["analytics"]["total_messages"]["value"] == count
        assert snapshot["analytics"]["inbound_messages"]["value"] == count
        assert len(snapshot["conversations"]) == 2


@pytest.fixture(scope="module")
def migration_seed(tmp_path_factory):
    root = tmp_path_factory.mktemp("migration")
    repo, old = _legacy(root)
    commit_seed(repo, messages=[raw_message("earlier")])
    repo.projection.catch_up(ACCOUNT)
    with old.transaction() as db:
        db.execute("DELETE FROM projection_accounts WHERE projection_slot=1")
        db.execute("DELETE FROM projection_work_applied WHERE projection_slot=1")
    return root, repo.projection.active_generation(ACCOUNT)


@pytest.mark.parametrize("phase", [
    "CREATE TEMP TABLE inbox_seed", "DELETE FROM projection_work_applied", "DELETE FROM projection_accounts",
    "INSERT INTO projection_accounts", "INSERT INTO conversation_summaries", "INSERT INTO projection_messages",
    "INSERT INTO projection_message_analysis", "INSERT INTO projection_lpg_nodes", "INSERT INTO projection_lpg_edges",
    "INSERT INTO projection_analytics", "INSERT INTO projection_work_applied", "INSERT INTO schema_migrations",
    "DROP TABLE inbox_seed", "PRAGMA user_version = 3", "done",
])
def test_migration_stop_restarts_atomically(tmp_path, migration_seed, phase):
    root, previous = migration_seed
    _copy_stores(root, tmp_path)
    _crash(tmp_path, "migration-" + phase)
    old = ProjectionsSQLite(tmp_path / "inbox.sqlite3", key_scope=PROJECTION_KEY_SCOPE)
    with old.read() as db:
        done = phase == "done"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2 + done
        assert db.execute("SELECT COUNT(*) FROM projection_accounts").fetchone()[0] == 1 + done
    reopened = _open(tmp_path)
    assert previous == reopened.projection.active_generation(ACCOUNT)
    assert _slots(reopened) == [(0, 1, 1), (1, 1, 0)]
    assert _rows(reopened, 0) == _rows(reopened, 1)
    assert reopened.projection.catch_up(ACCOUNT) is None


@pytest.mark.parametrize("phase", ["after-2", "after-3", "before-4", "after-4", "before-5", "after-5"])
def test_explicit_reseed_stop_preserves_authority(tmp_path, phase):
    repo = _open(tmp_path)
    commit_seed(repo, messages=[raw_message("initial")])
    repo.projection.catch_up(ACCOUNT)
    commit_seed(repo, stream_id=uuid4(), messages=[raw_message("initial"), raw_message("extra")])
    _crash(tmp_path, phase)
    repo = _open(tmp_path)
    rows = repo.projection.message_rows(ACCOUNT, "chat-1", before=None, limit=3)[0]
    assert len(rows) == (1 if phase == "after-2" else 2)
    repo.projection.catch_up(ACCOUNT)
    assert repo.projection.pending_accounts() == []
    assert _slots(repo) == [(0, 2, 1), (1, 2, 2)]
    _check(repo, {2: _reference(repo, tmp_path, 0)})


def test_coverage_and_scoped_replay_match_after_restart(tmp_path, monkeypatch):
    from tests import test_history_v2 as fixtures

    repo = _open(tmp_path)
    key = commit_seed(repo, messages=[raw_message("initial")])
    repo.projection.catch_up(ACCOUNT)
    monkeypatch.setattr(fixtures, "ACCOUNT_ID", ACCOUNT)
    fixtures.authorize_history(repo.history)
    generation = str(uuid4())
    changes = [
        dict(type="generation.started", as_of="2026-07-19T10:00:00Z", authorization_revision="consent-1"),
        dict(type="inventory.member", conversation_id="chat-1"),
        dict(type="inventory.ended", observed_at="2026-07-19T10:01:00Z"),
        dict(type="conversation.history_started", conversation_id="chat-1",
             earliest_observed_at="2026-01-01T00:00:00Z", observed_at="2026-07-19T10:02:00Z"),
        dict(type="conversation.head_reconciled", conversation_id="chat-1",
             reconciled_through="2026-07-19T10:00:00Z"),
        dict(type="generation.closed", closed_at="2026-07-19T10:03:00Z"),
    ]
    for sequence, item in enumerate(changes, 1):
        payload = envelope("ingest.delta", dict(identity(STREAM), event_id=str(uuid4()), source_seq=sequence,
            acquisition_origin="signer", change=dict(type="coverage.observed", evidence=dict(item, generation_id=generation))))
        assert repo.history.commit_delta(key, payload).status == "accepted"
    repo.projection.catch_up(ACCOUNT)
    repo = _open(tmp_path)
    _append(repo, key, 7, raw_message("later"))
    repo.projection.catch_up(ACCOUNT)
    CreatorVaultRetention(repo.database).delete_message(ACCOUNT, "initial")
    result = repo.projection.catch_up(ACCOUNT)
    assert result["coverage"]["status"] == "complete"
    _check(repo, {result["projection"]["projected_revision"]: _reference(repo, tmp_path, 0)})


def test_migration_replaces_scrubbed_standby(tmp_path):
    repo, old = _legacy(tmp_path)
    key = commit_seed(repo, messages=[raw_message("initial")])
    repo.projection.catch_up(ACCOUNT)
    _append(repo, key, 1, raw_message("next"))
    repo.projection.catch_up(ACCOUNT)
    with old.transaction() as db:
        db.execute("DELETE FROM projection_analytics WHERE projection_slot=0")
        db.execute("DELETE FROM conversation_summaries WHERE projection_slot=0")
    previous = repo.projection.active_generation(ACCOUNT)
    reopened = _open(tmp_path)
    assert previous == reopened.projection.active_generation(ACCOUNT)
    assert _slots(reopened) == [(0, 2, 1), (1, 2, 2)]
    assert _rows(reopened, 0) == _rows(reopened, 1)


def test_import_and_interrupted_erasure_use_changed_keys(tmp_path, monkeypatch):
    repo = _open(tmp_path)
    commit_seed(repo, messages=[raw_message("initial"), raw_message("other")])
    repo.projection.catch_up(ACCOUNT)
    vault = CreatorVaultRetention(repo.database, clock=lambda: NOW)
    vault.set_policy(ACCOUNT, "finite", creator_action_ref="initial", finite_horizon_days=30)
    seen = []
    original = repo.projection.pipeline.project

    def track(conversations, messages):
        seen.extend(m.message_id for m in messages)
        return original(conversations, messages)

    monkeypatch.setattr(repo.projection.pipeline, "project", track)
    vault.import_message(ACCOUNT, action_ref="import", conversation=chat("chat-1"), message=raw_message("added"))
    assert repo.projection.catch_up(ACCOUNT)["analytics"]["total_messages"]["value"] == 3
    assert seen == ["added"]
    vault.delete_message(ACCOUNT, "initial")
    _crash(tmp_path, "after-2")
    seen.clear()
    assert repo.projection.catch_up(ACCOUNT)["analytics"]["total_messages"]["value"] == 2
    assert not seen
    _check(repo, {3: _reference(repo, tmp_path, 0)})
    # Reusing a removed identifier in a later import can change its parent.
    for index, (old, new) in enumerate((("chat-1", "chat-2"), ("chat-2", "chat-1")), 1):
        times = iter(NOW + timedelta(seconds=index * 10 + i) for i in range(4))
        vault = CreatorVaultRetention(repo.database, clock=lambda: next(times))
        vault.delete_message(ACCOUNT, "other")
        vault.import_message(ACCOUNT, action_ref=f"new-{index}", conversation=chat(new),
                             message=raw_message("other", new))
        result = repo.projection.catch_up(ACCOUNT)
        assert not any(row[:2] == (old, "other") for row in _rows(repo, 0)[0]["projection_messages"])
        _check(repo, {result["projection"]["projected_revision"]: _reference(repo, tmp_path, index)})
