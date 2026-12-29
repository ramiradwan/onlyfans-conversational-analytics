"""Verified SQLite backups with external hashes and fail-closed restore."""

from __future__ import annotations

import json
import hashlib
import os
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from itertools import chain
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from app.persistence import sqlite_api as sqlite3
from app.persistence.database import (
    ANALYTICS_PROJECTION_KEY_SCOPE,
    ANALYTICS_BACKUP_SCHEMA_VERSIONS,
    CanonicalSQLite,
    AuthSQLite,
    LocalSQLite,
    ProjectionsSQLite,
    SQLiteConfigurationError,
    open_encrypted_sqlite,
)
from app.persistence.managed_recovery import prune_managed_recovery_files
from app.persistence.migrations import MigrationError, MigrationRunner, resolve_migration_catalog
from app.persistence.private_files import (
    PrivateFileSecurityError,
    apply_private_file_security,
    file_sha256,
    reject_path_aliases,
    sync_directory,
    sync_file,
)
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.security.local_data_key import LocalDataKeyError, unprotect_local_secret


HighWaterReader = Callable[[sqlite3.Connection], dict[str, Any]]
_BACKUP_KEY_SUFFIX = ".key.dpapi"
_PINNED_READ_SEAL = object()
_ACTIVE_PINNED_READS = {}


class _PinnedReadSnapshot:
    __slots__ = ('database','connection','active')

    def __init__(self, seal, database, connection):
        if seal is not _PINNED_READ_SEAL:
            raise SQLiteBackupError('backup_snapshot_invalid')
        self.database, self.connection, self.active = database, connection, True


@contextmanager
def _pinned_read_snapshot(database):
    """Issue only newly opened query-only snapshots; never borrow a writer."""
    with database.fresh() as connection:
        connection.execute('PRAGMA query_only=ON')
        connection.execute('BEGIN')
        connection.execute('SELECT count(*) FROM sqlite_master').fetchone()
        snapshot = _PinnedReadSnapshot(_PINNED_READ_SEAL,database,connection)
        _ACTIVE_PINNED_READS[snapshot] = (database,connection)
        try:
            yield snapshot
        finally:
            _ACTIVE_PINNED_READS.pop(snapshot,None)
            snapshot.active = False
            connection.rollback()


class SQLiteBackupError(RuntimeError):
    """Raised when backup or restore validation fails without exposing content."""


@dataclass(frozen=True, slots=True)
class BackupManifest:
    store_name: str
    schema_version: int
    high_water: dict[str, Any]
    canonical_witnesses: list[dict[str, Any]]
    created_at: datetime
    file_sha256: str


@dataclass(frozen=True, slots=True)
class _PathIdentity:
    path: Path
    normalized_path: str
    file_identity: tuple[int, int] | None


def _path_identity(path: str | Path) -> _PathIdentity:
    try:
        safe = reject_path_aliases(path)
    except PrivateFileSecurityError as error:
        raise SQLiteBackupError("backup_path_unsafe") from error
    normalized = os.path.normcase(os.path.normpath(os.fspath(safe)))
    try:
        metadata = os.stat(safe, follow_symlinks=False)
    except FileNotFoundError:
        file_identity = None
    except OSError as error:
        raise SQLiteBackupError("backup_path_identity_unavailable") from error
    else:
        file_identity = (int(metadata.st_dev), int(metadata.st_ino))
    return _PathIdentity(safe, normalized, file_identity)


def _identity_preflight(**roles: str | Path) -> dict[str, Path]:
    """Resolve every role before mutation and reject path/file-ID collisions."""

    identities = {name: _path_identity(path) for name, path in roles.items()}
    values = list(identities.items())
    for index, (_, left) in enumerate(values):
        for _, right in values[index + 1 :]:
            same_path = left.normalized_path == right.normalized_path
            same_file = (
                left.file_identity is not None
                and right.file_identity is not None
                and left.file_identity == right.file_identity
            )
            if same_path or same_file:
                raise SQLiteBackupError("backup_path_alias")
    return {name: identity.path for name, identity in identities.items()}


