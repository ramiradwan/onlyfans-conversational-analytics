from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.persistence.factory import create_canonical_repositories
from app.persistence.history import InvariantViolation, StreamKey
from app.protocol import AGENT_TO_BRAIN_ADAPTER

pytestmark = [pytest.mark.ci_tier('integration')]


ACCOUNT_ID = "dev-creator-account"
INSTALLATION_ID = UUID("20000000-0000-4000-8000-000000000001")
STREAM_ID = UUID("30000000-0000-4000-8000-000000000001")
CONNECTION_ID = "10000000-0000-4000-8000-000000000001"


def message(message_type: str, payload: dict):
    return AGENT_TO_BRAIN_ADAPTER.validate_json(
        json.dumps(
            {
                "type": message_type,
                "protocol_version": "2",
                "message_id": str(uuid4()),
                "payload": payload,
            }
        )
    )


def identity(*, stream_id: UUID = STREAM_ID, snapshot_id: UUID | None = None) -> dict:
    value = {
        "connection_id": CONNECTION_ID,
        "fencing_token": "fence-test",
        "creator_account_id": ACCOUNT_ID,
        "agent_installation_id": str(INSTALLATION_ID),
        "agent_stream_id": str(stream_id),
    }
    if snapshot_id is not None:
        value["snapshot_id"] = str(snapshot_id)
    return value


def chat(chat_id: str = "chat-1") -> dict:
    return {
        "record_kind": "full",
        "chat_id": chat_id,
        "platform_user_id": f"fan-{chat_id}",
        "display_name": chat_id,
        "updated_at": "2026-07-19T10:00:00Z",
    }


def raw_message(message_id: str, chat_id: str = "chat-1", *, sent_at: str = "2026-07-19T10:00:00Z") -> dict:
    return {
        "message_id": message_id,
        "chat_id": chat_id,
        "sender_platform_user_id": f"fan-{chat_id}",
        "text": message_id,
        "sent_at": sent_at,
        "direction": "inbound",
    }


def begin(snapshot_id: UUID, *, stream_id: UUID = STREAM_ID, chunks: int = 2, chats: int = 1, messages: int = 1, coverage: int = 0):
    return message(
        "ingest.snapshot",
        {
            **identity(stream_id=stream_id, snapshot_id=snapshot_id),
            "frame_kind": "begin",
            "through_seq": 0,
            "chunk_count": chunks,
            "record_counts": {
                "chats": chats,
                "messages": messages,
                "coverage_evidence": coverage,
            },
            "max_frame_bytes": 524288,
        },
    ).payload


def chunk(snapshot_id: UUID, index: int, kind: str, records: list[dict], *, stream_id: UUID = STREAM_ID):
    return message(
        "ingest.snapshot",
        {
            **identity(stream_id=stream_id, snapshot_id=snapshot_id),
            "frame_kind": "chunk",
            "chunk_index": index,
            "entity_kind": kind,
            "records": records,
        },
    ).payload


def commit(snapshot_id: UUID, chunks: int, *, stream_id: UUID = STREAM_ID):
    return message(
        "ingest.snapshot",
        {
            **identity(stream_id=stream_id, snapshot_id=snapshot_id),
            "frame_kind": "commit",
            "chunk_count": chunks,
        },
    ).payload


def delta(
    sequence: int,
    change: dict,
    *,
    stream_id: UUID = STREAM_ID,
    origin: str = "signer",
):
    return message(
        "ingest.delta",
        {
            **identity(stream_id=stream_id),
            "event_id": str(uuid4()),
            "source_seq": sequence,
            "acquisition_origin": origin,
            "change": change,
        },
    ).payload


def commit_base_snapshot(repository, *, stream_id: UUID = STREAM_ID, chats: list[dict] | None = None, messages: list[dict] | None = None):
    chats = [chat()] if chats is None else chats
    messages = [raw_message("message-1")] if messages is None else messages
    snapshot_id = uuid4()
    key = StreamKey(ACCOUNT_ID, INSTALLATION_ID, stream_id)
    assert repository.begin_snapshot(
        key,
        begin(snapshot_id, stream_id=stream_id, chats=len(chats), messages=len(messages)),
    ).status == "accepted"
    assert repository.add_snapshot_chunk(
        key,
        chunk(snapshot_id, 0, "chat", [{"tombstone": False, "chat": item} for item in chats], stream_id=stream_id),
    ).status == "accepted"
    assert repository.add_snapshot_chunk(
        key,
        chunk(snapshot_id, 1, "message", [{"tombstone": False, "message": item} for item in messages], stream_id=stream_id),
    ).status == "accepted"
    result = repository.commit_snapshot(key, commit(snapshot_id, 2, stream_id=stream_id))
    assert result.status == "accepted"
    return key, snapshot_id


def authorize_history(history, **changes) -> None:
    authorized = history.update_history_settings(
        ACCOUNT_ID,
        expected_revision=0,
        values={
            "consent_policy_version": "history-consent-v1",
            "consent_revision": "consent-1",
            "authorized_platform_creator_id": "platform-creator-1",
            "desired_state": "running",
            "recent_window_days": 30,
            "page_size": 100,
            "pages_per_wake": 2,
            "request_interval_ms": 500,
            "retry_limit": 3,
        } | changes,
    )
    history.bind_history_config(
        ACCOUNT_ID,
        settings_revision=int(authorized["settings_revision"]),
        config_revision="config-history-1",
    )
    history.mark_history_config_applied(ACCOUNT_ID, "config-history-1")


def test_real_json_chunk_timestamps_are_accepted_and_normalized_to_utc() -> None:
    payload = chunk(
        uuid4(),
        0,
        "message",
        [{"tombstone": False, "message": raw_message("message-1", sent_at="2026-07-19T12:00:00+02:00")}],
    )
    assert payload.records[0]["message"]["sent_at"] == "2026-07-19T10:00:00Z"
    with pytest.raises(Exception):
        chunk(
            uuid4(),
            0,
            "message",
            [{"tombstone": False, "message": raw_message("message-2", sent_at="2026-07-19T10:00:00")}],
        )


