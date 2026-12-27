"""Ordinary delivery and deliberate imports on either side of a creator deletion."""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.analytics.canonical_source import _LIVE_EVIDENCE
from app.analytics.query_canonical import LIVE_MESSAGE, _removed_rows
from app.persistence.factory import create_canonical_repositories
from app.persistence.history import InvariantViolation
from app.persistence.retention import CreatorVaultRetention
from tests import test_history_v2 as frames

pytestmark = [pytest.mark.ci_tier("integration")]
ACCOUNT = frames.ACCOUNT_ID
CHAT = "chat-1"
FAN = "fan-chat-1"
CUT = datetime(2026, 7, 19, 11, 0, 0, 500000, timezone.utc)
AFTER = "2026-07-19T11:00:00.501Z"
BEFORE = "2026-07-19T11:00:00Z"


@pytest.fixture
def history(tmp_path):
    return create_canonical_repositories("sqlite", canonical_path=tmp_path / "store.db").history


def remove(history, kind, when=CUT):
    retention = CreatorVaultRetention(history.database, clock=lambda: when)
    if kind == "account":
        return retention.delete_all(ACCOUNT)
    if kind == "conversation":
        return retention.delete_conversation(ACCOUNT, CHAT)
    return retention.delete_participant(ACCOUNT, FAN)


def send(history, key, seq, message, origin="passive"):
    event = frames.delta(seq, {"type": "message.upsert", "message": message}, origin=origin)
    assert history.commit_delta(key, event).status == "accepted"
    assert history.commit_delta(key, event).status == "duplicate"


def check(history, expected):
    with history.database.read() as db:
        assert sorted(row[0] for row in db.execute("SELECT message_id FROM account_messages")) == expected
        for predicate in (_LIVE_EVIDENCE, LIVE_MESSAGE):
            rows = db.execute("""SELECT message_id FROM account_messages m JOIN account_chats c
                USING(creator_account_id,chat_id) WHERE 1 """ + predicate)
            assert sorted(row[0] for row in rows) == expected


@pytest.mark.parametrize("kind", ["account", "conversation", "participant"])
@pytest.mark.parametrize("via_snapshot", [False, True])
@pytest.mark.parametrize("with_chat", [False, True])
def test_delivery_after_deletion(history, kind, via_snapshot, with_chat):
    key, _ = frames.commit_base_snapshot(history)
    remove(history, kind)
    old = frames.raw_message("message-1")
    messages = [old, frames.raw_message("whole", sent_at=BEFORE),
                frames.raw_message("equal", sent_at="2026-07-19T11:00:00.500Z"),
                frames.raw_message("new", sent_at=AFTER)]
    chat = dict(frames.chat(), updated_at=AFTER) if with_chat else frames.chat()
    if via_snapshot:
        frames.commit_base_snapshot(history, stream_id=uuid4(), chats=[chat], messages=messages)
    else:
        assert history.commit_delta(key, frames.delta(1, {"type": "chat.upsert", "chat": chat})).status == "accepted"
        for seq, message in enumerate(messages, 2):
            send(history, key, seq, message, "signer" if seq % 2 else "passive")
        with history.database.read() as db:
            events = [json.loads(r[0]) for r in db.execute("SELECT event_json FROM raw_ingest_events ORDER BY source_seq")]
            assert events[1:4] == [{"redacted_by_deletion_barrier": True}] * 3
            assert events[4]["change"]["message"]["message_id"] == "new"
            assert db.execute("SELECT count(*) FROM raw_event_references WHERE scope_key='new'").fetchone()[0] == 1
    check(history, ["new"])
    with history.database.read() as db:
        assert tuple(db.execute("SELECT platform_user_id,display_name FROM account_chats").fetchone()) == (
            FAN, CHAT if with_chat else None)
        assert list(_removed_rows(db, ACCOUNT, BEFORE, AFTER, 10))
    frames.commit_base_snapshot(history, stream_id=uuid4(), messages=messages)
    check(history, ["new"])
    with history.database.read() as db:
        assert db.execute("SELECT display_name FROM account_chats").fetchone()[0] == CHAT


def test_unexpected_ignored_message_rolls_back_checkpoint(history):
    key, _ = frames.commit_base_snapshot(history)
    with history.database.transaction() as db:
        db.execute("CREATE TRIGGER refused BEFORE INSERT ON account_messages BEGIN SELECT RAISE(IGNORE); END")
    with pytest.raises(InvariantViolation, match="not stored"):
        send(history, key, 1, frames.raw_message("lost"))
    assert history.checkpoint(key) == 0


