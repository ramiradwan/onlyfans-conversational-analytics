"""Exercise early retained-state classification and actual writer lifetimes."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app import packaged_entry
from app.core.first_run import VerifiedGrantBindings, initialize_production_configuration
from app.core.startup_maintenance import StartupRefused, inspect_retained_state
from app.persistence.database import AuthSQLite
from app.security import local_data_key

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat, pytest.mark.serial]
ROOT = Path(__file__).resolve().parents[1]


def snapshot(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*") if path.is_file()} if root.exists() else {}


def auth_store(root):
    database = AuthSQLite(root / "auth.sqlite3")
    with database.transaction() as connection:
        connection.execute("CREATE TABLE reviewed_marker (value TEXT)")
        connection.execute("INSERT INTO reviewed_marker VALUES ('synthetic-retained-state')")


def test_fresh_inspection_does_not_create_root_key_configuration_or_database(tmp_path):
    root = tmp_path / "absent"
    assert inspect_retained_state(root).mode == "fresh"
    assert not root.exists()


def test_sign_in_timing_diagnostics_do_not_block_a_fresh_root(tmp_path, monkeypatch):
    from app.onboarding import timing
    root = tmp_path / "fresh"
    root.mkdir()
    monkeypatch.setattr(timing, "_sink", None)
    timing.record_to(root)
    timing.observe("key", "sign", "ok", 3)
    assert (root / "diagnostics" / "sign-in-timing.log").is_file()
    assert inspect_retained_state(root).mode == "fresh"
    (root / "unrelated").mkdir()
    with pytest.raises(StartupRefused, match="retained_root_unrecognized"):
        inspect_retained_state(root)


@pytest.mark.parametrize('payload', [b'', b'interrupted-encrypted-restore'])
def test_restore_journal_refuses_before_provisioning_or_key_access(tmp_path, monkeypatch, payload):
    from app.core import startup_maintenance
    from app.persistence.authoritative_pair import RESTORE_JOURNAL_FILENAME
    root = tmp_path / 'interrupted'
    root.mkdir()
    (root / RESTORE_JOURNAL_FILENAME).write_bytes(payload)
    before = snapshot(root)

    def forbidden(*args, **kwargs):
        pytest.fail('incomplete restore accessed installation keys')

    monkeypatch.setattr(startup_maintenance, 'database_key', forbidden)
    with pytest.raises(StartupRefused, match='authoritative_restore_incomplete'):
        inspect_retained_state(root)
    assert snapshot(root) == before


def test_restore_journal_created_during_writer_wait_refuses_startup(tmp_path, monkeypatch):
    from app.core import startup_maintenance
    from app.persistence.authoritative_pair import RESTORE_JOURNAL_FILENAME
    from app.persistence.migrations import InstallationMigrationLock
    root = tmp_path / 'interrupted'
    root.mkdir()
    enter = InstallationMigrationLock.__enter__

    def acquired(lock):
        result = enter(lock)
        (root / RESTORE_JOURNAL_FILENAME).write_bytes(b'interrupted-encrypted-restore')
        return result

    monkeypatch.setattr(startup_maintenance, '_held_lease', None)
    monkeypatch.setattr(InstallationMigrationLock, '__enter__', acquired)
    with pytest.raises(StartupRefused, match='authoritative_restore_incomplete'):
        startup_maintenance.acquire_runtime_ownership(root)
    assert startup_maintenance._held_lease is None
    assert (root / RESTORE_JOURNAL_FILENAME).exists()
    with InstallationMigrationLock(root / startup_maintenance.WRITER_LOCK_FILENAME):
        pass


def test_packaged_v2_fresh_admission_uses_durable_release_coordinate(tmp_path, monkeypatch):
    from app.core import desktop_release, startup_maintenance
    from app.persistence import sqlite_api, upgrade_lifecycle

    identity = desktop_release.PackageIdentity(
        "OFCA.Qualification.Example", "CN=OFCA MSIX Qualification Example", "1.0.3.0", "x64",
        "OFCA.Qualification.Example_0123456789abc")
    release = desktop_release.DesktopRelease(
        "qualification", identity, "Bridge", "direct-appinstaller",
        "https://qualification.example.test/release.appinstaller",
        schema="ofca-desktop-release/v2", application_version="0.7.5",
        servicing=desktop_release.Servicing(desktop_release.MainPackage("main_package"),
                                           desktop_release.MainPackageOnly("main_package_only")))
    monkeypatch.setattr(startup_maintenance.sys, "frozen", True, raising=False)
    monkeypatch.setattr(desktop_release, "current_desktop_release", lambda: release)
    validated = []
    validate = upgrade_lifecycle._validate_release

    def observe_validation(value):
        validate(value)
        validated.append(value)

    def forbidden(*args, **kwargs):
        pytest.fail("fresh admission opened a database or application graph")

    monkeypatch.setattr(upgrade_lifecycle, "_validate_release", observe_validation)
    monkeypatch.setattr(sqlite_api, "connect", forbidden)
    monkeypatch.setattr(packaged_entry, "select_brain_application", forbidden)
    phases = []
    startup_maintenance.admit_retained_schemas(
        startup_maintenance.RetainedState(tmp_path, "fresh", ()), on_phase=phases.append)
    assert len(validated) == 1 and validated[0]["version"] == identity.version
    assert phases == ["checking"]
    assert snapshot(tmp_path) == {}


@pytest.mark.skipif(os.name != "nt", reason="Windows installer mutex contract")
def test_brain_can_publish_installer_signal_already_held_by_its_bridge(monkeypatch):
    import ctypes
    from uuid import uuid4
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    name = "OFCA-qualification-installer-signal-" + uuid4().hex
    bridge = kernel.CreateMutexW(None, False, name)
    assert bridge
    monkeypatch.setattr(packaged_entry, "RUNNING_APPLICATION_MUTEX_NAME", name)
    monkeypatch.setattr(packaged_entry, "_running_application_mutex", None)
    try:
        assert packaged_entry.hold_running_application_mutex()
    finally:
        if packaged_entry._running_application_mutex is not None:
            kernel.CloseHandle(packaged_entry._running_application_mutex)
        kernel.CloseHandle(bridge)


def test_saved_provisioning_and_configured_roots_are_read_without_mutation(tmp_path):
    root = tmp_path / "retained"
    auth_store(root)
    before = snapshot(root)
    assert inspect_retained_state(root).mode == "provisioning"
    assert snapshot(root) == before
    initialize_production_configuration(bindings=VerifiedGrantBindings("synthetic-installation", "creator"),
                                        extension_id="a" * 32, data_directory=root)
    before = snapshot(root)
    state = inspect_retained_state(root)
    assert state.mode == "configured" and state.databases == ("auth.sqlite3",)
    assert snapshot(root) == before


@pytest.mark.parametrize("name", ["canonical.sqlite3", "projections.sqlite3", "analytics-projections.sqlite3"])
def test_retained_runtime_database_without_configuration_is_not_first_run(tmp_path, name):
    root = tmp_path / "retained"
    root.mkdir()
    (root / name).write_bytes(b"synthetic-encrypted-store-sentinel")
    before = snapshot(root)
    with pytest.raises(StartupRefused, match="retained_configuration_missing"):
        inspect_retained_state(root)
    assert snapshot(root) == before


@pytest.mark.parametrize("name", ["auth.sqlite3-wal", "unknown.sqlite3", "unexpected-state.json"])
def test_orphaned_and_unknown_retained_layout_refuses_without_rewriting_it(tmp_path, name):
    (tmp_path / name).write_bytes(b"synthetic-retained-layout-sentinel")
    before = snapshot(tmp_path)
    with pytest.raises(StartupRefused):
        inspect_retained_state(tmp_path)
    assert snapshot(tmp_path) == before


def test_missing_original_master_is_recovery_and_never_calls_creation(tmp_path, monkeypatch):
    (tmp_path / "auth.sqlite3").write_bytes(b"synthetic-retained-store-sentinel")
    before = snapshot(tmp_path)
    monkeypatch.setattr(local_data_key, "_test_master_key", lambda: None)
    monkeypatch.setattr(local_data_key.sys, "platform", "win32")
    def forbidden(*args, **kwargs):
        pytest.fail("retained-state inspection invoked key creation or ACL repair")
    monkeypatch.setattr(local_data_key, "_load_or_create_master_key", forbidden)
    monkeypatch.setattr(local_data_key, "apply_private_file_security", forbidden)
    with pytest.raises(StartupRefused, match="retained_state_unavailable"):
        inspect_retained_state(tmp_path)
    assert snapshot(tmp_path) == before


def test_configuration_path_conflict_refuses_before_any_runtime_graph(tmp_path):
    auth_store(tmp_path)
    result = initialize_production_configuration(bindings=VerifiedGrantBindings("synthetic-installation", "creator"),
                                                extension_id="a" * 32, data_directory=tmp_path)
    # Production first-run config escapes backslashes as JSON; replace a whole
    # configuration line so this falsifier is independent of path spelling.
    lines = result.configuration_file.read_text().splitlines()
    result.configuration_file.write_text("\n".join("CANONICAL_DATABASE_PATH=relative.sqlite3" if line.startswith("CANONICAL_DATABASE_PATH=") else line for line in lines) + "\n")
    before = snapshot(tmp_path)
    with pytest.raises(StartupRefused, match="retained_configuration_root_conflict"):
        inspect_retained_state(tmp_path)
    assert snapshot(tmp_path) == before


def test_read_only_private_observation_never_repairs_a_broad_acl(tmp_path, monkeypatch):
    from app.persistence import private_files
    path = tmp_path / "synthetic-secret.bin"
    path.write_bytes(b"reviewed-protected-material-sentinel")
    if os.name == "nt":
        monkeypatch.setattr(private_files, "_windows_private_file_observation", lambda *args, **kwargs: ((1, 2), False))
        def forbidden(*args, **kwargs):
            pytest.fail("read-only inspection repaired file permissions")
        monkeypatch.setattr(private_files, "_set_windows_owner_only_acl", forbidden)
    else:
        path.chmod(0o644)
    with pytest.raises(private_files.PrivateFileSecurityError):
        private_files.private_file_identity(path, repair_permissions=False)
    assert path.read_bytes() == b"reviewed-protected-material-sentinel"


def test_parent_observation_precedes_root_inspection_or_application_import(monkeypatch):
    @contextmanager
    def closed_parent(request, *, drained):
        request()
        yield
    from app.core import process_lifetime, startup_maintenance
    monkeypatch.setattr(process_lifetime, "parent_lifetime", closed_parent)
    def forbidden(*args, **kwargs):
        pytest.fail("already-closed parent reached root ownership or a constructor")
    monkeypatch.setattr(startup_maintenance, "acquire_runtime_ownership", forbidden)
    monkeypatch.setattr(packaged_entry, "select_brain_application", forbidden)
    assert packaged_entry.run_brain() == 1


@pytest.mark.parametrize("incompatible", [False, True])
def test_owned_startup_admits_retained_schemas_before_graph_or_listener(tmp_path, monkeypatch, incompatible):
    import uvicorn
    from app.core import bootstrap_status, process_lifetime, startup_maintenance
    from app.onboarding import timing
    from app.persistence import upgrade_lifecycle
    from app.persistence.migrations import MigrationRunner

    root = tmp_path / "retained"
    catalog = sorted((ROOT / "app/persistence/auth_sql").glob("*.sql"))
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    for migration in catalog[:-1]:
        shutil.copyfile(migration, prefix / migration.name)
    database = AuthSQLite(root / "auth.sqlite3")
    assert MigrationRunner(database, migrations_dir=prefix).run()
    if incompatible:
        with database.transaction() as connection:
            connection.execute("UPDATE schema_migrations SET checksum = 'changed' WHERE version = 1")

    events = []
    statuses = []
    status = SimpleNamespace(
        cancelled=lambda: False, maintenance_phase=lambda phase: events.append(phase),
        emit=lambda *frame: statuses.append(frame), heartbeats=nullcontext, phase=None,
    )

    @contextmanager
    def parent(*args, **kwargs):
        events.append("parent")
        yield

    def forbidden(*args, **kwargs):
        pytest.fail("fixture reached key creation or a real server")

    def select_application(*args, **kwargs):
        assert not incompatible, "refused schema reached application construction"
        lease = startup_maintenance.runtime_root_lease()
        assert lease.root == root
        assert events[0] == "parent" and events[-1] == "complete"
        journal = upgrade_lifecycle._read_protected(root / upgrade_lifecycle.JOURNAL_FILENAME)
        assert journal["phase"] == "complete"
        events.append("graph")
        return SimpleNamespace(state=SimpleNamespace(completion_requested=False))

    def run_stub():
        assert events[-1] == "graph"
        events.append("server-stub")

    monkeypatch.setattr(uvicorn.Server, "run", forbidden)
    monkeypatch.setattr(uvicorn.Server, "serve", forbidden)
    monkeypatch.setattr(packaged_entry, "supervised_server", lambda *_: SimpleNamespace(run=run_stub))
    monkeypatch.setattr(packaged_entry, "uvicorn_loop", lambda: "asyncio")
    monkeypatch.setattr(packaged_entry, "select_brain_application", select_application)
    monkeypatch.setattr(process_lifetime, "parent_lifetime", parent)
    monkeypatch.setattr(bootstrap_status, "bootstrap_status", lambda _: nullcontext(status))
    monkeypatch.setattr(timing, "record_to", lambda _: None)
    monkeypatch.setattr(local_data_key, "_load_or_create_master_key", forbidden)
    monkeypatch.setattr(startup_maintenance, "_held_lease", None)
    monkeypatch.setenv("LOCAL_ANALYTICS_DATA_DIR", str(root))
    writer = root / startup_maintenance.WRITER_LOCK_FILENAME
    writer.touch()
    before = snapshot(root)
    try:
        if incompatible:
            with pytest.raises(StartupRefused):
                packaged_entry.run_brain()
            assert statuses == [("recovery-required", "maintenance")]
            assert "graph" not in events and "server-stub" not in events
        else:
            assert packaged_entry.run_brain() == 0
            assert events[-2:] == ["graph", "server-stub"]
            assert statuses == [("validating",)]
            with database.transaction() as connection:
                assert connection.execute("PRAGMA user_version").fetchone()[0] == int(catalog[-1].name[:4])
    finally:
        if startup_maintenance._held_lease is not None:
            startup_maintenance._held_lease.__exit__(None, None, None)
    if incompatible:
        after = snapshot(root)
        for name in (writer.name, ".bridge-installation-migration.lock"):
            before.pop(name, None)
            after.pop(name, None)
        assert after == before


_LEASE_PROBE = '''
import sys
from app.core.startup_maintenance import acquire_runtime_ownership, StartupRefused
try:
    state = acquire_runtime_ownership(sys.argv[1])
except StartupRefused as error:
    print(str(error), flush=True)
    raise SystemExit(43)
print('owned:' + state.mode, flush=True)
if len(sys.argv) > 2:
    sys.stdin.readline()
'''


def test_two_processes_cannot_reach_constructors_and_killed_owner_releases_lease(tmp_path):
    root = tmp_path / "shared-root"
    owner = subprocess.Popen([sys.executable, "-u", "-c", _LEASE_PROBE, str(root), "hold"],
                             cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
    try:
        assert owner.stdout.readline().strip() == "owned:fresh"
        assert owner.poll() is None
        contender = subprocess.run([sys.executable, "-c", _LEASE_PROBE, str(root)], cwd=ROOT,
                                   capture_output=True, text=True, timeout=20)
        assert contender.returncode == 43 and "runtime_writer_conflict" in contender.stdout
        assert not (root / "auth.sqlite3").exists()
        owner.kill()
        owner.wait(timeout=20)
        successor = subprocess.run([sys.executable, "-c", _LEASE_PROBE, str(root)], cwd=ROOT,
                                   capture_output=True, text=True, timeout=20)
        assert successor.returncode == 0 and "owned:fresh" in successor.stdout, successor.stderr
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=20)


def test_corrupt_root_refuses_packaged_boot_without_importing_configured_graph(tmp_path):
    (tmp_path / "canonical.sqlite3").write_bytes(b"synthetic-retained-state")
    probe = '''
import sys
from app.packaged_entry import run_brain
from app.core.startup_maintenance import StartupRefused
try:
    run_brain()
except StartupRefused as error:
    print(str(error))
    print('configured_graph=' + str('app.main' in sys.modules))
    raise SystemExit(43)
raise SystemExit(1)
'''
    environment = dict(os.environ, LOCAL_ANALYTICS_DATA_DIR=str(tmp_path))
    before = snapshot(tmp_path)
    result = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=environment,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 43 and "configured_graph=False" in result.stdout, result.stderr
    assert snapshot(tmp_path) == before


def _retained_stores():
    from app.persistence.upgrade_lifecycle import UpgradeStore

    return (
        UpgradeStore("auth.sqlite3", "auth", Path("app/persistence/auth_sql")),
        UpgradeStore("canonical.sqlite3", "canonical", Path("app/persistence/sql")),
        UpgradeStore("projections.sqlite3", "projection", Path("app/persistence/projection_sql")),
        UpgradeStore("analytics-projections.sqlite3", "analytics-projection", Path("app/analytics/sql")),
    )


def _owner(store):
    from app.analytics.database import ProjectionsDatabase
    from app.persistence.auth import SQLiteAuthenticationStore
    from app.persistence.factory import open_canonical_history
    from app.persistence.history import ProjectionRepository

    return {
        "auth": SQLiteAuthenticationStore,
        "canonical": open_canonical_history,
        "projection": ProjectionRepository.open_database,
        "analytics-projection": lambda path: ProjectionsDatabase.open_with_validated_read(path, lambda c: None),
    }[store.key_scope]


def _gate(root, store):
    from app.persistence.upgrade_lifecycle import maintain_existing_stores

    checks = {}
    assert not maintain_existing_stores(root, (store,), release_id="synthetic", deferred_checks=checks)
    if store.filename in checks:
        checks[store.filename]()


def _trace_checks(monkeypatch, *extra):
    from app.persistence import sqlite_api

    statements = []
    connect = sqlite_api.connect

    def trace(path, sql):
        statement = sql.strip().rstrip(";").lower()
        if statement in ("pragma integrity_check", "pragma foreign_key_check", *extra):
            statements.append((path, statement))

    def observe(*args, **kwargs):
        connection = connect(*args, **kwargs)
        path = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        connection.set_trace_callback(lambda sql: trace(path, sql))
        return connection

    monkeypatch.setattr(sqlite_api, "connect", observe)
    return statements


def _pair(path):
    return [(path, "pragma integrity_check"), (path, "pragma foreign_key_check")]


@pytest.mark.parametrize("maintenance", [False, True])
def test_one_physical_validation_per_retained_store(tmp_path, monkeypatch, maintenance):
    from app.persistence.migrations import startup_migration_supervision

    stores = _retained_stores()
    paths = [tmp_path / s.filename for s in stores]
    for store, path in zip(stores, paths):
        _owner(store)(path)
    statements = _trace_checks(monkeypatch)
    with startup_migration_supervision(lambda: False, retained_history=tuple(paths[1:]) if maintenance else ()):
        for store, path in zip(stores, paths):
            if maintenance:
                _gate(tmp_path, store)
                assert statements == _pair(path)
            _owner(store)(path)
            # POSIX authentication opens cannot reuse a raw file digest under SQLite locks.
            rechecked = maintenance and store.key_scope == "auth" and os.name != "nt"
            assert statements == _pair(path) * (2 if rechecked else 1)
            statements.clear()


def test_packaged_checks_overlap_application_import_and_finish_before_open(tmp_path, monkeypatch):
    from threading import Barrier

    from app.core import bootstrap_status, process_lifetime, startup_maintenance
    from app.onboarding import timing
    from app.persistence import migrations

    stores = _retained_stores()
    paths = [tmp_path / store.filename for store in stores]
    for store, path in zip(stores, paths):
        _owner(store)(path)
    state = startup_maintenance.RetainedState(tmp_path, "configured", tuple(path.name for path in paths))
    status = SimpleNamespace(cancelled=lambda: False, maintenance_phase=lambda phase: None,
                             emit=lambda *frame: None, heartbeats=nullcontext, phase=None)
    monkeypatch.setattr(bootstrap_status, "bootstrap_status", lambda _: nullcontext(status))
    monkeypatch.setattr(process_lifetime, "parent_lifetime", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(startup_maintenance, "acquire_runtime_ownership", lambda: state)
    monkeypatch.setattr(startup_maintenance, "_validate_configuration", lambda root: None)
    monkeypatch.setattr(timing, "record_to", lambda _: None)
    monkeypatch.setattr(packaged_entry, "uvicorn_loop", lambda: "asyncio")
    app = SimpleNamespace(state=SimpleNamespace())
    together = Barrier(4, timeout=5)
    completed = []
    statements = _trace_checks(monkeypatch)
    validate = migrations.MigrationRunner._validate_database

    def observe(connection):
        path = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        if path != paths[0]:
            together.wait()
        validate(connection)
        completed.append(path)

    def select(**kwargs):
        assert completed == [paths[0]]
        together.wait()
        return app

    def serve():
        with migrations.startup_migration_supervision(lambda: False, retained_history=tuple(paths[1:])):
            for store, path in zip(stores, paths):
                if path != paths[0]:
                    app.state.retained_history_checks[path.name]()
                assert path in completed
                _owner(store)(path)
                pairs = 2 if path == paths[0] and os.name != "nt" else 1
                assert [event for event in statements if event[0] == path] == _pair(path) * pairs

    monkeypatch.setattr(migrations.MigrationRunner, "_validate_database", staticmethod(observe))
    monkeypatch.setattr(packaged_entry, "select_brain_application", select)
    monkeypatch.setattr(packaged_entry, "supervised_server", lambda *_: SimpleNamespace(run=serve))
    assert packaged_entry.run_brain() == 0


def test_deferred_lineage_refuses_changed_target(tmp_path):
    from app.persistence.factory import open_canonical_history
    from app.persistence.upgrade_lifecycle import UpgradeRecoveryRequired, UpgradeStore, maintain_existing_stores

    store = _retained_stores()[1]
    path = tmp_path / store.filename
    db = open_canonical_history(path).database
    catalog = shutil.copytree(store.catalog, tmp_path / "catalog")
    deferred = {}
    with db.read() as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    assert not maintain_existing_stores(tmp_path, (UpgradeStore(path.name, "canonical", catalog),),
                                        release_id="synthetic", deferred_checks=deferred)
    (catalog / f"{version + 1:04d}_another.sql").write_bytes(b"CREATE TABLE another(a INTEGER);\n")
    with pytest.raises(UpgradeRecoveryRequired, match="upgrade_retained_state_changed"):
        deferred[path.name]()


@pytest.mark.parametrize("change", ["catalog", "database"])
def test_retained_handoff_refuses_change_after_worker(tmp_path, change):
    from concurrent.futures import ThreadPoolExecutor

    from app.persistence.database import CanonicalSQLite
    from app.persistence.migrations import MigrationRunner, startup_migration_supervision
    from app.persistence.upgrade_lifecycle import UpgradeRecoveryRequired, UpgradeStore, maintain_existing_stores

    catalog = tmp_path / "catalog"
    catalog.mkdir()
    store = UpgradeStore("canonical.sqlite3", "canonical", catalog)
    path = tmp_path / store.filename
    older = tmp_path / "older.sqlite3"
    (catalog / "0001_initial.sql").write_bytes(b"CREATE TABLE initial(id INTEGER PRIMARY KEY);")
    if change == "database":
        MigrationRunner(CanonicalSQLite(older), migrations_dir=catalog).run()
    (catalog / "0002_second.sql").write_bytes(b"CREATE TABLE second(id INTEGER PRIMARY KEY);")
    MigrationRunner(CanonicalSQLite(path), migrations_dir=catalog).run()
    checks = {}
    assert not maintain_existing_stores(tmp_path, (store,), release_id="synthetic", deferred_checks=checks)
    check = checks[store.filename]
    with ThreadPoolExecutor(max_workers=1) as executor:
        check.start(executor)
        check.pending.result()

    if change == "catalog":
        (catalog / "0003_third.sql").write_bytes(b"CREATE TABLE third(id INTEGER PRIMARY KEY);")
    else:
        older.replace(path)
    with startup_migration_supervision(lambda: False, retained_history=(path,)):
        with pytest.raises(UpgradeRecoveryRequired, match="upgrade_retained_state_changed"):
            check()


def _crash_with_wal(path, store, *, broken):
    script = """
