"""Kept store connections across one worker residence."""
from contextlib import closing
from threading import Thread

import pytest

from app.persistence import database as database_module
from app.persistence.database import LocalSQLite
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_canonical_execution import authority_basis, execution  # noqa: F401
from tests.test_nlp_shared_residence import retained, saved_records, turn_sources  # noqa: F401

pytestmark = pytest.mark.ci_tier('integration')


def truncating_checkpoint_completes(database):
    """A truncating checkpoint finishes only when no connection holds a snapshot or a write."""
    with closing(database.connect()) as other:
        other.execute('PRAGMA busy_timeout = 0')
        busy, _, _ = other.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
    return busy == 0


def counts():
    with database_module._CONNECTION_COUNTS_LOCK:
        return dict(database_module._CONNECTION_COUNTS)


def test_the_worker_receives_each_source_with_no_kept_transaction_or_snapshot(turn_sources):
    e, x = turn_sources
    before = counts()
    seen = []

    def hook(name, request, *_):
        if name == 'analyze':
            slots = [slot for slot in kept_connection_slots() if slot.connection is not None]
            seen.append(dict(
                stores={slot.path.name for slot in slots},
                busy=[slot.busy for slot in slots],
                open=[slot.connection.in_transaction for slot in slots],
                checkpoints=[truncating_checkpoint_completes(slot.database) for slot in slots]))
    e.engine.hook = hook
    assert x.runner.process_batch(ACCOUNT)
    assert len(seen) >= 2 and len(saved_records(x)) == 2
    for call in seen:
        assert len(call['stores']) >= 2
        assert not any(call['busy']) and not any(call['open'])
        assert all(call['checkpoints'])
    assert kept_connection_slots() == ()
    assert counts() == before


def test_a_lifecycle_operation_during_the_worker_call_is_not_obstructed(turn_sources):
    e, x = turn_sources
    entered, refused = [], []

    def hook(name, request, *_):
        if name == 'analyze' and not entered:
            slots = [slot for slot in kept_connection_slots() if slot.connection is not None]
            paths = sorted({slot.path for slot in slots}, key=str)
            assert len(paths) >= 2

            def lifecycle():
                for path in paths:
                    try:
                        with LocalSQLite.exclusive_lifecycle(path):
                            entered.append(path.name)
                    except database_module.StartupValidationUnavailable:
                        refused.append(path.name)
            worker = Thread(target=lifecycle)
            worker.start()
            worker.join(30)
            assert not worker.is_alive()
    e.engine.hook = hook
    assert x.runner.process_batch(ACCOUNT)
    assert entered and refused == []
    assert len(saved_records(x)) == 2
    assert kept_connection_slots() == ()


@pytest.mark.parametrize('stop', ['worker_failure', 'stop_flag'])
def test_a_stopped_residence_leaves_no_connection_open(turn_sources, monkeypatch, stop):
    e, x = turn_sources
    before = counts()
    calls = []

    def hook(name, request, *_):
        if name == 'analyze':
            calls.append(len(kept_connection_slots()))
            if stop == 'worker_failure':
                raise ValueError('nlp_transport_failure')
    e.engine.hook = hook
    if stop == 'worker_failure':
        with pytest.raises(ValueError, match='nlp_transport_failure'):
            x.runner.process_batch(ACCOUNT)
    else:
        finish = x.runner._finish_source

        def finish_then_stop(*args, **kwargs):
            result = finish(*args, **kwargs)
            x.runner.cancellation_check = lambda: True
            return result
        monkeypatch.setattr(x.runner, '_finish_source', finish_then_stop)
        assert x.runner.process_batch(ACCOUNT)
        assert len(saved_records(x)) == 1
    assert calls and calls[0] >= 2
    assert kept_connection_slots() == ()
    assert counts() == before



def kept_connection_slots():
    with database_module._CONNECTION_COUNTS_LOCK:
        return tuple(slot for slots in database_module._PROCESSING.values() for slot in slots or ())
