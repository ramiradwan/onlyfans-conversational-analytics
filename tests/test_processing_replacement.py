"""Processing across native backup, replacement and cancellation."""
from datetime import timedelta
from threading import Event, Thread

import pytest

from app.persistence.database import LocalSQLite, ProcessingConnections, SQLiteConfigurationError
from app.persistence.backup import backup_canonical_database
from app.persistence.retention_restore import restore_canonical_with_deletion_barriers
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_canonical_execution import authority_basis
from tests.test_knowledge_contributions import data
from tests.test_nlp_shared_residence import retained, turn_sources
from tests.test_nlp_canonical_execution import execution

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


def test_processing_history_must_be_reacquired_after_restore(data, tmp_path):
    fixture, repo, *_ = data
    store = repo.database
    saved = tmp_path / 'canonical.backup'
    with ProcessingConnections(store) as owner:
        with store.read(connections=owner) as db:
            initial = tuple(db.execute('SELECT store_id,restore_incarnation FROM knowledge_store_identity').fetchone())
        backup_canonical_database(store, saved)
        with store.read(connections=owner) as db:
            assert db.execute('SELECT 1').fetchone()[0] == 1
        restore_canonical_with_deletion_barriers(saved, store.path, now=fixture.clock.now, overwrite=True)
        with pytest.raises(SQLiteConfigurationError, match='history changed'):
            with store.read(connections=owner):
                pytest.fail('replacement adopted by an old batch')
    with ProcessingConnections(store) as owner, store.read(connections=owner) as db:
        current = tuple(db.execute('SELECT store_id,restore_incarnation FROM knowledge_store_identity').fetchone())
        assert current[0] == initial[0] and current[1] != initial[1]


def test_busy_worker_leaves_no_reader_or_writer_and_stops_cleanly(turn_sources):
    from tests.test_nlp_residence_connections import kept_connection_slots, truncating_checkpoint_completes

    engine, x = turn_sources
    waiting, release, stop = Event(), Event(), Event()
    results = []
    def held(name, *args):
        if name == 'analyze':
            waiting.set()
            assert release.wait(20)
    engine.engine.hook = held
    x.runner.cancellation_check = stop.is_set
    def run():
        try:
            x.runner.process_batch(ACCOUNT)
        except AssertionError as error:
            import traceback
            results.append(traceback.extract_tb(error.__traceback__)[-1].filename)
    thread = Thread(target=run)
    thread.start()
    try:
        assert waiting.wait(15)
        slots = kept_connection_slots()
        assert len(slots) == 3
        for slot in slots:
            assert not slot.busy and not slot.connection.in_transaction
            assert truncating_checkpoint_completes(slot.database)
            with LocalSQLite.exclusive_lifecycle(slot.path):
                assert LocalSQLite.open_connection_count(slot.path) == 0
        assert not kept_connection_slots()
        stop.set()
    finally:
        release.set()
        thread.join(30)
    assert not thread.is_alive() and not kept_connection_slots()
    # The fixture worker asserts that the callback is clear before delivering a reply.
    assert len(results) == 1 and results[0].endswith('test_nlp_processing_publication.py')
    with x.repository.database.read() as db:
        assert db.execute("SELECT COUNT(*) FROM knowledge_jobs WHERE state='committed'").fetchone()[0] == 0
    # The unsealed attempt retains its lease across the worker stop.
    x.f.clock.now += timedelta(seconds=121)
    stop.clear()
    assert x.runner.process_batch(ACCOUNT)
    assert not kept_connection_slots()
