"""Synthetic adapters through canonical execution and disposable replay."""
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics.nlp_canonical_execution import CanonicalFindingsExecution
from app.analytics.nlp_contribution_replay import replay_contribution
from app.analytics.nlp_contribution_sources import ContributionSourceGuard
from app.analytics.nlp_processing import FindingsRunner
from app.analytics.factory import create_analytics_stores
from app.models.text_analysis_jobs import EnrollmentIntent, ExecutionParameters
from app.models.knowledge_contributions import AttemptToken
from app.nlp.profiles import artifact_closure_digest, canonical_bytes, read_profile
from app.persistence.contributions import ContributionRepository
from app.persistence.text_analysis_authority import FixtureTextAnalysisLifecycle, TextAnalysisCurrentEvidence, trust_digest
from app.persistence.text_analysis_jobs import TextAnalysisJobStore
from app.security.runtime_policy import AuthContext
from app.security.text_analysis_policy import encode_run_context
from tests.continuous_analytics_fixture import ACCOUNT, advance, cleanup, insert_message, make_fixture
from tests.test_history_kind_adoption import synthetic_kind
from tests.test_nlp_processing_publication import ConformanceAdapter
from tests.test_text_analysis_execution_authority import basis as authority_basis

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def execution(tmp_path,authority_basis):
    resources = []
    def make(kind='joint', *, modify=None, fixture_only=True):
        f = make_fixture(tmp_path/kind,conversations=1,messages=1)
        resources.append(f)
        profile = read_profile((ROOT/f'shared/nlp/v2/fixtures/{kind}-profile.json').read_bytes())
        if modify is not None:
            profile = modify(profile)
        auth,authority,_,ref,context,original_policy,evidence,_ = authority_basis
        closure = artifact_closure_digest(tuple(a for a in profile.artifacts if a.role in ('weights','tokenizer','configuration')))
        context = replace(context,creator_account_id=ACCOUNT,algorithm_profile_sha256=profile.identity_digest(),
            algorithm_artifacts_sha256=closure)
        policy = replace(auth.build_runtime_policy(AuthContext('person',ACCOUNT,'creator')),
            identity_authority=original_policy.identity_authority,text_analysis_authority=ref)
        with auth.database.transaction() as db:
            db.execute("INSERT OR REPLACE INTO nlp_dependency_profiles VALUES(?,?,?,'available')",
                (profile.identity_digest(),canonical_bytes(profile),closure))
        evidence = replace(evidence,authorization_epoch=policy.authorization_epoch.value,
            context_sha256=hashlib.sha256(encode_run_context(context)).hexdigest())
        repository = ContributionRepository(f.repositories.database,source_guard=ContributionSourceGuard(),
            clock=lambda:f.clock.now.timestamp())
        jobs = TextAnalysisJobStore(repository)
        parameters = ExecutionParameters(parameter_sha256='1'*64,algorithm_profile_sha256=profile.identity_digest(),
            policy_identity_sha256=context.policy_identity_sha256,algorithm_artifacts_sha256=closure,
            model_or_rules_identity_sha256='2'*64)
        with repository.database.transaction() as db:
            enrollment = jobs.enroll_in(db,EnrollmentIntent(external_key=str(uuid4()),
                run_context=encode_run_context(context),parameters=parameters),policy=policy)
        lifecycle = FixtureTextAnalysisLifecycle(auth.database,repository.database)
        owner_args = dict(enrollment_id=enrollment.enrollment_id,identity_policy=policy,current_evidence=evidence,
            lifecycle=lifecycle,fixture_only=fixture_only)
        owner = CanonicalFindingsExecution(repository,authority,**owner_args)
        adapter = ConformanceAdapter(profile)
        runner = FindingsRunner(f.source,f.stores.projections,authorize=lambda account:None,
            execution_ready=lambda p:True,adapter=adapter,clock=lambda:f.clock.now,
            lease_clock=lambda:f.clock.now.timestamp(),canonical_execution=owner)
        runner.findings.select(ACCOUNT,profile)
        return SimpleNamespace(f=f,auth=auth,authority=authority,policy=policy,evidence=evidence,context=context,
            repository=repository,jobs=jobs,enrollment=enrollment,owner=owner,owner_args=owner_args,
            runner=runner,adapter=adapter,profile=profile)
    yield make
    for resource in resources:
        cleanup(resource)


def rows(x,table):
    with x.repository.database.read() as db:
        return [dict(row) for row in db.execute(f'SELECT * FROM {table}')]


def test_licensed_worker_and_saved_record_require_eligible_message(execution):
    x = execution()
    text = 'What does the video cost?'
    with x.repository.database.transaction() as db:
        db.execute('UPDATE account_messages SET text=?, event_kind_json=? WHERE creator_account_id=?',
                   (text, json.dumps(synthetic_kind()), ACCOUNT))
        insert_message(db, 'chat-0', 'notice', x.f.clock.now, text=text)
        db.execute('UPDATE account_messages SET event_kind_json=? WHERE creator_account_id=? AND message_id=?',
                   (json.dumps(synthetic_kind('non_message_event')), ACCOUNT, 'notice'))
        advance(db)
    assert x.runner.process_one(ACCOUNT)
    assert not x.runner.process_one(ACCOUNT)
    assert [r.items[0].text for r in x.adapter.requests] == [text]
    assert [s['message_id'] for s in rows(x, 'knowledge_sources')] == ['m-0-0']
    contribution = rows(x, 'knowledge_contributions')[0]['contribution_id']
    assert x.repository.export_document(contribution, policy=x.policy)
    with x.repository.database.transaction() as db:
        db.execute('UPDATE account_messages SET event_kind_json=? WHERE creator_account_id=? AND message_id=?',
                   (json.dumps(synthetic_kind('non_message_event')), ACCOUNT, 'm-0-0'))
        advance(db)
    assert rows(x, 'knowledge_contributions') == []
    assert rows(x, 'knowledge_jobs') == []
    assert len(rows(x, 'knowledge_retired_intents')) == 1
    assert rows(x, 'text_analysis_intents')[0]['state'] == 'result_deleted'
    with pytest.raises(ValueError, match='knowledge_contribution_unavailable'):
        x.repository.export_document(contribution, policy=x.policy)
    with pytest.raises(ValueError, match='knowledge_contribution_unavailable'):
        replay_contribution(x.repository, x.runner.findings, contribution, policy=x.policy, limit=1)


