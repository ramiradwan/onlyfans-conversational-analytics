"""Authenticated report cuts independent of graph readiness."""
from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.analytics import runtime
from app.analytics.opaque_refs import account_ref
from app.analytics.query_runtime import QuestionResources
from app.api.endpoints.insights import router
from app.api.security import webauthn_session_token
from app.core.config import settings
from app.persistence import auth as auth_persistence
from app.persistence.auth import SQLiteAuthenticationStore
from app.security.activation_gate import reset_activation
from app.services import insights_service
from tests.evidence_cards import post_card
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_report_maintenance import _message_update, authority_basis, drain, env, maintained, report_rows
from tests.test_text_analysis_identity import make_identity_fixture

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
PUBLICATION = '/api/v1/insights/findings/publication'


@contextmanager
def report_client(x, path, monkeypatch, *, organization=None, navigation=None, session=None):
    with monkeypatch.context() as patch:
        patch.setattr(settings, 'websocket_auth_mode', 'local_session')
        patch.setattr(settings, 'bridge_origin', 'http://testserver')
        patch.setattr(settings, 'identity_binding_source', 'verified_grants')
        if session is None:
            context = x.runner.canonical_execution.context
            scope = {name: getattr(context, name) for name in
                     ('organization_id', 'installation_id', 'installation_key_id', 'installation_key_jkt')}
            if organization is not None:
                scope['organization_id'] = organization
            identity = make_identity_fixture(path, creator_account_id=ACCOUNT, now=x.f.clock.now, scope=scope)
        else:
            assert organization is None
            now = x.f.clock.now
            auth = SQLiteAuthenticationStore(path, clock=lambda: now)
            identity = SimpleNamespace(auth=auth, session=session, policy=auth.read_bridge_session(session.session_value).policy)
        patch.setattr(settings, 'auth_database_path', identity.auth.database.path)
        patch.setitem(auth_persistence._session_stores, identity.auth.database.path, identity.auth)
        patch.setattr(runtime, '_auth_store', lambda _: identity.auth)
        scheduled = []
        resources = QuestionResources(x.f.source, x.f.rows, clock=lambda: x.f.clock.now,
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
    with x.f.stores.projections.database.read() as db:
        assert not db.execute("SELECT 1 FROM message_analysis").fetchone()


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
    with x.f.stores.projections.database.transaction() as db:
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


@pytest.mark.parametrize('action', ['delete_and_discard', 'delete', 'discard'])
def test_invalidated_evidence_is_refused_at_response_acceptance(env, tmp_path, monkeypatch, action):
    from app.persistence.retention import CreatorVaultRetention

    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        page = client.get(REPORT, params=_pin(client))
        assert page.status_code == 200
        reference = page.json()['evidence_page']['items'][0]['reference']
        first = post_card(client, reference)
        assert first.status_code == 200
        message = first.json()['location']['message_id']
        resolve = insights_service.resolve_evidence_context

        async def late(policy, ref):
            result = await resolve(policy, ref)
            if action != 'discard':
                retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
                retention.delete_message(ACCOUNT, message)
            if action != 'delete':
                insights_service.analytics_runtime().questions.discard(ACCOUNT)
            return result

        with monkeypatch.context() as during_serialization:
            during_serialization.setattr(insights_service, 'resolve_evidence_context', late)
            response = post_card(client, reference)
        assert response.status_code == 404
        assert 'text' not in response.json()
        assert post_card(client, reference).status_code != 200


def test_report_deletion(env, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from app.persistence.retention import CreatorVaultRetention

    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        pin = _pin(client)
        ref = client.get(REPORT, params=pin).json()['evidence_page']['items'][0]['reference']
        first = post_card(client, ref)
        assert first.status_code == 200
        message = first.json()['location']['message_id']
        owner = insights_service.analytics_runtime().questions
        path, data = EVIDENCE + '/context', dict(pin, reference=ref)
        assert client.post(path, json=data).status_code == 200
        resolve = insights_service.resolve_evidence_context
        clock = owner.clock
        done = []

        def erase():
            retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
            assert retention.delete_message(ACCOUNT, message) is not None
            owner.discard(ACCOUNT)
            done.append(True)

        with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
            def at_expiry():
                if not done:
                    pool.submit(erase).result(timeout=30)
                return clock()

            async def accept(*args, **kwargs):
                result = await resolve(*args, **kwargs)
                # The deferred check holds the bound report_clock method. Drive its time source.
                patch.setattr(owner, 'clock', at_expiry)
                return result

            patch.setattr(insights_service, 'resolve_evidence_context', accept)
            response = client.post(path, json=data)
        assert done == [True]
        assert client.post(path, json=data).status_code != 200
        assert response.status_code == 404
        assert 'text' not in response.json() and 'items' not in response.json()


def test_unrelated_discard(env, tmp_path, monkeypatch):
    from tests.test_analytics_evidence import OTHER, policy

    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, identity):
        ref = client.get(REPORT, params=_pin(client)).json()['evidence_page']['items'][0]['reference']
        owner = insights_service.analytics_runtime().questions
        other = policy(OTHER)
        assert OTHER != ACCOUNT and other.identity.principal_id != identity.policy.identity.principal_id
        owner._remember(other)
        assert post_card(client, ref).status_code == 200
        resolve = insights_service.resolve_evidence_context
        done = []

        async def accept(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            insights_service.clear_question_evidence(other)
            done.append(True)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(insights_service, 'resolve_evidence_context', accept)
            response = post_card(client, ref)
        assert done == [True]
        assert post_card(client, ref).status_code == 200
        assert response.status_code == 200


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
        assert post_card(client, registered).status_code == 200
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
        assert result['schema_version'] == 'analytics-recurring-mentions.v4'
        assert result['publication'] == client.get(PUBLICATION).json()['publication']
        assert result['normalization_sha256'] == 'sha256:' + nlp_literals.POLICY.sha256
        assert [(r['literal_key'], r['supporting_senders'],
                 r['supporting_messages'], r['occurrences']) for r in result['row_page']['items']] == [row[1:] for row in expected['rows'][:1]]
        assert result['coverage'] == expected['coverage']
        row = result['row_page']['items'][0]
        assert result['subject_id'] == row['subject_id'] and result['speaker_ref'] is None
        assert post_card(client, row['preview']['reference']).status_code == 200
        assert result['evidence_page']['total'] == row['supporting_senders']
        export = client.get(REPORT, params=dict(params, view='export')).json()
        assert export['schema_version'] == 'analytics-recurring-export.v1'
        assert export['evidence_page']['total'] == len(expected['evidence'])
        assert all('preview' not in item for item in export['row_page']['items'])
        assert all('text' not in item and 'conversation_title' not in item for item in export['evidence_page']['items'])
        ref = result['evidence_page']['items'][0]['reference']
        assert ref['report_publication'] == params['expected_publication_id']
        opened = post_card(client, ref)
        assert opened.status_code == 200 and opened.json()['reference'] == ref
        assert post_card(client, dict(ref, report_publication=uuid4().hex)).status_code == 404
        assert post_card(client, {k:v for k,v in ref.items() if k != 'report_publication'}).status_code == 404
        assert client.get(REPORT, params=dict(params, row_cursor=result['row_page']['next_cursor'])).status_code == 422
        page = dict(params, row_cursor=result['row_page']['next_cursor'], expected_normalization_sha256=result['normalization_sha256'])
        second = client.get(REPORT, params=page)
        assert second.status_code == 200 and second.json()['publication'] == result['publication']
        assert not scheduled
        assert post_card(client, ref).status_code == 200
        # The source version stays identical but the old page and reference must not cross a publication.
        with x.repository.database.transaction() as db:
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','a1',2,1)", (ACCOUNT,))
        maintained(x, x.cut)
        assert _pin(client) != params
        assert post_card(client, ref).status_code == 404
        assert client.get(REPORT, params=page).status_code == 503


def test_archive_keeps_a_three_year_quote_and_retracts_it_with_its_source(env, tmp_path, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention
    from tests.test_report_maintenance import _insert_message, advance

    monkeypatch.setenv('OFCA_CREATOR_VAULT_INDEFINITE_GATE', 'open')
    x = env(messages=())
    archive = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    archive.set_policy(ACCOUNT, 'indefinite_until_delete', creator_action_ref='test-open')
    with x.repository.database.transaction() as db:
        _insert_message(db, x.now, 0, 'chat-a', 'old', 'fan-1', 'echo', 3 * 365, 'inbound', False)
        _insert_message(db, x.now, 1, 'chat-b', 'recent', 'fan-2', 'echo', 1, 'inbound', False)
        advance(db)
    drain(x)
    assert x.maintenance.run(ACCOUNT).sources == 2
    with x.repository.database.read() as db:
        assert db.execute('SELECT count(*) FROM knowledge_seals WHERE source_valid_until IS NULL '
                          'AND issued_days IS NULL').fetchone()[0] == 2
    with x.f.stores.projections.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_sources WHERE queue_valid_until IS NULL').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM nlp_report_sources WHERE valid_until IS NULL').fetchone()[0] == 2
    with report_client(x, tmp_path / 'old-quotes', monkeypatch) as (client, _, __):
        pin = _pin(client)
        page = client.get(REPORT, params=pin)
        assert page.status_code == 200
        report = page.json()
        assert report['requested_window']['start'] is None and report['expires_at'] is None
        assert report['row_page']['items'][0]['supporting_messages'] == 2
        refs = [row['reference'] for row in report['evidence_page']['items']]
        assert len(refs) == 2 and all(post_card(client, ref).status_code == 200 for ref in refs)
        archive.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='test-shorten')
        assert client.get(REPORT, params=pin).status_code == 503
        assert all(post_card(client, ref).status_code == 404 for ref in refs)
    assert x.maintenance.run(ACCOUNT).sources == 1
    with x.repository.database.read() as db:
        assert [row[0] for row in db.execute('SELECT message_id FROM knowledge_results')] == ['recent']
    with x.f.stores.projections.database.read() as db:
        sent, expiry = db.execute('SELECT sent_at,valid_until FROM nlp_report_sources').fetchone()
        assert expiry == sent + 365 * 86400
    archive.set_policy(ACCOUNT, 'indefinite_until_delete', creator_action_ref='test-open-again')
    drain(x)
    assert x.maintenance.run(ACCOUNT).sources == 1
    with x.f.stores.projections.database.read() as db:
        assert db.execute('SELECT valid_until FROM nlp_report_sources').fetchone()[0] is None


def test_report_passage_retains_the_original_span_and_full_card(env, tmp_path, monkeypatch):
    text = '🌙' * 576 + ' cafe\u0301!'
    x = env(messages=(('chat-a', 'a', 'fan-1', text, 1, 'inbound', False),
                      ('chat-b', 'b', 'fan-2', 'café', 2, 'inbound', False)))
    name = '🌙' * 400
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_chats SET display_name=? WHERE chat_id='chat-a'", (name,))
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        params = _pin(client)
        page = client.get(REPORT, params=params)
        assert page.status_code == 200 and len(page.content) <= 1_048_576
        data = page.json()
        preview = data['row_page']['items'][0]['preview']
        assert preview in data['evidence_page']['items']
        assert preview['text'] == '…' + text[preview['passage_start']:]
        assert preview['conversation_title'] == name[:255] + '…'
        assert preview['reference']['span'] == {'start': 577, 'end': 582}
        mark = preview['browser_span']
        raw = preview['text'].encode('utf-16-le')
        assert raw[2 * mark['start']:2 * mark['end']].decode('utf-16-le') == 'cafe\u0301'
        full = post_card(client, preview['reference']).json()
        assert full['conversation_title'] == name
        assert full['items'][full['anchor_index']]['text'] == text
        for bad in (dict(row_limit=41), dict(evidence_limit=41), dict(view='unknown'),
                    dict(speaker_ref=preview['speaker_ref']), dict(speaker_ref='forged')):
            assert client.get(REPORT, params=params | bad).status_code == 422
        exported = client.get(REPORT, params=dict(params, view='export', row_limit=100, evidence_limit=100))
        assert exported.status_code == 200 and 'conversation_title' not in exported.text


@pytest.mark.parametrize('action', ['delete', 'expire', 'discard'])
def test_report_message_page_rechecks_delivery(env, tmp_path, monkeypatch, action):
    from app.persistence.retention import CreatorVaultRetention

    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        params = _pin(client)
        first = client.get(REPORT, params=params).json()
        quote = first['row_page']['items'][0]['preview']
        location = post_card(client, quote['reference']).json()['location']
        fetch = insights_service.fetch_findings

        async def late(*args, **kwargs):
            result = await fetch(*args, **kwargs)
            if action == 'delete':
                retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
                retention.delete_message(ACCOUNT, location['message_id'])
            elif action == 'expire':
                x.f.clock.now = result.expires_at
            else:
                insights_service.analytics_runtime().questions.discard(ACCOUNT)
            return result

        monkeypatch.setattr(insights_service, 'fetch_findings', late)
        response = client.get(REPORT, params=params)
        assert response.status_code == 503
        assert response.headers['cache-control'] == 'no-store'
        assert 'row_page' not in response.json() and 'evidence_page' not in response.json()
        assert 'conversation_title' not in response.text and '"text"' not in response.text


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
        resolved = post_card(client, ref)
        assert resolved.status_code == 200
        with x.repository.database.transaction() as db:
            _message_update('text', 'changed', resolved.json()['location']['message_id'])(db)
        denied = post_card(client, ref)
        assert denied.status_code == 404, denied.json()['detail']['code']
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
                assert post_card(client, ref).status_code == 200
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
        registered = dict(owner.evidence._entries)
        assert registered

        def stop(*args, **kwargs):
            bind(*args, **kwargs)
            assert owner.evidence._entries
            raise QuestionCancelled()

        monkeypatch.setattr(owner.evidence, 'bind_report', stop)
        with pytest.raises(QuestionCancelled):
            owner.findings(identity.policy, GroupedFindingsRequest(**params))
        assert dict(owner.evidence._entries) == registered and not scheduled


@pytest.mark.parametrize('event', ['withdrawn', 'removed', 'missing', 'reselected', 'authority'])
def test_all_operators_and_registered_evidence_refuse_after_commit(env, tmp_path, monkeypatch, event):
    from app.persistence.nlp_dependencies import DependencyPersistence
    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, identity):
        params = _pin(client)
        pages = [('', params), ('', dict(params, view='grouped')), ('/literals', params), ('/recurring-mentions', params),
                 ('/observations', dict(params, category_task='message_topics', category_id='topic.synthetic')),
                 ('/conversation-subjects', dict(SUBJECTS_REQUEST, conversation_id='chat-a'))]
        for suffix, options in pages:
            assert client.get(FINDINGS + suffix, params=options).status_code == 200
        evidence = client.get(REPORT, params=params).json()['evidence_page']['items'][0]['reference']
        assert post_card(client, evidence).status_code == 200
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
        assert post_card(client, evidence).status_code == 404
        for suffix, options in pages:
            assert client.get(FINDINGS + suffix, params=options).status_code == 503
        if event == 'reselected':
            maintained(x, x.cut)
            current = _pin(client)
            assert current != params
            assert client.get(REPORT, params=current).status_code == 200
            assert post_card(client, evidence).status_code == 404



