"""Authenticated report cuts independent of graph readiness."""
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.analytics import licensed_pipeline
from app.analytics.opaque_refs import account_ref
from app.analytics.query_runtime import QuestionResources
from app.api import security
from app.api.endpoints.insights import router
from app.api.security import webauthn_session_token
from app.core.config import settings
from app.security.activation_gate import reset_activation
from app.services import insights_service
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_report_maintenance import _message_update, authority_basis, drain, env, maintained, report_rows
from tests.test_text_analysis_identity import make_identity_fixture

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
PUBLICATION = '/api/v1/insights/findings/publication'


@contextmanager
def report_client(x, path, monkeypatch, *, organization=None, navigation=None):
    with monkeypatch.context() as patch:
        context = x.runner.canonical_execution.context
        patch.setattr(settings, 'websocket_auth_mode', 'local_session')
        patch.setattr(settings, 'bridge_origin', 'http://testserver')
        patch.setattr(settings, 'identity_binding_source', 'verified_grants')
        scope = {name: getattr(context, name) for name in
                 ('organization_id', 'installation_id', 'installation_key_id', 'installation_key_jkt')}
        if organization is not None:
            scope['organization_id'] = organization
        identity = make_identity_fixture(path, creator_account_id=ACCOUNT, now=x.f.clock.now, scope=scope)
        patch.setattr(settings, 'auth_database_path', identity.auth.database.path)
        patch.setattr(security, 'SQLiteAuthenticationStore', lambda _: identity.auth)
        patch.setattr(licensed_pipeline, '_auth_store', lambda _: identity.auth)
        scheduled = []
        resources = QuestionResources(x.f.source, x.f.pipeline, clock=lambda: x.f.clock.now,
                                      findings_navigation=navigation)
        scheduler = SimpleNamespace(request_report_maintenance=scheduled.append, closed=False)
        patch.setattr(insights_service, 'analytics_runtime',
                      lambda: SimpleNamespace(questions=resources, scheduler=scheduler, source=x.f.source))
        app = FastAPI()
        app.include_router(router)
        reset_activation()
        try:
            with TestClient(app) as client:
                token = webauthn_session_token(identity.policy.identity, identity.session.session_value)
                client.cookies.set(settings.bridge_session_cookie_name, token)
                client.headers.update({'Origin': 'http://testserver', 'X-CSRF-Token': identity.session.csrf_value})
                yield client, scheduled, identity
        finally:
            resources.close()
            reset_activation()


def test_readiness_is_bound_to_the_actual_cut_without_a_graph(env, tmp_path, monkeypatch):
    x = env()
    drain(x)
    maintained(x, x.cut)
    sources, _, state = report_rows(x)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, scheduled, _):
        response = client.get(PUBLICATION)
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        result = response.json()
        assert result['schema_version'] == 'analytics-findings-readiness.v1'
        assert result['availability'] == 'available' and result['processing_mode'] == 'enabled'
        reference = result['publication']
        assert reference['schema_version'] == 'analytics-findings-publication.v1'
        assert reference['account_ref'] == account_ref(ACCOUNT)
        assert reference['profile_sha256'] == 'sha256:' + x.profile.identity_digest()
        assert reference['publication_id'] == state['publication_id']
        assert UUID(reference['publication_id']).version == 4
        assert reference['source_revision'] == state['source_revision']
        assert reference['publication_revision'] == state['publication_revision']
        assert datetime.fromisoformat(reference['cut_at']) == x.now
        assert {t['task'] for t in result['coverage']} == {'message_topics', 'concept_mentions'}
        for task in result['coverage']:
            assert task['eligible_messages'] == len(sources)
            assert task['scan_complete'] == bool(state['scan_complete'])
            assert task['eligible_messages'] == sum(task[key + '_messages'] for key in
                ('complete', 'partial', 'pending', 'failed', 'unsupported', 'uncertain'))
        assert client.get(PUBLICATION).json() == result
        assert not scheduled
        assert client.get(PUBLICATION, params={'expected_generation': 1}).status_code == 422
        client.cookies.clear()
        assert client.get(PUBLICATION).status_code in (401, 403)
    with x.f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM projection_generations").fetchone()