def _archive_expiries(connection, now):
    """Use the same indexed time boundaries as the live sweep, including explicit archive off."""
    from app.persistence.retention import CreatorVaultRetention, account_retention, production_indefinite_gate_open

    if not production_indefinite_gate_open() or connection.execute("PRAGMA user_version").fetchone()[0] < 48:
        return
    for (account,) in connection.execute("SELECT creator_account_id FROM archive_policies WHERE shared_archive=1"):
        policy = account_retention(connection, account)
        due = CreatorVaultRetention._due_messages(connection, account, policy, now)
        first = next(due, None)
        if first is not None:
            yield account, chain((first,), due)


def _finish_archive_expiry(database):
    """Finish pending expiry before pinning an exact canonical snapshot."""
    from app.persistence.retention import CreatorVaultRetention, SWEEP_TRANSACTION_SECONDS, production_indefinite_gate_open

    if not production_indefinite_gate_open():
        return
    vault = CreatorVaultRetention(database)
    now = vault.now()
    with database.read_snapshot() as db:
        accounts = [account for account, _ in _archive_expiries(db, now)]
    for account in accounts:
        while not vault.enforce_within(account, SWEEP_TRANSACTION_SECONDS, now=now)[1]:
            pass


def backup_canonical_database(
    database: LocalSQLite,
    destination: str | Path,
    *,
    overwrite: bool = False,
) -> BackupManifest:
    return create_online_backup(
        database,
        destination,
        store_name="canonical",
        high_water_reader=_canonical_high_water,
        overwrite=overwrite,
    )


def backup_projections_database(
    database: LocalSQLite,
    destination: str | Path,
    *,
    overwrite: bool = False,
) -> BackupManifest:
    return create_online_backup(
        database,
        destination,
        store_name="projections",
        high_water_reader=_projections_high_water,
        overwrite=overwrite,
    )


