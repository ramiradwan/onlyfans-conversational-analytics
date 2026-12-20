"""Synthetic adapters through canonical execution and disposable replay."""
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics.evidence_contracts import EvidenceLocation
from app.analytics.nlp_canonical_execution import CanonicalFindingsExecution
from app.analytics.nlp_contribution_sources import ContributionSourceGuard
from app.analytics.nlp_processing import FindingsRunner
from app.analytics.factory import create_analytics_stores
from app.models.text_analysis_jobs import EnrollmentIntent, ExecutionParameters
from app.nlp.profiles import artifact_closure_digest, canonical_bytes, read_profile
from app.persistence.contributions import ContributionRepository
from app.persistence.text_analysis_authority import FixtureTextAnalysisLifecycle, TextAnalysisCurrentEvidence, trust_digest
from app.persistence.text_analysis_jobs import TextAnalysisJobStore
from app.security.runtime_policy import AuthContext
from app.security.text_analysis_policy import encode_run_context
from tests.continuous_analytics_fixture import ACCOUNT, advance, cleanup, insert_message, make_fixture
from tests.test_history_kind_adoption import synthetic_kind
from tests.test_nlp_processing_publication import ConformanceAdapter, FixtureDependencies, failed_response
from tests.test_text_analysis_execution_authority import basis as authority_basis

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def execution(tmp_path, authority_basis, analytics_schema):
    resources = []
    def make(kind='joint', *, modify=None, fixture_only=True):
        f = make_fixture(tmp_path/kind, conversations=1, messages=1, schema=analytics_schema)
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
            db.execute("INSERT INTO findings_selections VALUES(?,?,1,'selected',?,?,NULL,NULL)",
                       (context.installation_id, ACCOUNT, profile.identity_digest(), enrollment.enrollment_id))
        lifecycle = FixtureTextAnalysisLifecycle(auth.database,repository.database)
        owner_args = dict(enrollment_id=enrollment.enrollment_id,identity_policy=policy,current_evidence=evidence,
            lifecycle=lifecycle,fixture_only=fixture_only)
        owner = CanonicalFindingsExecution(repository,authority,**owner_args)
        adapter = ConformanceAdapter(profile)
        runner = FindingsRunner(f.source,f.stores.projections,authorize=lambda account:None,
            dependencies=FixtureDependencies(adapter),clock=lambda:f.clock.now,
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
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert not x.runner.process_batch(ACCOUNT, maximum=1)
    assert [r.items[0].text for r in x.adapter.requests] == [text]
    assert [s['message_id'] for s in rows(x, 'knowledge_results')] == ['m-0-0']
    contribution = rows(x, 'knowledge_seals')[0]['contribution_id']
    assert x.repository.export_document(contribution, policy=x.policy)
    with x.repository.database.transaction() as db:
        db.execute('UPDATE account_messages SET event_kind_json=? WHERE creator_account_id=? AND message_id=?',
                   (json.dumps(synthetic_kind('non_message_event')), ACCOUNT, 'm-0-0'))
        advance(db)
    assert rows(x, 'knowledge_seals') == []
    assert rows(x, 'knowledge_jobs') == []
    assert len(rows(x, 'knowledge_retired_intents')) == 1
    assert rows(x, 'text_analysis_intents')[0]['state'] == 'result_deleted'
    with pytest.raises(ValueError, match='knowledge_contribution_unavailable'):
        x.repository.export_document(contribution, policy=x.policy)
    with pytest.raises(ValueError, match='knowledge_contribution_unavailable'):
        x.repository.get_committed(contribution, policy=x.policy)


def test_canonical_literals_publish_exact_unicode_and_paused_reads_do_not_execute(execution, tmp_path, monkeypatch):
    from app.analytics.query_runtime import QuestionResources
    from app.models.nlp_literals import LiteralFindingsRequest
    from tests.test_nlp_literal_publication import LiteralAdapter, TEXT

    x = execution()
    with x.repository.database.transaction() as db:
        db.execute('UPDATE account_messages SET text=?', (TEXT,))
        advance(db)
    adapter = LiteralAdapter(x.profile)
    x.runner.dependencies.adapter = adapter
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    originals = rows(x, 'knowledge_results')
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db, x.enrollment.enrollment_id, 'paused', policy=x.policy)
    x.runner.findings.mode(ACCOUNT, 'paused')
    publication, identity = report_reader(x, tmp_path, monkeypatch)
    resources = QuestionResources(x.f.source, x.f.pipeline, clock=lambda:x.f.clock.now)
    request = LiteralFindingsRequest(request_version='analytics-findings-request.v1',
                                     expected_publication_id=publication())
    x.runner.dependencies.ready = lambda profile:pytest.fail('Saved read checked execution readiness')
    x.runner.dependencies.adapter = lambda *args, **kwargs:pytest.fail('Saved read requested inference')
    first = resources.findings(identity.policy, request)
    assert resources.findings(identity.policy, None).processing_mode == 'paused'
    assert first.availability == 'available'
    assert first.evidence_page.total == 3
    row, = first.row_page.items
    assert (row.literal_key, row.category_id, row.occurrences, row.supporting_messages) == (
        'Caf\u00e9', 'concept.synthetic', 3, 1)
    assert {(item.subject_id, item.category_id) for item in first.evidence_page.items} == {
        (row.subject_id, row.category_id)
    }
    spans = set()
    for item in first.evidence_page.items:
        resolved = resources.resolve(identity.policy, item.reference)
        span = item.reference.span
        spans.add((span.start, span.end))
        assert resolved.text == TEXT
        assert TEXT[span.start:span.end] in ('cafe\u0301', 'caf\u00e9', 'Caf\u00e9')
        assert (resolved.browser_span.start, resolved.browser_span.end) == (span.start+1, span.end+1)
    assert len(spans) == 3
    assert resources.findings(identity.policy, request) == first
    resources.close()
    assert resources.wait_closed()
    assert len(adapter.requests) == 1
    assert rows(x, 'knowledge_results') == originals


