from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from app.core.config import Settings, settings
from app.bootstrap import transport_manager
from app.main import app
from inner_protocol_harness import inner_protocol_app
from app.persistence.auth import (
    AuthorizedAccountBinding,
    InstallationKeyReference,
    InstallationKeyReservation,
    ProvisioningCandidate,
    ProvisioningCandidateState,
    SQLiteAuthenticationStore,
    VerifiedGrantReference,
)
from app.persistence.factory import create_canonical_repositories
from app.transport import DEV_ACCOUNT_ID, DEV_AGENT_AUTH_TICKET
from app.transport.manager import (
    AgentLease,
    HEARTBEAT_INTERVAL_SECONDS,
    LEASE_EXPIRED_CLOSE_CODE,
    LEASE_TIMEOUT_SECONDS,
    REQUIRED_CONFIG_REVISION,
    AuthenticationError,
    InMemoryTransportManager,
    authorized_account_ids,
    utc_now,
)

from tests.wait_support import TEST_WAIT_SECONDS, wait_for_test_state

pytestmark = [pytest.mark.ci_tier('integration')]


FIXTURES = Path(__file__).parents[1] / "shared" / "fixtures" / "protocol" / "v2"
AUTHORIZATION_GRANT_TYPES = (
    "installation_grant",
    "membership_snapshot",
    "creator_account_binding",
)
INSTALLATION_ID = "transport-installation"
ORGANIZATION_ID = "transport-organization"
INSTALLATION_KEY_ID = "transport-installation-key"
INSTALLATION_KEY_JKT = "transport-installation-key-thumbprint"


def unchanging(**stores):
    """The owner of a startup state that stays as it is. The state counts no removals."""
    from types import SimpleNamespace
    from app.startup_state import StartupState

    @contextmanager
    def listen(account, wake):
        states = iter([StartupState(**stores, retrying=None, steps=None)])
        yield lambda: next(states, None)

    return SimpleNamespace(listen=listen)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def authorize_account_durably(path: Path, account_id: str) -> None:
    """Record one account's durable authorization in a fresh store at `path`.

    Writes what provisioning writes: an activated installation key, the grant
    tuple the authorization rests on, the approved candidate, and the binding.
    Grant validity is anchored to the current instant because eligibility is
    resolved against the wall clock at the moment it is asked for.
    """

    now = utc_now()
    store = SQLiteAuthenticationStore(path)
    store.reserve_installation_key(
        InstallationKeyReservation(
            provider_name="test-provider",
            provider_key_name="test-key",
            algorithm="ES256",
            created_at=now - timedelta(minutes=10),
        )
    )
    store.activate_installation_key(
        InstallationKeyReference(
            provider_name="test-provider",
            provider_key_name="test-key",
            algorithm="ES256",
            installation_key_id=INSTALLATION_KEY_ID,
            installation_key_jkt=INSTALLATION_KEY_JKT,
            public_key_jwk='{"kty":"EC"}',
            created_at=now - timedelta(minutes=10),
            activated_at=now - timedelta(minutes=9),
        )
    )
    reference_ids: list[str] = []
    for grant_type in AUTHORIZATION_GRANT_TYPES:
        reference_id = f"{grant_type}-{account_id}"
        membership = grant_type == "membership_snapshot"
        store.record_verified_grant(
            VerifiedGrantReference(
                reference_id=reference_id,
                grant_identifier=f"{reference_id}-identifier",
                grant_type=grant_type,
                grant_digest=hashlib.sha256(reference_id.encode()).hexdigest(),
                issuer="https://identity.example",
                subject="external-subject-1",
                installation_id=INSTALLATION_ID,
                creator_account_id=(
                    account_id if grant_type == "creator_account_binding" else None
                ),
                valid_from=now - timedelta(hours=1),
                expires_at=now + timedelta(hours=1),
                verified_at=now - timedelta(minutes=5),
                organization_id=ORGANIZATION_ID,
                installation_key_id=INSTALLATION_KEY_ID,
                installation_key_jkt=INSTALLATION_KEY_JKT,
                membership_id=f"membership-{account_id}" if membership else None,
                allowed_creator_account_ids=(account_id,) if membership else None,
                membership_roles=("owner",) if membership else None,
            )
        )
        reference_ids.append(reference_id)
    association_request_id = f"association-{account_id}"
    store.record_provisioning_candidate(
        ProvisioningCandidate(
            association_request_id=association_request_id,
            installation_id=INSTALLATION_ID,
            onboarding_transaction_id=f"onboarding-{account_id}",
            organization_id=ORGANIZATION_ID,
            creator_account_id=account_id,
            state=ProvisioningCandidateState.PENDING,
            requested_at=now - timedelta(minutes=3),
        )
    )
    store.approve_provisioning_candidate(
        association_request_id, resolved_at=now - timedelta(minutes=2)
    )
    store.record_authorized_account_binding(
        AuthorizedAccountBinding(
            creator_account_id=account_id,
            installation_id=INSTALLATION_ID,
            platform_creator_id=account_id,
            association_request_id=association_request_id,
            grant_bundle_sha256=hashlib.sha256(
                "\n".join(sorted(reference_ids)).encode()
            ).hexdigest(),
            authorized_at=now - timedelta(minutes=1),
            grant_reference_ids=tuple(reference_ids),
        )
    )


def agent_handshake(socket, *, acknowledged=0) -> tuple[dict, dict]:
    hello = fixture("agent.hello")
    hello["payload"]["last_acknowledged_source_seq"] = acknowledged
    socket.send_json(hello)
    session = socket.receive_json()
    assert session["type"] == "agent.session"
    assert session["correlation_id"] == hello["message_id"]
    assert session["payload"]["creator_account_id"] == DEV_ACCOUNT_ID
    assert session["payload"]["fencing_token"]
    if session["payload"]["resume_action"] == "snapshot_required":
        sync_required = socket.receive_json()
        assert sync_required["type"] == "sync.required"
        assert sync_required["payload"]["connection_id"] == session["payload"]["connection_id"]
    return hello, session


def bridge_handshake(socket) -> tuple[dict, dict, list[dict]]:
    hello = fixture("bridge.hello")
    socket.send_json(hello)
    session = socket.receive_json()
    initial = [socket.receive_json() for _ in range(5)]
    assert session["type"] == "bridge.session"
    assert [message["type"] for message in initial] == [
        "state.snapshot",
        "presence.state",
        "agent.state",
        "system.state",
        "companion.state",
    ]
    return hello, session, initial


@pytest.fixture(autouse=True)
def reset_transport_manager(inner_protocol_app):
    transport_manager.reset()
    yield
    transport_manager.reset()


def bind_agent_payload(message: dict, session: dict, hello: dict) -> dict:
    payload = message["payload"]
    payload["connection_id"] = session["payload"]["connection_id"]
    payload["fencing_token"] = session["payload"]["fencing_token"]
    payload["creator_account_id"] = DEV_ACCOUNT_ID
    if "agent_installation_id" in payload:
        payload["agent_installation_id"] = hello["payload"]["agent_installation_id"]
    if "agent_stream_id" in payload:
        payload["agent_stream_id"] = hello["payload"]["agent_stream_id"]
    return message


def fixture_snapshot_frames(session: dict, hello: dict) -> list[dict]:
    begin = bind_agent_payload(fixture("ingest.snapshot"), session, hello)
    identity = {
        name: begin["payload"][name]
        for name in (
            "connection_id",
            "fencing_token",
            "creator_account_id",
            "agent_installation_id",
            "agent_stream_id",
            "snapshot_id",
        )
    }
    frames = [
        {
            "type": "ingest.snapshot",
            "protocol_version": "2",
            "message_id": str(uuid4()),
            "payload": {
                **identity,
                "frame_kind": "chunk",
                "chunk_index": 0,
                "entity_kind": "chat",
                "records": [
                    {
                        "tombstone": False,
                        "chat": {
                            "record_kind": "full",
                            "chat_id": "chat-1",
                            "platform_user_id": "fan-1",
                            "display_name": "Fan One",
                            "updated_at": "2026-07-19T10:00:00Z",
                        },
                    }
                ],
            },
        },
        {
            "type": "ingest.snapshot",
            "protocol_version": "2",
            "message_id": str(uuid4()),
            "payload": {
                **identity,
                "frame_kind": "chunk",
                "chunk_index": 1,
                "entity_kind": "message",
                "records": [{"tombstone": True, "message_id": "removed", "chat_id": "chat-1"}],
            },
        },
    ]
    commit = {
        "type": "ingest.snapshot",
        "protocol_version": "2",
        "message_id": str(uuid4()),
        "payload": {**identity, "frame_kind": "commit", "chunk_count": 2},
    }
    return [begin, *frames, commit]


def commit_fixture_snapshot(socket, session: dict, hello: dict) -> tuple[dict, dict]:
    for frame in fixture_snapshot_frames(session, hello):
        socket.send_json(frame)
        ack = socket.receive_json()
        assert ack["type"] == "ingest.ack"
    return frame, ack


def send_first_message(socket, session, hello):
    delta = bind_agent_payload(fixture("ingest.delta"), session, hello)
    delta["payload"].update(source_seq=1, event_id=str(uuid4()))
    delta["payload"]["change"]["message"].update(
        message_id="message-1", sender_platform_user_id="fan-1", text="Hello",
        sent_at="2026-07-19T10:00:00Z", direction="inbound",
    )
    socket.send_json(delta)
    assert socket.receive_json()["payload"]["committed_source_seq"] == 1
    return delta


def test_agent_and_bridge_complete_role_specific_handshakes() -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as agent:
            _, agent_session = agent_handshake(agent)
            assert agent_session["payload"]["resume_action"] == "snapshot_required"
            assert agent_session["payload"]["lease"] == {
                "heartbeat_interval_seconds": HEARTBEAT_INTERVAL_SECONDS,
                "lease_timeout_seconds": LEASE_TIMEOUT_SECONDS,
            }

            # TestClient cancels the handler on context exit. Let it process
            # the disconnect and retire this lease before cancellation.
            lease = transport_manager.active_agents[DEV_ACCOUNT_ID]
            agent.close()
            client.portal.call(wait_for_test_state, lambda: lease.status == "disconnected")

        with client.websocket_connect("/ws/bridge") as bridge:
            _, bridge_session, initial = bridge_handshake(bridge)
            assert (
                bridge_session["payload"]["bridge_session_id"]
                == fixture("bridge.hello")["payload"]["bridge_session_id"]
            )
            assert initial[0]["payload"]["conversations"] == []
            assert initial[1]["payload"]["freshness"] == "unknown"
            assert initial[2]["payload"]["status"] == "disconnected"
            assert initial[3]["payload"]["readiness"] == "degraded"


def test_bridge_binds_an_account_that_holds_no_agent_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An installation authorizing no account still completes a Bridge bind.

    Zero authorized accounts is a state an installation activates in, so the
    four initial frames must all be produced. `agent.state` describes the
    absent configuration with a null required revision instead of failing the
    socket after `bridge.session` already reported success.
    """
    monkeypatch.setattr(
        transport_manager.config_authority, "_authorized_accounts", frozenset
    )
    monkeypatch.setattr(
        transport_manager.config_authority, "bootstrap_account_id", None
    )
    transport_manager.config_authority.repository.reset()

    with TestClient(app) as client:
        with client.websocket_connect("/ws/bridge") as bridge:
            _, _, initial = bridge_handshake(bridge)

        agent_state = initial[2]["payload"]
        assert agent_state["required_config_revision"] is None
        assert agent_state["applied_config_revision"] is None
        assert agent_state["status"] == "disconnected"
        assert (
            agent_state["degraded_reason"]
            == "No Agent configuration is required for this account"
        )


def test_bridge_bind_publishes_configuration_for_an_authorized_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authorization recorded after start still reaches the bound socket."""
    monkeypatch.setattr(
        transport_manager.config_authority,
        "_authorized_accounts",
        lambda: frozenset({DEV_ACCOUNT_ID}),
    )
    monkeypatch.setattr(
        transport_manager.config_authority, "bootstrap_account_id", None
    )
    transport_manager.config_authority.repository.reset()

    with TestClient(app) as client:
        with client.websocket_connect("/ws/bridge") as bridge:
            _, _, initial = bridge_handshake(bridge)

        assert initial[2]["payload"]["required_config_revision"] == REQUIRED_CONFIG_REVISION


