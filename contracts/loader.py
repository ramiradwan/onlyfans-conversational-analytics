"""Offline integrity and trust loading for the vendored contract snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Any


class ContractsIntegrityError(RuntimeError):
    """Raised when the immutable contract snapshot cannot be trusted."""


SNAPSHOT_ARCHIVE = "snapshot.zip"
SNAPSHOT_SHA256 = "d560d8beea4373c71e99072806ea68c0f34e0c78646b498a1df2ec8dad273d30"
_MANIFEST = "manifest.json"
_PIN = "consumer-pin.json"
_APPROVED_SOURCE_REPOSITORY = "ramiradwan/creator-platform-contracts"
_APPROVED_SOURCE_COMMIT = "44e0b486a01057034eb7e9f8788c1a4659757469"
_APPROVED_SOURCE_TREE = "9a1cb133e231334706ffad8b2d08c03ae9c98542"
_APPROVED_SOURCE_MANIFEST_SHA256 = "750d74c4d2d8cf3887e49de0da29640607f812c67dbc784dcf4f07a44267c5f6"
_TEXT_ANALYSIS_EXPORT = "text-analysis-authority-v1"
_TEXT_ANALYSIS_VECTOR_SHA256 = "ac16c215514ed99d6c85a9189494b377a945c7a7a765896a4acbc7417d9ee50a"
_TEXT_ANALYSIS_TRUST_SHA256 = "c1020fc2fb8faf2e42d3a3e204452a420ac4c0badc37a22f9217f37f82f8ab7b"
_TEXT_ANALYSIS_VECTOR_PROFILE = "urn:bridge-clean:text-analysis-authority-vectors:v1"
_TEXT_ANALYSIS_GENERATOR_VERSION = "1.0.1"
_UNSIGNED_VECTOR_EXPORTS = {
    "complimentary-onboarding-activation-v2",
    "text-analysis-license-reissue-response-conformance-v1",
}
_ADDITIONAL_VECTOR_PINS = {
    "complimentary-onboarding-activation-v2": {
        "sha256": "ac40ba0edeef98847bdc63485b7df144d4b64db91abd17cc85af724df4fa85bd",
        "profile": "urn:bridge-clean:complimentary-onboarding-activation-vectors:v2",
        "trust_sha256": None,
    },
    "text-analysis-license-reissue-v1": {
        "sha256": "680455193f7ced9e6649da05dabfcf6941de876361cf7cac21511f36c356d50d",
        "profile": "urn:bridge-clean:text-analysis-license-reissue-vectors:v1",
        "trust_sha256": "689235cbef993628fe8e8921533f264f199c72020eb11603b1ec71199b58397b",
    },
    "text-analysis-license-reissue-v2": {
        "sha256": "b8d059dcdfedebad1da79eb649970b4cb28abd474b80eb3b731cf586032d0e80",
        "profile": "urn:bridge-clean:text-analysis-license-reissue-vectors:v2",
        "trust_sha256": "689235cbef993628fe8e8921533f264f199c72020eb11603b1ec71199b58397b",
    },
    "text-analysis-license-reissue-response-conformance-v1": {
        "sha256": "caefdad92b2ef29058b2bb9876b28df16756280658e5010ca9725af55a1b08c5",
        "profile": "urn:bridge-clean:text-analysis-license-reissue-response-conformance:v1",
        "trust_sha256": None,
    },
}
_REISSUE_POLICY = {
    "export": "text-analysis-license-reissue-v2",
    "path": "catalog/text-analysis-license-reissue-response-qualification-policy-v1.json",
    "sha256": "58d266fcee4f987091b67ee3adf6e517531606a226d35b75c5870b748908e504",
}
_MANIFEST_KEYS = {
    "content_digest",
    "export_set",
    "files",
    "manifest_version",
    "profiles",
}
_PIN_KEYS = {
    "aggregate_bundle_sha256",
    "consumer_pin_version",
    "contract_manifest_path",
    "contract_manifest_sha256",
    "export_set",
    "generator_versions",
    "supported_profiles",
    "trust_sets",
    "vector_manifests",
    "conformance_manifests",
    "qualification_policies",
    "source_repository",
    "source_commit",
    "source_tree",
    "source_contract_manifest_path",
    "source_contract_manifest_sha256",
}


def _contracts_root(root: Path | None = None) -> Path:
    return (root or Path(__file__).resolve().parent).resolve()


def _read_json(path: Path | zipfile.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContractsIntegrityError(f"cannot load {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise ContractsIntegrityError(f"{path.name} must contain a JSON object")
    return value


def _sha256(path: Path | zipfile.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _aggregate_digest(entries: list[dict[str, Any]]) -> str:
    """Return the deterministic aggregate digest for manifest-listed bytes."""

    material = b"".join(
        entry["path"].encode("utf-8")
        + b"\0"
        + entry["sha256"].encode("ascii")
        + b"\n"
        for entry in entries
    )
    return hashlib.sha256(material).hexdigest()


def _valid_relative_path(value: str) -> bool:
    pure = PurePosixPath(value)
    return (
        bool(value)
        and "\\" not in value
        and not pure.is_absolute()
        and pure.as_posix() == value
        and all(part not in {"", ".", ".."} for part in pure.parts)
    )


def _files_below(folder: Path | str, relative: str) -> Iterator[str]:
    """Paths of the files below a folder, from one listing per folder. Links to folders are not followed."""
    with os.scandir(folder) as entries:
        for entry in entries:
            path = f"{relative}/{entry.name}"
            if entry.is_dir(follow_symlinks=False):
                yield from _files_below(entry.path, path)
            elif entry.is_file():
                yield path


def _packaged(root: Path) -> bool:
    return bool(getattr(sys, "frozen", False)) or os.path.lexists(root / SNAPSHOT_ARCHIVE)


def _identity(info: os.stat_result) -> tuple[int, ...]:
    if not stat.S_ISREG(info.st_mode):
        raise ContractsIntegrityError("contract archive is not a regular file")
    # On Windows 3.13, stat and fstat may report different meanings for ctime.
    created = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, created


@contextmanager
def _open_archive(
    root: Path, checked: tuple[int, ...] | None = None,
) -> Iterator[zipfile.ZipFile]:
    """Check the container and read its members from the same open file."""
    path = root / SNAPSHOT_ARCHIVE
    try:
        if root.resolve() != root or path.resolve() != path:
            raise ContractsIntegrityError("contract archive path changed")
        before = _identity(path.lstat())
        if checked is not None and before != checked:
            raise ContractsIntegrityError("contract archive changed after the check")
        with path.open("rb") as file:
            if _identity(os.fstat(file.fileno())) != before:
                raise ContractsIntegrityError("contract archive changed before the check")
            # A full check always pins the entire container. Later reads check
            # the same file identity and verify the requested member again.
            if checked is None:
                if hashlib.file_digest(file, "sha256").hexdigest() != SNAPSHOT_SHA256:
                    raise ContractsIntegrityError("contract archive digest mismatch")
                file.seek(0)
            with zipfile.ZipFile(file) as archive:
                yield archive
            if _identity(os.fstat(file.fileno())) != before:
                raise ContractsIntegrityError("contract archive changed during the check")
        if _identity(path.lstat()) != before or path.resolve() != path:
            raise ContractsIntegrityError("contract archive changed during the check")
    except (OSError, zipfile.BadZipFile, EOFError, NotImplementedError) as exc:
        raise ContractsIntegrityError("cannot read contract archive") from exc


def _member_bytes(
    archive: zipfile.ZipFile, member: zipfile.ZipInfo, entry: dict[str, Any],
) -> bytes:
    relative = entry["path"]
    if (member.filename != relative or member.orig_filename != relative or member.is_dir()
            or member.compress_type != zipfile.ZIP_STORED
            or member.compress_size != entry["size"] or member.file_size != entry["size"]
            or stat.S_IFMT(member.external_attr >> 16) not in {0, stat.S_IFREG}):
        raise ContractsIntegrityError(f"invalid contract archive member: {relative}")
    return archive.read(member)


def verify_manifest(root: Path | None = None) -> dict[str, Any]:
    """Verify every manifest-listed byte and return the manifest.

    The manifest is deliberately excluded from its own entries so it can be
    generated deterministically. Paths are confined below the contract root.
    """

    contract_root = _contracts_root(root)
    if _packaged(contract_root):
        with _open_archive(contract_root) as archive:
            return _verify_manifest(contract_root, archive)
    return _verify_manifest(contract_root)


def _loose_file(contract_root: Path, relative: str, folders: dict[Path, Path]) -> Path:
    candidate = contract_root / relative
    # A path leaves the root only through a link: its folder is resolved before the
    # first and after the last file, the file itself only if it is a link.
    folder = folders.get(candidate.parent)
    if folder is None:
        folder = folders[candidate.parent] = candidate.parent.resolve()
    candidate = folder / candidate.name
    try:
        mode = candidate.lstat().st_mode
        if stat.S_ISLNK(mode):
            candidate = candidate.resolve()
            mode = candidate.lstat().st_mode
    except OSError:
        mode = 0
    try:
        candidate.relative_to(contract_root)
    except ValueError as exc:
        raise ContractsIntegrityError(f"manifest path escapes contracts: {relative}") from exc
    if not stat.S_ISREG(mode):
        raise ContractsIntegrityError(f"missing vendored file: {relative}")
    return candidate


def _verify_manifest(
    contract_root: Path, archive: zipfile.ZipFile | None = None,
    documents: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    manifest = _read_json(contract_root / _MANIFEST)
    if set(manifest) != _MANIFEST_KEYS or manifest.get("manifest_version") != 2:
        raise ContractsIntegrityError("manifest.json has an invalid envelope")
    entries = manifest.get("files")
    export_set = manifest.get("export_set")
    profiles = manifest.get("profiles")
    if (
        not isinstance(entries, list)
        or not entries
        or not isinstance(export_set, list)
        or not export_set
        or not all(isinstance(item, str) and item for item in export_set)
        or not isinstance(profiles, list)
        or not all(isinstance(item, str) and item for item in profiles)
    ):
        raise ContractsIntegrityError("manifest.json has an invalid selection")
    seen: set[str] = set()
    folders: dict[Path, Path] = {}
    members = archive.infolist() if archive is not None else []
    if archive is not None and len(members) != len(entries):
        raise ContractsIntegrityError("contract archive inventory does not match manifest")
    for index, entry in enumerate(entries):
        if (
            not isinstance(entry, dict)
            or set(entry) != {"path", "sha256", "size"}
            or not isinstance(entry.get("path"), str)
            or not _valid_relative_path(entry["path"])
            or not isinstance(entry.get("sha256"), str)
            or len(entry["sha256"]) != 64
            or any(char not in "0123456789abcdef" for char in entry["sha256"])
            or not isinstance(entry.get("size"), int)
            or isinstance(entry["size"], bool)
            or entry["size"] < 0
        ):
            raise ContractsIntegrityError("manifest contains an invalid file entry")
        relative = entry["path"]
        if relative in seen:
            raise ContractsIntegrityError(f"duplicate manifest entry: {relative}")
        seen.add(relative)
        if archive is not None:
            data = _member_bytes(archive, members[index], entry)
            digest = hashlib.sha256(data).hexdigest()
            size = len(data)
            # Setup reads hundreds of these small documents. Reuse this check's bytes
            # without keeping the archive open or retaining the large fixture payloads.
            if documents is not None and relative.startswith(("schemas/", "profiles/")):
                documents[relative] = data
        else:
            candidate = _loose_file(contract_root, relative, folders)
            with candidate.open("rb", buffering=0) as file:
                digest = hashlib.sha256(file.readall()).hexdigest()
                size = os.fstat(file.fileno()).st_size
        if digest != entry["sha256"]:
            raise ContractsIntegrityError(f"digest mismatch: {relative}")
        # A loose path can lead to another file than the one that was read.
        if size != entry["size"] or (archive is None and candidate.stat().st_size != entry["size"]):
            raise ContractsIntegrityError(f"size mismatch: {relative}")
    for folder, resolved in folders.items():
        if folder.resolve() != resolved:
            raise ContractsIntegrityError(f"contract folder changed during the check: {folder.name}")
    if [entry["path"] for entry in entries] != sorted(seen):
        raise ContractsIntegrityError("manifest paths are not sorted")
    for selected in export_set:
        selected_root = contract_root / selected
        if archive is None:
            if not selected_root.is_dir():
                raise ContractsIntegrityError(f"selected export is missing: {selected}")
            actual = set(_files_below(selected_root, selected))
        else:
            if os.path.lexists(selected_root):
                raise ContractsIntegrityError(f"loose export beside contract archive: {selected}")
            prefix = selected + "/"
            actual = {item.filename for item in members if item.filename.startswith(prefix)}
            if not actual:
                raise ContractsIntegrityError(f"selected export is missing: {selected}")
        expected = {path for path in seen if path == selected or path.startswith(f"{selected}/")}
        if actual != expected:
            difference = sorted(actual ^ expected)
            raise ContractsIntegrityError(
                f"selected export does not match manifest: {difference[0]}"
            )
    if manifest.get("content_digest") != _aggregate_digest(entries):
        raise ContractsIntegrityError("aggregate bundle digest mismatch")
    return manifest


def verify_snapshot_integrity(root: Path | None = None) -> dict[str, Any]:
    """Verify the selected export plus its independent public consumer pin."""

    return check_snapshot(root).manifest


def check_snapshot(root: Path | None = None) -> VerifiedSnapshot:
    """Check once independently of any shared scope and close all files before returning."""
    contract_root = _contracts_root(root)
    if not _packaged(contract_root):
        manifest = _verify_manifest(contract_root)
        _verify_pin(contract_root, manifest, contract_root)
        return VerifiedSnapshot(contract_root, manifest)
    documents: dict[str, bytes] = {}
    with _open_archive(contract_root) as archive:
        manifest = _verify_manifest(contract_root, archive, documents)
        _verify_pin(contract_root, manifest, zipfile.Path(archive))
        return VerifiedSnapshot(contract_root, manifest, documents)


def _verify_pin(contract_root: Path, manifest: dict[str, Any], payload_root: Path | zipfile.Path) -> None:
    pin = _read_json(contract_root / _PIN)
    if set(pin) != _PIN_KEYS or pin.get("consumer_pin_version") != 4:
        raise ContractsIntegrityError("consumer pin has an invalid envelope")
    manifest_path = contract_root / _MANIFEST
    if pin["contract_manifest_path"] != _MANIFEST or pin["contract_manifest_sha256"] != _sha256(manifest_path):
        raise ContractsIntegrityError("consumer pin does not match contract manifest")
    if pin["supported_profiles"] != manifest["profiles"]:
        raise ContractsIntegrityError("consumer pin does not match supported profiles")
    if pin["export_set"] != manifest["export_set"]:
        raise ContractsIntegrityError("consumer pin does not match export set")
    if pin["aggregate_bundle_sha256"] != manifest["content_digest"]:
        raise ContractsIntegrityError("consumer pin does not match aggregate bundle")
    listed = {entry["path"]: entry for entry in manifest["files"]}
    exports = set(manifest["export_set"])
    if (
        pin.get("source_repository") != _APPROVED_SOURCE_REPOSITORY
        or pin.get("source_commit") != _APPROVED_SOURCE_COMMIT
        or pin.get("source_tree") != _APPROVED_SOURCE_TREE
        or pin.get("source_contract_manifest_sha256") != _APPROVED_SOURCE_MANIFEST_SHA256
    ):
        raise ContractsIntegrityError("consumer pin source provenance drifted")
    source_manifest_relative = pin.get("source_contract_manifest_path")
    if not isinstance(source_manifest_relative, str) or not _valid_relative_path(source_manifest_relative):
        raise ContractsIntegrityError("consumer pin has an invalid source contract manifest path")
    source_manifest_entry = listed.get(source_manifest_relative)
    if (
        source_manifest_entry is None
        or source_manifest_entry["sha256"] != _APPROVED_SOURCE_MANIFEST_SHA256
        or _sha256(payload_root / source_manifest_relative) != _APPROVED_SOURCE_MANIFEST_SHA256
    ):
        raise ContractsIntegrityError("consumer pin does not match source contract manifest")
    source_contract_manifest = _read_json(payload_root / source_manifest_relative)
    if set(source_contract_manifest) != {"files", "manifest_version", "profiles"}:
        raise ContractsIntegrityError("source contract manifest has an invalid envelope")
    if source_contract_manifest.get("manifest_version") != 1:
        raise ContractsIntegrityError("source contract manifest has an invalid version")
    if source_contract_manifest.get("profiles") + [
        "urn:bridge-clean:capability-permit-v1",
        "urn:bridge-clean:capability-permit-consumption-policy:v1",
    ] != manifest["profiles"]:
        raise ContractsIntegrityError("source contract manifest profiles do not match product profiles")
    for source_entry in source_contract_manifest.get("files", []):
        if not isinstance(source_entry, dict) or set(source_entry) != {"path", "sha256", "size"}:
            raise ContractsIntegrityError("source contract manifest contains an invalid file entry")
        product_entry = listed.get(source_entry.get("path"))
        if product_entry != source_entry:
            raise ContractsIntegrityError("vendored published contract does not match source manifest")

    def verify_artifact_collection(value: Any, label: str) -> dict[str, dict[str, str]]:
        if not isinstance(value, list):
            raise ContractsIntegrityError(f"consumer pin has invalid {label} collection")
        records: dict[str, dict[str, str]] = {}
        for item in value:
            if (
                not isinstance(item, dict)
                or set(item) != {"export", "path", "sha256"}
                or not all(isinstance(item.get(key), str) for key in item)
                or item["export"] not in exports
                or item["export"] in records
                or not _valid_relative_path(item["path"])
                or len(item["sha256"]) != 64
                or any(char not in "0123456789abcdef" for char in item["sha256"])
            ):
                raise ContractsIntegrityError(f"consumer pin has invalid {label} collection")
            entry = listed.get(item["path"])
            if (
                entry is None
                or not item["path"].startswith(f"{item['export']}/")
                or item["sha256"] != entry["sha256"]
                or item["sha256"] != _sha256(payload_root / item["path"])
            ):
                raise ContractsIntegrityError(f"consumer pin does not match {label}")
            records[item["export"]] = item
        return records

    vector_manifests = verify_artifact_collection(pin.get("vector_manifests"), "vector manifests")
    trust_sets = verify_artifact_collection(pin.get("trust_sets"), "trust sets")
    conformance_manifests = verify_artifact_collection(
        pin.get("conformance_manifests"), "conformance manifests"
    )
    if not _ADDITIONAL_VECTOR_PINS.keys() <= vector_manifests.keys():
        raise ContractsIntegrityError("additional fixture vector pins are missing")
    if (_UNSIGNED_VECTOR_EXPORTS & trust_sets.keys()
            or set(vector_manifests) - _UNSIGNED_VECTOR_EXPORTS != set(trust_sets)):
        raise ContractsIntegrityError("consumer pin artifact exports do not match")
    for export, item in conformance_manifests.items():
        vector_manifest = _read_json(payload_root / item["path"])
        files = vector_manifest.get("files")
        if not isinstance(files, list):
            raise ContractsIntegrityError("conformance manifest has an invalid file inventory")
        for entry in files:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"path", "sha256", "size"}
                or not isinstance(entry.get("path"), str)
                or not _valid_relative_path(entry["path"])
            ):
                raise ContractsIntegrityError("conformance manifest has an invalid file entry")
            bundled_path = f"{export}/{entry['path']}"
            product_entry = listed.get(bundled_path)
            if product_entry != {
                "path": bundled_path,
                "sha256": entry.get("sha256"),
                "size": entry.get("size"),
            }:
                raise ContractsIntegrityError("conformance manifest does not match bundled vectors")
    if pin.get("qualification_policies") != [_REISSUE_POLICY]:
        raise ContractsIntegrityError("response qualification policy pin is missing or drifted")
    policy_path = _REISSUE_POLICY["path"]
    if (listed.get(policy_path, {}).get("sha256") != _REISSUE_POLICY["sha256"]
            or _sha256(payload_root / policy_path) != _REISSUE_POLICY["sha256"]):
        raise ContractsIntegrityError("response qualification policy bytes drifted")
    policy = _read_json(payload_root / policy_path)
    components = policy["current_components"]
    for component in [*components, policy["superseded_response"]]:
        relative = component["path"].removeprefix("test-vectors/")
        family_relative = component["family_manifest_path"].removeprefix("test-vectors/")
        family = family_relative.split("/", 1)[0]
        family_pin = conformance_manifests.get(family)
        if (family_pin is None or family_pin["path"] != family_relative
                or family_pin["sha256"] != component["family_manifest_sha256"]
                or listed.get(relative) != {
                    "path": relative, "sha256": component["sha256"],
                    "size": component["size"],
                }):
            raise ContractsIntegrityError("response qualification component binding drifted")
        cases = json.loads((payload_root / relative).read_text(encoding="utf-8"))
        if not isinstance(cases, list) or len(cases) != component["case_count"]:
            raise ContractsIntegrityError("response qualification component count drifted")
    generator_versions = pin.get("generator_versions")
    if not isinstance(generator_versions, list):
        raise ContractsIntegrityError("consumer pin has invalid generator versions")
    versions: dict[str, str] = {}
    for item in generator_versions:
        if (
            not isinstance(item, dict)
            or set(item) != {"export", "version"}
            or not isinstance(item.get("export"), str)
            or not isinstance(item.get("version"), str)
            or item["export"] not in vector_manifests
            or item["export"] in versions
        ):
            raise ContractsIntegrityError("consumer pin has invalid generator versions")
        versions[item["export"]] = item["version"]
    if set(versions) != set(vector_manifests):
        raise ContractsIntegrityError("consumer pin generator exports do not match")
    if _TEXT_ANALYSIS_EXPORT not in vector_manifests:
        raise ContractsIntegrityError("text-analysis authority pins are missing")
    for export, item in vector_manifests.items():
        vector_manifest = _read_json(payload_root / item["path"])
        if export == _TEXT_ANALYSIS_EXPORT:
            expected_vector = {
                "export": export, "path": f"{export}/manifest.json",
                "sha256": _TEXT_ANALYSIS_VECTOR_SHA256,
            }
            expected_trust = {
                "export": export, "path": f"{export}/trust-set.json",
                "sha256": _TEXT_ANALYSIS_TRUST_SHA256,
            }
            if (item != expected_vector or conformance_manifests.get(export) != expected_vector
                    or trust_sets.get(export) != expected_trust
                    or versions[export] != _TEXT_ANALYSIS_GENERATOR_VERSION
                    or vector_manifest.get("profile") != _TEXT_ANALYSIS_VECTOR_PROFILE
                    or vector_manifest.get("production_usable") is not False):
                raise ContractsIntegrityError("text-analysis authority pins drifted")
        elif export in _ADDITIONAL_VECTOR_PINS:
            expected = _ADDITIONAL_VECTOR_PINS[export]
            expected_vector = {
                "export": export, "path": f"{export}/manifest.json",
                "sha256": expected["sha256"],
            }
            expected_trust = None if expected["trust_sha256"] is None else {
                "export": export, "path": f"{export}/trust-set.json",
                "sha256": expected["trust_sha256"],
            }
            if (item != expected_vector or conformance_manifests.get(export) != expected_vector
                    or trust_sets.get(export) != expected_trust
                    or versions[export] != "1.0.0"
                    or vector_manifest.get("profile") != expected["profile"]
                    or vector_manifest.get("production_usable") is not False):
                raise ContractsIntegrityError("additional fixture vector pins drifted")
        elif vector_manifest.get("profile") not in manifest["profiles"]:
            raise ContractsIntegrityError("vector manifest profile is not supported")
        if versions[export] != vector_manifest.get("generator_version"):
            raise ContractsIntegrityError("consumer pin does not match generator version")


class VerifiedSnapshot:
    """The contract files as one full check found them.

    A read returns only bytes that match the digest and size that check
    verified, and reads each file once. Files are named from the verified
    manifest, never from the folder.
    """

    def __init__(
        self, root: Path, manifest: dict[str, Any], documents: dict[str, bytes] | None = None,
    ) -> None:
        self.root = root
        self.manifest = manifest
        self._entries = {entry["path"]: entry for entry in manifest["files"]}
        self._archive = _identity((root / SNAPSHOT_ARCHIVE).lstat()) if documents is not None else None
        self._documents = documents if documents is not None else {}
        self._verified: dict[str, bytes] = {}

    def paths(self, prefix: str = "", suffix: str = "") -> list[str]:
        """Return the verified relative paths with this prefix and suffix, sorted."""

        return [path for path in self._entries if path.startswith(prefix) and path.endswith(suffix)]

    def read_bytes(self, relative: str) -> bytes:
        if relative in self._verified:
            return self._verified[relative]
        # Check for a replacement between full verification and first use.
        if relative in self._documents:
            try:
                if _identity((self.root / SNAPSHOT_ARCHIVE).lstat()) != self._archive:
                    raise ContractsIntegrityError("contract archive changed after the check")
            except OSError as exc:
                raise ContractsIntegrityError("cannot read contract archive") from exc
            data = self._documents[relative]
        else:
            data = self.read_current_bytes(relative)
        self._verified[relative] = data
        return data

    def read_current_bytes(self, relative: str) -> bytes:
        """Read a file again and check it against the original manifest."""
        entry = self._entries.get(relative)
        if entry is None:
            raise ContractsIntegrityError(f"not a vendored file: {relative}")
        try:
            if self._archive is not None:
                with _open_archive(self.root, self._archive) as archive:
                    data = _member_bytes(archive, archive.getinfo(relative), entry)
            else:
                data = (self.root / relative).read_bytes()
        except (OSError, KeyError) as exc:
            raise ContractsIntegrityError(f"missing vendored file: {relative}") from exc
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ContractsIntegrityError(f"digest mismatch: {relative}")
        return data

    def read_json(self, relative: str) -> Any:
        return json.loads(self.read_bytes(relative))


class _SharedCheck:
    def __init__(self) -> None:
        self.open = True
        self.snapshots: dict[Path, VerifiedSnapshot] = {}


_shared_check: ContextVar[_SharedCheck | None] = ContextVar("contract_snapshot_shared_check", default=None)


@contextmanager
def one_snapshot_check() -> Iterator[None]:
    """Share one full check per contract root among the calls made inside this block.

    The share ends with the block, also for a context copied while it was open.
    """

    current = _shared_check.get()
    if current is not None and current.open:
        yield
        return
    shared = _SharedCheck()
    token = _shared_check.set(shared)
    try:
        yield
    finally:
        shared.open = False
        shared.snapshots.clear()
        _shared_check.reset(token)


def verified_snapshot(root: Path | None = None) -> VerifiedSnapshot:
    """Run the full check and return its files for verified reads.

    Inside one_snapshot_check the first call checks and later calls reuse it.
    """

    contract_root = _contracts_root(root)
    shared = _shared_check.get()
    if shared is None or not shared.open:
        return check_snapshot(contract_root)
    snapshot = shared.snapshots.get(contract_root)
    if snapshot is None:
        snapshot = check_snapshot(contract_root)
        shared.snapshots[contract_root] = snapshot
    return snapshot


def load_trust_set(path: str | os.PathLike[str], *, environment: str = "production") -> dict[str, Any]:
    """Load a pinned trust set, refusing non-production material in production."""

    snapshot = verified_snapshot()
    candidate = snapshot.root / Path(path)
    try:
        relative = candidate.relative_to(snapshot.root).as_posix()
    except ValueError as exc:
        raise ContractsIntegrityError(f"trust-set path escapes contracts: {path}") from exc
    if candidate.name != "trust-set.json":
        raise ContractsIntegrityError(f"not a trust set: {path}")
    trust_set = snapshot.read_json(relative)
    if not isinstance(trust_set, dict):
        raise ContractsIntegrityError(f"invalid trust set shape: {path}")
    if environment != "development" and trust_set.get("production_usable") is not True:
        raise ContractsIntegrityError(f"trust set is not production usable: {path}")
    if not isinstance(trust_set.get("profile"), str) or not isinstance(trust_set.get("keys"), list):
        raise ContractsIntegrityError(f"invalid trust set shape: {path}")
    return trust_set
