"""Saved reads follow the durable selection. Queue epochs protect work already claimed."""
import ast
from pathlib import Path
import re
from uuid import uuid4

import pytest

from app.analytics.errors import ProjectionUnavailable
from app.analytics.evidence import EvidenceUnavailable
from app.analytics.opaque_refs import account_ref
from app.models.text_analysis_enrollment import CurrentEnrollment
from app.nlp.profiles import read_profile
from app.persistence.findings_selection import remove_in, select_in
from app.persistence.nlp_dependencies import DependencyPersistence
from tests.evidence_cards import read_card
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_read_projection import ready  # noqa: F401

pytestmark = pytest.mark.ci_tier('integration')
ROOT = Path(__file__).resolve().parents[1]


def retract(ready, event):
    x = ready.report
    profile = x.profile.identity_digest()
    if event == 'withdrawn':
        DependencyPersistence(x.read_identity.auth).update(lambda state: {
            **state, 'epoch': state['epoch'] + 1, 'withdrawals': [profile]})
        return
    with x.repository.database.transaction() as db:
        if event == 'removed':
            remove_in(db, ACCOUNT)
        elif event == 'missing':
            db.execute('DELETE FROM findings_selections WHERE creator_account_id=?', (ACCOUNT,))
        else:
            select_in(db, x.installation, ACCOUNT, profile, enrollment=x.enrollment.enrollment_id)


@pytest.mark.parametrize('event', ['withdrawn', 'missing', 'removed', 'reselected'])
@pytest.mark.parametrize('evidence', [True, False])
def test_selection_commit_during_read_rejects_the_answer(ready, monkeypatch, event, evidence):
    from app.analytics import nlp_report_read as read
    before = ready.resources.findings(ready.policy, ready.request)
    reference = before.evidence_page.items[0].reference
    check = read._report_state
    fired = False

    def interrupt(*args, **scope):
        nonlocal fired
        state = check(*args, **scope)
        if not fired:
            fired = True
            retract(ready, event)
        return state

    monkeypatch.setattr(read, '_report_state', interrupt)
    if evidence:
        with pytest.raises(EvidenceUnavailable):
            read_card(ready.resources, ready.policy, reference)
    else:
        with pytest.raises(ProjectionUnavailable):
            ready.resources.findings(ready.policy, ready.request)
    assert fired
    with pytest.raises(ProjectionUnavailable):
        ready.resources.findings(ready.policy, ready.request)
    with pytest.raises(EvidenceUnavailable):
        read_card(ready.resources, ready.policy, reference)


def test_same_profile_reselection_never_rebinds_an_old_reference(ready):
    from tests.test_report_maintenance import maintained
    x = ready.report
    original = ready.resources.findings(ready.policy, ready.request)
    old = original.evidence_page.items[0].reference
    retract(ready, 'removed')
    retract(ready, 'reselected')
    assert x.runner.reconcile(ACCOUNT)
    maintained(x, x.cut)
    publication = ready.resources.findings(ready.policy, None).publication
    current = ready.request.model_copy(update={'expected_publication_id': publication.publication_id})
    after = ready.resources.findings(ready.policy, current)
    assert after.tasks == original.tasks and after.publication != original.publication
    new = after.evidence_page.items[0].reference
    assert old.message_ref == new.message_ref
    assert read_card(ready.resources, ready.policy, new).reference == new
    with pytest.raises(EvidenceUnavailable):
        read_card(ready.resources, ready.policy, old)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.findings(ready.policy, ready.request)


def test_pause_keeps_the_eligible_cut_but_never_admits_more_work(ready):
    x = ready.report
    before = x.resources.findings(x.read_policy, ready.request)
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db, x.enrollment.enrollment_id, 'paused', policy=x.policy)
    # Give the scheduler a turn before the next pinned read.
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'
    after = x.resources.findings(x.read_policy, ready.request)
    assert (before.processing_mode, after.processing_mode) == ('enabled', 'paused')
    assert before.tasks == after.tasks and before.publication == after.publication
    assert not x.runner.process_batch(ACCOUNT, maximum=1)
    assert read_card(x.resources, x.read_policy, before.evidence_page.items[0].reference)


def enrollment(**changes):
    return CurrentEnrollment(installation_id='installation', creator_account_id=ACCOUNT, principal_id='principal',
                             mode_version=1, enrollment_id=str(uuid4()), state='enabled', capsule_available=True,
                             **changes)


