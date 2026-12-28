"""Invented task selections through authenticated descriptors and published reads."""
import copy
from datetime import timedelta
import json
from pathlib import Path

from pydantic import TypeAdapter, ValidationError
import pytest

from app.analytics.errors import InvalidAnalyticsRequest, ProjectionUnavailable
from app.analytics.nlp_record_validation import validate_source_bound_record
from app.models.insights import FindingsCategoryFilter, FindingsResponse, FindingsRequest
from app.nlp import profile_authentication as authentication, v2
from app.nlp.contracts import NlpBoundaryError
from app.nlp.profiles import AnalysisProfile, SubsetAnalysisProfile, canonical_bytes, read_profile
from tests.evidence_cards import read_card
from tests.continuous_analytics_fixture import ACCOUNT, make_fixture, cleanup, advance
from tests.test_nlp_processing_publication import ConformanceAdapter, failed_response
from tests.test_nlp_profile_authentication import keys, sign
from tests.test_nlp_record_validation import case, frame
from tools.generate_nlp_contracts import documents_v3, fixtures_v3

pytestmark = pytest.mark.ci_tier('integration')
ROOT = Path(__file__).resolve().parents[1]


def selected(kind='mentions'):
    return read_profile(json.dumps(fixtures_v3()[kind + '-profile.json']))


def test_shared_v3_schema_and_fixtures_are_generated_and_versioned():
    from jsonschema import Draft202012Validator
    for name, schema in documents_v3().items():
        assert json.loads((ROOT / 'shared/nlp/v3' / name).read_text()) == schema
    for name, value in fixtures_v3().items():
        assert json.loads((ROOT / 'shared/nlp/v3/fixtures' / name).read_text(encoding='utf-8')) == value
        if name.endswith('profile.json'):
            Draft202012Validator(documents_v3()['AnalysisProfile.schema.json']).validate(value)
    assert selected().identity_digest() != selected('joint').identity_digest()


@pytest.mark.parametrize('kind', ['mentions', 'joint'])
def test_signature_domains_do_not_cross_profile_versions(kind):
    profile = selected(kind)
    raw = canonical_bytes(profile)
    observed = authentication.authenticate_profile(sign(raw, typ=authentication.SUBSET_PROFILE_JWS_TYPE),
        trusted_nlp_keys=keys(), expected_profile_sha256=profile.identity_digest())
    assert observed.profile == profile
    with pytest.raises(authentication.ProfileAuthenticationRejected):
        authentication.authenticate_profile(sign(raw), trusted_nlp_keys=keys(), expected_profile_sha256=profile.identity_digest())
    legacy = AnalysisProfile.model_validate_json((ROOT / 'shared/nlp/v2/fixtures/joint-profile.json').read_bytes())
    with pytest.raises(authentication.ProfileAuthenticationRejected):
        authentication.authenticate_profile(sign(canonical_bytes(legacy), typ=authentication.SUBSET_PROFILE_JWS_TYPE),
            trusted_nlp_keys=keys(), expected_profile_sha256=legacy.identity_digest())


@pytest.mark.parametrize('fault', ['unknown', 'duplicate_json', 'missing_version', 'non_object'])
def test_profile_dispatch_and_authentication_refuse_malformed_versions(fault):
    profile = selected()
    raw = canonical_bytes(profile)
    if fault == 'unknown': raw = raw.replace(b'nlp-profile.v3', b'nlp-profile.v9')
    elif fault == 'duplicate_json': raw = b'{"schema_version":"nlp-profile.v2",' + raw[1:]
    elif fault == 'missing_version':
        value = profile.model_dump(mode='json')
        del value['schema_version']
        raw = json.dumps(value).encode()
    else: raw = b'[]'
    with pytest.raises(ValueError): read_profile(raw)
    with pytest.raises(authentication.ProfileAuthenticationRejected):
        authentication.authenticate_profile(sign(raw, typ=authentication.SUBSET_PROFILE_JWS_TYPE),
            trusted_nlp_keys=keys(), expected_profile_sha256=profile.identity_digest())


