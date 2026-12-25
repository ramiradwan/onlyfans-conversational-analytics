from __future__ import annotations

import asyncio
import importlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.security import AuthContext, csrf_token, get_runtime_policy
from app.bootstrap import transport_manager
from app.core.config import settings
from app.core.customer_release import CustomerReleaseConfig, CustomerReleaseConfigurationError
from app.main import app
from inner_protocol_harness import inner_protocol_app
from app.persistence.history import ProjectionRepository, StreamKey
from app.persistence.retention import due_until
from app.protocol import AGENT_TO_BRAIN_ADAPTER
from app.security.runtime_policy import AuthorizationEpoch, RuntimePolicy
from app.security.account_bindings import AccountResolutionRefused, EligibleAccount
from app.services import retention_maintenance
from app.services.agent_configuration import BOOTSTRAP_CONFIG_REVISION
from tests.analytics_fixture_clock import fixture_clock
from app.transport.manager import (
    DEV_ACCOUNT_ID,
    DEV_AGENT_AUTH_TICKET,
    DEV_BRIDGE_AUTH_TICKET,
    DEV_PRINCIPAL_ID,
    AgentLease,
)

pytestmark = [pytest.mark.ci_tier('integration')]


INSTALLATION_ID = UUID("20000000-0000-4000-8000-000000000001")
STREAM_ID = UUID("30000000-0000-4000-8000-000000000001")
# The revision a first publication on top of the bootstrap document issues.
PUBLISHED_CONFIG_REVISION = (
    f"config-{int(BOOTSTRAP_CONFIG_REVISION.removeprefix('config-')) + 1}"
)


@pytest.fixture(autouse=True)
def reset_manager(inner_protocol_app, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(retention_maintenance, "utc_now", fixture_clock)
    monkeypatch.setattr("app.persistence.history.due_until", lambda days, now: due_until(days, fixture_clock()))
    transport_manager.reset()
    app.dependency_overrides.clear()
    yield
    app.dependency_overrides.clear()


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
    )


def snapshot_identity(snapshot_id: UUID) -> dict:
    return {
        "connection_id": "10000000-0000-4000-8000-000000000001",
        "fencing_token": "fence-test",
        "creator_account_id": DEV_ACCOUNT_ID,
        "agent_installation_id": str(INSTALLATION_ID),
        "agent_stream_id": str(STREAM_ID),
        "snapshot_id": str(snapshot_id),
    }


def disable_installation_key_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    main_module = importlib.import_module("app.main")
    monkeypatch.setattr(main_module, "initialize_installation_key", lambda: None)


def seed_projection(*, manager=transport_manager) -> None:
    history = manager.history
    key = StreamKey(DEV_ACCOUNT_ID, INSTALLATION_ID, STREAM_ID)
    snapshot_id = uuid4()
    begin = envelope(
        "ingest.snapshot",
        {
            **snapshot_identity(snapshot_id),
            "frame_kind": "begin",
            "through_seq": 0,
            "chunk_count": 2,
            "record_counts": {"chats": 2, "messages": 5, "coverage_evidence": 0},
            "max_frame_bytes": 524288,
        },
    ).payload
    chats = envelope(
        "ingest.snapshot",
        {
            **snapshot_identity(snapshot_id),
            "frame_kind": "chunk",
            "chunk_index": 0,
            "entity_kind": "chat",
            "records": [
                {
                    "tombstone": False,
                    "chat": {
                        "record_kind": "full",
                        "chat_id": chat_id,
                        "platform_user_id": f"fan-{chat_id}",
                        "display_name": chat_id,
                        "updated_at": "2026-07-19T10:00:00Z",
                    },
                }
                for chat_id in ("chat-1", "chat-2")
            ],
        },
    ).payload
    messages = envelope(
        "ingest.snapshot",
        {
            **snapshot_identity(snapshot_id),
            "frame_kind": "chunk",
            "chunk_index": 1,
            "entity_kind": "message",
            "records": [
                {
                    "tombstone": False,
                    "message": {
                        "message_id": f"message-{index}",
                        "chat_id": "chat-1",
                        "sender_platform_user_id": "fan-chat-1",
                        "text": f"Message {index}",
                        "sent_at": "2026-07-19T10:00:00Z",
                        "direction": "inbound",
                    },
                }
                for index in range(1, 6)
            ],
        },
    ).payload
    commit = envelope(
        "ingest.snapshot",
        {
            **snapshot_identity(snapshot_id),
            "frame_kind": "commit",
            "chunk_count": 2,
        },
    ).payload
    assert history.begin_snapshot(key, begin).status == "accepted"
    assert history.add_snapshot_chunk(key, chats).status == "accepted"
    assert history.add_snapshot_chunk(key, messages).status == "accepted"
    assert history.commit_snapshot(key, commit).status == "accepted"
    assert manager.projection.catch_up(DEV_ACCOUNT_ID) is not None


