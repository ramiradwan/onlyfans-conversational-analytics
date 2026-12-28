"""Validate the complete graph before encoding the export."""

from __future__ import annotations

import hashlib
import json
from typing import Callable

from app.models.analytics import (
    GraphEdge,
    GraphNode,
)


def safe_graph_node(node: GraphNode) -> GraphNode:
    """Revalidate a node so model-copy callers cannot bypass the closed schema."""

    return GraphNode.model_validate(node.model_dump())


def safe_graph_edge(edge: GraphEdge) -> GraphEdge:
    """Revalidate an edge so model-copy callers cannot bypass the closed schema."""

    return GraphEdge.model_validate(edge.model_dump())


def graph_content_digest(
    nodes: list[GraphNode],
    edges: list[GraphEdge],
    *,
    check: Callable[[], None] | None = None,
) -> str:
    """Digest the exact validated property graph independently of row metadata."""

    digest = hashlib.sha256(b'{"edges":[')
    for name, records, key in (
        ("edges", edges, lambda item: item.edge_id),
        ("nodes", nodes, lambda item: item.node_id),
    ):
        if name == "nodes":
            digest.update(b'],"nodes":[')
        if check is not None:
            check()
        for index, item in enumerate(sorted(records, key=key)):
            if check is not None:
                check()
            if index:
                digest.update(b',')
            item = safe_graph_edge(item) if name == "edges" else safe_graph_node(item)
            digest.update(json.dumps(item.model_dump(mode="json"), ensure_ascii=False,
                                     sort_keys=True, separators=(",", ":")).encode("utf-8"))
    digest.update(b']}')
    if check is not None:
        check()
    return "sha256:" + digest.hexdigest()