def test_a_durable_authorization_reaches_configuration_through_the_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The manager hands the configuration authority its account resolver.

    Nothing here reaches into the authority: the account is authorized only in
    the durable record, and the development bootstrap account is withdrawn, so
    the sole route from that record to a required revision is the resolver the
    manager supplies at construction. `agent.state` therefore carries a
    concrete revision instead of the null that describes an account holding no
    configuration -- a description well formed enough to be reached whether or
    not the resolver is wired, which is why the authorized case states it.
    """

    auth_database_path = tmp_path / "auth.sqlite3"
    authorize_account_durably(auth_database_path, DEV_ACCOUNT_ID)
    monkeypatch.setattr(settings, "auth_database_path", auth_database_path)
    monkeypatch.setattr(
        transport_manager.config_authority, "bootstrap_account_id", None
    )
    transport_manager.config_authority.repository.reset()

    # The durable record resolves on its own, so a null revision below can only
    # be the authority never consulting it.
    assert authorized_account_ids() == frozenset({DEV_ACCOUNT_ID})

    with TestClient(app) as client:
        with client.websocket_connect("/ws/bridge") as bridge:
            _, _, initial = bridge_handshake(bridge)

        agent_state = initial[2]["payload"]
        assert agent_state["required_config_revision"] == REQUIRED_CONFIG_REVISION
        assert (
            transport_manager.required_config_document(DEV_ACCOUNT_ID).config_revision
            == REQUIRED_CONFIG_REVISION
        )


def test_agent_drop_reconnects_with_new_connection_and_fence() -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as first:
            _, first_session = agent_handshake(first)

        with client.websocket_connect("/__test__/agent-protocol") as second:
            _, second_session = agent_handshake(second)

        assert (
            first_session["payload"]["connection_id"]
            != second_session["payload"]["connection_id"]
        )
        assert (
            first_session["payload"]["fencing_token"]
            != second_session["payload"]["fencing_token"]
        )


@pytest.mark.parametrize("with_checkpoint,replacing", [(False, False), (True, False), (True, True)])
def test_delete_all_during_upload_reconnects_for_the_authoritative_resume_action(monkeypatch, with_checkpoint, replacing):
    from app.api.endpoints import transport_ws
    from app.persistence.retention import CreatorVaultRetention

    # A deletion barrier survives the shared manager's test reset.
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    monkeypatch.setattr(transport_ws, "transport_manager", manager)
    database = manager.canonical_database
    deletion = CreatorVaultRetention(database, clock=lambda: datetime.fromisoformat("2026-07-19T10:00:30Z"))
    with TestClient(app) as client:
        if with_checkpoint:
            with client.websocket_connect("/__test__/agent-protocol") as first:
                hello, session = agent_handshake(first)
                commit_fixture_snapshot(first, session, hello)
                send_first_message(first, session, hello)
                frames = fixture_snapshot_frames(session, hello)
                snapshot_id = str(uuid4())
                for frame in frames:
                    frame["payload"]["snapshot_id"] = snapshot_id
                frames[0]["payload"]["through_seq"] = 1
                for frame in frames[:-1]:
                    first.send_json(frame)
                    assert first.receive_json()["type"] == "ingest.ack"

        with client.websocket_connect("/__test__/agent-protocol") as agent:
            hello, session = agent_handshake(agent)
            if with_checkpoint:
                assert session["payload"]["pending_snapshot_id"] == snapshot_id
                following = bind_agent_payload(frames[-1], session, hello)
                if replacing:
                    following = bind_agent_payload(frames[0], session, hello)
                    following["payload"].update(snapshot_id=str(uuid4()), replaces_snapshot_id=snapshot_id,
                                                through_seq=session["payload"]["committed_source_seq"])
            else:
                begin, following, _, early_commit = fixture_snapshot_frames(session, hello)
                agent.send_json(begin)
                assert agent.receive_json()["type"] == "ingest.ack"
                # Missing chunks alone do not invalidate the upload or end the session.
                agent.send_json(early_commit)
                assert agent.receive_json()["payload"]["code"] == "snapshot_incomplete"
                with database.read() as db:
                    assert db.execute("SELECT incomplete FROM message_catchup").fetchone()[0] == 1
            client.portal.call(database.writer.run, deletion.delete_all, DEV_ACCOUNT_ID)
            agent.send_json(following)
            # A second frame makes a missing close observable without a wait.
            agent.send_json(following)
            rejected = agent.receive_json()
            assert rejected["type"] == "ingest.rejected"
            assert rejected["payload"]["code"] == "snapshot_incomplete"
            with pytest.raises(WebSocketDisconnect) as closed:
                agent.receive_json()
            assert closed.value.code == 1013
            if with_checkpoint:
                with database.read() as db:
                    assert db.execute("SELECT incomplete FROM message_catchup").fetchone()[0] == 0

        with client.websocket_connect("/__test__/agent-protocol") as renewed:
            hello, session = agent_handshake(renewed)
            assert session["payload"]["pending_snapshot_id"] is None
            assert session["payload"]["resume_action"] == ("resume" if with_checkpoint else "snapshot_required")
            if not with_checkpoint:
                commit_fixture_snapshot(renewed, session, hello)
            delta = bind_agent_payload(fixture("ingest.delta"), session, hello)
            delta["payload"]["source_seq"] = 2 if with_checkpoint else 1
            renewed.send_json(delta)
            assert renewed.receive_json()["payload"]["committed_source_seq"] == delta["payload"]["source_seq"]
            with database.read() as db:
                assert [row[0] for row in db.execute("SELECT message_id FROM account_messages")] == ["message-2"]


def test_valid_fixture_exchange_routes_ack_and_presence_end_to_end() -> None:
    # Entering the client gives both sockets one event loop, so a broadcast from
    # the Agent's handler wakes the Bridge's pending receive.
    with TestClient(app) as client:
        with client.websocket_connect("/ws/bridge") as bridge:
            bridge_handshake(bridge)
            with client.websocket_connect("/__test__/agent-protocol") as agent:
                hello, session = agent_handshake(agent)
                connected = bridge.receive_json()
                assert connected["type"] == "agent.state"
                assert connected["payload"]["status"] == "connected"

                snapshot, snapshot_ack = commit_fixture_snapshot(agent, session, hello)
                assert snapshot_ack["correlation_id"] == snapshot["message_id"]
                assert snapshot_ack["payload"]["snapshot_id"] == snapshot["payload"]["snapshot_id"]

                send_first_message(agent, session, hello)
                delta = bind_agent_payload(fixture("ingest.delta"), session, hello)
                delta["payload"]["source_seq"] = 2
                agent.send_json(delta)
                delta_ack = agent.receive_json()
                assert delta_ack["type"] == "ingest.ack"
                assert delta_ack["payload"]["committed_source_seq"] == 2

                observed = bind_agent_payload(fixture("presence.observed"), session, hello)
                observed["payload"]["observed_at"] = utc_now().isoformat()
                agent.send_json(observed)
                presence = bridge.receive_json()
                while presence["type"] != "presence.state":
                    assert presence["type"] in {"state.snapshot", "state.delta", "system.state"}
                    presence = bridge.receive_json()
                assert presence["type"] == "presence.state"
                assert presence["payload"]["freshness"] == "current"
                assert presence["payload"]["online_platform_user_ids"] == ["fan-1", "fan-2"]


def test_invalid_ingest_fixture_is_rejected_without_crashing_connection() -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as agent:
            hello, session = agent_handshake(agent)
            invalid = json.loads(
                (FIXTURES / "invalid" / "missing-identity.ingest.delta.json").read_text(
                    encoding="utf-8"
                )
            )
            agent.send_json(invalid)
            rejected = agent.receive_json()
            assert rejected["type"] == "ingest.rejected"
            assert rejected["payload"]["code"] == "invalid_payload"
            assert rejected["payload"]["retryable"] is False

            heartbeat = bind_agent_payload(fixture("agent.heartbeat"), session, hello)
            # The fixture carries a revision this service never published, which is
            # recorded as a reporting failure rather than as an applied revision.
            heartbeat["payload"]["applied_config_revision"] = REQUIRED_CONFIG_REVISION
            agent.send_json(heartbeat)

            # A heartbeat is answered only towards Bridge, so reading the lease right
            # after sending one races the connection. Frames are handled in order, so
            # a reply to a later frame places the read after the heartbeat.
            agent.send_json(invalid)
            assert agent.receive_json()["type"] == "ingest.rejected"

            lease = transport_manager.active_agents[DEV_ACCOUNT_ID]
            assert lease.applied_config_revision == REQUIRED_CONFIG_REVISION


def incomplete():
    with transport_manager.canonical_database.read() as db:
        return [row[0] for row in db.execute("SELECT incomplete FROM message_catchup")]


@pytest.mark.parametrize("case", ["another chat", "invalid", "event conflict", "large frame", "sequence gap", "stale fence"])
def test_the_status_knows_that_a_record_was_refused(case) -> None:
    with TestClient(app) as client, client.websocket_connect("/__test__/agent-protocol") as agent:
        hello, session = agent_handshake(agent)
        commit_fixture_snapshot(agent, session, hello)
        first = send_first_message(agent, session, hello)
        assert incomplete() == [0]
        refused = bind_agent_payload(fixture("ingest.delta"), session, hello)
        payload = refused["payload"]
        payload["source_seq"] = 2
        if case == "another chat":
            payload["change"]["message"].update(message_id="message-1", chat_id="another-chat")
        elif case == "invalid":
            payload["change"]["message"]["message_id"] = ""
        elif case == "event conflict":
            payload["event_id"] = first["payload"]["event_id"]
        elif case == "large frame":
            refused = fixture_snapshot_frames(session, hello)[0]
            refused["padding"] = "x" * (512 * 1024)
        elif case == "sequence gap":
            payload["source_seq"] = 3
        else:
            payload["fencing_token"] = "stale"
        agent.send_json(refused)
        answer = agent.receive_json()
        assert answer["type"] == "ingest.rejected"
        if case == "large frame":
            assert answer["payload"]["code"] == "frame_too_large"
        assert incomplete() == [int(case not in {"sequence gap", "stale fence"})]


def test_superseded_connection_cannot_report_a_refusal() -> None:
    with TestClient(app) as client, client.websocket_connect("/__test__/agent-protocol") as old:
        hello, session = agent_handshake(old)
        invalid = bind_agent_payload(fixture("ingest.delta"), session, hello)
        invalid["payload"]["change"]["message"]["message_id"] = ""
        with client.websocket_connect("/__test__/agent-protocol") as current:
            agent_handshake(current)
            assert incomplete() == [0]
            old.send_json(invalid)
            assert old.receive_json()["type"] == "ingest.rejected"
            assert incomplete() == [0]


@pytest.mark.parametrize(
    ("hello_mutation", "expected_code"),
    [
        (lambda hello: hello["payload"].update(auth_ticket="wrong"), "unauthorized"),
        (lambda hello: hello.update(protocol_version="99"), "unsupported_version"),
        (lambda hello: hello["payload"].pop("agent_installation_id"), "validation_failed"),
    ],
)
def test_invalid_agent_hellos_receive_fatal_error_and_close(hello_mutation, expected_code) -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as socket:
            hello = fixture("agent.hello")
            hello_mutation(hello)
            socket.send_json(hello)
            error = socket.receive_json()
            assert error["type"] == "protocol.error"
            assert error["payload"]["code"] == expected_code
            assert error["payload"]["fatal"] is True
            with pytest.raises(WebSocketDisconnect):
                socket.receive_json()


def test_wrong_role_pre_handshake_and_bridge_invalid_fixture_follow_error_matrix() -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as socket:
            socket.send_json(fixture("bridge.hello"))
            error = socket.receive_json()
            assert error["payload"]["code"] == "wrong_role"
            assert error["payload"]["fatal"] is True

        with client.websocket_connect("/ws/bridge") as socket:
            invalid = json.loads(
                (FIXTURES / "invalid" / "unknown-extra.bridge.hello.json").read_text(
                    encoding="utf-8"
                )
            )
            socket.send_json(invalid)
            error = socket.receive_json()
            assert error["payload"]["code"] == "validation_failed"
            assert error["payload"]["fatal"] is True

        with client.websocket_connect("/__test__/agent-protocol") as socket:
            heartbeat = fixture("agent.heartbeat")
            socket.send_json(heartbeat)
            error = socket.receive_json()
            assert error["payload"]["code"] == "pre_handshake"


def test_new_agent_connection_fences_old_writer() -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as first:
            first_hello, first_session = agent_handshake(first)
            with client.websocket_connect("/__test__/agent-protocol") as second:
                agent_handshake(second)
                stale_snapshot = bind_agent_payload(
                    fixture("ingest.snapshot"), first_session, first_hello
                )
                first.send_json(stale_snapshot)
                rejected = first.receive_json()
                assert rejected["type"] == "ingest.rejected"
                assert rejected["payload"]["code"] == "stale_fence"


def test_lease_and_presence_expiry_derive_stale_disconnected_and_unknown(monkeypatch) -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as agent:
            hello, session = agent_handshake(agent)
            lease = transport_manager.active_agents[DEV_ACCOUNT_ID]
            observed = bind_agent_payload(fixture("presence.observed"), session, hello)
            observed["payload"]["online_platform_user_ids"] = []
            observed["payload"]["observed_at"] = utc_now().isoformat()
            agent.send_json(observed)
            agent.send_json(observed)
            assert agent.receive_json()["type"] == "protocol.error"

            record = transport_manager.presence[DEV_ACCOUNT_ID]
            assert transport_manager.presence_state_payload(DEV_ACCOUNT_ID)["freshness"] == "current"
            assert transport_manager.presence_state_payload(DEV_ACCOUNT_ID)["online_platform_user_ids"] == []
            # Keep the sweeper and the explicit expiry on the same simulated clock.
            instant = lease.last_heartbeat_at + timedelta(seconds=60)
            monkeypatch.setattr("app.transport.manager.utc_now", lambda: instant)
            client.portal.call(transport_manager.expire, instant)
            assert transport_manager.agent_state_payload(DEV_ACCOUNT_ID)["status"] == "stale"
            instant = lease.last_heartbeat_at + timedelta(seconds=120)
            client.portal.call(transport_manager.expire, instant)
            assert transport_manager.agent_state_payload(DEV_ACCOUNT_ID)["status"] == "disconnected"
            assert DEV_ACCOUNT_ID not in transport_manager.active_agents
            assert lease.connection_id not in transport_manager.agent_connections

            client.portal.call(transport_manager.expire, record.expires_at)
            presence = transport_manager.presence_state_payload(DEV_ACCOUNT_ID)
            assert presence["freshness"] == "unknown"
            assert presence["online_platform_user_ids"] == []
            assert presence["last_observation"] is not None


class RecordingWebSocket:
    def __init__(self, name: str, events: list[tuple]) -> None:
        self.name = name
        self.events = events

    async def send_text(self, text: str) -> None:
        document = json.loads(text)
        self.events.append((self.name, "send", document))

    async def close(self, code: int, reason: str) -> None:
        self.events.append((self.name, "close", code, reason))


@pytest.mark.asyncio
async def test_hard_lease_expiry_closes_then_broadcasts_disconnected() -> None:
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events: list[tuple] = []
    bridge = RecordingWebSocket("bridge", events)
    await manager.bind_bridge(
        bridge,
        principal_id="principal",
        creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(),
    )
    agent = RecordingWebSocket("agent", events)
    lease = await manager.bind_agent(
        agent,
        principal_id="principal",
        creator_account_id=DEV_ACCOUNT_ID,
        agent_installation_id=uuid4(),
        agent_stream_id=uuid4(),
        applied_config_revision=REQUIRED_CONFIG_REVISION,
    )

    events.clear()
    await manager.expire(
        lease.last_heartbeat_at + timedelta(seconds=lease.lease_timeout_seconds)
    )
    assert events[-1][2]["type"] == "agent.state"
    assert events[-1][2]["payload"]["status"] == "stale"

    events.clear()
    await manager.expire(
        lease.last_heartbeat_at + timedelta(seconds=lease.lease_timeout_seconds * 2)
    )
    assert DEV_ACCOUNT_ID not in manager.active_agents
    assert lease.connection_id not in manager.agent_connections
    assert events[0] == (
        "agent",
        "close",
        LEASE_EXPIRED_CLOSE_CODE,
        "Agent heartbeat lease expired",
    )
    assert events[1][0:2] == ("bridge", "send")
    assert events[1][2]["type"] == "agent.state"
    assert events[1][2]["payload"]["status"] == "disconnected"


@pytest.mark.asyncio
async def test_hard_expiry_does_not_retire_a_lease_refreshed_while_waiting() -> None:
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events: list[tuple] = []
    agent = RecordingWebSocket("agent", events)
    lease = await manager.bind_agent(
        agent,
        principal_id="principal",
        creator_account_id=DEV_ACCOUNT_ID,
        agent_installation_id=uuid4(),
        agent_stream_id=uuid4(),
        applied_config_revision=REQUIRED_CONFIG_REVISION,
    )
    expiry_time = lease.last_heartbeat_at + timedelta(
        seconds=lease.lease_timeout_seconds * 2
    )

    async with manager.canonical_database.writer.turn():
        refresh = asyncio.create_task(
            manager.heartbeat(lease, REQUIRED_CONFIG_REVISION, now=expiry_time - timedelta(seconds=1))
        )
        await asyncio.sleep(0)
        expiry = asyncio.create_task(manager.expire(expiry_time))
        await asyncio.sleep(0)
    await asyncio.gather(refresh, expiry)

    assert manager.active_agents[DEV_ACCOUNT_ID] is lease
    assert manager.agent_connections[lease.connection_id] is lease
    assert lease.status == "connected"
    assert not any(event[1] == "close" for event in events)


@pytest.mark.asyncio
async def test_expiry_sweeper_does_not_resurrect_a_disconnected_socket() -> None:
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events: list[tuple] = []
    agent = RecordingWebSocket("agent", events)
    lease = await manager.bind_agent(
        agent,
        principal_id="principal",
        creator_account_id=DEV_ACCOUNT_ID,
        agent_installation_id=uuid4(),
        agent_stream_id=uuid4(),
        applied_config_revision=REQUIRED_CONFIG_REVISION,
    )

    await manager.disconnect_agent(lease.connection_id)
    await manager.expire(lease.last_heartbeat_at + timedelta(seconds=1))

    assert manager.active_agents[DEV_ACCOUNT_ID] is lease
    assert lease.status == "disconnected"
    assert manager.agent_state_payload(DEV_ACCOUNT_ID)["status"] == "disconnected"


def test_agent_lease_timing_defaults_are_configurable() -> None:
    assert Settings.model_fields["agent_heartbeat_interval_seconds"].default == 20
    assert Settings.model_fields["agent_lease_timeout_seconds"].default == 60
    custom = Settings(
        agent_heartbeat_interval_seconds=7,
        agent_lease_timeout_seconds=21,
    )
    assert custom.agent_heartbeat_interval_seconds == 7
    assert custom.agent_lease_timeout_seconds == 21


@pytest.mark.parametrize(
    ("heartbeat_interval", "lease_timeout"),
    [(21, 21), (22, 21)],
)
def test_agent_lease_timing_rejects_heartbeat_at_or_after_timeout(
    heartbeat_interval: int,
    lease_timeout: int,
) -> None:
    with pytest.raises(
        ValidationError,
        match="Agent heartbeat interval must be less than lease timeout",
    ):
        Settings(
            agent_heartbeat_interval_seconds=heartbeat_interval,
            agent_lease_timeout_seconds=lease_timeout,
        )


def test_the_first_state_goes_out_before_the_list():
    with TestClient(app) as client, client.websocket_connect("/ws/bridge") as socket:
        hello = fixture("bridge.hello")
        hello["payload"]["capabilities"].extend(["bridge.lifetime", "companion.checkpoint", "startup.ready"])
        socket.send_json(hello)
        frames = [socket.receive_json()["type"] for _ in range(7)]
        assert frames[:3] == ["bridge.session", "system.state", "state.snapshot"]
        # The watched states come beside the other frames, whenever they are known.
        assert sorted(frames[3:]) == ["agent.state", "companion.state", "presence.state", "system.state"]


@pytest.fixture
def opening_analytics(monkeypatch):
    """The inbox has opened while the row storage is still starting."""
    from types import SimpleNamespace
    from app.core.readiness import look_again

    with TestClient(app) as client, monkeypatch.context() as patch:
        scheduler = app.state.analytics_scheduler
        patch.setattr(scheduler, "rows", SimpleNamespace(opened=False, projections=scheduler.rows.projections))

        def ready():
            patch.undo()
            look_again()

        yield client, ready


def test_an_opening_page_hears_of_the_inbox_while_analytics_is_starting(opening_analytics):
    client, _ = opening_analytics
    states = client.get("/api/v1/startup/readiness", params={"opening": "true"}).json()
    states.pop("removals")
    assert states == dict(inbox="ready", findings="ready", analytics="starting")


def test_a_new_connection_gets_its_list_while_analytics_is_starting(opening_analytics):
    client, ready = opening_analytics
    with client.websocket_connect("/ws/bridge") as socket:
        hello = fixture("bridge.hello")
        hello["payload"]["capabilities"].extend(
            ["bridge.lifetime", "companion.checkpoint", "startup.ready", "inbox.window"])
        socket.send_json(hello)
        session, *frames = [socket.receive_json() for _ in range(7)]
        assert [frame["type"] for frame in frames[:2]] == ["system.state", "state.snapshot"]
        assert sorted(frame["type"] for frame in frames[2:]) == [
            "agent.state", "companion.state", "presence.state", "system.state"]
        assert [frame["payload"]["startup"]["analytics"] for frame in frames
                if frame["type"] == "system.state"] == ["starting", "starting"]
        resync = fixture("state.resync")
        resync["payload"].update(
            connection_id=session["payload"]["connection_id"], creator_account_id=DEV_ACCOUNT_ID,
            bridge_session_id=hello["payload"]["bridge_session_id"], reason="window",
            window=dict(selected=None, start="00"))
        socket.send_json(resync)
        # Turning a page of the list does not wait either.
        window = socket.receive_json()
        assert (window["type"], window["correlation_id"]) == ("state.snapshot", resync["message_id"])
        ready()
        startup = socket.receive_json()["payload"]["startup"]
        assert (startup["inbox"], startup["analytics"]) == ("ready", "ready")


def test_inbox_query_is_negotiated_and_scoped_to_the_current_bridge(monkeypatch):
    from tests.test_projection_v2 import chat, commit_seed
    from app.persistence.history import InboxSearch
    page = InboxSearch.page
    readers = []

    def observe(reader, *args):
        readers.append(reader)
        return page(reader, *args)

    monkeypatch.setattr(InboxSearch, "page", observe)
    with TestClient(app) as client:
        from types import SimpleNamespace
        commit_seed(SimpleNamespace(history=transport_manager.history), account_id=DEV_ACCOUNT_ID,
                    chats=[chat(f"row-{i}") for i in range(109)])
        transport_manager.projection.catch_up(DEV_ACCOUNT_ID)
        with client.websocket_connect("/ws/bridge") as socket:
            hello = fixture("bridge.hello")
            hello["payload"]["capabilities"].extend(["bridge.lifetime", "inbox.search"])
            socket.send_json(hello)
            session = socket.receive_json()
            assert session["type"] == "bridge.session"
            while socket.receive_json()["type"] != "companion.state":
                pass
            payload = dict(connection_id=session["payload"]["connection_id"],
                           bridge_session_id=hello["payload"]["bridge_session_id"], creator_account_id=DEV_ACCOUNT_ID,
                           query="row-99", unread=False, after=None)
            message = dict(protocol_version="2", type="inbox.search", message_id=str(uuid4()), payload=payload)
            socket.send_json(message)
            result = socket.receive_json()
            assert result["type"] == "inbox.result" and result["correlation_id"] == message["message_id"]
            assert [row["conversation_id"] for row in result["payload"]["items"]] == ["row-99"]
            # A late availability callback must leave the active search intact.
            reader = readers[0]
            reader.wake()
            client.portal.call(asyncio.sleep, 0)
            assert reader.db is not None
            payload["connection_id"] = str(uuid4())
            socket.send_json(message)
            assert socket.receive_json()["payload"]["code"] == "identity_conflict"


def test_a_search_that_fails_ends_the_connection_and_logs_the_reason(monkeypatch, caplog):
    from app.persistence.history import InboxSearch

    def fail(*_):
        raise LookupError("value")

    monkeypatch.setattr(InboxSearch, "page", fail)
    with TestClient(app) as client, client.websocket_connect("/ws/bridge") as socket:
        hello = fixture("bridge.hello")
        hello["payload"]["capabilities"].extend(["bridge.lifetime", "inbox.search"])
        socket.send_json(hello)
        session = socket.receive_json()["payload"]
        payload = dict(connection_id=session["connection_id"], bridge_session_id=hello["payload"]["bridge_session_id"],
                       creator_account_id=DEV_ACCOUNT_ID, query="row", unread=False, after=None)
        socket.send_json(dict(protocol_version="2", type="inbox.search", message_id=str(uuid4()), payload=payload))
        with pytest.raises(WebSocketDisconnect) as ended:
            while True:
                socket.receive_json()
    assert ended.value.code == 1013
    assert "bridge_closed_for_another_attempt place=search error=LookupError\n" in caplog.text


@pytest.mark.parametrize("completed", [True, False])
def test_pending_deletion_withholds_the_search_answer_until_it_ends(monkeypatch, completed):
    from collections import Counter
    from types import SimpleNamespace
    from tests.test_projection_v2 import chat, commit_seed
    from app.api.endpoints import transport_ws
    from app.persistence.history import InboxSearch
    page, reads = InboxSearch.page, []
    guard, checks = transport_ws._guard_pairing_reader, []

    def watch(websocket, binding):
        guard(websocket, binding)
        current = websocket.state.pairing_reader

        def check():
            checks.append(database.projection_deletion_fenced(DEV_ACCOUNT_ID))
            return current()

        websocket.state.pairing_reader = check

    def read(reader, *args):
        result = page(reader, *args)
        if not reads:
            database._projection_deletion_fences.add(DEV_ACCOUNT_ID)
        reads.append(result)
        return result

    monkeypatch.setattr(InboxSearch, "page", read)
    monkeypatch.setattr(transport_ws, "_guard_pairing_reader", watch)
    with TestClient(app) as client:
        database = transport_manager.canonical_database
        monkeypatch.setattr(database, "_projection_deletion_fences", set())
        monkeypatch.setattr(database, "_projection_closures", Counter())
        commit_seed(SimpleNamespace(history=transport_manager.history), account_id=DEV_ACCOUNT_ID, chats=[chat("row-1")])
        transport_manager.projection.catch_up(DEV_ACCOUNT_ID)

        def settle(count):
            for _ in range(300):
                if len(reads) < count:
                    client.portal.call(asyncio.sleep, 0.01)
            client.portal.call(asyncio.sleep, 0.3)

        with client.websocket_connect("/ws/bridge") as socket:
            hello = fixture("bridge.hello")
            hello["payload"]["capabilities"].extend(["bridge.lifetime", "inbox.search"])
            socket.send_json(hello)
            session = socket.receive_json()
            while socket.receive_json()["type"] != "companion.state":
                pass
            ids = dict(connection_id=session["payload"]["connection_id"],
                       bridge_session_id=hello["payload"]["bridge_session_id"], creator_account_id=DEV_ACCOUNT_ID)
            message = dict(protocol_version="2", type="inbox.search", message_id=str(uuid4()),
                           payload=dict(ids, query="row-1", unread=False, after=None))
            socket.send_json(message)
            settle(1)
            # Only a periodic checkpoint may check the session during the wait.
            assert len(reads) == 1 and sum(checks) <= 1
            database._projection_closures[DEV_ACCOUNT_ID] += completed
            database._projection_deletion_fences.discard(DEV_ACCOUNT_ID)
            settle(2)
            resync = fixture("state.resync")
            resync["payload"].update(ids)
            socket.send_json(resync)
            frames = [socket.receive_json() for _ in range(2)]
            assert [frame["type"] for frame in frames] == ["inbox.result", "state.snapshot"]
            assert frames[0]["correlation_id"] == message["message_id"] and len(reads) == 2


def test_lifetime_negotiation_and_full_resync_recheck_the_current_binding():
    with TestClient(app) as client:
        marker = client.get("/api/v1/startup/readiness").headers["X-Bridge-Binding"]
        assert marker and client.get("/api/v1/startup/readiness", headers={"X-Bridge-Binding": "old"}).status_code == 401
        with client.websocket_connect("/ws/bridge") as socket:
            hello = fixture("bridge.hello")
            hello["payload"]["capabilities"].extend(["bridge.lifetime", "companion.checkpoint"])
            socket.send_json(hello)
            session = socket.receive_json()
            assert session["type"] == "bridge.session"
            assert session["payload"]["binding"] == marker
            expected = ["state.snapshot", "presence.state", "agent.state", "system.state", "companion.state"]
            assert [socket.receive_json()["type"] for _ in expected] == expected
            resync = fixture("state.resync")
            resync["payload"].update(
                connection_id=session["payload"]["connection_id"],
                bridge_session_id=hello["payload"]["bridge_session_id"],
                creator_account_id=DEV_ACCOUNT_ID,
            )
            socket.send_json(resync)
            frames = [socket.receive_json() for _ in expected]
            assert [frame["type"] for frame in frames] == expected
            assert frames[0]["correlation_id"] == resync["message_id"]
            assert frames[-1]["payload"]["view_revision"] == frames[0]["payload"]["view_revision"]
        with client.websocket_connect("/ws/bridge") as socket:
            _, old, _ = bridge_handshake(socket)
            assert "binding" not in old["payload"]


def test_binding_equality_changes_with_boot_role_and_same_account_session(monkeypatch):
    from app.api import security
    from app.security.runtime_policy import AuthContext
    from dataclasses import replace
    identity = AuthContext("reader", "creator", "creator", session_id="first")
    marker = security.bridge_binding(identity)
    assert marker == security.bridge_binding(identity)
    for other in (replace(identity, role="operator"), replace(identity, principal_id="reader2"),
                  replace(identity, session_id="next"), replace(identity, creator_account_id="second")):
        assert security.bridge_binding(other) != marker
    monkeypatch.setattr(security, "_BOOT", uuid4().hex)
    assert security.bridge_binding(identity) != marker


@pytest.mark.asyncio
async def test_startup_transitions_push_before_checkpoint_and_recover_missing_snapshot(monkeypatch):
    from app.core.readiness import look_again
    from app import main

    repositories = create_canonical_repositories("memory")
    # This isolated manager runs outside the application lifespan.
    monkeypatch.setattr(main.app.state, "analytics_scheduler", None, raising=False)
    # Another test's removals count in the shared store.
    monkeypatch.setattr(main.canonical_store, "value", repositories.history)
    manager = InMemoryTransportManager(repositories)
    events = []
    socket = RecordingWebSocket("ready", events)
    binding = await manager.bind_bridge(
        socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["bridge.lifetime", "startup.ready"])
    binding.marker = "boot.scope"
    fenced = True
    monkeypatch.setattr(main.bridge_store, "account_fenced", lambda account: fenced)
    monkeypatch.setattr(main.analytics_source, "failed", False)
    async def next_frame(kind):
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            while not events:
                await asyncio.sleep(0)
            frame = events.pop(0)[2]
            assert frame["type"] == kind
            return frame["payload"]
    try:
        await manager.watch_startup(binding, main.app.state.startup_states)
        async def expect(inbox, analytics):
            state = await next_frame("system.state")
            # With no account removals the report and the Summary share one state.
            assert state["startup"] == dict(binding=binding.marker, inbox=inbox, findings=analytics,
                                            analytics=analytics, removals=0, removed_since=0, removed={})
        await expect("starting", "ready")
        fenced = False
        look_again()
        await expect("ready", "ready")
        await next_frame("state.snapshot")
        main.analytics_source.failed = True
        await expect("ready", "unavailable")
        main.analytics_source.failed = False
        await expect("ready", "ready")
        fenced = True
        look_again()
        await expect("starting", "ready")
        fenced = False
        look_again()
        await expect("ready", "ready")
        await next_frame("state.snapshot")
        # Another sender repeats the watcher's state. Only the watcher reports a change.
        main.analytics_source.failed = True
        await manager.send_bridge(socket, "system.state", manager.system_state_payload(DEV_ACCOUNT_ID))
        await expect("ready", "ready")
        await expect("ready", "unavailable")
    finally:
        await manager.disconnect_bridge(binding.connection_id)


class HeldWebSocket(RecordingWebSocket):
    """A page that takes no frame before `hold` is set."""

    def __init__(self, name, events):
        super().__init__(name, events)
        self.entered, self.hold = asyncio.Event(), asyncio.Event()

    async def send_text(self, text):
        self.entered.set()
        await self.hold.wait()
        await super().send_text(text)


@pytest.mark.asyncio
async def test_a_held_page_delays_no_other_and_then_gets_the_newest_frame_of_each_kind():
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events = []
    slow = HeldWebSocket("slow", events)
    fast = RecordingWebSocket("fast", events)
    bindings = [await manager.bind_bridge(
        socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["bridge.lifetime"]
    ) for socket in (slow, fast)]
    sample = manager.agent_state_payload(DEV_ACCOUNT_ID)
    try:
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            await manager.broadcast_agent_state(DEV_ACCOUNT_ID)
            await slow.entered.wait()
            await wait_for_test_state(lambda: events)
            assert events[0][:2] == ("fast", "send")
            events.clear()

            def waits(name, revision):
                payload = fixture(name)["payload"]
                return manager.send_bridge(slow, name, dict(payload, view_revision=revision))

            answers = [uuid4(), uuid4()]
            await waits("state.delta", 42)
            await waits("state.snapshot", 43)
            for answer in answers:
                await manager.send_bridge(slow, "inbox.result", dict(
                    creator_account_id=DEV_ACCOUNT_ID, items=[], total=0, more=False), correlation_id=answer)
            for revision in range(44, 64):
                await waits("state.delta", revision)
                await manager.send_bridge(slow, "agent.state", dict(sample, required_history_settings_revision=revision))
            assert not events and len(manager.bridges) == 2
            slow.hold.set()
            await wait_for_test_state(lambda: events and events[-1][2]["type"] == "agent.state" and len(events) > 1)
            sent = [document for _, _, document in events][1:]
            assert [frame["type"] for frame in sent] == ["state.snapshot", "inbox.result", "state.delta", "agent.state"]
            listed, found, change, state = sent
            # The page takes only the answer to its last search.
            assert found["correlation_id"] == str(answers[-1])
            # The changes before the last one are missing, so the page asks for a list.
            assert [listed["payload"]["view_revision"], change["payload"]["view_revision"]] == [43, 63]
            assert state["payload"]["required_history_settings_revision"] == 63
    finally:
        slow.hold.set()
        for binding in bindings:
            await manager.disconnect_bridge(binding.connection_id)


@pytest.mark.asyncio
async def test_a_held_page_ends_with_the_newest_marker_of_each_kind():
    """A state leaves out what isn't known, and the page keeps the part that it had."""
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    page = HeldWebSocket("page", [])
    binding = await manager.bind_bridge(page, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
                                        bridge_session_id=uuid4(), capabilities=["bridge.lifetime"])
    state = manager.system_state_payload(DEV_ACCOUNT_ID)

    def storage(number):
        return {"storage": {"history": "history", "vault": None, "text_analysis": f"text-{number}"}}

    def publications(number):
        return {"publications": {"findings": f"findings-{number}"}}

    try:
        await manager.broadcast_agent_state(DEV_ACCOUNT_ID)
        await asyncio.wait_for(page.entered.wait(), TEST_WAIT_SECONDS)
        for parts in (storage(1) | publications(1), storage(2), storage(3) | publications(3), publications(4), {}):
            await manager.send_bridge(page, "system.state", state | parts)
        page.hold.set()
        await wait_for_test_state(lambda: page.events and page.events[-1][2]["payload"].keys() == state.keys())
        shown = {}
        for _, _, frame in page.events:
            shown.update(frame["payload"])
        assert (shown["storage"], shown["publications"]) == (storage(3)["storage"], publications(4)["publications"])
        assert len(page.events) == 5
    finally:
        page.hold.set()
        await manager.disconnect_bridge(binding.connection_id)


