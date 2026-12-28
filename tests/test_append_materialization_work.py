"""Count old-message reconstruction across the complete append and staging path."""
from collections import Counter
from pathlib import Path
from shutil import copyfile
import subprocess
import sys

import pytest

from tests.continuous_analytics_fixture import ACCOUNT, NOW, advance, cleanup, cold_equal, insert_message
from tests.test_dominant_append_reuse import dominant_fixture
from tests.kept_connections import connections_kept

pytestmark = [pytest.mark.ci_tier('integration')]


def test_update_detaches_metrics_without_recursive_copy(tmp_path, analytics_schema, monkeypatch):
    from app.models.analytics import ConversationMetrics
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "extra", NOW)
        copy = ConversationMetrics.model_copy
        def shallow_only(self, **kwargs):
            assert not kwargs.get("deep")
            return copy(self, **kwargs)

        monkeypatch.setattr(ConversationMetrics, "model_copy", shallow_only)
        stage = f.stores.projections.stage_built_artifact
        def verify(artifact, **kwargs):
            parent = f.stores.projections._active_analysis[3]
            for metric in artifact.projection.conversation_metrics:
                old = parent.by_ref[metric.conversation_ref]
                assert old is not metric
                for field, value in vars(old).items():
                    if isinstance(value, dict) or hasattr(value, "model_copy"):
                        assert getattr(metric, field) is not value
            return stage(artifact, **kwargs)

        monkeypatch.setattr(f.stores.projections, "stage_built_artifact", verify)
        f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
    finally:
        cleanup(f)


def test_failed_stats_roll_back_message_versions(tmp_path, analytics_schema, monkeypatch):
    from app.persistence.database import _TrackedConnection
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, schema=analytics_schema)
    try:
        execute = _TrackedConnection.execute
        def fail_stats(self, sql, *args):
            if "INSERT INTO graph_partition_stats" in sql:
                raise RuntimeError("stats_failure")
            return execute(self, sql, *args)
        monkeypatch.setattr(_TrackedConnection, "execute", fail_stats)
        with pytest.raises(RuntimeError, match="stats_failure"):
            f.pipeline.build_candidate(ACCOUNT)
        with f.stores.database.read() as db:
            assert db.execute("SELECT count(*) FROM analysis_messages").fetchone()[0] == 0
    finally:
        cleanup(f)


def test_update_reuses_connections_between_checks(tmp_path, analytics_schema, monkeypatch):
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, schema=analytics_schema)
    try:
        with connections_kept():
            f.pipeline.project_account(ACCOUNT)
            with f.repositories.database.transaction() as db:
                insert_message(db, "chat-0", "extra", NOW)
            counts = Counter()
            for store in (f.repositories.database, f.stores.database):
                def counted(*args, original=store.connect, **kwargs):
                    counts[original.__self__] += 1
                    return original(*args, **kwargs)
                monkeypatch.setattr(store, "connect", counted)
            f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
        # Only the graph writer and the concurrent heartbeat open a connection of their own.
        assert counts[f.repositories.database] == 0
        assert counts[f.stores.database] == 2
    finally:
        cleanup(f)


@pytest.mark.parametrize("change", ["edit", "leave", "enter", "insert", "header", "outside", "owned"])
def test_restart_checks_selected_inputs_without_change_triggers(tmp_path, analytics_schema, change):
    from datetime import timedelta
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=2, schema=analytics_schema, owned=change == "owned")
    try:
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "outside", NOW - timedelta(days=120))
        f.pipeline.project_account(ACCOUNT)
        with f.repositories.database.transaction() as db:
            def position():
                return tuple(db.execute("SELECT token,canonical_revision FROM analytics_source_tokens "
                                        "JOIN account_heads USING(creator_account_id)").fetchone())
            before = position()
            triggers = db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' "
                                  "AND tbl_name IN ('account_messages','account_chats') ORDER BY rowid").fetchall()
            for name, _ in triggers:
                db.execute(f'DROP TRIGGER "{name}"')
            if change == "insert":
                insert_message(db, "chat-0", "extra", NOW)
            elif change == "header":
                db.execute("UPDATE account_chats SET display_name='other'")
            elif change == "leave":
                db.execute("UPDATE account_messages SET is_deleted=1 WHERE message_id='m-0-0'")
            elif change == "enter":
                db.execute("UPDATE account_messages SET sent_at=? WHERE message_id='outside'", (NOW.isoformat(),))
            else:
                key = "outside" if change == "outside" else "m-0-0"
                db.execute("UPDATE account_messages SET text=text||'x' WHERE message_id=?", (key,))
            for _, ddl in triggers:
                db.execute(ddl)
            assert position() == before
    finally:
        cleanup(f)
    reopened = _reopen(tmp_path, NOW)
    try:
        assert (reopened.stores.database.active_generation(ACCOUNT) is not None) == (change == "outside")
    finally:
        cleanup(reopened)


def test_tracked_updates_bind_token_without_scanning(tmp_path, analytics_schema, monkeypatch):
    from app.analytics import source_snapshot
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        def unexpected(*args, **kwargs):
            pytest.fail("tracked updates must not scan the account")
        monkeypatch.setattr(source_snapshot, "scan_identity", unexpected)
        original = f.source.analytics_snapshot
        def bounded(*args, **kwargs):
            from dataclasses import replace
            return replace(original(*args, **kwargs), chat_ids=unexpected)
        monkeypatch.setattr(f.source, "analytics_snapshot", bounded)
        for change in ("append", "edit", "delete"):
            if change == "delete":
                from app.persistence.retention import CreatorVaultRetention
                CreatorVaultRetention(f.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, "extra")
            else:
                with f.repositories.database.transaction() as db:
                    if change == "append":
                        insert_message(db, "chat-0", "extra", NOW)
                    else:
                        db.execute("UPDATE account_messages SET text=text||'x' WHERE message_id='extra'")
            candidate = f.pipeline.build_candidate(ACCOUNT)
            assert candidate.source_identity_proof.identity == f.source.read_identity(ACCOUNT)
            f.pipeline.publish_candidate(candidate)
            assert f.pipeline.prepare_questions(ACCOUNT, candidate.source_revision)
    finally:
        cleanup(f)