def create_online_backup(
    database: LocalSQLite,
    destination: str | Path,
    *,
    store_name: str,
    high_water_reader: HighWaterReader,
    overwrite: bool = False,
    _pinned_source: _PinnedReadSnapshot | None = None,
) -> BackupManifest:
    from contextlib import nullcontext
    if _pinned_source is not None:
        if (type(_pinned_source) is not _PinnedReadSnapshot or not _pinned_source.active
                or _ACTIVE_PINNED_READS.get(_pinned_source) != (database,_pinned_source.connection)
                or _pinned_source.database is not database
                or not database.owns_connection(_pinned_source.connection)
                or not _pinned_source.connection.in_transaction
                or _pinned_source.connection.execute('PRAGMA query_only').fetchone()[0] != 1):
            raise SQLiteBackupError('backup_snapshot_invalid')
    destination_candidate = _path_identity(destination).path
    temporary_candidate = destination_candidate.with_name(
        f".{destination_candidate.name}.{uuid4().hex}.tmp"
    )
    paths = _identity_preflight(
        live_database=database.path,
        live_database_wal=Path(f"{database.path}-wal"),
        live_database_shm=Path(f"{database.path}-shm"),
        backup_destination=destination_candidate,
        backup_manifest=_manifest_path(destination_candidate),
        backup_key=_key_path(destination_candidate),
        backup_temporary=temporary_candidate,
        backup_temporary_manifest=_manifest_path(temporary_candidate),
        backup_temporary_key=_key_path(temporary_candidate),
    )
    destination_path = paths["backup_destination"]
    manifest_path = paths["backup_manifest"]
    temporary = paths["backup_temporary"]
    temporary_manifest = paths["backup_temporary_manifest"]
    key_path = paths["backup_key"]
    temporary_key = paths["backup_temporary_key"]
    if temporary.exists() or temporary_manifest.exists() or temporary_key.exists():
        raise SQLiteBackupError("backup_temporary_exists")
    if (
        destination_path.exists() or manifest_path.exists() or key_path.exists()
    ) and not overwrite:
        raise FileExistsError(destination_path)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with LocalSQLite.exclusive_lifecycle(destination_path):
            _require_exclusive(destination_path)
            if store_name == "canonical" and _pinned_source is None:
                _finish_archive_expiry(database)
            with (database.fresh() if _pinned_source is None else nullcontext(_pinned_source.connection)) as source:
                source_high_water = high_water_reader(source)
                schema_version = int(source.execute("PRAGMA user_version").fetchone()[0])
                target = database.open_detached(temporary)
                try:
                    apply_private_file_security(temporary)
                    source.backup(target)
                    target.commit()
                finally:
                    target.close()
            apply_private_file_security(temporary)
            verification = database.open_detached(temporary)
            try:
                _verify_database(verification, store_name)
                copied_high_water = high_water_reader(verification)
                copied_schema = int(verification.execute("PRAGMA user_version").fetchone()[0])
                if copied_high_water != source_high_water:
                    raise SQLiteBackupError("backup row identity verification failed")
                if copied_schema != schema_version:
                    raise SQLiteBackupError("backup schema verification failed")
                created_at = datetime.now(timezone.utc)
                # A concurrent import or a shorter policy may have won the race to the snapshot.
                if store_name == "canonical" and any(_archive_expiries(verification, created_at)):
                    raise SQLiteBackupError("archive_cleanup_pending")
                verification.execute(
                    """
                    CREATE TABLE __backup_metadata (
                        metadata_key TEXT PRIMARY KEY,
                        metadata_value TEXT NOT NULL
                    ) WITHOUT ROWID
                    """
                )
                verification.executemany(
                    "INSERT INTO __backup_metadata VALUES (?, ?)",
                    (
                        ("store_name", store_name),
                        ("schema_version", str(schema_version)),
                        ("high_water_json", _json(source_high_water)),
                        ("canonical_witnesses_json", "[]"),
                        ("created_at", created_at.isoformat()),
                    ),
                )
                verification.commit()
                mode = verification.execute('PRAGMA journal_mode=DELETE').fetchone()[0]
                if str(mode).lower() != 'delete':
                    raise SQLiteBackupError('backup_journal_sealing_failed')
                _verify_database(verification, store_name)
            finally:
                verification.close()
            if any(Path(f'{temporary}{suffix}').exists() for suffix in ('-wal','-shm','-journal')):
                raise SQLiteBackupError('backup_journal_sealing_failed')
            sync_file(temporary)
            digest = file_sha256(temporary)
            manifest = BackupManifest(
                store_name=store_name,
                schema_version=schema_version,
                high_water=source_high_water,
                canonical_witnesses=[],
                created_at=created_at,
                file_sha256=digest,
            )
            _write_external_manifest(temporary_manifest, manifest)
            _write_protected_key(
                temporary_key,
                database.protected_encryption_key(purpose=f"backup:{store_name}"),
            )
            os.replace(temporary, destination_path)
            os.replace(temporary_manifest, manifest_path)
            os.replace(temporary_key, key_path)
            apply_private_file_security(destination_path)
            apply_private_file_security(manifest_path)
            apply_private_file_security(key_path)
            sync_directory(destination_path.parent)
            if _pinned_source is None:
                prune_managed_recovery_files(destination_path.parent, now=created_at)
            return manifest
    except (
        PrivateFileSecurityError,
        SQLiteConfigurationError,
        OSError,
        sqlite3.Error,
    ) as error:
        temporary.unlink(missing_ok=True)
        temporary_manifest.unlink(missing_ok=True)
        temporary_key.unlink(missing_ok=True)
        if isinstance(error, SQLiteBackupError):
            raise
        raise SQLiteBackupError("backup publication failed") from error
    except BaseException:
        temporary.unlink(missing_ok=True)
        temporary_manifest.unlink(missing_ok=True)
        temporary_key.unlink(missing_ok=True)
        raise


