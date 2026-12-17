"""Checked graph rows retain their canonical bytes without a JSON round trip."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from unittest.mock import Mock

import pytest

from app.analytics import graph_row_encoding as encoding

pytestmark = [pytest.mark.ci_tier('integration')]


ACCOUNT = "a1:" + "1" * 64
OTHER_ACCOUNT = "a1:" + "2" * 64
NODE = "g1:" + "3" * 64
OTHER_NODE = "g1:" + "4" * 64
EDGE = "e1:" + "5" * 64


def _row(kind="node", /, **changes):
    row = {
        "creator_account_id": ACCOUNT,
        "occurred_at": "2026-09-20T03:00:00+03:00",
        "properties_json": '{"source_ordinal":7,"direction":"inbound","character_count":9}',
        "node_id": NODE,
        "kind": "message",
    } if kind == "node" else {
        "creator_account_id": ACCOUNT,
        "occurred_at": None,
        "properties_json": '{"scope":"message","interval_seconds":0.0}',
        "edge_id": EDGE,
        "relation": "precedes",
        "source_id": NODE,
        "target_id": OTHER_NODE,
        "sequence": 0,
    }
    return {**row, **changes}


def _expected(kind="node", /, **changes):
    record = {
        "account_ref": ACCOUNT,
        "occurred_at": "2026-09-20T00:00:00Z",
        "properties": {"character_count": 9, "direction": "inbound", "source_ordinal": 7},
        "node_id": NODE,
        "kind": "message",
    } if kind == "node" else {
        "account_ref": ACCOUNT,
        "occurred_at": None,
        "properties": {"interval_seconds": 0.0, "scope": "message"},
        "edge_id": EDGE,
        "relation": "precedes",
        "source_id": NODE,
        "target_id": OTHER_NODE,
        "sequence": 0,
    }
    return {**record, **changes}


def _canonical(record):
    return json.dumps(record, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _encoder(kind):
    return encoding.node_record_bytes if kind == "node" else encoding.edge_record_bytes


@pytest.mark.parametrize("kind", ["node", "edge"])
def test_record_and_legacy_bytes_match_independent_expected_fields(kind):
    row = _row(kind)
    before = dict(row)
    record, data = _encoder(kind)(row, ACCOUNT)
    expected = _expected(kind)
    assert record == expected
    assert data == _canonical(expected)
    legacy = encoding.node_bytes if kind == "node" else encoding.edge_bytes
    assert legacy(row, ACCOUNT) == (expected["kind" if kind == "node" else "relation"], data)
    assert row == before


@pytest.mark.parametrize("kind", ["node", "edge"])
@pytest.mark.parametrize("instant", [None, "2026-09-20T00:00:00Z", "2026-09-20T01:30:00+01:30"])
def test_missing_and_offset_timestamps_have_the_same_canonical_meaning(kind, instant):
    expected = _expected(kind, occurred_at=None if instant is None else "2026-09-20T00:00:00Z")
    record, data = _encoder(kind)(_row(kind, occurred_at=instant), ACCOUNT)
    assert record == expected
    assert data == _canonical(expected)


@pytest.mark.parametrize("kind", ["node", "edge"])
@pytest.mark.parametrize("changes,error", [
    ({"creator_account_id": OTHER_ACCOUNT}, "graph_account_mismatch"),
    ({"creator_account_id": "not-an-account"}, "analytics_ref_invalid"),
    ({"occurred_at": "2026-09-20T00:00:00"}, "graph_timestamp_timezone_required"),
    ({"occurred_at": 123}, "graph_timestamp_invalid"),
    ({"properties_json": "[]"}, "graph_properties_invalid"),
    ({"properties_json": "null"}, "graph_properties_invalid"),
    ({"properties_json": '{"unexpected":1}'}, "graph_property_unknown"),
])
def test_record_encoders_preserve_common_validation(kind, changes, error):
    with pytest.raises(ValueError, match=error):
        _encoder(kind)(_row(kind, **changes), ACCOUNT)


@pytest.mark.parametrize("kind,changes,error", [
    ("node", {"node_id": EDGE}, "graph_id_invalid"),
    ("node", {"kind": "unknown"}, "graph_kind_invalid"),
    ("node", {"properties_json": '{"source_ordinal":true}'}, "graph_property_invalid"),
    ("node", {"properties_json": '{"source_ordinal":[]}'}, "graph_property_invalid"),
    ("edge", {"edge_id": NODE}, "graph_id_invalid"),
    ("edge", {"source_id": EDGE}, "graph_id_invalid"),
    ("edge", {"target_id": EDGE}, "graph_id_invalid"),
    ("edge", {"relation": "unknown"}, "graph_relation_invalid"),
    ("edge", {"sequence": True}, "graph_sequence_invalid"),
    ("edge", {"sequence": -1}, "graph_sequence_invalid"),
    ("edge", {"sequence": 0.5}, "graph_sequence_invalid"),
    ("edge", {"properties_json": '{"interval_seconds":NaN}'}, "graph_property_invalid"),
    ("edge", {"properties_json": '{"interval_seconds":Infinity}'}, "graph_property_invalid"),
])
def test_record_encoders_preserve_kind_specific_validation(kind, changes, error):
    with pytest.raises(ValueError, match=error):
        _encoder(kind)(_row(kind, **changes), ACCOUNT)


















@pytest.mark.parametrize("kind,name,properties", [
    ("node", "participant", {"role": "creator"}),
    ("node", "conversation", {"message_count": 2, "turn_count": 1,
                               "average_sentiment_score": None, "response_coverage": 0.0}),
    ("node", "topic", {"taxonomy_id": "pricing", "label": "Pricing"}),
    ("node", "entity", {"entity_type": "amount", "entity_ref": "x1:" + "6" * 64}),
    ("node", "affect_state", {"label": "neutral", "score": -0.0, "confidence": 1.0}),
    ("node", "engagement_state", {"state": "inquiry", "confidence": None}),
    ("edge", "participates_in", {"role": "counterpart"}),
    ("edge", "contains", {}),
    ("edge", "sent", {}),
    ("edge", "received_by", {}),
    ("edge", "expresses_affect", {}),
    ("edge", "has_engagement_state", {}),
    ("edge", "mentions_topic", {"confidence": 1.0}),
    ("edge", "mentions_entity", {"confidence": None}),
])
def test_all_other_closed_graph_kinds_keep_exact_bytes(kind, name, properties):
    field = "kind" if kind == "node" else "relation"
    expected = _expected(kind, **{field: name, "properties": properties})
    row = _row(kind, **{field: name, "properties_json": json.dumps(properties)})
    record, data = _encoder(kind)(row, ACCOUNT)
    assert record == expected
    assert data == _canonical(expected)


@pytest.mark.parametrize("kind", ["node", "edge"])
def test_record_payload_is_fresh_on_every_read(kind):
    record, before = _encoder(kind)(_row(kind), ACCOUNT)
    record["properties"].clear()
    record["account_ref"] = OTHER_ACCOUNT
    next_record, after = _encoder(kind)(_row(kind), ACCOUNT)
    assert next_record == _expected(kind)
    assert after == before == _canonical(_expected(kind))
