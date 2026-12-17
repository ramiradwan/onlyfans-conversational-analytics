"""Independently verify persisted graph rows without retaining every model."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from typing import Callable

from app.core.lifecycle_receipts import startup_timed

from app.models.analytics import GraphNode, GraphEdge
from app.analytics.graph_row_encoding import node_bytes, edge_bytes


@dataclass(slots=True)
class VerifiedGraph:
    digest: str
    node_counts: Counter
    edge_counts: Counter
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    segment_root: str | None = None


@startup_timed('startup.graph_rows', counter='startup.graph_rows.calls')
def verify_graph_rows(connection, generation_id: str, account_id: str, *,
                      materialize: bool = False,
                      check: Callable[[], None] = lambda: None) -> VerifiedGraph:
    from app.analytics.sqlite_graph_store import _node, _edge

    from app.analytics.graph_digest import segment_root_digest

    digest = hashlib.sha256(b'{"edges":[')
    nodes, edges = [], []
    root_parts = []
    node_counts, edge_counts = Counter(), Counter()
    for table, key, decode, output, counts, kind, storage_kind in (
        ("graph_edges", "edge_id", _edge, edges, edge_counts, "relation", "edge"),
        ("graph_nodes", "node_id", _node, nodes, node_counts, "kind", "node"),
    ):
        check()
        if table == "graph_nodes":
            digest.update(b'],"nodes":[')
        rows = connection.execute(
            f"SELECT * FROM {table} WHERE generation_id=? AND creator_account_id=? ORDER BY {key}",
            (generation_id, account_id),
        )
        root_bucket = None
        root_digest = None
        root_count = 0

        def finish_root_segment() -> None:
            nonlocal root_bucket, root_digest, root_count
            if root_bucket is None:
                return
            root_parts.append((
                storage_kind, root_bucket, root_digest.hexdigest(), root_count
            ))
            root_bucket = None
            root_digest = None
            root_count = 0

        try:
            for index, row in enumerate(rows):
                check()
                if materialize:
                    record = decode(row)
                    record_kind = getattr(record, kind).value
                    encoded = json.dumps(record.model_dump(mode="json"), ensure_ascii=False,
                        sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
                    output.append(record)
                else:
                    encode = edge_bytes if table == "graph_edges" else node_bytes
                    record_kind, encoded = encode(row, account_id)
                counts[record_kind] += 1
                version = hashlib.sha256(encoded).hexdigest()
                bucket = row[key][3:5]
                if root_bucket != bucket:
                    finish_root_segment()
                    root_bucket = bucket
                    root_digest = hashlib.sha256(
                        ("graph-segment.v1:" + storage_kind + ":" + bucket).encode()
                    )
                root_digest.update(
                    row[key].encode() + b":" + version.encode() + b"\n"
                )
                root_count += 1
                if index:
                    digest.update(b",")
                digest.update(encoded)
            finish_root_segment()
        finally:
            rows.close()
    check()
    digest.update(b"]}")
    segment_root = segment_root_digest(root_parts, check=check)
    return VerifiedGraph(
        "sha256:" + digest.hexdigest(), node_counts, edge_counts,
        nodes, edges, segment_root,
    )
