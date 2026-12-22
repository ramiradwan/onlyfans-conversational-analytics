"""Bounded storage of complete profile data bytes, without release admission."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
from typing import BinaryIO
import uuid

from app.nlp.profiles import (
    AnalysisProfile, Artifact, MAX_SAFE_INTEGER, artifact_closure_digest, canonical_bytes, read_profile,
)
from app.persistence.private_files import (
    apply_private_directory_security, apply_private_file_security,
    reject_path_aliases, sync_directory,
)

DATA_ROLES = frozenset({"weights", "tokenizer", "configuration"})
CHUNK_BYTES = 1024 * 1024
MAX_CLOSURE_DIRECTORIES = 256
MAX_DIRECTORY_FILES = 257
_DIRECTORY_NAME = re.compile(r"(?:[0-9a-f]{64}|\.stage-[0-9a-f]{32})\Z")


class ArtifactStoreError(ValueError):
    """A fixed, text-free storage refusal; not a qualification verdict."""


@dataclass(frozen=True)
class StoreLimits:
    maximum_closure_bytes: int
    maximum_store_bytes: int
    minimum_free_bytes: int

    def __post_init__(self):
        for value in (self.maximum_closure_bytes, self.maximum_store_bytes):
            if type(value) is not int or not 0 < value <= MAX_SAFE_INTEGER:
                raise ArtifactStoreError("artifact_store_limits")
        if (type(self.minimum_free_bytes) is not int
                or not 0 <= self.minimum_free_bytes <= MAX_SAFE_INTEGER):
            raise ArtifactStoreError("artifact_store_limits")


@dataclass(frozen=True)
class AvailableArtifact:
    artifact: Artifact
    path: Path


@dataclass(frozen=True)
class AvailableData:
    """Observed byte availability only; grants no trust or execution authority."""
    profile_sha256: str
    data_closure_sha256: str
    directory: Path
    artifacts: tuple[AvailableArtifact, ...]
    size_bytes: int


def _identity(metadata):
    return metadata.st_dev, metadata.st_ino


def _regular(path: Path):
    reject_path_aliases(path)
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise ArtifactStoreError("artifact_store_file")
    return metadata


def _directory(path: Path):
    reject_path_aliases(path)
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode):
        raise ArtifactStoreError("artifact_store_directory")
    return metadata


def _filename(artifact: Artifact, profile: AnalysisProfile | None = None) -> str:
    from app.nlp.foundry_profile import FoundryQualificationProfile, model_member

    if type(profile) is FoundryQualificationProfile and model_member(artifact):
        return artifact.artifact_id
    # Logical IDs are not filesystem names (including case and Windows devices).
    return hashlib.sha256(artifact.artifact_id.encode("utf-8")).hexdigest() + ".data"


def inventory_stamp(root, profile, closure):
    """Observe membership and file metadata without opening model data."""
    try:
        directory = root / closure
        expected = {_filename(a, profile): a.size_bytes for a in profile.artifacts if a.role in DATA_ROLES}
        expected["artifacts.json"] = None
        identity = _identity(_directory(directory))
        if _names(directory) != set(expected):
            return None
        entries = []
        for name, size in expected.items():
            value = _regular(directory / name)
            if size is not None and value.st_size != size:
                return None
            entries.append((_identity(value), value.st_mtime_ns, value.st_size))
        return identity, entries
    except (OSError, ValueError):
        return None


def _expected(profile: AnalysisProfile):
    from app.nlp.foundry_profile import FoundryQualificationProfile, read_foundry_profile

    if not isinstance(profile, AnalysisProfile):
        raise ArtifactStoreError("artifact_store_profile")
    # Also reject unchecked model_copy updates before any filesystem effects.
    parse = read_foundry_profile if isinstance(profile, FoundryQualificationProfile) else read_profile
    profile = parse(canonical_bytes(profile))
    members = tuple(sorted((asset for asset in profile.artifacts if asset.role in DATA_ROLES),
                           key=lambda asset: asset.artifact_id))
    if not members:
        raise ArtifactStoreError("artifact_store_empty")
    # This is the existing artifact-closure encoding, not a new manifest family.
    encoded = json.dumps([asset.model_dump(mode="json") for asset in members], sort_keys=True,
                         ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    size = len(encoded) + sum(asset.size_bytes for asset in members)
    return profile, members, encoded, size


def _names(directory):
    names = set()
    for path in directory.iterdir():
        if len(names) >= MAX_DIRECTORY_FILES:
            raise ArtifactStoreError("artifact_store_membership")
        names.add(path.name)
    return names


class ArtifactStore:
    """An application-owned, flat store; streams and their lifetime belong to callers.

    Every operation acquires an exclusive create-only lock. A stale lock refuses
    access; this class does not recover locks or delete other staging directories.
    Files are opaque data. No model parser, network transport or loader is used.
    """

    def __init__(self, root: Path, limits: StoreLimits):
        path = Path(root)
        if not path.is_absolute() or ".." in path.parts or not isinstance(limits, StoreLimits):
            raise ArtifactStoreError("artifact_store_root")
        self.root = reject_path_aliases(path)
        self.limits = limits

    def _check_root(self, identity):
        if _identity(_directory(self.root)) != identity:
            raise ArtifactStoreError("artifact_store_root_changed")

    @contextmanager
    def _operation(self, check, ownership=None):
        check()
        reject_path_aliases(self.root)
        try:
            self.root.mkdir(mode=0o700)
            created = True
        except FileExistsError:
            created = False
        # Repairing an existing parent DACL can remove inherited child access.
        # Only a newly created, still-empty root may be initialized here.
        apply_private_directory_security(self.root, repair_permissions=created)
        root_id = _identity(_directory(self.root))
        lock = self.root / ".write.lock"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(lock, flags, 0o600)
        except FileExistsError:
            raise ArtifactStoreError("artifact_store_busy") from None
        lock_id = _identity(os.fstat(descriptor))
        try:
            self._check_root(root_id)
            if _identity(_regular(lock)) != lock_id:
                raise ArtifactStoreError("artifact_store_lock_changed")
            apply_private_file_security(lock)
            if ownership is not None:
                ownership({'event': 'lock', 'root_id': list(root_id), 'lock_id': list(lock_id)})
            yield root_id
        finally:
            os.close(descriptor)
            self._check_root(root_id)
            if _identity(_regular(lock)) != lock_id:
                raise ArtifactStoreError("artifact_store_lock_changed")
            lock.unlink()
            if ownership is not None:
                ownership({'event': 'closed'})

    def _poll(self, check, root_id, *, writing=0):
        check()
        self._check_root(root_id)
        if shutil.disk_usage(self.root).free < self.limits.minimum_free_bytes + writing:
            raise ArtifactStoreError("artifact_store_disk_reserve")

    def _used_bytes(self, check, root_id):
        used, count = 0, 0
        for entry in self.root.iterdir():
            self._poll(check, root_id)
            if entry.name == ".write.lock":
                continue
            count += 1
            if count > MAX_CLOSURE_DIRECTORIES:
                raise ArtifactStoreError("artifact_store_quota")
            if not _DIRECTORY_NAME.fullmatch(entry.name):
                raise ArtifactStoreError("artifact_store_member")
            _directory(entry)
            for name in _names(entry):
                self._poll(check, root_id)
                used += _regular(entry / name).st_size
                if used > self.limits.maximum_store_bytes:
                    raise ArtifactStoreError("artifact_store_quota")
        return used, count

    def _read_file(self, path, expected_size, expected_digest, check, root_id):
        self._poll(check, root_id)
        before = _regular(path)
        if before.st_size != expected_size:
            raise ArtifactStoreError("artifact_store_size")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if _identity(opened) != _identity(before) or _identity(_regular(path)) != _identity(opened):
                raise ArtifactStoreError("artifact_store_file_changed")
            digest, count = hashlib.sha256(), 0
            while True:
                self._poll(check, root_id)
                block = stream.read(min(CHUNK_BYTES, expected_size - count + 1))
                if not block:
                    break
                count += len(block)
                if count > expected_size:
                    raise ArtifactStoreError("artifact_store_size")
                digest.update(block)
            if count != expected_size or digest.hexdigest() != expected_digest:
                raise ArtifactStoreError("artifact_store_hash")
            after = _regular(path)
            if (_identity(after) != _identity(opened) or after.st_size != expected_size
                    or os.fstat(stream.fileno()).st_size != expected_size):
                raise ArtifactStoreError("artifact_store_file_changed")

    def _verify(self, directory, profile, members, encoded, size, check, root_id):
        self._poll(check, root_id)
        directory_id = _identity(_directory(directory))
        expected = {"artifacts.json", *(_filename(asset, profile) for asset in members)}
        if _names(directory) != expected:
            raise ArtifactStoreError("artifact_store_membership")
        self._read_file(directory / "artifacts.json", len(encoded), hashlib.sha256(encoded).hexdigest(), check, root_id)
        for asset in members:
            self._read_file(directory / _filename(asset, profile), asset.size_bytes, asset.sha256, check, root_id)
        self._poll(check, root_id)
        if (_identity(_directory(directory)) != directory_id
                or _names(directory) != expected):
            raise ArtifactStoreError("artifact_store_directory_changed")
        return AvailableData(profile.identity_digest(), artifact_closure_digest(members), directory,
                             tuple(AvailableArtifact(asset, directory / _filename(asset, profile)) for asset in members), size)

    def _write_file(self, path, source, size, digest, owned, stage_id, check, root_id, ownership=None):
        self._poll(check, root_id)
        reject_path_aliases(path)
        if _identity(_directory(path.parent)) != stage_id:
            raise ArtifactStoreError("artifact_store_staging_changed")
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                 | getattr(os, "O_NOFOLLOW", 0))
        descriptor = os.open(path, flags, 0o600)
        owned[path.name] = _identity(os.fstat(descriptor))
        with os.fdopen(descriptor, "wb") as output:
            if ownership is not None:
                ownership({'event': 'member', 'name': path.name, 'identity': list(owned[path.name])})
            if _identity(_regular(path)) != owned[path.name]:
                raise ArtifactStoreError("artifact_store_file_changed")
            apply_private_file_security(path)
            actual, count = hashlib.sha256(), 0
            while count < size:
                self._poll(check, root_id)
                request = min(CHUNK_BYTES, size-count)
                block = source.read(request)
                if type(block) is not bytes or not 0 < len(block) <= request:
                    raise ArtifactStoreError("artifact_store_size")
                self._poll(check, root_id, writing=len(block))
                output.write(block)
                count += len(block)
                actual.update(block)
            self._poll(check, root_id)
            extra = source.read(1)
            if type(extra) is not bytes or extra:
                raise ArtifactStoreError("artifact_store_size")
            if actual.hexdigest() != digest:
                raise ArtifactStoreError("artifact_store_hash")
            output.flush()
            os.fsync(output.fileno())
            if _identity(_regular(path)) != owned[path.name]:
                raise ArtifactStoreError("artifact_store_file_changed")

    def _cleanup(self, stage, identity, owned, root_id):
        self._check_root(root_id)
        # This is deliberately flat and identity-checked, never a recursive delete.
        if stage.parent != self.root or _identity(_directory(stage)) != identity:
            raise ArtifactStoreError("artifact_store_staging_changed")
        for name, expected in owned.items():
            member = stage / name
            if _identity(_regular(member)) != expected:
                raise ArtifactStoreError("artifact_store_staging_changed")
            member.unlink()
        stage.rmdir()  # Unknown entries are preserved and prevent removal.

    def read_configuration(self, profile: AnalysisProfile, artifact_id: str, *, cancellation_check=lambda: None) -> bytes:
        """Read one bounded profile member through verified, retained handles."""
        from app.nlp.retained_artifacts import _directory as hold_directory, _file as hold_file
        profile, members, encoded, size = _expected(profile)
        if size > self.limits.maximum_closure_bytes:
            raise ArtifactStoreError("artifact_store_closure_quota")
        matches = [asset for asset in members if asset.artifact_id == artifact_id]
        if len(matches) != 1 or matches[0].role != 'configuration' or matches[0].size_bytes > 65_536:
            raise ArtifactStoreError('artifact_store_configuration')
        asset = matches[0]
        with self._operation(cancellation_check) as root_id:
            directory = self.root / artifact_closure_digest(members)
            with hold_directory(self.root), hold_directory(directory):
                self._read_file(directory/'artifacts.json', len(encoded), hashlib.sha256(encoded).hexdigest(),
                                cancellation_check, root_id)
                with hold_file(directory/_filename(asset, profile), asset, cancellation_check) as (stream, _):
                    raw = stream.read(asset.size_bytes + 1)
                    if len(raw) != asset.size_bytes or hashlib.sha256(raw).hexdigest() != asset.sha256:
                        raise ArtifactStoreError('artifact_store_hash')
                    self._poll(cancellation_check, root_id)
                    return raw

    def reopen(self, profile: AnalysisProfile, *, cancellation_check: Callable[[], None] = lambda: None) -> AvailableData:
        """Rehash a complete closure; never infer availability from its directory name."""
        profile, members, encoded, size = _expected(profile)
        if size > self.limits.maximum_closure_bytes:
            raise ArtifactStoreError("artifact_store_closure_quota")
        with self._operation(cancellation_check) as root_id:
            self._used_bytes(cancellation_check, root_id)
            return self._verify(self.root / artifact_closure_digest(members), profile, members, encoded, size,
                                cancellation_check, root_id)

    def stage(self, profile: AnalysisProfile, streams: Iterable[tuple[str, BinaryIO]], *,
              cancellation_check: Callable[[], None] = lambda: None, ownership=None) -> AvailableData:
        """Publish all data members or none; existing closures require explicit reopen."""
        from io import BytesIO

        profile, members, encoded, size = _expected(profile)
        if size > self.limits.maximum_closure_bytes:
            raise ArtifactStoreError("artifact_store_closure_quota")
        with self._operation(cancellation_check, ownership) as root_id:
            used, directories = self._used_bytes(cancellation_check, root_id)
            if used + size > self.limits.maximum_store_bytes or directories >= MAX_CLOSURE_DIRECTORIES:
                raise ArtifactStoreError("artifact_store_quota")
            destination = self.root / artifact_closure_digest(members)
            if destination.exists():
                raise ArtifactStoreError("artifact_store_exists")
            self._poll(cancellation_check, root_id, writing=size)
            stage = self.root / (".stage-" + uuid.uuid4().hex)
            stage.mkdir(mode=0o700)
            stage_id, owned = _identity(_directory(stage)), {}
            published = False
            try:
                if ownership is not None:
                    ownership({'event': 'stage', 'name': stage.name, 'identity': list(stage_id)})
                apply_private_directory_security(stage)
                expected = {asset.artifact_id: asset for asset in members}
                seen = set()
                for artifact_id, stream in streams:
                    self._poll(cancellation_check, root_id)
                    if artifact_id not in expected or artifact_id in seen:
                        raise ArtifactStoreError("artifact_store_membership")
                    seen.add(artifact_id)
                    asset = expected[artifact_id]
                    self._write_file(stage / _filename(asset, profile), stream, asset.size_bytes, asset.sha256,
                                     owned, stage_id, cancellation_check, root_id, ownership)
                if seen != set(expected):
                    raise ArtifactStoreError("artifact_store_membership")
                self._write_file(stage / "artifacts.json", BytesIO(encoded), len(encoded), hashlib.sha256(encoded).hexdigest(),
                                 owned, stage_id, cancellation_check, root_id, ownership)
                self._verify(stage, profile, members, encoded, size, cancellation_check, root_id)
                self._poll(cancellation_check, root_id)
                if _identity(_directory(stage)) != stage_id:
                    raise ArtifactStoreError("artifact_store_staging_changed")
                sync_directory(stage)
                if _identity(_directory(stage)) != stage_id:
                    raise ArtifactStoreError("artifact_store_staging_changed")
                if destination.exists():
                    raise ArtifactStoreError("artifact_store_exists")
                os.rename(stage, destination)
                published = True
                sync_directory(self.root)
                return AvailableData(profile.identity_digest(), artifact_closure_digest(members), destination,
                                     tuple(AvailableArtifact(asset, destination / _filename(asset, profile)) for asset in members), size)
            finally:
                if not published:
                    self._cleanup(stage, stage_id, owned, root_id)

    def recover_interrupted(self, journal, *, owner_absent, profile=None):
        """Recover only an externally journaled dead owner's exact flat staging."""
        if not owner_absent() or not isinstance(journal, dict):
            raise ArtifactStoreError('artifact_store_owner_live')
        apply_private_directory_security(self.root, repair_permissions=False)
        if list(_identity(_directory(self.root))) != journal['root_id']:
            raise ArtifactStoreError('artifact_store_root_changed')
        lock = self.root / '.write.lock'
        if lock.exists() and list(_identity(_regular(lock))) != journal['lock_id']:
            raise ArtifactStoreError('artifact_store_lock_changed')
        stage_info = journal.get('stage')
        if stage_info:
            name = stage_info['name']
            removing = stage_info.get('removing', False)
            if not re.fullmatch(r'[a-f0-9]{64}' if removing else r'\.stage-[a-f0-9]{32}', name):
                raise ArtifactStoreError('artifact_store_staging_changed')
            stage = self.root / name
            if stage.exists():
                owned = stage_info['owned']
                present = _names(stage)
                if (list(_identity(_directory(stage))) != stage_info['identity']
                        or not present <= set(owned)):
                    raise ArtifactStoreError('artifact_store_staging_changed')
                from app.nlp.foundry_profile import FoundryQualificationProfile

                allowed_named = set()
                if type(profile) is FoundryQualificationProfile:
                    verified, members, _, _ = _expected(profile)
                    if removing and name != artifact_closure_digest(members):
                        raise ArtifactStoreError('artifact_store_staging_changed')
                    allowed_named = {_filename(asset, verified) for asset in members}
                for member, identity in owned.items():
                    if (member != 'artifacts.json' and member not in allowed_named
                            and not re.fullmatch(r'[a-f0-9]{64}\.data', member)):
                        raise ArtifactStoreError('artifact_store_staging_changed')
                    if member in present and list(_identity(_regular(stage / member))) != identity:
                        raise ArtifactStoreError('artifact_store_staging_changed')
                if not owner_absent():
                    raise ArtifactStoreError('artifact_store_owner_live')
                self._cleanup(stage, tuple(stage_info['identity']),
                              {k: tuple(v) for k, v in owned.items() if k in present}, tuple(journal['root_id']))
        if lock.exists():
            if not owner_absent() or list(_identity(_regular(lock))) != journal['lock_id']:
                raise ArtifactStoreError('artifact_store_lock_changed')
            lock.unlink()
        sync_directory(self.root)

    def remove(self, profile, *, cancellation_check=lambda: None, ownership=None):
        """Delete one verified closure after its owner has fenced all references."""
        profile, members, encoded, size = _expected(profile)
        with self._operation(cancellation_check, ownership) as root_id:
            value = self._verify(self.root / artifact_closure_digest(members), profile, members,
                                 encoded, size, cancellation_check, root_id)
            directory_id = _identity(_directory(value.directory))
            owned = {p.name: _identity(_regular(p)) for p in value.directory.iterdir()}
            if ownership is not None:
                ownership({'event': 'remove', 'name': value.directory.name, 'identity': list(directory_id),
                           'owned': {k: list(v) for k, v in owned.items()}})
            cancellation_check()
            self._cleanup(value.directory, directory_id, owned, root_id)
            sync_directory(self.root)
