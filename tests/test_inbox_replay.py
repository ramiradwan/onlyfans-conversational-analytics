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
    ACCOUNT, INSTALLATION, STREAM, StreamKey, chat, commit_message_delta, commit_seed, envelope, identity, observe_message_batches, raw_message,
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
    with repo.projection_database.read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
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
    execute = _TrackedConnection.execute

    def track(rows):
        seen.extend(row[3] for row in rows)

    def sql(conn, statement, *args):
        calls.append(" ".join(statement.upper().split()))
        return execute(conn, statement, *args)

    observe_message_batches(monkeypatch, track)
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


@pytest.mark.ci_tier("scale")
@pytest.mark.slow
@pytest.mark.parametrize("size", [10000, 50000])
def test_large_conversation_replay(tmp_path, monkeypatch, size):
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

if phase.startswith("commit-"):
    from tests.test_projection_v2 import StreamKey, envelope
    import json
    payload = envelope("ingest.snapshot", json.loads(sys.argv[4]))
    key = StreamKey(account, payload.agent_installation_id, payload.agent_stream_id)
    history = HistoryRepository(CanonicalSQLite(root / "canonical.sqlite3"))
    execute = _TrackedConnection.execute
    def trace(self, sql, *args, **kwargs):
        cursor = execute(self, sql, *args, **kwargs)
        if cursor.rowcount and ' '.join(sql.split()).startswith(phase[7:]):
            halt()
        return cursor
    _TrackedConnection.execute = trace
    if phase == "commit-before":
        _TrackedConnection.commit = lambda self: halt()
    result = history.commit_snapshot(key, payload)
    if phase == "commit-after" and result.status == "accepted":
        halt()
elif phase.startswith("migration-"):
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


def _crash(root, phase, *args):
    child = subprocess.run([sys.executable, "-B", "-c", _STOP, str(root), ACCOUNT, phase, *args],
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


def test_inbox_authority_can_open_during_update_handle_check(tmp_path, replay_seed, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    _copy_stores(replay_seed[0], tmp_path)
    repo = _open(tmp_path)
    pause, resume = Event(), Event()

    def update():
        with repo.database.update_connections():
            with repo.database.read():
                pass
            slot = repo.database._update_slot.get()
            check = slot._checked_files

            def paused():
                pause.set()
                assert resume.wait(10)
                return check()

            monkeypatch.setattr(slot, "_checked_files", paused)
            with repo.database.read():
                pass

    with ThreadPoolExecutor(max_workers=2) as workers:
        running = workers.submit(update)
        try:
            assert pause.wait(5)
            read = workers.submit(repo.projection._projection_authority, ACCOUNT)
            assert read.result(timeout=2)[1]
        finally:
            resume.set()
        running.result()


def test_first_page_restarts_if_authority_rotates(tmp_path, replay_seed, monkeypatch):
    from types import SimpleNamespace
    from fastapi import Response
    from app.api.endpoints import history

    _copy_stores(replay_seed[0], tmp_path)
    repo = _open(tmp_path)
    monkeypatch.setattr(history.bridge_store, "require", lambda account: repo)
    policy = SimpleNamespace(identity=SimpleNamespace(creator_account_id=ACCOUNT))
    confirm = repo.projection.confirm_page_authority
    seen = []

    def rotate(account, generation):
        seen.append(generation["generation_id"])
        if len(seen) == 1:
            _append(repo, replay_seed[1], 2, raw_message("next"))
            repo.projection.catch_up(ACCOUNT)
        confirm(account, generation)

    monkeypatch.setattr(repo.projection, "confirm_page_authority", rotate)
    page = history.get_message_page("chat-1", Response(), before=None, limit=50, policy=policy)
    assert len(set(seen)) == 2 and page.projection_generation == seen[-1]


@pytest.mark.parametrize("file", [0, 1, 2])
def test_final_page_check_rejects_replaced_files(tmp_path, replay_seed, monkeypatch, file):
    from types import SimpleNamespace
    from fastapi import Response
    from app.api.endpoints import history
    from app.persistence.database import SQLiteFileChangedError

    _copy_stores(replay_seed[0], tmp_path)
    repo = _open(tmp_path)
    monkeypatch.setattr(history.bridge_store, "require", lambda account: repo)
    policy = SimpleNamespace(identity=SimpleNamespace(creator_account_id=ACCOUNT))
    confirm = repo.projection.confirm_page_authority
    observe = repo.database._observe_private_files

    def replaced():
        files = list(observe())
        files[file] = (0, 0)
        return tuple(files)

    def change(account, generation):
        monkeypatch.setattr(repo.database, "_observe_private_files", replaced)
        confirm(account, generation)

    monkeypatch.setattr(repo.projection, "confirm_page_authority", change)
    with pytest.raises(SQLiteFileChangedError):
        history.get_message_page("chat-1", Response(), before=None, limit=50, policy=policy)


def test_page_reuses_one_canonical_connection_with_fresh_authority(tmp_path, replay_seed, monkeypatch):
    from types import SimpleNamespace
    from app.api.endpoints import history
    from fastapi import Response

    _copy_stores(replay_seed[0], tmp_path)
    repo = _open(tmp_path)
    monkeypatch.setattr(history.bridge_store, "require", lambda account: repo)
    policy = SimpleNamespace(identity=SimpleNamespace(creator_account_id=ACCOUNT))
    opens, checks = [], []
    connect = repo.database.connect
    authority = repo.projection._projection_authority

    def counted(*args, **kwargs):
        connection = connect(*args, **kwargs)
        opens.append(connection)
        return connection

    def observe(*args, **kwargs):
        checks.append(authority(*args, **kwargs))
        return checks[-1]

    monkeypatch.setattr(repo.database, "connect", counted)
    monkeypatch.setattr(repo.projection, "_projection_authority", observe)
    page = history.get_message_page("chat-1", Response(), before=None, limit=50, policy=policy)
    assert page.items and len(checks) == 3
    assert len(opens) == 1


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


def _unkeyed_store(tmp_path):
    # Schema 32 uses main's original projection_work insert without message identifiers.
    catalog = tmp_path / "canonical"
    catalog.mkdir()
    for path in CANONICAL_MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:4]) <= 32:
            copyfile(path, catalog / path.name)
    return _legacy(tmp_path, canonical_catalog=catalog)[0]