def test_snapshot_progress_survives_restart_and_conflicting_commit_replay_rejects(tmp_path: Path) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projection_path = tmp_path / "projections.sqlite3"
    first = create_canonical_repositories(
        "sqlite", canonical_path=canonical_path, projection_path=projection_path
    )
    snapshot_id = uuid4()
    key = StreamKey(ACCOUNT_ID, INSTALLATION_ID, STREAM_ID)
    assert first.history.begin_snapshot(key, begin(snapshot_id)).status == "accepted"
    assert first.history.add_snapshot_chunk(
        key,
        chunk(snapshot_id, 0, "chat", [{"tombstone": False, "chat": chat()}]),
    ).next_expected_chunk_index == 1

    restarted = create_canonical_repositories(
        "sqlite", canonical_path=canonical_path, projection_path=projection_path
    )
    assert restarted.history.pending_snapshot(key) == (snapshot_id, 1)
    assert restarted.history.add_snapshot_chunk(
        key,
        chunk(snapshot_id, 1, "message", [{"tombstone": False, "message": raw_message("message-1")}]),
    ).status == "accepted"
    accepted = restarted.history.commit_snapshot(key, commit(snapshot_id, 2))
    assert accepted.snapshot_committed is True
    assert restarted.history.commit_snapshot(key, commit(snapshot_id, 2)).status == "duplicate"
    conflict = restarted.history.commit_snapshot(key, commit(snapshot_id, 9))
    assert conflict.status == "rejected"
    assert conflict.code == "chunk_conflict"


def _reading(generation):
    at = "2026-07-19T10:01:00Z"
    return [dict(type="coverage.observed", evidence=dict(generation_id=generation, **item)) for item in (
        dict(type="generation.started", as_of=at, authorization_revision="consent-1"),
        dict(type="inventory.ended", observed_at=at),
        dict(type="conversation.history_started", conversation_id="chat-1", earliest_observed_at=None, observed_at=at),
        dict(type="conversation.head_reconciled", conversation_id="chat-1", reconciled_through=at),
        dict(type="generation.closed", closed_at=at),
    )]


def test_delivery_gap_is_atomic_and_later_deliveries_cannot_reinstate_stale_proof(monkeypatch):
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    key, _ = commit_base_snapshot(history)
    authorize_history(history)
    for sequence, item in enumerate(_reading(str(uuid4())), 1):
        history.commit_delta(key, delta(sequence, item))
    assert history.coverage(ACCOUNT_ID)["status"] == "complete"
    repositories.projection.catch_up(ACCOUNT_ID)
    check = uuid4()
    with history.database.transaction() as db:
        db.execute("""UPDATE message_catchup SET active_check_id=?,gap_open=0,confirmed_through=?
                       WHERE creator_account_id=?""", (str(check), "2026-07-19T10:01:00Z", ACCOUNT_ID))
    missing = delta(6, dict(type="delivery.gap", reason="expired", discard_coverage_through_seq=13),
                    origin="passive")
    second = delta(7, dict(type="delivery.gap", reason="expired", discard_coverage_through_seq=7))
    assert history.commit_delta(key, second).status == "gap"

    def interrupt(*args):
        raise RuntimeError("interrupted before checkpoint")

    with monkeypatch.context() as patch:
        patch.setattr(history, "_advance_checkpoint", interrupt)
        with pytest.raises(RuntimeError, match="interrupted before checkpoint"):
            history.commit_delta(key, missing)
    assert history.checkpoint(key) == 5
    assert history.coverage(ACCOUNT_ID)["status"] == "complete"
    with history.database.read() as db:
        assert db.execute("SELECT COUNT(*) FROM ingest_recovery").fetchone()[0] == 0
        assert db.execute("SELECT active_check_id FROM message_catchup").fetchone()[0] == str(check)
    assert history.commit_delta(key, missing).canonical_revision is not None
    assert history.commit_delta(key, second).canonical_revision is None
    assert history.commit_delta(key, missing).status == "duplicate"
    assert history.commit_delta(key, missing.model_copy(update={"event_id": uuid4()})).status == "rejected"
    with history.database.read() as db:
        assert tuple(db.execute("SELECT active_check_id,gap_open,confirmed_through FROM message_catchup").fetchone()) == (None, 1, None)
        assert db.execute("SELECT COUNT(*) FROM live_ingest_state").fetchone()[0] == 0
        assert [tuple(row) for row in db.execute(
            "SELECT first_seq,through_seq,reason,discard_coverage_through_seq FROM ingest_recovery"
        )] == [(6, 7, "expired", 13)]
    pending = delta(8, dict(type="message.upsert", message=raw_message("next"))).model_copy(update=dict(check_id=check))
    assert history.commit_delta(key, pending).status == "accepted"
    for sequence, item in enumerate(_reading(str(uuid4())), 9):
        assert history.commit_delta(key, delta(sequence, item)).status == "accepted"
    with history.database.read() as db:
        assert {row[0] for row in db.execute("SELECT message_id FROM account_messages WHERE is_deleted=0")} == {"message-1", "next"}
        assert "check_id" not in json.loads(db.execute("SELECT event_json FROM raw_ingest_events WHERE source_seq=8").fetchone()[0])
    assert history.coverage(ACCOUNT_ID)["generation_id"] is None
    repositories.projection.catch_up(ACCOUNT_ID)
    assert repositories.projection.window_snapshot(ACCOUNT_ID)["coverage"]["status"] == "partial"
    for sequence, item in enumerate(_reading(str(uuid4())), 14):
        history.commit_delta(key, delta(sequence, item))
    assert history.coverage(ACCOUNT_ID)["status"] == "complete"


def test_delivery_gap_and_rollback_preserve_each_others_coverage_fences(tmp_path):
    def reopen():
        return create_canonical_repositories(
            "sqlite", canonical_path=tmp_path / "canonical.sqlite3", projection_path=tmp_path / "projection.sqlite3"
        ).history

    history = reopen()
    key, _ = commit_base_snapshot(history)
    authorize_history(history)

    def restore(through, discard):
        assert history.require_recovery(key, through, "rollback")
        sid = uuid4()
        start = begin(sid, chunks=0, chats=0, messages=0).model_copy(update=dict(
            through_seq=through, discard_coverage_through_seq=discard))
        assert history.begin_snapshot(key, start).status == "accepted"
        assert history.commit_snapshot(key, commit(sid, 0)).committed_source_seq == through

    restore(3, 10)
    gap = delta(4, dict(type="delivery.gap", reason="too_large", discard_coverage_through_seq=4))
    assert history.commit_delta(key, gap).status == "accepted"
    history = reopen()
    assert history.commit_delta(key, gap).status == "duplicate"
    restore(5, 5)
    for sequence, item in enumerate(_reading(str(uuid4())), 6):
        history.commit_delta(key, delta(sequence, item))
    assert history.coverage(ACCOUNT_ID)["generation_id"] is None
    assert history.coverage(ACCOUNT_ID)["status"] == "partial"


