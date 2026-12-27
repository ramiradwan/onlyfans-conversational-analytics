"""Repeat currentness uses checked immutable contents, not unverified stored digests."""
import os
from shutil import copyfile

import pytest

from app.persistence.private_files import apply_private_file_security
from tests.continuous_analytics_fixture import ACCOUNT, make_fixture, cleanup

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.fixture
def proven(tmp_path):
    f = make_fixture(tmp_path)
    f.pipeline.project_account(ACCOUNT)
    yield f
    cleanup(f)


def current(f):
    return f.pipeline.projection_is_current(ACCOUNT, 1)


@pytest.mark.parametrize('fault', ['node', 'document'])
def test_guard_changes_and_actual_corruption_cannot_use_content_proofs(proven, fault):
    from app.analytics.sqlite_projection_store import ProjectionValidationError
    f = proven
    assert current(f)
    with f.stores.database.transaction() as db:
        if fault == 'node':
            db.execute('DROP TRIGGER analysis_messages_immutable')
            db.execute("UPDATE analysis_messages SET character_count=character_count+1")
        else:
            db.execute('DROP TRIGGER projection_document_update_blocked')
            db.execute("UPDATE analytics_projections SET document_json=json_set(document_json,'$.creator_metrics.message_count',999)")
    with pytest.raises(ProjectionValidationError):
        current(f)


@pytest.mark.parametrize('fault', ['source', 'witness', 'file', 'expiry', 'pipeline', 'account'])
def test_verified_content_does_not_replace_live_authority_checks(proven, monkeypatch, fault):
    from datetime import timedelta
    f = proven
    assert current(f)
    if fault == 'source':
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='A changed canonical message'")
    elif fault == 'witness':
        monkeypatch.setattr(f.stores.projections.activation, 'get', lambda _: None)
    elif fault == 'file':
        # An identical copy takes the place of the file that the check read.
        database, copy = f.stores.database, f.stores.database.path.with_suffix('.copy')
        with database.read() as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        database.release_wal_anchor()
        assert database.open_connection_count(database.path) == 0
        apply_private_file_security(copyfile(database.path, copy))
        os.replace(copy, database.path)
    elif fault == 'expiry':
        f.clock.now += timedelta(days=91)
    elif fault == 'pipeline':
        f.pipeline.pipeline_config_digest = 'sha256:' + '0' * 64
    else:
        assert not f.pipeline.projection_is_current('other-account', 1)
        return
    assert not current(f)
