"""Recompute generation identity from selected analysis facts."""

from collections import Counter
from datetime import timedelta
from hashlib import sha256
from itertools import groupby
from fractions import Fraction

from app.analytics import graph_analysis_versions as versions
from app.analytics import graph_analysis_delta as delta
from app.analytics import graph_analysis_order as ordering
from app.analytics.graph_analysis_facts import (
    BLOCK_BYTES, BLOCK_MESSAGES, EDGE, NODE, GraphHashes, HashBudgetExceeded, binary, block_hasher, checked_mentions, decode_fact,
    checked_mention_rows, decode_message_row, descriptor_values, expanded_message, fact_payload, fact_values, header_records, instant,
    prefix, selected_block_payload, selection_hasher, timestamp,
)
from app.analytics.graph_digest import _json
from app.analytics.graph_constructors import conversation_timeline, creator_node, participant_timelines
from app.analytics.graph_store import GraphReferentialIntegrityError
from app.analytics.metrics import (
    ConversationMetricInput, build_conversation_metrics_from_bound_values, build_creator_metrics_from_bound_values,
)
from app.analytics.projection_encoding import projection_digest_from_components
from app.analytics.graph_digest import GRAPH_SEGMENT_ROOT_PIPELINE_REVISION, segment_root_digest
from app.models.analytics import GraphNodeKind, GraphRelation
from app.persistence.database import BUILT_IN_GRAPH_RETIREMENT_VERSION


_SELECTED = """SELECT s.*,b.block_id AS present,b.creator_account_id AS block_account,
       b.conversation_ref AS block_conversation,b.digest,b.schema_version,b.message_count,
       b.mention_count,b.fact_bytes,b.first_sent_at,b.last_sent_at
    FROM generation_analysis_blocks AS s LEFT JOIN analysis_blocks AS b USING(block_id)
    WHERE s.generation_id=? ORDER BY s.conversation_ordinal,s.block_ordinal"""
_MAX_HASH_RECORDS = 2_097_152


def _require(condition, detail):
    if not condition:
        raise ValueError(detail)


def _required_lookup_routes(slot, nodes, edges):
    for selector, node in enumerate(nodes):
        if node.kind in (GraphNodeKind.MESSAGE, GraphNodeKind.AFFECT_STATE, GraphNodeKind.ENGAGEMENT_STATE):
            yield slot, NODE, selector, prefix(node.node_id)

    first_selectors = {}
    for selector, edge in enumerate(edges):
        # A boundary edge depends on the selected predecessor.
        if slot or edge.relation != GraphRelation.PRECEDES:
            first_selectors.setdefault(edge.edge_id, selector)
    for edge_id, selector in first_selectors.items():
        yield slot, EDGE, selector, prefix(edge_id)


