"""Persisted analysis layout parity against the frozen graph fixture."""

from collections import Counter
from contextlib import contextmanager
from struct import pack
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics.graph_projection import stable_node_id
from app.analytics.graph_store import GraphReferentialIntegrityError, GraphStoreError
from app.analytics.opaque_refs import account_ref, conversation_ref, message_ref
from app.analytics.validation_receipt import ValidationReceipts, content_stamp
from app.models.analytics import GraphAlgorithmBounds, GraphNodeKind, GraphRelation, GraphTraversalBounds
from app.persistence import sqlite_api as sqlite3
from app.persistence.backup import backup_projections_database, verify_backup
from tests.test_graph_logical_records import (
    ACCOUNT, FIRST, LONG, NOW, OTHER, algorithm_answers, bounded_answers, build_reference, exchange_bytes, expected,
    fact_pricing_digest, pricing_signature, records, reference, section_signatures, source_rows,
)


pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]


@pytest.fixture(scope="module")
def persisted(tmp_path_factory):
    yield from build_reference(tmp_path_factory.mktemp("analysis-facts"),
                               _generation_layout="analysis")


def test_complete_artifact_matches_base(reference, persisted):
    for account, legacy in reference.artifacts.items():
        partition = account_ref(account)
        actual = persisted.artifacts[account]
        assert actual == legacy
        graph = persisted.stores.graph
        assert records(graph.nodes(partition)) == records(legacy.nodes)
        assert records(graph.edges(partition)) == records(legacy.edges)
        assert graph.partition_revision(partition) == legacy.projection.source_revision
        for node in {item.kind: item for item in legacy.nodes}.values():
            assert graph.get_node(partition, node.node_id) == node
        with graph.database.shared_reads(), persisted.source.history.database.shared_reads():
            for edge in legacy.edges:
                assert graph.get_edge(partition, edge.edge_id) == edge
    legacy, actual = reference.artifacts[ACCOUNT], persisted.artifacts[ACCOUNT]
    assert exchange_bytes(actual, persisted) == exchange_bytes(legacy, reference)
    assert fact_pricing_digest(actual.nodes, actual.edges, persisted) == fact_pricing_digest(
        legacy.nodes, legacy.edges, reference,
    )


@pytest.mark.parametrize("section", (
    "message_precedes", "sequence", "sent", "received_by", "contains", "cross_block",
    "conversation_precedes", "participates_in", "affects", "engagement", "topics",
    "topic_edges", "entities", "entity_edges",
))
def test_persisted_section_matches_base(reference, persisted, expected, section):
    def sections(fixture):
        artifact = fixture.artifacts[ACCOUNT]
        reader = fixture.stores.graph
        partition = artifact.projection.account_ref
        return section_signatures(reader.nodes(partition), reader.edges(partition),
                                  artifact.projection.message_enrichments)

    assert sections(persisted)[section] == sections(reference)[section] == expected["sections"][section]


def test_bounded_answers_match_base(reference, persisted):
    assert bounded_answers(persisted.stores.graph) == bounded_answers(reference.stores.graph)


def test_algorithm_input_multiset_matches_base(reference, persisted, monkeypatch):
    from app.analytics.networkx_adapter import BoundedNetworkXAlgorithms

    original = BoundedNetworkXAlgorithms._graph
    inputs = []

    def observe(subgraph, check):
        graph = original(subgraph, check)
        inputs.append((sorted(graph.nodes), sorted(graph.edges(keys=True))))
        return graph

    monkeypatch.setattr(BoundedNetworkXAlgorithms, "_graph", staticmethod(observe))
    legacy = algorithm_answers(reference.stores.graph)
    expected_inputs = inputs.copy()
    inputs.clear()
    assert algorithm_answers(persisted.stores.graph) == legacy
    assert inputs == expected_inputs


