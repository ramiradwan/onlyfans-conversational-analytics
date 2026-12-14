"""Admission and repair of findings totals in an encrypted projections store."""
from pathlib import Path
import shutil

import pytest

from app.analytics import nlp_contribution_replay as replay, nlp_findings_store as findings
from app.analytics.database import ProjectionsDatabase
from app.analytics.identity import source_identity
from app.persistence import sqlite_api as sqlite3
from app.persistence.backup import SQLiteBackupError, backup_projections_database
from app.persistence.database import ProjectionsSQLite, capacity_values
from app.persistence.migrations import MigrationError
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_canonical_execution import authority_basis, execution, rows  # noqa: F401

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]

TABLES = ('nlp_accounts', 'nlp_sources', 'nlp_records', 'nlp_snapshots', 'nlp_snapshot_source_pages')


def equal(db):
    values = capacity_values(db, 'analytics_capacity')
    assert values == ProjectionsSQLite.scan_capacity(db)
    return values


def populate(db):
    for account in ('a', 'b'):
        db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,'{}',1,'paused')",
                   (account,))
        db.execute("INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,conversation_id,"
                   "message_id,lane) VALUES(?,'r','v','s','c','m','live')", (account,))
        db.execute("INSERT INTO nlp_records VALUES(?,'record',?)", (account, b'{}'))
        db.execute("INSERT INTO nlp_snapshots VALUES(?,'snapshot',?)", (account, b'abc'))
        db.execute("INSERT INTO nlp_snapshot_source_pages(account_ref,snapshot_id,ordinal,document) "
                   "VALUES(?,'snapshot',0,?)", (account, b'xyz\0'))


def test_populated_upgrade_refuses_wrong_totals_and_retries(tmp_path, monkeypatch):
    prior = tmp_path / 'old'
    prior.mkdir()
    for path in (Path(__file__).parents[1] / 'app/analytics/sql').glob('*.sql'):
        if int(path.name[:4]) <= 36:
            shutil.copy2(path, prior / path.name)
    path = tmp_path / 'findings.sqlite3'
    database = ProjectionsDatabase(path, migrations_dir=prior)
    with database.transaction() as db:
        populate(db)
        before = database.scan_capacity(db)
    with monkeypatch.context() as patch:
        patch.setattr(ProjectionsSQLite, 'scan_capacity', staticmethod(lambda db: {**before, 'snapshot_bytes': 0}))
        with pytest.raises(MigrationError, match='findings capacity verification'):
            ProjectionsDatabase(path)
    with database.read() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 36
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'analytics_capacity*'").fetchone()
        assert database.scan_capacity(db) == before
    upgraded = ProjectionsDatabase(path)
    with upgraded.transaction() as db:
        assert equal(db) == before == dict(account_rows=2, source_rows=2, record_bytes=4, snapshot_bytes=14)
        db.execute('SAVEPOINT removal')
        for table in ('nlp_accounts', 'nlp_records', 'nlp_snapshots'):
            db.execute(f"DELETE FROM {table} WHERE account_ref='a'")
            equal(db)
        assert equal(db) == {name: n // 2 for name, n in before.items()}
        db.execute('ROLLBACK TO removal')
        assert equal(db) == before


@pytest.mark.parametrize('recursive', (0, 1))
def test_no_counted_row_can_be_displaced(tmp_path, recursive):
    database = ProjectionsDatabase(tmp_path / 'findings.sqlite3')
    with database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        populate(db)
        before = equal(db)
        for table in TABLES:
            with pytest.raises(sqlite3.IntegrityError, match='capacity_contributor_conflict'):
                db.execute(f"INSERT OR REPLACE INTO {table} SELECT * FROM {table} WHERE account_ref='a'")
            with pytest.raises(sqlite3.IntegrityError, match='capacity_contributor_conflict|_immutable'):
                db.execute(f"UPDATE OR REPLACE {table} SET account_ref='a' WHERE account_ref='b'")
            assert equal(db) == before


def test_all_tracking_and_immutable_guards_required_on_writer(tmp_path):
    with ProjectionsDatabase(tmp_path / 'findings.sqlite3').transaction() as db:
        names = db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND "
                           "(name GLOB 'analytics_capacity_*' OR name IN "
                           "('nlp_source_page_immutable','nlp_snapshots_immutable','nlp_records_immutable'))").fetchall()
        assert len(names) == 24
        for name, in names:
            db.execute('SAVEPOINT rule')
            db.execute(f'DROP TRIGGER {name}')
            with pytest.raises(ValueError, match='nlp_capacity_tracking'):
                capacity_values(db, 'analytics_capacity')
            db.execute('ROLLBACK TO rule')
            db.execute('RELEASE rule')
        equal(db)
        db.execute('PRAGMA user_version=9999')
        with pytest.raises(ValueError, match='nlp_capacity_catalog'):
            capacity_values(db, 'analytics_capacity')
        db.execute('PRAGMA user_version=37')


