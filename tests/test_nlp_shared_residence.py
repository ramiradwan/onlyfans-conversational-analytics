"""Synthetic process sessions through retained dependencies and canonical fences."""
from contextlib import contextmanager
from datetime import timedelta
import hashlib
import inspect
import os
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics.nlp_processing import MENTION_RESIDENCE_SOURCES, execution_slot
from app.nlp import v2
from tests.continuous_analytics_fixture import ACCOUNT, cleanup
from tests.test_nlp_dependencies import Environment, Engine
from tests.test_nlp_canonical_execution import execution, authority_basis, rows

pytestmark = pytest.mark.ci_tier('integration')


class ObservedEngine(Engine):
    def __init__(self):
        super().__init__()
        self.trace = []
        self.active = False
        self.fail_close = False
        self.hook = None

    @contextmanager
    def open(self, profile, available, check, *, deadline=None):
        self.retained_check = check
        self.trace.append(('open', None, deadline))
        self.active = True
        owner = self
        try:
            with super().open(profile, available, check, deadline=deadline) as base:
                class Session:
                    def __getattr__(self, name):
                        def call(request, *args, **kwargs):
                            if name == 'analyze':
                                # As the channel's writer does, a call is admitted by the callback's full form.
                                admit = getattr(args[0] if args else kwargs.get('cancelled'), 'admit', None)
                                if admit is not None and admit():
                                    raise ValueError('nlp_cancelled')
                            owner.trace.append((name, getattr(request, 'component_id', None), kwargs.get('deadline')))
                            if owner.hook:
                                owner.hook(name, request, args, kwargs)
                            return getattr(base, name)(request, *args, **kwargs)
                        return call
                yield Session()
        finally:
            self.trace.append(('close', None, None))
            self.active = self.fail_close
            if self.fail_close:
                raise ValueError('nlp_worker_not_drained')

    def drained(self, profile):
        return not self.active

    def close(self, timeout=5):
        return not self.active


@pytest.fixture
def retained(tmp_path,request):
    kind = getattr(request,'param','split')
    e = Environment(tmp_path/'dependencies', 'joint' if kind=='mentions' else kind)
    e.engine = ObservedEngine()
    e.service.engine = e.engine
    e.selected()
    if kind=='mentions':
        import json
        from app.nlp.profiles import canonical_bytes,read_profile
        from app.nlp.profile_authentication import SUBSET_PROFILE_JWS_TYPE
        from tests.test_nlp_profile_authentication import sign
        document = e.profile.model_dump(mode='json')
        document.update(schema_version='nlp-profile.v3',revision='mentions')
        document['bindings'] = [b for b in document['bindings'] if b['task']=='concept_mentions']
        component = document['components'][0]
        component['tasks'] = [task for task in component['tasks'] if task['task']=='concept_mentions']
        component['executed_labels'] = [label for label in component['executed_labels'] if label['task']=='concept_mentions']
        e.profile = read_profile(json.dumps(document))
        e.approved.add(e.profile.identity_digest())
        e.objects['profiles/'+e.profile.identity_digest()] = sign(canonical_bytes(e.profile),typ=SUBSET_PROFILE_JWS_TYPE)
        e.service.learn(e.catalog(sequence=2))
        e.selected()
    e.engine.trace.clear()
    e.engine.events.clear()
    try:
        yield e
    finally:
        e.engine.active = e.engine.fail_close = False
        assert e.service.close()
        cleanup(e.fixture)


def request(e, component=0, *, deadline_ms=120_000, text='Invented message'):
    c = e.profile.components[component]
    return v2.WorkerRequest(request_id=uuid4().hex, profile_sha256=e.profile.identity_digest(),
        component_id=c.component_id, component_sha256=c.identity_digest(), tasks=tuple(t.task for t in c.tasks),
        deadline_ms=deadline_ms, items=(v2.WorkerInput(request_item_id='message', text=text,
            text_sha256=hashlib.sha256(text.encode()).hexdigest()),))


def names(e):
    return [event[0] for event in e.engine.trace]


def test_empty_and_global_busy_do_not_open(retained, execution):
    e = retained
    with e.service.retain(e.profile):
        assert not e.engine.trace
    runner = execution(modify=lambda _: e.profile).runner
    runner.dependencies = e.service
    with execution_slot() as acquired:
        assert acquired
        assert runner.process_batch(ACCOUNT, maximum=1) is False
    assert not e.engine.trace


def test_reuses_prepared_component_and_reopens_neither_artifacts_nor_worker(retained, monkeypatch):
    e = retained
    reopened = []
    original = e.artifacts.reopen
    def reopen(*args, **kwargs):
        reopened.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(e.artifacts,'reopen',reopen)
    with e.service.retain(e.profile) as execute:
        execute(request(e),lambda:False)
        execute(request(e,text='Another invented message'),lambda:False)
        assert names(e) == ['open','handshake','prepare','analyze','analyze']
    assert names(e) == ['open','handshake','prepare','analyze','analyze','unload','close']
    assert len(reopened) == 1
    with pytest.raises(ValueError,match='nlp_execution_scope_closed'):
        execute(request(e),lambda:False)


def test_component_change_unloads_before_prepare_in_same_worker(retained):
    e = retained
    with e.service.retain(e.profile) as execute:
        execute(request(e,0),lambda:False)
        execute(request(e,1),lambda:False)
    assert names(e) == ['open','handshake','prepare','analyze','unload','prepare','analyze','unload','close']
    assert e.engine.events == [(operation,c.identity_digest()) for c in e.profile.components
        for operation in ('prepare','unload')]


def test_later_requests_only_shorten_first_deadline_and_rebind_callback(retained):
    e = retained
    clock = SimpleNamespace(now=100.)
    e.service.monotonic = lambda:clock.now
    first_live = [True]
    def first():
        assert first_live[0], 'old source callback retained'
        return False
    with e.service.retain(e.profile) as execute:
        execute(request(e,0,deadline_ms=10_000),first)
        first_live[0] = False
        clock.now = 102.
        execute(request(e,1,deadline_ms=3000),lambda:False)
        clock.now = 103.
        execute(request(e,1,deadline_ms=120_000),lambda:False)
    analyses = [event for event in e.engine.trace if event[0]=='analyze']
    assert [event[2] for event in analyses] == [110.,105.,105.]
    assert e.engine.trace[0][2] == 110.


def test_scope_deadline_expires_without_reopening(retained):
    e = retained
    clock = SimpleNamespace(now=10.)
    e.service.monotonic = lambda:clock.now
    with e.service.retain(e.profile) as execute:
        execute(request(e,deadline_ms=1000),lambda:False)
        clock.now = 11.
        with pytest.raises(ValueError,match='nlp_deadline'):
            execute(request(e),lambda:False)
        with pytest.raises(ValueError,match='nlp_execution_scope_broken'):
            execute(request(e),lambda:False)
    assert names(e).count('open') == 1 and names(e)[-2:] == ['unload','close']


@pytest.mark.parametrize('phase',['handshake','prepare','analyze'])
def test_phase_failure_forbids_reuse_and_closes(retained,phase):
    e = retained
    def fail(name,request,args,kwargs):
        if name==phase:
            raise ValueError('nlp_transport_failure')
    e.engine.hook = fail
    with e.service.retain(e.profile) as execute:
        with pytest.raises(ValueError,match='nlp_transport_failure'):
            execute(request(e),lambda:False)
        e.engine.hook = None
        with pytest.raises(ValueError,match='nlp_execution_scope_broken'):
            execute(request(e),lambda:False)
    assert names(e).count('open') == 1 and names(e)[-1] == 'close'


def test_invalid_response_breaks_scope(retained,monkeypatch):
    from tests.test_nlp_processing_publication import ConformanceAdapter
    monkeypatch.setattr(ConformanceAdapter,'__call__',lambda *args:b'{}')
    e = retained
    with e.service.retain(e.profile) as execute:
        with pytest.raises(ValueError):
            execute(request(e),lambda:False)
        with pytest.raises(ValueError,match='nlp_execution_scope_broken'):
            execute(request(e),lambda:False)
    assert names(e).count('open') == 1 and names(e)[-1] == 'close'