def agent_hello(ticket: str) -> dict:
    return {
        "type": "agent.hello",
        "protocol_version": "2",
        "message_id": str(uuid4()),
        "payload": {
            "auth_ticket": ticket,
            "agent_installation_id": str(INSTALLATION_ID),
            "requested_creator_account_id": DEV_ACCOUNT_ID,
            "capabilities": ["capture.chats", "capture.messages", "history.sync"],
            "extension_version": "2.0.0-test",
            "agent_stream_id": str(STREAM_ID),
            "last_acknowledged_source_seq": 0,
            "applied_config_revision": None,
        },
    }


def creator_csrf() -> str:
    return csrf_token(
        RuntimePolicy(
            identity=AuthContext(
                DEV_PRINCIPAL_ID,
                DEV_ACCOUNT_ID,
                "creator",
                "dev-platform-creator",
                "development-session",
            ),
            authorization_epoch=AuthorizationEpoch(0),
        )
    )


def test_runtime_exposes_only_bridge_ticket() -> None:
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert root.headers["cache-control"] == "no-store"
        assert "BRIDGE_AUTH_TICKET" in root.text
        assert '"BRIDGE_ROLE": "creator"' in root.text
        assert DEV_BRIDGE_AUTH_TICKET not in root.text
        assert "local-v2." in root.text
        assert "AGENT_AUTH_TICKET" not in root.text
        assert DEV_AGENT_AUTH_TICKET not in root.text


def test_runtime_exposes_verified_release_presentation(monkeypatch: pytest.MonkeyPatch) -> None:
    frontend = importlib.import_module("app.api.endpoints.frontend")
    onboarding_url = "https://onboarding-dev.dipsy.fi/public/onboarding/setup"

    def configured() -> CustomerReleaseConfig:
        return CustomerReleaseConfig(
            setup_transfer_receiver_url=onboarding_url,
            hosted_api_origin="https://onboarding-dev.dipsy.fi",
        )

    def unavailable() -> CustomerReleaseConfig:
        raise CustomerReleaseConfigurationError("customer release configuration is unavailable")

    frontend._presentation_release.cache_clear()
    monkeypatch.setattr(frontend, "load_customer_release_config", configured)
    try:
        with TestClient(app) as client:
            page = client.get("/").text
            assert f'"SETUP_TRANSFER_RECEIVER_URL": "{onboarding_url}"' in page
            assert 'data-microsoft-picker="true"' in page

        frontend._presentation_release.cache_clear()
        monkeypatch.setattr(frontend, "load_customer_release_config", unavailable)
        with TestClient(app) as client:
            page = client.get("/").text
            assert '"SETUP_TRANSFER_RECEIVER_URL": ""' in page
            assert 'data-microsoft-picker="true"' not in page
    finally:
        frontend._presentation_release.cache_clear()


