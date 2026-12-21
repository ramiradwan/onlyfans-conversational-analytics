from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.analytics.factory import create_analytics_stores
from app.analytics.identity import canonical_identity
from app.analytics.opaque_refs import message_ref
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.database import ProjectionsDatabase
from app.analytics.pipeline import AnalyticsPipeline
from app.persistence.backup import backup_canonical_database, backup_projections_database, verify_backup
from app.persistence.factory import create_canonical_repositories
from app.persistence.retention import CreatorVaultRetention
from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
from tests.retired_graph_fixture import seed_retired_graph

pytestmark = [pytest.mark.ci_tier('integration')]

ACCOUNT = "restore-account"
TARGET_PARTICIPANT = "participant-deleted"
SURVIVOR_PARTICIPANT = "participant-survivor"
TARGET_CHAT = "chat-deleted"
SURVIVOR_CHAT = "chat-survivor"
TARGET_MESSAGE = "message-deleted"
SURVIVOR_MESSAGE = "message-survivor"
NOW = datetime(2026, 8, 31, 0, 0, tzinfo=timezone.utc)


def _seed_account(path: Path, *, sent_at: datetime = NOW - timedelta(days=2), account: str = ACCOUNT):
    repositories = create_canonical_repositories("sqlite", canonical_path=path)
    assert repositories.database is not None
    now = NOW.isoformat()
    with repositories.database.transaction() as connection:
        connection.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,?,?)", (account, 1, now))
        for chat_id, participant_id in ((TARGET_CHAT, TARGET_PARTICIPANT), (SURVIVOR_CHAT, SURVIVOR_PARTICIPANT)):
            connection.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,display_name,upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,winning_event_id,is_deleted,updated_at) VALUES (?,?,'full',?,'Participant',?,'chat-hash',1,1,?,0,?)""", (account, chat_id, participant_id, now, f"chat-event:{chat_id}", now))
        for index, (message_id, chat_id, participant_id) in enumerate(((TARGET_MESSAGE, TARGET_CHAT, TARGET_PARTICIPANT), (SURVIVOR_MESSAGE, SURVIVOR_CHAT, SURVIVOR_PARTICIPANT)), start=1):
            connection.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,direction,upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,winning_event_id,is_deleted,updated_at) VALUES (?,?,?,?,?,?, 'inbound',NULL,?,1,?,?,0,?)""", (account, message_id, chat_id, participant_id, f"text:{message_id}", sent_at.isoformat(), f"message-hash:{message_id}", index, f"message-event:{message_id}", now))
    return repositories


def _history_source(repositories) -> HistoryAnalyticsSource:
    return HistoryAnalyticsSource(repositories.history)


def _identity_reader(repositories):
    history_source = _history_source(repositories)

    def read(account_id: str):
        if not history_source.account_exists(account_id):
            return None
        return canonical_identity(history_source.account_read_model(account_id))
    return read


def _analytics(repositories, path: Path, *, clock=lambda: NOW):
    # The store measures the retention window against its own clock, so it takes
    # the same frozen time as the pipeline. Left on wall time, a source time this
    # file states as an offset from NOW expires once NOW is far enough past.
    stores = create_analytics_stores("sqlite", projections_path=path, activation=repositories.projection_activation, canonical_identity_reader=_identity_reader(repositories), retention_clock=clock)
    pipeline = AnalyticsPipeline(_history_source(repositories), projections=stores.projections, graph=stores.graph,
                                 clock=clock)
    return stores, pipeline


def _close(stores) -> None:
    close = getattr(stores.projections, "close_retention_scheduler", None)
    if close is not None:
        close()


