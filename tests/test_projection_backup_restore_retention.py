from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.analytics.factory import create_analytics_stores
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.database import ProjectionsDatabase
from app.analytics.graph_export import export_account
from app.analytics.message_analysis.read import MessageAnalysisUnavailable
from app.persistence.backup import backup_canonical_database, backup_projections_database, verify_backup
from app.persistence.factory import create_canonical_repositories
from app.persistence.retention import CreatorVaultRetention
from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
from tests.message_analysis_fixture import World, settle_rows, stored_rows
from tests.retired_graph_fixture import earlier_catalog, seed_retired_graph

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


@pytest.mark.parametrize("delete_scope", ["message", "participant"])
def test_old_projection_cohort_cannot_resurrect_deleted_workspace_data(tmp_path: Path, delete_scope: str) -> None:
    canonical_path = tmp_path / "canonical.sqlite3"
    projections_path = tmp_path / "analytics.sqlite3"
    repositories = _seed_account(canonical_path)
    stores = create_analytics_stores(canonical_database=repositories.database, projections_path=projections_path)
    try:
        settle_rows(repositories.database, stores.projections.database, lambda: NOW)
        with stores.projections.database.read() as db:
            assert {row[0] for row in db.execute("SELECT message_id FROM message_analysis")} == {TARGET_MESSAGE, SURVIVOR_MESSAGE}
        canonical_backup = tmp_path / "before-delete.canonical.backup"
        projections_backup = tmp_path / "before-delete.analytics.backup"
        backup_canonical_database(repositories.database, canonical_backup)
        backup_projections_database(stores.projections.database, projections_backup)
        retention = CreatorVaultRetention(repositories.database, clock=lambda: NOW)
        if delete_scope == "message": retention.delete_message(ACCOUNT, TARGET_MESSAGE)
        else: retention.delete_participant(ACCOUNT, TARGET_PARTICIPANT)
    finally:
        stores.projections.close()
    _, restored_projection = restore_backup_pair_with_deletion_barriers(canonical_backup, canonical_path, projections_backup=projections_backup, projections_destination=projections_path, overwrite=True, now=NOW)
    assert restored_projection is None and not projections_path.exists()
    restored_repositories = create_canonical_repositories("sqlite", canonical_path=canonical_path)
    with restored_repositories.database.read() as connection:
        assert connection.execute("SELECT 1 FROM account_messages WHERE creator_account_id=? AND message_id=?", (ACCOUNT, TARGET_MESSAGE)).fetchone() is None
        barrier = connection.execute("SELECT scope_kind,scope_key FROM deletion_barriers WHERE creator_account_id=? ORDER BY deletion_revision DESC LIMIT 1", (ACCOUNT,)).fetchone()
        assert barrier is not None and barrier["scope_kind"] == delete_scope
        work = connection.execute("SELECT work_kind FROM projection_work WHERE creator_account_id=? ORDER BY created_at", (ACCOUNT,)).fetchall()
        assert [row["work_kind"] for row in work] == ["reseed"]
    stores = create_analytics_stores(canonical_database=restored_repositories.database, projections_path=projections_path)
    settle_rows(restored_repositories.database, stores.projections.database, lambda: NOW)
    with stores.projections.database.read() as db:
        assert [row[0] for row in db.execute("SELECT message_id FROM message_analysis")] == [SURVIVOR_MESSAGE]
    stores.projections.close()


