"""A new store is created whole, and an unusable inbox or analysis file is made again."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import subprocess
import sys

import pytest

from app.analytics.database import ProjectionUpgradeError
from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
from app.core.startup_maintenance import StartupRefused
from app.persistence import sqlite_api as sqlite3, upgrade_lifecycle as upgrade
from app.persistence.database import LocalSQLite, ProjectionsSQLite, sound_and_closed
from app.persistence.factory import create_canonical_repositories
from app.persistence.history import ProjectionRepository
from app.persistence.migrations import (DamagedPagesError, MigrationCancelled, MigrationIntegrityError, MigrationRunner,
                                        is_unreadable, naming_damaged_pages, startup_migration_supervision)
from app.persistence.private_files import private_file_identity
from app.persistence.contributions import ContributionRepository
from app.services.retention_maintenance import RetentionMaintenance
from tests import test_projection_v2 as inbox
from tests.test_desktop_store_upgrade import (
    ANALYTICS, CANONICAL, CLASSES, RANDOM, STORES, admit, contents, install, opened, seed, version)
from tests.test_startup_maintenance import ROOT, _owner

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]
each_store = pytest.mark.parametrize("store", STORES.values(), ids=[store.key_scope for store in STORES.values()])
INBOX = STORES["projections.sqlite3"]
REBUILDABLE = (INBOX, ANALYTICS)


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
        with pytest.raises(ProjectionUpgradeError if store is ANALYTICS else RuntimeError) as failed:
            _owner(store)(path)
        error = failed.value.__cause__ if store is ANALYTICS else failed.value
        assert type(error) is RuntimeError and str(error) == "synthetic failure after the last migration"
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
        with database.fresh(create=True) as connection:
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
    with database.fresh(create=True) as connection:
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


def updated(tmp_path):
    """A root whose last desktop update is complete."""
    root = tmp_path / "root"
    seed(root, CANONICAL, newest(CANONICAL) - 1, tmp_path)
    for store in REBUILDABLE:
        _owner(store)(root / store.filename)
    admit(install(root))
    assert upgrade._read_protected(root / upgrade.JOURNAL_FILENAME)["phase"] == "complete"
    return root


def started_once(tmp_path):
    """A root that no desktop update has changed."""
    root = install(tmp_path / "root")
    for store in (CANONICAL, *REBUILDABLE):
        _owner(store)(root / store.filename)
    admit(root)
    assert not (root / upgrade.JOURNAL_FILENAME).exists()
    return root


def start(root):
    """Admit the root and open the inbox and the analysis file as the application does. Names the deferred checks."""
    checks = {}
    admit(root, deferred_checks=checks)
    with startup_migration_supervision(lambda: False, retained_history=tuple(root / name for name in checks)):
        for store in REBUILDABLE:
            if store.filename in checks:
                checks[store.filename]()
            if store is INBOX:
                ProjectionRepository.open_database(root / store.filename)
            else:
                contributions = ContributionRepository(_owner(CANONICAL)(root / CANONICAL.filename).database)
                analysis = LazySQLiteAnalyticsProjectionStore(
                    root / store.filename, contributions=contributions)
                analysis.ensure_ready()
                analysis.close()
    return set(checks)


def damage(path, page, tmp_path=None):
    """Change a page of a closed store, or replace the store by one written with another key. Returns the old bytes."""
    if page == "other-key":
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("OFCA_TEST_DATABASE_MASTER_KEY_HEX", "5a" * 32)
            other = tmp_path / f"other-{path.name}"
            _owner(STORES[path.name])(other)
        path.write_bytes(other.read_bytes())
    else:
        with path.open("r+b") as file:
            file.seek(100 - (4096 if page == "last" else 0), 2 if page == "last" else 0)
            file.write(b"x" * 64)
    return path.read_bytes()


def assert_made_again(root, store, old, tmp_path):
    created = tmp_path / "created"
    created.mkdir(exist_ok=True)
    _owner(store)(created / store.filename)
    assert contents(root, store, RANDOM) == contents(created, store, RANDOM)
    held = b"".join(path.read_bytes() for path in root.rglob("*") if path.is_file())
    assert old[-4096:] not in held and not list(root.glob("*.quarantine*"))


@pytest.mark.parametrize("prepare", [started_once, updated])
@pytest.mark.parametrize("page", ["first", "last", "other-key"])
def test_start_makes_an_unreadable_file_again(tmp_path, prepare, page):
    root = prepare(tmp_path)
    kept = {name: (root / name).read_bytes() for name in ("auth.sqlite3", "canonical.sqlite3")}
    for store, other in (REBUILDABLE, REBUILDABLE[::-1]):
        old, sound = damage(root / store.filename, page, tmp_path), (root / other.filename).read_bytes()
        # Only a read of the whole file finds the damage on the last page.
        assert (store.filename in start(root)) == (page == "last")
        assert_made_again(root, store, old, tmp_path)
        assert (root / other.filename).read_bytes() == sound
    assert start(root) == {"canonical.sqlite3", *(store.filename for store in REBUILDABLE)}
    assert kept == {name: (root / name).read_bytes() for name in kept}


def test_whole_start_brings_back_the_inbox_and_the_summary(tmp_path):
    script = """
