"""Bounded job admission, fair refill and historical lane migration."""

from contextlib import contextmanager
from pathlib import Path

import pytest

from app.persistence.migrations import load_migration_catalog
from app.analytics import nlp_findings_store
from app.analytics.nlp_findings_store import FindingsStore
from app.nlp.profiles import read_profile
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_processing_publication import FIXTURES, fixture  # noqa: F401


CURRENT_SCHEMA_VERSION = load_migration_catalog(
    Path(__file__).resolve().parents[1] / 'app/analytics/sql'
)[-1].version

pytestmark = pytest.mark.ci_tier('integration')


def selected(fixture):
    store = FindingsStore(fixture.stores.database)
    store.select(ACCOUNT, read_profile((FIXTURES / 'joint-profile.json').read_bytes()))
    return store


def _append_queue_sources(database, state, start, stop, lane):
    with database.transaction() as db:
        db.executemany(
            'INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,'
            'conversation_id,message_id,seen_epoch,lane,read_metadata) VALUES(?,?,?,?,?,?,?,?,?)',
            [(state['account_ref'], f'{index:064x}', 'version', 'speaker', 'chat',
              f'message-{index}', state['scan_epoch'], lane, '{}')
             for index in range(start, stop)],
        )


@pytest.mark.parametrize('lane', ['live', 'backfill'])
@pytest.mark.parametrize('vacancy', [False, True])
def test_queue_claim_and_refill_work_stays_bounded_as_one_lane_inventory_grows(fixture, monkeypatch, lane, vacancy):
    store = selected(fixture)
    database = fixture.stores.database
    state = store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, lane)
    first = store.claim(ACCOUNT)
    assert first is not None
    store.release(first)
    transaction = database.transaction
    work = []
    for ordinal, (start, stop) in enumerate(((1024, 1024), (1024, 8192))):
        _append_queue_sources(database, state, start, stop, lane)
        if vacancy:
            abandoned = store.claim(ACCOUNT)
            store.abandon(abandoned, 'unsupported_input')
        steps = [0]
        def progress():
            steps[0] += 100
            return int(steps[0] > 100_000)
        @contextmanager
        def measured_transaction(*, connections=None):
            assert connections is None
            with transaction() as db:
                db.set_progress_handler(progress, 100)
                try:
                    yield db
                finally:
                    db.set_progress_handler(None, 0)
        with monkeypatch.context() as patch:
            patch.setattr(database, 'transaction', measured_transaction)
            claim = store.claim(ACCOUNT)
        assert claim is not None and claim.source_ref == f'{ordinal + 1 if vacancy else 0:064x}'
        assert store.valid_claim(claim)
        work.append(steps[0])
        store.release(claim)
        with database.read() as db:
            assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state IN ('pending','running')").fetchone()[0] == 256
    assert work[1] <= work[0] + 5_000, work


@pytest.mark.parametrize('lane', ['live', 'backfill'])
def test_late_opposite_lane_enters_full_queue_and_preserves_claim_fairness(fixture, lane):
    store = selected(fixture)
    database = fixture.stores.database
    state = store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, lane)
    claim = store.claim(ACCOUNT)
    assert claim is not None
    store.release(claim)
    opposite = 'backfill' if lane == 'live' else 'live'
    _append_queue_sources(database, state, 1024, 1026, opposite)
    with database.transaction() as db:
        db.execute('UPDATE nlp_accounts SET live_claims=0 WHERE account_ref=?', (state['account_ref'],))
    lanes = []
    for _ in range(4):
        claimed = store.claim(ACCOUNT)
        assert claimed is not None
        with database.read() as db:
            row = db.execute('SELECT lane,source_version,selection_epoch,admission_epoch FROM nlp_jobs WHERE account_ref=? AND source_ref=?',
                             (state['account_ref'], claimed.source_ref)).fetchone()
        assert row['source_version'] == 'version'
        assert row['selection_epoch'] == state['selection_epoch']
        assert row['admission_epoch'] == state['admission_epoch']
        lanes.append(row['lane'])
        store.release(claimed)
    assert lanes == ['live', 'live', 'live', 'backfill']
    with database.read() as db:
        assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state IN ('pending','running')").fetchone()[0] == 256
        assert db.execute('SELECT lane FROM nlp_jobs WHERE account_ref=? AND source_ref=?',
                          (state['account_ref'], f'{1024:064x}')).fetchone()[0] == opposite


