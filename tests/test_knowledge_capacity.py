"""Canonical admission budgets under writes, conflicts, migration and recovery."""
import shutil

import pytest

from app.persistence import sqlite_api as sqlite3
from app.persistence.backup import SQLiteBackupError, backup_canonical_database
from app.persistence.contributions import ContributionRepository
from app.persistence.database import CanonicalSQLite, capacity_values
from app.persistence.migrations import CANONICAL_MIGRATIONS_DIR, MigrationRunner
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_knowledge_contributions import create, data, seal  # noqa: F401

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


def equal(db):
    expected = ContributionRepository._scan_capacity(db)
    values = capacity_values(db, 'canonical_capacity')
    assert (values['job_rows'], values['storage_units']) == expected
    assert ContributionRepository._capacity(db) == (expected[0], expected[1] - values['exempt_bytes'])
    return expected


def seed_jobs(db, count):
    db.executemany(
        "INSERT INTO knowledge_jobs(job_id,installation_id,request_id,contribution_id,creator_account_id,"
        "spec,spec_sha256,profile,state,created_at) VALUES(?,'test',?,?,?,?,'spec',?,'pending',0)",
        ((str(i), str(i), str(i), ACCOUNT, b'{}', b'{}') for i in range(count)),
    )


def store_at_version_22(tmp_path):
    previous = tmp_path / 'previous'
    previous.mkdir()
    for path in CANONICAL_MIGRATIONS_DIR.glob('*.sql'):
        if int(path.name[:4]) <= 22:
            shutil.copy2(path, previous / path.name)
    database = CanonicalSQLite(tmp_path / 'canonical.sqlite3')
    MigrationRunner(database, migrations_dir=previous).run()
    return database


def test_populated_upgrade_seeds_both_budgets_and_checks_the_same_prefix(tmp_path):
    database = store_at_version_22(tmp_path)
    with database.transaction() as db:
        seed_canonical_conflicts(db, lambda: None)
        before = ContributionRepository._scan_capacity(db)
    assert MigrationRunner(database).run()[0] == 23
    with database.read() as db:
        assert equal(db) == before


def test_admission_at_the_job_limit(data, monkeypatch):
    _, repo, spec, members, profile, _, policy = data
    with repo.database.transaction() as db:
        seed_jobs(db, 4095)
    with monkeypatch.context() as patch:
        def no_scan(*args):
            raise AssertionError('full scan on admission')

        patch.setattr(ContributionRepository, '_storage', no_scan)
        create(data)
        from uuid import uuid4
        job_id = str(uuid4())
        extra = spec.model_copy(update={'job_id': job_id, 'request_id': job_id, 'contribution_id': str(uuid4())})
        with pytest.raises(ValueError, match='knowledge_storage_full'):
            repo.create_job(extra, members, profile_bytes=profile.model_dump_json().encode(), policy=policy)
    with repo.database.read() as db:
        assert equal(db)[0] == 4096
        assert db.execute('SELECT live_jobs FROM knowledge_meter').fetchone()[0] == 4096


@pytest.mark.parametrize('recursive', (0, 1))
def test_retirement_and_rollback_keep_the_exact_storage_total(data, recursive):
    _, repo, spec, *_ = data
    seal(data)
    with repo.database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        before = capacity_values(db, 'canonical_capacity')
        db.execute('SAVEPOINT deletion')
        db.execute('INSERT INTO knowledge_retiring VALUES(?)', (spec.job_id,))
        after = capacity_values(db, 'canonical_capacity')
        assert after['job_rows'] == 0 and after['compact_bytes'] < before['compact_bytes']
        repo.verify_capacity_in(db)
        db.execute('ROLLBACK TO deletion')
        assert capacity_values(db, 'canonical_capacity') == before
        db.execute("DELETE FROM account_messages WHERE message_id='m-0-0'")
        assert capacity_values(db, 'canonical_capacity') == after
        repo.verify_capacity_in(db)


