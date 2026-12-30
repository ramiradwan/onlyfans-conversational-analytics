"""Preserve the two exact historical canonical v9 ledgers without normalization."""
from __future__ import annotations

from dataclasses import replace
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.rebuild import ReadOnlyCanonicalDatabase, RebuildFailure
from app.persistence import migrations, sqlite_api as sqlite3
from app.persistence.backup import SQLiteBackupError, backup_canonical_database, verify_backup
from app.persistence.database import CanonicalSQLite
from app.persistence.migrations import MigrationError, MigrationRunner
from app.persistence.retention import CreatorVaultRetention
from app.persistence.retention_restore import (
    restore_canonical_with_deletion_barriers, restore_migration_backup_with_deletion_barriers,
)


pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]

ACCOUNT = "migration-lineage-account"
NOW = datetime.now(timezone.utc)


def _ledger(connection):
    return [tuple(row) for row in connection.execute(
        "SELECT version,name,checksum,applied_at FROM schema_migrations ORDER BY version"
    )]


def _content(connection):
    result = {}
    for table in ("account_heads", "account_chats", "account_messages"):
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")
                   if row[1] != "event_kind_json"]
        result[table] = [tuple(row) for row in connection.execute(
            f"SELECT {','.join(columns)} FROM {table} ORDER BY 1,2")]
    return result


def test_delivery_gap_upgrade_preserves_existing_repairs_and_stream_cleanup(tmp_path):
    prior = tmp_path / "v43"
    prior.mkdir()
    for source in migrations.CANONICAL_MIGRATIONS_DIR.glob("*.sql"):
        if int(source.name[:4]) <= 43:
            shutil.copy2(source, prior / source.name)
    database = CanonicalSQLite(tmp_path / "canonical.sqlite3")
    MigrationRunner(database, migrations_dir=prior).run()
    key = (ACCOUNT, "installation", "stream")
    rows = [(*key, 71, 100, "rollback", "upload", 106), (*key, 112, 112, "refused_coverage", None, None)]
    with database.transaction() as connection:
        connection.execute("INSERT INTO ingest_streams VALUES (?,?,?,?)", (*key, NOW.isoformat()))
        connection.executemany("INSERT INTO ingest_recovery VALUES (?,?,?,?,?,?,?,?)", rows)
    assert MigrationRunner(database).run() == [44, 45, 46, 47, 48, 49, 50]
    with database.transaction() as connection:
        assert [tuple(row) for row in connection.execute("SELECT * FROM ingest_recovery ORDER BY through_seq")] == rows
        connection.execute("DELETE FROM ingest_streams WHERE creator_account_id=?", (ACCOUNT,))
        assert connection.execute("SELECT count(*) FROM ingest_recovery").fetchone()[0] == 0


def test_location_history_upgrade_respects_the_consumed_revision_only_in_its_epoch(tmp_path):
    prior = tmp_path / "v44"
    prior.mkdir()
    for source in migrations.CANONICAL_MIGRATIONS_DIR.glob("*.sql"):
        if int(source.name[:4]) <= 44:
            shutil.copy2(source, prior / source.name)
    database = CanonicalSQLite(tmp_path / "canonical.sqlite3")
    MigrationRunner(database, migrations_dir=prior).run()
    with database.transaction() as db:
        for name in (ACCOUNT, "rewound"):
            db.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,2,?)",
                       (name, NOW.isoformat()))
        for revision in (3, 4, 5):
            db.execute("UPDATE account_heads SET canonical_revision=?", (revision,))
        db.execute("INSERT INTO canonical_consumed_locations SELECT creator_account_id,epoch,4 FROM canonical_change_epochs")
        db.execute("UPDATE account_heads SET canonical_revision=3 WHERE creator_account_id='rewound'")
        old = dict(db.execute("SELECT revision,mark FROM canonical_revision_marks WHERE creator_account_id=?", (ACCOUNT,)))
    assert MigrationRunner(database).run() == [45, 46, 47, 48, 49, 50]
    with database.transaction() as db:
        assert dict(db.execute("SELECT revision,mark FROM canonical_revision_marks WHERE creator_account_id=?",
                               (ACCOUNT,))) == {4: old[4], 5: old[5]}
        db.execute("UPDATE account_heads SET canonical_revision=4 WHERE creator_account_id='rewound'")
        assert [row[0] for row in db.execute(
            "SELECT revision FROM canonical_revision_marks WHERE creator_account_id='rewound' ORDER BY revision"
        )] == [2, 3, 4]
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='canonical_consumed_locations'").fetchone()
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name LIKE 'canonical_%' "
                              "AND sql LIKE '%analytics_projection_activation_intents%'").fetchone()


