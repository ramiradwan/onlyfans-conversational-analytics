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


def test_year_zero_is_limited_to_site_times():
    from app.protocol.common import RawChat, RawMessage

    at = "0000-02-29T23:59:59.999Z"
    chat = dict(record_kind="full", chat_id="1", platform_user_id="1", display_name=None, updated_at=at)
    message = json.loads((FIXTURE_ROOT / "ingest.delta.json").read_text(encoding="utf-8"))["payload"]["change"]["message"]
    for model, record, field in ((RawChat, chat, "updated_at"), (RawMessage, message, "sent_at")):
        value = model.model_validate_json(json.dumps(record | {field: at}))
        assert value.model_dump(mode="json")[field] == "0001-01-01T00:00:00Z"
    presence = json.loads((FIXTURE_ROOT / "presence.observed.json").read_text(encoding="utf-8"))
    presence["payload"]["observed_at"] = at
    with pytest.raises(ValidationError):
        AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(presence))


@pytest.mark.parametrize("at", ["0000-no", "0000-02-30T00:00:00.000Z", "0000-01-01T00:00:00",
                                "0000-01-01T24:00:00.000Z", "0000-01-01T00:00:00.000Zx"])
def test_year_zero_requires_a_complete_site_timestamp(at):
    frame = json.loads((FIXTURE_ROOT / "ingest.delta.json").read_text(encoding="utf-8"))
    frame["payload"]["change"]["message"]["sent_at"] = at
    with pytest.raises(ValidationError):
        AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(frame))


def test_delivery_contract_is_required_even_when_resuming_a_current_checkpoint():
    frame = json.loads((FIXTURE_ROOT / "agent.hello.json").read_text(encoding="utf-8"))
    assert frame["payload"].pop("delivery_contract") == "confirmed-baseline-v2"
    with pytest.raises(ValidationError):
        AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(frame))
    for unsupported in ("confirmed-baseline-v1", "unknown"):
        frame["payload"]["delivery_contract"] = unsupported
        with pytest.raises(ValidationError):
            AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(frame))


def test_delivery_gap_is_a_text_free_delta_with_an_inclusive_proof_fence():
    frame = json.loads((FIXTURE_ROOT / "ingest.delta.json").read_text(encoding="utf-8"))
    gap = dict(type="delivery.gap", reason="expired", discard_coverage_through_seq=5)
    payload = dict(frame["payload"], source_seq=5, change=gap)
    for reason in ("expired", "too_large"):
        candidate = dict(payload, change=dict(gap, reason=reason))
        accepted = AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(dict(frame, payload=candidate)))
        assert accepted.payload.change.reason == reason
        assert AGENT_TO_BRAIN_ADAPTER.validate_json(accepted.model_dump_json()) == accepted
    for invalid in (
        dict(check_id=None), dict(check_id=frame["message_id"]),
        dict(change=dict(gap, text="unexpected")), dict(change=dict(gap, reason="unavailable")),
        *(dict(change=dict(gap, discard_coverage_through_seq=n)) for n in (4, 2**53, True, 6.5)),
    ):
        with pytest.raises(ValidationError):
            AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(dict(frame, payload=dict(payload, **invalid))))
    chunk = json.loads((FIXTURE_ROOT / "ingest.snapshot.json").read_text(encoding="utf-8"))
    fields = ("connection_id", "fencing_token", "creator_account_id", "agent_installation_id",
              "agent_stream_id", "snapshot_id")
    chunk["payload"] = {field: chunk["payload"][field] for field in fields}
    chunk["payload"].update(frame_kind="chunk", chunk_index=0, entity_kind="message", records=[gap])
    with pytest.raises(ValidationError):
        AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(chunk))


def test_repair_metadata_is_explicit_and_never_admits_snapshot_coverage():
    frame = json.loads((FIXTURE_ROOT / "ingest.snapshot.json").read_text(encoding="utf-8"))
    begin = frame["payload"]
    begin["record_counts"]["coverage_evidence"] = 0
    begin.update(through_seq=100, discard_coverage_through_seq=101,
                 replaces_snapshot_id="40000000-0000-4000-8000-000000000002")
    assert AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(frame)).payload.discard_coverage_through_seq == 101
    for invalid in (
        dict(discard_coverage_through_seq=99), dict(discard_coverage_through_seq=None),
        dict(replaces_snapshot_id=None), dict(replaces_snapshot_id=begin["snapshot_id"]),
        dict(record_counts=dict(begin["record_counts"], coverage_evidence=1)),
    ):
        with pytest.raises(ValidationError):
            AGENT_TO_BRAIN_ADAPTER.validate_json(json.dumps(dict(frame, payload=dict(begin, **invalid))))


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


def test_new_agent_progress_fields_are_bounded_and_legacy_frames_stay_unchanged():
    from app.protocol.common import CheckInventoryClosed, CoverageConversationHeadReconciled
    from app.protocol.config import HistoryCheckBeginRequest, HistoryCheckGranted

    root = FIXTURE_ROOT / "catchup"
    begin = json.loads((root / "history.check.begin.json").read_text(encoding="utf-8"))
    grant = json.loads((root / "history.check.granted.json").read_text(encoding="utf-8"))
    assert "owed_chats" not in HistoryCheckGranted.model_validate_json(json.dumps(grant)).model_dump()
    begin.update(include_owed_chats=True, coverage_generation_id=grant["check_id"])
    assert HistoryCheckBeginRequest.model_validate_json(json.dumps(begin)).include_owed_chats
    owed = [{"conversation_id": str(i), "platform_user_id": None} for i in range(101)]
    HistoryCheckGranted.model_validate_json(json.dumps(dict(grant, owed_chats=owed[:100])))
    with pytest.raises(ValidationError):
        HistoryCheckGranted.model_validate_json(json.dumps(dict(grant, owed_chats=owed)))
    head = dict(type="conversation.head_reconciled", generation_id=grant["check_id"], conversation_id="c",
                reconciled_through=None)
    for fields in ({}, {"unread_reason": "gone"}, {"unread_reason": "refused"}):
        document = {**head, **fields}
        assert CoverageConversationHeadReconciled.model_validate_json(json.dumps(document)).model_dump(mode="json") == document
    for fields in ({"unread_reason": None}, {"unread_reason": "other"},
                   {"reconciled_through": grant["granted_at"], "unread_reason": "refused"}):
        with pytest.raises(ValidationError):
            CoverageConversationHeadReconciled.model_validate_json(json.dumps({**head, **fields}))
    inventory = dict(type="check.inventory_closed", generation_id=grant["check_id"], strategy="timestamp",
                     scanned=0, changed=0, movers=0)
    assert "omitted_chat_count" not in CheckInventoryClosed.model_validate_json(json.dumps(inventory)).model_dump()
    for invalid in (False, None, -1, 0.1, "0"):
        with pytest.raises(ValidationError):
            CheckInventoryClosed.model_validate_json(json.dumps(dict(inventory, omitted_chat_count=invalid)))
    for fields in ({"omitted_deferred_count": 1}, {"omitted_chat_count": 0, "omitted_deferred_count": 1},
                   {"omitted_chat_count": 1, "omitted_deferred_count": -1}):
        with pytest.raises(ValidationError):
            CheckInventoryClosed.model_validate_json(json.dumps({**inventory, **fields}))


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