def maintenance(x):
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from tests.test_report_maintenance import Lifecycle

    raw = canonical_bytes(x.profile)
    with x.repository.database.transaction() as db:
        db.execute('INSERT INTO text_analysis_enrollment_capsules VALUES(?,?,?,?,?,?)',
                   (x.enrollment.enrollment_id, raw, hashlib.sha256(raw).hexdigest(),
                    b'{}', hashlib.sha256(b'{}').hexdigest(), '0' * 64))
    return ReportMaintenance(x.repository.database, Lifecycle(x.f.stores.projections),
                             clock=lambda: x.f.clock.now.timestamp())


def report_reader(x, tmp_path, monkeypatch):
    from tests.test_report_maintenance import _reader
    x.now = x.f.clock.now
    x.maintenance = maintenance(x)
    assert x.maintenance.run(ACCOUNT).complete
    return _reader(x, tmp_path, monkeypatch)


def literal_execution(execution):
    from tests.test_nlp_literal_publication import LiteralAdapter, TEXT

    x = execution()
    with x.repository.database.transaction() as db:
        db.execute('UPDATE account_messages SET text=?', (TEXT,))
        advance(db)
    x.runner.dependencies.adapter = x.adapter = LiteralAdapter(x.profile)
    return x


def test_idempotent_canonical_replay_repairs_missing_literals_and_notifies(execution):
    x = literal_execution(execution)
    reports = maintenance(x)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert reports.run(ACCOUNT).findings == 5
    before = x.runner.findings.state(ACCOUNT)
    originals = rows(x, 'knowledge_results')
    def findings_by_key(db):
        rows = [dict(row) for row in db.execute(
            'SELECT f.*,u.key AS subject_key FROM nlp_report_findings f '
            'LEFT JOIN nlp_subjects u ON (u.id,u.account_ref)=(f.subject_id,f.account_ref) '
            'ORDER BY f.span_start'
        )]
        subject_ids = {}
        for row in rows:
            identifier = row.pop('subject_id')
            if row['literal_key'] is not None:
                key = row['subject_key']
                assert subject_ids.setdefault(key, identifier) == identifier
            else:
                assert row['subject_key'] is identifier is None
        return rows, subject_ids

    with x.runner.findings.database.transaction() as db:
        publication = tuple(db.execute('SELECT publication_id,publication_revision FROM nlp_report_state').fetchone())
        expected, original_subjects = findings_by_key(db)
        db.execute('DELETE FROM nlp_report_findings')
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','m-0-0',2,1)", (ACCOUNT,))
    assert reports.run(ACCOUNT).findings == 5
    assert reports.run(ACCOUNT).outcome == 'idle'
    with x.runner.findings.database.read() as db:
        rebuilt, new_subjects = findings_by_key(db)
        assert rebuilt == expected
        assert new_subjects.keys() == original_subjects.keys()
        assert min(new_subjects.values()) > max(original_subjects.values())
        identity, revision = db.execute('SELECT publication_id,publication_revision FROM nlp_report_state').fetchone()
        assert identity != publication[0] and revision == publication[1] + 1
    assert x.runner.findings.state(ACCOUNT)['queue_epoch'] == before['queue_epoch']
    assert rows(x, 'knowledge_results') == originals
    assert len(x.adapter.requests) == 1


def test_interrupted_literal_capture_rolls_back_replay_and_resumes_without_inference(execution, monkeypatch):
    from app.analytics import nlp_report_maintenance as reporting

    x = literal_execution(execution)
    reports = maintenance(x)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert rows(x, 'text_analysis_intents')[0]['state'] == 'committed'

    def interrupt(db, *_):
        assert db.execute('SELECT count(*) FROM nlp_report_findings').fetchone()[0] == 5
        reports.cancelled = lambda: True
        return 1

    with monkeypatch.context() as patch:
        patch.setattr(reporting, '_scan_complete', interrupt)
        patch.setattr(reports, 'cancelled', lambda: False)
        result = reports.run(ACCOUNT)
        assert (result.outcome, result.reason) == ('refused', 'report_cancelled')
    with x.runner.findings.database.read() as db:
        for table in ('nlp_report_sources', 'nlp_report_findings', 'nlp_report_state'):
            assert not db.execute(f'SELECT 1 FROM {table}').fetchone()
    x.runner.dependencies.ready = lambda profile:False
    assert reports.run(ACCOUNT).findings == 5
    assert reports.run(ACCOUNT).outcome == 'idle'
    assert len(x.adapter.requests) == 1


def test_literal_capacity_preserves_canonical_import_and_ordinary_publication(execution, monkeypatch):
    from app.analytics import nlp_literals as literals

    x = literal_execution(execution)
    reports = maintenance(x)
    monkeypatch.setattr(literals, 'MAX_BYTES', 0)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert reports.run(ACCOUNT).outcome == 'applied'
    assert reports.run(ACCOUNT).outcome == 'idle'
    with x.runner.findings.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_report_findings').fetchone()[0] == 5
        assert not db.execute('SELECT 1 FROM nlp_report_findings WHERE literal_key IS NOT NULL').fetchone()
        assert db.execute("SELECT count(*) FROM nlp_report_findings WHERE reason='capacity'").fetchone()[0] == 3
        from app.analytics.nlp_literal_read import literal_unavailable
        ref = db.execute('SELECT account_ref FROM nlp_report_state').fetchone()[0]
        assert literal_unavailable(db, ref) == 'capacity'
        assert tuple(db.execute('SELECT status,coverage,topic_coverage FROM nlp_report_sources').fetchone()) == (
            'record', 'complete', 'complete')
        assert db.execute('SELECT availability FROM nlp_report_state').fetchone()[0] == 'available'
    assert len(x.adapter.requests) == len(rows(x,'knowledge_seals')) == 1