def test_legacy_replay_removes_moved_message_before_rebuild(tmp_path, monkeypatch):
    repo = _unkeyed_store(tmp_path)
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
        # Populate the legacy schema even when the current writer omits these rows.
        db.execute("""INSERT INTO projection_message_analysis
                      SELECT creator_account_id,projection_slot,conversation_id,message_id,
                             'hash','unavailable',sentiment,NULL,'{}' FROM projection_messages""")
        db.execute("""INSERT INTO projection_lpg_nodes
                      SELECT creator_account_id,projection_slot,conversation_id,'parent',
                             'conversation',conversation_id,'{}' FROM conversation_summaries""")
        db.execute("""INSERT INTO projection_lpg_nodes
                      SELECT creator_account_id,projection_slot,conversation_id,'child',
                             'message',message_id,'{}' FROM projection_messages""")
        db.execute("""INSERT INTO projection_lpg_edges
                      SELECT creator_account_id,projection_slot,conversation_id,'edge',
                             'parent','child','CONTAINS','{}' FROM projection_messages""")
    return root, repo.projection.active_generation(ACCOUNT)


@pytest.mark.parametrize("phase", [
    "CREATE TEMP TABLE inbox_seed", "DELETE FROM projection_work_applied", "DELETE FROM projection_accounts",
    "INSERT INTO projection_accounts", "INSERT INTO conversation_summaries", "INSERT INTO projection_messages",
    "DROP TABLE projection_lpg_nodes", "DROP TABLE projection_message_analysis", "VACUUM",
    "INSERT INTO projection_analytics", "INSERT INTO projection_work_applied", "INSERT INTO schema_migrations",
    "DROP TABLE inbox_seed", "PRAGMA user_version = 3", "done",
])
def test_migration_stop_restarts_atomically(tmp_path, migration_seed, phase):
    root, previous = migration_seed
    _copy_stores(root, tmp_path)
    _crash(tmp_path, "migration-" + phase)
    old = ProjectionsSQLite(tmp_path / "inbox.sqlite3", key_scope=PROJECTION_KEY_SCOPE)
    with old.read() as db:
        version = 4 if phase in ("VACUUM", "done") else 3 if phase.startswith("DROP TABLE projection_") else 2
        assert db.execute("PRAGMA user_version").fetchone()[0] == version
        assert db.execute("SELECT COUNT(*) FROM projection_accounts").fetchone()[0] == (1 if version == 2 else 2)
        if version == 3:
            assert db.execute("SELECT COUNT(*) FROM projection_lpg_edges").fetchone()[0] == 2
        if phase == "VACUUM":
            assert db.execute("PRAGMA freelist_count").fetchone()[0] > 0
    reopened = _open(tmp_path)
    with reopened.projection_database.read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
        assert not db.execute(
            "SELECT name FROM sqlite_schema WHERE tbl_name IN "
            "('projection_message_analysis','projection_lpg_edges','projection_lpg_nodes')"
        ).fetchall()
        assert db.execute("PRAGMA freelist_count").fetchone()[0] == 0
        assert db.execute("PRAGMA secure_delete").fetchone()[0] == 1
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert [tuple(row) for row in db.execute(
            "SELECT projection_slot,sentiment FROM projection_messages ORDER BY projection_slot"
        )] == [(0, "unknown"), (1, "unknown")]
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
    with repo.database.transaction() as connection:
        CreatorVaultRetention._queue_reseed(connection, ACCOUNT, NOW.isoformat())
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

    def track(rows):
        seen.extend(row[3] for row in rows)

    observe_message_batches(monkeypatch, track)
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


