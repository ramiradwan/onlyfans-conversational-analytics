"""Keep bounded question verification available after a long publication."""

from unittest.mock import Mock

import pytest

from app.analytics.query_execution import QuestionBudget, QuestionLimits
from tests.continuous_analytics_fixture import ACCOUNT, make_fixture, cleanup

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.mark.parametrize('expire_at_completion', [True, False])
def test_publication_across_trigger_recheck_uses_no_scan(tmp_path, monkeypatch, expire_at_completion):
    from app.analytics import source_snapshot

    f = make_fixture(tmp_path)
    now = [0.0]
    monkeypatch.setattr(f.source._tokens, '_clock', lambda: now[0])
    scan = Mock(wraps=source_snapshot.scan_identity)
    monkeypatch.setattr(source_snapshot, 'scan_identity', scan)

    def expire(phase, _):
        if expire_at_completion and phase == 'canonical_completed':
            now[0] = 61.0

    try:
        candidate = f.pipeline.build_candidate(ACCOUNT)
        assert scan.call_count == 0
        now[0] = 59.0
        f.stores.projections.crash_hook = expire
        assert f.pipeline.publish_candidate(candidate).changed
        assert scan.call_count == 0
        now[0] = 61.0
        with f.source.open_question_scope(ACCOUNT, QuestionBudget(QuestionLimits(max_records=2))) as scope:
            assert scope.identity.content_digest == candidate.canonical_content_digest
        assert scan.call_count == 0
    finally:
        cleanup(f)


def test_post_publication_edit_cannot_keep_the_old_identity(tmp_path, monkeypatch):
    f = make_fixture(tmp_path)
    publish = f.stores.projections.publish_generation

    def mutate_after_publication(*args, **kwargs):
        result = publish(*args, **kwargs)
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='Changed after publication'")
        return result

    monkeypatch.setattr(f.stores.projections, 'publish_generation', mutate_after_publication)
    try:
        result = f.pipeline.project_account(ACCOUNT)
        assert f.source.read_identity(ACCOUNT).content_digest != result.artifact.projection.canonical_content_digest
        assert f.stores.projections.get(ACCOUNT) is None
    finally:
        cleanup(f)


def _legacy_publication(f, patch, *, graph=False):
    from app.analytics import graph_analysis_facts, query_facts, source_tokens, sqlite_projection_store
    from app.analytics.identity import canonical_identity
    from app.analytics.source_snapshot import conversation_digest
    from tests.continuous_analytics_fixture import legacy_model

    model = legacy_model(f.source)
    identity = canonical_identity(model)
    patch.setattr(source_tokens, "token_identity", lambda *_: identity)
    if graph:
        patch.setattr(f.source, "account_read_model", lambda _: model)
        patch.setattr(f.repositories.projection_activation, "graph_source_digest", lambda _: identity.content_digest)
    else:
        # The old slots hashed whole conversations and normalized messages without ordinals.
        analyze = graph_analysis_facts.analyze_conversation
        patch.setattr(graph_analysis_facts, "analyze_conversation", lambda *args: analyze(*args[:-1], None))
        patch.setattr(query_facts, "input_header", lambda raw: graph_analysis_facts.binary(
            conversation_digest(model.conversations[raw["conversation_id"]])))
        encode = sqlite_projection_store._json

        def watermark(value):
            assert value.pop("source_rows") == 1
            return encode(dict(value, content_digest=identity.content_digest))

        patch.setattr(sqlite_projection_store, "_json", watermark)
    assert f.pipeline.project_account(ACCOUNT).changed
    return identity


def test_legacy_graph_publication_rebuilds(tmp_path, monkeypatch):
    f = make_fixture(tmp_path, owned=True, conversations=1)
    try:
        with monkeypatch.context() as patch:
            _legacy_publication(f, patch, graph=True)
    finally:
        cleanup(f)
    from tests.continuous_analytics_fixture import NOW
    from tests.test_append_materialization_work import _reopen

    reopened = _reopen(tmp_path, NOW)
    try:
        assert reopened.stores.database.active_generation(ACCOUNT) is None
        assert reopened.pipeline.project_account(ACCOUNT).changed
    finally:
        cleanup(reopened)