def test_publication_refuses_unknown_scope_and_removed_view(env, tmp_path, monkeypatch):
    x = env()
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'other', monkeypatch, organization=str(uuid4())) as (client, _, __):
        assert client.get(PUBLICATION).status_code == 503
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        assert client.get(PUBLICATION).status_code == 200
        with x.repository.database.transaction() as db:
            db.execute("UPDATE findings_selections SET state='removed',enrollment_id=NULL,profile_sha256=NULL,"
                       "selection_version=selection_version+1 WHERE creator_account_id=?", (ACCOUNT,))
        assert client.get(PUBLICATION).status_code == 503
        maintained(x, x.cut)
        status = client.get(PUBLICATION)
        assert status.status_code == 200
        result = status.json()
        assert result['availability'] == 'unavailable' and result['unavailable_reason'] == 'not_prepared'
        assert result['coverage'] == [] and result['publication']['profile_sha256'] is None


def test_recheck_expiry_after_worker_and_reject_clock_rollback(env, tmp_path, monkeypatch):
    x = env()
    maintained(x, x.cut)
    end = x.now + timedelta(seconds=5)
    with x.f.stores.database.transaction() as db:
        db.execute('UPDATE nlp_report_state SET earliest_expiry=?', (end.timestamp(),))
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        fetch = insights_service.fetch_findings

        async def late(policy, request):
            result = await fetch(policy, request)
            x.f.clock.now = end
            return result
        monkeypatch.setattr(insights_service, 'fetch_findings', late)
        response = client.get(PUBLICATION)
        assert response.status_code == 503 and response.json()['detail']['code'] == 'report_expired'
        assert response.headers['cache-control'] == 'no-store'
        x.f.clock.now = x.now
        monkeypatch.setattr(insights_service, 'fetch_findings', fetch)
        assert client.get(PUBLICATION).status_code == 503


REPORT = '/api/v1/insights/findings/recurring-mentions'
EVIDENCE = '/api/v1/insights/questions/evidence'


def _pin(client):
    reference = client.get(PUBLICATION).json()['publication']
    return {'expected_publication_id': reference['publication_id'], 'request_version': 'analytics-findings-request.v1'}


def test_stale_page_does_not_cancel_current_read_or_revoke_its_quote(env, tmp_path, monkeypatch):
    from app.models.recurring_mentions import RecurringMentionsRequest

    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, scheduled, identity):
        old = _pin(client)
        with x.repository.database.transaction() as db:
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','a1',2,1)", (ACCOUNT,))
        maintained(x, x.cut)
        current = _pin(client)
        assert current != old
        owner = insights_service.analytics_runtime().questions
        registered = client.get(REPORT, params=current).json()['evidence_page']['items'][-1]['reference']
        epoch = owner.evidence.binding_epoch
        refused = []

        def overlap():
            # The newer request already holds a read slot and captured its
            # registration epoch when the older page reaches the server.
            original = epoch()
            monkeypatch.setattr(owner.evidence, 'binding_epoch', epoch)
            stale = client.get(REPORT, params=old)
            assert stale.status_code == 503
            refused.append(stale.json()['detail']['code'])
            return original

        monkeypatch.setattr(owner.evidence, 'binding_epoch', overlap)
        page = owner.findings(identity.policy, RecurringMentionsRequest(**current, evidence_limit=1))
        assert refused == ['report_publication_changed']
        assert page.publication.publication_id == current['expected_publication_id']
        assert client.post(EVIDENCE, json=registered).status_code == 200
        assert not scheduled


def test_pinned_recurring_pages_and_live_evidence(env, tmp_path, monkeypatch):
    from app.analytics import nlp_literals
    x = env()
    drain(x)
    expected = maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, scheduled, _):
        params = _pin(client)
        first = client.get(REPORT, params=dict(params, row_limit=1, evidence_limit=2))
        assert first.status_code == 200 and first.headers['cache-control'] == 'no-store'
        result = first.json()
        assert result['schema_version'] == 'analytics-recurring-mentions.v3'
        assert result['publication'] == client.get(PUBLICATION).json()['publication']
        assert result['normalization_sha256'] == 'sha256:' + nlp_literals.POLICY.sha256
        assert [(r['literal_key'], r['supporting_senders'],
                 r['supporting_messages'], r['occurrences']) for r in result['row_page']['items']] == [row[1:] for row in expected['rows'][:1]]
        assert result['coverage'] == expected['coverage']
        ref = result['evidence_page']['items'][0]['reference']
        assert ref['report_publication'] == params['expected_publication_id']
        opened = client.post(EVIDENCE, json=ref)
        assert opened.status_code == 200 and opened.json()['reference'] == ref
        assert client.post(EVIDENCE, json=dict(ref, report_publication=uuid4().hex)).status_code == 404
        assert client.post(EVIDENCE, json={k:v for k,v in ref.items() if k != 'report_publication'}).status_code == 404
        assert client.get(REPORT, params=dict(params, row_cursor=result['row_page']['next_cursor'])).status_code == 422
        page = dict(params, row_cursor=result['row_page']['next_cursor'], expected_normalization_sha256=result['normalization_sha256'])
        second = client.get(REPORT, params=page)
        assert second.status_code == 200 and second.json()['publication'] == result['publication']
        assert not scheduled
        assert client.post(EVIDENCE, json=ref).status_code == 200
        # The source version stays identical but the old page and reference must not cross a publication.
        with x.repository.database.transaction() as db:
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','a1',2,1)", (ACCOUNT,))
        maintained(x, x.cut)
        assert _pin(client) != params
        assert client.post(EVIDENCE, json=ref).status_code == 404
        assert client.get(REPORT, params=page).status_code == 503