@pytest.mark.parametrize("delete_scope", ["message", "participant"])
def test_old_projection_cohort_cannot_resurrect_deleted_workspace_data(tmp_path: Path, delete_scope: str) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projections_path = tmp_path / "analytics.sqlite3"
    repositories = _seed_account(canonical_path)
    stores, pipeline = _analytics(repositories, projections_path)
    target_ref = message_ref(ACCOUNT, TARGET_CHAT, TARGET_MESSAGE)
    survivor_ref = message_ref(ACCOUNT, SURVIVOR_CHAT, SURVIVOR_MESSAGE)
    try:
        initial = pipeline.project_account(ACCOUNT).artifact.projection
        assert {item.message_ref for item in initial.message_enrichments} == {target_ref, survivor_ref}
        assert repositories.database is not None and stores.database is not None
        canonical_backup = tmp_path / "before-delete.canonical.backup"
        projections_backup = tmp_path / "before-delete.analytics.backup"
        backup_canonical_database(repositories.database, canonical_backup)
        backup_projections_database(stores.database, projections_backup)
        retention = CreatorVaultRetention(repositories.database, clock=lambda: NOW)
        if delete_scope == "message": retention.delete_message(ACCOUNT, TARGET_MESSAGE)
        else: retention.delete_participant(ACCOUNT, TARGET_PARTICIPANT)
    finally:
        _close(stores)
    _, restored_projection = restore_backup_pair_with_deletion_barriers(canonical_backup, canonical_path, projections_backup=projections_backup, projections_destination=projections_path, overwrite=True, now=NOW)
    assert restored_projection is None and not projections_path.exists()
    restored_repositories = create_canonical_repositories("sqlite", canonical_path=canonical_path)
    with restored_repositories.database.read() as connection:
        assert connection.execute("SELECT 1 FROM account_messages WHERE creator_account_id=? AND message_id=?", (ACCOUNT, TARGET_MESSAGE)).fetchone() is None
        barrier = connection.execute("SELECT scope_kind,scope_key FROM deletion_barriers WHERE creator_account_id=? ORDER BY deletion_revision DESC LIMIT 1", (ACCOUNT,)).fetchone()
        assert barrier is not None and barrier["scope_kind"] == delete_scope
        work = connection.execute("SELECT work_kind FROM projection_work WHERE creator_account_id=? ORDER BY created_at", (ACCOUNT,)).fetchall()
        assert [row["work_kind"] for row in work] == ["reseed"]
    restored_stores, restored_pipeline = _analytics(restored_repositories, projections_path)
    try:
        assert restored_stores.projections.get(ACCOUNT) is None
        restored_pipeline.project_account(ACCOUNT)
        active = restored_stores.projections.get(ACCOUNT)
        assert active is not None
        active_refs = {item.message_ref for item in active.message_enrichments}
        assert target_ref not in active_refs and active_refs == {survivor_ref}
        assert active.creator_metrics.message_count == 1
    finally:
        _close(restored_stores)


def test_projection_restore_rejects_source_time_expired_generation(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    repositories = _seed_account(source_dir / "canonical.sqlite3", sent_at=NOW - timedelta(days=89) + timedelta(microseconds=1))
    stores, pipeline = _analytics(repositories, source_dir / "analytics.sqlite3")
    try:
        pipeline.project_account(ACCOUNT)
        assert repositories.database is not None and stores.database is not None
        canonical_backup = tmp_path / "canonical.backup"
        projections_backup = tmp_path / "analytics.backup"
        backup_canonical_database(repositories.database, canonical_backup)
        backup_projections_database(stores.database, projections_backup)
    finally:
        _close(stores)
    restored_canonical = tmp_path / "restored" / "canonical.sqlite3"
    restored_projections = tmp_path / "restored" / "analytics.sqlite3"
    _, projection_manifest = restore_backup_pair_with_deletion_barriers(canonical_backup, restored_canonical, projections_backup=projections_backup, projections_destination=restored_projections, now=NOW + timedelta(days=2))
    assert projection_manifest is None and restored_canonical.exists() and not restored_projections.exists()


@pytest.mark.parametrize("changed", [False, True])
def test_projection_restore_keeps_matching_unexpired_generation(tmp_path: Path, changed) -> None:
    source_dir = tmp_path / "source"
    repositories = _seed_account(source_dir / "canonical.sqlite3")
    stores, pipeline = _analytics(repositories, source_dir / "analytics.sqlite3")
    try:
        expected = pipeline.project_account(ACCOUNT).artifact.projection
        assert repositories.database is not None and stores.database is not None
        canonical_backup = tmp_path / "canonical.backup"
        projections_backup = tmp_path / "analytics.backup"
        if changed:
            with repositories.database.transaction() as db:
                triggers = db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' "
                                      "AND tbl_name='account_messages' ORDER BY rowid").fetchall()
                for name, _ in triggers:
                    db.execute(f'DROP TRIGGER "{name}"')
                db.execute("UPDATE account_messages SET text=text||'x'")
                for _, trigger in triggers:
                    db.execute(trigger)
        backup_canonical_database(repositories.database, canonical_backup)
        expected_projection_manifest = backup_projections_database(stores.database, projections_backup)
    finally:
        _close(stores)
    restored_canonical = tmp_path / "restored" / "canonical.sqlite3"
    restored_projections = tmp_path / "restored" / "analytics.sqlite3"
    _, projection_manifest = restore_backup_pair_with_deletion_barriers(canonical_backup, restored_canonical, projections_backup=projections_backup, projections_destination=restored_projections, now=NOW)
    if changed:
        assert projection_manifest is None and not restored_projections.exists()
        return
    assert projection_manifest == expected_projection_manifest
    restored_repositories = create_canonical_repositories("sqlite", canonical_path=restored_canonical)
    restored_stores, _ = _analytics(restored_repositories, restored_projections)
    try:
        assert restored_stores.projections.get(ACCOUNT) == expected
        assert restored_stores.projections.published_read(ACCOUNT, lambda value: value) == expected
    finally:
        _close(restored_stores)


