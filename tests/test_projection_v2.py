from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import tracemalloc
from datetime import datetime
from itertools import count
from math import ceil
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from app.core import failure_report
from app.persistence import sqlite_api as sqlite3
from app.persistence.factory import CanonicalRepositories, create_canonical_repositories, open_bridge_repositories
from app.persistence.history import (
    CONVERSATION_BATCH_SIZE,
    PROJECTION_BATCH_SIZE,
    ProjectionDamaged,
    ProjectionReplayPending,
    ProjectionRepository,
    StreamKey,
)
from app.persistence.database import _TrackedConnection
from app.persistence.retention import CreatorVaultRetention, RetentionPolicyError, due_until
from app.protocol import AGENT_TO_BRAIN_ADAPTER
from app.transport import manager as transport
from app.transport.manager import InMemoryTransportManager

from tests.analytics_fixture_clock import fixture_clock
from tests.wait_support import TEST_WAIT_SECONDS, wait_for_test_state

pytestmark = [pytest.mark.ci_tier('integration')]


ACCOUNT = "projection-account"
OTHER_ACCOUNT = "projection-account-2"
INSTALLATION = UUID("20000000-0000-4000-8000-000000000002")
STREAM = UUID("30000000-0000-4000-8000-000000000002")
CONNECTION = "10000000-0000-4000-8000-000000000002"


def envelope(message_type: str, payload: dict):
    return AGENT_TO_BRAIN_ADAPTER.validate_json(
        json.dumps(
            {
                "type": message_type,
                "protocol_version": "2",
                "message_id": str(uuid4()),
                "payload": payload,
            }
        )
    ).payload


def identity(
    stream_id: UUID,
    snapshot_id: UUID | None = None,
    *,
    account_id: str = ACCOUNT,
) -> dict:
    result = {
        "connection_id": CONNECTION,
        "fencing_token": "projection-fence",
        "creator_account_id": account_id,
        "agent_installation_id": str(INSTALLATION),
        "agent_stream_id": str(stream_id),
    }
    if snapshot_id is not None:
        result["snapshot_id"] = str(snapshot_id)
    return result


@pytest.fixture(autouse=True)
def fixture_messages_are_not_due(monkeypatch):
    monkeypatch.setattr("app.persistence.history.due_until", lambda days, now: due_until(days, fixture_clock()))


def chat(chat_id: str) -> dict:
    return {
        "record_kind": "full",
        "chat_id": chat_id,
        "platform_user_id": f"fan-{chat_id}",
        "display_name": chat_id,
        "updated_at": "2026-07-19T10:00:00Z",
    }


def raw_message(message_id: str, chat_id: str = "chat-1") -> dict:
    return {
        "message_id": message_id,
        "chat_id": chat_id,
        "sender_platform_user_id": f"fan-{chat_id}",
        "text": f"Text {message_id}",
        "sent_at": "2026-07-19T10:00:00Z",
        "direction": "inbound",
    }


def catch_up_window(projection):
    if projection.catch_up(ACCOUNT) is None:
        return None
    while projection.inbox_index_pending(ACCOUNT):
        projection.index_inbox_slice(ACCOUNT)
    return projection.window_snapshot(ACCOUNT)


def stage_snapshot(
    repositories: CanonicalRepositories,
    *,
    chats: list[dict],
    messages: list[dict],
    stream_id: UUID = STREAM,
    account_id: str = ACCOUNT,
) -> tuple[StreamKey, object]:
    history = repositories.history
    key = StreamKey(account_id, INSTALLATION, stream_id)
    snapshot_id = uuid4()
    chat_chunks = ceil(len(chats) / 100)
    message_chunks = ceil(len(messages) / 100)
    chunk_count = chat_chunks + message_chunks
    begin = envelope(
        "ingest.snapshot",
        {
            **identity(stream_id, snapshot_id, account_id=account_id),
            "frame_kind": "begin",
            "through_seq": 0,
            "chunk_count": chunk_count,
            "record_counts": {
                "chats": len(chats),
                "messages": len(messages),
                "coverage_evidence": 0,
            },
            "max_frame_bytes": 524288,
        },
    )
    assert history.begin_snapshot(key, begin).status == "accepted"
    index = 0
    for offset in range(0, len(chats), 100):
        payload = envelope(
            "ingest.snapshot",
            {
                **identity(stream_id, snapshot_id, account_id=account_id),
                "frame_kind": "chunk",
                "chunk_index": index,
                "entity_kind": "chat",
                "records": [
                    {"tombstone": False, "chat": item}
                    for item in chats[offset : offset + 100]
                ],
            },
        )
        assert history.add_snapshot_chunk(key, payload).status == "accepted"
        index += 1
    for offset in range(0, len(messages), 100):
        payload = envelope(
            "ingest.snapshot",
            {
                **identity(stream_id, snapshot_id, account_id=account_id),
                "frame_kind": "chunk",
                "chunk_index": index,
                "entity_kind": "message",
                "records": [
                    {"tombstone": False, "message": item}
                    for item in messages[offset : offset + 100]
                ],
            },
        )
        assert history.add_snapshot_chunk(key, payload).status == "accepted"
        index += 1
    commit = envelope(
        "ingest.snapshot",
        {
            **identity(stream_id, snapshot_id, account_id=account_id),
            "frame_kind": "commit",
            "chunk_count": chunk_count,
        },
    )
    return key, commit


def commit_seed(
    repositories: CanonicalRepositories,
    *,
    chats: list[dict] | None = None,
    messages: list[dict] | None = None,
    stream_id: UUID = STREAM,
    account_id: str = ACCOUNT,
) -> StreamKey:
    key, commit = stage_snapshot(
        repositories,
        chats=[chat("chat-1")] if chats is None else chats,
        messages=[] if messages is None else messages,
        stream_id=stream_id,
        account_id=account_id,
    )
    result = repositories.history.commit_snapshot(key, commit)
    assert result.status == "accepted"
    return key


def commit_message_delta(
    repositories: CanonicalRepositories,
    key: StreamKey,
    *,
    sequence: int,
    origin: str,
    message: dict,
) -> None:
    payload = envelope(
        "ingest.delta",
        {
            **identity(key.agent_stream_id, account_id=key.creator_account_id),
            "event_id": str(uuid4()),
            "source_seq": sequence,
            "acquisition_origin": origin,
            "change": {"type": "message.upsert", "message": message},
        },
    )
    assert repositories.history.commit_delta(key, payload).status == "accepted"


def material(repositories: CanonicalRepositories) -> tuple:
    with repositories.projection_database.read() as connection:
        messages = [tuple(row) for row in connection.execute(
            "SELECT * FROM projection_messages ORDER BY projection_slot,message_id"
        )]
        summaries = [tuple(row) for row in connection.execute(
            "SELECT * FROM conversation_summaries ORDER BY projection_slot,conversation_id"
        )]
        analytics = json.loads(
            connection.execute("SELECT document_json FROM projection_analytics").fetchone()[0]
        )
    for metric in analytics.values():
        metric.pop("as_of")
    return messages, summaries, analytics


def test_first_passive_message_is_visible_without_completed_history() -> None:
    repositories = create_canonical_repositories("memory")
    key = commit_seed(repositories)
    repositories.projection.catch_up(ACCOUNT)
    before = repositories.projection.window_snapshot(ACCOUNT)
    assert before["analytics"]["total_messages"]["value"] == 0
    assert before["coverage"]["status"] == "unknown"
    commit_message_delta(
        repositories, key, sequence=1, origin="passive", message=raw_message("message-1")
    )
    assert repositories.projection.catch_up(ACCOUNT) is not None
    after = repositories.projection.window_snapshot(ACCOUNT)
    assert after["coverage"]["status"] == "unknown"
    assert after["coverage"]["phase"] == "not_started"
    assert after["projection"]["status"] == "current"
    assert after["analytics"]["total_messages"]["value"] == 1
    assert after["analytics"]["total_messages"]["basis"] == "synced_subset"
    assert after["analytics"]["total_messages"]["sample_size"] == 1
    assert after["analytics"]["total_messages"]["projection_revision"] == after["projection"]["projected_revision"]
    assert after["analytics"]["inbound_messages"]["value"] == 1
    assert after["conversations"][0]["latest_message"]["message_id"] == "message-1"