def verify_backup(
    backup_path: str | Path, *, expected_store: str | None = None
) -> BackupManifest:
    try:
        path = _path_identity(backup_path).path
        manifest_path = _path_identity(_manifest_path(path)).path
        external = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = BackupManifest(
            store_name=str(external["store_name"]),
            schema_version=int(external["schema_version"]),
            high_water=dict(external["high_water"]),
            canonical_witnesses=list(external["canonical_witnesses"]),
            created_at=datetime.fromisoformat(external["created_at"]),
            file_sha256=str(external["file_sha256"]),
        )
        if set(external) != {
            "store_name",
            "schema_version",
            "high_water",
            "canonical_witnesses",
            "created_at",
            "file_sha256",
            "integrity_limitation",
        }:
            raise SQLiteBackupError("external backup manifest is invalid")
        if external["integrity_limitation"] != (
            "SHA-256 detects accidental or uncoordinated changes; it is not authenticity."
        ):
            raise SQLiteBackupError("backup integrity limitation is missing")
        if file_sha256(path) != manifest.file_sha256:
            raise SQLiteBackupError("external backup hash differs")
        if expected_store is not None and manifest.store_name != expected_store:
            raise SQLiteBackupError("backup store type differs")
        connection = open_encrypted_sqlite(
            path,
            _backup_key(path, manifest.store_name),
            read_only=True,
        )
        try:
            _verify_database(connection, manifest.store_name)
            metadata = {
                row["metadata_key"]: row["metadata_value"]
                for row in connection.execute(
                    "SELECT metadata_key, metadata_value FROM __backup_metadata"
                )
            }
            if set(metadata) != {
                "store_name",
                "schema_version",
                "high_water_json",
                "canonical_witnesses_json",
                "created_at",
            }:
                raise SQLiteBackupError("internal backup manifest is invalid")
            if (
                metadata["store_name"] != manifest.store_name
                or connection.execute("PRAGMA user_version").fetchone()[0] != manifest.schema_version
                or int(metadata["schema_version"]) != manifest.schema_version
                or json.loads(metadata["high_water_json"]) != manifest.high_water
                or json.loads(metadata["canonical_witnesses_json"])
                != manifest.canonical_witnesses
                or datetime.fromisoformat(metadata["created_at"])
                != manifest.created_at
                or not _matches_high_water(connection, manifest)
                or manifest.canonical_witnesses
            ):
                raise SQLiteBackupError("backup manifest does not match rows")
            return manifest
        finally:
            connection.close()
    except SQLiteBackupError:
        raise
    except (
        OSError,
        sqlite3.Error,
        SQLiteConfigurationError,
        KeyError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
    ) as error:
        raise SQLiteBackupError("backup verification failed") from error


def restore_backup(
    backup_path: str | Path,
    destination: str | Path,
    *,
    expected_store: str,
    overwrite: bool = False,
    discard_projections_path: str | Path | None = None,
) -> BackupManifest:
    if expected_store == 'auth':
        raise SQLiteBackupError('auth_restore_requires_matched_set')
    if expected_store == 'canonical':
        raise SQLiteBackupError('canonical_restore_requires_reconciliation')
    source_candidate = _path_identity(backup_path).path
    destination_candidate = _path_identity(destination).path
    temporary_candidate = destination_candidate.with_name(
        f".{destination_candidate.name}.{uuid4().hex}.restore.tmp"
    )
    roles: dict[str, str | Path] = {
        "restore_source": source_candidate,
        "restore_source_manifest": _manifest_path(source_candidate),
        "restore_source_key": _key_path(source_candidate),
        "restore_destination": destination_candidate,
        "restore_destination_wal": Path(f"{destination_candidate}-wal"),
        "restore_destination_shm": Path(f"{destination_candidate}-shm"),
        "restore_temporary": temporary_candidate,
    }
    paths = _identity_preflight(**roles)
    source_path = paths["restore_source"]
    destination_path = paths["restore_destination"]
    temporary = paths["restore_temporary"]
    manifest = verify_backup(source_path, expected_store=expected_store)
    destination_database = _destination_database(expected_store, destination_path)
    if destination_path.exists() and not overwrite:
        raise FileExistsError(destination_path)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _exclusive_targets([destination_path]):
            if destination_path.exists() and not overwrite:
                raise FileExistsError(destination_path)
            _stage_verified_file_unlocked(
                source_path, temporary, manifest, destination_database
            )
            _publish_staged_file(temporary, destination_path)
        return manifest
    finally:
        temporary.unlink(missing_ok=True)