def test_activation_retirement_keeps_inbox_and_message_positions(tmp_path):
    prior = tmp_path / "v45"
    prior.mkdir()
    for source in migrations.CANONICAL_MIGRATIONS_DIR.glob("*.sql"):
        if int(source.name[:4]) <= 45:
            shutil.copy2(source, prior / source.name)
    database = CanonicalSQLite(tmp_path / "canonical.sqlite3")
    MigrationRunner(database, migrations_dir=prior).run()
    now = NOW.isoformat()
    capability = "sha256:" + "0" * 64
    with database.transaction() as db:
        db.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,1,?)",
                   (ACCOUNT, now))
        db.execute("""INSERT INTO projection_activation_intents(
            creator_account_id,target_canonical_revision,state,requested_at) VALUES (?,1,'pending',?)""",
            (ACCOUNT, now))
        db.execute("INSERT INTO analytics_projection_witness_sequences VALUES (?,1)", (ACCOUNT,))
        db.execute("INSERT INTO analytics_projection_publication_epochs VALUES ('epoch','owner',?,'open',?,NULL)",
                   (capability, now))
        db.execute("""INSERT INTO analytics_projection_activation_intents(
            intent_id,creator_account_id,generation_id,canonical_revision,canonical_content_digest,
            projection_digest,graph_digest,pipeline_revision,pipeline_config_digest,pipeline_identity_digest,
            witness_sequence,state,reserved_at,publication_epoch,account_ref,writer_owner_id,writer_owner_pid,
            writer_process_started_at,writer_instance_nonce,writer_capability_digest,publication_capability_digest)
            VALUES ('intent',?,'generation',1,'content','projection','graph','revision','config','identity',
                    1,'reserved',?,'epoch',?,'owner',1,?,'nonce',?,?)""",
            (ACCOUNT, now, "a1:" + "0" * 64, now, capability, capability))
        mark = db.execute("SELECT mark FROM canonical_revision_marks WHERE creator_account_id=?", (ACCOUNT,)).fetchone()[0]
        ledger = _ledger(db)

    assert MigrationRunner(database).run() == [46, 47, 48, 49, 50]
    with database.read() as db:
        assert _ledger(db)[:len(ledger)] == ledger
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE sql LIKE '%analytics_projection_%'").fetchone()
        assert tuple(db.execute("SELECT creator_account_id,target_canonical_revision,state,requested_at "
                                "FROM projection_activation_intents").fetchone()) == (ACCOUNT, 1, "pending", now)
        assert db.execute("SELECT mark FROM canonical_revision_marks WHERE creator_account_id=?",
                          (ACCOUNT,)).fetchone()[0] == mark
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def _historical_database(tmp_path, lineage):
    catalog = tmp_path / "historical"
    catalog.mkdir(parents=True)
    for source in migrations.CANONICAL_MIGRATIONS_DIR.glob("*.sql"):
        if int(source.name[:4]) <= 8:
            shutil.copy2(source, catalog / source.name)
    database = CanonicalSQLite(tmp_path / "canonical.sqlite3")
    MigrationRunner(database, migrations_dir=catalog).run()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,1,?)",
            (ACCOUNT, NOW.isoformat()),
        )
        connection.execute(
            """INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,
               content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
               VALUES (?,'chat','full','fan','chat-hash',1,1,0,?)""", (ACCOUNT, NOW.isoformat()),
        )
        connection.execute(
            """INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,
               text,sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
               VALUES (?,'message','chat','fan','preserved message',?,'inbound','message-hash',1,1,0,?)""",
            (ACCOUNT, NOW.isoformat(), NOW.isoformat()),
        )
    relative = ("0009_message_catchup.sql" if lineage == "main" else
                "legacy_analytics_v9/0009_analytics_source_tokens.sql")
    source = migrations.CANONICAL_MIGRATIONS_DIR / relative
    shutil.copy2(source, catalog / source.name)
    assert MigrationRunner(database, migrations_dir=catalog).run() == [9]
    return database, catalog