@pytest.mark.parametrize('exit_reason',['body','cancel','stop'])
def test_cleanup_ignores_cancelled_source_and_stopping_service(retained,exit_reason):
    e = retained
    cancelled = [False]
    with pytest.raises(RuntimeError,match='body'):
        with e.service.retain(e.profile) as execute:
            execute(request(e),lambda:cancelled[0])
            cancelled[0] = exit_reason=='cancel'
            if exit_reason=='stop':
                e.service.stopping.set()
            raise RuntimeError('body')
    assert names(e)[-2:] == ['unload','close']
    assert not e.engine.active
    assert not [op for op in e.persistence.operations() if op['kind']=='pin' and op['state']=='running']


def test_failed_join_keeps_pin_until_drained(retained):
    e = retained
    e.engine.fail_close = True
    with pytest.raises(ValueError,match='nlp_worker_not_drained'):
        with e.service.retain(e.profile) as execute:
            execute(request(e),lambda:False)
    assert e.engine.active
    assert any(op['kind']=='pin' and op['state']=='running' for op in e.persistence.operations())
    assert not e.service.close(0)


@pytest.mark.parametrize('replay',['sealed','staged'])
def test_canonical_runner_without_adapter_override_and_replay_no_open(retained,execution,monkeypatch,replay):
    e = retained
    x = execution('split',modify=lambda _:e.profile)
    e.service.source, e.service.findings = x.f.source, x.runner.findings
    x.runner.dependencies = e.service
    original_seal = x.owner.seal
    if replay=='staged':
        def stage_then_crash(work, frame=None, *, connections=None):
            with x.owner._fence('commit') as policy,x.repository.database.transaction() as db:
                x.repository.stage_member_in(db,work.attempt,0,frame,policy=policy)
            raise RuntimeError('after stage')
        monkeypatch.setattr(x.owner,'seal',stage_then_crash)
        with pytest.raises(RuntimeError,match='after stage'):
            x.runner.process_batch(ACCOUNT, maximum=1)
        monkeypatch.setattr(x.owner,'seal',original_seal)
        x.f.clock.now += timedelta(seconds=121)
    else:
        assert x.runner.process_batch(ACCOUNT, maximum=1)
        assert rows(x,'knowledge_jobs')[0]['state']=='committed'
        raw = bytes(rows(x,'knowledge_members')[0]['document'])
        with x.f.stores.database.read() as db:
            assert db.execute("SELECT record_digest FROM nlp_jobs WHERE state='done'").fetchone()[0] == hashlib.sha256(raw).hexdigest()
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('nlp_records','nlp_record_origins')").fetchone()
        x.runner.findings.retry(ACCOUNT,rows(x,'knowledge_sources')[0]['source_ref'])
    opened = names(e).count('open')
    assert opened == 1
    monkeypatch.setattr(e.service, 'ready', lambda *args, **kwargs: False)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert names(e).count('open') == opened
    assert rows(x,'knowledge_jobs')[0]['state']=='committed'


def test_scope_exit_waits_for_admitted_dispatch_and_preserves_source_check(retained):
    e = retained
    entered, release, closing, finished = (threading.Event() for _ in range(4))
    errors, checks = [], []
    manager = e.service.retain(e.profile)
    execute = manager.__enter__()

    def cancelled():
        checks.append(True)
        return False

    def hook(name, *_):
        if name == 'analyze':
            entered.set()
            assert release.wait(5)
            before = len(checks)
            e.engine.retained_check()
            assert len(checks) == before + 1

    def run():
        try:
            execute(request(e), cancelled)
        except BaseException as error:
            errors.append(error)

    def close():
        closing.set()
        try:
            manager.__exit__(None, None, None)
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()

    e.engine.hook = hook
    worker = threading.Thread(target=run)
    closer = threading.Thread(target=close)
    worker.start()
    try:
        assert entered.wait(5)
        closer.start()
        assert closing.wait(5)
        assert not finished.wait(.1)
        assert 'unload' not in names(e) and 'close' not in names(e)
        assert e.service.pins
    finally:
        release.set()
        worker.join(5)
        if closer.ident is not None:
            closer.join(5)
        else:
            manager.__exit__(None, None, None)
    assert not worker.is_alive() and not closer.is_alive()
    assert not errors
    assert names(e)[-2:] == ['unload', 'close']
    assert not e.service.pins
    with pytest.raises(ValueError, match='nlp_execution_scope_closed'):
        execute(request(e), cancelled)


@pytest.mark.parametrize('phase',['cancelled','remaining','request'])
def test_preflight_errors_prevent_dispatch(retained,monkeypatch,phase):
    from app.analytics import nlp_processing
    e = retained
    calls,checks = [],[]
    def preflight():
        checks.append(True)
        if len(checks)==1:
            raise ValueError('synthetic_preflight_refusal')
        return False
    cancelled = preflight if phase=='cancelled' else lambda:False
    remaining = preflight if phase=='remaining' else lambda:120000
    if phase=='request':
        monkeypatch.setattr(v2,'validate_request',lambda *args:preflight())
    with pytest.raises(ValueError,match='synthetic_preflight_refusal'):
        nlp_processing.infer_source(e.profile,SimpleNamespace(text='Original invented message'),
            lambda *args:calls.append(args),cancelled=cancelled,remaining_ms=remaining)
    assert not calls and len(checks)==1




@pytest.fixture
def turn_sources(retained,execution):
    from tests.continuous_analytics_fixture import insert_message,advance
    e = retained
    x = execution('joint' if len(e.profile.components)==1 else 'split',modify=lambda _:e.profile)
    with x.f.repositories.database.transaction() as db:
        insert_message(db,'chat-0','second',x.f.clock.now-timedelta(days=2),1,text='Second invented photo')
        advance(db)
    e.service.source,e.service.findings = x.f.source,x.runner.findings
    x.runner.dependencies = e.service
    x.runner.reconcile(ACCOUNT)
    return e,x


def saved_records(x):
    with x.repository.database.read() as db:
        return [v2.read_record(bytes(row[0])) for row in db.execute(
            "SELECT m.document FROM knowledge_members m JOIN knowledge_contributions c USING(job_id) "
            "JOIN knowledge_jobs j USING(job_id) WHERE j.state='committed'")]


def observe_claims(x,monkeypatch):
    claims = []
    original = x.runner.findings.claim
    def claim(*args,**kwargs):
        if claims:
            assert len(saved_records(x))==1
        value = original(*args,**kwargs)
        if value is not None:
            claims.append(value)
        return value
    monkeypatch.setattr(x.runner.findings,'claim',claim)
    return claims


def test_turn_reuses_boundary_component_and_commits_before_second_claim(turn_sources,monkeypatch):
    e,x = turn_sources
    claims = observe_claims(x,monkeypatch)
    calls = []
    e.engine.hook = lambda name,request,*_:calls.append(request) if name=='analyze' else None
    assert x.runner.process_batch(ACCOUNT)
    mention = next(c.component_id for c in x.profile.components if c.tasks[0].task=='concept_mentions')
    topic = next(c.component_id for c in x.profile.components if c.tasks[0].task=='message_topics')
    assert [r.component_id for r in calls]==[mention,topic,topic,mention]
    assert names(e).count('open')==1 and names(e).count('prepare')==3
    assert len(claims)==2 and claims[0].owner != claims[1].owner
    assert claims[1].expires_at <= claims[0].expires_at
    records = saved_records(x)
    assert len(records)==2 and len({record.source.source_ref for record in records})==2
    assert {record.tasks[0].result.text_sha256 for record in records}=={call.items[0].text_sha256 for call in calls}
    assert all(len({task.result.text_sha256 for task in record.tasks})==1 for record in records)
    assert all([task.result.payload.task for task in record.tasks]==[b.task for b in x.profile.bindings] for record in records)
    assert all(row['state']=='committed' for row in rows(x,'knowledge_jobs'))
    assert all(row['ordinal']==0 for row in rows(x,'knowledge_sources'))
    with x.f.stores.database.read() as db:
        assert dict(db.execute("SELECT source_ref,record_digest FROM nlp_jobs WHERE state='done'")) == {
            r.source.source_ref: hashlib.sha256(v2.encode_record(r)).hexdigest() for r in records}


