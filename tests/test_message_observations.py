"""Synthetic protocol, transaction, retention and reply-resolution checks."""

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.analytics.evidence_context import read_reply_target
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.persistence import sqlite_api
from app.persistence.factory import create_canonical_repositories
from app.persistence.retention import CreatorVaultRetention
from tests.test_durable_ingestion import ACCOUNT, commit_seed, delta, identity, payload

pytestmark = [pytest.mark.ci_tier("integration")]
NOW = datetime(2026, 7, 19, 12, tzinfo=timezone.utc)
LOCATION = {"conversation_id": "chat-1", "message_id": "message-1"}


def observation(**values):
    return {
        "v": 1, "sources": ["authenticated-history"], "basis": "participant", "media_count": 0,
        "is_from_queue": False, "changed_at": "2026-07-19T10:01:00.000Z",
        "reply": ["ref", "target"], **values,
    }


def document(seq, **fields):
    event = delta(seq, uuid4()).model_dump(mode="json")
    event["change"]["message"].update(fields)
    if (fields.get("observation") or {}).get("sources") == ["authenticated-history"]:
        event["acquisition_origin"] = "signer"
    return event


@pytest.mark.parametrize("invalid", [
    None, observation(v=True), observation(v=2), observation(media_count=True),
    observation(media_count=2**31), observation(is_from_queue=0), observation(sources=[]),
    observation(sources=["passive-history", "authenticated-history"]),
    observation(sources=["passive-message"] * 2), observation(sources=["unknown"]),
    observation(basis="peer"), observation(changed_at="2026-07-19T10:01:00Z"),
    observation(changed_at="2026-02-31T10:01:00.000Z"), observation(changed_at="0000-01-01T00:00:00.000Z"),
    observation(changed_at="2026-07-19T10:01:00.000+00:00"), observation(receipt={}),
    observation(reply=["ref"]), observation(reply=["ref", "message-1"]),
    observation(reply=["ref", "x" * 201]), observation(reply=["ref", "x y"]),
    observation(reply=["ref", {"id": "target"}]), observation(reply=["null", "target"]),
    observation(reply=["missing"]),
])
def test_observation_closed_protocol(invalid):
    with pytest.raises(ValueError):
        payload("ingest.delta", document(11, observation=invalid))


@pytest.mark.parametrize("origin,sources", [
    ("passive", ["authenticated-history"]), ("signer", ["passive-message"]),
    ("passive", ["passive-history", "passive-message"]),
])
def test_delta_origin_must_match_one_source(origin, sources):
    with pytest.raises(ValueError):
        payload("ingest.delta", dict(document(11, observation=observation(sources=sources)), acquisition_origin=origin))


@pytest.fixture
def history(tmp_path):
    repos = create_canonical_repositories("sqlite", canonical_path=tmp_path / "canonical.sqlite3")
    try:
        yield repos.history, commit_seed(repos.history)
    finally:
        if repos.temporary_directory is not None:
            repos.temporary_directory.cleanup()


def send(history, seq, **fields):
    repo, key = history
    result = repo.commit_delta(key, payload("ingest.delta", document(seq, **fields)))
    assert result.status == "accepted"
    return result.canonical_revision


def snapshot(history, seq, **fields):
    repo, key = history
    common = identity(uuid4())
    message = document(seq, **fields)["change"]["message"]
    begin = payload("ingest.snapshot", dict(**common, frame_kind="begin", through_seq=seq,
        chunk_count=1, record_counts=dict(chats=0, messages=1, coverage_evidence=0), max_frame_bytes=524288))
    chunk = payload("ingest.snapshot", dict(**common, frame_kind="chunk", chunk_index=0,
        entity_kind="message", records=[dict(tombstone=False, message=message)]))
    commit = payload("ingest.snapshot", dict(**common, frame_kind="commit", chunk_count=1))
    assert repo.begin_snapshot(key, begin).status == "accepted"
    assert repo.add_snapshot_chunk(key, chunk).status == "accepted"
    result = repo.commit_snapshot(key, commit)
    assert result.status == "accepted"
    return result.canonical_revision


def stored(history):
    with history[0].database.read() as db:
        row = db.execute("SELECT observation_json,recorded_at FROM message_observations").fetchone()
        return (json.loads(row[0]), row[1]) if row else None


