"""Operations of the running app use open connections again. Each one finds its store as with a new connection."""
from __future__ import annotations

from contextlib import closing, nullcontext
from datetime import timedelta
from os import link
from pathlib import Path
import re
from shutil import copyfile
from threading import Event, Thread, current_thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.database import ProjectionsDatabase
from app.persistence import database as database_module, sqlite_api as sqlite3
from app.persistence.backup import SQLiteBackupError, _pinned_read_snapshot, create_online_backup
from app.persistence.database import (
    KEPT_SECONDS, PROJECTION_KEY_SCOPE, AuthSQLite, CanonicalSQLite, LocalSQLite, ProjectionsSQLite, SQLiteConfigurationError,
    StartupValidationUnavailable, keep_connections, mark_sound, sound_and_closed)
from app.persistence.history import ProjectionRepository, utc_now
from app.persistence.migrations import MigrationRunner
from app.persistence.private_files import apply_private_file_security
from tests.kept_connections import connections_kept
from tests.message_analysis_fixture import World
from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]

INSERT, COUNT = "INSERT INTO entries VALUES (zeroblob(100))", "SELECT count(*) FROM entries"
# What the app sets when it opens or makes a file, or does with a PRAGMA that takes a value.
NOT_LEFT_OVER = {"key", "cipher_memory_security", "cipher_plaintext_header_size", "journal_mode", "user_version",
                 "wal_checkpoint", "table_info", "index_info", "index_list", "integrity_check"}
LONG = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<400000) SELECT count(*) FROM n"
STORES = dict(canonical=CanonicalSQLite, auth=AuthSQLite, analytics=ProjectionsDatabase,
              inbox=lambda path, **options: ProjectionsSQLite(path, key_scope=PROJECTION_KEY_SCOPE, **options))
named = lambda *names: pytest.mark.parametrize("store", names, indirect=True)


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """Make each kind of store once, with a schema of more than one page, and give out copies."""
    root, files = tmp_path_factory.mktemp("made"), {}
    (root / "catalog").mkdir()
    (root / "catalog" / "0001_entries.sql").write_text("CREATE TABLE entries(value BLOB);\n" + "".join(
        f"CREATE TABLE other_{number}(value TEXT /* {'-' * 900} */);\n" for number in range(12)), encoding="utf-8")

    def opened(name, path):
        if name == "analytics":
            return ProjectionsDatabase(path, migrations_dir=root / "catalog")
        return STORES[name](path)

    def copied(name, folder):
        if name not in files:
            files[name] = root / f"{name}.sqlite3"
            new = opened(name, files[name])
            if name != "analytics":
                MigrationRunner(new, migrations_dir=root / "catalog").run()
        apply_private_file_security(copyfile(files[name], folder / f"{name}.sqlite3"))
        store = opened(name, folder / f"{name}.sqlite3")
        store.catalog = root / "catalog"
        return store

    return copied


@pytest.fixture
def store(request, made, tmp_path):
    return made(getattr(request, "param", "canonical"), tmp_path)


@pytest.fixture(scope="module")
def used_store(made, tmp_path_factory):
    """One store for the cases that differ only in what an operation leaves."""
    store = made("canonical", tmp_path_factory.mktemp("used"))
    add(store)
    add(store)
    return store


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(database_module, "monotonic", lambda: clock.now)
    return clock


@pytest.fixture
def running(store, clock):
    with connections_kept():
        yield


@pytest.fixture
def opened(monkeypatch):
    """The files of the openings."""
    connect, files = sqlite3.connect, []

    def counted(location, *args, **options):
        files.append(str(location))
        return connect(location, *args, **options)

    monkeypatch.setattr(sqlite3, "connect", counted)
    return files


def count(store) -> int:
    return LocalSQLite.open_connection_count(store.path)


def wal(store) -> Path:
    return store.path.with_name(store.path.name + "-wal")


def add(store) -> None:
    with store.transaction() as connection:
        connection.execute(INSERT)


def remove(store) -> None:
    with store.deletion_transaction("account") as connection:
        connection.execute("DELETE FROM entries")


