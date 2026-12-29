"""Admission and repair of findings totals in an encrypted projections store."""
from pathlib import Path
import shutil

import pytest

from app.analytics import nlp_findings_store as findings
from app.analytics.database import ProjectionsDatabase
from app.persistence import sqlite_api as sqlite3
from app.persistence.backup import SQLiteBackupError, backup_projections_database
from app.persistence.database import ProjectionsSQLite, capacity_values
from app.persistence.migrations import MigrationError
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_canonical_execution import authority_basis, execution, rows  # noqa: F401

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]

TABLES = ('nlp_accounts', 'nlp_sources')


def equal(db):
    values = capacity_values(db, 'analytics_capacity')
    assert values == ProjectionsSQLite.scan_capacity(db)
    return values


def populate(db, *, historical=True):
    for account in ('a', 'b'):
        db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,'{}',1,'paused')",
                   (account,))
        db.execute("INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,conversation_id,"
                   "message_id,lane) VALUES(?,'r','v','s','c','m','live')", (account,))
        if not historical:
            continue
        db.execute("INSERT INTO nlp_records VALUES(?,'record',?)", (account, b'{}'))
        db.execute("INSERT INTO nlp_snapshots VALUES(?,'snapshot',?)", (account, b'abc'))
        db.execute("INSERT INTO nlp_snapshot_source_pages(account_ref,snapshot_id,ordinal,document) "
                   "VALUES(?,'snapshot',0,?)", (account, b'xyz\0'))


def test_report_upgrade_indexes_existing_jobs_without_claiming_coverage(tmp_path):
    prior = tmp_path / 'old'
    prior.mkdir()
    for path in (Path(__file__).parents[1] / 'app/analytics/sql').glob('*.sql'):
        if int(path.name[:4]) <= 37:
            shutil.copy2(path, prior / path.name)
    path = tmp_path / 'findings.sqlite3'
    database = ProjectionsDatabase(path, migrations_dir=prior)
    with database.transaction() as db:
        populate(db)
        db.execute("INSERT INTO nlp_jobs(account_ref, source_ref, source_version, selection_epoch, "
                   "admission_epoch, state, lane) VALUES ('a','r','v',1,1,'pending','live')")
        db.execute("INSERT INTO nlp_literal_accounts VALUES('a','kept')")
        db.executemany("INSERT INTO nlp_erasure_state(account_ref,target_revision,account_wide,phase,identity,cursor,"
                       "record_cursor,covered_account_revision,scan_epoch) VALUES(?,7,?,?,'old','[1]','old',2,5)",
                       [('a', 0, 'erase'), ('b', 7, 'index')])
        before = dict(database.scan_capacity(db), report_rows=0, literal_bytes=0, record_bytes=0)
        before.pop('snapshot_bytes')
        before.update(report_locator_bytes=0, queue_locator_bytes=8)
    with ProjectionsDatabase(path).transaction() as db:
        assert equal(db) == before
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='nlp_literal_accounts'").fetchone()
        assert [tuple(row) for row in db.execute('SELECT account_ref,target_revision,account_wide,phase,identity,cursor,'
                'covered_account_revision,scan_epoch FROM nlp_erasure_state ORDER BY account_ref')] == [
                    ('a', 7, 0, 'scan', '', '[]', 2, 5), ('b', 7, 7, 'erase', '', '[]', 2, 5)]
        assert not db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'nlp_snapshot%' OR name IN "
                              "('nlp_records','nlp_record_origins','nlp_generation_refs','nlp_literal_derivations',"
                              "'nlp_literal_publications')").fetchall()
        for table in ('nlp_queue_positions', 'nlp_report_state', 'nlp_report_sources', 'nlp_report_findings'):
            assert not db.execute(f'SELECT 1 FROM {table}').fetchone()

        def sources():
            return [tuple(row) for row in db.execute(
                'SELECT account_ref,has_job,queue_valid_until FROM nlp_sources ORDER BY account_ref')]

        assert sources() == [('a', 1, None), ('b', 0, None)]
        db.execute("UPDATE nlp_jobs SET account_ref='b'")
        assert sources() == [('a', 0, None), ('b', 1, None)]
        db.execute("UPDATE nlp_jobs SET state='running'")
        with pytest.raises(sqlite3.IntegrityError, match='nlp_job_conflict'):
            db.execute("INSERT OR REPLACE INTO nlp_jobs(account_ref, source_ref, source_version, "
                       "selection_epoch, admission_epoch, state, lane) VALUES ('a','r','v',1,1,'running','live')")
        assert sources() == [('a', 0, None), ('b', 1, None)]
        db.execute('DELETE FROM nlp_jobs')
        assert sources() == [('a', 0, None), ('b', 0, None)]
        assert equal(db) == before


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
        assert before == dict(account_rows=2, source_rows=2, record_bytes=4, snapshot_bytes=14)
        before.update(report_rows=0, literal_bytes=0, record_bytes=0)
        before.pop('snapshot_bytes')
        before.update(report_locator_bytes=0, queue_locator_bytes=8)
        assert equal(db) == before
        db.execute('SAVEPOINT removal')
        db.execute("DELETE FROM nlp_accounts WHERE account_ref='a'")
        assert equal(db) == {name: n // 2 for name, n in before.items()}
        db.execute('ROLLBACK TO removal')
        assert equal(db) == before


@pytest.mark.parametrize('recursive', (0, 1))
def test_no_counted_row_can_be_displaced(tmp_path, recursive):
    database = ProjectionsDatabase(tmp_path / 'findings.sqlite3')
    with database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        populate(db, historical=False)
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
                           "name GLOB 'analytics_capacity_*'").fetchall()
        assert len(names) == 27
        for name, in names:
            db.execute('SAVEPOINT rule')
            db.execute(f'DROP TRIGGER {name}')
            with pytest.raises(ValueError, match='nlp_capacity_tracking'):
                capacity_values(db, 'analytics_capacity')
            db.execute('ROLLBACK TO rule')
            db.execute('RELEASE rule')
        equal(db)
        current_version = db.execute('PRAGMA user_version').fetchone()[0]
        try:
            for unsupported_version in (9999, 37):
                db.execute(f'PRAGMA user_version={unsupported_version}')
                with pytest.raises(ValueError, match='nlp_capacity_catalog'):
                    capacity_values(db, 'analytics_capacity')
        finally:
            db.execute(f'PRAGMA user_version={current_version}')
        equal(db)


