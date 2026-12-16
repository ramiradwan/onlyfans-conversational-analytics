"""Only the erasure owner issues a receipt for removed report payload."""

import pytest

from app.analytics.nlp_erasure import FindingsErasure
from app.analytics.opaque_refs import account_ref
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_knowledge_contributions import data
from tests.test_report_maintenance import _message_update, authority_basis, dirty, drain, env, maintained


pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]

TABLES = ('nlp_report_findings', 'nlp_report_sources', 'nlp_report_state')
REF = account_ref(ACCOUNT)


def counts(x):
    with x.f.stores.projections.database.read_snapshot() as db:
        return tuple(db.execute('SELECT count(*) FROM '+table+' WHERE account_ref=?', (REF,)).fetchone()[0]
                     for table in TABLES)


def owner(x):
    return FindingsErasure(x.f.source, x.f.stores.projections, clock=lambda: x.now)


def finish(x, *, whole):
    for _ in range(128):
        result = owner(x).step(ACCOUNT, 1, account_wide=int(whole))
        if result is not None:
            return result
    pytest.fail('erasure did not issue a receipt')


def test_report_only_payload_must_be_erased_before_a_receipt(env):
    x = env()
    drain(x)
    maintained(x, x.cut)
    assert all(counts(x))
    with x.f.stores.projections.database.transaction() as db:
        db.execute('DELETE FROM nlp_accounts WHERE account_ref=?', (REF,))
    assert owner(x).step(ACCOUNT, 1, account_wide=1) is None
    assert finish(x, whole=True)['account_revision'] == 1
    assert counts(x) == (0, 0, 0)
    with x.f.stores.projections.database.read_snapshot() as db:
        for table in ('nlp_subjects', 'nlp_subject_senders', 'nlp_report_findings'):
            assert db.execute(f'SELECT 1 FROM {table} WHERE account_ref=?', (REF,)).fetchone() is None
    assert owner(x).step(ACCOUNT, 1, account_wide=1)['account_revision'] == 1


@pytest.mark.parametrize('phase', ['active', 'finished'])
def test_report_apply_refuses_a_capture_across_erasure(env, monkeypatch, phase):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','b1',2,0)", (ACCOUNT,))
    pending = dirty(x)
    assert pending
    derive = x.maintenance._derive
    def interleave(*args):
        result = derive(*args)
        if phase == 'active':
            assert owner(x).step(ACCOUNT, 1, account_wide=0) is None
        else:
            finish(x, whole=False)
        return result
    monkeypatch.setattr(x.maintenance, '_derive', interleave)
    result = x.maintenance.run(ACCOUNT)
    assert result.outcome == 'refused'
    assert dirty(x) == pending


def test_scoped_erasure_removes_only_unmatched_report_bindings(env):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with x.repository.database.transaction() as db:
        _message_update('is_deleted', 1, 'b1')(db)
    with x.f.stores.projections.database.read_snapshot() as db:
        expected = [tuple(row) for row in db.execute(
            "SELECT * FROM nlp_report_sources WHERE account_ref=? AND message_id!='b1' ORDER BY message_id", (REF,))]
        literals = [tuple(row) for row in db.execute(
            "SELECT * FROM nlp_report_findings WHERE account_ref=? AND message_id!='b1' ORDER BY message_id,subject_id,span_start,span_end,category_id", (REF,))]
        assert literals
        assert db.execute("SELECT count(*) FROM nlp_report_findings WHERE account_ref=? AND message_id='b1'", (REF,)).fetchone()[0]
    assert finish(x, whole=False)
    with x.f.stores.projections.database.read_snapshot() as db:
        assert [tuple(row) for row in db.execute(
            'SELECT * FROM nlp_report_sources WHERE account_ref=? ORDER BY message_id', (REF,))] == expected
        assert db.execute("SELECT count(*) FROM nlp_report_findings WHERE account_ref=? AND message_id='b1'", (REF,)).fetchone()[0] == 0
        assert [tuple(row) for row in db.execute(
            'SELECT * FROM nlp_report_findings WHERE account_ref=? ORDER BY message_id,subject_id,span_start,span_end,category_id', (REF,))] == literals
        assert tuple(db.execute('SELECT phase,cursor FROM nlp_erasure_state WHERE account_ref=?',
                                (REF,)).fetchone()) == ('complete','[]')


