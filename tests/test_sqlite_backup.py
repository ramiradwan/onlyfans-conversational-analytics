from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import pytest

from app.analytics.factory import AnalyticsStores, create_analytics_stores
from app.analytics.identity import canonical_identity
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.persistence import backup as backup_module
from app.persistence import retention_restore
from app.persistence.backup import (
    SQLiteBackupError,
    backup_canonical_database,
    backup_projections_database,
    restore_backup,
    verify_backup,
)
from app.persistence.factory import CanonicalRepositories, create_canonical_repositories
from app.persistence.history import HistoryRepository, StreamKey
from app.persistence.private_files import _windows_acl_is_owner_only
from app.persistence.retention_restore import (
    restore_backup_pair_with_deletion_barriers, restore_canonical_with_deletion_barriers,
)
from app.protocol.payloads import (
    IngestSnapshotBeginPayload,
    IngestSnapshotChunkPayload,
    IngestSnapshotCommitPayload,
    SnapshotRecordCounts,
)

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


FIXTURES = Path(__file__).parent / "fixtures" / "analytics"


def open_encrypted_backup(path: Path, store_name: str):
    return backup_module.open_encrypted_sqlite(
        path,
        backup_module._backup_key(path, store_name),
    )


@dataclass
class Runtime:
    canonical_path: Path
    projections_path: Path
    repositories: CanonicalRepositories
    stores: AnalyticsStores
    creator_account_id: str


def history_source_for(repositories: CanonicalRepositories) -> HistoryAnalyticsSource:
    return HistoryAnalyticsSource(repositories.history)


def identity_reader(repositories: CanonicalRepositories):
    history_source = history_source_for(repositories)

    def read(account_id: str):
        if not history_source.account_exists(account_id):
            return None
        return canonical_identity(history_source.account_read_model(account_id))

    return read


def _fixture_identity(document: dict) -> dict:
    return {
        "connection_id": UUID(document["connection_id"]),
        "fencing_token": document["fencing_token"],
        "creator_account_id": document["creator_account_id"],
        "agent_installation_id": UUID(document["agent_installation_id"]),
        "agent_stream_id": UUID(document["agent_stream_id"]),
        "snapshot_id": UUID(document["snapshot_id"]),
    }


def seed_canonical_snapshot(history: HistoryRepository, fixture_name: str) -> str:
    """Write one fixture snapshot through the signer-v2 chunked canonical path."""
    document = json.loads(
        (FIXTURES / f"{fixture_name}.snapshot.json").read_text(encoding="utf-8")
    )
    identity = _fixture_identity(document)
    key = StreamKey(
        identity["creator_account_id"],
        identity["agent_installation_id"],
        identity["agent_stream_id"],
    )
    chats = document["chats"]
    messages = document["messages"]
    begin = IngestSnapshotBeginPayload(
        **identity,
        frame_kind="begin",
        through_seq=0,
        chunk_count=2,
        record_counts=SnapshotRecordCounts(
            chats=len(chats), messages=len(messages), coverage_evidence=0
        ),
        max_frame_bytes=524288,
    )
    assert history.begin_snapshot(key, begin).status == "accepted"
    chat_chunk = IngestSnapshotChunkPayload(
        **identity,
        frame_kind="chunk",
        chunk_index=0,
        entity_kind="chat",
        records=[
            {
                "tombstone": False,
                "chat": {
                    "record_kind": "full",
                    "chat_id": item["chat_id"],
                    "platform_user_id": item["platform_user_id"],
                    "display_name": item.get("display_name"),
                    "updated_at": item["updated_at"],
                },
            }
            for item in chats
        ],
    )
    assert history.add_snapshot_chunk(key, chat_chunk).status == "accepted"
    message_chunk = IngestSnapshotChunkPayload(
        **identity,
        frame_kind="chunk",
        chunk_index=1,
        entity_kind="message",
        records=[
            {
                "tombstone": False,
                "message": {
                    "message_id": item["message_id"],
                    "chat_id": item["chat_id"],
                    "sender_platform_user_id": item["sender_platform_user_id"],
                    "text": item["text"],
                    "sent_at": item["sent_at"],
                    "direction": item["direction"],
                },
            }
            for item in messages
        ],
    )
    assert history.add_snapshot_chunk(key, message_chunk).status == "accepted"
    commit = IngestSnapshotCommitPayload(**identity, frame_kind="commit", chunk_count=2)
    assert history.commit_snapshot(key, commit).status == "accepted"
    return identity["creator_account_id"]


