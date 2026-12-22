from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.bootstrap import transport_manager
from app.main import app
from inner_protocol_harness import inner_protocol_app
from app.protocol import AGENT_TO_BRAIN_ADAPTER
from app.services.agent_configuration import (
    BOOTSTRAP_CAPTURE_POLICY,
    BOOTSTRAP_CONFIG_REVISION,
    AgentConfigurationAuthority,
    InMemoryAgentConfigRepository,
    config_document_digest,
)
from app.transport import DEV_ACCOUNT_ID

pytestmark = [pytest.mark.ci_tier('fast')]


FIXTURES = Path(__file__).parents[1] / "shared" / "fixtures" / "protocol" / "v2"
# The revision a first publication on top of the bootstrap document issues.
PUBLISHED_CONFIG_REVISION = (
    f"config-{int(BOOTSTRAP_CONFIG_REVISION.removeprefix('config-')) + 1}"
)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def reset_transport(inner_protocol_app) -> None:
    transport_manager.reset()
    yield
    transport_manager.reset()


def agent_handshake(socket, hello: dict | None = None) -> tuple[dict, dict]:
    hello = deepcopy(hello or fixture("agent.hello"))
    socket.send_json(hello)
    session = socket.receive_json()
    assert session["type"] == "agent.session"
    if session["payload"]["resume_action"] == "snapshot_required":
        assert socket.receive_json()["type"] == "sync.required"
    return hello, session


def bind_report(
    report: dict,
    session: dict,
    *,
    revision: str,
    digest: str,
) -> dict:
    report = deepcopy(report)
    report["message_id"] = str(uuid4())
    report["payload"].update(
        connection_id=session["payload"]["connection_id"],
        fencing_token=session["payload"]["fencing_token"],
        creator_account_id=DEV_ACCOUNT_ID,
        config_revision=revision,
        digest=digest,
        outcome="applied",
    )
    return report


def test_repository_seals_each_monotonic_revision_against_mutation() -> None:
    repository = InMemoryAgentConfigRepository()
    authority = AgentConfigurationAuthority(repository)
    capture_policy = {
        "observation_interval_seconds": 45,
        "rules": [
            {
                "resource": "presence",
                "url_pattern": "/api2/v2/users/list",
                "enabled": True,
            }
        ],
    }
    published = asyncio.run(
        authority.publish(
            DEV_ACCOUNT_ID,
            capture_policy=capture_policy,
            command_policy={
                "allowed_actions": [],
                "max_text_length": 500,
                "require_idempotency": True,
            },
            issued_at=datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc),
        )
    )
    assert published.config_revision == PUBLISHED_CONFIG_REVISION

    capture_policy["rules"][0]["enabled"] = False
    published.capture_policy.rules[0].enabled = False
    stored = repository.document(DEV_ACCOUNT_ID, PUBLISHED_CONFIG_REVISION)
    assert stored is not None
    assert stored.capture_policy.rules[0].enabled is True
    with pytest.raises(ValueError, match="immutable"):
        repository.add_document(stored)


def test_bootstrap_requires_a_dependency_closed_capture_policy() -> None:
    repository = InMemoryAgentConfigRepository()
    authority = AgentConfigurationAuthority(repository)

    current = repository.document(DEV_ACCOUNT_ID, BOOTSTRAP_CONFIG_REVISION)
    assert current is not None
    assert authority.required_document(DEV_ACCOUNT_ID).config_revision == BOOTSTRAP_CONFIG_REVISION
    assert current.capture_policy.model_dump(mode="json") == BOOTSTRAP_CAPTURE_POLICY
    assert {
        (rule.resource, rule.url_pattern)
        for rule in current.capture_policy.rules
        if rule.enabled
    } == {
        ("chats", "/api2/v2/chats"),
        ("chats", "/api2/v2/users/*/chats"),
        ("messages", "/api2/v2/chats/*/messages"),
        ("messages", "/ws3"),
        ("messages", "/ws3/*"),
    }