@pytest.mark.parametrize('failure_at',[2,3,4])
def test_turn_transport_failure_preserves_only_complete_source(turn_sources,monkeypatch,failure_at):
    e,x = turn_sources
    claims = observe_claims(x,monkeypatch)
    calls = []
    def fail(name,request,*_):
        if name=='analyze':
            calls.append(request)
            if len(calls)==failure_at:
                raise ValueError('nlp_transport_failure')
        elif name=='unload' and len(calls)==failure_at:
            assert x.runner.findings.valid_claim(claims[-1])
    e.engine.hook = fail
    with pytest.raises(ValueError,match='nlp_transport_failure'):
        x.runner.process_batch(ACCOUNT)
    records = saved_records(x)
    assert len(records)==(0 if failure_at==2 else 1)
    assert len(claims)==(1 if failure_at==2 else 2)
    assert len(calls)==failure_at and names(e).count('open')==1 and names(e)[-1]=='close'
    assert sum(row['state']=='committed' for row in rows(x,'knowledge_jobs'))==len(records)
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()
    if records:
        assert records[0].source.source_ref==claims[0].source_ref
        assert all(task.result.payload.outcome=='assessed_no_match' for task in records[0].tasks)


def test_turn_failed_later_prepare_never_reopens_or_loses_first_record(turn_sources,monkeypatch):
    e,x = turn_sources
    claims = observe_claims(x,monkeypatch)
    prepares = []
    def fail(name,request,*_):
        if name=='prepare':
            prepares.append(request)
            if len(prepares)==3:
                raise ValueError('synthetic_prepare_failure')
    e.engine.hook = fail
    with pytest.raises(ValueError,match='synthetic_prepare_failure'):
        x.runner.process_batch(ACCOUNT)
    assert len(claims)==2 and len(saved_records(x))==1
    assert names(e).count('open')==1 and names(e)[-1]=='close'


def edit_source(x, message_id):
    with x.f.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET text=text || ' edited',content_hash='edited-source' "
                   'WHERE creator_account_id=? AND message_id=?', (ACCOUNT, message_id))
        db.execute('UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?',
                   (ACCOUNT,))


def test_turn_source_edit_before_dispatch_stops_without_reclaim_or_worker(turn_sources,monkeypatch):
    e,x = turn_sources
    claims = observe_claims(x,monkeypatch)
    prepare = x.runner._prepare_source
    def edited(account_id,state,profile,claim,**kwargs):
        value = prepare(account_id,state,profile,claim,**kwargs)
        edit_source(x,claim.message_id)
        return value
    monkeypatch.setattr(x.runner,'_prepare_source',edited)
    with pytest.raises(ValueError):
        x.runner.process_batch(ACCOUNT)
    assert len(claims)==1 and not saved_records(x) and 'analyze' not in names(e)
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()


def sign_out(x):
    with x.auth.database.transaction() as connection:
        x.auth._increment_authorization_epoch(connection)


@pytest.mark.parametrize('refusal',['authority','cancel','expiry'])
def test_turn_refusal_during_first_source_never_seals_partial_or_claims_second(turn_sources,monkeypatch,refusal):
    e,x = turn_sources
    claims = observe_claims(x,monkeypatch)
    calls,stop = [],[False]
    x.runner.cancellation_check = lambda:stop[0] and refusal=='cancel'
    def stop_first(name,request,*_):
        if name=='analyze':
            calls.append(request)
            if len(calls)==1:
                if refusal=='expiry':
                    x.f.clock.now += timedelta(seconds=121)
                elif refusal=='authority':
                    sign_out(x)
                else:
                    stop[0] = True
    e.engine.hook = stop_first
    if refusal=='expiry':
        # The claim's validity in the guard ends the source before the seal.
        assert x.runner.process_batch(ACCOUNT) is False
    else:
        with pytest.raises(ValueError if refusal=='authority' else AssertionError):
            x.runner.process_batch(ACCOUNT)
    assert not saved_records(x) and len(calls)==1 and len(claims)==1
    assert names(e)[-1]=='close'
    # The claim is released. An expired claim stays until the next claim sweeps it.
    with x.f.stores.database.read() as db:
        running = [row[0] for row in db.execute("SELECT expires_at FROM nlp_jobs WHERE state='running'")]
    assert [at <= x.runner.findings.clock() for at in running] == ([True] if refusal=='expiry' else [])


def lose_fact(e, x, fact):
    """Lose a fact the seal does not compare: the prepared profile, or the findings claim."""
    if fact == 'prepared':
        with e.service.gate:
            e.service.available.pop(x.profile.identity_digest(), None)
    else:
        x.runner.findings.mode(ACCOUNT, 'removed')


def first_source(x):
    try:
        return x.runner.process_batch(ACCOUNT, maximum=1)
    except Exception as error:
        return f'raised {type(error).__name__}: {error}'


@pytest.mark.parametrize('fact', ['prepared', 'claim'])
def test_fact_lost_during_record_encoding_stops_the_seal(turn_sources, monkeypatch, fact):
    e, x = turn_sources
    encode, encoded = v2.encode_record, []

    def encoding(record):
        frame = encode(record)
        encoded.append(True)
        lose_fact(e, x, fact)
        return frame
    monkeypatch.setattr(v2, 'encode_record', encoding)
    outcome = first_source(x)
    # The guard follows the encoding, so nothing is sealed after the fact was lost.
    assert not any(row['state'] == 'committed' for row in rows(x, 'knowledge_jobs'))
    assert outcome is False and encoded == [True] and not saved_records(x)
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()


@pytest.mark.parametrize('fact', ['prepared', 'claim'])
def test_fact_lost_during_record_encoding_stops_the_record_limit_outcome(turn_sources, monkeypatch, fact):
    e, x = turn_sources
    encoded = []

    def oversized(record):
        encoded.append(True)
        lose_fact(e, x, fact)
        raise ValueError('record_limit')
    monkeypatch.setattr(v2, 'encode_record', oversized)
    outcome = first_source(x)
    # Neither store records the limit after the fact was lost.
    assert not any(row['state'] == 'failed' for row in rows(x, 'knowledge_jobs'))
    assert not any(row['terminal_reason'] for row in rows(x, 'text_analysis_intents'))
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state IN ('abandoned','running')").fetchone()
    assert outcome is False and encoded == [True]


