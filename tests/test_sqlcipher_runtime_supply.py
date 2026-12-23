"""Contract tests for the reproducible fixed SQLCipher Windows supply path."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib
from types import ModuleType

import pytest

from app.persistence.sqlcipher_runtime import (
    MINIMUM_SQLCIPHER,
    MINIMUM_SQLITE,
    _cipher_integrity_result,
    _version_tuple,
    qualification_report,
)

pytestmark = [pytest.mark.ci_tier('fast'), pytest.mark.windows_compat]


ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "packaging" / "sqlcipher" / "fixed-runtime-sources.json"


@pytest.fixture
def wheel_builder() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "fixed_wheel_builder", SOURCES.with_name("build-fixed-wheel.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_native_notices_survive_build_cleanup_and_match_provenance(
    wheel_builder: ModuleType, tmp_path: Path
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    with TemporaryDirectory(dir=tmp_path) as directory:
        build = Path(directory)
        files = {
            "binding/LICENSE": "Binding license\n",
            "cipher/LICENSE.md": "SQLCipher license\n",
            "cipher/LICENSE.txt": "SQLCipher license\n",
            "cipher/SQLITE_LICENSE.md": "SQLite notice\n",
            "installed/share/openssl/copyright": "OpenSSL license\n",
        }
        for relative, contents in files.items():
            source = build / relative
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(contents, encoding="utf-8")
        notices = tmp_path / "THIRD_PARTY_NOTICES.md"
        notices.write_text("\n".join(files.values()), encoding="utf-8")
        retained = wheel_builder._retain_runtime_licenses(
            binding=build / "binding", cipher=build / "cipher",
            installed=build / "installed", wheelhouse=wheelhouse,
            version="0.6.2+ofca.1", distribution_notices=notices,
        )
        assert len(list((build / "binding/ofca-licenses").glob("*/*"))) == 4
    assert not build.exists()
    assert len(retained) == 5
    for relative, digest in retained.items():
        assert hashlib.sha256((wheelhouse / relative).read_bytes()).hexdigest() == digest


def test_builder_rejects_distributed_notices_that_omit_native_license(
    wheel_builder: ModuleType, tmp_path: Path
) -> None:
    binding = tmp_path / "binding"
    binding.mkdir()
    (binding / "LICENSE").write_text("new upstream binding notice", encoding="utf-8")
    notices = tmp_path / "THIRD_PARTY_NOTICES.md"
    notices.write_text("old upstream binding notice", encoding="utf-8")
    with pytest.raises(RuntimeError, match="omit binding/LICENSE"):
        wheel_builder._retain_runtime_licenses(
            binding=binding, cipher=tmp_path / "cipher", installed=tmp_path / "installed",
            wheelhouse=tmp_path / "wheelhouse", version="0.6.2+ofca.1",
            distribution_notices=notices,
        )


def test_rewritten_binding_metadata_includes_native_license_files(
    wheel_builder: ModuleType, tmp_path: Path
) -> None:
    (tmp_path / "setup.py").write_text("VERSION = '0.6.2'\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "0.6.2"\n', encoding="utf-8"
    )
    wheel_builder._rewrite_binding_version(tmp_path, "0.6.2+ofca.1")
    project = tomllib.loads((tmp_path / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["license-files"] == ["LICENSE", "ofca-licenses/*/*"]


def test_fixed_windows_runtime_sources_are_exact_and_static_md() -> None:
    sources = json.loads(SOURCES.read_text(encoding="utf-8"))
    assert sources["binding"]["local_version"] == "0.6.2+ofca.1"
    assert len(sources["binding"]["sha256"]) == 64
    assert sources["sqlcipher"]["version"] == "4.17.0"
    assert len(sources["sqlcipher"]["commit"]) == 40
    assert len(sources["sqlcipher"]["sha256"]) == 64
    assert sources["vcpkg"]["triplet"] == "x64-windows-static-md"
    assert len(sources["vcpkg"]["commit"]) == 40
    assert len(sources["vcpkg"]["sha256"]) == 64


def test_windows_requirement_requires_the_local_fixed_wheel() -> None:
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    readme = (ROOT / "packaging" / "sqlcipher" / "README.md").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    installer = (ROOT / "tools" / "ci_companion_wheel.py").read_text(encoding="utf-8")
    assert 'sqlcipher3==0.6.2+ofca.1 ; platform_system == "Windows"' in requirements
    assert "build-fixed-wheel.ps1" in readme
    assert "build-fixed-wheel.ps1" in workflow
    assert "uses: ./tools/ci-backend-dependencies" in workflow
    assert 'command.extend(["--find-links", wheelhouse])' in installer


def test_provenance_builder_records_the_resolved_windows_toolchain() -> None:
    builder = (ROOT / "packaging" / "sqlcipher" / "build-fixed-wheel.py").read_text(
        encoding="utf-8"
    )
    for field in (
        "target_python_version",
        "builder_python_version",
        "msvc_compiler_version",
        "vcpkg_openssl",
        "vcpkg.spdx.json",
    ):
        assert field in builder


def test_builder_cleans_its_automatic_work_root_but_keeps_a_debug_root() -> None:
    builder = (ROOT / "packaging" / "sqlcipher" / "build-fixed-wheel.py").read_text(
        encoding="utf-8"
    )
    assert "with tempfile.TemporaryDirectory(prefix=\"ofca-fixed-sqlcipher-\")" in builder
    assert "if arguments.work_root is not None:" in builder
    assert "root.mkdir(parents=True, exist_ok=True)" in builder


def test_cipher_integrity_no_rows_is_success_and_any_row_is_a_failure() -> None:
    assert _cipher_integrity_result([]) == "ok"
    assert _cipher_integrity_result([("HMAC verification failed",)]) == (
        "error: HMAC verification failed"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [("3.51.3", (3, 51, 3)), ("4.17.0 community", (4, 17, 0)), ("4.14", (4, 14, 0))],
)
def test_runtime_version_parser_handles_driver_and_cipher_versions(text: str, expected: tuple[int, int, int]) -> None:
    assert _version_tuple(text) == expected


@pytest.mark.windows_production
def test_active_windows_driver_is_fixed_and_fails_closed() -> None:
    report = qualification_report()
    assert _version_tuple(str(report["sqlite_version"])) >= MINIMUM_SQLITE
    assert _version_tuple(str(report["sqlcipher_version"])) >= MINIMUM_SQLCIPHER
    assert report["encryption"]["cipher_integrity_check"] == "ok"
    assert report["encryption"]["encrypted_readback"] is True
    assert report["encryption"]["stdlib_sqlite_rejected"] is True
    assert report["encryption"]["wrong_key_rejected"] is True
    assert report["qualified"] is True


@pytest.fixture
def fixed_wheel_cache_fixture(tmp_path):
    from tools import ci_sqlcipher_cache as cache
    sources = json.loads(SOURCES.read_text(encoding="utf-8"))
    inputs = {"schema": 1, "files": {name: cache.digest(ROOT / name) for name in cache.INPUT_FILES},
              "runner": {"ImageOS": "win", "ImageVersion": "1", "RUNNER_OS": "Windows", "RUNNER_ARCH": "X64"},
              "python_version": "reviewed CPython 3.11", "python_tag": "cp311", "msvc_compiler_version": "19.51"}
    producer = {"source_commit": "a" * 40, "workflow_run_id": 42, "workflow_run_attempt": 1}
    directory = tmp_path / "wheel-cache"
    names = cache.payload_names(sources, inputs)
    for name in names:
        if not name.endswith(".provenance.json"):
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(name.encode())
    wheel = next(name for name in names if name.endswith(".whl"))
    provenance = {"schema_version": 1, "wheel": {"filename": wheel, "sha256": cache.digest(directory / wheel)},
        "sources": {**sources, "generated_amalgamation_sha256": "b" * 64},
        "build": {"target_python_version": inputs["python_version"], "builder_python_version": inputs["python_version"],
                  "msvc_compiler_version": inputs["msvc_compiler_version"], "platform": "nt",
                  "openssl_linkage": "static /MD; dumpbin found no libcrypto/libssl DLL dependency",
                  "vcpkg_openssl": {"triplet": sources["vcpkg"]["triplet"], "port": sources["vcpkg"]["port"]}},
        "licenses_retained": {name: cache.digest(directory / name) for name in names if ".licenses/" in name}}
    (directory / next(name for name in names if name.endswith(".provenance.json"))).write_bytes(cache.canonical(provenance))
    manifest = cache.seal(directory, inputs, sources, producer)
    return cache, directory, inputs, sources, manifest


def test_attested_wheel_restore_binds_original_producer_and_current_inputs(fixed_wheel_cache_fixture, tmp_path):
    cache, directory, inputs, sources, manifest = fixed_wheel_cache_fixture
    observed = []
    def verify(path, source):
        observed.append((path, source))
    destination = tmp_path / "current-wheelhouse"
    assert cache.restore(directory, destination, inputs, sources, verifier=verify) == manifest
    assert observed == [(directory / cache.MANIFEST, "a" * 40)]
    assert cache.inventory(destination) == set(manifest["files"]) | {cache.MANIFEST}
    assert not (destination / "ci-source.json").exists()
    assert cache.validate_payload(destination, inputs, sources, sealed=True) == manifest["files"]


@pytest.mark.parametrize("mutation", ["inputs", "wheel", "notice", "extra-file", "missing", "untrusted", "duplicate-key", "producer", "manifest"])
def test_untrusted_cache_cannot_enter_current_wheelhouse(fixed_wheel_cache_fixture, tmp_path, mutation):
    from copy import deepcopy
    cache, directory, inputs, sources, manifest = fixed_wheel_cache_fixture
    inputs = deepcopy(inputs)
    attested = (directory / cache.MANIFEST).read_bytes()
    def verify(path, source):
        if mutation == "untrusted" or path.read_bytes() != attested:
            raise cache.CacheError("signature mismatch")
    if mutation == "inputs": inputs["runner"]["ImageVersion"] = "2"
    elif mutation == "wheel": next(directory.glob("*.whl")).write_bytes(b"different bytes")
    elif mutation == "notice": next(directory.rglob("LICENSE.txt")).write_bytes(b"different bytes")
    elif mutation == "extra-file": (directory / "extra.whl").write_bytes(b"bad")
    elif mutation == "missing": next(directory.glob("*.whl")).unlink()
    elif mutation == "duplicate-key": (directory / cache.MANIFEST).write_bytes(b'{"schema":1,"schema":1}')
    elif mutation == "producer":
        manifest["producer"]["source_commit"] = "not-a-sha"
        (directory / cache.MANIFEST).write_bytes(cache.canonical(manifest))
    elif mutation == "manifest":
        manifest["producer"]["workflow_run_id"] = 43
        (directory / cache.MANIFEST).write_bytes(cache.canonical(manifest))
    destination = tmp_path / "current-wheelhouse"
    with pytest.raises(cache.CacheError):
        cache.restore(directory, destination, inputs, sources, verifier=verify)
    assert not destination.exists()


def test_wheel_attestation_verifier_requires_protected_main_and_exact_signer(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from tools import ci_sqlcipher_cache as cache
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(cache.subprocess, "run", run)
    source = "a" * 40
    cache.verify_attestation(tmp_path / cache.MANIFEST, source)
    assert calls == [["gh", "attestation", "verify", str(tmp_path / cache.MANIFEST), "--repo", cache.REPO,
        "--signer-workflow", cache.SIGNER, "--source-ref", "refs/heads/main", "--source-digest", source,
        "--signer-digest", source, "--deny-self-hosted-runners"]]
    monkeypatch.setattr(cache.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1))
    with pytest.raises(cache.CacheError):
        cache.verify_attestation(tmp_path / cache.MANIFEST, source)


@pytest.mark.parametrize("mutation", [None, "wheel", "extra-file", "envelope", "stale-producer", "input", "manifest"])
def test_protected_publication_only_stages_fresh_verified_upstream_payload(fixed_wheel_cache_fixture, tmp_path, mutation):
    from copy import deepcopy
    cache, directory, inputs, sources, manifest = fixed_wheel_cache_fixture
    expected = deepcopy(manifest["producer"])
    envelope = {"schema_version": 1, **expected}
    (directory / "ci-source.json").write_bytes(cache.canonical(envelope))
    if mutation == "wheel": next(directory.glob("*.whl")).write_bytes(b"wrong wheel")
    elif mutation == "extra-file": (directory / "unexpected.txt").write_bytes(b"unexpected")
    elif mutation == "envelope":
        envelope["workflow_run_attempt"] = 2
        (directory / "ci-source.json").write_bytes(cache.canonical(envelope))
    elif mutation == "stale-producer": manifest["producer"]["workflow_run_id"] = 43
    elif mutation == "input": manifest["inputs"]["files"][cache.INPUT_FILES[0]] = "f" * 64
    if mutation in {"stale-producer", "input"}: (directory / cache.MANIFEST).write_bytes(cache.canonical(manifest))
    elif mutation == "manifest": (directory / cache.MANIFEST).write_bytes(b'{"schema":1,"schema":1}')
    destination = tmp_path / "publication"
    if mutation is None:
        assert cache.stage_publication(directory, destination, sources, expected) == manifest["input_sha256"]
        assert cache.inventory(destination) == set(manifest["files"]) | {cache.MANIFEST}
        assert cache.validate_payload(destination, inputs, sources, sealed=True) == manifest["files"]
    else:
        with pytest.raises(cache.CacheError):
            cache.stage_publication(directory, destination, sources, expected)
        assert not destination.exists()