def test_clock_rollback_never_reopens_a_removed_interval(history):
    future = frames.raw_message("future", sent_at=AFTER)
    key, _ = frames.commit_base_snapshot(history, messages=[future])
    remove(history, "account")
    remove(history, "account", CUT - timedelta(hours=3))
    send(history, key, 1, future)
    send(history, key, 2, frames.raw_message("later", sent_at="2026-07-19T11:00:00.502Z"))
    check(history, ["later"])


def test_delete_all_fences_a_page_already_read_and_last_reader_clears_the_log(tmp_path, monkeypatch):
    from pathlib import Path
    from app.persistence.backup import _pinned_read_snapshot
    from app.persistence.history import ProjectionReplayPending
    from tests.kept_connections import connections_kept

    monkeypatch.setattr("app.persistence.history.utc_now", lambda: CUT)
    repo = create_canonical_repositories("sqlite", canonical_path=tmp_path / "store.db")
    store = repo.database
    with connections_kept():
        key, _ = frames.commit_base_snapshot(repo.history)
        repo.projection.catch_up(ACCOUNT)
        store.track_deletion_fences(frozenset())
        safe = repo.projection.page_retry_check(ACCOUNT)
        log = Path(str(store.path) + "-wal")
        page = dict(limit=10, cursor=lambda: (None, None, None))

        def erase(items, more, generation):
            assert [item["message_id"] for item in items] == ["message-1"]
            remove(repo.history, "account")

        with _pinned_read_snapshot(store) as pinned:
            count = "SELECT count(*) FROM account_messages"
            assert pinned.connection.execute(count).fetchone()[0] == 1
            with pytest.raises(ProjectionReplayPending):
                repo.projection.message_page(ACCOUNT, CHAT, **page, prepare=erase)
            assert store.projection_deletion_fenced(ACCOUNT)
            assert not safe()
            with store.read() as fresh:
                assert fresh.execute(count).fetchone()[0] == 0
            assert pinned.connection.execute(count).fetchone()[0] == 1
            assert log.stat().st_size > 0
        assert log.stat().st_size == 0
        send(repo.history, key, 1, frames.raw_message("new", sent_at=AFTER))
        repo.projection.catch_up(ACCOUNT)
        assert not safe()
        items, *_ = repo.projection.message_page(ACCOUNT, CHAT, **page)
        assert [item["message_id"] for item in items] == ["new"]


def test_rebuild_after_return_and_single_message_removal(tmp_path):
    from tests.message_analysis_fixture import World, check_equal

    world = World(tmp_path)
    account, = world.accounts
    chat = world.add_chat(account)
    old = world.add_message(account, chat, world.now)
    world.follow()
    world.retention.delete_conversation(account.name, chat)
    world.now += timedelta(seconds=1)
    world.add_message(account, chat, world.now - timedelta(seconds=1), message_id=old)
    new = world.add_message(account, chat, world.now)
    world.follow()
    check_equal(world)
    with world.messages.read() as db:
        assert [row[0] for row in db.execute("SELECT message_id FROM account_messages")] == [new]
        location = db.execute("SELECT rowid FROM account_messages").fetchone()[0]
    with world.rows.read() as db:
        assert db.execute("SELECT count(*) FROM message_analysis").fetchone()[0] == 1
    # Keep one message after the removal so the rebuild also compares the remaining counts.
    world.add_message(account, chat, world.now)
    world.retention.delete_message(account.name, new)
    with world.messages.read() as db:
        assert db.execute("""SELECT 1 FROM canonical_change_record WHERE scope='conversation'
            AND scope_key=? AND locator=? AND inserted=0""", (chat, location)).fetchone()
    world.follow()
    check_equal(world)
    with world.rows.read() as db:
        assert db.execute("SELECT count(*) FROM message_analysis").fetchone()[0] == 1


def test_restoring_backups_on_either_side_of_two_deletions(history, tmp_path):
    from app.persistence.backup import backup_canonical_database
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers

    store = history.database
    key, _ = frames.commit_base_snapshot(history)
    before, between, after = [tmp_path / f"{label}.db" for label in ("before", "between", "after")]
    backup_canonical_database(store, before)
    remove(history, "account")
    send(history, key, 1, frames.raw_message("middle", sent_at=AFTER))
    backup_canonical_database(store, between)
    remove(history, "account", CUT - timedelta(hours=2))
    send(history, key, 2, frames.raw_message("new", sent_at="2026-07-19T11:00:01Z"))
    backup_canonical_database(store, after)
    for backup in [before, between, after]:
        restore_canonical_with_deletion_barriers(backup, store.path)
        check(history, ["new"] if backup == after else [])
        assert CreatorVaultRetention(store).barriers(ACCOUNT)[0]["deleted_at"] == "2026-07-19T11:00:00.501000+00:00"
        frames.commit_base_snapshot(history, stream_id=uuid4(), messages=[frames.raw_message("middle", sent_at=AFTER)])
        check(history, ["new"] if backup == after else [])


