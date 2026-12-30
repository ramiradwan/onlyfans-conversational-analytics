"""Follow canonical positions through writes, recovery, removals and history retirement."""

from datetime import timedelta
from shutil import copyfile

import pytest

from tests.continuous_analytics_fixture import (
    ACCOUNT, NOW, advance, check_summary, cleanup, insert_message, make_fixture, reopen_fixture,
)

pytestmark = [pytest.mark.ci_tier('integration')]


def _assert_canonical(f):
    from app.analytics.enrichment import EnrichmentStage
    from app.analytics.graph_export import export_account
    from app.analytics.historical_derivation import historical_retention_cutoff, projection_boundary
    from tests.state_models.analytics_oracle import (
        assert_artifact_matches_canonical_semantics, context_for, expected_semantic_from_canonical,
    )
    raw = f.source.account_read_model(ACCOUNT)
    # The offline command uses the following UTC boundary. Rows use the current instant.
    actual = export_account(ACCOUNT, raw, cutoff=historical_retention_cutoff(projection_boundary(f.clock.now)))
    context = context_for(ACCOUNT, raw, pipeline_revision=actual.projection.pipeline_revision,
        pipeline_config_digest=actual.projection.pipeline_config_digest,
        analyzer_provenance=tuple((a.analyzer_name, a.revision, a.config_digest)
            for a in EnrichmentStage().provenance([])), evaluation_clock=f.clock.now, deterministic_seed=1)
    oracle = expected_semantic_from_canonical(ACCOUNT, raw, context)
    assert_artifact_matches_canonical_semantics(actual, oracle)


def _verify(f, *windows):
    _assert_canonical(f)
    return check_summary(f, *windows)


@pytest.mark.parametrize("chats,size", [(4, 3), (1, 12)])
def test_rows_match_independent_rebuild(tmp_path, analytics_schema, chats, size):
    _compare_rows(tmp_path, analytics_schema, chats, size)


@pytest.mark.ci_tier("scale")
@pytest.mark.slow
@pytest.mark.parametrize("chats,size", [(12, 3), (1, 96)])
def test_scaled_rows_match_independent_rebuild(tmp_path, analytics_schema, chats, size):
    _compare_rows(tmp_path, analytics_schema, chats, size)


def _compare_rows(tmp_path, analytics_schema, chats, size):
    import random
    from app.persistence.retention import CreatorVaultRetention
    rng = random.Random(177 + chats)
    f = make_fixture(tmp_path, conversations=chats, messages=size, schema=analytics_schema)
    retention = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now)
    try:
        windows = random.Random(421)

        def verify():
            bounds = sorted(NOW - timedelta(minutes=windows.randrange(12 * 1440),
                                             microseconds=windows.randrange(1000000)) for _ in range(2))
            _verify(f, bounds)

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
            verify()
        from app.persistence.backup import backup_canonical_database, backup_projections_database
        from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
        canonical, analytics = tmp_path / 'c.backup', tmp_path / 'p.backup'
        backup_canonical_database(f.repositories.database, canonical)
        backup_projections_database(f.stores.projections.database, analytics)
        target = tmp_path / 'restored'
        restore_backup_pair_with_deletion_barriers(canonical, target / 'canonical.sqlite3',
            projections_backup=analytics, projections_destination=target / 'analytics.sqlite3', now=f.clock.now)
        cleanup(f)
        f = reopen_fixture(target, f.clock.now)
        retention = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now)
        verify()
        if chats > 1:
            retention.delete_conversation(ACCOUNT, 'chat-0')
            verify()
        retention.delete_participant(ACCOUNT, 'synthetic-fan')
        verify()
    finally:
        cleanup(f)