def test_topics_only_replay_skips_literal_source_and_capture_work(execution, monkeypatch):
    from app.analytics import nlp_report_maintenance as reporting
    from app.nlp.profiles import SubsetAnalysisProfile

    def topics(profile):
        return SubsetAnalysisProfile(**dict(profile.model_dump(), schema_version='nlp-profile.v3',
            bindings=tuple(binding for binding in profile.bindings if binding.task == 'message_topics'),
            components=tuple(component.model_copy(update={
                'tasks':tuple(task for task in component.tasks if task.task == 'message_topics'),
                'executed_labels':tuple(label for label in component.executed_labels if label.task == 'message_topics')})
                for component in profile.components)))
    x = execution(modify=topics)
    monkeypatch.setattr(reporting, 'normalize_literal_key', lambda *a: pytest.fail('Undeclared literal task'))
    monkeypatch.setattr(reporting, 'subject_key', lambda *a: pytest.fail('Undeclared literal task'))
    reports = maintenance(x)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert reports.run(ACCOUNT).outcome == 'applied'
    with x.runner.findings.database.read() as db:
        assert tuple(db.execute('SELECT status,coverage,topic_coverage FROM nlp_report_sources').fetchone()) == (
            'record', None, 'complete')
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
        assert not db.execute('SELECT 1 FROM nlp_subjects').fetchone()


