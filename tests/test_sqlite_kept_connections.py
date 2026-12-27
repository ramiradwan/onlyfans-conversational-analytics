"""Explicit processing operations over encrypted files."""
from __future__ import annotations

from contextlib import closing, nullcontext
import os
from threading import Event, Thread

import pytest

from app.persistence import database as database_module
from app.persistence.database import CanonicalSQLite, LocalSQLite, SQLiteConfigurationError
from tests.kept_connections import connections_kept

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]

KEY = b'k' * 32


def residence(*owners):
    return database_module.ProcessingConnections(*owners)


def initialize(path):
    database = CanonicalSQLite(path, encryption_key=KEY)
    with database.fresh(create=True) as connection:
        connection.execute('CREATE TABLE knowledge_store_identity(singleton INTEGER PRIMARY KEY, store_id, restore_incarnation)')
        connection.execute("INSERT INTO knowledge_store_identity VALUES (1,lower(hex(randomblob(16))),lower(hex(randomblob(16))))")
        connection.execute('CREATE TABLE authoritative_pair(singleton INTEGER PRIMARY KEY,auth_store_id,canonical_store_id,installation_id,incarnation,valid)')
        connection.execute('CREATE TABLE sample (value INTEGER NOT NULL)')
        connection.executemany('INSERT INTO sample VALUES (?)', [(1,), (2,), (3,)])
    assert LocalSQLite.open_connection_count(database.path) == 0
    return database


@pytest.fixture
def store(tmp_path):
    return initialize(tmp_path / 'kept.sqlite3')


def count(connection):
    return connection.execute('SELECT count(*) FROM sample').fetchone()[0]


def values(database):
    with closing(database.connect()) as other:
        return [row[0] for row in other.execute('SELECT value FROM sample ORDER BY value')]


def insert_elsewhere(database, value):
    with closing(database.connect()) as other:
        other.execute('INSERT INTO sample VALUES (?)', (value,))


def truncate(database):
    with closing(database.connect()) as other:
        other.execute('PRAGMA busy_timeout = 0')
        return tuple(other.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone())


def native_opens(database, monkeypatch):
    opened = []
    connect = database.connect
    def track():
        db = connect()
        opened.append(db)
        return db
    monkeypatch.setattr(database, 'connect', track)
    return opened


def test_a_kept_read_sees_another_connections_commit_after_an_unfinished_cursor(store, monkeypatch):
    opened = native_opens(store, monkeypatch)
    with residence(store) as owner:
        with store.read(connections=owner) as first:
            rows = first.execute('SELECT value FROM sample ORDER BY value')
            assert rows.fetchone()[0] == 1
        insert_elsewhere(store, 4)
        assert truncate(store) == (0, 0, 0)
        with store.read(connections=owner) as following:
            assert following is not first and count(following) == 4
            assert not store.owns_connection(first)
            with pytest.raises(SQLiteConfigurationError):
                count(first)
            assert not hasattr(rows, 'connection')
        with store.read_snapshot() as independent:
            assert count(independent) == 4
            assert independent is not opened[0]
        assert len(opened) == 4 and not opened[0]._tracking_closed
    assert all(c._tracking_closed for c in opened)


def test_kept_connections_hold_no_snapshot_or_transaction_between_operations(store):
    with residence(store) as owner:
        with store.read(connections=owner) as connection:
            held = connection.execute('SELECT value FROM sample ORDER BY value')
            held.fetchone()
        insert_elsewhere(store, 4)
        assert truncate(store) == (0, 0, 0)
        with store.read_snapshot() as connection:
            count(connection)
        with store.transaction(connections=owner) as connection:
            connection.execute('INSERT INTO sample VALUES (5)')
        insert_elsewhere(store, 6)
        assert truncate(store) == (0, 0, 0)
        assert LocalSQLite.open_connection_count(store.path) == 1
        assert held is not None
    assert LocalSQLite.open_connection_count(store.path) == 0