def lose_during_claim_read(e, x, monkeypatch, fact, *, oversized=False):
    """Lose a fact while the guard reads the claim's validity, after the record is encoded."""
    from app.analytics import nlp_processing
    # No full run comes due, so the guard reads memory, then the claim's validity.
    monkeypatch.setattr(e.service, 'monotonic', lambda: 0.0)
    clock, stopped, lost = SimpleNamespace(now=100.0), [], []
    if fact == 'deadline':
        monkeypatch.setattr(nlp_processing, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    x.runner.cancellation_check = lambda: bool(stopped)
    valid, encode, encoded = x.runner.findings.valid_claim, v2.encode_record, []

    def encoding(record):
        encoded.append(True)
        if oversized:
            raise ValueError('record_limit')
        return encode(record)

    def reading(claim, **kwargs):
        value = valid(claim, **kwargs)
        if encoded and not lost:
            lost.append(fact)
            if fact == 'prepared':
                with e.service.gate:
                    e.service.available.pop(x.profile.identity_digest(), None)
            elif fact == 'stop':
                stopped.append(True)
            else:
                clock.now += 121
        return value
    monkeypatch.setattr(v2, 'encode_record', encoding)
    monkeypatch.setattr(x.runner.findings, 'valid_claim', reading)
    return encoded, lost


@pytest.mark.parametrize('fact', ['prepared', 'stop', 'deadline'])
def test_fact_lost_during_the_guards_claim_read_stops_the_seal(turn_sources, monkeypatch, fact):
    e, x = turn_sources
    encoded, lost = lose_during_claim_read(e, x, monkeypatch, fact)
    outcome = first_source(x)
    # The guard reads memory again after the claim's validity, so nothing is sealed.
    assert lost == [fact] and encoded == [True]
    assert not any(row['state'] == 'committed' for row in rows(x, 'knowledge_jobs'))
    assert outcome is False and not saved_records(x)
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()


@pytest.mark.parametrize('fact', ['prepared', 'stop', 'deadline'])
def test_fact_lost_during_the_guards_claim_read_stops_the_record_limit_outcome(turn_sources, monkeypatch, fact):
    e, x = turn_sources
    encoded, lost = lose_during_claim_read(e, x, monkeypatch, fact, oversized=True)
    outcome = first_source(x)
    # Neither store records the limit.
    assert lost == [fact] and encoded == [True]
    assert not any(row['state'] == 'failed' for row in rows(x, 'knowledge_jobs'))
    assert not any(row['terminal_reason'] for row in rows(x, 'text_analysis_intents'))
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state IN ('abandoned','running')").fetchone()
    assert outcome is False


def test_turn_common_deadline_and_global_contention(turn_sources,monkeypatch):
    from app.analytics import nlp_processing
    e,x = turn_sources
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(nlp_processing,'time',SimpleNamespace(monotonic=lambda:clock.now))
    claims = observe_claims(x,monkeypatch)
    calls = []
    def advance(name,request,*_):
        if name=='analyze':
            calls.append(request)
            clock.now += 20
    e.engine.hook = advance
    with execution_slot() as acquired:
        assert acquired and x.runner.process_batch(ACCOUNT) is False
    assert not e.engine.trace and not claims
    assert x.runner.process_batch(ACCOUNT)
    assert len(claims)==2 and len(calls)==4
    assert calls[2].deadline_ms <= 80_000 and calls[3].deadline_ms <= 60_000
    assert claims[1].expires_at-claims[0].expires_at <= -40


def test_turn_first_source_expiry_does_not_claim_it_again(turn_sources,monkeypatch):
    from app.analytics import nlp_processing
    e,x = turn_sources
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(nlp_processing,'time',SimpleNamespace(monotonic=lambda:clock.now))
    claims = observe_claims(x,monkeypatch)
    e.engine.hook = lambda name,*_:setattr(clock,'now',221.0) if name=='analyze' else None
    with pytest.raises(AssertionError):
        x.runner.process_batch(ACCOUNT)
    assert len(claims)==1 and not saved_records(x)


@pytest.mark.parametrize('retained',['joint','mentions'],indirect=True)
def test_turn_single_component_profiles_keep_one_preparation(turn_sources,monkeypatch):
    e,x = turn_sources
    claims = observe_claims(x,monkeypatch)
    assert x.runner.process_batch(ACCOUNT)
    assert len(saved_records(x))==2 and len(claims)==2
    assert names(e).count('prepare')==1 and names(e).count('open')==1
    assert all(len(record.tasks)==len(x.profile.bindings) for record in saved_records(x))


@pytest.mark.parametrize('replay',['first','all'])
def test_turn_replay_first_does_not_imply_prepared_component(turn_sources,monkeypatch,replay):
    e,x = turn_sources
    assert x.runner.process_batch(ACCOUNT,maximum=1 if replay=='first' else 2)
    records = saved_records(x)
    for record in records:
        x.runner.findings.retry(ACCOUNT,record.source.source_ref)
    e.engine.trace.clear()
    calls = []
    e.engine.hook = lambda name,request,*_:calls.append(request) if name=='analyze' else None
    if replay=='all':
        monkeypatch.setattr(e.service, 'ready', lambda *args, **kwargs: False)
    assert x.runner.process_batch(ACCOUNT)
    assert len(saved_records(x))==2
    if replay=='all':
        assert not e.engine.trace
    else:
        assert [x.profile.component(r.component_id).tasks[0].task for r in calls]==['concept_mentions','message_topics']
        assert names(e).count('open')==1


def test_turn_staged_replay_needs_no_worker(turn_sources,monkeypatch):
    e,x = turn_sources
    seal = x.owner.seal
    def stage(work,frame=None, **kwargs):
        with x.owner._fence('commit', **kwargs) as policy,x.repository.database.transaction(**kwargs) as db:
            x.repository.stage_member_in(db,work.attempt,0,frame,policy=policy)
        raise RuntimeError('after stage')
    monkeypatch.setattr(x.owner,'seal',stage)
    with pytest.raises(RuntimeError,match='after stage'):
        x.runner.process_batch(ACCOUNT)
    monkeypatch.setattr(x.owner,'seal',seal)
    x.f.clock.now += timedelta(seconds=121)
    e.engine.trace.clear()
    # The prepared component is gone, so the next source finds the execution not ready.
    e.service.available.pop(x.profile.identity_digest())
    assert x.runner.process_batch(ACCOUNT)
    assert not e.engine.trace and len(saved_records(x))==1



def test_turn_uses_existing_per_claim_fairness_and_database_barrier(turn_sources,monkeypatch):
    e,x = turn_sources
    store = x.runner.findings
    with x.f.stores.database.transaction() as db:
        refs = [row[0] for row in db.execute('SELECT source_ref FROM nlp_jobs ORDER BY source_ref')]
        db.execute("UPDATE nlp_jobs SET lane='live' WHERE source_ref=?",(refs[0],))
        db.execute("UPDATE nlp_jobs SET lane='backfill' WHERE source_ref=?",(refs[1],))
        db.execute('UPDATE nlp_accounts SET live_claims=2')
    original,lanes = store.claim,[]
    def claim(*args,**kwargs):
        value = original(*args,**kwargs)
        if value:
            with x.f.stores.database.read() as db:
                assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state='running'").fetchone()[0]==1
                lanes.append(db.execute('SELECT lane FROM nlp_jobs WHERE source_ref=?',(value.source_ref,)).fetchone()[0])
        return value
    monkeypatch.setattr(store,'claim',claim)
    assert x.runner.process_batch(ACCOUNT)
    assert lanes==['live','backfill']


def test_turn_competing_claim_between_sources_keeps_first_commit(turn_sources,monkeypatch):
    e,x = turn_sources
    original,calls,foreign = x.runner.findings.claim,[],[]
    def claim(*args,**kwargs):
        calls.append(True)
        if len(calls)==2:
            assert len(saved_records(x))==1
            foreign.append(original(*args,**kwargs))
        return original(*args,**kwargs)
    monkeypatch.setattr(x.runner.findings,'claim',claim)
    try:
        assert x.runner.process_batch(ACCOUNT)
        assert foreign[0] is not None and len(saved_records(x))==1
        assert names(e).count('analyze')==2
    finally:
        for owned in foreign:
            x.runner.findings.release(owned)


def test_turn_rechecks_authority_before_dispatching_second_source(turn_sources,monkeypatch):
    e,x = turn_sources
    def authorize(_):
        if saved_records(x):
            raise ValueError('synthetic_authority_refusal')
    x.runner.authorize = authorize
    with pytest.raises(ValueError,match='synthetic_authority_refusal'):
        x.runner.process_batch(ACCOUNT)
    # The first source's requests and commit only. A second claim, if taken, is released.
    assert names(e).count('analyze')==len(x.profile.components) and len(saved_records(x))==1
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()


def test_stop_after_the_scan_claims_no_source(turn_sources, monkeypatch):
    e, x = turn_sources
    claim_calls, _ = count_claims(x, monkeypatch)
    stopped, reconcile = [], x.runner.reconcile

    def scanned(*args, **kwargs):
        value = reconcile(*args, **kwargs)
        # The runtime stops once the scan has finished.
        stopped.append(True)
        return value
    monkeypatch.setattr(x.runner, 'reconcile', scanned)
    x.runner.cancellation_check = lambda: bool(stopped)
    outcome = first_source(x)
    # No findings write follows the stop.
    assert stopped and claim_calls == []
    assert outcome is False and 'open' not in names(e)


@pytest.mark.parametrize('loss', ['authorization', 'sign_out'])
def test_stale_next_source_after_authority_loss_keeps_its_inventory(turn_sources, monkeypatch, loss):
    e, x = turn_sources
    # No full run comes due, so the next source reads memory before its claim.
    monkeypatch.setattr(e.service, 'monotonic', lambda: 0.0)
    claim_calls, claims = count_claims(x, monkeypatch)
    with x.f.stores.database.read() as db:
        sources = {row[0]: row[1] for row in db.execute('SELECT source_ref,message_id FROM nlp_sources')}
    finish, refused = x.runner._finish_source, []

    def authorize(_):
        if refused:
            raise ValueError('synthetic_authority_refusal')
    x.runner.authorize = authorize

    def finished(*args):
        value = finish(*args)
        if value and len(claims) == 1:
            # The next source is edited and authority is lost before its claim.
            edit_source(x, next(message for ref, message in sources.items() if ref != claims[0].source_ref))
            if loss == 'sign_out':
                sign_out(x)
            else:
                refused.append(True)
        return value
    monkeypatch.setattr(x.runner, '_finish_source', finished)
    try:
        outcome = x.runner.process_batch(ACCOUNT)
    except ValueError as error:
        outcome = f'raised {error}'
    with x.f.stores.database.read() as db:
        kept = {row[0]: row[1] for row in db.execute('SELECT source_ref,message_id FROM nlp_sources')}
        running = db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()
    # The edited source keeps its inventory row. Its claim is taken and released, and nothing else is written.
    assert kept == sources
    assert str(outcome).startswith('raised') and len(sources) == len(claim_calls) == 2
    assert len(saved_records(x)) == 1 and not running


def test_turn_retains_typed_failures_without_breaking_scope(turn_sources,monkeypatch):
    import json
    from tests.test_nlp_processing_publication import ConformanceAdapter
    e,x = turn_sources
    original = ConformanceAdapter.__call__
    def typed_failure(self,request,cancelled):
        document = json.loads(original(self,request,cancelled))
        for result in document['items'][0]['tasks']:
            result['payload'].update(outcome='failed',reason='worker_failure',coverage={
                'source_codepoints':len(request.items[0].text),'examined':[],
                'excluded':[{'start':0,'end':len(request.items[0].text)}],'limits_reached':[]})
        return json.dumps(document).encode()
    monkeypatch.setattr(ConformanceAdapter,'__call__',typed_failure)
    assert x.runner.process_batch(ACCOUNT)
    assert len(saved_records(x))==2 and names(e).count('open')==1
    assert all(task.result.payload.outcome=='failed' for record in saved_records(x) for task in record.tasks)


def add_sources(x, count):
    from tests.continuous_analytics_fixture import advance, insert_message
    with x.f.repositories.database.transaction() as db:
        for i in range(count):
            insert_message(db, 'chat-0', f'added-{i}', x.f.clock.now-timedelta(days=1), i+2,
                           text=f'Original studio photo {i}')
        advance(db)


def count_claims(x, monkeypatch):
    """Record every claim call and return the claims that succeeded."""
    calls, claims, original = [], [], x.runner.findings.claim
    def claim(*args, **kwargs):
        calls.append(True)
        value = original(*args, **kwargs)
        if value is not None:
            claims.append(value)
        return value
    monkeypatch.setattr(x.runner.findings, 'claim', claim)
    return calls, claims


@pytest.mark.parametrize(('retained', 'expected'), [('mentions', 4), ('joint', 2), ('split', 2)], indirect=['retained'])
def test_extended_turn_keeps_each_source_independent(turn_sources, expected):
    e, x = turn_sources
    add_sources(x, 2)
    assert x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES)
    records = saved_records(x)
    assert len({record.source.source_ref for record in records}) == expected
    assert len(rows(x, 'knowledge_jobs')) == expected
    assert names(e).count('open') == names(e).count('close') == 1