def test_legacy_digest_slots_are_replaced_on_upgrade(tmp_path, monkeypatch):
    from tests.continuous_analytics_fixture import NOW
    from tests.test_append_materialization_work import _reopen

    f = make_fixture(tmp_path, conversations=1)
    try:
        with monkeypatch.context() as patch:
            _legacy_publication(f, patch)
        with f.stores.database.read() as db:
            old = list(map(tuple, db.execute("SELECT message_id,input_digest FROM analysis_messages")))
    finally:
        cleanup(f)
    reopened = _reopen(tmp_path, NOW)
    try:
        assert reopened.stores.database.active_generation(ACCOUNT) is None
        assert reopened.pipeline.project_account(ACCOUNT).changed
        with reopened.stores.database.read() as db:
            new = dict(db.execute("SELECT message_id,input_digest FROM analysis_messages WHERE valid_to IS NULL"))
        assert old and all(new[key] != digest for key, digest in old)
    finally:
        cleanup(reopened)


def test_legacy_backup_pair_restores_and_reseeds(tmp_path, monkeypatch):
    from app.persistence import backup
    from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
    from tests.continuous_analytics_fixture import NOW
    from tests.test_append_materialization_work import _reopen

    f = make_fixture(tmp_path, conversations=1)
    canonical, projections = tmp_path / "canonical.backup", tmp_path / "analytics.backup"
    try:
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_chats SET platform_user_id=NULL")
        with monkeypatch.context() as patch:
            identity = _legacy_publication(f, patch)
            patch.setattr(backup, "_sqlite_identity", lambda *_: identity)
            manifest = backup.backup_canonical_database(f.repositories.database, canonical)
            backup.backup_projections_database(f.stores.database, projections)
    finally:
        cleanup(f)
    assert backup.verify_backup(canonical) == manifest
    target = tmp_path / "restored"
    _, paired = restore_backup_pair_with_deletion_barriers(
        canonical, target / "canonical.sqlite3", projections_backup=projections,
        projections_destination=target / "analytics.sqlite3", now=NOW)
    assert paired is None
    restored = _reopen(target, NOW)
    try:
        assert restored.pipeline.project_account(ACCOUNT).artifact.projection.creator_metrics.message_count == 3
    finally:
        cleanup(restored)


@pytest.mark.parametrize("backend", ["sqlite", "memory"])
@pytest.mark.parametrize("route", ["replace", "detached"])
def test_graph_content_requires_a_staged_build(tmp_path, backend, route):
    from app.models.analytics import RebuildArtifact
    from app.persistence.projection_activation import ProjectionActivationConflict

    f = make_fixture(tmp_path, backend, owned=True, conversations=1)
    try:
        artifact = f.pipeline._build(ACCOUNT, f.source.account_read_model(ACCOUNT), projection_generation=1)
        assert artifact.nodes
        store = f.stores.projections
        with pytest.raises(ProjectionActivationConflict, match="graph build required"):
            if route == "replace":
                store.replace_artifact(artifact, creator_account_id=ACCOUNT, force=True)
            else:
                detached = RebuildArtifact.model_validate_json(artifact.model_dump_json())
                store.stage_artifact(detached, creator_account_id=ACCOUNT,
                                     canonical_identity=f.source.read_identity(ACCOUNT))
        assert store.get(ACCOUNT) is None
        assert f.pipeline.project_account(ACCOUNT).changed
    finally:
        cleanup(f)


@pytest.mark.parametrize("backend", ["sqlite", "memory"])
@pytest.mark.parametrize("rewrite_evidence", [False, True])
def test_build_evidence_rejects_replaced_graph_content(tmp_path, backend, rewrite_evidence):
    from app.analytics.projection_encoding import projection_digest
    from app.persistence.projection_activation import ProjectionActivationConflict

    f = make_fixture(tmp_path, backend, owned=True, conversations=1)

    def build():
        return f.pipeline._build(ACCOUNT, f.source.account_read_model(ACCOUNT), projection_generation=1)

    try:
        old = build()
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET text=text||'x'")
        current = build()
        projection = old.projection.model_copy(update={
            "canonical_content_digest": current.projection.canonical_content_digest,
            "source_revision": current.projection.source_revision,
            "graph": old.projection.graph.model_copy(update={"source_revision": current.projection.source_revision}),
        })
        projection = projection.model_copy(update={"projection_digest": projection_digest(projection)})
        swapped = current.model_copy(update={"projection": projection, "nodes": old.nodes, "edges": old.edges})
        assert swapped != current
        if rewrite_evidence:
            swapped._build_evidence = current._build_evidence[0], projection.projection_digest
        with pytest.raises(ProjectionActivationConflict):
            f.stores.projections.stage_artifact(swapped, creator_account_id=ACCOUNT,
                                               canonical_identity=f.source.read_identity(ACCOUNT))
        assert f.stores.projections.get(ACCOUNT) is None
        assert f.pipeline.project_account(ACCOUNT).changed
    finally:
        cleanup(f)


