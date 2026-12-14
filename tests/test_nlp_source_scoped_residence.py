"""A residence's registered children with every account scan refused."""
import pytest

from app.models.knowledge_contributions import JobSpec, SourceScopedJobSpec
from app.persistence.contributions import _load
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_canonical_execution import authority_basis, execution, rows  # noqa: F401
from tests.test_nlp_shared_residence import retained, saved_records, turn_sources  # noqa: F401
from tests.test_text_analysis_source_scoped_jobs import refuse_account_scans

pytestmark = pytest.mark.ci_tier('integration')


@pytest.mark.parametrize('retained', ['mentions', 'split'], indirect=True)
def test_a_residence_prepares_commits_and_replays_children_without_an_account_scan(turn_sources, monkeypatch):
    e, x = turn_sources
    from app.analytics import nlp_contribution_replay, nlp_findings_store
    calls = refuse_account_scans(monkeypatch)

    def unexpected_scan(*args, **kwargs):
        pytest.fail('registered source replay walked the inventory')

    for module in (nlp_contribution_replay, nlp_findings_store):
        monkeypatch.setattr(module, 'inventory_digest', unexpected_scan)
    before = x.runner.findings.state(ACCOUNT)
    assert x.runner.process_batch(ACCOUNT)
    assert len(saved_records(x)) == 2
    jobs = rows(x, 'knowledge_jobs')
    assert len(jobs) == 2 and all(job['state'] == 'committed' for job in jobs)
    assert all(type(_load(JobSpec, bytes(job['spec']))) is SourceScopedJobSpec for job in jobs)
    with x.f.stores.database.read() as db:
        assert db.execute('SELECT count(*) FROM nlp_record_origins').fetchone()[0] == 2
    after = x.runner.findings.state(ACCOUNT)
    assert after['inventory_digest'] == before['inventory_digest']
    for revision in ('completion_revision', 'availability_revision', 'notification_revision'):
        assert after[revision] == before[revision] + 2
    assert calls == []