@pytest.mark.parametrize('retained', ['mentions'], indirect=True)
def test_mention_turn_yields_before_another_claim(turn_sources, monkeypatch):
    from app.analytics import nlp_processing
    _, x = turn_sources
    monkeypatch.setattr(nlp_processing, 'NEXT_SOURCE_SECONDS', 0)
    assert x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES)
    assert len(saved_records(x)) == 1
    assert x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES)
    assert len(saved_records(x)) == 2
    with pytest.raises(ValueError, match='nlp_turn_limit'):
        x.runner.process_batch(ACCOUNT, maximum=252)


@pytest.mark.parametrize('retained', ['mentions'], indirect=True)
def test_mention_residence_admits_no_source_after_ninety_seconds(turn_sources, monkeypatch):
    from app.analytics import nlp_processing
    e, x = turn_sources
    add_sources(x, 4)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(nlp_processing, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    _, claims = count_claims(x, monkeypatch)
    e.engine.hook = lambda name, *_: setattr(clock, 'now', clock.now+30) if name == 'analyze' else None
    assert x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES)
    # Sources start at 0, 30 and 60 seconds. A fourth would start at 90.
    assert len(claims) == len(saved_records(x)) == 3 and clock.now == 190.0
    assert names(e).count('open') == names(e).count('close') == 1


