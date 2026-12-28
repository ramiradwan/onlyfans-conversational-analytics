"""Visibility measurements keep the normal follower and question maintenance running."""
import asyncio
from pathlib import Path
from threading import Event

import pytest

from app.analytics.scheduling import InProcessProjectionScheduler
from tools import analytics_qualification as q
from tools import analytics_qualification_worker as worker
from tools.analytics_qualification_fixture import Journal, Workload

pytestmark = [pytest.mark.ci_tier("integration")]


@pytest.mark.asyncio
async def test_initial_visibility_process_keeps_periodic_maintenance_enabled(tmp_path, monkeypatch):
    manifest = q.read_json(Path(__file__).parents[1] / "docs/analytics/acceptance-manifest.json")
    manifest = q.source_manifest(manifest, {"created": q.stamp()})
    manifest["visibility"]["process_cases"] = [["ordinary/small", "restarted/small"]]
    work = Workload(tmp_path / "data", manifest, 200, known_kinds=True)
    idle = Event()
    rows = work.f.rows
    pause = rows._pause
    start = InProcessProjectionScheduler.start
    starts = []

    def observe_pause(seconds):
        if seconds == 30:
            idle.set()
        pause(seconds)

    async def observe_start(scheduler):
        await start(scheduler)
        assert scheduler.rows is rows
        assert await asyncio.to_thread(idle.wait, 5)
        starts.append(scheduler.reconciliation_interval)

    monkeypatch.setattr(rows, "_pause", observe_pause)
    monkeypatch.setattr(InProcessProjectionScheduler, "start", observe_start)
    config = {"repeat": 0, "job": "visibility/constrained-windows-8g/0"}
    result = await worker.visibility(work, Journal(tmp_path / "events", "test"), config, "test")
    assert result["complete"], result
    assert starts == [30]
    probe, = result["probes"]
    assert probe["valid_current_result"] and probe["stale_reference_rejected"]
    assert probe["source_after"]["revision"] == probe["source_before"]["revision"] + 1
    assert result["backlog"] == result["detached_workers"] == 0
    assert result["scheduler_closed"] and not rows._thread.is_alive()