def test_restore_withdraws_proof_before_repair_and_replays_pending_events_in_order(tmp_path):
    def reopen():
        return create_canonical_repositories(
            "sqlite", canonical_path=tmp_path / "canonical.sqlite3", projection_path=tmp_path / "projection.sqlite3"
        )

    repositories = reopen()
    history = repositories.history
    key, _ = commit_base_snapshot(history)
    authorize_history(history)
    at = "2026-07-19T10:01:00Z"

    for sequence in range(1, 66):
        history.commit_delta(key, delta(sequence, dict(type="chat.upsert", chat=chat())))
    for sequence, item in enumerate(_reading(str(uuid4())), 66):
        history.commit_delta(key, delta(sequence, item))
    assert history.coverage(ACCOUNT_ID)["status"] == "complete"
    repositories.projection.catch_up(ACCOUNT_ID)
    assert repositories.projection.window_snapshot(ACCOUNT_ID)["coverage"]["status"] == "complete"
    assert history.checkpoint(key) == 70
    check = uuid4()
    with history.database.transaction() as db:
        db.execute("""UPDATE message_catchup SET active_check_id=?,gap_open=0,confirmed_through=?
                       WHERE creator_account_id=?""", (str(check), at, ACCOUNT_ID))
        db.execute("""INSERT INTO message_checks(check_id,creator_account_id,kind,epoch,granted_at,blind,lease_expires_at,state)
                      VALUES (?,?,'catch_up',1,?,0,?,'active')""", (str(check), ACCOUNT_ID, at, at))

    old, repair = uuid4(), uuid4()
    old_begin = begin(old, chunks=1, chats=0).model_copy(update=dict(through_seq=70))
    assert history.begin_snapshot(key, old_begin).status == "accepted"
    history.add_snapshot_chunk(key, chunk(old, 0, "message", [dict(tombstone=False, message=raw_message("obsolete"))]))
    assert history.require_recovery(key, 100, "rollback")
    assert not history.require_recovery(key, 100, "rollback")
    assert history.coverage(ACCOUNT_ID)["complete_as_of"] is None
    assert history.coverage(ACCOUNT_ID)["phase"] == "repairing"
    repositories.projection.catch_up(ACCOUNT_ID)
    projected = repositories.projection.window_snapshot(ACCOUNT_ID)
    assert projected["coverage"]["status"] == "partial"
    assert projected["conversations"][0]["coverage"]["boundary"] is None
    assert history.catchup.state(ACCOUNT_ID)["proven_until"] is None
    with history.database.read() as db:
        assert tuple(db.execute("SELECT first_seq,through_seq FROM ingest_recovery").fetchone()) == (71, 100)
        assert tuple(db.execute("SELECT active_check_id,gap_open,confirmed_through FROM message_catchup").fetchone()) == (None, 1, None)
        assert db.execute("SELECT state FROM message_checks").fetchone()[0] == "abandoned"
    with pytest.raises(InvariantViolation, match="outstanding repair"):
        history.commit_snapshot(key, commit(old, 1))
    start = begin(repair, chunks=1, chats=0).model_copy(update=dict(
        replaces_snapshot_id=old, through_seq=100, discard_coverage_through_seq=107))
    assert history.begin_snapshot(key, start.model_copy(update=dict(replaces_snapshot_id=uuid4()))).status == "rejected"
    for fields in (dict(through_seq=101), dict(discard_coverage_through_seq=None)):
        with pytest.raises(InvariantViolation, match="repair must cover"):
            history.begin_snapshot(key, start.model_copy(update=fields))
    assert history.pending_snapshot(key) == (old, 1)
    assert history.begin_snapshot(key, start).status == "accepted"
    assert history.begin_snapshot(key, start).status == "duplicate"
    assert history.commit_snapshot(key, commit(old, 1)).upload_missing
    with pytest.raises(InvariantViolation, match="message bodies"):
        history.add_snapshot_chunk(key, chunk(repair, 0, "message", [dict(tombstone=False, message=raw_message("bad"))]))
    history.add_snapshot_chunk(key, chunk(repair, 0, "message", [
        dict(tombstone=True, message_id="message-1", chat_id="chat-1")]))
    history = reopen().history
    assert not history.require_recovery(key, 100, "rollback")
    assert history.resume_state(key) == (70, (repair, 1))
    assert history.commit_delta(key, delta(71, dict(type="chat.upsert", chat=chat()))).status == "gap"
    assert history.commit_snapshot(key, commit(repair, 1)).committed_source_seq == 100
    history = reopen().history
    assert not history.require_recovery(key, 100, "rollback")
    assert history.resume_state(key) == (100, None)
    pending = delta(101, dict(type="message.upsert", message=raw_message("pending"))).model_copy(update=dict(check_id=check))
    assert history.commit_delta(key, pending).status == "accepted"
    assert history.commit_delta(key, pending).status == "duplicate"
    for sequence, item in enumerate(_reading(str(uuid4())), 102):
        assert history.commit_delta(key, delta(sequence, item)).status == "accepted"
    stale_check = dict(type="check.completed", generation_id=str(check), kind="catch_up",
                       final_source_seq=106, pages_read=1, counts=dict(list=1, messages=0, probes=0))
    assert history.commit_delta(key, delta(107, dict(type="coverage.observed", evidence=stale_check))).status == "accepted"
    assert history.catchup.state(ACCOUNT_ID)["proven_until"] is None
    history.commit_delta(key, delta(108, dict(type="message.upsert", message=raw_message("message-1"))))
    with history.database.read() as db:
        assert [row[0] for row in db.execute("SELECT message_id FROM account_messages WHERE is_deleted=0")] == ["pending"]
        assert db.execute("SELECT COUNT(*) FROM snapshot_message_records").fetchone()[0] == 0
        assert "check_id" not in json.loads(db.execute("SELECT event_json FROM raw_ingest_events WHERE source_seq=101").fetchone()[0])
    assert history.coverage(ACCOUNT_ID)["generation_id"] is None
    assert history.coverage(ACCOUNT_ID)["status"] == "partial"
    # A new, authorized reading that only reached the head still lacks a boundary.
    started, ended, boundary, head, closed = _reading(str(uuid4()))
    for sequence, item in enumerate((started, ended, head, closed), 109):
        history.commit_delta(key, delta(sequence, item))
    assert history.coverage(ACCOUNT_ID)["status"] == "partial"
    history.commit_delta(key, delta(113, boundary))
    assert history.coverage(ACCOUNT_ID)["status"] == "complete"