@pytest.mark.parametrize("removal", ["expiry", "erasure", "retirement"])
def test_deleted_locator_ages_out_independently_of_the_follower(tmp_path, analytics_schema, removal):
    from app.persistence.database import read_canonical_changes
    from app.persistence.retention import CreatorVaultRetention

    f = make_fixture(tmp_path, conversations=1, messages=1, schema=analytics_schema)
    database = f.repositories.database
    try:
        with database.transaction() as db:
            insert_message(db, "chat-0", "due", NOW - timedelta(days=90))
            locator, = db.execute("SELECT rowid FROM account_messages WHERE message_id='due'").fetchone()
        f.follow()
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
        f.follow()
        with f.stores.projections.database.read() as db:
            assert not db.execute("SELECT 1 FROM message_analysis WHERE place=?", (locator,)).fetchone()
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


def test_following_does_not_consume_late_or_earlier_locations(tmp_path, analytics_schema):

    f = make_fixture(tmp_path, conversations=1, messages=1, schema=analytics_schema)
    database = f.repositories.database
    try:
        f.follow()
        for batch in range(4):
            with database.transaction() as db:
                for i in range(25):
                    insert_message(db, "chat-0", f"extra-{batch}-{i}", NOW, 26 * batch + i)
            f.follow()
            with database.read() as db:
                revision, = db.execute("SELECT canonical_revision FROM account_heads WHERE creator_account_id=?",
                                       (ACCOUNT,)).fetchone()
            with database.transaction() as db:
                insert_message(db, "chat-0", f"late-{batch}", NOW, 26 * batch + 25)
                latest = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            f.follow()
            with database.read() as db:
                assert [tuple(row) for row in db.execute(
                    "SELECT locator,revision FROM canonical_change_record WHERE revision>?", (revision,)
                )] == [(latest, revision + 1)]
                assert db.execute("SELECT count(*) FROM canonical_change_record WHERE locator!='' AND revision=?",
                                  (revision,)).fetchone()[0] == 25
        check_summary(f)
        for _ in range(2):
            with database.transaction() as db:
                db.execute("INSERT INTO canonical_change_requests VALUES (?,'conversation','chat-0')", (ACCOUNT,))
                db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+20000 WHERE creator_account_id=?",
                           (ACCOUNT,))
        with database.read() as db:
            assert db.execute("SELECT count(*) FROM canonical_change_record").fetchone()[0] == 1
    finally:
        cleanup(f)


def test_following_beyond_retained_history_recounts_from_current_source(tmp_path, analytics_schema):
    f = make_fixture(tmp_path, conversations=1, messages=1, schema=analytics_schema)
    try:
        f.follow()
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "extra", NOW, 2)
        with f.repositories.database.transaction() as db:
            insert_message(db, "chat-0", "latest", NOW, 3)
            db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+20000 WHERE creator_account_id=?",
                       (ACCOUNT,))
        check_summary(f)
    finally:
        cleanup(f)


def test_edit_moves_across_equal_time_neighbours(tmp_path, analytics_schema):
    f = make_fixture(tmp_path, conversations=1, messages=0, schema=analytics_schema)
    try:
        with f.repositories.database.transaction() as db:
            for i in range(10):
                insert_message(db, 'chat-0', f'tied-{9-i}', NOW, i)
            advance(db)
        _verify(f)
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET winning_source_seq=11 WHERE message_id='tied-7'")
            advance(db)
        _verify(f)
        with f.stores.projections.database.read() as db:
            assert db.execute('SELECT count(*) FROM message_analysis').fetchone()[0] == 10
    finally:
        cleanup(f)


def test_empty_account_has_only_the_creator_and_absent_account_has_no_summary(tmp_path, analytics_schema):
    from app.analytics.message_analysis.read import MessageAnalysisUnavailable

    f = make_fixture(tmp_path, conversations=0, messages=0, schema=analytics_schema)
    try:
        artifact = _verify(f)
        assert [node.properties for node in artifact.nodes] == [{"role": "creator"}]
        with f.rows.snapshot(ACCOUNT) as (state, _):
            assert state.creator_metrics.message_count == state.creator_metrics.conversation_count == 0
            assert state.graph.node_counts_by_kind == {"participant": 1}
            assert state.graph.edge_count == 0
        with pytest.raises(MessageAnalysisUnavailable, match="absent"):
            with f.rows.snapshot("absent-account"):
                pytest.fail("An absent account was allowed to read a graph")
    finally:
        cleanup(f)