@pytest.mark.parametrize('recursive', (0, 1))
def test_saved_selection_shares_canonical_budget_on_insert_replace_and_removal(data, recursive):
    from app.persistence.findings_selection import remove_in, select_in

    _, repo, *_ = data
    with repo.database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        initial = equal(db)
        select_in(db, 'unit', ACCOUNT, 'a' * 64, intent='intent', binding=b'abc')
        selected = equal(db)
        assert selected[1] == initial[1] + len('unit' + ACCOUNT + 'selected' + 'a' * 64 + 'intent') + 8 + 3
        with pytest.raises(sqlite3.IntegrityError, match='source_displacing_insert'):
            db.execute('INSERT OR REPLACE INTO findings_selections SELECT * FROM findings_selections')
        assert equal(db) == selected
        select_in(db, 'unit', ACCOUNT, 'a' * 64, intent='intent', binding=b'abcdef')
        assert equal(db)[1] == selected[1] + 3
        remove_in(db, ACCOUNT)
        assert equal(db)[1] == initial[1] + len('unit' + ACCOUNT + 'removed' + 'intent') + 8
        db.execute('DELETE FROM findings_selections')
        assert equal(db) == initial


def test_every_rule_is_required_on_the_admitting_connection(data):
    _, repo, *_ = data
    with repo.database.transaction() as db:
        triggers = db.execute("SELECT name FROM sqlite_master WHERE type='trigger' "
                              "AND (name GLOB 'canonical_capacity_*' OR "
                              "name GLOB 'analytics_change_findings_selections_*')").fetchall()
        assert len(triggers) == 63
        for row in triggers:
            db.execute('SAVEPOINT gap')
            db.execute(f'DROP TRIGGER {row[0]}')
            with pytest.raises(ValueError, match='knowledge_capacity_tracking'):
                repo._capacity(db)
            db.execute('ROLLBACK TO gap')
            db.execute('RELEASE gap')
        equal(db)


def test_failed_audit_blocks_admission_and_backup_until_reconstruction(data, tmp_path):
    _, repo, *_ = data
    with repo.database.transaction() as db:
        db.execute("UPDATE canonical_capacity SET value=value+1 WHERE name='storage_units'")
    assert not repo.audit_capacity()
    with pytest.raises(ValueError, match='knowledge_capacity_invalid'):
        create(data)
    with pytest.raises(SQLiteBackupError, match='capacity'):
        backup_canonical_database(repo.database, tmp_path / 'refused.backup')
    repaired = repo.recompute_capacity()
    with repo.database.read() as db:
        assert equal(db) == repaired
    assert repo.audit_capacity()
    create(data)


@pytest.mark.parametrize('conflict', ('IGNORE', 'REPLACE'))
def test_outer_conflict_policy_cannot_hide_counter_overflow(data, conflict):
    _, repo, *_ = data
    with repo.database.transaction() as db:
        db.execute("UPDATE canonical_capacity SET value=? WHERE name='storage_units'", (2**63-1,))
        with pytest.raises(sqlite3.IntegrityError, match='capacity_value_invalid'):
            db.execute(f"INSERT OR {conflict} INTO knowledge_jobs(job_id,installation_id,request_id,contribution_id,"
                       "creator_account_id,spec,spec_sha256,profile,state,created_at) "
                       "VALUES('a','i','a','c',?,X'01','d',X'00','pending',0)", (ACCOUNT,))
        assert not db.execute("SELECT 1 FROM knowledge_jobs").fetchone()
        assert repo._capacity(db) == (0, 2**63-1)

KEYS = {
    'knowledge_jobs': ('job_id', 'installation_id request_id', 'contribution_id'),
    'knowledge_sources': ('job_id ordinal', 'job_id source_ref'),
    'knowledge_members': ('job_id ordinal',),
    'text_analysis_enrollments': ('enrollment_id', 'installation_id external_key',
                                  'installation_id creator_account_id'),
    'text_analysis_intents': ('job_id', 'contribution_id', 'installation_id external_key', 'slot_sha256'),
    'text_analysis_preview_outputs': ('contribution_id', 'job_id'),
    'text_analysis_enrollment_capsules': ('enrollment_id',),
    'text_analysis_account_current': ('installation_id creator_account_id', 'enrollment_id'),
    'text_analysis_enrollment_commands': ('installation_id command_key',),
    'text_analysis_preview_requests': ('job_id',),
    'text_analysis_preview_capsules': ('job_id',),
    'authoritative_pair': ('singleton',),
    'text_analysis_client_intents': ('installation_id kind intent_key',),
}


