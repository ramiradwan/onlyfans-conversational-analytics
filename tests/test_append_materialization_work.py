"""Count old-message reconstruction across the complete append and staging path."""
from collections import Counter
from pathlib import Path
import subprocess
import sys

import pytest

from tests.continuous_analytics_fixture import ACCOUNT, NOW, advance, cleanup, cold_equal, insert_message
from tests.test_dominant_append_reuse import dominant_fixture

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.mark.parametrize('state', ['ordinary', 'rebuilt', 'restarted', 'restarted-with-other-publication'])
def test_append_build_and_staging_materialize_only_boundary_messages(tmp_path, monkeypatch, record_property, state):
    f = dominant_fixture(tmp_path)
    try:
        f.pipeline.project_account(ACCOUNT)
        if state.startswith('restarted'):
            from app.analytics.canonical_source import HistoryAnalyticsSource
            from app.analytics.factory import create_analytics_stores
            from app.analytics.pipeline import AnalyticsPipeline
            cleanup(f)
            f.source = HistoryAnalyticsSource(f.repositories.history)
            f.stores = create_analytics_stores('sqlite', projections_path=tmp_path/'analytics.sqlite3',
                activation=f.repositories.projection_activation,
                canonical_identity_reader=f.source.read_identity, retention_clock=lambda: NOW)
            f.pipeline = AnalyticsPipeline(f.source, projections=f.stores.projections,
                enrichment=f.pipeline.enrichment, clock=lambda: NOW)
            assert f.pipeline.prepare_questions(ACCOUNT, 1)
        if state == 'restarted-with-other-publication':
            from app.analytics.validation_receipt import content_stamp

            other = 'unrelated-append-account'
            with f.stores.database.read() as db:
                previous_stamp = content_stamp(db)
            with f.repositories.database.transaction() as db:
                db.execute('INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,?,?)',
                           (other, 1, NOW.isoformat()))
            f.pipeline.project_account(other)
            with f.stores.database.read() as db:
                assert content_stamp(db) != previous_stamp
        if state == 'rebuilt':
            f.pipeline.project_account(ACCOUNT, force=True)
        from app.analytics import graph_analysis_facts, graph_analysis_verification, sqlite_projection_store

        predecessor = f.stores.database.active_generation(ACCOUNT).generation_id
        predecessor_reads = []
        verify = sqlite_projection_store.recompute_generation

        def observe_verification(connection, generation, **kwargs):
            if generation == predecessor:
                predecessor_reads.append(generation)
            return verify(connection, generation, **kwargs)

        monkeypatch.setattr(sqlite_projection_store, "recompute_generation", observe_verification)
        staged = []
        encode = graph_analysis_facts.encode_fact

        def observe_encoding(item, digest):
            staged.append(item.enrichment.message_ref)
            return encode(item, digest)

        monkeypatch.setattr(graph_analysis_facts, 'encode_fact', observe_encoding)
        digests = []
        digest = graph_analysis_facts.AnalysisArtifact.projection_digest

        def observe_digest(artifact, *, check):
            digests.append(artifact.projection.projection_generation)
            return digest(artifact, check=check)

        monkeypatch.setattr(graph_analysis_facts.AnalysisArtifact, 'projection_digest', observe_digest)
        parsed = Counter()
        original = graph_analysis_facts.decode_fact
        def observe(*args, **kwargs):
            result = original(*args, **kwargs)
            parsed[result.enrichment.message_ref] += 1
            return result
        monkeypatch.setattr(graph_analysis_facts, 'decode_fact', observe)
        monkeypatch.setattr(graph_analysis_verification, 'decode_fact', observe)
        with f.repositories.database.transaction() as db:
            insert_message(db, 'chat-0', 'one-new-tail', NOW, 2)
            advance(db)
        candidate = f.pipeline.build_candidate(ACCOUNT)
        f.pipeline.publish_candidate(candidate)
        from app.analytics.opaque_refs import message_ref
        old = {message_ref(ACCOUNT, 'chat-0', f'dominant-{i}') for i in range(1024)}
        counts = {ref: number for ref, number in parsed.items() if ref in old}
        assert staged == [message_ref(ACCOUNT, 'chat-0', 'one-new-tail')], len(staged)
        assert len(digests) == 1
        record_property('old_model_builds', sum(counts.values()))
        record_property('distinct_old_messages', len(counts))
        assert sum(counts.values()) <= 2, dict(total=sum(counts.values()), distinct=len(counts))
        if state == "restarted":
            assert not predecessor_reads
        if state == 'restarted-with-other-publication':
            assert predecessor_reads == [predecessor]
        monkeypatch.setattr(graph_analysis_facts, 'decode_fact', original)
        monkeypatch.setattr(graph_analysis_verification, 'decode_fact', original)
        cold_equal(f, candidate.artifact())
    finally:
        cleanup(f)