def test_published_pricing_three_way_result(reference, persisted, expected):
    assert pricing_signature(persisted) == pricing_signature(reference) == expected["pricing"]


@pytest.mark.asyncio
async def test_metric_responses_match_base(reference, persisted, monkeypatch):
    from app.services import insights_service as insights

    responses = []
    for fixture in (reference, persisted):
        async def projection(account, *, source=None):
            return fixture.stores.projections.get(account, canonical_identity=fixture.source.read_identity(account))

        monkeypatch.setattr(insights, "active_projection", projection)
        monkeypatch.setattr(insights, "analytics_runtime", lambda: SimpleNamespace(
            source=fixture.source, pipeline=fixture.pipeline,
        ))
        responses.append([
            (await read(start, end, ACCOUNT)).model_dump(mode="json")
            for start, end in ((None, None), (FIRST, NOW), (FIRST, FIRST))
            for read in (insights.fetch_topic_metrics, insights.fetch_sentiment_trend,
                         insights.fetch_response_time_metrics)
        ])
        responses[-1].append((await insights.build_analytics_update(ACCOUNT, FIRST, NOW)).model_dump(mode="json"))
        responses[-1].append(insights.saved_metrics(ACCOUNT))
        raw = fixture.source.account_read_model(ACCOUNT)
        responses[-1].append(insights._conversations_from_snapshot(
            ACCOUNT, raw, fixture.artifacts[ACCOUNT].projection,
        ))
    assert responses[0] == responses[1]


@pytest.mark.parametrize("surface", ("full_sync", "conversation_list"))
@pytest.mark.asyncio
async def test_public_snapshot_responses_match_base(reference, persisted, monkeypatch, surface):
    from app.analytics.identity import canonical_identity
    from app.services import insights_service as insights

    responses = []
    for fixture in (reference, persisted):
        async def canonical_account(account):
            return fixture.source.account_read_model(account)

        async def active_projection(account, snapshot):
            return fixture.stores.projections.get(account, canonical_identity=canonical_identity(snapshot))

        scheduler = SimpleNamespace(canonical_account=canonical_account, active_projection=active_projection)
        runtime = SimpleNamespace(source=fixture.source, pipeline=fixture.pipeline, scheduler=scheduler)
        monkeypatch.setattr(insights, "analytics_runtime", lambda source=None: runtime)
        account_responses = {}
        for account in fixture.artifacts:
            if surface == "full_sync":
                response = await insights.get_full_snapshot(account)
                account_responses[account] = response.model_dump(mode="json")
            else:
                account_responses[account] = records(await insights.fetch_conversations_for_account(account))
        responses.append(account_responses)
    assert responses[0] == responses[1]


def test_persisted_projection_backup_verifies(persisted):
    path = persisted.directory / "analysis.backup"
    manifest = backup_projections_database(persisted.stores.database, path)
    assert verify_backup(path, expected_store="projections") == manifest


def test_layout_selection_is_explicit(reference, persisted):
    for fixture, layout in ((reference, "graph"), (persisted, "analysis")):
        with fixture.stores.database.read() as connection:
            generations = connection.execute(
                "SELECT graph_layout FROM projection_generations WHERE status='active'"
            )
            assert Counter(row[0] for row in generations) == {layout: len(fixture.artifacts)}
    partition = account_ref(ACCOUNT)
    absent = stable_node_id(partition, GraphNodeKind.MESSAGE, message_ref(ACCOUNT, LONG, "missing"))
    assert persisted.stores.graph.get_node(partition, absent) is None


@contextmanager
def temporary_changes(fixture, *, foreign_keys=True):
    with fixture.stores.database.read() as db:
        db.execute(f"PRAGMA foreign_keys={int(foreign_keys)}")
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        finally:
            db.rollback()


def active(db, account):
    return db.execute(
        "SELECT * FROM projection_generations WHERE creator_account_id=? AND status='active'",
        (account_ref(account),),
    ).fetchone()


