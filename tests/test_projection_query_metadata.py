"""Verify small query metadata remains bound to its immutable projection."""

import pytest

from app.analytics.database import ProjectionsDatabase
from app.analytics.sqlite_projection_store import SQLiteAnalyticsProjectionStore
from app.analytics.opaque_refs import account_ref
from app.persistence import sqlite_api
from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture, cleanup
from tests.retired_graph_fixture import seed_owned_projection

pytestmark = [pytest.mark.ci_tier('integration')]


def test_metadata_is_exact_immutable_and_removed_with_retired_generation(tmp_path):
    f = make_fixture(tmp_path)
    try:
        value = f.pipeline.project_account(ACCOUNT).artifact.projection
        with f.stores.database.read() as db:
            row = db.execute('SELECT * FROM projection_query_metadata').fetchone()
            assert row['projection_digest'] == value.projection_digest
            assert row['projection_generation'] == value.projection_generation
            assert row['source_message_count'] == value.creator_metrics.message_count
            assert row['first_source'] == value.creator_metrics.active_from.isoformat().replace('+00:00','Z')
        for sql in ('UPDATE projection_query_metadata SET source_message_count=0', 'DELETE FROM projection_query_metadata'):
            with pytest.raises(sqlite_api.DatabaseError):
                with f.stores.database.transaction() as db:
                    db.execute(sql)
        generation = row['generation_id']
        f.pipeline.rebuild_account(ACCOUNT)
        with f.stores.database.transaction() as db:
            db.execute("DELETE FROM projection_generations WHERE generation_id=? AND status='retired'", (generation,))
        with f.stores.database.read() as db:
            assert db.execute('SELECT 1 FROM projection_query_metadata WHERE generation_id=?', (generation,)).fetchone() is None
    finally:
        cleanup(f)


def test_populated_metadata_upgrade_preserves_existing_projection(tmp_path):
    f = make_fixture(tmp_path/'canonical')
    path = tmp_path/'legacy.sqlite3'
    try:
        legacy, before = seed_owned_projection(path, version=6, account=ACCOUNT, source=f.source,
            activation=f.repositories.projection_activation, now=NOW)
        with legacy.read() as db:
            document = db.execute('SELECT document_json FROM analytics_projections').fetchone()[0]
        updated = ProjectionsDatabase(path)
        with updated.open_detached(updated.migration_runner.last_backup_path, read_only=True) as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == 6
            assert db.execute('SELECT document_json FROM analytics_projections').fetchone()[0] == document
        with updated.read() as db:
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            assert db.execute('SELECT document_json FROM analytics_projections').fetchone()[0] == document
            row = db.execute('SELECT * FROM projection_query_metadata').fetchone()
            assert row['projection_digest'] == before.projection.projection_digest
            assert row['source_message_count'] == 9
        reopened = SQLiteAnalyticsProjectionStore(updated, activation=f.repositories.projection_activation,
            canonical_identity_reader=f.source.read_identity)
        try:
            assert reopened.get_artifact(ACCOUNT) == before
        finally:
            reopened.close()
    finally:
        cleanup(f)


def test_direct_metadata_insert_cannot_invent_document_fields(tmp_path):
    f = make_fixture(tmp_path)
    try:
        f.pipeline.project_account(ACCOUNT)
        with f.stores.database.read() as db:
            row = db.execute('SELECT * FROM projection_query_metadata').fetchone()
        with pytest.raises(sqlite_api.DatabaseError, match='metadata_mismatch'):
            with f.stores.database.transaction() as db:
                db.execute('INSERT INTO projection_query_metadata VALUES (?,?,?,?,?,?)',
                    (row['generation_id'], row['creator_account_id'], 55, 0, None, row['projection_digest']))
    finally:
        cleanup(f)