import os, sys, tests.conftest
from app.persistence.database import LocalSQLite
db = LocalSQLite(sys.argv[1], key_scope=sys.argv[2]).connect()
db.execute("CREATE TABLE wal_test (id INTEGER PRIMARY KEY)")
if sys.argv[3] == 'broken':
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("CREATE TABLE child(id INTEGER REFERENCES wal_test)")
    db.execute("INSERT INTO child VALUES(1)")
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", script, str(path), store.key_scope, "broken" if broken else "valid"],
                   check=True, timeout=30, cwd=ROOT)


@pytest.mark.parametrize("index", range(4), ids=["auth", "canonical", "inbox", "analytics"])
def test_failed_retained_wal_preserves_recovery_files(tmp_path, index):
    from app.persistence.migrations import MigrationIntegrityError

    store = _retained_stores()[index]
    path = tmp_path / store.filename
    _owner(store)(path)
    _crash_with_wal(path, store, broken=True)
    wal = path.with_name(path.name + "-wal")
    before = path.read_bytes(), wal.read_bytes()
    assert before[1]
    with pytest.raises(MigrationIntegrityError, match="foreign-key"):
        _gate(tmp_path, store)
        _owner(store)(path)
    assert wal.exists()
    assert before == (path.read_bytes(), wal.read_bytes())