@pytest.mark.parametrize("removed", ["account", "expiry"])
def test_inventory_does_not_claim_a_removed_history_start(history, monkeypatch, removed):
    monkeypatch.setattr("app.persistence.history.utc_now", lambda: CUT)
    key, _ = frames.commit_base_snapshot(history)
    frames.authorize_history(history)
    if removed == "account":
        remove(history, removed)
    generation = str(uuid4())
    earliest = BEFORE if removed == "account" else "2026-01-01T00:00:00Z"
    for seq, evidence in enumerate([
        dict(type="generation.started", as_of=AFTER, authorization_revision="consent-1"),
        dict(type="inventory.member", conversation_id=CHAT),
        dict(type="inventory.ended", observed_at=AFTER),
        dict(type="conversation.history_started", conversation_id=CHAT, observed_at=AFTER,
             earliest_observed_at=earliest),
        dict(type="conversation.head_reconciled", conversation_id=CHAT, reconciled_through=AFTER),
        dict(type="generation.closed", closed_at=AFTER),
    ], 1):
        assert history.commit_delta(key, frames.delta(seq, dict(type="coverage.observed",
            evidence=dict(evidence, generation_id=generation)))).status == "accepted"
    send(history, key, 7, frames.raw_message("new", sent_at=AFTER))
    result = history.conversation_coverage(ACCOUNT, CHAT)
    assert (result["status"], result["boundary"]) == ("partial", None)


def test_installed_guards_match_the_indexed_rule(history):
    from app.persistence.deletion_scope import covered, insert_guard, sent_before_deletion

    assert sent_before_deletion(None, CUT.isoformat())
    assert sent_before_deletion("2026-07-19T13:00:00.500000+02:00", CUT.isoformat())
    assert not sent_before_deletion("2026-07-19T13:00:00.500001+02:00", CUT.isoformat())
    with history.database.read() as db:
        triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
        for staged in (False, True):
            for message in (False, True):
                kind = ("snapshot_" if staged else "") + ("message" if message else "chat")
                sql = triggers[f"deletion_barrier_guard_{kind}_insert"]
                assert sql.split("WHEN ", 1)[1].split("\nBEGIN")[0] == insert_guard(message=message, staged=staged)
        assert covered("OLD", message=True, whole_chat=True) in triggers["canonical_change_account_messages_delete"]
        plan = [r[3] for r in db.execute(f"EXPLAIN QUERY PLAN SELECT {covered('m', message=True)} FROM account_messages m")]
        assert sum("SEARCH b USING" in step for step in plan) == 4
        assert sum("SEARCH p USING" in step for step in plan) == 1
        assert not any(step.startswith(("SCAN b", "SCAN p")) for step in plan)