def reconcile(findings, current, profile):
    return findings.reconcile_enrollment(ACCOUNT, canonical_store_id='canonical', current=current, profile=profile)


@pytest.mark.parametrize('start', ['withdrawn', 'removed'])
@pytest.mark.parametrize('target', ['enabled', 'paused'])
def test_mode_write_never_leaves_withdrawn_or_removed(ready, start, target):
    findings = ready.runner.findings
    if start == 'withdrawn':
        findings.withdraw_profile(ready.profile.identity_digest())
    else:
        findings.mode(ACCOUNT, 'removed')
    before = findings.state(ACCOUNT)
    with pytest.raises(ValueError, match='nlp_account_unavailable'):
        findings.mode(ACCOUNT, target)
    assert findings.state(ACCOUNT) == before


class _Rollback(Exception):
    pass


@pytest.mark.parametrize('start', ['withdrawn', 'removed'])
@pytest.mark.parametrize('mode', ['enabled', 'paused'])
def test_selection_moves_the_epoch_in_the_transaction_that_leaves_withdrawn_or_removed(ready, start, mode):
    findings = ready.runner.findings
    if start == 'withdrawn':
        findings.withdraw_profile(ready.profile.identity_digest())
    else:
        findings.mode(ACCOUNT, 'removed')
    ref, before = account_ref(ACCOUNT), findings.state(ACCOUNT)
    inside = {}
    with pytest.raises(_Rollback):
        with findings.database.transaction() as db:
            findings._select_in(db, ref, read_profile(ready.profile.model_dump_json()), mode=mode)
            inside.update(db.execute('SELECT mode,selection_epoch FROM nlp_accounts WHERE account_ref=?',
                                     (ref,)).fetchone())
            inside['ledger'] = db.execute('SELECT selection_epoch FROM nlp_epoch_ledger WHERE account_ref=?',
                                          (ref,)).fetchone()[0]
            raise _Rollback()
    epoch = before['selection_epoch'] + 1
    assert inside == {'mode': mode, 'selection_epoch': epoch, 'ledger': epoch}
    assert findings.state(ACCOUNT) == before
    findings.select(ACCOUNT, ready.profile, mode=mode)
    after = findings.state(ACCOUNT)
    assert (after['mode'], after['selection_epoch']) == (mode, epoch)


@pytest.mark.parametrize('start', ['withdrawn', 'removed'])
def test_enrollment_leaves_withdrawn_or_removed_only_by_a_new_selection(ready, start):
    findings = ready.runner.findings
    current = enrollment()
    assert reconcile(findings, current, ready.profile)
    if start == 'withdrawn':
        findings.withdraw_profile(ready.profile.identity_digest())
    else:
        findings.mode(ACCOUNT, 'removed')
    left = findings.state(ACCOUNT)
    for state in ('enabled', 'paused'):
        with pytest.raises(ValueError, match='nlp_enrollment_projection_unavailable'):
            reconcile(findings, current.model_copy(update={'mode_version': 2, 'state': state}), ready.profile)
        assert findings.state(ACCOUNT) == left
    retired = current.model_copy(update={'mode_version': 3, 'enrollment_id': None, 'state': 'retired',
                                         'capsule_available': False})
    assert reconcile(findings, retired, None)
    assert findings.state(ACCOUNT) == left
    assert reconcile(findings, current.model_copy(update={'mode_version': 4, 'enrollment_id': str(uuid4())}),
                     ready.profile)
    after = findings.state(ACCOUNT)
    assert (after['mode'], after['selection_epoch']) == ('enabled', left['selection_epoch'] + 1)


