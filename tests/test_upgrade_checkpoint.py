"""Real encrypted checkpoints, process interruption and forward-only resume."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import ctypes
import os
import shutil
import subprocess
import sys
import time

import pytest

from app.core import startup_maintenance as startup
from app.persistence.database import AuthSQLite, CanonicalSQLite, LocalSQLite, open_encrypted_sqlite
from app.persistence.migrations import InstallationMigrationLock, MigrationLockError, MigrationRunner, MigrationCancelled
from app.persistence.private_files import apply_private_file_security
from app.persistence import upgrade_lifecycle as upgrade
from app.security.local_data_key import database_key

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]
REPOSITORY = Path(__file__).resolve().parents[1]


def catalogs(tmp_path):
    directories = []
    for name in ("auth", "canonical"):
        directory = tmp_path / (name + "-catalog")
        directory.mkdir()
        (directory / "0001_retained.sql").write_text(
            "CREATE TABLE retained(value TEXT NOT NULL); INSERT INTO retained VALUES ('before migration');", encoding="utf-8")
        directories.append(directory)
    return tuple(upgrade.UpgradeStore(name + ".sqlite3", name, directory)
                 for name, directory in zip(("auth", "canonical"), directories))


def seed(root, stores):
    for store in stores:
        database = LocalSQLite(root / store.filename, key_scope=store.key_scope)
        MigrationRunner(database, migrations_dir=store.catalog).run()
    (root / "runtime.env").write_bytes(b"synthetic exact configuration and secret marker")
    apply_private_file_security(root / "runtime.env")
    for store in stores:
        (store.catalog / "0002_forward.sql").write_text(
            "UPDATE retained SET value='committed migration result';", encoding="utf-8")


def value(root, store, *, snapshot=False):
    path = root / (store.filename + ".bak") if snapshot else root / store.filename
    key_root = root.parent if snapshot else root
    key = database_key(key_root / store.filename, store.key_scope, create_if_missing=False)
    with closing(open_encrypted_sqlite(path, key, read_only=True,
                                      immutable=not path.with_name(path.name + "-wal").exists())) as connection:
        return connection.execute("SELECT value FROM retained").fetchone()[0]


def _restart(root, monkeypatch):
    with InstallationMigrationLock(root / startup.WRITER_LOCK_FILENAME, timeout_seconds=3) as lease:
        with monkeypatch.context() as patch:
            patch.setattr(startup, "_held_lease", lease)
            databases = tuple(path.name for path in root.glob("*.sqlite3"))
            startup.admit_retained_schemas(startup.RetainedState(root, "provisioning", databases))


def _unfinished_backup(directory, store_name):
    return directory / f"{store_name}.schema-v1-to-v2.20260831T120000000000Z-deadbeef.bak.tmp"


@pytest.mark.parametrize("pending", [False, True], ids=["current", "pending"])
def test_restart_removes_interrupted_migration_backup(tmp_path, monkeypatch, pending):
    root = tmp_path / "retained"
    catalog = REPOSITORY / "app" / "persistence" / "sql"
    alternate = tmp_path / "alternate-catalog"
    alternate.mkdir()
    sources = sorted(catalog.glob("*.sql"))
    for path in sources[:-1] if pending else sources:
        shutil.copyfile(path, alternate / path.name)
    if not pending:
        version = int(sources[-1].name.split("_", 1)[0]) + 1
        (alternate / f"{version:04}_backup_fixture.sql").write_text("SELECT 1;", encoding="utf-8")
    database = CanonicalSQLite(root / "canonical.sqlite3")
    runner = MigrationRunner(database, migrations_dir=alternate if pending else catalog)
    runner.run()
    with database.read() as connection:
        finished = runner._backup(connection, {}, 1)
    with database.transaction() as connection:
        # Fill more than one SQLite backup step so the child pauses mid-copy.
        connection.execute("CREATE TABLE backup_payload (data BLOB)")
        connection.execute("INSERT INTO backup_payload VALUES (zeroblob(6 * 1024 * 1024))")

    script = """
import sys
from pathlib import Path
from threading import Event
from app.core.startup_maintenance import WRITER_LOCK_FILENAME
from app.persistence.database import CanonicalSQLite
from app.persistence.migrations import InstallationMigrationLock, MigrationRunner