@pytest.mark.asyncio
async def test_a_new_list_leaves_a_waiting_pairing_change():
    """A page without the checkpoint hears of a pairing change only once."""
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    page = HeldWebSocket("page", [])
    binding = await manager.bind_bridge(page, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
                                        bridge_session_id=uuid4(), capabilities=["bridge.lifetime"])
    binding.marker = "boot.scope"
    listed = fixture("state.snapshot")["payload"]
    try:
        await manager.broadcast_agent_state(DEV_ACCOUNT_ID)
        await asyncio.wait_for(page.entered.wait(), TEST_WAIT_SECONDS)
        await manager.send_bridge(page, "state.snapshot", listed)
        await manager._send_pairing_head(binding, 3, binding.view_revision)
        await manager.send_bridge(page, "state.snapshot", listed)
        page.hold.set()
        await wait_for_test_state(lambda: page.events and page.events[-1][2]["type"] == "state.snapshot")
        sent = [document for _, _, document in page.events]
        # Only the newer list goes out.
        assert [frame["type"] for frame in sent] == ["agent.state", "companion.state", "state.snapshot"]
        assert sent[1]["payload"]["revision"] == binding.pairing_revision == 3
        assert sent[2]["payload"]["view_revision"] == binding.view_revision
    finally:
        page.hold.set()
        await manager.disconnect_bridge(binding.connection_id)