def test_reject_legacy_pins_and_reauthorize_evidence_after_source_edit(env, tmp_path, monkeypatch):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        params = _pin(client)
        legacy = dict(expected_generation=1, expected_projection_digest='sha256:' + '0' * 64)
        for invalid in [legacy, {**params, **legacy}, {}, dict(params, request_version='v0'),
                        dict(params, expected_publication_id='0' * 32),
                        dict(params, expected_normalization_sha256='sha256:' + '0' * 64)]:
            assert client.get(REPORT, params=invalid).status_code == 422
        assert client.get(REPORT, params=dict(params, expected_publication_id=uuid4().hex)).status_code == 503
        report = client.get(REPORT, params=params).json()
        ref = report['evidence_page']['items'][0]['reference']
        assert client.post(EVIDENCE, json=ref).status_code == 200
        with x.repository.database.transaction() as db:
            _message_update('text', 'changed')(db)
        assert client.post(EVIDENCE, json=ref).status_code == 404
        assert client.get(REPORT, params=params).status_code == 503


FINDINGS = PUBLICATION.removesuffix('/publication')


def test_operator_pages_share_one_publication_and_exact_evidence(env, tmp_path, monkeypatch):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, scheduled, _):
        publication = client.get(PUBLICATION).json()['publication']
        params = _pin(client)

        def get(suffix='', **query):
            response = client.get(FINDINGS + suffix, params=params | query)
            assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
            page = response.json()
            assert page['publication'] == publication
            assert not {'graph_digest', 'snapshot_sha256', 'projection_generation'}.intersection(page)
            for hit in page.get('link_page', page.get('evidence_page'))['items']:
                ref = hit['reference']
                assert ref['report_publication'] == publication['publication_id']
                assert client.post(EVIDENCE, json=ref).status_code == 200
            return page

        summary = get()
        assert summary['schema_version'] == 'analytics-findings.v5'
        assert len(summary['tasks']) == 2 and summary['navigation'] is None
        grouped = get(view='grouped')
        assert grouped['navigation']['availability'] == 'not_declared'
        assert grouped['tasks'] == summary['tasks']
        for task in summary['tasks']:
            row = next(item for item in task['rows'] if item['supporting_messages'])
            category = dict(category_task=task['task'], category_id=row['category_id'])
            filtered = get(**category)
            assert filtered['tasks'] == summary['tasks']
            links = get('/observations', **category)
            assert links['schema_version'] == 'analytics-observation-links.v3'
            assert links['support']['supporting_messages'] == row['supporting_messages']
            for hit in links['link_page']['items']:
                assert hit['target']['category_id'] == row['category_id']
                assert hit['provenance']['publication_id'] == publication['publication_id']
                assert (hit['reference']['span'] is None) == (task['task'] == 'message_topics')
        literals = get('/literals')
        assert literals['schema_version'] == 'analytics-literals.v3'
        node = literals['row_page']['items'][0]
        focus = dict(subject_id=node['subject_id'], category_id=node['category_id'], expected_normalization_sha256=literals['normalization_sha256'])
        selected = get('/literals', subject_id=node['subject_id'], category_id=node['category_id'],
                       expected_normalization_sha256=literals['normalization_sha256'])
        links = get('/observations', **focus, evidence_limit=1)
        assert selected['evidence_page']['total'] == links['link_page']['total'] == node['occurrences']
        assert links['link_page']['items'][0]['reference'] == selected['evidence_page']['items'][0]['reference']
        next_page = get('/observations', **focus, expected_view_sha256=links['view_sha256'], evidence_offset=1)
        assert next_page['view_sha256'] == links['view_sha256']
        assert not scheduled