root, catalog = map(Path, sys.argv[1:])

def pause_copy():
    if any((root / 'backups').glob('*.bak.tmp-journal')):
        (root / 'copy-started').touch()
        Event().wait()
    return False

with InstallationMigrationLock(root / WRITER_LOCK_FILENAME):
    MigrationRunner(CanonicalSQLite(root / 'canonical.sqlite3'), migrations_dir=catalog,
                    should_cancel=pause_copy).run()
"""
    ready = root / "copy-started"
    with subprocess.Popen([sys.executable, "-B", "-c", script, str(root), str(catalog if pending else alternate)],
                          cwd=REPOSITORY) as child:
        try:
            deadline = time.monotonic() + 60
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), f"child did not reach the backup write (exit {child.poll()})"
            [temporary] = runner.backups_dir.glob("*.bak.tmp")
            journal = temporary.with_name(temporary.name + "-journal")
            assert journal.is_file()
            with pytest.raises(MigrationLockError), InstallationMigrationLock(root / startup.WRITER_LOCK_FILENAME):
                pytest.fail("a second start acquired the live writer's lease")
        finally:
            child.kill()
            child.wait(timeout=30)

    assert temporary.is_file() and journal.is_file()
    sidecars = [temporary.with_name(temporary.name + suffix) for suffix in ("-wal", "-shm")]
    for sidecar in sidecars:
        sidecar.touch()
    if pending:
        finished.unlink()

    _restart(root, monkeypatch)
    assert not any(path.exists() for path in (temporary, journal, *sidecars))
    [published] = runner.backups_dir.iterdir()
    if pending:
        assert published.suffix == ".bak" and published != finished
    else:
        assert published == finished
    with database.read() as connection:
        assert not MigrationRunner.inspect(connection, migrations_dir=catalog).pending_versions


def test_start_removes_unfinished_backup_of_current_auth_store(tmp_path, monkeypatch):
    auth = AuthSQLite(tmp_path / "auth.sqlite3")
    runner = MigrationRunner(auth, migrations_dir=REPOSITORY / "app" / "persistence" / "auth_sql")
    runner.run()
    runner.backups_dir.mkdir()
    temporary = _unfinished_backup(runner.backups_dir, auth.path.name)
    temporary.touch()

    _restart(tmp_path, monkeypatch)
    assert not temporary.exists()


def test_space_check_follows_unfinished_backup_removal(tmp_path, monkeypatch):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    temporary = _unfinished_backup(root / "backups", stores[0].filename)
    temporary.parent.mkdir()
    temporary.touch()
    monkeypatch.setattr(upgrade, "_available_disk_bytes", lambda _: 0 if temporary.exists() else 1 << 40)

    with InstallationMigrationLock(root / startup.WRITER_LOCK_FILENAME) as lease:
        assert upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B", writer_lock=lease)
    assert not temporary.exists()


def test_migration_backup_cleanup_preserves_other_entries(tmp_path, monkeypatch):
    root = tmp_path / "projection-backups"
    root.mkdir()
    name = _unfinished_backup(root, "projections.sqlite3").name
    similar = root / name.replace(".schema-v", ".schema-x", 1)
    other_store = root / name.replace("projections.sqlite3", "auth.sqlite3", 1)
    directory = root / (name + "-journal")
    link = root / (name + "-wal")
    stray_sidecar = root / (name + "-shm")
    similar.touch()
    other_store.touch()
    directory.mkdir()
    try:
        link.symlink_to(similar)
    except OSError as error:
        if getattr(error, "winerror", None) != 1314:
            raise
        link.hardlink_to(similar)  # Windows can restrict symlink creation.
    stray_sidecar.touch()

    _restart(tmp_path, monkeypatch)
    assert not stray_sidecar.exists()
    assert similar.is_file() and other_store.is_file() and directory.is_dir()
    assert link.samefile(similar)


def test_migration_backup_cleanup_retries_after_unlink_failure(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    temporary = _unfinished_backup(root, "canonical.sqlite3")
    sidecar = temporary.with_name(temporary.name + "-wal")
    temporary.touch()
    sidecar.touch()
    unlink = Path.unlink

    def deny_unlink(path: Path, *args, **kwargs):
        if path == temporary:
            raise PermissionError("test file is busy")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny_unlink)
        _restart(tmp_path, monkeypatch)
    assert temporary.is_file()
    assert not sidecar.exists()
    _restart(tmp_path, monkeypatch)
    assert not temporary.exists()


@pytest.mark.parametrize("checkpoint", [False, True])
def test_copy_verification_polls_during_integrity_check(tmp_path, monkeypatch, checkpoint):
    store = catalogs(tmp_path)[0]
    root = tmp_path / "retained"
    database = LocalSQLite(root / store.filename, key_scope=store.key_scope)
    runner = MigrationRunner(database, migrations_dir=store.catalog)
    runner.run()
    with database.transaction() as connection:
        connection.executemany("INSERT INTO retained VALUES (?)", [("row",)] * 2000)
    inspection = upgrade.inspect_existing_stores(root, (store,))[store.filename]
    verifying = False

    def observe(statement):
        nonlocal verifying
        if statement.lower().startswith("pragma integrity_check"):
            verifying = True

    def cancelled():
        return verifying

    if checkpoint:
        def watch(path, *args, **kwargs):
            connection = open_encrypted_sqlite(path, *args, **kwargs)
            if path.name.endswith(".tmp") and kwargs.get("read_only"):
                connection.set_trace_callback(observe)
            return connection

        monkeypatch.setattr(upgrade, "open_encrypted_sqlite", watch)
        target = root / "snapshot.bak"
        with pytest.raises(MigrationCancelled):
            upgrade._snapshot_database(root, store, target, inspection, cancelled)
        assert not target.exists()
    else:
        original = database.open_detached

        def watch_copy(*args, **kwargs):
            connection = original(*args, **kwargs)
            connection.set_trace_callback(observe)
            return connection

        monkeypatch.setattr(database, "open_detached", watch_copy)
        runner.should_cancel = cancelled
        with database.read() as connection, pytest.raises(MigrationCancelled):
            runner._backup(connection, {1: None}, 2)
        assert not list(runner.backups_dir.iterdir())
    assert verifying
    assert value(root, store) == "before migration"


def test_complete_verified_checkpoint_precedes_first_authoritative_migration(tmp_path):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    phases = []
    def phase(name):
        phases.append(name)
        if name == "migrating":
            journal = upgrade._read_protected(root / upgrade.JOURNAL_FILENAME)
            assert journal["phase"] == "intent"
            for store in stores:
                assert value(root / upgrade.CHECKPOINT_DIRECTORY, store, snapshot=True) == "before migration"
                assert not (root / upgrade.CHECKPOINT_DIRECTORY / (store.filename + ".bak")).read_bytes().startswith(b"SQLite format 3")
            for file in (root / upgrade.CHECKPOINT_DIRECTORY).iterdir():
                assert b"synthetic exact configuration and secret marker" not in file.read_bytes()
    assert upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B", on_phase=phase)
    assert phases == ["checking", "checkpointing", "checkpointing", "checkpointing", "migrating", "migrating", "validating", "complete"]
    assert [value(root, store) for store in stores] == ["committed migration result"] * 2
    assert upgrade._read_protected(root / upgrade.JOURNAL_FILENAME)["phase"] == "complete"
    assert not (root / upgrade.CHECKPOINT_DIRECTORY).exists()
    before = (root / upgrade.JOURNAL_FILENAME).read_bytes()
    assert not upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
    assert (root / upgrade.JOURNAL_FILENAME).read_bytes() == before


def _crash_at(root, stores, phase, occurrence=1):
    script = """