CONVERSATION_SUBJECTS = '/api/v1/insights/findings/conversation-subjects'
SUBJECTS_REQUEST = {'request_version': 'analytics-findings-request.v1'}


def test_conversation_subjects_single_fan_and_expiry(env, tmp_path, monkeypatch):
    from app.analytics.opaque_refs import message_ref
    from tests import test_report_maintenance as fixtures

    monkeypatch.setattr(fixtures, 'WORDS', ('Custom video', 'custom video'))
    messages = [
        ('chat-a', 'monday', 'fan-1', 'Custom video', 88, 'inbound', False),
        ('chat-a', 'interlude', 'fan-1', 'synthetic', 87, 'inbound', False),
        ('chat-a', 'monday-next', ACCOUNT, 'Synthetic first message', 86, 'outbound', False),
        ('chat-a', 'friday', 'fan-1', 'custom video', 84, 'inbound', False),
        ('chat-a', 'friday-next', ACCOUNT, 'Synthetic second message', 83, 'outbound', False),
    ]
    x = env(messages=messages)
    drain(x)
    maintained(x, x.cut)

    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        params = dict(SUBJECTS_REQUEST, conversation_id='chat-a', row_limit=1)
        result = client.get(CONVERSATION_SUBJECTS, params=params)
        assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
        report = result.json()
        assert report['schema_version'] == 'analytics-conversation-subjects.v1'
        assert datetime.fromisoformat(report['effective_window']['start']) == x.now - timedelta(days=88)
        page = report['row_page']
        assert set(page) == {'items', 'has_more', 'next_cursor'}
        assert not page['has_more'] and page['next_cursor'] is None
        subject, = page['items']
        assert (subject['label'], subject['occurrences'], subject['messages']) == ('custom video', 2, 2)
        assert [m['literal_key'] for m in subject['mentions']] == ['custom video', 'Custom video']
        for mention, following in zip(subject['mentions'], ('friday-next', 'monday-next'), strict=True):
            assert mention['reference']['span'] == {'start': 0, 'end': 12}
            assert mention['sent_at'] == mention['reference']['sent_at']
            assert mention['next']['state'] == 'found'
            assert mention['next']['reference']['message_ref'] == message_ref(ACCOUNT, 'chat-a', following)
            assert post_card(client, mention['reference']).status_code == 200
            assert post_card(client, mention['next']['reference']).status_code == 200

    x.f.clock.now += timedelta(days=3)
    maintained(x, x.f.clock.now.timestamp())
    with report_client(x, tmp_path / 'new-session', monkeypatch) as (client, _, __):
        report = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a')).json()
        assert datetime.fromisoformat(report['effective_window']['start']) == x.now - timedelta(days=84, minutes=3)
        subject = next(row for row in report['row_page']['items'] if row['label'] == 'custom video')
        assert subject['occurrences'] == subject['messages'] == 1
        assert [m['literal_key'] for m in subject['mentions']] == ['custom video']


