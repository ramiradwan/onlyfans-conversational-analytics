"""Source-backed topic and literal incidences under one admitted read."""
from datetime import timedelta
import json

import pytest
from pydantic import ValidationError

from app.analytics.errors import InvalidAnalyticsRequest, ProjectionBackpressure, ProjectionUnavailable
from app.analytics.opaque_refs import conversation_ref
from app.analytics.query_execution import QuestionCancelled
from app.models.nlp_observations import ObservationLinksRequest, ObservationLinksResponse
from app.nlp.profiles import AnalysisProfile
from tests.evidence_cards import read_card
from tests.continuous_analytics_fixture import ACCOUNT, advance
from tests.test_nlp_read_projection import FixtureAdapter, ready, report_snapshot  # noqa: F401
from tests.test_nlp_task_subsets import publish, subset  # noqa: F401

pytestmark = pytest.mark.ci_tier('integration')


def plan(ready, task='message_topics', category='topic.synthetic', **overrides):
    return ObservationLinksRequest.model_validate(dict(request_version=ready.request.request_version,
        expected_publication_id=ready.request.expected_publication_id,
        focus=overrides.pop('focus', {'kind':'category','selection':{'task':task,'category_id':category}}), **overrides))


def fetch(ready, **kwargs):
    return ready.resources.findings(ready.policy, plan(ready, **kwargs))


def test_topic_links_keep_population_counts_partial_state_and_no_normalization_access(ready, monkeypatch):
    from app.analytics import nlp_literal_read
    def forbidden(*args, **kwargs): raise AssertionError('normalization accessed')
    monkeypatch.setattr(nlp_literal_read,'literal_unavailable',forbidden)
    old = ready.resources.findings(ready.policy, ready.request)
    result = fetch(ready)
    assert result.tasks == old.tasks
    assert result.publication == old.publication
    assert result.normalization_status == 'not_required'
    assert result.normalization_sha256 is result.normalization_coverage is result.focus_coverage is None
    assert result.support.model_dump() == dict(supporting_conversations=1, supporting_messages=3, occurrences=3,
        complete_supporting_messages=2, partial_supporting_messages=1)
    assert len(result.link_page.items) == 3
    assert {link.assessment for link in result.link_page.items} == {'complete','partial'}
    for link in result.link_page.items:
        assert link.kind == 'message_topic' and link.reference.span is None
        assert link.source.source_ref == link.reference.message_ref
        assert link.provenance.publication_id == result.publication.publication_id
        assert read_card(ready.resources, ready.policy, link.reference).anchor.text.startswith('\U0001f600')


@pytest.mark.parametrize('ready',['categories'],indirect=True)
def test_same_category_id_across_tasks_partial_only_and_zero_hits(ready):
    old = ready.resources.findings(ready.policy, ready.request)
    topic = fetch(ready, category='concept.synthetic')
    mention = fetch(ready, task='concept_mentions', category='concept.synthetic')
    assert topic.tasks == mention.tasks == old.tasks
    assert topic.link_page.total == 1 and mention.link_page.total == 5
    assert topic.link_page.items[0].target.task == 'message_topics'
    assert all(link.target.task == 'concept_mentions' for link in mention.link_page.items)
    partial = fetch(ready, category='topic.partial')
    assert partial.support.occurrences == partial.support.partial_supporting_messages == 1
    assert partial.support.complete_supporting_messages == 0
    zero = fetch(ready, category='topic.zero')
    assert zero.availability == 'available' and zero.link_page.total == zero.support.occurrences == 0
    assert zero.tasks == old.tasks
    with pytest.raises(InvalidAnalyticsRequest): fetch(ready,category='topic.disabled')