def test_no_account_is_derived_from_installation_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside the development stub an account must be supplied, never derived."""

    monkeypatch.setattr(settings, "websocket_auth_mode", "local_session")

    authority = AgentConfigurationAuthority(InMemoryAgentConfigRepository())

    assert authority.bootstrap_account_id is None
    with pytest.raises(RuntimeError, match="No account is authorized"):
        authority.bootstrap()
    assert (
        AgentConfigurationAuthority(
            InMemoryAgentConfigRepository(), bootstrap_account_id=DEV_ACCOUNT_ID
        ).bootstrap_account_id
        == DEV_ACCOUNT_ID
    )


def test_publish_rejects_message_capture_without_chat_dependency() -> None:
    authority = AgentConfigurationAuthority(InMemoryAgentConfigRepository())
    with pytest.raises(ValueError, match="requires enabled chat capture"):
        asyncio.run(
            authority.publish(
                DEV_ACCOUNT_ID,
                capture_policy={
                    "observation_interval_seconds": 60,
                    "rules": [
                        {
                            "resource": "messages",
                            "url_pattern": "/api2/v2/chats/*/messages",
                            "enabled": True,
                        }
                    ],
                },
                command_policy={
                    "allowed_actions": [],
                    "max_text_length": 500,
                    "require_idempotency": True,
                },
            )
        )


def test_publish_signals_connected_agent_and_new_session_self_heals_loss() -> None:
    client = TestClient(app)
    with client.websocket_connect("/__test__/agent-protocol") as agent:
        _, session = agent_handshake(agent)
        assert session["payload"]["required_config_revision"] == BOOTSTRAP_CONFIG_REVISION
        published = asyncio.run(
            transport_manager.publish_config(
                DEV_ACCOUNT_ID,
                capture_policy={
                    "observation_interval_seconds": 60,
                    "rules": [
                        {
                            "resource": "chats",
                            "url_pattern": "/api2/v2/chats",
                            "enabled": True,
                        },
                        {
                            "resource": "messages",
                            "url_pattern": "/api2/v2/chats/*/messages",
                            "enabled": True,
                        }
                    ],
                },
                command_policy={
                    "allowed_actions": ["message.send"],
                    "max_text_length": 800,
                    "require_idempotency": True,
                },
            )
        )
        available = agent.receive_json()
        assert available["type"] == "config.available"
        assert available["payload"]["required_config_revision"] == PUBLISHED_CONFIG_REVISION
        assert available["payload"]["digest"] == published.digest

        assert asyncio.run(transport_manager.signal_config_available(DEV_ACCOUNT_ID))
        repeated_signal = agent.receive_json()
        assert repeated_signal["type"] == "config.available"
        assert repeated_signal["payload"] == available["payload"]

    with client.websocket_connect("/__test__/agent-protocol") as reconnected:
        _, repeated = agent_handshake(reconnected)
        assert repeated["payload"]["required_config_revision"] == PUBLISHED_CONFIG_REVISION


def test_config_drift_stays_degraded_for_stale_report_and_clears_on_confirmation() -> None:
    client = TestClient(app)
    initial = transport_manager.required_config_document(DEV_ACCOUNT_ID)
    with client.websocket_connect("/ws/bridge") as bridge:
        bridge.send_json(fixture("bridge.hello"))
        assert bridge.receive_json()["type"] == "bridge.session"
        for _ in range(5):
            bridge.receive_json()

        with client.websocket_connect("/__test__/agent-protocol") as agent:
            hello = fixture("agent.hello")
            hello["payload"]["applied_config_revision"] = BOOTSTRAP_CONFIG_REVISION
            _, session = agent_handshake(agent, hello)
            connected = bridge.receive_json()
            assert connected["type"] == "agent.state"
            assert connected["payload"]["degraded_reason"] is None

            published = asyncio.run(
                transport_manager.publish_config(
                    DEV_ACCOUNT_ID,
                    capture_policy={
                        "observation_interval_seconds": 90,
                        "rules": [
                            {
                                "resource": "chats",
                                "url_pattern": "/api2/v2/chats",
                                "enabled": True,
                            }
                        ],
                    },
                    command_policy={
                        "allowed_actions": [],
                        "max_text_length": 250,
                        "require_idempotency": True,
                    },
                )
            )
            drift = bridge.receive_json()
            assert drift["payload"]["required_config_revision"] == PUBLISHED_CONFIG_REVISION
            assert drift["payload"]["applied_config_revision"] == BOOTSTRAP_CONFIG_REVISION
            assert drift["payload"]["degraded_reason"] is not None
            assert agent.receive_json()["type"] == "config.available"

            stale = bind_report(
                fixture("config.applied"),
                session,
                revision=initial.config_revision,
                digest=initial.digest,
            )
            asyncio.run(
                transport_manager.record_config_applied(
                    transport_manager.active_agents[DEV_ACCOUNT_ID],
                    AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(stale)).payload,
                )
            )
            stale_state = bridge.receive_json()
            assert stale_state["type"] == "agent.state"
            assert stale_state["payload"]["required_config_revision"] == PUBLISHED_CONFIG_REVISION
            assert stale_state["payload"]["applied_config_revision"] == BOOTSTRAP_CONFIG_REVISION
            assert stale_state["payload"]["degraded_reason"] is not None
            # Applying config now also refreshes readiness (configuration alignment
            # can change), so a system.state trails each agent.state.
            stale_readiness = bridge.receive_json()
            assert stale_readiness["type"] == "system.state"

            current = bind_report(
                fixture("config.applied"),
                session,
                revision=published.config_revision,
                digest=published.digest,
            )
            asyncio.run(
                transport_manager.record_config_applied(
                    transport_manager.active_agents[DEV_ACCOUNT_ID],
                    AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(current)).payload,
                )
            )
            converged = bridge.receive_json()
            assert converged["type"] == "agent.state"
            assert converged["payload"]["required_config_revision"] == PUBLISHED_CONFIG_REVISION
            assert converged["payload"]["applied_config_revision"] == PUBLISHED_CONFIG_REVISION
            assert converged["payload"]["degraded_reason"] is None
            converged_readiness = bridge.receive_json()
            assert converged_readiness["type"] == "system.state"


def test_companion_config_report_reconciles_only_valid_current_revision(monkeypatch) -> None:
    transport_manager.reset()
    account = DEV_ACCOUNT_ID
    installation = uuid4()
    authority = AgentConfigurationAuthority(InMemoryAgentConfigRepository())
    monkeypatch.setattr(transport_manager, "config_authority", authority)
    document = authority.required_document(account)
    binding = SimpleNamespace(
        principal_id="agent", creator_account_id=account,
        agent_installation_id=str(installation),
    )
    calls = []

    class Progress:
        def reconcile(self, **kwargs):
            calls.append(kwargs)

        def mark(self, milestone):
            pass

    async def broadcast(*args):
        pass

    monkeypatch.setattr(transport_manager, "_onboarding_progress", Progress())
    monkeypatch.setattr(transport_manager, "is_current_fence", lambda lease: True)
    monkeypatch.setattr(transport_manager, "broadcast_agent_state", broadcast)
    monkeypatch.setattr(transport_manager, "broadcast_system_state", broadcast)
    lease = SimpleNamespace(
        websocket=SimpleNamespace(authority=SimpleNamespace(
            binding=binding, record_initial_configuration=lambda current: calls.append(current())
        )),
        creator_account_id=account,
        principal_id="agent",
        agent_installation_id=installation,
        applied_config_revision=None,
    )
    valid = SimpleNamespace(
        config_revision=document.config_revision, digest=document.digest,
        outcome="applied", capabilities=(),
    )
    asyncio.run(transport_manager.record_config_applied(lease, valid))
    assert calls == [True]
    calls.clear()
    invalid = SimpleNamespace(
        config_revision=document.config_revision, digest="wrong-digest",
        outcome="applied", capabilities=(),
    )
    asyncio.run(transport_manager.record_config_applied(lease, invalid))
    assert calls == []


def test_companion_echo_requires_current_validated_revision(monkeypatch) -> None:
    calls = []

    class Progress:
        def reconcile(self, **kwargs):
            calls.append(kwargs)

    installation = uuid4()
    binding = SimpleNamespace(
        principal_id="agent", creator_account_id=DEV_ACCOUNT_ID,
        agent_installation_id=str(installation),
    )
    monkeypatch.setattr(transport_manager, "_onboarding_progress", Progress())
    monkeypatch.setattr(transport_manager, "is_current_fence", lambda lease: True)
    lease = SimpleNamespace(
        websocket=SimpleNamespace(authority=SimpleNamespace(
            binding=binding, record_initial_configuration=lambda current: calls.append(current())
        )),
        principal_id="agent", creator_account_id=DEV_ACCOUNT_ID,
        agent_installation_id=installation,
    )
    record = SimpleNamespace(
        required_config_revision="current", applied_config_revision="current",
        last_failure=None,
    )
    monkeypatch.setattr(transport_manager.config_authority.repository, "installation", lambda *args: record)
    observe = getattr(transport_manager, "_observe_companion_progress", None)
    if observe is not None:
        asyncio.run(observe(lease, record, echoed_revision="current"))
    assert calls == [True]
    calls.clear()
    asyncio.run(observe(lease, record, echoed_revision="old"))
    assert calls == []
    calls.clear()
    lease.agent_installation_id = uuid4()
    asyncio.run(observe(lease, record, echoed_revision="current"))
    assert calls == []

