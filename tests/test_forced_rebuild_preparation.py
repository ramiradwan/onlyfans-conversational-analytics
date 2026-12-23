"""How a build uses the saved analysis: what a full rebuild leaves unread, what a stop reaches, which generation counts."""
from dataclasses import replace
from datetime import timedelta
from threading import Thread
from unittest.mock import Mock

from app.analytics import (
    graph_analysis_delta, graph_analysis_facts, graph_analysis_reader, graph_analysis_verification, projection_encoding,
    sqlite_projection_store,
)
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.enrichment import EnrichmentStage
from app.analytics.errors import CanonicalRevisionChanged, ProjectionBuildCancelled, ProjectionStorageUnavailable
from app.analytics.factory import create_analytics_stores
from app.analytics.pipeline import AnalyticsPipeline
from app.models.analytics import EntityType
from tests.continuous_analytics_fixture import graph_fixture as fixture
from tests.continuous_analytics_fixture import ACCOUNT, NOW, advance, cleanup, cold_equal, insert_message, make_fixture

import pytest

pytestmark = [pytest.mark.ci_tier('integration')]

MESSAGES = 90


def restart(f, *, lazy=False):
    """Open the saved analysis with a new source, store and pipeline in this process, and check it once."""
    cleanup(f)
    f.source = HistoryAnalyticsSource(f.repositories.history)
    f.stores = create_analytics_stores('sqlite', projections_path=f.stores.database.path,
        activation=f.repositories.projection_activation, canonical_identity_reader=f.source.read_identity,
        retention_clock=lambda: f.clock.now, lazy=lazy)
    f.pipeline = AnalyticsPipeline(f.source, projections=f.stores.projections, enrichment=f.pipeline.enrichment,
                                   clock=lambda: f.clock.now)
    f.pipeline.ensure_projection_storage()
    assert f.pipeline.prepare_questions(ACCOUNT, 1)


@pytest.fixture
def recovering(fixture):
    """The saved analysis behind the store that closes and replaces it after a storage failure, as in the app."""
    fixture.first = fixture.pipeline.project_account(ACCOUNT).artifact
    restart(fixture, lazy=True)
    yield fixture
    fixture.stores.projections.close()


def damage(database, table, change):
    """Change stored values that triggers protect, and put the triggers back."""
    with database.transaction() as db:
        triggers = db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,)).fetchall()
        for name, _ in triggers:
            db.execute(f'DROP TRIGGER "{name}"')
        assert db.execute(f'UPDATE {table} SET {change}').rowcount
        for _, sql in triggers:
            db.execute(sql)


def clear_and_remove(f):
    """Clear the analysis and remove the cleared generation at once, which otherwise happens at a later publication."""
    store = f.stores.projections._store
    store.rollback_retention = 0
    generation = store.database.active_generation(ACCOUNT).generation_id
    f.stores.projections.clear(ACCOUNT)
    assert store._generation(generation) is None


def observe(monkeypatch, *, saved, building=lambda: None):
    """Report each saved message row before it is decoded, and each conversation before it is analyzed."""
    decode, analyze = graph_analysis_facts.decode_message_row, graph_analysis_facts.analyze_conversation

    def decode_message_row(*args):
        saved()
        return decode(*args)

    def analyze_conversation(*args, **kwargs):
        building()
        return analyze(*args, **kwargs)

    for module in (graph_analysis_facts, graph_analysis_verification, graph_analysis_delta, graph_analysis_reader):
        monkeypatch.setattr(module, 'decode_message_row', decode_message_row)
    monkeypatch.setattr(graph_analysis_facts, 'analyze_conversation', analyze_conversation)


@pytest.mark.parametrize('process', ['running', 'restarted'])
@pytest.mark.parametrize('full', [True, False], ids=['full', 'reusing rows'])
def test_only_a_full_rebuild_starts_without_reading_saved_messages(fixture, monkeypatch, full, process):
    first = fixture.pipeline.project_account(ACCOUNT).artifact
    if process == 'restarted':
        restart(fixture)
    saved, before_build, build = [], [], fixture.pipeline._build

    def started(*args, **kwargs):
        before_build.append(len(saved))
        return build(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(fixture.pipeline, '_build', started)
        observe(patch, saved=lambda: saved.append(1))
        candidate = fixture.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=full,
                                                     cancellation_check=lambda: False)
    assert before_build == [0 if full else MESSAGES]
    # The new generation is still read back in full before it can be published.
    assert len(saved) >= MESSAGES
    assert candidate.artifact() == first
    assert fixture.pipeline.publish_candidate(candidate).changed
    cold_equal(fixture, fixture.stores.projections.get_artifact(ACCOUNT))