def seed_canonical_conflicts(db, verify):
    rows = {}
    for index in (1, 2):
        suffix = str(index)
        job = 'capacity-job-' + suffix
        enrollment = 'capacity-enrollment-' + suffix
        installation = 'capacity-installation'
        account = 'capacity-account-' + suffix

        def insert(table, statement, params):
            db.execute(statement, params)
            verify()
            key = KEYS[table][0].split()
            rows.setdefault(table, []).append(dict(db.execute(
                f'SELECT * FROM {table} WHERE {" AND ".join(f"{column}=?" for column in key)}',
                params[:len(key)]).fetchone()))

        insert('knowledge_jobs',
               "INSERT INTO knowledge_jobs(job_id,installation_id,request_id,contribution_id,creator_account_id,"
               "spec,spec_sha256,profile,state,created_at) VALUES(?,?,?,?,?,?,'spec',?,'pending',0)",
               (job, installation, job, 'capacity-contribution-'+suffix, ACCOUNT, 42, 'é\0tail'))
        insert('knowledge_sources', 'INSERT INTO knowledge_sources VALUES(?,?,?,?,?,?,?,?)',
               (job, index, ACCOUNT, 'chat', 'message', 'speaker', 'source-'+suffix, b'{}'))
        db.execute('INSERT INTO knowledge_attempts VALUES(?,1,?,0)', (job, 'attempt'))
        verify()
        insert('knowledge_members', "INSERT INTO knowledge_members VALUES(?,?,?,'{}',1,'attempt')", (job, index, 1.25))
        insert('text_analysis_enrollments', "INSERT INTO text_analysis_enrollments VALUES(?,?,?,?,?,?,'hash',?,'enabled',0)",
               (enrollment, installation, 'external-'+suffix, account, 'principal', b'{}', b'{}'))
        for kind, external, selected, slot in (('external', 'intent-'+suffix, None, None),
                                               ('selected', None, enrollment, 'slot-'+suffix)):
            insert('text_analysis_intents', 'INSERT INTO text_analysis_intents '
                   '(job_id,contribution_id,installation_id,external_key,enrollment_id,slot_sha256,creator_account_id,'
                   'principal_id,authority_kind,reference_id,compact_jws_sha256,context,meaning_sha256,spec_sha256,'
                   'scope_sha256,parameter_sha256,state,created_at) '
                   "VALUES(?,?,?,?,?,?,?,'principal','license','reference','token',?,'meaning','spec','scope','param','pending',0)",
                   (job+'-'+kind, 'intent-contribution-'+kind+suffix, installation, external, selected, slot, account, b'{}'))
        insert('text_analysis_preview_outputs', "INSERT INTO text_analysis_preview_outputs VALUES(?,?,?,'hash',1,'attempt')",
               ('preview-'+suffix, job, b'{}'))
        insert('text_analysis_enrollment_capsules', "INSERT INTO text_analysis_enrollment_capsules VALUES(?,?,'hash',?,'hash','hash')",
               (enrollment, b'{}', b'{}'))
        insert('text_analysis_account_current', 'INSERT INTO text_analysis_account_current VALUES(?,?,?,1,?)',
               (installation, account, 'principal', enrollment))
        insert('text_analysis_enrollment_commands', "INSERT INTO text_analysis_enrollment_commands VALUES(?,?,?,?,?,'hash',?)",
               (installation, 'command-'+suffix, account, 'principal', b'{}', b'{}'))
        insert('text_analysis_preview_requests', "INSERT INTO text_analysis_preview_requests VALUES(?,?,'hash')",
               (job+'-external', b'{}'))
        insert('text_analysis_preview_capsules', "INSERT INTO text_analysis_preview_capsules VALUES(?,?,'hash')",
               (job, b'{}'))
        db.execute("INSERT INTO text_analysis_client_intents VALUES(?,?,?,?,'enrollment_command',?,?,'hash','now')",
                   (installation, 'organization', account, 'principal', 'intent-'+suffix, b'{}'))
        verify()
    if not db.execute('SELECT 1 FROM authoritative_pair').fetchone():
        db.execute('INSERT INTO authoritative_pair VALUES(1,?,?,?,?,1)', ('a'*32, 'b'*32, installation, 'c'*32))
        verify()
    rows['authoritative_pair'] = [dict(db.execute('SELECT * FROM authoritative_pair').fetchone())]
    rows['text_analysis_client_intents'] = [dict(row) for row in db.execute('SELECT * FROM text_analysis_client_intents')]
    db.execute("INSERT INTO knowledge_jobs(job_id,installation_id,request_id,contribution_id,creator_account_id,"
               "spec,spec_sha256,profile,state,created_at) VALUES('capacity-job-3',?,'capacity-job-3',"
               "'capacity-contribution-3',?,X'00','spec',X'00','pending',0)", (installation,ACCOUNT))
    verify()
    db.execute("INSERT INTO knowledge_attempts VALUES('capacity-job-3',1,'attempt',0)")
    verify()
    return rows