@pytest.mark.parametrize('age', [89, 90, 91, 120])
@pytest.mark.parametrize('retained', ['mentions'], indirect=True)
def test_admission_callback_cannot_extend_claim_window(turn_sources, monkeypatch, age):
    from app.analytics import nlp_processing

    e, x = turn_sources
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(nlp_processing, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    calls, claims = count_claims(x, monkeypatch)

    def waiting():
        clock.now = 100.0 + age
        return len(claims) > 1

    assert x.runner.process_batch(ACCOUNT, maximum=3, yield_check=waiting)
    assert clock.now == 100.0 + age
    expected = 2 if age < 90 else 1
    assert len(calls) == len(claims) == expected
    assert names(e).count('analyze') == expected
    if expected == 2:
        assert claims[0].expires_at - claims[1].expires_at == age
    members = rows(x, 'knowledge_members')
    assert len(members) == len(rows(x, 'knowledge_contributions')) == expected
    with x.f.stores.database.read() as db:
        done = dict(db.execute("SELECT source_ref,record_digest FROM nlp_jobs WHERE state='done'"))
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()
    assert len(done) == expected
    for member in members:
        frame = bytes(member['document'])
        assert done[v2.read_record(frame).source.source_ref] == hashlib.sha256(frame).hexdigest()


@pytest.mark.parametrize('missing,blocked', [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize('expired', [False, True])
def test_cancel_reply_and_cleanup_preserve_the_worker_refusal(retained, monkeypatch, missing, blocked, expired):
    from app.nlp.engine_provider import ProcessEngineProvider
    from tests.test_nlp_child_transport import ChannelOwner, Launcher

    e = retained
    launcher = Launcher(e.profile, drained=not blocked)
    offset = 0

    def now():
        return time.monotonic() + offset

    def cancel():
        nonlocal offset
        if not launcher.owners or not launcher.owners[0].entered.is_set():
            return False
        if expired:
            offset = 121
        return True

    reply = ChannelOwner.reply

    def respond(owner, operation, payload):
        if operation == 'cancel':
            # The worker has already sent the analysis response.
            if missing:
                return
            time.sleep(.25)
        return reply(owner, operation, payload)

    start = launcher.open

    def launch(*args, **kwargs):
        owner = start(*args, **kwargs)
        owner.cancellable = True
        return owner

    monkeypatch.setattr(ChannelOwner, 'reply', respond)
    monkeypatch.setattr(launcher, 'open', launch)
    e.service.monotonic = now
    e.service.engine = ProcessEngineProvider(launcher, resource_policy=e.policy, monotonic=now)
    try:
        reason = 'nlp_deadline' if expired else 'nlp_cancelled'
        if blocked:
            reason = 'nlp_worker_not_drained'
        with pytest.raises(ValueError, match=f'^{reason}$'):
            with e.service.retain(e.profile) as execute:
                execute(request(e), cancel)
        owner, = launcher.owners
        assert owner.operations == ['bootstrap', 'handshake', 'prepare', 'analyze', 'cancel'] + (
            [] if missing else ['unload', 'close'])
        assert owner.graceful == (not missing)
        if blocked:
            assert not e.service.engine.drained(e.profile) and not e.service.close(0)
            assert any(op['kind'] == 'pin' and op['state'] == 'running' for op in e.persistence.operations())
            owner.allow_drain = True
            assert e.service.close()
        assert not owner.worker.is_alive() and e.service.engine.drained(e.profile)
        assert not any(op['kind'] == 'pin' and op['state'] == 'running' for op in e.persistence.operations())
    finally:
        for owner in launcher.owners:
            owner.allow_drain = True
            if not owner.worker.is_alive():
                owner.stdout.close()


@pytest.mark.parametrize('retained', ['mentions'], indirect=True)
def test_mention_residence_still_ends_at_the_turn_limit(turn_sources, monkeypatch):
    from app.analytics import nlp_processing
    e, x = turn_sources
    add_sources(x, 4)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(nlp_processing, 'time', SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(nlp_processing, 'NEXT_SOURCE_SECONDS', 1000)
    _, claims = count_claims(x, monkeypatch)
    calls = []
    def advance(name, request, *_):
        if name == 'analyze':
            calls.append(request)
            clock.now += 25
    e.engine.hook = advance
    with pytest.raises(AssertionError):
        x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES)
    # The fifth source starts with 20 of the 120 seconds left and is cancelled when they run out.
    assert len(calls) == len(claims) == 5 and calls[-1].deadline_ms <= 20_000
    assert len(saved_records(x)) == 4 and names(e)[-1] == 'close'


@pytest.mark.parametrize('condition', ['erasure', 'paused', 'profile', 'authority', 'licence',
                                       'stopping', 'unavailable', 'stop_requested'])
@pytest.mark.parametrize('retained', ['mentions'], indirect=True)
def test_mention_residence_ends_before_next_claim(turn_sources, monkeypatch, condition):
    from app.analytics.nlp_erasure import FindingsErasure
    from app.nlp.profiles import read_profile
    from tests.test_nlp_canonical_execution import ROOT
    e, x = turn_sources
    add_sources(x, 3)
    calls, _ = count_claims(x, monkeypatch)
    stop, refused, changed = [False], [False], []
    x.runner.cancellation_check = lambda: stop[0]

    def authorize(_):
        if refused[0]:
            raise ValueError('synthetic_authority_refusal')
    x.runner.authorize = authorize

    def change():
        if condition == 'erasure':
            FindingsErasure(x.f.source, x.f.stores.projections, clock=lambda: x.f.clock.now).step(
                ACCOUNT, x.f.source.read_identity(ACCOUNT).revision, account_wide=1)
        elif condition == 'paused':
            x.runner.findings.mode(ACCOUNT, 'paused')
        elif condition == 'profile':
            x.runner.findings.select(ACCOUNT, read_profile((ROOT/'shared/nlp/v2/fixtures/joint-profile.json').read_bytes()))
        elif condition == 'authority':
            refused[0] = True
        elif condition == 'licence':
            with x.auth.database.transaction() as db:
                db.execute("UPDATE text_analysis_authority_references SET state='revoked' WHERE reference_id=?",
                           (x.context.reference_id,))
        elif condition == 'stopping':
            e.service.stopping.set()
        elif condition == 'unavailable':
            e.service.blocked = True
        else:
            stop[0] = True

    finish = x.runner.findings.finish_claim

    def finished(*args, **kwargs):
        # A completed claim settles in the digest write, before the next admission.
        done = finish(*args, **kwargs)
        if done and not changed and len(saved_records(x)) == 3:
            changed.append(True)
            change()
        return done

    monkeypatch.setattr(x.runner.findings, 'finish_claim', finished)
    raised = {'authority': 'synthetic_authority_refusal', 'licence': 'text_analysis_reference_unavailable'}
    if condition in raised:
        with pytest.raises(ValueError, match=raised[condition]):
            x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES)
    else:
        assert x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES)
    # A fourth claim may be taken. It reaches no worker, commits nothing and is released.
    assert changed and len(calls) in (3, 4)
    assert names(e).count('analyze') == len(saved_records(x)) == 3
    assert sum(row['state'] == 'committed' for row in rows(x, 'knowledge_jobs')) == 3
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()
    assert names(e).count('open') == 1 and names(e)[-1] == 'close'


@pytest.mark.parametrize('failure', ['transport', 'authority', 'licence', 'cancel'])
@pytest.mark.parametrize('retained', ['mentions'], indirect=True)
def test_failed_later_source_leaves_earlier_sources_sealed(turn_sources, monkeypatch, failure):
    e, x = turn_sources
    add_sources(x, 3)
    _, claims = count_claims(x, monkeypatch)
    calls, failed = [], [False]
    x.runner.cancellation_check = lambda: failed[0] and failure == 'cancel'

    def fail(name, request, *_):
        if name == 'analyze':
            calls.append(request)
            if len(calls) == 4:
                failed[0] = True
                if failure == 'transport':
                    raise ValueError('nlp_transport_failure')
                if failure == 'authority':
                    sign_out(x)
                if failure == 'licence':
                    with x.auth.database.transaction() as db:
                        db.execute("UPDATE text_analysis_authority_references SET state='revoked' WHERE reference_id=?",
                                   (x.context.reference_id,))
    e.engine.hook = fail
    expected = {'transport': 'nlp_transport_failure', 'licence': 'text_analysis_reference_unavailable'}
    with pytest.raises(AssertionError if failure == 'cancel' else ValueError, match=expected.get(failure)):
        x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES)
    records = saved_records(x)
    assert len(calls) == len(claims) == 4 and len(records) == 3
    assert {record.source.source_ref for record in records} == {claim.source_ref for claim in claims[:3]}
    assert all(len(record.tasks) == len(x.profile.bindings) for record in records)
    assert sum(row['state'] == 'committed' for row in rows(x, 'knowledge_jobs')) == 3
    assert len(rows(x, 'knowledge_members')) == 3
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()
    assert names(e).count('open') == 1 and names(e)[-1] == 'close'


@pytest.mark.parametrize('retained', ['mentions'], indirect=True)
def test_waiting_turn_ends_mention_residence_before_next_claim(turn_sources, monkeypatch):
    e, x = turn_sources
    add_sources(x, 3)
    calls, claims = count_claims(x, monkeypatch)
    checks = []

    def waiting():
        # The other turn starts waiting while the second source runs.
        checks.append(len(calls))
        return len(checks) == 2
    assert x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES, yield_check=waiting)
    assert checks == [1, 2] and len(calls) == len(claims) == len(saved_records(x)) == 2
    assert len(rows(x, 'knowledge_jobs')) == 2
    assert names(e).count('open') == 1 and names(e)[-1] == 'close'