@pytest.mark.asyncio
async def test_a_stop_closes_all_pages_at_once():
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events, together = [], asyncio.Barrier(3)

    class Page(RecordingWebSocket):
        async def close(self, code, reason):
            await together.wait()
            await super().close(code, reason)

    for name in ("first", "second", "third"):
        await manager.bind_bridge(Page(name, events), principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
                                  bridge_session_id=uuid4(), capabilities=["bridge.lifetime"])
    await manager.stop()
    assert sorted(name for name, kind, *_ in events if kind == "close") == ["first", "second", "third"]


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["the check refuses", "the session ends"])
async def test_each_frame_waits_for_a_session_check_of_any_length(monkeypatch, end):
    from threading import Event
    from types import SimpleNamespace

    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events, checks = [], []
    started, answer = Event(), Event()
    allowed = True

    def reader():
        checks.append(len(events))
        started.set()
        return answer.wait(TEST_WAIT_SECONDS) and allowed

    socket = RecordingWebSocket("page", events)
    socket.state = SimpleNamespace(pairing_reader=reader)
    binding = await manager.bind_bridge(
        socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["bridge.lifetime"]
    )

    async def queue_during_a_check(seconds):
        """Queue three frames while a check runs that takes this long on the clock of the program."""
        started.clear(), answer.clear()
        await manager.send_bridge(socket, "agent.state", manager.agent_state_payload(DEV_ACCOUNT_ID))
        await asyncio.to_thread(started.wait, TEST_WAIT_SECONDS)
        for name in ("system.state", "presence.state"):
            await manager.send_bridge(socket, name, getattr(manager, name.replace(".", "_") + "_payload")(DEV_ACCOUNT_ID))
        loop = asyncio.get_running_loop()
        now = loop.time
        monkeypatch.setattr(loop, "time", lambda: now() + seconds)
        await asyncio.sleep(.05)

    try:
        await queue_during_a_check(4)
        assert not events
        answer.set()
        await wait_for_test_state(lambda: len(events) == 3)
        assert [document["type"] for _, _, document in events] == ["agent.state", "system.state", "presence.state"]
        assert checks == [0, 1, 2]
        await queue_during_a_check(30)
        if end == "the check refuses":
            allowed = False
        else:
            await manager.end_desktop_session(binding)
        answer.set()
        await wait_for_test_state(lambda: events[-1][1] == "close")
        await asyncio.sleep(.05)
        assert checks == [0, 1, 2, 3]
        assert [(kind, what if kind == "close" else what["type"]) for _, kind, what, *_ in events[3:]] == (
            [("close", 1013)] if end == "the check refuses" else [("send", "protocol.error"), ("close", 1008)])
    finally:
        answer.set()
        await manager.disconnect_bridge(binding.connection_id)


def test_bridge_resync_returns_correlated_snapshot() -> None:
    with TestClient(app) as client:
        with client.websocket_connect("/ws/bridge") as bridge:
            hello, session, _ = bridge_handshake(bridge)
            resync = fixture("state.resync")
            resync["payload"].update(
                connection_id=session["payload"]["connection_id"],
                bridge_session_id=hello["payload"]["bridge_session_id"],
                creator_account_id=DEV_ACCOUNT_ID,
            )
            bridge.send_json(resync)
            snapshot = bridge.receive_json()
            assert snapshot["type"] == "state.snapshot"
            assert snapshot["correlation_id"] == resync["message_id"]


def test_development_stub_fails_closed_for_production_or_non_local_exposure(monkeypatch) -> None:
    monkeypatch.setattr(settings, "environment", "production")
    with pytest.raises(RuntimeError):
        transport_manager.validate_auth_configuration()
    with pytest.raises(AuthenticationError):
        transport_manager.authenticate(
            DEV_AGENT_AUTH_TICKET, DEV_ACCOUNT_ID, role="agent"
        )

    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "websocket_bind_host", "0.0.0.0")
    with pytest.raises(RuntimeError):
        transport_manager.validate_auth_configuration()


def test_companion_change_notices_reach_only_the_account_bridges_in_order(tmp_path, monkeypatch) -> None:
    from app.persistence.companion_pairing import CompanionPairingPersistence

    path = tmp_path / "pairing.sqlite3"
    monkeypatch.setattr(settings, "auth_database_path", path)
    store = SQLiteAuthenticationStore(path)
    pairing = CompanionPairingPersistence(store)

    class Recorder:
        def __init__(self) -> None:
            self.sent: list[dict] = []
            self.completed = asyncio.Queue()

        async def send_text(self, text: str) -> None:
            self.sent.append(json.loads(text))
            self.completed.put_nowait(self.sent[-1]["payload"]["revision"])

        async def next_revision(self):
            # Keep the notice wait below the five-second pairing checkpoint.
            return await asyncio.wait_for(self.completed.get(), 4)

    mine, second, other = Recorder(), Recorder(), Recorder()

    def open_attempt():
        now = utc_now()
        pairing.open_window(pairing_id=b"p" * 32, installation_id="installation",
                            creator_account_id=DEV_ACCOUNT_ID, opened_at=now,
                            expires_at=now + timedelta(minutes=2), brain_nonce=b"n" * 32,
                            brain_noise_public_key=b"b" * 32, wrapped_brain_noise_private_key=b"wrapped")

    async def exercise() -> None:
        bindings = []
        wake = transport_manager._pairing_wake
        wait = wake.wait
        idle = asyncio.Event()

        async def watch_wait():
            if not wake.is_set():
                idle.set()
            return await wait()

        monkeypatch.setattr(wake, "wait", watch_wait)
        for socket, account in ((mine, DEV_ACCOUNT_ID), (second, DEV_ACCOUNT_ID), (other, "other-account")):
            binding = await transport_manager.bind_bridge(
                socket, principal_id="principal", creator_account_id=account, bridge_session_id=uuid4()
            )
            bindings.append(binding)
            await transport_manager.watch_companion(binding)
            idle.clear()
            assert await socket.next_revision() == 0
        await asyncio.wait_for(idle.wait(), TEST_WAIT_SECONDS)
        await asyncio.to_thread(open_attempt)
        for socket in (mine, second):
            assert await socket.next_revision() == pairing.head(DEV_ACCOUNT_ID)[0] == 1
        with pytest.raises(ValueError), store.database.transaction() as db:
            db.execute("DELETE FROM companion_pairing_windows")
            raise ValueError("rollback")
        with store.database.transaction() as db:
            db.execute("DELETE FROM companion_pairing_windows")
        for socket in (mine, second):
            assert await socket.next_revision() == 2
        now = utc_now()
        pairing.open_window(pairing_id=b"q" * 32, installation_id="installation",
                            creator_account_id=DEV_ACCOUNT_ID, opened_at=now,
                            expires_at=now + timedelta(seconds=1), brain_nonce=b"n" * 32,
                            brain_noise_public_key=b"b" * 32, wrapped_brain_noise_private_key=b"wrapped")
        for socket in (mine, second):
            revision = await socket.next_revision()
            assert revision >= 3
            while revision == 3:
                revision = await socket.next_revision()
            assert revision == pairing.head(DEV_ACCOUNT_ID)[0]
        assert pairing.window(b"q" * 32).state.value == "expired"
        for binding in bindings:
            await transport_manager.disconnect_bridge(binding.connection_id)

    asyncio.run(exercise())
    assert len(other.sent) == 1
    for socket in (mine, second):
        assert all(message["type"] == "companion.state" for message in socket.sent)
        revisions = [message["payload"]["revision"] for message in socket.sent]
        assert revisions[:3] == [0, 1, 2]
        assert all(a < b for a, b in zip(revisions, revisions[1:]))
        assert revisions[-1] > 3
    assert set(mine.sent[0]["payload"]) == {"creator_account_id", "revision", "changed_at"}