def test_passive_and_signer_messages_have_identical_durable_pages_summaries_and_analytics() -> None:
    projected: list[CanonicalRepositories] = []
    for origin in ("passive", "signer"):
        repositories = create_canonical_repositories("memory")
        key = commit_seed(repositories)
        commit_message_delta(
            repositories,
            key,
            sequence=1,
            origin=origin,
            message=raw_message("message-1"),
        )
        assert repositories.projection.catch_up(ACCOUNT) is not None
        projected.append(repositories)

    assert material(projected[0]) == material(projected[1])
    items, _, _ = projected[0].projection.message_rows(ACCOUNT, "chat-1", before=None, limit=10)
    assert [item["sentiment"] for item in items] == ["unknown"]
    snapshot = projected[0].projection.window_snapshot(ACCOUNT)
    assert snapshot["conversations"][0]["latest_message"]["sentiment"] == "unknown"


@pytest.mark.parametrize("final_update", ["append", "delete_message", "delete_conversation"])
def test_scoped_updates_keep_totals_equal_to_an_independent_reseed(tmp_path, monkeypatch, final_update):
    repositories = create_canonical_repositories("memory")
    projection = repositories.projection
    key = commit_seed(
        repositories,
        chats=[chat("chat-1"), chat("chat-2")],
        messages=[raw_message("earliest"), raw_message("survivor", "chat-2")],
    )
    projection.catch_up(ACCOUNT)
    original = _TrackedConnection.execute
    account_totals_reads = []

    def observe(connection, sql, *args):
        statement = " ".join(sql.upper().split())
        if "COUNT(*)" in statement and "FROM ACCOUNT_MESSAGES" in statement and "CHAT_ID" not in statement:
            account_totals_reads.append(statement)
        return original(connection, sql, *args)

    def result(repository):
        snapshot = repository.window_snapshot(ACCOUNT)
        for value in snapshot["analytics"].values():
            value.pop("as_of")
            value.pop("projection_revision")
        authority = repository.active_generation(ACCOUNT)
        with repository.database.read() as connection:
            messages = [tuple(row) for row in connection.execute(
                "SELECT message_id,conversation_id,text,sent_at,direction,sentiment "
                "FROM projection_messages JOIN projection_accounts USING(creator_account_id,projection_slot) "
                "WHERE creator_account_id=? AND generation_id=? ORDER BY message_id",
                (ACCOUNT, authority["generation_id"]),
            )]
        return snapshot["analytics"], snapshot["conversations"], messages

    retention = CreatorVaultRetention(repositories.database)
    with monkeypatch.context() as instrumentation:
        instrumentation.setattr(_TrackedConnection, "execute", observe)
        commit_message_delta(
            repositories, key, sequence=1, origin="passive",
            message=dict(raw_message("newest"), direction="outbound", sent_at="2026-07-19T10:01:00Z"),
        )
        projection.catch_up(ACCOUNT)
        assert projection.window_snapshot(ACCOUNT)["analytics"]["outbound_messages"]["value"] == 1
        if final_update != "append":
            retention.delete_message(ACCOUNT, "newest")
            projection.catch_up(ACCOUNT)
        if final_update == "delete_conversation":
            retention.delete_conversation(ACCOUNT, "chat-1")
            projection.catch_up(ACCOUNT)
    actual = result(projection)
    with repositories.database.transaction() as connection:
        now = "2026-07-19T10:02:00Z"
        repositories.history._canonical_revision(connection, ACCOUNT, now)
        retention._queue_reseed(connection, ACCOUNT, now)
    independent = ProjectionRepository.create(tmp_path / "independent.sqlite3", repositories.history)
    independent.catch_up(ACCOUNT)
    assert actual == result(independent)
    expected_messages = {"append": 3, "delete_message": 2, "delete_conversation": 1}
    assert actual[0]["total_messages"]["value"] == expected_messages[final_update]
    end = "2026-07-19T10:01:00Z" if final_update == "append" else "2026-07-19T10:00:00Z"
    assert actual[0]["total_messages"]["observed_range"] == {"start": "2026-07-19T10:00:00Z", "end": end}
    assert not account_totals_reads


def test_scoped_totals_preserve_imports_under_tombstoned_chats(monkeypatch):
    monkeypatch.setattr("app.persistence.history.utc_now", lambda: datetime.fromisoformat("2026-07-19T10:01:00+00:00"))
    repositories = create_canonical_repositories("memory")
    key = commit_seed(repositories, chats=[chat("chat-1"), chat("chat-2")])
    delete_chat = envelope("ingest.delta", {
        **identity(STREAM), "event_id": str(uuid4()), "source_seq": 1,
        "acquisition_origin": "passive", "change": {"type": "chat.delete", "chat_id": "chat-2"},
    })
    assert repositories.history.commit_delta(key, delete_chat).status == "accepted"
    projection = repositories.projection
    assert catch_up_window(projection)["analytics"]["total_messages"]["value"] == 0
    instant = "2026-07-19T10:02:00+00:00"
    retention = CreatorVaultRetention(repositories.database, clock=lambda: datetime.fromisoformat(instant))
    retention.set_policy(ACCOUNT, "finite", creator_action_ref="synthetic", finite_horizon_days=30)
    retention.import_message(ACCOUNT, action_ref="synthetic", conversation=chat("chat-2"),
                             message=dict(raw_message("imported", "chat-2"), sent_at=instant))

    first = catch_up_window(projection)
    assert first is not None
    assert first["analytics"]["total_messages"]["value"] == 1
    assert [row["conversation_id"] for row in first["conversations"]] == ["chat-1"]
    commit_message_delta(repositories, key, sequence=2, origin="passive", message=raw_message("new"))
    second = catch_up_window(projection)
    assert second["analytics"]["total_messages"]["value"] == 2
    assert second["analytics"]["total_messages"]["observed_range"]["end"] == instant.replace("+00:00", "Z")

    retention.delete_message(ACCOUNT, "imported")
    third = catch_up_window(projection)
    assert third["analytics"]["total_messages"]["value"] == 1

    # A chat tombstone and a later import can arrive before the same replay.
    delete_chat = envelope("ingest.delta", {
        **identity(STREAM), "event_id": str(uuid4()), "source_seq": 3,
        "acquisition_origin": "passive", "change": {"type": "chat.delete", "chat_id": "chat-1"},
    })
    assert repositories.history.commit_delta(key, delete_chat).status == "accepted"
    retention.import_message(ACCOUNT, action_ref="later", conversation=chat("chat-1"),
                             message=dict(raw_message("hidden"), sent_at=instant, direction="outbound"))
    final = catch_up_window(projection)
    assert final["conversations"] == []
    assert final["analytics"]["total_messages"]["value"] == 1
    assert final["analytics"]["outbound_messages"]["value"] == 1


def test_import_after_activation_rebuilds_live_message_rows():
    repositories = create_canonical_repositories("memory")
    key = commit_seed(repositories, messages=[raw_message("original")])
    projection = repositories.projection
    first = catch_up_window(projection)
    retention = CreatorVaultRetention(repositories.database, clock=lambda: datetime.fromisoformat("2026-07-19T10:02:00+00:00"))
    retention.set_policy(ACCOUNT, "finite", creator_action_ref="import", finite_horizon_days=30)
    retention.import_message(ACCOUNT, action_ref="import", conversation=chat("chat-1"), message=raw_message("imported"))
    second = catch_up_window(projection)
    assert second["projection"]["projected_revision"] > first["projection"]["projected_revision"]
    assert {row["message_id"] for row in projection.message_rows(ACCOUNT, "chat-1", before=None, limit=5)[0]} == {"original", "imported"}
    commit_message_delta(repositories, key, sequence=1, origin="passive", message=raw_message("later"))
    assert catch_up_window(projection)["analytics"]["total_messages"]["value"] == 3