@pytest.mark.parametrize('change', ['delete', 'change'])
def test_canonical_literal_repair_refuses_erased_or_changed_source(execution, change):
    from app.persistence.retention import CreatorVaultRetention

    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    contribution = rows(x, 'knowledge_seals')[0]['contribution_id']
    reports = maintenance(x)
    assert reports.run(ACCOUNT).outcome == 'applied'
    if change == 'delete':
        CreatorVaultRetention(x.repository.database, clock=lambda:x.f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    else:
        with x.repository.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='changed',content_hash='changed' WHERE creator_account_id=?", (ACCOUNT,))
    with pytest.raises(ValueError, match='knowledge_(contribution_unavailable|source_changed)'):
        x.repository.get_committed(contribution, policy=x.policy)
    assert reports.run(ACCOUNT).outcome == 'applied'
    with x.runner.findings.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
    assert len(x.adapter.requests) == 1


@pytest.mark.parametrize('refused', ['prepare', 'start', 'resume', None])
def test_new_source_claim_is_atomic_and_checks_each_phase(execution, monkeypatch, refused):
    from app.analytics.evidence_contracts import EvidenceLocation
    from app.persistence.text_analysis_authority import TextAnalysisTransitionFence

    x = execution()
    location = EvidenceLocation(conversation_id='chat-0', message_id='m-0-0')
    source = x.runner._read(ACCOUNT, location, x.runner._budget())
    checked = []
    current = TextAnalysisTransitionFence.is_current

    def observe(self, policy, context_sha256, *, phase):
        checked.append((phase, self))
        return current(self, policy, context_sha256, phase=phase) and phase != refused

    monkeypatch.setattr(TextAnalysisTransitionFence, 'is_current', observe)
    if refused:
        from app.security.runtime_policy import RuntimeAuthorizationDenied
        with pytest.raises(RuntimeAuthorizationDenied, match='text_analysis_transition_fence_missing'):
            x.owner.begin(x.profile, source, lease_seconds=120)
        assert checked[-1][0] == refused
        for table in ('knowledge_jobs', 'knowledge_sources', 'text_analysis_intents', 'knowledge_attempts'):
            assert not rows(x, table)
    else:
        work = x.owner.begin(x.profile, source, lease_seconds=120)
        assert work.attempt.attempt_fence == 1
        assert [phase for phase, _ in checked] == ['prepare', 'start', 'resume']
        assert len({id(fence) for _, fence in checked}) == 1
        assert rows(x, 'knowledge_jobs')[0]['state'] == 'running'
    assert not x.adapter.requests


def test_new_child_preparation_composes_module_from_baseline_identity(execution):
    x=execution()
    baseline=replace(x.policy,text_analysis_authority=None)
    x.runner.canonical_execution=CanonicalFindingsExecution(x.repository,x.authority,
        **dict(x.owner_args,identity_policy=baseline))
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert rows(x,'text_analysis_intents')[0]['state'] == 'committed'


@pytest.mark.parametrize('target',['current','different','retired'])
def test_only_the_durable_selection_can_change_a_saved_report(execution, target, tmp_path, monkeypatch):
    from app.analytics.nlp_report_read import ReportReadUnavailable
    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    publication, _ = report_reader(x, tmp_path, monkeypatch)
    first = publication()
    enrollment = x.enrollment.enrollment_id
    with x.repository.database.transaction() as db:
        if target != 'current':
            x.jobs.set_enrollment_mode_in(db, enrollment, 'retired', policy=x.policy)
        if target == 'different':
            enrollment = x.jobs.enroll_in(db, EnrollmentIntent(external_key=str(uuid4()),
                run_context=encode_run_context(x.context), parameters=x.owner.parameters), policy=x.policy).enrollment_id
        if target != 'retired':
            db.execute('INSERT INTO text_analysis_account_current VALUES(?,?,?,?,?)',
                (x.context.installation_id, ACCOUNT, x.context.principal_id, 1, enrollment))
    if target == 'current':
        assert publication() == first
    else:
        # Retirement is a safety change. Only the refreshed, still selected history remains eligible.
        with pytest.raises(ReportReadUnavailable):
            publication()
        assert x.maintenance.run(ACCOUNT).complete
        assert publication() != first
        with x.runner.findings.database.read() as db:
            assert db.execute("SELECT count(*) FROM nlp_report_sources WHERE status='record'").fetchone()[0] == 1
    if target == 'different':
        with x.repository.database.transaction() as db:
            db.execute('UPDATE findings_selections SET selection_version=selection_version+1, enrollment_id=? '
                       'WHERE creator_account_id=?', (enrollment, ACCOUNT))
        with pytest.raises(ReportReadUnavailable):
            publication()


def test_terminal_receipt_and_disposable_counter_do_not_create_saved_records(execution):
    def bounded(profile):
        return profile.model_copy(update={'components':tuple(c.model_copy(update={'max_source_codepoints':1}) for c in profile.components)})
    x=execution(modify=bounded)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert rows(x,'text_analysis_intents')[0]['terminal_reason'] == 'unsupported_input'
    assert not rows(x,'knowledge_members') and not rows(x,'knowledge_seals')
    with x.repository.database.transaction() as db:
        db.execute('INSERT INTO text_analysis_account_current VALUES(?,?,?,?,?)',
            (x.context.installation_id,ACCOUNT,x.context.principal_id,1,x.enrollment.enrollment_id))
    with x.runner.findings.database.transaction() as db:
        db.execute('UPDATE nlp_accounts SET queue_epoch=queue_epoch+1')
    assert maintenance(x).run(ACCOUNT).complete
    with x.runner.findings.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
        assert not db.execute('SELECT 1 FROM nlp_subjects').fetchone()


@pytest.mark.parametrize('change',['delete','change'])
def test_report_metadata_refuses_erasure_and_allows_text_lag(execution, change, tmp_path, monkeypatch):
    from app.analytics.nlp_report_read import ReportReadUnavailable
    from app.persistence.retention import CreatorVaultRetention
    x=execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    publication, _ = report_reader(x, tmp_path, monkeypatch)
    original = publication()
    assert original
    with x.repository.database.transaction() as db:
        db.execute('INSERT INTO text_analysis_account_current VALUES(?,?,?,?,?)',
            (x.context.installation_id,ACCOUNT,x.context.principal_id,1,x.enrollment.enrollment_id))
    if change == 'delete':
        CreatorVaultRetention(x.repository.database,clock=lambda:x.f.clock.now).delete_message(ACCOUNT,'m-0-0')
    else:
        with x.repository.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='changed',content_hash='changed' WHERE creator_account_id=? AND message_id='m-0-0'",(ACCOUNT,))
    if change == 'delete':
        with pytest.raises(ReportReadUnavailable):
            publication()
    else:
        assert publication() == original


@pytest.mark.parametrize('kind',['joint','split'])
def test_actual_runner_seals_before_origin_bound_projection_and_holds_no_worker_transaction(execution,kind,monkeypatch):
    x = execution(kind)
    def before():
        assert rows(x,'knowledge_jobs')[0]['state'] == 'running'
        assert not rows(x,'knowledge_seals')
        for database in (x.auth.database,x.repository.database):
            with database.read() as db:
                db.execute('PRAGMA busy_timeout=1')
                db.execute('BEGIN IMMEDIATE')
    x.adapter.before = before
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert len(x.adapter.requests) == len(x.profile.components)
    assert rows(x,'text_analysis_intents')[0]['state'] == 'committed'
    canonical = rows(x,'knowledge_results')[0]['payload']
    assert_done(x.runner, canonical, x.profile)


def assert_done(runner, raw, profile):
    from app.nlp.v2 import read_record
    from app.analytics.nlp_findings_store import mention_outcome
    record = read_record(bytes(raw), profile=profile)
    binding = record.source
    with runner.findings.database.read() as db:
        assert [tuple(row) for row in db.execute(
            "SELECT source_ref,source_version,mention_outcome FROM nlp_jobs WHERE state='done'")] == [
                (binding.source_ref, binding.source_version, mention_outcome(record))]
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('nlp_records','nlp_record_origins')").fetchone()


def test_seal_crash_and_projection_loss_replay_without_dependencies_or_inference(execution,monkeypatch):
    x = execution()
    assert x.runner.reconcile(ACCOUNT)

    def crash(account):
        assert account == ACCOUNT and rows(x,'text_analysis_intents')[0]['state'] == 'committed'
        raise RuntimeError('after seal')

    with monkeypatch.context() as patch:
        patch.setattr(x.runner, 'source_committed', crash)
        with pytest.raises(RuntimeError,match='after seal'):
            x.runner.process_batch(ACCOUNT, maximum=1)
    assert rows(x,'text_analysis_intents')[0]['state'] == 'committed'
    with x.f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
    calls = len(x.adapter.requests)
    x.runner.canonical_execution = CanonicalFindingsExecution(x.repository,x.authority,**x.owner_args)
    x.runner.dependencies.ready = lambda p:False
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    raw = rows(x,'knowledge_results')[0]['payload']
    assert_done(x.runner, raw, x.profile)
    rebuilt = create_analytics_stores('sqlite',
        projections_path=x.f.stores.projections.database.path.with_name('rebuilt.sqlite3'),
        activation=x.f.repositories.projection_activation,canonical_database=x.repository.database,
        canonical_identity_reader=x.f.source.read_identity,retention_clock=lambda:x.f.clock.now)
    try:
        restarted = FindingsRunner(x.f.source,rebuilt.projections,authorize=lambda a:None,
            dependencies=FixtureDependencies(x.adapter),clock=lambda:x.f.clock.now,
            lease_clock=lambda:x.f.clock.now.timestamp(),canonical_execution=x.runner.canonical_execution)
        restarted.dependencies.ready = lambda p: False
        restarted.findings.select(ACCOUNT,x.profile)
        # Reconstructing the queue settles the saved result before the first claim.
        assert not restarted.process_batch(ACCOUNT, maximum=1)
        assert_done(restarted, raw, x.profile)
    finally:
        rebuilt.projections.close_retention_scheduler()
    assert len(x.adapter.requests) == calls
    assert not rows(x,'knowledge_jobs')


def test_staged_record_reclaimed_without_second_inference(execution,monkeypatch):
    x = execution()
    def stage_then_crash(work,frame=None, *, connections=None):
        with x.owner._fence('commit') as policy,x.repository.database.transaction() as db:
            x.repository.stage_member_in(db,work.attempt,0,frame,policy=policy)
            with pytest.raises(ValueError,match='retained_result_exists'):
                x.jobs.finish_licensed_without_output_in(db,work.attempt,reason='record_limit',policy=policy)
        raise RuntimeError('after stage')
    monkeypatch.setattr(x.owner,'seal',stage_then_crash)
    with pytest.raises(RuntimeError,match='after stage'):
        x.runner.process_batch(ACCOUNT, maximum=1)
    from app.nlp import v2
    raw = bytes(rows(x,'knowledge_members')[0]['document'])
    calls = len(x.adapter.requests)
    x.f.clock.now += timedelta(seconds=121)
    x.runner.canonical_execution = CanonicalFindingsExecution(x.repository,x.authority,**x.owner_args)
    x.runner.dependencies.ready = lambda p:False
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert len(x.adapter.requests) == calls
    assert bytes(rows(x,'knowledge_results')[0]['payload']) == v2.encode_record(
        v2.read_record(raw, profile=x.profile), reference_profile=True)
    assert rows(x,'knowledge_seals')[0]['sealing_attempt_fence'] == 2
    assert rows(x,'knowledge_results')[0]['producing_attempt_fence'] == 1


def test_unrelated_additions_preserve_existing_child_slot(execution):
    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    original = rows(x,'knowledge_seals')[0]
    with x.repository.database.transaction() as db:
        insert_message(db,'chat-0','new-source',x.f.clock.now)
        advance(db)
    x.runner.findings.retry(ACCOUNT,rows(x,'knowledge_results')[0]['source_ref'])
    # Either queue order is allowed; processing both cannot replace the first child.
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    x.runner.process_batch(ACCOUNT, maximum=1)
    assert any(row['job_id']==original['job_id'] for row in rows(x,'knowledge_seals'))
    assert len(rows(x,'knowledge_seals')) == 2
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
        elif change == 'retire':
            with x.repository.database.transaction() as db:
                db.execute("UPDATE account_messages SET text='changed'")
    if change == 'cancel':
        def cancelled_reply(request, cancelled):
            response = x.adapter(request, cancelled)
            cancellation[0] = True
            return response
        x.runner.dependencies.adapter = cancelled_reply
    else:
        x.adapter.before = before
    if change in ('pause','revoke','retire'):
        with pytest.raises(ValueError): x.runner.process_batch(ACCOUNT, maximum=1)
    else:
        assert x.runner.process_batch(ACCOUNT, maximum=1) is False
    assert not rows(x,'knowledge_seals')
    with x.f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()


def test_unsupported_input_is_retained_terminal_gap_and_exact_retry(execution, monkeypatch):
    def small(profile):
        value = profile.model_dump(mode='json')
        for component in value['components']: component['max_source_codepoints'] = 1
        return read_profile(__import__('json').dumps(value))
    x = execution(modify=small)
    attempts = []
    finish = x.owner.finish_without_output

    def capture_attempt(work, reason):
        attempts.append(work.attempt)
        return finish(work, reason)

    monkeypatch.setattr(x.owner, 'finish_without_output', capture_attempt)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert not x.adapter.requests
    terminal = rows(x,'text_analysis_intents')[0]
    assert terminal['state'] == 'failed' and terminal['terminal_reason'] == 'unsupported_input'
    assert not rows(x,'knowledge_members')
    x.runner.findings.retry(ACCOUNT,rows(x,'knowledge_sources')[0]['source_ref'])
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert len(rows(x,'knowledge_jobs')) == 1 and not x.adapter.requests
    token, = attempts
    with x.owner._fence('commit') as policy,x.repository.database.transaction() as db:
        assert x.jobs.finish_licensed_without_output_in(db,token,reason='unsupported_input',policy=policy).state == 'failed'
        for reason in ('record_limit','worker_failure'):
            with pytest.raises(ValueError):
                x.jobs.finish_licensed_without_output_in(db,token,reason=reason,policy=policy)


def test_record_encoding_limit_is_retained_gap_without_disposable_record(execution,monkeypatch):
    from app.nlp import v2
    x = execution()
    monkeypatch.setattr(v2,'encode_record',lambda record:(_ for _ in ()).throw(ValueError('limit')))
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert rows(x,'text_analysis_intents')[0]['terminal_reason'] == 'record_limit'
    assert not rows(x,'knowledge_members') and not rows(x,'knowledge_seals')
    with x.f.stores.projections.database.read() as db:
        assert db.execute('SELECT terminal_reason FROM nlp_jobs').fetchone()[0] == 'record_limit'
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()


def test_worker_failure_remains_failed_task_record_not_empty_success(execution):
    from app.nlp import v2
    x = execution()
    x.runner.dependencies.adapter = lambda *args: failed_response(x.adapter(*args))
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    raw = bytes(rows(x,'knowledge_results')[0]['payload'])
    record = v2.read_record(raw, profile=x.profile)
    assert {task.result.payload.task for task in record.tasks} == {'message_topics','concept_mentions'}
    assert all(task.result.payload.outcome=='failed' and task.result.payload.reason=='worker_failure' for task in record.tasks)


def test_extraction_only_profile_retains_absent_topic_semantics(execution):
    from app.nlp import v2
    from tests.test_nlp_task_subsets import selected
    x = execution(modify=lambda profile:selected('mentions'))
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    record = v2.read_record(bytes(rows(x,'knowledge_results')[0]['payload']), profile=x.profile)
    assert record.schema_version == 'nlp-result.v3'
    assert [task.result.payload.task for task in record.tasks] == ['concept_mentions']
    assert maintenance(x).run(ACCOUNT).outcome == 'applied'
    with x.runner.findings.database.read() as db:
        assert tuple(db.execute('SELECT status,coverage,topic_coverage FROM nlp_report_sources').fetchone()) == (
            'record', 'complete', None)


def test_expired_identity_policy_refuses_before_adapter_dispatch(execution):
    x = execution()
    x.owner.policy = replace(x.policy,expires_at=x.auth._clock())
    with pytest.raises(ValueError,match='policy_stale'):
        x.runner.process_batch(ACCOUNT, maximum=1)
    assert not x.adapter.requests and not rows(x,'knowledge_seals')


def test_missing_production_evidence_never_executes_or_falls_back(execution):
    x = execution(fixture_only=False)
    with pytest.raises(ValueError,match='production_provider_unavailable'):
        x.runner.process_batch(ACCOUNT, maximum=1)
    assert not x.adapter.requests and not rows(x,'knowledge_seals')


def test_capacity_refusal_is_not_a_completed_record(execution):
    x = execution()
    x.repository.max_storage_bytes = 1
    with pytest.raises(ValueError,match='storage_full'):
        x.runner.process_batch(ACCOUNT, maximum=1)
    assert not x.adapter.requests and not rows(x,'knowledge_jobs')
    with x.f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()


def identity_only(x):
    return replace(x.policy,text_analysis_authority=None,text_analysis_fence=None)


@pytest.mark.parametrize('mode',['paused','retired'])
def test_identity_only_enrollment_replays_without_module_or_dependency_providers(execution,mode):
    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    calls = len(x.adapter.requests)
    original_jobs = rows(x, 'knowledge_jobs')
    original_attempts = rows(x, 'knowledge_attempts')
    original_record = bytes(rows(x,'knowledge_results')[0]['payload'])
    original_manifest = rows(x,'knowledge_seals')[0]['manifest_sha256']
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db,x.enrollment.enrollment_id,mode,policy=x.policy)
    x.authority.revoke(x.context.reference_id)
    x.runner.canonical_execution = CanonicalFindingsExecution(x.repository,x.authority,
        enrollment_id=x.enrollment.enrollment_id,identity_policy=identity_only(x))
    assert x.runner.canonical_execution.lifecycle is None
    assert x.runner.canonical_execution.evidence is None
    assert x.runner.canonical_execution.policy.text_analysis_authority is None
    x.runner.dependencies.adapter = None
    x.runner.dependencies.ready = lambda p:False
    class AbsentDependencies:
        def ready(self,*args): pytest.fail('dependency readiness on retained replay')
        def retain(self,*args): pytest.fail('dependency acquisition on retained replay')
    x.runner.dependencies = AbsentDependencies()
    source_ref = rows(x,'knowledge_results')[0]['source_ref']
    assert x.runner.findings.retry(ACCOUNT,source_ref)
    # Pause leaves the explicit retry to replay the seal. Retirement restores
    # the receipt during reconciliation, before a batch can claim it.
    assert x.runner.process_batch(ACCOUNT, maximum=1) is (mode == 'paused')
    assert_done(x.runner, original_record, x.profile)
    assert len(x.adapter.requests) == calls
    assert rows(x, 'knowledge_jobs') == original_jobs
    assert rows(x, 'knowledge_attempts') == original_attempts
    assert bytes(rows(x,'knowledge_results')[0]['payload']) == original_record
    assert rows(x,'knowledge_seals')[0]['manifest_sha256'] == original_manifest