def test_maintenance_observes_an_active_erasure_even_without_a_dirty_scope(env):
    x = env()
    drain(x)
    maintained(x, x.cut)
    assert not dirty(x)
    assert owner(x).step(ACCOUNT, 1, account_wide=0) is None
    outcome = x.maintenance.run(ACCOUNT)
    assert (outcome.outcome, outcome.reason) == ('refused', 'report_erasure_pending')


def test_apply_checks_the_exact_prior_publication(env, monkeypatch):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','b1',2,0)", (ACCOUNT,))
    pending = dirty(x)
    derive = x.maintenance._derive
    def interleave(*args):
        result = derive(*args)
        with x.f.stores.projections.database.transaction() as db:
            db.execute("UPDATE nlp_report_state SET publication_id='another-publication' WHERE account_ref=?", (REF,))
        return result
    monkeypatch.setattr(x.maintenance, '_derive', interleave)
    result = x.maintenance.run(ACCOUNT)
    assert (result.outcome, result.reason) == ('refused', 'report_state_changed')
    assert dirty(x) == pending


def test_interrupted_account_erasure_preserves_report_until_retry(env, monkeypatch):
    from app.analytics import nlp_erasure

    x = env()
    drain(x)
    maintained(x, x.cut)
    before = counts(x)
    for _ in range(128):
        assert owner(x).step(ACCOUNT, 1, account_wide=1) is None
        with x.f.stores.projections.database.read_snapshot() as db:
            if db.execute('SELECT phase FROM nlp_erasure_state WHERE account_ref=?', (REF,)).fetchone()[0] == 'erase':
                break
    else:
        pytest.fail('erase phase was not reached')
    remove = nlp_erasure._erase_account_report

    def interrupt(db, ref):
        assert not remove(db, ref)
        assert all(db.execute('SELECT 1 FROM ' + name + ' WHERE account_ref=?', (ref,)).fetchone() is None
                   for name in TABLES)
        raise RuntimeError('interrupted')
    with monkeypatch.context() as fault:
        fault.setattr(nlp_erasure, '_erase_account_report', interrupt)
        with pytest.raises(RuntimeError, match='interrupted'):
            owner(x).step(ACCOUNT, 1, account_wide=1)
    assert counts(x) == before
    receipt = finish(x, whole=True)
    assert counts(x) == (0, 0, 0)
    assert owner(x).step(ACCOUNT, 1, account_wide=1) == receipt


def test_committed_account_deletion_keeps_old_report_sources_erased(env):
    from app.persistence.retention import CreatorVaultRetention

    x = env()
    drain(x)
    maintained(x, x.cut)
    assert all(counts(x))
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.now)
    target = retention.delete_all(ACCOUNT)
    for _ in range(128):
        receipt = owner(x).step(ACCOUNT, target, account_wide=target)
        if receipt:
            break
    assert receipt and receipt['account_revision'] == target
    assert counts(x) == (0, 0, 0)
    maintained(x, x.cut)
    assert counts(x)[:2] == (0, 0)


