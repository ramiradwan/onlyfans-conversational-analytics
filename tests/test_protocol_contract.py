import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from app.protocol import (
    AGENT_TO_BRAIN_ADAPTER,
    BRAIN_TO_AGENT_ADAPTER,
    BRAIN_TO_BRIDGE_ADAPTER,
    BRIDGE_TO_BRAIN_ADAPTER,
    AgentConfigDocumentResponse,
    AgentConfigGetRequest,
)

pytestmark = [pytest.mark.ci_tier('fast')]


FIXTURE_ROOT = Path(__file__).parents[1] / "shared" / "fixtures" / "protocol" / "v2"

AGENT_TO_BRAIN = {
    "agent.hello",
    "agent.heartbeat",
    "ingest.snapshot",
    "ingest.delta",
    "presence.observed",
    "config.applied",
    "command.result",
}
BRAIN_TO_AGENT = {
    "agent.session",
    "sync.required",
    "ingest.ack",
    "ingest.rejected",
    "protocol.error",
    "config.available",
    "command.execute",
    "command.result.ack",
}
BRIDGE_TO_BRAIN = {"bridge.hello", "state.resync"}
BRAIN_TO_BRIDGE = {
    "bridge.session",
    "bridge.heartbeat",
    "state.snapshot",
    "state.delta",
    "presence.state",
    "agent.state",
    "system.state",
    "companion.state",
}


def parse_valid_fixture(path: Path) -> object:
    operation = path.stem
    document = path.read_text(encoding="utf-8")
    if operation in AGENT_TO_BRAIN:
        return AGENT_TO_BRAIN_ADAPTER.validate_json(document)
    if operation in BRAIN_TO_AGENT:
        return BRAIN_TO_AGENT_ADAPTER.validate_json(document)
    if operation in BRIDGE_TO_BRAIN:
        return BRIDGE_TO_BRAIN_ADAPTER.validate_json(document)
    if operation in BRAIN_TO_BRIDGE:
        return BRAIN_TO_BRIDGE_ADAPTER.validate_json(document)
    if operation == "agent.config.get":
        return AgentConfigGetRequest.model_validate_json(document)
    if operation == "agent.config.document":
        return AgentConfigDocumentResponse.model_validate_json(document)
    raise AssertionError(f"Unmapped operation fixture: {operation}")


VALID_FIXTURES = sorted(path for path in FIXTURE_ROOT.glob("*.json"))


@pytest.mark.parametrize("fixture", VALID_FIXTURES, ids=lambda path: path.stem)
def test_every_operation_has_a_valid_golden_fixture(fixture: Path) -> None:
    assert len(VALID_FIXTURES) == 27
    assert parse_valid_fixture(fixture) is not None


INVALID_ADAPTERS = {
    "empty-consent.agent.config.document": TypeAdapter(AgentConfigDocumentResponse),
    "missing-window.agent.config.document": TypeAdapter(AgentConfigDocumentResponse),
    "missing-resume.agent.session": BRAIN_TO_AGENT_ADAPTER,
    "missing-authorization.agent.config.document": TypeAdapter(AgentConfigDocumentResponse),
    "wrong-enum.agent.state": BRAIN_TO_BRIDGE_ADAPTER,
    "missing-identity.ingest.delta": AGENT_TO_BRAIN_ADAPTER,
    "unknown-extra.bridge.hello": BRIDGE_TO_BRAIN_ADAPTER,
    "wrong-type.state.snapshot": BRAIN_TO_BRIDGE_ADAPTER,
    "malformed-discriminator.unknown-command": BRAIN_TO_AGENT_ADAPTER,
}


@pytest.mark.parametrize("fixture", sorted((FIXTURE_ROOT / "invalid").glob("*.json")), ids=lambda path: path.stem)
def test_every_invalid_fixture_is_rejected(fixture: Path) -> None:
    assert len(INVALID_ADAPTERS) == 9
    with pytest.raises(ValidationError):
        INVALID_ADAPTERS[fixture.stem].validate_json(fixture.read_text(encoding="utf-8"))


def test_protocol_error_is_valid_for_both_recipient_roles() -> None:
    document = (FIXTURE_ROOT / "protocol.error.json").read_text(encoding="utf-8")
    assert BRAIN_TO_AGENT_ADAPTER.validate_json(document) is not None
    assert BRAIN_TO_BRIDGE_ADAPTER.validate_json(document) is not None


@pytest.mark.parametrize(
    "code", ["chunk_conflict", "snapshot_incomplete", "frame_too_large"]
)
def test_snapshot_rejection_codes_are_part_of_v2_contract(code: str) -> None:
    import json

    document = json.loads((FIXTURE_ROOT / "ingest.rejected.json").read_text(encoding="utf-8"))
    document["payload"]["code"] = code
    assert BRAIN_TO_AGENT_ADAPTER.validate_json(json.dumps(document)) is not None


def test_role_specific_unions_reject_wrong_role_messages() -> None:
    bridge_hello = (FIXTURE_ROOT / "bridge.hello.json").read_text(encoding="utf-8")
    with pytest.raises(ValidationError):
        AGENT_TO_BRAIN_ADAPTER.validate_json(bridge_hello)


@pytest.mark.parametrize("fixture", sorted((FIXTURE_ROOT / "catchup").glob("*.json")), ids=lambda path: path.stem)
def test_catchup_and_old_shape_fixtures(fixture):
    from app.protocol.config import (
        CaptureStateReportRequest, CaptureStateReportResponse,
        HistoryCheckBeginRequest, HistoryCheckBeginResponse,
    )
    document = fixture.read_text(encoding="utf-8")
    value = json.loads(document)
    kind = value.get("type", "")
    if kind in AGENT_TO_BRAIN:
        adapter = AGENT_TO_BRAIN_ADAPTER
    elif kind in BRAIN_TO_AGENT:
        adapter = BRAIN_TO_AGENT_ADAPTER
    elif kind in BRIDGE_TO_BRAIN:
        adapter = BRIDGE_TO_BRAIN_ADAPTER
    elif kind in BRAIN_TO_BRIDGE:
        adapter = BRAIN_TO_BRIDGE_ADAPTER
    else:
        model = {"capture.state.report": CaptureStateReportRequest,
                 "history.check.begin": HistoryCheckBeginRequest}.get(value.get("operation"))
        adapter = TypeAdapter(model or (HistoryCheckBeginResponse if "result" in value else CaptureStateReportResponse))
    assert adapter.validate_json(document) is not None


@pytest.mark.parametrize("capability", ["history.catchup.v1", "signing.parameters.v1"])
def test_config_applied_accepts_each_negotiated_capability(capability: str) -> None:
    document = json.loads((FIXTURE_ROOT / "catchup" / "config.applied.json").read_text(encoding="utf-8"))
    document["payload"]["capabilities"] = [
        status for status in document["payload"]["capabilities"]
        if status["capability"] == capability
    ]
    assert AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(document)) is not None


def test_config_applied_rejects_unknown_capability() -> None:
    document = json.loads((FIXTURE_ROOT / "config.applied.json").read_text(encoding="utf-8"))
    document["payload"]["capabilities"][0]["capability"] = "unknown.capability.v1"
    with pytest.raises(ValidationError):
        AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(document))


@pytest.mark.parametrize("location", ["payload", "capability"])
def test_config_applied_rejects_extra_fields(location: str) -> None:
    document = json.loads((FIXTURE_ROOT / "config.applied.json").read_text(encoding="utf-8"))
    target = document["payload"] if location == "payload" else document["payload"]["capabilities"][0]
    target["unexpected"] = True
    with pytest.raises(ValidationError):
        AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(document))
