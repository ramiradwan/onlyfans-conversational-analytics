"""Subject ownership and synthetic unicode adapter."""
import json

import pytest

from app.analytics.opaque_refs import account_ref
from app.nlp import normalization as n
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_processing_publication import ConformanceAdapter
from tests.test_report_maintenance import MESSAGES, authority_basis, drain, env, maintained


pytestmark = pytest.mark.ci_tier('integration')
TEXT = '\U0001f600 cafe\u0301 caf\u00e9 Caf\u00e9 ' + 'x' * 257 + '  '


class LiteralAdapter(ConformanceAdapter):
    outcome = 'assessed_findings'
    def __call__(self, request, cancelled):
        value = json.loads(super().__call__(request,cancelled))
        payload = next(t['payload'] for t in value['items'][0]['tasks'] if t['payload']['task']=='concept_mentions')
        text = request.items[0].text
        spans = [(text.index(word),text.index(word)+len(word)) for word in ('cafe\u0301','caf\u00e9','Caf\u00e9','x'*257)]
        spans.append((len(text)-2,len(text)))
        payload.update(outcome=self.outcome,findings=[])
        if self.outcome in ('assessed_findings','partial'):
            if self.outcome == 'partial':
                payload['coverage'].update(examined=[{'start':0,'end':12}],excluded=[{'start':12,'end':len(text)}])
                spans = spans[:2]
            payload['findings']=[{'concept_id':'concept.synthetic','span':{'start':a,'end':b}} for a,b in spans]
        return json.dumps(value).encode()


def test_subjects_are_owned_by_their_account_and_erased(env):
    from tests.test_report_erasure_owner import finish

    x = env(messages=MESSAGES[:1])
    drain(x)
    maintained(x, x.cut)
    store = x.runner.findings
    store.select('creator.other', x.profile)
    ref = account_ref(ACCOUNT)
    with store.database.transaction() as db:
        by_account = {
            row[0] for row in db.execute('SELECT DISTINCT account_ref FROM nlp_subjects')}
        assert by_account == {ref}
        before = dict(db.execute('SELECT key,id FROM nlp_subjects WHERE account_ref=?', (ref,)))
        assert before
        db.execute('DELETE FROM nlp_report_state')
    maintained(x, x.cut)
    with store.database.read() as db:
        after = dict(db.execute('SELECT key,id FROM nlp_subjects WHERE account_ref=?', (ref,)))
        assert after.keys() == before.keys()
        assert min(after.values()) > max(before.values())
    assert finish(x, whole=True)
    with store.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_subjects WHERE account_ref=?', (ref,)).fetchone()


def test_taxonomy_is_part_of_literal_type_identity(env):
    x = env(messages=MESSAGES[:1])
    taxonomy = x.profile.components[0].tasks[0].taxonomy
    changed = taxonomy.model_copy(update={'revision': 'other'})
    assert n.literal_type_id('concept_mentions.v1', taxonomy, 'concept.synthetic') != n.literal_type_id(
        'concept_mentions.v1', changed, 'concept.synthetic')
