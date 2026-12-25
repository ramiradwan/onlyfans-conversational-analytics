from __future__ import annotations

import asyncio
import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from app.persistence.database import CanonicalSQLite, ProjectionsSQLite
from app.persistence.migrations import CANONICAL_MIGRATIONS_DIR, MigrationRunner
from app.persistence.retention import utc_now
from app.services.retention_maintenance import RetentionMaintenance

import pytest

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier('integration')]


ACCOUNT = "creator-account"
NOW = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)


def database(path: Path) -> CanonicalSQLite:
    value = CanonicalSQLite(path)
    MigrationRunner(value).run()
    return value


def seed_message(db: CanonicalSQLite, *, sent_at: datetime) -> None:
    now = NOW.isoformat()
    with db.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO account_heads(creator_account_id,updated_at) VALUES (?,?)",
            (ACCOUNT, now),
        )
        connection.execute(
            """INSERT INTO account_chats(
                   creator_account_id,chat_id,record_kind,platform_user_id,display_name,
                   upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,
                   winning_event_id,is_deleted,updated_at,lifecycle_origin,lifecycle_started_at)
               VALUES (?,?,'full',?,'Participant',?,'chat-hash',1,1,'chat-event',0,?,'ordinary',?)""",
            (ACCOUNT, "chat-1", "participant-1", now, now, now),
        )
        connection.execute(
            """INSERT INTO account_messages(
                   creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,
                   direction,upstream_updated_at,content_hash,winning_stream_epoch,
                   winning_source_seq,winning_event_id,is_deleted,updated_at,
                   lifecycle_origin,lifecycle_started_at)
               VALUES (?,?,?,?,?,?,'inbound',NULL,'message-hash',1,1,'message-event',0,?,'ordinary',?)""",
            (
                ACCOUNT,
                "message-1",
                "chat-1",
                "participant-1",
                "private text",
                sent_at.isoformat(),
                now,
                now,
            ),
        )


