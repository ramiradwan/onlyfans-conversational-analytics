"""Exercise inactive account cleanup on the licensed runtime's existing owner."""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.analytics import nlp_queue_changes, nlp_report_maintenance
from app.analytics.nlp_erasure import FindingsErasure
from app.analytics.nlp_processing import FindingsRunner
from app.analytics.nlp_queue_changes import QueueChanges
from app.analytics.nlp_report_maintenance import MaintenanceResult, ReportMaintenance
from app.analytics.opaque_refs import account_ref
from app.persistence.findings_selection import remove_in
from tests.continuous_analytics_fixture import ACCOUNT, advance, insert_message
from tests.test_knowledge_capacity import equal as canonical_equal
from tests.test_findings_capacity import equal as analytics_equal
from tests.test_report_maintenance import _barrier, _message_update, _tombstone, authority_basis, env
from tests.test_nlp_dispatch_fencing import Matrix
from tests.text_analysis_execution_fixture import command


pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
REF = account_ref(ACCOUNT)
QUEUE = ('nlp_sources', 'nlp_jobs', 'nlp_queue_positions')
PAYLOAD = QUEUE + ('nlp_report_sources', 'nlp_report_findings')


def mode(m, action):
    service = m.owned.findings._execution_service
    policy = m.x.http_policy()
    return service.command(policy, command(m.x,action,current=service.read_current(policy))).current


def maintenance(m):
    return ReportMaintenance(m.x.repository.database,m.owned.pipeline.projections,
                             clock=lambda:m.x.f.clock.now.timestamp())


def manual_reports(m):
    """Drive the report between the two commits in tests with a stopped scheduler."""
    m.owned.scheduler.attach_report_maintenance(None)
    current = QueueChanges.acknowledge_inactive
    acknowledge = getattr(current, 'original', current)

    def run(queue, account, revision, pair, store_id):
        result = maintenance(m).run(account)
        if result.outcome not in ('applied', 'idle') or result.more:
            return False
        return acknowledge(queue, account, revision, pair, store_id)
    run.original = acknowledge
    m.monkeypatch.setattr(QueueChanges, 'acknowledge_inactive', run)


def inventory(m):
    with m.owned.pipeline.projections.lifecycle_store() as store, store.database.read_snapshot() as db:
        analytics_equal(db)
        return {name: db.execute(f'SELECT count(*) FROM {name} WHERE account_ref=?', (REF,)).fetchone()[0]
                for name in PAYLOAD}


def assert_acknowledged(m):
    with m.x.repository.database.read_snapshot() as db:
        canonical_equal(db)
        assert not db.execute('SELECT 1 FROM analytics_dirty_scopes WHERE creator_account_id=?', (ACCOUNT,)).fetchone()


def calls(m):
    return sum(owner.operations.count('analyze') for owner in m.launcher.owners)


def assert_coordinates_forgotten(store, coordinates):
    with store.database.read_snapshot() as db:
        names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        needles = {value.encode() for value in coordinates}
        hits = []
        for name in names:
            columns = {row[1] for row in db.execute(f'PRAGMA table_info("{name}")')}
            for key, account in (('account_ref',REF), ('creator_account_id',ACCOUNT)):
                if key not in columns:
                    continue
                for row in db.execute(f'SELECT * FROM "{name}" WHERE "{key}"=?',(account,)):
                    for column in row.keys():
                        value = row[column]
                        data = value if isinstance(value,bytes) else str(value).encode()
                        if any(needle in data for needle in needles):
                            hits.append((name,column))
        assert hits == []