def _subjects(client, chat='chat-a'):
    """What the panel of a fan would show, or the reason why the read was refused."""
    response = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id=chat))
    if response.status_code != 200:
        assert response.status_code == 503, response.text
        return response.json()['detail']['code']
    report = response.json()
    return report['conversations'], [
        (row['label'], row['occurrences'], row['messages'],
         {'last': row['last_seen'], **{m['reference']['message_ref']: m['sent_at'] for m in row['mentions']}})
        for row in report['row_page']['items']]


def _account_admission(x, monkeypatch):
    """Refuse the account-wide reads while a removal is unfinished, as the running service does."""
    from app import bootstrap

    database = x.repository.database
    database.track_deletion_fences(frozenset())
    monkeypatch.setattr(bootstrap.canonical_store, 'value', SimpleNamespace(database=database))
    monkeypatch.setattr(bootstrap.analytics_source, 'account_fenced', database.deletion_fenced)


def _each_erasure(x, monkeypatch, observe, *, page):
    """Call a reader after every transaction of the erasure, which removes that many rows at a time."""
    from app.analytics import nlp_erasure
    database = x.f.stores.projections.database
    transaction = database.transaction

    @contextmanager
    def committed(**kwargs):
        with transaction(**kwargs) as db:
            yield db
        observe()

    monkeypatch.setattr(nlp_erasure, 'KEY_PAGE', page)
    monkeypatch.setattr(nlp_erasure, 'PAGE_SIZE', page)
    monkeypatch.setattr(database, 'transaction', committed)


def _erase(x):
    """Finish the erasure of the report. Nothing here rebuilds the Summary or the report."""
    import asyncio
    from tests.test_findings_erasure import drain as finish, resources

    asyncio.run(finish(resources(x.f)[2]))


def _remove(x, kind, *keys):
    from app.persistence.retention import CreatorVaultRetention

    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    if kind != 'expiry':
        for key in keys:
            getattr(retention, f'delete_{kind}')(ACCOUNT, key)
        return
    with x.repository.database.transaction() as db:
        db.execute('UPDATE archive_membership SET source_event_at=?', (x.f.clock.now.isoformat(),))
        db.executemany('UPDATE archive_membership SET working_purpose=0 WHERE message_id=?', [(key,) for key in keys])
    assert sorted(retention.enforce(ACCOUNT)) == sorted(keys)