def test_canonical_literals_publish_exact_unicode_and_paused_reads_do_not_execute(execution):
    from app.analytics.query_runtime import QuestionResources
    from app.models.nlp_literals import LiteralFindingsRequest
    from tests.test_nlp_literal_publication import LiteralAdapter, TEXT

    x = execution()
    with x.repository.database.transaction() as db:
        db.execute('UPDATE account_messages SET text=?', (TEXT,))
        advance(db)
    adapter = LiteralAdapter(x.profile)
    x.runner.adapter = adapter
    assert x.runner.process_one(ACCOUNT)
    originals = rows(x, 'knowledge_members')
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db, x.enrollment.enrollment_id, 'paused', policy=x.policy)
    x.runner.findings.mode(ACCOUNT, 'paused')
    run = x.runner.publish_pending(ACCOUNT)
    resources = QuestionResources(x.f.source, x.f.pipeline, clock=lambda:x.f.clock.now)
    request = LiteralFindingsRequest(expected_generation=run.artifact.projection.projection_generation,
        expected_projection_digest=run.artifact.projection.projection_digest)
    x.runner.execution_ready = lambda profile:pytest.fail('Saved read checked execution readiness')
    x.runner.adapter = lambda *args, **kwargs:pytest.fail('Saved read requested inference')
    first = resources.literal_findings(x.policy, request)
    assert first.availability == 'available'
    assert first.evidence_page.total == 3
    assert {row.literal_key for row in first.row_page.items} == {'caf\u00e9', 'Caf\u00e9'}
    assert next(row for row in first.row_page.items if row.literal_key == 'caf\u00e9').occurrences == 2
    spans = set()
    for item in first.evidence_page.items:
        resolved = resources.resolve(x.policy, item.reference)
        span = item.reference.span
        spans.add((span.start, span.end))
        assert resolved.text == TEXT
        assert TEXT[span.start:span.end] in ('cafe\u0301', 'caf\u00e9', 'Caf\u00e9')
        assert (resolved.browser_span.start, resolved.browser_span.end) == (span.start+1, span.end+1)
    assert len(spans) == 3
    assert resources.literal_findings(x.policy, request) == first
    assert len(adapter.requests) == 1
    assert rows(x, 'knowledge_members') == originals


def test_idempotent_canonical_replay_repairs_missing_literals_and_notifies(execution):
    x = execution()
    assert x.runner.process_one(ACCOUNT)
    x.runner.publish_pending(ACCOUNT)
    before = x.runner.findings.state(ACCOUNT)
    originals = rows(x, 'knowledge_members')
    with x.runner.findings.database.transaction() as db:
        db.execute('DELETE FROM nlp_literal_derivations')
    result = replay_contribution(x.repository, x.runner.findings,
        rows(x, 'knowledge_contributions')[0]['contribution_id'], policy=x.policy, limit=1)
    after = x.runner.findings.state(ACCOUNT)
    assert result['imported'] == 0 and result['complete']
    assert after['completion_revision'] == before['completion_revision']
    assert after['notification_revision'] == before['notification_revision']+1
    assert x.runner.publish_pending(ACCOUNT).changed
    with x.runner.findings.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_literal_derivations').fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM nlp_literal_publications WHERE state='sealed'").fetchone()[0] >= 1
    assert rows(x, 'knowledge_members') == originals
    assert len(x.adapter.requests) == 1


def test_interrupted_literal_capture_rolls_back_replay_and_resumes_without_inference(execution, monkeypatch):
    from app.analytics import nlp_contribution_replay as replay
    from app.analytics.query_execution import QuestionCancelled

    x = execution()
    original = replay.capture_record
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise QuestionCancelled()
    monkeypatch.setattr(replay, 'capture_record', interrupted)
    with pytest.raises(QuestionCancelled):
        x.runner.process_one(ACCOUNT)
    assert rows(x, 'knowledge_jobs')[0]['state'] == 'committed'
    with x.runner.findings.database.read() as db:
        for table in ('nlp_records', 'nlp_record_origins', 'nlp_literal_derivations'):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
    monkeypatch.setattr(replay, 'capture_record', original)
    x.runner.execution_ready = lambda profile:False
    assert x.runner.process_one(ACCOUNT)
    assert len(x.adapter.requests) == 1
    with x.runner.findings.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_literal_derivations').fetchone()[0] == 1