def building_copy(db, source):
    generation = str(uuid4())
    values = dict(source)
    values.update(generation_id=generation, status="building", analysis_selection_digest=None)
    marks = ",".join("?" for _ in values)
    db.execute(f"INSERT INTO projection_generations({','.join(values)}) VALUES ({marks})", tuple(values.values()))
    return generation


def selection(db, generation):
    return db.execute("SELECT * FROM generation_analysis_blocks WHERE generation_id=?",
                      (generation,)).fetchone()


def copy_selection(db, row, generation):
    fields = dict(row)
    fields["generation_id"] = generation
    db.execute("INSERT INTO generation_analysis_blocks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", tuple(fields.values()))


def recompute(db, generation):
    from app.analytics.sqlite_projection_store import recompute_generation

    return recompute_generation(db, generation, materialize_projection=False)


def test_exact_generation_membership(persisted):
    from app.analytics.graph_analysis_reader import AnalysisGraphRecords

    with temporary_changes(persisted) as db:
        owner = active(db, ACCOUNT)
        generation, partition = owner["generation_id"], owner["creator_account_id"]
        row = selection(db, generation)
        candidate = building_copy(db, owner)
        copy_selection(db, row, candidate)
        old_ref = db.execute("SELECT message_ref FROM analysis_messages WHERE block_id=? AND slot=0",
                             (row["block_id"],)).fetchone()[0]
        identity = stable_node_id(partition, GraphNodeKind.MESSAGE, "m1:" + old_ref.hex())
        reader = AnalysisGraphRecords(db, generation, partition, None)
        assert reader._find_node(identity)[0] is not None
        db.execute("DROP TRIGGER generation_analysis_blocks_delete_guard")
        db.execute("DELETE FROM generation_analysis_blocks WHERE generation_id=? AND block_id=?",
                   (generation, row["block_id"]))
        assert reader._find_node(identity) == (None, None)


@pytest.mark.parametrize("algorithm", ("degree", "betweenness", "connected_components", "louvain"))
def test_cached_algorithms_refuse_removed_selection(persisted, algorithm):
    graph = persisted.stores.graph
    partition = account_ref(ACCOUNT)
    if algorithm in {"degree", "betweenness"}:
        run = graph.compute_centrality
    else:
        run = graph.detect_communities
    args = dict(algorithm=algorithm, bounds=_centrality_bounds(partition), seed=817)
    warm = run(partition, **args)
    with graph.database.shared_reads(), temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        row = selection(db, generation)
        candidate = building_copy(db, active(db, ACCOUNT))
        copy_selection(db, row, candidate)
        assert db.execute("SELECT 1 FROM graph_algorithm_metrics WHERE generation_id=? AND algorithm=? "
                          "AND parameter_hash=?", (generation, algorithm, warm.parameter_hash)).fetchone()
        db.execute("DROP TRIGGER generation_analysis_blocks_delete_guard")
        db.execute("DELETE FROM generation_analysis_blocks WHERE generation_id=? AND block_id=?",
                   (generation, row["block_id"]))
        with pytest.raises(GraphReferentialIntegrityError, match="analysis_selection_digest_invalid"):
            run(partition, **args)
    assert run(partition, **args) == warm


def test_account_scoped_analysis_selection(persisted):
    with temporary_changes(persisted, foreign_keys=False) as db:
        first = active(db, ACCOUNT)
        foreign = selection(db, active(db, OTHER)["generation_id"])
        candidate = building_copy(db, first)
        generation = first["generation_id"]
        owned = selection(db, generation)
        with pytest.raises(sqlite3.IntegrityError, match="analysis_insert_invalid"):
            copy_selection(db, dict(owned) | {"block_id": foreign["block_id"]}, candidate)
        db.execute("DROP TRIGGER generation_analysis_blocks_immutable")
        db.execute("UPDATE generation_analysis_blocks SET block_id=? WHERE generation_id=? AND block_id=?",
                   (foreign["block_id"], generation, owned["block_id"]))
        with pytest.raises(ValueError, match="analysis_block_selection_invalid"):
            recompute(db, generation)