@pytest.mark.parametrize('family', [[], {}, True, 1, None])
def test_non_string_version_dispatch_has_fixed_boundary_errors(family):
    raw = json.dumps({'schema_version': family}).encode()
    with pytest.raises(ValueError, match='invalid profile version'):
        read_profile(raw)
    with pytest.raises(NlpBoundaryError, match='^nlp_invalid_snapshot$'):
        v2.decode_snapshot(raw)
    with pytest.raises(authentication.ProfileAuthenticationRejected, match='^NLP profile authentication failed$'):
        authentication.authenticate_profile(sign(raw, typ=authentication.SUBSET_PROFILE_JWS_TYPE),
            trusted_nlp_keys=keys(), expected_profile_sha256=selected().identity_digest())


@pytest.mark.parametrize('outcome', ['assessed_findings', 'assessed_no_match', 'partial', 'uncertain', 'unsupported', 'failed', 'unprocessed'])
def test_subset_worker_preserves_outcome_meanings(outcome):
    profile = selected()
    request = v2.validate_request(profile, json.dumps(fixtures_v3()['mentions-request.json']).encode())
    value = fixtures_v3()['mentions-response.json']
    payload = value['items'][0]['tasks'][0]['payload']
    payload['outcome'] = outcome
    payload['reason'] = {'partial': 'limit_reached', 'uncertain': 'below_threshold',
        'unsupported': 'unsupported_input', 'failed': 'worker_failure', 'unprocessed': 'dependency_unavailable'}.get(outcome, 'none')
    if outcome not in ('assessed_findings', 'partial'): payload['findings'] = []
    if outcome == 'partial':
        payload['coverage'].update(examined=[{'start': 0, 'end': 6}], excluded=[{'start': 6, 'end': 11}], limits_reached=['windows'])
        payload['findings'] = payload['findings'][:1]
    result = v2.validate_response(profile, request, json.dumps(value).encode())
    assert result.items[0].tasks[0].payload.outcome == outcome
    assert [t.payload.task for t in result.items[0].tasks] == ['concept_mentions']


@pytest.mark.parametrize('fault', ['empty', 'duplicate', 'unbound', 'undeclared_component_task', 'legacy_version'])
def test_profile_subset_is_exact_not_a_partial_legacy_profile(fault):
    document = selected().model_dump(mode='json')
    if fault == 'empty': document['bindings'] = []
    elif fault == 'duplicate': document['bindings'] *= 2
    elif fault == 'unbound': document['bindings'][0]['component_id'] = 'missing'
    elif fault == 'undeclared_component_task': document['components'][0]['tasks'] = fixtures_v3()['joint-profile.json']['components'][0]['tasks']
    else: document['schema_version'] = 'nlp-profile.v2'
    with pytest.raises(ValueError): read_profile(json.dumps(document))


def test_source_bound_v3_record_preserves_repeated_unicode_and_refuses_topic_substitution():
    _, source, document = case()
    profile = selected()
    document.update(schema_version='nlp-result.v3', profile=profile.model_dump(mode='json'))
    document['tasks'] = [t for t in document['tasks'] if t['result']['payload']['task'] == 'concept_mentions']
    task = document['tasks'][0]
    task['profile_sha256'] = profile.identity_digest()
    task['result']['component_sha256'] = profile.components[0].identity_digest()
    record = validate_source_bound_record(profile, source, frame(document))
    assert [source.text[f.span.start:f.span.end] for f in record.tasks[0].result.payload.findings] == ['echo', 'echo']
    assert v2.read_record(v2.encode_record(record)) == record
    for fault in ('legacy_version', 'duplicate', 'missing', 'wrong_source'):
        bad = copy.deepcopy(document)
        if fault == 'legacy_version': bad['schema_version'] = 'nlp-result.v2'
        elif fault == 'duplicate': bad['tasks'] *= 2
        elif fault == 'missing': bad['tasks'] = []
        else: bad['source']['source_version'] = 'f' * 64
        with pytest.raises(NlpBoundaryError): validate_source_bound_record(profile, source, frame(bad))
    request = v2.validate_request(profile, json.dumps(fixtures_v3()['mentions-request.json']).encode())
    bad = fixtures_v3()['mentions-response.json']
    bad['items'][0]['tasks'].append(fixtures_v3()['joint-response.json']['items'][0]['tasks'][0])
    with pytest.raises(NlpBoundaryError): v2.validate_response(profile, request, json.dumps(bad).encode())