def _untracked_change(f, sql):
    with f.repositories.database.transaction() as db:
        def token():
            return db.execute("SELECT token FROM analytics_source_tokens WHERE creator_account_id=?",
                              (ACCOUNT,)).fetchone()[0]

        before = token()
        triggers = db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' "
                              "AND tbl_name='account_messages' ORDER BY rowid").fetchall()
        for name, _ in triggers:
            db.execute(f'DROP TRIGGER "{name}"')
        assert db.execute(sql).rowcount == 1
        for _, ddl in triggers:
            db.execute(ddl)
        assert token() == before


def _check_restart(tmp_path):
    from tests.continuous_analytics_fixture import NOW
    from tests.test_append_materialization_work import _reopen

    reopened = _reopen(tmp_path, NOW)
    try:
        assert reopened.stores.database.active_generation(ACCOUNT) is None
    finally:
        cleanup(reopened)


@pytest.mark.parametrize("change", ["model", "database"])
def test_caller_graph_rejects_altered_snapshot(tmp_path, change):
    from app.analytics.sqlite_projection_store import ProjectionValidationError
    from app.persistence.projection_activation import ProjectionActivationConflict

    f = make_fixture(tmp_path, owned=True, conversations=1)
    try:
        model = f.source.account_read_model(ACCOUNT)
        if change == "model":
            model.conversations["chat-0"]["messages"][0]["text"] += "x"
        with pytest.raises((ProjectionValidationError, ProjectionActivationConflict)):
            artifact = f.pipeline._build(ACCOUNT, model, projection_generation=1)
            if change == "database":
                _untracked_change(f, "UPDATE account_messages SET text=text||'x' WHERE message_id='m-0-0'")
            f.stores.projections.stage_artifact(artifact, creator_account_id=ACCOUNT,
                                               canonical_identity=f.source.read_identity(ACCOUNT))
        assert f.stores.database.active_generation(ACCOUNT) is None
    finally:
        cleanup(f)


def _stage_graph_with_cut(f):
    with f.source.build_snapshot():
        snapshot = f.source.analytics_snapshot(ACCOUNT)
        assert snapshot.identity_proof.cut
        artifact = f.pipeline._build(ACCOUNT, f.source.account_read_model(ACCOUNT), projection_generation=1)
    options = dict(creator_account_id=ACCOUNT, canonical_identity=snapshot.identity,
                   source_identity_proof=snapshot.identity_proof)
    store = f.stores.projections
    generation = store.stage_artifact(artifact, **options)
    assert store.publish_generation(generation, **options)
    return generation


@pytest.mark.parametrize("layout", ["analysis", "graph", "graph_with_cut"])
def test_message_deletion_invalidates_publication(tmp_path, layout):
    from app.analytics.errors import ProjectionUnavailable

    f = make_fixture(tmp_path, owned=layout != "analysis", conversations=1)
    store = f.stores.projections
    try:
        if layout == "graph_with_cut":
            _stage_graph_with_cut(f)
        else:
            assert f.pipeline.project_account(ACCOUNT).changed
        with f.stores.database.read() as db:
            row = db.execute("SELECT generation_id,json_extract(canonical_high_water_json,'$.cut') "
                             "FROM projection_generations WHERE status='active'").fetchone()
            count = db.execute("SELECT count(*) FROM selected_analysis_messages WHERE generation_id=?",
                               (row[0],)).fetchone()[0]
            assert bool(row[1]) == (layout != "graph")
            assert count == (3 if layout == "analysis" else 0)

        def read():
            return store.published_read(ACCOUNT, lambda p: p.creator_metrics.message_count)

        if row[1]:
            assert read() == 3
        assert store.get(ACCOUNT).creator_metrics.message_count == 3
        with f.repositories.database.transaction() as db:
            assert db.execute("DELETE FROM account_messages WHERE message_id='m-0-0'").rowcount == 1
        assert store.get(ACCOUNT) is None
        if row[1]:
            with pytest.raises(ProjectionUnavailable):
                read()
    finally:
        cleanup(f)