@pytest.mark.parametrize(('kind', 'own', 'other'), [
    ('message', ['a3', 'c1'], ['b1', 'b5']), ('conversation', ['chat-c'], ['chat-b']),
    ('participant', ['fan-1'], ['fan-2']), ('expiry', ['a3', 'c1'], ['b1', 'b5'])],
    ids=['message', 'conversation', 'participant', 'expiry'])
@pytest.mark.parametrize('same_fan', [False, True], ids=['another-fan', 'this-fan'])
def test_fan_subjects_wait_only_for_removals_of_this_fan(env, tmp_path, monkeypatch, kind, own, other, same_fan):
    from app.analytics.opaque_refs import message_ref

    x = env()
    drain(x)
    maintained(x, x.cut)
    with x.f.stores.projections.database.read() as db:
        chats = dict(db.execute('SELECT message_id,conversation_id FROM nlp_report_sources'))
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        _account_admission(x, monkeypatch)
        before = _subjects(client)
        assert before[0] == ['chat-a', 'chat-c']
        assert {label: tuple(counts) for label, *counts, _ in before[1]}['echo'] == (3, 3)
        evidence = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a')
                              ).json()['row_page']['items'][0]['mentions'][0]['reference']
        assert post_card(client, evidence).status_code == 200

        seen, publications, quotes = [], [], []

        def observe():
            seen.append(_subjects(client))
            publications.append(client.get(PUBLICATION).status_code)
            quotes.append(post_card(client, evidence).status_code)

        _each_erasure(x, monkeypatch, observe, page=1)
        _remove(x, kind, *(own if same_fan else other))
        with x.repository.database.read() as db:
            kept = {row[0] for row in db.execute(
                'SELECT message_id FROM account_messages WHERE is_deleted=0 AND text IS NOT NULL')}
        gone = {message_ref(ACCOUNT, chat, message) for message, chat in chats.items() if message not in kept}
        assert gone
        observe()
        _erase(x)
        # The clean-up needed several transactions, and the account as a whole was closed until the last one.
        assert len(seen) > 3 and set(publications) == {503}
        observe()

        if not same_fan:
            assert seen == [before] * len(seen) and set(quotes) == {200}
            return
        # The quoted message is one of those that were removed.
        assert evidence['message_ref'] in gone and set(quotes) == {404}
        assert isinstance(seen[0], str)
        after = (['chat-a'], []) if kind == 'participant' else seen[-1]
        if kind != 'participant':
            assert after[0] == (['chat-a'] if kind == 'conversation' else ['chat-a', 'chat-c'])
            counts = {label: tuple(counts) for label, *counts, _ in after[1]}
            assert counts['echo'] == ((2, 2) if kind == 'conversation' else (1, 1))
        for answer in seen:
            # A read is refused, or it is complete without the removed messages. Nothing lies between.
            assert isinstance(answer, str) or answer == after
            assert isinstance(answer, str) or not any(gone & set(refs) for *_, refs in answer[1])
        # The report that maintenance writes later says the same, and opens the reads of the whole account.
        maintained(x, x.f.clock.now.timestamp())
        assert _subjects(client) == after and client.get(PUBLICATION).status_code == 200


def _before_snapshot(x, monkeypatch, number, act):
    """Act once, just before a read opens that snapshot of the report or of the messages."""
    from app.analytics import nlp_report_read

    opened = 0

    def counted(open_snapshot, starts):
        @contextmanager
        def snapshot(*args, **kwargs):
            nonlocal opened
            if starts or opened:
                opened += 1
                if opened == number:
                    act()
            with open_snapshot(*args, **kwargs) as db:
                # A snapshot begins with its first read.
                db.execute('PRAGMA user_version').fetchone()
                yield db
        return snapshot

    database = x.f.source.history.database
    monkeypatch.setattr(nlp_report_read, '_report_snapshot', counted(nlp_report_read._report_snapshot, True))
    monkeypatch.setattr(database, 'read_snapshot', counted(database.read_snapshot, False))


@pytest.mark.parametrize('snapshot', [2, 3, 4])
@pytest.mark.parametrize('message', ['b1', 'c3', 'a1'], ids=['another-fan', 'shown', 'only-counted'])
def test_a_removal_during_the_read_of_a_fan(env, tmp_path, monkeypatch, message, snapshot):
    # The three newest messages are shown. The first one is only in the counts, and no original of its chat is read.
    x = env(messages=[('chat-a', 'a1', 'fan-1', 'ping', 5, 'inbound', False),
                      ('chat-c', 'c1', 'fan-1', 'ping', 4, 'inbound', False),
                      ('chat-c', 'c2', 'fan-1', 'ping', 3, 'inbound', False),
                      ('chat-c', 'c3', 'fan-1', 'ping', 2, 'inbound', False),
                      ('chat-b', 'b1', 'fan-2', 'ping', 1, 'inbound', False)])
    drain(x)
    maintained(x, x.cut)
    removed = []

    def remove():
        _remove(x, 'message', message)
        _erase(x)
        removed.append(message)

    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        _account_admission(x, monkeypatch)
        before = _subjects(client, 'chat-c')
        with monkeypatch.context() as during:
            _before_snapshot(x, during, snapshot, remove)
            answer = _subjects(client, 'chat-c')
        assert removed == [message]
        assert before[1][0][:3] == ('ping', 4, 4)
        after = _subjects(client, 'chat-c')
        assert (after[0], after[1][0][:3]) == (before[0], ('ping', *([4, 4] if message == 'b1' else [3, 3])))
        # A removal among the fan's own messages is never overlooked.
        assert answer == after or message != 'b1' and isinstance(answer, str)


def test_the_messages_of_this_fan_alone_decide_when_the_subjects_expire(env, tmp_path, monkeypatch):
    # The last two messages expire after two minutes and after one, because each is dated a minute before the last.
    days = 90 - 3 / 1440
    x = env(messages=[('chat-a', 'a1', 'fan-1', 'ping', 50, 'inbound', False),
                      ('chat-c', 'c1', 'fan-1', 'ping', days, 'inbound', False),
                      ('chat-b', 'b1', 'fan-2', 'ping', days, 'inbound', False)])
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        before = _subjects(client)
        assert before[0] == ['chat-a', 'chat-c'] and _subjects(client, 'chat-b')[0] == ['chat-b']
        x.f.clock.now += timedelta(minutes=1)
        assert (_subjects(client), _subjects(client, 'chat-b')) == (before, 'report_expired')
        # The oldest message is in the other conversation with this fan.
        x.f.clock.now += timedelta(minutes=1)
        assert _subjects(client) == 'report_expired'