def restore_backup_pair(
    canonical_backup: str | Path,
    canonical_destination: str | Path,
    *,
    projections_backup: str | Path | None = None,
    projections_destination: str | Path | None = None,
    overwrite: bool = True,
) -> tuple[BackupManifest, BackupManifest | None]:
    raise SQLiteBackupError("canonical_restore_requires_reconciliation")


@contextmanager
def _exclusive_targets(paths: list[Path]):
    ordered = sorted(set(paths), key=lambda item: os.path.normcase(str(item)))
    try:
        with ExitStack() as stack:
            for path in ordered:
                stack.enter_context(LocalSQLite.exclusive_lifecycle(path))
            for path in ordered:
                _require_exclusive(path)
            yield
    except SQLiteConfigurationError as error:
        raise SQLiteBackupError("restore target is in use") from error


def _replace_canonical_history(connection):
    """Invalidate the pair or rotate the identity of an unpaired restore."""
    from app.persistence.authoritative_pair import invalidate_pair_in

    invalidate_pair_in(connection)
    if not connection.execute('SELECT 1 FROM authoritative_pair').fetchone():
        rotated = connection.execute(
            'UPDATE knowledge_store_identity SET restore_incarnation=lower(hex(randomblob(16))) WHERE singleton=1')
        if rotated.rowcount != 1:
            raise SQLiteBackupError('restore_identity_missing')


def _stage_verified_file_unlocked(
    backup_path: str | Path,
    temporary: Path,
    manifest: BackupManifest,
    destination_database: LocalSQLite | None,
    *, _preserve_pair: bool = False,
) -> None:
    if temporary.exists():
        raise SQLiteBackupError("restore_temporary_exists")
    source_path = _path_identity(backup_path).path
    if destination_database is None:
        raise SQLiteBackupError("restore destination database is unavailable")
    try:
        source = open_encrypted_sqlite(
            source_path,
            _backup_key(source_path, manifest.store_name),
            read_only=True,
        )
        target = destination_database.open_detached(temporary)
        try:
            apply_private_file_security(temporary)
            source.backup(target)
            target.execute("DROP TABLE __backup_metadata")
            target.commit()
            _verify_database(target, manifest.store_name)
            version = target.execute("PRAGMA user_version").fetchone()[0]
            if version != manifest.schema_version or not _matches_high_water(target, manifest):
                raise SQLiteBackupError("restored_rows_differ")
            if manifest.store_name == 'projections':
                _prepare_staged_analysis(target)
                _verify_database(target, manifest.store_name)
            elif manifest.store_name == 'canonical' and not _preserve_pair:
                _replace_canonical_history(target)
                target.commit()
            elif manifest.store_name == 'auth' and not _preserve_pair:
                raise SQLiteBackupError('auth_restore_requires_matched_set')
        finally:
            target.close()
            source.close()
        apply_private_file_security(temporary)
        sync_file(temporary)
    except SQLiteBackupError:
        temporary.unlink(missing_ok=True)
        raise
    except (OSError, sqlite3.Error, MigrationError, PrivateFileSecurityError) as error:
        temporary.unlink(missing_ok=True)
        raise SQLiteBackupError("restore_staging_failed") from error


def _publish_staged_file(temporary: Path, destination: Path) -> None:
    try:
        os.replace(temporary, destination)
        apply_private_file_security(destination)
        sync_file(destination)
        sync_directory(destination.parent)
    except (OSError, PrivateFileSecurityError) as error:
        raise SQLiteBackupError("restore_publication_failed") from error


