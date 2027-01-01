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
from app.persistence.history import _due_time
from app.persistence.migrations import CANONICAL_MIGRATIONS_DIR, MigrationRunner
from app.persistence.retention import CreatorVaultRetention, RetentionPolicyError, due_until
from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
from tests.test_projection_v2 import (
    ACCOUNT, INSTALLATION, STREAM, StreamKey, catch_up_window, chat, commit_message_delta, commit_seed, envelope, identity, observe_message_batches, raw_message,
)

from tests.kept_connections import connections_kept
from tests.message_analysis_fixture import without_flushing
from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = pytest.mark.ci_tier("integration")
NOW = datetime(2026, 8, 1, tzinfo=timezone.utc)
# The oldest messages of these stores are from this day.
OLDEST = datetime(2026, 3, 1, tzinfo=timezone.utc)


@pytest.fixture(scope="module", autouse=True)
def fixture_messages_are_not_due():
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.persistence.history.due_until", lambda days, now: due_until(days, OLDEST))
        yield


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
    snapshot = catch_up_window(other.projection)
    while repo.projection.inbox_index_pending(ACCOUNT):
        repo.projection.index_inbox_slice(ACCOUNT)
    actual = repo.projection.window_snapshot(ACCOUNT)
    assert snapshot["coverage"] == actual["coverage"]
    assert snapshot["conversations"] == actual["conversations"]
    active = max(_slots(other), key=lambda s: s[2])
    return _rows(other, active[0])


def _append(repo, key, seq, record):
    commit_message_delta(repo, key, sequence=seq, origin="passive", message=record)


def _index_seed(repo, count):
    commit_seed(repo)
    owner = repo.projection
    owner.catch_up(ACCOUNT)
    with repo.projection_database.transaction() as db:
        doc = json.loads(db.execute("SELECT document_json FROM conversation_summaries WHERE projection_slot=0").fetchone()[0])
        def rows():
            for n in range(1, count):
                key = f"row-{n:06}"
                item = dict(doc, conversation_id=key, display_name=["Z", " z ", "Apple", "♥", "😀", "Ｐ"][n % 6],
                            unread_count=n % 3, last_message_at=None if n % 8 == 0 else f"2026-03-0{n % 3 + 1}T00:00:00Z")
                yield ACCOUNT, 0, key, json.dumps(item)
        db.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?)", rows())
    return owner