def test_checkpoint_control_with_a_pinned_statement(store):
    with closing(store.connect()) as db:
        cursor = db.execute('SELECT value FROM sample')
        assert cursor.fetchone()[0] == 1
        insert_elsewhere(store, 4)
        assert truncate(store)[0] == 1
        cursor.close()
        assert truncate(store) == (0, 0, 0)


def test_a_failed_or_unfinished_write_never_reaches_the_next_operation(store, monkeypatch):
    opened = native_opens(store, monkeypatch)
    with residence(store) as owner:
        with pytest.raises(RuntimeError, match='stopped'):
            with store.transaction(connections=owner) as connection:
                connection.execute('INSERT INTO sample VALUES (7)')
                raise RuntimeError('stopped')
        assert opened[0]._tracking_closed
        with pytest.raises(database_module.sqlite3.Error):
            with store.read(connections=owner) as connection:
                connection.execute('BEGIN IMMEDIATE')
        with store.transaction(connections=owner) as connection:
            assert count(connection) == 3
            connection.execute('INSERT INTO sample VALUES (10)')
    assert values(store) == [1, 2, 3, 10]


@pytest.mark.parametrize('method', ['set_busy_timeout', 'set_busy_handler', 'set_authorizer',
    'set_trace_callback', 'set_progress_handler', 'blobopen', 'open_blob', 'executescript',
    'create_function', 'create_collation', 'cursor', 'commit', 'rollback', 'close', 'set_key',
    'reset_key', 'create_window_function', 'enable_load_extension', 'total_changes'])
def test_connection_state_does_not_carry_into_the_next_operation(store, method):
    with residence(store) as owner:
        with store.read(connections=owner) as connection:
            assert not hasattr(connection, method)
            with pytest.raises(AttributeError):
                connection.row_factory = None
            with pytest.raises(AttributeError):
                connection.marker = 'set'
        with store.read(connections=owner) as connection:
            assert type(connection.execute('SELECT 1').fetchone()) is database_module.sqlite3.Row
            assert not hasattr(connection, 'marker')


def test_a_nested_operation_on_the_same_store_opens_its_own_connection(store, monkeypatch):
    opened = native_opens(store, monkeypatch)
    with residence(store) as owner:
        with store.transaction(connections=owner) as outer:
            outer.execute('INSERT INTO sample VALUES (11)')
            with store.read(connections=owner) as inner:
                assert inner is not outer and count(inner) == 3
                assert len(opened) == 2 and not opened[1]._tracking_closed
            assert opened[1]._tracking_closed and count(outer) == 4
        with store.read(connections=owner) as again:
            assert len(opened) == 2 and count(again) == 4


@pytest.mark.parametrize('ending', ['returns', 'raises'])
def test_the_block_keeps_one_connection_per_store_and_closes_them_at_its_end(store, tmp_path, ending):
    second = initialize(tmp_path / 'second.sqlite3')
    with pytest.raises(RuntimeError, match='stopped') if ending == 'raises' else nullcontext():
        with residence(store, second) as owner:
            for value in range(20, 30):
                with store.read(connections=owner) as connection:
                    count(connection)
                with store.transaction(connections=owner) as connection:
                    connection.execute('INSERT INTO sample VALUES (?)', (value,))
                with second.read(connections=owner) as connection:
                    connection.execute('SELECT 1').fetchone()
                assert LocalSQLite.open_connection_count(store.path) == 1
                assert LocalSQLite.open_connection_count(second.path) == 1
            if ending == 'raises':
                raise RuntimeError('stopped')
    assert LocalSQLite.open_connection_count(store.path) == 0
    assert LocalSQLite.open_connection_count(second.path) == 0
    assert len(values(store)) == 13
    with pytest.raises(SQLiteConfigurationError):
        with store.read(connections=owner):
            pytest.fail('retired owner accepted')