def _assert_canonical(f, actual):
    from app.analytics.canonical_source import HistoryAnalyticsSource
    from tests.state_models.analytics_oracle import (
        assert_artifact_matches_canonical_semantics, context_for, expected_semantic_from_canonical,
    )
    raw = HistoryAnalyticsSource(f.repositories.history).account_read_model(ACCOUNT)
    context = context_for(ACCOUNT, raw, pipeline_revision=f.pipeline.pipeline_revision,
        pipeline_config_digest=f.pipeline.pipeline_config_digest,
        analyzer_provenance=tuple((a.analyzer_name, a.revision, a.config_digest)
            for a in f.pipeline.enrichment.provenance([])), evaluation_clock=f.clock.now, deterministic_seed=1)
    oracle = expected_semantic_from_canonical(ACCOUNT, raw, context)
    assert_artifact_matches_canonical_semantics(actual, oracle)
    cold_equal(f, actual)


@pytest.mark.parametrize("chats,size", [(4, 3), (1, 12)])
def test_row_publications_match_independent_rebuild(tmp_path, analytics_schema, chats, size):
    _compare_publications(tmp_path, analytics_schema, chats, size)


@pytest.mark.ci_tier("scale")
@pytest.mark.slow
@pytest.mark.parametrize("chats,size", [(12, 3), (1, 96)])
def test_scaled_row_publications_match_independent_rebuild(tmp_path, analytics_schema, chats, size):
    _compare_publications(tmp_path, analytics_schema, chats, size)


def _compare_publications(tmp_path, analytics_schema, chats, size):
    import random
    from datetime import timedelta
    from app.persistence.retention import CreatorVaultRetention
    from tests.continuous_analytics_fixture import make_fixture
    rng = random.Random(177 + chats)
    f = make_fixture(tmp_path, conversations=chats, messages=size, schema=analytics_schema)
    retention = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now)
    try:
        from app.services.insights_service import _analytics_update_from_projection
        windows = random.Random(421)
        def verify(force_roll=False):
            candidate = f.pipeline.build_candidate(ACCOUNT, force=force_roll)
            f.pipeline.publish_candidate(candidate)
            actual = f.stores.projections.get_artifact(ACCOUNT)
            _assert_canonical(f, actual)
            _assert_bindings(f)
            bounds = sorted(NOW - timedelta(minutes=windows.randrange(12 * 1440),
                                             microseconds=windows.randrange(1000000)) for _ in range(2))
            expected = _analytics_update_from_projection(actual.projection, *bounds)
            answer = f.stores.projections.published_read(ACCOUNT,
                lambda p, totals: _analytics_update_from_projection(p, *bounds, totals), summary=True)
            assert answer.model_dump(mode="json") == expected.model_dump(mode="json")

        with f.repositories.database.transaction() as db:
            for day in (88, 87):
                insert_message(db, 'chat-0', f'old-{day}', NOW - timedelta(days=day, hours=18), day)
            advance(db)
        verify()
        operations = ['append', 'edit', 'delete', 'expire'] * 2
        rng.shuffle(operations)
        for i, op in enumerate(operations):
            chat = rng.randrange(chats)
            if op == 'delete':
                retention.delete_message(ACCOUNT, f'm-{chat}-{i % size}')
            elif op == 'expire':
                f.clock.now += timedelta(days=1)
            else:
                with f.repositories.database.transaction() as db:
                    if op == 'append':
                        insert_message(db, f'chat-{chat}', f'extra-{i}', NOW, 20 + i)
                    else:
                        db.execute("UPDATE account_messages SET text=?,winning_source_seq=? WHERE message_id=?",
                                   ('Thanks', 100 + i, f'm-{chat}-0'))
                    advance(db)
            verify(op == 'expire')
        from app.persistence.backup import backup_canonical_database, backup_projections_database
        from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
        canonical, analytics = tmp_path / 'c.backup', tmp_path / 'p.backup'
        backup_canonical_database(f.repositories.database, canonical)
        backup_projections_database(f.stores.database, analytics)
        target = tmp_path / 'restored'
        restore_backup_pair_with_deletion_barriers(canonical, target / 'canonical.sqlite3',
            projections_backup=analytics, projections_destination=target / 'analytics.sqlite3', now=f.clock.now)
        cleanup(f)
        f = _reopen(target, f.clock.now)
        retention = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now)
        verify(True)
        if chats > 1:
            retention.delete_conversation(ACCOUNT, 'chat-0')
            verify()
        retention.delete_participant(ACCOUNT, 'synthetic-fan')
        verify()
    finally:
        cleanup(f)


@pytest.mark.parametrize("removal", ["expiry", "erasure", "retirement"])
def test_deleted_locator_ages_out_independently_of_publication(tmp_path, analytics_schema, removal):
    from datetime import timedelta
    from app.persistence.database import read_canonical_changes
    from app.persistence.retention import CreatorVaultRetention
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=1, schema=analytics_schema)
    database = f.repositories.database
    try:
        with database.transaction() as db:
            insert_message(db, "chat-0", "due", NOW - timedelta(days=30))
            locator, = db.execute("SELECT rowid FROM account_messages WHERE message_id='due'").fetchone()
        f.pipeline.project_account(ACCOUNT)
        with database.read() as db:
            start, _ = read_canonical_changes(db, ACCOUNT, None)
        retention = CreatorVaultRetention(database, clock=lambda: NOW)
        if removal == "expiry":
            assert retention.enforce(ACCOUNT) == ["due"]
        else:
            retention.delete_message(ACCOUNT, "due")
        with database.read() as db:
            assert not db.execute("SELECT 1 FROM account_messages WHERE rowid=?", (locator,)).fetchone()
            assert db.execute("SELECT 1 FROM canonical_change_record WHERE locator=?", (locator,)).fetchone()
            expected = read_canonical_changes(db, ACCOUNT, start)
        assert ("conversation", "chat-0") in expected[1]
        if removal == "retirement":
            f.clock.now += timedelta(days=61)
            assert f.stores.projections.enforce_retention(ACCOUNT)
        else:
            assert f.pipeline.project_account(ACCOUNT).changed
        with f.stores.database.read() as db:
            assert not db.execute("SELECT 1 FROM analysis_messages WHERE message_id='due'").fetchone()
        with database.transaction() as db:
            assert db.execute("SELECT 1 FROM canonical_change_record WHERE locator=?", (locator,)).fetchone()
            assert read_canonical_changes(db, ACCOUNT, start) == expected
            db.execute("INSERT INTO canonical_change_requests VALUES (?,'conversation','chat-0')", (ACCOUNT,))
            db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+20000 WHERE creator_account_id=?",
                       (ACCOUNT,))
        with database.read() as db:
            assert not db.execute("SELECT 1 FROM canonical_change_record WHERE locator=?", (locator,)).fetchone()
            assert read_canonical_changes(db, ACCOUNT, start)[1] == expected[1]
    finally:
        cleanup(f)