def _stage_removal(repo, kind):
    stream = uuid4()
    key = StreamKey(ACCOUNT, INSTALLATION, stream)
    fields = identity(stream, uuid4())
    record = {"tombstone": True, "chat_id": "chat-1"}
    if kind == "message":
        record["message_id"] = "initial"
    begin = envelope("ingest.snapshot", dict(
        fields, frame_kind="begin", through_seq=0, chunk_count=1, max_frame_bytes=524288,
        record_counts=dict(chats=int(kind == "chat"), messages=int(kind == "message"), coverage_evidence=0),
    ))
    chunk = envelope("ingest.snapshot", dict(
        fields, frame_kind="chunk", chunk_index=0, entity_kind=kind, records=[record],
    ))
    assert repo.history.begin_snapshot(key, begin).status == "accepted"
    assert repo.history.add_snapshot_chunk(key, chunk).status == "accepted"
    return key, envelope("ingest.snapshot", dict(fields, frame_kind="commit", chunk_count=1))


def _work(repo):
    with repo.database.read() as db:
        return [tuple(row) for row in db.execute(
            """SELECT work_kind,conversation_id,message_ids,erase FROM projection_work
               WHERE completed_at IS NULL ORDER BY conversation_id""",
        )]


def test_snapshot_tracks_only_changed_records(tmp_path, replay_seed):
    root, _, previous = replay_seed
    _copy_stores(root, tmp_path)
    repo = _open(tmp_path)
    edit = dict(raw_message("initial"), event_kind={"context": {"conversation_id": "chat-1", "account_id": ACCOUNT}})
    renamed = dict(chat("chat-2"), display_name="renamed", updated_at="2026-07-20T10:00:00Z")
    records = [raw_message("extra"), edit, raw_message("new")]
    for attempt in range(2):
        commit_seed(repo, stream_id=uuid4(), chats=[chat("chat-1"), renamed], messages=records)
        if not attempt:
            work = _work(repo)
            assert len(work) == 2
            assert work[0][:2] == ("entity", "chat-1") and work[0][3] == 0
            assert sorted(json.loads(work[0][2])) == ["initial", "new"]
            assert work[1] == ("entity", "chat-2", "[]", 0)
            repo.projection.catch_up(ACCOUNT)
            _check(repo, {2: previous, 3: _reference(repo, tmp_path, 3)})
        else:
            assert not _work(repo)
            assert repo.projection.catch_up(ACCOUNT) is None