async def seeded_runtime(tmp_path: Path) -> Runtime:
    canonical_path = tmp_path / "canonical.sqlite3"
    projections_path = tmp_path / "analytics-projections.sqlite3"
    repositories = create_canonical_repositories(
        "sqlite", canonical_path=canonical_path
    )
    creator_account_id = seed_canonical_snapshot(repositories.history, "creator-beta")
    from tests.message_analysis_fixture import settle_rows

    stores = create_analytics_stores(projections_path=projections_path, canonical_database=repositories.database)
    settle_rows(repositories.database, stores.projections.database, lambda: datetime.now(timezone.utc))
    return Runtime(
        canonical_path,
        projections_path,
        repositories,
        stores,
        creator_account_id,
    )


def refresh_external_hash(backup_path: Path) -> None:
    manifest_path = backup_path.with_name(backup_path.name + ".manifest.json")
    document = json.loads(manifest_path.read_text(encoding="utf-8"))
    document["file_sha256"] = hashlib.sha256(backup_path.read_bytes()).hexdigest()
    manifest_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_canonical_only_restore_discards_projection_and_rebuilds(
    tmp_path: Path,
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.repositories.database is not None
    backup_path = tmp_path / "canonical.backup.sqlite3"
    manifest = backup_canonical_database(
        runtime.repositories.database, backup_path
    )
    assert verify_backup(backup_path, expected_store="canonical") == manifest
    with runtime.repositories.database.read_snapshot() as db:
        identity = history_source_for(runtime.repositories)._untracked_identity(db, runtime.creator_account_id)
    assert identity is not None
    assert manifest.high_water["account_identities"] == {
        runtime.creator_account_id: {
            "revision": identity.revision,
            "content_digest": identity.content_digest,
        }
    }

    restored_dir = tmp_path / "restored"
    restored_projection_path = restored_dir / "analytics-projections.sqlite3"
    restored_projection_path.parent.mkdir(parents=True)
    restored_projection_path.write_bytes(b"stale disposable projection")
    restored_canonical_path = restored_dir / "canonical.sqlite3"
    restore_canonical_with_deletion_barriers(
        backup_path,
        restored_canonical_path,
        discard_projections_path=restored_projection_path,
    )
    assert not restored_projection_path.exists()

    restored = create_canonical_repositories(
        "sqlite", canonical_path=restored_canonical_path
    )
    from tests.message_analysis_fixture import settle_rows

    with restored.database.read_snapshot() as db:
        assert history_source_for(restored)._untracked_identity(db, runtime.creator_account_id) == identity
    analysis = create_analytics_stores(projections_path=restored_projection_path,
                                       canonical_database=restored.database)
    settle_rows(restored.database, analysis.projections.database, lambda: datetime.now(timezone.utc))
    with analysis.projections.database.read() as db:
        assert db.execute("SELECT COUNT(*) FROM message_analysis_accounts").fetchone()[0] == 1
    analysis.projections.close()


def _analysis_counts(db):
    return {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'message_analysis*'")}


def test_detached_retirement_rolls_back_trigger_and_data_changes(tmp_path):
    from app.analytics.message_analysis import backup
    from tests.continuous_analytics_fixture import cleanup, make_fixture

    fixture = make_fixture(tmp_path / "source")
    fixture.follow()
    database = fixture.stores.projections.database
    with database.read() as db:
        before = _analysis_counts(db)
        assert before["message_analysis_sums"] and before["message_analysis_label_sums"]
        owner = backup.checked_store_id(db)
    with pytest.raises(RuntimeError, match="interrupted"), database.transaction() as db:
        backup.retire_restored_rows(db)
        assert not any(_analysis_counts(db).values())
        assert backup.checked_store_id(db) == owner
        raise RuntimeError("interrupted")
    with database.read() as db:
        assert _analysis_counts(db) == before
        assert backup.checked_store_id(db) == owner

    with database.transaction() as db:
        db.execute("DROP TRIGGER message_analysis_removed")
        db.execute("CREATE TRIGGER message_analysis_removed AFTER DELETE ON message_analysis BEGIN SELECT 1; END")
        with pytest.raises(ValueError, match="guards_invalid"):
            backup.retire_restored_rows(db)
        assert _analysis_counts(db) == before
    cleanup(fixture)


def _paused_queue(fixture, database, *, unbound=False):
    from app.analytics.nlp_findings_store import FindingsStore
    from app.analytics.nlp_queue_changes import QueueChanges
    from app.analytics.query_execution import QuestionBudget, QuestionLimits
    from app.nlp.profiles import read_profile
    from tests.continuous_analytics_fixture import ACCOUNT

    findings = FindingsStore(database)
    profile = Path(__file__).parents[1] / "shared/nlp/v2/fixtures/joint-profile.json"
    findings.select(ACCOUNT, read_profile(profile.read_bytes()), mode="paused")
    if not unbound:
        queue = QueueChanges(fixture.source, findings, lambda: fixture.clock.now)
        queue.reconcile(ACCOUNT, None, QuestionBudget(QuestionLimits()), 1)
        with database.read() as db:
            assert db.execute("SELECT count(*) FROM nlp_queue_positions").fetchone()[0] == 1


@pytest.mark.parametrize("case", ["queue", "foreign-queue", "foreign-file", "unbound"])
def test_restore_checks_queue_owners_before_the_first_analysis_pass(tmp_path, case):
    from tests.continuous_analytics_fixture import make_fixture, cleanup

    source = make_fixture(tmp_path / "source")
    owner = make_fixture(tmp_path / "other") if case == "foreign-queue" else source
    database = source.stores.projections.database
    _paused_queue(owner, database, unbound=case == "unbound")
    if case == "foreign-file":
        with database.transaction() as db:
            db.execute("UPDATE nlp_queue_positions SET store_id='other'")

    canonical, projections = tmp_path / "canonical.backup", tmp_path / "analytics.backup"
    backup_canonical_database(source.repositories.database, canonical)
    manifest = backup_projections_database(database, projections)
    assert not manifest.high_water["positions"] and not manifest.high_water["reports"]
    target = tmp_path / "restored" / "canonical.sqlite3"
    analysis = target.with_name("analytics.sqlite3")
    _, restored = restore_backup_pair_with_deletion_barriers(
        canonical, target, projections_backup=projections, projections_destination=analysis, now=source.clock.now,
    )
    keep = case == "queue"
    assert target.exists() and analysis.exists() == keep
    assert restored == (manifest if keep else None)
    cleanup(source)
    if owner is not source:
        cleanup(owner)


@pytest.mark.parametrize("different", [False, True])
def test_restore_matches_the_source_mark_before_forking(tmp_path, different):
    from tests.continuous_analytics_fixture import make_fixture, cleanup
    from tests.message_analysis_fixture import settle_rows

    source = make_fixture(tmp_path / "source")
    other = make_fixture(tmp_path / "other") if different else source
    source.follow()
    other.follow()
    canonical, projections = tmp_path / "canonical.backup", tmp_path / "analytics.backup"
    messages = source.repositories.database
    with messages.read() as db:
        prior = db.execute("SELECT epoch FROM canonical_change_epochs").fetchone()[0]
    # Keep the queue owner correct even when only the row positions disagree.
    _paused_queue(source, other.stores.projections.database)
    backup_canonical_database(messages, canonical)
    manifest = backup_projections_database(other.stores.projections.database, projections)
    assert verify_backup(projections, expected_store="projections") == manifest
    target = tmp_path / "restored" / "canonical.sqlite3"
    analysis = target.with_name("analytics.sqlite3")
    _, restored = restore_backup_pair_with_deletion_barriers(
        canonical, target, projections_backup=projections, projections_destination=analysis, now=source.clock.now,
    )
    assert restored == (None if different else manifest)
    assert analysis.exists() == (not different)
    copy = create_canonical_repositories("sqlite", canonical_path=target)
    with copy.database.read() as db:
        assert db.execute("SELECT epoch FROM canonical_change_epochs").fetchone()[0] != prior
    stores = create_analytics_stores(projections_path=analysis, canonical_database=copy.database)
    with stores.projections.database.read() as db:
        assert not any(_analysis_counts(db).values())
        assert bool(db.execute("SELECT 1 FROM nlp_accounts").fetchone()) == (not different)
    settle_rows(copy.database, stores.projections.database, lambda: source.clock.now)
    with stores.projections.database.read() as db:
        assert db.execute("SELECT count(*) FROM message_analysis").fetchone()[0] == 9
        assert db.execute("SELECT messages FROM message_analysis_sums WHERE scope=0").fetchone()[0] == 9
    stores.projections.close()
    cleanup(source)
    if different:
        cleanup(other)


@pytest.mark.parametrize("field", ["mark", "epoch"])
def test_backup_rejects_changed_row_position_after_hash_refresh(tmp_path, field):
    from tests.continuous_analytics_fixture import make_fixture, cleanup

    fixture = make_fixture(tmp_path / "source")
    fixture.follow()
    archive = tmp_path / "projections.backup"
    backup_projections_database(fixture.stores.projections.database, archive)
    db = open_encrypted_backup(archive, "projections")
    try:
        db.execute(f"UPDATE message_analysis_accounts SET {field}=zeroblob(length({field}))")
        db.commit()
    finally:
        db.close()
    refresh_external_hash(archive)
    with pytest.raises(SQLiteBackupError, match="manifest"):
        verify_backup(archive, expected_store="projections")
    cleanup(fixture)


@pytest.mark.asyncio
async def test_backup_verifies_external_hash_migration_checksums_and_limitation(
    tmp_path: Path,
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.repositories.database is not None
    backup_path = tmp_path / "canonical.backup.sqlite3"
    manifest = backup_canonical_database(runtime.repositories.database, backup_path)
    external_path = backup_path.with_name(backup_path.name + ".manifest.json")
    external = json.loads(external_path.read_text(encoding="utf-8"))
    assert external["file_sha256"] == hashlib.sha256(
        backup_path.read_bytes()
    ).hexdigest()
    assert external["integrity_limitation"] == (
        "SHA-256 detects accidental or uncoordinated changes; it is not authenticity."
    )
    assert verify_backup(backup_path) == manifest

    connection = open_encrypted_backup(backup_path, "canonical")
    try:
        connection.execute(
            "UPDATE schema_migrations SET checksum=? WHERE version=1",
            ("0" * 64,),
        )
        connection.commit()
    finally:
        connection.close()
    refresh_external_hash(backup_path)
    with pytest.raises(SQLiteBackupError, match="migration checksum"):
        verify_backup(backup_path, expected_store="canonical")


@pytest.mark.asyncio
async def test_restore_rejects_aliases_and_open_application_handles(
    tmp_path: Path,
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.stores.projections.database is not None
    backup_path = tmp_path / "projections.backup.sqlite3"
    backup_projections_database(runtime.stores.projections.database, backup_path)
    with pytest.raises(SQLiteBackupError, match="alias"):
        restore_backup(
            backup_path,
            backup_path,
            expected_store="projections",
            overwrite=True,
        )

    connection = runtime.stores.projections.database.connect()
    try:
        with pytest.raises(SQLiteBackupError, match="in use"):
            restore_backup(
                backup_path,
                runtime.projections_path,
                expected_store="projections",
                overwrite=True,
            )
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_backup_rejects_hardlink_to_live_database_before_mutation(
    tmp_path: Path,
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.repositories.database is not None
    alias = tmp_path / "live-database-hardlink.sqlite3"
    os.link(runtime.canonical_path, alias)
    original = runtime.canonical_path.read_bytes()

    with pytest.raises(SQLiteBackupError, match="alias"):
        backup_canonical_database(
            runtime.repositories.database,
            alias,
            overwrite=True,
        )

    assert runtime.canonical_path.read_bytes() == original
    assert alias.read_bytes() == original


@pytest.mark.asyncio
async def test_restore_rejects_discard_manifest_alias_before_mutation(
    tmp_path: Path,
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.repositories.database is not None
    backup_path = tmp_path / "canonical.backup.sqlite3"
    backup_canonical_database(runtime.repositories.database, backup_path)
    manifest_path = backup_path.with_name(backup_path.name + ".manifest.json")
    destination = tmp_path / "destination.sqlite3"
    destination.write_bytes(b"destination-sentinel")
    manifest_before = manifest_path.read_bytes()

    with pytest.raises(SQLiteBackupError, match="alias"):
        restore_canonical_with_deletion_barriers(
            backup_path,
            destination,
            overwrite=True,
            discard_projections_path=manifest_path,
        )

    assert destination.read_bytes() == b"destination-sentinel"
    assert manifest_path.read_bytes() == manifest_before


@pytest.mark.asyncio
async def test_paired_restore_rejects_cross_destination_hardlinks_atomically(
    tmp_path: Path,
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.repositories.database is not None
    assert runtime.stores.projections.database is not None
    canonical_backup = tmp_path / "canonical.backup.sqlite3"
    projection_backup = tmp_path / "projections.backup.sqlite3"
    backup_canonical_database(runtime.repositories.database, canonical_backup)
    backup_projections_database(runtime.stores.projections.database, projection_backup)

    target_dir = tmp_path / "targets"
    target_dir.mkdir()
    canonical_target = target_dir / "canonical.sqlite3"
    projection_target = target_dir / "analytics-projections.sqlite3"
    canonical_target.write_bytes(b"paired-target-sentinel")
    os.link(canonical_target, projection_target)

    with pytest.raises(SQLiteBackupError, match="alias"):
        restore_backup_pair_with_deletion_barriers(
            canonical_backup,
            canonical_target,
            projections_backup=projection_backup,
            projections_destination=projection_target,
            overwrite=True,
        )

    assert canonical_target.read_bytes() == b"paired-target-sentinel"
    assert projection_target.read_bytes() == b"paired-target-sentinel"


@pytest.mark.asyncio
async def test_paired_restore_honors_overwrite_false_for_each_destination(
    tmp_path: Path,
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.repositories.database is not None
    assert runtime.stores.projections.database is not None
    canonical_backup = tmp_path / "canonical.backup.sqlite3"
    projection_backup = tmp_path / "projections.backup.sqlite3"
    backup_canonical_database(runtime.repositories.database, canonical_backup)
    backup_projections_database(runtime.stores.projections.database, projection_backup)

    first = tmp_path / "first"
    first.mkdir()
    first_canonical = first / "canonical.sqlite3"
    first_projection = first / "analytics-projections.sqlite3"
    first_canonical.write_bytes(b"canonical-sentinel")
    with pytest.raises(FileExistsError):
        restore_backup_pair_with_deletion_barriers(
            canonical_backup,
            first_canonical,
            projections_backup=projection_backup,
            projections_destination=first_projection,
            overwrite=False,
        )
    assert first_canonical.read_bytes() == b"canonical-sentinel"
    assert not first_projection.exists()

    second = tmp_path / "second"
    second.mkdir()
    second_canonical = second / "canonical.sqlite3"
    second_projection = second / "analytics-projections.sqlite3"
    second_projection.write_bytes(b"projection-sentinel")
    with pytest.raises(FileExistsError):
        restore_backup_pair_with_deletion_barriers(
            canonical_backup,
            second_canonical,
            projections_backup=projection_backup,
            projections_destination=second_projection,
            overwrite=False,
        )
    assert not second_canonical.exists()
    assert second_projection.read_bytes() == b"projection-sentinel"


@pytest.mark.asyncio
async def test_projection_publication_failure_leaves_restored_authority_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.repositories.database is not None
    assert runtime.stores.projections.database is not None
    canonical_backup = tmp_path / "canonical.backup.sqlite3"
    projection_backup = tmp_path / "projections.backup.sqlite3"
    backup_canonical_database(runtime.repositories.database, canonical_backup)
    backup_projections_database(runtime.stores.projections.database, projection_backup)
    canonical_target = tmp_path / "restored" / "canonical.sqlite3"
    projection_target = tmp_path / "restored" / "analytics-projections.sqlite3"
    original_publish = retention_restore._publish_staged_file
    publications = 0

    def fail_second_publication(temporary: Path, destination: Path) -> None:
        nonlocal publications
        publications += 1
        if publications == 2:
            raise SQLiteBackupError("synthetic_projection_publication_failure")
        original_publish(temporary, destination)

    monkeypatch.setattr(
        retention_restore,
        "_publish_staged_file",
        fail_second_publication,
    )
    with pytest.raises(
        SQLiteBackupError, match="synthetic_projection_publication_failure"
    ):
        restore_backup_pair_with_deletion_barriers(
            canonical_backup,
            canonical_target,
            projections_backup=projection_backup,
            projections_destination=projection_target,
        )

    assert canonical_target.exists()
    assert not projection_target.exists()
    restored = create_canonical_repositories(
        "sqlite", canonical_path=canonical_target
    )
    assert identity_reader(restored)(runtime.creator_account_id) == (
        identity_reader(runtime.repositories)(runtime.creator_account_id)
    )


@pytest.mark.asyncio
async def test_backup_source_symlink_or_reparse_alias_is_rejected_when_supported(
    tmp_path: Path,
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.repositories.database is not None
    backup_path = tmp_path / "canonical.backup.sqlite3"
    backup_canonical_database(runtime.repositories.database, backup_path)
    alias = tmp_path / "canonical-link.sqlite3"
    try:
        alias.symlink_to(backup_path)
    except OSError:
        pytest.skip("file symlink creation is unavailable")

    with pytest.raises(SQLiteBackupError, match="unsafe"):
        verify_backup(alias, expected_store="canonical")


@pytest.mark.skipif(os.name != "nt", reason="Windows open-handle semantics")
@pytest.mark.asyncio
async def test_windows_raw_open_handle_refuses_restore(tmp_path: Path) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.stores.projections.database is not None
    backup_path = tmp_path / "projections.backup.sqlite3"
    backup_projections_database(runtime.stores.projections.database, backup_path)
    raw = runtime.stores.projections.database.connect()
    try:
        raw.execute("PRAGMA journal_mode=WAL")
        raw.execute("BEGIN")
        raw.execute("SELECT COUNT(*) FROM message_analysis").fetchone()
        with pytest.raises(SQLiteBackupError):
            restore_backup(
                backup_path,
                runtime.projections_path,
                expected_store="projections",
                overwrite=True,
            )
    finally:
        raw.rollback()
        raw.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows DACL semantics")
@pytest.mark.asyncio
async def test_windows_canonical_projection_and_backup_files_are_private(
    tmp_path: Path,
) -> None:
    runtime = await seeded_runtime(tmp_path / "source")
    assert runtime.repositories.database is not None
    assert runtime.stores.projections.database is not None
    canonical_backup = tmp_path / "canonical.backup.sqlite3"
    projection_backup = tmp_path / "projections.backup.sqlite3"
    backup_canonical_database(runtime.repositories.database, canonical_backup)
    backup_projections_database(runtime.stores.projections.database, projection_backup)
    candidates = [
        runtime.canonical_path,
        runtime.projections_path,
        canonical_backup,
        projection_backup,
        canonical_backup.with_name(canonical_backup.name + ".manifest.json"),
        projection_backup.with_name(projection_backup.name + ".manifest.json"),
    ]
    assert all(_windows_acl_is_owner_only(path) for path in candidates)