class Occurrences(ConformanceAdapter):
    def __call__(self, request, cancelled):
        value = json.loads(super().__call__(request, cancelled))
        for task in value['items'][0]['tasks']:
            payload = task['payload']
            if payload['task'] == 'concept_mentions':
                payload.update(outcome='assessed_findings', findings=[
                    {'concept_id': 'concept.synthetic', 'span': {'start': start, 'end': start + 4}}
                    for start in (2, 7)])
        return json.dumps(value).encode()


@pytest.fixture(params=['mentions', 'joint'])
def subset(request, tmp_path, monkeypatch):
    from tests.test_report_maintenance import report_session
    fixture = make_fixture(tmp_path, conversations=1, messages=2)
    try:
        with fixture.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='😀 echo echo'")
            advance(db)
        profile = selected(request.param)
        adapter = Occurrences(profile)
        with report_session(fixture, adapter, tmp_path, monkeypatch) as x:
            allowed = [True]

            def authorize(account):
                if not allowed[0]:
                    raise PermissionError('denied')

            x.runner.authorize = authorize
            fixture.report = x
            yield fixture, x.runner, profile, adapter, x.resources, x.read_policy, allowed
    finally:
        cleanup(fixture)


def publish(subset):
    from tests.test_report_maintenance import drain, maintained
    fixture, _, _, _, resources, policy, _ = subset
    x = fixture.report
    drain(x)
    maintained(x, fixture.clock.now.timestamp())
    publication = resources.findings(policy, None).publication
    plan = FindingsRequest(request_version='analytics-findings-request.v1',
                           expected_publication_id=publication.publication_id)
    return resources.findings(policy, plan), plan


def test_subset_processing_report_read_and_previous_window_use_only_declared_tasks(subset):
    fixture, runner, profile, adapter, resources, policy, _ = subset
    response, plan = publish(subset)
    declared = {b.task for b in profile.bindings}
    assert response.schema_version == 'analytics-findings.v5'
    assert {t.task for t in response.tasks} == declared
    assert {t.task: t.availability for t in response.task_availability} == {
        t: 'declared' if t in declared else 'not_declared' for t in ('message_topics', 'concept_mentions')}
    assert all(set(r.tasks) == declared and r.protocol == 'nlp-worker.v2' for r in adapter.requests)
    mentions = next(t for t in response.tasks if t.task == 'concept_mentions')
    assert mentions.rows[0].occurrences == 4 and mentions.rows[0].supporting_messages == 2
    spans = [e.reference.span for e in response.evidence_page.items if e.task == 'concept_mentions']
    assert sorted((s.start, s.end) for s in spans) == [(2, 6), (2, 6), (7, 11), (7, 11)]
    resolved = read_card(resources, policy, response.evidence_page.items[-1].reference)
    assert resolved.anchor.text == '😀 echo echo'
    bounded = resources.findings(policy, plan.model_copy(update={
        'start_date': fixture.clock.now - timedelta(days=9), 'end_date': fixture.clock.now}))
    assert {t.task for t in bounded.comparison.tasks} == declared
    assert TypeAdapter(FindingsResponse).validate_json(response.model_dump_json()) == response
    with fixture.repositories.database.read() as db:
        payloads = [row[0] for row in db.execute('SELECT payload FROM knowledge_results')]
    assert len(payloads) == 2 and all(json.loads(raw)['schema_version'] == 'nlp-result.v4' for raw in payloads)
    records = [v2.read_record(raw, profile=profile) for raw in payloads]
    assert all({task.result.payload.task for task in record.tasks} == declared for record in records)
    assert response.publication.profile_sha256 == 'sha256:' + profile.identity_digest()