def test_snapshot_coverage_work_follows_evidence_scope(tmp_path, replay_seed, monkeypatch):
    from tests import test_history_v2 as fixtures

    _copy_stores(replay_seed[0], tmp_path)
    repo = _open(tmp_path)
    monkeypatch.setattr(fixtures, "ACCOUNT_ID", ACCOUNT)
    fixtures.authorize_history(repo.history)
    generation = str(uuid4())
    for fields, scope in [
        (dict(type="generation.started", as_of="2026-07-19T10:00:00Z", authorization_revision="consent-1"), None),
        (dict(type="inventory.member", conversation_id="chat-1"), "chat-1"),
    ]:
        stream = uuid4()
        key = StreamKey(ACCOUNT, INSTALLATION, stream)
        ident = identity(stream, uuid4())
        begin = envelope("ingest.snapshot", dict(ident, frame_kind="begin", through_seq=0, chunk_count=1,
                         max_frame_bytes=524288, record_counts=dict(chats=0, messages=0, coverage_evidence=1)))
        chunk = envelope("ingest.snapshot", dict(ident, frame_kind="chunk", chunk_index=0,
                         entity_kind="coverage_evidence", records=[dict(fields, generation_id=generation)]))
        assert repo.history.begin_snapshot(key, begin).status == "accepted"
        assert repo.history.add_snapshot_chunk(key, chunk).status == "accepted"
        commit = envelope("ingest.snapshot", dict(ident, frame_kind="commit", chunk_count=1))
        assert repo.history.commit_snapshot(key, commit).status == "accepted"
        assert _work(repo) == [("coverage", scope, None, 0)]
        repo.projection.catch_up(ACCOUNT)
    _reference(repo, tmp_path, 4)


def _check_removal(repo, kind):
    for slot in (0, 1):
        material, _ = _rows(repo, slot)
        assert not any(row[1] == "initial" for row in material["projection_messages"])
        if kind == "chat":
            assert not any(row[0] == "chat-1" for row in material["conversation_summaries"])


@pytest.mark.parametrize("kind", ["message", "chat"])
def test_snapshot_tombstone_fences_previous_page(tmp_path, replay_seed, kind):
    _copy_stores(replay_seed[0], tmp_path)
    repo = _open(tmp_path)
    repo.database.track_deletion_fences(frozenset())
    prior = repo.projection.active_generation(ACCOUNT)
    assert repo.history.commit_snapshot(*_stage_removal(repo, kind)).status == "accepted"
    assert _work(repo) == [("entity", "chat-1", '["initial"]' if kind == "message" else None, 1)]
    assert repo.database.projection_deletion_fenced(ACCOUNT)
    with pytest.raises(LookupError):
        repo.projection.confirm_page_authority(ACCOUNT, prior)
    _crash(tmp_path, "after-2")
    repo = _open(tmp_path)
    repo.database.track_deletion_fences(frozenset())
    assert repo.database.projection_deletion_fenced(ACCOUNT)
    with pytest.raises(LookupError):
        repo.projection.message_rows(ACCOUNT, "chat-1", before=None, limit=2)
    _check_removal(repo, kind)
    repo.projection.catch_up(ACCOUNT)
    assert not repo.database.projection_deletion_fenced(ACCOUNT)
    _check(repo, {3: _reference(repo, tmp_path, 3)})
    with repo.database.read() as db:
        assert not db.execute("SELECT 1 FROM projection_work WHERE message_ids IS NOT NULL OR erase=1").fetchone()
    assert repo.history.commit_snapshot(*_stage_removal(repo, kind)).canonical_revision is None
    assert not _work(repo)


@pytest.mark.slow
@pytest.mark.ci_tier("scale")
@pytest.mark.parametrize("kind", ["chat", "message"])
@pytest.mark.parametrize("phase", [
    "commit-INSERT INTO entity_tombstones", "commit-UPDATE account_messages SET is_deleted",
    "commit-INSERT INTO projection_work", "commit-INSERT INTO committed_snapshots",
    "commit-UPDATE snapshot_uploads SET state='committed'", "commit-before", "commit-after",
    "before-1", "after-1", "material", "before-2", "after-2", "before-3", "after-3", "snapshot",
])
def test_snapshot_removal_stop(tmp_path, replay_seed, kind, phase):
    _copy_stores(replay_seed[0], tmp_path)
    repo = _open(tmp_path)
    key, payload = _stage_removal(repo, kind)
    if phase.startswith("commit-"):
        _crash(tmp_path, phase, payload.model_dump_json(exclude_unset=True))
    else:
        assert repo.history.commit_snapshot(key, payload).status == "accepted"
        _crash(tmp_path, phase)
    repo = _open(tmp_path)
    if phase.startswith("commit-") and phase != "commit-after":
        assert not _work(repo)
        assert repo.history.account_revision(ACCOUNT) == (2, 2)
        assert len(repo.projection.message_rows(ACCOUNT, "chat-1", before=None, limit=3)[0]) == 2
        assert repo.history.commit_snapshot(key, payload).status == "accepted"
    if phase not in ("after-3", "snapshot"):
        with pytest.raises(LookupError):
            repo.projection.message_rows(ACCOUNT, "chat-1", before=None, limit=3)
    if phase in ("after-2", "before-3", "after-3", "snapshot"):
        _check_removal(repo, kind)
    repo.projection.catch_up(ACCOUNT)
    assert not _work(repo)
    _check_removal(repo, kind)
    _check(repo, {3: _reference(repo, tmp_path, 3)})
    with repo.projection_database.read() as db:
        assert db.execute("SELECT change_kind FROM projection_change_log WHERE read_revision=3").fetchone()[0] == "incremental"


