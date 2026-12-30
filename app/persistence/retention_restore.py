"""Barrier-aware restore for authoritative canonical and disposable analytics persistence."""
from __future__ import annotations

from dataclasses import dataclass
from itertools import chain
import math
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.persistence import sqlite_api as sqlite3
from app.persistence.backup import (
    BackupManifest,
    SQLiteBackupError,
    _archive_expiries,
    _destination_database,
    _discard_projection_file_unlocked,
    _exclusive_targets,
    _identity_preflight,
    _key_path,
    _manifest_path,
    _analysis_pair_matches,
    _path_identity,
    _publish_staged_file,
    _replace_canonical_history,
    _stage_verified_file_unlocked,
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


_Removal = tuple[str, str, int, str | None]
_Mapping = tuple[str, str, str, int, str]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Authority:
    policies: tuple[sqlite3.Row, ...] = ()
    exclusions: tuple[tuple[str, str], ...] = ()
    pending_expiry: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()
    barriers: tuple[sqlite3.Row, ...] = ()
    retirements: tuple[tuple[str, str, str], ...] = ()
    removals: tuple[_Removal, ...] = ()
    tombstones: tuple[sqlite3.Row, ...] = ()
    mappings: tuple[_Mapping, ...] = ()


def _read_authority(connection: sqlite3.Connection, *, now: datetime | None = None) -> _Authority:
    try:
        return _Authority(
            policies=tuple(connection.execute("SELECT * FROM archive_policies")),
            # A message received after the backup can already be due in the current store.
            pending_expiry=tuple((account, tuple(rows)) for account, rows in _archive_expiries(connection, now))
                           if now is not None else (),
            exclusions=tuple(tuple(row) for row in connection.execute(
                "SELECT creator_account_id,message_id FROM analysis_exclusions"
            )) if connection.execute("PRAGMA user_version").fetchone()[0] >= 48 else (),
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


def _current_authority(database: CanonicalSQLite, *, now: datetime | None = None) -> _Authority:
    try:
        with database.read() as connection:
            connection.execute("BEGIN")
            return _read_authority(connection, now=now)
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
    for row in authority.policies:
        stored = connection.execute(
            "SELECT * FROM archive_policies WHERE creator_account_id=?", (row["creator_account_id"],)
        ).fetchone()
        if stored is None or any(stored[key] != row[key] for key in row.keys()):
            raise SQLiteBackupError("restore_archive_choice_conflict")
    for excluded in authority.exclusions:
        if not connection.execute(
            "SELECT 1 FROM analysis_exclusions WHERE creator_account_id=? AND message_id=?", excluded
        ).fetchone():
            raise SQLiteBackupError("restore_analysis_exclusion_conflict")
    for row in authority.tombstones:
        if not connection.execute(
            """SELECT 1 FROM entity_tombstones WHERE creator_account_id=:creator_account_id
               AND entity_kind=:entity_kind AND entity_id=:entity_id AND chat_id IS :chat_id
               AND retention_utc_us(deleted_at)>=retention_utc_us(:deleted_at)""", dict(row),
        ).fetchone():
            raise SQLiteBackupError("restore_deletion_conflict")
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


def _merge_authority(connection: sqlite3.Connection, authority: _Authority, *, now: datetime | None = None) -> bool:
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
    from app.persistence.contributions import retire_scope
    from app.persistence.retention import CreatorVaultRetention, LEGACY_WORKING_DAYS

    for row in authority.policies:
        account = row["creator_account_id"]
        old = connection.execute(
            "SELECT * FROM archive_policies WHERE creator_account_id=?", (account,)
        ).fetchone()
        if old is not None and dict(old) == dict(row):
            continue
        removed = True
        connection.execute(
            """INSERT INTO archive_policies(
                   creator_account_id,vault_enabled,policy_type,finite_horizon_days,activated_at,
                   creator_action_ref,policy_revision,indefinite_gate_state,updated_at,shared_archive,working_days)
               VALUES (:creator_account_id,:vault_enabled,:policy_type,:finite_horizon_days,:activated_at,
                   :creator_action_ref,:policy_revision,:indefinite_gate_state,:updated_at,:shared_archive,:working_days)
               ON CONFLICT(creator_account_id) DO UPDATE SET
                   vault_enabled=excluded.vault_enabled,policy_type=excluded.policy_type,
                   finite_horizon_days=excluded.finite_horizon_days,activated_at=excluded.activated_at,
                   creator_action_ref=excluded.creator_action_ref,policy_revision=excluded.policy_revision,
                   indefinite_gate_state=excluded.indefinite_gate_state,updated_at=excluded.updated_at,
                   shared_archive=excluded.shared_archive,working_days=excluded.working_days""",
            {"shared_archive": 0, "working_days": LEGACY_WORKING_DAYS, **dict(row)},
        )
        if old is None or old["vault_enabled"] != row["vault_enabled"]:
            CreatorVaultRetention._update_membership(
                connection, account, row["vault_enabled"], row["policy_revision"], row["updated_at"]
            )
    for account, message in authority.exclusions:
        if connection.execute(
            "INSERT OR IGNORE INTO analysis_exclusions VALUES (?,?)", (account, message)
        ).rowcount:
            removed = True
            retire_scope(connection, account, "message", message)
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
        if decision.rowcount:
            # Even a more recent barrier without a matching message invalidates
            # old findings and queued work from the staged copy.
            removed = True
            if row["scope_kind"] == "account":
                retire_restored_account(connection, row["creator_account_id"])
    # Reconcile both existing and incoming cutoffs. Seek the affected messages
    # by scope, then apply the same send and import rules to every candidate.
    # The sender index orders both kinds of messages by their first applicable
    # instant. Seek missing times separately, since they are always covered.
    first = """CASE WHEN m.lifecycle_origin='creator_import'
        THEN min(retention_utc_us_or_null(m.sent_at),retention_utc_us_or_null(m.lifecycle_started_at))
        ELSE retention_utc_us_or_null(m.sent_at) END"""
    sender = "b.scope_kind='participant' AND m.sender_platform_user_id=b.scope_key"
    for source, match in (
        ("deletion_barriers", "b.scope_kind='account' AND b.scope_key='*'"),
        ("deletion_barriers", "b.scope_kind='conversation' AND m.chat_id=b.scope_key"),
        ("deletion_barriers", "b.scope_kind='message' AND m.message_id=b.scope_key"),
        ("deletion_barriers", f"{sender} AND {first} IS NULL"),
        ("deletion_barriers", f"{sender} AND {first}<=retention_utc_us(b.deleted_at)"),
        ("participant_deletion_chat_scopes", "m.chat_id=b.chat_id"),
    ):
        deleted = connection.execute(f"""DELETE FROM account_messages WHERE rowid IN (
            SELECT m.rowid FROM {source} b CROSS JOIN account_messages m
            WHERE m.creator_account_id=b.creator_account_id AND {match}
              AND {covered("m", message=True)})""")
        removed |= deleted.rowcount > 0
    # A newer message can have a parent with older list metadata.
    deleted = connection.execute(f"""DELETE FROM account_chats AS c WHERE {covered('c', message=False)}
        AND NOT EXISTS (SELECT 1 FROM account_messages m
                        WHERE m.creator_account_id=c.creator_account_id AND m.chat_id=c.chat_id)""")
    removed |= deleted.rowcount > 0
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
    if now is not None:
        # Apply the current decision before publishing even if the backup predates
        # the decision, or was made while a different period was in force.
        for account, due in chain(authority.pending_expiry, _archive_expiries(connection, now)):
            CreatorVaultRetention._ensure_policy(connection, account, now.isoformat())
            CreatorVaultRetention._expire_messages(connection, account, due, now.isoformat(), math.inf)
            removed = True
    finish_canonical_change_record(connection, restored=True)
    return removed or bool(changed_accounts)


def _findings_match(canonical, projection, pair, *, now: datetime):
    """Check each retained owner even if the follower has never run."""
    from app.analytics.nlp_findings_store import encoded
    from app.analytics.nlp_report_upgrade import verified_choice
    from app.analytics.opaque_refs import account_ref

    if projection.execute(
        "SELECT 1 FROM nlp_report_sources WHERE valid_until<=? LIMIT 1", (now.timestamp(),)
    ).fetchone():
        return False
    unbound = {row[0] for row in projection.execute("SELECT account_ref FROM nlp_accounts")}
    heads = {account_ref(account): revision for account, revision in canonical.execute(
        "SELECT creator_account_id, canonical_revision FROM account_heads"
    )}
    for account, store, incarnation, revision in projection.execute(
        "SELECT account_ref,canonical_store_id,pair_incarnation,source_revision FROM nlp_report_state"
    ):
        if (store, incarnation) != pair[:2] or heads.get(account) != revision:
            return False
        unbound.discard(account)

    identity = encoded(pair).decode()
    for account, source, store, projection_id, revision in projection.execute(
        "SELECT q.account_ref,q.canonical_pair,q.store_id,s.store_id,q.source_revision "
        "FROM nlp_queue_positions q CROSS JOIN projection_store_identity s WHERE s.singleton=1"
    ):
        if source != identity or store != projection_id or revision > heads.get(account, -1):
            return False
        unbound.discard(account)

    # A future version or conflicting receipt would permanently block reconciliation.
    mirrors = {row["account_ref"]: row for row in projection.execute(
        "SELECT r.*,a.mode,a.profile_json FROM nlp_enrollment_reconciliation r "
        "LEFT JOIN nlp_accounts a USING(account_ref)"
    )}
    if not mirrors:
        return not unbound
    for current in canonical.execute(
        "SELECT * FROM text_analysis_account_current "
        "WHERE ? IS NULL OR installation_id=?", (pair.installation, pair.installation)
    ):
        account = account_ref(current["creator_account_id"])
        mirror = mirrors.get(account)
        if mirror is None or mirror["canonical_store_id"] != pair.store_id:
            continue
        try:
            verified_choice(canonical, current, mirror)
        except (TypeError, KeyError, ValueError):
            continue
        del mirrors[account]
        unbound.discard(account)
    return not mirrors and not unbound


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
            authority = _current_authority(canonical_database, now=current_time) if canonical_target.exists() else _Authority()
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
                if projection_manifest is not None:
                    from app.analytics.nlp_report_maintenance import ReportMaintenance, ReportMaintenanceRefused

                    # Remember the backup's identity before the restore forks it.
                    try:
                        source_pair = ReportMaintenance._pair(staged_canonical)
                    except ReportMaintenanceRefused:
                        source_pair = None
                    if source_pair is None or not _analysis_pair_matches(staged_canonical, projection_manifest):
                        projection_manifest = None
                    _replace_canonical_history(staged_canonical)
                retired = _merge_authority(staged_canonical, authority, now=current_time)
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
                compatible = (
                    not retired
                    and projection_manifest is not None
                    and projection_source is not None
                    and projection_target is not None
                    and projection_temporary is not None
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
                            compatible = _findings_match(staged_canonical, staged_projection, source_pair, now=current_time)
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
            authority = _current_authority(database, now=current_time)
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
                _merge_authority(staged, authority, now=current_time)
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