def test_publication_does_not_consume_late_or_earlier_locations(tmp_path, analytics_schema):
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=1, schema=analytics_schema)
    database = f.repositories.database
    try:
        f.pipeline.project_account(ACCOUNT)
        for batch in range(4):
            with database.transaction() as db:
                for i in range(25):
                    insert_message(db, "chat-0", f"extra-{batch}-{i}", NOW, 26 * batch + i)
            candidate = f.pipeline.build_candidate(ACCOUNT)
            with database.transaction() as db:
                insert_message(db, "chat-0", f"late-{batch}", NOW, 26 * batch + 25)
                latest = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            f.pipeline.publish_candidate(candidate)
            with database.read() as db:
                assert [tuple(row) for row in db.execute(
                    "SELECT locator,revision FROM canonical_change_record WHERE revision>?", (candidate.source_revision,)
                )] == [(latest, candidate.source_revision + 1)]
                assert db.execute("SELECT count(*) FROM canonical_change_record WHERE locator!='' AND revision=?",
                                  (candidate.source_revision,)).fetchone()[0] == 25
        cold_equal(f, f.pipeline.project_account(ACCOUNT).artifact)
        for _ in range(2):
            with database.transaction() as db:
                db.execute("INSERT INTO canonical_change_requests VALUES (?,'conversation','chat-0')", (ACCOUNT,))
                db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+20000 WHERE creator_account_id=?",
                           (ACCOUNT,))
        with database.read() as db:
            assert db.execute("SELECT count(*) FROM canonical_change_record").fetchone()[0] == 1
    finally:
        cleanup(f)


def test_point_changes_refuses_superseded_parent(tmp_path, analytics_schema):
    from app.analytics.graph_analysis_inputs import point_changes
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=1, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.stores.database.read() as db:
            previous = db.execute("SELECT * FROM projection_generations WHERE status='active'").fetchone()
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "extra", NOW, 2)
        candidate = f.pipeline.build_candidate(ACCOUNT)
        with f.source.build_snapshot():
            pinned = f.source.analytics_snapshot(ACCOUNT)
            f.pipeline.publish_candidate(candidate)
            assert point_changes(pinned, ACCOUNT, previous, lambda: None)[0]["chat-0"]
        with f.source.build_snapshot():
            current = f.source.analytics_snapshot(ACCOUNT)
            assert point_changes(current, ACCOUNT, previous, lambda: None) is None
    finally:
        cleanup(f)


def test_point_changes_refuses_a_current_publication_outside_retained_history(tmp_path, analytics_schema):
    from app.analytics.graph_analysis_inputs import point_changes
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=1, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.stores.database.read() as db:
            parent = db.execute("SELECT * FROM projection_generations WHERE status='active'").fetchone()
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "extra", NOW, 2)
        with f.source.build_snapshot():
            assert point_changes(f.source.analytics_snapshot(ACCOUNT), ACCOUNT, parent, lambda: None)[0]["chat-0"]
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "latest", NOW, 3)
            db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+20000 WHERE creator_account_id=?",
                       (ACCOUNT,))
        with f.source.build_snapshot():
            assert point_changes(f.source.analytics_snapshot(ACCOUNT), ACCOUNT, parent, lambda: None) is None
        cold_equal(f, f.pipeline.project_account(ACCOUNT).artifact)
    finally:
        cleanup(f)


def test_edit_moves_only_its_fact_across_equal_time_neighbours(tmp_path, analytics_schema):
    from tests.continuous_analytics_fixture import make_fixture
    f = make_fixture(tmp_path, conversations=1, messages=0, schema=analytics_schema)
    try:
        with f.repositories.database.transaction() as db:
            for i in range(10):
                insert_message(db, 'chat-0', f'tied-{9-i}', NOW, i)
            advance(db)
        _assert_canonical(f, f.pipeline.project_account(ACCOUNT).artifact)
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET winning_source_seq=11 WHERE message_id='tied-7'")
            advance(db)
        _assert_canonical(f, f.pipeline.project_account(ACCOUNT).artifact)
        with f.stores.database.read() as db:
            assert db.execute('SELECT count(*) FROM analysis_messages WHERE valid_to IS NULL').fetchone()[0] == 10
            assert db.execute('SELECT count(*) FROM analysis_messages WHERE valid_to IS NOT NULL').fetchone()[0] == 1
            assert not {'slot', 'source_ordinal', 'block_id'} & {r[1] for r in db.execute('PRAGMA table_info(analysis_messages)')}
    finally:
        cleanup(f)


@pytest.mark.parametrize('state', ['ordinary', 'rebuilt', 'restarted', 'restarted-with-other-publication'])
@pytest.mark.parametrize("size", [
    96,
    pytest.param(1024, marks=[pytest.mark.slow, pytest.mark.ci_tier("scale")]),
])
def test_append_build_and_staging_materialize_only_boundary_messages(
        tmp_path, monkeypatch, record_property, state, analytics_schema, size):
    f = dominant_fixture(tmp_path, analytics_schema, size=size)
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
        old = {message_ref(ACCOUNT, 'chat-0', f'dominant-{i}') for i in range(size)}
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

@pytest.mark.parametrize(('size', 'deleted_position'), [(3, 1), (260, 258), (32, 1)])
def test_delete_encodes_no_surviving_fact_and_removes_derived_records(
        tmp_path, analytics_schema, monkeypatch, size, deleted_position):
    _check_deletion(tmp_path, analytics_schema, monkeypatch, size, deleted_position)


@pytest.mark.ci_tier("scale")
@pytest.mark.slow
def test_scaled_early_deletion_preserves_surviving_facts(tmp_path, analytics_schema, monkeypatch):
    _check_deletion(tmp_path, analytics_schema, monkeypatch, 514, 1)


def _check_deletion(tmp_path, analytics_schema, monkeypatch, size, deleted_position):
    from app.analytics import graph_analysis_facts
    from app.analytics.graph_constructors import stable_node_id
    from app.analytics.opaque_refs import account_ref, message_ref
    from app.models.analytics import GraphNodeKind
    from app.persistence.retention import CreatorVaultRetention
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=2, messages=size, schema=analytics_schema)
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
        assert not encoded
        with f.stores.database.read() as db:
            key = graph_analysis_facts.binary(doomed)
            assert not db.execute('SELECT 1 FROM analysis_messages WHERE message_ref=?', (key,)).fetchone()
            assert not db.execute('SELECT 1 FROM analysis_relationships WHERE target=? OR predecessor=?',
                                  (key, key)).fetchone()
            for table in ('metrics', 'ranks'):
                assert not db.execute(f'SELECT 1 FROM analysis_{table} WHERE valid_to IS NOT NULL').fetchone()
            assert not db.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        cleanup(f)