def test_paired_restore_rejects_existing_message_from_another_account(tmp_path):
    from app.analytics.projection_encoding import projection_digest
    from app.analytics.retention_store import RetentionBoundSQLiteAnalyticsProjectionStore

    other = 'other-restore-account'
    canonical = tmp_path / 'source' / 'canonical.sqlite3'
    _seed_account(canonical)
    repositories = _seed_account(canonical, account=other)
    source = _history_source(repositories)
    pipeline = AnalyticsPipeline(source, clock=lambda: NOW)
    obsolete = pipeline.project_account(other).artifact
    artifact = pipeline.project_account(ACCOUNT).artifact
    foreign_ref = message_ref(other, TARGET_CHAT, TARGET_MESSAGE)
    assert foreign_ref in {item.message_ref for item in obsolete.projection.message_enrichments}
    first, *rest = artifact.projection.message_enrichments
    projection = artifact.projection.model_copy(update={
        'message_enrichments': [first.model_copy(update={'message_ref': foreign_ref}), *rest],
    })
    projection = projection.model_copy(update={'projection_digest': projection_digest(projection)})
    legacy = seed_retired_graph(canonical.with_name('analytics.sqlite3'), version=41, account=other,
        identity=source.read_identity(other), activation=repositories.projection_activation, now=NOW, artifact=obsolete)
    store = RetentionBoundSQLiteAnalyticsProjectionStore(legacy, clock=lambda: NOW,
        activation=repositories.projection_activation, canonical_identity_reader=source.read_identity, reconcile=False)
    canonical_backup, projection_backup = tmp_path / 'canonical.backup', tmp_path / 'analytics.backup'
    try:
        # Seed an internally consistent generation to exercise the restore check.
        foreign = artifact.model_copy(update={'projection': projection})
        foreign._build_evidence = artifact._build_evidence[0], projection.projection_digest
        store.replace_artifact(foreign, creator_account_id=ACCOUNT, canonical_identity=source.read_identity(ACCOUNT))
        backup_canonical_database(repositories.database, canonical_backup)
        manifest = backup_projections_database(legacy, projection_backup)
        assert verify_backup(projection_backup, expected_store='projections') == manifest
    finally:
        store.close()

    canonical_path = tmp_path / 'restored' / 'canonical.sqlite3'
    analytics_path = canonical_path.with_name('analytics.sqlite3')
    _, restored = restore_backup_pair_with_deletion_barriers(
        canonical_backup, canonical_path, projections_backup=projection_backup,
        projections_destination=analytics_path, now=NOW,
    )
    assert restored is None
    assert canonical_path.exists() and not analytics_path.exists()