def _require_exclusive(path: Path) -> None:
    if LocalSQLite.open_connection_count(path):
        raise SQLiteBackupError("restore target has open application connections")
    if any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm")):
        raise SQLiteBackupError("restore target has SQLite sidecars")


def _discard_projection_file_unlocked(target: Path) -> None:
    for candidate in (
        target,
        Path(f"{target}-wal"),
        Path(f"{target}-shm"),
    ):
        candidate.unlink(missing_ok=True)
    sync_directory(target.parent)


def _verify_database(connection: sqlite3.Connection, store_name: str) -> None:
    rows = connection.execute("PRAGMA integrity_check").fetchall()
    if len(rows) != 1 or rows[0][0] != "ok":
        raise SQLiteBackupError("backup integrity verification failed")
    if connection.execute("PRAGMA foreign_key_check").fetchall():
        raise SQLiteBackupError("backup foreign-key verification failed")
    directory = (
        Path(__file__).with_name('auth_sql') if store_name == 'auth' else
        Path(__file__).parents[1] / "analytics" / "sql"
        if store_name == "projections"
        else None
    )
    try:
        catalog = resolve_migration_catalog(connection, directory)
    except MigrationError as error:
        raise SQLiteBackupError("backup migration checksum differs") from error
    ledger = connection.execute(
        "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
    ).fetchall()
    schema_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if store_name == "projections" and schema_version in ANALYTICS_BACKUP_SCHEMA_VERSIONS:
        catalog = catalog[:schema_version]
    if len(ledger) != len(catalog):
        raise SQLiteBackupError("backup migration catalog differs")
    for row, expected in zip(ledger, catalog, strict=True):
        if (
            type(row[0]) is not int
            or row[0] != expected.version
            or row[1] != expected.name
            or row[2] != expected.checksum
        ):
            raise SQLiteBackupError("backup migration checksum differs")
    if schema_version != len(catalog):
        raise SQLiteBackupError("backup migration version differs")
    if store_name == "canonical":
        from app.persistence.contributions import ContributionRepository
        try:
            ContributionRepository.verify_capacity_in(connection)
        except (ValueError, sqlite3.Error) as error:
            raise SQLiteBackupError("backup capacity verification failed") from error
        if connection.execute(
            "SELECT 1 FROM knowledge_seals k WHERE member_count!="
            "(SELECT count(*) FROM knowledge_results WHERE job_id=k.job_id) LIMIT 1"
        ).fetchone():
            raise SQLiteBackupError("backup incomplete knowledge seal")
        if connection.execute("SELECT 1 FROM knowledge_uncommitted_receipts LIMIT 1").fetchone():
            raise SQLiteBackupError("backup uncommitted knowledge receipt")
    if store_name == "projections":
        if schema_version not in ANALYTICS_BACKUP_SCHEMA_VERSIONS and connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name GLOB 'graph_*' OR name GLOB 'analysis_*' "
            "OR name GLOB 'generation_*' OR name IN ('projection_generations','projection_publication_epochs',"
            "'projection_query_metadata','analytics_projections') LIMIT 1"
        ).fetchone():
            raise SQLiteBackupError("backup still contains retired storage")
        try:
            ProjectionsSQLite.verify_capacity_in(connection, allow_legacy_backup=True)
        except (ValueError, sqlite3.Error) as error:
            raise SQLiteBackupError("backup capacity verification failed") from error


def _matches_high_water(connection, manifest):
    if manifest.store_name == "auth":
        from app.persistence.authoritative_backup import auth_high_water
        return auth_high_water(connection) == manifest.high_water
    if manifest.store_name == "projections":
        return _projections_high_water(connection) == manifest.high_water
    if manifest.store_name != "canonical":
        raise SQLiteBackupError("backup store type is unsupported")
    # A backup uses one encoding for the entire manifest. Never mix accounts
    # or carry the legacy digest into a new restore witness.
    legacy = {}
    current = _canonical_high_water(connection, legacy_accounts=legacy)
    return current == manifest.high_water or dict(current, account_identities=legacy) == manifest.high_water