def test_conflict_policy_cannot_hide_overflow_or_underflow(tmp_path):
    with ProjectionsDatabase(tmp_path / 'findings.sqlite3').transaction() as db:
        insert = ("INSERT OR {} INTO nlp_report_sources VALUES('a','m','c','r','v','s',0,'record','complete',"
                  "0,'id','hash','inbound','chat',1,NULL,1,NULL,NULL,1)")
        for conflict in ('IGNORE', 'REPLACE'):
            db.execute("UPDATE analytics_capacity SET value=? WHERE name='record_bytes'", (2**63-1,))
            with pytest.raises(sqlite3.IntegrityError, match='capacity_value_invalid'):
                db.execute(insert.format(conflict))
            assert not db.execute('SELECT 1 FROM nlp_report_sources').fetchone()
        db.execute("UPDATE analytics_capacity SET value=0 WHERE name='record_bytes'")
        db.execute(insert.format('ABORT'))
        db.execute("UPDATE analytics_capacity SET value=0 WHERE name='record_bytes'")
        with pytest.raises(sqlite3.IntegrityError, match='capacity_value_invalid'):
            db.execute('DELETE FROM nlp_report_sources')
        assert db.execute('SELECT count(*) FROM nlp_report_sources').fetchone()[0] == 1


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
    from app.analytics.opaque_refs import account_ref, message_ref
    keys = (account_ref(ACCOUNT), message_ref(ACCOUNT, 'chat-0', 'm-0-0'), 'chat-0', 'm-0-0')
    monkeypatch.setattr(findings, 'MAX_LOCATOR_BYTES', sum(len(key.encode()) for key in keys))
    assert x.runner.reconcile(ACCOUNT)
    with store.database.read() as db:
        assert equal(db)['source_rows'] == 1
        assert equal(db)['account_rows'] == 2