def _centrality_bounds(partition):
    return GraphAlgorithmBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=2, max_nodes=2000, max_edges=5000, wall_clock_ms=30000)


def damage_block_account(db, block, account):
    db.execute("DROP TRIGGER analysis_blocks_immutable")
    db.execute("UPDATE analysis_blocks SET creator_account_id=? WHERE block_id=?", (account, block["block_id"]))
    physical = db.execute("SELECT creator_account_id,conversation_ref FROM analysis_blocks WHERE block_id=?",
                          (block["block_id"],)).fetchone()
    assert physical["conversation_ref"] == block["conversation_ref"]
    assert physical["creator_account_id"] != block["creator_account_id"]


def test_verifier_rejects_mismatched_account_with_matching_conversation(persisted):
    with temporary_changes(persisted, foreign_keys=False) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        damage_block_account(db, selection(db, generation), account_ref(OTHER))
        with pytest.raises(ValueError, match="analysis_block_selection_invalid"):
            recompute(db, generation)


@pytest.fixture(scope="module", params=("foreign_block", "account_only"))
def damaged_selection(tmp_path_factory, request):
    rows = source_rows()
    rows[OTHER][LONG][1].pop(0)
    reference = build_reference(tmp_path_factory.mktemp("analysis-damaged-selection"),
                                rows=rows, _generation_layout="analysis")
    try:
        fixture = next(reference)
        partition = account_ref(ACCOUNT)
        fixture.stores.graph.compute_centrality(
            partition, algorithm="degree", bounds=_centrality_bounds(partition), seed=810,
        )
        with fixture.stores.database.read() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            current = active(db, ACCOUNT)["generation_id"]
            conversation = bytes.fromhex(conversation_ref(ACCOUNT, LONG)[3:])
            if request.param == "account_only":
                block = db.execute(
                    "SELECT * FROM generation_analysis_blocks WHERE generation_id=? AND conversation_ref=? AND block_ordinal=0",
                    (current, conversation),
                ).fetchone()
                damage_block_account(db, block, account_ref(OTHER))
                routed_node = stable_node_id(partition, GraphNodeKind.MESSAGE, message_ref(ACCOUNT, LONG, "m000"))
            else:
                foreign = selection(db, active(db, OTHER)["generation_id"])
                assert db.execute("SELECT mention_count FROM analysis_blocks WHERE block_id=?",
                                  (foreign["block_id"],)).fetchone()[0] == 0
                db.execute("DROP TRIGGER generation_analysis_blocks_immutable")
                db.execute(
                    "UPDATE generation_analysis_blocks SET block_id=? "
                    "WHERE generation_id=? AND conversation_ref=? AND block_ordinal=0",
                    (foreign["block_id"], current, conversation),
                )
                routed_node = stable_node_id(account_ref(OTHER), GraphNodeKind.MESSAGE, message_ref(OTHER, LONG, "m001"))
            db.commit()
        yield fixture.stores.graph, routed_node
    finally:
        reference.close()