def _verify_block(db, selected, metrics, projection, descriptors, header_nodes, previous, graph, check, decode):
    block_id = selected["block_id"]
    _require(selected["present"] == block_id and selected["schema_version"] == 1
             and selected["block_account"] == selected["creator_account_id"] == metrics.account_ref
             and selected["block_conversation"] == selected["conversation_ref"] == binary(metrics.conversation_ref)
             and selected["participant_ref"] == binary(metrics.participant_ref)
             and selected["conversation_prefix"] == prefix(header_nodes[2].node_id)
             and selected["participant_prefix"] == prefix(header_nodes[1].node_id)
             and selected["started_at"] == timestamp(metrics.started_at), "analysis_block_selection_invalid")
    cutoff = instant(selected["retention_cutoff"])
    digest = block_hasher(metrics, projection.pipeline_config_digest)
    mentions_by_slot = dict(checked_mentions(db, block_id, metrics.account_ref))
    endpoints = {node.node_id for node in header_nodes}
    size = mention_count = 0
    routes = []
    messages = []
    for slot, stored in enumerate(db.execute(
        "SELECT * FROM analysis_messages WHERE block_id=? ORDER BY slot", (block_id,),
    )):
        check()
        _require(stored["slot"] == slot < BLOCK_MESSAGES, "analysis_block_slot_invalid")
        row = decode_message_row(stored)
        mentions = mentions_by_slot.pop(slot, ())
        payload = fact_payload(row, mentions)
        digest.update(payload)
        size += len(payload)
        mention_count += len(mentions)
        if "graph.relationship.v2" in projection.pipeline_revision:
            row = (row[0], None, *row[2:])
        item = decode(metrics, descriptors, row, mentions, selected["first_sequence"] + slot)
        message = item.enrichment
        _require(message.sent_at > cutoff, "analysis_source_time_invalid")
        nodes, edges = expanded_message(metrics.account_ref, metrics, item, previous)
        routes.extend(_required_lookup_routes(slot, nodes, edges))
        graph.add(nodes, edges, endpoints | ({previous[0]} if previous is not None else set()))
        previous = (nodes[0].node_id, nodes[0].occurred_at)
        messages.append(message)
    stored_routes = [tuple(row) for row in db.execute(
        "SELECT slot,family,selector,prefix FROM analysis_lookup WHERE block_id=? ORDER BY slot,family,selector LIMIT ?",
        (block_id, len(routes) + 1),
    )]
    _require(stored_routes == routes, "analysis_lookup_coverage_invalid")
    _require(not mentions_by_slot and len(messages) == selected["message_count"]
             and selected["fact_bytes"] == size <= BLOCK_BYTES and selected["mention_count"] == mention_count
             and selected["digest"] == digest.digest()
             and selected["first_sent_at"] == (timestamp(messages[0].sent_at) if messages else None)
             and selected["last_sent_at"] == (timestamp(messages[-1].sent_at) if messages else None),
             "analysis_block_content_invalid")
    return messages, previous


def _check_routes(db, row, nodes, edges):
    routes = [route[1:] for route in _required_lookup_routes(0, nodes, edges)]
    stored = [tuple(r) for r in db.execute("""SELECT family,selector,prefix FROM analysis_lookup
        WHERE fact_id=? ORDER BY family,selector LIMIT ?""", (row["row_id"], len(routes)+1))]
    _require(stored == routes, "analysis_lookup_coverage_invalid")


def _message_inputs(db, generation, account, chat, *, routes_required=True):
    rows = versions.message_rows(db, generation, account, chat)
    while batch := rows.fetchmany(BLOCK_MESSAGES):
        # A gap can contain another version or account. Only read consecutive
        # physical ids that the selected cursor actually returned, in order.
        for _, run in groupby(enumerate(batch), lambda pair: pair[1]["row_id"] - pair[0]):
            facts = [row for _, row in run]
            bounds = facts[0]["row_id"], facts[-1]["row_id"]
            mentions = db.execute("""SELECT m.fact_id,m.kind,m.occurrence,c.reference,c.taxonomy_or_type,
                    c.label,m.confidence,m.evidence_count,c.creator_account_id,c.kind,c.node_prefix
                FROM analysis_mentions m LEFT JOIN analysis_concepts c USING(concept_id)
                WHERE m.fact_id BETWEEN ? AND ? ORDER BY m.fact_id,m.kind,m.occurrence""", bounds)
            routes = iter(db.execute("""SELECT fact_id,family,selector,prefix FROM analysis_lookup
                WHERE fact_id BETWEEN ? AND ? ORDER BY fact_id,family,selector""", bounds)) if routes_required else iter(())
            groups = groupby(mentions, lambda row: row[0])
            group = next(groups, None)
            for row in facts:
                values = ()
                if group and group[0] == row["row_id"]:
                    values = checked_mention_rows((item[1:] for item in group[1]), account)
                    group = next(groups, None)
                yield row, values, routes
            _require(group is None, "analysis_mention_binding_invalid")
            _require(next(routes, None) is None, "analysis_lookup_coverage_invalid")