import asyncio, json, os, sys
from pathlib import Path
root, account = Path(sys.argv[1]), sys.argv[2]
for name in ('auth', 'canonical', 'projection', 'analytics_projection'):
    file = name.replace('_', '-') + ('s' if 'projection' in name else '') + '.sqlite3'
    os.environ[name.upper() + '_DATABASE_PATH'] = str(root / file)
os.environ['CANONICAL_PERSISTENCE_BACKEND'] = 'sqlite'
from app.core.startup_maintenance import admit_retained_schemas, inspect_retained_state
checks = {}
admit_retained_schemas(inspect_retained_state(root), deferred_checks=checks)
from app import main
from app.persistence import database
from app.persistence.migrations import is_unreadable
from app.services.insights_service import saved_metrics
from tests.test_connections_between_operations import damage

async def run():
    main.app.state.retained_history_checks = checks
    await main.startup_event()
    try:
        await main.app.state.history_startup
        while (summary := saved_metrics(account)) is None:
            await asyncio.sleep(.05)
        manager = main.bridge_store.require(account)
        # A page that opens the account asks for this.
        await manager.project_committed_state(account)
        inbox = manager.projection.window_snapshot(account)
        if len(sys.argv) > 3:
            damage(manager.projection.database, table=sys.argv[3])
            try:
                manager.projection.catch_up(account)
                manager.projection.message_rows(account, 'chat-1', before=None, limit=10)
            except Exception as error:
                assert is_unreadable(error)
            else:
                sys.exit('the damage was not met')
        print(json.dumps([[inbox[part] for part in ('conversations', 'coverage')], [
            summary[part] for part in ('creator_metrics', 'conversation_metrics', 'source_revision')]], default=str))
    finally:
        await main.shutdown_event()
    assert not database._CONNECTION_COUNTS and not list(root.glob('*-wal'))