@pytest.mark.parametrize('process', ['running', 'restarted'])
@pytest.mark.parametrize('force', [True, False], ids=['forced', 'unforced'])
def test_stop_does_not_wait_for_the_saved_messages(fixture, monkeypatch, force, process):
    fixture.pipeline.project_account(ACCOUNT)
    if process == 'restarted':
        restart(fixture)
    active = fixture.stores.database.active_generation(ACCOUNT).generation_id
    stopped, after_stop = [], []

    def saved():
        (after_stop if stopped else stopped).append('saved message')

    observe(monkeypatch, saved=saved, building=lambda: stopped.append('conversation'))
    with pytest.raises(ProjectionBuildCancelled):
        fixture.pipeline.build_candidate(ACCOUNT, force=force, full_rebuild=force,
                                         cancellation_check=lambda: bool(stopped))
    assert stopped == ['conversation' if force else 'saved message']
    assert after_stop == []
    assert fixture.stores.database.active_generation(ACCOUNT).generation_id == active


def test_stop_does_not_wait_for_the_encoded_copy(fixture, monkeypatch):
    fixture.pipeline.project_account(ACCOUNT)
    restart(fixture)
    encode, chunks = projection_encoding.projection_chunks, []

    def projection_chunks(*args, **kwargs):
        for chunk in encode(*args, **kwargs):
            chunks.append(chunk)
            yield chunk

    monkeypatch.setattr(projection_encoding, 'projection_chunks', projection_chunks)
    with pytest.raises(ProjectionBuildCancelled):
        fixture.pipeline.build_candidate(ACCOUNT, cancellation_check=lambda: bool(chunks))
    assert len(chunks) == 1
    assert fixture.stores.projections._startup_payload_bytes == 0


def test_a_stop_during_the_final_check_stays_a_stop(recovering, monkeypatch):
    # The checked copy from the restart would answer without this verification, so replace it.
    recovering.pipeline.publish_candidate(recovering.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True))
    projections = recovering.stores.projections
    store = projections._store
    failed, stopped, final_check = Mock(), [], store._verified_publication_is_live
    recovering.pipeline.set_projection_failure_callback(failed)

    def stop_first(*args, **kwargs):
        stopped.append(1)
        # As many steps as this check takes in a large file, on the connection that has just been verified.
        with store.database.read() as db:
            db.execute('WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n LIMIT 5000) SELECT count(*) FROM n').fetchone()
        return final_check(*args, **kwargs)

    monkeypatch.setattr(store, '_verified_publication_is_live', stop_first)
    # A build looks for a stop again right after this read. The read alone shows that it notices one itself.
    with pytest.raises(ProjectionBuildCancelled):
        projections.get(ACCOUNT, cancellation_check=lambda: bool(stopped))
    assert stopped == [1]
    assert projections._store is store
    failed.assert_not_called()


def test_a_stop_during_the_last_refusal_stays_a_stop(fixture, monkeypatch):
    refused = []

    def refuse(*args, **kwargs):
        refused.append(1)
        raise CanonicalRevisionChanged()

    monkeypatch.setattr(fixture.pipeline, '_build', refuse)
    with pytest.raises(ProjectionBuildCancelled):
        fixture.pipeline.build_candidate(
            ACCOUNT, cancellation_check=lambda: len(refused) == fixture.pipeline.max_revision_retries)


def test_unchanged_build_leaves_the_saved_graph_unread(fixture, monkeypatch):
    first = fixture.pipeline.project_account(ACCOUNT).artifact
    with monkeypatch.context() as patch:
        for owner, read in ((fixture.pipeline.graph, 'nodes'), (fixture.pipeline.graph, 'edges'),
                            (fixture.stores.projections, 'read_generation_artifact')):
            patch.setattr(owner, read, Mock(side_effect=AssertionError('unused graph read')))
        run = fixture.pipeline.publish_candidate(fixture.pipeline.build_candidate(ACCOUNT))
    assert not run.changed
    assert run.artifact == first