def _pending_compaction(tmp_path):
    from app.persistence.database import ProjectionsSQLite
    from app.persistence.migrations import MigrationRunner

    store = _retained_stores()[2]
    path = tmp_path / store.filename
    db = ProjectionsSQLite(path, key_scope=store.key_scope)
    runner = MigrationRunner(db, migrations_dir=store.catalog)
    with db.read() as connection:
        runner._ensure_ledger(connection)
        for migration in runner._load_catalog(connection):
            runner._apply(connection, migration)
        assert connection.execute("PRAGMA freelist_count").fetchone()[0] > 0
    return store, db


def test_failed_retained_inbox_preserves_compaction_marker(tmp_path):
    from app.persistence.migrations import MigrationIntegrityError

    store, db = _pending_compaction(tmp_path)
    path = db.path
    with db.read() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("INSERT INTO projection_analytics VALUES ('fixture',0,'{}')")
    before = path.read_bytes()
    with pytest.raises(MigrationIntegrityError, match="foreign-key"):
        _gate(tmp_path, store)
        _owner(store)(path)
    assert path.read_bytes() == before
    with db.read_snapshot() as connection:
        assert connection.execute("SELECT 1 FROM sqlite_schema WHERE name='inbox_compaction_pending'").fetchone()


def _damage_compaction(monkeypatch):
    from app.persistence.migrations import MigrationRunner

    compact = MigrationRunner._compact_graph_retirement

    def inject(self, connection):
        compact(self, connection)
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("INSERT INTO projection_analytics VALUES ('fixture',0,'{}')")
        connection.execute("PRAGMA foreign_keys=ON")

    monkeypatch.setattr(MigrationRunner, "_compact_graph_retirement", inject)