def test_literal_capacity_preserves_canonical_import_and_ordinary_publication(execution, monkeypatch):
    from app.analytics import nlp_literals as literals
    from app.analytics.nlp_findings_store import FrozenFindings
    from app.analytics.opaque_refs import account_ref

    x = execution()
    monkeypatch.setattr(literals, 'MAX_BYTES', 0)
    assert x.runner.process_one(ACCOUNT)
    run = x.runner.publish_pending(ACCOUNT)
    assert run.changed
    before = x.runner.findings.state(ACCOUNT)
    with x.runner.findings.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_records').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM nlp_record_origins').fetchone()[0] == 1
        snapshot = db.execute('SELECT snapshot_id FROM nlp_generation_refs WHERE generation_id=?',
            (x.runner.findings.database.active_generation(ACCOUNT).generation_id,)).fetchone()[0]
        with pytest.raises(literals.LiteralUnavailable):
            literals.checked_publication(db, FrozenFindings(account_ref(ACCOUNT), snapshot))
    result = replay_contribution(x.repository, x.runner.findings,
        rows(x, 'knowledge_contributions')[0]['contribution_id'], policy=x.policy, limit=1)
    assert result['imported'] == 0 and result['complete']
    after = x.runner.findings.state(ACCOUNT)
    assert after['notification_revision'] == before['notification_revision']
    assert x.runner.publish_pending(ACCOUNT) is None
    assert len(x.adapter.requests) == 1


def test_topics_only_replay_skips_literal_source_and_capture_work(execution, monkeypatch):
    from app.analytics import nlp_contribution_replay as replay
    from app.nlp.profiles import SubsetAnalysisProfile

    def topics(profile):
        return SubsetAnalysisProfile(**dict(profile.model_dump(), schema_version='nlp-profile.v3',
            bindings=tuple(binding for binding in profile.bindings if binding.task == 'message_topics'),
            components=tuple(component.model_copy(update={
                'tasks':tuple(task for task in component.tasks if task.task == 'message_topics'),
                'executed_labels':tuple(label for label in component.executed_labels if label.task == 'message_topics')})
                for component in profile.components)))
    x = execution(modify=topics)
    monkeypatch.setattr(replay, 'capture_record', lambda *a, **k:pytest.fail('Undeclared literal task'))
    monkeypatch.setattr(replay, 'validate_source_bound_record', lambda *a, **k:pytest.fail('Extra source validation'))
    assert x.runner.process_one(ACCOUNT)
    with x.runner.findings.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_records').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM nlp_literal_derivations').fetchone()[0] == 0


