"""Bulk visibility observation must not inherit a short interactive poll cutoff."""
import time
from types import SimpleNamespace

import pytest

from tools import analytics_qualification_workloads as workloads

pytestmark = [pytest.mark.ci_tier('fast')]


@pytest.mark.asyncio
async def test_bulk_observer_survives_the_old_sample_cutoff(monkeypatch):
    state = {"revision": 1, "attempts": 0}
    work = SimpleNamespace(account="synthetic", reference={"source_revision": 1, "source_snapshot_digest": "old"},
        counts=lambda: {"messages": 1000, "revision": state["revision"]}, verify=lambda: {},
        wait_current=lambda: {"source_revision": 2, "source_snapshot_digest": "current", "at": time.monotonic()},
        manifest={"limits": {"whole_worker_seconds": 5},
                  "measurement": {"visibility_poll_seconds": 0.001, "maximum_visibility_observations": 2}})
    def mutate():
        state["revision"] = 2
        return time.monotonic()
    def observe(*args):
        state["attempts"] += 1
        ready = state["attempts"] > 5
        return {"current": ready, "at": time.monotonic(), "source_snapshot_digest": "current",
                "error": None if ready else "analytics_question_limit_exceeded"}
    events = []
    journal = SimpleNamespace(save=lambda label, value: events.append((label, value)))
    monkeypatch.setattr(workloads, "observed_question", observe)
    result = await workloads.scheduled(work, journal, None, "100_edits", mutate)
    assert result["valid_current_result"]
    assert result["clocks"]["first_valid_visible_result"] >= result["clocks"]["rows_current"]
    assert any(label == "rows-current" for label, _ in events)

    observations = [value for label, value in events if label == "visibility-observation"]
    assert observations[0]["error"] == "analytics_question_limit_exceeded"
    assert observations[-1]["current"] is True
    assert len(observations) == 2
