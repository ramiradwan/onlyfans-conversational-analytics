"""Backups verify the persisted facts behind surviving graph records."""

import pytest

from app.persistence.backup import backup_projections_database, verify_backup, SQLiteBackupError
from tests.continuous_analytics_fixture import ACCOUNT, graph_fixture as fixture
from tests.test_sqlite_backup import open_encrypted_backup, refresh_external_hash

pytestmark = pytest.mark.ci_tier('integration')


def test_analysis_backup_rejects_valid_property_tamper(fixture, tmp_path):
    fixture.pipeline.project_account(ACCOUNT)
    backup = tmp_path / 'analysis.backup.sqlite3'
    backup_projections_database(fixture.stores.database, backup)
    connection = open_encrypted_backup(backup, 'projections')
    try:
        connection.execute('DROP TRIGGER analysis_messages_immutable')
        cursor = connection.execute('UPDATE analysis_messages SET character_count=character_count+1')
        assert cursor.rowcount > 0
        connection.commit()
    finally:
        connection.close()
    refresh_external_hash(backup)
    with pytest.raises(SQLiteBackupError):
        verify_backup(backup, expected_store='projections')