def test_companion_rechecks_the_current_reader_before_publishing(monkeypatch):
    from types import SimpleNamespace
    from app.api.endpoints import transport_ws
    from app.transport.manager import AuthorizationError

    identity = SimpleNamespace(creator_account_id=DEV_ACCOUNT_ID, principal_id="reader", role="operator")
    monkeypatch.setattr(transport_ws, "connection_runtime_policy", lambda _: SimpleNamespace(identity=identity))
    socket = SimpleNamespace(state=SimpleNamespace(), cookies={settings.bridge_session_cookie_name: "synthetic"})

    async def exercise():
        binding = await transport_manager.bind_bridge(
            socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID, bridge_session_id=uuid4()
        )
        transport_ws._guard_pairing_reader(socket, binding)
        assert socket.state.pairing_reader()
        for field, value in (("role", "agent"), ("creator_account_id", "another"), ("principal_id", "another")):
            previous = getattr(identity, field)
            setattr(identity, field, value)
            with pytest.raises(AuthorizationError):
                await transport_manager._send_pairing_head(binding, 1)
            setattr(identity, field, previous)
        assert binding.pairing_revision is None

    asyncio.run(exercise())


def test_companion_checkpoint_samples_committed_state_after_lost_wake(tmp_path, monkeypatch):
    from app.persistence.database import AuthSQLite
    from app.persistence.companion_pairing import CompanionPairingPersistence

    path = tmp_path / "checkpoint.sqlite3"
    monkeypatch.setattr(settings, "auth_database_path", path)
    owner = CompanionPairingPersistence(SQLiteAuthenticationStore(path))
    monkeypatch.setattr(AuthSQLite, "wake_observers", lambda _db: None)

    class Socket:
        def __init__(self):
            self.received = asyncio.Queue()

        async def send_text(self, text):
            frame = json.loads(text)
            assert frame["type"] == "companion.state"
            self.received.put_nowait(frame["payload"]["revision"])

    async def exercise():
        old, current = Socket(), Socket()
        for socket, capabilities in ((old, []), (current, ["companion.checkpoint"])):
            binding = await transport_manager.bind_bridge(
                socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
                bridge_session_id=uuid4(), capabilities=capabilities)
            await transport_manager.watch_companion(binding)
            # Establish the baseline before the five-second checkpoint can send it.
            assert await asyncio.wait_for(socket.received.get(), 3) == 0
        assert len(transport_manager._companion_tasks) == 1
        assert await asyncio.wait_for(current.received.get(), 8) == 0
        assert old.received.empty()
        now = utc_now()
        owner.open_window(pairing_id=b"p" * 32, installation_id="installation",
                          creator_account_id=DEV_ACCOUNT_ID, opened_at=now,
                          expires_at=now + timedelta(minutes=2), brain_nonce=b"n" * 32,
                          brain_noise_public_key=b"b" * 32, wrapped_brain_noise_private_key=b"wrapped")
        assert await asyncio.wait_for(current.received.get(), 8) == owner.head(DEV_ACCOUNT_ID)[0] == 1
        assert old.received.empty()

    asyncio.run(exercise())

@pytest.mark.asyncio
async def test_a_failed_send_detaches_before_a_slow_close():
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    entered, release, delivered = (asyncio.Event() for _ in range(3))

    class Slow(RecordingWebSocket):
        async def send_text(self, text):
            raise OSError

        async def close(self, code, reason):
            entered.set()
            await release.wait()

    class Fast(RecordingWebSocket):
        async def send_text(self, text):
            delivered.set()

    bindings = [await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
                bridge_session_id=uuid4(), capabilities=["bridge.lifetime"])
                for socket in (Slow("slow", []), Fast("fast", []))]
    slow = bindings[0]
    try:
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            await manager.broadcast_agent_state(DEV_ACCOUNT_ID)
            await entered.wait()
            assert slow.connection_id not in manager.bridges
            await delivered.wait()
    finally:
        release.set()
        for binding in bindings:
            await manager.disconnect_bridge(binding.connection_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("place", ["frames", "list", "startup state", "send"])
async def test_a_connection_that_ends_for_another_attempt_logs_the_reason(tmp_path, monkeypatch, caplog, place):
    from types import SimpleNamespace
    manager, events = InMemoryTransportManager(create_canonical_repositories("memory")), []
    socket = RecordingWebSocket("bridge", events)

    def fail(*_, **__):
        raise LookupError("value")

    socket.state = SimpleNamespace(pairing_reader=fail if place == "frames" else None,
                                   publication_reader=fail, publication_path=tmp_path / "analytics.sqlite3")
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
                                        bridge_session_id=uuid4(), capabilities=["bridge.lifetime"])
    if place == "startup state":
        await manager.watch_startup(binding, unchanging(inbox="ready", findings="ready", analytics="ready"))
    elif place == "list":
        binding.startup = {"inbox": "ready", "removals": manager.canonical_database.deletion_count(DEV_ACCOUNT_ID)}
        monkeypatch.setattr(manager, "send_snapshot", fail)
        await manager.schedule_projection(DEV_ACCOUNT_ID)
    else:
        if place == "send":
            monkeypatch.setattr(manager, "send_bridge", fail)
        await manager.broadcast_agent_state(DEV_ACCOUNT_ID)
    await wait_for_test_state(lambda: ("bridge", "close", 1013, "Rebind") in events)
    assert [record.getMessage() for record in caplog.records] == [
        f"bridge_closed_for_another_attempt place={place} error=LookupError"]


def test_only_a_program_that_stops_closes_with_1012():
    """The page empties itself at this code, which the server sends when it stops."""
    sources = [path.read_text(encoding="utf-8") for path in (Path(__file__).parents[1] / "app").rglob("*.py")]
    assert len(sources) > 100 and not [source for source in sources if "1012" in source]


def test_one_queue_per_bridge():
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    assert not hasattr(manager, "_state_delta_queues")
    assert not hasattr(manager, "broadcast_state_delta")

def test_window_bind_resync_and_deep_link_never_send_a_full_snapshot():
    from types import SimpleNamespace
    from tests.test_projection_v2 import chat, commit_seed
    with TestClient(app) as client:
        commit_seed(SimpleNamespace(history=transport_manager.history), account_id=DEV_ACCOUNT_ID,
                    chats=[chat(f"row-{i:03}") for i in range(120)])
        transport_manager.projection.catch_up(DEV_ACCOUNT_ID)
        with client.websocket_connect("/ws/bridge") as socket:
            hello = fixture("bridge.hello")
            hello["payload"]["capabilities"].extend(["bridge.lifetime", "inbox.window", "companion.checkpoint"])
            hello["payload"]["window"] = dict(start="00", selected="row-119")
            socket.send_json(hello)
            session = socket.receive_json()
            assert session["type"] == "bridge.session"
            def read():
                frame = socket.receive_json()
                assert frame["type"] == "state.snapshot"
                payload = frame["payload"]
                assert len(payload["conversations"]) == 50
                assert payload["window"]["total"] == 120
                assert payload["window"]["selected"]["conversation_id"] == "row-119"
                while socket.receive_json()["type"] != "companion.state":
                    pass
                return payload
            first = read()
            assert "row-119" not in [row["conversation_id"] for row in first["conversations"]]
            request = fixture("state.resync")
            request["payload"].update(connection_id=session["payload"]["connection_id"],
                bridge_session_id=hello["payload"]["bridge_session_id"], creator_account_id=DEV_ACCOUNT_ID,
                window=dict(start=first["window"]["next"], selected="row-119"))
            socket.send_json(request)
            second = read()
            assert second["window"]["start"] == second["window"]["rank"] == first["window"]["next"]
            assert first["window"]["start"] == second["window"]["previous"] == "00"
            assert second["window"]["generation"] == first["window"]["generation"]
            place = request["payload"]["window"]
            request["payload"]["reason"] = "window"
            for shown, start in (("row-003", place["start"]), ("row-007", "00")):
                request["payload"]["window"] = place | {"start": start, "shown": shown}
                socket.send_json(request)
            # Showing another conversation changes nothing in the list, so only the second position is answered.
            assert read()["window"]["start"] == "00"
            assert transport_manager.open_conversations(DEV_ACCOUNT_ID) == ("row-007",)

@pytest.mark.asyncio
async def test_publication_wake_and_repair_are_independent_and_scoped(tmp_path):
    from types import SimpleNamespace
    from app.analytics.database import ProjectionsDatabase
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    db = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    frames = asyncio.Queue()
    heads = {"metrics": "m1", "findings": "f1"}

    class Socket:
        state = SimpleNamespace()
        async def send_text(self, raw):
            frame = json.loads(raw)
            if frame["type"] == "system.state":
                await frames.put(frame["payload"].get("publications"))

    socket = Socket()
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["bridge.lifetime", "startup.ready", "analytics.heads"])
    binding.marker = "boot.scope"
    delivered = []

    def sample(known):
        delivered.append(known)
        return dict(heads)

    socket.state.publication_delay = socket.state.publication_wait = None
    socket.state.publication_reader = sample
    socket.state.publication_path = db.path
    try:
        await manager.watch_startup(binding, unchanging(inbox="starting", findings="ready", analytics="ready"))
        assert await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS) == heads
        first = dict(heads)
        heads["findings"] = "f2"
        with db.transaction() as conn:
            conn.execute("UPDATE projection_store_identity SET schema_identity=schema_identity")
        assert await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS) == heads
        assert delivered[:2] == [None, first]
        # A full disk commits nothing, so the thread that writes there wakes the file's followers itself.
        heads["disk_full"] = True
        db.wake_observers()
        assert await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS) == heads
        heads["metrics"] = "m2"
        await manager._send_pairing_head(binding, 1, 0, manager._side_frames(DEV_ACCOUNT_ID))
        assert await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS) == heads
        # A repair always takes a complete, checked sample.
        assert delivered[-1] is None
        assert frames.empty()
    finally:
        await manager.disconnect_bridge(binding.connection_id)


def test_publication_reader_refuses_a_replaced_actor(monkeypatch):
    from types import SimpleNamespace
    from app.api.endpoints import transport_ws
    from app.api.security import bridge_binding
    from app.security.runtime_policy import AuthContext
    actor = AuthContext("reader", "creator", "creator", session_id="original")
    replacement = AuthContext("reader", "creator", "operator", session_id="other")
    socket = SimpleNamespace(state=SimpleNamespace(), cookies={}, headers={}, app=app)
    binding = SimpleNamespace(marker=bridge_binding(actor), creator_account_id="creator",
        principal_id="reader", capabilities=["analytics.heads"])
    monkeypatch.setattr(transport_ws, "connection_runtime_policy", lambda _: SimpleNamespace(identity=replacement))
    transport_ws._guard_pairing_reader(socket, binding)
    assert not socket.state.pairing_reader()
    assert socket.state.publication_reader() is None

@pytest.mark.asyncio
async def test_progress_stream_collapses_a_burst_and_repairs_a_lost_terminal():
    from app.transport.manager import ProgressStream

    tick, count = 0, 0
    frames = []
    async def deliver(frame):
        frames.append(frame)

    def sample():
        nonlocal count
        count += 1
        return {"status": "current", "value": {"assessed": min(2, round(tick * 1.5))}}

    stream = ProgressStream(sample, deliver, clock=lambda: tick)
    await stream.publish("running")
    for _ in range(1000):
        assert await stream.publish("running") == 1
    assert count == len(frames) == 1
    tick = 1
    await stream.publish("running")
    assert count == len(frames) == 2
    tick = 1.1
    await stream.publish("complete")
    lost = frames.pop()
    tick = 3
    await stream.publish("complete", repair=True)
    assert count == 4 and [f["sequence"] for f in frames] == [1, 2, 4]
    assert lost["sequence"] == 3 and frames[-1]["sampled_at"]
    await stream.publish("erasure")
    assert len(frames) == 4


def test_progress_socket_rechecks_creator_before_reading(monkeypatch):
    from types import SimpleNamespace
    from app.api.endpoints import transport_ws, paid_insights
    from app.api.security import bridge_binding
    from app.security.runtime_policy import AuthContext

    actor = AuthContext("reader", "creator", "creator", session_id="original")
    socket = SimpleNamespace(state=SimpleNamespace(), cookies={}, headers={}, app=app)
    binding = SimpleNamespace(marker=bridge_binding(actor), creator_account_id="creator",
        principal_id="reader", capabilities=["analytics.heads", "report.progress"])
    other = AuthContext("reader", "creator", "operator", session_id="replacement")
    monkeypatch.setattr(transport_ws, "connection_runtime_policy", lambda _: SimpleNamespace(identity=other))
    monkeypatch.setattr(paid_insights, "read_progress", lambda *args: pytest.fail("read outside scope"), raising=False)
    transport_ws._guard_pairing_reader(socket, binding)
    assert socket.state.progress_reader() == {"status": "denied", "value": None}

def test_model_socket_rechecks_creator_before_reading(monkeypatch):
    from types import SimpleNamespace
    from app.api.endpoints import transport_ws, nlp_dependencies
    from app.api.security import bridge_binding
    from app.security.runtime_policy import AuthContext

    actor = AuthContext("reader", "creator", "creator", session_id="original")
    socket = SimpleNamespace(state=SimpleNamespace(), cookies={}, headers={}, app=app)
    binding = SimpleNamespace(marker=bridge_binding(actor), creator_account_id="creator",
        principal_id="reader", capabilities=["analytics.heads", "model.progress"])
    other = AuthContext("reader", "creator", "operator", session_id="replacement")
    monkeypatch.setattr(transport_ws, "connection_runtime_policy", lambda _: SimpleNamespace(identity=other))
    monkeypatch.setattr(nlp_dependencies, "status", lambda *args: pytest.fail("read outside scope"), raising=False)
    transport_ws._guard_pairing_reader(socket, binding)
    assert socket.state.model_reader() == {"status": "denied", "value": None}

