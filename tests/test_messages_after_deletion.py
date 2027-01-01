"""Ordinary delivery and deliberate imports on either side of a creator deletion."""
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from app.analytics.canonical_source import _LIVE_EVIDENCE
from app.analytics.query_canonical import LIVE_MESSAGE, removed_chats
from app.persistence.deletion_scope import retention_utc_us, was_deleted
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
            FAN if with_chat else None, CHAT if with_chat else None)
        assert list(db.execute(removed_chats(db), dict(
            account=ACCOUNT, low=retention_utc_us(BEFORE), high=retention_utc_us(AFTER))))
    frames.commit_base_snapshot(history, stream_id=uuid4(), messages=messages)
    check(history, ["new"])
    with history.database.read() as db:
        assert db.execute("SELECT display_name FROM account_chats").fetchone()[0] == CHAT


def test_a_person_deleted_before_their_chat_was_stored_stays_deleted(history):
    """OnlyFans gives a chat the ID of its person. The app knows nothing else about a chat it never stored."""
    other = frames.raw_message("other", "chat-2")
    key, _ = frames.commit_base_snapshot(history, chats=[frames.chat("chat-2")], messages=[other])
    CreatorVaultRetention(history.database, clock=lambda: CUT).delete_participant(ACCOUNT, CHAT)
    chat = dict(frames.chat(), platform_user_id=CHAT, updated_at=BEFORE)
    messages = [dict(frames.raw_message("received", sent_at=BEFORE), sender_platform_user_id=CHAT), outbound("sent")]
    for seq, sent in enumerate((chat, unidentified()), 1):
        assert history.commit_delta(key, frames.delta(seq, dict(type="chat.upsert", chat=sent))).status == "accepted"
    for seq, message in enumerate(messages, 3):
        send(history, key, seq, message)
    with history.database.read() as db:
        # A check names only the chat and its last message.
        assert was_deleted(db, ACCOUNT, CHAT, at=BEFORE, message="sent")
        assert [row[0] for row in db.execute("SELECT chat_id FROM account_chats")] == ["chat-2"]
    check(history, ["other"])
    send(history, key, 5, outbound("new", AFTER))
    check(history, ["new", "other"])


@pytest.mark.parametrize("owner", ["profile", "inbound"])
@pytest.mark.parametrize("staged", [False, True])
def test_participant_id_does_not_override_another_owner(history, owner, staged):
    from tests.test_creator_vault_retention import _stage_snapshot

    chat = frames.chat() if owner == "profile" else unidentified()
    existing = outbound("kept") if owner == "profile" else frames.raw_message("kept")
    key, commit = _stage_snapshot(history, uuid4(), [chat], [existing])
    if not staged:
        assert history.commit_snapshot(key, commit).status == "accepted"
    CreatorVaultRetention(history.database, clock=lambda: CUT).delete_participant(ACCOUNT, CHAT)
    if staged:
        assert history.commit_snapshot(key, commit).status == "accepted"
    event = frames.delta(1, dict(type="message.upsert", message=frames.raw_message("older")),
                         stream_id=key.agent_stream_id)
    assert history.commit_delta(key, event).status == "accepted"
    check(history, ["kept", "older"])
    with history.database.read() as db:
        assert not was_deleted(db, ACCOUNT, CHAT, at=BEFORE)


def test_participant_id_covers_outgoing_only_chat_on_clock_rollback(history):
    message = outbound("sent", AFTER)
    key, _ = frames.commit_base_snapshot(history, chats=[unidentified()], messages=[message])
    CreatorVaultRetention(history.database, clock=lambda: CUT).delete_participant(ACCOUNT, CHAT)
    send(history, key, 1, message)
    check(history, [])


def test_unseen_participant_placeholder_stays_out_of_snapshot(history):
    CreatorVaultRetention(history.database, clock=lambda: CUT).delete_participant(ACCOUNT, CHAT)
    key = frames.StreamKey(ACCOUNT, frames.INSTALLATION_ID, frames.STREAM_ID)
    sid = uuid4()
    chunk = frames.chunk(sid, 0, "chat", [dict(tombstone=False, chat=unidentified())])
    assert history.begin_snapshot(key, frames.begin(sid, chunks=1, messages=0), agent_baseline=True).status == "accepted"
    assert history.add_snapshot_chunk(key, chunk, agent_baseline=True).status == "accepted"
    with history.database.read() as db:
        assert not db.execute("SELECT 1 FROM snapshot_chat_records").fetchone()
    assert history.commit_snapshot(key, frames.commit(sid, 1), agent_baseline=True).status == "accepted"
    with history.database.read() as db:
        assert not db.execute("SELECT 1 FROM account_chats").fetchone()
    send(history, key, 1, dict(frames.raw_message("new", sent_at=AFTER), sender_platform_user_id=CHAT))
    check(history, ["new"])
    with history.database.read() as db:
        assert tuple(db.execute("SELECT chat_id,platform_user_id,display_name FROM account_chats").fetchone()) == (
            CHAT, None, None)


