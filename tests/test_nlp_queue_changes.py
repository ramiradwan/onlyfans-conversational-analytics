"""Exercise the licensed queue's canonical input and analytics receipts."""

from datetime import timedelta

import pytest

from app.analytics.opaque_refs import account_ref
from tests.continuous_analytics_fixture import ACCOUNT, advance
from tests.test_report_maintenance import _insert_message, authority_basis, drain, env, maintained


pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


def scopes(x, consumer):
    with x.repository.database.read() as db:
        return [tuple(row) for row in db.execute(
            'SELECT scope_kind,scope_key,last_change_revision FROM analytics_dirty_scopes '
            'WHERE creator_account_id=? AND consumer=? ORDER BY last_change_revision', (ACCOUNT, consumer))]


def arrive(x, key, *, age=0):
    with x.repository.database.transaction() as db:
        _insert_message(db, x.now, 0, 'chat-b', key, 'fan-2', 'ping', age, 'inbound', False)
        advance(db)


def queued(x):
    with x.f.stores.projections.database.read() as db:
        return dict(db.execute('SELECT message_id,source_version FROM nlp_sources WHERE account_ref=?',
                               (account_ref(ACCOUNT),)))


def test_report_scan_requires_a_matching_queue_receipt_even_with_a_completed_scan(env):
    x = env()
    drain(x)
    maintained(x, x.cut)
    ref = account_ref(ACCOUNT)
    store = x.f.stores.projections.database
    with store.transaction() as db:
        state = db.execute('SELECT scan_complete,source_revision FROM nlp_report_state WHERE account_ref=?',
                           (ref,)).fetchone()
        assert state['scan_complete'] == 1
        db.execute('DELETE FROM nlp_queue_positions WHERE account_ref=?', (ref,))
        db.execute('UPDATE nlp_accounts SET scan_complete=1 WHERE account_ref=?', (ref,))
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','a1',2,1)", (ACCOUNT,))
    assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    with store.read() as db:
        assert db.execute('SELECT scan_complete FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()[0] == 0
    count = len(x.adapter.requests)
    assert x.runner.reconcile(ACCOUNT)
    assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    with store.read() as db:
        assert tuple(db.execute('SELECT scan_complete,queue_completion_revision FROM nlp_report_state '
                                'WHERE account_ref=?', (ref,)).fetchone()) == (1, None)
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'
    assert len(x.adapter.requests) == count


def test_consumers_acknowledge_independently_and_find_a_lost_notice(env):
    x = env()
    drain(x)
    maintained(x, x.cut)
    assert scopes(x, 'queue') == scopes(x, 'findings') == []
    arrive(x, 'first-arrival')
    pending = scopes(x, 'queue')
    assert [(kind,key) for kind,key,_ in pending] == [('message','first-arrival')]
    maintained(x, x.cut)
    assert scopes(x, 'findings') == []
    assert scopes(x, 'queue') == pending
    drain(x)
    assert 'first-arrival' in queued(x)
    assert scopes(x, 'queue') == []
    assert scopes(x, 'findings')
    maintained(x, x.cut)
    assert not scopes(x, 'findings')


@pytest.mark.parametrize('first', ('queue','findings'))
def test_acknowledgement_preserves_the_other_consumers_identical_revision(env, first):
    x = env()
    drain(x)
    maintained(x,x.cut)
    arrive(x,'same-revision')
    report, queue = scopes(x,'findings'), scopes(x,'queue')
    assert len(queue) == 1 and report == queue
    analyzed = len(x.adapter.requests)
    if first == 'queue':
        assert x.runner.reconcile(ACCOUNT)
        other = 'findings'
    else:
        assert x.maintenance.run(ACCOUNT).outcome == 'applied'
        other = 'queue'
    assert not scopes(x,first)
    assert scopes(x,other) == queue
    assert len(x.adapter.requests) == analyzed


def test_first_population_keeps_an_edit_behind_the_cursor(env):
    x = env()
    x.runner.reconcile(ACCOUNT, maximum=1)
    first, version = next(iter(queued(x).items()))
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_messages SET content_hash='updated',text='ping' WHERE creator_account_id=? AND message_id=?",
                   (ACCOUNT, first))
        advance(db)
    assert any((kind,key)==('message',first) for kind,key,_ in scopes(x,'queue'))
    x.runner.reconcile(ACCOUNT)
    assert queued(x)[first] != version
    assert scopes(x, 'queue') == []