@pytest.mark.asyncio
async def test_model_progress_follows_stage_and_repairs_without_a_second_command(tmp_path):
    from types import SimpleNamespace
    from app.analytics.database import ProjectionsDatabase
    from app.transport.manager import ProgressStream
    from app.persistence.nlp_dependencies import model_changes
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    frames = asyncio.Queue()
    class Socket:
        state = SimpleNamespace(publication_path=ProjectionsDatabase(tmp_path / "store.db").path,
                                publication_delay=None, publication_wait=None)
        async def send_text(self, raw):
            pass
    socket = Socket()
    socket.state.publication_reader = lambda known: None
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["bridge.lifetime", "startup.ready", "analytics.heads", "model.progress"])
    binding.marker = "boot.scope"
    stage, tick = "running", 0
    socket.state.model_stage = lambda: (stage, 0)
    reads = []
    def read():
        reads.append(stage)
        return dict(status="current", value=dict(state=stage))
    try:
        binding.model = ProgressStream(read, frames.put, clock=lambda: tick)
        await manager.watch_startup(binding, unchanging(inbox="starting", findings="ready", analytics="ready"))
        assert (await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS))["value"]["state"] == "running"
        for _ in range(1000):
            model_changes.tell()
        await asyncio.sleep(0)
        stage = "paused"
        model_changes.tell()
        assert (await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS))["value"]["state"] == "paused"
        tick = 2
        binding.queue_system_repair()
        assert (await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS))["sequence"] == 3
        assert reads == ["running", "paused", "paused"]
    finally:
        await manager.disconnect_bridge(binding.connection_id)

@pytest.mark.asyncio
async def test_storage_wake_and_repair_follow_canonical_commits(tmp_path):
    from types import SimpleNamespace
    from app.analytics.database import ProjectionsDatabase
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    db = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    frames = asyncio.Queue()
    from app.persistence.companion_pairing import PAIRING_RESOURCE
    heads = {"history": "m1", "vault": "f1"}
    repaired = asyncio.Event()

    class Socket:
        state = SimpleNamespace()
        async def send_text(self, raw):
            frame = json.loads(raw)
            if frame["type"] == "system.state":
                await frames.put(frame["payload"].get("storage"))
            if frame["type"] == PAIRING_RESOURCE["channel"]:
                repaired.set()

    socket = Socket()
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["bridge.lifetime", "startup.ready", "analytics.heads", "storage.heads"])
    binding.marker = "boot.scope"
    delivered = []

    def sample(known):
        delivered.append(known)
        return dict(heads)

    socket.state.publication_delay = socket.state.publication_wait = None
    socket.state.publication_reader = lambda known: None
    socket.state.storage_reader = sample
    socket.state.publication_path = db.path
    try:
        await manager.watch_startup(binding, unchanging(inbox="ready", findings="ready", analytics="ready"))
        assert await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS) == heads
        # An inbox that is open by the first reading also brings the list.
        await wait_for_test_state(lambda: binding.data_revision is not None)
        first = dict(heads)
        heads["vault"] = "f2"
        with manager.canonical_database.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO account_heads(creator_account_id,updated_at) VALUES(?,?)", ("scope", "now"))
        assert await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS) == heads
        assert delivered[:2] == [None, first]
        # A repair repeats the latest state even if the previous update arrived.
        heads["history"] = "m2"
        with manager.canonical_database.transaction() as conn:
            conn.execute("UPDATE account_heads SET updated_at='later' WHERE creator_account_id='scope'")
        assert await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS) == heads
        await manager._send_pairing_head(binding, 1, 0, manager._side_frames(DEV_ACCOUNT_ID))
        await asyncio.wait_for(repaired.wait(), TEST_WAIT_SECONDS)
        assert await asyncio.wait_for(frames.get(), TEST_WAIT_SECONDS) == heads
        assert delivered[-1] is None
        assert frames.empty()
    finally:
        await manager.disconnect_bridge(binding.connection_id)

@pytest.mark.asyncio
async def test_checkpoint_samples_permission_after_admission(monkeypatch):
    from types import SimpleNamespace
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events = []
    socket = RecordingWebSocket("history", events)
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["companion.checkpoint"])
    permission = "missing"

    def admit():
        nonlocal permission
        permission = "granted"
        return True

    socket.state = SimpleNamespace(pairing_reader=admit)
    monkeypatch.setattr(manager, "browser_surface", lambda _: dict(capture="active", site_access="granted",
        history_permission=permission, legal_review_required=False, reported_at=utc_now().isoformat()))
    try:
        await manager._send_pairing_head(binding, 1, 0, manager._side_frames(DEV_ACCOUNT_ID))
        agent, = [frame["payload"] for _, _, frame in events if frame["type"] == "agent.state"]
        assert agent["browser"]["history_permission"] == "granted"
    finally:
        await manager.disconnect_bridge(binding.connection_id)

@pytest.mark.asyncio
async def test_disconnect_during_report_expiry_wake(tmp_path):
    from types import SimpleNamespace
    from app.transport.manager import LocalSQLite, model_changes

    async def discard(*args):
        pass

    state = SimpleNamespace(publication_path=tmp_path / "reports.sqlite3",
                            publication_delay=60, publication_wait=None, publication_reader=lambda known: None)
    binding = SimpleNamespace(websocket=SimpleNamespace(state=state), creator_account_id=DEV_ACCOUNT_ID,
                              marker="boot.scope", model=None, report=None, connection_id="page", listed=0)
    manager = SimpleNamespace(send_bridge=discard, system_state_payload=lambda _: {}, bridges={"page": binding})
    before = set(LocalSQLite._observers), list(model_changes.entries)
    await InMemoryTransportManager.watch_startup(
        manager, binding, unchanging(inbox="ready", findings="ready", analytics="ready"))
    # Cancel as the initial wake completes, before the next expiry.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    watcher = binding.watching
    watcher.cancel()
    try:
        done, _ = await asyncio.wait({watcher}, timeout=TEST_WAIT_SECONDS)
        assert watcher in done and watcher.cancelled()
        assert (LocalSQLite._observers, model_changes.entries) == before
    finally:
        if not watcher.done():
            watcher.cancel()

def test_reconnect_status_uses_one_read_while_another_writer_is_active(tmp_path, monkeypatch):
    repositories = create_canonical_repositories(
        "sqlite", canonical_path=tmp_path / "canonical.db", projection_path=tmp_path / "projection.db",
    )
    manager = InMemoryTransportManager(repositories)
    manager.agent_state_payload(DEV_ACCOUNT_ID)
    db = repositories.database
    opens = []
    connect = db.connect

    def counted(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.execute("PRAGMA busy_timeout=0")
        opens.append(True)
        return connection

    with db.transaction() as writer:
        writer.execute("UPDATE history_settings SET settings_revision=settings_revision+1")
        monkeypatch.setattr(db, "connect", counted)
        status = manager.agent_state_payload(DEV_ACCOUNT_ID)
        assert status["required_history_settings_revision"] == 0
        assert len(opens) == 1
    assert manager.agent_state_payload(DEV_ACCOUNT_ID)["required_history_settings_revision"] == 1

@pytest.mark.asyncio
@pytest.mark.parametrize("previous", [3, 4], ids=["changed", "missed"])
async def test_pairing_checkpoint_precedes_slow_system_repair(previous):
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events = []
    binding = await manager.bind_bridge(RecordingWebSocket("settings", events), principal_id="reader",
        creator_account_id=DEV_ACCOUNT_ID, bridge_session_id=uuid4(), capabilities=["companion.checkpoint"])
    binding.marker = "boot.scope"
    binding.pairing_revision = previous
    repaired = []

    def repair():
        repaired.append(True)
        assert [frame["type"] for _, _, frame in events].count("companion.state") == 1

    binding.queue_system_repair = repair
    try:
        await manager._send_pairing_head(binding, 4, 1, manager._side_frames(DEV_ACCOUNT_ID), checkpoint=True)
        updates = [frame["payload"] for _, _, frame in events if frame["type"] == "companion.state"]
        assert [(head["revision"], head["view_revision"]) for head in updates] == [(4, 1)]
        assert repaired == [True]
    finally:
        await manager.disconnect_bridge(binding.connection_id)

@pytest.mark.asyncio
async def test_pairing_commit_does_not_queue_behind_another_settings_repair(tmp_path):
    from threading import Event
    from types import SimpleNamespace
    from app.analytics.database import ProjectionsDatabase

    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    db = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    events, held, release = [], Event(), Event()

    def repair(known):
        if release.is_set():
            return None
        held.set()
        assert release.wait(TEST_WAIT_SECONDS)

    release.set()
    socket = RecordingWebSocket("settings", events)
    socket.state = SimpleNamespace(publication_path=db.path, publication_delay=None, publication_wait=None,
                                   publication_reader=repair)
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["companion.checkpoint"])
    binding.marker = "boot.scope"
    try:
        await manager.watch_startup(binding, unchanging(inbox="starting", findings="ready", analytics="ready"))
        await wait_for_test_state(lambda: binding.startup)
        release.clear()
        await manager._send_pairing_head(binding, 1, 0, manager._side_frames(DEV_ACCOUNT_ID), checkpoint=True)
        assert await asyncio.to_thread(held.wait, TEST_WAIT_SECONDS)
        await manager._send_pairing_head(binding, 2)
        assert [f["payload"]["revision"] for _, _, f in events if f["type"] == "companion.state"] == [1, 2]
        assert not release.is_set()
    finally:
        release.set()
        await manager.disconnect_bridge(binding.connection_id)

def test_storage_samples_one_policy_before_reading_and_rechecks_after(monkeypatch):
    from types import SimpleNamespace
    from app.api import activation
    from app.api.endpoints import transport_ws
    from app.api.security import bridge_binding
    from app.security.runtime_policy import AuthContext

    actor = AuthContext("reader", "creator", "creator", session_id="original")
    other = AuthContext("reader", "creator", "creator", session_id="replacement")
    socket = SimpleNamespace(state=SimpleNamespace(), cookies={}, headers={}, app=app)
    binding = SimpleNamespace(marker=bridge_binding(actor), creator_account_id="creator",
        principal_id="reader", capabilities=["analytics.heads", "storage.heads"])
    calls = []

    def policy(_):
        calls.append("policy")
        return SimpleNamespace(identity=other if "read" in calls else actor)

    monkeypatch.setattr(transport_ws, "connection_runtime_policy", policy)
    monkeypatch.setattr(activation, "require_activated_runtime", lambda: None)
    monkeypatch.setattr("app.persistence.retention.storage_heads", lambda *args, **kwargs: calls.append("read") or {})
    transport_ws._guard_pairing_reader(socket, binding)
    assert socket.state.storage_reader() is None
    assert calls == ["policy", "read", "policy"]


@pytest.mark.parametrize(("reader", "source"), [
    ("storage_reader", "app.persistence.retention.storage_heads"),
    ("publication_reader", "app.analytics.publication_events.publication_heads"),
])
def test_page_samples_each_head_once_between_session_checks(tmp_path, monkeypatch, reader, source):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.api import activation
    from app.api.endpoints import transport_ws
    from app.api.security import bridge_binding
    from app.security.runtime_policy import AuthContext

    actor = AuthContext("reader", "creator", "creator", session_id="original")
    projections = SimpleNamespace(database=object(), path=tmp_path / "analytics.sqlite3")
    rows = SimpleNamespace(projections=projections, heads=lambda account, known: dict(heads))
    scheduler = SimpleNamespace(rows=rows, closed=False)
    monkeypatch.setattr(transport_ws, "ROWS_SECONDS", 0)
    socket = SimpleNamespace(state=SimpleNamespace(), cookies={}, headers={}, app=SimpleNamespace(
        state=SimpleNamespace(analytics_scheduler=scheduler, report_clock=utc_now)))
    binding = SimpleNamespace(marker=bridge_binding(actor), creator_account_id="creator", principal_id="reader",
        capabilities=["analytics.heads", "storage.heads"], report=None)
    calls, heads, opened = [], {"first": "1", "vault": "1"}, []
    if reader == "publication_reader":
        heads["findings"] = "1"
    replaced = AuthContext("reader", "creator", "creator", session_id="replacement")
    replace_during_read = False

    def policy(_):
        calls.append("policy")
        return SimpleNamespace(identity=actor)

    def sample(*args, **options):
        nonlocal actor
        calls.append("read")
        if reader == "storage_reader":
            assert options["creator"] == (actor.role == "creator")
        if replace_during_read:
            actor = replaced
        return dict(heads)

    canonical = transport_ws.transport_manager.canonical_database
    connect = canonical.connect

    def opening(**options):
        opened.append(canonical.store_name)
        return connect(**options)

    monkeypatch.setattr(canonical, "connect", opening)
    monkeypatch.setattr(transport_ws, "connection_runtime_policy", policy)
    monkeypatch.setattr(activation, "require_activated_runtime", lambda: None)
    monkeypatch.setattr(source, sample)
    transport_ws._guard_pairing_reader(socket, binding)
    read = getattr(socket.state, reader)
    known = read()
    assert known == heads and calls == ["policy", "read", "policy"]
    calls.clear()
    opened.clear()
    assert read(known) == known and calls == ["policy", "read"]
    assert opened == ["canonical"]
    calls.clear()
    opened.clear()
    heads["first"] = "2"
    assert read(known) == heads and calls == ["policy", "read", "policy"]
    assert opened == ["canonical"]
    calls.clear()
    replace_during_read = True
    assert read(known) is None and calls == ["policy", "read", "policy"]
    calls.clear()
    assert read(known) is None and calls == ["policy"]

    def inactive():
        raise HTTPException(503)

    actor = AuthContext("reader", "creator", "operator", session_id="other")
    binding.marker = bridge_binding(actor)
    replace_during_read = False
    heads["vault"] = None
    assert read(known) == heads
    socket.headers["sec-fetch-site"] = "cross-site"
    calls.clear()
    assert read(heads) is None and calls == ["policy"]
    socket.headers.clear()
    monkeypatch.setattr(activation, "require_activated_runtime", inactive)
    calls.clear()
    assert read(heads) is None and calls == ["policy"]


