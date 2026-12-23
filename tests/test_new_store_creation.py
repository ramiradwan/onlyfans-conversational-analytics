"""A new store is created whole, with the result its migrations give one by one."""
from __future__ import annotations

from contextlib import closing
import subprocess
import sys

import pytest

from app.persistence import sqlite_api as sqlite3
from app.persistence.database import LocalSQLite, ProjectionsSQLite, sound_and_closed
from app.persistence.migrations import MigrationCancelled, MigrationRunner, startup_migration_supervision
from app.persistence.private_files import private_file_identity
from tests.test_desktop_store_upgrade import CLASSES, RANDOM, STORES, admit, contents, install, opened, seed, version
from tests.test_startup_maintenance import ROOT, _owner

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]
each_store = pytest.mark.parametrize("store", STORES.values(), ids=[store.key_scope for store in STORES.values()])
INBOX = STORES["projections.sqlite3"]


def newest(store):
    return len(list(store.catalog.glob("*.sql")))


def backups(root):
    return sorted(root.glob("*backups/*"))


def is_new(root, store):
    schema, rows = contents(root, store)
    return {name for _, name, *_ in schema} == {"schema_migrations", "sqlite_autoindex_schema_migrations_1"} and (
        rows == {"schema_migrations": []} and version(root, store) == 0)


def image(root, store):
    """Schema, rows, ledger, pragmas and file names, except random identities and the time a migration ran."""
    with opened(root, store) as connection:
        order = [tuple(row) for row in connection.execute("SELECT rowid,rootpage,type,name FROM sqlite_schema ORDER BY rowid")]
        pragmas = {name: connection.execute(f"PRAGMA {name}").fetchone()[0] for name in (
            "user_version", "schema_version", "application_id", "auto_vacuum", "encoding", "page_size", "page_count",
            "freelist_count", "journal_mode")}
    path = root / store.filename
    assert private_file_identity(path, repair_permissions=False) and sound_and_closed(path)
    return contents(root, store, RANDOM), order, pragmas, sorted(item.name for item in root.glob(store.filename + "*"))


def watch(patch, root, store):
    """Collect the commits, and the version another connection sees after each migration."""
    commits, versions, connect, migrate = [], [], LocalSQLite.connect, MigrationRunner._apply

    def traced(database, *args, **options):
        connection = connect(database, *args, **options)
        connection.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)
        return connection

    def observed(connection, migration):
        migrate(connection, migration)
        versions.append(version(root, store))

    patch.setattr(LocalSQLite, "connect", traced)
    patch.setattr(MigrationRunner, "_apply", staticmethod(observed))
    return commits, versions


@each_store
def test_new_store_equals_one_migrated_step_by_step(tmp_path, monkeypatch, store):
    whole, stepwise = tmp_path / "whole", tmp_path / "stepwise"
    whole.mkdir()
    stepwise.mkdir()
    with monkeypatch.context() as patch:
        commits, versions = watch(patch, whole, store)
        _owner(store)(whole / store.filename)
    assert commits == ["COMMIT"] and versions == [0] * newest(store)
    assert not backups(whole)
    with monkeypatch.context() as patch:
        patch.setattr(MigrationRunner, "_is_new", staticmethod(lambda connection: False))
        commits, versions = watch(patch, stepwise, store)
        _owner(store)(stepwise / store.filename)
    assert len(commits) >= newest(store) and versions == list(range(1, newest(store) + 1))
    assert len(backups(stepwise)) == 1
    assert image(whole, store) == image(stepwise, store)


@each_store
def test_process_end_before_the_commit_leaves_a_new_store(tmp_path, store):
    script = """
import os, sys, tests.conftest
from pathlib import Path
from app.persistence.database import LocalSQLite
from tests.test_startup_maintenance import _owner, _retained_stores
connect = LocalSQLite.connect
def traced(database, *args, **options):
    connection = connect(database, *args, **options)
    connection.set_trace_callback(lambda sql: os._exit(91) if sql == 'COMMIT' else None)
    return connection
LocalSQLite.connect = traced
path = Path(sys.argv[1])
_owner(next(store for store in _retained_stores() if store.filename == path.name))(path)
"""
    root, created = tmp_path / "root", tmp_path / "created"
    root.mkdir()
    created.mkdir()
    child = subprocess.run([sys.executable, "-B", "-c", script, str(root / store.filename)], cwd=ROOT, timeout=60)
    assert child.returncode == 91
    assert is_new(root, store)
    admit(install(root))
    _owner(store)(root / store.filename)
    _owner(store)(created / store.filename)
    assert contents(root, store, RANDOM) == contents(created, store, RANDOM)
    assert not backups(root)