def test_conflict_policy_cannot_hide_overflow_or_underflow(tmp_path):
    with ProjectionsDatabase(tmp_path / 'findings.sqlite3').transaction() as db:
        for conflict in ('IGNORE', 'REPLACE'):
            db.execute("UPDATE analytics_capacity SET value=? WHERE name='record_bytes'", (2**63-1,))
            with pytest.raises(sqlite3.IntegrityError, match='capacity_value_invalid'):
                db.execute(f"INSERT OR {conflict} INTO nlp_records VALUES('a','r',X'00')")
            assert not db.execute('SELECT 1 FROM nlp_records').fetchone()
        db.execute("UPDATE analytics_capacity SET value=0 WHERE name='record_bytes'")
        db.execute("INSERT INTO nlp_records VALUES('a','r',X'00')")
        db.execute("UPDATE analytics_capacity SET value=0 WHERE name='record_bytes'")
        with pytest.raises(sqlite3.IntegrityError, match='capacity_value_invalid'):
            db.execute('DELETE FROM nlp_records')
        assert db.execute('SELECT count(*) FROM nlp_records').fetchone()[0] == 1


def test_failed_audit_blocks_admission_and_backup_until_verified_repair(execution, tmp_path):
    x = execution()
    database = x.runner.findings.database
    with database.transaction() as db:
        db.execute("UPDATE analytics_capacity SET value=0 WHERE name='account_rows'")
    with pytest.raises(SQLiteBackupError, match='capacity'):
        backup_projections_database(database, tmp_path / 'refused.backup')
    assert not database.audit_capacity()
    with pytest.raises(ValueError, match='nlp_capacity_invalid'):
        x.runner.findings.select('second', x.profile)
    assert database.recompute_capacity()['account_rows'] == 1
    assert database.audit_capacity()
    x.runner.findings.select('second', x.profile)
    with database.read() as db:
        assert equal(db)['account_rows'] == 2


def test_exact_account_and_locator_limits_exclude_only_new_entries(execution, monkeypatch):
    x = execution()
    monkeypatch.setattr(findings, 'MAX_ACCOUNTS', 2)
    store = x.runner.findings
    store.select('second', x.profile)
    store.select('second', x.profile)
    with pytest.raises(ValueError, match='nlp_account_limit'):
        store.select('third', x.profile)
    monkeypatch.setattr(findings, 'MAX_LOCATORS', 1)
    assert x.runner.reconcile(ACCOUNT)
    with store.database.read() as db:
        assert equal(db)['source_rows'] == 1
        assert equal(db)['account_rows'] == 2


def import_saved(x):
    return replay.replay_contribution(x.repository, x.runner.findings,
        rows(x, 'knowledge_contributions')[0]['contribution_id'], policy=x.policy, limit=1)