@pytest.mark.parametrize("gate,days", [("closed", 90), ("closed", 365), ("open", 90), ("open", 365), ("open", None)])
def test_restore_rebuilds_only_unexpired_analysis(tmp_path, monkeypatch, gate, days):
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", gate)
    world = World(tmp_path, now=datetime.now(timezone.utc))
    account, = world.accounts
    policy = world.retention.set_policy(
        account.name, "finite" if days else "indefinite_until_delete",
        finite_horizon_days=days, creator_action_ref="archive",
    )
    assert policy.analysis_days == (days if gate == "open" else 90)
    # Summary scores end at 90 days even when archive questions can still use the messages.
    chat = world.add_chat(account)
    old = world.add_message(account, chat, world.now - timedelta(days=89))
    recent = world.add_message(account, chat, world.now - timedelta(days=2))
    world.follow()
    assert {row.message_id for row in stored_rows(world, account).values()} == {old, recent}
    messages, analysis = tmp_path / "messages.backup", tmp_path / "analysis.backup"
    backup_canonical_database(world.messages, messages)
    backup_projections_database(world.rows, analysis)

    world.now += timedelta(days=1)
    restore_backup_pair_with_deletion_barriers(
        messages, world.messages.path, projections_backup=analysis,
        projections_destination=world.rows.path, now=world.now,
    )
    world.open(tmp_path)
    with pytest.raises(MessageAnalysisUnavailable), world.read(account):
        pytest.fail("published stale analysis before reconciliation")
    # Shared periods are enforced during restore. Earlier policies use the ordinary sweep.
    if gate == "closed":
        world.retention.enforce(account.name)
    with world.messages.read() as db:
        kept = {row[0] for row in db.execute("SELECT message_id FROM account_messages")}
        assert kept == ({recent} if days == 90 else {old, recent})
    world.follow()
    with world.read(account) as state:
        state.require_filled(None)
    assert [row.message_id for row in stored_rows(world, account).values()] == [recent]


def test_standalone_restore_retires_exempt_generations_and_verifies_staged_store(tmp_path, monkeypatch):
    from app.persistence import backup

    canonical = tmp_path / 'source' / 'canonical.sqlite3'
    repositories = _seed_account(canonical)
    source = _history_source(repositories)
    artifact = export_account(ACCOUNT, source.account_read_model(ACCOUNT), cutoff=NOW-timedelta(days=90))
    legacy = seed_retired_graph(canonical.with_name('analytics.sqlite3'), version=41, account=ACCOUNT,
        identity=source.read_identity(ACCOUNT), now=NOW, artifact=artifact)
    source_backup = tmp_path / 'analytics.backup'
    manifest = backup_projections_database(legacy, source_backup)
    assert verify_backup(source_backup, expected_store='projections') == manifest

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
        assert db.execute("SELECT name FROM sqlite_schema WHERE name='projection_generations'").fetchone() is None
        assert db.execute('PRAGMA user_version').fetchone()[0] == 55
        assert checks == [41, 41, 55]
    finally:
        db.close()


def test_retirement_compacts_the_encrypted_file_once(tmp_path: Path, monkeypatch) -> None:
    from app.analytics.opaque_refs import account_ref
    from app.persistence.database import _TrackedConnection

    repositories = _seed_account(tmp_path / "canonical.sqlite3")
    source = _history_source(repositories)
    path = tmp_path / "analytics.sqlite3"
    artifact = export_account(ACCOUNT, source.account_read_model(ACCOUNT), cutoff=NOW-timedelta(days=90))
    legacy = seed_retired_graph(path, version=41, account=ACCOUNT, identity=source.read_identity(ACCOUNT),
        now=NOW, artifact=artifact, blocks=8, block_bytes=131072)
    with legacy.transaction() as connection:
        connection.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,'{}',1,'paused')",
                           (account_ref(ACCOUNT),))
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
        for name in ("projection_generations", "graph_segment_chunks"):
            assert connection.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (name,)).fetchone() is None
        assert not connection.execute("SELECT 1 FROM message_analysis").fetchone()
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