def test_an_exclusive_lifecycle_operation_closes_idle_kept_connections(store, tmp_path):
    with residence(store) as owner:
        with store.read(connections=owner) as first:
            assert count(first) == 3
        moved = []
        def quarantine():
            with LocalSQLite.exclusive_lifecycle(store.path):
                for suffix in ('', '-wal', '-shm'):
                    source = tmp_path / f'{store.path.name}{suffix}'
                    if source.exists():
                        os.replace(source, tmp_path / f'quarantined{suffix}')
                        moved.append(suffix)
                initialize(store.path)
        worker = Thread(target=quarantine)
        worker.start()
        worker.join(30)
        assert not worker.is_alive() and '' in moved
        with pytest.raises(SQLiteConfigurationError):
            with store.read(connections=owner):
                pytest.fail('old history accepted')
        with store.read() as fresh:
            assert count(fresh) == 3
    assert LocalSQLite.open_connection_count(store.path) == 0


def test_other_threads_never_receive_a_kept_connection(store):
    seen = []
    with residence(store) as owner:
        with store.read(connections=owner) as kept:
            def other():
                for attempt in (lambda: count(kept), lambda: store.read(connections=owner).__enter__()):
                    try:
                        attempt()
                    except SQLiteConfigurationError:
                        seen.append(True)
                with store.read() as connection:
                    seen.append(connection is not kept)
            worker = Thread(target=other)
            worker.start()
            worker.join(30)
            assert not worker.is_alive() and seen == [True, True, True]
            assert count(kept) == 3


@pytest.mark.parametrize('sql,allowed', [
    ('SELECT 1', True),
    ('  \n -- note\n PRAGMA query_only = ON', False),
    ('pragma main.busy_timeout=5', False),
    ('PRAGMA table_info(sample)', False),
    ('PRAGMA wal_checkpoint(PASSIVE)', False),
    ('PRAGMA data_version', False),
    ('PRAGMA cache_size=-1024', False),
    ('PRAGMA foreign_keys(0)', False),
    ('/* x */ CREATE TEMP TABLE t (v)', False),
    ("ATTACH DATABASE ':memory:' AS other", False),
    (' ' * 4096 + 'SELECT 1', True),
    ('; PRAGMA query_only=ON', False),
    ('PRAGMA "query_only"=ON', False),
    ('SELECT last_insert_rowid(), changes(), total_changes()', False),
    ('INSERT INTO sample VALUES (12)', False),
    ('COMMIT', False),
])
def test_statements_are_classified_by_the_state_they_leave(store, sql, allowed):
    with residence(store) as owner:
        with store.read(connections=owner) as db:
            if allowed:
                assert db.execute(sql).fetchone()[0] == 1
            else:
                with pytest.raises(database_module.sqlite3.Error):
                    db.execute(sql)
        with store.read(connections=owner) as db:
            assert count(db) == 3


def test_a_different_owner_of_the_same_path_is_not_interchangeable(store):
    other = CanonicalSQLite(store.path, encryption_key=KEY)
    with residence(store) as owner:
        with store.read(connections=owner) as db:
            assert store.owns_connection(db) and not other.owns_connection(db)
        with pytest.raises(SQLiteConfigurationError):
            with other.read(connections=owner):
                pytest.fail('wrong owner admitted')
        with store.read() as fresh:
            assert LocalSQLite.open_connection_count(store.path) == 2
            assert fresh is not db


@pytest.mark.parametrize('point', ['recheck', 'return', 'rollback'])
def test_failure_never_strands_an_idle_handle(store, monkeypatch, point):
    opened = native_opens(store, monkeypatch)
    with residence(store) as owner:
        with store.read(connections=owner) as db:
            assert count(db) == 3
        def fail(*args):
            raise OSError('injected')
        with monkeypatch.context() as patch:
            if point == 'recheck':
                from app.persistence.database import _ProcessingSlot
                patch.setattr(_ProcessingSlot, '_checked_files', fail)
            elif point == 'return':
                patch.setattr(store, '_restrict_permissions', fail)
            else:
                patch.setattr(opened[0], 'rollback', fail)
            with pytest.raises(OSError, match='injected'):
                with store.transaction(connections=owner) as db:
                    db.execute('INSERT INTO sample VALUES (4)')
                    if point == 'rollback':
                        raise ValueError()
        assert opened[0]._tracking_closed
        assert LocalSQLite.open_connection_count(store.path) == 0
        with store.read(connections=owner) as db:
            assert count(db) == 3 and len(opened) == 2