@pytest.mark.parametrize('change', ('missing', 'version', 'speaker', 'location', 'unchanged'))
def test_replay_rehashes_only_changed_digest_inputs(execution, monkeypatch, change):
    x = execution()
    assert x.runner.process_one(ACCOUNT)
    store = x.runner.findings
    before = store.state(ACCOUNT)
    with store.database.transaction() as db:
        original = tuple(db.execute('SELECT * FROM nlp_sources').fetchone())
        db.execute('DELETE FROM nlp_jobs')
        if change == 'missing':
            db.execute('DELETE FROM nlp_sources')
        elif change != 'unchanged':
            field = {'version': 'source_version', 'speaker': 'speaker_ref', 'location': 'message_id'}[change]
            db.execute(f"UPDATE nlp_sources SET {field}='different'")
        db.execute('UPDATE nlp_accounts SET inventory_digest=?', (findings.inventory_digest(db, before['account_ref']),))
    calls = []

    def count(db, ref):
        calls.append(ref)
        return findings.inventory_digest(db, ref)

    monkeypatch.setattr(replay, 'inventory_digest', count)
    monkeypatch.setattr(replay, 'MAX_RECORD_STORAGE', 0)
    if change == 'missing':
        monkeypatch.setattr(replay, 'MAX_LOCATORS', 0)
        with pytest.raises(ValueError, match='nlp_locator_storage_limit'):
            import_saved(x)
        assert not calls
    monkeypatch.setattr(replay, 'MAX_LOCATORS', 1)
    assert import_saved(x)['imported'] == 1
    assert import_saved(x)['imported'] == 0
    assert len(calls) == int(change in ('missing', 'version', 'speaker'))
    with store.database.read() as db:
        restored = tuple(db.execute('SELECT * FROM nlp_sources').fetchone())
        # Recovery from a missing locator does not manufacture scan metadata.
        if change != 'missing':
            assert restored == original
        assert findings.inventory_digest(db, before['account_ref']) == before['inventory_digest']
        assert equal(db)['source_rows'] == 1
        assert db.execute('SELECT count(*) FROM nlp_record_origins').fetchone()[0] == 1
    assert store.state(ACCOUNT)['inventory_digest'] == before['inventory_digest']
    assert len(x.adapter.requests) == 1


def test_replay_record_limit_rolls_back_then_accepts_exact_size(execution, monkeypatch):
    x = execution()
    monkeypatch.setattr(replay, 'MAX_RECORD_STORAGE', 0)
    with pytest.raises(ValueError, match='nlp_record_storage_limit'):
        x.runner.process_one(ACCOUNT)
    store = x.runner.findings
    size = len(rows(x, 'knowledge_members')[0]['document'])
    with store.database.read() as db:
        assert equal(db)['record_bytes'] == 0
        assert not db.execute('SELECT 1 FROM nlp_record_origins').fetchone()
    monkeypatch.setattr(replay, 'MAX_RECORD_STORAGE', size)
    assert import_saved(x)['imported'] == 1
    assert import_saved(x)['imported'] == 0
    with store.database.read() as db:
        assert equal(db)['record_bytes'] == size
    assert len(x.adapter.requests) == 1


def test_snapshot_limit_counts_pages_and_preserves_duplicate_freeze(execution, monkeypatch):
    x = execution()
    assert x.runner.process_one(ACCOUNT)
    store = x.runner.findings
    identity = source_identity(x.f.source, ACCOUNT)
    monkeypatch.setattr(findings, 'MAX_SNAPSHOT_STORAGE', 0)
    with pytest.raises(ValueError, match='nlp_snapshot_storage_limit'):
        store.freeze(ACCOUNT, identity)
    with store.database.read() as db:
        assert equal(db)['snapshot_bytes'] == 0
    monkeypatch.setattr(findings, 'MAX_SNAPSHOT_STORAGE', 64 * 1024 * 1024)
    frozen = store.freeze(ACCOUNT, identity)
    with store.database.read() as db:
        size = equal(db)['snapshot_bytes']
        assert size > db.execute('SELECT length(document) FROM nlp_snapshots').fetchone()[0]
    monkeypatch.setattr(findings, 'MAX_SNAPSHOT_STORAGE', size)
    assert store.freeze(ACCOUNT, identity) == frozen
    with store.database.read() as db:
        assert equal(db)['snapshot_bytes'] == size