def test_runtime_maintenance_expires_idle_working_content(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    seed_message(db, sent_at=NOW - timedelta(days=31))

    result = RetentionMaintenance(db, clock=lambda: NOW).run_once()

    assert result.accounts_checked == 1
    assert result.expired_message_count == 1
    with db.read() as connection:
        assert connection.execute(
            "SELECT 1 FROM account_messages WHERE creator_account_id=? AND message_id=?",
            (ACCOUNT, "message-1"),
        ).fetchone() is None
        barrier = connection.execute(
            """SELECT provenance FROM deletion_barriers
               WHERE creator_account_id=? AND scope_kind='message' AND scope_key=?""",
            (ACCOUNT, "message-1"),
        ).fetchone()
    assert barrier is not None
    assert barrier[0] == "retention_expiry"


def test_runtime_maintenance_prunes_idle_managed_recovery_cohort(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    recovery = tmp_path / "backups"
    recovery.mkdir(exist_ok=True)
    backup = recovery / "old.backup"
    backup.write_text("encrypted", encoding="utf-8")
    backup.with_name(backup.name + ".manifest.json").write_text(
        json.dumps({"created_at": (NOW - timedelta(days=31)).isoformat()}),
        encoding="utf-8",
    )
    backup.with_name(backup.name + ".key.dpapi").write_text(
        "wrapped",
        encoding="utf-8",
    )

    result = RetentionMaintenance(
        db,
        managed_recovery_roots=(recovery,),
        clock=lambda: NOW,
    ).run_once()

    assert result.removed_recovery_file_count == 3
    assert not backup.exists()
    assert not backup.with_name(backup.name + ".manifest.json").exists()
    assert not backup.with_name(backup.name + ".key.dpapi").exists()


def test_a_backup_in_use_does_not_make_the_sweep_incomplete(tmp_path: Path, monkeypatch, caplog) -> None:
    from app.services import retention_maintenance

    db = database(tmp_path / "canonical.sqlite3")
    seed_message(db, sent_at=NOW - timedelta(days=31))

    def in_use(root, *, now):
        raise PermissionError(str(root))

    monkeypatch.setattr(retention_maintenance, "prune_managed_recovery_files", in_use)
    result = RetentionMaintenance(db, managed_recovery_roots=(tmp_path,), clock=lambda: NOW).run_once()
    assert (result.expired_message_count, result.failed_account_count) == (1, 0)
    assert "reason_code=recovery_file_removal_failed error_type=PermissionError" in caplog.text
    assert str(tmp_path) not in caplog.text


@pytest.mark.asyncio
async def test_a_start_that_waits_for_the_sweep_stops_when_it_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    import app.bootstrap as bootstrap
    from app.services import retention_maintenance

    db = database(tmp_path / "canonical.sqlite3")
    monkeypatch.setattr(bootstrap, "transport_manager", SimpleNamespace(canonical_database=db))
    monkeypatch.setattr(RetentionMaintenance, "run_once", lambda maintenance: SimpleNamespace(failed_account_count=1))
    with pytest.raises(RuntimeError, match="retention_maintenance_sweep_incomplete"):
        await retention_maintenance.start_default_retention_maintenance()
    assert await retention_maintenance.shutdown_default_retention_maintenance()


def test_runtime_maintenance_preserves_current_managed_recovery_cohort(tmp_path: Path) -> None:
    db = database(tmp_path / "canonical.sqlite3")
    recovery = tmp_path / "backups"
    recovery.mkdir(exist_ok=True)
    backup = recovery / "recent.backup"
    backup.write_text("encrypted", encoding="utf-8")
    backup.with_name(backup.name + ".manifest.json").write_text(
        json.dumps({"created_at": (NOW - timedelta(days=1)).isoformat()}),
        encoding="utf-8",
    )

    result = RetentionMaintenance(
        db,
        managed_recovery_roots=(recovery,),
        clock=lambda: NOW,
    ).run_once()

    assert result.removed_recovery_file_count == 0
    assert backup.exists()


@pytest.fixture
def inbox_backups(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[CanonicalSQLite, Path, Path]:
    """The backup that updating an inbox store made, and one from an update 31 days ago."""
    from app.core.config import settings
    from app.persistence.history import PROJECTION_KEY_SCOPE, ProjectionRepository

    for name in ("canonical", "projection", "analytics_projection"):
        monkeypatch.setattr(settings, f"{name}_database_path", str(tmp_path / f"{name}.sqlite3"))
    path = Path(settings.projection_database_path)
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    first = min(CANONICAL_MIGRATIONS_DIR.with_name("projection_sql").glob("*.sql"))
    shutil.copyfile(first, catalog / first.name)
    MigrationRunner(ProjectionsSQLite(path, key_scope=PROJECTION_KEY_SCOPE), migrations_dir=catalog).run()
    ProjectionRepository.open_database(path)
    [current] = tmp_path.glob("**/projection.sqlite3.schema-v1-to-*.bak")
    stamp = (utc_now() - timedelta(days=31)).strftime("%Y%m%dT%H%M%S%fZ")
    expired = current.with_name(re.sub(r"\d{8}T\d{12}Z", stamp, current.name))
    shutil.copyfile(current, expired)
    return database(Path(settings.canonical_database_path)), current, expired


@pytest.mark.asyncio
async def test_the_first_sweep_removes_an_expired_inbox_backup(monkeypatch, inbox_backups) -> None:
    from app import bootstrap
    from app.services import retention_maintenance

    db, current, expired = inbox_backups
    swept, sweep = [], RetentionMaintenance.run_once
    loop, done = asyncio.get_running_loop(), asyncio.Event()

    def observe(maintenance):
        swept.append(sweep(maintenance))
        loop.call_soon_threadsafe(done.set)
        return swept[-1]

    monkeypatch.setattr(bootstrap, "transport_manager", SimpleNamespace(canonical_database=db))
    monkeypatch.setattr(bootstrap.bridge_store, "failed", True)
    monkeypatch.setattr(RetentionMaintenance, "run_once", observe)
    await retention_maintenance.start_default_retention_maintenance(startup_cancel=lambda: False)
    try:
        await asyncio.wait_for(done.wait(), TEST_WAIT_SECONDS)
    finally:
        assert await retention_maintenance.shutdown_default_retention_maintenance(timeout=TEST_WAIT_SECONDS)
    assert swept[0].removed_recovery_file_count == 1
    assert current.exists() and not expired.exists()