def test_unseen_participant_outgoing_receipt_is_redacted(history):
    key, _ = frames.commit_base_snapshot(history, chats=[frames.chat("other")],
                                         messages=[frames.raw_message("kept", "other")])
    CreatorVaultRetention(history.database, clock=lambda: CUT).delete_participant(ACCOUNT, CHAT)
    send(history, key, 1, outbound("old"))
    check(history, ["kept"])
    with history.database.read() as db:
        assert json.loads(db.execute("SELECT event_json FROM raw_ingest_events").fetchone()[0]) == {
            "redacted_by_deletion_barrier": True}
        assert not db.execute("SELECT 1 FROM raw_event_references").fetchone()


EARLIER, LATER = ({"createdAt": at} for at in (BEFORE, AFTER))
# The last message in a chat's list entry.
LAST_MESSAGES = {"1": None, "2": "not an object", "3": {"createdAt": "not a time"}, "4": EARLIER, "5": LATER}


@pytest.fixture(scope="module", params=["signer", "passive"])
def extension(request):
    """The extension's own updates for chats that are new to it (1x) and that it has delivered before (2x)."""
    listed = {group + number: last for group in "12" for number, last in LAST_MESSAGES.items()}
    chats = [dict(frames.chat(cid), platform_user_id=cid, display_name=f"Synthetic {cid}") for cid in listed]
    entries = [{"withUser": {"id": cid, "name": f"Synthetic {cid}"},
                "lastMessage": {"id": cid, **last} if isinstance(last, dict) else last} for cid, last in listed.items()]
    program = """
import { chatUpdates } from './extension/tests/chat-list-scenario.mjs';
console.log(JSON.stringify(await chatUpdates(...JSON.parse(process.argv[2]))));
"""
    arguments = [request.param, entries, [chat for chat in chats if chat["chat_id"].startswith("2")]]
    produced = subprocess.run(["node", "--input-type=module", "-", json.dumps(arguments)], input=program, text=True,
                              capture_output=True, check=True, timeout=20, cwd=Path(__file__).resolve().parents[1])
    return request.param, chats, json.loads(produced.stdout)


def send_chats(history, key, origin, chats):
    for seq, chat in enumerate(chats, 1):
        event = frames.delta(seq, {"type": "chat.upsert", "chat": chat}, origin=origin)
        assert history.commit_delta(key, event).status == "accepted"


@pytest.mark.parametrize("kind", ["account", "conversation", "participant"])
@pytest.mark.parametrize("via_snapshot", [False, True])
def test_only_a_known_later_time_brings_a_deleted_chat_back(history, extension, kind, via_snapshot):
    origin, chats, updates = extension
    old = [frames.raw_message("old", "11")]
    key, _ = frames.commit_base_snapshot(history, chats=chats, messages=old)
    retention = CreatorVaultRetention(history.database, clock=lambda: CUT)
    for cid in (chat["chat_id"] for chat in chats):
        if kind == "conversation":
            retention.delete_conversation(ACCOUNT, cid)
        elif kind == "participant":
            retention.delete_participant(ACCOUNT, cid)
    if kind == "account":
        retention.delete_all(ACCOUNT)
    if via_snapshot:
        frames.commit_base_snapshot(history, stream_id=uuid4(), chats=updates["snapshot"], messages=old)
    else:
        send_chats(history, key, origin, updates["sent"])
    with history.database.read() as db:
        assert dict(db.execute("SELECT chat_id,display_name FROM account_chats")) == {
            "15": "Synthetic 15", "25": "Synthetic 25"}


def test_a_new_chat_without_a_time_is_listed_like_a_chat_without_messages(tmp_path, extension):
    origin, chats, updates = extension
    repositories = create_canonical_repositories("sqlite", canonical_path=tmp_path / "store.db")
    key, _ = frames.commit_base_snapshot(repositories.history)
    send_chats(repositories.history, key, origin, updates["sent"])
    new = [cid for cid in (chat["chat_id"] for chat in chats) if cid.startswith("1")]
    with repositories.history.database.read() as db:
        stored = db.execute("""SELECT chat_id,platform_user_id,display_name,upstream_updated_at IS NULL
                               FROM account_chats WHERE chat_id<'2' ORDER BY chat_id""").fetchall()
        assert [tuple(row) for row in stored] == [(cid, cid, f"Synthetic {cid}", cid < "14") for cid in new]
    repositories.projection.catch_up(ACCOUNT)
    shown = {item.pop("conversation_id"): item for item in repositories.projection.window_snapshot(ACCOUNT)["conversations"]}
    for cid in new:
        assert shown[cid] == {**shown["14"], "platform_user_id": cid, "display_name": f"Synthetic {cid}"}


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