def test_fan_subjects_answer_right_after_a_removal_from_a_long_conversation(env, tmp_path, monkeypatch):
    size = 2000
    # The three newest messages are shown, and only their originals are read.
    x = env(messages=[('chat-a', 'm0', 'fan-1', 'ping', 2, 'inbound', False),
                      *(('chat-c', name, 'fan-1', 'ping', 1, 'inbound', False) for name in ('c1', 'c2', 'c3'))])
    drain(x)
    maintained(x, x.cut)

    def fill(database, table, **changes):
        """Repeat the first message of the conversation."""
        with database.transaction() as db:
            names = [row[1] for row in db.execute(f'PRAGMA table_info({table})')]
            db.execute('WITH RECURSIVE filler(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM filler WHERE n+1<?) '
                       f"INSERT INTO {table}({','.join(names)}) SELECT {','.join(changes.get(name, name) for name in names)} "
                       f"FROM filler, {table} WHERE message_id='m0'", (size,))

    fill(x.repository.database, 'account_messages', message_id="'m'||n",
         sent_at="strftime('%Y-%m-%dT%H:%M:%SZ',sent_at,'-'||n||' seconds')")
    reports = x.f.stores.projections.database
    fill(reports, 'nlp_report_sources', message_id="'m'||n", sent_at='sent_at-n')
    fill(reports, 'nlp_report_findings', message_id="'m'||n", sent_at='sent_at-n')
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        _account_admission(x, monkeypatch)

        def counts(chat):
            answer = _subjects(client, chat)
            return answer if isinstance(answer, str) else (answer[0], *((row[1], row[2]) for row in answer[1]))

        assert counts('chat-a') == (['chat-a', 'chat-c'], (size + 3, size + 3))
        seen = []
        _each_erasure(x, monkeypatch, lambda: seen.append(counts('chat-c')), page=64)
        _remove(x, 'message', 'm1000')
        assert isinstance(counts('chat-a'), str)
        _erase(x)
        assert counts('chat-a') == counts('chat-c') == (['chat-a', 'chat-c'], (size + 2, size + 2))
        assert all(isinstance(answer, str) or answer == counts('chat-c') for answer in seen)
        seen.clear()
        _remove(x, 'conversation', 'chat-a')
        assert isinstance(counts('chat-c'), str)
        _erase(x)
        assert len(seen) > size / 64 and counts('chat-c') == (['chat-c'], (3, 3))
        assert all(isinstance(answer, str) or answer == counts('chat-c') for answer in seen)


def test_conversation_subjects_keyset_pins(env, tmp_path, monkeypatch):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        params = dict(SUBJECTS_REQUEST, conversation_id='chat-a', row_limit=1)
        report = client.get(CONVERSATION_SUBJECTS, params=params).json()
        first = report['row_page']
        assert first['has_more']
        more = dict(params, row_cursor=first['next_cursor'])
        assert client.get(CONVERSATION_SUBJECTS, params=more).status_code == 422
        more['expected_normalization_sha256'] = report['normalization_sha256']
        second = client.get(CONVERSATION_SUBJECTS, params=more).json()['row_page']
        assert second['items'][0]['subject_id'] != first['items'][0]['subject_id']
        assert second['items'][0]['last_seen'] <= first['items'][0]['last_seen']
        assert client.get(CONVERSATION_SUBJECTS, params=dict(more, conversation_id='chat-b')).status_code == 422


@pytest.mark.parametrize(('position', 'expected'), [
    (6, 'found'), (20, 'found'), (21, 'not_within'), (None, 'none_yet'), (5, 'unreadable'),
])
def test_conversation_subjects_next_message_bound(env, tmp_path, monkeypatch, position, expected):
    from app.analytics import recurring_mentions
    from app.analytics.canonical_source import EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT
    from app.analytics.evidence_contracts import EvidenceLocation, MAX_EVIDENCE_TEXT_CHARS
    from app.persistence import sqlite_api

    messages = [('chat-a', 'anchor', 'fan-1', 'ping', 60, 'inbound', False)]
    for index in range(1, 38 if position else 8):
        creator = index == position or index in (1, 3, 22) or position in (5, 6) and index == 7
        text = 'x' * (MAX_EVIDENCE_TEXT_CHARS + 1) if index in (2, 5) else 'synthetic'
        direction = 'outbound' if index != 3 and (creator or index == 2) else 'inbound'
        messages.append(('chat-a', f'm-{index}', ACCOUNT if creator else 'fan-1', text,
                         60 - index, direction, index == 1))
    messages.append(('chat-a', 'removed', ACCOUNT, 'synthetic', 56, 'outbound', False))
    x = env(messages=messages)
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_messages SET is_deleted=1 WHERE creator_account_id=? AND message_id='removed'",
                   (ACCOUNT,))
    drain(x)
    maintained(x, x.cut)

    full_reads = []
    context = x.f.source.evidence_context_locations
    search = recurring_mentions.first_creator_evidence_location
    read = recurring_mentions.read_transaction_evidence
    read_mention = recurring_mentions._mention
    after_context = None

    def track_context(db, account, location, before, after, budget, **kwargs):
        nonlocal after_context
        assert (before, after) == (0, 20)
        start = budget.records_examined
        locations, anchor, earlier, later = context(db, account, location, before, after, budget, **kwargs)
        assert budget.records_examined - start <= EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT
        after_context = budget.records_examined
        # A selected location still takes its place if its message cannot be read.
        removed = EvidenceLocation(conversation_id='chat-a', message_id='removed')
        return tuple(removed if item.message_id == 'm-4' else item for item in locations), anchor, earlier, later

    def track_search(db, *args):
        columns = set()

        def authorize(action, table, column, *_):
            if action == sqlite_api.SQLITE_READ and table == 'account_messages':
                columns.add(column)
            return sqlite_api.SQLITE_OK

        db.set_authorizer(authorize)
        try:
            return search(db, *args)
        finally:
            db.set_authorizer(None)
            assert 'event_kind_json' in columns and 'text' not in columns

    def track_read(db, account, location, *args, **kwargs):
        full_reads.append(location.message_id)
        return read(db, account, location, *args, **kwargs)

    def track_mention(db, source, account, fan, state, hit, now, budget, bindings, **kwargs):
        result = read_mention(db, source, account, fan, state, hit, now, budget, bindings, **kwargs)
        examined = min(position, 20) if position else 7
        assert budget.records_examined - after_context == 2 * (1 + examined)
        return result

    monkeypatch.setattr(x.f.source, 'evidence_context_locations', track_context)
    monkeypatch.setattr(recurring_mentions, 'first_creator_evidence_location', track_search)
    monkeypatch.setattr(recurring_mentions, 'read_transaction_evidence', track_read)
    monkeypatch.setattr(recurring_mentions, '_mention', track_mention)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        response = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a'))
        assert response.status_code == 200
        mention, = response.json()['row_page']['items'][0]['mentions']
        assert mention['next']['state'] == expected
        assert full_reads == ['anchor'] + ([f'm-{position}'] if expected in ('found', 'unreadable') else [])