def test_interrupted_append_followed_by_append_and_deletion_keeps_totals(monkeypatch):
    repositories = create_canonical_repositories("memory")
    key = commit_seed(repositories, chats=[chat(f"chat-{i}") for i in range(1, 4)],
                      messages=[raw_message(f"initial-{i}", f"chat-{i}") for i in range(1, 4)])
    projection = repositories.projection
    projection.catch_up(ACCOUNT)

    def append(seq, conversation, message):
        commit_message_delta(repositories, key, sequence=seq, origin="passive",
                             message=dict(raw_message(message, conversation), direction="outbound"))

    append(1, "chat-2", "more")
    projection.catch_up(ACCOUNT)
    append(2, "chat-1", "unpublished")

    def stop(*args, **kwargs):
        raise RuntimeError("replay interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(projection, "_activate_committed_projection", stop)
        with pytest.raises(RuntimeError, match="replay interrupted"):
            projection.catch_up(ACCOUNT)
    append(3, "chat-3", "later")
    reopened = ProjectionRepository.create(projection.database.path, repositories.history)
    result = catch_up_window(reopened)
    assert result["analytics"]["total_messages"]["value"] == 6
    assert result["analytics"]["outbound_messages"]["value"] == 3
    CreatorVaultRetention(repositories.database).delete_message(ACCOUNT, "more")
    result = catch_up_window(reopened)
    assert result["analytics"]["total_messages"]["value"] == 5
    assert result["analytics"]["outbound_messages"]["value"] == 2


def test_interrupted_deletion_then_import_and_redelete_clears_the_original_copy(monkeypatch):
    from datetime import timedelta

    repositories = create_canonical_repositories("memory")
    key = commit_seed(repositories, chats=[chat("chat-1"), chat("chat-2")],
                      messages=[raw_message("erased"), raw_message("kept", "chat-2")])
    projection = repositories.projection
    projection.catch_up(ACCOUNT)
    commit_message_delta(repositories, key, sequence=1, origin="passive", message=raw_message("other", "chat-2"))
    projection.catch_up(ACCOUNT)
    start = datetime.fromisoformat("2026-07-19T10:02:00+00:00")
    instants = (start + timedelta(seconds=i) for i in count())
    retention = CreatorVaultRetention(repositories.database, clock=lambda: next(instants))
    retention.set_policy(ACCOUNT, "finite", creator_action_ref="import", finite_horizon_days=30)
    retention.delete_message(ACCOUNT, "erased")

    def stop(*args, **kwargs):
        raise RuntimeError("replay interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(projection, "_process_conversation_ids", stop)
        with pytest.raises(RuntimeError, match="replay interrupted"):
            projection.catch_up(ACCOUNT)
    with pytest.raises(RetentionPolicyError, match="message was deleted"):
        retention.import_message(ACCOUNT, action_ref="import", conversation=chat("chat-2"), message=raw_message("erased", "chat-2"))
    retention.import_message(ACCOUNT, action_ref="fresh", conversation=chat("chat-2"), message=raw_message("fresh", "chat-2"))
    retention.delete_message(ACCOUNT, "fresh")
    retention.delete_message(ACCOUNT, "erased")
    reopened = ProjectionRepository.create(projection.database.path, repositories.history)
    reopened.catch_up(ACCOUNT)
    _assert_erasure_converged(reopened)


def test_upgrade_replays_legacy_standby_deletion_on_first_unrelated_append(tmp_path, monkeypatch):
    from shutil import copyfile

    from app.persistence.database import PROJECTION_KEY_SCOPE, ProjectionsSQLite
    from app.persistence.factory import open_bridge_repositories, open_canonical_history
    from app.persistence.history import ProjectionReplayPending
    from app.persistence.migrations import CANONICAL_MIGRATIONS_DIR, MigrationRunner

    canonical_catalog = tmp_path / "canonical-catalog"
    projection_catalog = tmp_path / "projection-catalog"
    canonical_catalog.mkdir()
    projection_catalog.mkdir()
    for migration in CANONICAL_MIGRATIONS_DIR.glob("*.sql"):
        if int(migration.name[:4]) <= 28:
            copyfile(migration, canonical_catalog / migration.name)
    projection_v1 = CANONICAL_MIGRATIONS_DIR.with_name("projection_sql") / "0001_read_models.sql"
    copyfile(projection_v1, projection_catalog / projection_v1.name)

    canonical_path = tmp_path / "canonical.sqlite3"
    projection_path = tmp_path / "projections.sqlite3"
    history = open_canonical_history(canonical_path, migrations_dir=canonical_catalog)
    projected = ProjectionsSQLite(projection_path, key_scope=PROJECTION_KEY_SCOPE)
    assert MigrationRunner(projected, migrations_dir=projection_catalog).run() == [1]
    repositories = open_bridge_repositories(history, projection_path, verified_database=projected)
    legacy = repositories.projection
    key = commit_seed(repositories, chats=[chat("chat-1"), chat("chat-2")], messages=[
        raw_message("erased"), raw_message("kept", "chat-2"),
    ])
    legacy.catch_up(ACCOUNT)
    commit_message_delta(repositories, key, sequence=1, origin="passive", message=raw_message("other", "chat-2"))
    legacy.catch_up(ACCOUNT)
    assert _erased_projection_rows(legacy) == (2, 2)

    with legacy.database.read() as connection:
        legacy_standby = connection.execute(
            "SELECT projection_slot FROM projection_accounts ORDER BY read_revision DESC LIMIT 1",
        ).fetchone()[0]
    delete_conversations = legacy._delete_projection_conversations

    def rebuild_legacy_slot(connection, account, slot, conversations):
        if slot != legacy_standby:
            delete_conversations(connection, account, slot, conversations)

    CreatorVaultRetention(repositories.database).delete_message(ACCOUNT, "erased")
    with pytest.raises(ProjectionReplayPending):
        legacy.message_rows(ACCOUNT, "chat-1", before=None, limit=10)
    # Legacy activation rebuilt only its build slot.
    with monkeypatch.context() as legacy_replay:
        legacy_replay.setattr(legacy, "_delete_projection_conversations", rebuild_legacy_slot)
        assert legacy.catch_up(ACCOUNT) is not None

    def assert_active_erasure(projection):
        items, _, _ = projection.message_rows(ACCOUNT, "chat-1", before=None, limit=10)
        assert items == []

    assert_active_erasure(legacy)
    assert _erased_projection_rows(legacy) == (1, 1)
    activated = legacy.active_generation(ACCOUNT)

    upgraded_history = open_canonical_history(canonical_path)
    upgraded_repositories = open_bridge_repositories(upgraded_history, projection_path)
    upgraded = upgraded_repositories.projection
    with upgraded.database.read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 6
    assert upgraded.active_generation(ACCOUNT) == activated
    assert_active_erasure(upgraded)
    assert _erased_projection_rows(upgraded) == (1, 1)
    assert upgraded.catch_up(ACCOUNT) is None

    commit_message_delta(upgraded_repositories, key, sequence=2, origin="passive",
                         message=raw_message("unrelated", "chat-2"))
    assert_active_erasure(upgraded)
    result = catch_up_window(upgraded)
    assert result is not None
    assert_active_erasure(upgraded)
    assert _erased_projection_rows(upgraded) == (0, 0)
    assert result["analytics"]["total_messages"]["value"] == 3


def observe_message_batches(monkeypatch, observe):
    execute = _TrackedConnection.executemany

    def track(connection, sql, rows):
        if sql.lstrip().startswith("INSERT INTO projection_messages"):
            rows = list(rows)
            observe(rows)
        return execute(connection, sql, rows)

    monkeypatch.setattr(_TrackedConnection, "executemany", track)


def test_incremental_projection_touches_only_changed_conversation_and_recovery_is_idempotent(monkeypatch) -> None:
    repositories = create_canonical_repositories("memory")
    key = commit_seed(
        repositories,
        chats=[chat("chat-1"), chat("chat-2")],
        messages=[raw_message("message-1", "chat-1"), raw_message("message-2", "chat-2")],
    )
    first = catch_up_window(repositories.projection)
    assert first is not None
    first_generation = repositories.projection.active_generation(ACCOUNT)
    assert first_generation is not None
    touched = set()
    project = repositories.projection._project_conversation_entities

    def track(canonical, derived, account, slot, conversation_ids, **kwargs):
        touched.update(conversation_ids)
        return project(canonical, derived, account, slot, conversation_ids, **kwargs)

    monkeypatch.setattr(repositories.projection, "_project_conversation_entities", track)
    commit_message_delta(
        repositories,
        key,
        sequence=1,
        origin="passive",
        message=raw_message("message-3", "chat-1"),
    )

    def activations():
        with repositories.database.read() as connection:
            return [tuple(row) for row in connection.execute(
                """SELECT target_canonical_revision,state FROM projection_activation_intents
                    WHERE creator_account_id=? ORDER BY target_canonical_revision""", (ACCOUNT,))]

    def stop(*args, **kwargs):
        raise InterruptedError

    # Stop after the projection file committed but before canonical activation/broadcast.
    # Restart recovery must activate the same generation.
    with monkeypatch.context() as stopped:
        stopped.setattr(repositories.projection, "_activate_committed_projection", stop)
        with pytest.raises(InterruptedError):
            repositories.projection.catch_up(ACCOUNT)
    assert touched == {"chat-1"}
    with repositories.projection_database.read() as connection:
        account = connection.execute(
            """SELECT generation_id,projected_revision,read_revision,generated_at
               FROM projection_accounts
              WHERE creator_account_id=? ORDER BY read_revision DESC LIMIT 1""",
            (ACCOUNT,),
        ).fetchone()
        log = connection.execute(
            """SELECT change_kind,touched_conversations_json
               FROM projection_change_log WHERE creator_account_id=?
               ORDER BY read_revision DESC LIMIT 1""",
            (ACCOUNT,),
        ).fetchone()
        log_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM projection_change_log WHERE creator_account_id=?",
                (ACCOUNT,),
            ).fetchone()[0]
        )
    assert log[0] == "incremental"
    assert json.loads(log[1]) == {"conversation_ids": ["chat-1"], "count": 1}
    assert account[0] != first_generation["generation_id"]
    assert activations() == [(first_generation["projected_revision"], "activated"), (account[1], "pending")]

    # The newer slot is durable but not canonically active. Every external read
    # continues to serve the complete prior generation during the crash gap.
    assert repositories.projection.active_generation(ACCOUNT) == first_generation
    assert repositories.projection.conversation_exists(ACCOUNT, "chat-1")
    prior_items, _, prior_page = repositories.projection.message_rows(
        ACCOUNT, "chat-1", before=None, limit=10
    )
    assert [item["message_id"] for item in prior_items] == ["message-1"]
    assert prior_page["generation_id"] == first_generation["generation_id"]
    prior = repositories.projection.window_snapshot(ACCOUNT)
    assert prior["view_revision"] == first_generation["read_revision"]
    assert prior["projection"]["status"] == "pending"
    assert prior["analytics"]["total_messages"]["value"] == 2

    recovered = catch_up_window(repositories.projection)
    assert recovered is not None
    with repositories.projection_database.read() as connection:
        recovered_account = connection.execute(
            """SELECT generation_id,projected_revision,read_revision
               FROM projection_accounts
              WHERE creator_account_id=? AND generation_id=?""",
            (ACCOUNT, account[0]),
        ).fetchone()
        assert int(
            connection.execute(
                "SELECT COUNT(*) FROM projection_change_log WHERE creator_account_id=?",
                (ACCOUNT,),
            ).fetchone()[0]
        ) == log_count
    assert tuple(recovered_account) == tuple(account[:3])
    assert activations() == [(account[1], "activated")]
    assert recovered["view_revision"] == int(account[2])
    items, _, visible_generation = repositories.projection.message_rows(
        ACCOUNT, "chat-1", before=None, limit=10
    )
    assert [item["message_id"] for item in items] == ["message-1", "message-3"]
    assert visible_generation["generation_id"] == str(account[0])