def test_reclaimed_parent_rebuilds_rows(tmp_path, analytics_schema, monkeypatch):
    from app.analytics import graph_analysis_facts as facts
    from app.analytics.opaque_refs import account_ref
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=260, schema=analytics_schema)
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

        parents = []

        def reclaim(artifact, **kwargs):
            parents.append(artifact.changes.parent)
            if len(parents) == 2:
                assert artifact.changes.parent is None
                return stage(artifact, **kwargs)
            assert artifact.changes.parent == previous
            store._retire(previous, allow_active=True)
            assert store.collect_garbage(account_ref(ACCOUNT)) == 1
            with store.database.read() as db:
                assert db.execute('SELECT 1 FROM analysis_messages').fetchone() is None
            return stage(artifact, **kwargs)

        monkeypatch.setattr(facts, 'encode_fact', observe)
        monkeypatch.setattr(store, 'stage_built_artifact', reclaim)
        result = f.pipeline.project_account(ACCOUNT).artifact
        assert parents == [previous, None]
        assert len(encoded) == len(set(encoded)) == 261
        cold_equal(f, result)
    finally:
        cleanup(f)


def test_cancelled_reuse_leaves_active_publication_intact(tmp_path, analytics_schema, monkeypatch):
    from app.analytics.errors import ProjectionBuildCancelled
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, schema=analytics_schema)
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
def test_crashed_reuse_leaves_active_publication_intact(tmp_path, analytics_schema, checkpoint):
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, schema=analytics_schema)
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


def test_stage_independently_refuses_a_changed_fact(tmp_path, analytics_schema, monkeypatch):
    from app.analytics import graph_analysis_facts
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, schema=analytics_schema)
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


def _reopen(directory, now):
    from app.analytics.canonical_source import HistoryAnalyticsSource
    from app.analytics.factory import create_analytics_stores
    from app.analytics.pipeline import AnalyticsPipeline
    from app.persistence.factory import create_canonical_repositories
    from types import SimpleNamespace
    repositories = create_canonical_repositories("sqlite", canonical_path=directory/'canonical.sqlite3')
    source = HistoryAnalyticsSource(repositories.history)
    clock = SimpleNamespace(now=now)
    stores = create_analytics_stores('sqlite', projections_path=directory/'analytics.sqlite3',
        activation=repositories.projection_activation, canonical_identity_reader=source.read_identity,
        retention_clock=lambda: clock.now)
    pipeline = AnalyticsPipeline(source, projections=stores.projections, clock=lambda: clock.now)
    return SimpleNamespace(pipeline=pipeline, repositories=repositories, source=source,
                           stores=stores, clock=clock)


def _assert_bindings(f):
    from app.analytics.canonical_source import _EVIDENCE_COLUMNS, _EVIDENCE_TABLES, _transaction_message
    from app.analytics.evidence_contracts import EvidenceLocation
    from app.analytics.graph_analysis_facts import binary
    from app.analytics.opaque_refs import conversation_ref, message_ref
    from app.analytics.query_facts import imported_history_kind
    from app.analytics.source_coverage import AcquisitionCoverage
    import json
    from datetime import datetime
    with f.repositories.database.read() as canonical, f.stores.database.read() as db:
        generation = f.stores.database.active_generation(ACCOUNT).generation_id
        expected, coverage = {}, {}
        cutoff = f.pipeline._build_cutoff()
        for row in canonical.execute(f"""SELECT {_EVIDENCE_COLUMNS},m.chat_id,m.message_id,m.rowid,m.event_kind_json
                FROM {_EVIDENCE_TABLES} WHERE m.creator_account_id=? AND m.is_deleted=0 AND c.is_deleted=0""",
                (ACCOUNT,)):
            chat, key, locator, kind = tuple(row)[9:]
            if datetime.fromisoformat(row[2]) <= cutoff or imported_history_kind(kind, chat) == "system":
                continue
            source = _transaction_message(ACCOUNT, EvidenceLocation(conversation_id=chat, message_id=key), row)
            expected[binary(message_ref(ACCOUNT, chat, key))] = (
                locator, source.reference().source_version_digest, row[7], row[8], key)
            if chat not in coverage:
                value = AcquisitionCoverage(canonical, ACCOUNT).conversation(chat)
                if value:
                    value.pop("generation_id")
                coverage[chat] = value
        observed = {ref: (*json.loads(question)[2:], epoch, seq, key)
                    for ref, question, epoch, seq, key in db.execute("""SELECT message_ref,question,
                        stream_epoch,source_seq,message_id FROM selected_analysis_messages
                        WHERE generation_id=?""", (generation,))}
        assert observed == expected
        assert {k: json.loads(v) for k, v in db.execute(
            "SELECT conversation_ref,coverage FROM selected_analysis_metrics WHERE generation_id=?", (generation,))
        } == {binary(conversation_ref(ACCOUNT, k)): v for k, v in coverage.items()}