@pytest.mark.parametrize('expires', [False, True])
def test_conversation_subjects_deadline(env, tmp_path, monkeypatch, expires):
    from app.analytics import recurring_mentions
    from app.analytics.query_execution import QuestionLimitExceeded
    from app.models.recurring_mentions import ConversationSubjectsRequest

    x = env()
    drain(x)
    maintained(x, x.cut)
    tick = [0.0]
    monkeypatch.setattr(recurring_mentions, 'monotonic', lambda: tick[0])
    read = recurring_mentions.read_transaction_evidence

    def delayed(*args, **kwargs):
        message = read(*args, **kwargs)
        tick[0] = 12.01 if expires else 11.99
        return message

    monkeypatch.setattr(recurring_mentions, 'read_transaction_evidence', delayed)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, identity):
        resources = insights_service.analytics_runtime().questions
        request = ConversationSubjectsRequest(**SUBJECTS_REQUEST, conversation_id='chat-a')
        if expires:
            with pytest.raises(QuestionLimitExceeded):
                resources.findings(identity.policy, request)
        else:
            assert resources.findings(identity.policy, request).row_page.items



def _fan_card(client, **params):
    response = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a', **params))
    assert response.status_code == 200, response.text
    return response.json()


def test_conversation_subjects_tell_the_first_mention(env, tmp_path, monkeypatch):
    messages = [
        ('chat-a', 'start', 'fan-1', 'Synthetic text', 40, 'inbound', False),
        ('chat-a', 'ping-1', 'fan-1', 'ping', 30, 'inbound', False),
        ('chat-c', 'ping-2', 'fan-1', 'ping', 20, 'inbound', False),
        ('chat-a', 'wave-1', 'fan-1', 'wave', 10, 'inbound', False),
        ('chat-b', 'other-1', 'fan-2', 'wave wave wave', 5, 'inbound', False),
    ]
    x = env(messages=messages)
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'first', monkeypatch) as (client, _, __):
        report = _fan_card(client)
        wave, ping = report['row_page']['items']
        assert [wave['label'], ping['label']] == ['wave', 'ping']
        assert wave['first_seen'] == wave['last_seen'] == wave['mentions'][0]['sent_at']
        assert ping['first_seen'] == ping['mentions'][-1]['sent_at'] < ping['last_seen'] == ping['mentions'][0]['sent_at']
        assert report['reading'] == {'complete': True, 'unread': 0, 'messages': None, 'paused': False}
        assert report['effective_window']['start'] < ping['first_seen']


def test_conversation_subjects_count_the_reading_of_this_fan_only(env, tmp_path, monkeypatch):
    from app.analytics.opaque_refs import message_ref

    messages = [('chat-a', f'fan-{index}', 'fan-1', 'ping', 20 - index, 'inbound', False) for index in range(8)]
    messages += [('chat-b', f'other-{index}', 'fan-2', 'wave', 5, 'inbound', False) for index in range(3)]
    x = env(messages=messages)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'before', monkeypatch) as (client, _, __):
        report = _fan_card(client)
        assert report['unavailable_reason'] == 'assessment_incomplete'
        assert report['reading'] == {'complete': False, 'unread': 8, 'messages': 8, 'paused': False}

    # The runner reads the open chat first, from its newest message.
    x.runner.open_conversations = lambda account: ('chat-a',)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'during', monkeypatch) as (client, _, __):
        report = _fan_card(client)
        assert report['reading'] == {'complete': False, 'unread': 7, 'messages': 8, 'paused': False}
        row, = report['row_page']['items']
        assert row['mentions'][0]['reference']['message_ref'] == message_ref(ACCOUNT, 'chat-a', 'fan-7')

    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'after', monkeypatch) as (client, _, __):
        assert _fan_card(client)['reading'] == {'complete': True, 'unread': 0, 'messages': None, 'paused': False}


def test_conversation_subjects_tell_when_the_unread_messages_wait_for_the_creator(env, tmp_path, monkeypatch):
    x = env(messages=[('chat-a', 'fan', 'fan-1', 'ping', 5, 'inbound', False)])
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        assert _fan_card(client)['reading'] == {'complete': False, 'unread': 1, 'messages': None, 'paused': False}
        with x.repository.database.transaction() as db:
            x.jobs.set_enrollment_mode_in(db, x.enrollment.enrollment_id, 'paused', policy=x.policy)
        assert _fan_card(client)['reading'] == {'complete': False, 'unread': 1, 'messages': None, 'paused': True}


def test_earlier_messages_of_a_subject_continue_from_its_mentions(env, tmp_path, monkeypatch):
    from app.analytics.opaque_refs import message_ref

    # The newest message names the subject four times and takes one place, like every other message.
    messages = [('chat-a', 'ping-0', 'fan-1', 'ping ping ping ping', 1, 'inbound', False)]
    messages += [('chat-c' if index % 2 else 'chat-a', f'ping-{index}', 'fan-1', 'ping ping', 1 + index, 'inbound', False)
                 for index in range(1, 8)]
    messages += [('chat-a', 'answer', ACCOUNT, 'Synthetic outbound', 4.5, 'outbound', False),
                 ('chat-a', 'wave', 'fan-1', 'wave', 3, 'inbound', False)]
    x = env(messages=messages)
    drain(x)
    maintained(x, x.cut)

    def location(mention):
        return mention['reference']['message_ref']

    def saved(start, end):
        return [message_ref(ACCOUNT, 'chat-c' if index % 2 else 'chat-a', f'ping-{index}') for index in range(start, end)]

    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        report = _fan_card(client)
        ping, wave = report['row_page']['items']
        assert ping['label'] == 'ping' and wave['earlier'] is None
        assert [location(mention) for mention in ping['mentions']] == saved(0, 3)
        first = _fan_card(client, row_limit=1)
        rest = _fan_card(client, row_limit=1, row_cursor=first['row_page']['next_cursor'],
                         expected_normalization_sha256=first['normalization_sha256'])
        assert [row['label'] for row in rest['row_page']['items']] == ['wave']
        # Only the first page looks through the messages of the fan.
        assert first['reading'] == report['reading'] and rest['reading'] is None
        pinned = dict(expected_normalization_sha256=report['normalization_sha256'], subject_id=ping['subject_id'])
        seen, cursor = [], ping['earlier']
        while cursor:
            page = _fan_card(client, **pinned, row_cursor=cursor)
            row, = page['row_page']['items']
            assert page['publication'] == report['publication'] and page['row_page']['next_cursor'] is None
            assert page['reading'] is None
            assert (row['occurrences'], row['messages'], row['last_seen'], row['first_seen']) == (
                18, 8, ping['last_seen'], ping['first_seen'])
            seen.append([location(mention) for mention in row['mentions']])
            cursor = row['earlier']
        assert seen == [saved(3, 6), saved(6, 8)]

        # The cursor belongs to its subject and to the list it came from.
        cursor = ping['earlier']
        for changed in (dict(subject_id=wave['subject_id']), dict(subject_id=None)):
            params = {key: value for key, value in dict(SUBJECTS_REQUEST, conversation_id='chat-a', row_cursor=cursor,
                                                        **{**pinned, **changed}).items() if value is not None}
            assert client.get(CONVERSATION_SUBJECTS, params=params).status_code == 422
        assert client.get(CONVERSATION_SUBJECTS, params=dict(
            SUBJECTS_REQUEST, conversation_id='chat-a', subject_id=ping['subject_id'])).status_code == 422