def test_settings_are_csrf_cas_and_matching_config_revision_bound() -> None:
    with TestClient(app) as client:
        initial = client.get("/api/v1/settings/history")
        assert initial.status_code == 200
        assert initial.headers["cache-control"] == "no-store"
        assert initial.headers["etag"] == '"0"'
        assert initial.json()["settings_revision"] == 0
        request = {
            "desired_state": "running",
            "consent_policy_version": "history-consent-v1",
            "accept_consent": True,
            "recent_window_days": 30,
            "page_size": 100,
            "pages_per_wake": 2,
            "request_interval_ms": 500,
            "retry_limit": 3,
        }
        missing_csrf = client.put(
            "/api/v1/settings/history",
            headers={"If-Match": "0"},
            json=request,
        )
        assert missing_csrf.status_code == 403
        updated = client.put(
            "/api/v1/settings/history",
            headers={"If-Match": "0", "X-CSRF-Token": creator_csrf()},
            json=request,
        )
        assert updated.status_code == 200
        assert updated.headers["cache-control"] == "no-store"
        assert updated.headers["etag"] == '"1"'
        assert updated.json()["desired_state"] == "running"
        assert updated.json()["effective_state"] == "not_applied"
        internal = transport_manager.history.history_settings(DEV_ACCOUNT_ID)
        required_config = internal["required_config_revision"]
        assert required_config == PUBLISHED_CONFIG_REVISION

        transport_manager.history.mark_history_config_applied(
            DEV_ACCOUNT_ID, BOOTSTRAP_CONFIG_REVISION
        )
        assert transport_manager.history.history_settings(DEV_ACCOUNT_ID)[
            "effective_settings_revision"
        ] is None
        transport_manager.history.mark_history_config_applied(
            DEV_ACCOUNT_ID, required_config
        )
        effective = transport_manager.history.history_settings(DEV_ACCOUNT_ID)
        assert effective["effective_state"] == "running"
        assert effective["effective_settings_revision"] == 1

        stale = client.put(
            "/api/v1/settings/history",
            headers={"If-Match": "0", "X-CSRF-Token": creator_csrf()},
            json={**request, "desired_state": "paused", "accept_consent": False, "consent_policy_version": None},
        )
        assert stale.status_code == 412
        assert transport_manager.history.history_settings(DEV_ACCOUNT_ID)[
            "settings_revision"
        ] == 1

        assert client.delete(
            "/api/v1/settings/history/revoke",
            headers={"If-Match": "1", "X-CSRF-Token": creator_csrf()},
        ).status_code in {404, 405}
        revoked = client.delete(
            "/api/v1/settings/history/consent",
            headers={"If-Match": "1", "X-CSRF-Token": creator_csrf()},
        )
        assert revoked.status_code == 200
        assert revoked.json()["desired_state"] == "revoked"

        operator_policy = RuntimePolicy(
            identity=AuthContext("operator-1", DEV_ACCOUNT_ID, "operator"),
            authorization_epoch=AuthorizationEpoch(0),
        )
        app.dependency_overrides[get_runtime_policy] = lambda: operator_policy
        assert client.get("/api/v1/settings/history").status_code == 200
        denied = client.put(
            "/api/v1/settings/history",
            headers={
                "If-Match": "1",
                "X-CSRF-Token": csrf_token(operator_policy),
            },
            json={**request, "desired_state": "paused", "accept_consent": False, "consent_policy_version": None},
        )
        assert denied.status_code == 403


def test_non_ceremony_state_changing_route_requires_csrf() -> None:
    with TestClient(app) as client:
        response = client.delete("/api/v1/settings/history/consent")

    assert response.status_code == 403
    assert response.json() == {"detail": "CSRF token is required"}