@pytest.mark.parametrize('backend', ['sqlite', 'memory'])
def test_unchanged_build_gives_independent_copies(tmp_path, backend):
    f = make_fixture(tmp_path, backend)
    try:
        first = f.pipeline.project_account(ACCOUNT).artifact
        run = f.pipeline.publish_candidate(f.pipeline.build_candidate(ACCOUNT))
        assert not run.changed
        changed = run.artifact
        changed.projection.message_enrichments.clear()
        changed.projection.creator_metrics.message_count = 0
        changed.nodes.clear()
        if backend == 'sqlite':
            assert run.artifact == first
        else:
            # The memory store has no generation to read again, so the run keeps the one copy it was given.
            assert run.artifact is changed
        assert f.stores.projections.get_artifact(ACCOUNT) == first
        assert f.pipeline.build_candidate(ACCOUNT).artifact() == first
    finally:
        cleanup(f)


@pytest.mark.parametrize('days', [0, 1], ids=['identical', 'later cut'])
def test_unchanged_build_accepts_only_an_identical_replacement(fixture, days):
    """The graph is the same in both cases, but a later cut is another pipeline revision."""
    first = fixture.pipeline.project_account(ACCOUNT).artifact
    unchanged = fixture.pipeline.build_candidate(ACCOUNT)
    assert not unchanged.requires_publication
    fixture.clock.now += timedelta(days=days)
    replacement = fixture.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True)
    assert fixture.pipeline.publish_candidate(replacement).changed
    assert fixture.stores.projections.get_artifact(ACCOUNT).nodes == first.nodes
    with pytest.raises(CanonicalRevisionChanged):
        unchanged.artifact()
    if days:
        with pytest.raises(CanonicalRevisionChanged):
            fixture.pipeline.publish_candidate(unchanged)
    else:
        run = fixture.pipeline.publish_candidate(unchanged)
        assert not run.changed
        assert run.reference == replacement.reference
        assert run.artifact == first


@pytest.mark.parametrize('change', ['cleared', 'expired', 'damaged'])
def test_only_a_generation_that_is_still_there_can_be_damaged(recovering, monkeypatch, change):
    projections, failed = recovering.stores.projections, Mock()
    recovering.pipeline.set_projection_failure_callback(failed)
    candidate, store = recovering.pipeline.build_candidate(ACCOUNT), projections._store
    file, validate = projections.path.stat().st_ino, store._validate_persisted_generation

    def overtaken(*args, **kwargs):
        monkeypatch.setattr(store, '_validate_persisted_generation', validate)
        if change == 'damaged':
            damage(store.database, 'analysis_concepts', "label=label||' x'")
        elif change == 'expired':
            recovering.clock.now = candidate.reference.retention_due_at
            assert store.enforce_retention(ACCOUNT)
        else:
            clear_and_remove(recovering)
        return validate(*args, **kwargs)

    monkeypatch.setattr(store, '_validate_persisted_generation', overtaken)
    with pytest.raises(ProjectionStorageUnavailable if change == 'damaged' else CanonicalRevisionChanged):
        candidate.artifact()
    assert failed.call_count == (change == 'damaged')
    assert (projections._store is store) == (change != 'damaged')
    recovering.pipeline.ensure_projection_storage()
    assert (projections.path.stat().st_ino == file) == (change != 'damaged')


def test_unchanged_build_never_combines_two_publications(fixture):
    fixture.pipeline.project_account(ACCOUNT)
    unchanged = fixture.pipeline.build_candidate(ACCOUNT)
    with fixture.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'later', NOW, 3)
        advance(db)
    fixture.pipeline.project_account(ACCOUNT)
    with pytest.raises(CanonicalRevisionChanged):
        unchanged.artifact()
    with pytest.raises(CanonicalRevisionChanged):
        fixture.pipeline.publish_candidate(unchanged)


@pytest.mark.parametrize(('table', 'change'), [
    ('analysis_concepts', "label=label||' x'"),
    ('analysis_concepts', 'node_prefix=zeroblob(length(node_prefix))'),
    ('projection_query_metadata', 'projection_generation=50'),
    ('analytics_projections', "document_json=json_set(document_json,'$.projection_generation',50)"),
    # A message row that an earlier generation keeps, moved into the selection of the live one.
    ('analysis_messages', 'valid_to=valid_to+1 WHERE row_id=(SELECT min(row_id) FROM analysis_messages)'),
], ids=['label', 'lookup key', 'number', 'number in the header', 'closed message'])
def test_forced_rebuild_recovers_from_damage_it_would_carry_over(recovering, table, change):
    if table == 'analysis_messages':
        recovering.pipeline.publish_candidate(recovering.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True))
    damage(recovering.stores.projections._store.database, table, change)
    with pytest.raises(ProjectionStorageUnavailable):
        recovering.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True)
    recovering.pipeline.ensure_projection_storage()
    candidate = recovering.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True)
    assert recovering.pipeline.publish_candidate(candidate).artifact == recovering.first