@pytest.mark.asyncio
async def test_retired_account_retracts_both_populations_without_processing(tmp_path, monkeypatch, record_property):
    m = Matrix(tmp_path, monkeypatch)
    try:
        with m.x.repository.database.transaction() as db:
            db.execute('DELETE FROM account_messages WHERE creator_account_id=?', (ACCOUNT,))
            for index in range(3):
                at = m.x.f.clock.now - timedelta(days=90) + timedelta(seconds=30) if index==2 else m.x.f.clock.now-timedelta(days=1)
                insert_message(db,'chat-0',f'retained-{index}',at)
            advance(db)
        m.enable()
        await m.start()
        manual_reports(m)
        await m.turn()
        await m.turn()
        assert maintenance(m).run(ACCOUNT).outcome == 'applied'
        before = inventory(m)
        assert before['nlp_sources'] == before['nlp_jobs'] == before['nlp_report_sources'] == 3
        analyzed = calls(m)
        mode(m,'retire')
        # Retiring execution alone keeps the saved selection. Remove it explicitly as well.
        with m.x.repository.database.transaction() as db:
            remove_in(db, ACCOUNT)
        record_property('before_removal', inventory(m))
        with monkeypatch.context() as guard:
            def unavailable(*args, **kwargs):
                pytest.fail('retired cleanup opened licensed or source work')

            guard.setattr(m.owned.findings._execution_service,'bind_current',unavailable)
            guard.setattr(nlp_queue_changes,'read_transaction_evidence',unavailable)
            guard.setattr(nlp_report_maintenance,'read_report_evidence',unavailable)
            await m.turn()
        after = inventory(m)
        record_property('after_removal', after)
        assert not any(after.values())
        assert_acknowledged(m)
        with m.x.repository.database.transaction() as db:
            db.execute("UPDATE account_messages SET is_deleted=1 WHERE message_id='retained-0'")
            db.execute("DELETE FROM account_messages WHERE message_id='retained-1'")
            advance(db)
        await m.turn()
        assert not any(inventory(m).values())
        assert_acknowledged(m)
        with m.owned.pipeline.projections.lifecycle_store() as store:
            erasure = FindingsErasure(m.x.source,store,clock=lambda:m.x.f.clock.now)
            for _ in range(100):
                if erasure.step(ACCOUNT,1,account_wide=0) is not None:
                    break
            else:
                pytest.fail('erasure did not settle')
            assert_coordinates_forgotten(store, {'chat-0', *(f'retained-{i}' for i in range(3))})
        m.x.f.clock.now += timedelta(seconds=31)
        await m.turn()
        assert not any(inventory(m).values())
        assert_acknowledged(m)
        mode(m,'enable')
        await m.turn()
        assert calls(m) == analyzed
        assert inventory(m)['nlp_sources'] == inventory(m)['nlp_jobs'] == 0
    finally:
        await m.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('event', ('claim','sweep','restart','paused','new_enrollment','replace'))
async def test_removal_follows_enrollment_state_on_the_owned_turn(tmp_path, monkeypatch, event):
    m = Matrix(tmp_path, monkeypatch)
    try:
        m.enable()
        await m.start()
        manual_reports(m)
        if event in ('claim','sweep'):
            reconcile = QueueChanges.reconcile
            with monkeypatch.context() as stalled:
                if event == 'sweep':
                    stalled.setattr(QueueChanges,'reconcile',lambda self, account, enrollment, budget, maximum, **kwargs:
                                    reconcile(self,account,enrollment,budget,1, **kwargs))
                stalled.setattr(FindingsRunner,'process_batch',lambda *args,**kwargs: False)
                await m.turn()
            runner = m.runner()
            if event == 'sweep':
                assert runner.findings.state(ACCOUNT)['scan_complete'] == 0
            else:
                claim = runner.findings.claim(ACCOUNT)
                assert claim is not None
        else:
            await m.turn()
        old = inventory(m)
        assert old['nlp_sources'] > 0
        mode(m, 'pause' if event=='paused' else 'replace' if event=='replace' else 'retire')
        if event == 'claim':
            with runner.findings.database.read() as db:
                assert not runner.findings._valid_claim(db,claim)
        if event == 'restart':
            await m.stop_runtime()
            await m.start()
            manual_reports(m)
        if event == 'new_enrollment':
            mode(m,'enable')
        await m.turn()
        actual = inventory(m)
        if event in ('paused','new_enrollment','replace'):
            assert actual['nlp_sources'] == old['nlp_sources']
            assert actual['nlp_queue_positions'] == 1
        else:
            assert not any(actual[table] for table in QUEUE)
            if event == 'restart':
                # The exact saved sources remain selected across retirement and restart.
                assert actual['nlp_report_sources'] == old['nlp_sources']
            assert_acknowledged(m)
    finally:
        await m.close()


@pytest.mark.asyncio
async def test_account_without_selection_does_not_run_a_worker(tmp_path, monkeypatch):
    m = Matrix(tmp_path, monkeypatch)
    try:
        assert m.x.dependencies.close()
        await m.start()
        manual_reports(m)
        await m.turn()
        assert maintenance(m).run(ACCOUNT).outcome in ('applied','idle')
        with m.owned.pipeline.projections.lifecycle_store() as store, store.database.read() as db:
            assert db.execute('SELECT availability FROM nlp_report_state WHERE account_ref=?', (REF,)).fetchone()[0] == 'unavailable'
        await m.turn()
        assert_acknowledged(m)
        assert not any(inventory(m).values()) and calls(m) == 0
    finally:
        await m.close()