asyncio.run(run())
"""
    root, sent = tmp_path / "root", (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    root.mkdir()
    inbox.commit_seed(
        create_canonical_repositories("sqlite", canonical_path=root / "canonical.sqlite3"),
        chats=[inbox.chat("chat-1") | {"updated_at": sent}],
        messages=[inbox.raw_message(f"message-{number}") | {"sent_at": sent} for number in range(3)])
    install(root)

    def started(*damaged):
        child = subprocess.run([sys.executable, "-B", "-c", script, str(root), inbox.ACCOUNT, *damaged], cwd=ROOT, text=True,
                               capture_output=True, timeout=120)
        assert child.returncode == 0, child.stderr[-2000:]
        return json.loads(child.stdout.splitlines()[-1])

    before = started()
    assert len(before[0][0]) == 1 and before[1][0]["message_count"] == 3
    for page in ("first", "last"):
        old = {store.filename: damage(root / store.filename, page) for store in REBUILDABLE}
        assert started() == before
        assert not list(root.glob("*.quarantine*"))
        for name, content in old.items():
            assert content[-4096:] not in (root / name).read_bytes()
    # Damage that the running program meets is gone after the next start.
    for table in ("projection_accounts", "projection_messages"):
        assert started(table) == before
        assert started() == before


def test_update_leaves_an_unreadable_file_out(tmp_path):
    root = tmp_path / "root"
    seed(root, CANONICAL, newest(CANONICAL) - 1, tmp_path)
    old = {}
    for store, page in zip(REBUILDABLE, ("first", "last")):
        _owner(store)(root / store.filename)
        old[store.filename] = damage(root / store.filename, page)
    install(root)
    start(root)
    journal = upgrade._read_protected(root / upgrade.JOURNAL_FILENAME)
    assert journal["phase"] == "complete" and set(journal["schemas"]) == {"auth.sqlite3", "canonical.sqlite3"}
    assert version(root, CANONICAL) == newest(CANONICAL)
    for store in REBUILDABLE:
        assert_made_again(root, store, old[store.filename], tmp_path)


@pytest.mark.parametrize("fault", ["folder-key", "messages", "no-messages", "unfinished-update", "checksum", "newer"])
@pytest.mark.parametrize("store", [INBOX, ANALYTICS], ids=["inbox", "analysis"])
def test_start_refuses_and_changes_nothing(tmp_path, monkeypatch, store, fault):
    def stop(phase):
        if phase == "migrating":
            raise RuntimeError("synthetic end of the process")

    path = tmp_path / "root" / store.filename
    if fault == "unfinished-update":
        seed(path.parent, CANONICAL, newest(CANONICAL) - 1, tmp_path)
        for each in REBUILDABLE:
            _owner(each)(path.with_name(each.filename))
        with pytest.raises((RuntimeError, StartupRefused)):
            admit(install(path.parent), on_phase=stop)
        assert store.filename in upgrade._read_protected(path.with_name(upgrade.JOURNAL_FILENAME))["schemas"]
    else:
        started_once(tmp_path)
    if fault in ("checksum", "newer"):
        with closing(ProjectionsSQLite(path, key_scope=store.key_scope).connect()) as connection:
            connection.execute("UPDATE schema_migrations SET checksum='changed' WHERE version=1" if fault == "checksum"
                               else "INSERT INTO schema_migrations VALUES(999,'newer','newer','2026-01-01')")
    elif fault == "folder-key":
        monkeypatch.setenv("OFCA_TEST_DATABASE_MASTER_KEY_HEX", "5a" * 32)
    else:
        damage(path, "first")
    if fault == "messages":
        damage(path.with_name("canonical.sqlite3"), "first")
    elif fault == "no-messages":
        path.with_name("canonical.sqlite3").unlink()
    before = {file: file.read_bytes() for file in path.parent.glob("*.sqlite3*")}
    for options in ({}, {"deferred_checks": {}}):
        with pytest.raises(StartupRefused, match="^retained_schema_incompatible$"):
            admit(path.parent, **options)
    assert before == {file: file.read_bytes() for file in path.parent.glob("*.sqlite3*")}
    assert not list(path.parent.glob("*.quarantine*"))


@pytest.mark.parametrize("ended", ["one-file-left", "before", "during", "created"])
@pytest.mark.parametrize("store", [INBOX, ANALYTICS], ids=["inbox", "analysis"])
def test_start_accepts_an_unfinished_recreation(tmp_path, store, ended):
    script = """