@pytest.mark.parametrize('change', ('missing', 'version', 'speaker', 'location', 'unchanged'))
def test_replay_repairs_only_changed_source_without_an_inventory_hash(execution, monkeypatch, change):
    from tests.test_nlp_canonical_execution import maintenance

    x = execution()
    reports = maintenance(x)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert reports.run(ACCOUNT).outcome == 'applied'
    store = x.runner.findings
    with store.database.transaction() as db:
        initial = equal(db)
        original = tuple(db.execute('SELECT * FROM nlp_report_sources').fetchone())
        if change != 'unchanged':
            db.execute('DELETE FROM nlp_report_sources')
            if change != 'missing':
                modified = list(original)
                modified[{'version': 4, 'speaker': 5, 'location': 2}[change]] = 'different'
                db.execute('INSERT INTO nlp_report_sources VALUES(' + ','.join('?' for _ in original) + ')', modified)
            equal(db)
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','m-0-0',2,1)", (ACCOUNT,))
    assert not hasattr(findings, 'inventory_digest')
    if change == 'missing':
        monkeypatch.setattr(findings, 'MAX_LOCATOR_BYTES', 0)
        assert reports.run(ACCOUNT).reason == 'report_locator_storage_limit'
        with store.database.read() as db:
            assert equal(db)['report_rows'] == 0
    monkeypatch.setattr(findings, 'MAX_LOCATOR_BYTES', initial['report_locator_bytes'])
    assert reports.run(ACCOUNT).sources == 1
    assert reports.run(ACCOUNT).outcome == 'idle'
    with store.database.read() as db:
        assert tuple(db.execute('SELECT * FROM nlp_report_sources').fetchone()) == original
        assert equal(db) == initial
    assert len(x.adapter.requests) == 1


def test_replay_record_limit_rolls_back_then_accepts_exact_size(execution, monkeypatch):
    from tests.test_nlp_canonical_execution import maintenance

    x = execution()
    reports = maintenance(x)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    size = len(rows(x, 'knowledge_results')[0]['payload'])
    store = x.runner.findings
    monkeypatch.setattr(findings, 'MAX_RECORD_STORAGE', size - 1)
    assert reports.run(ACCOUNT).reason == 'report_record_storage_limit'
    with store.database.read() as db:
        assert equal(db)['record_bytes'] == 0
        assert not db.execute('SELECT 1 FROM nlp_report_state').fetchone()
    monkeypatch.setattr(findings, 'MAX_RECORD_STORAGE', size)
    assert reports.run(ACCOUNT).outcome == 'applied'
    assert reports.run(ACCOUNT).outcome == 'idle'
    with store.database.read() as db:
        assert equal(db)['record_bytes'] == size
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='nlp_records'").fetchone()
    assert len(x.adapter.requests) == 1


@pytest.mark.parametrize('recursive', (0, 1))
def test_report_charges_survive_conflicts_and_reverse_on_cascade(execution, recursive):
    from tests.test_nlp_canonical_execution import literal_execution, maintenance

    x = literal_execution(execution)
    reports = maintenance(x)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert reports.run(ACCOUNT).findings == 5
    with x.runner.findings.database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        before = equal(db)
        assert before['report_rows'] == 1
        assert before['record_bytes'] > 0
        material = db.execute('SELECT literal_key FROM nlp_report_findings WHERE literal_key IS NOT NULL '
                              'UNION ALL SELECT key FROM nlp_subjects')
        assert before['literal_bytes'] == sum(len(key.encode()) for key, in material)
        assert before['literal_bytes'] > 0
        for table in ('nlp_report_sources', 'nlp_report_findings'):
            with pytest.raises(sqlite3.IntegrityError, match='capacity_contributor_conflict'):
                db.execute(f'INSERT OR REPLACE INTO {table} SELECT * FROM {table}')
            with pytest.raises(sqlite3.IntegrityError, match='capacity_contributor_immutable'):
                db.execute(f'UPDATE OR REPLACE {table} SET message_id=message_id')
            assert equal(db) == before
        db.execute('SAVEPOINT retract')
        db.execute('DELETE FROM nlp_report_sources')
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
        assert equal(db) == dict(before, report_rows=0, record_bytes=0, literal_bytes=0, report_locator_bytes=0)
        db.execute('ROLLBACK TO retract')
        assert equal(db) == before



