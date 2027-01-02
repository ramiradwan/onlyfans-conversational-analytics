"""Bounded cleanup for Product-managed recovery files."""
from __future__ import annotations

import json
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.persistence.private_files import PrivateFileSecurityError, reject_path_aliases
from app.persistence.retention import MANAGED_RECOVERY_MAX_DAYS

_MIGRATION_BACKUP_TIME = re.compile(r"\.(?P<stamp>\d{8}T\d{12}Z)-[0-9a-f]{8}\.bak$")
_SET_ASIDE_STORE = re.compile(
    r"\.(?:projections|analytics-projections)\.sqlite3\.[0-9a-f]{32}\.quarantine(?:-wal|-shm)?"
)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return value.astimezone(timezone.utc)


def managed_recovery_created_at(path: str | Path) -> datetime | None:
    """Return the immutable creation time encoded by a managed recovery cohort."""
    target = Path(path)
    manifest = target.with_name(target.name + ".manifest.json")
    if manifest.is_file():
        try:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            return datetime.fromisoformat(str(payload["created_at"])).astimezone(timezone.utc)
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None
    match = _MIGRATION_BACKUP_TIME.search(target.name)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group("stamp"), "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def managed_recovery_is_current(
    path: str | Path,
    *,
    now: datetime,
    max_age_days: int = MANAGED_RECOVERY_MAX_DAYS,
) -> bool:
    """Return whether a managed recovery cohort remains inside its bounded horizon."""
    if max_age_days <= 0:
        raise ValueError("max_age_days must be positive")
    created_at = managed_recovery_created_at(path)
    if created_at is None:
        return False
    return created_at >= _aware(now) - timedelta(days=max_age_days)


def migration_backups_dir(root: Path, filename: str) -> Path:
    return root / ("projection-backups" if filename == "projections.sqlite3" else "backups")


def prune_replaced_migration_backups(backup: Path) -> None:
    """Remove the earlier backups of the same store for the same migration step, also unfinished ones."""
    step = _MIGRATION_BACKUP_TIME.sub("", backup.name)
    _remove_plain_files(backup.parent, re.compile(
        rf"(?!{re.escape(backup.name)}$){re.escape(step)}\."
        r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{8}\.bak(?:\.tmp(?:-wal|-shm|-journal)?)?"
    ))


def prune_unfinished_migration_backups(directory: Path, store_name: str) -> None:
    """Remove a store's unpublished backups during exclusively owned startup."""
    pattern = re.compile(
        rf"{re.escape(store_name)}\.schema-v(?:0|[1-9][0-9]*)-to-v[1-9][0-9]*\."
        r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{8}\.bak\.tmp(?:-wal|-shm|-journal)?"
    )
    _remove_plain_files(directory, pattern)


def is_set_aside_store(name: str) -> bool:
    return _SET_ASIDE_STORE.fullmatch(name) is not None


def has_set_aside_store(directory: Path) -> bool:
    return any(is_set_aside_store(entry.name) for entry in directory.iterdir())


def remove_set_aside_stores(directory: Path) -> None:
    """Remove unusable inbox and analysis files. They hold message content that nothing reads again."""
    _remove_plain_files(directory, _SET_ASIDE_STORE)


def _remove_plain_files(directory: Path, pattern: re.Pattern[str]) -> None:
    """Remove the matching files. One that is in use stays for the next sweep."""
    try:
        entries = list(reject_path_aliases(directory).iterdir())
    except (OSError, PrivateFileSecurityError):
        return
    for path in entries:
        if not pattern.fullmatch(path.name):
            continue
        try:
            metadata = path.lstat()
            if (stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1
                    and not getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                path.unlink()
        except OSError:
            continue


def prune_managed_recovery_files(
    directory: str | Path,
    *,
    now: datetime,
    max_age_days: int = MANAGED_RECOVERY_MAX_DAYS,
) -> list[Path]:
    """Delete complete managed backup cohorts older than the bounded horizon."""
    if max_age_days <= 0:
        raise ValueError("max_age_days must be positive")
    root = Path(directory)
    if not root.exists():
        return []
    cutoff = _aware(now) - timedelta(days=max_age_days)
    removed: list[Path] = []
    for path in root.iterdir():
        if not path.is_file() or path.name.endswith((".manifest.json", ".key.dpapi")):
            continue
        created_at = managed_recovery_created_at(path)
        if created_at is None or created_at >= cutoff:
            continue
        for member in (
            path,
            path.with_name(path.name + ".manifest.json"),
            path.with_name(path.name + ".key.dpapi"),
        ):
            if member.exists():
                member.unlink()
                removed.append(member)
    return removed