def test_indexed_message_barrier_insert_and_update_are_bounded(tmp_path):
    database, _ = _historical_database(tmp_path, "main")
    MigrationRunner(database).run()

    def barrier_work(connection):
        connection.execute("SAVEPOINT barrier_probe")
        counts = []

        def block():
            counts[-1] += 1
            return 0

        try:
            connection.set_progress_handler(block, 100)
            for provenance in ("insert", "update"):
                counts.append(0)
                CreatorVaultRetention._record_barrier(connection, ACCOUNT, "message", "message", provenance, NOW)
        finally:
            connection.set_progress_handler(None, 0)
            connection.execute("ROLLBACK TO barrier_probe")
            connection.execute("RELEASE barrier_probe")
        return counts

    with database.transaction() as connection:
        small = barrier_work(connection)
    with database.transaction() as connection:
        connection.execute(
            """WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<2048)
               INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,
                   text,sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
               SELECT ?,'unrelated-'||n,'chat','fan','other',?,'inbound','hash',1,n,0,? FROM seq""",
            (ACCOUNT, NOW.isoformat(), NOW.isoformat()),
        )
    with database.transaction() as connection:
        large = barrier_work(connection)
    assert all(abs(big - prior) <= 5 for big, prior in zip(large, small, strict=True)), (small, large)


