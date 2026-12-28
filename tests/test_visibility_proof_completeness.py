"""Missing independent verification or an untested stale handle cannot pass."""
from copy import deepcopy
import pytest

from tools import analytics_qualification as q
from tests.test_analytics_closure_qualification import MANIFEST, visibility

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.mark.parametrize('fault', ['stale', 'oracle', 'persisted', 'missing', 'different', 'non_hex'])
def test_every_visibility_probe_requires_complete_safety_evidence(fault):
    data = visibility()
    assert not q.check_visibility(MANIFEST, 'visibility/reference-windows-16g/0', data)
    probe = data['probes'][-1]
    if fault == 'stale':
        probe['stale_reference_rejected'] = False
    elif fault == 'oracle':
        probe['independent_rebuild_equal'] = False
    elif fault == 'persisted':
        probe['persisted_content_revalidated'] = False
    elif fault == 'missing':
        del probe['expected']
    elif fault == 'different':
        probe['actual']['rows_digest'] = 'sha256:' + 'b' * 64
    else:
        probe['actual']['rows_digest'] = 'sha256:' + 'z' * 64
        probe['expected'] = deepcopy(probe['actual'])
    assert q.check_visibility(MANIFEST, 'visibility/reference-windows-16g/0', data)


def test_restarted_reference_is_valid_before_and_rejected_after_mutation(tmp_path):
    from app.analytics.message_analysis.read import MessageAnalysisUnavailable
    from tools.analytics_qualification_fixture import Workload

    initial = Workload(tmp_path, MANIFEST, 10)
    try:
        initial.f.follow()
        captured = initial.wait_current()
        baseline = {"source_counts": initial.counts(), "verification": initial.verify()}
        assert captured["checked_current"] and captured["source_revision"] == baseline["source_counts"]["revision"]
    finally:
        initial.close()

    work = Workload(tmp_path, MANIFEST, 10, reopen=True)
    try:
        assert work.wait_current()["source_snapshot_digest"] == captured["source_snapshot_digest"]
        assert work.verify(baseline)["persisted_content_revalidated"]
        with work.f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='Synthetic change after restart'")
        with pytest.raises(MessageAnalysisUnavailable, match="behind"):
            work.pending_rows()
        with pytest.raises(ValueError, match="prepared_reference_source_changed"):
            work.verify(baseline)
        work.f.follow()
        current = work.wait_current()
        assert current["source_revision"] > captured["source_revision"]
        assert current["source_snapshot_digest"] != captured["source_snapshot_digest"]
        assert work.verify()["independent_rebuild_equal"]
        work.account = "other-account"
        with pytest.raises(MessageAnalysisUnavailable, match="absent"):
            work.pending_rows()
    finally:
        work.close()