@pytest.mark.parametrize('change', ['delete', 'change'])
def test_canonical_literal_repair_refuses_erased_or_changed_source(execution, change):
    from app.persistence.retention import CreatorVaultRetention

    x = execution()
    assert x.runner.process_one(ACCOUNT)
    contribution = rows(x, 'knowledge_contributions')[0]['contribution_id']
    with x.runner.findings.database.transaction() as db:
        db.execute('DELETE FROM nlp_literal_derivations')
    if change == 'delete':
        CreatorVaultRetention(x.repository.database, clock=lambda:x.f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    else:
        with x.repository.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='changed',content_hash='changed' WHERE creator_account_id=?", (ACCOUNT,))
    with pytest.raises(ValueError, match='knowledge_(contribution_unavailable|source_changed)'):
        replay_contribution(x.repository, x.runner.findings, contribution, policy=x.policy, limit=1)
    with x.runner.findings.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_literal_derivations').fetchone()[0] == 0
    assert len(x.adapter.requests) == 1


def test_new_child_preparation_composes_module_from_baseline_identity(execution):
    x=execution()
    baseline=replace(x.policy,text_analysis_authority=None)
    x.runner.canonical_execution=CanonicalFindingsExecution(x.repository,x.authority,
        **dict(x.owner_args,identity_policy=baseline))
    assert x.runner.process_one(ACCOUNT)
    assert rows(x,'knowledge_jobs')[0]['state'] == 'committed'


@pytest.mark.parametrize('target',['current','different','retired'])
def test_retained_anchor_checks_exact_frozen_record_current_enrollment(execution,target):
    x=execution()
    assert x.runner.process_one(ACCOUNT)
    frozen=x.runner.frozen_pipeline(ACCOUNT).nlp_findings
    enrollment=x.enrollment.enrollment_id
    with x.repository.database.transaction() as db:
        if target == 'different':
            x.jobs.set_enrollment_mode_in(db,enrollment,'retired',policy=x.policy)
            enrollment=x.jobs.enroll_in(db,EnrollmentIntent(external_key=str(uuid4()),
                run_context=encode_run_context(x.context),parameters=x.owner.parameters),policy=x.policy).enrollment_id
        if target == 'retired':
            x.jobs.set_enrollment_mode_in(db,enrollment,'retired',policy=x.policy)
        else:
            db.execute('INSERT INTO text_analysis_account_current VALUES(?,?,?,?,?)',
                (x.context.installation_id,ACCOUNT,x.context.principal_id,1,enrollment))
    assert x.owner.retained_anchor(x.runner.findings,frozen) is (target == 'current')


def test_terminal_receipt_and_disposable_counter_are_not_retained_anchors(execution):
    def bounded(profile):
        return profile.model_copy(update={'components':tuple(c.model_copy(update={'max_source_codepoints':1}) for c in profile.components)})
    x=execution(modify=bounded)
    assert x.runner.process_one(ACCOUNT)
    assert rows(x,'text_analysis_intents')[0]['terminal_reason'] == 'unsupported_input'
    assert not rows(x,'knowledge_members') and not rows(x,'knowledge_contributions')
    with x.repository.database.transaction() as db:
        db.execute('INSERT INTO text_analysis_account_current VALUES(?,?,?,?,?)',
            (x.context.installation_id,ACCOUNT,x.context.principal_id,1,x.enrollment.enrollment_id))
    with x.runner.findings.database.transaction() as db:
        db.execute('UPDATE nlp_accounts SET completion_revision=1')
    frozen=x.runner.frozen_pipeline(ACCOUNT).nlp_findings
    assert x.runner.findings.state(ACCOUNT)['completion_revision'] == 1
    assert not x.owner.retained_anchor(x.runner.findings,frozen)


@pytest.mark.parametrize('change',['delete','change'])
def test_retained_anchor_refuses_erased_or_changed_source_origin(execution,change):
    from app.persistence.retention import CreatorVaultRetention
    x=execution()
    assert x.runner.process_one(ACCOUNT)
    frozen=x.runner.frozen_pipeline(ACCOUNT).nlp_findings
    with x.repository.database.transaction() as db:
        db.execute('INSERT INTO text_analysis_account_current VALUES(?,?,?,?,?)',
            (x.context.installation_id,ACCOUNT,x.context.principal_id,1,x.enrollment.enrollment_id))
    if change == 'delete':
        CreatorVaultRetention(x.repository.database,clock=lambda:x.f.clock.now).delete_message(ACCOUNT,'m-0-0')
    else:
        with x.repository.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='changed',content_hash='changed' WHERE creator_account_id=? AND message_id='m-0-0'",(ACCOUNT,))
    with pytest.raises(ValueError,match='origin_retired'):
        x.owner.retained_anchor(x.runner.findings,frozen)


@pytest.mark.parametrize('kind',['joint','split'])
def test_actual_runner_seals_before_origin_bound_projection_and_holds_no_worker_transaction(execution,kind,monkeypatch):
    x = execution(kind)
    def before():
        assert rows(x,'knowledge_jobs')[0]['state'] == 'running'
        assert not rows(x,'knowledge_contributions')
        for database in (x.auth.database,x.repository.database):
            with database.read() as db:
                db.execute('PRAGMA busy_timeout=1')
                db.execute('BEGIN IMMEDIATE')
    x.adapter.before = before
    monkeypatch.setattr(x.runner.findings,'complete',lambda *a,**k:pytest.fail('disposable completion'))
    assert x.runner.process_one(ACCOUNT)
    assert len(x.adapter.requests) == len(x.profile.components)
    assert rows(x,'knowledge_jobs')[0]['state'] == 'committed'
    canonical = rows(x,'knowledge_members')[0]['document']
    with x.f.stores.projections.database.read() as db:
        assert bytes(db.execute('SELECT document FROM nlp_records').fetchone()[0]) == canonical
        assert db.execute('SELECT count(*) FROM nlp_record_origins').fetchone()[0] == 1


def test_seal_crash_and_projection_loss_replay_without_dependencies_or_inference(execution,monkeypatch):
    x = execution()
    monkeypatch.setattr(x.owner,'replay',lambda *a:(_ for _ in ()).throw(RuntimeError('after seal')))
    with pytest.raises(RuntimeError,match='after seal'):
        x.runner.process_one(ACCOUNT)
    assert rows(x,'knowledge_jobs')[0]['state'] == 'committed'
    with x.f.stores.projections.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_records').fetchone()[0] == 0
    calls = len(x.adapter.requests)
    x.runner.canonical_execution = CanonicalFindingsExecution(x.repository,x.authority,**x.owner_args)
    x.runner.execution_ready = lambda p:False
    assert x.runner.process_one(ACCOUNT)
    rebuilt = create_analytics_stores('sqlite',
        projections_path=x.f.stores.projections.database.path.with_name('rebuilt.sqlite3'),
        activation=x.f.repositories.projection_activation,canonical_database=x.repository.database,
        canonical_identity_reader=x.f.source.read_identity,retention_clock=lambda:x.f.clock.now)
    try:
        restarted = FindingsRunner(x.f.source,rebuilt.projections,authorize=lambda a:None,
            execution_ready=lambda p:False,adapter=x.adapter,clock=lambda:x.f.clock.now,
            lease_clock=lambda:x.f.clock.now.timestamp(),canonical_execution=x.runner.canonical_execution)
        restarted.findings.select(ACCOUNT,x.profile)
        assert restarted.process_one(ACCOUNT)
    finally:
        rebuilt.projections.close_retention_scheduler()
    assert len(x.adapter.requests) == calls
    assert len(rows(x,'knowledge_jobs')) == 1


def test_staged_record_reclaimed_without_second_inference(execution,monkeypatch):
    x = execution()
    def stage_then_crash(work,frame=None):
        with x.owner._fence('commit') as policy,x.repository.database.transaction() as db:
            x.repository.stage_member_in(db,work.attempt,0,frame,policy=policy)
            with pytest.raises(ValueError,match='retained_result_exists'):
                x.jobs.finish_licensed_without_output_in(db,work.attempt,reason='record_limit',policy=policy)
        raise RuntimeError('after stage')
    monkeypatch.setattr(x.owner,'seal',stage_then_crash)
    with pytest.raises(RuntimeError,match='after stage'):
        x.runner.process_one(ACCOUNT)
    raw = bytes(rows(x,'knowledge_members')[0]['document'])
    calls = len(x.adapter.requests)
    x.f.clock.now += timedelta(seconds=121)
    x.runner.canonical_execution = CanonicalFindingsExecution(x.repository,x.authority,**x.owner_args)
    x.runner.execution_ready = lambda p:False
    assert x.runner.process_one(ACCOUNT)
    assert len(x.adapter.requests) == calls
    assert bytes(rows(x,'knowledge_members')[0]['document']) == raw
    assert rows(x,'knowledge_jobs')[0]['attempt_fence'] == 2
    assert rows(x,'knowledge_members')[0]['producing_attempt_fence'] == 1


def test_unrelated_additions_preserve_existing_child_slot(execution):
    x = execution()
    assert x.runner.process_one(ACCOUNT)
    original = rows(x,'knowledge_jobs')[0]
    with x.repository.database.transaction() as db:
        insert_message(db,'chat-0','new-source',x.f.clock.now)
        advance(db)
    x.runner.findings.retry(ACCOUNT,rows(x,'knowledge_sources')[0]['source_ref'])
    # Either queue order is allowed; processing both cannot replace the first child.
    assert x.runner.process_one(ACCOUNT)
    x.runner.process_one(ACCOUNT)
    assert any(row['job_id']==original['job_id'] for row in rows(x,'knowledge_jobs'))
    assert len(rows(x,'knowledge_jobs')) == 2
    assert len(x.adapter.requests) == 2


@pytest.mark.parametrize('change',['pause','revoke','cancel','lease','retire'])
def test_dispatch_and_commit_currentness_refusals_never_publish(execution,change):
    x = execution()
    cancellation = [False]
    if change == 'cancel':
        x.runner.cancellation_check = lambda:cancellation[0]
    def before():
        if change == 'pause':
            with x.repository.database.transaction() as db:
                x.jobs.set_enrollment_mode_in(db,x.enrollment.enrollment_id,'paused',policy=x.policy)
        elif change == 'revoke':
            x.authority.revoke(x.context.reference_id)
        elif change == 'lease':
            x.f.clock.now += timedelta(seconds=121)
        elif change == 'cancel':
            cancellation[0] = True
        elif change == 'retire':
            with x.repository.database.transaction() as db:
                db.execute("UPDATE account_messages SET text='changed'")
    x.adapter.before = before
    if change in ('pause','revoke','retire'):
        with pytest.raises(ValueError): x.runner.process_one(ACCOUNT)
    else:
        assert x.runner.process_one(ACCOUNT) is False
    assert not rows(x,'knowledge_contributions')
    with x.f.stores.projections.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_records').fetchone()[0] == 0


def test_unsupported_input_is_retained_terminal_gap_and_exact_retry(execution):
    def small(profile):
        value = profile.model_dump(mode='json')
        for component in value['components']: component['max_source_codepoints'] = 1
        return read_profile(__import__('json').dumps(value))
    x = execution(modify=small)
    assert x.runner.process_one(ACCOUNT)
    assert not x.adapter.requests
    terminal = rows(x,'text_analysis_intents')[0]
    assert terminal['state'] == 'failed' and terminal['terminal_reason'] == 'unsupported_input'
    assert not rows(x,'knowledge_members')
    x.runner.findings.retry(ACCOUNT,rows(x,'knowledge_sources')[0]['source_ref'])
    assert x.runner.process_one(ACCOUNT)
    assert len(rows(x,'knowledge_jobs')) == 1 and not x.adapter.requests
    row = rows(x,'knowledge_jobs')[0]
    token = AttemptToken(job_id=row['job_id'],attempt_fence=row['attempt_fence'],
        job_attempt_id=row['job_attempt_id'],lease_expires_at=row['lease_expires_at'])
    with x.owner._fence('commit') as policy,x.repository.database.transaction() as db:
        assert x.jobs.finish_licensed_without_output_in(db,token,reason='unsupported_input',policy=policy).state == 'failed'
        for reason in ('record_limit','worker_failure'):
            with pytest.raises(ValueError):
                x.jobs.finish_licensed_without_output_in(db,token,reason=reason,policy=policy)


def test_record_encoding_limit_is_retained_gap_without_disposable_record(execution,monkeypatch):
    from app.nlp import v2
    x = execution()
    monkeypatch.setattr(v2,'encode_record',lambda record:(_ for _ in ()).throw(ValueError('limit')))
    assert x.runner.process_one(ACCOUNT)
    assert rows(x,'text_analysis_intents')[0]['terminal_reason'] == 'record_limit'
    assert not rows(x,'knowledge_members') and not rows(x,'knowledge_contributions')
    with x.f.stores.projections.database.read() as db:
        assert db.execute('SELECT terminal_reason FROM nlp_jobs').fetchone()[0] == 'record_limit'
        assert db.execute('SELECT count(*) FROM nlp_records').fetchone()[0] == 0


def test_worker_failure_remains_failed_task_record_not_empty_success(execution):
    from app.nlp import v2
    x = execution()
    x.runner.adapter = lambda *a:(_ for _ in ()).throw(RuntimeError('worker'))
    assert x.runner.process_one(ACCOUNT)
    raw = bytes(rows(x,'knowledge_members')[0]['document'])
    record = v2.read_record(raw)
    assert {task.result.payload.task for task in record.tasks} == {'message_topics','concept_mentions'}
    assert all(task.result.payload.outcome=='failed' and task.result.payload.reason=='worker_failure' for task in record.tasks)


def test_extraction_only_profile_retains_absent_topic_semantics(execution):
    from app.nlp import v2
    from tests.test_nlp_task_subsets import selected
    x = execution(modify=lambda profile:selected('mentions'))
    assert x.runner.process_one(ACCOUNT)
    record = v2.read_record(bytes(rows(x,'knowledge_members')[0]['document']))
    assert record.schema_version == 'nlp-result.v3'
    assert [task.result.payload.task for task in record.tasks] == ['concept_mentions']


def test_expired_identity_policy_refuses_before_adapter_dispatch(execution):
    x = execution()
    x.owner.policy = replace(x.policy,expires_at=x.auth._clock())
    with pytest.raises(ValueError,match='policy_stale'):
        x.runner.process_one(ACCOUNT)
    assert not x.adapter.requests and not rows(x,'knowledge_contributions')


def test_missing_production_evidence_never_executes_or_falls_back(execution):
    x = execution(fixture_only=False)
    with pytest.raises(ValueError,match='production_provider_unavailable'):
        x.runner.process_one(ACCOUNT)
    assert not x.adapter.requests and not rows(x,'knowledge_contributions')


def test_capacity_refusal_is_not_a_completed_record(execution):
    x = execution()
    x.repository.max_storage_bytes = 1
    with pytest.raises(ValueError,match='storage_full'):
        x.runner.process_one(ACCOUNT)
    assert not x.adapter.requests and not rows(x,'knowledge_jobs')
    with x.f.stores.projections.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_records').fetchone()[0] == 0


def identity_only(x):
    return replace(x.policy,text_analysis_authority=None,text_analysis_fence=None)


@pytest.mark.parametrize('mode',['paused','retired'])
def test_identity_only_enrollment_replays_without_module_or_dependency_providers(execution,mode):
    x = execution()
    assert x.runner.process_one(ACCOUNT)
    calls = len(x.adapter.requests)
    original_job = rows(x,'knowledge_jobs')[0]['job_id']
    original_record = bytes(rows(x,'knowledge_members')[0]['document'])
    original_manifest = bytes(rows(x,'knowledge_contributions')[0]['manifest'])
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db,x.enrollment.enrollment_id,mode,policy=x.policy)
    x.authority.revoke(x.context.reference_id)
    x.runner.canonical_execution = CanonicalFindingsExecution(x.repository,x.authority,
        enrollment_id=x.enrollment.enrollment_id,identity_policy=identity_only(x))
    assert x.runner.canonical_execution.lifecycle is None
    assert x.runner.canonical_execution.evidence is None
    assert x.runner.canonical_execution.policy.text_analysis_authority is None
    x.runner.adapter = None
    x.runner.execution_ready = lambda p:False
    class AbsentDependencies:
        def ready(self,*args): pytest.fail('dependency readiness on retained replay')
        def retain(self,*args): pytest.fail('dependency acquisition on retained replay')
    x.runner.dependencies = AbsentDependencies()
    source_ref = rows(x,'knowledge_sources')[0]['source_ref']
    x.runner.findings.retry(ACCOUNT,source_ref)
    assert x.runner.process_one(ACCOUNT)
    assert len(x.adapter.requests) == calls
    assert rows(x,'knowledge_jobs')[0]['job_id'] == original_job
    assert bytes(rows(x,'knowledge_members')[0]['document']) == original_record
    assert bytes(rows(x,'knowledge_contributions')[0]['manifest']) == original_manifest
    with x.f.stores.projections.database.read() as db:
        assert bytes(db.execute('SELECT document FROM nlp_records').fetchone()[0]) == original_record
        assert db.execute('SELECT count(*) FROM nlp_record_origins').fetchone()[0] == 1


