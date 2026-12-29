from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import pytest
import time_machine

from app.analytics.graph_export import export_account
from app.analytics.historical_derivation import historical_retention_cutoff
from app.analytics import rebuild as rebuild_module
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.opaque_refs import account_ref
from app.analytics.rebuild import rebuild_from_args
from app.models.analytics import GraphNodeKind, GraphRelation
from app.persistence.factory import CanonicalRepositories, create_canonical_repositories
from app.persistence.history import HistoryRepository, StreamKey
from app.protocol.payloads import (
    IngestDeltaPayload,
    IngestSnapshotBeginPayload,
    IngestSnapshotChunkPayload,
    IngestSnapshotCommitPayload,
    SnapshotRecordCounts,
)
from app.services.onlyfans_client import OnlyFansClient
from tests.analytics_fixture_clock import fixture_clock

pytestmark = [pytest.mark.ci_tier('integration')]


FIXTURES = Path(__file__).parent / "fixtures" / "analytics"


def history_source_for(repositories: CanonicalRepositories) -> HistoryAnalyticsSource:
    return HistoryAnalyticsSource(repositories.history)


@dataclass(frozen=True, slots=True)
class FixtureSnapshot:
    """A fixture's flat chat/message document, ready for chunked canonical seeding."""

    connection_id: UUID
    fencing_token: str
    creator_account_id: str
    agent_installation_id: UUID
    agent_stream_id: UUID
    snapshot_id: UUID
    through_seq: int
    chats: list[dict]
    messages: list[dict]


def snapshot(name: str) -> FixtureSnapshot:
    document = json.loads(
        (FIXTURES / f"{name}.snapshot.json").read_text(encoding="utf-8")
    )
    return FixtureSnapshot(
        connection_id=UUID(document["connection_id"]),
        fencing_token=document["fencing_token"],
        creator_account_id=document["creator_account_id"],
        agent_installation_id=UUID(document["agent_installation_id"]),
        agent_stream_id=UUID(document["agent_stream_id"]),
        snapshot_id=UUID(document["snapshot_id"]),
        through_seq=0,
        chats=document["chats"],
        messages=document["messages"],
    )


def stream_key(payload: FixtureSnapshot) -> StreamKey:
    return StreamKey(
        payload.creator_account_id,
        payload.agent_installation_id,
        payload.agent_stream_id,
    )


def _seed_identity(payload: FixtureSnapshot) -> dict:
    return {
        "connection_id": payload.connection_id,
        "fencing_token": payload.fencing_token,
        "creator_account_id": payload.creator_account_id,
        "agent_installation_id": payload.agent_installation_id,
        "agent_stream_id": payload.agent_stream_id,
        "snapshot_id": payload.snapshot_id,
    }


def seed_canonical_snapshot(history: HistoryRepository, payload: FixtureSnapshot) -> None:
    """Write one fixture snapshot through the signer-v2 chunked canonical path."""
    key = stream_key(payload)
    identity = _seed_identity(payload)
    begin = IngestSnapshotBeginPayload(
        **identity,
        frame_kind="begin",
        through_seq=payload.through_seq,
        chunk_count=2,
        record_counts=SnapshotRecordCounts(
            chats=len(payload.chats),
            messages=len(payload.messages),
            coverage_evidence=0,
        ),
        max_frame_bytes=524288,
    )
    assert history.begin_snapshot(key, begin).status == "accepted"
    chat_chunk = IngestSnapshotChunkPayload(
        **identity,
        frame_kind="chunk",
        chunk_index=0,
        entity_kind="chat",
        records=[
            {
                "tombstone": False,
                "chat": {
                    "record_kind": "full",
                    "chat_id": item["chat_id"],
                    "platform_user_id": item["platform_user_id"],
                    "display_name": item.get("display_name"),
                    "updated_at": item["updated_at"],
                },
            }
            for item in payload.chats
        ],
    )
    assert history.add_snapshot_chunk(key, chat_chunk).status == "accepted"
    message_chunk = IngestSnapshotChunkPayload(
        **identity,
        frame_kind="chunk",
        chunk_index=1,
        entity_kind="message",
        records=[
            {
                "tombstone": False,
                "message": {
                    "message_id": item["message_id"],
                    "chat_id": item["chat_id"],
                    "sender_platform_user_id": item["sender_platform_user_id"],
                    "text": item["text"],
                    "sent_at": item["sent_at"],
                    "direction": item["direction"],
                },
            }
            for item in payload.messages
        ],
    )
    assert history.add_snapshot_chunk(key, message_chunk).status == "accepted"
    commit = IngestSnapshotCommitPayload(**identity, frame_kind="commit", chunk_count=2)
    assert history.commit_snapshot(key, commit).status == "accepted"


