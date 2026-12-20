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


@pytest.mark.parametrize("maintenance", [False, True])
def test_one_physical_validation_per_retained_store(tmp_path, monkeypatch, maintenance):
    from app.analytics.database import ProjectionsDatabase
    from app.persistence.auth import SQLiteAuthenticationStore
    from app.persistence.factory import create_canonical_repositories, open_canonical_history
    from app.persistence.history import ProjectionRepository
    from app.persistence.migrations import MigrationRunner, startup_migration_supervision
    from app.persistence.upgrade_lifecycle import UpgradeStore, maintain_existing_stores

    canonical = tmp_path / "canonical.sqlite3"
    projection = tmp_path / "projections.sqlite3"
    auth = tmp_path / "auth.sqlite3"
    analytics = tmp_path / "analytics-projections.sqlite3"
    SQLiteAuthenticationStore(auth)
    create_canonical_repositories("sqlite", canonical_path=canonical, projection_path=projection)
    ProjectionsDatabase(analytics)
    stores = (
        UpgradeStore(auth.name, "auth", Path("app/persistence/auth_sql")),
        UpgradeStore(canonical.name, "canonical", Path("app/persistence/sql")),
        UpgradeStore(projection.name, "projection", Path("app/persistence/projection_sql")),
        UpgradeStore(analytics.name, "analytics-projection", Path("app/analytics/sql")),
    )
    checks = []
    validated = []
    original = MigrationRunner._validate_database

    def record(connection):
        path = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        original(connection)
        assert connection.in_transaction
        if path == analytics:
            assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
            validated.append(connection)
        checks.append(path)

    monkeypatch.setattr(MigrationRunner, "_validate_database", staticmethod(record))
    deferred = {}
    if maintenance:
        assert not maintain_existing_stores(tmp_path, stores, release_id="synthetic", deferred_checks=deferred)
        assert set(deferred) == {canonical.name, projection.name, analytics.name}
    SQLiteAuthenticationStore(auth)
    assert checks == [auth]
    with startup_migration_supervision(lambda: False, retained_history=tuple(tmp_path / name for name in deferred)):
        for path, owner in ((canonical, open_canonical_history), (projection, ProjectionRepository.open_database)):
            if maintenance:
                deferred[path.name]()
            assert path not in checks
            owner(path)
            assert checks.count(path) == 1
        if maintenance:
            deferred[analytics.name]()

        def read(connection):
            assert checks == [auth, canonical, projection, analytics]
            assert connection.in_transaction
            assert validated == [connection]
            assert connection.execute("SELECT 1").fetchone()[0] == 1

        ProjectionsDatabase.open_with_validated_read(analytics, read)
    assert checks == [auth, canonical, projection, analytics]


def test_deferred_lineage_refuses_change_without_a_physical_scan(tmp_path, monkeypatch):
    from app.persistence.database import CanonicalSQLite
    from app.persistence.migrations import MigrationChecksumError, MigrationRunner
    from app.persistence.upgrade_lifecycle import UpgradeStore, maintain_existing_stores

    path = tmp_path / "canonical.sqlite3"
    db = CanonicalSQLite(path)
    MigrationRunner(db).run()
    store = UpgradeStore(path.name, "canonical", Path("app/persistence/sql"))
    deferred = {}
    assert not maintain_existing_stores(tmp_path, (store,), release_id="synthetic", deferred_checks=deferred)
    monkeypatch.setattr(MigrationRunner, "_validate_database",
                        staticmethod(lambda _: pytest.fail("unexpected physical scan")))
    deferred[path.name]()
    with db.transaction() as connection:
        connection.execute("UPDATE schema_migrations SET checksum='changed' WHERE version=1")
    with pytest.raises(MigrationChecksumError):
        deferred[path.name]()


@pytest.mark.parametrize("filename", ["canonical.sqlite3", "projections.sqlite3", "analytics-projections.sqlite3"])
def test_retained_owner_refuses_broken_reference_before_reader(tmp_path, filename):
    from app.analytics.database import ProjectionsDatabase
    from app.persistence.factory import open_canonical_history
    from app.persistence.history import ProjectionRepository
    from app.persistence.migrations import MigrationIntegrityError, startup_migration_supervision
    from app.persistence.upgrade_lifecycle import UpgradeStore, maintain_existing_stores

    path = tmp_path / filename
    if filename == "canonical.sqlite3":
        db = open_canonical_history(path).database
        owner = open_canonical_history
        catalog = "persistence/sql"
    elif filename == "projections.sqlite3":
        db = ProjectionRepository.open_database(path)
        owner = ProjectionRepository.open_database
        catalog = "persistence/projection_sql"
    else:
        db = ProjectionsDatabase(path)
        owner = lambda p: ProjectionsDatabase.open_with_validated_read(p, lambda _: pytest.fail("unguarded read"))
        catalog = "analytics/sql"
    with db.read() as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("CREATE TABLE broken_parent(id INTEGER PRIMARY KEY)")
        connection.execute("CREATE TABLE broken_child(id INTEGER REFERENCES broken_parent)")
        connection.execute("INSERT INTO broken_child VALUES (1)")
    store = UpgradeStore(filename, db.key_scope, Path("app") / catalog)
    deferred = {}
    assert not maintain_existing_stores(tmp_path, (store,), release_id="synthetic", deferred_checks=deferred)
    deferred[filename]()
    with startup_migration_supervision(lambda: False, retained_history=(path,)):
        with pytest.raises(MigrationIntegrityError, match="foreign-key"):
            owner(path)


def test_retained_inbox_scan_error_does_not_replace_file(tmp_path, monkeypatch):
    from app.persistence import sqlite_api
    from app.persistence.history import ProjectionRepository
    from app.persistence.migrations import MigrationError, MigrationRunner, startup_migration_supervision

    path = tmp_path / "projections.sqlite3"
    ProjectionRepository.open_database(path)
    original = path.stat().st_ino

    def unreadable(connection):
        raise sqlite_api.DatabaseError("retained scan failed")

    monkeypatch.setattr(MigrationRunner, "_validate_database", staticmethod(unreadable))
    with startup_migration_supervision(lambda: False, retained_history=(path,)):
        with pytest.raises(MigrationError, match="retained"):
            ProjectionRepository.open_database(path)
    assert path.stat().st_ino == original