@pytest.fixture(scope="module")
def publication_seed(tmp_path_factory, analytics_schema):
    from tests.continuous_analytics_fixture import make_fixture
    root = tmp_path_factory.mktemp('publication-seed')
    f = make_fixture(root, conversations=2, messages=3, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        first = f.stores.database.active_generation(ACCOUNT).generation_id
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET winning_stream_epoch=3 WHERE message_id='m-0-0'")
            advance(db)
        old = f.pipeline.project_account(ACCOUNT).artifact
    finally:
        cleanup(f)
    paths = (f.repositories.database.path, f.repositories.projection_database.path, f.stores.database.path)
    assert all(not path.with_name(path.name + "-wal").exists() for path in paths)
    return paths, first, old


@pytest.mark.parametrize('point', ['built', 'summary_write', 'verification_summary', 'verification_receipt',
                                   'verification_retry', 'activation_receipt', 'verification_snapshot',
                                   'verification_intervals', 'verification_components', 'verification_complete',
                                   'verification_locked', 'validated', 'canonical_intent_reserved', 'intent_reserved',
                                   'canonical_completed', 'activated', 'collected'])
def test_stop_and_reopen_row_selection_twice(tmp_path, point, publication_seed):
    paths, first, old = publication_seed
    for path in paths:
        copyfile(path, tmp_path / path.name)
    worker = Path(__file__).with_name('projection_crash_worker.py')
    result = subprocess.run([sys.executable, str(worker), point, str(tmp_path/'canonical.sqlite3'),
        str(tmp_path/'analytics.sqlite3'), '--retained-analysis', '--append-after-open'], cwd=worker.parent.parent,
        timeout=30, check=False)
    assert result.returncode == 91
    for attempt in range(2):
        f = _reopen(tmp_path, NOW)
        try:
            visible = f.stores.projections.get_artifact(ACCOUNT)
            if visible is not None:
                if point in ("activation_receipt", "activated", "collected") or attempt:
                    assert visible != old
                if (point in ("built", "validated", "summary_write") or point.startswith("verification_")) and not attempt:
                    assert visible == old
                if visible != old:
                    active = f.stores.database.active_generation(ACCOUNT).generation_id
                    witness = f.repositories.projection_activation.get(active)
                    assert witness is not None and witness.state == "completed"
            if point == "collected":
                with f.stores.database.read() as db:
                    assert not db.execute("SELECT 1 FROM analysis_publications WHERE generation_id=?",
                                          (first,)).fetchone()
            if attempt:
                assert visible is not None
            else:
                if point in ("verification_receipt", "verification_retry"):
                    # These interruptions precede the worker's first write.
                    assert visible == old
                    with f.repositories.database.transaction() as db:
                        insert_message(db, 'chat-0', 'new', NOW, 20)
                        advance(db)
                f.pipeline.project_account(ACCOUNT)
            recovered = f.stores.projections.get_artifact(ACCOUNT)
            if visible is not None and visible != old:
                assert visible == recovered
            _assert_canonical(f, recovered)
            _assert_bindings(f)
        finally:
            cleanup(f)


def test_interval_pin_before_activation_and_after_collection(tmp_path, analytics_schema):
    from tests.continuous_analytics_fixture import make_fixture
    from app.persistence import sqlite_api
    from app.analytics.opaque_refs import account_ref
    f = make_fixture(tmp_path, conversations=1, messages=4, schema=analytics_schema)
    try:
        store = f.stores.projections
        f.pipeline.project_account(ACCOUNT)
        first = f.stores.database.active_generation(ACCOUNT).generation_id
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET winning_stream_epoch=2 WHERE message_id='m-0-0'")
            advance(db)
        candidate = f.pipeline.build_candidate(ACCOUNT)
        second = candidate.staged_generation_id

        def read_epoch(db, gen):
            return db.execute("""SELECT stream_epoch FROM selected_analysis_messages
                WHERE generation_id=? AND message_id='m-0-0'""", (gen,)).fetchall()

        with f.stores.database.read() as db:
            assert [r[0] for r in read_epoch(db, first)] == [1]
            assert [r[0] for r in read_epoch(db, second)] == [2]
            assert db.execute('SELECT count(*) FROM analysis_messages WHERE valid_to IS NULL').fetchone()[0] == 4
        f.pipeline.publish_candidate(candidate)
        assert store.collect_garbage(account_ref(ACCOUNT)) == 0
        with f.stores.database.read() as db:
            assert [r[0] for r in read_epoch(db, first)] == [1]
            assert [r[0] for r in read_epoch(db, second)] == [2]
            with pytest.raises(sqlite_api.IntegrityError, match='analysis_content_referenced'):
                db.execute("DELETE FROM analysis_messages WHERE valid_to IS NOT NULL")
        store.rollback_retention = 0
        assert store.collect_garbage(account_ref(ACCOUNT)) == 1
        with f.stores.database.read() as db:
            assert not read_epoch(db, first)
            assert [r[0] for r in read_epoch(db, second)] == [2]
            assert not db.execute("SELECT 1 FROM analysis_messages WHERE valid_to IS NOT NULL").fetchone()
        _assert_canonical(f, store.get_artifact(ACCOUNT))
    finally:
        cleanup(f)


def test_exact_response_ranks_future_and_empty(tmp_path, analytics_schema):
    from datetime import datetime, timedelta, timezone
    from app.analytics.graph_analysis_versions import prefixes, ticks
    from tests.continuous_analytics_fixture import make_fixture
    maximum = ticks(datetime.min.replace(tzinfo=timezone.utc), datetime.max.replace(tzinfo=timezone.utc))
    assert list(prefixes(maximum))[-1] == (10, maximum)
    with pytest.raises(ValueError):
        list(prefixes(1 << 60))
    f = make_fixture(tmp_path, conversations=2, messages=0, schema=analytics_schema)
    try:
        _assert_canonical(f, f.pipeline.project_account(ACCOUNT).artifact)
        with f.repositories.database.transaction() as db:
            for i, times in enumerate(((0, 1, 2, 4), (0, 1, 5, 6))):
                for seq, micros in enumerate(times):
                    insert_message(db, f'chat-{i}', f'half-{i}-{seq}', NOW+timedelta(microseconds=micros), seq)
            advance(db)
        result = f.pipeline.project_account(ACCOUNT).artifact
        _assert_canonical(f, result)
        assert result.projection.conversation_metrics[0].median_response_seconds == round((.000001 + .000002)/2, 6)
        # Rounding per conversation changes the creator result by one microsecond.
        assert result.projection.creator_metrics.average_response_seconds == .000002
        assert round(5 / 4_000_000, 6) == .000001
        with f.stores.database.transaction() as db:
            db.execute("DROP TRIGGER analysis_ranks_immutable")
            db.execute("UPDATE analysis_ranks SET samples=samples+1 WHERE level=0")
            from app.analytics.sqlite_projection_store import recompute_generation
            with pytest.raises(ValueError, match="analysis_rank_invalid"):
                recompute_generation(db, db.execute(
                    "SELECT generation_id FROM projection_generations WHERE status='active'").fetchone()[0])
    finally:
        cleanup(f)


@pytest.mark.ci_tier("scale")
@pytest.mark.slow
@pytest.mark.parametrize("chats,size", [(500, 10), (1, 4096)])
def test_large_publication_matches_rebuild(tmp_path, analytics_schema, chats, size):
    from app.persistence.retention import CreatorVaultRetention
    from tests.continuous_analytics_fixture import make_fixture
    f = make_fixture(tmp_path, conversations=chats, messages=size, schema=analytics_schema)
    try:
        _assert_canonical(f, f.pipeline.project_account(ACCOUNT).artifact)
        CreatorVaultRetention(f.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, "m-0-1")
        _assert_canonical(f, f.pipeline.project_account(ACCOUNT).artifact)
        _assert_bindings(f)
    finally:
        cleanup(f)

def test_reordered_run_updates_only_adjacent_contributions(tmp_path, analytics_schema):
    from datetime import timedelta
    from tests.continuous_analytics_fixture import make_fixture
    f = make_fixture(tmp_path, conversations=1, messages=0, schema=analytics_schema)
    try:
        with f.repositories.database.transaction() as db:
            for i, sequence in enumerate((0, 2, 4, 5, 6, 7)):
                insert_message(db, 'chat-0', f'run-{i}', NOW + timedelta(seconds=i), sequence)
            advance(db)
        _assert_canonical(f, f.pipeline.project_account(ACCOUNT).artifact)
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET sent_at=? WHERE message_id='run-3'",
                       ((NOW + timedelta(seconds=8)).isoformat(),))
            advance(db)
        result = f.pipeline.project_account(ACCOUNT).artifact
        _assert_canonical(f, result)
        with f.stores.database.read() as db:
            assert db.execute("SELECT count(*) FROM analysis_messages WHERE valid_to IS NOT NULL").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM analysis_relationships WHERE valid_to IS NOT NULL").fetchone()[0] == 2
            assert db.execute("SELECT response_ticks FROM analysis_metrics WHERE valid_to IS NULL").fetchone()[0] == '1000000'
        metric, = result.projection.conversation_metrics
        assert (metric.turn_count, metric.response_opportunity_count, metric.responded_count) == (2, 1, 1)
    finally:
        cleanup(f)