def test_report_capacity_tracks_admitted_rows_and_preserves_auditing(execution):
    from tests.test_nlp_canonical_execution import literal_execution, maintenance

    x = literal_execution(execution)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert maintenance(x).run(ACCOUNT).findings == 5
    db = x.runner.findings.database
    with db.read() as connection:
        assert set(equal(connection)) == {'account_rows', 'source_rows', 'report_rows', 'record_bytes', 'literal_bytes',
                                           'queue_locator_bytes', 'report_locator_bytes'}
    assert db.audit_capacity()


def test_replacement_at_exact_child_and_literal_limits(execution, monkeypatch):
    from app.analytics import nlp_literals
    from tests.test_nlp_canonical_execution import literal_execution, maintenance

    x = literal_execution(execution)
    reports = maintenance(x)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert reports.run(ACCOUNT).findings == 5
    database = x.runner.findings.database
    with database.read() as db:
        before = equal(db)
        publication = tuple(db.execute('SELECT * FROM nlp_report_state').fetchone())

    def dirty():
        with x.repository.database.transaction() as db:
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','m-0-0',2,1)", (ACCOUNT,))

    dirty()
    monkeypatch.setattr(findings, 'MAX_COMMITTED_CHILDREN_PER_MESSAGE', 0)
    assert reports.run(ACCOUNT).reason == 'report_committed_child_limit'
    with database.read() as db:
        assert equal(db) == before
        assert tuple(db.execute('SELECT * FROM nlp_report_state').fetchone()) == publication
    monkeypatch.setattr(findings, 'MAX_COMMITTED_CHILDREN_PER_MESSAGE', 1)
    monkeypatch.setattr(nlp_literals, 'MAX_BYTES', before['literal_bytes'])
    assert reports.run(ACCOUNT).findings == 5
    with database.read() as db:
        assert equal(db) == before
    dirty()
    monkeypatch.setattr(nlp_literals, 'MAX_BYTES', before['literal_bytes'] - 1)
    assert reports.run(ACCOUNT).findings == 5
    with database.read() as db:
        assert equal(db)['literal_bytes'] == 0
        assert db.execute("SELECT count(*) FROM nlp_report_findings WHERE reason='capacity'").fetchone()[0] == 3
    assert len(x.adapter.requests) == 1


def test_failed_capacity_audit_withholds_report_and_acknowledgement(execution):
    from tests.test_nlp_canonical_execution import maintenance

    x = execution()
    reports = maintenance(x)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    database = x.runner.findings.database
    with database.transaction() as db:
        db.execute("UPDATE analytics_capacity SET value=1 WHERE name='report_rows'")
    assert not database.audit_capacity()
    assert reports.run(ACCOUNT).reason == 'report_capacity_unavailable'
    with database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_report_state').fetchone()
    assert database.recompute_capacity()['report_rows'] == 0
    assert reports.run(ACCOUNT).sources == 1
    assert reports.run(ACCOUNT).outcome == 'idle'

@pytest.mark.parametrize('name', [
    'nlp_subject_sender_identity_immutable', 'nlp_subject_sender_no_displacing_insert',
    'nlp_report_fan_coverage_insert', 'nlp_report_fan_coverage_delete',
    'nlp_report_task_coverage_insert', 'nlp_report_task_coverage_delete',
    'nlp_report_finding_check_source', 'nlp_report_finding_check_subject',
    'nlp_subject_identity_immutable', 'nlp_subject_no_displacing_insert',
    'nlp_subject_total_update', 'nlp_subject_count_insert', 'nlp_subject_count_delete',
])
def test_capacity_requires_each_report_maintenance_guard(tmp_path, name):
    with ProjectionsDatabase(tmp_path / 'report-guards.sqlite3').transaction() as db:
        before = equal(db)
        db.execute('SAVEPOINT missing_guard')
        db.execute(f'DROP TRIGGER {name}')
        with pytest.raises(ValueError, match='nlp_capacity_tracking'):
            capacity_values(db, 'analytics_capacity')
        db.execute('ROLLBACK TO missing_guard')
        db.execute('RELEASE missing_guard')
        assert equal(db) == before