def test_a_snapshot_starts_no_reading_older_than_a_stored_one():
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    key, _ = commit_base_snapshot(history)
    authorize_history(history)

    def started(hour, name):
        return dict(type="generation.started", generation_id=name, as_of=f"2026-07-19T{hour}:00:00Z", authorization_revision="consent-1")

    def send(change):
        assert history.commit_delta(key, delta(history.checkpoint(key) + 1, change)).status == "accepted"

    def repair(evidence):
        snapshot, stream = uuid4(), uuid4()
        other = StreamKey(ACCOUNT_ID, INSTALLATION_ID, stream)
        history.begin_snapshot(other, begin(snapshot, stream_id=stream, chunks=1, chats=0, messages=0, coverage=1))
        history.add_snapshot_chunk(other, chunk(snapshot, 0, "coverage_evidence", [evidence], stream_id=stream))
        return history.commit_snapshot(other, commit(snapshot, 1, stream_id=stream)).canonical_revision

    def stored():
        with history.database.read() as db:
            return {row[0] for row in db.execute("SELECT generation_id FROM coverage_generations")}

    complete, *replaced, last, new = (str(uuid4()) for _ in range(5))
    for item in _reading(complete):
        send(item)
    for hour, name in zip((11, 12, 13), (*replaced, last)):
        send(dict(type="coverage.observed", evidence=started(hour, name)))
    assert stored() == {complete, last}
    for withdrawn in (False, True):
        if withdrawn:
            send(dict(type="delivery.gap", reason="expired", discard_coverage_through_seq=history.checkpoint(key) + 1))
            assert stored() == {last}
        for hour, name in ((11, replaced[0]), (13, str(uuid4())), (13, last)):
            assert repair(started(hour, name)) is None
        assert history.coverage(ACCOUNT_ID)["generation_id"] == (None if withdrawn else last)
    assert repair(started(14, new))
    assert history.coverage(ACCOUNT_ID)["generation_id"] == new and stored() == {new}


def test_rejected_snapshot_records_only_the_chat_with_a_different_identity() -> None:
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    commit_base_snapshot(history, chats=[chat(), chat("chat-2"), chat("chat-3")])
    stream, sid = uuid4(), uuid4()
    key = StreamKey(ACCOUNT_ID, INSTALLATION_ID, stream)
    incoming = [
        dict(chat(), display_name="renamed"),
        dict(chat("chat-2"), platform_user_id="other"),
        dict(chat("chat-3"), display_name="newer", updated_at="2026-07-19T10:01:00Z"),
    ]
    records = [dict(tombstone=False, chat=item) for item in incoming]
    history.begin_snapshot(key, begin(sid, stream_id=stream, chunks=1, chats=3, messages=0))
    history.add_snapshot_chunk(key, chunk(sid, 0, "chat", records, stream_id=stream))
    with pytest.raises(InvariantViolation, match="chat platform identity"):
        history.commit_snapshot(key, commit(sid, 1, stream_id=stream))

    with repositories.database.read() as db:
        conflicts = db.execute("SELECT entity_kind,entity_id FROM entity_conflicts").fetchall()
        assert [tuple(row) for row in conflicts] == [("chat", "chat-2")]
        chats = db.execute("SELECT chat_id,platform_user_id,display_name FROM account_chats ORDER BY chat_id")
        assert [tuple(row) for row in chats] == [
            ("chat-1", "fan-chat-1", "chat-1"),
            ("chat-2", "fan-chat-2", "chat-2"),
            ("chat-3", "fan-chat-3", "chat-3"),
        ]
        assert not db.execute("SELECT 1 FROM ingest_checkpoints WHERE agent_stream_id=?", (str(stream),)).fetchone()


def test_snapshot_commit_rejects_checkpoint_change_after_begin() -> None:
    repositories = create_canonical_repositories("memory")
    key, _ = commit_base_snapshot(repositories.history)
    snapshot_id = uuid4()
    assert repositories.history.begin_snapshot(key, begin(snapshot_id)).status == "accepted"
    repositories.history.add_snapshot_chunk(
        key, chunk(snapshot_id, 0, "chat", [{"tombstone": False, "chat": chat()}])
    )
    repositories.history.add_snapshot_chunk(
        key,
        chunk(
            snapshot_id,
            1,
            "message",
            [{"tombstone": False, "message": raw_message("message-1")}],
        ),
    )
    assert repositories.history.commit_delta(
        key, delta(1, {"type": "chat.upsert", "chat": chat()})
    ).status == "accepted"
    rejected = repositories.history.commit_snapshot(key, commit(snapshot_id, 2))
    assert (rejected.status, rejected.code, rejected.committed_source_seq) == (
        "rejected",
        "invariant_failed",
        1,
    )


def test_snapshot_chunk_kinds_must_be_monotonic() -> None:
    repositories = create_canonical_repositories("memory")
    key = StreamKey(ACCOUNT_ID, INSTALLATION_ID, STREAM_ID)
    snapshot_id = uuid4()
    repositories.history.begin_snapshot(key, begin(snapshot_id))
    assert repositories.history.add_snapshot_chunk(
        key,
        chunk(
            snapshot_id,
            0,
            "message",
            [{"tombstone": False, "message": raw_message("message-1")}],
        ),
    ).status == "accepted"
    rejected = repositories.history.add_snapshot_chunk(
        key, chunk(snapshot_id, 1, "chat", [{"tombstone": False, "chat": chat()}])
    )
    assert (rejected.status, rejected.code) == ("rejected", "invariant_failed")


def test_message_tombstone_parent_conflict_rolls_back_checkpoint() -> None:
    repositories = create_canonical_repositories("memory")
    key, _ = commit_base_snapshot(
        repositories.history,
        chats=[chat("chat-1"), chat("chat-2")],
        messages=[raw_message("message-1", "chat-1")],
    )
    with pytest.raises(InvariantViolation):
        repositories.history.commit_delta(
            key,
            delta(
                1,
                {"type": "message.delete", "message_id": "message-1", "chat_id": "chat-2"},
            ),
        )
    assert repositories.history.checkpoint(key) == 0


