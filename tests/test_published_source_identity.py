"""Keep bounded question verification available after a long publication."""

from unittest.mock import Mock

import pytest

from app.analytics.errors import ProjectionUnavailable
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from tests.continuous_analytics_fixture import ACCOUNT, make_fixture, cleanup

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.mark.parametrize('expire_at_completion', [True, False])
def test_publication_near_identity_expiry_reuses_one_scan(tmp_path, monkeypatch, expire_at_completion):
    from app.analytics import source_snapshot

    f = make_fixture(tmp_path)
    now = [0.0]
    monkeypatch.setattr(f.source._identity_cache, '_clock', lambda: now[0])
    scan = Mock(wraps=source_snapshot.scan_identity)
    monkeypatch.setattr(source_snapshot, 'scan_identity', scan)

    def expire(phase, _):
        if expire_at_completion and phase == 'canonical_completed':
            now[0] = 61.0

    try:
        candidate = f.pipeline.build_candidate(ACCOUNT)
        assert scan.call_count == 1
        now[0] = 59.0
        f.stores.projections.crash_hook = expire
        assert f.pipeline.publish_candidate(candidate).changed
        assert scan.call_count == 1
        now[0] = 61.0
        with f.source.open_question_scope(ACCOUNT, QuestionBudget(QuestionLimits(max_records=2))) as scope:
            assert scope.identity.content_digest == candidate.canonical_content_digest
        assert scan.call_count == 1
    finally:
        cleanup(f)


def test_ordinary_proof_checks_keep_the_original_cache_deadline(tmp_path, monkeypatch):
    f = make_fixture(tmp_path)
    now = [0.0]
    monkeypatch.setattr(f.source._identity_cache, '_clock', lambda: now[0])
    try:
        snapshot = f.source.analytics_snapshot(ACCOUNT)
        proof = snapshot.identity_proof
        now[0] = 59.0
        assert f.source.verify_identity_proof(ACCOUNT, snapshot.identity, proof)
        now[0] = 61.0
        assert f.source._identity_cache.get(ACCOUNT, proof.token) is None
    finally:
        cleanup(f)


def test_completed_publication_refreshes_an_expired_identity(tmp_path, monkeypatch):
    f = make_fixture(tmp_path)
    now = [0.0]
    f.source._identity_cache._clock = lambda: now[0]
    publish = f.stores.projections.publish_generation
    def slow_publication(*args, **kwargs):
        result = publish(*args, **kwargs)
        now[0] += 61
        return result
    monkeypatch.setattr(f.stores.projections, 'publish_generation', slow_publication)
    try:
        result = f.pipeline.project_account(ACCOUNT)
        with f.source.open_question_scope(ACCOUNT, QuestionBudget(QuestionLimits(max_records=2))) as scope:
            assert scope.identity.content_digest == result.artifact.projection.canonical_content_digest
        assert now[0] == 61
    finally:
        cleanup(f)


@pytest.mark.parametrize('handoff', ['proof', 'refresh'])
def test_failed_optional_refresh_does_not_undo_publication(tmp_path, monkeypatch, handoff):
    f = make_fixture(tmp_path)
    refresh = Mock(side_effect=RuntimeError('synthetic refresh failure'))
    publish = f.stores.projections.publish_generation

    def after_publication(*args, **kwargs):
        result = publish(*args, **kwargs)
        if handoff == 'proof':
            monkeypatch.setattr(f.source, 'verify_identity_proof', refresh)
        else:
            monkeypatch.setattr(f.source, 'verify_identity_proof', lambda *args, **kwargs: None)
            monkeypatch.setattr(f.source, 'refresh_identity_cache', refresh)
        return result

    monkeypatch.setattr(f.stores.projections, 'publish_generation', after_publication)
    try:
        result = f.pipeline.project_account(ACCOUNT)
        refresh.assert_called_once()
        assert result.changed
        assert f.stores.projections.get(ACCOUNT) == result.artifact.projection
    finally:
        cleanup(f)


def test_post_publication_edit_cannot_keep_the_old_identity(tmp_path, monkeypatch):
    f = make_fixture(tmp_path)
    publish = f.stores.projections.publish_generation

    def mutate_after_publication(*args, **kwargs):
        result = publish(*args, **kwargs)
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='Changed after publication'")
        return result

    monkeypatch.setattr(f.stores.projections, 'publish_generation', mutate_after_publication)
    try:
        result = f.pipeline.project_account(ACCOUNT)
        assert f.source.read_identity(ACCOUNT).content_digest != result.artifact.projection.canonical_content_digest
        assert f.stores.projections.get(ACCOUNT) is None
    finally:
        cleanup(f)