def test_every_deletion_authority_reader_is_reviewed(history):
    """Review new uses for the distinction between permanent identity and a time limit."""
    import ast
    from pathlib import Path
    import re

    pattern = re.compile(r"\b(deletion_barriers|participant_deletion_chat_scopes)\b")
    with history.database.read() as db:
        installed = {name for name, sql in db.execute(
            "SELECT name,sql FROM sqlite_master WHERE type IN ('trigger','view')") if pattern.search(sql)}
    assert installed == set("""
        analytics_change_barriers_delete
        analytics_change_barriers_insert
        analytics_change_barriers_participant_insert
        analytics_change_barriers_update
        analytics_change_deletion_barriers_check
        analytics_change_deletion_barriers_move
        analytics_change_deletion_barriers_note
        analytics_change_participant_scopes_delete
        analytics_change_participant_scopes_insert
        analytics_change_participant_scopes_update
        analytics_source_token_deletion_barriers_delete
        analytics_source_token_deletion_barriers_insert
        analytics_source_token_deletion_barriers_update
        analytics_source_token_participant_deletion_chat_scopes_delete
        analytics_source_token_participant_deletion_chat_scopes_insert
        analytics_source_token_participant_deletion_chat_scopes_update
        canonical_change_account_messages_delete
        canonical_change_account_messages_insert
        canonical_change_account_messages_update
        canonical_change_deletion_barriers_delete
        canonical_change_deletion_barriers_insert
        canonical_change_deletion_barriers_update
        canonical_change_entity_tombstones_delete
        canonical_change_entity_tombstones_insert
        canonical_change_entity_tombstones_update
        canonical_change_participant_deletion_chat_scopes_delete
        canonical_change_participant_deletion_chat_scopes_insert
        canonical_change_participant_deletion_chat_scopes_update
        deletion_barrier_advances_canonical_revision_insert
        deletion_barrier_advances_canonical_revision_update
        deletion_barrier_capture_participant_chats_insert
        deletion_barrier_capture_participant_chats_update
        deletion_barrier_guard_chat_insert
        deletion_barrier_guard_message_insert
        deletion_barrier_guard_snapshot_chat_insert
        deletion_barrier_guard_snapshot_message_insert
        deletion_barrier_redact_raw_ingest_insert
        deletion_barrier_redact_raw_ingest_update
        deletion_barrier_scrub_insert
        deletion_barrier_scrub_update
        derived_deletion_work_insert
        derived_deletion_work_update
        knowledge_barrier_insert
        knowledge_barrier_update
        knowledge_participant_scope
        knowledge_result_barrier_insert
        knowledge_result_barrier_update
        knowledge_result_barrier_wide_insert
        knowledge_result_barrier_wide_update
        knowledge_result_participant
        managed_account_deletion_operation_insert
        managed_account_deletion_operation_update
        participant_deletion_chat_scope_scrub
    """.split())
    functions = {}
    root = Path(__file__).parents[1] / "app"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if not pattern.search(text):
            continue
        tree = ast.parse(text)
        spans = [(n.lineno, n.end_lineno, n.name) for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for line, value in enumerate(text.splitlines(), 1):
            if pattern.search(value):
                owner = max((s for s in spans if s[0] <= line <= s[1]), default=(0, 0, "<module>"))[2]
                functions.setdefault(path.relative_to(root).as_posix(), set()).add(owner)
    assert functions == {
        "analytics/graph_analysis_inputs.py": {"point_changes"},
        "analytics/message_analysis/follow.py": {"_chats"},
        "analytics/query_canonical.py": {"_removed_rows"},
        "analytics/source_tokens.py": {"_publication_state", "check_published_cut"},
        "persistence/archive_export.py": {"build"},
        "persistence/database.py": {"<module>", "track_deletion_fences"},
        "persistence/deletion_operations.py": {"deletion_evidence", "message_barriers", "target"},
        "persistence/deletion_scope.py": {"covered"},
        "persistence/history.py": {"basis"},
        "persistence/retention.py": {"_expire_messages", "barriers", "_record_barrier"},
        "persistence/retention_restore.py": {"_read_authority", "_merge_authority"},
    }


@pytest.mark.parametrize("state,expected", [
    ("paused", True), ("paused_after_start", True), ("not_applied", True),
    ("renewed", False), ("revoked", False), ("unknown", False),
])
def test_snapshot_recovers_messages_independently_of_history_authority(history, state, expected):
    key, _ = frames.commit_base_snapshot(history)
    frames.authorize_history(history)
    generation = str(uuid4())
    start = dict(type="generation.started", generation_id=generation, as_of=AFTER, authorization_revision="consent-1")
    member = dict(type="inventory.member", generation_id=generation, conversation_id=CHAT)
    if state == "paused_after_start":
        assert history.commit_delta(key, frames.delta(1, dict(type="coverage.observed", evidence=start))).status == "accepted"
    with history.database.transaction() as db:
        if state.startswith("paused"):
            db.execute("UPDATE history_settings SET desired_state='paused',effective_state='paused'")
        if state == "not_applied":
            db.execute("UPDATE history_settings SET effective_state='not_applied',effective_config_revision=NULL")
        if state == "revoked":
            db.execute("UPDATE history_settings SET desired_state='revoked',consent_revision=NULL")
        if state == "renewed":
            db.execute("UPDATE history_settings SET consent_revision='consent-2'")
    evidence = [member] if state in ("unknown", "paused_after_start") else [start, member]
    sid, stream = uuid4(), uuid4()
    key = frames.StreamKey(ACCOUNT, frames.INSTALLATION_ID, stream)
    assert history.begin_snapshot(key, frames.begin(
        sid, stream_id=stream, chats=0, coverage=len(evidence))).status == "accepted"
    for index, (kind, records) in enumerate([
        ("message", [dict(tombstone=False, message=frames.raw_message("new", sent_at=AFTER))]),
        ("coverage_evidence", evidence),
    ]):
        assert history.add_snapshot_chunk(key, frames.chunk(sid, index, kind, records, stream_id=stream)).status == "accepted"
    assert history.commit_snapshot(key, frames.commit(sid, 2, stream_id=stream)).status == "accepted"
    check(history, ["message-1", "new"])
    with history.database.read() as db:
        assert bool(db.execute("SELECT 1 FROM coverage_members").fetchone()) is expected
