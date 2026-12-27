"""Barrier-aware restore for authoritative canonical and disposable analytics persistence."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app.analytics.opaque_refs import (
    account_ref as analytics_account_ref,
    message_ref as analytics_message_ref,
)
from app.analytics.projection_store import CLEAR_PIPELINE_REVISION
from app.analytics.source_tokens import publication_cut
from app.analytics.validation_receipt import content_stamp
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.retention_store import BOUNDED_PIPELINE_PREFIX, generation_retention
from app.models.analytics import AnalyticsProjection
from app.persistence import sqlite_api as sqlite3
from app.persistence.backup import (
    BackupManifest,
    SQLiteBackupError,
    _canonical_high_water,
    _destination_database,
    _discard_projection_file_unlocked,
    _exclusive_targets,
    _identity_preflight,
    _key_path,
    _manifest_path,
    _paired_witnesses_match,
    _path_identity,
    _publish_staged_file,
    _replace_canonical_history,
    _stage_verified_file_unlocked,
    _witnesses,
    verify_backup,
)
from app.persistence.deletion_scope import covered
from app.persistence.database import CanonicalSQLite, finish_canonical_change_record
from app.persistence.managed_recovery import (
    managed_recovery_is_current,
    prune_managed_recovery_files,
)
from app.persistence.migrations import MigrationRunner, resolve_migration_catalog
from app.persistence.private_files import apply_private_file_security, sync_file


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("restore_reconciliation_time_timezone_required")
    return value.astimezone(timezone.utc)


def _import_bound(cutoff: str) -> str:
    return _utc(datetime.fromisoformat(cutoff)).isoformat()


_Removal = tuple[str, str, int, str | None]
_Mapping = tuple[str, str, str, int, str]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Authority:
    policies: tuple[sqlite3.Row, ...] = ()
    barriers: tuple[sqlite3.Row, ...] = ()
    retirements: tuple[tuple[str, str, str], ...] = ()
    removals: tuple[_Removal, ...] = ()
    tombstones: tuple[sqlite3.Row, ...] = ()
    mappings: tuple[_Mapping, ...] = ()


def _read_authority(connection: sqlite3.Connection) -> _Authority:
    try:
        return _Authority(
            policies=tuple(connection.execute("SELECT * FROM archive_policies")),
            barriers=tuple(connection.execute("SELECT * FROM deletion_barriers")),
            retirements=tuple(tuple(row) for row in connection.execute(
                "SELECT installation_id, request_id, spec_sha256 FROM knowledge_retired_intents"
            )),
            removals=tuple(tuple(row) for row in connection.execute(
                "SELECT installation_id, creator_account_id, selection_version, recovery_intent "
                "FROM findings_selections WHERE state='removed'"
            )),
            tombstones=tuple(connection.execute("SELECT * FROM entity_tombstones")),
            mappings=tuple(tuple(row) for row in connection.execute(
                """SELECT creator_account_id,participant_scope_key,chat_id,deletion_revision,deleted_at
                   FROM participant_deletion_chat_scopes"""
            )),
        )
    except sqlite3.Error as error:
        raise SQLiteBackupError("current_retention_authority_unavailable") from error


def _current_authority(database: CanonicalSQLite) -> _Authority:
    try:
        with database.read() as connection:
            connection.execute("BEGIN")
            return _read_authority(connection)
    except sqlite3.Error as error:
        raise SQLiteBackupError("current_retention_authority_unavailable") from error


def _require_removal(connection: sqlite3.Connection, decision: _Removal) -> None:
    if not connection.execute(
        "SELECT 1 FROM findings_selections WHERE installation_id=? AND creator_account_id=? "
        "AND selection_version=? AND recovery_intent IS ? AND state='removed'", decision,
    ).fetchone():
        raise SQLiteBackupError("restore_selection_conflict")


def _require_deletions(connection: sqlite3.Connection, authority: _Authority) -> None:
    """A journaled stage must cover every current deletion before either store is published."""
    for row in authority.barriers:
        if not connection.execute(
            """SELECT 1 FROM deletion_barriers WHERE creator_account_id=:creator_account_id
               AND scope_kind=:scope_kind AND scope_key=:scope_key AND deletion_revision>=:deletion_revision
               AND retention_utc_us(deleted_at)>=retention_utc_us(:deleted_at)""", dict(row),
        ).fetchone():
            raise SQLiteBackupError("restore_deletion_conflict")
    # A participant can change chats. Each chat has its own cutoff, independent
    # of the participant's latest revision.
    for account, participant, chat, _, deleted_at in authority.mappings:
        if not connection.execute(
            """SELECT 1 FROM participant_deletion_chat_scopes
               WHERE creator_account_id=? AND participant_scope_key=? AND chat_id=?
                 AND retention_utc_us(deleted_at)>=retention_utc_us(?)""",
            (account, participant, chat, deleted_at),
        ).fetchone():
            raise SQLiteBackupError("restore_deletion_conflict")


def _merge_authority(connection: sqlite3.Connection, authority: _Authority) -> bool:
    from app.persistence.contributions import retire_restored_account

    # Check before a barrier can delete the job and obscure a conflicting identity.
    removed = False
    for installation, account, version, intent in authority.removals:
        # Keep the tombstone even if this snapshot predates selection. A
        # retained recovery intent cannot be replayed after projection loss.
        changed = connection.execute(
            "INSERT INTO findings_selections(installation_id,creator_account_id,selection_version,"
            "state,recovery_intent) VALUES(?,?,?,'removed',?) "
            "ON CONFLICT(installation_id,creator_account_id) DO UPDATE SET "
            "state='removed',selection_version=excluded.selection_version,profile_sha256=NULL,"
            "enrollment_id=NULL,recovery_intent=excluded.recovery_intent,selection_binding=NULL "
            "WHERE excluded.selection_version>findings_selections.selection_version",
            (installation, account, version, intent),
        )
        if changed.rowcount:
            removed = True
        else:
            _require_removal(connection, (installation, account, version, intent))
    for installation, request, digest in authority.retirements:
        identity = (installation, request)
        records = connection.execute(
            """
            SELECT spec_sha256 FROM knowledge_retired_intents WHERE installation_id=?1 AND request_id=?2
            UNION ALL
            SELECT spec_sha256 FROM knowledge_jobs WHERE installation_id=?1 AND request_id=?2
            UNION ALL
            SELECT spec_sha256 FROM text_analysis_intents WHERE installation_id=?1 AND job_id=?2
            UNION ALL
            SELECT spec_sha256 FROM knowledge_seals WHERE installation_id=?1 AND job_id=?2
            """,
            identity,
        )
        if any(row[0] != digest for row in records):
            raise SQLiteBackupError("restore_retirement_conflict")
        sealed = connection.execute(
            "INSERT INTO knowledge_retiring SELECT job_id FROM knowledge_seals WHERE installation_id=? AND job_id=?",
            identity,
        )
        if sealed.rowcount:
            removed = True
            continue
        # The legacy deletion triggers retract output, close the intent and advance the epoch.
        deleted = connection.execute(
            "DELETE FROM knowledge_jobs WHERE installation_id=? AND request_id=?", identity
        )
        if deleted.rowcount:
            removed = True
            continue
        connection.execute(
            "INSERT INTO knowledge_retired_intents (installation_id, request_id, spec_sha256) "
            "VALUES (?, ?, ?) ON CONFLICT(installation_id, request_id) DO NOTHING",
            (installation, request, digest),
        )
    for row in authority.policies:
        connection.execute(
            """
            INSERT INTO archive_policies(
                creator_account_id,vault_enabled,policy_type,finite_horizon_days,
                activated_at,creator_action_ref,policy_revision,
                indefinite_gate_state,updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(creator_account_id) DO UPDATE SET
                vault_enabled=excluded.vault_enabled,
                policy_type=excluded.policy_type,
                finite_horizon_days=excluded.finite_horizon_days,
                activated_at=excluded.activated_at,
                creator_action_ref=excluded.creator_action_ref,
                policy_revision=excluded.policy_revision,
                indefinite_gate_state=excluded.indefinite_gate_state,
                updated_at=excluded.updated_at
            """,
            tuple(
                row[key]
                for key in (
                    "creator_account_id",
                    "vault_enabled",
                    "policy_type",
                    "finite_horizon_days",
                    "activated_at",
                    "creator_action_ref",
                    "policy_revision",
                    "indefinite_gate_state",
                    "updated_at",
                )
            ),
        )
    if authority.mappings:
        # Keep each chat's actual cutoff. The backup may predate an owner change
        # and cannot extend the mapping just because the sender was erased again.
        connection.executemany("INSERT INTO participant_deletion_refresh VALUES (?,?,?,?,?)", authority.mappings)
    for row in authority.barriers:
        # A changed barrier retires jobs by source time. Only an account
        # deletion also covers settings and work without any sources.
        decision = connection.execute(
            """
            INSERT INTO deletion_barriers(
                creator_account_id,scope_kind,scope_key,deletion_revision,
                deleted_at,provenance
            ) VALUES (?,?,?,?,?,?)
            ON CONFLICT(creator_account_id,scope_kind,scope_key) DO UPDATE SET
                deletion_revision=max(deletion_barriers.deletion_revision,excluded.deletion_revision),
                deleted_at=CASE WHEN retention_utc_us(excluded.deleted_at)>retention_utc_us(deletion_barriers.deleted_at)
                                THEN excluded.deleted_at ELSE deletion_barriers.deleted_at END,
                provenance=excluded.provenance
            WHERE excluded.deletion_revision>deletion_barriers.deletion_revision
               OR retention_utc_us(excluded.deleted_at)>retention_utc_us(deletion_barriers.deleted_at)
               OR (excluded.deletion_revision=deletion_barriers.deletion_revision
                   AND excluded.provenance!=deletion_barriers.provenance)
            """,
            tuple(
                row[key]
                for key in (
                    "creator_account_id",
                    "scope_kind",
                    "scope_key",
                    "deletion_revision",
                    "deleted_at",
                    "provenance",
                )
            ),
        )
        if decision.rowcount and row["scope_kind"] == "account":
            retire_restored_account(connection, row["creator_account_id"])
    # A newer message can have a parent with older list metadata.
    # Match the UTC ISO format of indexed import starts. Convert only the
    # cutoff so a participant mark can skip every newer import by that sender.
    connection.create_function("restore_import_bound", 1, _import_bound, deterministic=True)
    for source, match in (
        ("deletion_barriers", "b.scope_kind='account' AND b.scope_key='*'"),
        ("deletion_barriers", "b.scope_kind='conversation' AND m.chat_id=b.scope_key"),
        ("deletion_barriers", "b.scope_kind='message' AND m.message_id=b.scope_key"),
        ("deletion_barriers", "b.scope_kind='participant' AND m.sender_platform_user_id=b.scope_key"),
        ("participant_deletion_chat_scopes", "m.chat_id=b.chat_id"),
    ):
        for lifecycle in ("m.lifecycle_origin='ordinary'",
                          "m.lifecycle_origin='creator_import' AND m.lifecycle_started_at IS NULL",
                          "m.lifecycle_origin='creator_import' AND m.lifecycle_started_at<=restore_import_bound(b.deleted_at)"):
            connection.execute(f"""DELETE FROM account_messages WHERE rowid IN (
                SELECT m.rowid FROM {source} b CROSS JOIN account_messages m
                WHERE m.creator_account_id=b.creator_account_id AND {match} AND {lifecycle}
                  AND {covered("m", message=True)})""")
    connection.execute(f"""DELETE FROM account_chats AS c WHERE {covered('c', message=False)}
        AND NOT EXISTS (SELECT 1 FROM account_messages m
                        WHERE m.creator_account_id=c.creator_account_id AND m.chat_id=c.chat_id)""")
    from app.persistence.history import HistoryRepository

    changed_accounts = set()
    for item in authority.tombstones:
        account = item["creator_account_id"]
        if HistoryRepository._delete_entity(
            connection, account, item["entity_kind"], item["entity_id"], item["chat_id"],
            item["stream_epoch"], item["source_seq"], item["event_id"], item["deleted_at"],
            restoring=True,
        ):
            changed_accounts.add(account)
    for account in changed_accounts:
        connection.execute(
            "UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?",
            (account,),
        )
    connection.execute(
        """DELETE FROM entity_conflicts AS c WHERE entity_kind='message' AND NOT EXISTS (
               SELECT 1 FROM account_messages m WHERE m.creator_account_id=c.creator_account_id
               AND m.message_id=c.entity_id AND m.is_deleted=0)"""
    )
    finish_canonical_change_record(connection, restored=True)
    return removed or bool(changed_accounts)


def _reconciled_canonical_manifest(
    connection: sqlite3.Connection,
    source: BackupManifest,
) -> BackupManifest:
    return BackupManifest(
        "canonical",
        source.schema_version,
        _canonical_high_water(connection),
        _witnesses(connection),
        source.created_at,
        source.file_sha256,
    )


def _projection_retention_is_current(
    canonical: sqlite3.Connection,
    projection: sqlite3.Connection,
    *,
    identities,
    now: datetime,
) -> bool:
    if any(expired for _, expired, _ in generation_retention(projection, now, detached_restore=True)):
        return False
    cutoff = _utc(now) - timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)
    accounts = {
        analytics_account_ref(str(row["creator_account_id"])): str(row["creator_account_id"])
        for row in canonical.execute(
            "SELECT creator_account_id FROM account_heads ORDER BY creator_account_id"
        )
    }
    canonical_messages = {
        (
            str(row["creator_account_id"]),
            analytics_message_ref(str(row["creator_account_id"]), str(row["chat_id"]), str(row["message_id"])),
        )
        for row in canonical.execute(
            """
            SELECT creator_account_id,chat_id,message_id
            FROM account_messages WHERE is_deleted=0
            """
        )
    }
    for row in projection.execute(
        """
        SELECT g.generation_id,g.creator_account_id,g.pipeline_revision,g.canonical_high_water_json
        FROM projection_generations g
        JOIN analytics_projections p
          ON p.generation_id=g.generation_id
         AND p.creator_account_id=g.creator_account_id
        WHERE g.status='active'
        """
    ):
        account = accounts.get(str(row["creator_account_id"]))
        if account is None:
            return False
        from app.analytics.sqlite_projection_store import recompute_generation

        try:
            values = recompute_generation(
                projection, str(row["generation_id"]),
                materialize_projection=True,
            )
        except Exception:
            return False
        document = values["projection"]
        if document.pipeline_revision != row["pipeline_revision"]:
            return False
        if document.pipeline_revision == CLEAR_PIPELINE_REVISION:
            if document.message_enrichments:
                return False
            continue
        if not document.pipeline_revision.startswith(BOUNDED_PIPELINE_PREFIX):
            return False
        from app.analytics.query_facts import selection_matches
        watermark = json.loads(row["canonical_high_water_json"])
        if watermark.get("source_rows") == 1:
            if not selection_matches(canonical, projection, account, row):
                return False
        elif watermark.get("content_digest") != identities[account]["content_digest"]:
            return False
        elif watermark.get("cut"):
            from app.analytics.query_canonical import removals_match

            if not removals_match(canonical, account, watermark):
                return False
        for item in document.message_enrichments:
            if _utc(item.sent_at) <= cutoff or (account, item.message_ref) not in canonical_messages:
                return False
    return True


def _restore_publication_cuts(canonical, projection, original_cuts) -> bool:
    """Bind only verified active publications to the restored history."""
    updates = []
    for generation, partition, raw in projection.execute(
        "SELECT generation_id, creator_account_id, canonical_high_water_json "
        "FROM projection_generations WHERE status='active'"
    ):
        watermark = json.loads(raw)
        if "cut" not in watermark:
            continue
        account, original = original_cuts[partition]
        current = publication_cut(canonical, account)
        if (original is None or watermark["cut"] != list(original) or current is None
                or original[1] != current[1] or original[3:] != current[3:]):
            return False
        updates.append((current[0], current[2], generation))
    if not updates:
        return True

    # Only the detached copy can change these two fields. Verify the complete
    # trigger catalog before and after the change in one transaction.
    projection.execute("PRAGMA foreign_keys=ON")
    projection.execute("BEGIN IMMEDIATE")
    try:
        if content_stamp(projection) is None:
            return False
        guard = projection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='projection_generation_identity_immutable'"
        ).fetchone()[0]
        projection.execute("DROP TRIGGER projection_generation_identity_immutable")
        projection.executemany(
            "UPDATE projection_generations SET canonical_high_water_json="
            "json_set(canonical_high_water_json, '$.cut[0]', ?, '$.cut[2]', ?) "
            "WHERE generation_id=? AND status='active'", updates,
        )
        projection.execute(guard)
        if content_stamp(projection) is None:
            return False
        projection.commit()
        return True
    finally:
        if projection.in_transaction:
            projection.rollback()


def _queue_projection_reseed(connection: sqlite3.Connection, *, now: datetime) -> None:
    # A retained inbox may contain later data even at the same revision.
    connection.execute(
        """UPDATE projection_activation_intents SET state='superseded'
           WHERE state IN ('activated','pending')"""
    )
    connection.execute(
        """INSERT OR IGNORE INTO projection_work(
               creator_account_id,canonical_revision,work_kind,conversation_id,created_at
           ) SELECT creator_account_id,canonical_revision,'reseed',NULL,?
               FROM account_heads WHERE canonical_revision>0""",
        (_utc(now).isoformat(),),
    )
    # A restored barrier may already have queued this revision.
    connection.execute(
        """UPDATE projection_work INDEXED BY projection_work_pending SET erase=1
           WHERE completed_at IS NULL AND work_kind='reseed'"""
    )


def _require_current_recovery(path: Path, *, now: datetime) -> None:
    if not managed_recovery_is_current(path, now=now):
        raise SQLiteBackupError("managed_recovery_expired_or_unclassified")


def restore_backup_pair_with_deletion_barriers(
    canonical_backup: str | Path,
    canonical_destination: str | Path,
    *,
    projections_backup: str | Path | None = None,
    projections_destination: str | Path | None = None,
    overwrite: bool = True,
    now: datetime | None = None,
) -> tuple[BackupManifest, BackupManifest | None]:
    if projections_backup is not None and projections_destination is None:
        raise SQLiteBackupError("projection_restore_destination_required")
    current_time = _utc(now or datetime.now(timezone.utc))
    canonical_source = _path_identity(canonical_backup).path
    canonical_target_candidate = _path_identity(canonical_destination).path
    canonical_temporary_candidate = canonical_target_candidate.with_name(
        f".{canonical_target_candidate.name}.{uuid4().hex}.barrier-restore.tmp"
    )
    roles: dict[str, str | Path] = {
        "canonical_source": canonical_source,
        "canonical_source_manifest": _manifest_path(canonical_source),
        "canonical_source_key": _key_path(canonical_source),
        "canonical_destination": canonical_target_candidate,
        "canonical_destination_wal": Path(f"{canonical_target_candidate}-wal"),
        "canonical_destination_shm": Path(f"{canonical_target_candidate}-shm"),
        "canonical_temporary": canonical_temporary_candidate,
    }
    if projections_backup is not None:
        source = _path_identity(projections_backup).path
        roles.update(
            {
                "projection_source": source,
                "projection_source_manifest": _manifest_path(source),
                "projection_source_key": _key_path(source),
            }
        )
    if projections_destination is not None:
        target = _path_identity(projections_destination).path
        temp = target.with_name(f".{target.name}.{uuid4().hex}.barrier-restore.tmp")
        roles.update(
            {
                "projection_destination": target,
                "projection_destination_wal": Path(f"{target}-wal"),
                "projection_destination_shm": Path(f"{target}-shm"),
                "projection_temporary": temp,
            }
        )
    paths = _identity_preflight(**roles)
    canonical_target = paths["canonical_destination"]
    canonical_temporary = paths["canonical_temporary"]
    projection_source = paths.get("projection_source")
    projection_target = paths.get("projection_destination")
    projection_temporary = paths.get("projection_temporary")
    canonical_manifest = verify_backup(paths["canonical_source"], expected_store="canonical")
    _require_current_recovery(paths["canonical_source"], now=current_time)
    projection_manifest = None
    if projection_source is not None:
        try:
            projection_manifest = verify_backup(
                projection_source, expected_store="projections"
            )
            _require_current_recovery(projection_source, now=current_time)
        except SQLiteBackupError:
            projection_manifest = None
    canonical_database = CanonicalSQLite(canonical_target)
    if canonical_target.exists() and not overwrite:
        raise FileExistsError(canonical_target)
    if projection_target is not None and projection_target.exists() and not overwrite:
        raise FileExistsError(projection_target)
    canonical_target.parent.mkdir(parents=True, exist_ok=True)
    if projection_target is not None:
        projection_target.parent.mkdir(parents=True, exist_ok=True)
    projection_database = (
        None
        if projection_target is None
        else _destination_database("projections", projection_target)
    )
    targets = [canonical_target] + ([] if projection_target is None else [projection_target])
    compatible = False
    try:
        with _exclusive_targets(targets):
            authority = _current_authority(canonical_database) if canonical_target.exists() else _Authority()
            _stage_verified_file_unlocked(
                paths["canonical_source"],
                canonical_temporary,
                canonical_manifest,
                canonical_database,
                _preserve_pair=projection_manifest is not None,
            )
            staged_canonical = canonical_database.open_detached(canonical_temporary)
            try:
                staged_canonical.execute("PRAGMA foreign_keys=ON")
                staged_canonical.execute("BEGIN IMMEDIATE")
                original_cuts = {}
                if projection_manifest is not None:
                    for account in canonical_manifest.high_water["account_identities"]:
                        original_cuts[analytics_account_ref(account)] = (
                            account, publication_cut(staged_canonical, account),
                        )
                    _replace_canonical_history(staged_canonical)
                retired = _merge_authority(staged_canonical, authority)
                _queue_projection_reseed(staged_canonical, now=current_time)
                from app.persistence.contributions import reconcile_restored
                reconcile_restored(staged_canonical, current_time)
                if staged_canonical.execute("PRAGMA foreign_key_check").fetchall():
                    raise SQLiteBackupError(
                        "restore_barrier_reconciliation_foreign_key_failed"
                    )
                if staged_canonical.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise SQLiteBackupError(
                        "restore_barrier_reconciliation_integrity_failed"
                    )
                staged_canonical.commit()
                reconciled_manifest = _reconciled_canonical_manifest(
                    staged_canonical, canonical_manifest
                )
                compatible = (
                    not retired
                    and projection_manifest is not None
                    and projection_source is not None
                    and projection_target is not None
                    and projection_temporary is not None
                    and _paired_witnesses_match(reconciled_manifest, projection_manifest, staged_canonical)
                )
                if compatible:
                    try:
                        _stage_verified_file_unlocked(
                            projection_source,
                            projection_temporary,
                            projection_manifest,
                            projection_database,
                        )
                        staged_projection = projection_database.open_detached(
                            projection_temporary
                        )
                        try:
                            compatible = _projection_retention_is_current(
                                staged_canonical,
                                staged_projection,
                                identities=reconciled_manifest.high_water["account_identities"],
                                now=current_time,
                            ) and _restore_publication_cuts(
                                staged_canonical, staged_projection, original_cuts,
                            )
                        finally:
                            staged_projection.close()
                    except SQLiteBackupError:
                        compatible = False
                        projection_temporary.unlink(missing_ok=True)
            except BaseException:
                staged_canonical.rollback()
                raise
            finally:
                staged_canonical.close()
            if projection_target is not None:
                _discard_projection_file_unlocked(projection_target)
            _publish_staged_file(canonical_temporary, canonical_target)
            if compatible and projection_target is not None and projection_temporary is not None:
                try:
                    _publish_staged_file(projection_temporary, projection_target)
                except BaseException:
                    _discard_projection_file_unlocked(projection_target)
                    raise
            else:
                projection_manifest = None
        prune_managed_recovery_files(paths["canonical_source"].parent, now=current_time)
        if projection_source is not None and projection_source.parent != paths["canonical_source"].parent:
            prune_managed_recovery_files(projection_source.parent, now=current_time)
        return canonical_manifest, projection_manifest
    finally:
        canonical_temporary.unlink(missing_ok=True)
        if projection_temporary is not None:
            projection_temporary.unlink(missing_ok=True)


def restore_canonical_with_deletion_barriers(
    backup_path: str | Path,
    destination: str | Path,
    *,
    overwrite: bool = True,
    discard_projections_path: str | Path | None = None,
    now: datetime | None = None,
) -> BackupManifest:
    canonical, _ = restore_backup_pair_with_deletion_barriers(
        backup_path,
        destination,
        projections_destination=discard_projections_path,
        overwrite=overwrite,
        now=now,
    )
    return canonical


def restore_migration_backup_with_deletion_barriers(
    database: CanonicalSQLite,
    migration_backup: str | Path,
    *,
    discard_projections_path: str | Path | None = None,
    now: datetime | None = None,
) -> Path:
    """Restore a pre-migration snapshot without allowing stale data to bypass deletion."""
    current_time = _utc(now or datetime.now(timezone.utc))
    source_candidate = _path_identity(migration_backup).path
    destination_candidate = _path_identity(database.path).path
    temporary_candidate = destination_candidate.with_name(
        f".{destination_candidate.name}.{uuid4().hex}.migration-restore.tmp"
    )
    roles: dict[str, str | Path] = {
        "migration_source": source_candidate,
        "canonical_destination": destination_candidate,
        "canonical_destination_wal": Path(f"{destination_candidate}-wal"),
        "canonical_destination_shm": Path(f"{destination_candidate}-shm"),
        "canonical_temporary": temporary_candidate,
    }
    if discard_projections_path is not None:
        projection_candidate = _path_identity(discard_projections_path).path
        roles.update(
            {
                "projection_discard": projection_candidate,
                "projection_discard_wal": Path(f"{projection_candidate}-wal"),
                "projection_discard_shm": Path(f"{projection_candidate}-shm"),
            }
        )
    paths = _identity_preflight(**roles)
    source = paths["migration_source"]
    destination = paths["canonical_destination"]
    temporary = paths["canonical_temporary"]
    projection_target = paths.get("projection_discard")
    _require_current_recovery(source, now=current_time)
    targets = [destination] + ([] if projection_target is None else [projection_target])
    try:
        with _exclusive_targets(targets):
            if not destination.is_file():
                raise SQLiteBackupError("current_retention_authority_unavailable")
            authority = _current_authority(database)
            source_connection = database.open_detached(source, read_only=True)
            staged = database.open_detached(temporary)
            try:
                apply_private_file_security(temporary)
                source_connection.backup(staged)
                MigrationRunner._ensure_ledger(staged)
                catalog = resolve_migration_catalog(staged)
                applied = MigrationRunner._validate_applied(staged, catalog)
                for migration in catalog:
                    if migration.version not in applied:
                        MigrationRunner._apply(staged, migration)
                MigrationRunner._validate_applied(staged, catalog)
                staged.execute("PRAGMA foreign_keys=ON")
                staged.execute("BEGIN IMMEDIATE")
                _merge_authority(staged, authority)
                _queue_projection_reseed(staged, now=current_time)
                _replace_canonical_history(staged)
                from app.persistence.contributions import reconcile_restored
                reconcile_restored(staged, current_time)
                if staged.execute("PRAGMA foreign_key_check").fetchall():
                    raise SQLiteBackupError(
                        "migration_restore_barrier_reconciliation_foreign_key_failed"
                    )
                if staged.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise SQLiteBackupError(
                        "migration_restore_barrier_reconciliation_integrity_failed"
                    )
                staged.commit()
                MigrationRunner._validate_database(staged)
            except BaseException:
                if staged.in_transaction:
                    staged.rollback()
                raise
            finally:
                staged.close()
                source_connection.close()
            apply_private_file_security(temporary)
            sync_file(temporary)
            if projection_target is not None:
                _discard_projection_file_unlocked(projection_target)
            _publish_staged_file(temporary, destination)
        prune_managed_recovery_files(source.parent, now=current_time)
        return destination
    except SQLiteBackupError:
        raise
    except (OSError, sqlite3.Error) as error:
        raise SQLiteBackupError("migration_restore_failed") from error
    finally:
        temporary.unlink(missing_ok=True)