@pytest.mark.parametrize("kind", ["conversation", "participant"])
def test_rebuild_after_return_and_single_message_removal(tmp_path, kind):
    from app.analytics.message_analysis.read import MessageAnalysisUnavailable
    from tests.message_analysis_fixture import World, check_equal

    world = World(tmp_path)
    account, = world.accounts
    chat = world.add_chat(account)
    old = world.add_message(account, chat, world.now)
    world.follow()
    if kind == "conversation":
        world.retention.delete_conversation(account.name, chat)
    else:
        participant = world.pick(account, "account_chats")["platform_user_id"]
        world.retention.delete_participant(account.name, participant)
    with pytest.raises(MessageAnalysisUnavailable, match="behind"), world.read(account):
        pytest.fail("Rows from before the deletion were still available")
    world.now += timedelta(seconds=1)
    world.add_message(account, chat, world.now - timedelta(seconds=1), message_id=old)
    new = world.add_message(account, chat, world.now)
    world.follow()
    check_equal(world)
    with world.messages.read() as db:
        assert [row[0] for row in db.execute("SELECT message_id FROM account_messages")] == [new]
        location = db.execute("SELECT rowid FROM account_messages").fetchone()[0]
    with world.rows.read() as db:
        assert [row[0] for row in db.execute("SELECT message_id FROM message_analysis")] == [new]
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


@pytest.mark.parametrize("removed", ["account", "expiry", "after_cut"])
def test_inventory_does_not_claim_a_removed_history_start(history, monkeypatch, removed):
    monkeypatch.setattr("app.persistence.history.utc_now", lambda: CUT)
    key, _ = frames.commit_base_snapshot(history)
    frames.authorize_history(history)
    if removed != "expiry":
        remove(history, "account")
    if removed == "after_cut":
        send(history, key, 1, frames.raw_message("new", sent_at=AFTER))
    generation = str(uuid4())
    earliest = {"account": BEFORE, "expiry": "2026-01-01T00:00:00Z", "after_cut": AFTER}[removed]
    for seq, evidence in enumerate([
        dict(type="generation.started", as_of=AFTER, authorization_revision="consent-1"),
        dict(type="inventory.member", conversation_id=CHAT),
        dict(type="inventory.ended", observed_at=AFTER),
        dict(type="conversation.history_started", conversation_id=CHAT, observed_at=AFTER,
             earliest_observed_at=earliest),
        dict(type="conversation.head_reconciled", conversation_id=CHAT, reconciled_through=AFTER),
        dict(type="generation.closed", closed_at=AFTER),
    ], 2 if removed == "after_cut" else 1):
        assert history.commit_delta(key, frames.delta(seq, dict(type="coverage.observed",
            evidence=dict(evidence, generation_id=generation)))).status == "accepted"
    result = history.conversation_coverage(ACCOUNT, CHAT)
    if removed == "after_cut":
        assert (result["status"], result["boundary"]) == ("complete", "history_start")
        return
    assert (result["status"], result["boundary"]) == ("partial", None)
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
        assert covered("OLD", message=True, chat_scrub=True) in triggers["canonical_change_account_messages_delete"]
        plan = [r[3] for r in db.execute(f"EXPLAIN QUERY PLAN SELECT {covered('m', message=True)} FROM account_messages m")]
        assert sum("SEARCH b USING" in step for step in plan) == 4
        assert sum("SEARCH p USING" in step for step in plan) == 1
        assert not any(step.startswith(("SCAN b", "SCAN p")) for step in plan)
        candidates = [r[3] for r in db.execute("""EXPLAIN QUERY PLAN SELECT DISTINCT chat_id
            FROM participant_deletion_candidates WHERE creator_account_id=? AND participant_scope_key=?""",
            (ACCOUNT, FAN))]
        assert any("creator_account_id=? AND sender_platform_user_id=?" in step for step in candidates)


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
        deletion_barrier_guard_chat_insert
        deletion_barrier_guard_message_insert
        deletion_barrier_guard_snapshot_chat_insert
        deletion_barrier_guard_snapshot_message_insert
        deletion_barrier_redact_raw_ingest_insert
        deletion_barrier_redact_raw_ingest_update
        deletion_barrier_scrub_insert
        deletion_barrier_scrub_update
        deletion_scope_scrub
        derived_deletion_work_insert
        derived_deletion_work_update
        knowledge_barrier_insert
        knowledge_barrier_update
        knowledge_barrier_wide_insert
        knowledge_barrier_wide_update
        knowledge_participant_scope_insert
        knowledge_participant_scope
        managed_account_deletion_operation_insert
        managed_account_deletion_operation_update
        participant_deletion_chat_scope_scrub
        participant_deletion_candidates
        participant_deletion_refresh
        participant_deletion_refresh_scope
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
        "analytics/message_analysis/follow.py": {"_chats"},
        "analytics/query_canonical.py": {"removed_chats"},
        "analytics/source_tokens.py": {"_publication_state", "check_published_cut"},
        "persistence/archive_export.py": {"build"},
        "persistence/database.py": {"<module>", "track_deletion_fences"},
        "persistence/deletion_operations.py": {"deletion_evidence", "message_barriers", "target"},
        "persistence/deletion_scope.py": {"_scope_queries"},
        "persistence/history.py": {"basis"},
        "persistence/retention.py": {"_expire_messages", "barriers", "_record_barrier", "_deletion_conversations"},
        "persistence/retention_restore.py": {"_read_authority", "_merge_authority", "_require_deletions"},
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

    # Resume the same reading if it was authorized. Otherwise start a fresh one.
    consent = "consent-2" if state in ("renewed", "revoked") else "consent-1"
    with history.database.transaction() as db:
        db.execute("""UPDATE history_settings SET desired_state='running',effective_state='running',
                      effective_config_revision=required_config_revision,consent_revision=?""", (consent,))
    follow = []
    if not expected:
        generation = str(uuid4())
        follow.extend([dict(start, generation_id=generation, authorization_revision=consent),
                       dict(member, generation_id=generation)])
    follow.append(dict(type="inventory.ended", generation_id=generation, observed_at=AFTER))
    for seq, item in enumerate(follow, 1):
        event = frames.delta(seq, dict(type="coverage.observed", evidence=item), stream_id=stream)
        assert history.commit_delta(key, event).status == "accepted"
    with history.database.read() as db:
        assert db.execute("SELECT state FROM coverage_generations WHERE generation_id=?",
                          (generation,)).fetchone()[0] == "backfilling"