def test_an_operation_that_ends_last_empties_the_log_after_a_removal(store):
    log = store.path.with_name(store.path.name + '-wal')
    with connections_kept(), residence(store) as owner:
        with store.transaction(immediate=False, connections=owner) as db:
            assert count(db) == 3
            with store.deletion_transaction('account') as other:
                other.execute('DELETE FROM sample')
            assert log.stat().st_size > 0 and count(db) == 3
        assert log.stat().st_size == 0
        with store.read(connections=owner) as db:
            assert count(db) == 0


def test_generator_close_and_cancellation_settle_before_the_next_read(store):
    from asyncio import CancelledError

    with residence(store) as owner:
        def pending():
            with store.transaction(connections=owner) as db:
                db.execute('INSERT INTO sample VALUES (5)')
                yield db
        generator = pending()
        lease = next(generator)
        generator.close()
        assert not store.owns_connection(lease)
        with pytest.raises(CancelledError):
            with store.transaction(connections=owner) as db:
                db.execute('INSERT INTO sample VALUES (6)')
                raise CancelledError()
        assert truncate(store) == (0, 0, 0)
        assert values(store) == [1, 2, 3]


def test_exclusive_admission_never_borrows_a_processing_handle(store):
    with residence(store) as owner:
        with store.read(connections=owner) as db:
            assert count(db) == 3
        with store.exclusive_lifecycle(store.path):
            assert store.open_connection_count(store.path) == 0
            with store.read(connections=owner) as db:
                assert count(db) == 3
            assert store.open_connection_count(store.path) == 0
        with store.read(connections=owner):
            assert store.open_connection_count(store.path) == 1


def test_exclusive_refusal_retires_an_active_lease_on_return(store):
    with residence(store) as owner:
        with store.read(connections=owner) as db:
            rejected = Event()
            def exclusive():
                try:
                    with store.exclusive_lifecycle(store.path):
                        pytest.fail('writer passed an active owner')
                except database_module.StartupValidationUnavailable:
                    rejected.set()
            worker = Thread(target=exclusive)
            worker.start()
            worker.join(10)
            assert rejected.is_set() and count(db) == 3
        assert store.open_connection_count(store.path) == 0
        with store.exclusive_lifecycle(store.path):
            pass


def test_slow_native_close_blocks_replacement_until_the_handle_is_gone(store, monkeypatch):
    closing_now, finish = Event(), Event()
    close = database_module._TrackedConnection._close_native
    def delayed(db):
        closing_now.set()
        assert finish.wait(10)
        close(db)
    monkeypatch.setattr(database_module._TrackedConnection, '_close_native', delayed)
    def use():
        with residence(store) as owner, store.read(connections=owner) as db:
            assert count(db) == 3
    worker = Thread(target=use)
    worker.start()
    try:
        assert closing_now.wait(5)
        assert store.open_connection_count(store.path) == 1
        with pytest.raises(database_module.StartupValidationUnavailable):
            with store.exclusive_lifecycle(store.path):
                pytest.fail('close still pending')
    finally:
        finish.set()
        worker.join(10)
    assert not worker.is_alive() and not store.open_connection_count(store.path)


def test_a_new_handle_waits_for_a_closing_one_before_it_checks_the_files(store, monkeypatch):
    closing_now, finish, checked = Event(), Event(), Event()
    other, counts = store.connect(), []
    close, identity = database_module._TrackedConnection._close_native, database_module.private_file_identity
    def delayed(db):
        if db is other:
            closing_now.set()
            assert finish.wait(10)
        close(db)
    def observed(*args, **options):
        checked.set()
        return identity(*args, **options)
    def use():
        with residence(store) as owner, store.read(connections=owner) as db:
            counts.append(count(db))
    monkeypatch.setattr(database_module._TrackedConnection, '_close_native', delayed)
    workers = [Thread(target=other.close), Thread(target=use)]
    workers[0].start()
    try:
        assert closing_now.wait(5)
        monkeypatch.setattr(database_module, 'private_file_identity', observed)
        workers[1].start()
        assert not checked.wait(.5)
    finally:
        finish.set()
        for worker in workers:
            worker.join(10)
    assert counts == [3]