@pytest.mark.parametrize("closed_transport", ["companion", "websocket"])
def test_history_publication_survives_a_closed_agent_notification(closed_transport: str) -> None:
    from types import SimpleNamespace

    from starlette.websockets import WebSocketDisconnect

    from app.api.endpoints.companion_session import ProtectedSocket
    from app.transport.companion_channel import CompanionChannel

    if closed_transport == "companion":
        channel = CompanionChannel(
            SimpleNamespace(client=None),
            None,
            None,
            datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        # Closure can precede the socket task's lease cleanup. No record may
        # leave this channel, even though its transport lease is still present.
        channel.closed = True
        socket = ProtectedSocket(channel)
    else:
        class ClosedSocket:
            async def send_text(self, _text):
                raise WebSocketDisconnect(1000)

        socket = ClosedSocket()

    with TestClient(app, raise_server_exceptions=False) as client:
        lease = AgentLease(
            websocket=socket,
            principal_id=DEV_PRINCIPAL_ID,
            creator_account_id=DEV_ACCOUNT_ID,
            connection_id=uuid4(),
            fencing_token="test-fence",
            agent_installation_id=INSTALLATION_ID,
            agent_stream_id=STREAM_ID,
            config_auth_ticket="test-config-ticket",
            applied_config_revision=BOOTSTRAP_CONFIG_REVISION,
            last_heartbeat_at=datetime.now(timezone.utc),
        )
        transport_manager.active_agents[DEV_ACCOUNT_ID] = lease
        request = {
            "desired_state": "running",
            "consent_policy_version": "history-consent-v1",
            "accept_consent": True,
            "recent_window_days": 30,
            "page_size": 100,
            "pages_per_wake": 2,
            "request_interval_ms": 500,
            "retry_limit": 3,
        }
        headers = {"If-Match": "0", "X-CSRF-Token": creator_csrf()}
        response = client.put("/api/v1/settings/history", headers=headers, json=request)
        saved = transport_manager.history.history_settings(DEV_ACCOUNT_ID)
        # The HTTP result describes the durable desired setting. It must never
        # claim the disconnected Agent applied that setting.
        assert saved["settings_revision"] == 1
        assert saved["required_config_revision"] == PUBLISHED_CONFIG_REVISION
        assert saved["effective_settings_revision"] is None
        assert response.status_code == 200
        assert response.headers["etag"] == '"1"'
        assert response.json()["effective_state"] == "not_applied"
        assert client.put(
            "/api/v1/settings/history", headers=headers, json=request,
        ).status_code == 412
        # A later session retrieves the same committed document rather than
        # depending on a notification that the closed connection could not take.
        later = transport_manager.config_authority.bind_installation(
            DEV_ACCOUNT_ID, uuid4(), None,
        )
        assert later.required_config_revision == PUBLISHED_CONFIG_REVISION
        document = transport_manager.required_config_document(DEV_ACCOUNT_ID)
        assert document.history_acquisition.enabled is True


@pytest.mark.parametrize("failure", [ValueError, RuntimeError])
def test_config_notification_does_not_hide_unexpected_failures(monkeypatch, failure) -> None:
    async def broken_notification(*_args, **_kwargs):
        raise failure("unexpected notification failure")

    monkeypatch.setattr(transport_manager, "send_agent", broken_notification)
    with TestClient(app):
        transport_manager.active_agents[DEV_ACCOUNT_ID] = AgentLease(
            websocket=None,
            principal_id=DEV_PRINCIPAL_ID,
            creator_account_id=DEV_ACCOUNT_ID,
            connection_id=uuid4(),
            fencing_token="test-fence",
            agent_installation_id=INSTALLATION_ID,
            agent_stream_id=STREAM_ID,
            config_auth_ticket="test-config-ticket",
            applied_config_revision=BOOTSTRAP_CONFIG_REVISION,
            last_heartbeat_at=datetime.now(timezone.utc),
        )
        with pytest.raises(failure, match="unexpected notification failure"):
            asyncio.run(transport_manager.signal_config_available(DEV_ACCOUNT_ID))


@pytest.mark.parametrize("eligible", [True, False])
def test_passkey_history_consent_uses_current_scoped_account_binding(
    monkeypatch: pytest.MonkeyPatch, eligible: bool,
) -> None:
    history_endpoint = importlib.import_module("app.api.endpoints.history")
    policy = RuntimePolicy(
        identity=AuthContext(DEV_PRINCIPAL_ID, DEV_ACCOUNT_ID, "creator", session_id="passkey-session"),
        authorization_epoch=AuthorizationEpoch(0),
    )
    app.dependency_overrides[get_runtime_policy] = lambda: policy
    resolved = []

    def resolve(_store, current_policy, *, now):
        assert current_policy is policy
        assert current_policy.identity.platform_creator_id is None
        assert now.tzinfo is not None
        resolved.append(current_policy.identity.creator_account_id)
        if not eligible:
            raise AccountResolutionRefused("no_eligible_account")
        return EligibleAccount(DEV_ACCOUNT_ID, settings.development_platform_creator_id, "a" * 64, ())

    monkeypatch.setattr(history_endpoint, "eligible_account_for_policy", resolve)
    with TestClient(app) as client:
        current = client.get("/api/v1/settings/history").json()
        response = client.put(
            "/api/v1/settings/history",
            headers={"If-Match": str(current["settings_revision"]), "X-CSRF-Token": csrf_token(policy)},
            json={
                "desired_state": "running",
                "consent_policy_version": current["consent_policy_version"],
                "accept_consent": True,
                **{key: current[key] for key in (
                    "recent_window_days", "page_size", "pages_per_wake", "request_interval_ms", "retry_limit",
                )},
            },
        )
    assert resolved == [DEV_ACCOUNT_ID]
    saved = transport_manager.history.history_settings(DEV_ACCOUNT_ID)
    if eligible:
        assert response.status_code == 200
        assert saved["authorized_platform_creator_id"] == settings.development_platform_creator_id
        assert saved["desired_state"] == "running"
    else:
        assert response.status_code == 403
        assert saved["consent_revision"] is None
        assert saved["settings_revision"] == current["settings_revision"]
    assert policy.identity.platform_creator_id is None


def test_account_scoped_route_refuses_a_policy_without_identity_subset() -> None:
    app.dependency_overrides[get_runtime_policy] = lambda: RuntimePolicy(
        identity=None,
        authorization_epoch=AuthorizationEpoch(0),
    )

    with TestClient(app) as client:
        response = client.get("/api/v1/settings/history")

    assert response.status_code == 401
    assert response.json() == {"detail": "Authenticated session is required"}


def test_history_config_ack_is_reconciled_after_bind_and_on_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_id = DEV_ACCOUNT_ID
    settings_record = transport_manager.history.update_history_settings(
        account_id,
        expected_revision=0,
        values={
            "consent_policy_version": "history-consent-v1",
            "consent_revision": "consent-1",
            "authorized_platform_creator_id": settings.development_platform_creator_id,
            "desired_state": "running",
            "recent_window_days": 30,
            "page_size": 100,
            "pages_per_wake": 2,
            "request_interval_ms": 500,
            "retry_limit": 3,
        },
    )
    sent = asyncio.Event()

    async def signal(account: str) -> bool:
        assert account == account_id
        sent.set()
        return True

    monkeypatch.setattr(transport_manager, "signal_config_available", signal)

    async def exercise() -> None:
        now = datetime(2026, 7, 19, tzinfo=timezone.utc)
        lease = AgentLease(
            websocket=None,
            principal_id=DEV_PRINCIPAL_ID,
            creator_account_id=account_id,
            connection_id=UUID("00000000-0000-4000-8000-000000000098"),
            fencing_token="test-fence",
            agent_installation_id=UUID("00000000-0000-4000-8000-000000000099"),
            agent_stream_id=UUID("00000000-0000-4000-8000-000000000097"),
            config_auth_ticket="test-config-ticket",
            applied_config_revision=PUBLISHED_CONFIG_REVISION,
            last_heartbeat_at=now,
        )
        transport_manager.active_agents[account_id] = lease
        try:
            document = await transport_manager.publish_history_settings(
                account_id, settings_record
            )
            assert sent.is_set()
            assert document.config_revision == PUBLISHED_CONFIG_REVISION
            effective = transport_manager.history.history_settings(account_id)
            assert effective["effective_settings_revision"] == 1

            transport_manager.history.update_history_settings(
                account_id,
                expected_revision=1,
                values={
                    **settings_record,
                    "desired_state": "paused",
                },
            )
            current = transport_manager.required_config_document(account_id)
            heartbeat_document = await transport_manager.publish_config(
                account_id,
                capture_policy=current.capture_policy.model_dump(mode="json"),
                command_policy=current.command_policy.model_dump(mode="json"),
                history_acquisition={
                    "enabled": False,
                    "consent_revision": "consent-1",
                    "authorized_platform_creator_id": settings.development_platform_creator_id,
                    "recent_window_days": 30,
                    "page_size": 100,
                    "pages_per_wake": 2,
                    "request_interval_ms": 500,
                    "retry_limit": 3,
                },
                signal_available=False,
            )
            transport_manager.history.bind_history_config(
                account_id,
                settings_revision=2,
                config_revision=heartbeat_document.config_revision,
            )
            await transport_manager.heartbeat(
                lease, heartbeat_document.config_revision, now=now
            )
            effective = transport_manager.history.history_settings(account_id)
            assert effective["effective_settings_revision"] == 2
            assert effective["effective_state"] == "paused"
        finally:
            transport_manager.active_agents.pop(account_id, None)

    asyncio.run(exercise())


def test_unavailable_projection_metrics_are_null_and_legacy_sample_routes_are_absent() -> None:
    snapshot = transport_manager.projection.window_snapshot(DEV_ACCOUNT_ID)
    assert snapshot["projection"]["status"] == "unavailable"
    assert all(metric["value"] is None for metric in snapshot["analytics"].values())
    with TestClient(app) as client:
        assert client.get("/api/v1/insights/sentiment").status_code == 404
        assert client.get("/api/v1/schemas/wss").status_code == 404


def test_message_page_reuses_projection_connection_and_rechecks_erasure(monkeypatch):
    from types import SimpleNamespace

    from app.api.endpoints import history as history_routes
    from app.persistence.factory import create_canonical_repositories
    from app.persistence.retention import CreatorVaultRetention

    repositories = create_canonical_repositories("memory")
    seed_projection(manager=repositories)
    monkeypatch.setattr(history_routes, "bridge_store", SimpleNamespace(require=lambda account: repositories))
    projection = repositories.projection
    projection_opens = []
    connect = projection.database.connect

    def count_open():
        projection_opens.append(True)
        return connect()

    path = "/api/v1/conversations/chat-1/messages"
    with TestClient(app) as client:
        monkeypatch.setattr(projection.database, "connect", count_open)
        assert client.get(path).status_code == 200
        assert len(projection_opens) == 1

        original = type(history_routes.cursor_codec).encode
        erased = False

        def delete_after_read(codec, cursor):
            nonlocal erased
            if not erased:
                CreatorVaultRetention(repositories.database).delete_message(DEV_ACCOUNT_ID, "message-5")
                erased = True
            return original(codec, cursor)

        monkeypatch.setattr(type(history_routes.cursor_codec), "encode", delete_after_read)
        page = client.get(path, params={"limit": 1})
        assert page.status_code == 503
        assert page.json() == {"detail": "starting"}


def test_hmac_cursor_pages_ties_and_old_generation_returns_409() -> None:
    seed_projection()
    with TestClient(app) as client:
        first = client.get("/api/v1/conversations/chat-1/messages", params={"limit": 2})
        assert first.status_code == 200
        assert first.headers["cache-control"] == "no-store"
        first_page = first.json()
        assert [item["message_id"] for item in first_page["items"]] == [
            "message-4",
            "message-5",
        ]
        assert set(first_page["projection"]) == {
            "status", "canonical_revision", "projected_revision", "projected_at", "reason"
        }
        cursor = first_page["older_cursor"]
        assert cursor

        second = client.get(
            "/api/v1/conversations/chat-1/messages",
            params={"limit": 2, "before": cursor},
        )
        assert [item["message_id"] for item in second.json()["items"]] == [
            "message-2",
            "message-3",
        ]
        assert client.get(
            "/api/v1/conversations/chat-1/messages",
            params={"before": cursor[:-1] + ("A" if cursor[-1] != "A" else "B")},
        ).status_code == 400
        assert client.get(
            "/api/v1/conversations/chat-2/messages",
            params={"before": cursor},
        ).status_code == 400

        key = StreamKey(DEV_ACCOUNT_ID, INSTALLATION_ID, STREAM_ID)
        delta = envelope(
            "ingest.delta",
            {
                "connection_id": "10000000-0000-4000-8000-000000000001",
                "fencing_token": "fence-test",
                "creator_account_id": DEV_ACCOUNT_ID,
                "agent_installation_id": str(INSTALLATION_ID),
                "event_id": str(uuid4()),
                "agent_stream_id": str(STREAM_ID),
                "source_seq": 1,
                "acquisition_origin": "passive",
                "change": {
                    "type": "message.upsert",
                    "message": {
                        "message_id": "message-6",
                        "chat_id": "chat-1",
                        "sender_platform_user_id": "fan-chat-1",
                        "text": "Message 6",
                        "sent_at": "2026-07-19T10:01:00Z",
                        "direction": "inbound",
                    },
                },
            },
        ).payload
        assert transport_manager.history.commit_delta(key, delta).status == "accepted"
        transport_manager.projection.catch_up(DEV_ACCOUNT_ID)
        stale = client.get(
            "/api/v1/conversations/chat-1/messages",
            params={"limit": 2, "before": cursor},
        )
        assert stale.status_code == 409
        assert stale.json()["detail"] == "cursor_stale"


def test_websocket_rejects_snapshot_frame_over_512_kib() -> None:
    with TestClient(app) as client, client.websocket_connect("/__test__/agent-protocol") as agent:
        agent.send_json(agent_hello(DEV_AGENT_AUTH_TICKET))
        session = agent.receive_json()
        assert session["type"] == "agent.session"
        assert agent.receive_json()["type"] == "sync.required"
        payload = {
            "connection_id": session["payload"]["connection_id"],
            "fencing_token": session["payload"]["fencing_token"],
            "creator_account_id": DEV_ACCOUNT_ID,
            "agent_installation_id": str(INSTALLATION_ID),
            "agent_stream_id": str(STREAM_ID),
            "snapshot_id": str(uuid4()),
            "frame_kind": "chunk",
            "chunk_index": 0,
            "entity_kind": "message",
            "records": [
                {
                    "tombstone": False,
                    "message": {
                        "message_id": f"large-{index}",
                        "chat_id": "chat-1",
                        "sender_platform_user_id": "fan-chat-1",
                        "text": "x" * (300 * 1024),
                        "sent_at": "2026-07-19T10:00:00Z",
                        "direction": "inbound",
                    },
                }
                for index in range(2)
            ],
        }
        frame = {
            "type": "ingest.snapshot",
            "protocol_version": "2",
            "message_id": str(uuid4()),
            "payload": payload,
        }
        assert len(json.dumps(frame).encode("utf-8")) > 512 * 1024
        agent.send_json(frame)
        rejected = agent.receive_json()
        assert rejected["type"] == "ingest.rejected"
        assert rejected["payload"]["code"] == "frame_too_large"


@pytest.mark.parametrize("module", ["durable-outbox", "read-only-durable-outbox"])
def test_inventory_label_recovery_reaches_the_frontend_message_api(module: str) -> None:
    """Real Agent output must pass Brain's unchanged merge and REST read model."""
    seed_projection()
    program = """
import { InMemoryIngestionStorage } from './extension/tests/in-memory-ingestion-storage.mjs';
const { DurableIngestOutbox } = await import(`./extension/transport/${process.argv[2]}.mts`);
const outbox = new DurableIngestOutbox({
  storage: new InMemoryIngestionStorage(), creatorAccountId: 'dev-creator-account',
});
const state = await outbox.initialize();
const original = { type: 'chat.upsert', chat: {
  chat_id: 'chat-1', record_kind: 'full', platform_user_id: 'fan-chat-1',
  display_name: 'chat-1', updated_at: '2026-07-19T10:00:00Z',
} };
await outbox.enqueue(original);
await outbox.saveHistoryJob({ job_id: 'inventory', kind: 'inventory',
  account_epoch: state.account_epoch, lease_token: 'lease', cursor: null, committed_pages: 0 });
await outbox.commitPage({ jobId: 'inventory', expectedAccountEpoch: state.account_epoch,
  expectedLeaseToken: 'lease', boundary: 'inventory_end',
  changes: [{ ...original, chat: { ...original.chat, display_name: 'Different profile label' } }],
});
await outbox.saveHistoryJob({ job_id: 'conversation', kind: 'conversation',
  account_epoch: state.account_epoch, lease_token: 'lease', cursor: null, committed_pages: 0 });
await outbox.commitPage({ jobId: 'conversation', expectedAccountEpoch: state.account_epoch,
  expectedLeaseToken: 'lease', boundary: 'history_start',
  changes: [{ type: 'message.upsert', message: {
    message_id: 'recovered-history-message', chat_id: 'chat-1', sender_platform_user_id: 'fan-chat-1',
    text: 'Synthetic recovered history', sent_at: '2026-07-19T09:00:00Z', direction: 'inbound',
  } }],
});
console.log(JSON.stringify(await outbox.entries()));
"""
    produced = subprocess.run(
        ["node", "--input-type=module", "-", module], input=program,
        text=True, capture_output=True, check=True, timeout=20,
        cwd=Path(__file__).resolve().parents[1],
    )
    entries = json.loads(produced.stdout)
    assert [entry["change"]["type"] for entry in entries] == ["chat.upsert", "message.upsert"]
    identity = snapshot_identity(uuid4())
    identity.pop("snapshot_id")
    key = StreamKey(DEV_ACCOUNT_ID, INSTALLATION_ID, STREAM_ID)
    for entry in entries:
        payload = envelope("ingest.delta", {**identity, **entry}).payload
        assert transport_manager.history.commit_delta(key, payload).status == "accepted"
    transport_manager.projection.catch_up(DEV_ACCOUNT_ID)
    with TestClient(app) as client:
        response = client.get("/api/v1/conversations/chat-1/messages", params={"limit": 100})
        assert response.status_code == 200
        recovered = [item for item in response.json()["items"]
                     if item["message_id"] == "recovered-history-message"]
        assert len(recovered) == 1
        assert recovered[0]["text"] == "Synthetic recovered history"
        assert response.json()["projection"]["status"] == "current"

def test_visible_message_seek_checks_the_generation_and_centres_tied_rows(monkeypatch):
    def unexpected_retry_check(*args):
        pytest.fail("A generation-bound message page cannot restart as an unbound first page")

    seed_projection()
    path = "/api/v1/conversations/chat-1/messages"
    with TestClient(app) as client:
        generation = client.get(path).json()["projection_generation"]
        monkeypatch.setattr(ProjectionRepository, "page_retry_check", unexpected_retry_check)
        query = {"around": "message-2", "generation": generation, "limit": 3}
        response = client.get(path, params=query)
        assert response.status_code == 200
        assert [row["message_id"] for row in response.json()["items"]] == ["message-1", "message-2", "message-3"]
        assert client.get(path, params={**query, "generation": "other"}).status_code == 409
        assert client.get(path, params={"around": "message-2"}).status_code == 400
        assert client.get(path, params={"generation": generation}).status_code == 400