def entries(store) -> int:
    with store.read() as connection:
        return connection.execute(COUNT).fetchone()[0]


@named(*STORES)
def test_operations_of_the_running_app_use_one_connection(store, opened, clock):
    def operations():
        add(store)
        assert entries(store) > 0
        with store.read_snapshot() as connection:
            assert connection.execute(COUNT).fetchone()[0] > 0
        assert store.read_or_transaction(lambda _: None, lambda connection: connection.execute(COUNT).fetchone()[0]) > 0

    mark_sound(store.path)
    operations()
    # Outside the running app every operation opens the file and leaves it closed.
    assert len(opened) == 4 and count(store) == 0 and sound_and_closed(store.path)
    opened.clear()
    with connections_kept():
        for _ in range(3):
            operations()
        assert len(opened) == 1 and count(store) == 1 and not sound_and_closed(store.path)
    assert sound_and_closed(store.path) and not wal(store).exists()


def test_a_message_and_a_read_of_its_analysis_open_nothing(analytics_schema, tmp_path, opened, clock):
    for source, name in zip(analytics_schema, ("canonical", "projections", "analytics-projections")):
        copyfile(source, tmp_path / f"{name}.sqlite3")
    # The inbox applies retention against the history clock.
    world = World(tmp_path, now=utc_now())
    [account] = world.accounts
    inbox = ProjectionRepository(ProjectionRepository.open_database(tmp_path / "projections.sqlite3"), world.history)

    seconds = iter(range(9, 0, -1))

    def arrives(chat):
        message = world.add_message(account, chat, world.now - timedelta(seconds=next(seconds)))
        inbox.catch_up(account.name)
        [shown] = [row for row in inbox.window_snapshot(account.name)["conversations"] if row["conversation_id"] == chat]
        assert shown["latest_message"]["message_id"] == message
        world.follow()
        with world.read(account) as values:
            assert values

    with world.opened():
        chat = world.add_chat(account)
        arrives(chat)
        while inbox.inbox_index_pending(account.name):
            inbox.index_inbox_slice(account.name)
        for more in (0, 20):
            world.fill(account, more, more // 10)
            arrives(chat)
            opened.clear()
            arrives(chat)
            assert opened == []
            # The message store keeps its log from one message to the next.
            assert wal(world.messages).stat().st_size > 0


def settings(connection) -> dict:
    """Every value that the engine tells about the connection, except of its keys. The rest are actions and facts of the file."""
    names = [row[0] for row in connection.execute("PRAGMA pragma_list")]
    others = {"incremental_vacuum", "optimize", "integrity_check", "quick_check", "foreign_key_check", "shrink_memory", "wal_checkpoint",
              "data_version", "schema_version", "page_count", "freelist_count"}
    return {name: tuple(row) for name in names if name not in others and not re.search("key$|cipher|^hex|^text", name)
            and (row := connection.execute(f"PRAGMA {name}").fetchone())}


def shape(connection) -> dict:
    """What an operation can see of its connection."""
    return dict(
        settings=settings(connection),
        files=[row[1] for row in connection.execute("PRAGMA database_list") if row[1] != "temp"],
        temporary=[row[0] for row in connection.execute("SELECT name FROM temp.sqlite_schema")],
        functions={(row[0], row[4]) for row in connection.execute("PRAGMA function_list")},
        attributes=set(vars(connection)) - {"_opening", "_tracking_closed"},
        python=(connection.in_transaction, connection.row_factory, connection.text_factory, connection.isolation_level))


def pragma(name, value):
    return lambda connection, _: connection.execute(f"PRAGMA {name}={value}")


def statement(*texts):
    return lambda connection, _: [connection.execute(text) for text in texts]


def attribute(name, value):
    return lambda connection, _: setattr(connection, name, value)


LEFTOVERS = dict(
    open_transaction=statement("BEGIN IMMEDIATE", INSERT),
    read_transaction=statement("BEGIN", COUNT),
    running_statement=lambda connection, held: held.append(connection.execute("SELECT value FROM entries")),
    query_only=pragma("query_only", "ON"),
    foreign_keys=pragma("foreign_keys", "OFF"),
    recursive_triggers=pragma("recursive_triggers", "OFF"),
    synchronous=pragma("synchronous", "OFF"),
    busy_timeout=pragma("busy_timeout", 7),
    cache_size=pragma("cache_size", 7),
    wal_autocheckpoint=pragma("wal_autocheckpoint", 7),
    temp_store=pragma("temp_store", "MEMORY"),
    secure_delete=pragma("secure_delete", "FAST"),
    ignore_check_constraints=pragma("ignore_check_constraints", "ON"),
    temporary_table=statement("CREATE TEMP TABLE left_over(value)"),
    temporary_view=statement("CREATE TEMP VIEW left_over AS SELECT 1"),
    temporary_trigger=statement("CREATE TEMP TRIGGER left_over AFTER INSERT ON main.entries BEGIN DELETE FROM entries; END"),
    attached_file=statement("ATTACH ':memory:' AS other"),
    authorizer=lambda connection, _: connection.set_authorizer(lambda *_: sqlite3.SQLITE_DENY),
    progress_handler=lambda connection, _: connection.set_progress_handler(lambda: True, 1),
    trace=lambda connection, held: connection.set_trace_callback(lambda sql: held.append(sql) if sql == COUNT else None),
    row_factory=attribute("row_factory", None),
    text_factory=attribute("text_factory", bytes),
    isolation_level=attribute("isolation_level", "DEFERRED"),
    function=lambda connection, _: connection.create_function("left_over", 0, lambda: 1),
    replaced_function=lambda connection, held: connection.create_function("count", 1, lambda _: held.append(COUNT)),
    python_attribute=attribute("left_over", 1),
    rollback_only=lambda connection, _: connection._mark_rollback_only(),
)


@pytest.mark.parametrize("leave", LEFTOVERS.values(), ids=LEFTOVERS)
def test_nothing_of_an_operation_reaches_the_next_one(used_store, clock, leave):
    store, held = used_store, []
    with connections_kept():
        with closing(store.connect()) as connection:
            new = shape(connection)
        with store.read() as connection:
            before = connection.execute(COUNT).fetchone()[0]
            leave(connection, held)
        kept, seen = held[:1], len(held)
        with store.read() as connection:
            assert shape(connection) == new
            assert connection.execute(COUNT).fetchone()[0] == before
        assert len(held) == seen
        # No read of the earlier operation holds the log.
        with closing(store.open_detached(store.path)) as other:
            assert other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        add(store)
        assert entries(store) == before + 1
        kept.clear()


def test_every_setting_that_the_app_changes_is_set_back():
    changed = {name.lower() for file in Path(database_module.__file__).parents[1].rglob("*") if file.suffix in (".py", ".sql")
               for name in re.findall(r"PRAGMA\s+(?:main\.)?(\w+)\s*[=(]", file.read_text(encoding="utf-8"), re.IGNORECASE)}
    assert changed - set(database_module._SETTINGS) == NOT_LEFT_OVER


def test_an_operation_that_has_ended_cannot_use_its_connection(store, running):
    for _ in range(2):
        with store.transaction() as connection:
            connection.execute(INSERT)
        for use in ("execute", "executemany", "executescript", "cursor"):
            with pytest.raises(sqlite3.ProgrammingError, match="has ended"):
                getattr(connection, use)(*{"execute": (INSERT,), "executemany": (INSERT, [()]), "executescript": (INSERT,)}.get(use, ()))
    assert entries(store) == 2 and count(store) == 1


def test_reused_connection_reads_a_fresh_snapshot_after_an_insert(analytics_schema, tmp_path, running):
    copyfile(analytics_schema[0], tmp_path / "canonical.sqlite3")
    copyfile(analytics_schema[2], tmp_path / "analytics-projections.sqlite3")
    world = World(tmp_path)
    [account] = world.accounts
    chat = world.add_chat(account)
    with world.messages.read() as connection:
        source = HistoryAnalyticsSource(world.history, connection=connection)
        before = source.account_read_model(account.name)
        assert not connection.in_transaction
        world.add_message(account, chat, world.now)
        after = source.account_read_model(account.name)
        assert not connection.in_transaction
        assert before.conversations[chat]["messages"] == []
        assert len(after.conversations[chat]["messages"]) == 1
        assert before.source_token != after.source_token


def test_an_operation_that_fails_ends_with_its_connection(store, running):
    for operation in (store.read, store.transaction, store.read_snapshot):
        assert entries(store) == 0 and count(store) == 1
        with pytest.raises(ValueError), operation() as connection:
            assert connection.execute(COUNT).fetchone()[0] == 0
            raise ValueError
        assert count(store) == 0


def test_operations_side_by_side_have_their_own_connections(store, running, opened):
    with store.read_snapshot() as first:
        assert first.execute(COUNT).fetchone()[0] == 0
        add(store)
        with store.read() as second:
            assert second is not first and second.execute(COUNT).fetchone()[0] == 1
        assert first.execute(COUNT).fetchone()[0] == 0
    assert len(opened) == count(store) == 2
    many = [store.read() for _ in range(database_module._KEPT_PER_FILE + 1)]
    assert len({id(each.__enter__()) for each in many}) == len(many)
    for each in many:
        each.__exit__(None, None, None)
    assert count(store) == database_module._KEPT_PER_FILE


def test_only_a_commit_with_changes_is_reported(store, running):
    reported = []
    with store.observe_commits(lambda: reported.append(1)):
        for changes in (True, False, True, False):
            with store.transaction() as connection:
                connection.execute(INSERT if changes else COUNT)
    assert len(reported) == 2


@named("auth")
def test_only_a_change_renews_the_evidence_of_the_sign_in_store(store, running):
    renewed = []
    store.finalize_evidence = lambda connection: renewed.append(connection.total_changes)
    for changes in (True, False, True, False):
        with store.transaction() as connection:
            assert connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 1
            connection.execute(INSERT if changes else COUNT)
    assert renewed == [1, 2]


def test_each_borrower_brings_its_own_waiting_time_and_end(store, running, opened):
    stopped = Event()
    other = store.ending_with(stopped, busy_timeout_ms=10)
    waits = "PRAGMA busy_timeout"
    for _ in range(2):
        with store.read() as connection:
            assert connection.execute(waits).fetchone()[0] == 5_000
            assert connection.execute(LONG).fetchone()[0] == 400_000
        with other.read() as connection:
            assert connection.execute(waits).fetchone()[0] == 10 and other.owns_connection(connection)
            stopped.set()
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                connection.execute(LONG)
    assert len(opened) == 1


@named(*STORES)
def test_exclusive_work_gets_the_file_alone(store, running, tmp_path):
    add(store)
    with store.read(), store.read():
        pass
    assert count(store) == 2
    with LocalSQLite.exclusive_lifecycle(store.path):
        assert count(store) == 0 and not wal(store).exists()
        assert entries(store) == 1 and count(store) == 0
        # The file can be replaced, and the next operation reads the new one.
        apply_private_file_security(copyfile(store.path, tmp_path / "copy"))
        add(store)
        (tmp_path / "copy").replace(store.path)
    assert entries(store) == 1 and count(store) == 1


def test_exclusive_work_refuses_a_running_operation_and_its_connection_is_not_kept(store, running):
    with store.read() as connection:
        with pytest.raises(StartupValidationUnavailable), LocalSQLite.exclusive_lifecycle(store.path):
            pytest.fail("the file is in use")
        assert connection.execute(COUNT).fetchone()[0] == 0
    assert count(store) == 0


@pytest.fixture
def failing_close(monkeypatch):
    """The next closing of a connection fails."""
    close, failures = database_module._TrackedConnection._close_native, [1]

    def failing(connection):
        if failures:
            failures.pop()
            raise sqlite3.OperationalError("synthetic")
        close(connection)

    monkeypatch.setattr(database_module._TrackedConnection, "_close_native", failing)


@pytest.mark.parametrize("next_work", ["read", "exclusive"])
@pytest.mark.parametrize("ending", ["idle", "failed_operation"])
def test_a_connection_that_does_not_close_stays_counted_and_is_tried_again(store, running, failing_close, ending, next_work):
    with store.read() as first:
        pass
    with pytest.raises(sqlite3.OperationalError, match="synthetic"):
        if ending == "idle":
            with LocalSQLite.exclusive_lifecycle(store.path):
                pytest.fail("the file is in use")
        with store.read():
            raise ValueError
    assert count(store) == 1
    if next_work == "read":
        with store.read() as second:
            assert second is not first and count(store) == 1
    else:
        with LocalSQLite.exclusive_lifecycle(store.path):
            assert count(store) == 0


def test_a_connection_goes_back_to_the_object_that_opened_it(store, running, opened):
    other = CanonicalSQLite(store.path)
    assert entries(other) == entries(store) == 0
    assert len(opened) == count(store) == 2
    # Nothing can use the connections of an object that is gone.
    del other
    assert entries(store) == 0
    assert len(opened) == 2 and count(store) == 1


def test_a_connection_of_other_files_is_closed(store, running, opened):
    with store.read(), store.read():
        pass
    [_, last] = database_module._IDLE[store.path]
    last._secured_file_identities = None
    with pytest.raises(SQLiteConfigurationError):
        entries(store)
    assert len(opened) == 2 and count(store) == 0
    assert entries(store) == 0 and len(opened) == 3


@named("canonical", "inbox", "analytics")
@pytest.mark.parametrize("during_migration", [False, True])
def test_an_operation_that_keeps_nothing_still_checks_the_files(store, tmp_path, during_migration):
    with (connections_kept() if during_migration else nullcontext(),
          store.nothing_kept() if during_migration else nullcontext()):
        link(store.path, tmp_path / "second")
        with pytest.raises(SQLiteConfigurationError):
            entries(store)
        assert count(store) == 0


@pytest.mark.parametrize("warm", [False, True])
def test_a_second_name_prevents_opening_and_reuse(store, running, opened, tmp_path, warm):
    if warm:
        add(store)
    opened.clear()
    link(store.path, tmp_path / "second")
    with pytest.raises(SQLiteConfigurationError):
        entries(store)
    assert not opened and count(store) == 0
    (tmp_path / "second").unlink()
    assert entries(store) == entries(store) == int(warm) and len(opened) == 1


def test_a_snapshot_requiring_wal_cannot_change_a_restored_journal(store, running):
    with store.fresh() as connection:
        assert connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
    with pytest.raises(SQLiteConfigurationError, match="did not enter WAL"), store.read_snapshot(require_wal=True):
        pytest.fail("the snapshot changed the journal mode")
    with closing(store.open_detached(store.path, read_only=True)) as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    with store.read() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_a_backup_does_not_create_a_missing_store(store, running):
    with store.read_snapshot():
        pass
    with LocalSQLite.exclusive_lifecycle(store.path):
        store.path.unlink()
    with pytest.raises(sqlite3.OperationalError), _pinned_read_snapshot(store):
        pytest.fail("the source is missing")
    assert not store.path.exists() and count(store) == 0


@named(*STORES)
@pytest.mark.parametrize("operation", ["read", "read_snapshot", "transaction"])
@pytest.mark.parametrize("state", ["cold", "retired", "disappears_at_open"])
def test_a_borrow_never_creates_a_missing_store(store, operation, state, monkeypatch):
    if state == "retired":
        with connections_kept():
            entries(store)
            assert count(store) == 1
        assert count(store) == 0
    if state == "disappears_at_open":
        connect = sqlite3.connect

        def without_file(*args, **options):
            store.path.unlink()
            return connect(*args, **options)

        monkeypatch.setattr(sqlite3, "connect", without_file)
    else:
        store.path.unlink()
    with connections_kept():
        with pytest.raises(sqlite3.OperationalError), getattr(store, operation)():
            pytest.fail("the store was recreated")
    assert not store.path.exists() and count(store) == 0


def damage(store, *, schema=False, table="entries") -> bytes:
    """Overwrite a page of the file under the connection that stays open, and return the whole file."""
    with store.read() as connection:
        roots = {row[0] for row in connection.execute("SELECT rootpage FROM sqlite_schema")}
        page = next(number for number in range(2, 100) if number not in roots) if schema else connection.execute(
            "SELECT rootpage FROM sqlite_schema WHERE name=?", (table,)).fetchone()[0]
        # An app that runs beside the test reads this file and empties its WAL too, and SQLite refuses a second checkpoint
        # at once. A checkpoint that waits for readers holds up writers, so each try ends without waiting.
        connection.execute("PRAGMA busy_timeout=0")
        last = monotonic() + TEST_WAIT_SECONDS
        while connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            assert monotonic() < last, "The WAL stayed in use."
            sleep(0.001)
    whole = store.path.read_bytes()
    with store.path.open("r+b") as file:
        file.seek((page - 1) * 4096 + 100)
        file.write(bytes(1000))
    mark_sound(store.path)
    return whole


@named(*STORES)
def test_the_next_read_meets_a_damaged_page(store, running):
    add(store)
    assert entries(store) == 1
    damage(store)
    with pytest.raises(sqlite3.DatabaseError):
        entries(store)
    assert store.path not in database_module._SOUND


def test_a_damaged_page_of_the_schema_shows_within_the_age_limit(store, running, clock, opened):
    add(store)
    opened.clear()
    damage(store, schema=True)
    clock.now = KEPT_SECONDS - 1
    assert entries(store) == 1 and opened == []
    clock.now = KEPT_SECONDS
    with pytest.raises(sqlite3.DatabaseError):
        entries(store)
    assert store.path not in database_module._SOUND


def test_a_connection_that_reached_the_age_limit_is_not_used_again(store, running, clock):
    with store.read() as first:
        clock.now = KEPT_SECONDS
    with store.read() as second:
        assert second is not first and count(store) == 1


@pytest.mark.parametrize("work", ["backup", "migration"])
def test_a_backup_and_a_migration_meet_a_damaged_page_of_the_schema_at_once(store, running, opened, tmp_path, work):
    add(store)
    damage(store, schema=True)
    opened.clear()
    assert entries(store) == 1 and opened == []
    with pytest.raises((sqlite3.DatabaseError, SQLiteBackupError)) as refusal:
        if work == "backup":
            create_online_backup(store, tmp_path / "backup", store_name="canonical", high_water_reader=lambda _: {})
        else:
            MigrationRunner(store, migrations_dir=store.catalog).run()
    expected = f"{store.path.as_uri()}?mode=rw" if work == "backup" else str(store.path)
    assert "malformed" in str(refusal.value.__cause__ or refusal.value) and expected in opened
    assert store.path not in database_module._SOUND


@pytest.fixture
def meanwhile(monkeypatch):
    """Let another thread do its work right before or after the next attempt to empty a log, up to where it would try itself."""
    def arrange(moment, work):
        arrived, locks = Event(), database_module._connection_locks

        def run():
            try:
                work()
            finally:
                arrived.set()

        def locks_of(path):
            if current_thread() is thread:
                # Two attempts side by side could fail each other.
                thread.waits = not locks(path)[1].acquire(blocking=False)
                if not thread.waits:
                    locks(path)[1].release()
                arrived.set()
            return locks(path)

        def meet():
            thread.start()
            assert arrived.wait(60)

        class Cursor(sqlite3.Cursor):
            def execute(self, sql, *values):
                first = "wal_checkpoint" in sql and thread.ident is None
                if first and moment == "before":
                    meet()
                result = super().execute(sql, *values)
                if first and moment == "after":
                    meet()
                return result

        thread = Thread(target=run)
        monkeypatch.setattr(database_module, "_connection_locks", locks_of)
        monkeypatch.setattr(sqlite3, "Cursor", Cursor)
        return thread

    return arrange


@named(*STORES)
@pytest.mark.parametrize("moment", ["before", "after"])
def test_of_two_writers_that_end_together_the_last_one_leaves_an_empty_log(store, running, meanwhile, moment):
    """The message store does so after a removal. The others do as after their last connection closes."""
    write = remove if store.store_name == "canonical" else add
    add(store)
    with store.read(), store.read():
        pass
    other = meanwhile(moment, lambda: write(store))
    write(store)
    other.join()
    assert wal(store).stat().st_size == 0 and entries(store) == (0 if write is remove else 3)


def test_of_a_removal_and_a_reader_that_end_together_the_last_one_leaves_an_empty_log(store, running, meanwhile):
    add(store)
    reader = store.read_snapshot()
    assert reader.__enter__().execute(COUNT).fetchone()[0] == 1
    other = meanwhile("after", lambda: reader.__exit__(None, None, None))
    remove(store)
    other.join()
    assert other.waits and wal(store).stat().st_size == 0 and entries(store) == 0 and count(store) == 2


@pytest.mark.parametrize("last", ["backup", "failed_operation", "connection_that_is_not_kept"])
def test_the_log_is_empty_after_a_removal_also_when_the_last_connection_closes(store, running, last):
    add(store)
    with pytest.raises(ValueError) if last == "failed_operation" else nullcontext():
        with _pinned_read_snapshot(store) if last == "backup" else store.read_snapshot() as reader:
            reader = getattr(reader, "connection", reader)
            assert reader.execute(COUNT).fetchone()[0] == 1
            remove(store)
            assert wal(store).stat().st_size > 0 and count(store) == 2
            if last == "failed_operation":
                raise ValueError
            if last == "connection_that_is_not_kept":
                reader.create_function("left_over", 0, lambda: 1)
    assert wal(store).stat().st_size == 0 and count(store) == 1 and entries(store) == 0


def test_a_failed_attempt_to_empty_the_log_leaves_it_to_the_next_operation(store, running, failing_close, monkeypatch):
    """The connection of the attempt is closed, or tried again when that fails too."""
    class Cursor(sqlite3.Cursor):
        def execute(self, sql, *values):
            if "wal_checkpoint" in sql:
                raise sqlite3.OperationalError("synthetic")
            return super().execute(sql, *values)

    add(store)
    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "Cursor", Cursor)
        remove(store)
    assert count(store) == 1 and wal(store).stat().st_size > 0
    with store.read() as connection:
        assert count(store) == 1 and connection.execute(COUNT).fetchone()[0] == 0
    assert wal(store).stat().st_size == 0