def test_closed_coverage_generation_replays_idempotently_in_repair_snapshot() -> None:
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    key, _ = commit_base_snapshot(history)
    authorized = history.update_history_settings(
        ACCOUNT_ID,
        expected_revision=0,
        values={
            "consent_policy_version": "history-consent-v1",
            "consent_revision": "consent-1",
            "authorized_platform_creator_id": "platform-creator-1",
            "desired_state": "running",
            "recent_window_days": 30,
            "page_size": 100,
            "pages_per_wake": 2,
            "request_interval_ms": 500,
            "retry_limit": 3,
        },
    )
    history.bind_history_config(
        ACCOUNT_ID,
        settings_revision=int(authorized["settings_revision"]),
        config_revision="config-coverage-1",
    )
    history.mark_history_config_applied(ACCOUNT_ID, "config-coverage-1")
    generation_id = str(uuid4())
    evidence = [
        {
            "type": "generation.started",
            "generation_id": generation_id,
            "as_of": "2026-07-19T10:00:00Z",
            "authorization_revision": "consent-1",
        },
        {"type": "inventory.member", "generation_id": generation_id, "conversation_id": "chat-1"},
        {"type": "inventory.ended", "generation_id": generation_id, "observed_at": "2026-07-19T10:01:00Z"},
        {
            "type": "conversation.history_started",
            "generation_id": generation_id,
            "conversation_id": "chat-1",
            "earliest_observed_at": "2026-01-01T00:00:00Z",
            "observed_at": "2026-07-19T10:02:00Z",
        },
        {
            "type": "conversation.head_reconciled",
            "generation_id": generation_id,
            "conversation_id": "chat-1",
            "reconciled_through": "2026-07-19T10:00:00Z",
        },
        {"type": "generation.closed", "generation_id": generation_id, "closed_at": "2026-07-19T10:03:00Z"},
    ]
    for sequence, item in enumerate(evidence, 1):
        result = history.commit_delta(
            key, delta(sequence, {"type": "coverage.observed", "evidence": item})
        )
        assert result.status == "accepted"
    revision_before = history.account_revision(ACCOUNT_ID)[0]
    assert history.coverage(ACCOUNT_ID)["status"] == "complete"

    repair_stream = uuid4()
    repair_key = StreamKey(ACCOUNT_ID, INSTALLATION_ID, repair_stream)
    snapshot_id = uuid4()
    assert history.begin_snapshot(
        repair_key,
        begin(snapshot_id, stream_id=repair_stream, chunks=2, chats=1, messages=0, coverage=len(evidence)),
    ).status == "accepted"
    history.add_snapshot_chunk(
        repair_key,
        chunk(snapshot_id, 0, "chat", [{"tombstone": False, "chat": chat()}], stream_id=repair_stream),
    )
    history.add_snapshot_chunk(
        repair_key,
        chunk(snapshot_id, 1, "coverage_evidence", evidence, stream_id=repair_stream),
    )
    replay = history.commit_snapshot(repair_key, commit(snapshot_id, 2, stream_id=repair_stream))
    assert replay.status == "accepted"
    assert replay.canonical_revision is None
    assert history.account_revision(ACCOUNT_ID)[0] == revision_before
    coverage = history.coverage(ACCOUNT_ID)
    assert set(coverage) == {
        "status", "phase", "generation_id", "as_of", "discovered_conversations",
        "complete_conversations", "complete_as_of", "reason",
    }


def test_snapshot_replays_a_replaced_head_before_history_and_both_views_keep_the_refusal(monkeypatch):
    from datetime import datetime, timedelta

    at = "2026-07-19T10:01:00Z"
    now = datetime.fromisoformat(at)
    monkeypatch.setattr("app.persistence.history.utc_now", lambda: now)
    repositories = create_canonical_repositories("memory")
    history, projection = repositories.history, repositories.projection
    key, _ = commit_base_snapshot(history)
    authorize_history(history)
    generation, snapshot = str(uuid4()), uuid4()
    head = {"type": "conversation.head_reconciled", "conversation_id": "chat-1", "generation_id": generation}
    evidence = [
        {"type": "generation.started", "generation_id": generation, "as_of": at, "authorization_revision": "consent-1"},
        {"type": "inventory.member", "generation_id": generation, "conversation_id": "chat-1"},
        {"type": "inventory.ended", "generation_id": generation, "observed_at": at},
        {**head, "reconciled_through": None, "unread_reason": "refused"},
        {"type": "conversation.history_started", "generation_id": generation, "conversation_id": "chat-1",
         "earliest_observed_at": at, "observed_at": at},
        {"type": "generation.closed", "generation_id": generation, "closed_at": at},
    ]
    assert history.begin_snapshot(key, begin(snapshot, chunks=1, chats=0, messages=0, coverage=len(evidence))).status == "accepted"
    assert history.add_snapshot_chunk(key, chunk(snapshot, 0, "coverage_evidence", evidence)).status == "accepted"
    assert history.commit_snapshot(key, commit(snapshot, 1)).status == "accepted"

    def check_views(reason):
        projection.catch_up(ACCOUNT_ID)
        summary = projection.window_snapshot(ACCOUNT_ID)["conversations"][0]
        page = projection.message_page(ACCOUNT_ID, "chat-1", limit=10, cursor=lambda: (None, None, None))
        assert summary["coverage"]["reason_code"] == page[3]["reason_code"] == reason

    check_views("chat_unreadable")
    history.commit_delta(key, delta(1, {"type": "coverage.observed", "evidence": {**head, "reconciled_through": at}}))
    check_views(None)
    history.commit_delta(key, delta(2, {"type": "coverage.observed", "evidence": evidence[3]}))
    check_views("chat_unreadable")
    history.commit_delta(key, delta(3, {"type": "coverage.observed", "evidence": {**head, "reconciled_through": None}}))
    check_views("head_not_reconciled")
    history.commit_delta(key, delta(4, {"type": "coverage.observed", "evidence": evidence[3]}))
    check_views("chat_unreadable")
    now += timedelta(days=91)
    expired = projection.window_snapshot(ACCOUNT_ID)["conversations"][0]["coverage"]
    assert expired["boundary"] is None and expired["reason_code"] == "chat_unreadable"
    check_views("chat_unreadable")
    history.commit_delta(key, delta(5, {"type": "coverage.observed", "evidence": {
        **head, "reconciled_through": now.isoformat(),
    }}))
    check_views("not_observed")