def _canonical_high_water(connection: sqlite3.Connection, *, legacy_accounts=None) -> dict[str, Any]:
    accounts: dict[str, dict[str, Any]] = {}
    for account, revision in connection.execute(
        "SELECT creator_account_id, canonical_revision FROM account_heads ORDER BY creator_account_id"
    ):
        if legacy_accounts is None:
            identity = HistoryAnalyticsSource._untracked_identity(connection, account)
            if identity is None:
                raise SQLiteBackupError("canonical identity is missing")
            digest = identity.content_digest
        else:
            from app.analytics.source_snapshot import stored_content_digests

            digest, legacy = stored_content_digests(connection, account, revision)
            legacy_accounts[account] = {"revision": revision, "content_digest": legacy}
        accounts[account] = {"revision": revision, "content_digest": digest}
    checkpoints = [
        [row[0], row[1], row[2], int(row[3])]
        for row in connection.execute(
            """
            SELECT creator_account_id, agent_installation_id, agent_stream_id,
                   committed_source_seq
            FROM ingest_checkpoints
            ORDER BY creator_account_id, agent_installation_id, agent_stream_id
            """
        )
    ]
    result = {"account_identities": accounts, "stream_checkpoints": checkpoints}
    from app.persistence.contributions import storage_high_water
    knowledge = storage_high_water(connection)
    if knowledge is not None:
        result['knowledge_contributions'] = knowledge
    return result


def _prepare_staged_analysis(connection: sqlite3.Connection) -> None:
    from app.analytics.database import apply_analytics_migration
    from app.analytics.message_analysis.backup import retire_restored_rows

    connection.execute('PRAGMA foreign_keys=ON')
    catalog = resolve_migration_catalog(connection, Path(__file__).parents[1] / 'analytics' / 'sql')
    applied = MigrationRunner._validate_applied(connection, catalog)
    # The oldest supported archive already ran the saved-choice import at 38.
    for migration in catalog:
        if migration.version not in applied:
            apply_analytics_migration(connection, migration)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            retire_restored_rows(connection)
        except ValueError as error:
            raise SQLiteBackupError("analysis restore validation failed") from error


def _projections_high_water(connection: sqlite3.Connection) -> dict[str, Any]:
    if connection.execute("PRAGMA user_version").fetchone()[0] in ANALYTICS_BACKUP_SCHEMA_VERSIONS:
        return _legacy_high_water(connection)

    from app.analytics.message_analysis.backup import analysis_high_water

    identity = connection.execute(
        "SELECT store_id FROM projection_store_identity WHERE singleton=1"
    ).fetchone()
    if identity is None:
        raise SQLiteBackupError("analysis store identity missing")
    return {
        "store_id": identity[0],
        "positions": analysis_high_water(connection),
        "reports": [list(row) for row in connection.execute(
            "SELECT account_ref,canonical_store_id,publication_id,publication_revision,source_revision "
            "FROM nlp_report_state ORDER BY account_ref"
        )],
    }