@pytest.mark.parametrize(('size', 'deleted_position'), [(3, 1), (260, 258), (514, 1)])
def test_delete_encodes_suffix_and_removes_derived_records(tmp_path, monkeypatch, size, deleted_position):
    from app.analytics import graph_analysis_facts
    from app.analytics.graph_constructors import stable_node_id
    from app.analytics.opaque_refs import account_ref, message_ref
    from app.models.analytics import GraphNodeKind
    from app.persistence.retention import CreatorVaultRetention
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=2, messages=size)
    try:
        f.pipeline.project_account(ACCOUNT)
        deleted_key = f'm-0-{deleted_position}'
        doomed = message_ref(ACCOUNT, 'chat-0', deleted_key)
        partition = account_ref(ACCOUNT)
        node = stable_node_id(partition, GraphNodeKind.MESSAGE, doomed)
        assert f.stores.graph.get_node(partition, node) is not None

        encoded = []
        encode = graph_analysis_facts.encode_fact

        def observe(item, digest):
            encoded.append(item.enrichment.message_ref)
            return encode(item, digest)

        monkeypatch.setattr(graph_analysis_facts, 'encode_fact', observe)
        CreatorVaultRetention(f.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, deleted_key)
        assert f.stores.projections.get_artifact(ACCOUNT) is None
        result = f.pipeline.project_account(ACCOUNT).artifact
        assert f.stores.graph.get_node(partition, node) is None
        assert doomed not in {item.message_ref for item in result.projection.message_enrichments}
        assert all(node not in (edge.source_id, edge.target_id) for edge in result.edges)
        cold_equal(f, result)
        first_changed_block = deleted_position // graph_analysis_facts.BLOCK_MESSAGES * graph_analysis_facts.BLOCK_MESSAGES
        assert encoded == [message_ref(ACCOUNT, 'chat-0', f'm-0-{position}')
                           for position in range(first_changed_block, size) if position != deleted_position]
    finally:
        cleanup(f)


def test_reclaimed_prefix_block_is_encoded_again(tmp_path, monkeypatch):
    from app.analytics import graph_analysis_facts as facts
    from app.analytics.opaque_refs import account_ref
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=260)
    try:
        f.pipeline.project_account(ACCOUNT)
        store = f.stores.projections
        previous = store.database.active_generation(ACCOUNT).generation_id
        store.rollback_retention = 0
        with f.repositories.database.transaction() as db:
            insert_message(db, 'chat-0', 'new-tail', NOW, 2)
            advance(db)
        stage = store.stage_built_artifact
        encoded = []
        encode = facts.encode_fact

        def observe(item, digest):
            encoded.append(item.enrichment.message_ref)
            return encode(item, digest)

        def reclaim(artifact, **kwargs):
            prefix, = artifact.facts[0].reusable_blocks
            assert prefix[1] == facts.BLOCK_MESSAGES
            store._retire(previous, allow_active=True)
            assert store.collect_garbage(account_ref(ACCOUNT)) == 1
            with store.database.read() as db:
                assert db.execute('SELECT 1 FROM analysis_blocks WHERE digest=?', (prefix[0],)).fetchone() is None
            return stage(artifact, **kwargs)

        monkeypatch.setattr(facts, 'encode_fact', observe)
        monkeypatch.setattr(store, 'stage_built_artifact', reclaim)
        result = f.pipeline.project_account(ACCOUNT).artifact
        assert len(encoded) == len(set(encoded)) == 261
        cold_equal(f, result)
    finally:
        cleanup(f)


def test_cancelled_reuse_leaves_active_publication_intact(tmp_path, monkeypatch):
    from app.analytics.errors import ProjectionBuildCancelled
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path)
    try:
        expected = f.pipeline.project_account(ACCOUNT).artifact
        active = f.stores.database.active_generation(ACCOUNT).generation_id
        witness = f.repositories.projection_activation.get(active)
        cancelled = False

        def cancel_after_staging(stage, generation):
            nonlocal cancelled
            if stage == 'built':
                assert generation != active
                cancelled = True

        monkeypatch.setattr(f.stores.projections, 'crash_hook', cancel_after_staging)
        with pytest.raises(ProjectionBuildCancelled):
            f.pipeline.build_candidate(ACCOUNT, force=True, cancellation_check=lambda: cancelled)
        assert f.stores.database.active_generation(ACCOUNT).generation_id == active
        assert f.repositories.projection_activation.get(active) == witness
        assert f.stores.projections.get_artifact(ACCOUNT) == expected
    finally:
        cleanup(f)


@pytest.mark.parametrize('checkpoint', ['built', 'validated'])
def test_crashed_reuse_leaves_active_publication_intact(tmp_path, checkpoint):
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path)
    try:
        expected = f.pipeline.project_account(ACCOUNT).artifact
        active = f.stores.database.active_generation(ACCOUNT).generation_id
        witness = f.repositories.projection_activation.get(active)
        worker = Path(__file__).with_name('projection_crash_worker.py')
        result = subprocess.run(
            [sys.executable, str(worker), checkpoint, str(tmp_path / 'canonical.sqlite3'),
             str(tmp_path / 'analytics.sqlite3'), '--retained-analysis'],
            cwd=worker.parent.parent, timeout=15, check=False,
        )
        assert result.returncode == 91
        assert f.stores.database.active_generation(ACCOUNT).generation_id == active
        assert f.repositories.projection_activation.get(active) == witness
        assert f.stores.projections.get_artifact(ACCOUNT) == expected
    finally:
        cleanup(f)


def test_stage_independently_refuses_a_changed_fact(tmp_path, monkeypatch):
    from app.analytics import graph_analysis_facts
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path)
    try:
        f.pipeline.project_account(ACCOUNT)
        active = f.stores.database.active_generation(ACCOUNT).generation_id
        encode = graph_analysis_facts.encode_fact

        def corrupt(item, digest):
            row, mentions = encode(item, digest)
            return (*row[:4], row[4] + 1, *row[5:]), mentions

        monkeypatch.setattr(graph_analysis_facts, 'encode_fact', corrupt)
        with f.repositories.database.transaction() as db:
            insert_message(db, 'chat-0', 'new-tail', NOW, 2)
            advance(db)
        with pytest.raises(ValueError, match='analysis_generation_digest_invalid'):
            f.pipeline.build_candidate(ACCOUNT)
        assert f.stores.database.active_generation(ACCOUNT).generation_id == active
    finally:
        cleanup(f)