@pytest.mark.parametrize("operation", (
    "nodes", "get_node", "foreign_route", "neighborhood", "degree", "centrality", "cached_centrality", "communities",
))
def test_public_reader_rejects_foreign_block(damaged_selection, operation):
    graph, routed_node = damaged_selection
    partition = account_ref(ACCOUNT)
    conversation = stable_node_id(partition, GraphNodeKind.CONVERSATION, conversation_ref(ACCOUNT, LONG))
    traversal = GraphTraversalBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=1, max_results=3, max_visited=12, wall_clock_ms=30000)
    algorithms = _centrality_bounds(partition)
    reads = {
        "nodes": lambda: graph.nodes(partition),
        "get_node": lambda: graph.get_node(partition, conversation),
        "foreign_route": lambda: graph.get_node(partition, routed_node),
        "neighborhood": lambda: graph.neighborhood(partition, conversation, bounds=traversal),
        "degree": lambda: graph.degree(partition, conversation, bounds=traversal),
        "centrality": lambda: graph.compute_centrality(partition, algorithm="degree", bounds=algorithms, seed=811),
        "cached_centrality": lambda: graph.compute_centrality(partition, algorithm="degree", bounds=algorithms, seed=810),
        "communities": lambda: graph.detect_communities(
            partition, algorithm="connected_components", bounds=algorithms, seed=812,
        ),
    }
    with pytest.raises(GraphReferentialIntegrityError, match="analysis_block_selection_invalid"):
        reads[operation]()


def test_lookup_collision_requires_full_identity(persisted, monkeypatch):
    from app.analytics import graph_analysis_reader as storage

    partition = account_ref(ACCOUNT)
    absent = stable_node_id(partition, GraphNodeKind.MESSAGE, message_ref(ACCOUNT, LONG, "missing"))
    with persisted.stores.database.read() as db:
        generation = active(db, ACCOUNT)["generation_id"]
        row = selection(db, generation)
        candidate = db.execute("SELECT prefix FROM analysis_lookup WHERE block_id=? AND family=0 LIMIT 1",
                               (row["block_id"],)).fetchone()[0]
        actual_prefix = storage.prefix
        monkeypatch.setattr(storage, "prefix", lambda key: candidate if key == absent else actual_prefix(key))
        reader = storage.AnalysisGraphRecords(db, generation, partition, None)
        assert reader._find_node(absent) == (None, None)


def test_lookup_coverage_is_independently_verified(persisted):
    with temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        block = selection(db, generation)["block_id"]
        db.execute("DROP TRIGGER analysis_lookup_delete_guard")
        db.execute("DELETE FROM analysis_lookup WHERE block_id=? AND slot=0 AND family=0 AND selector=0", (block,))
        with pytest.raises(ValueError, match="analysis_lookup_coverage_invalid"):
            recompute(db, generation)


def test_verifier_rejects_route_omitted_at_write(tmp_path, monkeypatch):
    from app.analytics import graph_analysis_facts as facts, graph_analysis_verification as verification

    writer_routes = facts.lookup_entries
    omitted = []

    def omit_received_by(nodes, edges):
        for family, selector, prefix in writer_routes(nodes, edges):
            if family == facts.EDGE:
                edge = edges[selector]
                if edge.relation == GraphRelation.RECEIVED_BY and edge.sequence == 17:
                    omitted.append(True)
                    continue
            yield family, selector, prefix

    for module in (facts, verification):
        if getattr(module, "lookup_entries", None) is writer_routes:
            monkeypatch.setattr(module, "lookup_entries", omit_received_by)
    conversations = source_rows()[ACCOUNT]
    with pytest.raises(ValueError, match="analysis_lookup_coverage_invalid"):
        list(build_reference(tmp_path, rows={ACCOUNT: {LONG: conversations[LONG]}}, _generation_layout="analysis"))
    assert omitted == [True]


def test_header_prefix_reads_use_prefix_indexes(persisted, monkeypatch):
    from app.analytics.graph_analysis_reader import AnalysisGraphRecords

    original = AnalysisGraphRecords._checked_rows
    observed = {}

    def plan_records(reader, sql, parameters):
        for column in ("conversation_prefix", "participant_prefix"):
            if f"s.{column}=?" in sql:
                observed[column] = [row[3] for row in reader.db.execute("EXPLAIN QUERY PLAN " + sql, parameters)]
        yield from original(reader, sql, parameters)

    monkeypatch.setattr(AnalysisGraphRecords, "_checked_rows", plan_records)
    graph = persisted.stores.graph
    partition = account_ref(ACCOUNT)
    counterpart = next(node for node in persisted.artifacts[ACCOUNT].nodes if node.properties.get("role") == "counterpart")
    assert graph.get_node(partition, counterpart.node_id) == counterpart
    assert set(observed) == {"conversation_prefix", "participant_prefix"}
    for column, plan in observed.items():
        assert any(f"SEARCH s USING INDEX analysis_selection_by_{column}" in detail
                   and f"{column}=?" in detail for detail in plan), plan
        assert all(not detail.startswith(("SEARCH s USING PRIMARY KEY", "SCAN s")) for detail in plan), plan