def test_operator_routes_refuse_old_mixed_and_replaced_pins(env, tmp_path, monkeypatch):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, scheduled, _):
        params = _pin(client)
        old = dict(expected_generation=1, expected_projection_digest='sha256:' + '0' * 64)
        for suffix, options in (('', {}), ('', dict(view='grouped')), ('/literals', {}),
                                ('/observations', dict(category_task='message_topics', category_id='absent'))):
            for invalid in (old, old | params, params | dict(request_version='old')):
                response = client.get(FINDINGS + suffix, params=invalid | options)
                assert response.status_code == 422 and response.headers['cache-control'] == 'no-store'
            replaced = dict(params, expected_publication_id=uuid4().hex)
            assert client.get(FINDINGS + suffix, params=replaced | options).status_code == 503
        assert not scheduled


def test_grouped_operators_bind_navigation_and_revoke_cancelled_page(env, tmp_path, monkeypatch):
    from app.analytics.nlp_navigation import NavigationRegistry
    from app.analytics.query_execution import QuestionCancelled
    from app.models.insights import GroupedFindingsRequest
    from app.nlp.navigation import CategoryNavigationDescriptor, NavigationGroup, profile_bindings

    x = env()
    drain(x)
    maintained(x, x.cut)
    bindings = profile_bindings(x.profile)
    declaration = CategoryNavigationDescriptor(policy_id='navigation.synthetic', revision='1',
        source_presentation=x.profile.presentation, bindings=bindings, groups=tuple(
            NavigationGroup(group_id=b.task, display_label=b.task, task=b.task, member_ids=b.enabled_ids)
            for b in bindings))
    registry = NavigationRegistry((declaration,))
    with report_client(x, tmp_path / 'session', monkeypatch, navigation=registry) as (client, scheduled, identity):
        params = dict(_pin(client), view='grouped', evidence_limit=1)
        first = client.get(FINDINGS, params=params).json()
        nav = first['navigation']
        assert nav['availability'] == 'available' and len(nav['current']) == 2
        second = dict(params, evidence_offset=1)
        assert client.get(FINDINGS, params=second).status_code == 422
        second['expected_navigation_sha256'] = 'sha256:' + nav['policy']['sha256']
        assert client.get(FINDINGS, params=second).json()['navigation'] == nav
        assert client.get(FINDINGS, params=dict(second, expected_navigation_sha256='sha256:'+'0'*64)).status_code == 503
        owner = insights_service.analytics_runtime().questions
        bind = owner.evidence.bind_report

        def stop(*args):
            bind(*args)
            assert owner.evidence._entries
            raise QuestionCancelled()

        monkeypatch.setattr(owner.evidence, 'bind_report', stop)
        with pytest.raises(QuestionCancelled):
            owner.findings(identity.policy, GroupedFindingsRequest(**params))
        assert not owner.evidence._entries and not scheduled


@pytest.mark.parametrize('event', ['withdrawn', 'removed', 'missing', 'reselected', 'authority'])
def test_all_operators_and_registered_evidence_refuse_after_commit(env, tmp_path, monkeypatch, event):
    from app.persistence.nlp_dependencies import DependencyPersistence
    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, identity):
        params = _pin(client)
        pages = [('', {}), ('', dict(view='grouped')), ('/literals', {}), ('/recurring-mentions', {}),
                 ('/observations', dict(category_task='message_topics', category_id='topic.synthetic'))]
        for suffix, options in pages:
            assert client.get(FINDINGS + suffix, params=params | options).status_code == 200
        evidence = client.get(REPORT, params=params).json()['evidence_page']['items'][0]['reference']
        context = dict(params, reference=evidence)
        assert client.post(EVIDENCE, json=evidence).status_code == 200
        assert client.post(EVIDENCE + '/context', json=context).status_code == 200
        if event == 'withdrawn':
            DependencyPersistence(identity.auth).update(lambda state: {
                **state, 'epoch': state['epoch'] + 1, 'withdrawals': [x.profile.identity_digest()]})
        elif event == 'authority':
            with identity.auth.database.transaction() as db:
                db.execute('DELETE FROM nlp_dependency_authority')
        else:
            with x.repository.database.transaction() as db:
                if event == 'removed':
                    from app.persistence.findings_selection import remove_in
                    remove_in(db, ACCOUNT)
                elif event == 'reselected':
                    db.execute('UPDATE findings_selections SET selection_version=selection_version+1')
                else:
                    db.execute('DELETE FROM findings_selections')
        # A registered locator alone cannot authorize an evidence read.
        assert client.post(EVIDENCE, json=evidence).status_code == 404
        for suffix, options in pages:
            assert client.get(FINDINGS + suffix, params=params | options).status_code == 503
        if event == 'reselected':
            maintained(x, x.cut)
            current = _pin(client)
            assert current != params
            assert client.get(REPORT, params=current).status_code == 200
            assert client.post(EVIDENCE, json=evidence).status_code == 404