@pytest.mark.parametrize('checked', [False, True])
@pytest.mark.parametrize('retained', ['mentions'], indirect=True)
def test_mention_residence_without_waiting_turn_runs_as_before(turn_sources, monkeypatch, checked):
    e, x = turn_sources
    add_sources(x, 3)
    calls, claims = count_claims(x, monkeypatch)
    checks = []
    options = {'yield_check': lambda: checks.append(len(calls)) or False} if checked else {}
    assert x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES, **options)
    # Five sources, then a claim that finds none.
    assert len(calls) == 6 and len(claims) == len(saved_records(x)) == len(rows(x, 'knowledge_jobs')) == 5
    assert names(e).count('open') == names(e).count('close') == 1
    assert checks == ([1, 2, 3, 4, 5] if checked else [])


@pytest.mark.parametrize('retained', ['mentions'], indirect=True)
def test_yield_check_runs_once_per_later_claim_and_never_inside_a_source(turn_sources, monkeypatch):
    e, x = turn_sources
    add_sources(x, 2)
    calls, _ = count_claims(x, monkeypatch)
    inside, checks, polled = [False], [], []
    source_cancelled = x.runner._source_cancelled

    def observed(*args, **kwargs):
        polled.append(kwargs.get('polled', False))
        return source_cancelled(*args, **kwargs)
    monkeypatch.setattr(x.runner, '_source_cancelled', observed)

    def analyze(name, request, args, kwargs):
        if name == 'analyze':
            inside[0] = True
            # The reply wait polls the source check. A full check precedes each submission.
            assert not any(args[0].poll() for _ in range(3)) and not args[0]()
            inside[0] = False
    e.engine.hook = analyze

    def waiting():
        checks.append((len(calls), inside[0]))
        return False
    assert x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES, yield_check=waiting)
    assert len(calls) == 5 and len(saved_records(x)) == 4 and True in polled
    assert checks == [(1, False), (2, False), (3, False), (4, False)]


class Ticks:
    """Monotonic test time in whole milliseconds. Only held waits advance it."""
    def __init__(self):
        self.ms = 0

    def __call__(self):
        return self.ms / 1000


class Source:
    """A source check that records each full run and cheap read with its time and child wait."""
    def __init__(self, clock):
        self.clock, self.full, self.cheap = clock, [], []
        self.flag = self.stopped = self.raises = False

    @staticmethod
    def _wait():
        frame = sys._getframe(2)
        while frame is not None:
            if frame.f_code.co_name == '_rpc' and frame.f_code.co_filename.endswith('child_client.py'):
                return frame.f_locals['operation']
            frame = frame.f_back
        return None

    def __call__(self):
        self.full.append((self.clock.ms, self._wait()))
        if self.raises:
            raise ValueError('synthetic_revocation')
        return self.flag or self.stopped

    def poll(self):
        self.cheap.append((self.clock.ms, self._wait()))
        return self.flag


class HeldReply:
    """Each timed-out wait for one operation takes 20 ms of test time until its reply is due.

    A cancel frame waits for its acknowledgement so the scope can unload afterwards.
    """
    def __init__(self, monkeypatch, clock, *, operation='analyze', due_ms=3000, during=None):
        from app.nlp.child_client import ChildClient
        self.cancelled_at = None
        original, held = ChildClient._submit, self

        def submit(client, name, request, validate, *, closing=False):
            pending = original(client, name, request, validate, closing=closing)
            if name == 'cancel':
                held.cancelled_at = clock.ms if held.cancelled_at is None else held.cancelled_at
                assert pending.event.wait(5)
            elif name == operation:
                # The writer takes the item before the caller waits, so no queued wait adds a memory read.
                taken = time.monotonic() + 5
                while pending.state == 'queued' and time.monotonic() < taken:
                    time.sleep(.001)
                due, event = clock.ms + due_ms, pending.event

                class Event:
                    def is_set(self):
                        return event.is_set()

                    def set(self):
                        event.set()

                    def wait(self, timeout=None):
                        step = round(timeout * 1000)
                        if held.cancelled_at is None and clock.ms + step < due:
                            clock.ms += step
                            if during is not None:
                                during(clock.ms)
                            return False
                        if held.cancelled_at is None:
                            clock.ms = due
                        return event.wait(5)
                pending.event = Event()
            return pending
        monkeypatch.setattr(ChildClient, '_submit', submit)


def frames():
    found, frame = set(), sys._getframe(1)
    while frame is not None:
        found.add((os.path.basename(frame.f_code.co_filename), frame.f_code.co_name, frame.f_lineno))
        frame = frame.f_back
    return found


def lines_of(function, text):
    source, start = inspect.getsourcelines(function)
    return [start + index for index, line in enumerate(source) if line.strip() == text]


@pytest.fixture
def channel(tmp_path, request, monkeypatch):
    """Retained dependencies over a real provider and child client with an invented channel owner."""
    from app.nlp import artifact_store
    from app.nlp.engine_provider import ProcessEngineProvider
    from tests.test_nlp_artifact_store import example
    from tests.test_nlp_child_transport import Launcher
    def larger(kind):
        # The weights member becomes 600 bytes, with room to stage it.
        import json
        from app.nlp.profiles import read_profile
        with monkeypatch.context() as patch:
            patch.setattr(artifact_store, 'CHUNK_BYTES', 587)
            profile, payloads = example(kind, large=True)
        document = profile.model_dump(mode='json')
        document['resources'].update(temporary_bytes=8192, installed_bytes=4096)
        return read_profile(json.dumps(document)), payloads

    def mentions(kind):
        # The concept mentions subset of the joint profile, as the retained fixture builds it.
        import json
        from app.nlp.profiles import read_profile
        profile, payloads = example(kind)
        document = profile.model_dump(mode='json')
        document.update(schema_version='nlp-profile.v3', revision='mentions')
        document['bindings'] = [b for b in document['bindings'] if b['task'] == 'concept_mentions']
        component = document['components'][0]
        component['tasks'] = [t for t in component['tasks'] if t['task'] == 'concept_mentions']
        component['executed_labels'] = [l for l in component['executed_labels'] if l['task'] == 'concept_mentions']
        return read_profile(json.dumps(document)), payloads

    factory = {'larger': larger, 'mentions': mentions}.get(getattr(request, 'param', None))
    e = Environment(tmp_path/'dependencies', profile_factory=factory)
    e.selected()
    e.ticks, e.launcher = Ticks(), Launcher(e.profile)
    e.service.engine = ProcessEngineProvider(e.launcher, resource_policy=e.policy, monotonic=e.ticks)
    e.service.monotonic = e.ticks
    try:
        yield e
    finally:
        e.service.monotonic = e.service.engine.monotonic = time.monotonic
        assert e.service.close()
        for owner in e.launcher.owners:
            owner.stdout.close()
        cleanup(e.fixture)


@pytest.fixture
def channel_sources(channel, execution):
    from tests.continuous_analytics_fixture import insert_message, advance
    e = channel
    x = execution('joint', modify=lambda _: e.profile)
    with x.f.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'second', x.f.clock.now-timedelta(days=2), 1, text='Second invented photo')
        advance(db)
    e.service.source, e.service.findings = x.f.source, x.runner.findings
    x.runner.dependencies = e.service
    x.runner.reconcile(ACCOUNT)
    return e, x


@pytest.mark.parametrize('operation', ['analyze', 'prepare'])
def test_three_second_wait_runs_full_source_check_at_most_four_times(channel, monkeypatch, operation):
    e = channel
    source = Source(e.ticks)
    HeldReply(monkeypatch, e.ticks, operation=operation, due_ms=3000)
    with e.service.retain(e.profile) as execute:
        execute(request(e), source)
    waited = [ms for ms, wait in source.full if wait == operation]
    assert len(waited) <= 4, len(waited)
    assert waited == [0, 1000, 2000, 3000]
    # The admission's full run is followed by one memory read for a stop that arrived while it ran.
    assert len([ms for ms, wait in source.cheap if wait == operation]) == 148
    assert (execute.rechecks.full_runs, execute.rechecks.cheap_reads) == (len(source.full), len(source.cheap))