@pytest.fixture
def ingestion_store(tmp_path, analytics_schema):
    for path in analytics_schema:
        copyfile(path, tmp_path / path.name)
    f = _reopen(tmp_path, NOW)
    try:
        yield f
    finally:
        cleanup(f)


@pytest.mark.parametrize("removal", ["delete", "expiry"])
def test_collect_deleted_version_in_gap_between_publications(ingestion_store, removal):
    from datetime import timedelta
    from app.analytics.errors import ProjectionUnavailable
    from app.persistence.retention import CreatorVaultRetention
    from tests.test_findings_erasure import resources
    from tests.test_projection_v2 import chat, commit_message_delta, commit_seed, raw_message

    f = ingestion_store
    store = f.stores.projections
    target = raw_message("later", "chat-0") | dict(sent_at=(NOW - timedelta(days=2)).isoformat())
    answer = raw_message("reply", "chat-0") | dict(sent_at=NOW.isoformat(), direction="outbound")
    key = commit_seed(f.repositories, account_id=ACCOUNT, chats=[chat("chat-0")], messages=[answer])
    f.pipeline.project_account(ACCOUNT)
    older = f.pipeline.build_candidate(ACCOUNT, force=True)
    try:
        commit_message_delta(f.repositories, key, sequence=1, origin="passive", message=target)
        f.pipeline.project_account(ACCOUNT)
        with f.stores.database.read() as db:
            assert db.execute("SELECT 1 FROM analysis_messages WHERE message_id=?",
                              (target["message_id"],)).fetchone()
            assert db.execute("SELECT count(*) FROM analysis_ranks").fetchone()[0] == 11

        def remove(_):
            if removal == "expiry":
                f.clock.now = NOW + timedelta(days=88)
                assert store.enforce_retention(ACCOUNT)
            else:
                CreatorVaultRetention(f.repositories.database, clock=lambda: NOW).delete_message(
                    ACCOUNT, target["message_id"])
                _, operations, service = resources(f)
                service.reconcile(ACCOUNT)
                assert operations.target(ACCOUNT, pending_only=True) is None
            f.pipeline.project_account(ACCOUNT, force=True)

        with pytest.raises(ProjectionUnavailable):
            store.published_read(ACCOUNT, remove)
        result = f.pipeline.project_account(ACCOUNT, force=True).artifact
        cold_equal(f, result)
        with f.stores.database.read() as db:
            assert db.execute("SELECT 1 FROM projection_generations WHERE generation_id=? AND status='validated'",
                              (older.staged_generation_id,)).fetchone()
            assert db.execute("SELECT count(*) FROM selected_analysis_messages WHERE generation_id=?",
                              (older.staged_generation_id,)).fetchone()[0] == 1
            orphans = {family: db.execute(f"""SELECT count(*) FROM analysis_{family} AS r
                WHERE NOT EXISTS (SELECT 1 FROM selected_analysis_{family} AS s WHERE s.row_id=r.row_id)
                """).fetchone()[0] for family in ("messages", "relationships", "metrics", "ranks")}
            assert not any(orphans.values()), orphans
            # A later publication can reuse a deleted integer row ID.
            assert not db.execute("SELECT 1 FROM analysis_messages WHERE message_id=?",
                                  (target["message_id"],)).fetchone()
            for table in ("mentions", "lookup"):
                assert not db.execute(f"SELECT fact_id FROM analysis_{table} "
                                      "EXCEPT SELECT row_id FROM selected_analysis_messages").fetchone()
            assert not db.execute("PRAGMA foreign_key_check").fetchone()
    finally:
        f.pipeline.discard_candidate(older)


@pytest.mark.parametrize("append", [False, True], ids=["snapshot", "append"])
def test_fractional_utc_order_matches_rebuild(ingestion_store, append):
    from datetime import timedelta
    from tests.test_projection_v2 import commit_message_delta, commit_seed, raw_message

    f = ingestion_store
    first = raw_message("whole") | dict(sent_at=NOW.isoformat().replace("+00:00", "Z"))
    later = raw_message("fraction") | dict(direction="outbound",
        sent_at=(NOW + timedelta(microseconds=1)).isoformat().replace("+00:00", "Z"))
    key = commit_seed(f.repositories, account_id=ACCOUNT, messages=[first] if append else [first, later])
    if append:
        f.pipeline.project_account(ACCOUNT)
        commit_message_delta(f.repositories, key, sequence=1, origin="passive", message=later)
    with f.repositories.database.read() as db:
        stamps = [r[0] for r in db.execute("SELECT sent_at FROM account_messages ORDER BY sent_at")]
        assert stamps == [later["sent_at"], first["sent_at"]]
    for rebuild in (False, True):
        candidate = f.pipeline.build_candidate(ACCOUNT, full_rebuild=rebuild)
        f.pipeline.publish_candidate(candidate)
        actual = f.stores.projections.get_artifact(ACCOUNT)
        assert [m.sent_at for m in actual.projection.message_enrichments] == [NOW, NOW + timedelta(microseconds=1)]
        cold_equal(f, actual)
        _assert_bindings(f)