@pytest.mark.parametrize("lineage", ["main", "analytics"])
def test_upgrade_preserves_historical_ledger_content_identity_and_backup(tmp_path, lineage):
    database, _ = _historical_database(tmp_path, lineage)
    source = HistoryAnalyticsSource(SimpleNamespace(database=database))
    with database.read() as connection:
        identity = source._untracked_identity(connection, ACCOUNT)
        old_ledger, old_content = _ledger(connection), _content(connection)
        token = (connection.execute("SELECT token FROM analytics_source_tokens").fetchone()[0]
                 if lineage == "analytics" else None)
        catchup = ([tuple(row) for row in connection.execute("SELECT * FROM message_catchup")]
                   if lineage == "main" else None)
    # Exact historical prefixes remain usable by the read-only rebuild boundary.
    with ReadOnlyCanonicalDatabase(database.path) as readonly:
        readonly.validate_schema()
    runner = MigrationRunner(database, migrations_dir=migrations.CANONICAL_MIGRATIONS_DIR)
    assert runner.run() == list(range(10, 51))
    assert runner.last_backup_path is not None
    with closing(database.open_detached(runner.last_backup_path, read_only=True)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
        assert _ledger(connection) == old_ledger
        assert _content(connection) == old_content
    with database.read() as connection:
        assert _ledger(connection)[:9] == old_ledger
        assert _ledger(connection)[9][1] == (
            "analytics_source_tokens" if lineage == "main" else "message_catchup"
        )
        assert _content(connection) == old_content
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 50
        assert connection.execute("SELECT event_kind_json FROM account_messages").fetchone()[0] is None
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        current_token = connection.execute("SELECT token FROM analytics_source_tokens").fetchone()[0]
        assert len(current_token) == 32 and all(c in "0123456789abcdef" for c in current_token)
        if token is not None:
            assert current_token == token
        current_catchup = [tuple(row) for row in connection.execute("SELECT * FROM message_catchup")]
        if catchup is not None:
            assert current_catchup == [(*row, None) for row in catchup]
        else:
            assert len(current_catchup) == 1 and current_catchup[0][0] == ACCOUNT
        assert source._untracked_identity(connection, ACCOUNT) == identity
        current_identity = source._tokens.token(connection, ACCOUNT).identity
    assert source.read_identity(ACCOUNT) == current_identity
    reopened = MigrationRunner(CanonicalSQLite(database.path))
    assert reopened.run() == [] and reopened.last_backup_path is None
    with ReadOnlyCanonicalDatabase(database.path) as readonly:
        readonly.validate_schema()


@pytest.mark.parametrize("lineage", ["main", "analytics"])
@pytest.mark.parametrize("tamper", ["prefix", "name", "checksum", "gap", "duplicate", "user_version", "future"])
def test_recognized_lineage_never_excuses_invalid_history(tmp_path, lineage, tamper):
    database, _ = _historical_database(tmp_path, lineage)
    with database.transaction() as connection:
        if tamper == "prefix":
            connection.execute("UPDATE schema_migrations SET checksum=? WHERE version=1", ("0" * 64,))
        elif tamper == "name":
            connection.execute("UPDATE schema_migrations SET name='unrecognized' WHERE version=9")
        elif tamper == "checksum":
            connection.execute("UPDATE schema_migrations SET checksum=? WHERE version=9", ("0" * 64,))
        elif tamper == "gap":
            connection.execute("DELETE FROM schema_migrations WHERE version=4")
        elif tamper == "duplicate":
            # A malformed ledger must not hide duplicate rows behind a dict.
            rows = _ledger(connection)
            connection.execute("DROP TABLE schema_migrations")
            connection.execute("CREATE TABLE schema_migrations(version INTEGER,name TEXT,checksum TEXT,applied_at TEXT)")
            connection.executemany("INSERT INTO schema_migrations VALUES (?,?,?,?)", rows + [rows[4]])
        elif tamper == "user_version":
            connection.execute("PRAGMA user_version=8")
        else:
            connection.execute("INSERT INTO schema_migrations VALUES (11,'future',?,'synthetic')", ("0" * 64,))
            connection.execute("PRAGMA user_version=11")
    with database.read() as connection:
        before = (_ledger(connection), _content(connection), connection.execute("PRAGMA user_version").fetchone()[0])
    runner = MigrationRunner(database)
    with pytest.raises(MigrationError):
        runner.run()
    assert runner.last_backup_path is None
    with database.read() as connection:
        assert (_ledger(connection), _content(connection), connection.execute("PRAGMA user_version").fetchone()[0]) == before


@pytest.mark.parametrize("lineage", ["main", "analytics"])
@pytest.mark.parametrize("malformed_version", ["11", 11.1], ids=["text", "fractional"])
def test_malformed_version_types_are_refused_by_every_validation_boundary(tmp_path, lineage, malformed_version):
    database, _ = _historical_database(tmp_path, lineage)
    assert MigrationRunner(database).run() == list(range(10, 51))
    with database.transaction() as connection:
        rows = _ledger(connection)
        connection.execute("DROP TABLE schema_migrations")
        # No INTEGER affinity: preserve the malformed value instead of having
        # SQLite repair it before the validation under test can observe it.
        connection.execute("CREATE TABLE schema_migrations(version,name TEXT,checksum TEXT,applied_at TEXT)")
        # Preserve a malformed final version without SQLite affinity coercion.
        rows[-1] = (malformed_version, *rows[-1][1:])
        connection.executemany("INSERT INTO schema_migrations VALUES (?,?,?,?)", rows)
        stored_type = connection.execute(
            "SELECT typeof(version) FROM schema_migrations WHERE name=?", (rows[-1][1],)
        ).fetchone()[0]
        assert stored_type == ("text" if isinstance(malformed_version, str) else "real")
    with database.read() as connection:
        before = (_ledger(connection), _content(connection), connection.execute("PRAGMA user_version").fetchone()[0])
    runner = MigrationRunner(database)
    with pytest.raises(MigrationError):
        runner.run()
    assert runner.last_backup_path is None
    with pytest.raises(SQLiteBackupError):
        backup_canonical_database(database, tmp_path / "invalid.canonical.backup")
    with ReadOnlyCanonicalDatabase(database.path) as readonly:
        with pytest.raises(RebuildFailure, match="incompatible"):
            readonly.validate_schema()
    with database.read() as connection:
        assert (_ledger(connection), _content(connection), connection.execute("PRAGMA user_version").fetchone()[0]) == before


@pytest.mark.parametrize("lineage", ["main", "analytics"])
def test_pending_migration_failure_rolls_back_and_restart_preserves_history(tmp_path, monkeypatch, lineage):
    database, _ = _historical_database(tmp_path, lineage)
    with database.read() as connection:
        before = (_ledger(connection), _content(connection))
    apply = MigrationRunner._apply

    def broken(connection, migration):
        apply(connection, replace(migration, sql=migration.sql + "\nINSERT INTO absent_lineage_test_table VALUES (1);"))

    runner = MigrationRunner(database)
    with monkeypatch.context() as patch:
        patch.setattr(MigrationRunner, "_apply", staticmethod(broken))
        with pytest.raises(sqlite3.OperationalError):
            runner.run()
    with database.read() as connection:
        assert (_ledger(connection), _content(connection)) == before
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9
        new_table = "analytics_source_tokens" if lineage == "main" else "message_catchup"
        assert connection.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (new_table,)).fetchone() is None
    assert runner.last_backup_path is not None
    assert MigrationRunner(database).run() == list(range(10, 51))