@pytest.mark.parametrize("size", [11, 1000, 100000])
def test_indexed_inbox_windows_match_reference_with_key_only_lookahead(tmp_path, size, monkeypatch):
    owner = _index_seed(_open(tmp_path), size)
    with owner.database.read() as db:
        reference = [json.loads(row[0]) for row in db.execute(
            "SELECT document_json FROM conversation_summaries WHERE creator_account_id=? AND projection_slot=0",
            (ACCOUNT,))]
    first = owner.window_snapshot(ACCOUNT)
    assert first['window']['total'] == size
    assert len(first['conversations']) == min(50, size)
    reference.sort(key=lambda doc: (-(int(doc["last_message_at"][9]) if doc["last_message_at"] else 0),
        doc["display_name"].strip().lower().encode("utf-16-be") if doc["last_message_at"] else b"", doc["conversation_id"]))
    assert len(reference) == size
    with owner.database.read() as db:
        middle = db.execute("SELECT rank FROM inbox_order WHERE account=? AND slot=0 AND cid=?",
                            (ACCOUNT, reference[size // 2]["conversation_id"])).fetchone()[0].hex()
    statements, decoded = [], []
    execute = _TrackedConnection.execute
    loads = json.loads

    def trace(db, sql, args=()):
        if "FROM inbox_order" in sql and "ORDER BY" in sql:
            statements.append(" ".join(row[3] for row in execute(db, "EXPLAIN QUERY PLAN " + sql, args)))
        return execute(db, sql, args)

    def decode(text, *args, **kwargs):
        result = loads(text, *args, **kwargs)
        if isinstance(result, dict) and "conversation_id" in result:
            decoded.append(1)
        return result

    monkeypatch.setattr(_TrackedConnection, "execute", trace)
    monkeypatch.setattr(json, "loads", decode)
    for start, offset in (("00", 0), (middle, size // 2)):
        decoded.clear()
        result = owner.window_snapshot(ACCOUNT, start=start, selected=reference[-1]["conversation_id"])
        assert len(decoded) <= 51
        assert result["window"]["total"] == size
        assert result["conversations"] == reference[offset:offset+50]
        assert result["window"]["selected"] == reference[-1]
    for unread in [False, True]:
        expected = [item for item in reference if not unread or item["unread_count"]]
        for offset in sorted({0, (len(expected) // 100) * 50, (len(expected) - 1) // 50 * 50}):
            cursor = None
            if offset:
                with owner.database.read() as db:
                    rank = db.execute("SELECT rank FROM inbox_order WHERE account=? AND slot=0 AND cid=?",
                                      (ACCOUNT, expected[offset - 1]["conversation_id"])).fetchone()[0]
                cursor = (owner.active_generation(ACCOUNT)["generation_id"], unread, rank)
            decoded.clear()
            window = owner.inbox_window(ACCOUNT, after=cursor, unread=unread, selected=reference[-1]["conversation_id"])
            assert window["items"] == expected[offset:offset + 50]
            assert window["selected"] == reference[-1]
            assert window["total"] == size and window["unread"] == sum(x["unread_count"] > 0 for x in reference)
            assert bool(window["next"]) == (len(expected) > offset + 50)
            assert len(decoded) <= 51
            # The three parts are read in the order of the index. Only the chats without a message that stays are sorted.
            assert statements[-1].startswith("MERGE (UNION ALL)") and statements[-1].count("TEMP B-TREE") == 1
            assert [statements[-1].count(part) for part in ("SEARCH", "COVERING INDEX", "rank>?")] == [3, 3, 3]
    result = owner.inbox_window(ACCOUNT, selected="missing")
    assert result["selected"] is None
    if result["next"]:
        assert owner.inbox_window(ACCOUNT, after=result["next"])["items"] == reference[50:100]


def test_indexed_inbox_owner_handles_moves_rollback_and_deletion(tmp_path):
    repo = _open(tmp_path)
    owner = _index_seed(repo, 101)
    first = owner.inbox_window(ACCOUNT)
    with repo.projection_database.transaction() as db:
        db.execute("SAVEPOINT change")
        db.execute("DELETE FROM conversation_summaries")
        db.execute("ROLLBACK TO change")
        db.execute("RELEASE change")
    assert owner.inbox_window(ACCOUNT) == first
    with pytest.raises(RuntimeError), repo.projection_database.transaction() as db:
        db.execute("DELETE FROM conversation_summaries")
        raise RuntimeError
    with repo.projection_database.transaction() as db:
        db.execute("UPDATE conversation_summaries SET document_json=document_json")
        db.execute("DELETE FROM conversation_summaries WHERE conversation_id='row-000001'")
        db.execute("UPDATE conversation_summaries SET document_json=json_set(document_json,'$.unread_count',0) WHERE conversation_id='row-000002'")
    after = owner.inbox_window(ACCOUNT, selected="row-000001")
    assert after["total"] == 100 and after["unread"] == first["unread"] - 2
    assert after["selected"] is None
    with pytest.raises(LookupError):
        owner.inbox_window("other")


def test_indexed_inbox_rechecks_activation_and_deletion_after_selection(tmp_path, monkeypatch):
    from app.persistence.history import ProjectionCursorStale

    repo = _open(tmp_path)
    key = commit_seed(repo, chats=[chat(str(i)) for i in range(60)] + [chat("chat-1")])
    owner = repo.projection
    owner.catch_up(ACCOUNT)
    cursor = owner.inbox_window(ACCOUNT)["next"]
    _append(repo, key, 1, raw_message("new"))
    owner.catch_up(ACCOUNT)
    with pytest.raises(ProjectionCursorStale):
        owner.inbox_window(ACCOUNT, after=cursor)
    assert owner.inbox_window(ACCOUNT)["items"][0]["conversation_id"] == "chat-1"
    original = json.loads
    fenced = False
    def race(doc, *args, **kwargs):
        nonlocal fenced
        row = original(doc, *args, **kwargs)
        if isinstance(row, dict) and "conversation_id" in row:
            fenced = True
        return row
    monkeypatch.setattr(json, "loads", race)
    monkeypatch.setattr(repo.database, "projection_deletion_fenced", lambda _: fenced)
    with pytest.raises(LookupError):
        owner.inbox_window(ACCOUNT, selected="chat-1")


def test_indexed_inbox_resumes_migration_without_false_empty(tmp_path):
    old, _ = _legacy(tmp_path)
    commit_seed(old, chats=[chat(str(i)) for i in range(110)])
    old.projection.catch_up(ACCOUNT)
    owner = _open(tmp_path).projection
    with pytest.raises(LookupError):
        owner.inbox_window(ACCOUNT)
    assert owner.index_inbox_slice(ACCOUNT, limit=17) == 17
    with pytest.raises(LookupError):
        owner.inbox_window(ACCOUNT)
    owner = _open(tmp_path).projection
    assert owner.pending_inbox_accounts() == [ACCOUNT]
    slices = []
    while owner.pending_inbox_accounts():
        slices.append(owner.index_inbox_slice(ACCOUNT, limit=17))
        assert len(slices) < 20
    assert sum(slices) == 203 and max(slices) <= 17
    assert owner.inbox_window(ACCOUNT)["total"] == 110


def test_inbox_search_matches_full_oracle_and_never_rescans_one_change(tmp_path, monkeypatch):
    from app.persistence.history import InboxSearch
    repo = _open(tmp_path)
    chats = [chat(f"chat-{i}") for i in range(1, 202)]
    chats[-1]["display_name"] = "Ωmega"
    key = commit_seed(repo, chats=chats, messages=[dict(raw_message(str(i), row["chat_id"]),
        text="<i>CAFÉ</i> \n 東京" if i in (0, 200) else "hello") for i, row in enumerate(chats)])
    owner = repo.projection
    owner.catch_up(ACCOUNT)
    assert "chat-201" not in {doc["conversation_id"] for doc in owner.inbox_window(ACCOUNT)["items"]}
    original = json.loads
    visits = []
    def record(doc, *args, **kwargs):
        item = original(doc, *args, **kwargs)
        if isinstance(item, dict) and "conversation_id" in item:
            visits.append(1)
        return item
    monkeypatch.setattr(json, "loads", record)
    search = InboxSearch(owner, ACCOUNT)
    try:
        def ids(query, unread=False, after=None):
            return [item["conversation_id"] for item in search.page(query, unread, after, lambda: True)["items"]]
        for query in ("東", " café 東京 ", "é"):
            assert ids(query) == ["chat-1", "chat-201"]
        assert ids("<i>") == []
        assert ids("Ω") == ["chat-201"]
        assert ids("fan-chat-201") == ["chat-201"]
        first = ids("hello")
        assert len(first) == 50 and "chat-1" not in first
        visits.clear()
        second = ids("hello", after=first[-1])
        assert len(second) == 50 and not set(first).intersection(second)
        assert ids("hello", True) == [] and len(visits) <= 50
        assert ids("東京") == ["chat-1", "chat-201"]
        _append(repo, key, 1, dict(raw_message("second", "chat-2"), text="東京", sent_at="2026-07-20T10:00:00Z"))
        owner.catch_up(ACCOUNT)
        visits.clear()
        assert ids("東京") == ["chat-2", "chat-1", "chat-201"]
        assert len(visits) <= 5
        _delete_upstream(repo, key, "chat", 2)
        owner.catch_up(ACCOUNT)
        visits.clear()
        assert ids("東京") == ["chat-2", "chat-201"]
        assert len(visits) <= 5
    finally:
        search.close()


def test_an_inbox_page_finds_the_changes_of_the_last_hundred_updates(tmp_path, replay_seed, monkeypatch):
    from app.persistence.history import InboxSearch
    root, key, _ = replay_seed
    _copy_stores(root, tmp_path)
    repo = _open(tmp_path)
    for database in (repo.database, repo.projection_database):
        without_flushing(database)
    search, seq = InboxSearch(repo.projection, ACCOUNT), 1
    index, only_changes = search._index, []
    monkeypatch.setattr(search, "_index", lambda *read: only_changes.append(read[3] is not None) or index(*read))
    with connections_kept():
        try:
            for updates, expected in ((0, False), (100, True), (101, False)):
                for _ in range(updates):
                    seq += 1
                    _append(repo, key, seq, raw_message(f"update-{seq}"))
                    repo.projection.catch_up(ACCOUNT)
                only_changes.clear()
                assert search.page("fan", False, None, lambda: True)["total"] == 2
                assert only_changes == [expected], f"{updates} updates behind"
        finally:
            search.close()


def test_inbox_search_replaces_or_retires_partial_results(tmp_path):
    from app.persistence.history import InboxSearch
    owner = _index_seed(_open(tmp_path), 1000)
    search = InboxSearch(owner, ACCOUNT)
    calls = []
    def revoked():
        calls.append(1)
        return len(calls) < 3
    try:
        assert search.page("z", False, None, revoked) is None
        found = search.page("apple", True, None, lambda: True)
        assert found["total"] == 167 and len(found["items"]) == 50
        assert all(item["display_name"] == "Apple" for item in found["items"])
        assert search.page("apple", True, None, lambda: False) is None
    finally:
        search.close()


def test_rebuild_seeds_both_slots_and_releases_keys(tmp_path):
    repo = _open(tmp_path)
    key = commit_seed(repo, messages=[raw_message("initial")])
    repo.projection.catch_up(ACCOUNT)
    with repo.projection_database.read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 6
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
    records[5].update(sent_at=(NOW - timedelta(days=91)).isoformat())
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
        result = catch_up_window(repo.projection)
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
    from app.persistence.migrations import MigrationRunner
    original = MigrationRunner._apply
    def trace(connection, migration):
        def observe(query):
            if phase[10:] in ' '.join(query.split()):
                halt()
        connection.set_trace_callback(observe)
        return original(connection, migration)
    MigrationRunner._apply = staticmethod(trace)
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
        repo.window_snapshot = lambda account: halt()
    repo.catch_up(account)
    if phase == 'snapshot':
        repo.window_snapshot(account)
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


def test_inbox_authority_can_open_while_a_kept_connection_checks_its_files(tmp_path, replay_seed, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    _copy_stores(replay_seed[0], tmp_path)
    repo = _open(tmp_path)
    pause, resume = Event(), Event()

    check = repo.database._same_files

    def paused(connection):
        pause.set()
        assert resume.wait(10)
        return check(connection)

    def update():
        with repo.database.read():
            pass

    with connections_kept(), ThreadPoolExecutor(max_workers=2) as workers:
        update()
        monkeypatch.setattr(repo.database, "_same_files", paused)
        running = workers.submit(update)
        try:
            assert pause.wait(5)
            read = workers.submit(repo.projection._projection_authority, ACCOUNT)
            assert read.result(timeout=TEST_WAIT_SECONDS)[1]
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
        with pytest.raises(LookupError, match="projection_unavailable"):
            repo.projection.window_snapshot(ACCOUNT)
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
    result = catch_up_window(repo.projection)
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
    vault.delete_conversation(ACCOUNT, "chat-2")
    vault.import_message(ACCOUNT, action_ref="move", conversation=chat("chat-1"), message=raw_message("moving"))
    monkeypatch.setattr("app.persistence.history.CONVERSATION_BATCH_SIZE", 1)
    result = catch_up_window(repo.projection)
    assert result["analytics"]["total_messages"]["value"] == 3
    _check(repo, {result["projection"]["projected_revision"]: _reference(repo, tmp_path, 0)})


def test_recreated_conversation_counts_import_once(tmp_path, monkeypatch):
    monkeypatch.setattr("app.persistence.history.utc_now", lambda: NOW)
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
                             message=dict(raw_message(f"new-{count}"), sent_at=next(times).isoformat()))
        snapshot = catch_up_window(repo.projection)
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
    "DROP TABLE inbox_seed", "PRAGMA user_version = 3", "CREATE TABLE inbox_order",
    "DROP TABLE projection_work_applied", "DELETE FROM projection_change_log", "done",
])
def test_migration_stop_restarts_atomically(tmp_path, migration_seed, phase):
    root, previous = migration_seed
    _copy_stores(root, tmp_path)
    _crash(tmp_path, "migration-" + phase)
    old = ProjectionsSQLite(tmp_path / "inbox.sqlite3", key_scope=PROJECTION_KEY_SCOPE)
    with old.read() as db:
        version = {"DROP TABLE projection_lpg_nodes": 3, "DROP TABLE projection_message_analysis": 3,
                   "CREATE TABLE inbox_order": 4, "DROP TABLE projection_work_applied": 5,
                   "DELETE FROM projection_change_log": 5, "VACUUM": 6, "done": 6}.get(phase, 2)
        assert db.execute("PRAGMA user_version").fetchone()[0] == version
        assert db.execute("SELECT COUNT(*) FROM projection_accounts").fetchone()[0] == (1 if version == 2 else 2)
        if version == 3:
            assert db.execute("SELECT COUNT(*) FROM projection_lpg_edges").fetchone()[0] == 2
        if phase == "VACUUM":
            assert db.execute("PRAGMA freelist_count").fetchone()[0] > 0
    reopened = _open(tmp_path)
    with reopened.projection_database.read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 6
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
    result = catch_up_window(repo.projection)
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
    assert catch_up_window(repo.projection)["analytics"]["total_messages"]["value"] == 3
    assert seen == ["added"]
    vault.delete_message(ACCOUNT, "initial")
    _crash(tmp_path, "after-2")
    seen.clear()
    assert catch_up_window(repo.projection)["analytics"]["total_messages"]["value"] == 2
    assert not seen
    _check(repo, {3: _reference(repo, tmp_path, 0)})
    # Even changing the parent cannot bring the deleted message back.
    current = "other"
    for index, (old, new) in enumerate((("chat-1", "chat-2"), ("chat-2", "chat-1")), 1):
        times = iter(NOW + timedelta(seconds=index * 10 + i) for i in range(4))
        vault = CreatorVaultRetention(repo.database, clock=lambda: next(times))
        vault.delete_message(ACCOUNT, current)
        with pytest.raises(RetentionPolicyError, match="message was deleted"):
            vault.import_message(ACCOUNT, action_ref="retry", conversation=chat(new), message=raw_message(current, new))
        replacement = f"replacement-{index}"
        vault.import_message(ACCOUNT, action_ref=f"new-{index}", conversation=chat(new),
                             message=raw_message(replacement, new))
        result = catch_up_window(repo.projection)
        assert not any(row[:2] == (old, current) for row in _rows(repo, 0)[0]["projection_messages"])
        current = replacement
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
    with pytest.raises(LookupError):
        repo.projection.inbox_window(ACCOUNT)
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
    "commit-INSERT INTO entity_tombstones", "commit-DELETE FROM account_messages",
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
    result = catch_up_window(repo.projection)
    assert result["analytics"]["total_messages"]["value"] == (2 if remove else 3)
    if remove:
        _check_removal(repo, "message")
    assert result["view_revision"] == 3
    assert not repo.projection.pending_accounts()
    _check(repo, {repo.history.account_revision(ACCOUNT)[0]: _reference(repo, tmp_path, 0)})


@pytest.mark.parametrize("waiting", [False, True], ids=["nothing_new", "a_new_message"])
def test_an_earlier_inbox_file_is_rebuilt_without_the_work_it_lacks(tmp_path, replay_seed, waiting):
    root, key, _ = replay_seed
    _copy_stores(root, tmp_path)
    repo = _open(tmp_path)
    for seq in (2, 3, 4):
        _append(repo, key, seq, raw_message(f"later-{seq}", "chat-2"))
        repo.projection.catch_up(ACCOUNT)
    with repo.database.read() as db:
        assert db.execute("SELECT MIN(canonical_revision) FROM projection_work").fetchone()[0] > 3
    assert not list(tmp_path.glob("*.sqlite3-*"))
    copyfile(root / "inbox.sqlite3", tmp_path / "inbox.sqlite3")
    seq = 5
    if waiting:
        _append(repo, key, seq, raw_message("waiting"))
        seq += 1
    repo = _open(tmp_path)
    expected = {}
    for index in range(3):
        repo.projection.catch_up(ACCOUNT)
        expected[repo.history.account_revision(ACCOUNT)[0]] = _reference(repo, tmp_path, index)
        _check(repo, expected)
        _append(repo, key, seq + index, raw_message(f"next-{index}", f"chat-{index % 2 + 1}"))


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
    key = commit_seed(repo, messages=[raw_message("first")])
    vault = CreatorVaultRetention(repo.database, clock=lambda: next(times))
    vault.set_policy(ACCOUNT, "finite", creator_action_ref="import", finite_horizon_days=30)
    if kind == "message":
        _append(repo, key, 1, raw_message("first"))
        vault.delete_message(ACCOUNT, "first")
    else:
        _delete_upstream(repo, key, kind, 1)
        if not hidden:
            vault.delete_conversation(ACCOUNT, "chat-1")
    vault.import_message(ACCOUNT, action_ref="again", conversation=chat("chat-1"),
                         message=dict(raw_message("hidden" if hidden else "initial"), sent_at=next(times).isoformat()))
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
        later.import_message(ACCOUNT, action_ref="later", conversation=chat("chat-1"),
                             message=dict(raw_message("later"), sent_at=(NOW + timedelta(hours=1)).isoformat()))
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
    assert catch_up_window(repo.projection)["analytics"]["total_messages"]["value"] == len(live)
    _check_removal(repo, kind)

@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["delete", "replayed", "search", "delta", "append"])
async def test_queued_content_is_withheld_only_after_a_deletion(tmp_path, monkeypatch, change):
    import asyncio
    from app.transport.manager import InMemoryTransportManager
    repo = _open(tmp_path)
    key = commit_seed(repo, messages=[raw_message("initial")])
    manager = InMemoryTransportManager(repo)
    repo.database.track_deletion_fences(frozenset())
    manager.projection.catch_up(ACCOUNT)
    entered, release, finished = (asyncio.Event() for _ in range(3))
    frames, closed = [], []

    class Socket:
        async def send_text(self, raw):
            if not entered.is_set():
                entered.set()
                await release.wait()
            frames.append(json.loads(raw))
            if frames[-1]["type"] == "state.snapshot":
                finished.set()

        async def close(self, code, reason):
            closed.append(code)
            finished.set()

    def remove():
        _delete_upstream(repo, key, "chat", 1)
        assert repo.database.projection_deletion_fenced(ACCOUNT)
        if change == "replayed":
            manager.projection.catch_up(ACCOUNT)
            assert not repo.database.projection_deletion_fenced(ACCOUNT)

    socket = Socket()
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=ACCOUNT,
                                        bridge_session_id=uuid4(), capabilities=["bridge.lifetime"])
    try:
        await manager.send_bridge(socket, "agent.state", manager.agent_state_payload(ACCOUNT))
        await asyncio.wait_for(entered.wait(), TEST_WAIT_SECONDS)
        if change == "search":
            from app.persistence.history import InboxSearch
            search = InboxSearch(manager.projection, ACCOUNT)
            try:
                result = search.page("initial", False, None, lambda: True)
                assert result["total"]
                await manager.send_bridge(socket, "inbox.result", result, correlation_id=uuid4())
            finally:
                search.close()
        elif change == "delta":
            await manager.send_bridge(socket, "state.delta", {
                "creator_account_id": ACCOUNT, "view_revision": 1, "committed_at": NOW.isoformat(),
                "changes": [{"type": "live_freshness.replace",
                             "live_freshness": manager.history.live_freshness(ACCOUNT)}],
            })
        else:
            await manager.send_snapshot(binding)
        if change == "append":
            _append(repo, key, 1, raw_message("new"))
            manager.projection.catch_up(ACCOUNT)
        else:
            remove()
        release.set()
        await asyncio.wait_for(finished.wait(), TEST_WAIT_SECONDS)
        # The connection stays, and brings a list from after the deletion in place of what waited.
        assert not closed and binding.connection_id in manager.bridges
        told = [frame for frame in frames if frame["type"] != "system.state"]
        assert [frame["type"] for frame in told] == ["agent.state", "state.snapshot"]
        listed = told[1]["payload"]
        assert listed["removals"] == binding.listed == repo.database.deletion_count(ACCOUNT)
        assert ("chat-1" in json.dumps(listed["conversations"])) is (change == "append")
    finally:
        release.set()
        await manager.disconnect_bridge(binding.connection_id)


@pytest.mark.asyncio
async def test_initial_list_and_projection_repair_share_one_snapshot(tmp_path):
    import asyncio
    from app.transport.manager import InMemoryTransportManager

    repo = _open(tmp_path)
    commit_seed(repo, messages=[raw_message("initial")])
    manager = InMemoryTransportManager(repo)
    manager.projection.catch_up(ACCOUNT)
    sending, release = asyncio.Event(), asyncio.Event()
    revisions = []

    class Socket:
        async def send_text(self, raw):
            revisions.append(json.loads(raw)["payload"]["view_revision"])
            if len(revisions) == 1:
                sending.set()
                await release.wait()

    # A page without the optional capabilities gets its frames directly.
    binding = await manager.bind_bridge(Socket(), principal_id="reader", creator_account_id=ACCOUNT,
                                        bridge_session_id=uuid4(), capabilities=["state.snapshot"])
    first = asyncio.create_task(manager.send_snapshot(binding, again=False))
    try:
        await asyncio.wait_for(sending.wait(), TEST_WAIT_SECONDS)
        # An account worker can also have read the initial list while this page was opening.
        await manager.send_snapshot(binding, again=False)
    finally:
        release.set()
        await first
    assert len(revisions) == 1
    await manager.send_snapshot(binding, again=False)
    assert len(revisions) == 1
    # An explicit request for the same list still gets an answer.
    await manager.send_snapshot(binding)
    assert revisions == [revisions[0], revisions[0]]


@pytest.mark.asyncio
async def test_overlapping_reads_of_a_paged_window_end_with_the_newer_one(tmp_path, monkeypatch):
    import asyncio
    from threading import Event
    from app.transport.manager import InMemoryTransportManager
    repo = _open(tmp_path)
    key = commit_seed(repo, messages=[raw_message("initial")])
    manager = InMemoryTransportManager(repo)
    manager.projection.catch_up(ACCOUNT)
    read, reads = manager.projection.window_snapshot, [(Event(), Event()), (Event(), Event())]
    pending, revisions = iter(reads), []

    def held(*args, **options):
        loaded, deliver = next(pending)
        payload = read(*args, **options)
        loaded.set()
        assert deliver.wait(5)
        return payload

    class Socket:
        async def send_text(self, raw):
            revisions.append(json.loads(raw)["payload"]["window"]["revision"])

    binding = await manager.bind_bridge(Socket(), principal_id="reader", creator_account_id=ACCOUNT,
                                        bridge_session_id=uuid4(), capabilities=[])
    binding.window = {"start": "01", "selected": None}
    monkeypatch.setattr(manager.projection, "window_snapshot", held)
    tasks = [asyncio.create_task(manager.send_snapshot(binding))]
    assert await asyncio.to_thread(reads[0][0].wait, 5)
    _append(repo, key, 1, raw_message("new"))
    manager.projection.catch_up(ACCOUNT)
    tasks.append(asyncio.create_task(manager.send_snapshot(binding)))
    assert await asyncio.to_thread(reads[1][0].wait, 5)
    for (_, deliver), task in zip(reads, tasks):
        deliver.set()
        await task
    assert len(revisions) == 2 and revisions[0] < revisions[1]


@pytest.mark.asyncio
async def test_a_list_goes_out_while_each_read_is_overtaken(tmp_path, monkeypatch):
    from app.transport.manager import InMemoryTransportManager
    repo = _open(tmp_path)
    commit_seed(repo, messages=[raw_message("initial")])
    manager = InMemoryTransportManager(repo)
    manager.projection.catch_up(ACCOUNT)
    database, snapshot, reads, sent = manager.canonical_database, manager.projection.window_snapshot, [], []
    database.track_deletion_fences(frozenset())

    class Socket:
        async def send_text(self, raw):
            sent.append(json.loads(raw)["payload"])

    def read(*args, **options):
        reads.append(database.deletion_count(ACCOUNT))
        payload = snapshot(*args, **options)
        database._count_deletion(ACCOUNT, frozenset({f"chat-{len(reads)}"}), closing=False)
        return payload

    monkeypatch.setattr(manager.projection, "window_snapshot", read)
    binding = await manager.bind_bridge(Socket(), principal_id="reader", creator_account_id=ACCOUNT,
                                        bridge_session_id=uuid4(), capabilities=["state.catchup_freshness"])
    for _ in range(3):
        await manager.send_snapshot(binding)
    assert reads == [0, 1, 2]
    # Each list tells the removals before its read, and the binding knows that the page is behind.
    assert [(frame["removals"], frame["removed"]) for frame in sent] == [
        (0, {}), (1, {"chat-1": 1}), (2, {"chat-1": 1, "chat-2": 2})]
    assert binding.listed == 2 < database.deletion_count(ACCOUNT)


@pytest.mark.asyncio
async def test_a_conversation_is_open_while_a_connected_browser_of_its_account_shows_it(tmp_path, monkeypatch):
    import app.main as main
    from app.transport.manager import InMemoryTransportManager
    repo = _open(tmp_path)
    commit_seed(repo, messages=[raw_message("initial")])
    manager = InMemoryTransportManager(repo)

    class Socket:
        async def send_text(self, raw):
            pass

    monkeypatch.setattr(main.bridge_store, "value", None)
    assert main._open_conversations(ACCOUNT) == ()
    monkeypatch.setattr(main.bridge_store, "value", manager)
    assert main._open_conversations(ACCOUNT) == ()
    first, second = [await manager.bind_bridge(Socket(), principal_id="reader", creator_account_id=ACCOUNT,
                                               bridge_session_id=uuid4(), capabilities=[]) for _ in range(2)]
    first.shown = "chat-1"
    assert main._open_conversations(ACCOUNT) == ("chat-1",)
    assert main._open_conversations("another-account") == ()
    second.shown = "chat-2"
    assert main._open_conversations(ACCOUNT) == ("chat-1", "chat-2")
    first.shown = None
    assert main._open_conversations(ACCOUNT) == ("chat-2",)
    await manager.disconnect_bridge(second.connection_id)
    assert main._open_conversations(ACCOUNT) == ()


def test_inbox_search_combines_changed_keys_and_unread(tmp_path, monkeypatch):
    from app.persistence.history import InboxSearch
    repo = _open(tmp_path)
    chats = [chat(f"chat-{i}") for i in range(1, 202)]
    key = commit_seed(repo, chats=chats)
    owner = repo.projection
    owner.catch_up(ACCOUNT)
    with owner.database.transaction() as db:
        db.execute("""UPDATE conversation_summaries SET document_json=json_set(document_json,'$.unread_count',1)
                   WHERE conversation_id='chat-201'""")
    search = InboxSearch(owner, ACCOUNT)
    try:
        def read(query, unread=False):
            return search.page(query, unread, None, lambda: True)
        assert read("a", True)["total"] == 1
        assert read("a", True)["items"][0]["conversation_id"] == "chat-201"
        assert not read("needle")["total"]
        for n in (1, 2):
            _append(repo, key, n, dict(raw_message(str(n), f"chat-{n}"), text="needle"))
            owner.catch_up(ACCOUNT)
        original = json.loads
        visits = []
        def count(*args, **kwargs):
            item = original(*args, **kwargs)
            if isinstance(item, dict) and "conversation_id" in item:
                visits.append(1)
            return item
        monkeypatch.setattr(json, "loads", count)
        statements = []
        def observe(sql):
            if sql.startswith(("SELECT", "DELETE")) and ("matches" in sql or "conversation_summaries" in sql):
                statements.append(sql.split()[0])
        search.db.set_trace_callback(observe)
        assert read("needle")["total"] == 2
        assert len(visits) <= 6
        # Each page looks for matches that fell due before it reads its rows.
        assert statements == ["DELETE", "SELECT", "SELECT", "SELECT"]
        statements.clear()
        assert len(read("needle")["items"]) == 2
        assert statements == ["SELECT", "SELECT"]
    finally:
        search.close()


def test_inbox_search_moving_anchor_does_not_repeat_page(tmp_path):
    from app.persistence.history import InboxSearch
    repo = _open(tmp_path)
    key = commit_seed(repo, chats=[chat(f"chat-{i}") for i in range(1, 202)])
    owner = repo.projection
    owner.catch_up(ACCOUNT)
    search = InboxSearch(owner, ACCOUNT)
    try:
        def page(after=None):
            return [item["conversation_id"] for item in search.page("chat-", False, after, lambda: True)["items"]]
        first = page()
        _append(repo, key, 1, dict(raw_message("1", first[-1]), sent_at="2026-07-21T00:00:00Z"))
        owner.catch_up(ACCOUNT)
        second = page(first[-1])
        assert len(second) == 50 and not set(first).intersection(second)
    finally:
        search.close()

@pytest.mark.asyncio
async def test_search_wakes_on_index_and_capacity_without_checkpoint(tmp_path):
    import asyncio
    from app.persistence.history import InboxSearch, ProjectionReplayPending
    from app.transport.manager import InMemoryTransportManager
    repo, _ = _legacy(tmp_path)
    commit_seed(repo, chats=[chat(str(n)) for n in range(110)])
    repo.projection.catch_up(ACCOUNT)
    fresh = _open(tmp_path)
    manager = InMemoryTransportManager(fresh)
    sessions = [InboxSearch(fresh.projection, ACCOUNT) for _ in range(9)]
    wake = asyncio.Event()
    loop = asyncio.get_running_loop()
    def read(n):
        sessions[n].wake = lambda: loop.call_soon_threadsafe(wake.set)
        return sessions[n].page("fan-", False, None, lambda: True)["total"]
    try:
        with pytest.raises(ProjectionReplayPending):
            read(0)
        await manager._run_projection_worker(ACCOUNT)
        await asyncio.wait_for(wake.wait(), TEST_WAIT_SECONDS)
        assert all(read(n) == 110 for n in range(8))
        wake.clear()
        with pytest.raises(ProjectionReplayPending):
            read(8)
        sessions[1].close()
        await asyncio.wait_for(wake.wait(), TEST_WAIT_SECONDS)
        assert read(8) == 110
    finally:
        for search in sessions:
            search.close()

@pytest.mark.parametrize("event", ["insert", "update", "delete"])
def test_window_coverage_counts_track_member_writes_and_rollback(tmp_path, event):
    repo = _open(tmp_path)
    with repo.database.transaction() as db:
        db.execute("""INSERT INTO coverage_generations VALUES (?,?,?,?,'discovering',NULL,NULL,NULL)""",
                   (ACCOUNT, "first", "consent", NOW.isoformat()))
        db.execute("INSERT INTO account_coverage_heads VALUES (?,?,NULL,1,?)", (ACCOUNT, "first", NOW.isoformat()))
        db.execute("INSERT INTO coverage_members VALUES (?,?,?,NULL,NULL,NULL,NULL)", (ACCOUNT, "first", "a"))
    def counts(db):
        return tuple(db.execute("SELECT total,complete FROM inbox_coverage_counts WHERE creator_account_id=?",
                                (ACCOUNT,)).fetchone())
    with repo.database.transaction() as db:
        assert counts(db) == (1, 0)
        db.execute("SAVEPOINT edit")
        if event == "insert":
            db.execute("INSERT INTO coverage_members VALUES (?,?,?,?,NULL,?,NULL)", (ACCOUNT, "first", "b", "x", "y"))
            assert counts(db) == (2, 1)
        elif event == "update":
            db.execute("UPDATE coverage_members SET history_started_at='x',head_reconciled_through='y'")
            assert counts(db) == (1, 1)
        else:
            db.execute("DELETE FROM coverage_members")
            assert counts(db) == (0, 0)
        db.execute("ROLLBACK TO edit")
        assert counts(db) == (1, 0)
    with repo.database.read() as db:
        assert counts(db) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("capabilities", [["bridge.lifetime", "inbox.window"], ["state.snapshot"]])
async def test_window_activation_coalesces_and_never_materializes_full_list(tmp_path, monkeypatch, capabilities):
    import asyncio
    from app.transport.manager import InMemoryTransportManager
    repo = _open(tmp_path)
    key = commit_seed(repo, chats=[chat(f"chat-{i}") for i in range(1, 152)])
    manager = InMemoryTransportManager(repo)
    sent = asyncio.Queue()

    class Socket:
        async def send_text(self, raw):
            await sent.put(json.loads(raw))

    binding = await manager.bind_bridge(Socket(), principal_id="reader", creator_account_id=ACCOUNT,
                                        bridge_session_id=uuid4(), capabilities=capabilities)
    binding.marker = "boot.scope"
    assert not hasattr(manager.projection, "snapshot")
    try:
        for i in range(100):
            task = manager.schedule_projection(ACCOUNT)
        await task
        async def replacement():
            frame = await asyncio.wait_for(sent.get(), TEST_WAIT_SECONDS)
            assert frame["type"] == "state.snapshot"
            payload = frame["payload"]
            assert len(payload["conversations"]) == 50
            assert (await asyncio.wait_for(sent.get(), TEST_WAIT_SECONDS))["type"] == "system.state"
            assert sent.empty()
            return payload
        first = await replacement()
        assert first["window"]["total"] == 151
        binding.window = dict(start=first["window"]["next"], selected="chat-1")
        _append(repo, key, 1, raw_message("new", "chat-2"))
        await manager.schedule_projection(ACCOUNT)
        second = await replacement()
        assert second["window"]["rank"] == second["window"]["start"] == first["window"]["next"]
        assert second["window"]["selected"]["conversation_id"] == "chat-1"
        assert second["window"]["previous"] == "00"
        _delete_upstream(repo, key, "chat", 2)
        await manager.schedule_projection(ACCOUNT)
        third = await replacement()
        assert third["window"]["selected"] is None
        assert third["window"]["total"] == 150
    finally:
        await manager.disconnect_bridge(binding.connection_id)

def test_window_place_outlives_its_first_chat(tmp_path):
    repo = _open(tmp_path)
    owner = _index_seed(repo, 160)
    place = owner.window_snapshot(ACCOUNT)["window"]["next"]
    second = owner.window_snapshot(ACCOUNT, start=place)
    assert second["window"]["start"] == second["window"]["rank"] == place
    rows = second["conversations"]
    with repo.projection_database.transaction() as db:
        db.execute("""UPDATE conversation_summaries SET document_json=json_set(document_json,'$.last_message_at',
            '2026-04-01T00:00:00Z') WHERE conversation_id=?""", (rows[0]["conversation_id"],))
    moved = owner.window_snapshot(ACCOUNT, start=place)
    assert moved["conversations"][:49] == rows[1:]
    assert moved["window"]["start"] == place and moved["window"]["previous"] == "00"
    assert owner.window_snapshot(ACCOUNT)["conversations"][0]["conversation_id"] == rows[0]["conversation_id"]
    with repo.projection_database.transaction() as db:
        for item in rows[1:4]:
            db.execute("DELETE FROM conversation_summaries WHERE conversation_id=?", (item["conversation_id"],))
    cold = _open(tmp_path).projection.window_snapshot(ACCOUNT, start=place)
    assert cold["conversations"][:46] == rows[4:]
    assert cold["window"]["start"] == place and cold["window"]["rank"] > place


def test_previous_place_ends_at_the_live_page_or_moves_one_page(tmp_path):
    owner = _index_seed(_open(tmp_path), 300)
    with owner.database.read() as db:
        ranks = [row[0].hex() for row in db.execute(
            "SELECT rank FROM inbox_order WHERE account=? AND slot=0 ORDER BY rank", (ACCOUNT,))]

    def window(start):
        return owner.window_snapshot(ACCOUNT, start=start)["window"]

    live = owner.window_snapshot(ACCOUNT)
    assert (live["window"]["start"], live["window"]["rank"], live["window"]["previous"]) == ("00", ranks[0], None)
    assert live["window"]["next"] == ranks[50]
    # Rows that arrive above page two leave fewer than two pages there.
    for extra in (0, 1, 49):
        assert window(ranks[50 + extra])["previous"] == "00"
    for index in (100, 230):
        assert window(ranks[index])["previous"] == ranks[index - 50]
    assert window(ranks[299])["next"] is None


def test_deep_message_seek_has_bounded_sql_work(tmp_path):
    repo = _open(tmp_path)
    commit_seed(repo, messages=[raw_message("a")])
    repo.projection.catch_up(ACCOUNT)
    counts = []
    with repo.projection_database.transaction() as db:
        account, slot, cid = db.execute(
            "SELECT creator_account_id,projection_slot,conversation_id FROM projection_messages LIMIT 1").fetchone()
        for start, end in ((1, 1000), (1001, 100000)):
            db.execute("""WITH RECURSIVE seq(i) AS (SELECT ? UNION ALL SELECT i+1 FROM seq WHERE i<?)
                INSERT INTO projection_messages(creator_account_id,projection_slot,conversation_id,message_id,text,sent_at,direction,sentiment)
                SELECT ?,?,?,printf('%07d',i),'','2026-03-01T00:00:00Z','inbound','unknown' FROM seq""",
                (start, end, account, slot, cid))
            calls = []
            db.set_progress_handler(lambda: calls.append(1) or 0, 100)
            try:
                rows, more, _ = repo.projection._message_rows_in(db, ("g", 1, 1, "t", "current", slot),
                    account, cid, ("2026-03-01T00:00:00Z", "0000100"), 50, None, None,
                    _due_time({"kept_days": 30, "swept_at": None}))
            finally:
                db.set_progress_handler(None, 0)
            counts.append(len(calls) * 100)
            assert more and [row["message_id"] for row in rows] == [f"{i:07d}" for i in range(50, 100)]
    print("deep page instructions", counts)
    assert max(counts) < 2000, counts

def test_window_delivery_shares_handles_without_sharing_snapshots(tmp_path, replay_seed, monkeypatch):
    _copy_stores(replay_seed[0], tmp_path)
    repo = _open(tmp_path)
    opened = []

    def observe(database):
        connect = database.connect

        def counted(*args, **kwargs):
            opened.append(database.store_name)
            return connect(*args, **kwargs)

        monkeypatch.setattr(database, "connect", counted)

    observe(repo.database)
    observe(repo.projection.database)
    with connections_kept():
        assert repo.projection.window_snapshot(ACCOUNT)["conversations"]
    assert sorted(opened) == ["canonical", "projections"]

def test_capture_proof_leaves_window_files_admissible(tmp_path):
    from pathlib import Path

    repo = _open(tmp_path)
    commit_seed(repo, chats=[chat("chat-1")])
    repo.projection.catch_up(ACCOUNT)
    source = Path("tools/e2e-capture/lib/sqlite-proof.mjs").read_text(encoding="utf-8")
    scripts = {name: source.split(f"const {name} = String.raw`", 1)[1].split("`;", 1)[0]
               for name in ("OPEN_STORE_SCRIPT", "PROOF_SCRIPT")}
    script = scripts["PROOF_SCRIPT"].replace("${OPEN_STORE_SCRIPT}", scripts["OPEN_STORE_SCRIPT"])
    # The app can close its last projection handle while the proof opens the first store.
    interleave = """
import sys
from app.persistence import database
original = database.open_encrypted_sqlite
def observe(path, *args, **options):
    if path == sys.argv[1]:
        database.ProjectionsSQLite(sys.argv[2], key_scope=database.PROJECTION_KEY_SCOPE).connect(require_wal=True).close()
    return original(path, *args, **options)
database.open_encrypted_sqlite = observe
"""
    proof = subprocess.run([sys.executable, "-B", "-c", interleave + script,
                            str(repo.database.path), str(repo.projection.database.path)],
                           check=True, capture_output=True, env=dict(os.environ, ENVIRONMENT="test"))
    assert json.loads(proof.stdout)["indexedChatCount"] == 1
    assert repo.projection.window_snapshot(ACCOUNT)["window"]["total"] == 1