def test_stalled_queue_retracts_deleted_and_expired_locators(env):
    x = env(messages=())
    arrive(x, 'soon-expired', age=89)
    arrive(x, 'deleted')
    x.runner.reconcile(ACCOUNT)
    assert set(queued(x)) == {'soon-expired','deleted'}
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_messages SET is_deleted=1 WHERE creator_account_id=? AND message_id='deleted'", (ACCOUNT,))
        advance(db)
    x.f.clock.now += timedelta(days=1, seconds=1)
    assert 'soon-expired' not in {key for _,key,_ in scopes(x,'queue')}
    x.runner.reconcile(ACCOUNT)
    assert not queued(x)
    assert x.runner.findings.claim(ACCOUNT) is None


@pytest.mark.parametrize('recursive',[0,1])
def test_queue_collapse_keeps_flags_and_work_after_the_marker(env, recursive):
    x = env(messages=())
    x.runner.reconcile(ACCOUNT)
    with x.repository.database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        db.execute('UPDATE analytics_change_limits SET max_dirty=2')
        for key, flags, safety in [('first',1,0),('second',4,0),('third',1,1)]:
            db.execute("INSERT INTO analytics_change_source_requests VALUES(?,'message',?,?,?)",
                       (ACCOUNT,key,flags,safety))
        rows = [tuple(row) for row in db.execute(
            "SELECT scope_kind,scope_key,change_flags FROM analytics_dirty_scopes WHERE consumer='queue'")]
        assert rows == [('account','*',29)]
        db.execute("INSERT INTO analytics_change_source_requests VALUES(?,'message','later',1,0)",(ACCOUNT,))
    assert [(kind,key) for kind,key,_ in scopes(x,'queue')] == [('account','*'),('message','later')]


@pytest.mark.parametrize('point',['capture','apply'])
def test_source_write_survives_queue_capture_or_apply(env, monkeypatch, point):
    from app.analytics.errors import ProjectionUnavailable
    from app.analytics.nlp_queue_changes import QueueChanges

    x = env()
    drain(x)
    arrive(x, 'raced')
    earlier = scopes(x, 'queue')
    original = getattr(QueueChanges, '_'+point)

    def raced(*args, **kwargs):
        answer = original(*args, **kwargs)
        with x.repository.database.transaction() as db:
            db.execute("UPDATE account_messages SET content_hash='later',text='wave' "
                       "WHERE creator_account_id=? AND message_id='raced'", (ACCOUNT,))
            advance(db)
        return answer

    with monkeypatch.context() as patch:
        patch.setattr(QueueChanges, '_'+point, raced)
        with pytest.raises(ProjectionUnavailable):
            x.runner.reconcile(ACCOUNT)
    pending = scopes(x, 'queue')
    assert len(pending) == 1 and pending[0][:2] == earlier[0][:2] and pending[0][2] > earlier[0][2]
    if point == 'capture':
        assert 'raced' not in queued(x)
    before = len(x.adapter.requests)
    drain(x)
    assert not scopes(x,'queue')
    assert 'raced' in queued(x) and len(x.adapter.requests) == before+1


@pytest.mark.parametrize('point',['inside_apply','before_ack'])
def test_interrupted_queue_work_replays_without_a_second_model_call(env, monkeypatch, point):
    from app.analytics.nlp_queue_changes import QueueChanges
    from app.analytics.nlp_findings_store import FindingsStore

    x = env()
    drain(x)
    arrive(x, 'interrupted')
    before = len(x.adapter.requests)
    apply = FindingsStore.apply_queue_page

    def fail_apply(*args, **kwargs):
        apply(*args, **kwargs)
        raise RuntimeError('fixture_interruption')

    def fail_ack(*args):
        raise RuntimeError('fixture_interruption')

    with monkeypatch.context() as patch:
        if point == 'inside_apply':
            patch.setattr(FindingsStore,'apply_queue_page',fail_apply)
        else:
            patch.setattr(QueueChanges,'_acknowledge',fail_ack)
        with pytest.raises(RuntimeError, match='fixture_interruption'):
            x.runner.reconcile(ACCOUNT)
    assert ('interrupted' in queued(x)) == (point=='before_ack')
    assert scopes(x,'queue')
    x.runner._queue_changes = None
    drain(x)
    assert len(x.adapter.requests) == before+1 and not scopes(x,'queue')
    with x.f.stores.projections.database.transaction() as db:
        db.execute("UPDATE nlp_jobs SET state='pending',mention_outcome=NULL WHERE account_ref=? AND "
                   "source_ref=(SELECT source_ref FROM nlp_sources WHERE message_id='interrupted')", (account_ref(ACCOUNT),))
    drain(x)
    assert len(x.adapter.requests) == before+1