def test_erased_child_receipt_is_found_without_recreating_execution(execution):
    from app.models.knowledge_contributions import SourceMemberSpec
    from app.persistence.retention import CreatorVaultRetention
    x = execution()
    assert x.runner.process_one(ACCOUNT)
    source = rows(x,'knowledge_sources')[0]
    member = SourceMemberSpec.model_validate_json(source['document'])
    job_id = rows(x,'knowledge_jobs')[0]['job_id']
    calls = len(x.adapter.requests)
    CreatorVaultRetention(x.repository.database,clock=lambda:x.f.clock.now).delete_message(ACCOUNT,'m-0-0')
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db,x.enrollment.enrollment_id,'retired',policy=x.policy)
        receipt = x.jobs.find_child_in(db,x.enrollment.enrollment_id,member,policy=identity_only(x))
        assert receipt.job_id == job_id and receipt.state == 'result_deleted'
    x.runner.canonical_execution = CanonicalFindingsExecution(x.repository,x.authority,
        enrollment_id=x.enrollment.enrollment_id,identity_policy=identity_only(x))
    x.runner.findings.retry(ACCOUNT,source['source_ref'])
    assert x.runner.process_one(ACCOUNT) is False
    assert len(x.adapter.requests) == calls and not rows(x,'knowledge_jobs')