@pytest.mark.parametrize("kind", ["chat", "message"])
def test_upgrade_replays_pending_upstream_erasure(tmp_path, kind):
    repo = _unkeyed_store(tmp_path)
    key = commit_seed(repo, messages=[raw_message("initial")])
    repo.projection.catch_up(ACCOUNT)
    _append(repo, key, 1, raw_message("second"))
    repo.projection.catch_up(ACCOUNT)
    change = {"type": kind + ".delete", "chat_id": "chat-1"}
    if kind == "message":
        change["message_id"] = "initial"
    payload = envelope("ingest.delta", dict(identity(STREAM), event_id=str(uuid4()), source_seq=2,
                       acquisition_origin="passive", change=change))
    assert repo.history.commit_delta(key, payload).status == "accepted"
    repo = _open(tmp_path)
    with pytest.raises(LookupError):
        repo.projection.message_rows(ACCOUNT, "chat-1", before=None, limit=2)
    repo.projection.catch_up(ACCOUNT)
    _check_removal(repo, kind)
    _check(repo, {3: _reference(repo, tmp_path, 3)})


@pytest.mark.parametrize("appends,remove", [(1, None), (2, "creator"), (1, "snapshot")])
def test_restore_rejects_later_inbox(tmp_path, replay_seed, appends, remove):
    root, key, _ = replay_seed
    _copy_stores(root, tmp_path)
    repo = _open(tmp_path)
    backup = tmp_path / "old.sqlite3"
    backup_canonical_database(repo.database, backup)
    for i in range(appends):
        _append(repo, key, i + 2, raw_message(f"later-{i}", "chat-2"))
        repo.projection.catch_up(ACCOUNT)
    if remove == "creator":
        CreatorVaultRetention(repo.database).delete_message(ACCOUNT, "initial")
    elif remove == "snapshot":
        assert repo.history.commit_snapshot(*_stage_removal(repo, "message")).status == "accepted"
    restore_backup_pair_with_deletion_barriers(
        backup, repo.database.path, projections_destination=tmp_path / "unused.sqlite3", now=NOW,
    )
    repo = _open(tmp_path)
    result = repo.projection.catch_up(ACCOUNT)
    assert result["analytics"]["total_messages"]["value"] == (2 if remove else 3)
    if remove:
        _check_removal(repo, "message")
    assert result["view_revision"] == 3
    assert not repo.projection.pending_accounts()
    _check(repo, {repo.history.account_revision(ACCOUNT)[0]: _reference(repo, tmp_path, 0)})


def _delete_upstream(repo, key, kind, seq):
    change = {"type": f"{kind}.delete", "chat_id": "chat-1"}
    if kind == "message":
        change["message_id"] = "initial"
    deletion = envelope("ingest.delta", dict(
        identity(STREAM), event_id=str(uuid4()), source_seq=seq, acquisition_origin="passive", change=change,
    ))
    result = repo.history.commit_delta(key, deletion)
    assert result.status == "accepted"
    return result.canonical_revision


