"""Recheck the source cut and deletion owner on each bounded erasure page."""

from datetime import timedelta

import pytest

from app.analytics import nlp_erasure
from app.analytics.opaque_refs import account_ref
from app.persistence.retention import CreatorVaultRetention
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_report_maintenance import MESSAGES, authority_basis, drain, env, maintained

pytestmark = pytest.mark.ci_tier("integration")


def state(x):
    with x.f.stores.database.read() as db:
        return dict(db.execute('SELECT * FROM nlp_erasure_state WHERE account_ref=?', (account_ref(ACCOUNT),)).fetchone())


def step(x, revision):
    owner = nlp_erasure.FindingsErasure(x.f.source, x.f.stores.projections, clock=lambda: x.f.clock.now)
    return owner.step(ACCOUNT, revision, account_wide=0)


@pytest.fixture
def scan(env, monkeypatch):
    x = env(messages=MESSAGES[:4])
    drain(x)
    maintained(x, x.cut)
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    target = retention.delete_message(ACCOUNT, 'a3')
    assert step(x, target) is None
    assert step(x, target) is None
    assert state(x)['phase'] == 'scan' and state(x)['identity']
    return x, target, retention


def test_page_change_cannot_advance_a_stale_scan(scan, monkeypatch):
    x, target, retention = scan
    before = state(x)
    page = x.f.source.nlp_location_page

    def change(*args, **kwargs):
        rows = page(*args, **kwargs)
        retention.delete_message(ACCOUNT, 'a2')
        return rows

    monkeypatch.setattr(x.f.source, 'nlp_location_page', change)
    with pytest.raises(ValueError, match='nlp_erasure_source_changed'):
        step(x, target)
    assert state(x) == before


def test_late_page_cannot_supersede_a_newer_deletion(scan, monkeypatch):
    x, target, retention = scan
    page = x.f.source.nlp_location_page

    def supersede(*args, **kwargs):
        rows = page(*args, **kwargs)
        assert step(x, target + 1) is None
        return rows

    monkeypatch.setattr(x.f.source, 'nlp_location_page', supersede)
    with pytest.raises(ValueError, match='nlp_erasure_retry'):
        step(x, target)
    current = state(x)
    assert current['target_revision'] == target + 1 and current['cursor'] == '[]' and current['receipt'] is None


def test_expiry_restarts_a_partial_scan_and_preserves_surviving_support(scan):
    x, target, _ = scan
    assert step(x, target) is None
    before = state(x)
    assert before['cursor'] != '[]' and before['due_at']
    x.f.clock.now += timedelta(days=11)
    assert step(x, target) is None
    after = state(x)
    assert after['cursor'] == '[]' and after['scan_epoch'] == before['scan_epoch'] + 1
    for _ in range(32):
        if step(x, target):
            break
    else:
        pytest.fail('erasure retry did not finish')
    with x.f.stores.database.read() as db:
        for table in ('nlp_report_sources', 'nlp_sources'):
            assert {r[0] for r in db.execute('SELECT message_id FROM ' + table)} == {'a2', 'a4'}
        assert not db.execute("SELECT 1 FROM nlp_report_findings WHERE message_id IN ('a1','a3')").fetchone()
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('fault', [None, 'queue-revision', 'findings-revision', 'receipts-false',
                                   'receipts-null', 'receipts-invalid', 'sweep-false', 'sweep-invalid'])
def test_startup_message_erasure_requires_both_consumer_receipts(env, monkeypatch, fault):
    x = env(messages=MESSAGES[:4])
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    maintained(x, x.cut)
    with x.f.stores.database.read() as db:
        reports = list(db.execute('SELECT message_id,contribution_id FROM nlp_report_sources ORDER BY message_id'))
    deleted = next(row[0] for row in reports if row[1] is None)
    expected = [tuple(row) for row in reports if row[0] != deleted]
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    target = retention.delete_message(ACCOUNT, deleted)
    owner = nlp_erasure.FindingsErasure(x.f.source, x.f.stores.projections, clock=lambda: x.f.clock.now)
    assert owner.step(ACCOUNT, target, account_wide=0, startup=True) is None
    if fault:
        mutations = {
            'queue-revision': "UPDATE nlp_queue_positions SET applied_revision=applied_revision-1",
            'findings-revision': "UPDATE nlp_report_state SET applied_change_revision=applied_change_revision-1",
            'receipts-false': "UPDATE nlp_queue_positions SET receipts='false'",
            'receipts-null': "UPDATE nlp_queue_positions SET receipts='null'",
            'receipts-invalid': "UPDATE nlp_queue_positions SET receipts='['",
            'sweep-false': "UPDATE nlp_queue_positions SET sweep='false'",
            'sweep-invalid': "UPDATE nlp_queue_positions SET sweep='['",
        }
        with x.f.stores.database.transaction() as db:
            db.execute(mutations[fault])
    old_scan = owner._scan
    scans = []

    def scan(account, state, deadline):
        scans.append(1)
        return old_scan(account, state, deadline)

    monkeypatch.setattr(owner, '_scan', scan)
    receipt = owner.step(ACCOUNT, target, account_wide=0, startup=True)
    if fault is None:
        assert not scans and receipt['target_revision'] == target
        with x.f.stores.database.read() as db:
            assert [tuple(row) for row in db.execute(
                'SELECT message_id,contribution_id FROM nlp_report_sources ORDER BY message_id'
            )] == expected
            assert not db.execute('SELECT 1 FROM nlp_sources WHERE message_id=?', (deleted,)).fetchone()
    else:
        assert scans and receipt is None, 'invalid receipt took the startup shortcut'