def test_unchanged_build_recovers_from_a_wrong_copy_of_the_digest(recovering):
    """Reading the artifact compares this copy. Without recovery every later read would be refused as a changed revision."""
    damage(recovering.stores.projections._store.database, 'projection_query_metadata', "projection_digest='wrong'")
    with pytest.raises(ProjectionStorageUnavailable):
        recovering.pipeline.project_account(ACCOUNT)
    recovering.pipeline.ensure_projection_storage()
    assert recovering.pipeline.project_account(ACCOUNT).artifact == recovering.first


def test_a_document_that_changes_after_the_build_is_damage(recovering):
    candidate = recovering.pipeline.build_candidate(ACCOUNT)
    damage(recovering.stores.projections._store.database, 'analytics_projections',
           "document_json=json_set(document_json,'$.creator_metrics.active_from',NULL)")
    with pytest.raises(ProjectionStorageUnavailable):
        candidate.artifact()
    recovering.pipeline.ensure_projection_storage()
    assert recovering.pipeline.project_account(ACCOUNT).artifact == recovering.first


def test_a_reclassified_entity_does_not_replace_the_storage(recovering):
    """Another version or adapter may give a known reference other values. That alone is no damage."""
    with recovering.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'priced', NOW, 30, text='Thanks $5')
        advance(db)
    saved = recovering.pipeline.project_account(ACCOUNT).artifact
    store, failed, topics = recovering.stores.projections._store, Mock(), recovering.analyzers[1]
    analyze = topics.analyze

    def reclassified(message):
        result = analyze(message)
        return result.model_copy(update={'entities': [
            item.model_copy(update={'entity_type': EntityType.HASHTAG}) for item in result.entities]})

    topics.analyze, topics.config_digest = reclassified, 'sha256:' + '1' * 64
    sentiment, _, engagement = recovering.analyzers
    later = AnalyticsPipeline(recovering.source, projections=recovering.stores.projections, clock=lambda: recovering.clock.now,
        enrichment=EnrichmentStage(sentiment=sentiment, topics_entities=topics, engagement=engagement))
    later.set_projection_failure_callback(failed)
    with pytest.raises(ValueError, match='analysis_concept_collision'):
        later.build_candidate(ACCOUNT, force=True, full_rebuild=True)
    assert recovering.stores.projections._store is store
    failed.assert_not_called()
    assert recovering.stores.projections.get_artifact(ACCOUNT) == saved


def test_a_failure_of_the_build_itself_does_not_replace_the_storage(recovering, monkeypatch):
    projections, failed = recovering.stores.projections, Mock()
    recovering.pipeline.set_projection_failure_callback(failed)
    store = projections._store
    with monkeypatch.context() as patch:
        patch.setattr(sqlite_projection_store, 'write_analysis', Mock(side_effect=ValueError('fictional builder error')))
        with pytest.raises(ValueError, match='fictional builder error'):
            recovering.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True)
    assert projections._store is store
    failed.assert_not_called()
    assert projections.get_artifact(ACCOUNT) == recovering.first


def test_a_failed_build_starts_again_once_its_predecessor_is_gone(recovering, monkeypatch):
    projections, failed = recovering.stores.projections, Mock()
    recovering.pipeline.set_projection_failure_callback(failed)
    store, write = projections._store, sqlite_projection_store.write_analysis

    def overtaken(*args, **kwargs):
        monkeypatch.setattr(sqlite_projection_store, 'write_analysis', write)
        clear_and_remove(recovering)
        raise ValueError('analysis_predecessor_changed')

    monkeypatch.setattr(sqlite_projection_store, 'write_analysis', overtaken)
    candidate = recovering.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True)
    assert candidate.projection_generation == 3
    assert projections._store is store
    failed.assert_not_called()