@pytest.mark.parametrize('change', ['incarnation', 'pair', 'invalid'])
def test_history_and_pair_changes_invalidate_an_open_handle(store, change):
    with residence(store) as owner:
        with store.read(connections=owner) as db:
            assert count(db) == 3
        with store.transaction() as other:
            if change == 'incarnation':
                other.execute("UPDATE knowledge_store_identity SET restore_incarnation=lower(hex(randomblob(16)))")
            else:
                other.execute("INSERT INTO authoritative_pair SELECT 1,lower(hex(randomblob(16))),store_id,'installation',"
                              "lower(hex(randomblob(16))),? FROM knowledge_store_identity", (int(change == 'pair'),))
        with pytest.raises(SQLiteConfigurationError):
            with store.read(connections=owner):
                pytest.fail('stale lease')
        assert store.open_connection_count(store.path) == 0



def test_checkpoint_control_with_a_pinned_incremental_blob(store):
    with store.transaction() as db:
        db.execute('INSERT INTO sample VALUES (zeroblob(16))')
    with closing(store.connect()) as reader:
        with closing(reader.open_blob('sample', 'value', 4, True)) as blob:
            assert len(blob.read(1)) == 1
            insert_elsewhere(store, 5)
            assert truncate(store)[0] == 1
        assert truncate(store) == (0, 0, 0)


def test_one_failed_native_close_keeps_its_debt_and_retries(store, tmp_path, monkeypatch):
    second = initialize(tmp_path / 'second.db')
    opened = native_opens(second, monkeypatch)
    with pytest.raises(OSError):
        with residence(store, second) as owner:
            for database in (store, second):
                with database.read(connections=owner) as db:
                    assert count(db) == 3
            def unavailable():
                raise OSError()
            monkeypatch.setattr(opened[0], '_close_native', unavailable)
    assert store.open_connection_count(store.path) == 0
    assert second.open_connection_count(second.path) == 1
    with pytest.raises(OSError):
        with second.exclusive_lifecycle(second.path):
            pytest.fail('exclusive work without a native close')
    monkeypatch.undo()
    with second.exclusive_lifecycle(second.path):
        assert second.open_connection_count(second.path) == 0
    assert second.path not in database_module._PROCESSING


def test_registration_cannot_race_a_drained_exclusive_owner(store):
    admitted, completed = Event(), Event()
    def borrow():
        with residence(store) as owner:
            admitted.set()
            with store.read(connections=owner) as db:
                assert count(db) == 3
            completed.set()

    with residence(store) as owner:
        with store.read(connections=owner) as db:
            assert count(db) == 3
        with store.exclusive_lifecycle(store.path):
            worker = Thread(target=borrow)
            worker.start()
            assert admitted.wait(10)
            assert not completed.is_set()
            assert store.open_connection_count(store.path) == 0
        worker.join(10)
        assert completed.is_set()
    assert store.open_connection_count(store.path) == 0


def test_explicit_worker_has_only_its_declared_stores(store):
    with pytest.raises(SQLiteConfigurationError):
        residence()
    with pytest.raises(SQLiteConfigurationError):
        residence(store, store, store, store)