import os, sys, tests.conftest
from pathlib import Path
from app.analytics import resilient_projection_store as analysis
from app.persistence import history as inbox
from app.persistence.database import LocalSQLite
from app.persistence.factory import open_canonical_history
from app.persistence.contributions import ContributionRepository
path, ended, connect, replace = Path(sys.argv[1]), sys.argv[2], LocalSQLite.connect, os.replace
def traced(database, *args, **options):
    if ended == 'before' and not path.exists():
        os._exit(91)
    connection = connect(database, *args, **options)
    if ended == 'during':
        connection.set_trace_callback(lambda sql: os._exit(91) if sql == 'COMMIT' else None)
    return connection
def move(source, target):
    if ended == 'one-file-left' and sum(Path(f'{path}{suffix}').exists() for suffix in ('', '-wal', '-shm')) == 1:
        os._exit(91)
    replace(source, target)
contributions = ContributionRepository(open_canonical_history(path.with_name('canonical.sqlite3')).database)
LocalSQLite.connect, os.replace = traced, move
if ended == 'created':
    analysis.remove_set_aside_stores = inbox.remove_set_aside_stores = lambda directory: os._exit(91)
if path.name == 'projections.sqlite3':
    inbox.ProjectionRepository.open_database(path)
else:
    analysis.LazySQLiteAnalyticsProjectionStore(
        path, contributions=contributions).ensure_ready()
