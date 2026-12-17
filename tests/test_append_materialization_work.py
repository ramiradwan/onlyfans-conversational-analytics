"""Count old-message reconstruction across the complete append and staging path."""
from collections import Counter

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