def current_text_inputs(history):
    with history[0].database.read() as db:
        return tuple(db.execute("""
            SELECT h.canonical_revision,t.token,m.content_hash,m.winning_source_seq,m.updated_at,
                   (SELECT count(*) FROM projection_work), (SELECT count(*) FROM account_messages)
            FROM account_messages m JOIN account_heads h USING (creator_account_id)
            JOIN analytics_source_tokens t USING (creator_account_id)
        """).fetchone())


def resolve(history, *, account=ACCOUNT, location=LOCATION, now=NOW):
    with history[0].database.read_snapshot() as db:
        return read_reply_target(db, account, location, QuestionBudget(QuestionLimits(max_records=5)), now=now)


@pytest.mark.parametrize("first,second", [(send, snapshot), (snapshot, send)])
@pytest.mark.parametrize("reverse", [True, False])
def test_sparse_enrichment_commutes_without_text_work(history, first, second, reverse):
    sparse = observation(sources=["passive-message"], basis="page", reply=["absent"],
                         media_count="unsupported", is_from_queue="null", changed_at="unavailable")
    rich = observation(reply=["ref", "x" * 200])
    a, b = (sparse, rich) if reverse else (rich, sparse)
    assert first(history, 11, observation=a)
    before = current_text_inputs(history)
    assert second(history, 12, observation=b) is None
    evidence, recorded = stored(history)
    assert evidence == {**rich, "sources": ["authenticated-history", "passive-message"]}
    assert evidence["is_from_queue"] is False
    assert type(evidence["media_count"]) is int
    assert first(history, 13, observation=a) is None
    assert second(history, 14) is None
    assert stored(history) == (evidence, recorded)
    assert current_text_inputs(history) == before


def test_conflicts_are_sticky_and_cannot_override_content(history):
    send(history, 11)
    send(history, 12, observation=observation())
    send(history, 13, text="different", observation=observation(reply=["ref", "elsewhere"]))
    assert stored(history)[0] == observation()
    before = current_text_inputs(history)
    snapshot(history, 14, observation=observation(reply=["ref", "elsewhere"], media_count=2,
        is_from_queue=True, changed_at="2026-07-19T10:03:00.000Z"))
    send(history, 15, observation=observation())
    assert stored(history)[0] == observation(reply=["conflict"], media_count="conflict",
        is_from_queue="conflict", changed_at="conflict")
    assert current_text_inputs(history) == before
    send(history, 16, message_id="target")
    assert resolve(history) is None