import os,sys
from pathlib import Path
from app.core.startup_maintenance import acquire_runtime_ownership
from app.persistence.upgrade_lifecycle import UpgradeStore,maintain_existing_stores
root=Path(sys.argv[1])
stores=tuple(UpgradeStore(n+'.sqlite3',n,Path(p)) for n,p in zip(('auth','canonical'),sys.argv[2:4]))
# The public lower owner uses the same lease as real boot; root layout here is
# a bounded mechanism fixture rather than a production runtime.env.
from app.persistence.migrations import InstallationMigrationLock
with InstallationMigrationLock(root/'.ofca-runtime-writer.lock'):
 count=0
 def progress(phase):
  global count
  if phase==sys.argv[4]:
   count+=1
   if count==int(sys.argv[5]): os._exit(91)
 maintain_existing_stores(root,stores,release_id='synthetic-B',on_phase=progress)
"""
    result = subprocess.run([sys.executable, "-c", script, str(root), *(str(s.catalog) for s in stores),
                             phase, str(occurrence)], cwd=REPOSITORY, env=os.environ.copy(), timeout=30)
    assert result.returncode == 91


@pytest.mark.parametrize("phase,occurrence", [("checkpointing", 2), ("migrating", 2), ("validating", 1)])
def test_killed_process_resumes_forward_without_restoring_committed_state(tmp_path, phase, occurrence):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    _crash_at(root, stores, phase, occurrence)
    if phase == "checkpointing":
        assert (root / upgrade.CHECKPOINT_DIRECTORY / "auth.sqlite3.bak").is_file()
        assert not (root / upgrade.JOURNAL_FILENAME).exists()
    if phase == "migrating":
        assert [value(root, store) for store in stores] == ["committed migration result", "before migration"]
    assert upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
    assert [value(root, store) for store in stores] == ["committed migration result"] * 2
    assert not (root / upgrade.CHECKPOINT_DIRECTORY).exists()


def test_resume_refuses_different_target_and_preserves_every_authoritative_byte(tmp_path):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    _crash_at(root, stores, "migrating", 2)
    before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file() and not p.name.endswith("-shm")}
    with pytest.raises(upgrade.UpgradeRecoveryRequired, match="target_conflict"):
        upgrade.maintain_existing_stores(root, stores, release_id="different-release")
    assert {p.name: p.read_bytes() for p in root.iterdir() if p.is_file() and not p.name.endswith("-shm")} == before


def test_checkpoint_tampering_cannot_resume_or_become_a_new_installation(tmp_path):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    _crash_at(root, stores, "migrating", 2)
    snapshot = root / upgrade.CHECKPOINT_DIRECTORY / "auth.sqlite3.bak"
    snapshot.write_bytes(b"synthetic damaged checkpoint")
    with pytest.raises(upgrade.UpgradeRecoveryRequired, match="checkpoint_changed"):
        upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
    assert value(root, stores[0]) == "committed migration result"
    assert value(root, stores[1]) == "before migration"


def test_missing_store_after_interruption_never_creates_replacement(tmp_path):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    _crash_at(root, stores, "migrating", 2)
    (root / "canonical.sqlite3").unlink()
    with pytest.raises(upgrade.UpgradeRecoveryRequired, match="retained_state_changed"):
        upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
    assert not (root / "canonical.sqlite3").exists()


def test_insufficient_space_and_cancellation_precede_authoritative_writes(tmp_path, monkeypatch):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    monkeypatch.setattr(upgrade, "_available_disk_bytes", lambda _: 0)
    with pytest.raises(upgrade.UpgradeRecoveryRequired, match="space_insufficient") as refused:
        upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
    stores_size = sum(len(data) for name, data in before.items() if ".sqlite3" in name)
    assert refused.value.needs == 3 * stores_size + upgrade._RESERVE_BYTES
    assert {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()} == before
    assert [value(root, store) for store in stores] == ["before migration"] * 2
    assert not (root / upgrade.JOURNAL_FILENAME).exists()
    assert not (root / upgrade.CHECKPOINT_DIRECTORY).exists()
    with pytest.raises(MigrationCancelled):
        upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B", should_cancel=lambda: True)


def _mock_windows_disk_query(monkeypatch, query):
    class NativeAPI:
        @staticmethod
        def WinDLL(*args, **kwargs):
            return type("Kernel", (), {"GetDiskFreeSpaceExW": query})()

        def __getattr__(self, name):
            return getattr(ctypes, name)

    # Keep real ACL and key APIs intact in the encrypted transition fixture.
    monkeypatch.setattr(upgrade, "ctypes", NativeAPI())


@pytest.mark.skipif(os.name != "nt", reason="Windows caller-available quota contract")
@pytest.mark.parametrize("caller_available", [32 * 1024**2, 7 * 1024**3])
def test_windows_capacity_uses_caller_allowance_before_checkpoint(tmp_path, monkeypatch, caller_available):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    calls = []

    class Query:
        def __call__(self, path, available, total, free):
            calls.append(path)
            ctypes.cast(available, ctypes.POINTER(ctypes.c_ulonglong))[0] = caller_available
            if total is not None:
                ctypes.cast(total, ctypes.POINTER(ctypes.c_ulonglong))[0] = 1024**4
            if free is not None:
                ctypes.cast(free, ctypes.POINTER(ctypes.c_ulonglong))[0] = 800 * 1024**3
            return 1

    _mock_windows_disk_query(monkeypatch, Query())
    monkeypatch.setattr(upgrade.shutil, "disk_usage", lambda _: type("Space", (), {"free": 800 * 1024**3})())
    assert upgrade._available_disk_bytes(root) == caller_available
    if caller_available < upgrade._RESERVE_BYTES:
        with pytest.raises(upgrade.UpgradeRecoveryRequired, match="space_insufficient"):
            upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
        assert {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()} == before
        assert not (root / upgrade.JOURNAL_FILENAME).exists()
        assert not (root / upgrade.CHECKPOINT_DIRECTORY).exists()
    else:
        assert upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
        assert [value(root, store) for store in stores] == ["committed migration result"] * 2
    assert calls == [str(root), str(root)]


@pytest.mark.skipif(os.name != "nt", reason="Windows capacity-query failure contract")
def test_windows_capacity_query_failure_never_falls_back_to_volume_space(tmp_path, monkeypatch):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}

    class Query:
        def __call__(self, *args):
            ctypes.set_last_error(5)
            return 0

    _mock_windows_disk_query(monkeypatch, Query())
    monkeypatch.setattr(upgrade.shutil, "disk_usage", lambda _: pytest.fail("volume-free fallback would bypass caller quota"))
    with pytest.raises(OSError) as error:
        upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
    assert error.value.winerror == 5
    assert {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()} == before
    assert not (root / upgrade.JOURNAL_FILENAME).exists()
    assert not (root / upgrade.CHECKPOINT_DIRECTORY).exists()


def test_authenticated_deletion_after_completion_cannot_restore_from_upgrade_cohort(tmp_path):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
    with LocalSQLite(root / stores[1].filename, key_scope=stores[1].key_scope).transaction() as connection:
        connection.execute("DELETE FROM retained")
    assert not (root / upgrade.CHECKPOINT_DIRECTORY).exists()
    assert not upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
    with LocalSQLite(root / stores[1].filename, key_scope=stores[1].key_scope).read() as connection:
        assert connection.execute("SELECT COUNT(*) FROM retained").fetchone()[0] == 0


def test_cancellation_rolls_back_uncommitted_schema_and_ledger_before_exit(tmp_path, monkeypatch):
    stores = catalogs(tmp_path)
    root = tmp_path / "retained"
    seed(root, stores)
    (stores[0].catalog / "0002_forward.sql").write_text(
        "CREATE TABLE half_written AS WITH RECURSIVE work(n) AS (VALUES(0) UNION ALL SELECT n+1 FROM work WHERE n<10000) SELECT n FROM work; UPDATE retained SET value='committed migration result';",
        encoding="utf-8")
    entered = [False]
    steps = [0]
    original = MigrationRunner._apply
    def applying(connection, migration):
        entered[0] = True
        original(connection, migration)
    def cancelled():
        if entered[0]:
            steps[0] += 1
        return steps[0] >= 4
    monkeypatch.setattr(MigrationRunner, "_apply", staticmethod(applying))
    with pytest.raises(MigrationCancelled):
        upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B", should_cancel=cancelled)
    assert entered[0]
    database = LocalSQLite(root / stores[0].filename, key_scope=stores[0].key_scope)
    with database.read() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 1
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='half_written'").fetchone() is None
    assert value(root, stores[0]) == "before migration"
    assert upgrade._read_protected(root / upgrade.JOURNAL_FILENAME)["phase"] == "intent"
    assert upgrade.maintain_existing_stores(root, stores, release_id="synthetic-B")
    assert value(root, stores[0]) == "committed migration result"
