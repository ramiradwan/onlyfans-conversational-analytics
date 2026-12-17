"""Deterministic logical graph digests."""

import hashlib
from itertools import groupby
import json


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


GRAPH_SEGMENT_ROOT_PIPELINE_REVISION = "graph.segment-root.v1"
_GRAPH_SEGMENT_ROOT_DOMAIN = b"analytics-graph.segment-root.v1\0"


def _segment_fields(item):
    if isinstance(item, tuple):
        if len(item) != 4:
            raise ValueError("graph_segment_root_item_invalid")
        return item
    count = getattr(item, "count", None)
    if count is None:
        keys = getattr(item, "keys", None)
        if keys is None:
            raise ValueError("graph_segment_root_count_missing")
        count = len(keys)
    return item.kind, item.bucket, item.digest, int(count)


def segment_root_digest(segments, *, check=lambda: None) -> str:
    """Compose a graph identity from exact deterministic segment identities."""

    values = sorted(
        (_segment_fields(item) for item in segments),
        key=lambda item: (item[0] != "edge", item[1]),
    )
    seen = set()
    digest = hashlib.sha256(_GRAPH_SEGMENT_ROOT_DOMAIN)
    for kind, bucket, content_digest, count in values:
        check()
        if kind not in ("node", "edge") or len(bucket) != 2 or count < 0:
            raise ValueError("graph_segment_root_item_invalid")
        key = (kind, bucket)
        if key in seen:
            raise ValueError("graph_segment_root_duplicate")
        seen.add(key)
        digest.update(b"\0")
        digest.update(kind.encode("ascii"))
        digest.update(b":")
        digest.update(bucket.encode("ascii"))
        digest.update(b":")
        digest.update(str(count).encode("ascii"))
        digest.update(b":")
        digest.update(content_digest.encode("ascii"))
    check()
    return "sha256:" + digest.hexdigest()


def _segment_digest(kind: str, bucket: str, records, keys, check) -> str:
    digest = hashlib.sha256(("graph-segment.v1:" + kind + ":" + bucket).encode())
    for key in keys:
        check()
        version = hashlib.sha256(records[key].encode("utf-8")).hexdigest()
        digest.update(key.encode() + b":" + version.encode() + b"\n")
    return digest.hexdigest()


def materialized_segment_root(nodes, edges, *, check=lambda: None) -> str:
    from app.analytics.graph_privacy import safe_graph_edge, safe_graph_node

    values = {"node": {}, "edge": {}}
    for kind, records, validator, key_name in (
        ("node", nodes, safe_graph_node, "node_id"),
        ("edge", edges, safe_graph_edge, "edge_id"),
    ):
        for item in records:
            check()
            item = validator(item)
            key = getattr(item, key_name)
            data = _json(item.model_dump(mode="json"))
            previous = values[kind].get(key)
            if previous is not None and previous != data:
                raise ValueError("graph_record_identity_collision")
            values[kind][key] = data
    parts = []
    for kind in ("node", "edge"):
        records = values[kind]
        for bucket, grouped in groupby(sorted(records), key=lambda key: key[3:5]):
            keys = list(grouped)
            parts.append((kind, bucket, _segment_digest(kind, bucket, records, keys, check), len(keys)))
    return segment_root_digest(parts, check=check)


def projection_graph_digest(pipeline_revision: str, graph, edges=None, *, check=lambda: None) -> str:
    """Apply the graph digest format bound to the pipeline revision."""

    if GRAPH_SEGMENT_ROOT_PIPELINE_REVISION in pipeline_revision:
        segments = getattr(graph, "segments", None)
        if segments is not None:
            return segment_root_digest(segments, check=check)
        return materialized_segment_root(graph, edges or (), check=check)
    from app.analytics.graph_privacy import graph_content_digest
    return graph_content_digest(graph, edges or (), check=check)