def test_failed_inbox_rewrite_preserves_marker(tmp_path, monkeypatch):
    from app.persistence.migrations import MigrationIntegrityError

    store, db = _pending_compaction(tmp_path)
    _damage_compaction(monkeypatch)
    with pytest.raises(MigrationIntegrityError, match="foreign-key"):
        _owner(store)(db.path)
    with db.read_snapshot() as connection:
        assert connection.execute("SELECT 1 FROM sqlite_schema WHERE name='inbox_compaction_pending'").fetchone()


@pytest.mark.parametrize("maintenance", [False, True])
@pytest.mark.parametrize("fault", [False, True])
def test_resumed_inbox_compaction_checks_rewrite(tmp_path, monkeypatch, maintenance, fault):
    from app.persistence.migrations import MigrationIntegrityError, startup_migration_supervision

    store, db = _pending_compaction(tmp_path)
    path = db.path
    if fault:
        _damage_compaction(monkeypatch)
    drop = "drop view inbox_compaction_pending"
    events = _trace_checks(monkeypatch, "vacuum", drop)
    with startup_migration_supervision(lambda: False, retained_history=(path,) if maintenance else ()):
        if maintenance:
            _gate(tmp_path, store)
            assert events == _pair(path)
            events.clear()
        if fault:
            with pytest.raises(MigrationIntegrityError, match="foreign-key"):
                _owner(store)(path)
        else:
            _owner(store)(path)
    assert events == [(path, "vacuum"), (path, drop)] + _pair(path)
    if not fault:
        with db.read_snapshot() as connection:
            assert not connection.execute("SELECT 1 FROM sqlite_schema WHERE name='inbox_compaction_pending'").fetchone()