def head(db, account=ACCOUNT):
    return db.execute('SELECT * FROM analytics_change_heads WHERE creator_account_id=?', (account,)).fetchone()


def marked(owner, account=ACCOUNT):
    with owner.read_snapshot() as db:
        return head(db, account)['queue_retirement_pending']


@pytest.mark.parametrize('recursive', (0, 1))
@pytest.mark.parametrize('queue,report', ((None,None), ('queue',None), (None,'report'), ('queue','report')))
def test_retired_mark_survives_each_write(env, monkeypatch, recursive, queue, report):
    x = env()
    owner = x.repository.database
    connect = owner.connect

    def configured_connection():
        db = connect()
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        assert db.execute('PRAGMA recursive_triggers').fetchone()[0] == recursive
        return db

    monkeypatch.setattr(owner,'connect',configured_connection)
    with owner.transaction() as db:
        db.execute("UPDATE text_analysis_enrollments SET state='retired' WHERE creator_account_id=?", (ACCOUNT,))
        assert head(db)['queue_retirement_pending'] == 1

    def collapse(db):
        db.execute('UPDATE analytics_change_limits SET max_dirty=2')
        for key in ('one','two','three'):
            db.execute("INSERT INTO analytics_change_source_requests VALUES(?,'message',?,1,0)", (ACCOUNT,key))
        assert db.execute("SELECT change_flags&16 FROM analytics_dirty_scopes WHERE creator_account_id=? "
                          "AND consumer='queue' AND scope_kind='account'", (ACCOUNT,)).fetchone()[0]

    writes = {
        'arrival': lambda db: insert_message(db,'chat-b','arrival',x.now),
        'edit': _message_update('content_hash','updated','b1'),
        'soft_delete': _message_update('is_deleted',1,'b1'),
        'physical_delete': lambda db: db.execute('DELETE FROM account_messages WHERE creator_account_id=? AND message_id=?',(ACCOUNT,'b1')),
        'tombstone': _tombstone('message','b1'),
        'barrier': _barrier('message','b1',x.now.isoformat()),
        'selection': lambda db: db.execute('UPDATE findings_selections SET selection_version=selection_version+1 WHERE creator_account_id=?',(ACCOUNT,)),
        'collapse': collapse,
    }
    mismatches = []
    for name, write in writes.items():
        with owner.transaction() as db:
            db.execute('PRAGMA recursive_triggers='+str(recursive))
            db.execute('UPDATE analytics_change_heads SET queue_store_id=?,findings_store_id=?,queue_retirement_pending=1 '
                       'WHERE creator_account_id=?',(queue,report,ACCOUNT))
            write(db)
        if not marked(owner):
            mismatches.append(name)
    for consumer in ('findings','queue'):
        with owner.transaction() as db:
            db.execute('UPDATE analytics_change_heads SET queue_store_id=?,findings_store_id=?,queue_retirement_pending=1 '
                       'WHERE creator_account_id=?',(queue,report,ACCOUNT))
            row = dict(head(db))
            assert row['queue_dirty_count'] > 0
            pair = ReportMaintenance._pair(db)
            receipts = list(map(tuple,db.execute('SELECT scope_kind,scope_key,last_change_revision FROM analytics_dirty_scopes '
                                                 'WHERE creator_account_id=? AND consumer=?',(ACCOUNT,consumer))))
        if consumer == 'queue':
            page = SimpleNamespace(pair=pair,receipts=receipts,completed=True,revision=row['queue_revision'])
            QueueChanges(x.f.source,x.runner.findings,None)._acknowledge(ACCOUNT,'queue',page)
        else:
            capture = SimpleNamespace(heads=row,pair=pair,selection=(0,'none'),reconstruct=True,complete=True)
            x.maintenance._acknowledge(ACCOUNT,capture,'report')
        if not marked(owner):
            mismatches.append(consumer)
    assert mismatches == []


async def partial_retirement(m, monkeypatch):
    m.enable()
    with monkeypatch.context() as stalled:
        stalled.setattr(ReportMaintenance,'run',lambda *args: MaintenanceResult('idle'))
        await m.start()
        manual_reports(m)
        reconcile = QueueChanges.reconcile
        stalled.setattr(QueueChanges,'reconcile',lambda self,account,enrollment,budget,maximum,**kwargs:
                        reconcile(self,account,enrollment,budget,1,**kwargs))
        stalled.setattr(FindingsRunner,'process_batch',lambda *args,**kwargs: False)
        await m.turn()
    mstore = m.x.repository.database
    with mstore.read_snapshot() as db:
        assert head(db)['queue_store_id'] is None and head(db)['findings_store_id'] is None
    assert inventory(m)['nlp_sources'] == inventory(m)['nlp_queue_positions'] == 1
    mode(m,'retire')
    assert marked(mstore)