def test_new_pair_rebuilds_before_claiming_and_reuses_committed_results(env):
    x = env()
    drain(x)
    before = len(x.adapter.requests)
    original = queued(x)
    with x.repository.database.transaction() as db:
        store = db.execute('SELECT store_id FROM knowledge_store_identity WHERE singleton=1').fetchone()[0]
        if not db.execute("UPDATE authoritative_pair SET incarnation=? WHERE singleton=1", ('d'*32,)).rowcount:
            db.execute("INSERT INTO authoritative_pair VALUES(1,?,?,?,?,1)", ('c'*32,store,x.installation,'d'*32))
    assert not x.runner.reconcile(ACCOUNT, maximum=1)
    assert x.runner.findings.claim(ACCOUNT) is None
    drain(x)
    assert queued(x) == original
    assert len(x.adapter.requests) == before


def test_conversation_retraction_preserves_other_conversations(env):
    x = env()
    drain(x)
    with x.f.stores.projections.database.read() as db:
        expected = dict(db.execute("SELECT message_id,source_version FROM nlp_sources WHERE account_ref=? "
                                   "AND conversation_id<>'chat-b'",(account_ref(ACCOUNT),)))
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_chats SET is_deleted=1 WHERE creator_account_id=? AND chat_id='chat-b'",(ACCOUNT,))
        advance(db)
    assert scopes(x,'queue')[0][:2] == ('conversation','chat-b')
    assert x.runner.reconcile(ACCOUNT)
    assert queued(x) == expected


def test_selected_version_reconciles_without_repeating_a_valid_result(env):
    x = env()
    drain(x)
    before = len(x.adapter.requests)
    original = queued(x)
    with x.repository.database.transaction() as db:
        db.execute('UPDATE findings_selections SET selection_version=selection_version+1 WHERE creator_account_id=?',(ACCOUNT,))
    assert scopes(x,'queue')[0][:2] == ('account','*')
    assert not x.runner.reconcile(ACCOUNT, maximum=1)
    drain(x)
    assert not scopes(x,'queue')
    assert queued(x) == original and len(x.adapter.requests) == before


@pytest.mark.parametrize('recursive',[0,1])
@pytest.mark.parametrize('trigger',['record','scope_added','scope_removed','collapse'])
def test_each_queue_tracking_trigger_covers_its_write(env, recursive, trigger):
    from app.persistence import sqlite_api

    x = env(messages=())
    x.runner.reconcile(ACCOUNT)
    captures = []
    with x.repository.database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        for control in (False,True):
            db.execute('SAVEPOINT trigger_probe')
            try:
                if control:
                    db.execute(f'DROP TRIGGER analytics_change_queue_{trigger}')
                if trigger == 'collapse':
                    db.execute('UPDATE analytics_change_limits SET max_dirty=1')
                try:
                    for key in ('one','two') if trigger == 'collapse' else ('one',):
                        db.execute("INSERT INTO analytics_change_source_requests VALUES(?,'message',?,1,0)",(ACCOUNT,key))
                except sqlite_api.OperationalError:
                    assert control and trigger == 'record'
                    captures.append(None)
                    continue
                if trigger == 'scope_removed':
                    db.execute("DELETE FROM analytics_dirty_scopes WHERE creator_account_id=? AND consumer='queue'", (ACCOUNT,))
                head = db.execute('SELECT queue_revision,queue_dirty_count FROM analytics_change_heads WHERE creator_account_id=?',
                                  (ACCOUNT,)).fetchone()
                scopes_ = tuple(row[0] for row in db.execute(
                    "SELECT scope_kind FROM analytics_dirty_scopes WHERE consumer='queue' ORDER BY scope_key"))
                captures.append((head[1],scopes_))
            finally:
                db.execute('ROLLBACK TO trigger_probe')
                db.execute('RELEASE trigger_probe')
    expected = {'record':(1,('message',)), 'scope_added':(1,('message',)),
                'scope_removed':(0,()), 'collapse':(1,('account',))}[trigger]
    assert captures[0] == expected
    assert captures[1] != expected