def test_subset_failure_does_not_publish_undeclared_no_match(subset):
    _, runner, profile, _, _, _, _ = subset
    adapter = runner.dependencies.adapter
    runner.dependencies.adapter = lambda *args: failed_response(adapter(*args))
    response, _ = publish(subset)
    assert all(t.failed_messages == 2 and t.complete_messages == 0 and
               all(row.occurrences == 0 and row.share_of_complete_messages is None for row in t.rows)
               for t in response.tasks)
    assert {t.task for t in response.tasks} == {b.task for b in profile.bindings}


def test_subset_category_keeps_availability_and_refuses_undeclared_task(subset):
    _, _, profile, _, resources, policy, _ = subset
    original, plan = publish(subset)
    mentions = next(t for t in original.tasks if t.task == 'concept_mentions')
    pair = FindingsCategoryFilter(task='concept_mentions', category_id=mentions.rows[0].category_id)
    response = resources.findings(policy, plan.model_copy(update={'category_filter': pair}))
    assert response.schema_version == 'analytics-findings.v5'
    assert response.tasks == original.tasks and response.comparison == original.comparison
    assert response.task_availability == original.task_availability
    assert TypeAdapter(FindingsResponse).validate_json(response.model_dump_json()) == response
    if not any(b.task == 'message_topics' for b in profile.bindings):
        with pytest.raises(InvalidAnalyticsRequest):
            resources.findings(policy, plan.model_copy(update={'category_filter':
                FindingsCategoryFilter(task='message_topics', category_id='topic.synthetic')}))


@pytest.mark.parametrize('change', ['authorization', 'source', 'selection'])
def test_subset_late_changes_never_complete_claim(subset, change):
    fixture, runner, profile, adapter, _, _, allowed = subset
    def before():
        if change == 'authorization': allowed[0] = False
        elif change == 'selection': runner.findings.select(ACCOUNT, profile)
        else:
            with fixture.repositories.database.transaction() as db:
                db.execute("UPDATE account_messages SET text='different'")
                advance(db)
    adapter.before = before
    try:
        assert not runner.process_batch(ACCOUNT, maximum=1)
    except PermissionError:
        assert change == 'authorization'
    except ValueError:
        assert change == 'source'
    assert adapter.requests
    with fixture.repositories.database.read() as db:
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_members').fetchone()
    with fixture.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='done'").fetchone()


def test_subset_removal_and_reselection_require_a_new_publication(subset):
    from app.persistence.findings_selection import remove_in, select_in
    fixture, _, profile, adapter, resources, policy, _ = subset
    previous, plan = publish(subset)
    count = len(adapter.requests)
    x = fixture.report
    with x.repository.database.transaction() as db:
        remove_in(db, ACCOUNT)
    with pytest.raises(ProjectionUnavailable):
        resources.findings(policy, plan)
    with x.repository.database.transaction() as db:
        select_in(db, x.installation, ACCOUNT, profile.identity_digest(), enrollment=x.enrollment.enrollment_id)
    with pytest.raises(ProjectionUnavailable):
        resources.findings(policy, plan)
    restored, _ = publish(subset)
    assert restored.tasks == previous.tasks and len(adapter.requests) == count
    assert restored.publication.profile_sha256 == previous.publication.profile_sha256
    assert restored.publication.publication_id != previous.publication.publication_id
    with pytest.raises(ProjectionUnavailable):
        resources.findings(policy, plan)


def test_subset_erasure_revokes_published_read_and_evidence(subset):
    from app.analytics.evidence import EvidenceUnavailable
    from app.persistence.retention import CreatorVaultRetention
    fixture, _, _, _, resources, policy, _ = subset
    response, plan = publish(subset)
    reference = response.evidence_page.items[0].reference
    CreatorVaultRetention(fixture.repositories.database, clock=lambda: fixture.clock.now).delete_all(ACCOUNT)
    with pytest.raises(ProjectionUnavailable): resources.findings(policy, plan)
    with pytest.raises(EvidenceUnavailable): read_card(resources, policy, reference)