@pytest.mark.parametrize("family", ["messages", "relationships", "metrics", "ranks", "minutes"])
def test_empty_basis_cannot_publish_unclosed_rows(tmp_path, analytics_schema, monkeypatch, family):
    from datetime import timedelta
    from app.persistence.database import _TrackedConnection
    from tests.continuous_analytics_fixture import make_fixture

    size = 68 if family == "minutes" else 2
    f = make_fixture(tmp_path, conversations=1, messages=size, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        pinned = f.pipeline.build_candidate(ACCOUNT, force=True)
        try:
            f.clock.now += timedelta(days=91)
            assert f.stores.projections.enforce_retention(ACCOUNT)
            with f.stores.database.read() as db:
                assert db.execute("SELECT count(*) FROM analysis_messages WHERE valid_to IS NULL").fetchone()[0] == size
            execute = _TrackedConnection.execute
            omitted = []

            def omit_closure(db, sql, *args, **kwargs):
                if family == "minutes" and not omitted and "INSERT INTO analysis_minutes VALUES (?,?,?,?,?,NULL)" in sql:
                    omitted.append(True)
                    return None
                if f"INSERT INTO analysis_closures SELECT ?,?,row_id FROM analysis_{family}" in sql:
                    omitted.append(True)
                    sql += " AND 0"
                return execute(db, sql, *args, **kwargs)

            with monkeypatch.context() as fault:
                fault.setattr(_TrackedConnection, "execute", omit_closure)
                try:
                    candidate = f.pipeline.build_candidate(ACCOUNT, force=True)
                    f.pipeline.publish_candidate(candidate)
                except ValueError as exc:
                    assert str(exc) == "analysis_incomplete_replacement"
                else:
                    with f.stores.database.read() as db:
                        returned = db.execute(f"""SELECT count(*) FROM selected_analysis_{family}
                            WHERE generation_id=?""", (candidate.staged_generation_id,)).fetchone()[0]
                    pytest.fail(f"published with {returned} expired {family}")
                assert omitted == [True]
            f.pipeline.project_account(ACCOUNT, force=True)
            assert not f.stores.projections.get_artifact(ACCOUNT).projection.message_enrichments
        finally:
            f.pipeline.discard_candidate(pinned)
    finally:
        cleanup(f)


def test_publication_checks_only_inserted_facts(tmp_path, analytics_schema, monkeypatch):
    from app.analytics import graph_analysis_verification as verification
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=3, messages=12, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        decoded = []
        decode = verification.fact_values

        def observe(*args):
            result = decode(*args)
            decoded.append(result.enrichment.message_ref)
            return result

        monkeypatch.setattr(verification, "fact_values", observe)
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "extra", NOW, 20)
            advance(db)
        candidate = f.pipeline.build_candidate(ACCOUNT)
        f.pipeline.publish_candidate(candidate)
        assert len(decoded) == 1
        cold_equal(f, candidate.artifact())
    finally:
        cleanup(f)


def test_participant_timeline_orders_fraction_after_whole_second(tmp_path, analytics_schema):
    from datetime import timedelta
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=2, messages=0, schema=analytics_schema)
    try:
        with f.repositories.database.transaction() as db:
            for i in range(2):
                at = NOW - timedelta(seconds=2) + timedelta(microseconds=i)
                insert_message(db, f"chat-{i}", f"m{i}", at, i)
            advance(db)
        _assert_canonical(f, f.pipeline.project_account(ACCOUNT).artifact)
    finally:
        cleanup(f)


@pytest.mark.parametrize("operation", ["remove", "move"])
def test_order_change_leaves_the_suffix_alone(tmp_path, analytics_schema, monkeypatch, operation):
    from datetime import timedelta
    from app.analytics import graph_analysis_facts as facts, sqlite_projection_store as storage
    from app.analytics.opaque_refs import message_ref
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=132, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.repositories.database.transaction() as db:
            if operation == "remove":
                db.execute("DELETE FROM account_messages WHERE message_id='m-0-0'")
            else:
                db.execute("UPDATE account_messages SET sent_at=? WHERE message_id='m-0-0'",
                           ((NOW - timedelta(days=8, minutes=-90, seconds=-1)).isoformat(),))
            advance(db)
        visited, paths = set(), []
        build, verify = facts.message_records, storage.recompute_generation

        def observe(account, item, *args, **kwargs):
            visited.add(item.enrichment.message_ref)
            return build(account, item, *args, **kwargs)

        def recompute(*args, **kwargs):
            paths.append(bool(kwargs.get("analysis_parent")))
            return verify(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(facts, "message_records", observe)
            mp.setattr(storage, "recompute_generation", recompute)
            f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
        assert paths == [True]
        allowed = {message_ref(ACCOUNT, "chat-0", f"m-0-{i}") for i in (0, 1, 90, 91)}
        assert not visited - allowed, len(visited - allowed)
        actual = f.stores.projections.get_artifact(ACCOUNT)
        assert all("source_ordinal" not in node.properties for node in actual.nodes)
        assert all(edge.sequence is None for edge in actual.edges)
        assert all("source_ordinal" not in m.model_dump() for m in actual.projection.message_enrichments)
        _assert_canonical(f, actual)
        _assert_bindings(f)
    finally:
        cleanup(f)


@pytest.mark.parametrize("size", [4, 64])
def test_minute_move_with_unchanged_metrics(tmp_path, analytics_schema, monkeypatch, size):
    from datetime import timedelta
    from app.analytics import graph_analysis_inputs, sqlite_projection_store as storage
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=0, schema=analytics_schema)
    start = NOW - timedelta(hours=1)
    try:
        with f.repositories.database.transaction() as db:
            for i, minute in enumerate([0] * (size - 3) + [5, 7, 9]):
                insert_message(db, "chat-0", f"m-{i}", start + timedelta(minutes=minute), 2*i)
            advance(db)
        before = f.pipeline.project_account(ACCOUNT).artifact.projection.conversation_metrics
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET sent_at=? WHERE message_id=?",
                       ((start + timedelta(minutes=8)).isoformat(), f"m-{size-2}"))
            advance(db)
        paths = []
        verify = storage.recompute_generation

        def recompute(*args, **kwargs):
            paths.append(bool(kwargs.get("analysis_parent")))
            return verify(*args, **kwargs)

        with monkeypatch.context() as mp:
            # Exercise the complete-conversation planner even with a long parent.
            mp.setattr(graph_analysis_inputs, "point_edit", lambda *args: None)
            mp.setattr(storage, "recompute_generation", recompute)
            candidate = f.pipeline.build_candidate(ACCOUNT)
            if size == 64:
                with f.stores.database.read() as db:
                    changes = [tuple(row) for row in db.execute("""SELECT minute,bucket IS NOT NULL
                        FROM analysis_minutes WHERE valid_from=valid_to ORDER BY minute""")]
                assert changes == [((start + timedelta(minutes=m)).isoformat()[:16], m == 8) for m in (7, 8)]
            f.pipeline.publish_candidate(candidate)
        assert paths == [True]
        actual = candidate.artifact()
        assert actual.projection.conversation_metrics == before
        cold_equal(f, actual)

        def counts(projection, totals):
            def at(minute):
                instant = start + timedelta(minutes=minute)
                return totals(projection.window.model_copy(update={"start": instant, "end": instant})).count
            return at(7), at(8)

        assert f.stores.projections.published_read(ACCOUNT, counts, summary=True) == (0, 1)
    finally:
        cleanup(f)