def test_standalone_restore_retires_exempt_generations_and_verifies_staged_store(tmp_path, monkeypatch):
    from app.persistence import backup

    canonical = tmp_path / 'source' / 'canonical.sqlite3'
    repositories = _seed_account(canonical)
    source = _history_source(repositories)
    artifact = AnalyticsPipeline(source, clock=lambda: NOW).project_account(ACCOUNT).artifact
    legacy = seed_retired_graph(canonical.with_name('analytics.sqlite3'), version=41, account=ACCOUNT,
        identity=source.read_identity(ACCOUNT), activation=repositories.projection_activation, now=NOW, artifact=artifact)
    source_backup = tmp_path / 'analytics.backup'
    try:
        manifest = backup_projections_database(legacy, source_backup)
        assert verify_backup(source_backup, expected_store='projections') == manifest
    finally:
        legacy.release_wal_anchor()

    verify = backup._verify_database
    checks = []

    def observe(db, kind):
        if kind == 'projections':
            checks.append(tuple(db.execute('PRAGMA user_version').fetchone())[0])
        verify(db, kind)

    monkeypatch.setattr(backup, '_verify_database', observe)
    target = tmp_path / 'restored' / 'analytics.sqlite3'
    assert backup.restore_backup(source_backup, target, expected_store='projections') == manifest
    db = backup._destination_database('projections', target).open_detached(target, read_only=True)
    try:
        assert db.execute('SELECT generation_id FROM projection_generations').fetchone() is None
        assert db.execute('PRAGMA user_version').fetchone()[0] == 48
        assert checks == [41, 41, 48]
    finally:
        db.close()


def test_retirement_compacts_the_encrypted_file_once(tmp_path: Path, monkeypatch) -> None:
    from app.analytics.opaque_refs import account_ref
    from app.persistence.database import _TrackedConnection

    repositories = _seed_account(tmp_path / "canonical.sqlite3")
    source = _history_source(repositories)
    path = tmp_path / "analytics.sqlite3"
    artifact = AnalyticsPipeline(source, clock=lambda: NOW).project_account(ACCOUNT).artifact
    legacy = seed_retired_graph(path, version=41, account=ACCOUNT, identity=source.read_identity(ACCOUNT),
        activation=repositories.projection_activation, now=NOW, artifact=artifact, blocks=8, block_bytes=131072)
    with legacy.transaction() as connection:
        connection.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,'{}',1,'paused')",
                           (account_ref(ACCOUNT),))
    legacy.release_wal_anchor()
    identity, original_size = path.stat().st_ino, path.stat().st_size
    vacuums = []
    execute = _TrackedConnection.execute

    def observe(connection, sql, parameters=(), /):
        if sql.strip().upper() == "VACUUM":
            vacuums.append(connection._tracked_path)
        return execute(connection, sql, parameters)

    monkeypatch.setattr(_TrackedConnection, "execute", observe)
    upgraded = ProjectionsDatabase(path)
    with upgraded.read() as connection:
        assert connection.execute("PRAGMA secure_delete").fetchone()[0] == 1
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        assert connection.execute("SELECT selection_epoch FROM nlp_accounts").fetchone()[0] == 1
    assert path.stat().st_ino == identity
    assert path.stat().st_size < original_size // 2
    with upgraded.open_detached(upgraded.migration_runner.last_backup_path, read_only=True) as backup:
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 41
        assert backup.execute("SELECT count(*) FROM graph_segment_chunks WHERE kind='node'").fetchone()[0] == 8
        assert backup.execute("SELECT count(*) FROM graph_segment_chunks WHERE kind='edge'").fetchone()[0] == 1
    ProjectionsDatabase(path)
    assert vacuums == [path]


@pytest.mark.parametrize("schema_version,invalid_source", ((38, None), (39, None), (40, None),
    (41, None), (42, None), (41, 'expired'), (41, 'foreign')))