def test_subject_migration_rejects_a_bad_counter_before_committing(tmp_path):
    catalog = tmp_path / 'catalog38'
    catalog.mkdir()
    source = Path(__file__).parents[1] / 'app/analytics/sql'
    for migration in source.glob('*.sql'):
        if int(migration.name[:4]) <= 38:
            shutil.copyfile(migration, catalog / migration.name)
    legacy = ProjectionsDatabase(tmp_path / 'report.sqlite3', migrations_dir=catalog)
    with legacy.transaction() as db:
        db.execute("UPDATE analytics_capacity SET value=1 WHERE name='account_rows'")
    with pytest.raises(MigrationError, match='findings capacity verification failed'):
        ProjectionsDatabase(legacy.path)
    with legacy.transaction() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 38
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='nlp_subjects'").fetchone()
        assert not db.execute('SELECT 1 FROM schema_migrations WHERE version=39').fetchone()
        assert db.execute("SELECT value FROM analytics_capacity WHERE name='account_rows'").fetchone()[0] == 1
        db.execute("UPDATE analytics_capacity SET value=0 WHERE name='account_rows'")
    with ProjectionsDatabase(legacy.path).read() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 55
        plan = db.execute("""EXPLAIN QUERY PLAN SELECT coverage,unrepresentable FROM nlp_report_sources
            INDEXED BY nlp_report_sources_fan_coverage WHERE account_ref=? AND speaker_ref=? AND participant=1
            ORDER BY coverage DESC,unrepresentable DESC LIMIT 1""", ('fixture', 'fan')).fetchone()[-1]
        assert 'SEARCH' in plan and 'nlp_report_sources_fan_coverage' in plan
        assert equal(db)['account_rows'] == 0


@pytest.mark.parametrize('restore', [False, True])
def test_queue_upgrade_preserves_capacity_claims_and_receipt_guards(tmp_path, restore):
    from app.analytics.database import checked_store_id
    from app.persistence.backup import restore_backup, verify_backup
    from tests.retired_graph_fixture import earlier_catalog

    path = tmp_path / 'queue.sqlite3'
    prior = ProjectionsDatabase(path, migrations_dir=earlier_catalog(tmp_path, 47))
    with prior.transaction() as db:
        populate(db, historical=False)
        db.execute("UPDATE nlp_sources SET read_metadata='{}',queue_valid_until=42,erasure_seen_epoch=7")
        db.execute("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,"
                   "state,lane,owner,expires_at) VALUES('a','r','v',1,2,'running','live','worker',99)")
        db.execute("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,"
                   "state,lane,record_digest,mention_outcome) VALUES('b','r','v',1,2,'done','live',?,'assessed')",
                   ('a' * 64,))
        totals = equal(db)
    if restore:
        backup = tmp_path / 'prior.backup'
        manifest = backup_projections_database(prior, backup)
        assert verify_backup(backup, expected_store='projections') == manifest
        path = tmp_path / 'restored.sqlite3'
        assert restore_backup(backup, path, expected_store='projections') == manifest
    with ProjectionsDatabase(path).transaction() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 55
        assert 'read_metadata' not in {r[1] for r in db.execute('PRAGMA table_info(nlp_sources)')}
        assert 'record_digest' not in {r[1] for r in db.execute('PRAGMA table_info(nlp_jobs)')}
        indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
        assert not indexes.intersection({'nlp_sources_scan_lane', 'nlp_jobs_record'})
        assert {'nlp_report_sources_time', 'nlp_report_sources_expiry'} <= indexes
        assert [tuple(r) for r in db.execute(
            "SELECT has_job,queue_valid_until,erasure_seen_epoch,state,owner,expires_at,mention_outcome "
            "FROM nlp_sources JOIN nlp_jobs USING(account_ref,source_ref) ORDER BY account_ref"
        )] == [(1, 42, 7, 'running', 'worker', 99, None), (1, 42, 7, 'done', None, None, 'assessed')]
        assert equal(db) == dict(totals, report_locator_bytes=0, queue_locator_bytes=8)
        assert checked_store_id(db)
        db.execute("DELETE FROM nlp_jobs WHERE account_ref='a'")
        assert db.execute("SELECT has_job FROM nlp_sources WHERE account_ref='a'").fetchone()[0] == 0
        db.execute("DELETE FROM nlp_accounts WHERE account_ref='b'")
        assert equal(db)['source_rows'] == 1
        db.execute('DROP TRIGGER nlp_jobs_attach_source')
        with pytest.raises(ValueError, match="nlp_erasure_guards_invalid"):
            checked_store_id(db)