@pytest.mark.parametrize('channel', ['larger'], indirect=True)
def test_file_verification_runs_full_source_check_at_most_twice(channel, monkeypatch):
    from app.nlp import artifact_store
    e = channel
    monkeypatch.setattr(artifact_store, 'CHUNK_BYTES', 1)
    source, polls, window = Source(e.ticks), [], {}
    poll, reopen, opened = e.artifacts._poll, e.artifacts.reopen, e.service.engine.open

    def counted(*args, **kwargs):
        polls.append(e.ticks.ms)
        return poll(*args, **kwargs)

    def observed(*args, **kwargs):
        before = len(source.full)
        try:
            return reopen(*args, **kwargs)
        finally:
            window['verify'] = len(source.full) - before

    @contextmanager
    def held(*args, **kwargs):
        before = len(source.full)
        with opened(*args, **kwargs) as session:
            window['start'] = len(source.full) - before
            yield session

    monkeypatch.setattr(e.artifacts, '_poll', counted)
    monkeypatch.setattr(e.artifacts, 'reopen', observed)
    monkeypatch.setattr(e.service.engine, 'open', held)
    with e.service.retain(e.profile) as execute:
        execute(request(e), source)
    assert len(polls) >= 700 and polls[-1] - polls[0] < 1000
    assert window['verify'] <= 2, window['verify']
    assert window['start'] <= 2, window['start']


@pytest.mark.parametrize('flag', ['source', 'service'])
def test_stop_flag_set_during_wait_is_seen_on_next_pass(channel, monkeypatch, flag):
    e = channel
    source, seen = Source(e.ticks), {}

    def during(ms):
        if ms == 500:
            seen['set'] = ms
            if flag == 'source':
                source.flag = True
            else:
                e.service.stopping.set()

    held = HeldReply(monkeypatch, e.ticks, during=during)
    with e.service.retain(e.profile) as execute:
        with pytest.raises(ValueError, match='nlp_cancelled'):
            execute(request(e), source)
    assert held.cancelled_at == seen['set'] == 500
    assert e.launcher.owners[0].operations.count('cancel') == 1


@pytest.mark.parametrize('revocation', ['stopped', 'raises'])
def test_revocation_during_wait_is_seen_within_one_second_and_cancels(channel, monkeypatch, revocation):
    e = channel
    source, revoked = Source(e.ticks), {}

    def during(ms):
        if ms == 1020:
            revoked['at'] = ms
            setattr(source, revocation, True)

    held = HeldReply(monkeypatch, e.ticks, during=during)
    with e.service.retain(e.profile) as execute:
        with pytest.raises(ValueError, match='nlp_cancelled'):
            execute(request(e), source)
    assert held.cancelled_at is not None and held.cancelled_at - revoked['at'] <= 1000
    assert e.launcher.owners[0].operations.count('cancel') == 1


def test_runner_stop_flag_set_during_wait_is_seen_on_next_pass(channel_sources, monkeypatch):
    e, x = channel_sources
    stop, seen = [False], {}
    x.runner.cancellation_check = lambda: stop[0]

    def during(ms):
        if ms == 500:
            stop[0], seen['set'] = True, ms

    held = HeldReply(monkeypatch, e.ticks, during=during)
    with pytest.raises(ValueError, match='nlp_cancelled'):
        x.runner.process_batch(ACCOUNT)
    assert held.cancelled_at == seen['set'] == 500
    assert not saved_records(x)


def admitted_operation():
    """The channel operation whose writer admission runs on this stack, if any."""
    frame = sys._getframe(1)
    while frame is not None:
        if frame.f_code.co_name == '_admission' and frame.f_code.co_filename.endswith('child_client.py'):
            return frame.f_back.f_locals.get('operation')
        frame = frame.f_back
    return None


@pytest.mark.parametrize('channel', [None, 'mentions'], indirect=True)
def test_counts_full_checks_claims_and_authorizations_per_source(channel_sources, monkeypatch):
    """The one place that counts claims, authorizations and full source checks of a residence."""
    e, x = channel_sources
    # A mention-only residence runs past the two sources where other profiles stop.
    count = 5 if [b.task for b in x.profile.bindings] == ['concept_mentions'] else 2
    if count > 2:
        add_sources(x, count-2)
    claim_calls, claims = count_claims(x, monkeypatch)
    calls, authorized, states = [], [], {}
    original, authorize = x.runner._source_cancelled, x.runner.authorize

    def recorded(account_id, profile, pending, *, polled=False):
        calls.append((polled, pending.claim.source_ref, admitted_operation()))
        states[pending.claim.source_ref] = pending.cancellation
        return original(account_id, profile, pending, polled=polled)

    def recorded_authorize(account_id):
        authorized.append(True)
        return authorize(account_id)

    monkeypatch.setattr(x.runner, '_source_cancelled', recorded)
    x.runner.authorize = recorded_authorize
    HeldReply(monkeypatch, e.ticks, due_ms=100)
    assert x.runner.process_batch(ACCOUNT, maximum=MENTION_RESIDENCE_SOURCES if count > 2 else 2)
    assert e.ticks.ms == 100*count and len(saved_records(x)) == count
    refs = list(dict.fromkeys(ref for _, ref, _ in calls))
    assert len(refs) == len(claims) == count
    # A residence with room for more sources looks for one more and finds none.
    assert len(claim_calls) == count + (count > 2)
    full = {ref: [site for polled, owner, site in calls if owner == ref and not polled] for ref in refs}
    # The first source starts the worker session and prepares its component after a full run each.
    assert full[refs[0]] == [None, 'prepare', 'analyze']
    # Each later source runs one full check, at the writer's admission of its model call.
    assert all(full[ref] == ['analyze'] for ref in refs[1:])
    for ref in refs:
        assert states[ref].full_runs == len(full[ref])
        assert states[ref].cheap_reads == sum(polled for polled, owner, _ in calls if owner == ref) > 0
    # The turn and its scan authorize once each, and each full run once.
    assert len(authorized) == 2 + sum(map(len, full.values())) == count + 4


@pytest.mark.parametrize('withdrawal', ['authority', 'readiness'])
def test_reply_after_withdrawal_during_wait_is_refused_and_nothing_sealed(channel_sources, monkeypatch, withdrawal):
    e, x = channel_sources

    def during(ms):
        if ms == 200:
            if withdrawal == 'readiness':
                e.service.learn(e.catalog(sequence=2, withdrawals=[e.profile.identity_digest()]))
            else:
                sign_out(x)

    held = HeldReply(monkeypatch, e.ticks, due_ms=500, during=during)
    # The memory poll sees the withdrawal. The sign-out is the seal's to refuse.
    with pytest.raises(ValueError, match='nlp_cancelled' if withdrawal == 'readiness' else None):
        x.runner.process_batch(ACCOUNT)
    assert (held.cancelled_at is not None) is (withdrawal == 'readiness')
    assert not saved_records(x)
    assert not any(row['state'] == 'committed' for row in rows(x, 'knowledge_jobs'))
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()


def test_dispatch_without_source_callback_runs_as_before(channel):
    e = channel
    with e.service.retain(e.profile) as execute:
        assert execute(request(e), None)
    assert e.launcher.owners[0].operations.count('analyze') == 1


def test_callback_without_poll_reaches_reply_wait_unchanged(channel, monkeypatch):
    e = channel
    passes = []

    def plain():
        passes.append(e.ticks.ms)
        return False

    def during(ms):
        if ms == 40:
            e.service.blocked = True

    HeldReply(monkeypatch, e.ticks, due_ms=100, during=during)
    with e.service.retain(e.profile) as execute:
        with pytest.raises(ValueError, match='nlp_dependency_unavailable'):
            execute(request(e), plain)
        e.service.blocked = False
    assert [ms for ms in passes if 0 < ms < 100] == [20, 40, 60, 80]
    assert 'cancel' not in e.launcher.owners[0].operations