def test_shared_published_subset_wire_fixture(subset, tmp_path):
    fixture, _, profile, _, resources, policy, _ = subset
    response, plan = publish(subset)
    comparison = resources.findings(policy, plan.model_copy(update={
        'start_date': fixture.clock.now - timedelta(days=9), 'end_date': fixture.clock.now}))
    reference = next(e.reference for e in response.evidence_page.items
                     if e.task == 'concept_mentions' and e.reference.span.start == 7)
    evidence = read_card(resources, policy, reference)
    kind = 'mentions' if len(profile.bindings) == 1 else 'joint'
    for name, value in (
        (f'findings-response-{kind}.v5.json', response.model_dump(mode='json')),
        (f'findings-comparison-{kind}.v5.json', comparison.model_dump(mode='json')),
        (f'findings-evidence-{kind}.v5.json', {'account_id': ACCOUNT, 'resolved_evidence': evidence.model_dump(mode='json')})):
        path = tmp_path / name
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(path)


def test_subset_endpoint_preserves_declared_availability(subset, monkeypatch, tmp_path):
    from tests.test_recurring_report_route import report_client
    fixture = subset[0]
    response, plan = publish(subset)
    with report_client(fixture.report, tmp_path / 'http.sqlite3', monkeypatch) as (client, _, _):
        result = client.get('/api/v1/insights/findings', params=plan.model_dump(mode='json', exclude_none=True))
    assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
    assert TypeAdapter(FindingsResponse).validate_json(result.content) == response


@pytest.mark.parametrize('fault', ['availability', 'duplicate_task', 'extra_comparison', 'extra_evidence'])
def test_subset_read_contract_refuses_undeclared_results(subset, fault):
    _, _, profile, _, _, _, _ = subset
    response, _ = publish(subset)
    value = response.model_dump(mode='json')
    if fault == 'availability': value['task_availability'][0]['availability'] = 'not_declared' if len(profile.bindings) == 2 else 'declared'
    elif fault == 'duplicate_task': value['tasks'] = [value['tasks'][0], value['tasks'][0]]
    elif fault == 'extra_comparison': value['comparison']['tasks'] = value['tasks']
    else:
        value['evidence_page']['items'][0]['task'] = 'message_topics' if len(profile.bindings) == 1 else 'invalid'
    with pytest.raises(ValidationError): TypeAdapter(FindingsResponse).validate_json(json.dumps(value))


def test_signed_subset_dependency_storage_restart_selection_rollback_and_withdrawal(tmp_path):
    from tests.test_nlp_dependencies import Environment
    e = Environment(tmp_path)
    try:
        e.selected()
        legacy = e.profile
        document = legacy.model_dump(mode='json')
        document.update(schema_version='nlp-profile.v3', revision='mentions')
        document['bindings'] = [b for b in document['bindings'] if b['task'] == 'concept_mentions']
        component = document['components'][0]
        component['tasks'] = [t for t in component['tasks'] if t['task'] == 'concept_mentions']
        component['executed_labels'] = [t for t in component['executed_labels'] if t['task'] == 'concept_mentions']
        e.profile = read_profile(json.dumps(document))
        digest = e.profile.identity_digest()
        e.approved.add(digest)
        e.objects['profiles/' + digest] = sign(canonical_bytes(e.profile), typ=authentication.SUBSET_PROFILE_JWS_TYPE)
        e.service.learn(e.catalog(sequence=2))
        e.selected()
        assert read_profile(e.findings.state(ACCOUNT)['profile_json']) == e.profile
        assert read_profile(e.findings.state(ACCOUNT)['previous_profile_json']) == legacy
        assert e.service.ready(e.profile)
        assert e.service.close()
        e.service = e.construct()
        e.service.start()
        assert not e.service.ready(e.profile)
        e.service.prepare_installed(digest)
        assert e.service.ready(e.profile)
        e.service.prepare_installed(legacy.identity_digest())
        e.service.select(ACCOUNT, None, None, rollback=True)
        assert read_profile(e.findings.state(ACCOUNT)['profile_json']) == legacy
        assert read_profile(e.findings.state(ACCOUNT)['previous_profile_json']) == e.profile
        e.service.learn(e.catalog(sequence=3, withdrawals=[digest]))
        with pytest.raises(ValueError): e.service.select(ACCOUNT, None, None, rollback=True)
        assert read_profile(e.findings.state(ACCOUNT)['profile_json']) == legacy
    finally:
        assert e.service.close()
        cleanup(e.fixture)