@each_store
def test_failed_or_cancelled_creation_leaves_a_new_store(tmp_path, monkeypatch, store):
    path, started, stop, migrate = tmp_path / store.filename, [], newest(store), MigrationRunner._apply

    def fail(connection, migration):
        migrate(connection, migration)
        if migration.version == stop:
            raise RuntimeError("synthetic failure after the last migration")

    def record(connection, migration):
        started.append(migration.version)
        migrate(connection, migration)

    with monkeypatch.context() as patch:
        patch.setattr(MigrationRunner, "_apply", staticmethod(fail))
        with pytest.raises(RuntimeError, match="synthetic failure"):
            _owner(store)(path)
    assert is_new(tmp_path, store)
    with monkeypatch.context() as patch:
        patch.setattr(MigrationRunner, "_apply", staticmethod(record))
        with startup_migration_supervision(lambda: stop // 2 in started), pytest.raises(MigrationCancelled):
            _owner(store)(path)
    assert started == list(range(1, stop // 2 + 1)) and is_new(tmp_path, store)
    _owner(store)(path)
    assert version(tmp_path, store) == stop
    assert not backups(tmp_path)


@each_store
def test_older_store_keeps_its_backup_and_a_commit_per_migration(tmp_path, monkeypatch, store):
    root = tmp_path / "root"
    seed(root, store, 1, tmp_path)
    assert not backups(root)
    commits, versions = watch(monkeypatch, root, store)
    _owner(store)(root / store.filename)
    assert versions == list(range(2, newest(store) + 1)) and len(commits) >= len(versions)
    [backup] = backups(root)
    database = CLASSES[store.key_scope](root / store.filename, key_scope=store.key_scope)
    with closing(database.open_detached(backup, read_only=True)) as connection:
        assert connection.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 1


TABLE = "CREATE TABLE retained(value TEXT)"
TRIGGER = "CREATE TRIGGER schema_migrations AFTER INSERT ON schema_migrations BEGIN SELECT 1; END"


@pytest.mark.parametrize("content,arrives", [(TABLE, "before"), (TRIGGER, "before"), (TABLE, "between")],
                         ids=["table", "trigger-named-like-the-ledger", "table-before-the-write-lock"])
def test_store_with_content_but_no_applied_migration_is_not_new(tmp_path, monkeypatch, content, arrives):
    database, is_new_file, answers = ProjectionsSQLite(
        tmp_path / INBOX.filename, key_scope=INBOX.key_scope), MigrationRunner._is_new, []

    def fill():
        with closing(database.connect()) as connection:
            MigrationRunner._ensure_ledger(connection)
            connection.execute(content)

    def observed(connection):
        answers.append(is_new_file(connection))
        if arrives == "between" and len(answers) == 1:
            fill()
        return answers[-1]

    if arrives == "before":
        fill()
    monkeypatch.setattr(MigrationRunner, "_is_new", staticmethod(observed))
    _, versions = watch(monkeypatch, tmp_path, INBOX)
    _owner(INBOX)(database.path)
    assert answers == ([True, False] if arrives == "between" else [False])
    assert versions == list(range(1, newest(INBOX) + 1))
    [backup] = backups(tmp_path)
    for path in (backup, database.path):
        with closing(database.open_detached(path, read_only=True)) as connection:
            assert connection.execute("SELECT 1 FROM sqlite_schema WHERE sql=?", (content,)).fetchone()


def test_view_in_place_of_the_ledger_is_not_new(tmp_path):
    database = ProjectionsSQLite(tmp_path / INBOX.filename, key_scope=INBOX.key_scope)
    view = "CREATE VIEW schema_migrations AS SELECT 1 AS version,'' AS name,'' AS checksum,'' AS applied_at WHERE 0"
    with closing(database.connect()) as connection:
        connection.execute(view)
    with pytest.raises(sqlite3.OperationalError, match="is a view"):
        MigrationRunner(database, migrations_dir=INBOX.catalog).run()
    assert len(backups(tmp_path)) == 1
    with closing(database.connect()) as connection:
        assert [row[0] for row in connection.execute("SELECT sql FROM sqlite_schema")] == [view]


def test_unfinished_statement_fails_creation(tmp_path):
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    (catalog / "0001_values.sql").write_text("CREATE TABLE held(value TEXT);", encoding="utf-8")
    trigger = "CREATE TRIGGER kept AFTER INSERT ON held BEGIN SELECT ';'; -- ;\n"
    (catalog / "0002_trigger.sql").write_text(trigger, encoding="utf-8")
    database = ProjectionsSQLite(tmp_path / INBOX.filename, key_scope=INBOX.key_scope)
    runner = MigrationRunner(database, migrations_dir=catalog)
    with pytest.raises(sqlite3.OperationalError):
        runner.run()
    assert is_new(tmp_path, INBOX)
    (catalog / "0002_trigger.sql").write_text(trigger + "END;", encoding="utf-8")
    assert runner.run() == [1, 2] and version(tmp_path, INBOX) == 2