def test_literal_links_exact_unicode_spans_counts_and_pinned_pages(ready):
    first = fetch(ready, task='concept_mentions', category='concept.synthetic', evidence_limit=1)
    assert first.link_page.total == first.support.occurrences == 5
    assert first.normalization_coverage == first.focus_coverage
    assert first.normalization_coverage.eligible_occurrences == 5
    second = fetch(ready, task='concept_mentions', category='concept.synthetic', evidence_offset=1, evidence_limit=1,
        expected_view_sha256=first.view_sha256, expected_normalization_sha256=first.normalization_sha256)
    assert first.view_sha256 == second.view_sha256 and first.support == second.support
    assert first.link_page.items[0] != second.link_page.items[0]
    target = first.link_page.items[0].target
    focus = dict(kind='literal', subject_id=target.subject_id, category_id=target.category_id)
    literal = fetch(ready, focus=focus, expected_normalization_sha256=first.normalization_sha256)
    assert all((link.target.subject_id, link.target.category_id) == (target.subject_id, target.category_id)
               for link in literal.link_page.items)
    assert literal.support == first.support and literal.focus_coverage == first.focus_coverage
    assert len({(link.reference.message_ref,link.reference.span.start,link.reference.span.end)
                for link in literal.link_page.items}) == 5
    link = next(link for link in literal.link_page.items if link.reference.span.start == 7)
    resolved = read_card(ready.resources, ready.policy,link.reference)
    assert resolved.anchor.text[7:11] == 'echo' and (resolved.anchor.browser_span.start,resolved.anchor.browser_span.end) == (8,12)
    for change in (dict(subject_id=2**53-1), dict(category_id='concept.disabled')):
        with pytest.raises(InvalidAnalyticsRequest):
            fetch(ready, focus=focus | change, expected_normalization_sha256=first.normalization_sha256)
    for changes in ({'direction':'inbound'},{'conversation_ref':conversation_ref(ACCOUNT,'chat-1')},
                    {'start_date':first.link_page.items[0].reference.sent_at}):
        with pytest.raises(ProjectionUnavailable):
            fetch(ready,task='concept_mentions',category='concept.synthetic',expected_view_sha256=first.view_sha256,
                  expected_normalization_sha256=first.normalization_sha256,**changes)


def mixed_types(profile):
    from tests.test_nlp_literal_read import mixed_types as make_adapter
    document = profile.model_dump(mode='json')
    component = document['components'][0]
    component['tasks'][1]['enabled_ids'].append('concept.zero')
    component['executed_labels'].append(dict(task='concept_mentions', label_id='concept.zero',
                                             description='Synthetic type'))
    return make_adapter(AnalysisProfile.model_validate_json(json.dumps(document)))


@pytest.mark.parametrize('ready', [mixed_types], indirect=True)
def test_category_focus_never_emits_other_types_from_the_same_message(ready):
    first=fetch(ready,task='concept_mentions',category='concept.synthetic',evidence_limit=1)
    second=fetch(ready,task='concept_mentions',category='concept.synthetic',evidence_limit=1,evidence_offset=1,
        expected_normalization_sha256=first.normalization_sha256,expected_view_sha256=first.view_sha256)
    other=fetch(ready,task='concept_mentions',category='concept.other')
    assert first.link_page.total == 2 and other.link_page.total == 3
    assert first.normalization_coverage.eligible_occurrences == 5
    assert first.focus_coverage.eligible_occurrences == 2
    assert {first.link_page.items[0].target.category_id,second.link_page.items[0].target.category_id} == {'concept.synthetic'}
    assert first.link_page.items[0].target.type_id != other.link_page.items[0].target.type_id
    subject = first.link_page.items[0].target.subject_id
    assert subject == other.link_page.items[0].target.subject_id
    for page, category in ((first, 'concept.synthetic'), (other, 'concept.other')):
        literal = fetch(ready, focus=dict(kind='literal', subject_id=subject, category_id=category),
                        expected_normalization_sha256=page.normalization_sha256)
        assert literal.support == page.support
        assert {(item.target.subject_id, item.target.category_id) for item in literal.link_page.items} == {
            (subject, category)
        }
    assert fetch(ready,task='concept_mentions',category='concept.zero').support.occurrences == 0