def test_archive_upgrade_rechecks_an_idle_report_and_charges_utf8_locators(tmp_path):
    from app.analytics.database import checked_store_id
    from tests.retired_graph_fixture import earlier_catalog

    path = tmp_path / 'old.sqlite3'
    prior = ProjectionsDatabase(path, migrations_dir=earlier_catalog(tmp_path, 54))
    with prior.transaction() as db:
        populate(db, historical=False)
        db.execute("UPDATE nlp_sources SET message_id='é'")
        db.execute("""INSERT INTO nlp_report_state VALUES(
            'a','old',1,'canonical','pair',1,'selected','enrollment','profile',1,
            1,1,1,'nlp-report.findings.v2','available',NULL,1,NULL,0,'installation',1,1,NULL,'[]')""")
        db.execute("""INSERT INTO nlp_report_sources VALUES(
            'a','é','chat','ref','version','speaker',1.0,'pending','pending',
            0,NULL,NULL,2.0,'inbound','conversation',1,NULL,0,NULL,NULL)""")
        assert equal(db)['report_rows'] == 1
        with pytest.raises(ValueError, match='nlp_capacity_catalog'):
            findings.checked_capacity(db)
    with ProjectionsDatabase(path).transaction() as db:
        assert checked_store_id(db)
        charges = equal(db)
        assert tuple(db.execute('SELECT valid_until,direction FROM nlp_report_sources').fetchone()) == (2.0, 'inbound')
        with pytest.raises(sqlite3.IntegrityError, match='capacity_contributor_immutable'):
            db.execute("UPDATE nlp_report_sources SET valid_until=NULL")
        assert charges['queue_locator_bytes'] == 10 and charges['report_locator_bytes'] == 10
        assert db.execute('SELECT queue_completion_revision FROM nlp_report_state').fetchone()[0] == 0
        db.execute("UPDATE nlp_sources SET message_id='abc'")
        assert equal(db)['queue_locator_bytes'] == 12


@pytest.mark.parametrize("size", [1000, 100000])
def test_progress_sample_cost_is_independent_of_queue_size(tmp_path, size):
    from app.analytics.recurring_mentions_progress import progress_counts
    from app.analytics.database import checked_store_id

    database = ProjectionsDatabase(tmp_path / 'progress.sqlite3')
    with database.transaction() as db:
        db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode,progress_epoch) "
                   "VALUES('a','{}',1,'paused',1)")
        db.execute("""WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i<?)
            INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,conversation_id,
                                    message_id,lane,queue_valid_until,progress_epoch)
            SELECT 'a','s'||i,'v','s','c','m'||i,'live',500,1 FROM seq""", (size,))
        row = db.execute("SELECT * FROM nlp_accounts WHERE account_ref='a'").fetchone()
        calls, visits = [], []
        db.set_trace_callback(lambda _: calls.append(1))
        db.set_progress_handler(lambda: visits.append(1) or 0, 100)
        try:
            assert progress_counts(db, row, 0)['pending'] == size
        finally:
            db.set_trace_callback(None)
            db.set_progress_handler(None, 0)
        assert len(calls) == 2 and len(visits) < 3
        assert checked_store_id(db)
        db.execute('DROP TRIGGER nlp_progress_job_insert')
        with pytest.raises(ValueError, match="nlp_erasure_guards_invalid"):
            checked_store_id(db)