def test_generation_start_requires_current_applied_consent_and_config() -> None:
    repositories = create_canonical_repositories("memory")
    key, _ = commit_base_snapshot(repositories.history)
    generation_id = str(uuid4())
    with pytest.raises(InvariantViolation, match="current applied consent/config"):
        repositories.history.commit_delta(
            key,
            delta(
                1,
                {
                    "type": "coverage.observed",
                    "evidence": {
                        "type": "generation.started",
                        "generation_id": generation_id,
                        "as_of": "2026-07-19T10:00:00Z",
                        "authorization_revision": "consent-1",
                    },
                },
            ),
        )
    assert repositories.history.checkpoint(key) == 0
    assert repositories.history.coverage(ACCOUNT_ID)["status"] == "unknown"


def test_conversation_coverage_requires_inventory_end() -> None:
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    key, _ = commit_base_snapshot(history)
    authorize_history(history)
    generation = str(uuid4())
    def observed(sequence, item):
        return history.commit_delta(key, delta(sequence, {
            "type": "coverage.observed", "evidence": {"generation_id": generation, **item},
        }))
    observed(1, {"type": "generation.started", "as_of": "2026-07-19T10:00:00Z",
                 "authorization_revision": "consent-1"})
    observed(2, {"type": "inventory.member", "conversation_id": "chat-1"})
    early = {"type": "conversation.head_reconciled", "conversation_id": "chat-1",
             "reconciled_through": "2026-07-19T10:01:00Z"}
    with pytest.raises(InvariantViolation, match="conversation evidence requires inventory end"):
        observed(3, early)
    assert history.checkpoint(key) == 2
    assert history.coverage(ACCOUNT_ID)["phase"] == "discovering"
    observed(3, {"type": "inventory.ended", "observed_at": "2026-07-19T10:01:00Z"})
    assert observed(4, early).status == "accepted"
    assert history.coverage(ACCOUNT_ID)["phase"] == "backfilling"


def test_reading_closed_before_its_inventory_ended_gives_way_to_a_new_one() -> None:
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    key, _ = commit_base_snapshot(history)
    authorize_history(history)
    at = "2026-07-19T10:01:00Z"

    def observe(generation, kind, **fields):
        result = history.commit_delta(key, delta(history.checkpoint(key) + 1, {
            "type": "coverage.observed", "evidence": {"type": kind, "generation_id": generation, **fields},
        }))
        assert result.status == "accepted"
        return history.coverage(ACCOUNT_ID)

    failed, following = str(uuid4()), str(uuid4())
    for generation in (failed, following):
        observe(generation, "generation.started", as_of=at, authorization_revision="consent-1")
        assert observe(generation, "inventory.member", conversation_id="chat-1")["phase"] == "discovering"
        if generation == failed:
            closed = observe(generation, "generation.closed", closed_at=at)
            assert (closed["status"], closed["reason"]) == ("partial", "inventory_not_frozen")
    observe(following, "inventory.ended", observed_at=at)
    observe(following, "conversation.head_reconciled", conversation_id="chat-1", reconciled_through=at)
    observe(following, "conversation.history_started", conversation_id="chat-1", earliest_observed_at=None, observed_at=at)
    complete = observe(following, "generation.closed", closed_at=at)
    assert (complete["status"], complete["reason"]) == ("complete", None)


def test_new_nonmember_chat_invalidates_complete_coverage_but_retains_complete_as_of() -> None:
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    key, _ = commit_base_snapshot(history)
    authorize_history(history)
    generation_id = str(uuid4())
    evidence = [
        {
            "type": "generation.started",
            "generation_id": generation_id,
            "as_of": "2026-07-19T10:00:00Z",
            "authorization_revision": "consent-1",
        },
        {
            "type": "inventory.member",
            "generation_id": generation_id,
            "conversation_id": "chat-1",
        },
        {
            "type": "inventory.ended",
            "generation_id": generation_id,
            "observed_at": "2026-07-19T10:01:00Z",
        },
        {
            "type": "conversation.history_started",
            "generation_id": generation_id,
            "conversation_id": "chat-1",
            "earliest_observed_at": "2026-01-01T00:00:00Z",
            "observed_at": "2026-07-19T10:02:00Z",
        },
        {
            "type": "conversation.head_reconciled",
            "generation_id": generation_id,
            "conversation_id": "chat-1",
            "reconciled_through": "2026-07-19T10:00:00Z",
        },
        {
            "type": "generation.closed",
            "generation_id": generation_id,
            "closed_at": "2026-07-19T10:03:00Z",
        },
    ]
    for sequence, item in enumerate(evidence, 1):
        history.commit_delta(
            key, delta(sequence, {"type": "coverage.observed", "evidence": item})
        )
    complete = history.coverage(ACCOUNT_ID)
    assert complete["status"] == "complete"
    assert complete["complete_as_of"] == "2026-07-19T10:00:00Z"

    result = history.commit_delta(
        key,
        delta(
            len(evidence) + 1,
            {"type": "chat.upsert", "chat": chat("chat-new")},
            origin="passive",
        ),
    )
    assert result.status == "accepted"
    invalidated = history.coverage(ACCOUNT_ID)
    assert invalidated["status"] == "partial"
    assert invalidated["phase"] == "repairing"
    assert invalidated["reason"] == "conversation_evidence_missing"
    assert invalidated["discovered_conversations"] == 2
    assert invalidated["complete_conversations"] == 1
    assert invalidated["complete_as_of"] == complete["complete_as_of"]
    for sequence, item in enumerate((evidence[1], evidence[3], evidence[4]), len(evidence) + 2):
        history.commit_delta(key, delta(sequence, {
            "type": "coverage.observed", "evidence": {**item, "conversation_id": "chat-new"},
        }))
    assert history.coverage(ACCOUNT_ID) == {**complete, "discovered_conversations": 2, "complete_conversations": 2}
    with history.database.read() as c:
        assert tuple(c.execute("SELECT state,as_of,closed_at FROM coverage_generations").fetchone()) == (
            "complete", evidence[0]["as_of"], evidence[-1]["closed_at"])