def _verify_rows(db, generation, metrics, cutoff, descriptors, header_nodes, graph, check, decode, header, legacy,
                 inputs, results):
    account, chat = metrics.account_ref, binary(metrics.conversation_ref)
    endpoints = {node.node_id for node in header_nodes}
    messages, delays, retained = [], [], []
    selection = sha256()
    previous = None
    ordinal, last = -1, None
    links = iter(db.execute("""SELECT target,predecessor,elapsed,response,prefix FROM selected_analysis_relationships
        WHERE generation_id=? AND creator_account_id=? AND conversation_ref=? AND kind=0 ORDER BY target""",
        (generation, account, chat)))
    expected = []
    for row, mentions, routes in _message_inputs(db, generation, account, chat):
        check()
        order = (row["sent_at"], row["stream_epoch"], row["source_seq"], row["message_id"])
        _require((last is None or last < order) and (legacy or row["skipped"] == 0), "analysis_message_order_invalid")
        last = order
        ordinal += 1 + row["skipped"]
        item = decode(metrics, descriptors, decode_message_row(row, ordinal if legacy else None), mentions, len(messages))
        key = delta.stored_key(row)
        data = fact_payload((row["message_ref"],), key)
        leaf = data if legacy else sha256(data).digest()
        selection.update(leaf)
        if inputs is not None:
            inputs.extend(leaf)
        if isinstance(graph, delta.VerifiedGraph) or results is not None:
            retained.append((item, key))
        message = item.enrichment
        _require(message.sent_at > cutoff, "analysis_source_time_invalid")
        nodes, edges = expanded_message(account, metrics, item, previous)
        for _, family, selector, route in _required_lookup_routes(0, nodes, edges):
            _require(tuple(next(routes, ())) == (row["row_id"], family, selector, route),
                     "analysis_lookup_coverage_invalid")
        graph.add(nodes, edges, endpoints | ({previous[0]} if previous is not None else set()))
        if previous:
            before = messages[-1]
            elapsed = (message.sent_at - before.sent_at) // timedelta(microseconds=1)
            reply = before.direction.value == 'inbound' and message.direction.value == 'outbound'
            expected.append((row["message_ref"], binary(before.message_ref), elapsed, int(reply), prefix(edges[-1].edge_id)))
            if reply:
                delays.append(elapsed)
        previous = (nodes[0].node_id, nodes[0].occurred_at)
        messages.append(message)
    _require(sorted(expected) == [tuple(r) for r in links], "analysis_adjacency_invalid")
    _require(str(sum(delays)) == header["response_ticks"], "analysis_response_total_invalid")
    ranks = Counter()
    for value, count in Counter(delays).items():
        for level in range(11):
            ranks[level, value // (64 ** (10 - level))] += count
    stored_ranks = [tuple(r) for r in db.execute("""
        SELECT level,bucket,samples FROM selected_analysis_ranks
        WHERE generation_id=? AND creator_account_id=? AND conversation_ref=?""", (generation, account, chat))]
    _require(sorted(stored_ranks) == sorted((*key, n) for key, n in ranks.items()), "analysis_rank_invalid")
    if delays:
        delays.sort()
        _require(versions.middle(db, generation, account, chat, len(delays)) ==
                 (delays[(len(delays)-1)//2], delays[len(delays)//2]), "analysis_median_invalid")
    if results is not None:
        results.add(metrics, retained, header["coverage"], check)
    elif retained:
        graph.rows[chat] = tuple(retained)
    return messages, len(stored_ranks), versions.header_payload(header, selection)


def _verify_content(db, generation_id, projection, graph, check, *, materialize_projection, bound, transition=None):
    account = projection.account_ref
    metrics_rows = projection.conversation_metrics
    _require(len({item.conversation_ref for item in metrics_rows}) == len(metrics_rows)
             and all(item.account_ref == account for item in metrics_rows), "analysis_metrics_binding_invalid")
    proof = isinstance(graph, delta.VerifiedGraph)
    if transition:
        transition.prepare(db, graph, metrics_rows)
    else:
        graph.add([creator_node(account)], [], set())
    descriptors = descriptor_values(item.model_dump(mode="json") for item in projection.analyzers)
    if proof:
        graph.metrics = tuple(metrics_rows)
        graph.descriptors = descriptors
    legacy = "graph.relationship.v2" not in projection.pipeline_revision
    current = bound is not None
    version = db.execute("PRAGMA user_version").fetchone()[0] if current else 0
    split = version >= 50
    minute_count = 0
    results = None
    if (materialize_projection and current and "window_totals" in bound.keys()
            and bound["window_totals"] is not None):
        from app.analytics.publication_results import FullResults
        results = FullResults(projection.window, bound["legacy_coverage"])
    if current:
        from app.analytics.historical_derivation import published_cutoff
        # A zero basis hides every open interval until activation advances the basis.
        if not bound["published"] and not bound["basis"]:
            for family in ("messages", "relationships", "metrics", "ranks"):
                uncovered = db.execute(f"""SELECT 1 FROM analysis_{family} r
                    WHERE r.creator_account_id=? AND r.valid_to IS NULL AND NOT EXISTS (
                        SELECT 1 FROM analysis_closures WHERE seq=? AND family=? AND row_id=r.row_id
                    ) LIMIT 1""", (account, bound["seq"], family)).fetchone()
                _require(not uncovered, "analysis_incomplete_replacement")
            if split:
                uncovered = db.execute("""SELECT 1 FROM analysis_minutes m
                    WHERE m.creator_account_id=? AND m.valid_to IS NULL AND NOT EXISTS (
                        SELECT 1 FROM analysis_minutes x WHERE x.creator_account_id=m.creator_account_id
                        AND x.conversation_ref=m.conversation_ref AND x.minute=m.minute
                        AND x.valid_from=? AND x.valid_to=x.valid_from
                    ) LIMIT 1""", (account, bound["seq"])).fetchone()
                _require(not uncovered, "analysis_incomplete_replacement")
        cutoff = instant(bound["retention_cutoff"])
        _require(published_cutoff(projection.pipeline_revision) in (None, cutoff), "analysis_cutoff_invalid")
    selected = iter(()) if current else iter(db.execute(_SELECTED, (generation_id,)))
    selection = selection_hasher(generation_id, account)
    if current and not transition:
        selection.update(bound["retention_cutoff"].encode())
        fingerprint = sha256()
        rank_count = 0
    block = next(selected, None)
    enrichments, components = [], []
    confidence = (Counter(), Counter(), Counter())
    decode = decode_fact if materialize_projection else fact_values
    references = set()
    for ordinal, metrics in enumerate(metrics_rows):
        chat = binary(metrics.conversation_ref)
        if transition and chat not in transition.touched:
            _require(transition.old.get(chat) == metrics, "analysis_metrics_binding_invalid")
            component, samples = graph.parts[chat]
            components.append(component)
            for total, values in zip(confidence, samples, strict=True):
                total.update(values)
            continue
        local = (Counter(), Counter(), Counter())
        nodes, edges = header_records(metrics)
        graph.add(nodes, edges, set())
        previous, last_order, binding = None, None, None
        positions, block_ordinal, metric_inputs = 0, 0, []
        source_ordinals, message_refs = set(), references
        digest = sha256()
        capture = (proof and current and not legacy and metrics.message_count >= ordering.MIN_ROWS)
        inputs = bytearray() if capture else None
        outputs = bytearray() if capture else None
        if current:
            header = db.execute("""SELECT * FROM selected_analysis_metrics WHERE generation_id=?
                AND creator_account_id=? AND conversation_ref=?""", (generation_id, account, chat)).fetchone()
            _require(header and header["participant_ref"] == binary(metrics.participant_ref)
                     and header["conversation_prefix"] == prefix(nodes[2].node_id)
                     and header["participant_prefix"] == prefix(nodes[1].node_id)
                     and header["started_at"] == timestamp(metrics.started_at), "analysis_metrics_binding_invalid")
            if proof:
                graph.headers[chat] = (header["chat_key"], header["input_digest"])
            if transition and transition.local(chat):
                component, samples = transition.check_edit(db, metrics, header, graph, cutoff,
                                                          descriptors, check, decode, _check_routes)
                components.append(component)
                for total, values in zip(confidence, samples, strict=True):
                    total.update(values)
                continue
            if transition:
                batches = [transition.messages(db, metrics, header, graph, cutoff, descriptors, check,
                                               decode, _check_routes)]
            else:
                messages, ranks, payload = _verify_rows(
                    db, generation_id, metrics, cutoff, descriptors, nodes, graph, check, decode, header, legacy,
                    inputs, results)
                batches = [messages]
                rank_count += ranks
                fingerprint.update(payload)
                if proof:
                    graph.selection[chat] = payload
        else:
            batches = []
        while block is not None and block["conversation_ordinal"] == ordinal:
            check()
            candidate = (block["input_digest"], block["retention_cutoff"])
            if binding is None:
                binding = candidate
            _require(candidate == binding and block["block_ordinal"] == block_ordinal
                     and block["first_sequence"] == positions and block["message_count"] > 0,
                     "analysis_block_order_invalid")
            selection.update(selected_block_payload(block))
            messages, previous = _verify_block(
                db, block, metrics, projection, descriptors, nodes, previous, graph, check, decode,
            )
            positions += len(messages)
            batches.append(messages)
            block_ordinal += 1
            block = next(selected, None)
        positions = 0
        for messages in batches:
            for message in messages:
                key = (message.sent_at, message.source_ordinal if legacy else positions)
                _require((last_order is None or last_order < key) and key[1] not in source_ordinals
                         and message.message_ref not in message_refs,
                         "analysis_message_order_invalid")
                last_order = key
                source_ordinals.add(key[1])
                message_refs.add(message.message_ref)
                data = _json(message.model_dump(mode="json")).encode()
                if legacy and positions:
                    digest.update(b"\n")
                leaf = data if legacy else sha256(data).digest()
                digest.update(leaf)
                if capture:
                    outputs.extend(leaf)
                positions += 1
                metric_inputs.append(ConversationMetricInput.from_enrichment(message))
                local[0][message.sentiment.confidence] += 1
                local[1].update(item.confidence for item in message.topic_entities.topics)
                local[2][message.engagement.confidence] += 1
            if materialize_projection:
                enrichments.extend(messages)
        _require(positions > 0 and positions == metrics.message_count
                 and metrics == build_conversation_metrics_from_bound_values(
                     account, metrics.conversation_ref, metrics.participant_ref, metrics.unread_count, metric_inputs,
                 ), "analysis_conversation_metrics_invalid")
        if current and "summary" in header.keys():
            from app.analytics import summary_buckets
            if split and (transition or header["summary"] == summary_buckets.MINUTES):
                minute_count += summary_buckets.verify_minutes(db, header, batches[0])
            else:
                summary_buckets.verify(header["summary"], batches[0])
        components.append((metrics.conversation_ref, positions, digest.hexdigest()))
        if proof:
            graph.parts[chat] = components[-1], local
            if capture and "summary" in header.keys():
                if transition:
                    inputs = b"".join(map(ordering.input_leaf, graph.rows[chat]))
                ordering.remember(graph, chat, header, inputs, outputs)
        for total, values in zip(confidence, local, strict=True):
            total.update(values)
    _require(block is None, "analysis_generation_coverage_invalid")
    if split and not transition:
        _require(db.execute("""SELECT count(*) FROM selected_analysis_minutes
            WHERE generation_id=? AND creator_account_id=?""", (generation_id, account)).fetchone()[0]
            == minute_count, "analysis_summary_invalid")
    if results is not None:
        expected, index = results.finish(bound, metrics_rows)
        stored = bound["window_totals"]
        if version < 52 and stored != expected:
            # Detached backups must pass verification before migration 0052 runs.
            from app.analytics.summary_buckets import extend_totals
            stored = extend_totals(stored, metrics_rows)
        _require((expected, index) == (stored, bound["reply_index"]),
                 "analysis_publication_results_invalid")
    creator = build_creator_metrics_from_bound_values(
        account, graph.by_ref.values() if transition else metrics_rows, ordered_by_ref=bool(transition))
    _require(projection.creator_metrics == creator and projection.window == creator.window,
             "analysis_creator_metrics_invalid")
    count = creator.message_count
    for analyzer, samples in zip(projection.analyzers, confidence, strict=True):
        _require(analyzer.eligible_sample_count == analyzer.analyzed_sample_count == count
                 and analyzer.sample_coverage == (1.0 if count else None)
                 and analyzer.unavailable_reason == (None if count else "no_eligible_samples")
                 and analyzer.mean_confidence == (round(float(sum(Fraction(x)*n for x, n in samples.items()) / samples.total()), 6)
                      if samples.total() else None),
                 "analysis_provenance_invalid")

    if proof:
        _index_parent(graph, creator, confidence, metrics_rows, transition)
    if transition:
        return (projection, projection_digest_from_components(projection, components, check=check),
                transition.finish(graph, bound))
    timeline = []
    for participant, group in participant_timelines(metrics_rows):
        endpoints = {header_records(item)[0][2].node_id for item in group}
        for edge in conversation_timeline(account, participant, group):
            check()
            graph.add([], [edge], endpoints)
            if current:
                timeline.append(prefix(edge.edge_id))
    if current:
        links = [tuple(row) for row in db.execute("""SELECT conversation_ref,kind,target,predecessor,elapsed,response,prefix
            FROM selected_analysis_relationships WHERE generation_id=? AND kind=1""", (generation_id,))]
        expected = [versions.relationship(account, binary(ref), 1, ref, prev, elapsed, 0, owner)
                    for ref, (prev, elapsed, owner) in versions.timelines(metrics_rows)]
        _require(sorted(links) == sorted(expected) and sorted(timeline) == sorted(row[-1] for row in links),
                 "analysis_timeline_invalid")
        # Each distinct, nonempty conversation supplied every message, adjacent pair
        # and rank in its scope. Any row outside those scopes increases a total.
        sizes = (("messages", count), ("relationships", count - len(metrics_rows) + len(links)),
                 ("ranks", rank_count))
        for table, expected_count in sizes:
            check()
            actual = db.execute(f"SELECT count(*) FROM selected_analysis_{table} WHERE generation_id=?",
                                (generation_id,)).fetchone()[0]
            _require(actual == expected_count, "analysis_generation_coverage_invalid")
        selection.update(fingerprint.digest())
    projection_digest = projection_digest_from_components(projection, components, check=check)
    if materialize_projection:
        projection = projection.model_copy(update={"message_enrichments": enrichments})
    return projection, projection_digest, selection.digest()


def _index_parent(graph, creator, confidence, metrics_rows, transition=None):
    graph.creator = creator
    graph.confidence = confidence
    graph.participants = Counter(m.participant_ref for m in metrics_rows)
    if transition:
        return
    graph.by_ref = dict(sorted((m.conversation_ref, m) for m in metrics_rows))
    graph.timeline = sorted((m.participant_ref, m.started_at, m.conversation_ref) for m in metrics_rows)
    graph.ends = sorted((m.ended_at, m.conversation_ref) for m in metrics_rows)
    graph.starts = sorted((m.started_at, m.conversation_ref) for m in metrics_rows)


def restore_parent(db, generation, model, check):
    """Expand only the missing in-memory proof for an unchanged startup selection."""
    graph = delta.VerifiedGraph(limit=_MAX_HASH_RECORDS)
    account, owner = model.account_ref, generation["generation_id"]
    graph.descriptors = descriptor_values(item.model_dump(mode="json") for item in model.analyzers)
    graph.metrics = tuple(model.conversation_metrics)
    graph.add([creator_node(account)], [], set())
    confidence = (Counter(), Counter(), Counter())
    selection = selection_hasher(owner, account)
    selection.update(db.execute("SELECT retention_cutoff FROM analysis_publications WHERE generation_id=?",
                                (owner,)).fetchone()[0].encode())
    fingerprint = sha256()
    components = []
    for metric in graph.metrics:
        chat = binary(metric.conversation_ref)
        header = db.execute("""SELECT * FROM selected_analysis_metrics
            WHERE generation_id=? AND creator_account_id=? AND conversation_ref=?""",
            (owner, account, chat)).fetchone()
        graph.headers[chat] = header["chat_key"], header["input_digest"]
        graph.add(*header_records(metric))
        local = (Counter(), Counter(), Counter())
        retained, last = [], None
        inputs, outputs = bytearray(), bytearray()
        for row, mentions, _ in _message_inputs(db, owner, account, chat, routes_required=False):
            check()
            _require(row["skipped"] == 0, "analysis_message_order_invalid")
            item = fact_values(metric, graph.descriptors, decode_message_row(row), mentions, len(retained))
            key = delta.stored_key(row)
            inputs.extend(sha256(fact_payload((row["message_ref"],), key)).digest())
            retained.append((item, key))
            message = item.enrichment
            outputs.extend(sha256(_json(message.model_dump(mode="json")).encode()).digest())
            local[0][message.sentiment.confidence] += 1
            local[1].update(t.confidence for t in message.topic_entities.topics)
            local[2][message.engagement.confidence] += 1
            graph.add(*expanded_message(account, metric, item, last))
            last = delta._identity(account, message)
        graph.rows[chat] = tuple(retained)
        if "summary" in header.keys():
            ordering.remember(graph, chat, header, inputs, outputs)
        components.append((metric.conversation_ref, len(retained), sha256(outputs).hexdigest()))
        graph.parts[chat] = components[-1], local
        graph.selection[chat] = versions.header_payload(header, sha256(inputs))
        fingerprint.update(graph.selection[chat])
        for total, counts in zip(confidence, local, strict=True):
            total.update(counts)
    for participant, group in participant_timelines(graph.metrics):
        check()
        graph.add((), conversation_timeline(account, participant, group))
    selection.update(fingerprint.digest())
    _require(selection.digest() == generation["analysis_selection_digest"]
             and segment_root_digest(graph.finish(check), check=check) == generation["graph_digest"]
             and projection_digest_from_components(model, components, check=check) == generation["projection_digest"],
             "analysis_startup_parent_invalid")
    _index_parent(graph, model.creator_metrics, confidence, graph.metrics)
    return graph


def verify_analysis(db, generation, projection_row, check, *, materialize_graph, materialize_projection, parent=None, capture=False):
    from app.analytics.sqlite_projection_store import verify_generation_values

    account, generation_id = generation["creator_account_id"], generation["generation_id"]
    from app.analytics.projection_verification import read_projection_model

    header = read_projection_model(projection_row["document_json"])
    _require(header.account_ref == account and header.graph.account_ref == account
             and header.graph.source_revision == header.source_revision
             and not header.message_enrichments and len(header.analyzers) == 3
             and GRAPH_SEGMENT_ROOT_PIPELINE_REVISION in header.pipeline_revision
             and projection_row["source_revision"] == header.source_revision
             and projection_row["pipeline_revision"] == header.pipeline_revision
             and projection_row["pipeline_config_digest"] == header.pipeline_config_digest,
             "analysis_projection_header_invalid")
    _require(db.execute(
        "SELECT 1 FROM projection_publication_epochs WHERE publication_epoch=?", (generation["publication_epoch"],),
    ).fetchone() is not None, "analysis_epoch_missing")
    tables = ("graph_owned_nodes", "graph_owned_edges")
    if db.execute("PRAGMA user_version").fetchone()[0] < BUILT_IN_GRAPH_RETIREMENT_VERSION:
        tables += ("generation_graph_segments", "conversation_graph_refs", "conversation_enrichment_refs",
                   "conversation_page_sets", "conversation_fragments", "enrichment_refs", "enrichment_owned_records")
    for table in tables:
        _require(db.execute(f"SELECT 1 FROM {table} WHERE generation_id=? LIMIT 1",
                            (generation_id,)).fetchone() is None, "analysis_layout_mixed")

    transition = None
    owner = delta.publication(db, generation) if db.execute("PRAGMA user_version").fetchone()[0] >= 46 else None
    building = owner is not None and generation["status"] == "building"
    if building:
        if (parent and owner["basis"] and db.execute("""SELECT 1 FROM projection_generations
                WHERE generation_id=? AND creator_account_id=? AND status='active'""",
                (generation["expected_active_generation_id"], account)).fetchone() and parent.descriptors ==
                descriptor_values(item.model_dump(mode="json") for item in header.analyzers)):
            transition = delta.Transition(db, owner, parent, check)
        else:
            for _ in delta.closures(db, owner):
                check()
    header = (transition.projection(header) if transition else versions.hydrate(db, generation_id, header))
    ranges = [(0, 256)]
    segments, node_counts, edge_counts = [], Counter(), Counter()
    projection, projection_digest, nodes, edges = None, None, [], []
    while ranges:
        start, stop = ranges.pop()
        graph = GraphHashes(materialize=materialize_graph, start=start, stop=stop,
            limit=None if materialize_graph else _MAX_HASH_RECORDS)
        if ((building or capture) and not materialize_projection and not materialize_graph
                and (start, stop) == (0, 256)):
            graph = transition.parent.fork() if transition else delta.VerifiedGraph(limit=_MAX_HASH_RECORDS)
        try:
            checked, digest, selection_digest = _verify_content(
                db, generation_id, header, graph, check, bound=owner,
                materialize_projection=materialize_projection and projection is None, transition=transition,
            )
        except HashBudgetExceeded:
            transition = None
            if stop - start == 1:
                raise
            midpoint = (start + stop) // 2
            ranges.extend(((midpoint, stop), (start, midpoint)))
            continue
        if projection is None:
            projection, projection_digest = checked, digest
        else:
            _require(projection_digest == digest, "analysis_projection_changed")
        _require(selection_digest == generation["analysis_selection_digest"], "analysis_selection_digest_invalid")
        node_counts.update(graph.counts[NODE])
        edge_counts.update(graph.counts[EDGE])
        segments.extend(graph.finish(check))
        if graph.records is not None:
            nodes, edges = ([value for _, value in sorted(records.items())] for records in graph.records)
    graph_digest = segment_root_digest(segments, check=check)
    stats = db.execute("SELECT * FROM graph_partition_stats WHERE generation_id=? AND creator_account_id=?",
                       (generation_id, account)).fetchone()
    node_count, edge_count = sum(node_counts.values()), sum(edge_counts.values())
    _require(stats is not None and stats["source_revision"] == projection.source_revision
             and stats["node_count"] == projection.graph.node_count == node_count
             and stats["edge_count"] == projection.graph.edge_count == edge_count
             and stats["graph_digest"] == projection.graph_digest == graph_digest
             and projection.graph.node_counts_by_kind == node_counts and projection.graph.edge_counts_by_relation == edge_counts
             and projection_digest == projection_row["content_digest"] == projection.projection_digest,
             "analysis_generation_digest_invalid")
    values = dict(projection=projection, first_source_at=projection.creator_metrics.active_from,
                  projection_digest=projection_digest, graph_digest=graph_digest,
                  node_count=node_count, edge_count=edge_count, nodes=nodes, edges=edges)
    verify_generation_values(generation, values)
    if owner is not None and "window_totals" in owner.keys():
        from app.analytics import publication_results

        # Check the result pair even when materialization needed no totals.
        present = publication_results.has_results(owner)
        if isinstance(graph, delta.VerifiedGraph) and (building or present):
            results = (publication_results.advance(db, owner, transition, graph, projection, check)
                       if transition else None)
            if results is None:
                results = publication_results.compute(db, owner, graph, projection, check)
            if building:
                values["read_results"] = results
            else:
                _require(results == (owner["window_totals"], owner["reply_index"]),
                         "analysis_publication_results_invalid")
        elif not building and not materialize_projection:
            publication_results.verify(db, owner, projection, check)
        if capture:
            from app.analytics.validation_receipt import reply_proof
            values["reply_proof"] = reply_proof(owner["reply_index"])
    if isinstance(graph, delta.VerifiedGraph):
        values["analysis_proof"] = graph
    return values