async def seed(
    repositories: CanonicalRepositories, name: str
) -> FixtureSnapshot:
    payload = snapshot(name)
    seed_canonical_snapshot(repositories.history, payload)
    return payload


@pytest.fixture(params=["memory", "sqlite"], ids=["memory", "sqlite"])
def repositories(request, tmp_path: Path) -> CanonicalRepositories:
    if request.param == "memory":
        return create_canonical_repositories("memory")
    return create_canonical_repositories(
        "sqlite", canonical_path=tmp_path / "canonical.sqlite3"
    )


def export(repositories, account):
    return export_account(account, history_source_for(repositories).account_read_model(account),
                          cutoff=historical_retention_cutoff(fixture_clock()))


@pytest.mark.asyncio
async def test_export_consumes_both_canonical_backends_idempotently(repositories: CanonicalRepositories):
    payload = await seed(repositories, "creator-alpha")
    first = export(repositories, payload.creator_account_id)
    assert export(repositories, payload.creator_account_id) == first
    projection = first.projection
    assert projection.source_revision == 1
    assert projection.creator_metrics.conversation_count == 3
    assert projection.creator_metrics.participant_count == 2
    assert projection.creator_metrics.message_count == 7
    assert projection.creator_metrics.response_opportunity_count == 4
    assert projection.creator_metrics.responded_count == 3
    assert projection.creator_metrics.average_response_seconds == 220.0
    assert projection.graph.node_count == 34
    assert projection.graph.edge_count == 63
    assert projection.graph.node_counts_by_kind[GraphNodeKind.MESSAGE.value] == 7
    assert projection.graph.edge_counts_by_relation[GraphRelation.PRECEDES.value] == 5


@pytest.mark.asyncio
async def test_export_is_revision_aware_and_repeatable(
    repositories: CanonicalRepositories,
) -> None:
    payload = await seed(repositories, "creator-alpha")
    initial = export(repositories, payload.creator_account_id)
    delta_document = {
        "connection_id": str(payload.connection_id),
        "fencing_token": payload.fencing_token,
        "creator_account_id": payload.creator_account_id,
        "agent_installation_id": str(payload.agent_installation_id),
        "event_id": "51000000-0000-4000-8000-000000000001",
        "agent_stream_id": str(payload.agent_stream_id),
        "source_seq": payload.through_seq + 1,
        "acquisition_origin": "signer",
        "change": {
            "type": "message.upsert",
            "message": {
                "message_id": "alpha-message-8",
                "chat_id": "alpha-conversation-2",
                "sender_platform_user_id": "synthetic-participant-b",
                "text": "Thanks, the schedule works.",
                "sent_at": "2026-07-11T10:05:00Z",
                "direction": "inbound",
            },
        },
    }
    delta = IngestDeltaPayload.model_validate_json(json.dumps(delta_document))
    outcome = repositories.history.commit_delta(stream_key(payload), delta)

    refreshed = export(repositories, payload.creator_account_id)
    assert outcome.status == "accepted"
    assert initial.projection.source_revision == 1
    assert refreshed.projection.source_revision == 2
    assert refreshed.projection.creator_metrics.message_count == 8
    assert refreshed == export(repositories, payload.creator_account_id)


@pytest.mark.asyncio
async def test_synthetic_accounts_remain_isolated_in_metrics_and_graph() -> None:
    repositories = create_canonical_repositories("memory")
    alpha = await seed(repositories, "creator-alpha")
    beta = await seed(repositories, "creator-beta")
    alpha_artifact = export(repositories, alpha.creator_account_id)
    beta_artifact = export(repositories, beta.creator_account_id)

    assert alpha_artifact.projection.creator_metrics.message_count == 7
    assert beta_artifact.projection.creator_metrics.message_count == 3
    assert {node.partition_key for node in alpha_artifact.nodes} == {
        account_ref(alpha.creator_account_id)
    }
    assert {node.partition_key for node in beta_artifact.nodes} == {
        account_ref(beta.creator_account_id)
    }
    assert {node.node_id for node in alpha_artifact.nodes}.isdisjoint(
        node.node_id for node in beta_artifact.nodes
    )


@pytest.mark.asyncio
async def test_legacy_client_is_a_read_only_canonical_adapter() -> None:
    repositories = create_canonical_repositories("memory")
    payload = await seed(repositories, "creator-alpha")
    history_source = history_source_for(repositories)
    client = OnlyFansClient(history_source)

    chats = await client.get_chats(payload.creator_account_id, limit=10)
    messages = await client.get_messages(
        payload.creator_account_id, "alpha-conversation-1", limit=10
    )

    assert len(chats) == 3
    assert [str(message.id) for message in messages] == [
        "alpha-message-1",
        "alpha-message-2",
        "alpha-message-3",
    ]
    assert not hasattr(client, "_cache")