def test_logical_endpoint_closure(persisted, monkeypatch):
    from app.analytics import graph_analysis_verification as verification

    expand = verification.expanded_message

    def missing_endpoint(*args):
        nodes, edges = expand(*args)
        return nodes, [edges[0].model_copy(update={"target_id": "g1:" + "f" * 64}), *edges[1:]]

    monkeypatch.setattr(verification, "expanded_message", missing_endpoint)
    with temporary_changes(persisted) as db, pytest.raises(
        GraphReferentialIntegrityError, match="analysis_graph_endpoint_absent",
    ):
        recompute(db, active(db, ACCOUNT)["generation_id"])


def test_cold_recompute_rejects_valid_shape_tamper(persisted):
    with temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)["generation_id"]
        block = selection(db, generation)["block_id"]
        db.execute("DROP TRIGGER analysis_messages_immutable")
        db.execute("UPDATE analysis_messages SET sentiment_confidence=? WHERE block_id=? AND slot=0",
                   (pack(">d", 0.123456789), block))
        with pytest.raises(ValueError, match="analysis_block_content_invalid"):
            recompute(db, generation)


def test_reconstructed_property_is_bound_to_graph_root(persisted, monkeypatch):
    from app.analytics import graph_analysis_verification as verification

    expand = verification.expanded_message

    def change_property(account, metrics, item, previous):
        nodes, edges = expand(account, metrics, item, previous)
        if item.position == 17:
            properties = nodes[0].properties
            nodes[0] = nodes[0].model_copy(update={
                "properties": properties | {"character_count": properties["character_count"] + 1},
            })
        return nodes, edges

    monkeypatch.setattr(verification, "expanded_message", change_property)
    with temporary_changes(persisted) as db, pytest.raises(ValueError, match="analysis_generation_digest_invalid"):
        recompute(db, active(db, ACCOUNT)["generation_id"])


def test_hash_budget_rechecks_ordered_buckets(persisted, monkeypatch):
    from app.analytics import graph_analysis_verification as verification

    original = verification._verify_content
    ranges = []

    def observe(db, generation, projection, graph, check, **kwargs):
        ranges.append((graph.start, graph.stop))
        return original(db, generation, projection, graph, check, **kwargs)

    monkeypatch.setattr(verification, "_MAX_HASH_RECORDS", 2048)
    monkeypatch.setattr(verification, "_verify_content", observe)
    with temporary_changes(persisted) as db:
        generation = active(db, ACCOUNT)
        assert recompute(db, generation["generation_id"])["graph_digest"] == generation["graph_digest"]
    assert ranges == [(0, 256), (0, 128), (128, 256)]


def test_analysis_proof_invalidated_by_write(persisted):
    staged = persisted.pipeline.build_candidate(ACCOUNT, force=True)
    generation = staged.staged_generation_id
    try:
        receipt = persisted.stores.projections._validation_receipts.entries[generation]
        first, second = ValidationReceipts(), ValidationReceipts()
        first.put(receipt)
        second.put(receipt)
        with temporary_changes(persisted) as db:
            row = db.execute("SELECT * FROM projection_generations WHERE generation_id=?", (generation,)).fetchone()
            assert first.take(db, row)
            assert receipt.stamp == content_stamp(db)
            building = building_copy(db, row)
            copy_selection(db, selection(db, generation), building)
            assert not second.take(db, row)
    finally:
        persisted.pipeline.discard_candidate(staged)