def test_first_snapshot_after_restore_discards_orphaned_slots(tmp_path):
    repo = _open(tmp_path)
    backup = tmp_path / "empty.sqlite3"
    backup_canonical_database(repo.database, backup)
    key = commit_seed(repo, messages=[raw_message("initial"), raw_message("other")])
    repo.projection.catch_up(ACCOUNT)
    prior = repo.projection.active_generation(ACCOUNT)
    _delete_upstream(repo, key, "message", 1)
    restore_backup_pair_with_deletion_barriers(
        backup, repo.database.path, projections_destination=tmp_path / "unused.sqlite3", now=NOW,
    )
    repo = _open(tmp_path)
    commit_seed(repo, stream_id=uuid4(), messages=[raw_message("fresh")])
    repo = _open(tmp_path)
    repo.projection.catch_up(ACCOUNT)
    _check_removal(repo, "message")
    assert repo.projection.active_generation(ACCOUNT)["generation_id"] != prior["generation_id"]
    _check(repo, {1: _reference(repo, tmp_path, 1)})


def _reimport(tmp_path, monkeypatch, kind, hidden=False):
    times = iter(NOW + timedelta(seconds=i) for i in range(100))
    monkeypatch.setattr("app.persistence.history.utc_now", lambda: next(times))
    repo = _open(tmp_path)
    key = commit_seed(repo, messages=[raw_message("initial")])
    vault = CreatorVaultRetention(repo.database, clock=lambda: next(times))
    vault.set_policy(ACCOUNT, "finite", creator_action_ref="import", finite_horizon_days=30)
    _delete_upstream(repo, key, kind, 1)
    if kind == "message":
        vault.delete_message(ACCOUNT, "initial")
    elif not hidden:
        vault.delete_conversation(ACCOUNT, "chat-1")
    vault.import_message(ACCOUNT, action_ref="again", conversation=chat("chat-1"),
                         message=raw_message("hidden" if hidden else "initial"))
    repo.projection.catch_up(ACCOUNT)
    return repo, key


@pytest.mark.parametrize("kind", ["message", "chat"])
def test_repeated_deletion_fences_import(tmp_path, monkeypatch, kind):
    repo, key = _reimport(tmp_path, monkeypatch, kind)
    prior = repo.projection.active_generation(ACCOUNT)
    assert repo.projection.message_rows(ACCOUNT, "chat-1", before=None, limit=1)[0]
    _delete_upstream(repo, key, kind, 2)
    repo = _open(tmp_path)
    repo.database.track_deletion_fences(frozenset())
    with pytest.raises(LookupError):
        repo.projection.confirm_page_authority(ACCOUNT, prior)
    assert _work(repo) == [("entity", "chat-1", '["initial"]' if kind == "message" else None, 1)]
    repo.projection.catch_up(ACCOUNT)
    _check_removal(repo, kind)
    assert _delete_upstream(repo, key, kind, 3) is None
    assert not _work(repo)


@pytest.mark.parametrize("kind,source", [
    ("message", "delta"), ("chat", "delta"), ("chat", "hidden"), ("chat", "snapshot"), ("message", "snapshot"),
])
def test_restore_applies_latest_upstream_deletion(tmp_path, monkeypatch, kind, source):
    repo, key = _reimport(tmp_path, monkeypatch, kind, hidden=source == "hidden")
    backup = tmp_path / "import.sqlite3"
    saved = repo
    if kind == "chat":
        # A separate backup branch has a later import in the same conversation.
        branch = tmp_path / "branch"
        branch.mkdir()
        _copy_stores(tmp_path, branch)
        saved = _open(branch)
        later = CreatorVaultRetention(saved.database, clock=lambda: NOW + timedelta(hours=1))
        later.import_message(ACCOUNT, action_ref="later", conversation=chat("chat-1"), message=raw_message("later"))
    backup_canonical_database(saved.database, backup)
    if source == "delta":
        _delete_upstream(repo, key, kind, 2)
    else:
        assert repo.history.commit_snapshot(*_stage_removal(repo, kind)).canonical_revision is not None
    repo.projection.catch_up(ACCOUNT)
    restore_backup_pair_with_deletion_barriers(
        backup, repo.database.path, projections_destination=tmp_path / "unused.sqlite3", now=NOW + timedelta(hours=2),
    )
    repo = _open(tmp_path)
    with repo.database.read() as db:
        live = [r[0] for r in db.execute("SELECT message_id FROM account_messages WHERE is_deleted=0")]
    assert live == (["later"] if kind == "chat" else [])
    assert repo.projection.catch_up(ACCOUNT)["analytics"]["total_messages"]["value"] == len(live)
    _check_removal(repo, kind)