@pytest.mark.parametrize("lineage", ["main", "analytics"])
def test_both_histories_use_the_same_future_catalog_tail(tmp_path, monkeypatch, lineage):
    database, _ = _historical_database(tmp_path, lineage)
    future = tmp_path / "future-catalog"
    shutil.copytree(migrations.CANONICAL_MIGRATIONS_DIR, future)
    (future / "0051_future_lineage_probe.sql").write_text("CREATE TABLE future_lineage_probe(value TEXT);", encoding="utf-8")
    monkeypatch.setattr(migrations, "CANONICAL_MIGRATIONS_DIR", future)
    runner = MigrationRunner(database, migrations_dir=future)
    assert runner.run() == list(range(10, 52))
    with database.read() as connection:
        assert _ledger(connection)[8][1] == ("message_catchup" if lineage == "main" else "analytics_source_tokens")
        assert _ledger(connection)[50][1] == "future_lineage_probe"
        assert connection.execute("SELECT COUNT(*) FROM future_lineage_probe").fetchone()[0] == 0
    assert runner.run() == []


@pytest.mark.parametrize("lineage", ["main", "analytics"])
def test_coverage_tracking_upgrade_rolls_back_without_rewriting_either_ledger(tmp_path, monkeypatch, lineage):
    database, catalog = _historical_database(tmp_path, lineage)
    relative = ("0010_analytics_source_tokens.sql" if lineage == "main" else
                "legacy_analytics_v9/0010_message_catchup.sql")
    path = migrations.CANONICAL_MIGRATIONS_DIR / relative
    shutil.copy2(path, catalog / path.name)
    assert MigrationRunner(database, migrations_dir=catalog).run() == [10]
    with database.read() as connection:
        before = _ledger(connection), _content(connection)
        token = connection.execute("SELECT token FROM analytics_source_tokens").fetchone()[0]
    apply = MigrationRunner._apply

    def broken(connection, migration):
        assert migration.version == 11
        apply(connection, replace(migration, sql=migration.sql + "\nINSERT INTO absent_coverage_table VALUES (1);"))

    with monkeypatch.context() as patch:
        patch.setattr(MigrationRunner, "_apply", staticmethod(broken))
        with pytest.raises(sqlite3.OperationalError):
            MigrationRunner(database).run()
    with database.read() as connection:
        assert (_ledger(connection), _content(connection)) == before
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 10
        assert connection.execute("SELECT 1 FROM sqlite_schema WHERE name='analytics_source_token_coverage_members_update'").fetchone() is None
    assert MigrationRunner(database).run() == list(range(11, 51))
    with database.read() as connection:
        assert _ledger(connection)[:10] == before[0]
        assert _content(connection) == before[1]
        assert connection.execute("SELECT token FROM analytics_source_tokens").fetchone()[0] == token
    assert MigrationRunner(database).run() == []


@pytest.mark.parametrize("lineage", ["main", "analytics"])
@pytest.mark.parametrize("destination_lineage", ["same", "other"])
def test_completed_backups_and_migration_restore_preserve_each_lineage(tmp_path, lineage, destination_lineage):
    database, _ = _historical_database(tmp_path, lineage)
    runner = MigrationRunner(database)
    assert runner.run() == list(range(10, 51))
    migration_backup = runner.last_backup_path
    assert migration_backup is not None
    backup = tmp_path / "completed.canonical.backup"
    manifest = backup_canonical_database(database, backup)
    assert verify_backup(backup, expected_store="canonical") == manifest
    with database.read() as db:
        history = tuple(db.execute("SELECT store_id,restore_incarnation FROM knowledge_store_identity").fetchone())
        assert len(history[1]) == 32 and history[1] != "0" * 32
    restored = tmp_path / "restored.sqlite3"
    restore_canonical_with_deletion_barriers(backup, restored)
    with ReadOnlyCanonicalDatabase(restored) as readonly:
        readonly.validate_schema()
        assert _ledger(readonly.connection)[8][1] == ("message_catchup" if lineage == "main" else "analytics_source_tokens")
        replaced = readonly.connection.execute("SELECT store_id,restore_incarnation FROM knowledge_store_identity").fetchone()
        assert replaced[0] == history[0] and replaced[1] != history[1]

    if destination_lineage == "other":
        other = "analytics" if lineage == "main" else "main"
        database, _ = _historical_database(tmp_path / "other-destination", other)
        assert MigrationRunner(database).run() == list(range(10, 51))
        with database.read() as connection:
            assert _ledger(connection)[8][1] == ("message_catchup" if other == "main" else "analytics_source_tokens")

    # A pre-upgrade backup cannot resurrect a message deleted after the upgrade.
    CreatorVaultRetention(database, clock=lambda: NOW).delete_message(ACCOUNT, "message")
    with database.read() as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert database.open_connection_count(database.path) == 0
    for suffix in ("-wal", "-shm"):
        Path(str(database.path) + suffix).unlink(missing_ok=True)
    restore_migration_backup_with_deletion_barriers(database, migration_backup)
    with database.read() as connection:
        restored_id = connection.execute("SELECT restore_incarnation FROM knowledge_store_identity").fetchone()[0]
        assert len(restored_id) == 32 and restored_id not in ("0" * 32, history[1], replaced[1])
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 50
        assert _ledger(connection)[8][1] == ("message_catchup" if lineage == "main" else "analytics_source_tokens")
        assert connection.execute("SELECT 1 FROM account_messages WHERE message_id='message'").fetchone() is None
        assert connection.execute("SELECT 1 FROM deletion_barriers WHERE creator_account_id=? AND scope_kind='message' AND scope_key='message'", (ACCOUNT,)).fetchone() is not None


