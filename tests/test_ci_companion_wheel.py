import json
import shutil
from pathlib import Path

import pytest

from tools import ci_companion_wheel as wheel


pytestmark = pytest.mark.ci_tier("fast")


def test_changed_crate_source_changes_cache_key(tmp_path):
    crate = tmp_path / "companion-snow"
    shutil.copytree(wheel.CRATE, crate, ignore=shutil.ignore_patterns("target"))
    key = wheel.cache_key(crate)
    (crate / "target").mkdir()
    (crate / "target" / "build-artifact").touch()
    assert wheel.cache_key(crate) == key
    with (crate / "src" / "lib.rs").open("a", encoding="utf-8") as source:
        source.write("\n// Cache key control.\n")
    assert wheel.cache_key(crate) != key


@pytest.mark.parametrize("mismatch", ["source", "wheel", None])
def test_install_rebuilds_an_invalid_cache_and_reuses_an_exact_hit(tmp_path, monkeypatch, mismatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    name = "ofca_native_snow-0.1.0-cp311-cp311-test.whl"
    restored = cache / name
    restored.write_bytes(b"restored wheel")
    manifest = {"key": "different" if mismatch == "source" else "current",
                "wheel": name, "sha256": wheel.sha256(restored)}
    (cache / "wheel.json").write_text(json.dumps(manifest), encoding="utf-8")
    if mismatch == "wheel":
        restored.write_bytes(b"changed contents")

    builds = []

    def build(crate, stage):
        builds.append(crate)
        result = stage / name
        result.write_bytes(b"rebuilt wheel")
        return result

    installed = []
    monkeypatch.setattr(wheel, "build_wheel", build)
    monkeypatch.setattr(wheel, "install_requirements", lambda root, stage, path: installed.append(path.read_bytes()))
    assert wheel.install(tmp_path, cache, "current") is (mismatch is not None)
    assert builds == ([tmp_path / "native/companion-snow"] if mismatch else [])
    assert installed == ([b"rebuilt wheel"] if mismatch else [b"restored wheel"])
    assert wheel.verified_wheel(cache, "current") == restored


def test_install_uses_wheel_path_and_preserves_fixed_sqlcipher_source(tmp_path, monkeypatch):
    stage = tmp_path / "test install"
    stage.mkdir()
    cached = tmp_path / "cache with spaces" / "ofca_native_snow-0.1.0-cp311-cp311-test.whl"
    wheelhouse = tmp_path / "sqlcipher wheelhouse"
    monkeypatch.setenv("SQLCIPHER_WHEELHOUSE", str(wheelhouse))
    commands = []
    monkeypatch.setattr(wheel.subprocess, "run", lambda command, *, check: commands.append(command))
    wheel.install_requirements(wheel.ROOT, stage, cached)
    provided = (stage / "requirements.txt").read_text(encoding="utf-8")
    original = (wheel.ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert provided == original.replace("./native/companion-snow", f"ofca-native-snow @ {cached.as_uri()}")
    assert (stage / "requirements-dev.txt").read_bytes() == (wheel.ROOT / "requirements-dev.txt").read_bytes()
    assert Path(commands[0][commands[0].index("-r") + 1]) == stage / "requirements-dev.txt"
    assert commands[0][-2:] == ["--find-links", str(wheelhouse)]
