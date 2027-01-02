"""Opening, validating and recovering the disposable analysis file."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.analytics.database import ProjectionsDatabase, ReportUpgradeError
from app.analytics.errors import ProjectionStorageUnavailable
from app.analytics.factory import create_analytics_stores
from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
from app.core.config import Settings
from app.persistence import sqlite_api as sqlite3
from app.persistence.database import CanonicalSQLite, LocalSQLite

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


def test_projection_database_path_has_a_separate_default(monkeypatch) -> None:
    monkeypatch.delenv("PROJECTION_DATABASE_PATH", raising=False)
    configured = Settings(_env_file=None)
    assert configured.projection_database_path == Path("projections.sqlite3")
    assert configured.projection_database_path != configured.canonical_database_path


def test_analytics_projection_connections_disable_wal_autocheckpoint(tmp_path: Path) -> None:
    database = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    with database.read() as connection:
        assert connection.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0


def test_canonical_and_projection_paths_must_be_distinct(tmp_path):
    messages = CanonicalSQLite(tmp_path / "one.sqlite3")
    with pytest.raises(ValueError, match="separate files"):
        create_analytics_stores(projections_path=messages.path, canonical_database=messages)


def owner_at(path):
    return LazySQLiteAnalyticsProjectionStore(path, contributions=None, retry_backoff_seconds=0)


@pytest.mark.parametrize("damaged", [False, True])
def test_a_later_start_finishes_the_compaction_that_an_upgrade_owes(tmp_path, monkeypatch, damaged):
    from app.persistence.migrations import MigrationRunner
    from tests.retired_graph_fixture import earlier_catalog

    path = tmp_path / "analytics.sqlite3"
    previous = ProjectionsDatabase(path, migrations_dir=earlier_catalog(tmp_path, 42))
    with previous.transaction() as connection:
        connection.execute("CREATE TABLE fixture_pages(data BLOB)")
        connection.execute("INSERT INTO fixture_pages VALUES(zeroblob(131072))")
        connection.execute("DROP TABLE fixture_pages")
    original = path.stat().st_ino

    def fail(runner, connection):
        error = sqlite3.DatabaseError("synthetic compaction failure")
        error.sqlite_errorcode = 13  # SQLITE_FULL
        raise error

    with monkeypatch.context() as inject:
        inject.setattr(MigrationRunner, "_compact_graph_retirement", fail)
        for _ in range(2):
            owner = owner_at(path)
            for _ in range(2):
                with pytest.raises(ProjectionStorageUnavailable):
                    owner.ensure_ready()
            owner.close()

    if damaged:
        def unreadable(runner, connection):
            error = sqlite3.DatabaseError("synthetic damaged page")
            error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
            raise error

        monkeypatch.setattr(MigrationRunner, "_compact_graph_retirement", unreadable)
    owner = owner_at(path)
    owner.ensure_ready()
    with owner.database.read() as connection:
        # A new file never held what the compaction removes.
        assert damaged or connection.execute("PRAGMA freelist_count").fetchone()[0] == 0
        assert not connection.execute("SELECT 1 FROM sqlite_schema WHERE type='view' "
                                      "AND name='inbox_compaction_pending'").fetchone()
    # A file that can't be read is made again. Any other file is kept.
    assert (path.stat().st_ino != original) is damaged
    owner.close()


@pytest.mark.parametrize("failure", [OSError, ReportUpgradeError])
def test_open_failure_retries_original_file_and_never_acks_absence(tmp_path, monkeypatch, failure):
    path = tmp_path / "analytics.sqlite3"
    database = ProjectionsDatabase(path)
    with database.transaction() as connection:
        connection.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) "
                           "VALUES('example','{}',1,'paused')")
    original = path.stat().st_ino
    owner = owner_at(path)

    def fail():
        raise failure("synthetic observation failed")

    with monkeypatch.context() as inject:
        inject.setattr(owner, "_open_checked_store", fail)
        for _ in range(3):
            with pytest.raises(ProjectionStorageUnavailable):
                owner.ensure_ready()
            with pytest.raises(ProjectionStorageUnavailable), owner.lifecycle_store():
                pytest.fail("failed validation must not acknowledge absence")
            assert owner.startup_readiness() == "unavailable"
            assert owner.database is None
    owner.ensure_ready()
    assert owner.startup_readiness() == "ready" and path.stat().st_ino == original
    with owner.report_read_snapshot() as db:
        assert db.execute("SELECT mode FROM nlp_accounts").fetchone()[0] == "paused"
    owner.close()
    assert LocalSQLite.open_connection_count(path) == 0


@pytest.mark.parametrize("change", ["removed", "exchanged", "different_identity", "unreadable"])
def test_failed_owner_cannot_expose_another_file_and_recovers_once(tmp_path, change):
    path = tmp_path / "analysis.sqlite3"
    owner = owner_at(path)
    owner.ensure_ready()
    old = owner.database
    with old.transaction() as db:
        db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) "
                   "VALUES('example','{}',1,'paused')")
    if change == "different_identity":
        with old.transaction() as db:
            db.execute("UPDATE projection_store_identity SET store_id=lower(hex(randomblob(16)))")
    else:
        path.unlink()
        if change == "exchanged":
            ProjectionsDatabase(path)
        if change == "unreadable":
            path.write_bytes(b"synthetic unreadable file")
    with pytest.raises(ProjectionStorageUnavailable), owner.lifecycle_store():
        pytest.fail("borrowed a changed file")
    owner.ensure_ready()
    owner.ensure_ready()
    assert owner.recovery_count == 2 and owner.database is not old
    with owner.lifecycle_store() as database, database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_accounts").fetchone()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    owner.close()
    assert owner.database is None
    with pytest.raises(ProjectionStorageUnavailable):
        owner.ensure_ready()


def _damage_page(database, name):
    """Damage one encrypted b-tree page after all writers and cached readers have left."""
    with database.read() as db:
        page, = db.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (name,)).fetchone()
        size = int(db.execute("PRAGMA page_size").fetchone()[0])
    assert page > 1
    with database.nothing_kept():
        assert not LocalSQLite.open_connection_count(database.path)
        with database.path.open("r+b") as file:
            offset = (page - 1) * size + 10
            file.seek(offset)
            byte, = file.read(1)
            file.seek(offset)
            file.write(bytes([byte ^ 1]))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["message_analysis_accounts", "message_analysis_time"])
async def test_open_store_rebuilds_after_unreadable_data_or_index_page(tmp_path, name):
    from app.analytics.message_analysis.read import MessageAnalysisUnavailable
    from tests.continuous_analytics_fixture import ACCOUNT, cleanup, make_fixture
    from tests.wait_support import wait_for_test_state

    fixture = make_fixture(tmp_path)
    owner = fixture.stores.projections
    old = owner.database

    def metrics():
        return fixture.rows.read(ACCOUNT, lambda state: state.creator_metrics, timeout=0)

    def refilled():
        try:
            return metrics() == before
        except MessageAnalysisUnavailable:
            return False

    try:
        fixture.follow()
        before = metrics()
        assert before is not None
        _damage_page(old, name)
        with pytest.raises(MessageAnalysisUnavailable, match="opening"):
            metrics()
        # A fresh identity probe still succeeds even after a real read failed.
        with old.read() as db:
            assert db.execute("SELECT store_id FROM projection_store_identity").fetchone()[0] == old.store_identity[-1]
        assert owner.startup_readiness() == "unavailable" and owner.database is None
        with pytest.raises(ProjectionStorageUnavailable), owner.lifecycle_store():
            pytest.fail("lent a withdrawn analysis store")
        with pytest.raises(ProjectionStorageUnavailable), owner.report_read_snapshot():
            pytest.fail("read a withdrawn report")
        fixture.rows.start()
        await wait_for_test_state(refilled)
        assert owner.startup_readiness() == "ready" and owner.recovery_count == 2
        assert owner.database.store_identity != old.store_identity
        with owner.database.read() as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        cleanup(fixture)


@pytest.mark.parametrize("source", ["analysis_io", "canonical"])
def test_revalidation_keeps_intact_analysis_file(tmp_path, source, monkeypatch):
    from app.persistence.database import is_sound
    from tests.continuous_analytics_fixture import cleanup, make_fixture

    fixture = make_fixture(tmp_path)
    owner = fixture.stores.projections
    old = owner.database
    canonical = fixture.repositories.database
    monkeypatch.setattr(owner, "_quarantine_unlocked", lambda: pytest.fail("set aside intact analysis"))
    try:
        fixture.follow()
        if source == "canonical":
            _damage_page(canonical, "account_heads")
            # A canonical error can cross both loans. Neither owner can assume
            # that the error is proof of damage to its own file.
            with pytest.raises(sqlite3.DatabaseError), old.read(), canonical.read() as db:
                db.execute("SELECT * FROM account_heads").fetchall()
            assert not is_sound(canonical.path)
        else:
            error = sqlite3.OperationalError("synthetic read failure")
            error.sqlite_errorcode = 266  # SQLITE_IOERR_READ
            with pytest.raises(sqlite3.OperationalError), old.read():
                raise error
        assert not is_sound(owner.path)
        owner.ensure_ready()
        assert owner.database.store_identity == old.store_identity
        assert owner.database.opening_file_identity == old.opening_file_identity
        with owner.database.read() as db:
            assert db.execute("SELECT count(*) FROM message_analysis").fetchone()[0] == 9
        assert is_sound(owner.path)
        if source == "canonical":
            assert not is_sound(canonical.path)
    finally:
        cleanup(fixture)


def test_open_store_stays_ready_during_writer_contention(tmp_path):
    owner = LazySQLiteAnalyticsProjectionStore(tmp_path / "analytics.sqlite3", contributions=None, busy_timeout_ms=0)
    owner.ensure_ready()
    store = owner.database
    with store.transaction():
        with pytest.raises(sqlite3.OperationalError, match="locked"), store.transaction():
            pytest.fail("unexpected second writer")
        owner.ensure_ready()
        assert owner.startup_readiness() == "ready" and owner.database is store
    assert owner.recovery_count == 1
    owner.close()


def test_first_open_refuses_a_withdrawn_validation_before_handoff(tmp_path, monkeypatch):
    from app.persistence.database import mark_damaged

    owner = owner_at(tmp_path / "analytics.sqlite3")
    original = ProjectionsDatabase.open_verified

    def withdraw(*args, **kwargs):
        store = original(*args, **kwargs)
        mark_damaged(store.path)
        return store

    with monkeypatch.context() as inject:
        inject.setattr(ProjectionsDatabase, "open_verified", withdraw)
        with pytest.raises(ProjectionStorageUnavailable):
            owner.ensure_ready()
    assert owner.startup_readiness() == "unavailable" and not owner.recovery_count
    owner.ensure_ready()
    assert owner.startup_readiness() == "ready" and owner.recovery_count == 1
    owner.close()


def test_startup_waits_for_exclusive_access_and_rejects_replaced_candidate(tmp_path, monkeypatch):
    path = tmp_path / "analytics.sqlite3"
    store = ProjectionsDatabase(path)
    owner = owner_at(path)
    with store.read(), pytest.raises(ProjectionStorageUnavailable):
        owner.ensure_ready()
    assert owner.database is None
    checked = ProjectionsDatabase.open_verified
    candidates = []

    def exchange(*args, **kwargs):
        candidate = checked(*args, **kwargs)
        candidates.append(candidate)
        assert owner.database is None
        if len(candidates) == 1:
            candidate.opening_file_identity = (0, 0)
        return candidate

    monkeypatch.setattr(ProjectionsDatabase, "open_verified", exchange)
    owner.ensure_ready()
    assert len(candidates) == 2 and owner.database is candidates[1]
    owner.close()
    assert LocalSQLite.open_connection_count(path) == 0


def _observe_startup_validation_cache(
    monkeypatch, path: Path, initial: int, *, restore_failure=False, validation_failure=None,
):
    from app.persistence.database import _TrackedConnection

    path = path.resolve()
    original_execute = _TrackedConnection.execute
    original_authorizer = _TrackedConnection.set_authorizer
    observed = {"checks": [], "handoffs": [], "closing_cache": [], "connections": []}
    restore_error = RuntimeError("synthetic cache restoration failed")

    def observing(lend):
        @contextmanager
        def observed_connection(database, **options):
            with lend(database, **options) as connection:
                if database.path != path:
                    yield connection
                    return
                original_execute(connection, f"PRAGMA cache_size={initial}")
                observed["connections"].append(connection)
                try:
                    yield connection
                finally:
                    observed["closing_cache"].append(
                        original_execute(connection, "PRAGMA cache_size").fetchone()[0])
        return observed_connection

    def execute(connection, sql, *args, **kwargs):
        normalized = sql.strip().lower().rstrip(";")
        if connection._tracked_path == path:
            if normalized in {"pragma integrity_check", "pragma foreign_key_check"}:
                observed["checks"].append((connection, normalized,
                    original_execute(connection, "PRAGMA cache_size").fetchone()[0],
                    original_execute(connection, "PRAGMA foreign_keys").fetchone()[0],
                    original_execute(connection, "PRAGMA synchronous").fetchone()[0]))
                if validation_failure is not None:
                    raise validation_failure
            if (restore_failure and normalized == f"pragma cache_size={initial}"
                    and any(row[0] is connection for row in observed["checks"])):
                raise restore_error
        return original_execute(connection, sql, *args, **kwargs)

    def set_authorizer(connection, callback):
        if connection._tracked_path == path and callback is not None:
            observed["handoffs"].append((connection,
                original_execute(connection, "PRAGMA cache_size").fetchone()[0],
                connection.in_transaction,
                original_execute(connection, "PRAGMA query_only").fetchone()[0]))
        return original_authorizer(connection, callback)

    # A read has a connection of the running app, and a migration opens its own.
    for lending in ("read", "fresh"):
        monkeypatch.setattr(ProjectionsDatabase, lending, observing(getattr(ProjectionsDatabase, lending)))
    monkeypatch.setattr(_TrackedConnection, "execute", execute)
    monkeypatch.setattr(_TrackedConnection, "set_authorizer", set_authorizer)
    return observed, restore_error


@pytest.mark.parametrize("initial", [-4096, 800])
@pytest.mark.parametrize("mode", ["ordinary", "protected"])
def test_analytics_full_validation_scopes_cache_before_protected_reader(
    tmp_path: Path, monkeypatch, initial: int, mode: str,
) -> None:
    from app.analytics.database import STARTUP_VALIDATION_CACHE_KIB

    database = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    observed, _ = _observe_startup_validation_cache(monkeypatch, database.path, initial)
    readers = []

    def reader(connection):
        readers.append(connection)
        assert connection.in_transaction
        return connection.execute("SELECT COUNT(*) FROM message_analysis").fetchone()[0]

    if mode == "protected":
        assert database.migration_runner.run_with_validated_read(reader) == ([], 0)
        assert observed["handoffs"] == [(readers[0], initial, True, 1)]
    else:
        assert database.migration_runner.run() == []
        assert observed["handoffs"] == []
    assert [row[1] for row in observed["checks"]] == [
        "pragma integrity_check", "pragma foreign_key_check"]
    assert observed["checks"][0][0] is observed["checks"][1][0]
    assert [row[2:] for row in observed["checks"]] == [
        (-STARTUP_VALIDATION_CACHE_KIB, 1, 2)] * 2
    assert observed["closing_cache"] == [initial]
    assert database.open_connection_count(database.path) == 0


@pytest.mark.parametrize("mode", ["protected", "standalone"])
@pytest.mark.parametrize("corruption", ["integrity", "foreign_key"])
@pytest.mark.parametrize("restore_failure", [False, True])
def test_full_validation_rejects_actual_corruption_and_preserves_primary_failure(
    tmp_path: Path, monkeypatch, mode: str, corruption: str, restore_failure: bool,
) -> None:
    from app.analytics.database import STARTUP_VALIDATION_CACHE_KIB
    from app.persistence.migrations import MigrationError

    path = tmp_path / "analytics.sqlite3"
    database = ProjectionsDatabase(path)
    with database.transaction() as connection:
        connection.execute("CREATE TABLE cache_parent (id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE cache_child (value INTEGER CHECK(value > 0),"
                           " parent_id INTEGER REFERENCES cache_parent(id))")
    raw = database.open_detached(path)
    try:
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute("PRAGMA ignore_check_constraints=ON")
        raw.execute("INSERT INTO cache_child VALUES (?, ?)",
                    (0, None) if corruption == "integrity" else (1, 999))
        raw.commit()
    finally:
        raw.close()
    initial = 800
    observed, _ = _observe_startup_validation_cache(
        monkeypatch, path, initial, restore_failure=restore_failure)
    readers = []
    error_type = MigrationError
    message = "integrity check failed" if corruption == "integrity" else "foreign-key check failed"
    run = (lambda: database.migration_runner.run_with_validated_read(readers.append)) if mode == "protected" else database.migration_runner.run
    with pytest.raises(error_type, match=message):
        run()
    assert readers == []
    assert observed["handoffs"] == []
    assert [row[1] for row in observed["checks"]] == (
        ["pragma integrity_check"] if corruption == "integrity" else
        ["pragma integrity_check", "pragma foreign_key_check"])
    assert all(row[2:] == (-STARTUP_VALIDATION_CACHE_KIB, 1, 2)
               for row in observed["checks"])
    assert observed["closing_cache"] == [
        -STARTUP_VALIDATION_CACHE_KIB if restore_failure else initial]
    assert database.open_connection_count(path) == 0


@pytest.mark.parametrize("restore_failure", [False, True])
def test_protected_full_validation_cancellation_never_reaches_reader(
    tmp_path: Path, monkeypatch, restore_failure: bool,
) -> None:
    from app.analytics.database import STARTUP_VALIDATION_CACHE_KIB

    database = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    cancelled = asyncio.CancelledError()
    observed, _ = _observe_startup_validation_cache(
        monkeypatch, database.path, -4096,
        restore_failure=restore_failure, validation_failure=cancelled)
    readers = []
    with pytest.raises(asyncio.CancelledError) as failure:
        database.migration_runner.run_with_validated_read(readers.append)
    assert failure.value is cancelled
    assert readers == []
    assert observed["handoffs"] == []
    assert observed["closing_cache"] == [
        -STARTUP_VALIDATION_CACHE_KIB if restore_failure else -4096]
    assert database.open_connection_count(database.path) == 0


@pytest.mark.parametrize("mode", ["protected", "standalone"])
def test_successful_full_pair_does_not_handoff_when_cache_restoration_fails(
    tmp_path: Path, monkeypatch, mode: str,
) -> None:
    path = tmp_path / "analytics.sqlite3"
    database = ProjectionsDatabase(path)
    observed, restore_error = _observe_startup_validation_cache(
        monkeypatch, path, -4096, restore_failure=True)
    readers = []
    run = (lambda: database.migration_runner.run_with_validated_read(readers.append)) if mode == "protected" else database.migration_runner.run
    with pytest.raises(RuntimeError) as failure:
        run()
    assert failure.value is restore_error
    assert [row[1] for row in observed["checks"]] == [
        "pragma integrity_check", "pragma foreign_key_check"]
    assert readers == []
    assert observed["handoffs"] == []
    assert database.open_connection_count(path) == 0


@pytest.mark.parametrize("statement", ["PRAGMA cache_size=-16", "PRAGMA query_only=OFF", "COMMIT"])
def test_protected_reader_still_rejects_cache_and_snapshot_mutation(
    tmp_path: Path, monkeypatch, statement: str,
) -> None:
    from app.persistence.migrations import MigrationError

    database = ProjectionsDatabase(tmp_path / "analytics.sqlite3")
    observed, _ = _observe_startup_validation_cache(monkeypatch, database.path, 800)
    readers = []

    def reader(connection):
        readers.append(connection)
        with pytest.raises(sqlite3.DatabaseError):
            connection.execute(statement)
        assert connection.in_transaction
        return connection.execute("SELECT COUNT(*) FROM message_analysis").fetchone()[0]

    with pytest.raises(MigrationError, match="reader changed its scope"):
        database.migration_runner.run_with_validated_read(reader)
    assert observed["handoffs"] == [(readers[0], 800, True, 1)]
    assert observed["closing_cache"] == [800]
    assert database.open_connection_count(database.path) == 0