def test_retained_inbox_scan_error_does_not_replace_file(tmp_path, monkeypatch):
    from app.persistence import sqlite_api
    from app.persistence.migrations import MigrationRunner

    store = _retained_stores()[2]
    path = tmp_path / store.filename
    _owner(store)(path)
    original = path.stat().st_ino

    def unreadable(connection):
        raise sqlite_api.DatabaseError("retained scan failed")

    monkeypatch.setattr(MigrationRunner, "_validate_database", staticmethod(unreadable))
    with pytest.raises(sqlite_api.DatabaseError, match="retained"):
        _gate(tmp_path, store)
    assert path.stat().st_ino == original


@pytest.mark.skipif(os.name != "nt", reason="Uses Windows file identity and WAL handling")
@pytest.mark.parametrize("maintenance", [False, True])
@pytest.mark.parametrize("live", [False, True], ids=["interrupted", "live"])
def test_auth_wal_validated_once_until_changed(tmp_path, monkeypatch, live, maintenance):
    from app.persistence.auth import SQLiteAuthenticationStore
    from app.persistence.migrations import MigrationIntegrityError

    store = _retained_stores()[0]
    path = tmp_path / store.filename
    db = SQLiteAuthenticationStore(path).database
    with db.read() if live else nullcontext() as writer:
        if live:
            writer.execute("CREATE TABLE wal_test(id INTEGER PRIMARY KEY)")
        else:
            _crash_with_wal(path, store, broken=False)
        wal = path.with_name(path.name + "-wal")
        assert wal.stat().st_size
        statements = _trace_checks(monkeypatch)
        if maintenance:
            _gate(tmp_path, store)
        for _ in range(3):
            SQLiteAuthenticationStore(path)
        assert statements == _pair(path)
        with db.read() as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("CREATE TABLE child(id INTEGER REFERENCES wal_test)")
            connection.execute("INSERT INTO child VALUES (1)")
        with pytest.raises(MigrationIntegrityError):
            SQLiteAuthenticationStore(path)
        assert statements == _pair(path) * 2


