"""Grouped HTTP reads preserve saved state and existing evidence authority."""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics.errors import ProjectionBackpressure, ProjectionUnavailable
from app.analytics.nlp_navigation import NavigationRegistry
from app.models.insights import GroupedFindingsRequest
from app.nlp.navigation import navigation_identity
from tests.evidence_cards import card_item, post_card
from tests.test_nlp_navigation_read import descriptor
from tests.test_nlp_read_projection import ready, report_snapshot

pytestmark = pytest.mark.ci_tier('integration')


@pytest.fixture
def navigation_api(ready, monkeypatch, tmp_path):
    from tests.test_recurring_report_route import report_client
    declaration = descriptor(ready.profile)
    with report_client(ready.report, tmp_path / 'http.sqlite3', monkeypatch,
                       navigation=NavigationRegistry((declaration,))) as (client, scheduled, _):
        yield SimpleNamespace(client=client, scheduled=scheduled, declaration=declaration)


def query(ready):
    return ready.request.model_dump(mode='json', include={'expected_publication_id', 'request_version'})


def test_grouped_http_reuses_saved_report_and_exact_source_evidence(navigation_api, ready):
    api = navigation_api
    path = '/api/v1/insights/findings'
    with ready.fixture.stores.projections.database.read() as db:
        before = report_snapshot(db)
        assert before["nlp_report_findings"]
    flat = api.client.get(path, params=query(ready))
    grouped = api.client.get(path, params=query(ready) | {'view': 'grouped'})
    assert flat.status_code == grouped.status_code == 200
    body = grouped.json()
    assert grouped.headers['cache-control'] == 'no-store'
    assert body['schema_version'] == 'analytics-findings.v5'
    assert body['category_filter'] is None
    assert body['navigation']['policy'] == navigation_identity(api.declaration).model_dump(mode='json')
    for field in ('publication', 'presentation', 'tasks', 'comparison',
                  'conversation_page', 'evidence_page'):
        assert body[field] == flat.json()[field]
    reference = next(item['reference'] for item in body['evidence_page']['items']
                     if item['reference']['span'] and item['reference']['span']['start'] == 7)
    source = post_card(api.client, reference)
    assert source.status_code == 200 and card_item(source)['text'][7:11] == 'echo'
    with ready.fixture.stores.projections.database.read() as db:
        assert report_snapshot(db) == before
    assert not api.scheduled


def test_grouped_http_is_closed_and_pins_pages_without_scheduling(navigation_api, ready):
    api = navigation_api
    path = '/api/v1/insights/findings'
    base = query(ready) | {'view': 'grouped'}
    pin = 'sha256:' + navigation_identity(api.declaration).sha256
    first = api.client.get(path, params=base)
    assert first.status_code == 200
    page = api.client.get(path, params=base | {'evidence_offset': 1, 'evidence_limit': 1,
                                             'expected_navigation_sha256': pin})
    assert page.status_code == 200, page.text
    assert page.json()['evidence_page']['items'] == first.json()['evidence_page']['items'][1:2]
    for extra in ({'account_id': 'other'}, {'category_task': 'message_topics'},
                  {'evidence_offset': 1}, {'conversation_offset': 1},
                  {'view': 'flat'}, {'navigation': '{}'}, {'expected_navigation_sha256': 'bad'}):
        assert api.client.get(path, params=base | extra).status_code == 422
    duplicate = list(base.items()) + [('view', 'grouped')]
    assert api.client.get(path, params=duplicate).status_code == 422
    flat_pin = api.client.get(path, params=query(ready) | {'expected_navigation_sha256': pin})
    assert flat_pin.status_code == 422 and flat_pin.headers['cache-control'] == 'no-store'
    for change in ({'expected_navigation_sha256': 'sha256:' + 'f' * 64},
                   {'expected_publication_id': uuid4().hex}):
        stale = api.client.get(path, params=base | change)
        assert stale.status_code == 503 and stale.headers['cache-control'] == 'no-store'
    assert not api.scheduled


def test_undeclared_grouping_keeps_flat_reads_and_shares_existing_limits(ready):
    owner = ready.resources
    plan = GroupedFindingsRequest.model_validate(ready.request.model_dump() | {'view': 'grouped'})
    result = owner.findings(ready.policy, plan)
    assert result.navigation.availability == 'not_declared'
    assert result.navigation.policy is None and result.navigation.current == ()
    assert result.tasks == owner.findings(ready.policy, ready.request).tasks
    assert owner._slots.acquire(blocking=False)
    assert owner._slots.acquire(blocking=False)
    try:
        with pytest.raises(ProjectionBackpressure):
            owner.findings(ready.policy, plan)
    finally:
        owner._slots.release()
        owner._slots.release()
    with pytest.raises(AttributeError):
        owner.findings_navigation = NavigationRegistry()
    owner.close()
    assert owner.wait_closed()
    with pytest.raises(ProjectionUnavailable):
        owner.findings(ready.policy, plan)