def outbound(name, sent=BEFORE):
    return dict(frames.raw_message(name, sent_at=sent), sender_platform_user_id=ACCOUNT, direction="outbound")


def unidentified():
    return dict(record_kind="placeholder", chat_id=CHAT, platform_user_id=None, display_name=None, updated_at=None)


def test_incoming_sender_identifies_a_chat_including_raw_staging_and_prior_backups(history, tmp_path):
    from app.persistence.backup import backup_canonical_database
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers

    key, _ = frames.commit_base_snapshot(history, chats=[unidentified()], messages=[outbound("sent")])
    backup = tmp_path / "before-owner.db"
    backup_canonical_database(history.database, backup)
    send(history, key, 1, frames.raw_message("received"))
    send(history, key, 2, outbound("late"))
    sid = uuid4()
    assert history.begin_snapshot(key, frames.begin(sid, chunks=1, chats=0).model_copy(
        update={"through_seq": 3})).status == "accepted"
    assert history.add_snapshot_chunk(key, frames.chunk(sid, 0, "message", [
        dict(tombstone=False, message=outbound("staged"))])).status == "accepted"
    remove(history, "participant")
    assert history.pending_snapshot(key) is None
    with history.database.read() as db:
        for table in ("account_messages", "account_chats", "raw_ingest_events", "raw_event_references",
                      "snapshot_message_records"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone(), table
        assert not db.execute("SELECT 1 FROM snapshot_uploads WHERE snapshot_id=?", (str(sid),)).fetchone()
    restore_canonical_with_deletion_barriers(backup, history.database.path)
    check(history, [])
    send(history, key, 1, outbound("stale"))
    send(history, key, 2, outbound("back", AFTER))
    check(history, ["back"])
    # The returned chat has no inbound message or profile. Its durable mapping remains authoritative.
    remove(history, "participant", CUT + timedelta(seconds=1))
    send(history, key, 3, outbound("back", AFTER))
    check(history, [])
    send(history, key, 4, outbound("later", "2026-07-19T11:00:02Z"))
    check(history, ["later"])


def test_restoring_a_new_mapping_removes_only_the_covered_messages(history, tmp_path):
    from app.persistence.backup import backup_canonical_database
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers

    key, _ = frames.commit_base_snapshot(history, chats=[unidentified()], messages=[outbound("old")])
    send(history, key, 1, outbound("new", AFTER))
    backup = tmp_path / "later.db"
    backup_canonical_database(history.database, backup)
    # Independent histories. Only the current one learned who owned this conversation.
    current = create_canonical_repositories("sqlite", canonical_path=tmp_path / "other" / "store.db").history
    frames.commit_base_snapshot(current)
    remove(current, "participant")
    restore_canonical_with_deletion_barriers(backup, current.database.path)
    check(current, ["new"])
    with current.database.read() as db:
        assert db.execute("SELECT 1 FROM raw_event_references WHERE scope_key='new'").fetchone()


@pytest.mark.parametrize("owner", ["other", None])
def test_one_sender_does_not_own_another_participants_messages(history, owner):
    chat = dict(frames.chat(), platform_user_id=owner) if owner else unidentified()
    other = dict(frames.raw_message("other", sent_at="2026-07-19T11:00:02Z"), sender_platform_user_id="other")
    key, _ = frames.commit_base_snapshot(history, chats=[chat], messages=[frames.raw_message("target"), other,
                                                                        outbound("sent")])
    frames.commit_base_snapshot(history, stream_id=uuid4(), chats=[chat], messages=[
        dict(m, text="alternate") for m in (frames.raw_message("target"), other, outbound("sent"))])
    remove(history, "participant")
    send(history, key, 1, frames.raw_message("target"))
    check(history, ["other", "sent"])
    # Another person's later send must not extend this participant's cutoff.
    send(history, key, 2, frames.raw_message("returned", sent_at=AFTER))
    check(history, ["other", "returned", "sent"])
    with history.database.read() as db:
        assert [r[0] for r in db.execute("SELECT chat_id FROM participant_deletion_chat_scopes")] == [FAN]
        assert {r[0] for r in db.execute("SELECT entity_id FROM entity_conflicts")} == {"other", "sent"}
        from tests.question_scope import FullScanQuestionScope
        from app.analytics.query_execution import QuestionBudget, QuestionLimits

        budget = QuestionBudget(QuestionLimits())
        scope = FullScanQuestionScope(db, ACCOUNT, budget)
        end = CUT + timedelta(seconds=1)
        assert scope._removed_activity(CUT, end, budget) == {None}
        assert not scope._removed_activity(datetime.fromisoformat(AFTER), end, budget)


@pytest.mark.parametrize("kind", ["account", "conversation", "participant"])
def test_restore_keeps_both_the_message_and_its_later_event(history, tmp_path, kind):
    from app.persistence.backup import backup_canonical_database
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers

    key, _ = frames.commit_base_snapshot(history)
    send(history, key, 1, frames.raw_message("old", sent_at=BEFORE))
    send(history, key, 2, frames.raw_message("new", sent_at=AFTER))
    send(history, key, 3, dict(frames.raw_message("old", sent_at=BEFORE), text="alternate"))
    send(history, key, 4, dict(frames.raw_message("new", sent_at=AFTER), text="alternate"))
    backup = tmp_path / "later.db"
    backup_canonical_database(history.database, backup)
    current = create_canonical_repositories("sqlite", canonical_path=tmp_path / "other" / "store.db").history
    frames.commit_base_snapshot(current)
    remove(current, kind)
    restore_canonical_with_deletion_barriers(backup, current.database.path)
    check(current, ["new"])
    with current.database.read() as db:
        assert [r[0] for r in db.execute(
            "SELECT scope_key FROM raw_event_references WHERE scope_kind='message'")] == ["new", "new"]
        assert [r[0] for r in db.execute("SELECT entity_id FROM entity_conflicts")] == ["new"]


@pytest.mark.parametrize("kind", ["account", "conversation", "participant", "message"])
def test_explicit_import_cannot_bypass_original_cutoff_or_message_deletion(history, kind):
    from app.persistence.deletion_scope import covered

    frames.commit_base_snapshot(history)
    if kind == "message":
        CreatorVaultRetention(history.database, clock=lambda: CUT).delete_message(ACCOUNT, "message-1")
    else:
        remove(history, kind)
    with history.database.read() as db:
        predicate = covered("m", message=True)
        for when, removed in [(None, True), (BEFORE, True), (CUT.isoformat(), True), (AFTER, False)]:
            for origin, times in (("ordinary", (when, AFTER)), ("creator_import", (AFTER, when)),
                                  ("creator_import", (when, AFTER))):
                result = db.execute(f"""SELECT {predicate} FROM (SELECT ? creator_account_id,? chat_id,
                    ? sender_platform_user_id,'message-1' message_id,? lifecycle_origin,
                    ? sent_at,? lifecycle_started_at) m""", (ACCOUNT, CHAT, FAN, origin, *times)).fetchone()
                assert bool(result[0]) is (removed or kind == "message")


def test_raw_scrub_is_scoped_and_fails_closed_for_unusable_times_or_other_removed_references(history):
    from tests.test_creator_vault_retention import _raw

    frames.commit_base_snapshot(history)
    with history.database.transaction() as db:
        def add(seq, at, chat=CHAT, nested=None):
            message = dict(message_id=f"message-{seq}", chat_id=chat, sent_at=at)
            event = dict(change=dict(type="message.upsert", message=message), nested=nested)
            _raw(db, seq, json.dumps(event), account=ACCOUNT)

        for seq, when in enumerate((None, "invalid", "2026-07-19T13:00:00", BEFORE, AFTER), 1):
            add(seq, when)
        add(6, AFTER, nested={"message_id": "expired"})
        db.execute("INSERT INTO deletion_barriers VALUES (?,'message','expired',1,?,'test')", (ACCOUNT, CUT.isoformat()))

        def measure():
            db.execute("SAVEPOINT removal")
            instructions = 0

            def tick():
                nonlocal instructions
                instructions += 1
                return 0

            db.set_progress_handler(tick, 100)
            try:
                CreatorVaultRetention._record_barrier(db, ACCOUNT, "conversation", CHAT, "creator_delete", CUT)
            finally:
                db.set_progress_handler(None, 0)
            assert not db.execute("SELECT source_seq FROM raw_ingest_events WHERE source_seq<7").fetchone()
            db.execute("ROLLBACK TO removal")
            db.execute("RELEASE removal")
            return instructions

        measure()
        small = measure()
        for seq in range(7, 1031):
            add(seq, AFTER, chat="other")
        assert abs(measure() - small) <= 3
    remove(history, "conversation")
    with history.database.transaction() as db:
        for index, value in enumerate([None, "invalid", [], 42], 1031):
            add(index, value)
        assert all(json.loads(r[0]) == {"redacted_by_deletion_barrier": True}
                   for r in db.execute("SELECT event_json FROM raw_ingest_events WHERE source_seq>=1031"))
        assert not db.execute("SELECT 1 FROM raw_event_references WHERE scope_key='expired'").fetchone()


def test_previous_owner_mapping_stops_at_the_last_deletion_for_that_owner(history, tmp_path):
    from app.persistence.backup import backup_canonical_database
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers

    key, _ = frames.commit_base_snapshot(history)
    remove(history, "participant")
    chat = dict(frames.chat(), platform_user_id="other", updated_at=AFTER)
    assert history.commit_delta(key, frames.delta(1, dict(type="chat.upsert", chat=chat))).status == "accepted"
    send(history, key, 2, dict(frames.raw_message("other", sent_at=AFTER), sender_platform_user_id="other"))
    send(history, key, 3, outbound("sent", AFTER))
    backup = tmp_path / "new-owner.db"
    backup_canonical_database(history.database, backup)
    remove(history, "participant", CUT + timedelta(seconds=1))
    check(history, ["other", "sent"])
    restore_canonical_with_deletion_barriers(backup, history.database.path)
    send(history, key, 4, outbound("old"))
    check(history, ["other", "sent"])
    with history.database.read() as db:
        assert db.execute("SELECT deleted_at FROM participant_deletion_chat_scopes WHERE chat_id=?",
                          (CHAT,)).fetchone()[0] == CUT.isoformat()
        assert db.execute("SELECT 1 FROM raw_event_references WHERE scope_key='sent'").fetchone()


@pytest.mark.parametrize("via_snapshot", [False, True])
@pytest.mark.parametrize("prior_mapping", [False, True])
def test_returned_chat_does_not_promote_a_message_sender_to_owner(history, via_snapshot, prior_mapping):
    key, _ = frames.commit_base_snapshot(history)
    remove(history, "participant" if prior_mapping else "account")
    messages = [frames.raw_message("target", sent_at=AFTER),
                dict(frames.raw_message("other", sent_at=AFTER), sender_platform_user_id="another"),
                outbound("sent", AFTER)]
    if via_snapshot:
        stream = uuid4()
        key = frames.StreamKey(ACCOUNT, frames.INSTALLATION_ID, stream)
        sid = uuid4()
        assert history.begin_snapshot(key, frames.begin(
            sid, stream_id=stream, chunks=1, chats=0, messages=3)).status == "accepted"
        assert history.add_snapshot_chunk(key, frames.chunk(sid, 0, "message", [
            dict(tombstone=False, message=m) for m in messages], stream_id=stream)).status == "accepted"
        assert history.commit_snapshot(key, frames.commit(sid, 1, stream_id=stream)).status == "accepted"
    else:
        for index, message in enumerate(messages, 1):
            send(history, key, index, message)
    with history.database.read() as db:
        assert db.execute("SELECT platform_user_id FROM account_chats").fetchone()[0] is None
    remove(history, "participant", CUT + timedelta(seconds=1))
    check(history, ["other", "sent"])
    profile = dict(frames.chat(), platform_user_id="another", updated_at="2026-07-19T11:00:02Z")
    assert history.commit_delta(key, frames.delta(1 if via_snapshot else 4,
        dict(type="chat.upsert", chat=profile), stream_id=key.agent_stream_id)).status == "accepted"
    with history.database.read() as db:
        assert db.execute("SELECT platform_user_id FROM account_chats").fetchone()[0] == "another"


@pytest.mark.parametrize("kind", ["account", "conversation", "participant", "message"])
def test_rollback_cannot_restore_an_import_already_present_at_deletion(history, tmp_path, kind):
    from app.persistence.backup import backup_canonical_database
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers

    imported = CUT + timedelta(hours=1)
    retention = CreatorVaultRetention(history.database, clock=lambda: imported)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable")
    retention.import_message(ACCOUNT, action_ref="import", conversation=frames.chat(), message=outbound("sent"))
    check(history, ["sent"])
    backup = tmp_path / "before-removal.db"
    backup_canonical_database(history.database, backup)
    if kind == "message":
        CreatorVaultRetention(history.database, clock=lambda: CUT).delete_message(ACCOUNT, "sent")
    else:
        remove(history, kind)
    check(history, [])
    restore_canonical_with_deletion_barriers(backup, history.database.path)
    check(history, [])
    assert CreatorVaultRetention(history.database).barriers(ACCOUNT)[0]["deleted_at"] == imported.isoformat()


def test_restore_does_not_advance_a_mapping_from_an_outdated_view_of_ownership(history, tmp_path):
    from app.persistence.backup import backup_canonical_database
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers

    key, _ = frames.commit_base_snapshot(history)
    remove(history, "participant")
    send(history, key, 1, outbound("sent", AFTER))
    backup = tmp_path / "before-owner.db"
    backup_canonical_database(history.database, backup)
    chat = dict(frames.chat(), platform_user_id="other", updated_at=AFTER)
    assert history.commit_delta(key, frames.delta(2, dict(type="chat.upsert", chat=chat))).status == "accepted"
    remove(history, "participant", CUT + timedelta(seconds=1))
    check(history, ["sent"])
    restore_canonical_with_deletion_barriers(backup, history.database.path)
    check(history, ["sent"])
    with history.database.read() as db:
        assert db.execute("SELECT deleted_at FROM participant_deletion_chat_scopes WHERE chat_id=?",
                          (CHAT,)).fetchone()[0] == CUT.isoformat()
        assert db.execute("SELECT 1 FROM raw_event_references WHERE scope_key='sent'").fetchone()


def test_explicit_delete_clears_a_raw_only_late_delivery_after_clock_rollback(history):
    key, _ = frames.commit_base_snapshot(history)
    delete = frames.delta(1, dict(type="message.delete", message_id="gone", chat_id=CHAT))
    assert history.commit_delta(key, delete).status == "accepted"
    late = frames.raw_message("gone", sent_at="2026-07-19T12:00:00Z")
    send(history, key, 2, late)
    check(history, ["message-1"])
    with history.database.read() as db:
        assert db.execute("SELECT 1 FROM raw_event_references WHERE scope_key='gone'").fetchone()
    remove(history, "account")
    with history.database.read() as db:
        assert not db.execute("SELECT 1 FROM raw_ingest_events").fetchone()
        assert not db.execute("SELECT 1 FROM raw_event_references").fetchone()
    send(history, key, 3, late)
    check(history, [])
    with history.database.read() as db:
        assert json.loads(db.execute("SELECT event_json FROM raw_ingest_events").fetchone()[0]) == {
            "redacted_by_deletion_barrier": True}


@pytest.mark.parametrize("restore", [False, True])
def test_staged_sender_only_deletion_keeps_the_later_message(history, tmp_path, restore):
    from app.persistence.backup import backup_canonical_database
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers

    key, _ = frames.commit_base_snapshot(history, chats=[dict(frames.chat(), platform_user_id="other")],
                                         messages=[outbound("prior")])
    sid = uuid4()
    assert history.begin_snapshot(key, frames.begin(sid, chunks=1, chats=0, messages=2).model_copy(
        update={"through_seq": 1})).status == "accepted"
    assert history.add_snapshot_chunk(key, frames.chunk(sid, 0, "message", [
        dict(tombstone=False, message=frames.raw_message("covered", sent_at=BEFORE)),
        dict(tombstone=False, message=frames.raw_message("later", sent_at=AFTER)),
    ])).status == "accepted"
    backup = tmp_path / "staging.db"
    if restore:
        backup_canonical_database(history.database, backup)
    remove(history, "participant")
    if restore:
        restore_canonical_with_deletion_barriers(backup, history.database.path)
    assert history.commit_snapshot(key, frames.commit(sid, 1)).status == "accepted"
    check(history, ["later", "prior"])


def test_commit_does_not_acknowledge_unexplained_staging_loss(history):
    key, _ = frames.commit_base_snapshot(history)
    sid = uuid4()
    assert history.begin_snapshot(key, frames.begin(sid, chunks=1, chats=0).model_copy(
        update={"through_seq": 1})).status == "accepted"
    assert history.add_snapshot_chunk(key, frames.chunk(sid, 0, "message", [
        dict(tombstone=False, message=frames.raw_message("lost"))])).status == "accepted"
    with history.database.transaction() as db:
        db.execute("DELETE FROM snapshot_message_records WHERE message_id='lost'")
    assert history.commit_snapshot(key, frames.commit(sid, 1)).status == "rejected"
    assert history.checkpoint(key) == 0


def test_mixed_sender_gap_survives_removal_and_return_of_the_known_chat(history):
    from tests.question_scope import FullScanQuestionScope
    from app.analytics.query_execution import QuestionBudget, QuestionLimits

    owned = frames.chat()
    shared = frames.chat("shared")
    guest = dict(frames.raw_message("guest", "shared"), sender_platform_user_id=FAN)
    key, _ = frames.commit_base_snapshot(history, chats=[owned, shared], messages=[
        frames.raw_message("owned"), frames.raw_message("other", "shared"), guest])
    remove(history, "participant")
    check(history, ["other"])
    for returned in (False, True):
        if returned:
            send(history, key, 1, frames.raw_message("later", sent_at=AFTER))
        with history.database.read() as db:
            budget = QuestionBudget(QuestionLimits())
            scope = FullScanQuestionScope(db, ACCOUNT, budget)
            end = CUT + timedelta(seconds=1)
            assert None in scope._removed_activity(CUT, end, budget)
            assert not scope._removed_activity(datetime.fromisoformat(AFTER), end, budget)


@pytest.mark.parametrize("restore", [False, True])
def test_uncommitted_profile_protects_old_outbound_without_losing_new_staging(history, tmp_path, restore):
    from app.persistence.backup import backup_canonical_database
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers
    from tests.test_creator_vault_retention import _stage_snapshot

    # Only an uncommitted full profile knows whose conversation this is.
    frames.commit_base_snapshot(history, chats=[frames.chat("other")],
                                messages=[frames.raw_message("unrelated", "other")])
    pending = _stage_snapshot(history, uuid4(), [frames.chat()], [outbound("old"), outbound("later", AFTER)])
    if restore:
        backup = tmp_path / "before-owner.db"
        backup_canonical_database(history.database, backup)
        current = create_canonical_repositories("sqlite", canonical_path=tmp_path / "other" / "store.db").history
        remove(current, "participant")
        restore_canonical_with_deletion_barriers(backup, current.database.path)
        history = current
    else:
        remove(history, "participant")
    assert history.commit_snapshot(*pending).status == "accepted"
    check(history, ["later", "unrelated"])
    frames.commit_base_snapshot(history, stream_id=uuid4(), chats=[dict(frames.chat(), updated_at=AFTER)],
                                messages=[outbound("old")])
    check(history, ["later", "unrelated"])


@pytest.mark.parametrize("canonical_owner", [True, False])
def test_staged_profile_cannot_override_a_conflicting_owner(history, canonical_owner):
    from tests.test_creator_vault_retention import _stage_snapshot

    other = dict(frames.chat(), platform_user_id="other")
    if canonical_owner:
        frames.commit_base_snapshot(history, chats=[other], messages=[outbound("kept")])
    else:
        kept = _stage_snapshot(history, uuid4(), [other], [outbound("kept")])
    _stage_snapshot(history, uuid4(), [frames.chat()], [outbound("target")])
    remove(history, "participant")
    if not canonical_owner:
        assert history.commit_snapshot(*kept).status == "accepted"
    check(history, ["kept"])
    with history.database.read() as db:
        assert [r[0] for r in db.execute("SELECT chat_id FROM participant_deletion_chat_scopes")] == [FAN]