def test_publication_sees_a_deletion_committed_after_the_account_check(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.analytics.database import ProjectionsDatabase
    from app.api import activation, dependencies
    from app.api.endpoints import transport_ws
    from app.api.security import bridge_binding
    from app.bootstrap import canonical_store
    from app.security.runtime_policy import AuthContext

    repositories = create_canonical_repositories("sqlite", canonical_path=tmp_path / "canonical.sqlite3")
    monkeypatch.setattr(canonical_store, "value", repositories.history)
    monkeypatch.setattr(transport_manager, "canonical_database", repositories.database)
    projections = SimpleNamespace(database=ProjectionsDatabase(tmp_path / "analytics.sqlite3"))
    projections.path = projections.database.path
    rows = SimpleNamespace(projections=projections, heads=lambda account, known: {})
    scheduler = SimpleNamespace(rows=rows, closed=False)
    actor = AuthContext("reader", "creator", "creator", session_id="original")
    socket = SimpleNamespace(state=SimpleNamespace(), cookies={}, headers={}, app=SimpleNamespace(
        state=SimpleNamespace(analytics_scheduler=scheduler, report_clock=utc_now)))
    binding = SimpleNamespace(marker=bridge_binding(actor), creator_account_id="creator", principal_id="reader",
        capabilities=["analytics.heads"], report=True)
    monkeypatch.setattr(transport_ws, "connection_runtime_policy", lambda _: SimpleNamespace(identity=actor))
    monkeypatch.setattr(activation, "require_activated_runtime", lambda: None)
    transport_ws._guard_pairing_reader(socket, binding)
    before = socket.state.publication_reader()
    assert socket.state.progress_stage == (False,)
    check = dependencies.require_analytics_account

    def delete_after_check(account, *, scoped):
        check(account, scoped=scoped)
        with repositories.database.transaction() as db:
            db.execute("INSERT INTO deletion_barriers VALUES (?,'message','removed',1,?,'test')",
                       (account, utc_now().isoformat()))

    monkeypatch.setattr(dependencies, "require_analytics_account", delete_after_check)
    after = socket.state.publication_reader(before)
    assert socket.state.progress_stage == (True,)
    assert after["findings"] != before["findings"]


@pytest.fixture
def rows(tmp_path, monkeypatch):
    """What a page is told of the analysis rows. A test sets the clock, the rows and the removals."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from app.analytics.message_analysis.read import MessageAnalysisUnavailable
    from app.analytics.message_analysis.thread import MessageAnalysisFollower
    from app.api import activation, dependencies
    from app.api.endpoints import transport_ws
    from app.api.security import bridge_binding
    from app.security.runtime_policy import AuthContext

    actor = AuthContext("reader", "creator", "creator", session_id="original")
    world = SimpleNamespace(clock=100.0, waits=[], findings="1", removals=0, answering=True, counting=lambda: None)
    world.projections = SimpleNamespace(database=object(), path=tmp_path / "analytics.sqlite3")
    rows = MessageAnalysisFollower(SimpleNamespace(deletion_count=lambda _: world.removals), world.projections, None, None)

    def answer_from_the_rows(account, consume, timeout):
        world.waits.append(timeout)
        if not world.answering:
            raise MessageAnalysisUnavailable("behind")
        return consume(SimpleNamespace(heads=dict(metrics=str(int(world.clock * 100)), counting=world.counting())))

    monkeypatch.setattr(rows, "read", answer_from_the_rows)
    scheduler = SimpleNamespace(rows=rows, closed=False)
    socket = SimpleNamespace(state=SimpleNamespace(), cookies={}, headers={}, app=SimpleNamespace(
        state=SimpleNamespace(analytics_scheduler=scheduler, report_clock=utc_now)))
    binding = SimpleNamespace(marker=bridge_binding(actor), creator_account_id="creator", principal_id="reader",
        capabilities=["analytics.heads"], report=None)
    monkeypatch.setattr(transport_ws, "monotonic", lambda: world.clock)
    monkeypatch.setattr(transport_ws, "transport_manager", SimpleNamespace(canonical_database=SimpleNamespace(
        shared_reads=nullcontext, read=nullcontext, deletion_pending_in=lambda *_: False)))
    monkeypatch.setattr(transport_ws, "connection_runtime_policy", lambda _: SimpleNamespace(identity=actor))
    monkeypatch.setattr(activation, "require_activated_runtime", lambda: None)
    monkeypatch.setattr(dependencies, "require_analytics_account", lambda _, **options: None)
    monkeypatch.setattr("app.analytics.publication_events.publication_heads",
        lambda *args, **options: dict(findings=world.findings))
    transport_ws._guard_pairing_reader(socket, binding)
    world.read, world.state = socket.state.publication_reader, socket.state
    return world


def test_many_changes_of_the_analysis_rows_are_told_as_few(rows):
    """A page reads once for each change it is told of. The last one waits until the time is over."""
    from app.analytics.message_analysis.thread import READ_SECONDS
    from app.api.endpoints import transport_ws
    from app.protocol.payloads import PublicationHeads

    read, state, rows.answering = rows.read, rows.state, False
    known = read()
    # A frame without a marker says that it isn't known what can be answered. One with a marker alone says everything can.
    assert PublicationHeads(**known).model_dump() == dict(findings="1") and state.publication_wait is None
    rows.answering = True
    rows.clock += 1
    known = read(known)
    assert PublicationHeads(**known).model_dump() == dict(metrics="10100", findings="1") and state.publication_wait is None
    told = [known["metrics"]]
    for _ in range(300):
        rows.clock += 0.01
        answer = read(known)
        assert (state.publication_wait is None) == (answer != known) and (state.publication_wait or 0) <= transport_ws.ROWS_SECONDS
        if answer != known:
            told.append(answer["metrics"])
        known = answer
    # Only a new page waits for the rows. Each subsequent change needs one read.
    assert len(told) == 5 and rows.waits == [READ_SECONDS] + [0.0] * len(told)
    # Findings are told at once, and that doesn't put off the rows.
    rows.findings, rows_told = "2", state.rows_told
    rows.clock += 0.01
    assert read(known) == dict(known, findings="2") and state.rows_told == rows_told


def test_a_count_names_the_removals_that_it_reflects(rows):
    """A page leaves out a count from before a removal it knows of, so a repeated count names the old number."""
    from app.protocol.payloads import PublicationHeads

    rows.counting = lambda: dict(counted_from=None, days=[])
    known = rows.read()
    assert PublicationHeads(**known).counting.removals == 0
    rows.removals, rows.findings = 1, "2"
    rows.clock += 0.01
    known_of_findings = dict(known, findings="2")
    assert rows.read(known) == known_of_findings and rows.state.publication_wait
    rows.answering, rows.findings = False, "3"
    rows.clock += 1
    assert rows.read(known_of_findings) == dict(known, findings="3") and rows.state.publication_wait is None
    rows.answering = True
    rows.clock += 1
    known = rows.read(known)
    assert known["counting"]["removals"] == 1

    def removed_while_counting():
        rows.removals += 1
        return dict(counted_from=None, days=[])

    rows.counting = removed_while_counting
    rows.clock += 1
    assert rows.read(known)["counting"]["removals"] == 1
    assert rows.removals == 2


@pytest.mark.asyncio
async def test_summary_catch_up_reaches_a_waiting_page_during_report_cleanup(rows, tmp_path, monkeypatch):
    from app.analytics.database import ProjectionsDatabase
    from app.api import dependencies
    from fastapi import HTTPException

    def check(account, *, scoped=False):
        if not scoped:
            raise HTTPException(503)

    monkeypatch.setattr(dependencies, "require_analytics_account", check)
    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    db = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    events = []
    socket = RecordingWebSocket("analytics", events)
    socket.state = rows.state
    socket.state.publication_path = db.path
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["bridge.lifetime", "startup.ready", "analytics.heads"])
    binding.marker = "boot.scope"
    rows.answering = False

    def frames():
        return [event["payload"] for _, _, event in events if event["type"] == "system.state"]

    try:
        await manager.watch_startup(binding, unchanging(inbox="starting", findings="starting", analytics="ready"))
        await wait_for_test_state(frames)
        assert frames()[-1]["publications"] == {"findings": "1"}
        rows.answering = True
        rows.clock += 1
        db.wake_observers()
        await wait_for_test_state(lambda: len(frames()) == 2)
        assert frames()[-1]["publications"] == {"metrics": "10100", "findings": "1"}
        assert frames()[-1]["startup"]["findings"] == "starting"
        # A known marker cannot bypass the full account gate while the report is unavailable.
        known = frames()[-1]["publications"]
        rows.clock += 1
        assert rows.read(known) is None
        assert rows.read(known, rows_only=True)["metrics"] == "10200"
        # A known marker cannot stand in for storage during recovery.
        rows.projections.database = None
        assert rows.read(known, rows_only=True) is None
        assert rows.read(rows_only=True) is None
    finally:
        await manager.disconnect_bridge(binding.connection_id)


@pytest.mark.asyncio
async def test_heads_that_had_to_wait_follow_without_another_change(tmp_path):
    from types import SimpleNamespace
    from app.analytics.database import ProjectionsDatabase

    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events, waits = [], [0.02, 0.02]
    socket = RecordingWebSocket("analytics", events)

    def reader(known):
        socket.state.publication_wait = waits.pop() if waits else None
        return dict(metrics="1" if waits else "2", findings="1")

    socket.state = SimpleNamespace(publication_path=ProjectionsDatabase(tmp_path / "analytics.sqlite3").path,
                                   publication_delay=None, publication_reader=reader)
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["companion.checkpoint"])
    binding.marker = "boot.scope"
    try:
        await manager.watch_startup(
            binding, unchanging(inbox="starting", findings="ready", analytics="ready"))
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            while waits or [f["payload"]["publications"]["metrics"] for _, _, f in events if f["type"] == "system.state"] != ["1", "2"]:
                await asyncio.sleep(0.01)
    finally:
        await manager.disconnect_bridge(binding.connection_id)


@pytest.mark.asyncio
async def test_a_projected_record_reaches_the_page_as_one_snapshot(monkeypatch):
    from types import SimpleNamespace
    from app.api.endpoints import transport_ws
    from app.persistence.history import IngestResult
    from app.persistence.store_writer import StoreWriter

    calls = []

    def record(name):
        async def call(*args, **kwargs):
            calls.append(name)
        return call

    outcomes = [IngestResult("accepted", 1, canonical_revision=4), IngestResult("accepted", 2)]
    monkeypatch.setattr(transport_ws, "_schedule_report_maintenance", lambda *_: calls.append("analytics"))
    monkeypatch.setattr(transport_ws, "transport_manager", SimpleNamespace(
        is_current_fence=lambda _: True, ingest_delta=lambda *_: outcomes.pop(0), send_agent=record("ack"),
        schedule_projection=lambda _: calls.append("projection"), broadcast_catchup=record("freshness"),
        canonical_database=SimpleNamespace(writer=StoreWriter())))
    lease = AgentLease(websocket=None, principal_id="agent", creator_account_id=DEV_ACCOUNT_ID,
                       connection_id=uuid4(), fencing_token="token", agent_installation_id=uuid4(),
                       agent_stream_id=uuid4(), config_auth_ticket="test", applied_config_revision=None,
                       last_heartbeat_at=utc_now())
    message = SimpleNamespace(type="ingest.delta", message_id=uuid4(), payload=lease)
    assert await transport_ws._handle_agent_message(None, lease, message)
    assert calls == ["ack", "projection", "analytics"]
    calls.clear()
    assert await transport_ws._handle_agent_message(None, lease, message)
    assert calls == ["ack", "freshness"]


@pytest.mark.asyncio
async def test_checkpoint_samples_view_after_concurrent_freshness_update():
    from types import SimpleNamespace

    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    events = []
    socket = RecordingWebSocket("inbox", events)
    binding = await manager.bind_bridge(socket, principal_id="reader", creator_account_id=DEV_ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=["companion.checkpoint"])
    binding.marker = "boot.scope"
    binding.view_revision = 11

    def admit():
        binding.view_revision = 12
        return True

    socket.state = SimpleNamespace(pairing_reader=admit)
    try:
        await manager._send_pairing_head(binding, 1, 11, checkpoint=True)
        assert events[-1][2]["payload"]["view_revision"] == 12
    finally:
        await manager.disconnect_bridge(binding.connection_id)


def test_ordinary_baseline_only_accepts_markers_and_never_acks_pending_deltas():
    with TestClient(app) as client, client.websocket_connect("/__test__/agent-protocol") as agent:
        hello, session = agent_handshake(agent)
        begin, chat, marker, commit = fixture_snapshot_frames(session, hello)
        leap = dict(begin["payload"], through_seq=101, chunk_count=0,
                    record_counts=dict(chats=0, messages=0, coverage_evidence=0))
        proof = dict(begin["payload"], record_counts=dict(chats=1, messages=1, coverage_evidence=1))
        for invalid in (leap, proof):
            agent.send_json(dict(begin, payload=invalid))
            assert agent.receive_json()["payload"]["code"] == "invariant_failed"
        for frame in (begin, chat):
            agent.send_json(frame)
            assert agent.receive_json()["type"] == "ingest.ack"
        body = dict(tombstone=False, message=fixture("ingest.delta")["payload"]["change"]["message"])
        evidence = dict(type="inventory.member", generation_id=str(uuid4()), conversation_id="chat-1")
        for kind, record in (("message", body), ("coverage_evidence", evidence)):
            agent.send_json(dict(marker, payload=dict(marker["payload"], entity_kind=kind, records=[record])))
            assert agent.receive_json()["payload"]["code"] == "invariant_failed"
        for frame in (marker, commit):
            agent.send_json(frame)
            assert agent.receive_json()["payload"]["committed_source_seq"] == 0
        send_first_message(agent, session, hello)
        # A lost receipt may be requested after a newer delta. The committed
        # upload is immutable and its duplicate never rewinds the checkpoint.
        for frame in (begin, chat, marker, commit):
            agent.send_json(frame)
            ack = agent.receive_json()["payload"]
            assert ack["committed_source_seq"] == 1 and ack["snapshot_progress"]["committed"]
        with transport_manager.canonical_database.read() as db:
            assert [row[0] for row in db.execute("SELECT message_id FROM account_messages")] == ["message-1"]
            assert db.execute("SELECT entity_id FROM entity_tombstones").fetchone()[0] == "removed"


@pytest.mark.parametrize("staged", ["advance", "message", "coverage_evidence"])
def test_lease_cannot_commit_preexisting_nonbaseline_staging(staged):
    from tests import test_history_v2 as records

    history = transport_manager.history
    key = records.StreamKey(DEV_ACCOUNT_ID, records.INSTALLATION_ID, records.STREAM_ID)
    sid = uuid4()
    chunks = int(staged != "advance")
    start = records.begin(sid, chunks=chunks, chats=0, messages=int(staged == "message"),
                          coverage=int(staged == "coverage_evidence"))
    if not chunks:
        start.through_seq = 101
    assert history.begin_snapshot(key, start).status == "accepted"
    if chunks:
        record = (dict(tombstone=False, message=records.raw_message("unconfirmed")) if staged == "message"
                  else dict(type="inventory.member", generation_id=str(uuid4()), conversation_id="chat-1"))
        assert history.add_snapshot_chunk(key, records.chunk(sid, 0, staged, [record])).status == "accepted"

    with TestClient(app) as client, client.websocket_connect("/__test__/agent-protocol") as agent:
        hello, session = agent_handshake(agent)
        assert session["payload"]["pending_snapshot_id"] == str(sid)
        commit = fixture_snapshot_frames(session, hello)[-1]
        commit["payload"].update(snapshot_id=str(sid), chunk_count=chunks)
        agent.send_json(commit)
        assert agent.receive_json()["payload"]["code"] == "invariant_failed"
        assert history.checkpoint(key) is None
        assert history.pending_snapshot(key) == (sid, chunks)


def test_missing_checkpoint_requires_a_marker_only_repair_even_after_reconnect():
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as agent:
            hello, session = agent_handshake(agent, acknowledged=100)
            assert session["payload"]["committed_source_seq"] == 0
            assert session["payload"]["resume_action"] == "snapshot_required"
            begin, _, _, commit = fixture_snapshot_frames(session, hello)
            begin["payload"].update(through_seq=100, chunk_count=0, record_counts=dict(chats=0, messages=0, coverage_evidence=0))
            agent.send_json(begin)
            assert agent.receive_json()["payload"]["code"] == "invariant_failed"
            begin["payload"]["discard_coverage_through_seq"] = 101
            agent.send_json(begin)
            progress = agent.receive_json()["payload"]
            assert not progress["snapshot_progress"]["committed"] and progress["committed_source_seq"] == 0

        with client.websocket_connect("/__test__/agent-protocol") as resumed:
            hello, session = agent_handshake(resumed, acknowledged=100)
            assert session["payload"]["pending_snapshot_id"] == begin["payload"]["snapshot_id"]
            commit["payload"]["chunk_count"] = 0
            resumed.send_json(bind_agent_payload(commit, session, hello))
            assert resumed.receive_json()["payload"]["committed_source_seq"] == 100

        # A lost commit acknowledgement does not open a second gap.
        with client.websocket_connect("/__test__/agent-protocol") as confirmed:
            hello, session = agent_handshake(confirmed, acknowledged=99)
            assert session["payload"]["resume_action"] == "resume"
            leap = bind_agent_payload(begin, session, hello)
            leap["payload"].pop("discard_coverage_through_seq")
            leap["payload"].update(snapshot_id=str(uuid4()), through_seq=101)
            confirmed.send_json(leap)
            assert confirmed.receive_json()["payload"]["code"] == "invariant_failed"
            with transport_manager.canonical_database.read() as db:
                assert [tuple(row) for row in db.execute("SELECT first_seq,through_seq FROM ingest_recovery")] == [(1, 100)]
                assert db.execute("SELECT committed_source_seq FROM ingest_checkpoints").fetchone()[0] == 100


def test_delivery_gap_lost_acknowledgement_resumes_without_granting_history():
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as agent:
            hello, session = agent_handshake(agent)
            commit_fixture_snapshot(agent, session, hello)
            gap = bind_agent_payload(fixture("ingest.delta"), session, hello)
            gap["payload"].update(source_seq=1, change=dict(
                type="delivery.gap", reason="too_large", discard_coverage_through_seq=2))
            agent.send_json(gap)
            assert agent.receive_json()["payload"]["committed_source_seq"] == 1
        with client.websocket_connect("/__test__/agent-protocol") as resumed:
            hello, session = agent_handshake(resumed, acknowledged=0)
            assert session["payload"]["resume_action"] == "resume"
            assert session["payload"]["committed_source_seq"] == 1
            resumed.send_json(bind_agent_payload(gap, session, hello))
            assert resumed.receive_json()["payload"]["committed_source_seq"] == 1
            following = bind_agent_payload(fixture("ingest.delta"), session, hello)
            following["payload"].update(source_seq=2, event_id=str(uuid4()))
            resumed.send_json(following)
            assert resumed.receive_json()["payload"]["committed_source_seq"] == 2
            with transport_manager.canonical_database.read() as db:
                assert db.execute("SELECT COUNT(*) FROM raw_ingest_events").fetchone()[0] == 2
                assert db.execute("SELECT COUNT(*) FROM history_settings WHERE desired_state='running'").fetchone()[0] == 0
                assert tuple(db.execute("SELECT reason,through_seq FROM ingest_recovery").fetchone()) == ("too_large", 1)
            assert transport_manager.history.coverage(DEV_ACCOUNT_ID)["status"] == "partial"


def test_refusal_survives_disconnect_before_begin_and_replacement_of_a_lost_manifest():
    with TestClient(app) as client:
        with client.websocket_connect("/__test__/agent-protocol") as agent:
            hello, session = agent_handshake(agent)
            _, ack = commit_fixture_snapshot(agent, session, hello)
            checkpoint = ack["payload"]["committed_source_seq"]
            refused = bind_agent_payload(fixture("ingest.delta"), session, hello)
            refused["payload"].update(source_seq=checkpoint + 1, change=dict(type="coverage.observed",
                evidence=dict(type="inventory.member", generation_id=str(uuid4()), conversation_id="chat-1")))
            agent.send_json(refused)
            assert agent.receive_json()["type"] == "ingest.rejected"
            assert agent.receive_json()["type"] == "sync.required"
            with transport_manager.canonical_database.read() as db:
                assert tuple(db.execute("SELECT reason,through_seq,snapshot_id FROM ingest_recovery").fetchone()) == (
                    "refused_coverage", checkpoint + 1, None)
        with client.websocket_connect("/__test__/agent-protocol") as resumed:
            hello, session = agent_handshake(resumed, acknowledged=checkpoint)
            resumed.send_json(bind_agent_payload(refused, session, hello))
            assert resumed.receive_json()["type"] == "ingest.rejected"
            assert resumed.receive_json()["type"] == "sync.required"
            start = bind_agent_payload(fixture("ingest.snapshot"), session, hello)
            start["payload"].update(snapshot_id=str(uuid4()), through_seq=checkpoint + 1, chunk_count=0,
                                    record_counts=dict(chats=0, messages=0, coverage_evidence=0),
                                    discard_coverage_through_seq=checkpoint + 2)
            resumed.send_json(start)
            assert resumed.receive_json()["type"] == "ingest.ack"
        with client.websocket_connect("/__test__/agent-protocol") as replaced:
            hello, session = agent_handshake(replaced, acknowledged=checkpoint)
            begin, _, _, commit = fixture_snapshot_frames(session, hello)
            sid = str(uuid4())
            begin["payload"].update(snapshot_id=sid, replaces_snapshot_id=session["payload"]["pending_snapshot_id"],
                                    through_seq=checkpoint, chunk_count=0, record_counts=dict(chats=0, messages=0, coverage_evidence=0))
            commit["payload"].update(snapshot_id=sid, chunk_count=0)
            for frame in (begin, commit):
                replaced.send_json(frame)
                assert replaced.receive_json()["payload"]["committed_source_seq"] == checkpoint
            replaced.send_json(bind_agent_payload(refused, session, hello))
            assert replaced.receive_json()["type"] == "ingest.rejected"
            assert replaced.receive_json()["type"] == "sync.required"


def test_live_coverage_repair_is_bounded_and_new_messages_resume():
    with TestClient(app) as client, client.websocket_connect("/__test__/agent-protocol") as agent:
        hello, session = agent_handshake(agent)
        _, ack = commit_fixture_snapshot(agent, session, hello)
        checkpoint = ack["payload"]["committed_source_seq"]

        def send(sequence, change):
            delta = bind_agent_payload(fixture("ingest.delta"), session, hello)
            delta.update(message_id=str(uuid4()))
            delta["payload"].update(event_id=str(uuid4()), source_seq=sequence, change=change)
            agent.send_json(delta)
            return delta

        def unknown(sequence):
            return send(sequence, dict(type="coverage.observed", evidence=dict(type="inventory.member",
                generation_id=str(uuid4()), conversation_id="chat-1")))

        def repair(through, discard, *, accepted=True):
            begin = bind_agent_payload(fixture("ingest.snapshot"), session, hello)
            begin["payload"].update(snapshot_id=str(uuid4()), through_seq=through, chunk_count=0,
                                    discard_coverage_through_seq=discard,
                                    record_counts=dict(chats=0, messages=0, coverage_evidence=0))
            agent.send_json(begin)
            if not accepted:
                assert agent.receive_json()["payload"]["code"] == "invariant_failed"
                return
            assert agent.receive_json()["type"] == "ingest.ack"
            for name in ("through_seq", "record_counts", "max_frame_bytes", "discard_coverage_through_seq"):
                begin["payload"].pop(name)
            begin["message_id"] = str(uuid4())
            begin["payload"]["frame_kind"] = "commit"
            agent.send_json(begin)
            assert agent.receive_json()["payload"]["committed_source_seq"] == through

        # The extension can already have four requests outstanding. A gap
        # rejection would independently start a second snapshot.
        refused = [unknown(checkpoint + index) for index in range(1, 5)]
        assert agent.receive_json()["type"] == "ingest.rejected"
        request = agent.receive_json()
        assert request["type"] == "sync.required"
        assert request["payload"]["reason"] == "invariant_failed"
        assert request["payload"]["expected_next_source_seq"] == checkpoint + 1
        for _ in range(3):
            assert agent.receive_json()["payload"]["code"] == "invariant_failed"
        assert incomplete() == [0]
        # A snapshot that did not advance cannot trigger another request for
        # the same frozen data. Retrying the identical batch stays bounded.
        repair(checkpoint, checkpoint + 4, accepted=False)
        for delta in refused * 5:
            agent.send_json(delta)
            assert agent.receive_json()["payload"]["code"] == "invariant_failed"
        repair(checkpoint + 4, checkpoint + 4, accepted=False)
        repair(checkpoint + 1, checkpoint + 4)
        for sequence, item in enumerate(refused[1:], checkpoint + 2):
            agent.send_json(item)
            assert agent.receive_json()["payload"]["committed_source_seq"] == sequence
        # These events arrived after the first snapshot froze its through_seq.
        unknown(checkpoint + 5)
        queued = dict(message_id="queued", chat_id="chat-1", sender_platform_user_id="fan-1",
                      text="sample", sent_at="2026-07-19T10:01:00Z", direction="inbound")
        pending = send(checkpoint + 6, dict(type="message.upsert", message=queued))
        assert agent.receive_json()["type"] == "ingest.rejected"
        request = agent.receive_json()
        assert request["type"] == "sync.required"
        assert request["payload"]["expected_next_source_seq"] == checkpoint + 5
        assert agent.receive_json()["payload"]["code"] == "invariant_failed"
        repair(checkpoint + 6, checkpoint + 6, accepted=False)
        repair(checkpoint + 5, checkpoint + 6)
        agent.send_json(pending)
        assert agent.receive_json()["payload"]["committed_source_seq"] == checkpoint + 6
        send(checkpoint + 7, dict(type="message.upsert", message=dict(message_id="later", chat_id="chat-1",
            sender_platform_user_id="fan-1", text="sample", sent_at="2026-07-19T10:02:00Z", direction="inbound")))
        assert agent.receive_json()["type"] == "ingest.ack"
        with transport_manager.canonical_database.read() as db:
            assert db.execute("SELECT count(*) FROM account_messages WHERE message_id IN ('queued','later')").fetchone()[0] == 2
        # A refused message or snapshot cannot request another repair.
        send(checkpoint + 8, dict(type="message.upsert", message=dict(message_id="bad", chat_id="missing",
            sender_platform_user_id="fan-1", text="sample", sent_at="2026-07-19T10:03:00Z", direction="inbound")))
        assert agent.receive_json()["type"] == "ingest.rejected"
        bad = bind_agent_payload(fixture("ingest.snapshot"), session, hello)
        for name in ("through_seq", "record_counts", "max_frame_bytes"):
            bad["payload"].pop(name)
        bad["payload"].update(frame_kind="commit", snapshot_id=str(uuid4()))
        agent.send_json(bad)
        assert agent.receive_json()["type"] == "ingest.rejected"
        agent.send_json(bad)
        assert agent.receive_json()["type"] == "ingest.rejected"


@pytest.mark.asyncio
async def test_resume_state_rereads_the_fence_after_leaving_the_event_loop(monkeypatch):
    from threading import get_ident

    manager = InMemoryTransportManager(create_canonical_repositories("memory"))
    lease = AgentLease(websocket=None, principal_id="agent", creator_account_id=DEV_ACCOUNT_ID,
                       connection_id=uuid4(), fencing_token="token", agent_installation_id=uuid4(),
                       agent_stream_id=uuid4(), config_auth_ticket="test", applied_config_revision=None,
                       last_heartbeat_at=utc_now())
    manager.active_agents[DEV_ACCOUNT_ID] = lease
    loop_thread = get_ident()

    def superseded(key):
        assert get_ident() != loop_thread
        manager.active_agents.pop(DEV_ACCOUNT_ID)
        return 12, (uuid4(), 1)

    monkeypatch.setattr(manager.history, "resume_state", superseded)
    assert await manager.resume_state_for(lease) is None