def test_observation_write_failure_rolls_back_message_and_checkpoint(history):
    repo, key = history
    with repo.database.transaction() as db:
        db.execute("""CREATE TRIGGER interrupt_observation BEFORE INSERT ON message_observations
                      BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    event = document(11, observation=observation())
    frame = payload("ingest.delta", event)
    with pytest.raises(sqlite_api.IntegrityError, match="interrupted"):
        repo.commit_delta(key, frame)
    assert repo.checkpoint(key) == 10
    with repo.database.transaction() as db:
        assert not db.execute("SELECT 1 FROM account_messages").fetchone()
        db.execute("DROP TRIGGER interrupt_observation")
    assert repo.commit_delta(key, frame).status == "accepted"
    assert repo.commit_delta(key, frame).status == "duplicate"
    event["change"]["message"]["observation"]["reply"] = ["ref", "another"]
    assert repo.commit_delta(key, payload("ingest.delta", event)).status == "rejected"
    assert stored(history)[0] == observation()


@pytest.mark.parametrize("ingest", [send, snapshot])
def test_changed_time_alone_does_not_mark_the_message(history, ingest):
    send(history, 11, observation=observation())
    with history[0].database.transaction() as db:
        db.execute("UPDATE account_messages SET upstream_updated_at='2026-07-19T10:01:00Z'")
    assert ingest(history, 12, observation=observation(changed_at="2026-07-19T10:02:00.000Z")) is None
    with history[0].database.read() as db:
        assert not db.execute("SELECT 1 FROM entity_conflicts").fetchone()
    assert stored(history)[0]["changed_at"] == "conflict"


def test_distinct_missing_states_and_opaque_targets(history):
    send(history, 11, observation=observation(reply=["null-id"]))
    snapshot(history, 12, observation=observation(reply=["no-id"]))
    assert stored(history)[0]["reply"] == ["null-id"]
    send(history, 13, observation=observation(reply=["ref", "null"]))
    snapshot(history, 14, observation=observation(reply=["unsupported"]))
    assert stored(history)[0]["reply"] == ["ref", "null"]
    send(history, 15, message_id="null")
    assert resolve(history).location.message_id == "null"


def test_direct_target_must_be_live_and_independently_present(history):
    repo, key = history
    send(history, 11, observation=observation())
    assert resolve(history) is None
    assert current_text_inputs(history)[-1] == 1
    snapshot(history, 12, message_id="target", sent_at="2026-07-19T09:00:00Z")
    assert resolve(history).location.message_id == "target"
    assert resolve(history, account="other") is None
    assert resolve(history, location={**LOCATION, "conversation_id": "other"}) is None
    assert resolve(history, now=NOW + timedelta(days=90)) is None
    for seq, message_id in ((13, "target"), (14, "message-1")):
        event = document(seq)
        event["change"] = dict(type="message.delete", message_id=message_id, chat_id="chat-1")
        assert repo.commit_delta(key, payload("ingest.delta", event)).status == "accepted"
        assert resolve(history) is None
    assert stored(history) is None
    send(history, 15, observation=observation())
    assert stored(history) is None


def test_same_account_different_chat_cannot_supply_a_target(history):
    repo, key = history
    send(history, 11, observation=observation())
    event = document(12)
    event["change"] = dict(type="chat.upsert", chat=dict(record_kind="full", chat_id="other",
        platform_user_id="peer", display_name=None, updated_at="2026-07-19T08:00:00Z"))
    assert repo.commit_delta(key, payload("ingest.delta", event)).status == "accepted"
    send(history, 13, chat_id="other", message_id="target", sender_platform_user_id="peer")
    assert resolve(history) is None


@pytest.mark.parametrize("ingest", [send, snapshot])
def test_independent_import_cannot_inherit_a_reply(history, ingest):
    ingest(history, 11, observation=observation())
    assert resolve(history) is None
    before = stored(history)
    retention = CreatorVaultRetention(history[0].database, clock=lambda: NOW)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable")
    replacement = document(12, message_id="target", text="different synthetic text")["change"]["message"]
    retention.import_message(ACCOUNT, action_ref="import", message=replacement,
                             conversation={"chat_id": "chat-1", "platform_user_id": "fan-1"})
    with history[0].database.read() as db:
        assert db.execute("SELECT text FROM account_messages WHERE message_id='target'").fetchone()[0] == replacement["text"]
    assert stored(history) == before
    assert resolve(history) is None


def test_redacted_replay_cannot_enrich_a_new_lifecycle(history):
    send(history, 11, observation=observation())
    now = NOW
    retention = CreatorVaultRetention(history[0].database, clock=lambda: now)
    retention.set_policy(ACCOUNT, "finite", finite_horizon_days=365, creator_action_ref="enable")
    retention.delete_conversation(ACCOUNT, "chat-1")
    now += timedelta(seconds=1)
    retention.import_message(ACCOUNT, action_ref="import", message=document(12, sent_at=now.isoformat())["change"]["message"],
                             conversation={"chat_id": "chat-1", "platform_user_id": "fan-1"})
    assert stored(history) is None
    send(history, 12, observation=observation())
    snapshot(history, 13, observation=observation())
    assert stored(history) is None
    with history[0].database.read() as db:
        assert db.execute("SELECT lifecycle_origin FROM account_messages WHERE message_id='message-1'").fetchone()[0] == "creator_import"


@pytest.mark.parametrize("scope", ["source", "target", "conversation", "participant", "account", "expiry"])
def test_observations_follow_canonical_erasure_and_do_not_recreate_records(history, scope):
    send(history, 11, observation=observation())
    send(history, 12, message_id="target")
    send(history, 13, text="changed")
    assert resolve(history) is not None
    retention = CreatorVaultRetention(history[0].database, clock=lambda: NOW)
    if scope == "expiry":
        retention.enforce(ACCOUNT, now=NOW + timedelta(days=366))
    elif scope == "account":
        retention.delete_all(ACCOUNT)
    elif scope == "participant":
        retention.delete_participant(ACCOUNT, "fan-1")
    elif scope == "conversation":
        retention.delete_conversation(ACCOUNT, "chat-1")
    else:
        retention.delete_message(ACCOUNT, "message-1" if scope == "source" else "target")
    assert resolve(history) is None
    with history[0].database.read() as db:
        assert db.execute("SELECT count(*) FROM entity_conflicts").fetchone()[0] == int(scope == "target")
    if scope != "target":
        assert stored(history) is None