def test_erased_child_receipt_is_found_without_recreating_execution(execution):
    from app.persistence.retention import CreatorVaultRetention
    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    job_id = rows(x,'knowledge_seals')[0]['job_id']
    with x.repository.database.read() as db:
        _, _, (member,) = x.repository.read_sealed_plan_in(db, job_id, policy=x.policy)
    calls = len(x.adapter.requests)
    CreatorVaultRetention(x.repository.database,clock=lambda:x.f.clock.now).delete_message(ACCOUNT,'m-0-0')
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db,x.enrollment.enrollment_id,'retired',policy=x.policy)
        receipt = x.jobs.find_child_in(db,x.enrollment.enrollment_id,member,policy=identity_only(x))
        assert receipt.job_id == job_id and receipt.state == 'result_deleted'
    x.runner.canonical_execution = CanonicalFindingsExecution(x.repository,x.authority,
        enrollment_id=x.enrollment.enrollment_id,identity_policy=identity_only(x))
    x.runner.findings.retry(ACCOUNT,member.source.source_ref)
    assert x.runner.process_batch(ACCOUNT, maximum=1) is False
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
        x.runner.process_batch(ACCOUNT, maximum=1)
    assert not x.adapter.requests and not rows(x,'knowledge_seals')
    assert len(rows(x,'knowledge_jobs')) == int(unfinished)


