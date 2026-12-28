from copy import deepcopy
from datetime import timedelta
import hashlib
import json

import pytest

from app.analytics.graph_export import export_account
from app.analytics.projection_encoding import (
    ENRICHMENT_UNIT_PIPELINE_REVISION, projection_document, projection_digest,
)
from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture, cleanup

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.fixture(scope='module', params=[0, 35])
def projection(tmp_path_factory, request):
    fixture = make_fixture(tmp_path_factory.mktemp("analytics"), conversations=3, messages=request.param)
    try:
        model = fixture.source.account_read_model(ACCOUNT)
        return export_account(ACCOUNT, model, cutoff=NOW - timedelta(days=90)).projection
    finally:
        cleanup(fixture)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False)


def independent_projection_digest(data):
    if ENRICHMENT_UNIT_PIPELINE_REVISION not in data['pipeline_revision']:
        value = deepcopy(data)
        value.pop('projection_digest', None)
        return 'sha256:' + hashlib.sha256(canonical(value).encode()).hexdigest()

    header = {
        key: value for key, value in data.items()
        if key not in {'projection_digest', 'message_enrichments', 'conversation_metrics'}
    }
    digest = hashlib.sha256(b'analytics-projection.enrichment-units.v1\0')
    digest.update(canonical(header).encode())
    metrics = hashlib.sha256()
    for ordinal, item in enumerate(data['conversation_metrics']):
        if ordinal:
            metrics.update(b'\n')
        metrics.update(canonical(item).encode())
    digest.update(b'\0conversation_metrics:')
    digest.update(str(len(data['conversation_metrics'])).encode('ascii'))
    digest.update(b':')
    digest.update(metrics.hexdigest().encode('ascii'))

    order, groups = [], {}
    for item in data['message_enrichments']:
        reference = item['conversation_ref']
        if reference not in groups:
            groups[reference] = []
            order.append(reference)
        groups[reference].append(canonical(item).encode())
    for reference in order:
        messages = groups[reference]
        if 'graph.relationship.v2' in data['pipeline_revision']:
            ordered = b''.join(hashlib.sha256(record).digest() for record in messages)
        else:
            ordered = b'\n'.join(messages)
        content = hashlib.sha256(ordered).hexdigest()
        digest.update(b'\0message_enrichment:')
        digest.update(reference.encode('ascii'))
        digest.update(b':')
        digest.update(str(len(groups[reference])).encode('ascii'))
        digest.update(b':')
        digest.update(content.encode('ascii'))
    return 'sha256:' + digest.hexdigest()


def test_streamed_projection_encoding_is_byte_identical(projection):
    data = projection.model_dump(mode="json")
    assert projection_document(projection) == canonical(data)
    assert projection_digest(projection) == independent_projection_digest(data) == projection.projection_digest


def test_projection_digest_never_dumps_the_complete_arrays(projection, monkeypatch):
    cls = type(projection)
    original = cls.model_dump

    def bounded_dump(self, *args, **kwargs):
        assert {"message_enrichments", "conversation_metrics"} <= kwargs["exclude"]
        return original(self, *args, **kwargs)

    monkeypatch.setattr(cls, "model_dump", bounded_dump)
    assert projection_digest(projection) == projection.projection_digest
