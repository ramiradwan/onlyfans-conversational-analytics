"""Tests for the declarative clean-machine package policy."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections import Counter
from functools import cache
from pathlib import Path, PurePosixPath

import pytest
from fastapi.staticfiles import StaticFiles
from packaging_fixture import write_pyinstaller_standin

from contracts.loader import SNAPSHOT_ARCHIVE, SNAPSHOT_SHA256
from tools import packaging_policy
from tools.packaging_policy import PackagingFinding, load_runtime_policy, verify_runtime_files

pytestmark = [pytest.mark.ci_tier('fast')]


ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = ROOT / "packaging" / "runtime-files.json"
LEGAL_BINDINGS_FIXTURE = (
    ROOT / "extension" / "tests" / "fixtures" / "legal-instrument-bindings.synthetic.json"
)
AGENT_BUILD_METADATA = "Agent/build-meta.json"
SQL_CATALOGS = (
    "app/persistence/sql",
    "app/persistence/auth_sql",
    "app/persistence/projection_sql",
    "app/analytics/sql",
)
HANDOFF_SYNTHETIC_FILES = tuple(
    f"_internal/contracts/initial-installation-handoff-{version}/{name}-cases.json"
    for version in ("v1", "v2")
    for name in ("digest", "proof", "schema")
)


def _agent_build_metadata() -> dict:
    """Build metadata declaring the release inputs a packaged Agent records."""

    bindings = json.loads(LEGAL_BINDINGS_FIXTURE.read_text(encoding="utf-8"))
    publication = json.loads((ROOT / "app/core/signing-parameter-release.json").read_text(encoding="utf-8"))
    return {
        "schema": load_runtime_policy(POLICY_PATH)["agent_artifact"]["schema"],
        "signing_parameters": {
            "schema": "ofca-signing-parameter-consumer/v1",
            "mode": "verified",
            "engine": "onlyfans-sha1-checksum/v1",
            "parameter_schema": "local-packaged-signing-rule/v1",
            "trust_sha256": publication["trust_sha256"],
            "distribution_origin": publication["origin"],
            "distribution_base_path": publication["base_path"],
        },
        "legal_bindings": {
            "schema": bindings["schema"],
            "source_revision": bindings["legal_repository_revision"],
            "legal_bindings_digest": hashlib.sha256(
                LEGAL_BINDINGS_FIXTURE.read_bytes()
            ).hexdigest(),
        },
    }


def _write_agent_build_metadata(stage: Path, metadata: dict | None) -> None:
    """Replace the staged Agent build metadata, or remove it when None."""

    target = stage / AGENT_BUILD_METADATA
    if metadata is None:
        target.unlink()
        return
    target.write_text(json.dumps(metadata, sort_keys=True) + "\n", encoding="utf-8")


@cache
def _archive_bytes() -> bytes:
    """Build the immutable input once. Each stage gets its own writable copy."""
    with tempfile.TemporaryDirectory() as folder:
        destination = Path(folder) / SNAPSHOT_ARCHIVE
        return packaging_policy.write_contract_archive(ROOT / "contracts", destination).read_bytes()


def _rewrite_contract(stage: Path, relative: str, replacement: bytes | None) -> None:
    path = stage / "_internal/contracts" / SNAPSHOT_ARCHIVE
    with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as source, zipfile.ZipFile(path, "w") as target:
        assert relative in source.namelist()
        for member in source.infolist():
            if member.filename != relative:
                target.writestr(member, source.read(member))
            elif replacement is not None:
                target.writestr(member, replacement)


def _stage_runtime_tree(tmp_path: Path, *, contracts: Path = ROOT / "contracts") -> Path:
    """Make a minimal onedir layout from immutable checkout resources."""

    stage = tmp_path / "stage"
    internal = stage / "_internal"
    (stage / "Brain.exe").parent.mkdir(parents=True)
    (stage / "Brain.exe").write_bytes(b"frozen-entry")
    (stage / "Bridge.exe").write_bytes(b"native-entry")
    shutil.copy2(ROOT / "packaging/windows/ensure-webview2.ps1", stage / "ensure-webview2.ps1")
    (stage / "release-manifest.json").write_text("{}", encoding="utf-8")
    shutil.copy2(ROOT / "THIRD_PARTY_NOTICES.md", stage / "THIRD_PARTY_NOTICES.md")
    shutil.copy2(
        ROOT / "native/companion-snow/THIRD_PARTY_NOTICES.txt",
        stage / "NATIVE_SNOW_NOTICES.txt",
    )
    (stage / "Agent").mkdir()
    (stage / AGENT_BUILD_METADATA).write_text(
        json.dumps(_agent_build_metadata(), sort_keys=True) + "\n", encoding="utf-8"
    )
    shutil.copytree(ROOT / "app" / "templates", internal / "app" / "templates")
    provisioning = internal / "app" / "provisioning"
    provisioning.mkdir()
    shutil.copy2(ROOT / "app/provisioning/creator-platform-data-risk-disclosure.html", provisioning / "creator-platform-data-risk-disclosure.html")
    onboarding = internal / "app" / "onboarding"
    onboarding.mkdir()
    for name in ("entry.html", "entry.css", "entry.js", "reissue_entry.html", "reissue_entry.js",
                 "text_analysis_acquisition_entry.html", "text_analysis_acquisition_entry.js"):
        shutil.copy2(ROOT / "app" / "onboarding" / name, onboarding / name)
    shared = stage / "_internal" / "shared" / "onboarding"
    shared.mkdir(parents=True)
    for name in ("client", "projection", "json", "sse"):
        shutil.copy2(ROOT / "shared" / "onboarding" / (name + ".mjs"), shared / (name + ".mjs"))
    for name in ("desktop-onboarding", "browser-tasks"):
        shutil.copytree(ROOT / "shared" / name, internal / "shared" / name)
    shutil.copytree(ROOT / "app" / "static", internal / "app" / "static")
    staged = internal / "contracts"
    staged.mkdir()
    for name in load_runtime_policy()["contracts"]["root_files"]:
        if name != SNAPSHOT_ARCHIVE:
            shutil.copy2(contracts / name, staged / name)
    if contracts == ROOT / "contracts":
        (staged / SNAPSHOT_ARCHIVE).write_bytes(_archive_bytes())
    else:
        packaging_policy.write_contract_archive(contracts, staged / SNAPSHOT_ARCHIVE)
    for catalog in SQL_CATALOGS:
        source = ROOT / catalog
        destination = internal / catalog
        shutil.copytree(source, destination)
    for name in ("app/core/signing-parameter-release.json", "app/security/signing-publication-trust.json"):
        destination = internal / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, destination)
    return stage


def _codes(findings) -> set[str]:
    return {finding.code for finding in findings}


def test_data_tree_collection_excludes_cached_bytecode(tmp_path: Path) -> None:
    spec = ROOT / "packaging" / "pyinstaller" / "brain.spec"
    tree = ast.parse(spec.read_text(encoding="utf-8"))
    helpers = ast.Module(body=[
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name in {"_source_relative", "_add_tree"}
    ], type_ignores=[])
    namespace = {
        "PurePosixPath": PurePosixPath,
        "_PROJECT_ROOT": tmp_path,
        "_INTERNAL_PREFIX": "_internal/",
    }
    exec(compile(helpers, str(spec), "exec"), namespace)
    files = (
        "loader.py", "nested/data.json", "__pycache__/loader.cpython-313.pyc",
        "__pycache__/metadata.json", "legacy.pyc", "nested/legacy.pyo",
    )
    for name in files:
        target = tmp_path / "contracts" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"synthetic data")
    entries = []
    seen = set()

    namespace["_add_tree"](entries, seen, "_internal/contracts")
    namespace["_add_tree"](entries, seen, "_internal/contracts")

    assert entries == [
        (str(tmp_path / "contracts" / "loader.py"), "contracts"),
        (str(tmp_path / "contracts" / "nested" / "data.json"),
         str(PurePosixPath("contracts/nested"))),
    ]
    assert seen == {PurePosixPath("contracts")}


def test_staging_fixture_excludes_source_contract_caches(tmp_path: Path) -> None:
    source = tmp_path / "source-contracts"
    shutil.copytree(ROOT / "contracts", source)
    cache = source / "__pycache__" / "synthetic.pyc"
    cache.parent.mkdir(exist_ok=True)
    cache.write_bytes(b"synthetic cached data")
    (source / "synthetic.pyo").write_bytes(b"synthetic cached data")

    stage = _stage_runtime_tree(tmp_path, contracts=source)
    staged = stage / "_internal" / "contracts"

    assert not (staged / "__pycache__").exists()
    assert not (staged / "synthetic.pyo").exists()
    assert (staged / SNAPSHOT_ARCHIVE).read_bytes() == _archive_bytes()
    assert (staged / "loader.py").read_bytes() == (source / "loader.py").read_bytes()


@pytest.mark.parametrize("relative", [
    "legacy.pyc", "nested/legacy.pyo", "nested/legacy.PYC",
    "__pycache__/loader.cpython-313.pyc", "nested/__pycache__/metadata.json",
])
def test_contract_verifier_rejects_cached_data(tmp_path: Path, relative: str) -> None:
    stage = _stage_runtime_tree(tmp_path)
    candidate = stage / "_internal" / "contracts" / relative
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_bytes(b"synthetic cached data")

    findings = verify_runtime_files(stage)

    assert PackagingFinding(
        "contracts_cached_data_present", f"_internal/contracts/{relative}",
        "cached bytecode is not contract data",
    ) in findings


def _source_sql_digests() -> dict[str, str]:
    return {
        path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for catalog in SQL_CATALOGS
        for path in (ROOT / catalog).rglob("*.sql")
    }


def _declared_sql_digests(policy: dict) -> dict[str, str]:
    return {
        f"{catalog['path'].removeprefix('_internal/')}/{name}": digest
        for catalog in policy["sql_catalogs"]
        for name, digest in catalog["files"].items()
    }


def test_verifier_module_is_importable_without_shadowing_installed_packaging() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from packaging.version import Version; assert Version('1.0') > Version('0.9')",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_declared_wildcard_rejects_runtime_environment_file(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    forbidden = stage / "_internal" / "app" / "runtime.env"
    forbidden.write_text("ENVIRONMENT=development\n", encoding="utf-8")

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "forbidden_path_present"
        and finding.path == "_internal/app/runtime.env"
        and finding.detail == "matches _internal/**/runtime.env"
        for finding in findings
    ), "declared runtime.env wildcard must reject the staged file"


def test_missing_required_file_is_reported(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    (stage / "Brain.exe").unlink()

    assert "required_file_missing" in _codes(verify_runtime_files(stage))


def test_required_files_cover_the_separate_setup_entries(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    policy = load_runtime_policy(POLICY_PATH)
    required = set(policy["required_files"])
    assets = {
        "_internal/app/static/dist/onboarding/index.html",
        "_internal/app/static/dist/browser-tasks/index.html",
        "_internal/app/static/dist/setup-code/index.html",
        "_internal/app/provisioning/creator-platform-data-risk-disclosure.html",
    }

    assert assets <= required
    for relative in assets:
        asset = stage / relative
        contents = asset.read_bytes()
        asset.unlink()
        findings = verify_runtime_files(stage)
        assert any(
            finding.code == "required_file_missing" and finding.path == relative
            for finding in findings
        ), f"the package policy must reject a missing {relative}"
        asset.write_bytes(contents)


def test_required_paths_checker_reports_a_missing_required_directory(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    shutil.rmtree(stage / "Agent")

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "required_directory_missing" and finding.path == "Agent"
        for finding in findings
    ), "required-path checker must report a declared missing directory"


def test_required_directories_cover_runtime_static_mount() -> None:
    from app.main import app

    runtime_directories = {
        f"_internal/{Path(static_app.directory).resolve().relative_to(ROOT).as_posix()}"
        for route in app.routes
        if isinstance(static_app := getattr(route, "app", None), StaticFiles)
    }
    declared_directories = set(load_runtime_policy(POLICY_PATH)["required_directories"])

    assert runtime_directories, "runtime must mount at least one static directory"
    assert runtime_directories <= declared_directories, (
        "required_directories must include every directory mounted by the runtime"
    )


def test_forbidden_development_configuration_examples_are_reported_from_multiple_locations(
    tmp_path: Path,
) -> None:
    stage = _stage_runtime_tree(tmp_path)
    first_forbidden = stage / "_internal" / "app" / ".env.example"
    second_forbidden = stage / "_internal" / "app" / "config" / ".env.example"
    first_forbidden.write_text("ENVIRONMENT=development\n", encoding="utf-8")
    second_forbidden.parent.mkdir(parents=True, exist_ok=True)
    second_forbidden.write_text("ENVIRONMENT=development\n", encoding="utf-8")

    findings = verify_runtime_files(stage)

    reported = {
        finding.path
        for finding in findings
        if finding.code == "forbidden_path_present"
    }
    assert {
        "_internal/app/.env.example",
        "_internal/app/config/.env.example",
    } <= reported, "development configuration examples must be forbidden at every depth"


@pytest.mark.parametrize(
    ("material", "payload"),
    [
        ("installation_claim", "installation_claim=claim-package-with-secret"),
        ("claim_secret", "claim_secret=secret-value"),
        ("private_key", "-----BEGIN PRIVATE KEY-----\nreviewed-synthetic-non-key-sentinel\n-----END PRIVATE KEY-----"),
        ("bearer_or_session_token", "Authorization: Bearer opaque-token-value-123"),
        ("bearer_or_session_token", "session_token=session-token-value-123"),
        ("generated_runtime_secret", "runtime_secret=generated-value"),
        ("user_profile_path", r"C:\Users\installer-test\profile"),
    ],
)
def test_per_user_material_in_a_staged_payload_produces_a_named_finding(
    tmp_path: Path, material: str, payload: str
) -> None:
    """The material itself, rather than a fixture boundary, causes the finding."""

    stage = _stage_runtime_tree(tmp_path)
    seeded = stage / "_internal" / "app" / "staged-data.txt"
    seeded.write_text(payload, encoding="utf-8")

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "forbidden_material_present"
        and finding.path == "_internal/app/staged-data.txt"
        and finding.detail == f"matches forbidden material declaration: {material}"
        for finding in findings
    ), f"the {material} payload must produce its named per-user-material finding"


@pytest.mark.parametrize(("payload", "blocked"), [
    ("Authorization: Bearer opaque-token-value-123", True),
    ("Authorization:Bearer opaque-token-value-123", True),
    ("Authorization: Bearer\n opaque-token-value-123", True),
    ("Bearer\topaque-token-value-123", True),
    ("session_token=session-token-value-123", True),
    ("exact-single-host-cookie-no-alias-or-bearer\n x-step-up-reference: transient", False),
    ("no-alias-or-bearer\nAuthorization: Bearer opaque-token-value-123", True),
])
def test_bearer_scan_distinguishes_credentials_from_hyphenated_prose(
    tmp_path: Path, payload: str, blocked: bool,
) -> None:
    (tmp_path / "document.txt").write_text(payload, encoding="utf-8")
    policy = load_runtime_policy(POLICY_PATH)
    policy["forbidden_material"] = [
        declaration for declaration in policy["forbidden_material"]
        if declaration["name"] == "bearer_or_session_token"
    ]
    findings: list[PackagingFinding] = []

    packaging_policy._check_forbidden_material(tmp_path, policy, findings)

    assert bool(findings) is blocked
    assert all(finding.code == "forbidden_material_present" for finding in findings)


def test_text_payload_with_windows_profile_path_is_rejected_after_binary_narrowing(
    tmp_path: Path,
) -> None:
    """A user profile path in a UTF-8 payload remains forbidden material."""

    stage = _stage_runtime_tree(tmp_path)
    seeded = stage / "_internal" / "app" / "claim.json"
    seeded.write_text(r"C:\Users\somebody\claim.json", encoding="utf-8")

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "forbidden_material_present"
        and finding.path == "_internal/app/claim.json"
        and finding.detail == "matches forbidden material declaration: user_profile_path"
        for finding in findings
    ), "the text profile-path falsifier must reach the forbidden-material assertion"


def test_posix_profile_path_is_rejected_but_rest_users_route_is_clean(tmp_path: Path) -> None:
    """Absolute POSIX profiles remain forbidden without treating API routes as profiles."""

    stage = _stage_runtime_tree(tmp_path)
    profile = stage / "_internal" / "app" / "profile-path.txt"
    route = stage / "_internal" / "app" / "api-route.txt"
    profile.write_text("/home/someone/.config/secret", encoding="utf-8")
    route.write_text("/api2/v2/users/me", encoding="utf-8")

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "forbidden_material_present"
        and finding.path == "_internal/app/profile-path.txt"
        and finding.detail == "matches forbidden material declaration: user_profile_path"
        for finding in findings
    ), "the POSIX profile-path falsifier must reach the forbidden-material assertion"
    assert not any(
        finding.code == "forbidden_material_present"
        and finding.path == "_internal/app/api-route.txt"
        and finding.detail == "matches forbidden material declaration: user_profile_path"
        for finding in findings
    ), "an interior REST users segment is not an absolute POSIX profile path"


def test_user_profile_path_delimiter_and_url_tables_are_constrained(tmp_path: Path) -> None:
    must_be_reported = (
        ("windows-backslash", r"C:\Users\rami\claim.json"),
        ("windows-slash", "C:/Users/rami/claim.json"),
        ("single-quoted-home", "'/home/rami/.config'"),
        ("double-quoted-home", '"/home/rami/.config"'),
        ("environment-assignment", "HOME=/home/rami"),
        ("call-argument", "open(/home/rami/x)"),
        ("scheme-like-prefix", "datadir:/home/rami/data"),
        ("json-value", '{"p":"/home/rami"}'),
        ("comma-delimited", "a,/home/rami,b"),
        ("bare-home", "/home/rami/.config"),
    )
    must_be_clean = (
        ("fetch-users-route", 'fetch("/api2/v2/users/me")'),
        ("https-users-route", "https://example.com/users/me"),
        ("http-users-route", "http://h2/users/me"),
        ("relative-users-route", "api/v2/users/me"),
    )

    stage = _stage_runtime_tree(tmp_path)
    for case, payload in (*must_be_reported, *must_be_clean):
        (stage / "_internal" / "app" / f"{case}.txt").write_text(
            payload, encoding="utf-8"
        )

    findings = verify_runtime_files(stage)

    for case, _ in must_be_reported:
        assert any(
            finding.code == "forbidden_material_present"
            and finding.path == f"_internal/app/{case}.txt"
            and finding.detail == "matches forbidden material declaration: user_profile_path"
            for finding in findings
        ), f"must-be-reported case {case!r} must reach the user_profile_path assertion"
    for case, _ in must_be_clean:
        assert not any(
            finding.code == "forbidden_material_present"
            and finding.path == f"_internal/app/{case}.txt"
            and finding.detail == "matches forbidden material declaration: user_profile_path"
            for finding in findings
        ), f"must-be-clean case {case!r} must remain outside user_profile_path"


def test_binary_payload_is_not_scanned_but_its_forbidden_path_is_rejected(tmp_path: Path) -> None:
    """An undecodable binary skips payload inspection but still receives path inspection."""

    stage = _stage_runtime_tree(tmp_path)
    binary = stage / "_internal" / "app" / "blocked-native.pyd"
    binary.write_bytes(b"\xffC:\\Users\\upstream-builder\\wheel-source")
    policy = load_runtime_policy(POLICY_PATH)
    policy["forbidden_material"] = [
        {"name": "forbidden_binary_path", "pattern": r"blocked-native\.pyd$"}
    ]

    findings = verify_runtime_files(stage, policy)

    assert any(
        finding.code == "forbidden_material_present"
        and finding.path == "_internal/app/blocked-native.pyd"
        and finding.detail == "matches forbidden material declaration: forbidden_binary_path"
        for finding in findings
    ), "an undecodable binary must still be rejected when its staged path matches"


def test_material_scan_reads_each_file_once_and_preserves_declaration_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "alpha.txt").write_text("needle", encoding="utf-8")
    (stage / "beta.txt").write_text("another needle", encoding="utf-8")
    (stage / "blocked-native.pyd").write_bytes(b"\xffneedle")
    (stage / "blocked-directory").mkdir()
    path_order = [path.name for path in stage.iterdir()]
    policy = load_runtime_policy(POLICY_PATH)
    repeated_rule = {"name": "payload", "pattern": "needle"}
    policy["forbidden_material"] = [
        repeated_rule,
        None,
        {"name": "broken_regex", "pattern": "["},
        {"name": "missing_pattern"},
        {"name": "path", "pattern": "blocked"},
        repeated_rule,
    ]
    reads: Counter[Path] = Counter()
    original_reader = packaging_policy._read_material_payload

    def counted_reader(path: Path) -> bytes | None:
        reads[path] += 1
        return original_reader(path)

    monkeypatch.setattr(packaging_policy, "_read_material_payload", counted_reader)
    findings = verify_runtime_files(stage, policy)
    material_findings = [
        finding
        for finding in findings
        if finding.code in {"forbidden_material_present", "policy_invalid"}
    ]
    payload_findings = [
        PackagingFinding(
            "forbidden_material_present",
            name,
            "matches forbidden material declaration: payload",
        )
        for name in path_order
        if name in {"alpha.txt", "beta.txt"}
    ]
    path_findings = [
        PackagingFinding(
            "forbidden_material_present",
            name,
            "matches forbidden material declaration: path",
        )
        for name in path_order
        if name in {"blocked-native.pyd", "blocked-directory"}
    ]
    with pytest.raises(re.error) as regex_error:
        re.compile("[")
    assert material_findings == [
        *payload_findings,
        PackagingFinding(
            "policy_invalid", "forbidden_material", "declaration is not an object"
        ),
        PackagingFinding("policy_invalid", "broken_regex", str(regex_error.value)),
        PackagingFinding(
            "policy_invalid",
            "forbidden_material",
            "declaration requires nonempty name and pattern",
        ),
        *path_findings,
        *payload_findings,
    ]
    assert reads == Counter(
        {
            stage / "alpha.txt": 1,
            stage / "beta.txt": 1,
            stage / "blocked-native.pyd": 1,
        }
    )


def test_material_scan_rereads_mutated_files_on_every_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    material = stage / "material.txt"
    policy = load_runtime_policy(POLICY_PATH)
    policy["forbidden_material"] = [
        {"name": "payload", "pattern": "needle"},
        {"name": "unmatched", "pattern": "unused"},
    ]
    reads: list[Path] = []
    original_reader = packaging_policy._read_material_payload

    def counted_reader(path: Path) -> bytes | None:
        reads.append(path)
        return original_reader(path)

    monkeypatch.setattr(packaging_policy, "_read_material_payload", counted_reader)
    for contents, matches in (
        (b"clean", False),
        (b"needle", True),
        (b"\xffneedle", False),
        (b"needle-again", True),
    ):
        material.write_bytes(contents)
        material_findings = [
            finding
            for finding in verify_runtime_files(stage, policy)
            if finding.code == "forbidden_material_present"
        ]
        expected = (
            [
                PackagingFinding(
                    "forbidden_material_present",
                    "material.txt",
                    "matches forbidden material declaration: payload",
                )
            ]
            if matches
            else []
        )
        assert material_findings == expected
    material.unlink()
    assert not any(
        finding.code == "forbidden_material_present"
        for finding in verify_runtime_files(stage, policy)
    )
    assert reads == [material] * 4


def test_per_user_material_declarations_cover_every_required_category() -> None:
    declarations = load_runtime_policy(POLICY_PATH)["forbidden_material"]

    assert {declaration["name"] for declaration in declarations} == {
        "optional_acquisition_fixture",
        "installation_claim",
        "claim_secret",
        "bearer_or_session_token",
        "generated_runtime_secret",
        "user_profile_path",
        "private_key",
    }, "the per-user-material policy must name every prohibited category"


def test_reviewed_material_admissions_pin_only_the_public_handoff_digest_fixtures() -> None:
    declarations = load_runtime_policy(POLICY_PATH)["forbidden_material"]
    admissions = {
        declaration["name"]: declaration["reviewed_synthetic_files"]
        for declaration in declarations
        if "reviewed_synthetic_files" in declaration
    }
    assert set(admissions) == {"installation_claim"}
    assert set(admissions["installation_claim"]) == set(HANDOFF_SYNTHETIC_FILES)
    manifest = json.loads((ROOT / "contracts/manifest.json").read_text(encoding="utf-8"))
    pinned_files = {entry["path"]: entry["sha256"] for entry in manifest["files"]}
    matcher = re.compile(next(declaration["pattern"] for declaration in declarations if declaration["name"] == "installation_claim"))
    for relative, digest in admissions["installation_claim"].items():
        source = ROOT / relative.removeprefix("_internal/")
        payload = source.read_bytes()
        assert hashlib.sha256(payload).hexdigest() == digest
        assert pinned_files[relative.removeprefix("_internal/contracts/")] == digest
        contents = payload.decode("utf-8")
        matches = tuple(matcher.finditer(contents))
        assert matches
        for match in matches:
            assert contents[match.start() - len("issue-"):match.start()] == "issue-"
            assert re.fullmatch(r'installation-claim": "[0-9a-f]{64}"', match.group())


@pytest.mark.parametrize("relative", HANDOFF_SYNTHETIC_FILES)
@pytest.mark.parametrize("addition", [b"\n", b"\ninstallation_claim=unreviewed-material-sentinel\n"])
def test_changed_reviewed_fixtures_still_fail_material_and_contract_checks(
    tmp_path: Path, relative: str, addition: bytes
) -> None:
    stage = _stage_runtime_tree(tmp_path)
    member = relative.removeprefix("_internal/contracts/")
    _rewrite_contract(stage, member, (ROOT / "contracts" / member).read_bytes() + addition)

    findings = verify_runtime_files(stage)

    assert PackagingFinding(
        "forbidden_material_present", relative,
        "matches forbidden material declaration: installation_claim",
    ) in findings
    assert "contracts_closure_failed" in _codes(findings)


@pytest.mark.parametrize("relative", HANDOFF_SYNTHETIC_FILES)
def test_copied_reviewed_fixture_is_not_admitted_at_another_path(
    tmp_path: Path, relative: str
) -> None:
    stage = _stage_runtime_tree(tmp_path)
    copied = stage / "_internal/app/copied-fixture.json"
    with zipfile.ZipFile(stage / "_internal/contracts" / SNAPSHOT_ARCHIVE) as archive:
        copied.write_bytes(archive.read(relative.removeprefix("_internal/contracts/")))

    assert PackagingFinding(
        "forbidden_material_present", "_internal/app/copied-fixture.json",
        "matches forbidden material declaration: installation_claim",
    ) in verify_runtime_files(stage)


def test_ascii_material_prefilters_preserve_regex_semantics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = load_runtime_policy(POLICY_PATH)
    declarations = policy["forbidden_material"]
    token = "synthetic-value-1234567890"
    payloads = ["ordinary prose", "non-ASCII: \u0131nstallation_claim=" + token,
                "\u017figning_secret=", "\u212a:/users/", "Bearer\x1c" + token,
                "--bootstrap-related-source", "-----BEGIN PRIVATE KEY-----",
                "x-bearer " + token, "https://example.invalid/api/users/123"]
    for sep in ("", "_", "-"):
        payloads.extend([
            f"INSTALLATION{sep}CLAIM={token}",
            f"installation{sep}claim_package: '{token}'",
            f"CLAIM{sep}SECRET =", f"SESSION{sep}TOKEN: {token}",
            f"bearer{sep}token={token}",
            *(f"{stem.upper()}{sep}SECRET\t:" for stem in ("runtime", "security", "signing")),
        ])
    payloads.extend(["AUTHORIZATION: bEaReR " + token, r"C:\Users\synthetic", "/HOME/synthetic", "/users/synthetic"])
    for i, payload in enumerate(payloads):
        (tmp_path / f"payload-{i}.txt").write_text(payload, encoding="utf-8")
    (tmp_path / "binary.bin").write_bytes(b"\xffBearer synthetic-value-1234567890")
    (tmp_path / "claim_secret=path.txt").write_text("ordinary", encoding="utf-8")
    # A changed rule using a familiar name must not inherit any prefilter.
    declarations.append({"name": "installation_claim", "pattern": "ordinary"})
    fast: list[PackagingFinding] = []
    packaging_policy._check_forbidden_material(tmp_path, policy, fast)
    monkeypatch.setattr(packaging_policy, "_ASCII_MATERIAL_PREFILTERS", {})
    reference: list[PackagingFinding] = []
    packaging_policy._check_forbidden_material(tmp_path, policy, reference)
    assert fast == reference
    assert {finding.detail.removeprefix("matches forbidden material declaration: ") for finding in fast} == {
        declaration["name"] for declaration in declarations
    }


def test_reviewed_payload_admission_preserves_path_and_other_material_rules(tmp_path: Path) -> None:
    payload = b"installation_claim=unreviewed-material-sentinel\r\n"
    name = "installation_claim=unreviewed-material-sentinel.txt"
    (tmp_path / name).write_bytes(payload)
    (tmp_path / "fixture.json").write_bytes(payload)
    rule = {
        "name": "installation_claim", "pattern": "installation_claim",
        "reviewed_synthetic_files": {
            relative: hashlib.sha256(payload).hexdigest() for relative in (name, "fixture.json")
        },
    }
    findings: list[PackagingFinding] = []
    packaging_policy._check_forbidden_material(tmp_path, {
        "forbidden_material": [rule, {"name": "other_rule", "pattern": "unreviewed-material"}],
    }, findings)
    assert set(findings) == {
        PackagingFinding("forbidden_material_present", name,
                         "matches forbidden material declaration: installation_claim"),
        PackagingFinding("forbidden_material_present", name,
                         "matches forbidden material declaration: other_rule"),
        PackagingFinding("forbidden_material_present", "fixture.json",
                         "matches forbidden material declaration: other_rule"),
    }


@pytest.mark.parametrize("invalid", [
    None, [], {1: "0" * 64}, {"": "0" * 64}, {".": "0" * 64},
    {"../fixture.json": "0" * 64}, {"folder/../fixture.json": "0" * 64},
    {"/fixture.json": "0" * 64}, {"folder//fixture.json": "0" * 64},
    {"./fixture.json": "0" * 64}, {"fixture.json/": "0" * 64},
    {"folder\\fixture.json": "0" * 64}, {"C:/fixture.json": "0" * 64},
    {"*.json": "0" * 64}, {"fixture?.json": "0" * 64}, {"[fixture].json": "0" * 64},
    {"fixture\n.json": "0" * 64}, {"fixture.json": "A" * 64},
    {"fixture.json": "0" * 63}, {"fixture.json": None},
])
def test_invalid_fixture_admission_fails_closed(tmp_path: Path, invalid: object) -> None:
    (tmp_path / "fixture.json").write_text("needle", encoding="utf-8")
    findings: list[PackagingFinding] = []
    packaging_policy._check_forbidden_material(tmp_path, {"forbidden_material": [{
        "name": "payload", "pattern": "needle", "reviewed_synthetic_files": invalid,
    }]}, findings)
    assert _codes(findings) == {"policy_invalid", "forbidden_material_present"}


def test_fixture_admission_hashes_the_same_raw_bytes_that_are_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    material = tmp_path / "fixture.json"
    reviewed = b"needle\r\n"
    material.write_bytes(reviewed)
    policy = {"forbidden_material": [{
        "name": "payload", "pattern": "needle",
        "reviewed_synthetic_files": {"fixture.json": hashlib.sha256(reviewed).hexdigest()},
    }]}
    findings: list[PackagingFinding] = []
    packaging_policy._check_forbidden_material(tmp_path, policy, findings)
    assert findings == [], "raw CRLF bytes must match their reviewed digest"
    material.write_bytes(b"needle\n")
    original_reader = packaging_policy._read_material_payload
    reads: list[Path] = []

    def mutate_after_read(path: Path) -> bytes | None:
        reads.append(path)
        captured = original_reader(path)
        path.write_bytes(reviewed)
        return captured

    monkeypatch.setattr(packaging_policy, "_read_material_payload", mutate_after_read)
    packaging_policy._check_forbidden_material(tmp_path, policy, findings)
    assert reads == [material]
    assert _codes(findings) == {"forbidden_material_present"}, (
        "a later matching file must not admit the unreviewed bytes actually scanned"
    )


def test_sql_catalog_declaration_is_a_complete_derived_closure() -> None:
    """Catalog pins must hold for the LF bytes produced by a fresh checkout."""

    for catalog in SQL_CATALOGS:
        for path in (ROOT / catalog).rglob("*.sql"):
            assert b"\r" not in path.read_bytes(), (
                f"{path.relative_to(ROOT)} must retain its declared LF bytes"
            )
    assert _declared_sql_digests(load_runtime_policy(POLICY_PATH)) == _source_sql_digests()


def test_history_kind_migration_has_a_reviewed_runtime_digest() -> None:
    relative = "app/persistence/sql/0012_history_record_kind.sql"
    declared = _declared_sql_digests(load_runtime_policy(POLICY_PATH))
    assert declared[relative] == hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()


def test_contract_anchor_hashes_match_the_derived_contract_closure() -> None:
    policy = load_runtime_policy(POLICY_PATH)
    contracts = policy["contracts"]

    assert contracts["manifest_sha256"] == hashlib.sha256(
        (ROOT / "contracts" / "manifest.json").read_bytes()
    ).hexdigest()
    assert contracts["consumer_pin_sha256"] == hashlib.sha256(
        (ROOT / "contracts" / "consumer-pin.json").read_bytes()
    ).hexdigest()


def test_packaged_capability_license_production_trust_is_in_contract_closure(tmp_path: Path) -> None:
    relative = "production/capability-license-v1/trust-set.json"
    expected = "935cd51fe510065d6dc7d29ce481324e7ddf2be1a5431151bc74efc4f45a9173"
    manifest = json.loads((ROOT / "contracts" / "manifest.json").read_text(encoding="utf-8"))
    entries = {entry["path"]: entry for entry in manifest["files"]}
    assert entries[relative]["sha256"] == expected

    stage = _stage_runtime_tree(tmp_path)
    with zipfile.ZipFile(stage / "_internal/contracts" / SNAPSHOT_ARCHIVE) as archive:
        assert hashlib.sha256(archive.read(relative)).hexdigest() == expected
    assert "contracts_closure_failed" not in _codes(verify_runtime_files(stage))


def test_contract_support_file_hashes_match_the_derived_contract_closure() -> None:
    policy = load_runtime_policy(POLICY_PATH)
    declared_digests = policy["contracts"]["root_file_sha256"]
    assert set(declared_digests) == {"loader.py", "verify.py", SNAPSHOT_ARCHIVE}, (
        "both executable contract support files and the archive must have digest anchors"
    )
    assert declared_digests[SNAPSHOT_ARCHIVE] == SNAPSHOT_SHA256 == hashlib.sha256(_archive_bytes()).hexdigest()
    derived_digests = {
        filename: hashlib.sha256((ROOT / "contracts" / filename).read_bytes()).hexdigest()
        for filename in ("loader.py", "verify.py")
    }
    derived_digests[SNAPSHOT_ARCHIVE] = SNAPSHOT_SHA256

    assert declared_digests == derived_digests, (
        "contract support-file digest anchors must match the immutable source files"
    )


def test_missing_sql_catalog_file_is_reported(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    removed = stage / "_internal" / "app" / "analytics" / "sql" / "0004_topic_property_pair.sql"
    removed.unlink()

    findings = verify_runtime_files(stage)

    assert "sql_catalog_file_missing" in _codes(findings)
    assert any(finding.path.endswith("0004_topic_property_pair.sql") for finding in findings)


def test_sql_byte_rewrite_is_reported(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    sql_file = stage / "_internal" / "app" / "persistence" / "sql" / "0001_canonical_plane.sql"
    sql_file.write_bytes(sql_file.read_bytes().replace(b"\n", b"\r\n"))

    assert "byte_preservation_failed" in _codes(verify_runtime_files(stage))


def test_unexpected_sql_catalog_file_is_reported(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    unexpected = stage / "_internal" / "app" / "analytics" / "sql" / "0005_unreviewed.sql"
    unexpected.write_text("select 1;\n", encoding="utf-8")

    assert "sql_catalog_file_unexpected" in _codes(verify_runtime_files(stage))


@pytest.mark.parametrize("position", ("first", "middle", "last"))
def test_contract_closure_is_derived_from_the_staged_manifest(
    tmp_path: Path, position: str
) -> None:
    stage = _stage_runtime_tree(tmp_path)
    manifest = json.loads((ROOT / "contracts" / "manifest.json").read_text(encoding="utf-8"))
    indices = {
        "first": 0,
        "middle": len(manifest["files"]) // 2,
        "last": len(manifest["files"]) - 1,
    }
    missing = manifest["files"][indices[position]]["path"]
    _rewrite_contract(stage, missing, None)

    assert "contracts_closure_failed" in _codes(verify_runtime_files(stage)), (
        f"contract closure must reject a missing {position} manifest entry"
    )


def test_contract_loader_byte_rewrite_is_reported(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    loader = stage / "_internal" / "contracts" / "loader.py"
    loader.write_bytes(loader.read_bytes() + b"\n# staged rewrite\n")

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "byte_preservation_failed"
        and finding.path == "_internal/contracts/loader.py"
        for finding in findings
    ), "contract loader byte rewrite must be reported by its digest anchor"


def test_missing_declared_contract_root_file_is_reported(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    (stage / "_internal" / "contracts" / "loader.py").unlink()

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "contracts_root_file_missing"
        and finding.path == "_internal/contracts/loader.py"
        for finding in findings
    ), "declared contract root files must be reported when absent"


def test_contract_verifier_rejects_an_unlisted_contract_root_file(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    unlisted = stage / "_internal" / "contracts" / "unlisted-contract.json"
    unlisted.write_text("{}\n", encoding="utf-8")

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "contracts_root_file_unexpected"
        and finding.path == "_internal/contracts/unlisted-contract.json"
        for finding in findings
    ), "contract verification must reject an unlisted contracts-root file"


def test_contract_root_file_declaration_exactly_matches_the_staged_root(tmp_path: Path) -> None:
    findings = verify_runtime_files(_stage_runtime_tree(tmp_path))

    assert not any(
        finding.code in {"contracts_root_file_missing", "contracts_root_file_unexpected"}
        for finding in findings
    ), "contracts-root declaration must exactly match the staged root files"


def test_pyinstaller_standin_builds_the_declared_contract_archive(tmp_path: Path) -> None:
    write_pyinstaller_standin(tmp_path, ROOT)
    subprocess.run(
        [sys.executable, "-I", "-B", str(tmp_path / "pyinstaller_standin.py"), "--distpath", str(tmp_path)],
        cwd=tmp_path, check=True,
    )
    stage = tmp_path / "Brain"
    findings: list[PackagingFinding] = []
    packaging_policy._check_contracts(stage, load_runtime_policy(), findings)
    assert findings == []
    assert (stage / "_internal/contracts" / SNAPSHOT_ARCHIVE).read_bytes() == _archive_bytes()


def test_staged_contracts_require_the_archive_even_for_a_valid_source_tree(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    destination = stage / "_internal/contracts"
    (destination / SNAPSHOT_ARCHIVE).unlink()
    shutil.copytree(
        ROOT / "contracts", destination, dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    findings = verify_runtime_files(stage)
    assert {"contracts_root_file_missing", "contracts_closure_failed"} <= _codes(findings)


def test_archive_members_and_parent_paths_obey_the_staged_file_policy(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    policy = load_runtime_policy()
    member = HANDOFF_SYNTHETIC_FILES[0]
    parent = PurePosixPath(member).parent.as_posix()
    policy["forbidden_paths"] = [parent, member]
    policy["forbidden_material"] = [
        {"name": "folder", "pattern": f"^{re.escape(parent)}$"},
        {"name": "file", "pattern": f"^{re.escape(member)}$"},
        {"name": "other_rule", "pattern": "issue-installation-claim"},
    ]
    findings = verify_runtime_files(stage, policy)
    assert {f.path for f in findings if f.code == "forbidden_path_present"} == {parent, member}
    for rule, relative in (("folder", parent), ("file", member), ("other_rule", member)):
        assert PackagingFinding(
            "forbidden_material_present", relative, f"matches forbidden material declaration: {rule}",
        ) in findings


def test_frontend_without_a_manifest_fails_closed(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    (stage / "_internal" / "app" / "static" / "dist" / "manifest.json").unlink()

    assert "frontend_manifest_missing" in _codes(verify_runtime_files(stage))


def test_frontend_without_a_dist_directory_fails_closed(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    shutil.rmtree(stage / "_internal" / "app" / "static" / "dist")

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "frontend_manifest_missing"
        and finding.path == "_internal/app/static/dist"
        for finding in findings
    ), "an absent frontend dist directory must fail closed"


def test_malformed_frontend_manifest_is_reported(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    (stage / "_internal" / "app" / "static" / "dist" / "manifest.json").write_text(
        "not-json", encoding="utf-8"
    )

    assert "frontend_manifest_invalid" in _codes(verify_runtime_files(stage))


def test_missing_manifest_referenced_frontend_asset_is_reported(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    manifest = json.loads(
        (stage / "_internal" / "app" / "static" / "dist" / "manifest.json").read_text(encoding="utf-8")
    )
    asset = manifest["index.html"]["file"]
    (stage / "_internal" / "app" / "static" / "dist" / asset).unlink()

    assert "frontend_asset_missing" in _codes(verify_runtime_files(stage))


def test_agent_artifact_declaring_no_legal_bindings_is_rejected(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    metadata = _agent_build_metadata() | {"legal_bindings": None}
    _write_agent_build_metadata(stage, metadata)

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "agent_release_declaration_absent"
        and finding.path == AGENT_BUILD_METADATA
        and finding.detail == "staged Agent artifact declares no legal_bindings"
        for finding in findings
    ), "an Agent artifact built without Legal bindings must be rejected"


def test_agent_artifact_without_build_metadata_fails_closed(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    _write_agent_build_metadata(stage, None)

    findings = verify_runtime_files(stage)

    assert any(
        finding.code == "agent_build_metadata_missing"
        and finding.path == AGENT_BUILD_METADATA
        for finding in findings
    ), "an Agent artifact carrying no build metadata must fail closed"


def test_agent_artifact_on_a_superseded_build_schema_is_rejected(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    metadata = _agent_build_metadata() | {"schema": "ofca-extension-build/v3"}
    _write_agent_build_metadata(stage, metadata)

    assert "agent_build_metadata_schema_unexpected" in _codes(verify_runtime_files(stage))


def test_empty_legal_binding_declaration_does_not_satisfy_the_rule(tmp_path: Path) -> None:
    stage = _stage_runtime_tree(tmp_path)
    _write_agent_build_metadata(stage, _agent_build_metadata() | {"legal_bindings": {}})

    findings = verify_runtime_files(stage)

    assert {finding.detail for finding in findings if finding.code == "agent_release_declaration_invalid"} == {
        "legal_bindings.schema is missing or empty",
        "legal_bindings.source_revision is missing or empty",
        "legal_bindings.legal_bindings_digest is missing or empty",
    }, "an empty declaration must not pass as a recorded binding"


def test_missing_staging_root_returns_a_finding(tmp_path: Path) -> None:
    assert _codes(verify_runtime_files(tmp_path / "absent")) == {"staging_root_missing"}


@pytest.mark.parametrize("fault", ("renamed_synthetic_root", "wrong_origin", "wrong_metadata"))
def test_packaged_publication_resources_and_authority_are_verified(tmp_path: Path, fault: str) -> None:
    stage = _stage_runtime_tree(tmp_path)
    if fault == "renamed_synthetic_root":
        with tarfile.open(ROOT / "extension/vendor/local-authenticated-read-connector-0.6.0-rc.6.tgz") as archive:
            trust = json.loads(archive.extractfile("package/publication/vectors.json").read())["trust"]
        trust["roots"][0]["kid"] = "dipsy-signing-root-01"
        (stage / "_internal/app/security/signing-publication-trust.json").write_text(json.dumps(trust), encoding="utf-8")
    elif fault == "wrong_origin":
        target = stage / "_internal/app/core/signing-parameter-release.json"
        release = json.loads(target.read_text(encoding="utf-8"))
        release["origin"] = "https://untrusted.example"
        target.write_text(json.dumps(release), encoding="utf-8")
    else:
        metadata = _agent_build_metadata()
        metadata["signing_parameters"]["mode"] = "static"
        _write_agent_build_metadata(stage, metadata)
    findings = _codes(verify_runtime_files(stage))
    assert ("agent_release_declaration_invalid" if fault == "wrong_metadata" else "signing_publication_resource_invalid") in findings


def test_complete_synthetic_staging_tree_satisfies_policy(tmp_path: Path) -> None:
    findings = verify_runtime_files(_stage_runtime_tree(tmp_path))

    assert findings == (), "a complete synthetic staging tree must satisfy the policy"