def test_graph_with_cut_checks_content_on_restart(tmp_path):
    f = make_fixture(tmp_path, owned=True, conversations=1)
    try:
        _stage_graph_with_cut(f)
        _untracked_change(f, "UPDATE account_messages SET text=text||'x' WHERE message_id='m-0-0'")
    finally:
        cleanup(f)
    _check_restart(tmp_path)


def _publish(f, interrupted):
    if not interrupted:
        assert f.pipeline.project_account(ACCOUNT).changed
        return

    def stop(stage, generation):
        if stage == "canonical_completed":
            raise InterruptedError()

    f.stores.projections.crash_hook = stop
    candidate = f.pipeline.build_candidate(ACCOUNT)
    with pytest.raises(InterruptedError):
        f.pipeline.publish_candidate(candidate)
    with f.stores.database.transaction() as db:
        assert db.execute("UPDATE projection_generations SET lease_expires_at=started_at WHERE generation_id=?",
                          (candidate.staged_generation_id,)).rowcount == 1
    assert f.stores.database.active_generation(ACCOUNT) is None


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("cut", [True, False])
def test_uncached_analyzer_checks_inputs(tmp_path, interrupted, cut, monkeypatch):
    from app.analytics.enrichment import EnrichmentStage
    from app.analytics.pipeline import AnalyticsPipeline
    from tests.continuous_analytics_fixture import NOW

    f = make_fixture(tmp_path, conversations=1)
    try:
        if not cut:
            monkeypatch.setattr("app.analytics.source_tokens.publication_cut", lambda db, owner: None)
        f.analyzers[0].cache_policy = None
        stage = EnrichmentStage(sentiment=f.analyzers[0], topics_entities=f.analyzers[1], engagement=f.analyzers[2])
        f.pipeline = AnalyticsPipeline(f.source, projections=f.stores.projections, enrichment=stage, clock=lambda: NOW)
        _publish(f, interrupted)
        _untracked_change(f, "UPDATE account_messages SET text=text||'x' WHERE message_id='m-0-0'")
    finally:
        cleanup(f)
    _check_restart(tmp_path)


def test_no_cut_question_rechecks_source_at_close(tmp_path, monkeypatch):
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.opaque_refs import account_ref
    from app.analytics.query_reader import PublishedQuestionReader

    f = make_fixture(tmp_path, conversations=1)
    try:
        monkeypatch.setattr("app.analytics.source_tokens.publication_cut", lambda *_: None)
        f.pipeline.project_account(ACCOUNT)
        reader = PublishedQuestionReader(f.source, f.stores.projections, ACCOUNT, None, Mock(),
            f.pipeline.pipeline_revision, f.pipeline.pipeline_config_digest)
        with reader.open(account_ref(ACCOUNT), QuestionBudget(QuestionLimits())) as session:
            assert not getattr(session.scope, "cut", None)
        with pytest.raises(ProjectionUnavailable):
            with reader.open(account_ref(ACCOUNT), QuestionBudget(QuestionLimits())):
                with f.repositories.database.transaction() as db:
                    db.execute("UPDATE account_messages SET text=text||'x'")
    finally:
        cleanup(f)


def _check_backup_pair(f, tmp_path):
    from app.persistence.backup import backup_canonical_database, backup_projections_database
    from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
    from tests.continuous_analytics_fixture import NOW

    canonical, projections = tmp_path / "source.backup", tmp_path / "projection.backup"
    backup_canonical_database(f.repositories.database, canonical)
    backup_projections_database(f.stores.database, projections)
    _, manifest = restore_backup_pair_with_deletion_barriers(
        canonical, tmp_path / "restored.sqlite3", projections_backup=projections,
        projections_destination=tmp_path / "restored-projections.sqlite3", now=NOW)
    assert manifest is None