@pytest.mark.parametrize('unfinished',[False,True])
def test_identity_only_lookup_cannot_authorize_missing_or_unfinished_execution(execution,unfinished):
    from app.analytics.evidence_contracts import EvidenceLocation
    x = execution()
    if unfinished:
        original = x.runner._read(ACCOUNT,EvidenceLocation(conversation_id='chat-0',message_id='m-0-0'),x.runner._budget())
        x.owner.begin(x.profile,original,lease_seconds=120)
    x.runner.canonical_execution = CanonicalFindingsExecution(x.repository,x.authority,
        enrollment_id=x.enrollment.enrollment_id,identity_policy=identity_only(x))
    with pytest.raises(ValueError,match='^text_analysis_current_evidence_missing$'):
        x.runner.process_one(ACCOUNT)
    assert not x.adapter.requests and not rows(x,'knowledge_contributions')
    assert len(rows(x,'knowledge_jobs')) == int(unfinished)


def test_snapshot_record_checks_bind_bytes_profile_and_read_legacy_defaults(execution, monkeypatch):
    from app.analytics.nlp_findings_store import _record_parts
    from app.nlp import v2
    from threading import RLock

    x = execution()
    assert x.runner.process_one(ACCOUNT)
    raw = bytes(rows(x, 'knowledge_members')[0]['document'])
    canonical = canonical_bytes(v2.read_record(raw))
    source = v2.read_profile_record(x.profile, canonical).source.model_dump(mode='json')
    fake = SimpleNamespace(record_checks=({}, RLock()))
    checked = v2.read_profile_record
    calls = []

    def observed(*args):
        calls.append(1)
        return checked(*args)

    monkeypatch.setattr(v2, 'read_profile_record', observed)
    def read(raw, key=None, profile=None):
        profile = profile or x.profile
        return _record_parts(fake, profile, profile.identity_digest(),
                             key or hashlib.sha256(raw).hexdigest(), raw)
    first = read(canonical)
    assert first[0] == source and first == read(canonical) and len(calls) == 1
    with pytest.raises(ValueError, match='nlp_record_invalid'):
        read(canonical+b' ', key=hashlib.sha256(canonical).hexdigest())
    with pytest.raises(ValueError, match='nlp_profile_mismatch'):
        read(canonical, profile=x.profile.model_copy(update={'revision':'other'}))
    legacy = json.loads(canonical)
    del legacy['tasks'][0]['result']['payload']['task_contract']
    old = json.dumps(legacy).encode()
    assert first == read(old) == read(old)
    assert len(calls) == 4