def _legacy_owned_graph(path, account_ref):
    database = ProjectionsDatabase(path, migrations_dir=earlier_catalog(path.parent, 53))
    digest = "sha256:" + "1" * 64
    stamp = "2026-08-31T00:00:00.000000Z"
    with database.transaction() as db:
        db.execute("INSERT INTO projection_publication_epochs VALUES('epoch','owner',?,'open',?,NULL)",
                   (digest, stamp))
        db.execute("""INSERT INTO projection_generations(
            generation_id,creator_account_id,status,schema_version,build_version,canonical_revision,
            canonical_content_digest,canonical_high_water_json,pipeline_revision,pipeline_config_digest,
            pipeline_identity_digest,publication_epoch,owner_id,owner_pid,owner_process_started_at,
            owner_instance_nonce,owner_capability_digest,lease_expires_at,started_at)
            VALUES('sample',?,'building',3,'sample',1,?,'{}','sample',?,?,'epoch','owner',1,?,'abc',?,?,?)""",
            (account_ref, digest, digest, digest, stamp, digest, stamp, stamp))
        db.execute("INSERT INTO graph_nodes VALUES('sample',?,?,'participant',NULL,'{}')",
                   (account_ref, "g1:" + "1" * 64))
        assert db.execute("SELECT count(*) FROM graph_owned_nodes").fetchone()[0] == 1
        db.execute("INSERT INTO message_analysis_missing VALUES(1,1,zeroblob(32),1,0)")
    return database


@pytest.mark.parametrize("schema_version", [38, 39, 40, 41, 42, 53])
def test_populated_prior_backup_verifies_restores_and_migrates(tmp_path: Path, schema_version: int) -> None:
    repositories = _seed_account(tmp_path / "source" / "canonical.sqlite3")
    source = _history_source(repositories)
    artifact = export_account(ACCOUNT, source.account_read_model(ACCOUNT), cutoff=NOW-timedelta(days=90))
    path = tmp_path / "source" / "analytics.sqlite3"
    if schema_version == 53:
        legacy = _legacy_owned_graph(path, artifact.projection.account_ref)
    else:
        legacy = seed_retired_graph(path, version=schema_version, account=ACCOUNT,
                                    identity=source.read_identity(ACCOUNT), now=NOW, artifact=artifact)
    analytics_backup = tmp_path / "analytics.backup"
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
    manifest = backup_projections_database(legacy, analytics_backup)
    assert manifest.schema_version == schema_version
    assert verify_backup(analytics_backup, expected_store="projections") == manifest

    target = tmp_path / "restored.sqlite3"
    if schema_version == 53:
        with ProjectionsDatabase(path).read() as db:
            assert db.execute("SELECT 1 FROM message_analysis_missing").fetchone()
            assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='graph_owned_nodes'").fetchone()
            assert db.execute("SELECT literal_key FROM nlp_report_findings").fetchone()[0] == "example"
    from app.persistence.backup import restore_backup
    assert restore_backup(analytics_backup, target, expected_store="projections") == manifest
    database = ProjectionsDatabase(target)
    with database.read() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 55
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='projection_generations'").fetchone()
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='graph_owned_nodes'").fetchone()
        assert not db.execute("SELECT 1 FROM message_analysis_missing").fetchone()
        assert db.execute("SELECT count(*) FROM nlp_accounts").fetchone()[0] == 1
        database.verify_capacity_in(db)
        if schema_version == 38:
            assert totals.pop("snapshot_bytes") == 0
        else:
            finding, = db.execute("SELECT * FROM nlp_report_findings")
            assert tuple(finding) == (account, TARGET_MESSAGE, 0, 1, "concept.example", "concept_mentions",
                                      "example", None, subject_id, NOW.timestamp(), "speaker", 1)
            assert tuple(db.execute("SELECT key,mentions,senders,messages,occurrences FROM nlp_subjects").fetchone()) == ("example", 1, 1, 1, 1)
        totals["queue_locator_bytes"] = 0
        totals["report_locator_bytes"] = (
            len((account + "source" + "chat" + TARGET_MESSAGE).encode("utf-8")) if schema_version >= 39 else 0
        )
        assert database.scan_capacity(db) == totals
