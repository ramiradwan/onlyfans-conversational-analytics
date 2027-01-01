"""Verify the published archive before using its metadata for desktop-only staging."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import zipfile


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def stage(directory: Path, config: Path, bindings: Path, policy_url: str, root: Path) -> None:
    env = os.environ
    source = Path(env["PUBLISHED_AGENT_ZIP"])
    released = json.loads((root / "extension/released-package.json").read_bytes())
    version = released["version"]
    require(version == env["PUBLISHED_AGENT_VERSION"] and released["source_revision"] == env["PUBLISHED_AGENT_SOURCE"],
            "published reference changed")
    customer = json.loads(config.read_bytes())
    with source.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == env["PUBLISHED_AGENT_DIGEST"], "wrong archive")
        stream.seek(0)
        with zipfile.ZipFile(stream) as z:
            names = z.namelist()
            require(len(names) == len(set(n.casefold() for n in names)) <= 64
                    and sum(item.file_size for item in z.infolist()) <= 64 * 1024 * 1024, "invalid inventory")
            raw = z.read("build-meta.json")
            meta = json.loads(raw)
            manifest = json.loads(z.read("manifest.json"))
            settings = json.loads(z.read("extension-config.json"))
            require(set(names) == set(meta["outputs"]) | {"build-meta.json"}, "unexpected entry")
            for name, identity in meta["outputs"].items():
                require(identity == "sha256:" + digest(z.read(name)), "published output mismatch")
    require(meta["schema"] == "ofca-extension-build/v4" and meta["determinism_verified"] is True
            and meta["privacy_policy_configured"] is True and meta["target"] == "chrome138"
            and meta["signing_parameters"] and manifest["version"] == version == meta["extension_version"],
            "invalid build identity")
    binding_bytes = bindings.read_bytes()
    document = json.loads(binding_bytes)
    require(document["schema"] in ("ofca-legal-instrument-bindings/v1", "ofca-legal-instrument-bindings/v2"),
            "unsupported published binding schema")
    require(meta["legal_bindings"] == {
        "schema": document["schema"],
        "source_revision": document["legal_repository_revision"],
        "legal_bindings_digest": digest(binding_bytes),
    }, "published bindings differ")
    require(policy_url == document["public_origin"].rstrip("/") + document["instruments"]["privacy_policy"]["public_url"],
            "published privacy policy differs from the bound document")
    require(meta["workspace_hosted_origin"] == customer["hosted_api_origin"]
            and settings["support_channels"] == customer["support_channels"]
            and settings["privacy_policy_url"] == policy_url, "published routes differ")
    manifest["key"] = manifest.get("key", meta.get("development_key"))
    require(manifest["key"] and manifest["key"] == json.loads(
        (root / "extension/manifest.json").read_bytes())["key"], "extension identity changed")
    # Only these two metadata files are ever staged. Never unpack executable code.
    directory.mkdir()
    (directory / "build-meta.json").write_bytes(raw)
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


if __name__ == "__main__":
    stage(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], Path(sys.argv[5]))