def _unrelated_writes(x, *, account='synthetic-other-owner'):
    database = x.repository.database
    with database.transaction() as db:
        db.execute('INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,?,?)',
                   (account, 1, x.f.clock.now.isoformat()))
        db.execute('INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,'
                   'content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at) '
                   'SELECT ?,chat_id,record_kind,platform_user_id,content_hash,winning_stream_epoch,'
                   'winning_source_seq,is_deleted,updated_at FROM account_chats WHERE creator_account_id=?',
                   (account, ACCOUNT))

    def commit(sequence):
        with database.transaction() as db:
            db.execute('INSERT INTO account_messages(creator_account_id,message_id,chat_id,'
                       'sender_platform_user_id,text,sent_at,direction,content_hash,winning_stream_epoch,'
                       'winning_source_seq,is_deleted,updated_at) '
                       'SELECT ?,?,chat_id,sender_platform_user_id,text,sent_at,direction,content_hash,'
                       'winning_stream_epoch,?,is_deleted,updated_at FROM account_messages '
                       'WHERE creator_account_id=? AND message_id=?',
                       (account, f'new-{sequence}', sequence, ACCOUNT, 'm-0-0'))
            db.execute('UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?',
                       (account,))
    return commit


def test_startup_keeps_verified_generation_during_unrelated_commit(execution, monkeypatch):
    x = execution()
    assert x.runner.process_one(ACCOUNT)
    assert x.runner.publish_pending(ACCOUNT).changed
    generation = x.f.stores.database.active_generation(ACCOUNT).generation_id
    commit = _unrelated_writes(x)
    verify = x.repository._origin_is_live_in
    committed = False

    def verify_with_concurrent_commit(*args):
        nonlocal committed
        result = verify(*args)
        if not committed:
            assert result == 1
            commit(1)
            committed = True
        return result

    monkeypatch.setattr(x.repository, '_origin_is_live_in', verify_with_concurrent_commit)
    assert x.f.stores.projections.reconcile_startup() == dict(retired=0, activated=0, completed=0, cancelled=0)
    assert committed
    assert x.f.stores.database.active_generation(ACCOUNT).generation_id == generation


@pytest.mark.parametrize('same_account', [False, True])
def test_retained_proof_completes_during_steady_writes(execution, monkeypatch, same_account):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import time

    x = execution()
    assert x.runner.process_one(ACCOUNT)
    frozen = x.runner.frozen_pipeline(ACCOUNT).nlp_findings
    with x.repository.database.transaction() as db:
        db.execute('INSERT INTO text_analysis_account_current VALUES(?,?,?,?,?)',
                   (x.context.installation_id, ACCOUNT, x.context.principal_id, 1, x.enrollment.enrollment_id))
    if same_account:
        def commit(sequence):
            with x.repository.database.transaction() as db:
                insert_message(db, 'chat-0', f'new-{sequence}', x.f.clock.now, sequence)
                advance(db)
    else:
        commit = _unrelated_writes(x)

    start, ongoing, stop = Event(), Event(), Event()

    def write_until_finished():
        if not start.wait(5):
            return 0
        sequence = 0
        while not stop.is_set():
            sequence += 1
            commit(sequence)
            if sequence >= 3:
                ongoing.set()
            stop.wait(0.05)
        return sequence

    verify = x.repository._origin_is_live_in

    def verify_during_writes(*args):
        result = verify(*args)
        start.set()
        assert ongoing.wait(5)
        return result

    monkeypatch.setattr(x.repository, '_origin_is_live_in', verify_during_writes)
    with ThreadPoolExecutor(max_workers=1) as writer:
        writes = writer.submit(write_until_finished)
        started = time.monotonic()
        try:
            assert x.owner.retained_anchor(x.runner.findings, frozen)
        finally:
            stop.set()
            start.set()
        assert writes.result() >= 3
        assert time.monotonic() - started < 30


def test_source_edit_during_retained_proof_cannot_acknowledge_old_findings(execution, monkeypatch):
    from app.analytics.errors import CanonicalRevisionChanged
    from app.analytics.nlp_findings_store import checked_snapshot

    x = execution()
    assert x.runner.process_one(ACCOUNT)
    pipeline = x.runner.frozen_pipeline(ACCOUNT)
    candidate = pipeline.build_candidate(ACCOUNT)
    with x.f.stores.database.read() as db:
        old_records = checked_snapshot(db, pipeline.nlp_findings)['records']
    assert len(old_records) == 1
    before = x.runner.findings.state(ACCOUNT)
    verify = x.repository._origin_is_live_in
    edited = False

    def verify_during_edit(*args):
        nonlocal edited
        result = verify(*args)
        if not edited:
            assert result == 1
            with x.repository.database.transaction() as db:
                db.execute("UPDATE account_messages SET text='revised synthetic text',content_hash='edited' "
                           "WHERE creator_account_id=? AND message_id=?", (ACCOUNT, 'm-0-0'))
                advance(db)
            edited = True
        return result

    monkeypatch.setattr(x.repository, '_origin_is_live_in', verify_during_edit)
    with pytest.raises((ValueError, CanonicalRevisionChanged)) as refusal:
        pipeline.publish_candidate(candidate)
    if isinstance(refusal.value, ValueError):
        assert str(refusal.value) in ('nlp_snapshot_stale', 'nlp_origin_retired')
    assert edited
    assert x.runner.findings.state(ACCOUNT)['acknowledged_revision'] == before['acknowledged_revision']
    assert x.f.stores.database.active_generation(ACCOUNT) is None

    followup = x.runner.frozen_pipeline(ACCOUNT)
    with x.f.stores.database.read() as db:
        assert not checked_snapshot(db, followup.nlp_findings)['records']
    assert followup.publish_candidate(followup.build_candidate(ACCOUNT)).changed
    after = x.runner.findings.state(ACCOUNT)
    assert after['notification_revision'] > before['notification_revision']
    assert after['acknowledged_revision'] == after['notification_revision']