def change(db, table, key, rows, operation):
    first, last = rows[0], rows[-1]
    # Each nullable intent key has two rows that actually participate in its index.
    if table == 'text_analysis_intents':
        eligible = [row for row in rows if all(row[column] is not None for column in key)]
        first, last = eligible[0], eligible[-1]
    if operation == 'insert':
        others = {'knowledge_jobs': {'job_id': 'incoming', 'request_id': 'incoming', 'contribution_id': 'incoming'},
                  'knowledge_sources': {'ordinal': 12, 'source_ref': 'incoming'},
                  'text_analysis_enrollments': {'enrollment_id': 'incoming', 'external_key': 'incoming',
                                               'creator_account_id': 'incoming'},
                  'text_analysis_intents': {'job_id': 'incoming', 'contribution_id': 'incoming',
                                            'external_key': 'incoming' if first['external_key'] is not None else None,
                                            'slot_sha256': 'incoming' if first['slot_sha256'] is not None else None}
                  if table == 'text_analysis_intents' else {},
                  'text_analysis_preview_outputs': {'job_id': 'capacity-job-3', 'contribution_id': 'incoming'},
                  'text_analysis_account_current': {'creator_account_id': 'incoming', 'enrollment_id': None}}
        values = {**first, **others.get(table, {}), **{column: first[column] for column in key}}
        if table == 'knowledge_jobs' and 'job_id' in key:
            values['request_id'] = values['job_id']
        if table == 'knowledge_jobs' and 'request_id' in key:
            values['job_id'] = values['request_id']
        db.execute(f'INSERT OR REPLACE INTO {table}({",".join(values)}) VALUES({",".join("?" for _ in values)})',
                   tuple(values.values()))
    else:
        primary = KEYS[table][0].split()
        assignments = ','.join(f'{column}=?' for column in key)
        predicate = ' AND '.join(f'{column}=?' for column in primary)
        db.execute(f'UPDATE OR REPLACE {table} SET {assignments} WHERE {predicate}',
                   tuple(first[column] for column in key) + tuple(last[column] for column in primary))