def test_projection_slots_alternate_and_replay_lagging_work() -> None:
    repositories = create_canonical_repositories("memory")

    def slot_for(generation_id: str) -> int:
        with repositories.projection_database.read() as connection:
            row = connection.execute(
                """SELECT projection_slot FROM projection_accounts
                    WHERE creator_account_id=? AND generation_id=?""",
                (ACCOUNT, generation_id),
            ).fetchone()
        assert row is not None
        return int(row[0])

    key = commit_seed(
        repositories,
        chats=[chat("chat-1"), chat("chat-2")],
        messages=[raw_message("message-1", "chat-1"), raw_message("message-2", "chat-2")],
    )
    assert repositories.projection.catch_up(ACCOUNT) is not None
    first = repositories.projection.active_generation(ACCOUNT)
    assert first is not None
    first_slot = slot_for(first["generation_id"])

    commit_message_delta(
        repositories,
        key,
        sequence=1,
        origin="passive",
        message=raw_message("message-3", "chat-1"),
    )
    assert repositories.projection.catch_up(ACCOUNT) is not None
    second = repositories.projection.active_generation(ACCOUNT)
    assert second is not None
    second_slot = slot_for(second["generation_id"])

    commit_message_delta(
        repositories,
        key,
        sequence=2,
        origin="signer",
        message=raw_message("message-4", "chat-2"),
    )
    assert repositories.projection.catch_up(ACCOUNT) is not None
    third = repositories.projection.active_generation(ACCOUNT)
    assert third is not None
    third_slot = slot_for(third["generation_id"])

    with repositories.projection_database.read() as connection:
        assert int(
            connection.execute(
                "SELECT COUNT(*) FROM projection_accounts WHERE creator_account_id=?",
                (ACCOUNT,),
            ).fetchone()[0]
        ) == 2
        counts = {
            int(row[0]): int(row[1])
            for row in connection.execute(
                """SELECT projection_slot,COUNT(*) FROM projection_messages
                    WHERE creator_account_id=? GROUP BY projection_slot""",
                (ACCOUNT,),
            )
        }
    assert first_slot == third_slot
    assert second_slot != third_slot
    assert counts[third_slot] == 4
    assert counts[second_slot] == 3

    chat_one, _, _ = repositories.projection.message_rows(
        ACCOUNT, "chat-1", before=None, limit=10
    )
    chat_two, _, _ = repositories.projection.message_rows(
        ACCOUNT, "chat-2", before=None, limit=10
    )
    assert {item["message_id"] for item in chat_one} == {"message-1", "message-3"}
    assert {item["message_id"] for item in chat_two} == {"message-2", "message-4"}


def test_projection_slots_are_account_partitioned() -> None:
    other_account = "projection-account-2"
    repositories = create_canonical_repositories("memory")
    first_key = commit_seed(
        repositories,
        messages=[raw_message("shared-message")],
    )
    commit_seed(
        repositories,
        messages=[raw_message("shared-message")],
        stream_id=UUID("30000000-0000-4000-8000-000000000099"),
        account_id=other_account,
    )
    assert repositories.projection.catch_up(ACCOUNT) is not None
    assert repositories.projection.catch_up(other_account) is not None

    commit_message_delta(
        repositories,
        first_key,
        sequence=1,
        origin="passive",
        message=raw_message("account-one-only"),
    )
    assert repositories.projection.catch_up(ACCOUNT) is not None

    first_items, _, _ = repositories.projection.message_rows(
        ACCOUNT, "chat-1", before=None, limit=10
    )
    second_items, _, _ = repositories.projection.message_rows(
        other_account, "chat-1", before=None, limit=10
    )
    assert {item["message_id"] for item in first_items} == {
        "shared-message",
        "account-one-only",
    }
    assert [item["message_id"] for item in second_items] == ["shared-message"]
    with repositories.projection_database.read() as connection:
        slot_counts = {
            str(row[0]): int(row[1])
            for row in connection.execute(
                """SELECT creator_account_id,COUNT(*) FROM projection_accounts
                    GROUP BY creator_account_id"""
            )
        }
    assert slot_counts == {ACCOUNT: 2, other_account: 2}