@pytest.mark.parametrize('first_source', ['2020-01-01T00:00:00Z', 'unreadable'])
@pytest.mark.parametrize('force', [True, False], ids=['forced', 'unforced'])
def test_only_the_document_decides_the_age_limit(fixture, force, first_source):
    first = fixture.pipeline.project_account(ACCOUNT).artifact
    active = fixture.stores.database.active_generation(ACCOUNT).generation_id
    damage(fixture.stores.database, 'projection_query_metadata', f"first_source='{first_source}'")
    candidate = fixture.pipeline.build_candidate(ACCOUNT, force=force, full_rebuild=force)
    assert candidate.projection_generation == 1
    assert fixture.stores.database.active_generation(ACCOUNT).generation_id == active
    assert candidate.artifact() == first
    if not force:
        run = fixture.pipeline.publish_candidate(candidate)
        assert not run.changed
        assert run.artifact == first
        assert fixture.pipeline.project_account(ACCOUNT).artifact == first


@pytest.mark.parametrize('moment', ['lookup', 'build'])
def test_forced_rebuild_follows_a_clear_that_overtakes_it(fixture, monkeypatch, moment):
    fixture.pipeline.project_account(ACCOUNT)
    owner, name = {'lookup': (sqlite_projection_store, 'stored_reference'),
                   'build': (graph_analysis_facts, 'analyze_conversation')}[moment]
    proceed, clears = getattr(owner, name), []

    def cleared_first(*args, **kwargs):
        if not clears:
            clears.append(Thread(target=fixture.stores.projections.clear, args=(ACCOUNT,), daemon=True))
            clears[0].start()
            clears[0].join(timeout=30)
            assert not clears[0].is_alive()
            assert fixture.stores.projections.get(ACCOUNT).projection_generation == 2
        return proceed(*args, **kwargs)

    monkeypatch.setattr(owner, name, cleared_first)
    candidate = fixture.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True)
    assert candidate.projection_generation == 3
    assert fixture.pipeline.publish_candidate(candidate).artifact.projection.projection_generation == 3


def test_stop_reaches_the_reread_of_an_unchanged_publication(fixture, monkeypatch):
    fixture.pipeline.project_account(ACCOUNT)
    candidate = fixture.pipeline.build_candidate(ACCOUNT)
    assert not candidate.requires_publication
    read = []
    observe(monkeypatch, saved=lambda: read.append(1))
    with pytest.raises(ProjectionBuildCancelled):
        fixture.pipeline.publish_candidate(replace(candidate, publication_cancelled=lambda: bool(read)))
    assert len(read) == 1


@pytest.mark.parametrize('backend', ['sqlite', 'memory'])
@pytest.mark.parametrize(('change', 'number'), [
    ('nothing', 5), ('message', 6), ('retention cut', 6),
    # Clearing the saved analysis takes a number of its own.
    ('cleared', 7), ('expired', 7),
])
def test_forced_rebuild_keeps_the_generation_sequence_and_the_age_limit(tmp_path, backend, change, number):
    f = make_fixture(tmp_path, backend)
    try:
        f.pipeline.project_account(ACCOUNT)
        for sequence in range(3, 7):
            with f.repositories.database.transaction() as db:
                insert_message(db, 'chat-0', f'later-{sequence}', NOW - timedelta(minutes=sequence), sequence)
                advance(db)
            saved = f.pipeline.project_account(ACCOUNT).artifact.projection
        assert saved.projection_generation == 5
        if change == 'message':
            with f.repositories.database.transaction() as db:
                insert_message(db, 'chat-0', 'latest', NOW, 7)
                advance(db)
        elif change == 'retention cut':
            f.clock.now += timedelta(days=1)
        elif change == 'cleared':
            f.stores.projections.clear(ACCOUNT)
        elif change == 'expired':
            # Only the pipeline's clock has reached the limit, so the lookup itself still finds the generation.
            f.stores.projections._retention_clock = lambda: NOW
            f.pipeline._retention_clock = lambda: NOW + timedelta(days=400)
        candidate = f.pipeline.build_candidate(ACCOUNT, force=True, full_rebuild=True)
        assert candidate.projection_generation == number
        if change == 'expired':
            # What is past the limit is replaced by an empty publication before the build starts.
            assert not f.stores.projections.get(ACCOUNT).message_enrichments
        else:
            assert f.pipeline.publish_candidate(candidate).artifact.projection.projection_generation == number
    finally:
        cleanup(f)


def test_forced_rebuild_skips_only_unused_fast_path_graph_read(fixture, monkeypatch):
    fixture.pipeline.project_account(ACCOUNT)
    read = Mock(side_effect=AssertionError('unused no-op check'))
    monkeypatch.setattr(fixture.pipeline.graph, 'partition_revision', read)
    result = fixture.pipeline.rebuild_account(ACCOUNT)
    read.assert_not_called()
    cold_equal(fixture, result.artifact)