def test_populated_prior_backup_verifies_restores_and_migrates(tmp_path: Path, schema_version: int, invalid_source) -> None:
    repositories = _seed_account(tmp_path / "source" / "canonical.sqlite3")
    source = _history_source(repositories)
    artifact = AnalyticsPipeline(source, clock=lambda: NOW).project_account(ACCOUNT).artifact
    stored = artifact
    if invalid_source == 'foreign':
        from app.analytics.projection_encoding import projection_digest

        first, *rest = artifact.projection.message_enrichments
        foreign = first.model_copy(update={'message_ref': message_ref(ACCOUNT, TARGET_CHAT, 'foreign-fixture-message')})
        projection = artifact.projection.model_copy(update={'message_enrichments': [foreign, *rest]})
        projection = projection.model_copy(update={'projection_digest': projection_digest(projection)})
        stored = artifact.model_copy(update={'projection': projection})
    legacy = seed_retired_graph(tmp_path / "source" / "analytics.sqlite3", version=schema_version,
        account=ACCOUNT, identity=source.read_identity(ACCOUNT), activation=repositories.projection_activation,
        now=NOW, artifact=stored)
    canonical_backup = tmp_path / "canonical.backup"
    analytics_backup = tmp_path / "analytics.backup"
    try:
        assert artifact.projection.creator_metrics.message_count == 2
        with legacy.transaction() as db:
            account = artifact.projection.account_ref
            db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,'{}',1,'paused')",
                       (account,))
            if schema_version >= 39:
                subject_id = db.execute("INSERT INTO nlp_subjects(account_ref,key) VALUES(?,'example')", (account,)).lastrowid
                db.execute(
                    "INSERT INTO nlp_report_sources VALUES(?,?,'chat','source','version','speaker',?,'record',"
                    "'complete',0,'result','digest',?,'inbound','conversation',1,'complete',1,NULL,NULL)",
                    (account, TARGET_MESSAGE, NOW.timestamp(), (NOW + timedelta(days=1)).timestamp()),
                )
                db.execute(
                    "INSERT INTO nlp_report_findings SELECT account_ref,message_id,0,1,'concept.example',"
                    "'concept_mentions','example',NULL,?,sent_at,speaker_ref,participant FROM nlp_report_sources",
                    (subject_id,),
                )
            totals = legacy.scan_capacity(db)
            assert totals["account_rows"] == 1
            assert totals["report_rows"] == (1 if schema_version >= 39 else 0)
        backup_canonical_database(repositories.database, canonical_backup)
        manifest = backup_projections_database(legacy, analytics_backup)
        assert manifest.schema_version == schema_version
        assert verify_backup(analytics_backup, expected_store="projections") == manifest
    finally:
        legacy.release_wal_anchor()

    canonical_path = tmp_path / "restored" / "canonical.sqlite3"
    analytics_path = tmp_path / "restored" / "analytics.sqlite3"
    restore_time = NOW + timedelta(days=89) if invalid_source == 'expired' else NOW
    _, restored = restore_backup_pair_with_deletion_barriers(
        canonical_backup, canonical_path, projections_backup=analytics_backup,
        projections_destination=analytics_path, now=restore_time,
    )
    assert restored == manifest
    from app.persistence.backup import _destination_database
    copied = _destination_database('projections', analytics_path).open_detached(analytics_path)
    try:
        assert copied.execute("SELECT 1 FROM projection_generations").fetchone() is None
        assert copied.execute("SELECT count(*) FROM nlp_accounts").fetchone()[0] == 1
    finally:
        copied.close()

    restored_repositories = create_canonical_repositories("sqlite", canonical_path=canonical_path)
    stores, pipeline = _analytics(restored_repositories, analytics_path, clock=lambda: restore_time)
    try:
        assert stores.projections.get(ACCOUNT) is None
        pipeline.project_account(ACCOUNT)
        if invalid_source == 'expired':
            assert not stores.projections.get(ACCOUNT).message_enrichments
        else:
            assert stores.projections.get_artifact(ACCOUNT) == artifact
        with stores.database.read() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 48
            assert db.execute("SELECT graph_layout FROM projection_generations WHERE status='active'").fetchone()[0] == "analysis"
            stores.database.verify_capacity_in(db)
            if schema_version == 38:
                assert totals.pop("snapshot_bytes") == 0
            else:
                assert tuple(db.execute("SELECT key,mentions,senders,messages,occurrences FROM nlp_subjects").fetchone()) == ("example", 1, 1, 1, 1)
            assert stores.database.scan_capacity(db) == totals
    finally:
        _close(stores)