def test_conversation_subjects_cannot_retarget_saved_totals(env, tmp_path, monkeypatch):
    x = env(messages=[
        ('chat-a', 'first', 'fan-1', 'ping', 8, 'inbound', False),
        ('chat-b', 'second', 'fan-2', 'wave', 3, 'inbound', False),
    ])
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        params = dict(SUBJECTS_REQUEST, conversation_id='chat-a')
        assert client.get(CONVERSATION_SUBJECTS, params=params).json()['row_page']['items']
        with x.repository.database.transaction() as db:
            db.execute("UPDATE account_chats SET platform_user_id=? WHERE creator_account_id=? AND chat_id=?",
                       ('fan-2', ACCOUNT, 'chat-a'))
        response = client.get(CONVERSATION_SUBJECTS, params=params)
        assert response.status_code == 503
        assert 'row_page' not in response.json()


def test_conversation_subjects_fan_scope_and_unmapped_chat(env, tmp_path, monkeypatch):
    from app.analytics.opaque_refs import conversation_ref, message_ref, participant_ref

    x = env(messages=[
        ('chat-a', 'first', 'fan-1', 'ping', 8, 'inbound', False),
        ('chat-c', 'second', 'fan-1', 'ping', 6, 'inbound', False),
        ('chat-a', 'first-next', ACCOUNT, 'Synthetic outbound', 5, 'outbound', False),
        ('chat-c', 'second-next', ACCOUNT, 'Synthetic outbound', 4, 'outbound', False),
        ('chat-b', 'unrelated', 'fan-2', 'wave', 3, 'inbound', False),
    ])
    drain(x)
    maintained(x, x.cut)
    other_account = account_ref('fixture-other-account')
    with x.f.stores.projections.database.transaction() as db:
        source = db.execute("SELECT * FROM nlp_report_sources WHERE message_id='first'").fetchone()
        db.execute('INSERT INTO nlp_report_sources VALUES(' + ','.join('?' for _ in source) + ')',
                   (other_account, *tuple(source)[1:]))
        subject_id = db.execute('INSERT INTO nlp_subjects(account_ref,key) VALUES(?,?)',
                                (other_account, 'foreign')).lastrowid
        db.execute("""INSERT INTO nlp_report_findings
            SELECT ?,message_id,span_start,span_end,category_id,task,'foreign',reason,?,sent_at,speaker_ref,participant
            FROM nlp_report_findings WHERE account_ref=? AND message_id='first'""",
            (other_account, subject_id, account_ref(ACCOUNT)))
        assert db.execute('SELECT speaker_ref FROM nlp_subject_senders WHERE account_ref=?',
                          (other_account,)).fetchone()[0] == participant_ref(ACCOUNT, 'fan-1')

    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        params = dict(SUBJECTS_REQUEST, conversation_id='chat-a')
        report = client.get(CONVERSATION_SUBJECTS, params=params).json()
        row, = report['row_page']['items']
        assert row['label'] == 'ping' and row['occurrences'] == row['messages'] == 2
        for mention, chat, anchor, next_id in zip(row['mentions'], ('chat-c', 'chat-a'),
                                                 ('second', 'first'), ('second-next', 'first-next'), strict=True):
            current = mention['reference']
            next_ref = mention['next']['reference']
            assert current['account_ref'] == next_ref['account_ref'] == account_ref(ACCOUNT)
            assert current['conversation_ref'] == next_ref['conversation_ref'] == conversation_ref(ACCOUNT, chat)
            assert current['message_ref'] == message_ref(ACCOUNT, chat, anchor)
            assert next_ref['message_ref'] == message_ref(ACCOUNT, chat, next_id)
            for ref in (current, next_ref):
                evidence = post_card(client, ref)
                assert evidence.status_code == 200 and evidence.json()['location']['conversation_id'] == chat
        for conversation in ('chat-e', 'missing-chat'):
            unavailable = client.get(CONVERSATION_SUBJECTS, params=dict(params, conversation_id=conversation)).json()
            assert unavailable['availability'] == 'unavailable'
            assert unavailable['unavailable_reason'] == 'participant_unavailable'
            assert not unavailable['row_page']['items']


@pytest.mark.parametrize(('first', 'has_later', 'expected'), [
    ('oversized', False, 'unreadable'), ('oversized', True, 'unreadable'),
    ('invalid', True, 'unreadable'), ('system', True, 'found'),
])
def test_conversation_subjects_first_creator_message(env, tmp_path, monkeypatch, first, has_later, expected):
    from app.analytics.opaque_refs import message_ref

    messages = [
        ('chat-a', 'anchor', 'fan-1', 'ping', 8, 'inbound', False),
        ('chat-a', 'first', ACCOUNT, 'x' * 65_537 if first in ('oversized', 'system') else 'Synthetic outbound',
         6, 'outbound', first == 'system'),
    ]
    if has_later:
        messages.append(('chat-a', 'later', ACCOUNT, 'Synthetic outbound', 4, 'outbound', False))
    x = env(messages=messages)
    drain(x)
    maintained(x, x.cut)
    if first == 'invalid':
        from app.analytics import canonical_source

        materialize = canonical_source._transaction_message

        def invalid_source(account, location, row, **metadata):
            if location.message_id == 'first':
                row = (*tuple(row)[:6], 'x' * 129, *tuple(row)[7:])
            return materialize(account, location, row, **metadata)

        monkeypatch.setattr(canonical_source, '_transaction_message', invalid_source)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        result = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a'))
        assert result.status_code == 200
        following = result.json()['row_page']['items'][0]['mentions'][0]['next']
        assert following['state'] == expected
        if expected == 'found':
            assert following['reference']['message_ref'] == message_ref(ACCOUNT, 'chat-a', 'later')
        else:
            assert following['reference'] is None


@pytest.mark.parametrize('mention_ahead', [True, False])
def test_conversation_subjects_admitted_clock_ahead(env, tmp_path, monkeypatch, mention_ahead):
    from app.analytics.opaque_refs import message_ref

    x = env(messages=[
        ('chat-a', 'anchor', 'fan-1', 'ping', -1 if mention_ahead else 1, 'inbound', False),
        ('chat-a', 'later', ACCOUNT, 'Synthetic outbound', -2, 'outbound', False),
    ])
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        result = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a'))
        assert result.status_code == 200
        report = result.json()
        mention = report['row_page']['items'][0]['mentions'][0]
        assert (datetime.fromisoformat(mention['sent_at']) > x.now) == mention_ahead
        assert datetime.fromisoformat(report['expires_at']) > x.now
        following = mention['next']['reference']
        assert datetime.fromisoformat(following['sent_at']) > x.now
        assert following['message_ref'] == message_ref(ACCOUNT, 'chat-a', 'later')
        assert post_card(client, following).status_code == 200


