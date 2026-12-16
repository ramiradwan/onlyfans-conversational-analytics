"""Frozen execution refuses test settings while retained reads remain usable."""
from __future__ import annotations

import sys

import pytest

from app.core.config import settings
from tests.continuous_analytics_fixture import ACCOUNT, cleanup, make_fixture
from tests.test_knowledge_contributions import create, data, durable_frame  # noqa: F401
from tests.test_nlp_processing_publication import worker as enrolled_worker

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]


def test_frozen_worker_refuses_mutable_test_environment(tmp_path, monkeypatch):
    fixture = make_fixture(tmp_path, conversations=1, messages=1)
    try:
        worker = enrolled_worker(fixture)
        adapter = worker.dependencies.adapter
        profile = adapter.profile
        assert worker.dependencies.ready(profile)
        with monkeypatch.context() as patch:
            patch.setattr(settings, "environment", "test")
            patch.setattr(sys, "frozen", True, raising=False)
            with pytest.raises(ValueError, match="^findings_execution_unavailable$"):
                worker.process_batch(ACCOUNT)
            assert adapter.requests == []
            with worker.findings.database.read() as db:
                assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='done'").fetchone()
    finally:
        cleanup(fixture)


def test_frozen_canonical_commit_refuses_valid_staged_output(data, monkeypatch):
    _, repository, spec, _, _, frames, policy = data
    create(data)
    token = repository.claim_attempt(spec.job_id, expected_fence=0, lease_seconds=60, policy=policy)
    for ordinal, frame in enumerate(frames):
        repository.stage_member(token, ordinal, frame, policy=policy)

    monkeypatch.setattr(settings, "environment", "test")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    with pytest.raises(ValueError, match="^findings_execution_unavailable$"):
        repository.commit(token, policy=policy)
    with pytest.raises(ValueError, match="contribution_unavailable"):
        repository.get_committed(spec.contribution_id, policy=policy)


@pytest.mark.parametrize("environment", ["test", "production"])
def test_frozen_saved_read_and_replay_need_no_execution(data, monkeypatch, environment):
    from tests.test_nlp_recovery import prepare
    from tests.test_report_maintenance import Lifecycle
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from uuid import uuid4

    c, refs = prepare(data)
    fixture, repository, spec, _, profile, frames, policy = data
    c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    maintenance = ReportMaintenance(repository.database, Lifecycle(fixture.stores.projections),
                                    clock=lambda: fixture.clock.now.timestamp())
    monkeypatch.setattr(settings, "environment", environment)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    manifest = repository.get_committed(spec.contribution_id, policy=policy)
    assert maintenance.run(ACCOUNT).findings == 4
    assert maintenance.run(ACCOUNT).outcome == 'idle'
    assert [row['record_utf8'].encode() for row in repository.export_document(
        spec.contribution_id, policy=policy)['members']] == [durable_frame(raw) for raw in frames]
    assert repository.export_document(spec.contribution_id, policy=policy)["manifest"] == manifest.model_dump(mode="json")