def test_empty_and_long_keys_are_accounted_without_fabricated_links(ready):
    with ready.fixture.repositories.database.transaction() as db:
        db.execute('UPDATE account_messages SET text=? WHERE message_id=?', ('\U0001f600      echo case0','m-0-0'))
        db.execute('UPDATE account_messages SET text=? WHERE message_id=?', ('\U0001f600 '+ 'z'*257+' case1','m-0-1'))
        advance(db)
    class Unrepresentable(FixtureAdapter):
        def __call__(self, request, cancelled):
            response=json.loads(super().__call__(request,cancelled));number=int(request.items[0].text.rsplit('case',1)[1])
            if number == 1:
                response['items'][0]['tasks'][1]['payload']['findings']=[{'concept_id':'concept.synthetic','span':{'start':2,'end':259}}]
            return json.dumps(response).encode()
    from tests.test_report_maintenance import drain, maintained
    ready.runner.dependencies.adapter = Unrepresentable(ready.profile)
    drain(ready.report)
    maintained(ready.report, ready.report.cut)
    publication = ready.resources.findings(ready.policy, None).publication
    ready.request = ready.request.model_copy(update={'expected_publication_id': publication.publication_id})
    result=fetch(ready,task='concept_mentions',category='concept.synthetic')
    assert result.normalization_coverage.model_dump() == dict(eligible_occurrences=4,mapped_occurrences=2,
        unrepresentable_occurrences=2,supporting_messages=3)
    assert result.focus_coverage == result.normalization_coverage
    assert result.link_page.total == result.support.occurrences == 2
    assert (result.support.complete_supporting_messages,result.support.partial_supporting_messages)==(1,1)
    canonical = ready.resources.findings(ready.policy, ready.request)
    assert next(task for task in canonical.tasks if task.task=='concept_mentions').rows[0].occurrences == 4


def test_refusals_never_masquerade_as_empty_success_or_replace_pins(ready,monkeypatch):
    from app.analytics import nlp_literal_read
    first=fetch(ready,task='concept_mentions',category='concept.synthetic')
    for reason in ('capacity', 'not_prepared'):
        monkeypatch.setattr(nlp_literal_read, 'literal_unavailable', lambda *args: reason)
        result=fetch(ready,task='concept_mentions',category='concept.synthetic')
        assert result.availability=='unavailable' and result.unavailable_reason==reason
        assert result.normalization_status=='unavailable' and result.link_page.total==0
        assert result.tasks==first.tasks
        with pytest.raises(ProjectionUnavailable):
            fetch(ready,task='concept_mentions',category='concept.synthetic',expected_normalization_sha256=first.normalization_sha256)
    with ready.fixture.stores.projections.database.transaction() as db:
        db.execute("UPDATE analytics_capacity SET audit_failed=1 WHERE name='report_rows'")
    with pytest.raises(ProjectionUnavailable):
        fetch(ready, task='concept_mentions', category='concept.synthetic')


def test_direction_conversation_windows_and_exact_identity_not_page_size(ready):
    first=fetch(ready,evidence_limit=1)
    second=fetch(ready,evidence_offset=1,evidence_limit=2,expected_view_sha256=first.view_sha256)
    assert second.view_sha256==first.view_sha256 and second.support==first.support
    assert fetch(ready,direction='inbound').support.supporting_messages==2
    assert fetch(ready,direction='outbound').support.supporting_messages==1
    empty=fetch(ready,conversation_ref=conversation_ref(ACCOUNT,'chat-1'))
    assert empty.link_page.total==0 and empty.tasks[0].eligible_messages==4
    at=first.link_page.items[0].reference.sent_at
    assert fetch(ready,start_date=at,end_date=at).tasks[0].eligible_messages==1
    with pytest.raises(ProjectionUnavailable): fetch(ready,expected_view_sha256='sha256:'+'f'*64)
    with pytest.raises(InvalidAnalyticsRequest): fetch(ready,evidence_offset=4,expected_view_sha256=first.view_sha256)


def test_wire_rejects_forged_source_target_and_provenance(ready):
    result=fetch(ready)
    for field,value in (('assessment','uncertain'),('kind','literal_occurrence')):
        body=json.loads(result.model_dump_json());body['link_page']['items'][0][field]=value
        with pytest.raises(ValidationError): ObservationLinksResponse.model_validate_json(json.dumps(body))
    for path,value in ((('source','source_version'),'f'*64),(('provenance','publication_id'),'123456781234412381234567890abcde'),
                       (('target','category_id'),'topic.second'),(('provenance','component_sha256'),'f'*64)):
        body=json.loads(result.model_dump_json());body['link_page']['items'][0][path[0]][path[1]]=value
        with pytest.raises(ValidationError): ObservationLinksResponse.model_validate_json(json.dumps(body))
    literal=fetch(ready,task='concept_mentions',category='concept.synthetic')
    for field,value in (('type_id','0'*64),('literal_key',' echo ')):
        body=json.loads(literal.model_dump_json());body['link_page']['items'][0]['target'][field]=value
        with pytest.raises(ValidationError): ObservationLinksResponse.model_validate_json(json.dumps(body))