@pytest.mark.asyncio
async def test_selection_after_account_erasure_never_reuses_the_erased_epoch(ready, monkeypatch):
    from app.analytics import nlp_erasure
    from tests.test_findings_erasure import delete_all, drain, resources as erasure
    fixture, findings = ready.fixture, ready.runner.findings
    bound = ready.resources.findings(ready.policy, ready.request).evidence_page.items[0].reference
    ref = account_ref(ACCOUNT)
    erased = findings.state(ACCOUNT)['selection_epoch']
    neighbor = 'unaffected-account'
    findings.select(neighbor, ready.profile)
    neighbor_state = findings.state(neighbor)
    cleanup, operations, service = erasure(fixture, max_steps=1)
    operation = delete_all(fixture)
    fixture.repositories.projection.catch_up(ACCOUNT)
    target, account_revision = operations.target(ACCOUNT)
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', 1)
    assert cleanup.step(ACCOUNT, target, account_wide=account_revision) is None
    with pytest.raises(ValueError, match='nlp_erasure_target_changed'):
        cleanup.step(ACCOUNT, target, account_wide=0)
    assert cleanup.step(ACCOUNT, target, account_wide=account_revision) is None
    assert findings.state(ACCOUNT)['selection_epoch'] == erased
    assert findings.state(neighbor) == neighbor_state

    await drain(service, operation)
    with fixture.stores.projections.database.read() as db:
        assert db.execute('SELECT 1 FROM nlp_accounts WHERE account_ref=?', (ref,)).fetchone() is None
        assert db.execute('SELECT selection_epoch FROM nlp_epoch_ledger WHERE account_ref=?',
                          (ref,)).fetchone()[0] == erased
    assert findings.state(neighbor) == neighbor_state
    findings.select(ACCOUNT, ready.profile)
    state = findings.state(ACCOUNT)
    assert state['selection_epoch'] == erased + 1
    assert state['mode'] == 'enabled' and read_profile(state['profile_json']) == ready.profile
    with pytest.raises(EvidenceUnavailable):
        read_card(ready.resources, ready.policy, bound)


def test_unreadable_queue_profile_cannot_change_report_authority(ready):
    ref = account_ref(ACCOUNT)
    with pytest.raises(Exception, match='NOT NULL'):
        with ready.fixture.stores.projections.database.transaction() as db:
            db.execute('UPDATE nlp_accounts SET profile_json=NULL WHERE account_ref=?', (ref,))
    before = ready.resources.findings(ready.policy, ready.request)
    with ready.fixture.stores.projections.database.transaction() as db:
        db.execute("UPDATE nlp_accounts SET profile_json='{}' WHERE account_ref=?", (ref,))
    assert ready.resources.findings(ready.policy, ready.request) == before
    retract(ready, 'removed')
    with pytest.raises(ProjectionUnavailable):
        ready.resources.findings(ready.policy, ready.request)


# Every statement that writes nlp_accounts.mode, profile_json or selection_epoch, inserts or deletes an
# nlp_accounts row, or writes the epoch ledger.
SELECTION_WRITERS = {
    ('app/analytics/nlp_findings_store.py', 'FindingsStore._select_in'),
    ('app/analytics/nlp_findings_store.py', 'FindingsStore.withdraw_profile'),
    ('app/analytics/nlp_findings_store.py', 'FindingsStore._mode_in'),
    ('app/analytics/nlp_erasure.py', 'FindingsErasure._finish'),
    ('app/analytics/sql/0028_nlp_erasure.sql', None),
}
_SELECTION_WRITE = re.compile(
    r'\b(?:insert|replace)\s+(?:or\s+\w+\s+)?into\s+(?:nlp_accounts|nlp_epoch_ledger)\b'
    r'|\bupdate\s+(?:or\s+\w+\s+)?nlp_epoch_ledger\b'
    r'|\bdelete\s+from\s+(?:nlp_accounts|nlp_epoch_ledger)\b'
    r'|\bupdate\s+(?:or\s+\w+\s+)?nlp_accounts\s+set\b(?:(?!\bwhere\b).)*?'
    r'(?:(?<![\w.])(?:mode|profile_json|selection_epoch)\s*=|\{\})',
    re.IGNORECASE | re.DOTALL)


def _text(node):
    """The static text of a string expression. Parts only known at run time read as {}."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return ''.join(part.value if isinstance(part, ast.Constant) else '{}' for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else '{}') + (right if right is not None else '{}')
    return None


def _python_writers(path, relative):
    found = set()

    def visit(node, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = scope + (node.name,)
        text = _text(node)
        if text is not None and _SELECTION_WRITE.search(text):
            found.add((relative, '.'.join(scope) or None))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)
    visit(ast.parse(path.read_text(encoding='utf-8')), ())
    return found


def test_selection_writers_are_the_listed_functions():
    found = set()
    for top in ('app', 'tools'):
        for path in sorted((ROOT / top).rglob('*')):
            relative = path.relative_to(ROOT).as_posix()
            if path.suffix == '.py':
                found |= _python_writers(path, relative)
            elif path.suffix == '.sql' and _SELECTION_WRITE.search(path.read_text(encoding='utf-8')):
                found.add((relative, None))
    assert found == SELECTION_WRITERS