def test_missing_inventory_members_are_owed_before_close_and_survive_snapshot_replay():
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    key, _ = commit_base_snapshot(history)
    authorize_history(history)
    generation = str(uuid4())

    def observe(kind, **fields):
        return history.commit_delta(key, delta(history.checkpoint(key) + 1, {
            "type": "coverage.observed", "evidence": {"type": kind, "generation_id": generation, **fields},
        }))

    at = "2026-07-19T10:01:00Z"
    observe("generation.started", as_of=at, authorization_revision="consent-1")
    observe("inventory.ended", observed_at=at)
    assert history.coverage(ACCOUNT_ID)["discovered_conversations"] == 1
    history.commit_delta(key, delta(3, {"type": "chat.upsert", "chat": chat("before-close")}))
    observe("generation.closed", closed_at=at)
    assert history.coverage(ACCOUNT_ID)["status"] == "partial"
    assert history.coverage(ACCOUNT_ID)["discovered_conversations"] == 2
    for name in ("before-close", "chat-1"):
        observe("conversation.history_started", conversation_id=name, earliest_observed_at=None, observed_at=at)
        observe("conversation.head_reconciled", conversation_id=name, reconciled_through=at)
    assert history.coverage(ACCOUNT_ID)["status"] == "complete"
    commit_base_snapshot(history, stream_id=uuid4(), chats=[chat("new-snapshot")],
                         messages=[raw_message("new-message", "new-snapshot")])
    assert history.coverage(ACCOUNT_ID)["discovered_conversations"] == 3
    assert history.coverage(ACCOUNT_ID)["status"] == "partial"
    with history.database.read() as c:
        assert tuple(c.execute("SELECT state,as_of,closed_at FROM coverage_generations").fetchone()) == ("partial", at, at)


@pytest.mark.parametrize("changes", [
    {"sender_platform_user_id": "fan-other"}, {"sent_at": "2026-07-19T10:00:01Z"}, {"direction": "outbound"},
])
def test_other_details_keep_the_first_message_with_one_mark(changes: dict) -> None:
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    key, _ = commit_base_snapshot(history)

    def stored():
        with repositories.database.read() as db:
            return [tuple(row) for row in db.execute("SELECT * FROM account_messages")]

    before = stored()
    for seq, text in enumerate(("message-1", "alternate"), 1):
        again = raw_message("message-1") | {"text": text} | changes
        assert history.commit_delta(key, delta(seq, {"type": "message.upsert", "message": again})).status == "accepted"
    assert stored() == before
    with repositories.database.read() as db:
        marks = db.execute("SELECT entity_id,reason FROM entity_conflicts").fetchall()
    assert [tuple(mark) for mark in marks] == [("message-1", "stored_version_kept")]


@pytest.mark.parametrize("snapshot", [False, True])
def test_changed_text_keeps_first_message_and_both_following_messages(monkeypatch, snapshot):
    from datetime import datetime
    from tests.test_message_observations import observation

    monkeypatch.setattr("app.persistence.history.utc_now", lambda: datetime.fromisoformat("2026-07-19T11:00:00Z"))
    repositories = create_canonical_repositories("memory")
    history, projection = repositories.history, repositories.projection
    context = {"conversation_id": "chat-1", "account_id": ACCOUNT_ID}
    first = dict(raw_message("message-1"), observation=observation(), event_kind={"context": context, "v": 1})
    key, _ = commit_base_snapshot(history, messages=[first])
    projection.catch_up(ACCOUNT_ID)

    def original():
        with repositories.database.read() as db:
            return tuple(db.execute("SELECT * FROM account_messages WHERE message_id='message-1'").fetchone()), \
                tuple(db.execute("SELECT * FROM message_observations WHERE message_id='message-1'").fetchone())

    before = original()
    edited = dict(first, text="alternate", observation=observation(media_count=3),
                  event_kind={"context": context, "v": 2})
    records = [edited, raw_message("message-2"), raw_message("message-3")]
    if snapshot:
        key, sid = commit_base_snapshot(history, stream_id=uuid4(), messages=records)
        assert history.commit_snapshot(key, commit(sid, 2, stream_id=key.agent_stream_id)).status == "duplicate"
    else:
        for seq, record in enumerate(records, 1):
            event = delta(seq, {"type": "message.upsert", "message": record})
            assert history.commit_delta(key, event).status == "accepted"
            assert history.commit_delta(key, event).status == "duplicate"
        assert history.checkpoint(key) == 3

    revision = history.account_revision(ACCOUNT_ID)
    commit_base_snapshot(history, stream_id=uuid4(), messages=[dict(edited, text="another")])
    assert history.account_revision(ACCOUNT_ID) == revision
    assert original() == before
    with repositories.database.read() as db:
        rows = db.execute("SELECT entity_id,reason,existing_hash,incoming_hash FROM entity_conflicts").fetchall()
        assert len(rows) == 1
        assert tuple(rows[0][:2]) == ("message-1", "stored_version_kept")
        assert rows[0][2] != rows[0][3]
        assert all(value.startswith("sha256:") and len(value) == 71 for value in rows[0][2:])
        assert not db.execute("SELECT 1 FROM snapshot_message_records").fetchone()
        assert not db.execute("SELECT 1 FROM raw_ingest_events WHERE event_json LIKE '%alternate%'").fetchone()

    projection.catch_up(ACCOUNT_ID)
    items, *_ = projection.message_page(ACCOUNT_ID, "chat-1", limit=3, cursor=lambda: (None, None, None))
    assert [(item["text"], item.get("stored_version_kept", False)) for item in items] == [
        ("message-1", True), ("message-2", False), ("message-3", False),
    ]