def test_independent_task_absence_is_explicit_without_normalization(subset,monkeypatch):
    from app.analytics import nlp_literal_read
    original, baseline=publish(subset)
    _,_,profile,_,resources,policy,_=subset
    if any(binding.task=='message_topics' for binding in profile.bindings):
        category=next(task for task in original.tasks if task.task=='message_topics').rows[0].category_id
    else:
        category='topic.synthetic'
    monkeypatch.setattr(nlp_literal_read,'literal_unavailable',lambda *a,**kw: (_ for _ in ()).throw(AssertionError('normalization accessed')))
    request=ObservationLinksRequest(request_version=baseline.request_version,
        expected_publication_id=baseline.expected_publication_id,
        focus={'kind':'category','selection':{'task':'message_topics','category_id':category}})
    result=resources.findings(policy,request)
    assert result.tasks==original.tasks and result.task_availability==original.task_availability
    assert result.normalization_status=='not_required'
    if not any(binding.task=='message_topics' for binding in profile.bindings):
        assert result.availability=='unavailable' and result.unavailable_reason=='task_not_declared'
        assert result.link_page.total==0 and result.support.occurrences==0


@pytest.mark.parametrize('deadline',[False,True])
def test_late_cancel_or_deadline_preserves_other_evidence(ready,monkeypatch,deadline):
    from app.analytics import nlp_observation_read
    from app.analytics.query_execution import QuestionLimitExceeded
    original=nlp_observation_read.aggregate_observations
    clear=ready.resources.evidence.clear_account
    cleared=[];cancelled=[False]
    def clearing(policy):
        cleared.append(policy);return clear(policy)
    def stop(*args,**kwargs):
        response=original(*args,**kwargs)
        if deadline: args[5]._deadline=-1
        else: cancelled[0]=True
        return response
    monkeypatch.setattr(nlp_observation_read,'aggregate_observations',stop)
    monkeypatch.setattr(ready.resources.evidence,'clear_account',clearing)
    with pytest.raises(QuestionLimitExceeded if deadline else QuestionCancelled):
        ready.resources.findings(ready.policy,plan(ready),cancellation_check=lambda:cancelled[0])
    assert not cleared


@pytest.mark.parametrize('change', ['source', 'expiry', 'selection'])
def test_observation_revocation_refuses_read_without_account_discard(ready, monkeypatch, change):
    from app.analytics import nlp_observation_read
    from app.persistence.findings_selection import remove_in

    aggregate = nlp_observation_read.aggregate_observations
    original = fetch(ready, task='concept_mentions', category='concept.synthetic')
    registered = dict(ready.resources.evidence._entries)
    assert registered

    def invalidate(*args, **kwargs):
        result = aggregate(*args, **kwargs)
        if change == 'expiry':
            ready.fixture.clock.now += timedelta(days=100)
        else:
            with ready.fixture.repositories.database.transaction() as db:
                if change == 'source':
                    db.execute("UPDATE account_messages SET text='edited' WHERE message_id='m-0-0'")
                    advance(db)
                else:
                    remove_in(db, ACCOUNT)
        return result

    monkeypatch.setattr(nlp_observation_read, 'aggregate_observations', invalidate)
    with pytest.raises(ProjectionUnavailable):
        fetch(ready, task='concept_mentions', category='concept.synthetic',
              expected_normalization_sha256=original.normalization_sha256)
    assert dict(ready.resources.evidence._entries) == registered


def test_shared_slots_cancellation_and_no_persistent_reads(ready):
    with pytest.raises(QuestionCancelled):
        ready.resources.findings(ready.policy,plan(ready),cancellation_check=lambda:True)
    assert ready.resources._slots.acquire(False) and ready.resources._slots.acquire(False)
    try:
        with pytest.raises(ProjectionBackpressure): fetch(ready)
    finally:
        ready.resources._slots.release();ready.resources._slots.release()
    with ready.fixture.stores.projections.database.read() as db: before=report_snapshot(db)
    fetch(ready)
    with ready.fixture.stores.projections.database.read() as db: assert report_snapshot(db)==before