@pytest.mark.asyncio
@time_machine.travel(fixture_clock(), tick=False)
async def test_rebuild_entry_point_is_stable_across_fresh_sqlite_connections(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "canonical.sqlite3"
    repositories = create_canonical_repositories(
        "sqlite", canonical_path=database_path
    )
    payload = await seed(repositories, "creator-beta")
    arguments = argparse.Namespace(
        backend="sqlite",
        canonical_path=database_path,
        account_id=payload.creator_account_id,
        output=None,
    )

    first = rebuild_from_args(arguments)
    second = rebuild_from_args(arguments)

    assert first == second
    document = json.loads(first)
    assert document["projection"]["account_ref"] == account_ref(
        payload.creator_account_id
    )
    assert payload.creator_account_id not in first
    assert document["projection"]["source_revision"] == 1
    assert document["projection"]["creator_metrics"]["message_count"] == 3


@pytest.mark.asyncio
@time_machine.travel(fixture_clock(), tick=False)
async def test_archive_rebuild_respects_the_current_policy_and_individual_exclusions(tmp_path, monkeypatch):
    from datetime import timedelta
    from app.persistence.retention import CreatorVaultRetention

    path = tmp_path / "canonical.sqlite3"
    repositories = create_canonical_repositories("sqlite", canonical_path=path)
    sample = await seed(repositories, "creator-beta")
    account = sample.creator_account_id
    vault = CreatorVaultRetention(repositories.database)
    arguments = argparse.Namespace(backend="sqlite", canonical_path=path, account_id=account, output=None)

    def count():
        return len(json.loads(rebuild_from_args(arguments))["projection"]["message_enrichments"])

    vault.set_policy(account, "finite", finite_horizon_days=365, creator_action_ref="old")
    later = fixture_clock() + timedelta(days=180)
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    with time_machine.travel(later, tick=False):
        assert count() == 0
        vault.set_policy(account, "finite", finite_horizon_days=365, creator_action_ref="shared")
        assert count() == 3
        vault.exclude_analysis(account, sample.messages[0]["message_id"])
        assert count() == 2
        vault.set_policy(account, "indefinite_until_delete", creator_action_ref="unlimited")
    with time_machine.travel(later + timedelta(days=1096), tick=False):
        assert count() == 2
        vault.set_policy(account, "finite", finite_horizon_days=90, creator_action_ref="shortened")
        assert count() == 0


@pytest.mark.asyncio
@time_machine.travel(fixture_clock(), tick=False)
async def test_archive_change_during_export_prevents_publication(tmp_path, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention

    path = tmp_path / "canonical.sqlite3"
    repositories = create_canonical_repositories("sqlite", canonical_path=path)
    sample = await seed(repositories, "creator-beta")
    account = sample.creator_account_id
    vault = CreatorVaultRetention(repositories.database)
    build = rebuild_module.export_account

    def exclude_during_read(*args, **kwargs):
        artifact = build(*args, **kwargs)
        vault.exclude_analysis(account, sample.messages[0]["message_id"])
        return artifact

    monkeypatch.setattr(rebuild_module, "export_account", exclude_during_read)
    with pytest.raises(rebuild_module.RebuildFailure) as error:
        rebuild_from_args(argparse.Namespace(backend="sqlite", canonical_path=path, account_id=account, output=None))
    assert error.value.code == "canonical_source_changed"


@pytest.mark.asyncio
@time_machine.travel(fixture_clock(), tick=False)
@pytest.mark.parametrize("change", ["source", "cutoff", "graph"])
async def test_rebuild_refuses_an_invalid_export(tmp_path, monkeypatch, change):
    path = tmp_path / "canonical.sqlite3"
    repositories = create_canonical_repositories("sqlite", canonical_path=path)
    payload = await seed(repositories, "creator-beta")
    if change == "source":
        monkeypatch.setattr(HistoryAnalyticsSource, "read_identity", lambda *args: None)
    elif change == "cutoff":
        from datetime import timedelta

        cutoff = historical_retention_cutoff(fixture_clock())
        bounds = iter((cutoff, cutoff + timedelta(days=1)))
        monkeypatch.setattr(rebuild_module, "_source_cutoff", lambda source, account: next(bounds))
    else:
        build = rebuild_module.export_account

        def incomplete(*args, **kwargs):
            result = build(*args, **kwargs)
            result.nodes.pop()
            return result

        monkeypatch.setattr(rebuild_module, "export_account", incomplete)
    with pytest.raises(rebuild_module.RebuildFailure) as failure:
        rebuild_from_args(argparse.Namespace(canonical_path=path, account_id=payload.creator_account_id))
    assert failure.value.code == ("analytics_rebuild_failed" if change == "graph" else "analytics_rebuild_unavailable")