"""
    root = updated(tmp_path)
    path = root / store.filename
    old = damage(path, "first")
    for suffix in ("-wal", "-shm"):
        # Windows creates both before it opens a file. Elsewhere they are there after an unclean end.
        Path(f"{path}{suffix}").touch(mode=0o600)
    child = subprocess.run([sys.executable, "-B", "-c", script, str(path), ended], cwd=ROOT, timeout=60)
    assert child.returncode == 91
    aside = [path.name.partition(".quarantine")[2] for path in root.glob(".*.quarantine*")]
    assert sorted(aside) == (["-shm", "-wal"] if ended == "one-file-left" else ["", "-shm", "-wal"])
    assert path.exists() == (ended != "before")
    if ended == "during":
        assert is_new(root, store)
    start(root)
    assert_made_again(root, store, old, tmp_path)
    admit(root)


@pytest.mark.parametrize("name,left,reason", [
    ("auth.sqlite3", None, "retained_authentication_missing"),
    ("auth.sqlite3", 0, "upgrade_schema_regressed"),
    ("canonical.sqlite3", None, "upgrade_retained_state_changed"),
    ("canonical.sqlite3", 0, "upgrade_schema_regressed"),
    ("projections.sqlite3", 1, "upgrade_schema_regressed"),
    ("analytics-projections.sqlite3", 1, "upgrade_schema_regressed"),
    ("analytics-projections.sqlite3", "content", "upgrade_schema_regressed"),
])
def test_start_after_an_update_refuses_other_lost_state(tmp_path, name, left, reason):
    root, store = updated(tmp_path), STORES[name]
    (root / name).unlink()
    if left is not None:
        seed(root, store, 0 if left == "content" else left, tmp_path)
    if left == "content":
        with ProjectionsSQLite(root / name, key_scope=store.key_scope).transaction() as connection:
            connection.execute("CREATE TABLE retained(value TEXT)")
    with pytest.raises(StartupRefused, match=reason):
        admit(root)


SET_ASIDE = [f".{store.filename}.{'0f' * 16}.quarantine{suffix}" for store in (
    INBOX, ANALYTICS) for suffix in ("", "-wal", "-shm")]


def test_start_removes_files_that_were_set_aside(tmp_path):
    root = started_once(tmp_path)
    unrelated = root / f"{SET_ASIDE[0]}.txt"
    for name in (*SET_ASIDE, unrelated.name):
        (root / name).write_bytes(b"synthetic")
    admit(root)
    assert unrelated.exists() and not any((root / name).exists() for name in SET_ASIDE)


def test_a_set_aside_file_in_use_waits_for_the_regular_maintenance(tmp_path, monkeypatch):
    root, unlink = started_once(tmp_path), Path.unlink
    old = damage(root / INBOX.filename, "first")

    def in_use(path, *args, **options):
        if ".quarantine" in path.name:
            raise PermissionError(13, "synthetic open handle")
        unlink(path, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", in_use)
        for _ in range(2):
            start(root)
            assert root.joinpath(next(root.glob("*.quarantine"))).read_bytes() == old
    history = _owner(CANONICAL)(root / CANONICAL.filename)
    RetentionMaintenance(history.database, managed_recovery_roots=(root,)).run_once()
    assert_made_again(root, INBOX, old, tmp_path)


@pytest.mark.parametrize("name", [
    f".canonical.sqlite3.{'0f' * 16}.quarantine-wal", f".projections.sqlite3.{'0F' * 16}.quarantine-wal",
    f".projections.sqlite3.{'0f' * 15}.quarantine-shm", f"projections.sqlite3.{'0f' * 16}.quarantine-wal",
    f".projections.sqlite3.{'0f' * 16}.quarantine-wal-wal", f".projections.sqlite3.{'0f' * 16}.quarantine.db",
])
def test_start_refuses_a_name_close_to_a_set_aside_file(tmp_path, name):
    root = started_once(tmp_path)
    (root / name).write_bytes(b"")
    with pytest.raises(StartupRefused, match="retained_database_layout_invalid"):
        admit(root)
    assert (root / name).exists()


class Check:
    """A connection whose page check gives one answer."""

    def __init__(self, answer):
        self.answer, self.ran = answer, 0

    def execute(self, sql):
        assert sql == "PRAGMA cipher_integrity_check"
        self.ran += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self

    def fetchone(self):
        return self.answer


def failure(code):
    error = sqlite3.OperationalError("synthetic failure")
    error.sqlite_errorcode = code
    return error


@pytest.mark.parametrize("raised,answer,cancelled,expected,ran", [
    (failure(sqlite3.SQLITE_ERROR), ("page 3",), [], DamagedPagesError, 1),
    (MigrationIntegrityError("synthetic"), ("page 3",), [], DamagedPagesError, 1),
    (failure(sqlite3.SQLITE_ERROR), None, [], sqlite3.OperationalError, 1),
    (MigrationIntegrityError("synthetic"), None, [], MigrationIntegrityError, 1),
    (failure(sqlite3.SQLITE_ERROR), failure(10), [], sqlite3.OperationalError, 1),
    (failure(5), ("page 3",), [], sqlite3.OperationalError, 0),
    (failure(10), ("page 3",), [], sqlite3.OperationalError, 0),
    (failure(sqlite3.SQLITE_ERROR), ("page 3",), [True], MigrationCancelled, 0),
    (failure(sqlite3.SQLITE_ERROR), ("page 3",), [False, True], MigrationCancelled, 1),
], ids=["pages", "failed-check", "sound", "inconsistent", "check-fails", "locked", "disk", "cancelled-before", "cancelled-after"])
def test_only_confirmed_pages_count_as_damage(raised, answer, cancelled, expected, ran):
    check, answers = Check(answer), iter(cancelled)
    with pytest.raises(expected) as caught, naming_damaged_pages(check, lambda: next(answers, bool(cancelled))):
        raise raised
    assert check.ran == ran and is_unreadable(caught.value) == (expected is DamagedPagesError)
    assert expected in (DamagedPagesError, MigrationCancelled) or caught.value is raised


@pytest.mark.parametrize("code", [5, 10, 13], ids=["locked", "disk", "full"])
def test_an_inbox_that_cannot_be_opened_now_is_kept(tmp_path, monkeypatch, code):
    path = tmp_path / INBOX.filename
    ProjectionRepository.open_database(path)
    made = path.stat().st_ino

    def fail(runner):
        raise failure(code)

    with monkeypatch.context() as fault:
        fault.setattr(MigrationRunner, "run", fail)
        with pytest.raises(sqlite3.OperationalError):
            ProjectionRepository.open_database(path)
    ProjectionRepository.open_database(path)
    assert path.stat().st_ino == made and not list(tmp_path.glob("*.quarantine*"))