def test_desktop_auth_damage_requests_recovery(tmp_path, monkeypatch):
    from app.core import bootstrap_status, process_lifetime, startup_maintenance
    from app.core.config import settings
    from app.onboarding import timing
    from app.persistence.auth import SQLiteAuthenticationStore

    path = tmp_path / "auth.sqlite3"
    monkeypatch.setenv("LOCAL_ANALYTICS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(packaged_entry.PROVISIONING_HANDOFF_ENVIRONMENT_VARIABLE, "fixture")
    monkeypatch.setattr(settings, "auth_database_path", path)
    monkeypatch.setattr(timing, "_sink", None)
    with SQLiteAuthenticationStore(path).database.read() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE child(id INTEGER REFERENCES parent)")
        connection.execute("INSERT INTO child VALUES(1)")
    frames = []
    status = SimpleNamespace(emit=lambda *args: frames.append(args), maintenance_phase=lambda phase: None,
                             heartbeats=nullcontext, cancelled=lambda: False)
    state = startup_maintenance.RetainedState(tmp_path, "configured", (path.name,))
    monkeypatch.setattr(startup_maintenance, "acquire_runtime_ownership", lambda: state)
    monkeypatch.setattr(startup_maintenance, "_validate_configuration", lambda root: None)
    monkeypatch.setattr(packaged_entry, "runtime_configuration_file", lambda *args: path)
    monkeypatch.setattr(packaged_entry, "hold_running_application_mutex", lambda *args: True)
    monkeypatch.setattr(packaged_entry, "supervised_server", lambda *args: pytest.fail("unexpected server"))
    monkeypatch.setattr(process_lifetime, "parent_lifetime", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(bootstrap_status, "bootstrap_status", lambda stopped: nullcontext(status))
    assert packaged_entry.main(("--brain",)) == 78
    assert frames == [("recovery-required", "maintenance")]


def _observe_restored_open(monkeypatch, database, events, *, fault):
    from contextlib import closing
    from app.analytics.sqlite_projection_store import SQLiteAnalyticsProjectionStore
    from app.persistence.database import CanonicalSQLite, LocalSQLite
    from app.services import retention_maintenance

    path = database.path
    with closing(database.open_detached(path, read_only=True)) as restored:
        assert restored.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    connect = LocalSQLite.connect

    def observe(self, **kwargs):
        connection = connect(self, **kwargs)
        if self.path == path and (path, "wal") not in events:
            events.append((path, connection.execute("PRAGMA journal_mode").fetchone()[0]))
            if fault:
                connection.execute("PRAGMA foreign_keys=OFF")
                connection.execute("CREATE TABLE probe_parent(id INTEGER PRIMARY KEY)")
                connection.execute("CREATE TABLE probe_child(id INTEGER REFERENCES probe_parent)")
                connection.execute("INSERT INTO probe_child VALUES(1)")
                connection.execute("PRAGMA foreign_keys=ON")
        return connection

    monkeypatch.setattr(LocalSQLite, "connect", observe)
    if isinstance(database, CanonicalSQLite):
        retain = retention_maintenance.apply_startup_retention

        def retention(db):
            events.append((path, "reader"))
            return retain(db)

        monkeypatch.setattr(retention_maintenance, "apply_startup_retention", retention)
    else:
        read = SQLiteAnalyticsProjectionStore._read_startup_generations

        def generations(connection):
            events.append((path, "reader"))
            return read(connection)

        monkeypatch.setattr(SQLiteAnalyticsProjectionStore, "_read_startup_generations", staticmethod(generations))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["canonical", "analytics", "canonical_fault", "analytics_fault", "valid_edit", "broken_edit"])
async def test_retained_startup_readiness(tmp_path, monkeypatch, case):
    import asyncio
    from threading import Event
    from unittest.mock import AsyncMock
    from starlette.datastructures import State
    from starlette.responses import Response
    from app import main
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
    from app.bootstrap import StoreUnavailable
    from app.persistence.backup import backup_canonical_database, backup_projections_database, restore_backup
    from app.persistence.projection_activation import SQLiteProjectionActivationRepository
    from app.persistence.retention_restore import restore_canonical_with_deletion_barriers
    from app.persistence.upgrade_lifecycle import maintain_existing_stores
    from app.services import retention_maintenance

    stores = _retained_stores()
    for name, store in zip(("auth", "canonical", "projection", "analytics_projection"), stores):
        monkeypatch.setattr(main.settings, name + "_database_path", tmp_path / store.filename)
    canonical = _owner(stores[1])(main.settings.canonical_database_path).database
    _owner(stores[2])(main.settings.projection_database_path)
    analytics = ProjectionsDatabase(main.settings.analytics_projection_database_path)
    backup = tmp_path / "backup.db"
    restored = None
    if case in ("canonical", "canonical_fault"):
        backup_canonical_database(canonical, backup)
        restore_canonical_with_deletion_barriers(backup, canonical.path)
        restored = canonical
    elif case in ("analytics", "analytics_fault"):
        backup_projections_database(analytics, backup)
        restore_backup(backup, analytics.path, expected_store="projections", overwrite=True)
        restored = analytics
    checks = {}
    assert not maintain_existing_stores(tmp_path, stores[1:], release_id="synthetic", deferred_checks=checks)
    original = analytics.path.stat().st_ino
    if case.endswith("_edit"):
        validate = checks[analytics.path.name]

        def edit_after_gate():
            validate()
            with analytics.read() as connection:
                connection.execute("CREATE TABLE after_gate(id INTEGER PRIMARY KEY)")
                if case == "broken_edit":
                    connection.execute("PRAGMA foreign_keys=OFF")
                    connection.execute("CREATE TABLE child(id INTEGER REFERENCES after_gate)")
                    connection.execute("INSERT INTO child VALUES(1)")

        checks[analytics.path.name] = edit_after_gate
    state = State()
    state.retained_history_checks = checks
    monkeypatch.setattr(main.app, "state", state)
    for name in ("canonical_store", "bridge_store", "analytics_source"):
        monkeypatch.setattr(main, name, type(getattr(main, name))("fixture"))
    monkeypatch.setattr(main, "new_transport", lambda repos: SimpleNamespace(start=AsyncMock(), projection=repos.projection))
    monkeypatch.setattr(main, "prepare_optional_analytics", lambda: None)
    monkeypatch.setattr(main, "start_optional_dependencies", AsyncMock())
    monkeypatch.setattr(retention_maintenance, "start_default_retention_maintenance", AsyncMock())
    from app.security.runtime_policy import AuthContext
    request = SimpleNamespace(method="GET")
    policy = SimpleNamespace(identity=AuthContext("reader", "fixture", "creator"))
    monkeypatch.setattr(main, "account_bound_to_session", lambda *args: "fixture")
    owner = SimpleNamespace(start_default_analytics_runtime=AsyncMock(), startup_services_bound=lambda runtime: True)
    projections = LazySQLiteAnalyticsProjectionStore(
        analytics.path, activation=SQLiteProjectionActivationRepository(canonical),
        canonical_identity_reader=lambda account: None,
    )
    projections.require_startup_validation()
    runtime = SimpleNamespace(pipeline=SimpleNamespace(projections=projections), scheduler=None)
    monkeypatch.setattr(main, "_analytics_runtime", lambda: owner)
    monkeypatch.setattr(main, "configure_analytics_runtime", lambda: runtime)
    events = _trace_checks(monkeypatch)
    fault = case.endswith("_fault")
    if restored is not None:
        _observe_restored_open(monkeypatch, restored, events, fault=fault)
    try:
        await asyncio.wait_for(main._start_durable_history(Event()), timeout=30)
        if restored is not None:
            path = restored.path
            sequence = _pair(path) + [(path, "wal")] + _pair(path)
            if not fault:
                sequence.append((path, "reader"))
            assert [event for event in events if event[0] == path] == sequence
            if fault:
                inbox = "unavailable" if restored is canonical else "ready"
                assert await main.startup_readiness(request, Response(), policy) == {"inbox": inbox, "analytics": "unavailable"}
                with pytest.raises(StoreUnavailable):
                    main.analytics_source.require("fixture")
                assert not list(tmp_path.glob(".*.quarantine*"))
                return
        expected = "unavailable" if case == "broken_edit" else "ready"
        assert await main.startup_readiness(request, Response(), policy) == {"inbox": "ready", "analytics": expected}
        assert analytics.path.stat().st_ino == original
        assert not list(tmp_path.glob(".*.quarantine*"))
        if case.endswith("_edit"):
            assert [e for e in events if e[0] == analytics.path] == _pair(analytics.path) * 2
        main.bridge_store.require("fixture").projection.window_snapshot("fixture")
        if expected == "ready":
            main.analytics_source.require("fixture")
            assert projections.database.store_identity()
        else:
            with pytest.raises(StoreUnavailable):
                main.analytics_source.require("fixture")
            assert projections.initial_validation_failed and projections.database is None
    finally:
        projections.close()


def test_retained_admission_is_consumed_once(tmp_path, monkeypatch):
    from app.analytics.database import ProjectionsDatabase
    from app.persistence.migrations import startup_migration_supervision

    store = _retained_stores()[3]
    path = tmp_path / store.filename
    ProjectionsDatabase(path)
    events = _trace_checks(monkeypatch)
    with startup_migration_supervision(lambda: False, retained_history=(path,)):
        _gate(tmp_path, store)
        ProjectionsDatabase.open_with_validated_read(path, lambda c: c.execute("SELECT 1").fetchone())
        events.clear()
        ProjectionsDatabase.open_with_validated_read(path, lambda c: events.append((path, "reader")))
    assert events == _pair(path) + [(path, "reader")]