def test_backfill_refills_after_terminal_work_with_a_sustained_live_backlog(fixture):
    store = selected(fixture)
    database = fixture.stores.database
    state = store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'live')
    initial = store.claim(ACCOUNT)
    store.release(initial)
    _append_queue_sources(database, state, 1024, 1026, 'backfill')
    with database.transaction() as db:
        db.execute('UPDATE nlp_accounts SET live_claims=3 WHERE account_ref=?', (state['account_ref'],))
    first_backfill = store.claim(ACCOUNT)
    assert first_backfill.source_ref == f'{1024:064x}'
    store.abandon(first_backfill, 'unsupported_input')
    lanes = []
    for _ in range(4):
        claim = store.claim(ACCOUNT)
        assert claim is not None
        with database.read() as db:
            lane = db.execute('SELECT lane FROM nlp_jobs WHERE account_ref=? AND source_ref=?',
                              (state['account_ref'], claim.source_ref)).fetchone()[0]
            assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state IN ('pending','running')").fetchone()[0] == 256
        lanes.append(lane)
        store.abandon(claim, 'unsupported_input')
    assert lanes == ['live', 'live', 'live', 'backfill']
    assert claim.source_ref == f'{1025:064x}'
    after = store.state(ACCOUNT)
    for field in ('selection_epoch', 'admission_epoch', 'scan_epoch', 'scan_complete'):
        assert after[field] == state[field]


