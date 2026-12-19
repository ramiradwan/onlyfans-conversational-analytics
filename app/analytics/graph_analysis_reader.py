"""Reconstruct selected graph records from indexed analysis facts."""

from functools import lru_cache
from heapq import heappop, heappush
from itertools import chain
import json

from app.analytics.graph_analysis_facts import (
    EDGE, NODE, TOPIC, binary, decode_fact, decode_message_row, descriptor_values,
    expanded_message, header_records, message_identity, opaque, prefix,
)
from app.analytics.graph_constructors import (
    conversation_timeline, counterpart_node, creator_node, message_precedes, stable_node_id,
)
from app.analytics.graph_logical_records import _FACT_PREFIX
from app.analytics.graph_store import GraphReferentialIntegrityError
from app.models.analytics import ConversationMetrics, GraphNode, GraphNodeKind


_HEADER_ROWS = """SELECT s.* FROM selected_analysis_metrics s
    WHERE s.generation_id=? AND s.creator_account_id=?"""
_MESSAGE_ROWS = """SELECT m.* FROM selected_analysis_messages m
    WHERE m.generation_id=? AND m.creator_account_id=?"""
_ROUTED_MESSAGES = """SELECT m.* FROM {routing_table} r
    JOIN selected_analysis_messages m ON m.row_id=r.fact_id
    WHERE r.{predicate} AND m.generation_id=? AND m.creator_account_id=?"""
_ORDER = ("sent_at", "stream_epoch", "source_seq", "message_id")


def require_cached_selection(db, generation, account, expected_digest, check):
    from app.analytics.graph_analysis_versions import selection_digest
    try:
        actual = selection_digest(db, generation, account, check)
    except ValueError as error:
        raise GraphReferentialIntegrityError("analysis_publication_invalid") from error
    if actual != expected_digest:
        raise GraphReferentialIntegrityError("analysis_selection_digest_invalid")


def selected_pricing(db, generation, account, topic, references):
    keys = {binary(reference): reference for reference in references}
    placeholders = ",".join("?" for _ in keys)
    rows = db.execute(f"""SELECT m.message_ref,
        EXISTS(SELECT 1 FROM analysis_mentions a JOIN analysis_concepts c USING(concept_id)
            WHERE c.creator_account_id=? AND c.kind=0 AND c.reference=? AND c.taxonomy_or_type='pricing'
                AND a.fact_id=m.row_id AND a.kind=0) AS pricing
        FROM selected_analysis_messages m WHERE m.generation_id=? AND m.creator_account_id=?
            AND m.message_ref IN ({placeholders})""", (account, binary(topic), generation, account, *keys))
    result = {}
    for key, pricing in rows:
        reference = keys[key]
        if reference in result:
            raise GraphReferentialIntegrityError("analysis_message_order_invalid")
        result[reference] = "positive" if pricing else "negative"
    return result


def _record_key(record):
    return record.node_id if hasattr(record, "node_id") else record.edge_id


def _top_records(iterable, count, key):
    heap, selected = [], {}
    for item in iterable:
        identity = key(item)
        if identity in selected:
            if selected[identity] != item:
                raise GraphReferentialIntegrityError("analysis_graph_identity_collision")
            continue
        rank = -int(identity[3:], 16)
        if len(heap) == count:
            if rank <= heap[0][0]:
                continue
            del selected[heappop(heap)[1]]
        heappush(heap, (rank, identity))
        selected[identity] = item
    return selected.values()