def test_historical_profile_record_decoding_preserves_omitted_defaults(execution):
    from app.nlp import v2

    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    raw = bytes(rows(x, 'knowledge_results')[0]['payload'])
    record = v2.read_record(raw, profile=x.profile)
    legacy = json.loads(canonical_bytes(record))
    del legacy['tasks'][0]['result']['payload']['task_contract']
    old = json.dumps(legacy).encode()
    assert v2.read_profile_record(x.profile, old) == record
    with pytest.raises(ValueError, match='nlp_profile_mismatch'):
        v2.read_profile_record(x.profile.model_copy(update={'revision': 'other'}), old)
    assert bytes(rows(x, 'knowledge_results')[0]['payload']) == raw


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


def test_startup_keeps_the_saved_report_without_a_graph(execution, tmp_path, monkeypatch):
    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    publication, _ = report_reader(x, tmp_path, monkeypatch)
    before = publication()
    _unrelated_writes(x)(1)
    assert x.f.stores.projections.reconcile_startup() == dict(retired=0, activated=0, completed=0, cancelled=0)
    assert publication() == before
    assert x.f.stores.projections.get(ACCOUNT) is None


@pytest.mark.parametrize('same_account', [False, True])
def test_report_read_completes_during_steady_writes(execution, tmp_path, monkeypatch, same_account):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import time

    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    publication, _ = report_reader(x, tmp_path, monkeypatch)
    before = publication()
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

    def wait_for_writes():
        start.set()
        assert ongoing.wait(5)

    with ThreadPoolExecutor(max_workers=1) as writer:
        writes = writer.submit(write_until_finished)
        started = time.monotonic()
        try:
            assert publication(wait_for_writes) == before
        finally:
            stop.set()
            start.set()
        assert writes.result() >= 3
        assert time.monotonic() - started < 30


