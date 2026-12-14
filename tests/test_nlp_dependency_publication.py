"""Profile changes preserve dependency rollback data."""
import hashlib
import json

import pytest

from app.nlp.profiles import AnalysisProfile, canonical_bytes
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_artifact_store import example
from tests.test_nlp_dependencies import env
from tests.test_nlp_profile_authentication import sign

pytestmark = pytest.mark.ci_tier('integration')


def test_profile_switch_reselection_and_rollback_preserve_dependency_directories(env):
    e = env
    first = e.profile
    e.selected()
    before = e.findings.state(ACCOUNT)
    second, payloads = example('split')
    document = second.model_dump(mode='json')
    document['revision'] = '2'
    document['presentation'].update(revision='2', sha256=hashlib.sha256(b'second labels').hexdigest())
    e.profile = second = AnalysisProfile.model_validate_json(json.dumps(document))
    e.approved.add(second.identity_digest())
    e.objects['profiles/' + second.identity_digest()] = sign(canonical_bytes(second))
    e.objects.update({'data/' + hashlib.sha256(raw).hexdigest(): raw for raw in payloads.values()})
    e.service.learn(e.catalog(sequence=2))
    e.selected()
    assert e.findings.state(ACCOUNT)['selection_epoch'] > before['selection_epoch']
    first_directory = e.artifacts.reopen(first).directory
    second_directory = e.artifacts.reopen(second).directory
    assert first_directory != second_directory

    prior = e.findings.state(ACCOUNT)['selection_epoch']
    e.service.select(ACCOUNT, second.profile_id, second.revision)
    assert e.findings.state(ACCOUNT)['selection_epoch'] > prior
    assert AnalysisProfile.model_validate_json(
        e.findings.state(ACCOUNT)['previous_profile_json']) == first
    e.service.remove(ACCOUNT, first.profile_id, first.revision)
    assert first_directory.exists()
    selected = e.findings.state(ACCOUNT)['selection_epoch']
    e.service.select(ACCOUNT, None, None, rollback=True)
    assert AnalysisProfile.model_validate_json(e.findings.state(ACCOUNT)['profile_json']) == first
    assert e.findings.state(ACCOUNT)['selection_epoch'] > selected
    e.service.remove(ACCOUNT, second.profile_id, second.revision)
    assert first_directory.exists() and second_directory.exists()