class AnalysisGraphRecords:
    def __init__(self, connection, generation, account, limit):
        self.db = connection
        self.generation = generation
        self.account = account
        self.binding = (generation, account)
        owner = connection.execute("""SELECT g.pipeline_revision FROM analysis_publications p
                JOIN projection_generations g USING(generation_id,creator_account_id)
                WHERE p.generation_id=? AND p.creator_account_id=? AND p.published=1""", self.binding).fetchone()
        if not owner:
            raise GraphReferentialIntegrityError("analysis_publication_invalid")
        self.legacy = "graph.relationship.v2" not in owner[0]
        self.limit = limit
        self.check = limit.check if limit else lambda: None
        self.creator = creator_node(account)
        self.metrics = lru_cache(maxsize=32)(self._metrics)
        self.window = lru_cache(maxsize=256)(self._window)
        self.descriptors = None

    def _document(self, path):
        row = self.db.execute(
            """SELECT json_extract(document_json,?) FROM analytics_projections
               WHERE generation_id=? AND creator_account_id=?""", (path, *self.binding),
        ).fetchone()
        if row is None or row[0] is None:
            raise GraphReferentialIntegrityError("analysis_projection_document_absent")
        return row[0]

    def _metrics(self, reference):
        row = next(self._headers(" AND s.conversation_ref=?", (reference,)), None)
        if not row:
            raise GraphReferentialIntegrityError("analysis_header_absent")
        metric = ConversationMetrics.model_validate_json(row["metrics"])
        if (metric.account_ref != self.account or binary(metric.conversation_ref) != reference
                or binary(metric.participant_ref) != row["participant_ref"]):
            raise GraphReferentialIntegrityError("analysis_header_binding_invalid")
        return metric

    def _checked_rows(self, sql, parameters):
        for row in self.db.execute(sql, parameters):
            if row["creator_account_id"] != self.account:
                raise GraphReferentialIntegrityError("analysis_account_mismatch")
            yield row

    def _headers(self, predicate="", parameters=(), order=""):
        return self._checked_rows(_HEADER_ROWS + predicate + order, (*self.binding, *parameters))

    def _messages(self, predicate="", parameters=(), order=""):
        return self._checked_rows(_MESSAGE_ROWS + predicate + order, (*self.binding, *parameters))

    def _neighbor(self, row, offset):
        order = "DESC" if offset < 0 else "ASC"
        op = "<" if offset < 0 else ">"
        return next(self._messages(
            f" AND m.conversation_ref=? AND ({','.join(_ORDER)}){op}(?,?,?,?)",
            (row["conversation_ref"], *(row[k] for k in _ORDER)),
            " ORDER BY " + ",".join(k + " " + order for k in _ORDER) + " LIMIT 1"), None)

    def _legacy_position(self, row):
        if "position" in row.keys():
            return row["position"], row["ordinal"]
        n, skipped = self.db.execute("""SELECT count(*),coalesce(sum(skipped),0)
            FROM selected_analysis_messages WHERE generation_id=? AND creator_account_id=?
            AND conversation_ref=? AND (sent_at,stream_epoch,source_seq,message_id)<(?,?,?,?)""",
            (*self.binding, row["conversation_ref"], *(row[k] for k in _ORDER))).fetchone()
        return n, n + skipped + row["skipped"]

    def _expand(self, row, previous):
        from app.analytics.graph_analysis_versions import read_mentions
        self.check()
        if self.descriptors is None:
            self.descriptors = descriptor_values(json.loads(self._document("$.analyzers")))
        metrics = self.metrics(row["conversation_ref"])
        position, ordinal = self._legacy_position(row) if self.legacy else (0, None)
        mentions = read_mentions(self.db, row["row_id"], self.account)
        item = decode_fact(metrics, self.descriptors, decode_message_row(row, ordinal), mentions, position)
        previous_id = message_identity(self.account, decode_message_row(previous, 0)) if previous is not None else None
        return expanded_message(self.account, metrics, item, previous_id)

    def _route(self, identity, family):
        for row in self._checked_rows(
            _ROUTED_MESSAGES.format(routing_table="analysis_lookup", predicate="family=? AND r.prefix=?"),
            (family, prefix(identity), *self.binding),
        ):
            nodes, edges = self._expand(row, None)
            for record in nodes[:3] if family == NODE else edges:
                if _record_key(record) == identity:
                    yield record, row

    def _concept_rows(self, identity):
        for row in self.db.execute(
            """SELECT c.* FROM analysis_concepts c WHERE c.creator_account_id=? AND c.node_prefix=?
               AND EXISTS(SELECT 1 FROM analysis_mentions a JOIN selected_analysis_messages m
                 ON m.row_id=a.fact_id WHERE a.concept_id=c.concept_id AND m.generation_id=?
                 AND m.creator_account_id=?)""", (self.account, prefix(identity), *self.binding)):
            kind = GraphNodeKind.TOPIC if row["kind"] == TOPIC else GraphNodeKind.ENTITY
            reference = opaque("t1" if kind == GraphNodeKind.TOPIC else "x1", row["reference"])
            if stable_node_id(self.account, kind, reference) == identity:
                yield row

    def _concept_node(self, row):
        if row["kind"] == TOPIC:
            kind = GraphNodeKind.TOPIC
            reference = opaque("t1", row["reference"])
            properties = {"taxonomy_id": row["taxonomy_or_type"], "label": row["label"]}
        else:
            kind = GraphNodeKind.ENTITY
            reference = opaque("x1", row["reference"])
            properties = {"entity_type": row["taxonomy_or_type"], "entity_ref": reference}
        return GraphNode(node_id=stable_node_id(self.account, kind, reference),
                         account_ref=self.account, kind=kind, properties=properties)

    def _find_node(self, identity):
        if not isinstance(identity, str) or len(identity) != 67 or not identity.startswith("g1:"):
            return None, None
        try:
            identity_prefix = prefix(identity)
        except ValueError:
            return None, None
        if identity == self.creator.node_id:
            return self.creator, None
        for column, index in (("conversation_prefix", 2), ("participant_prefix", 1)):
            for row in self._headers(
                f" AND s.{column}=?", (identity_prefix,),
            ):
                self.check()
                nodes, _ = header_records(self.metrics(row["conversation_ref"]))
                if nodes[index].node_id == identity:
                    return nodes[index], row
        for row in self._concept_rows(identity):
            return self._concept_node(row), row
        return next(self._route(identity, NODE), (None, None))

    def _timeline(self, row):
        result = [self.metrics(row["conversation_ref"])]
        for comparison, direction in (("<", "DESC"), (">", "ASC")):
            neighbor = next(self._headers(
                f" AND s.participant_ref=? AND (s.started_at,s.conversation_ref){comparison}(?,?)",
                (row["participant_ref"], row["started_at"], row["conversation_ref"]),
                f" ORDER BY s.started_at {direction},s.conversation_ref {direction} LIMIT 1",
            ), None)
            if neighbor is not None:
                result.append(self.metrics(neighbor["conversation_ref"]))
        return result

    def _message_incident(self, row, node):
        before = self._neighbor(row, -1) if node.kind == GraphNodeKind.MESSAGE else None
        nodes, edges = self._expand(row, before)
        endpoints = {value.node_id: value for value in nodes}
        headers, _ = header_records(self.metrics(row["conversation_ref"]))
        endpoints.update((header.node_id, header) for header in headers)
        if before is not None:
            previous, _ = self._expand(before, None)
            endpoints[previous[0].node_id] = previous[0]
        after = self._neighbor(row, 1) if node.kind == GraphNodeKind.MESSAGE else None
        if after is not None:
            following, _ = self._expand(after, None)
            edges.append(message_precedes(
                self.account, (node.node_id, node.occurred_at),
                (following[0].node_id, following[0].occurred_at), self._legacy_position(row)[0] if self.legacy else None,
            ))
            endpoints[following[0].node_id] = following[0]
        return edges, endpoints

    def _conversation_incident(self, header):
        nodes, participation = header_records(self.metrics(header["conversation_ref"]))
        endpoints = {item.node_id: item for item in nodes}
        for edge in participation:
            yield edge, endpoints
        for row in self._messages(" AND m.conversation_ref=?", (header["conversation_ref"],)):
            records, edges = self._expand(row, None)
            yield edges[0], endpoints | {records[0].node_id: records[0]}

    def _incident(self, node, route, direction):
        kind = node.kind
        if kind in (GraphNodeKind.MESSAGE, GraphNodeKind.AFFECT_STATE, GraphNodeKind.ENGAGEMENT_STATE):
            edges, endpoints = self._message_incident(route, node)
            yield from ((edge, endpoints) for edge in edges)
        elif kind == GraphNodeKind.CONVERSATION:
            if direction != "incoming":
                yield from self._conversation_incident(route)
            else:
                headers, participation = header_records(self.metrics(route["conversation_ref"]))
                yield from ((edge, {item.node_id: item for item in headers}) for edge in participation)
            metrics = self._timeline(route)
            endpoints = {item.node_id: item for metric in metrics for item in header_records(metric)[0]}
            yield from ((edge, endpoints) for edge in conversation_timeline(
                self.account, opaque("p1", route["participant_ref"]), metrics,
            ))
        elif kind == GraphNodeKind.PARTICIPANT:
            predicate, parameters = ("", ()) if route is None else (" AND s.participant_ref=?", (route["participant_ref"],))
            for header in self._headers(predicate, parameters):
                self.check()
                metrics = self.metrics(header["conversation_ref"])
                headers, participation = header_records(metrics)
                endpoints = {item.node_id: item for item in headers}
                if direction != "incoming":
                    yield participation[0 if route is None else 1], endpoints
                condition = " AND m.conversation_ref=?"
                arguments = (header["conversation_ref"],)
                if direction != "both":
                    condition += " AND m.direction=?"
                    arguments += (int((direction == "outgoing") == (route is None)),)
                for row in self._messages(condition, arguments):
                    records, edges = self._expand(row, None)
                    sender = edges[1].source_id == node.node_id
                    yield edges[1 if sender else 2], endpoints | {records[0].node_id: records[0]}
        elif direction != "outgoing":
            for row in self._checked_rows(
                _ROUTED_MESSAGES.format(routing_table="analysis_mentions", predicate="concept_id=?"),
                (route["concept_id"], *self.binding),
            ):
                records, edges = self._expand(row, None)
                endpoints = {records[0].node_id: records[0], node.node_id: node}
                yield from ((edge, endpoints) for edge in edges[5:] if edge.target_id == node.node_id)

    def _window(self, occurred_at):
        bounds = self.limit.bounds
        if occurred_at is None:
            return bounds.include_timeless
        if self.limit.julian_time:
            return self.db.execute(
                "SELECT julianday(?) BETWEEN julianday(?) AND julianday(?)",
                (occurred_at.isoformat(), bounds.start_time.isoformat(), bounds.end_time.isoformat()),
            ).fetchone()[0] == 1
        return bounds.start_time <= occurred_at <= bounds.end_time

    def _scoped_node(self, node):
        return node.kind in self.limit.bounds.node_kinds and self.window(node.occurred_at)

    def _incident_records(self, roots, direction, induced):
        for root in roots:
            self.check()
            node, route = self._find_node(root)
            if node is None:
                continue
            for edge, endpoints in self._incident(node, route, direction):
                self.check()
                outgoing, incoming = edge.source_id == root, edge.target_id == root
                if not ((direction != "incoming" and outgoing) or (direction != "outgoing" and incoming)):
                    continue
                other = edge.target_id if outgoing else edge.source_id
                if induced and other not in roots:
                    continue
                source, target = endpoints[edge.source_id], endpoints[edge.target_id]
                if self.limit is not None and (
                    edge.edge_id in self.limit.seen_edges or edge.relation.value not in self.limit.relations
                    or (self.limit.seen_nodes is not None and other in self.limit.seen_nodes)
                    or not self.window(edge.occurred_at) or not self._scoped_node(source) or not self._scoped_node(target)
                ):
                    continue
                yield edge, source, target

    def _full_records(self, *, family):
        if family == NODE:
            yield self.creator
        for header in self._headers():
            self.check()
            nodes, edges = header_records(self.metrics(header["conversation_ref"]))
            yield from nodes[1:] if family == NODE else edges
        if family == EDGE:
            for header in self._headers():
                metrics = self._timeline(header)
                current = opaque("c1", header["conversation_ref"])
                current_node = stable_node_id(self.account, GraphNodeKind.CONVERSATION, current)
                yield from (edge for edge in conversation_timeline(
                    self.account, opaque("p1", header["participant_ref"]), metrics,
                ) if edge.target_id == current_node)
        previous, cref = None, None
        for stored in self._messages(order=" ORDER BY m.conversation_ref," + ",".join(_ORDER)):
            row = stored
            if self.legacy:
                if cref != row["conversation_ref"]:
                    position, ordinal = 0, -1
                ordinal += 1 + row["skipped"]
                row = dict(row, position=position, ordinal=ordinal)
                position += 1
            nodes, edges = self._expand(row, previous if cref == row["conversation_ref"] and family == EDGE else None)
            yield from nodes if family == NODE else edges
            previous, cref = row, row["conversation_ref"]

    def _edge_point(self, identity):
        if not isinstance(identity, str) or len(identity) != 67 or not identity.startswith("e1:"):
            return None
        try:
            route = next(self._route(identity, EDGE), None)
        except ValueError:
            # Only a malformed public ID can be ignored without reading a route.
            if any(character not in "0123456789abcdef" for character in identity[3:]):
                return None
            raise
        if route is not None:
            return route[0]
        for ref, in self.db.execute("""SELECT target FROM selected_analysis_relationships
                WHERE generation_id=? AND creator_account_id=? AND kind=0 AND prefix=?""",
                (*self.binding, prefix(identity))):
            for row in self._messages(" AND m.message_ref=?", (ref,)):
                self.check()
                previous = self._neighbor(row, -1)
                if previous is None:
                    raise GraphReferentialIntegrityError("analysis_predecessor_absent")
                edge = message_precedes(self.account, message_identity(self.account, decode_message_row(previous, 0)),
                    message_identity(self.account, decode_message_row(row, 0)), self._legacy_position(row)[0] - 1 if self.legacy else None)
                if edge.edge_id == identity:
                    return edge
        for header in self._headers():
            self.check()
            _, participation = header_records(self.metrics(header["conversation_ref"]))
            timelines = conversation_timeline(self.account, opaque("p1", header["participant_ref"]), self._timeline(header))
            for edge in chain(participation, timelines):
                if edge.edge_id == identity:
                    return edge
        return None

    def read_prefix(self, roots, direction, *, node_ids, edge_ids, induced_nodes):
        from app.analytics.sqlite_graph_store import _json, _trusted_edge_parameters, _trusted_node_parameters

        if roots is not None or induced_nodes is not None:
            selected = self._incident_records(roots if roots is not None else induced_nodes, direction,
                                              induced_nodes is not None)
            if self.limit is not None:
                selected = _top_records(selected, self.limit.count, lambda row: row[0].edge_id)
            nodes, edges = {}, {}
            for edge, source, target in selected:
                edges[edge.edge_id] = edge
                if induced_nodes is None:
                    nodes[source.node_id] = source
                    nodes[target.node_id] = target
        else:
            selected_nodes = (self._full_records(family=NODE) if node_ids is None
                              else (self._find_node(key)[0] for key in node_ids))
            if self.limit is not None:
                selected_nodes = _top_records(
                    (node for node in selected_nodes if self._scoped_node(node)), self.limit.count, _record_key,
                )
            nodes = {node.node_id: node for node in selected_nodes if node is not None}
            selected_edges = (self._full_records(family=EDGE) if edge_ids is None
                              else (self._edge_point(key) for key in edge_ids))
            edges = {edge.edge_id: edge for edge in selected_edges if edge is not None}
        return _FACT_PREFIX, (
            _json([_trusted_node_parameters(self.generation, item) for item in nodes.values()]),
            _json([_trusted_edge_parameters(self.generation, item) for item in edges.values()]),
        )