def test_reseed_keeps_prior_slot_readable_until_recovery_activation(monkeypatch) -> None:
    repositories = create_canonical_repositories("memory")
    commit_seed(repositories, messages=[raw_message("message-1")])
    assert repositories.projection.catch_up(ACCOUNT) is not None
    prior_generation = repositories.projection.active_generation(ACCOUNT)
    assert prior_generation is not None

    commit_seed(
        repositories,
        messages=[raw_message("message-1"), raw_message("message-2")],
        stream_id=UUID("30000000-0000-4000-8000-000000000088"),
    )
    with repositories.database.transaction() as connection:
        CreatorVaultRetention._queue_reseed(connection, ACCOUNT, "2026-07-19T10:02:00Z")

    def stop(*args, **kwargs):
        raise RuntimeError("before activation")

    with monkeypatch.context() as fault:
        fault.setattr(repositories.projection, "_activate_committed_projection", stop)
        with pytest.raises(RuntimeError, match="before activation"):
            repositories.projection.catch_up(ACCOUNT)
    with repositories.projection_database.read() as connection:
        candidate = connection.execute(
            "SELECT generation_id FROM projection_accounts ORDER BY read_revision DESC LIMIT 1"
        ).fetchone()[0]
    assert candidate != prior_generation["generation_id"]

    assert repositories.projection.active_generation(ACCOUNT) == prior_generation
    prior_items, _, prior_page = repositories.projection.message_rows(
        ACCOUNT, "chat-1", before=None, limit=10
    )
    assert [item["message_id"] for item in prior_items] == ["message-1"]
    assert prior_page["generation_id"] == prior_generation["generation_id"]

    assert repositories.projection.catch_up(ACCOUNT) is not None
    reseed_generation = repositories.projection.active_generation(ACCOUNT)
    assert reseed_generation["generation_id"] == candidate
    current_items, _, current_page = repositories.projection.message_rows(
        ACCOUNT, "chat-1", before=None, limit=10
    )
    assert {item["message_id"] for item in current_items} == {"message-1", "message-2"}
    assert current_page["generation_id"] == reseed_generation["generation_id"]
    with repositories.projection_database.read() as connection:
        assert int(
            connection.execute(
                "SELECT COUNT(*) FROM projection_accounts WHERE creator_account_id=?",
                (ACCOUNT,),
            ).fetchone()[0]
        ) == 2


def _pending_scoped_erasure():
    repositories = create_canonical_repositories("memory")
    key = commit_seed(repositories, chats=[chat("chat-1"), chat("chat-2")], messages=[
        raw_message("erased"), raw_message("kept", "chat-2"),
    ])
    projection = repositories.projection
    projection.catch_up(ACCOUNT)
    commit_message_delta(repositories, key, sequence=1, origin="passive", message=raw_message("other", "chat-2"))
    projection.catch_up(ACCOUNT)
    CreatorVaultRetention(repositories.database).delete_message(ACCOUNT, "erased")
    return repositories, key


def _erased_projection_rows(projection):
    with projection.database.read() as connection:
        return tuple(connection.execute(sql, (ACCOUNT, "erased")).fetchone()[0] for sql in (
            "SELECT COUNT(*) FROM projection_messages WHERE creator_account_id=? AND message_id=?",
            "SELECT COUNT(*) FROM conversation_summaries WHERE creator_account_id=? AND json_extract(document_json,'$.latest_message.message_id')=?",
        ))


def _assert_erasure_converged(projection):
    assert _erased_projection_rows(projection) == (0, 0)
    snapshot = projection.window_snapshot(ACCOUNT)
    assert [row["conversation_id"] for row in snapshot["conversations"]] == ["chat-2", "chat-1"]
    assert snapshot["analytics"]["total_messages"]["value"] == 2
    assert snapshot["projection"]["status"] == "current"


def test_scoped_erasure_clears_both_slots_and_the_standby_replays(monkeypatch):
    repositories, key = _pending_scoped_erasure()
    projection = repositories.projection
    assert _erased_projection_rows(projection) == (2, 2)
    projection.catch_up(ACCOUNT)
    _assert_erasure_converged(projection)

    rebuilt = []
    original = projection._process_conversation_ids

    def observe(canonical, derived, account, slot, ids, rebuild_ids, **kwargs):
        rebuilt.extend(rebuild_ids)
        return original(canonical, derived, account, slot, ids, rebuild_ids, **kwargs)

    monkeypatch.setattr(projection, "_process_conversation_ids", observe)
    commit_message_delta(repositories, key, sequence=2, origin="passive", message=raw_message("next", "chat-2"))
    projection.catch_up(ACCOUNT)
    assert rebuilt == ["chat-2"]
    assert _erased_projection_rows(projection) == (0, 0)
    assert projection.window_snapshot(ACCOUNT)["analytics"]["total_messages"]["value"] == 3


@pytest.mark.parametrize("phase", [
    "intent", "before_projection_commit", "after_projection_commit", "before_activation", "after_activation",
])
def test_scoped_erasure_converges_after_commit_boundary_failures(monkeypatch, phase):
    from contextlib import contextmanager

    repositories, _ = _pending_scoped_erasure()
    projection = repositories.projection

    def interrupted(*args, **kwargs):
        raise RuntimeError("replay interrupted")

    with monkeypatch.context() as fault:
        if phase == "intent":
            intent = projection._ensure_activation_intent

            def after_intent(*args, **kwargs):
                intent(*args, **kwargs)
                interrupted()

            fault.setattr(projection, "_ensure_activation_intent", after_intent)
        elif phase in {"before_projection_commit", "after_projection_commit"}:
            transaction = projection.database.transaction

            @contextmanager
            def at_projection_commit(*args, **kwargs):
                with transaction(*args, **kwargs) as connection:
                    yield connection
                    if phase == "before_projection_commit":
                        interrupted()
                interrupted()

            fault.setattr(projection.database, "transaction", at_projection_commit)
        elif phase == "before_activation":
            fault.setattr(projection, "_activate_committed_projection", interrupted)
        else:
            activate = projection._activate_committed_projection

            def after_activation(*args, **kwargs):
                activate(*args, **kwargs)
                interrupted()

            fault.setattr(projection, "_activate_committed_projection", after_activation)
        with pytest.raises(RuntimeError, match="replay interrupted"):
            projection.catch_up(ACCOUNT)

    reopened = ProjectionRepository.create(projection.database.path, repositories.history)
    if phase in {"intent", "before_projection_commit"}:
        assert _erased_projection_rows(reopened) == (2, 2)
    else:
        assert _erased_projection_rows(reopened) == (0, 0)
    if phase != "after_activation":
        with pytest.raises(LookupError, match="projection_unavailable"):
            reopened.message_rows(ACCOUNT, "chat-1", before=None, limit=10)
    reopened.catch_up(ACCOUNT)
    _assert_erasure_converged(reopened)