@pytest.mark.asyncio
@pytest.mark.parametrize('recursive',(0,1))
async def test_retirement_during_first_page_survives_arrival(tmp_path, monkeypatch, recursive):
    m = Matrix(tmp_path,monkeypatch)
    try:
        await partial_retirement(m,monkeypatch)
        with m.x.repository.database.transaction() as db:
            db.execute('PRAGMA recursive_triggers='+str(recursive))
            insert_message(db,'chat-0','arrival',m.x.f.clock.now)
        assert marked(m.x.repository.database)
        await m.turn()
        current = inventory(m)
        assert not any(current[name] for name in QUEUE)
        # Retirement keeps the selection. All three messages are still unassessed.
        assert current['nlp_report_sources'] == 3 and not current['nlp_report_findings']
        with m.owned.pipeline.projections.lifecycle_store() as store, store.database.read() as db:
            assert db.execute("SELECT count(*) FROM nlp_report_sources WHERE status='pending' "
                              "AND record_sha256 IS NULL AND account_ref=?", (REF,)).fetchone()[0] == 3
        assert calls(m) == 0
        assert not marked(m.x.repository.database)
    finally:
        await m.close()


def seed_inactive(m, account):
    with m.x.repository.database.transaction() as db:
        db.execute('INSERT INTO analytics_change_heads(creator_account_id,queue_retirement_pending) VALUES(?,1)',(account,))
    with m.owned.pipeline.projections.lifecycle_store() as store, store.database.transaction() as db:
        ref = account_ref(account)
        db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,'{}',1,'paused')",(ref,))
        db.execute("INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,conversation_id,message_id,lane,queue_valid_until) "
                   "VALUES(?,'source','v','s','c','m','live',1)",(ref,))


@pytest.mark.asyncio
@pytest.mark.parametrize('blocked',('erasure','refused','more','new_revision','active_hint','paused_hint'))
async def test_blocked_retirement_allows_processing_and_other_removals(tmp_path, monkeypatch, blocked):
    m = Matrix(tmp_path,monkeypatch)
    try:
        m.enable()
        await m.start()
        manual_reports(m)
        with monkeypatch.context() as prepare:
            prepare.setattr(FindingsRunner,'process_batch',lambda *args,**kwargs: False)
            await m.turn()
        assert inventory(m)['nlp_jobs'] > 0
        first, second = '000-retiring',ACCOUNT+'-retired'
        seed_inactive(m,second)
        if blocked in ('active_hint','paused_hint'):
            first = ACCOUNT
            if blocked == 'paused_hint':
                assert m.owned.findings._bind()
                mode(m,'pause')
            with m.x.repository.database.transaction() as db:
                db.execute('UPDATE analytics_change_heads SET queue_retirement_pending=1 WHERE creator_account_id=?',(first,))
        else:
            seed_inactive(m,first)
        if blocked == 'erasure':
            with m.owned.pipeline.projections.lifecycle_store() as store, store.database.transaction() as db:
                db.execute("INSERT INTO nlp_erasure_state(account_ref,target_revision,account_wide,phase) VALUES(?,1,1,'erase')",
                           (account_ref(first),))
        run = ReportMaintenance.run

        def interleave(self, account):
            if account == first:
                if blocked == 'refused':
                    return MaintenanceResult('refused')
                if blocked == 'more':
                    return MaintenanceResult('applied',complete=False)
                if blocked == 'new_revision':
                    with m.x.repository.database.transaction() as db:
                        db.execute("INSERT INTO analytics_change_source_requests VALUES(?,'message','new',1,0)",(account,))
            return run(self,account)

        monkeypatch.setattr(ReportMaintenance,'run',interleave)
        await m.turn()
        if blocked != 'paused_hint':
            assert calls(m) > 0
        await m.turn()
        assert not marked(m.x.repository.database,second)
        with m.owned.pipeline.projections.lifecycle_store() as store, store.database.read_snapshot() as db:
            assert not db.execute('SELECT 1 FROM nlp_sources WHERE account_ref=?',(account_ref(second),)).fetchone()
        if blocked not in ('active_hint','paused_hint'):
            assert marked(m.x.repository.database,first)
    finally:
        await m.close()