def test_source_lane_migration_preserves_populated_inventory_and_claims(fixture, tmp_path, monkeypatch):
    import hashlib
    import json
    import shutil
    from pathlib import Path
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.enrichment_proof_transition import GUARD_DIGESTS
    from app.analytics.validation_receipt import TRIGGER_DIGESTS, content_stamp

    profile = read_profile((FIXTURES / 'joint-profile.json').read_bytes())
    catalog = Path(__file__).parents[1] / 'app/analytics/sql'
    previous = tmp_path / 'previous-catalog'
    previous.mkdir()
    for source in catalog.glob('*.sql'):
        if int(source.name[:4]) <= 30:
            shutil.copy2(source, previous / source.name)
    path = tmp_path / 'upgrade.sqlite3'
    database = ProjectionsDatabase(path, migrations_dir=previous)
    store = FindingsStore(database)
    with database.transaction() as db:
        from app.analytics.opaque_refs import account_ref
        db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,?,1,'enabled')",
                   (account_ref(ACCOUNT), profile.model_dump_json()))
    state = store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 512, 'backfill')
    # Recreate an active v30 claim before the indexed queue existed.
    with database.transaction() as db:
        expires = store.clock() + 120
        claim = nlp_findings_store.Claim(state['account_ref'], '0' * 64, 'version', state['selection_epoch'],
            state['admission_epoch'], 'a' * 32, 'chat', 'message-0', expires)
        db.execute("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,"
                   "state,lane,owner,expires_at) VALUES (?,?,?,?,?,'running','backfill',?,?)",
                   (claim.account_ref, claim.source_ref, claim.source_version, claim.selection_epoch,
                    claim.admission_epoch, claim.owner, expires))
    assert store.valid_claim(claim)
    def content(database):
        with database.read() as db:
            values = {table: [tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY 1,2')]
                      for table in ('nlp_sources', 'nlp_jobs')}
            removed = {'inventory_digest', 'scan_cursor', 'scan_identity', 'acknowledged_revision',
                       'availability_revision', 'completion_revision'}
            values['nlp_accounts'] = [
                {('queue_epoch' if k == 'notification_revision' else k): row[k] for k in row.keys() if k not in removed}
                for row in db.execute('SELECT * FROM nlp_accounts ORDER BY account_ref')
            ]
            return values
    before = content(database)
    with database.read() as db:
        before_stamp = content_stamp(db)
        before_signatures = {row[0]: hashlib.sha256(row[1].encode()).hexdigest()
                             for row in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'")}
    assert before_stamp is not None
    upgraded = ProjectionsDatabase(path)
    jobs = {row[:2] for row in before['nlp_jobs']}
    assert content(upgraded) == {
        'nlp_accounts': before['nlp_accounts'],
        'nlp_sources': [(*row, int(row[:2] in jobs), None) for row in before['nlp_sources']],
        'nlp_jobs': [(*row, None, None) for row in before['nlp_jobs']],
    }
    with upgraded.read() as db:
        names = {row[1] for row in db.execute('PRAGMA table_info(nlp_accounts)')}
        assert names == set(before['nlp_accounts'][0])
        after_stamp = content_stamp(db)
        signatures = {row[0]: hashlib.sha256(row[1].encode()).hexdigest()
                      for row in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'")}
    assert after_stamp is not None and after_stamp[:2] == before_stamp[:2]
    assert after_stamp[2] != before_stamp[2] and after_stamp[3] == before_stamp[3]
    def signature_digest(values):
        return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    subject_tracking = {
        'nlp_report_fan_coverage_insert', 'nlp_report_fan_coverage_delete', 'nlp_report_finding_check_source',
        'nlp_report_finding_check_subject', 'nlp_subject_count_insert', 'nlp_subject_count_delete',
        'nlp_subject_identity_immutable', 'nlp_subject_no_displacing_insert', 'nlp_subject_total_update',
        'analytics_capacity_subject_insert', 'analytics_capacity_subject_delete',
        'nlp_subject_sender_identity_immutable', 'nlp_subject_sender_no_displacing_insert',
        'nlp_report_task_coverage_insert', 'nlp_report_task_coverage_delete',
    }
    capacity = {'analytics_capacity_' + name for name in ('no_delete', 'no_replace', 'no_rename', 'apply',
                'nlp_sources_key_immutable', 'nlp_accounts_no_displacing_update')}
    capacity |= {f'analytics_capacity_nlp_{table}_{event}' for table in
                 ('accounts', 'sources')
                 for event in ('insert', 'delete', 'no_displacing_insert')}
    capacity |= {f'analytics_capacity_nlp_report_{table}_{event}' for table in ('sources', 'findings')
                 for event in ('insert', 'delete', 'immutable', 'no_displacing_insert')}
    queue = {'nlp_sources_attach_existing_job', 'nlp_jobs_attach_source', 'nlp_jobs_detach_source',
             'nlp_jobs_move_source', 'nlp_jobs_no_displacing_insert', 'nlp_jobs_no_displacing_update'}
    fact_tables = {'analysis_blocks', 'generation_analysis_blocks', 'analysis_messages',
                   'analysis_concepts', 'analysis_mentions', 'analysis_lookup'}
    analysis_tracking = {f'{table}_{guard}' for table in fact_tables
                         for guard in ('insert_guard', 'immutable', 'delete_guard')}
    analysis_tracking |= {f'generation_content_{table}_{event}' for table in fact_tables
                          for event in ('insert', 'delete')}
    analysis_tracking |= {f'analysis_{kind}_reclaim' for kind in ('selection', 'block', 'message', 'concept', 'generation')}
    analysis_tracking |= {f'analysis_layout_{guard}' for guard in ('immutable', 'insert', 'graph_owned_nodes',
                          'graph_owned_edges', 'generation_graph_segments')}
    analysis_tracking |= {'analysis_generation_binding_immutable', 'analysis_selection_digest_seal'}
    analysis_tracking |= {f'analysis_layout_{table}' for table in (
        'conversation_graph_refs', 'conversation_enrichment_refs', 'conversation_page_sets',
        'conversation_fragments', 'enrichment_refs', 'enrichment_owned_records',
    )}
    assert signatures.keys() - before_signatures.keys() == (
        subject_tracking | capacity | queue | analysis_tracking)
    with upgraded.read() as db:
        upgraded.verify_capacity_in(db)
        assert upgraded.scan_capacity(db)['source_rows'] == 512
    removed = before_signatures.keys() - signatures.keys()
    assert len(removed) == 33 and all('nlp_' in name for name in removed)
    assert all(signatures[name] == before_signatures[name] for name in before_signatures.keys() - removed)
    assert signature_digest(before_signatures) == GUARD_DIGESTS[30]
    assert signature_digest(signatures) == GUARD_DIGESTS[CURRENT_SCHEMA_VERSION]
    assert signature_digest({name: value for name, value in before_signatures.items()
                             if name.startswith('generation_content_')}) == TRIGGER_DIGESTS[30]
    assert signature_digest({name: value for name, value in signatures.items()
                             if name.startswith('generation_content_')}) == TRIGGER_DIGESTS[CURRENT_SCHEMA_VERSION]
    restarted = FindingsStore(upgraded)
    assert restarted.valid_claim(claim)
    restarted.release(claim)
    assert restarted.claim(ACCOUNT).source_ref == claim.source_ref
    assert upgraded.migration_runner.run() == []
    with upgraded.read() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == CURRENT_SCHEMA_VERSION