@named("inbox", "auth", "analytics")
def test_a_reader_that_ends_last_empties_the_log(store, running):
    add(store)
    with store.read_snapshot() as reader:
        assert reader.execute(COUNT).fetchone()[0] == 1
        add(store)
        assert wal(store).stat().st_size > 0
    assert wal(store).stat().st_size == 0 and entries(store) == 2




def test_removed_rows_leave_the_log_as_soon_as_no_reader_needs_them(store, running):
    add(store)
    assert wal(store).stat().st_size > 0
    remove(store)
    assert wal(store).stat().st_size == 0
    add(store)
    with store.read_snapshot() as last:
        assert last.execute(COUNT).fetchone()[0] == 1
        with store.read_snapshot() as first:
            assert first.execute(COUNT).fetchone()[0] == 1
            remove(store)
            assert wal(store).stat().st_size > 0
        assert wal(store).stat().st_size > 0 and last.execute(COUNT).fetchone()[0] == 1
    assert wal(store).stat().st_size == 0 and entries(store) == 0


@named(*STORES)
def test_the_log_stays_bounded_over_many_commits(store, running):
    """Also beside other open connections, as long as they don't read."""
    with store.read(), store.read(), store.read():
        pass
    largest, written = 0, 60 * 160_000
    for _ in range(60):
        with store.transaction() as connection:
            connection.execute("INSERT INTO entries VALUES (zeroblob(160000))")
        largest = max(largest, wal(store).stat().st_size)
    # SQLite starts the log again after the commit that takes it over a thousand pages.
    assert largest < 1_000 * 4_120 + 2 * 160_000 < written / 2


@named(*STORES)
def test_the_end_of_the_app_closes_every_file(store, running):
    add(store)
    with store.read() as used:
        keep_connections(False)
        assert used.execute(COUNT).fetchone()[0] == 1
    assert count(store) == 0 and not wal(store).exists()
    assert entries(store) == 1 and count(store) == 0
