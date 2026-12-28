"""Synthetic responses, bounded worker claims and exact source admission."""
from contextlib import contextmanager
import json
from pathlib import Path

import pytest

from app.analytics.nlp_findings_store import source_binding
from tests.continuous_analytics_fixture import ACCOUNT, make_fixture, cleanup

pytestmark = pytest.mark.ci_tier('integration')
FIXTURES=Path(__file__).resolve().parents[1]/'shared/nlp/v2/fixtures'


class FixtureDependencies:
    def __init__(self, adapter):
        self.adapter = adapter

    def ready(self, profile):
        return True

    def resident(self, profile):
        return self.ready(profile)

    @contextmanager
    def retain(self, profile, *, allowance):
        def execute(request, cancelled):
            if cancelled.admit():
                raise ValueError('nlp_cancelled')
            return self.adapter(request, cancelled)
        yield execute


def failed_response(response):
    value = json.loads(response)
    for result in value['items'][0]['tasks']:
        payload = result['payload']
        coverage = payload['coverage']
        payload.update(outcome='failed', reason='worker_failure', findings=[])
        coverage.update(excluded=coverage['examined'], examined=[])
    return json.dumps(value).encode()


class ConformanceAdapter:
    def __init__(self, profile):
        self.profile,self.requests,self.before=profile,[],None

    def __call__(self, request, cancelled):
        self.requests.append(request)
        if self.before:
            self.before()
        assert not cancelled()
        component=self.profile.component(request.component_id)
        tasks=[]
        for task in component.tasks:
            payload={'task':task.task,'outcome':'assessed_no_match','reason':'none','findings':[],
                'coverage':{'source_codepoints':len(request.items[0].text),
                    'examined':[{'start':0,'end':len(request.items[0].text)}],
                    'excluded':[],'limits_reached':[]}}
            tasks.append(dict(component_id=component.component_id,component_sha256=component.identity_digest(),
                text_sha256=request.items[0].text_sha256,payload=payload))
        return json.dumps(dict(request_id=request.request_id,profile_sha256=request.profile_sha256,
            protocol='nlp-worker.v2',component_id=request.component_id,component_sha256=request.component_sha256,
            items=[dict(request_item_id='message',tasks=tasks)])).encode()



@pytest.fixture
def fixture(tmp_path):
    value=make_fixture(tmp_path,conversations=1,messages=2)
    yield value
    cleanup(value)


def worker(f):
    from tests.test_findings_erasure import run_report
    return run_report(f, process=False).runner


@pytest.mark.parametrize('change', ['selection', 'admission'])
def test_claim_does_not_execute_under_an_earlier_selected_epoch(fixture, monkeypatch, change):
    r = worker(fixture)
    profile, adapter = r.dependencies.adapter.profile, r.dependencies.adapter
    claim = r.findings.claim

    def changed(account, **kwargs):
        if change == 'selection':
            r.findings.select(account, profile.model_copy(update={'revision': 'changed'}))
        else:
            r.findings.mode(account, 'paused')
            r.findings.mode(account, 'enabled')
        return claim(account, **kwargs)

    monkeypatch.setattr(r.findings, 'claim', changed)
    assert r.process_batch(ACCOUNT, maximum=1) is False
    assert not adapter.requests


def test_expired_stolen_claim_cannot_complete_and_recovery_is_bounded(fixture):
    r = worker(fixture)
    r.reconcile(ACCOUNT)
    now=[1.0]
    r.findings.clock=lambda:now[0]
    first=r.findings.claim(ACCOUNT,deadline_seconds=120)
    assert r.findings.claim(ACCOUNT) is None
    now[0]=120.5
    assert r.findings.valid_claim(first)
    now[0]=121.1
    stolen=r.findings.claim(ACCOUNT)
    assert stolen and stolen.owner!=first.owner
    assert not r.findings.valid_claim(first)
    assert not r.findings.finish_claim(first, 'assessed')
    now[0] += 121
    assert r.findings.claim(ACCOUNT) is not None
    with fixture.stores.projections.database.read() as db:
        assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state='abandoned'").fetchone()[0] == 1


@pytest.mark.parametrize('invalid',[123,'\ud800'])
def test_unchecked_source_boundary_refuses_without_disclosing_input(invalid):
    from tests.test_nlp_record_validation import source
    unchecked=source().model_copy(update={'text':invalid})
    with pytest.raises(ValueError,match='^nlp_source_invalid$') as caught:
        source_binding(unchecked)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_locator_pages_use_existing_message_primary_key(fixture):
    with fixture.repositories.database.read() as db:
        plan=' '.join(str(tuple(row)) for row in db.execute('EXPLAIN QUERY PLAN SELECT chat_id,message_id FROM account_messages '
            'WHERE creator_account_id=? AND message_id>? ORDER BY message_id LIMIT 64',(ACCOUNT,'')))
    assert 'SEARCH' in plan and 'TEMP B-TREE' not in plan