def test_exact_response_ranks_future_and_empty(tmp_path, analytics_schema):
    f = make_fixture(tmp_path, conversations=2, messages=0, schema=analytics_schema)
    try:
        _verify(f)
        with f.repositories.database.transaction() as db:
            for i, times in enumerate(((0, 1, 2, 4), (0, 1, 5, 6))):
                for seq, micros in enumerate(times):
                    insert_message(db, f'chat-{i}', f'half-{i}-{seq}', NOW+timedelta(microseconds=micros), seq)
            advance(db)
        result = _verify(f)
        assert result.projection.conversation_metrics[0].median_response_seconds == round((.000001 + .000002)/2, 6)
        # Rounding per conversation changes the creator result by one microsecond.
        assert result.projection.creator_metrics.average_response_seconds == .000002
        with f.rows.snapshot(ACCOUNT) as (state, _):
            assert state.creator_metrics.average_response_seconds == round(5 / 4_000_000, 6) == .000001
    finally:
        cleanup(f)


@pytest.mark.ci_tier("scale")
@pytest.mark.slow
@pytest.mark.parametrize("chats,size", [(500, 10), (1, 4096)])
def test_many_chats_and_long_chats_match_rebuild(tmp_path, analytics_schema, chats, size):
    from app.persistence.retention import CreatorVaultRetention
    f = make_fixture(tmp_path, conversations=chats, messages=size, schema=analytics_schema)
    try:
        _verify(f)
        CreatorVaultRetention(f.repositories.database, clock=lambda: NOW).delete_message(ACCOUNT, "m-0-1")
        _verify(f)
    finally:
        cleanup(f)


@pytest.fixture
def ingestion_store(tmp_path, analytics_schema):
    for path in analytics_schema:
        copyfile(path, tmp_path / path.name)
    f = reopen_fixture(tmp_path, NOW)
    try:
        yield f
    finally:
        cleanup(f)


@pytest.mark.parametrize("append", [False, True], ids=["snapshot", "append"])
def test_fractional_utc_order_matches_rebuild(ingestion_store, append):
    from tests.test_projection_v2 import commit_message_delta, commit_seed, raw_message

    f = ingestion_store
    first = raw_message("whole") | dict(sent_at=NOW.isoformat().replace("+00:00", "Z"))
    later = raw_message("fraction") | dict(direction="outbound",
        sent_at=(NOW + timedelta(microseconds=1)).isoformat().replace("+00:00", "Z"))
    key = commit_seed(f.repositories, account_id=ACCOUNT, messages=[first] if append else [first, later])
    if append:
        f.follow()
        commit_message_delta(f.repositories, key, sequence=1, origin="passive", message=later)
    with f.repositories.database.read() as db:
        stamps = [r[0] for r in db.execute("SELECT sent_at FROM account_messages ORDER BY sent_at")]
        assert stamps == [later["sent_at"], first["sent_at"]]
    actual = check_summary(f)
    assert [m.sent_at for m in actual.projection.message_enrichments] == [NOW, NOW + timedelta(microseconds=1)]


def test_participant_timeline_orders_fraction_after_whole_second(tmp_path, analytics_schema):
    f = make_fixture(tmp_path, conversations=2, messages=0, schema=analytics_schema)
    try:
        with f.repositories.database.transaction() as db:
            for i in range(2):
                at = NOW - timedelta(seconds=2) + timedelta(microseconds=i)
                insert_message(db, f"chat-{i}", f"m{i}", at, i)
            advance(db)
        _verify(f)
    finally:
        cleanup(f)