@pytest.mark.parametrize("snapshot", [False, True])
def test_only_first_mark_refreshes_the_open_page(monkeypatch, snapshot):
    from datetime import datetime

    monkeypatch.setattr("app.persistence.history.utc_now", lambda: datetime.fromisoformat("2026-07-19T11:00:00Z"))
    repositories = create_canonical_repositories("memory")
    history, projection = repositories.history, repositories.projection
    key, _ = commit_base_snapshot(history)
    projection.catch_up(ACCOUNT_ID)
    before = history.account_revision(ACCOUNT_ID)
    edited = dict(raw_message("message-1"), text="alternate")
    if snapshot:
        commit_base_snapshot(history, stream_id=uuid4(), messages=[edited])
    else:
        assert history.commit_delta(key, delta(1, {"type": "message.upsert", "message": edited})).status == "accepted"
    with repositories.database.read() as db:
        pending = db.execute("SELECT conversation_id,message_ids FROM projection_work WHERE completed_at IS NULL").fetchall()
        assert [tuple(row) for row in pending] == [("chat-1", '["message-1"]')]
    assert projection.catch_up(ACCOUNT_ID) == {"view_revision": before[1] + 1}
    page = projection.message_page(ACCOUNT_ID, "chat-1", limit=1, cursor=lambda: (None, None, None))
    assert page[0][0]["stored_version_kept"] and page[4]["projected_revision"] == before[0] + 1
    again = delta(1 if snapshot else 2, {"type": "message.upsert", "message": dict(edited, text="another")})
    result = history.commit_delta(key, again)
    assert result.status == "accepted" and result.canonical_revision is None
    assert projection.catch_up(ACCOUNT_ID) is None


def test_snapshot_does_not_acknowledge_a_disputed_body_left_in_staging():
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    commit_base_snapshot(history)
    stream, sid = uuid4(), uuid4()
    key = StreamKey(ACCOUNT_ID, INSTALLATION_ID, stream)
    edited = dict(raw_message("message-1"), text="alternate")
    history.begin_snapshot(key, begin(sid, stream_id=stream, chunks=1, chats=0))
    history.add_snapshot_chunk(key, chunk(sid, 0, "message", [dict(tombstone=False, message=edited)], stream_id=stream))
    with repositories.database.transaction() as db:
        db.execute("CREATE TRIGGER blocked BEFORE DELETE ON snapshot_message_records BEGIN SELECT RAISE(IGNORE); END")
    with pytest.raises(InvariantViolation, match="conflict was not recorded"):
        history.commit_snapshot(key, commit(sid, 1, stream_id=stream))
    assert history.checkpoint(key) is None
    with repositories.database.transaction() as db:
        assert not db.execute("SELECT 1 FROM entity_conflicts").fetchone()
        db.execute("DROP TRIGGER blocked")
    assert history.commit_snapshot(key, commit(sid, 1, stream_id=stream)).status == "accepted"


@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("kind", ["chat", "message"])
def test_tombstones_retire_marks_and_later_replays_cannot_restore_them(kind, snapshot):
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    key, _ = commit_base_snapshot(history)
    edited = {"type": "message.upsert", "message": dict(raw_message("message-1"), text="alternate")}
    assert history.commit_delta(key, delta(1, edited)).status == "accepted"
    ids = {"chat_id": "chat-1"}
    if kind == "message":
        ids["message_id"] = "message-1"
    if snapshot:
        stream, sid = uuid4(), uuid4()
        other = StreamKey(ACCOUNT_ID, INSTALLATION_ID, stream)
        history.begin_snapshot(other, begin(sid, stream_id=stream, chunks=1,
                                            chats=int(kind == "chat"), messages=int(kind == "message")))
        history.add_snapshot_chunk(other, chunk(sid, 0, kind, [{"tombstone": True, **ids}], stream_id=stream))
        assert history.commit_snapshot(other, commit(sid, 1, stream_id=stream)).status == "accepted"
    else:
        assert history.commit_delta(key, delta(2, {"type": f"{kind}.delete", **ids})).status == "accepted"
    replay = delta(2 if snapshot else 3, edited)
    assert history.commit_delta(key, replay).status == "accepted"
    with history.database.read() as db:
        assert not db.execute("SELECT 1 FROM account_messages").fetchone()
        assert not db.execute("SELECT 1 FROM entity_conflicts").fetchone()
        assert not db.execute("SELECT 1 FROM raw_ingest_events WHERE event_json LIKE '%alternate%'").fetchone()


def test_delta_entity_conflict_is_durable_and_idempotent() -> None:
    repositories = create_canonical_repositories("memory")
    key, _ = commit_base_snapshot(repositories.history, chats=[chat(), chat("chat-2")])
    conflicting = raw_message("message-1", "chat-2")
    for _ in range(2):
        with pytest.raises(InvariantViolation, match="immutable message identifier"):
            repositories.history.commit_delta(
                key,
                delta(1, {"type": "message.upsert", "message": conflicting}),
            )
    with repositories.database.read() as connection:
        rows = connection.execute(
            """SELECT entity_kind,entity_id,existing_hash,incoming_hash,source_seq,reason
               FROM entity_conflicts WHERE creator_account_id=?""",
            (ACCOUNT_ID,),
        ).fetchall()
    assert len(rows) == 1
    assert (rows[0][0], rows[0][1], rows[0][4]) == ("message", "message-1", 1)
    assert rows[0][2] != rows[0][3]
    assert "immutable message identifier" in rows[0][5]
    assert repositories.history.checkpoint(key) == 0


def test_snapshot_entity_conflict_is_durable_and_idempotent() -> None:
    repositories = create_canonical_repositories("memory")
    history = repositories.history
    commit_base_snapshot(history)
    repair_stream = uuid4()
    repair_key = StreamKey(ACCOUNT_ID, INSTALLATION_ID, repair_stream)
    snapshot_id = uuid4()
    conflicting = raw_message("message-1")
    conflicting["direction"] = "outbound"
    history.begin_snapshot(
        repair_key,
        begin(snapshot_id, stream_id=repair_stream, chats=1, messages=1),
    )
    history.add_snapshot_chunk(
        repair_key,
        chunk(
            snapshot_id,
            0,
            "chat",
            [{"tombstone": False, "chat": chat()}],
            stream_id=repair_stream,
        ),
    )
    history.add_snapshot_chunk(
        repair_key,
        chunk(
            snapshot_id,
            1,
            "message",
            [{"tombstone": False, "message": conflicting}],
            stream_id=repair_stream,
        ),
    )
    for _ in range(2):
        with pytest.raises(InvariantViolation, match="immutable message identifier"):
            history.commit_snapshot(
                repair_key, commit(snapshot_id, 2, stream_id=repair_stream)
            )
    with repositories.database.read() as connection:
        rows = connection.execute(
            """SELECT entity_kind,entity_id,source_seq FROM entity_conflicts
               WHERE creator_account_id=?""",
            (ACCOUNT_ID,),
        ).fetchall()
    assert [tuple(row) for row in rows] == [("message", "message-1", 0)]
    assert history.checkpoint(repair_key) is None