def test_recovery_rebuilds_an_unactivated_deletion_slot_that_still_holds_the_row(monkeypatch):
    repositories, _ = _pending_scoped_erasure()
    projection = repositories.projection
    with projection.database.read() as connection:
        message = tuple(connection.execute(
            "SELECT * FROM projection_messages WHERE creator_account_id=? AND message_id=? LIMIT 1",
            (ACCOUNT, "erased"),
        ).fetchone())

    def interrupted(*args, **kwargs):
        raise RuntimeError("replay interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(projection, "_activate_committed_projection", interrupted)
        with pytest.raises(RuntimeError, match="replay interrupted"):
            projection.catch_up(ACCOUNT)
    with projection.database.transaction() as connection:
        generation, slot = connection.execute(
            "SELECT generation_id,projection_slot FROM projection_accounts ORDER BY read_revision DESC LIMIT 1",
        ).fetchone()
        connection.execute("INSERT INTO projection_messages VALUES (?,?,?,?,?,?,?,?)", (message[0], slot, *message[2:]))

    reopened = ProjectionRepository.create(projection.database.path, repositories.history)
    activate = reopened._activate_committed_projection

    def verify_erasure(*args, **kwargs):
        assert _erased_projection_rows(reopened) == (0, 0)
        return activate(*args, **kwargs)

    monkeypatch.setattr(reopened, "_activate_committed_projection", verify_erasure)
    reopened.catch_up(ACCOUNT)
    assert reopened.active_generation(ACCOUNT)["generation_id"] != generation
    _assert_erasure_converged(reopened)


def test_manager_start_resumes_durable_projection_work_without_new_ingest() -> None:
    repositories = create_canonical_repositories("memory")
    commit_seed(repositories, messages=[raw_message("message-1")])
    assert repositories.projection.pending_accounts() == [ACCOUNT]
    manager = InMemoryTransportManager(repositories)

    async def exercise() -> None:
        await manager.start()
        task = manager._projection_tasks.get(ACCOUNT)
        assert task is not None
        await task
        assert repositories.projection.pending_accounts() == []
        await manager.stop()

    asyncio.run(exercise())
    snapshot = repositories.projection.window_snapshot(ACCOUNT)
    assert snapshot["projection"]["status"] == "current"
    assert [item["conversation_id"] for item in snapshot["conversations"]] == ["chat-1"]


def test_manager_start_finishes_a_committed_projection_activation_intent() -> None:
    repositories = create_canonical_repositories("memory")
    commit_seed(repositories, messages=[raw_message("message-1")])
    initial = catch_up_window(repositories.projection)
    assert initial is not None
    generation = repositories.projection.active_generation(ACCOUNT)
    assert generation is not None
    with repositories.database.transaction() as connection:
        connection.execute(
            "UPDATE account_heads SET view_revision=view_revision-1 WHERE creator_account_id=?",
            (ACCOUNT,),
        )
        connection.execute(
            """UPDATE projection_activation_intents SET state='pending',
                      generation_id=NULL,activated_view_revision=NULL,
                      projection_committed_at=NULL,activated_at=NULL
               WHERE creator_account_id=? AND target_canonical_revision=?""",
            (ACCOUNT, generation["projected_revision"]),
        )
    assert repositories.projection.pending_accounts() == [ACCOUNT]
    manager = InMemoryTransportManager(repositories)

    async def exercise() -> None:
        await manager.start()
        task = manager._projection_tasks.get(ACCOUNT)
        assert task is not None
        await task
        await manager.stop()

    asyncio.run(exercise())
    assert repositories.projection.pending_accounts() == []
    assert repositories.projection.active_generation(ACCOUNT) == generation
    assert repositories.projection.window_snapshot(ACCOUNT)["view_revision"] == initial["view_revision"]


def test_background_projection_keeps_previous_generation_readable(monkeypatch) -> None:
    repositories = create_canonical_repositories("memory")
    key = commit_seed(repositories, messages=[raw_message("message-1")])
    initial = catch_up_window(repositories.projection)
    assert initial is not None
    commit_message_delta(
        repositories,
        key,
        sequence=1,
        origin="passive",
        message=raw_message("message-2"),
    )
    entered = threading.Event()
    release = threading.Event()

    def block(rows):
        if rows:
            entered.set()
            assert release.wait(10)

    observe_message_batches(monkeypatch, block)
    manager = InMemoryTransportManager(repositories)

    async def exercise() -> None:
        task = manager.schedule_projection(ACCOUNT)
        assert await asyncio.to_thread(entered.wait, TEST_WAIT_SECONDS)
        await asyncio.sleep(0)
        old_items, _, old_generation = repositories.projection.message_rows(
            ACCOUNT, "chat-1", before=None, limit=10
        )
        assert [item["message_id"] for item in old_items] == ["message-1"]
        assert old_generation["read_revision"] == initial["view_revision"]
        release.set()
        await task

    try:
        asyncio.run(exercise())
    finally:
        release.set()
    new_items, _, new_generation = repositories.projection.message_rows(
        ACCOUNT, "chat-1", before=None, limit=10
    )
    assert [item["message_id"] for item in new_items] == ["message-1", "message-2"]
    assert new_generation["read_revision"] == initial["view_revision"] + 1


class _RecordingBridge:
    def __init__(self, sent: list[dict]) -> None:
        self._sent = sent

    async def send_text(self, text: str) -> None:
        self._sent.append(json.loads(text))

    async def close(self, code: int, reason: str) -> None:  # pragma: no cover - unused
        pass


def test_projection_catch_up_rebroadcasts_recovered_system_state() -> None:
    """A caught-up read model must re-emit system.state, not just state.snapshot.

    Regression for the live-canary finding: after a commit the Bridge rendered the
    freshly delivered conversations while the readiness chip stayed frozen on the
    stale bind-time "unavailable"/"degraded" value, because system.state was only
    ever sent once at bind and never refreshed when the projection recovered.
    """
    repositories = create_canonical_repositories("memory")
    key = commit_seed(repositories, messages=[raw_message("message-1")])
    assert repositories.projection.catch_up(ACCOUNT) is not None
    manager = InMemoryTransportManager(repositories)
    sent: list[dict] = []

    async def exercise() -> None:
        await manager.bind_bridge(
            _RecordingBridge(sent),
            principal_id="principal",
            creator_account_id=ACCOUNT,
            bridge_session_id=uuid4(),
        )
        # New canonical data lands; the durable read-model projection now lags.
        commit_message_delta(
            repositories,
            key,
            sequence=1,
            origin="passive",
            message=raw_message("message-2"),
        )
        sent.clear()
        # The commit handler serializes durable projection work per account.
        await manager.schedule_projection(ACCOUNT)

    asyncio.run(exercise())

    types = [message["type"] for message in sent]
    assert "state.snapshot" in types
    assert "system.state" in types
    system = next(message for message in sent if message["type"] == "system.state")
    detail = system["payload"]["detail"] or ""
    assert "projection=pending" not in detail
    assert "projection=unavailable" not in detail
    assert system["payload"]["readiness"] in {"ready", "degraded"}


class _FailingInbox:
    """An account with one shown message and a second one whose inbox work fails while `error` is set."""

    def __init__(self, monkeypatch) -> None:
        self.repositories = create_canonical_repositories("memory")
        key = commit_seed(self.repositories, messages=[raw_message("message-1")])
        assert self.repositories.projection.catch_up(ACCOUNT) is not None
        commit_message_delta(self.repositories, key, sequence=1, origin="passive", message=raw_message("message-2"))
        self.manager = InMemoryTransportManager(self.repositories)
        self.error: Exception | None = OSError("disk")
        self.attempts, self.sent = 0, []
        catch_up = self.repositories.projection.catch_up

        def attempt(account):
            self.attempts += 1
            if self.error:
                raise self.error
            return catch_up(account)

        monkeypatch.setattr(self.repositories.projection, "catch_up", attempt)

    async def open_page(self) -> None:
        await self.manager.bind_bridge(_RecordingBridge(self.sent), principal_id="principal",
                                       creator_account_id=ACCOUNT, bridge_session_id=uuid4())
        self.sent.clear()

    async def fail(self) -> None:
        with pytest.raises(OSError):
            await self.manager.schedule_projection(ACCOUNT)

    @property
    def told(self) -> tuple[str, str]:
        state = self.manager.system_state_payload(ACCOUNT)
        return state["readiness"], state["processing_mode"]


def _hold_repeats(monkeypatch) -> list[tuple[float, asyncio.TimerHandle]]:
    """Record the repeats that a test starts by itself."""
    loop, repeats = asyncio.get_running_loop(), []
    call_later = loop.call_later

    def record(delay, callback, *args):
        if getattr(callback, "__func__", None) is not InMemoryTransportManager.schedule_projection:
            return call_later(delay, callback, *args)
        repeats.append((delay, call_later(TEST_WAIT_SECONDS * 10, callback, *args)))
        return repeats[-1][1]

    monkeypatch.setattr(loop, "call_later", record)
    return repeats


@pytest.mark.asyncio
async def test_failed_inbox_work_starts_again_and_the_page_hears_of_both_ends(monkeypatch) -> None:
    monkeypatch.setattr(transport, "PROJECTION_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(transport, "PROJECTION_FAILURE_QUIET_SECONDS", 0)
    inbox = _FailingInbox(monkeypatch)
    await inbox.open_page()
    await inbox.fail()
    [state] = [message["payload"] for message in inbox.sent if message["type"] == "system.state"]
    assert (state["readiness"], state["processing_mode"]) == ("unavailable", "resyncing")
    # A page that opens now gets the numbers of the last list with it.
    shown = inbox.repositories.projection.window_snapshot(ACCOUNT)
    assert shown["projection"]["status"] == "pending"
    messages = shown["analytics"]["total_messages"]
    assert messages["value"] == 1 and messages["projection_revision"] == shown["projection"]["projected_revision"]
    await wait_for_test_state(lambda: inbox.attempts > 2)
    inbox.error = None
    await wait_for_test_state(lambda: inbox.sent[-1]["payload"].get("readiness") == "degraded")
    assert inbox.sent[-2]["type"] == "state.snapshot"
    assert inbox.sent[-2]["payload"]["analytics"]["total_messages"]["value"] == 2
    assert not inbox.manager._projection_failures
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_inbox_work_repeats_at_growing_distances_and_a_message_starts_it_at_once(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    for attempt in range(1, 7):
        # Each call stands for a message that arrives before the repeat.
        await inbox.fail()
        assert inbox.attempts == attempt
        assert [repeat.cancelled() for _, repeat in repeats] == [True] * (attempt - 1) + [False]
    assert [delay for delay, _ in repeats] == [2, 4, 8, 16, 30, 30]
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_a_short_failure_of_inbox_work_is_not_told(monkeypatch) -> None:
    inbox = _FailingInbox(monkeypatch)
    _hold_repeats(monkeypatch)
    await inbox.open_page()
    await inbox.fail()
    assert not inbox.sent and inbox.told == ("degraded", "resyncing")
    inbox.manager._projection_failures[ACCOUNT].since -= 12
    assert inbox.told == ("unavailable", "resyncing")
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_a_failure_that_ends_without_new_work_is_told(monkeypatch) -> None:
    inbox = _FailingInbox(monkeypatch)
    _hold_repeats(monkeypatch)
    await inbox.open_page()
    await inbox.fail()
    inbox.error = None
    assert inbox.repositories.projection.catch_up(ACCOUNT) is not None
    await inbox.manager.schedule_projection(ACCOUNT)
    assert [message["payload"]["readiness"] for message in inbox.sent if message["type"] == "system.state"] == ["degraded"]
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_an_inbox_state_that_cannot_be_read_is_that_of_failed_work(monkeypatch) -> None:
    monkeypatch.setattr(transport, "PROJECTION_FAILURE_QUIET_SECONDS", 0)
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    await inbox.open_page()
    read = inbox.repositories.projection.state
    monkeypatch.setattr(inbox.repositories.projection, "state", Mock(side_effect=RuntimeError("state")))
    assert inbox.told == ("unavailable", "resyncing") and len(repeats) == 1
    # The work fails with its own error, and the page hears of it all the same.
    await inbox.fail()
    assert inbox.sent[-1]["payload"]["detail"] == "projection_failed" and len(repeats) == 2
    monkeypatch.setattr(inbox.repositories.projection, "state", read)
    inbox.error = None
    await inbox.manager.schedule_projection(ACCOUNT)
    assert inbox.sent[-1]["payload"]["readiness"] == "degraded"
    await inbox.manager.stop()


def _corrupt() -> sqlite3.DatabaseError:
    error = sqlite3.DatabaseError("synthetic")
    error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    return error


@pytest.mark.asyncio
async def test_a_damaged_inbox_ends_the_program_once_and_nothing_starts_its_work_again(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    inbox.error = _corrupt()
    monkeypatch.setattr(inbox.repositories.projection, "damaged", Mock(return_value=True))
    await inbox.open_page()
    told, stop = [], Mock()
    with failure_report.connected(lambda line: told.append(json.loads(line)), stop):
        for _ in range(3):
            # A deletion that waits for this work must not take it as done.
            with pytest.raises(ProjectionDamaged):
                await inbox.manager.project_committed_state(ACCOUNT)
    assert [(report["part"], report["code"], report["ends"]) for report in told] == [("inbox", "inbox_damaged", True)]
    stop.assert_called_once_with()
    assert inbox.attempts == 1 and not [repeat for _, repeat in repeats if not repeat.cancelled()]
    # The new start makes the file again before a page would hear of it.
    assert not [message for message in inbox.sent if message["type"] == "system.state"]
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_only_a_damaged_inbox_file_is_called_damaged(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    # The messages are read for the same work, and a new start doesn't make their file again.
    inbox.error, check = _corrupt(), Mock(return_value=False)
    monkeypatch.setattr(inbox.repositories.projection, "damaged", check)
    for attempt in range(1, 4):
        with pytest.raises(sqlite3.DatabaseError):
            await inbox.manager.schedule_projection(ACCOUNT)
        assert inbox.attempts == len(repeats) == attempt
    # The check reads the whole file.
    check.assert_called_once_with()
    inbox.manager._projection_failures[ACCOUNT].since -= 12
    assert inbox.manager.system_state_payload(ACCOUNT)["detail"] == "projection_failed"
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_a_list_that_cannot_be_read_is_failed_work(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    inbox.error = None
    await inbox.manager.schedule_projection(ACCOUNT)
    await inbox.open_page()
    read = inbox.repositories.projection.window_snapshot
    monkeypatch.setattr(inbox.repositories.projection, "window_snapshot", Mock(side_effect=OSError("disk")))
    for binding in inbox.manager.bridges.values():
        binding.listed = None
    for attempt in range(1, 4):
        await inbox.fail()
        assert len(repeats) == attempt
    assert not inbox.sent
    inbox.manager._projection_failures[ACCOUNT].since -= 12
    await inbox.fail()
    assert inbox.sent[-1]["payload"]["detail"] == "projection_failed"
    monkeypatch.setattr(inbox.repositories.projection, "window_snapshot", read)
    await inbox.manager.schedule_projection(ACCOUNT)
    assert [message["type"] for message in inbox.sent[-2:]] == ["state.snapshot", "system.state"]
    assert inbox.sent[-1]["payload"]["readiness"] == "degraded" and not inbox.manager._projection_failures
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_work_goes_on_as_failed_until_the_state_can_be_read(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    inbox.error = None
    await inbox.open_page()
    read = inbox.repositories.history.account_has_pending_snapshot
    monkeypatch.setattr(inbox.repositories.history, "account_has_pending_snapshot", Mock(side_effect=OSError("disk")))
    # The work itself succeeds.
    await inbox.fail()
    assert inbox.told == ("degraded", "resyncing") and repeats
    since, seen = inbox.manager._projection_failures[ACCOUNT].since, len(repeats)
    for attempt in range(1, 4):
        await inbox.fail()
        assert len(repeats) == seen + attempt and inbox.manager._projection_failures[ACCOUNT].since == since
    inbox.manager._projection_failures[ACCOUNT].since -= 12
    assert inbox.told == ("unavailable", "resyncing")
    monkeypatch.setattr(inbox.repositories.history, "account_has_pending_snapshot", read)
    await inbox.manager.schedule_projection(ACCOUNT)
    assert inbox.told == ("degraded", "realtime") and not inbox.manager._projection_failures
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_shutdown_cancels_an_idle_projection_timer(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    await inbox.fail()
    assert not inbox.manager._projection_tasks
    assert len(repeats) == 1 and not repeats[0][1].cancelled()
    await inbox.manager.stop()
    assert repeats[0][1].cancelled() and not inbox.manager._projection_failures


@pytest.mark.asyncio
async def test_closed_writer_does_not_schedule_projection_on_shutdown(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    inbox.error = transport.WriterClosed()
    with pytest.raises(transport.WriterClosed):
        await inbox.manager.schedule_projection(ACCOUNT)
    assert not repeats and not inbox.manager._projection_failures
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_failed_broadcast_keeps_the_projection_error_and_repeat(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    monkeypatch.setattr(transport, "PROJECTION_FAILURE_QUIET_SECONDS", 0)
    send = AsyncMock(side_effect=RuntimeError("offline"))
    monkeypatch.setattr(inbox.manager, "broadcast_system_state", send)
    await inbox.fail()
    send.assert_awaited_once_with(ACCOUNT)
    assert len(repeats) == 1 and not repeats[0][1].cancelled()
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_catchup_still_reaches_a_reader_without_a_readable_inbox(monkeypatch) -> None:
    inbox = _FailingInbox(monkeypatch)
    await inbox.open_page()
    monkeypatch.setattr(inbox.manager.catchup, "supported", lambda account: True)
    generation = Mock(side_effect=OSError("disk"))
    monkeypatch.setattr(inbox.manager.projection, "_active_generation", generation)
    await inbox.manager.broadcast_catchup(ACCOUNT)
    generation.assert_called()
    assert any(item["type"] == "state.delta" and item["payload"]["view_revision"] == 1 for item in inbox.sent)
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_only_unreadable_files_trigger_the_damage_check(monkeypatch) -> None:
    inbox = _FailingInbox(monkeypatch)
    check = Mock(return_value=False)
    monkeypatch.setattr(inbox.repositories.projection, "damaged", check)
    await inbox.fail()
    check.assert_not_called()
    inbox.error = _corrupt()
    with pytest.raises(sqlite3.DatabaseError):
        await inbox.manager.schedule_projection(ACCOUNT)
    check.assert_called_once_with()
    await inbox.manager.stop()


@pytest.mark.asyncio
async def test_a_stop_ends_the_repeats_of_inbox_work(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    await inbox.fail()
    entered, release = threading.Event(), threading.Event()

    def held(account):
        entered.set()
        assert release.wait(TEST_WAIT_SECONDS)
        raise OSError("disk")

    monkeypatch.setattr(inbox.repositories.projection, "catch_up", held)
    inbox.manager.schedule_projection(ACCOUNT)
    assert await asyncio.to_thread(entered.wait, TEST_WAIT_SECONDS)
    stop = asyncio.create_task(inbox.manager.stop())
    release.set()
    await stop
    # The attempt that failed during the stop left none either.
    assert all(repeat.cancelled() for _, repeat in repeats)
    assert not inbox.manager._projection_failures and not inbox.manager._projection_tasks


@pytest.mark.asyncio
async def test_a_reset_ends_the_repeats_of_inbox_work(monkeypatch) -> None:
    inbox, repeats = _FailingInbox(monkeypatch), _hold_repeats(monkeypatch)
    await inbox.fail()
    inbox.manager.reset()
    assert [repeat.cancelled() for _, repeat in repeats] == [True] and not inbox.manager._projection_failures


@pytest.mark.asyncio
async def test_a_removed_account_ends_the_repeats_of_its_inbox_work(monkeypatch) -> None:
    monkeypatch.setattr(transport, "PROJECTION_RETRY_SECONDS", 0.01)
    inbox = _FailingInbox(monkeypatch)
    inbox.error = None
    # The account's chats can't be written. Only their removal ends that.
    monkeypatch.setattr(inbox.repositories.projection, "_process_conversation_ids", Mock(side_effect=OSError("disk")))
    await inbox.fail()
    await wait_for_test_state(lambda: inbox.attempts > 2)
    CreatorVaultRetention(inbox.repositories.database).unlink(ACCOUNT)
    await wait_for_test_state(lambda: not inbox.manager._projection_failures and not inbox.manager._projection_tasks)
    assert inbox.repositories.projection.pending_accounts() == []
    assert inbox.repositories.projection.window_snapshot(ACCOUNT)["conversations"] == []


def test_schema_drifted_projection_db_is_quarantined_and_rebuilt(tmp_path) -> None:
    from app.persistence.history import ProjectionRepository

    canonical_path = tmp_path / "canonical.sqlite3"
    projection_path = tmp_path / "projections.sqlite3"
    repositories = create_canonical_repositories(
        "sqlite",
        canonical_path=canonical_path,
        projection_path=projection_path,
    )
    with repositories.projection.database.transaction() as connection:
        connection.execute(
            "UPDATE schema_migrations SET checksum='drift' WHERE version=1"
        )

    rebuilt = ProjectionRepository.create(projection_path, repositories.history)

    assert not projection_path.read_bytes().startswith(b"SQLite format 3\x00")
    with rebuilt.database.read() as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not list(tmp_path.glob("*.quarantine*"))
    assert rebuilt.state(ACCOUNT)["status"] in {"unavailable", "current", "pending"}


@pytest.fixture
def lost_inbox(tmp_path, monkeypatch):
    """Two accounts without pending work, and an inbox file made again. Lists each full rebuild by its account."""
    before = create_canonical_repositories("memory")
    shown, rebuilt, finish = {}, [], ProjectionRepository._materialize_standby
    for account in (ACCOUNT, OTHER_ACCOUNT):
        commit_seed(before, messages=[raw_message("message-1")], account_id=account)
        assert before.projection.catch_up(account) is not None
        shown[account] = before.projection.window_snapshot(account)["conversations"]
    assert before.projection.pending_accounts() == []

    def observe(projection, connection, account, slot):
        rebuilt.append(account)
        finish(projection, connection, account, slot)

    monkeypatch.setattr(ProjectionRepository, "_materialize_standby", observe)
    yield open_bridge_repositories(before.history, tmp_path / "projections.sqlite3"), shown, rebuilt


@pytest.mark.parametrize("moment", ["whole", "process-end", "stale-snapshot"])
def test_lost_inbox_is_rebuilt_once_from_completed_work(lost_inbox, monkeypatch, moment) -> None:
    repositories, shown, rebuilt = lost_inbox
    projection = repositories.projection
    with pytest.raises(ProjectionReplayPending):
        projection.window_snapshot(ACCOUNT)
    if moment == "process-end":
        def end(*args, **options):
            raise SystemExit

        with monkeypatch.context() as patch, pytest.raises(SystemExit):
            patch.setattr(projection, "_activate_committed_projection", end)
            projection.catch_up(ACCOUNT)
    elif moment == "stale-snapshot":
        # Another run activates its result between this run's snapshot and its read of the slots.
        read = projection.database.read

        def overtaken():
            monkeypatch.setattr(projection.database, "read", read)
            assert projection.catch_up(ACCOUNT) is not None
            return read()

        monkeypatch.setattr(projection.database, "read", overtaken)
    window = catch_up_window(projection)
    assert window is not None and window["conversations"] == shown[ACCOUNT] != []
    assert projection.catch_up(ACCOUNT) is None and rebuilt == [ACCOUNT]
    with repositories.database.read() as connection:
        activated = connection.execute(
            """SELECT generation_id FROM projection_activation_intents JOIN account_heads USING(creator_account_id)
               WHERE creator_account_id=? AND state='activated' AND activated_view_revision=view_revision""",
            (ACCOUNT,),
        ).fetchall()
    generation = projection.active_generation(ACCOUNT)
    assert generation is not None and [row[0] for row in activated] == [generation["generation_id"]]


def test_open_page_receives_the_rebuilt_inbox_of_its_account(lost_inbox) -> None:
    repositories, shown, rebuilt = lost_inbox
    manager = InMemoryTransportManager(repositories)

    async def exercise() -> None:
        for count, account in enumerate((ACCOUNT, OTHER_ACCOUNT), start=1):
            sent: list[dict] = []
            await manager.bind_bridge(
                _RecordingBridge(sent),
                principal_id="principal",
                creator_account_id=account,
                bridge_session_id=uuid4(),
            )
            assert "state.snapshot" not in [message["type"] for message in sent]
            work = manager.schedule_projection(account)
            assert manager.schedule_projection(account) is work
            await work
            [snapshot] = [message["payload"] for message in sent if message["type"] == "state.snapshot"]
            assert snapshot["conversations"] == shown[account]
            assert rebuilt == [ACCOUNT, OTHER_ACCOUNT][:count]

    asyncio.run(exercise())


def run_scale_qualification(message_count: int) -> tuple[int, int, float]:
    repositories = create_canonical_repositories("memory")
    key, commit = stage_snapshot(
        repositories,
        chats=[chat("chat-1")],
        messages=[raw_message(f"message-{index:06d}") for index in range(message_count)],
    )
    max_messages = max_conversations = 0
    project = repositories.projection._project_conversation_entities

    def track(canonical, derived, account, slot, conversation_ids, **kwargs):
        nonlocal max_conversations
        max_conversations = max(max_conversations, len(conversation_ids))
        return project(canonical, derived, account, slot, conversation_ids, **kwargs)

    def batch(rows):
        nonlocal max_messages
        max_messages = max(max_messages, len(rows))

    with pytest.MonkeyPatch.context() as patch:
        observe_message_batches(patch, batch)
        patch.setattr(repositories.projection, "_project_conversation_entities", track)
        tracemalloc.start()
        started = time.monotonic()
        result = repositories.history.commit_snapshot(key, commit)
        assert result.status == "accepted"
        assert repositories.projection.catch_up(ACCOUNT) is not None
        elapsed = time.monotonic() - started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    assert max_messages <= PROJECTION_BATCH_SIZE
    assert 0 < max_conversations <= CONVERSATION_BATCH_SIZE
    with repositories.projection_database.read() as connection:
        assert [tuple(row) for row in connection.execute(
            "SELECT projection_slot,COUNT(*),SUM(sentiment='unknown') FROM projection_messages "
            "GROUP BY projection_slot ORDER BY projection_slot"
        )] == [(0, message_count, message_count), (1, message_count, message_count)]
    return max_messages, peak, elapsed


def test_ten_thousand_message_brain_path_is_bounded() -> None:
    max_batch, peak, _ = run_scale_qualification(10_000)
    assert max_batch == PROJECTION_BATCH_SIZE
    assert peak < 32 * 1024 * 1024


@pytest.mark.skipif(
    os.environ.get("RUN_BETA_QUALIFICATION") != "1",
    reason="set RUN_BETA_QUALIFICATION=1 for the 100,000-message Beta gate",
)
def test_beta_hundred_thousand_message_brain_qualification() -> None:
    max_batch, peak, elapsed = run_scale_qualification(100_000)
    assert max_batch == PROJECTION_BATCH_SIZE
    assert peak < 64 * 1024 * 1024
    assert elapsed < 120