def test_busy_wait_and_progress_configuration_are_local_to_their_owner(store, monkeypatch):
    opened = native_opens(store, monkeypatch)
    with residence(store) as owner:
        with store.read(connections=owner) as read:
            assert count(read) == 3
        with store.read() as fresh:
            fresh.execute('PRAGMA busy_timeout=1')
            fresh.execute('CREATE TEMP TABLE scratch (value)')
            fresh.set_progress_handler(lambda: 1, 1)
            with pytest.raises(database_module.sqlite3.OperationalError):
                count(fresh)
        with store.read(connections=owner) as read:
            assert count(read) == 3
            assert not read.execute("SELECT 1 FROM sqlite_temp_schema WHERE name='scratch'").fetchall()
        assert opened[0].execute('PRAGMA busy_timeout').fetchone()[0] == store.busy_timeout_ms
        assert opened[0].execute('PRAGMA query_only').fetchone()[0] == 0


def test_residence_keeps_one_store_per_exact_pair(tmp_path):
    from app.persistence.database import AuthSQLite
    auth = AuthSQLite(tmp_path / 'auth.db', encryption_key=KEY)
    canonical = initialize(tmp_path / 'canonical.db')
    with auth.fresh(create=True) as db:
        db.execute('CREATE TABLE auth_store_identity(singleton INTEGER PRIMARY KEY, store_id)')
        db.execute('CREATE TABLE authoritative_pair(singleton INTEGER PRIMARY KEY,auth_store_id,canonical_store_id,installation_id,incarnation,valid)')
        db.execute("INSERT INTO auth_store_identity VALUES (1,lower(hex(randomblob(16))))")
        db.execute("INSERT INTO authoritative_pair SELECT 1,store_id,lower(hex(randomblob(16))),"
                   "'installation',lower(hex(randomblob(16))),1 FROM auth_store_identity")
    with residence(auth, canonical) as owner:
        with auth.read(connections=owner) as db:
            assert db.execute('SELECT 1').fetchone()[0] == 1
        with pytest.raises(SQLiteConfigurationError):
            with canonical.read(connections=owner):
                pytest.fail('partial pair admitted')


@pytest.mark.parametrize('bad', ['pair', 'restore'])
def test_first_lease_refuses_unusable_incarnation(store, bad):
    with store.transaction() as other:
        if bad == 'pair':
            other.execute("INSERT INTO authoritative_pair SELECT 1,lower(hex(randomblob(16))),store_id,"
                          "'installation',lower(hex(randomblob(16))),0 FROM knowledge_store_identity")
        else:
            other.execute("UPDATE knowledge_store_identity SET restore_incarnation=?", ('0' * 32,))
    with residence(store) as owner:
        with pytest.raises(SQLiteConfigurationError):
            with store.read(connections=owner):
                pytest.fail('unusable history accepted')
    assert store.open_connection_count(store.path) == 0


def test_native_handle_cannot_migrate_into_a_later_lease(store, monkeypatch):
    opened = native_opens(store, monkeypatch)
    with residence(store) as owner:
        with store.read(connections=owner) as db:
            assert count(db) == 3
        opened[0]._owner_token = object()
        with pytest.raises(SQLiteConfigurationError):
            with store.read(connections=owner):
                pytest.fail('wrong native owner')
    assert opened[0]._tracking_closed




def test_native_close_must_finish_unregistering_before_exclusive_admission(store, monkeypatch):
    uncounted, finish, released = Event(), Event(), Event()
    errors = []
    close = database_module._TrackedConnection.close

    def return_from_close(db):
        close(db)
        uncounted.set()
        assert finish.wait(10)

    def use():
        try:
            with residence(store) as owner, store.read(connections=owner) as db:
                assert count(db) == 3
            released.set()
        except BaseException as error:
            errors.append(type(error))

    monkeypatch.setattr(database_module._TrackedConnection, 'close', return_from_close)
    worker = Thread(target=use)
    worker.start()
    try:
        assert uncounted.wait(10)
        assert store.open_connection_count(store.path) == 0
        with pytest.raises(database_module.StartupValidationUnavailable):
            with store.exclusive_lifecycle(store.path):
                pytest.fail('exclusive work overtook slot retirement')
    finally:
        finish.set()
        worker.join(10)
    assert released.is_set() and not errors
    with store.exclusive_lifecycle(store.path):
        assert store.open_connection_count(store.path) == 0