def test_scoped_erasure_preserves_an_eligible_reimport(env):
    from datetime import timedelta
    from app.persistence.retention import CreatorVaultRetention
    from tests.test_report_maintenance import MESSAGES, oracle, report_rows, sent_at

    x = env()
    drain(x)
    maintained(x, x.cut)
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    retention.delete_message(ACCOUNT, 'a1')
    retention.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='enable-import')
    x.f.clock.now += timedelta(seconds=1)
    retention.import_message(ACCOUNT, action_ref='reimport',
        conversation={'chat_id': 'chat-a', 'platform_user_id': 'fan-1'},
        message={'message_id': 'a1', 'chat_id': 'chat-a', 'sender_platform_user_id': 'fan-1',
                 'text': MESSAGES[0][3], 'sent_at': sent_at(x, 'a1').isoformat(), 'direction': 'inbound'})
    cut = x.f.clock.now.timestamp()
    assert maintained(x, cut) == oracle(x, cut)
    rows = report_rows(x)
    assert {row[1]: row[7] for row in rows[0]}['a1'] == 'pending'
    assert finish(x, whole=False)
    assert report_rows(x) == rows


@pytest.mark.parametrize('table', TABLES)
def test_account_receipt_waits_for_each_report_table(env, table, monkeypatch):
    from app.analytics import nlp_erasure

    x = env()
    drain(x)
    maintained(x, x.cut)
    database = x.f.stores.projections.database
    def leave_one_table(db, ref):
        for name in TABLES:
            # The source FK cascades to occurrences. A retained finding needs its parent.
            if name != table and not (table == 'nlp_report_findings' and name == 'nlp_report_sources'):
                db.execute('DELETE FROM ' + name + ' WHERE account_ref=?', (ref,))
    with monkeypatch.context() as fault:
        fault.setattr(nlp_erasure, '_erase_account_report', leave_one_table)
        for _ in range(128):
            assert owner(x).step(ACCOUNT, 1, account_wide=1) is None
            with database.read_snapshot() as db:
                if db.execute("SELECT phase FROM nlp_erasure_state WHERE account_ref=?", (REF,)).fetchone()[0] == 'erase':
                    break
        for _ in range(3):
            assert owner(x).step(ACCOUNT, 1, account_wide=1) is None
        with database.transaction() as db:
            assert db.execute('SELECT 1 FROM ' + table + ' WHERE account_ref=?', (REF,)).fetchone()
            assert db.execute('SELECT receipt FROM nlp_erasure_state WHERE account_ref=?', (REF,)).fetchone()[0] is None
    assert finish(x, whole=True)
    assert counts(x) == (0, 0, 0)


def test_erasure_forgets_a_sweep_or_receipt_naming_the_removed_message(env):
    x = env()
    x.runner.reconcile(ACCOUNT, maximum=1)
    with x.f.stores.database.read() as db:
        sweep = db.execute('SELECT sweep FROM nlp_queue_positions WHERE account_ref=?', (REF,)).fetchone()
        assert sweep and 'a1' in sweep[0]
    with x.repository.database.transaction() as db:
        _message_update('is_deleted', 1, 'a1')(db)
    assert finish(x, whole=False)
    with x.f.stores.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_queue_positions WHERE account_ref=?', (REF,)).fetchone()
    assert x.runner.reconcile(ACCOUNT)
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_sources WHERE message_id='a1'").fetchone()
        assert db.execute("SELECT 1 FROM nlp_sources WHERE message_id='a2'").fetchone()


def test_erasure_removes_the_rest_of_a_retired_multi_message_result(data):
    from uuid import uuid4
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from tests.test_nlp_recovery import prepare
    from tests.test_report_maintenance import Lifecycle
    from app.persistence.retention import CreatorVaultRetention

    c, refs = prepare(data)
    f, repo, _, _, profile, _, _ = data
    c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    reports = ReportMaintenance(repo.database, Lifecycle(f.stores.projections), clock=lambda: f.clock.now.timestamp())
    assert reports.run(ACCOUNT).findings == 4
    target = CreatorVaultRetention(repo.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    erasure = FindingsErasure(f.source, f.stores.projections, clock=lambda: f.clock.now)
    for _ in range(128):
        if erasure.step(ACCOUNT, target, account_wide=0):
            break
    else:
        pytest.fail('erasure did not issue a receipt')
    with f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_findings").fetchone()
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