@pytest.mark.parametrize("path", ["restart", "recovery", "restore"])
def test_sender_change_invalidates_legacy_binding(tmp_path, path):
    f = make_fixture(tmp_path, conversations=1, owned=True)
    try:
        _publish(f, path == "recovery")
        _untracked_change(f, "UPDATE account_messages SET sender_platform_user_id='other' WHERE message_id='m-0-0'")
        if path == "restore":
            return _check_backup_pair(f, tmp_path)
    finally:
        cleanup(f)
    _check_restart(tmp_path)


def test_missing_participant_is_distinct_from_placeholder(tmp_path):
    from tests.continuous_analytics_fixture import NOW, advance
    from tests.test_append_materialization_work import _reopen

    f = make_fixture(tmp_path, conversations=1)
    try:
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_chats SET platform_user_id=NULL")
            db.execute("UPDATE account_messages SET sender_platform_user_id='placeholder:chat-0'")
            advance(db)
        f.pipeline.project_account(ACCOUNT)
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_chats SET platform_user_id='placeholder:chat-0'")
            advance(db)
        f.pipeline.project_account(ACCOUNT)
    finally:
        cleanup(f)
    reopened = _reopen(tmp_path, NOW)
    try:
        active = reopened.stores.database.active_generation(ACCOUNT)
        assert active is not None
        with reopened.stores.database.read() as db:
            role = db.execute("""SELECT json_extract(question, '$[1]') FROM selected_analysis_messages
                WHERE generation_id=? AND message_id='m-0-0'""", (active.generation_id,)).fetchone()[0]
            assert role == "participant"
    finally:
        cleanup(reopened)


@pytest.mark.parametrize("path", ["restart", "recovery", "restore"])
def test_removal_time_is_part_of_the_publication(tmp_path, path):
    f = make_fixture(tmp_path, conversations=1)
    try:
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET is_deleted=1 WHERE message_id='m-0-0'")
        _publish(f, path == "recovery")
        _untracked_change(f, "UPDATE account_messages SET sent_at='2026-09-11T00:00:00+00:00' WHERE is_deleted=1")
        if path == "restore":
            return _check_backup_pair(f, tmp_path)
    finally:
        cleanup(f)
    _check_restart(tmp_path)


def test_supplied_autocommit_snapshot_pins_lazy_load(tmp_path, monkeypatch):
    from app.analytics.canonical_source import HistoryAnalyticsSource
    from app.analytics.errors import CanonicalRevisionChanged

    f = make_fixture(tmp_path, conversations=1)
    try:
        database = f.repositories.database
        with database.read() as db:
            assert not db.in_transaction
            source = HistoryAnalyticsSource(f.repositories.history, connection=db)
            original = source.conversation_read_model
            old = original(ACCOUNT, "chat-0")["messages"][0]["text"]

            def change(*args, **kwargs):
                with database.transaction() as writer:
                    writer.execute("UPDATE account_messages SET text=text||'x' WHERE message_id='m-0-0'")
                return original(*args, **kwargs)

            monkeypatch.setattr(source, "conversation_read_model", change)
            snapshot = source.analytics_snapshot(ACCOUNT)
            try:
                observed = snapshot.conversation("chat-0")["messages"][0]["text"]
            except CanonicalRevisionChanged:
                pass
            else:
                assert observed == old
            assert not db.in_transaction
            assert original(ACCOUNT, "chat-0")["messages"][0]["text"] != old
    finally:
        cleanup(f)


def test_supplied_autocommit_model_reads_one_revision(tmp_path):
    from app.analytics.canonical_source import HistoryAnalyticsSource
    from tests.continuous_analytics_fixture import advance

    f = make_fixture(tmp_path, conversations=1)
    try:
        database = f.repositories.database
        expected = f.source.account_read_model(ACCOUNT)
        writes = []

        def change(sql):
            if "SELECT chat_id,message_id,text" in sql and not writes:
                with database.transaction() as writer:
                    writer.execute("UPDATE account_messages SET text=text||'x'")
                    advance(writer)
                writes.append(True)

        with database.read() as db:
            source = HistoryAnalyticsSource(f.repositories.history, connection=db)
            db.set_trace_callback(change)
            model = source.account_read_model(ACCOUNT)
            db.set_trace_callback(None)
            assert writes and not db.in_transaction
            assert model == expected
            assert source.account_read_model(ACCOUNT).view_revision == expected.view_revision + 1
    finally:
        cleanup(f)