def _legacy_high_water(connection: sqlite3.Connection) -> dict[str, Any]:
    # Archives through 53 bind these headers in both manifests. No graph,
    # publication or metric is ever admitted into the restored database.
    active: list[dict[str, Any]] = []
    for row in connection.execute(
        """
        SELECT * FROM projection_generations
        WHERE status='active' ORDER BY creator_account_id
        """
    ):
        active.append(
            {
                "account_ref": row["creator_account_id"],
                "canonical_revision": int(row["canonical_revision"]),
                "canonical_content_digest": row["canonical_content_digest"],
                "generation_id": row["generation_id"],
                "intent_id": row["activation_intent_id"],
                "witness_sequence": row["witness_sequence"],
                "projection_digest": row["projection_digest"],
                "graph_digest": row["graph_digest"],
                "pipeline_revision": row["pipeline_revision"],
                "pipeline_config_digest": row["pipeline_config_digest"],
                "pipeline_identity_digest": row["pipeline_identity_digest"],
                "expected_previous_generation_id": row[
                    "expected_active_generation_id"
                ],
                "expected_previous_revision": (
                    None
                    if row["expected_active_revision"] is None
                    else int(row["expected_active_revision"])
                ),
                "publication_epoch": row["publication_epoch"],
                "writer_owner_id": row["owner_id"],
                "writer_owner_pid": int(row["owner_pid"]),
                "writer_process_started_at": row["owner_process_started_at"],
                "writer_instance_nonce": row["owner_instance_nonce"],
                "writer_capability_digest": row["owner_capability_digest"],
            }
        )
    return {
        "active_generations": active,
        "algorithm_metrics_digest": _algorithm_metrics_digest(connection),
    }


def _algorithm_metrics_digest(connection: sqlite3.Connection) -> str:
    records = [
        {
            "generation_id": row["generation_id"],
            "account_ref": row["creator_account_id"],
            "metric_kind": row["metric_kind"],
            "algorithm": row["algorithm"],
            "parameter_hash": row["parameter_hash"],
            "result": json.loads(row["result_json"]),
            "computed_at": row["computed_at"],
            "activation_intent_id": row["activation_intent_id"],
            "witness_sequence": row["witness_sequence"],
            "publication_epoch": row["publication_epoch"],
        }
        for row in connection.execute(
            """
            SELECT * FROM graph_algorithm_metrics
            ORDER BY generation_id, creator_account_id, metric_kind,
                     algorithm, parameter_hash
            """
        )
    ]
    return "sha256:" + hashlib.sha256(_json(records).encode("utf-8")).hexdigest()


def _analysis_pair_matches(canonical, projections: BackupManifest) -> bool:
    from app.analytics.message_analysis.backup import analysis_pair_matches

    if projections.schema_version in ANALYTICS_BACKUP_SCHEMA_VERSIONS:
        # The current authoritative schema has no completed generation witnesses.
        return not projections.high_water["active_generations"]
    return analysis_pair_matches(canonical, projections.high_water["positions"])


def _manifest_path(path: Path) -> Path:
    return path.with_name(path.name + ".manifest.json")


def _key_path(path: Path) -> Path:
    return path.with_name(path.name + _BACKUP_KEY_SUFFIX)


def _write_protected_key(path: Path, payload: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        apply_private_file_security(path)
        sync_file(path)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        path.unlink(missing_ok=True)
        raise


def _backup_key(path: Path, store_name: str) -> bytes:
    try:
        protected_path = _path_identity(_key_path(path)).path
        return unprotect_local_secret(
            protected_path.read_bytes(), purpose=f"backup:{store_name}"
        )
    except (OSError, LocalDataKeyError) as error:
        raise SQLiteBackupError("backup key could not be recovered") from error


def _destination_database(store_name: str, path: Path) -> LocalSQLite:
    if store_name == 'auth':
        return AuthSQLite(path)
    if store_name == "canonical":
        return CanonicalSQLite(path)
    if store_name == "projections":
        return ProjectionsSQLite(path, key_scope=ANALYTICS_PROJECTION_KEY_SCOPE)
    raise SQLiteBackupError("backup store type is unsupported")


def _write_external_manifest(path: Path, manifest: BackupManifest) -> None:
    payload = {
        "store_name": manifest.store_name,
        "schema_version": manifest.schema_version,
        "high_water": manifest.high_water,
        "canonical_witnesses": manifest.canonical_witnesses,
        "created_at": manifest.created_at.isoformat(),
        "file_sha256": manifest.file_sha256,
        "integrity_limitation": (
            "SHA-256 detects accidental or uncoordinated changes; it is not authenticity."
        ),
    }
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        apply_private_file_security(path)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        path.unlink(missing_ok=True)
        raise
    apply_private_file_security(path)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