def test_custom_catalog_is_not_treated_as_the_shipped_canonical_catalog(tmp_path):
    database, catalog = _historical_database(tmp_path, "analytics")
    (catalog / "0010_custom.sql").write_text("CREATE TABLE custom_probe(value TEXT);", encoding="utf-8")
    assert MigrationRunner(database, migrations_dir=catalog).run() == [10]
    with database.read() as connection:
        assert _ledger(connection)[9][1] == "custom"


@pytest.mark.parametrize("fault", ["changed", "missing", "unexpected"])
def test_compatibility_resources_are_pinned_and_closed(tmp_path, monkeypatch, fault):
    database, _ = _historical_database(tmp_path, "analytics")
    copied = tmp_path / "copied-catalog"
    shutil.copytree(migrations.CANONICAL_MIGRATIONS_DIR, copied)
    historical = copied / "legacy_analytics_v9" / "0009_analytics_source_tokens.sql"
    if fault == "changed":
        historical.write_bytes(historical.read_bytes() + b"\n-- changed historical bytes\n")
    elif fault == "missing":
        historical.unlink()
    else:
        (historical.parent / "0011_unexpected.sql").write_text("SELECT 1;", encoding="utf-8")
    monkeypatch.setattr(migrations, "CANONICAL_MIGRATIONS_DIR", copied)
    runner = MigrationRunner(database, migrations_dir=copied)
    with pytest.raises(MigrationError):
        runner.run()
    assert runner.last_backup_path is None
    with database.read() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 9


@pytest.mark.parametrize("lineage", ["main", "analytics"])
def test_previous_catalog_rejects_source_scoped_database_and_backup(tmp_path, monkeypatch, lineage):
    database, _ = _historical_database(tmp_path, lineage)
    MigrationRunner(database).run()
    backup = tmp_path / "source-scoped.backup"
    manifest = backup_canonical_database(database, backup)
    assert verify_backup(backup, expected_store="canonical") == manifest
    catalog = tmp_path / "previous"
    catalog.mkdir()
    for source in migrations.CANONICAL_MIGRATIONS_DIR.glob("*.sql"):
        if int(source.name[:4]) <= 21:
            shutil.copy2(source, catalog / source.name)
    shutil.copytree(migrations.CANONICAL_MIGRATIONS_DIR / "legacy_analytics_v9", catalog / "legacy_analytics_v9")
    monkeypatch.setattr(migrations, "CANONICAL_MIGRATIONS_DIR", catalog)
    with database.read() as connection, pytest.raises(migrations.SchemaCompatibilityError, match="version 22 is newer"):
        MigrationRunner.inspect(connection)
    with pytest.raises(SQLiteBackupError, match="catalog differs"):
        verify_backup(backup, expected_store="canonical")
def test_catalog_scan_uses_directory_entries_and_still_checks_current_bytes(tmp_path, monkeypatch):
    from app.persistence.migrations import load_migration_catalog

    migration_file = tmp_path / "0001_fixture.sql"
    migration_file.write_bytes(b"SELECT 1;\n")
    (tmp_path / "0002_directory.sql").mkdir()
    (tmp_path / "README.txt").write_text("Fixture", encoding="utf-8")
    separate_status_calls = []
    is_file = Path.is_file

    def observe(path, *args, **kwargs):
        separate_status_calls.append(path)
        return is_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", observe)
    first, = load_migration_catalog(tmp_path)
    migration_file.write_bytes(b"SELECT 2;\n")
    second, = load_migration_catalog(tmp_path)
    assert first.checksum != second.checksum
    assert second.sql == "SELECT 2;\n"
    assert separate_status_calls == []