def test_edit_during_report_capture_does_not_acknowledge_newer_work(execution, monkeypatch, tmp_path):
    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    publication, _ = report_reader(x, tmp_path, monkeypatch)
    assert publication()
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','m-0-0',2,1)", (ACCOUNT,))
    apply = x.maintenance._apply
    def edit(*args, **kwargs):
        with x.repository.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='changed',content_hash='changed' "
                       "WHERE creator_account_id=? AND message_id='m-0-0'", (ACCOUNT,))
            advance(db)
        return apply(*args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(x.maintenance, '_apply', edit)
        assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    assert publication()
    with x.repository.database.read() as db:
        heads = db.execute('SELECT change_revision,findings_applied_revision,dirty_count FROM analytics_change_heads '
                           'WHERE creator_account_id=?', (ACCOUNT,)).fetchone()
        assert heads[0] > heads[1] and heads[2] > 0
    assert x.maintenance.run(ACCOUNT).complete
    assert publication()
    with x.runner.findings.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
    assert len(x.adapter.requests) == 1


@pytest.mark.parametrize('slow', ['open', 'cleanup'])
def test_report_deadline_includes_auth_snapshot_open_and_cleanup(execution, monkeypatch, tmp_path, slow):
    from contextlib import contextmanager
    from app.analytics import query_execution
    x = execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    original = query_execution.QuestionBudget
    monkeypatch.setattr(query_execution, 'QuestionBudget', lambda limits: original(limits, monotonic=lambda: elapsed))
    elapsed = 0
    publication, identity = report_reader(x, tmp_path, monkeypatch)
    snapshot = identity.auth.database.read_snapshot
    calls = 0

    @contextmanager
    def delayed():
        nonlocal calls, elapsed
        calls += 1
        if slow == 'open':
            elapsed = 11
        with snapshot() as db:
            yield db
        if slow == 'cleanup' and calls == 2:
            elapsed = 11

    monkeypatch.setattr(identity.auth.database, 'read_snapshot', delayed)
    with pytest.raises(query_execution.QuestionLimitExceeded):
        publication()
    assert elapsed == 11

def _begin_for_writer_test(x):
    original = x.runner._read(ACCOUNT, EvidenceLocation(conversation_id='chat-0', message_id='m-0-0'),
                              x.runner._budget())
    work = x.owner.begin(x.profile, original, lease_seconds=60)
    assert work is not None and work.attempt is not None
    return original, work


def test_compact_failure_requires_eligible_live_attempt(execution):
    x = execution()
    _, work = _begin_for_writer_test(x)
    x.f.clock.now += timedelta(seconds=61)
    with pytest.raises(ValueError, match='knowledge_terminal_time_invalid'):
        x.owner.finish_without_output(work, 'unsupported_input')
    assert rows(x, 'text_analysis_intents')[0]['state'] == 'running'
    assert not rows(x, 'knowledge_result_profiles')


def test_terminal_job_exact_retry_without_owner(execution):
    x = execution()
    original, work = _begin_for_writer_test(x)
    assert x.owner.finish_without_output(work, 'record_limit').state == 'failed'
    row = rows(x, 'knowledge_jobs')[0]
    assert row['job_attempt_id'] is None and row['lease_expires_at'] is None
    assert row['profile'] == b'' and row['terminal_profile'] == x.profile.identity_digest()
    assert len(row['retry_sha256']) == 64
    assert not rows(x, 'knowledge_attempts')
    assert rows(x, 'knowledge_meter')[0]['live_jobs'] == rows(x, 'knowledge_meter')[0]['live_bytes'] == 0
    assert rows(x, 'knowledge_result_profiles')[0]['digest'] == x.profile.identity_digest()
    assert x.owner.finish_without_output(work, 'record_limit').state == 'failed'
    changed = replace(work, attempt=work.attempt.model_copy(update={
        'lease_expires_at': work.attempt.lease_expires_at + 1,
    }))
    with pytest.raises(ValueError, match='knowledge_terminal_retry_invalid'):
        x.owner.finish_without_output(changed, 'record_limit')
    assert x.owner.begin(x.profile, original, lease_seconds=60).terminal_reason == 'record_limit'


def _update_retained_source(x, job_id, assignments, values):
    with x.repository.database.transaction() as db:
        trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='knowledge_sources_immutable'").fetchone()[0]
        db.execute('DROP TRIGGER knowledge_sources_immutable')
        db.execute(f'UPDATE knowledge_sources SET {assignments} WHERE job_id=?', (*values, job_id))
        db.execute(trigger)


@pytest.mark.parametrize('column, value', [('ordinal', 1), ('message_id', 'm-0-9'), ('participant_id', 'other')],
                         ids=('ordinal', 'message', 'participant'))
@pytest.mark.parametrize('retry', (False, True), ids=('running', 'retry'))
def test_terminal_completion_refuses_inconsistent_source_columns(execution, column, value, retry):
    x = execution()
    _, work = _begin_for_writer_test(x)
    if retry:
        assert x.owner.finish_without_output(work, 'record_limit').state == 'failed'
    _update_retained_source(x, work.job_id, f'{column}=?', (value,))
    with pytest.raises(ValueError, match='knowledge_inventory_invalid'):
        x.owner.finish_without_output(work, 'record_limit')
    assert rows(x, 'text_analysis_intents')[0]['state'] == ('failed' if retry else 'running')
    assert len(rows(x, 'knowledge_attempts')) == (0 if retry else 1)


@pytest.mark.parametrize('phase', ('running', 'retry', 'replay'))
def test_terminal_completion_refuses_substituted_source(execution, phase):
    from app.models.knowledge_contributions import SourceMemberSpec

    x = execution()
    original, work = _begin_for_writer_test(x)
    if phase != 'running':
        assert x.owner.finish_without_output(work, 'record_limit').state == 'failed'
    with x.repository.database.transaction() as db:
        insert_message(db, 'chat-0', 'm-0-9', x.f.clock.now)
        advance(db)
    source = x.runner._read(ACCOUNT, EvidenceLocation(conversation_id='chat-0', message_id='m-0-9'),
                            x.runner._budget())
    binding = x.repository.source_guard.binding(source)
    substitute = SourceMemberSpec(ordinal=0, location=source.location.model_dump(), source=binding,
        source_revision=source.source_revision, text_sha256=hashlib.sha256(source.text.encode()).hexdigest())
    raw = canonical_bytes(substitute)
    with x.repository.database.read() as db:
        assert db.execute('SELECT length(document) FROM knowledge_sources WHERE job_id=?',
                          (work.job_id,)).fetchone()[0] == len(raw)
    _update_retained_source(x, work.job_id, 'message_id=?,participant_id=?,source_ref=?,document=?',
                            ('m-0-9', source.sender_id, binding.source_ref, raw))
    with pytest.raises(ValueError, match='knowledge_inventory_invalid'):
        if phase == 'replay':
            x.owner.begin(x.profile, original, lease_seconds=60)
        else:
            x.owner.finish_without_output(work, 'record_limit')
    assert rows(x, 'text_analysis_intents')[0]['state'] == ('running' if phase == 'running' else 'failed')


@pytest.mark.parametrize('after_admission', (False, True), ids=('catalog', 'completion'))
def test_terminal_completion_refuses_missing_state_trigger(execution, monkeypatch, after_admission):
    x = execution()
    _, work = _begin_for_writer_test(x)
    if after_admission:
        intern = x.repository._intern_profile

        def without_trigger(db, profile):
            db.execute('DROP TRIGGER text_analysis_job_state')
            return intern(db, profile)

        monkeypatch.setattr(x.repository, '_intern_profile', without_trigger)
    else:
        with x.repository.database.transaction() as db:
            db.execute('DROP TRIGGER text_analysis_job_state')
    error = 'knowledge_receipt_invalid' if after_admission else 'knowledge_durable_catalog'
    with pytest.raises(ValueError, match=error):
        x.owner.finish_without_output(work, 'record_limit')
    assert rows(x, 'text_analysis_intents')[0]['state'] == 'running'
    assert rows(x, 'text_analysis_intents')[0]['terminal_reason'] is None
    assert rows(x, 'knowledge_jobs')[0]['state'] == 'running'
    assert len(rows(x, 'knowledge_attempts')) == 1
    assert not rows(x, 'knowledge_result_profiles')


@pytest.mark.parametrize('statement', (
    'INSERT INTO knowledge_members', 'INSERT INTO knowledge_result_profiles', 'INSERT INTO knowledge_seals', 'INSERT INTO knowledge_results',
    "UPDATE text_analysis_intents SET state='committed'", 'DELETE FROM knowledge_jobs',
))
def test_atomic_promotion_crash_points(execution, monkeypatch, statement):
    from app.analytics.nlp_findings_store import source_binding
    from app.nlp import v2

    x = execution()
    original, work = _begin_for_writer_test(x)
    binding = source_binding(original)
    tasks = []
    for task in x.profile.bindings:
        component = x.profile.component(task.component_id)
        result = dict(component_id=component.component_id, component_sha256=component.identity_digest(),
            text_sha256=hashlib.sha256(original.text.encode()).hexdigest(),
            payload=dict(task=task.task, outcome='assessed_no_match', reason='none', findings=[],
                coverage=dict(source_codepoints=len(original.text), examined=[dict(start=0, end=len(original.text))],
                              excluded=[], limits_reached=[])))
        tasks.append(v2.StoredTask.model_validate_json(json.dumps(dict(
            source=binding.model_dump(), profile_sha256=x.profile.identity_digest(), result=result))))
    frame = v2.encode_record(v2.EnrichmentRecord(source=binding, profile=x.profile,
        analyzed_at='2026-09-18T12:00:00Z', tasks=tuple(tasks)))
    with x.repository.database.read() as db:
        kind = type(db)
    execute = kind.execute

    def crash(connection, sql, parameters=()):
        result = execute(connection, sql, parameters)
        if sql.startswith(statement):
            raise RuntimeError('interrupted promotion')
        return result

    with monkeypatch.context() as patch:
        patch.setattr(kind, 'execute', crash)
        with pytest.raises(RuntimeError, match='interrupted promotion'):
            x.owner.seal(work, frame)
    assert rows(x, 'text_analysis_intents')[0]['state'] == 'running'
    for table in ('knowledge_result_profiles', 'knowledge_seals', 'knowledge_results',
                  'knowledge_members', 'knowledge_retired_intents', 'knowledge_retirement_epochs'):
        assert not rows(x, table)
    assert len(rows(x, 'knowledge_jobs')) == len(rows(x, 'knowledge_attempts')) == 1
    x.owner.seal(work, frame)
    assert rows(x, 'text_analysis_intents')[0]['state'] == 'committed'