@pytest.mark.parametrize('slow', ['open', 'cleanup'])
def test_retained_anchor_deadline_includes_snapshot_open_and_cleanup(execution, monkeypatch, slow):
    from contextlib import contextmanager
    from app.analytics import nlp_canonical_execution, nlp_findings_store

    x = execution()
    assert x.runner.process_one(ACCOUNT)
    frozen = x.runner.frozen_pipeline(ACCOUNT).nlp_findings
    clock = SimpleNamespace(now=0.0, monotonic=lambda: clock.now)
    monkeypatch.setattr(nlp_canonical_execution, 'time', clock)
    monkeypatch.setattr(nlp_findings_store, 'time', clock)
    snapshot = x.repository.origin_snapshot
    verify = nlp_canonical_execution.require_current_snapshot

    @contextmanager
    def slow_snapshot(*args, **kwargs):
        outer = getattr(x.repository._origin_reader, 'proof', None) is None
        if outer and slow == 'open':
            clock.now += 2
        with snapshot(*args, **kwargs) as result:
            yield result
        if outer and slow == 'cleanup':
            clock.now += 2

    def slow_verify(*args, **kwargs):
        if not kwargs.get('verify_records', True):
            clock.now += 29
        return verify(*args, **kwargs)

    monkeypatch.setattr(x.repository, 'origin_snapshot', slow_snapshot)
    monkeypatch.setattr(nlp_canonical_execution, 'require_current_snapshot', slow_verify)
    with pytest.raises(ValueError, match='nlp_findings_deadline'):
        x.owner.retained_anchor(x.runner.findings, frozen)


def _revised_runtime(x):
    """A findings runtime under the execution service, after a canonical revision of the processed source."""
    import threading
    from collections import OrderedDict
    from app.analytics.nlp_runtime import FindingsRuntime

    assert x.runner.process_one(ACCOUNT)
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='revised fictional quotation',content_hash='changed' "
                   "WHERE creator_account_id=?", (ACCOUNT,))
        advance(db)
    runtime = object.__new__(FindingsRuntime)
    runtime._stop, runtime._failed = threading.Event(), False
    runtime._execution_service = object()
    runtime._runner = x.runner
    runtime._enrollments = {ACCOUNT: SimpleNamespace(runner=x.runner)}
    runtime._published, runtime.pipeline = OrderedDict(), x.f.pipeline
    return runtime


def _dependencies(**ports):
    """The runner's dependency service: every profile ready, with the fixture's labels and publication."""
    import threading
    from contextlib import nullcontext
    from app.nlp.presentation import load_resolver

    return SimpleNamespace(gate=threading.RLock(), ready=lambda profile: True, presentation_resolver=load_resolver,
                           publication=lambda profile: nullcontext(), **ports)


def _authority(withdrawals=()):
    return SimpleNamespace(authority=lambda: {'withdrawals': list(withdrawals)})


def test_reconciliation_can_publish_its_own_signal(execution, monkeypatch):
    from app.analytics.errors import ProjectionBuildCancelled

    x = execution()
    runtime = _revised_runtime(x)
    monkeypatch.setattr(x.runner, "dependencies", _dependencies(persistence=_authority()))
    before = x.runner.findings.state(ACCOUNT)["notification_revision"]
    selected = runtime._generation_pipeline(ACCOUNT)
    assert selected.current_signal()[-1] > before
    candidate = selected.build_candidate(ACCOUNT)
    assert selected.publish_candidate(candidate).artifact is not None
    assert runtime._published[ACCOUNT] == selected.current_signal()
    x.runner.findings.mode(ACCOUNT, "paused")
    with pytest.raises(ProjectionBuildCancelled):
        selected.publish_candidate(candidate)


def test_runner_without_the_authority_port_selects_and_publishes_nothing(execution, monkeypatch):
    x = execution()
    runtime = _revised_runtime(x)
    monkeypatch.setattr(x.runner, "dependencies", _dependencies(persistence=_authority()))
    selected = runtime._generation_pipeline(ACCOUNT)
    candidate = selected.build_candidate(ACCOUNT)
    acknowledged = x.runner.findings.state(ACCOUNT)["acknowledged_revision"]
    with x.runner.findings.database.read() as db:
        generations = db.execute("SELECT COUNT(*) FROM projection_generations").fetchone()[0]
    monkeypatch.setattr(x.runner, "dependencies", _dependencies())
    # Without the port a withdrawal cannot be seen, so neither the build nor the publication goes ahead.
    with pytest.raises(AttributeError, match="'persistence'"):
        runtime._generation_pipeline(ACCOUNT)
    with pytest.raises(AttributeError, match="'persistence'"):
        selected.publish_candidate(candidate)
    assert x.runner.findings.state(ACCOUNT)["acknowledged_revision"] == acknowledged
    with x.runner.findings.database.read() as db:
        assert db.execute("SELECT COUNT(*) FROM projection_generations").fetchone()[0] == generations
    assert ACCOUNT not in runtime._published