@pytest.mark.parametrize('recursive', (0, 1))
def test_unique_keys_cannot_silently_displace_a_counted_row(data, recursive):
    _, repo, *_ = data
    with repo.database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        rows = seed_canonical_conflicts(db, lambda: equal(db))
        before = equal(db)
        for table, keys in KEYS.items():
            first = rows[table][0]
            with pytest.raises(sqlite3.IntegrityError, match='capacity_contributor_conflict'):
                db.execute(f'INSERT OR REPLACE INTO {table} VALUES({",".join("?" for _ in first)})',
                           tuple(first.values()))
            for columns in keys:
                for operation in ('insert', 'update'):
                    if operation == 'update' and table == 'authoritative_pair':
                        with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
                            db.execute('UPDATE OR REPLACE authoritative_pair SET singleton=2 WHERE singleton=1')
                    else:
                        with pytest.raises(sqlite3.IntegrityError, match=r'capacity_contributor_conflict|_immutable$'):
                            change(db, table, columns.split(), rows[table], operation)
                    assert equal(db) == before, (table, columns, operation)


def test_two_writers_compete_for_the_last_job(data):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4

    _, repo, spec, members, profile, _, policy = data
    with repo.database.transaction() as db:
        seed_jobs(db, 4095)
    ready = Barrier(2, timeout=30)

    def start():
        key = str(uuid4())
        request = spec.model_copy(update={'job_id': key, 'request_id': key, 'contribution_id': str(uuid4())})
        ready.wait()
        try:
            repo.create_job(request, members, profile_bytes=profile.model_dump_json().encode(), policy=policy)
            return True
        except ValueError as error:
            assert str(error) == 'knowledge_storage_full'
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(start) for _ in range(2)]
        assert sorted(future.result(timeout=30) for future in results) == [False, True]
    with repo.database.read() as db:
        assert equal(db)[0] == 4096


@pytest.mark.parametrize('remaining', [0, -1])
def test_exact_storage_limit_and_one_unit_short(data, remaining, monkeypatch):
    from app.nlp.profiles import canonical_bytes
    _, repo, spec, members, profile, _, _ = data
    with repo.database.read() as db:
        baseline = equal(db)
    limit = baseline[1] + sum(len(canonical_bytes(item)) for item in (spec, profile, *members))
    monkeypatch.setattr(repo, 'max_storage_bytes', limit + remaining)
    if remaining:
        with pytest.raises(ValueError, match='knowledge_storage_full'):
            create(data)
    else:
        create(data)
    with repo.database.read() as db:
        assert equal(db) == (baseline if remaining else (1, limit))


def test_wrong_catalog_corrupt_value_and_missing_counter_refuse(data):
    _, repo, *_ = data
    with repo.database.transaction() as db:
        db.execute('SAVEPOINT fault')
        db.execute('PRAGMA user_version=9999')
        with pytest.raises(ValueError, match='knowledge_capacity_catalog'):
            repo._capacity(db)
        db.execute('ROLLBACK TO fault')
        db.execute('PRAGMA ignore_check_constraints=ON')
        try:
            for value in (-1, 0.5):
                db.execute("UPDATE canonical_capacity SET value=? WHERE name='storage_units'", (value,))
                with pytest.raises(ValueError, match='knowledge_capacity_invalid'):
                    repo._capacity(db)
        finally:
            db.execute('PRAGMA ignore_check_constraints=OFF')
        db.execute('ROLLBACK TO fault')
        rule = db.execute("SELECT sql FROM sqlite_master WHERE name='canonical_capacity_no_delete'").fetchone()[0]
        db.execute('DROP TRIGGER canonical_capacity_no_delete')
        db.execute("DELETE FROM canonical_capacity WHERE name='job_rows'")
        db.execute(rule)
        with pytest.raises(ValueError, match='knowledge_capacity_invalid'):
            repo._capacity(db)
        db.execute('ROLLBACK TO fault')
        equal(db)


def test_wrong_initial_total_rolls_back_the_migration(tmp_path, monkeypatch):
    from app.persistence.migrations import MigrationError

    database = store_at_version_22(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(ContributionRepository, '_scan_capacity', staticmethod(lambda db: (0, 1)))
        with pytest.raises(MigrationError, match='canonical capacity verification failed'):
            MigrationRunner(database).run()
    with database.read() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 22
        assert db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 22
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'canonical_capacity*'").fetchone()
    assert MigrationRunner(database).run()[0] == 23