def test_conversation_subjects_omits_creator_append_after_publication(env, tmp_path, monkeypatch):
    from tests.test_report_maintenance import _insert_message
    from tests.continuous_analytics_fixture import advance

    x = env(messages=[('chat-a', 'anchor', 'fan-1', 'ping', 1, 'inbound', False)])
    drain(x)
    maintained(x, x.cut)
    x.f.clock.now += timedelta(minutes=5)
    with x.repository.database.transaction() as db:
        _insert_message(db, x.f.clock.now, 0, 'chat-a', 'appended', ACCOUNT, 'Synthetic outbound', 0, 'outbound', False)
        advance(db)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        result = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a')).json()
        ref = result['row_page']['items'][0]['mentions'][0]['next']['reference']
        assert ref is None


@pytest.mark.parametrize(('kind', 'reason'), [
    ('missing', 'no_saved_sources'), ('pending', 'assessment_incomplete'), ('assessed', None),
])
def test_conversation_subjects_empty_requires_assessment(env, tmp_path, monkeypatch, kind, reason):
    x = env(messages=[('chat-a', 'target', 'fan-1', 'Synthetic text', 6, 'inbound', False)]
            if kind != 'missing' else [('chat-b', 'other-fan', 'fan-2', 'Synthetic text', 6, 'inbound', False)])
    if kind != 'pending':
        drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        report = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a')).json()
        assert report['row_page']['items'] == []
        assert report['unavailable_reason'] == reason
        assert report['availability'] == ('unavailable' if reason else 'available')
        if reason is None:
            assert report['effective_window']['start'] and report['expires_at']



@pytest.mark.parametrize('length', [257, 512, 513])
def test_conversation_subjects_uses_evidence_id_limit(env, tmp_path, monkeypatch, length):
    from app.models.recurring_mentions import ConversationSubjectsRequest
    from pydantic import ValidationError
    from tests import test_report_maintenance as fixtures

    conversation_id = 'c' * length
    if length <= 512:
        monkeypatch.setitem(fixtures.CHATS, conversation_id, 'fan-1')
    chat = conversation_id if length <= 512 else 'chat-a'
    x = env(messages=[(chat, 'target', 'fan-1', 'ping', 1, 'inbound', False)])
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        params = dict(SUBJECTS_REQUEST, conversation_id=conversation_id)
        result = client.get(CONVERSATION_SUBJECTS, params=params)
        if length == 513:
            assert result.status_code == 422
            with pytest.raises(ValidationError):
                ConversationSubjectsRequest(**params)
        else:
            assert result.status_code == 200
            assert ConversationSubjectsRequest(**params).conversation_id == conversation_id
            assert [row['label'] for row in result.json()['row_page']['items']] == ['ping']


@pytest.mark.parametrize('direction', ['outbound', 'inbound'])
def test_conversation_subjects_has_messages_without_fan_assessment(env, tmp_path, monkeypatch, direction):
    sender = ACCOUNT if direction == 'outbound' else 'unrelated'
    x = env(messages=[('chat-a', 'target', sender, 'Synthetic text', 6, direction, False)])
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        result = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a'))
        assert result.status_code == 200
        report = result.json()
        assert report['availability'] == 'unavailable'
        assert report['unavailable_reason'] == 'assessment_incomplete'
        assert report['row_page']['items'] == []


def test_conversation_subjects_read_uses_time_index_for_window(env, tmp_path, monkeypatch):
    from app.analytics import recurring_mentions

    x = env(messages=[('chat-a', 'target', 'fan-1', 'ping', 1, 'inbound', False)])
    drain(x)
    maintained(x, x.cut)

    coverage_calls = []
    coverage = recurring_mentions._coverage

    def track_coverage(*args):
        coverage_calls.append(True)
        return coverage(*args)

    monkeypatch.setattr(recurring_mentions, '_coverage', track_coverage)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        result = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a'))
        assert result.status_code == 200
        assert datetime.fromisoformat(result.json()['effective_window']['start']) == x.now - timedelta(days=1)
        assert not coverage_calls


@pytest.mark.parametrize("literal", [False, True])
def test_spelling_outside_evidence_page_is_checked(env, tmp_path, monkeypatch, literal):
    x = env(messages=[
        ("chat-a", "one", "fan-1", "ping", 1, "inbound", False),
        ("chat-b", "two", "fan-2", "ping", 2, "inbound", False),
        ("chat-a", "three", "fan-1", "wave", 3, "inbound", False),
        ("chat-b", "four", "fan-2", "wave", 4, "inbound", False),
    ])
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / "session", monkeypatch) as (client, _, __):
        path = FINDINGS + "/literals" if literal else REPORT
        params = dict(_pin(client), evidence_limit=1)
        first = client.get(path, params=params).json()
        other = next(row for row in first["row_page"]["items"] if row["literal_key"] == "wave")
        params.update(subject_id=other["subject_id"], expected_normalization_sha256=first["normalization_sha256"])
        if literal:
            params.update(category_id=other["category_id"])
        page = client.get(path, params=params).json()
        assert any(row["literal_key"] == "ping" for row in page["row_page"]["items"])
        assert len(page["evidence_page"]["items"]) == 1
        with x.repository.database.transaction() as db:
            for key in ("one", "two"):
                _message_update("text", "changed", key)(db)
        assert client.get(path, params=params).status_code == 503


def test_pinned_following_survives_backfill(env, tmp_path, monkeypatch):
    x = env(messages=[
        ("chat-a", "anchor", "fan-1", "ping", 1, "inbound", False),
        ("chat-a", "later", ACCOUNT, "Synthetic outbound", -2, "outbound", False),
    ])
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / "session", monkeypatch) as (client, _, __):
        params = dict(SUBJECTS_REQUEST, conversation_id="chat-a")

        def mention():
            result = client.get(CONVERSATION_SUBJECTS, params=params)
            assert result.status_code == 200
            return result.json()["row_page"]["items"][0]["mentions"][0]

        before = mention()
        assert before["next"]["state"] == "found"
        anchor = datetime.fromisoformat(before["sent_at"])
        with x.repository.database.transaction() as db:
            for i in range(1, 22):
                item = dict(message_id=f"new-{i}", chat_id="chat-a", sender_platform_user_id="fan-1",
                            direction="inbound", sent_at=(anchor + timedelta(seconds=i)).isoformat(), text="synthetic")
                assert x.f.repositories.history._merge_message(db, ACCOUNT, item, 1, 1002+i, None, x.now.isoformat())
        assert mention()["next"] == before["next"]
