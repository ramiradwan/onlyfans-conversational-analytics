"""100k identity boundary regression, not full-question latency qualification."""

from pathlib import Path

import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.query_sql import source_snapshot
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from tools import analytics_qualification as qualification
from tools.analytics_qualification_fixture import Workload

pytestmark = [pytest.mark.ci_tier('scale')]


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
def test_rechecking_100k_identity_fits_the_unchanged_request_budget(tmp_path):
    manifest = qualification.read_json(Path(__file__).resolve().parents[1] /
                                      "docs/analytics/acceptance-manifest.json")
    work = Workload(tmp_path, manifest, 100000, question_case="populated")
    try:
        source = HistoryAnalyticsSource(work.f.repositories.history)
        now = [0.0]
        source._tokens._clock = lambda: now[0]
        with work.f.repositories.database.read_snapshot() as db:
            expected = source.observed_token_in(db, work.account)
        assert expected is not None
        for instant in (0.0, 61.0):
            now[0] = instant
            for _ in range(100):
                budget = QuestionBudget(QuestionLimits())
                with source_snapshot(work.f.repositories.database, budget) as db:
                    assert source.observed_token_in(db, work.account) == expected
                assert budget.limits.max_records == 10000
    finally:
        work.close()