def test_algorithm_publication_fence(persisted, monkeypatch):
    from app.models.analytics import GraphAlgorithmBounds

    graph = persisted.stores.graph
    partition = account_ref(ACCOUNT)
    bounds = GraphAlgorithmBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=2, max_nodes=2000, max_edges=5000, wall_clock_ms=30000)
    graph.compute_centrality(partition, algorithm="degree", bounds=bounds, seed=461)
    staged = persisted.pipeline.build_candidate(ACCOUNT, force=True)
    lookup = graph._algorithm_cache

    def activate(*args, **kwargs):
        result = lookup(*args, **kwargs)
        assert result is not None
        assert persisted.pipeline.publish_candidate(staged).changed
        return result

    monkeypatch.setattr(graph, "_algorithm_cache", activate)
    with pytest.raises(GraphStoreError, match="graph_generation_changed"):
        graph.compute_centrality(partition, algorithm="degree", bounds=bounds, seed=461)


def test_shared_blocks_survive_until_last_selection_is_retired(persisted):
    with temporary_changes(persisted, foreign_keys=False) as db:
        owner = active(db, ACCOUNT)
        db.execute("DELETE FROM projection_generations WHERE status='retired' AND creator_account_id=?",
                   (owner["creator_account_id"],))
        block = selection(db, owner["generation_id"])
        block_id = block["block_id"]
        second = building_copy(db, owner)
        copy_selection(db, block, second)
        with pytest.raises(sqlite3.IntegrityError, match="analysis_content_referenced"):
            db.execute("DELETE FROM analysis_blocks WHERE block_id=?", (block_id,))
        with pytest.raises(sqlite3.IntegrityError, match="analysis_insert_invalid"):
            db.execute("INSERT OR REPLACE INTO analysis_messages SELECT * FROM analysis_messages "
                       "WHERE block_id=? AND slot=0", (block_id,))
        db.execute("UPDATE projection_generations SET status='retired' WHERE generation_id=?",
                   (owner["generation_id"],))
        db.execute("DELETE FROM projection_generations WHERE generation_id=?", (owner["generation_id"],))
        assert db.execute("SELECT 1 FROM analysis_blocks WHERE block_id=?", (block_id,)).fetchone()
        db.execute("UPDATE projection_generations SET status='retired' WHERE generation_id=?", (second,))
        db.execute("DELETE FROM projection_generations WHERE generation_id=?", (second,))
        for table in ("analysis_blocks", "analysis_messages", "analysis_mentions", "analysis_lookup"):
            assert db.execute(f"SELECT 1 FROM {table} WHERE block_id=?", (block_id,)).fetchone() is None


def test_bounded_traversal_does_not_expand_unrelated_conversations(persisted, monkeypatch):
    from app.analytics.graph_analysis_reader import AnalysisGraphRecords
    from tests.test_graph_logical_records import FIRST, NOW, node_id
    from app.models.analytics import GraphTraversalBounds, GraphRelation

    expanded = AnalysisGraphRecords._expand
    seen = []

    def observe(reader, row, previous):
        seen.append(row["conversation_ref"])
        return expanded(reader, row, previous)

    monkeypatch.setattr(AnalysisGraphRecords, "_expand", observe)
    partition = account_ref(ACCOUNT)
    root = node_id(ACCOUNT, LONG, "m002")
    bounds = GraphTraversalBounds(account_ref=partition, start_time=FIRST, end_time=NOW,
        include_timeless=True, max_hops=1, max_results=3, max_visited=12, max_queue=8,
        max_edges_examined=7, wall_clock_ms=30000)
    persisted.stores.graph.neighborhood(partition, root, bounds=bounds, relations={GraphRelation.PRECEDES})
    assert len(set(seen)) == 1 and len(seen) < 20
