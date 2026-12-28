"""Identity, privacy and precise times in exported graph models."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.analytics.graph_identity import graph_id
from app.analytics.graph_privacy import graph_content_digest
from app.analytics.opaque_refs import account_ref, validated_account_ref
from app.models.analytics import GraphNode, GraphNodeKind

pytestmark = [pytest.mark.ci_tier('integration')]

NOW = datetime.now(timezone.utc)


def nid(label):
    return graph_id(validated_account_ref(account_ref("account-a")), "message", label)


def node(label, *, occurred_at):
    return GraphNode(
        node_id=nid(label), partition_key=account_ref("account-a"), kind=GraphNodeKind.MESSAGE,
        occurred_at=occurred_at, properties={"character_count": len(label)},
    )


@pytest.mark.parametrize(
    ("properties", "code"),
    [
        ({"unknown": 1}, "graph_property_unknown"),
        ({"character_count": {"nested": 1}}, "graph_property_invalid"),
        ({"character_count": [1]}, "graph_property_invalid"),
        ({"character_count": float("nan")}, "graph_property_invalid"),
    ],
)
def test_graph_models_reject_properties_with_fixed_non_disclosing_codes(
    properties: dict[str, object], code: str
) -> None:
    marker = "SYNTHETIC-REJECTED-GRAPH-ID-991"
    with pytest.raises(ValidationError) as captured:
        GraphNode(
            node_id=graph_id(validated_account_ref(account_ref("account-a")), "message", marker),
            partition_key=account_ref("account-a"),
            kind=GraphNodeKind.MESSAGE,
            occurred_at=NOW,
            properties=properties,
        )
    assert code in str(captured.value)
    assert marker not in str(captured.value)


def test_offset_equivalent_timestamps_normalize_to_identical_graph_content() -> None:
    offset = timezone(timedelta(hours=5, minutes=30))
    utc_node = node("offset-equivalent", occurred_at=NOW)
    offset_node = node(
        "offset-equivalent",
        occurred_at=NOW.astimezone(offset),
    )
    assert offset_node == utc_node
    assert offset_node.occurred_at is not None
    assert offset_node.occurred_at.tzinfo is timezone.utc
    assert graph_content_digest([offset_node], []) == graph_content_digest(
        [utc_node], []
    )


def test_graph_models_require_opaque_ids_and_aware_timestamps() -> None:
    marker = "SYNTHETIC-RAW-GRAPH-ID-992"
    with pytest.raises(ValidationError) as raw_error:
        GraphNode(
            node_id=marker,
            partition_key=account_ref("account-a"),
            kind=GraphNodeKind.MESSAGE,
            occurred_at=NOW,
            properties={"character_count": 1},
        )
    assert "graph_id_invalid" in str(raw_error.value)
    assert marker not in str(raw_error.value)

    with pytest.raises(ValidationError, match="graph_time_timezone_required"):
        GraphNode(
            node_id=nid("naive"),
            partition_key=account_ref("account-a"),
            kind=GraphNodeKind.MESSAGE,
            occurred_at=NOW.replace(tzinfo=None),
            properties={"character_count": 1},
        )