def test_long_summary_is_compact_and_partial_windows_match(tmp_path, analytics_schema):
    from dataclasses import replace
    from datetime import timedelta
    from app.analytics import summary_buckets
    from app.analytics.opaque_refs import conversation_ref
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=1, messages=96, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        for i in range(2):
            with f.stores.database.read() as db:
                raw, = db.execute("SELECT summary FROM analysis_metrics WHERE valid_to IS NULL").fetchone()
                assert len(raw) < 100
            def compare(projection, totals):
                from app.analytics.graph_analysis_facts import binary
                parent = f.stores.projections._active_analysis[3]
                chat = binary(conversation_ref(ACCOUNT, "chat-0"))
                expected = summary_buckets.verified_summary(item.enrichment for item, _ in parent.rows[chat])
                for offset in (0, 15, 51):
                    start = projection.window.start + timedelta(minutes=offset, microseconds=1)
                    window = projection.window.model_copy(update={
                        "start": start, "end": start + timedelta(minutes=30, seconds=17)})
                    with f.stores.database.read() as db:
                        generation, = db.execute("SELECT generation_id FROM analysis_publications "
                                                 "WHERE published=1 ORDER BY seq DESC LIMIT 1").fetchone()
                        assert replace(totals(window), conversations=None) == summary_buckets.read(
                            db, generation, ACCOUNT, [(chat, expected)], window)
                return True
            assert f.stores.projections.published_read(ACCOUNT, compare, summary=True)
            with f.repositories.database.transaction() as db:
                insert_message(db, "chat-0", f"extra-{i}", NOW - timedelta(days=8, minutes=-16, seconds=-19), 110+i)
                advance(db)
            candidate = f.pipeline.build_candidate(ACCOUNT)
            f.pipeline.publish_candidate(candidate)
            cold_equal(f, candidate.artifact())
    finally:
        cleanup(f)


def test_minute_versions_follow_publication_pins_and_erasure(tmp_path, analytics_schema):
    from datetime import timedelta
    from app.persistence import sqlite_api as sqlite3
    from tests.continuous_analytics_fixture import make_fixture
    from tests.test_analysis_facts import temporary_changes

    f = make_fixture(tmp_path, conversations=1, messages=68, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.stores.database.read() as db:
            first, = db.execute("SELECT generation_id FROM analysis_publications").fetchone()
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET is_deleted=1 WHERE message_id='m-0-0'")
            insert_message(db, "chat-0", "extra", NOW - timedelta(days=8) + timedelta(seconds=75), 71)
            advance(db)
        candidate = f.pipeline.build_candidate(ACCOUNT)

        def rows(db, generation):
            return dict(db.execute("SELECT minute,bucket FROM selected_analysis_minutes WHERE generation_id=?",
                                   (generation,)))

        with f.stores.database.read() as db:
            second, = db.execute("SELECT generation_id FROM analysis_publications WHERE published=0").fetchone()
            before, after = rows(db, first), rows(db, second)
            assert len(before) == 68 and len(after) == 67 and before != after
            assert db.execute("SELECT count(*) FROM analysis_minutes WHERE valid_to=valid_from").fetchone()[0] == 2
        f.pipeline.publish_candidate(candidate)
        cold_equal(f, candidate.artifact())
        with temporary_changes(f) as db:
            assert rows(db, first) == before and rows(db, second) == after
            with pytest.raises(sqlite3.IntegrityError, match="analysis_content_referenced"):
                db.execute("DELETE FROM analysis_minutes")
            db.execute("DELETE FROM projection_generations WHERE generation_id=?", (first,))
            assert rows(db, second) == after
            assert db.execute("SELECT count(*) FROM analysis_minutes").fetchone()[0] == 67
            db.execute("UPDATE projection_generations SET status='retired' WHERE generation_id=?", (second,))
            db.execute("DELETE FROM projection_generations WHERE generation_id=?", (second,))
            assert not db.execute("SELECT 1 FROM analysis_minutes").fetchone()
    finally:
        cleanup(f)


def test_update_defers_carried_metric_copies_and_reuses_order(tmp_path, analytics_schema, monkeypatch):
    from app.analytics import graph_analysis_delta, graph_analysis_reuse, graph_analysis_versions
    from app.analytics import graph_analysis_verification, metrics
    from app.analytics.opaque_refs import conversation_ref
    from tests.continuous_analytics_fixture import make_fixture

    f = make_fixture(tmp_path, conversations=12, schema=analytics_schema)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "extra", NOW)
            advance(db)
        copies, sorts = [], []
        detach = graph_analysis_versions.detached_metrics

        def record(value):
            copies.append(value.conversation_ref)
            return detach(value)

        def ordered(values, **kwargs):
            result = sorted(values, **kwargs)
            if len(result) == 12:
                sorts.append(result)
            return result

        monkeypatch.setattr(graph_analysis_versions, "detached_metrics", record)
        for module in (graph_analysis_reuse, graph_analysis_delta, graph_analysis_verification, metrics):
            monkeypatch.setattr(module, "sorted", ordered, raising=False)
        candidate = f.pipeline.build_candidate(ACCOUNT)
        assert copies == [conversation_ref(ACCOUNT, 'chat-0')]
        assert not sorts
        f.pipeline.publish_candidate(candidate)
        cold_equal(f, candidate.artifact())
    finally:
        cleanup(f)
