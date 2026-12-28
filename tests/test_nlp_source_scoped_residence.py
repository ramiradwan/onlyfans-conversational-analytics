"""A residence's registered children with every account scan refused."""
import pytest

from app.models.knowledge_contributions import SourceScopedJobSpec
from app.persistence.committed_results import ResultReader
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_canonical_execution import authority_basis, execution, rows  # noqa: F401
from tests.test_nlp_shared_residence import retained, saved_records, turn_sources  # noqa: F401
from tests.test_text_analysis_source_scoped_jobs import refuse_account_scans

pytestmark = pytest.mark.ci_tier('integration')


@pytest.mark.parametrize('retained', ['mentions', 'split'], indirect=True)
def test_a_residence_prepares_commits_and_replays_children_without_an_account_scan(turn_sources, monkeypatch):
    e, x = turn_sources
    calls = refuse_account_scans(monkeypatch)
    before = x.runner.findings.state(ACCOUNT)
    assert x.runner.process_batch(ACCOUNT)
    assert len(saved_records(x)) == 2
    seals = rows(x, 'knowledge_seals')
    assert len(seals) == 2 and not rows(x, 'knowledge_jobs')
    with x.repository.database.read() as db:
        reader = ResultReader(db)
        assert all(type(reader.locate(seal['job_id'], by_job=True).spec) is SourceScopedJobSpec for seal in seals)
    with x.f.stores.projections.database.read() as db:
        assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state='done'").fetchone()[0] == 2
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('nlp_records','nlp_record_origins')").fetchone()
    after = x.runner.findings.state(ACCOUNT)
    assert after['queue_epoch'] == before['queue_epoch'] + 2
    assert calls == []
