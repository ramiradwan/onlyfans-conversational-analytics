"""Closed observation requests and source-link records."""
import pytest
from pydantic import ValidationError

from app.models.nlp_observations import ObservationLinksRequest, ObservationSupport

pytestmark = pytest.mark.ci_tier('fast')


PIN = dict(request_version='analytics-findings-request.v1',
           expected_publication_id='123456781234412381234567890abcde')


def request(**changes):
    return ObservationLinksRequest.model_validate({**PIN,
        'focus': {'kind':'category','selection':{'task':'message_topics','category_id':'same'}}, **changes})


@pytest.mark.parametrize('changes', [
    {'row_offset':0}, {'conversation_limit':50}, {'category_filter':None},
    {'evidence_offset':1}, {'expected_normalization_sha256':'sha256:'+'2'*64},
    {'evidence_limit':101}, {'expected_generation':True},
])
def test_requests_reject_unused_fields_unpinned_pages_and_topic_normalization(changes):
    assert request().focus.kind == 'category'
    with pytest.raises(ValidationError):
        request(**changes)


def test_both_focus_types_have_distinct_pin_requirements():
    for focus in ({'kind':'literal','subject_id':2,'category_id':'same'},
                  {'kind':'category','selection':{'task':'concept_mentions','category_id':'same'}}):
        body = {**PIN, 'focus':focus}
        if focus['kind'] == 'literal':
            with pytest.raises(ValidationError): ObservationLinksRequest.model_validate(body)
        body.update(expected_normalization_sha256='sha256:'+'3'*64)
        plan = ObservationLinksRequest.model_validate(body)
        assert plan.focus.kind == focus['kind']
        if plan.focus.kind == 'literal':
            assert (plan.focus.subject_id, plan.focus.category_id) == (2, 'same')
        with pytest.raises(ValidationError):
            ObservationLinksRequest.model_validate({**body,'evidence_offset':1})
        assert ObservationLinksRequest.model_validate({**body,'evidence_offset':1,
            'expected_view_sha256':'sha256:'+'4'*64}).evidence_offset == 1
    for focus in ({'kind':'category','selection':{'task':'message_topics','category_id':'x'},'node_id':'sha256:'+'2'*64},
                  {'kind':'category'}, {'kind':'literal'}, {'kind':'other'},
                  {'kind':'literal','subject_id':2}, {'kind':'literal','category_id':'same'},
                  {'kind':'literal','subject_id':'2','category_id':'same'},
                  {'kind':'literal','subject_id':0,'category_id':'same'},
                  {'kind':'literal','subject_id':2,'category_id':'same','node_id':'sha256:'+'2'*64}):
        with pytest.raises(ValidationError):
            request(focus=focus)


def test_support_requires_distinct_message_partition_and_nonempty_conversations():
    for values in ((0,1,1,1,0), (1,1,1,1,1), (0,0,1,0,0), (2,1,1,1,0)):
        with pytest.raises(ValidationError):
            ObservationSupport(**dict(zip(('supporting_conversations','supporting_messages','occurrences',
                'complete_supporting_messages','partial_supporting_messages'),values)))
