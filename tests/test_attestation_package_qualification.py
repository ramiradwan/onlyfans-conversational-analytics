"""Attestation qualifies the exact Store package for itself, or refuses.

Tests exercise the independent routing policy and the production precondition
chain against a real Store ZIP produced by the release packaging path, with a
loopback stand-in for the repository the release gate reads. A refusal must name
its own step and must stop before any key material is decoded.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import http.server
import io
import json
import os
import shutil
import struct
import subprocess
import threading
import urllib.parse
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from tools import engineering_attestation as producer
from tools import stage_published_agent

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat, pytest.mark.serial]


def test_workspace_policy_accepts_optional_release_fields_without_widening_origin(tmp_path, monkeypatch):
    path = tmp_path / "release.json"
    monkeypatch.setattr(producer, "CUSTOMER_RELEASE_CONFIG", path)
    release = {
        "schema": "ofca-customer-release/v2", "hosted_api_origin": "https://api.example.com",
        "setup_transfer_receiver_url": "https://api.example.com/public/onboarding/setup",
        "authentication_providers": ["default"],
        "support_channels": {"whatsapp": "https://help.example.com/"},
        "account_passkey": {"rp_id": "native-only.example.com"},
    }
    path.write_text(json.dumps(release), encoding="utf-8")
    manifest = {"host_permissions": ["http://bridge.localhost/*"],
                "externally_connectable": {"matches": ["http://bridge.localhost:17871/*"]}}
    assert producer._qualified_workspace_policy(manifest)
    assert not producer._qualified_workspace_policy({**manifest,
        "host_permissions": [*manifest["host_permissions"], "https://help.example.com/*"]})
    assert not producer._qualified_workspace_policy({**manifest,
        "host_permissions": [*manifest["host_permissions"], "https://native-only.example.com/*"]})
    for extra in ({"extra": True}, {"setup_transfer_receiver_url": "https://help.example.com/public/onboarding/setup"}):
        path.write_text(json.dumps({**release, **extra}), encoding="utf-8")
        assert not producer._qualified_workspace_policy(manifest)


ROOT = Path(__file__).resolve().parents[1]
EXTENSION_ROOT = ROOT / "extension"
FIXTURES = EXTENSION_ROOT / "tests" / "fixtures"
SIGNING_RULE_FIXTURE = FIXTURES / "packaged-signing-rule.json"
LEGAL_FIXTURE = FIXTURES / "legal-instrument-bindings.synthetic.json"
EDITION_FIXTURE = FIXTURES / "legal-instrument-bindings.editions.json"
PRIVACY_POLICY_URL = "https://legal-evidence.example.com/legal/privacy"

LEGAL_REPOSITORY = "test-owner/test-legal"
LEGAL_DOCUMENT_PATH = "compliance/cws/releases/2.0.1/legal-release-bindings.json"
INSTALLATION_TOKEN = "ghs-synthetic-installation-token"
# Revision B is deliberately not revision A. The Legal contract forbids Product
# requiring them to agree, so the chain must carry two values throughout.
FETCH_REVISION = "1f0d2c3b4a596877665544332211ffeeddccbbaa"
PRODUCER_SHA = "9988776655443322110000ffeeddccbbaa998877"
BASELINE_SHA = "a" * 40
SOURCE_COMMIT = "b" * 40
INSTALLER_BYTES = b"signed-installer"


def _openssl_executable() -> str:
    candidates = [
        shutil.which("openssl"),
        r"C:\Program Files\Git\usr\bin\openssl.exe",
        r"C:\Program Files\Git\mingw64\bin\openssl.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    pytest.skip("OpenSSL is not installed on this test host")


def _require_extension_toolchain() -> None:
    if not (EXTENSION_ROOT / "node_modules").is_dir():
        pytest.skip("extension dependencies are not installed")
    if shutil.which("node") is None:
        pytest.skip("Node.js is not installed on this test host")


def _build_environment() -> dict[str, str]:
    """The packaging environment CI provides.

    Match the hosted runners. Extension tests also verify identical ZIP bytes
    on either side of UTC, including the fixed DOS timestamp.
    """

    return os.environ | {"TZ": "UTC"}


def _run_extension_build(arguments: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", str(EXTENSION_ROOT / "build.mjs"), *arguments],
        cwd=EXTENSION_ROOT,
        env=_build_environment(),
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def customer_release_config(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    path = tmp_path_factory.mktemp("customer-release") / "customer-release.json"
    path.write_text(json.dumps({
        "schema": "ofca-customer-release/v2",
        "setup_transfer_receiver_url": "https://setup.example.com/public/onboarding/setup",
        "hosted_api_origin": "https://setup.example.com",
        "authentication_providers": ["default"],
    }), encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(producer, "CUSTOMER_RELEASE_CONFIG", path)
        yield path


@pytest.mark.parametrize("receiver_configured", [False, True])
def test_workspace_policy_names_no_hosted_origin(tmp_path, monkeypatch, receiver_configured):
    origin = "https://setup.example.com"
    receiver = origin + "/public/onboarding/setup" if receiver_configured else ""
    path = tmp_path / "customer-release.json"
    path.write_text(json.dumps({"schema": "ofca-customer-release/v2",
        "setup_transfer_receiver_url": receiver, "hosted_api_origin": origin,
        "authentication_providers": ["default"]}), encoding="utf-8")
    monkeypatch.setattr(producer, "CUSTOMER_RELEASE_CONFIG", path)
    matches = ["http://bridge.localhost:17871/*"]
    manifest = {"host_permissions": ["http://bridge.localhost/*"],
                "externally_connectable": {"matches": matches}}
    assert producer._qualified_workspace_policy(manifest)
    # Neither host access nor external messaging may name the hosted origin.
    for change in ({"host_permissions": ["http://bridge.localhost/*", origin + "/*"]},
                   {"externally_connectable": {"matches": matches + [origin + "/public/onboarding/installation-continuation"]}},
                   {"externally_connectable": {"matches": matches + ([receiver] if receiver else [origin + "/*"])}},
                   {"content_security_policy": {"extension_pages": "connect-src 'self' " + origin}}):
        assert not producer._qualified_workspace_policy({**manifest, **change}), change


def test_api_only_extension_build_omits_receiver_messaging_access(tmp_path):
    _require_extension_toolchain()
    origin = "https://setup.example.com"
    native_rp = "native-only.example.com"
    config = tmp_path / "customer-release.json"
    config.write_text(json.dumps({"schema": "ofca-customer-release/v2",
        "setup_transfer_receiver_url": "", "hosted_api_origin": origin,
        "authentication_providers": ["default"], "account_passkey": {"rp_id": native_rp}}), encoding="utf-8")
    output = tmp_path / "extension"
    arguments = [f"--outdir={output}", f"--customer-release-config={config}"]
    for flags in ([], ["--audit"]):
        result = _run_extension_build(arguments + flags)
        assert result.returncode == 0, result.stdout + result.stderr
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["host_permissions"] == ["http://bridge.localhost/*"]
    assert manifest["externally_connectable"] == {"matches": ["http://bridge.localhost:17871/*"]}
    assert origin not in json.dumps(manifest)
    assert all(native_rp.encode() not in artifact.read_bytes()
               for artifact in output.rglob("*") if artifact.is_file())


@pytest.fixture(scope="module")
def packaged_release(
    tmp_path_factory: pytest.TempPathFactory, customer_release_config: Path
) -> dict[str, Any]:
    """Keep package builds and audit controls isolated from the working extension."""

    _require_extension_toolchain()
    workspace = tmp_path_factory.mktemp("packaged-release")
    development = _run_extension_build([f"--outdir={workspace / 'development'}"])
    assert development.returncode == 0, development.stdout + development.stderr
    development_metadata = json.loads(
        (workspace / "development/build-meta.json").read_text(encoding="utf-8")
    )
    return {
        **_build_bound_package(workspace, customer_release_config, LEGAL_FIXTURE),
        "development_metadata": development_metadata,
    }


def _build_bound_package(workspace: Path, customer_release_config: Path, fixture: Path) -> dict[str, Any]:
    document = fixture.read_bytes()
    binding = json.loads(document)
    policy_url = binding["public_origin"] + binding["instruments"]["privacy_policy"]["public_url"]
    output = workspace / "store"
    packaged = _run_extension_build(
        [
            "--package",
            "--qualification",
            f"--outdir={output}",
            f"--legal-release-bindings={fixture}",
            f"--privacy-policy-url={policy_url}",
            f"--customer-release-config={customer_release_config}",
        ]
    )
    assert packaged.returncode == 0, packaged.stdout + packaged.stderr
    built = sorted(output.glob("conversation-analytics-*.zip"))
    assert len(built) == 1, built

    version = json.loads(
        (EXTENSION_ROOT / "manifest.json").read_text(encoding="utf-8")
    )["version"]
    filename = f"OnlyFans-Conversational-Analytics-Agent-{version}-chrome.zip"
    return {
        "version": version,
        "release_tag": f"v{version}",
        "filename": filename,
        "bytes": built[0].read_bytes(),
        "legal_document": document,
        "legal_digest": hashlib.sha256(document).hexdigest(),
        "legal_source_revision": binding["legal_repository_revision"],
    }


def _actions_artifact(
    store_zip: bytes, *, filename: str, version: str
) -> tuple[bytes, str]:
    """The Actions artifact the Windows package workflow publishes."""

    installer_name = f"OnlyFans-Conversational-Analytics-Setup-{version}-x64.exe"
    sums = (
        f"{hashlib.sha256(store_zip).hexdigest()} *{filename}\n"
        f"{hashlib.sha256(INSTALLER_BYTES).hexdigest()} *{installer_name}\n"
    ).encode("ascii")
    payload = io.BytesIO()
    entries = {
        filename: store_zip,
        installer_name: INSTALLER_BYTES,
        "sha256sums.txt": sums,
    }
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(entries.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    raw = payload.getvalue()
    return raw, f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _store_entries(store_zip: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(store_zip)) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


def _zero_external_attributes(archive: bytes) -> bytes:
    """Clear the external attributes zipfile insists on writing.

    ``ZipFile`` substitutes 0o600 for a zeroed attribute word, which the
    release packer does not, so the field is cleared in the central directory
    afterwards. Without this a repacked archive would be refused for its shape
    and never reach the check under test.
    """

    end = archive.rindex(b"PK\x05\x06")
    size, offset = struct.unpack_from("<II", archive, end + 12)
    data = bytearray(archive)
    cursor = offset
    while cursor < offset + size:
        assert data[cursor : cursor + 4] == b"PK\x01\x02"
        name, extra, comment = struct.unpack_from("<HHH", data, cursor + 28)
        struct.pack_into("<I", data, cursor + 38, 0)
        cursor += 46 + name + extra + comment
    assert cursor == offset + size
    return bytes(data)


def _rebuild_store_zip(entries: dict[str, bytes]) -> bytes:
    """Repack entries the way the release path packs them.

    Sorted names, the fixed 1980 timestamp and zeroed attributes, so a
    repacked archive is refused for its content rather than for its shape.
    """

    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, entries[name])
    return _zero_external_attributes(payload.getvalue())


def _qualified_zip(
    packaged_release: dict[str, Any], *, store_zip: bytes | None = None
) -> producer.QualifiedChromeZip:
    payload = packaged_release["bytes"] if store_zip is None else store_zip
    archive, digest = _actions_artifact(
        payload,
        filename=packaged_release["filename"],
        version=packaged_release["version"],
    )
    return producer.qualify_downloaded_artifact(
        archive,
        expected_server_digest=digest,
        release_tag=packaged_release["release_tag"],
    )


def _coordinates(
    packaged_release: dict[str, Any],
    *,
    expected_digest: str | None = None,
    source_revision: str | None = None,
    fetch_revision: str | None = None,
) -> producer.LegalBindingsCoordinates:
    return producer.resolve_legal_bindings_coordinates(
        source_revision=source_revision or packaged_release["legal_source_revision"],
        fetch_revision=fetch_revision or FETCH_REVISION,
        document_path=LEGAL_DOCUMENT_PATH,
        expected_digest=expected_digest or packaged_release["legal_digest"],
    )


@functools.cache
def _synthetic_signing_key() -> str:
    """A per-run key. The gate signs a real assertion, so it needs a real key,
    and no credential of any kind is checked in for it."""

    minted = subprocess.run(
        [
            "node",
            "-e",
            "const {generateKeyPairSync}=require('node:crypto');"
            "const {privateKey}=generateKeyPairSync('rsa',{modulusLength:2048});"
            "process.stdout.write(privateKey.export({type:'pkcs8',format:'pem'}))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return base64.b64encode(minted.stdout.encode("ascii")).decode("ascii")


class _LegalRepository:
    """A loopback stand-in for the Legal repository routes the gate reads."""

    def __init__(self, document: bytes, source_revision: str) -> None:
        self.document = document
        self.source_revision = source_revision
        self.document_requests = 0


@contextmanager
def _legal_repository(document: bytes, source_revision: str) -> Iterator[
    tuple[str, _LegalRepository]
]:
    state = _LegalRepository(document, source_revision)
    contents_path = f"/repos/{LEGAL_REPOSITORY}/contents/{LEGAL_DOCUMENT_PATH}"

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            return

        def _respond(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802 - http.server's interface
            if self.path.endswith("/access_tokens"):
                body = json.dumps({"token": INSTALLATION_TOKEN}).encode()
                self._respond(201, body)
                return
            self._respond(404, b"{}")

        def do_GET(self) -> None:  # noqa: N802 - http.server's interface
            path, _, query = self.path.partition("?")
            commit_route = (
                f"/repos/{LEGAL_REPOSITORY}/commits/{state.source_revision}"
            )
            if path == commit_route:
                body = json.dumps({"sha": state.source_revision}).encode()
                self._respond(200, body)
                return
            authorized = (
                self.headers.get("authorization") == f"Bearer {INSTALLATION_TOKEN}"
            )
            if authorized and path == contents_path and query == f"ref={FETCH_REVISION}":
                state.document_requests += 1
                self._respond(200, state.document)
                return
            self._respond(404, b"{}")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _gate_environment(base_url: str) -> dict[str, str]:
    environment = os.environ | {
        "PRODUCT_REVISION": PRODUCER_SHA,
        "GITHUB_SHA": PRODUCER_SHA,
        "LEGAL_BINDINGS_API_BASE_URL": base_url,
        "LEGAL_BINDINGS_REPOSITORY": LEGAL_REPOSITORY,
        "LEGAL_BINDINGS_APP_ID": "1234",
        "LEGAL_BINDINGS_APP_PRIVATE_KEY_B64": _synthetic_signing_key(),
        "LEGAL_BINDINGS_INSTALLATION_ID": "424242",
    }
    environment.pop("GITHUB_WORKSPACE", None)
    return environment


def test_every_precondition_refuses_with_its_own_exit_code() -> None:
    """A shared exit code would make two refusals indistinguishable."""

    codes = producer.QUALIFICATION_EXIT_CODES
    assert len(set(codes.values())) == len(codes)
    assert set(codes) == {
        producer.STEP_LEGAL_COORDINATES,
        producer.STEP_LEGAL_RETRIEVAL,
        producer.STEP_LEGAL_DIGEST,
        producer.STEP_SIGNING_RULE,
        producer.STEP_PRIVACY_POLICY,
        producer.STEP_PACKAGE_AUDIT,
        producer.STEP_ARTIFACT_DIGEST,
        producer.STEP_PACKAGE_QUALIFICATION,
    }
    # 0 and 1 are success and an unhandled error; 2 is a plain contract refusal.
    assert min(codes.values()) > 2


def test_the_exact_store_package_qualifies_end_to_end(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """The positive control: the whole chain runs, so its refusals mean something."""

    chrome_zip = _qualified_zip(packaged_release)
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, state):
        release = producer.qualify_store_release(
            chrome_zip,
            _coordinates(packaged_release),
            temporary_root=tmp_path,
            audit_package=True,
            environment=_gate_environment(base_url),
        )
    assert state.document_requests == 1
    assert release.artifact_sha256 == hashlib.sha256(
        packaged_release["bytes"]
    ).hexdigest()
    assert release.legal_bindings.digest == packaged_release["legal_digest"]
    assert release.legal_bindings.source_revision == (
        packaged_release["legal_source_revision"]
    )
    assert release.legal_bindings.fetch_revision == FETCH_REVISION
    assert release.legal_bindings.source_revision != release.legal_bindings.fetch_revision
    assert release.signing_parameters.trust_sha256 == (
        chrome_zip.metadata["signing_parameters"]["trust_sha256"]
    )
    assert release.privacy_policy.url == PRIVACY_POLICY_URL


def test_edition_package_qualifies_and_stages_with_its_own_policy(
    customer_release_config, tmp_path, monkeypatch
):
    _require_extension_toolchain()
    customer = tmp_path / "customer.json"
    customer.write_text(json.dumps({
        **json.loads(customer_release_config.read_bytes()),
        "support_channels": {"whatsapp": "https://help.example.com/"},
    }), encoding="utf-8")
    monkeypatch.setattr(producer, "CUSTOMER_RELEASE_CONFIG", customer)
    package = _build_bound_package(tmp_path, customer, EDITION_FIXTURE)
    chrome_zip = _qualified_zip(package)
    with _legal_repository(
        package["legal_document"], package["legal_source_revision"]
    ) as (base_url, state):
        release = producer.qualify_store_release(
            chrome_zip, _coordinates(package), temporary_root=tmp_path,
            audit_package=True, environment=_gate_environment(base_url),
        )
    assert state.document_requests == 1
    binding = json.loads(package["legal_document"])
    policy_hash = binding["instruments"]["privacy_policy"]["rendered_sha256"]
    policy_url = f"{binding['public_origin']}/legal/editions/{policy_hash}"
    assert release.legal_bindings.schema == producer.EDITION_BINDINGS_SCHEMA
    assert release.privacy_policy.url == policy_url
    assert release.legal_bindings.digest == package["legal_digest"]

    extension = tmp_path / "extension"
    extension.mkdir()
    shutil.copyfile(EXTENSION_ROOT / "manifest.json", extension / "manifest.json")
    (extension / "released-package.json").write_text(json.dumps({
        "source_revision": SOURCE_COMMIT, "version": package["version"],
    }), encoding="utf-8")
    artifact = tmp_path / package["filename"]
    artifact.write_bytes(package["bytes"])
    monkeypatch.setenv("PUBLISHED_AGENT_ZIP", str(artifact))
    monkeypatch.setenv("PUBLISHED_AGENT_VERSION", package["version"])
    monkeypatch.setenv("PUBLISHED_AGENT_SOURCE", SOURCE_COMMIT)
    monkeypatch.setenv("PUBLISHED_AGENT_DIGEST", release.artifact_sha256)
    staged = tmp_path / "staged"
    with pytest.raises(ValueError, match="privacy policy differs"):
        stage_published_agent.stage(staged, customer, EDITION_FIXTURE, PRIVACY_POLICY_URL, tmp_path)
    assert not staged.exists()
    stage_published_agent.stage(staged, customer, EDITION_FIXTURE, policy_url, tmp_path)
    assert set(p.name for p in staged.iterdir()) == {"manifest.json", "build-meta.json"}
    assert json.loads((staged / "build-meta.json").read_bytes())["legal_bindings"] == {
        "schema": producer.EDITION_BINDINGS_SCHEMA,
        "source_revision": package["legal_source_revision"],
        "legal_bindings_digest": package["legal_digest"],
    }


def test_package_audit_rejects_different_support_or_routing(packaged_release, tmp_path, monkeypatch):
    from tools.stage_customer_release import stage_customer_release

    staged = tmp_path / "customer-release.json"
    stage_customer_release(producer.CUSTOMER_RELEASE_CONFIG, staged,
                           '{"whatsapp":"https://help.example.com/contact"}')
    artifact = tmp_path / packaged_release["filename"]
    artifact.write_bytes(packaged_release["bytes"])
    producer.run_package_audit(artifact=artifact, legal_bindings=LEGAL_FIXTURE)
    monkeypatch.setenv("AUDIT_CUSTOMER_RELEASE_CONFIG", str(staged))
    with pytest.raises(producer.QualificationError) as refusal:
        producer.run_package_audit(artifact=artifact, legal_bindings=LEGAL_FIXTURE)
    assert refusal.value.step == producer.STEP_PACKAGE_AUDIT
    changed = json.loads(staged.read_bytes())
    changed["hosted_api_origin"] = "https://other.example.com"
    staged.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(producer.QualificationError, match="only public support"):
        producer.run_package_audit(artifact=artifact, legal_bindings=LEGAL_FIXTURE)


def test_a_flipped_byte_in_the_store_package_never_reaches_the_chain(
    packaged_release: dict[str, Any],
) -> None:
    """One flipped byte in a packaged file, repacked and re-summed around it."""

    entries = _store_entries(packaged_release["bytes"])
    target = sorted(name for name in entries if name != "build-meta.json")[0]
    mutated_entry = bytearray(entries[target])
    mutated_entry[0] ^= 0x01
    entries[target] = bytes(mutated_entry)

    with pytest.raises(producer.ContractError) as refusal:
        _qualified_zip(packaged_release, store_zip=_rebuild_store_zip(entries))
    assert f"extension output digest mismatch for {target}" in str(refusal.value)
    # It is refused for its content by the artifact qualification, before any
    # Legal coordinate is read, so it is a plain contract refusal.
    assert not isinstance(refusal.value, producer.QualificationError)


def test_a_self_consistent_package_still_has_to_pass_the_audit(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """A repacked ZIP whose own metadata agrees with its mutated content.

    Nothing an upstream job could claim makes this qualify: the metadata is
    internally consistent, so only running the controlled audit against these
    exact bytes refuses it.
    """

    entries = _store_entries(packaged_release["bytes"])
    # Break the audited Preview control without depending on its display copy.
    workspace = entries["setup.html"].replace(
        b'id="messages-count"', b'id="messages-total"', 1
    )
    assert workspace != entries["setup.html"]
    entries["setup.html"] = workspace
    metadata = json.loads(entries["build-meta.json"].decode("utf-8"))
    metadata["outputs"]["setup.html"] = f"sha256:{hashlib.sha256(workspace).hexdigest()}"
    entries["build-meta.json"] = json.dumps(metadata, indent=2).encode("utf-8") + b"\n"

    chrome_zip = _qualified_zip(
        packaged_release, store_zip=_rebuild_store_zip(entries)
    )
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, _):
        with pytest.raises(producer.QualificationError) as refusal:
            producer.qualify_store_release(
                chrome_zip,
                _coordinates(packaged_release),
                temporary_root=tmp_path,
                audit_package=True,
                environment=_gate_environment(base_url),
            )
    assert refusal.value.step == producer.STEP_PACKAGE_AUDIT
    assert refusal.value.exit_code == 13


@pytest.mark.parametrize("field", ["host_permissions", "externally_connectable", "web_accessible_resources", "content_security_policy"])
def test_package_cannot_choose_its_own_hosted_workspace_origin(packaged_release, field):
    entries = _store_entries(packaged_release["bytes"])
    manifest = json.loads(entries["manifest.json"])
    if field == "host_permissions":
        manifest[field].append("https://another.example.com/*")
    elif field == "externally_connectable":
        manifest[field]["matches"].append("https://another.example.com/public/onboarding/setup")
    elif field == "web_accessible_resources":
        manifest[field][0]["matches"] = ["<all_urls>"]
    else:
        manifest[field]["extension_pages"] = manifest[field]["extension_pages"].replace("frame-ancestors 'none';", "")
    entries["manifest.json"] = json.dumps(manifest).encode()
    metadata = json.loads(entries["build-meta.json"])
    metadata["outputs"]["manifest.json"] = (
        "sha256:" + hashlib.sha256(entries["manifest.json"]).hexdigest()
    )
    entries["build-meta.json"] = json.dumps(metadata).encode()
    with pytest.raises(producer.ContractError, match="qualified companion transport policy"):
        _qualified_zip(packaged_release, store_zip=_rebuild_store_zip(entries))


def test_a_store_zip_substituted_after_the_audit_is_refused(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """The digest is recomputed over the bytes the audit ran against."""

    audited = tmp_path / packaged_release["filename"]
    audited.write_bytes(packaged_release["bytes"])
    expected = hashlib.sha256(packaged_release["bytes"]).hexdigest()
    assert producer.recompute_store_zip_digest(audited, expected=expected) == expected

    substituted = bytearray(packaged_release["bytes"])
    substituted[len(substituted) // 2] ^= 0x01
    audited.write_bytes(bytes(substituted))
    with pytest.raises(producer.QualificationError) as refusal:
        producer.recompute_store_zip_digest(audited, expected=expected)
    assert refusal.value.step == producer.STEP_ARTIFACT_DIGEST
    assert refusal.value.exit_code == 14


def test_a_document_that_cannot_be_retrieved_refuses_under_its_own_step(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """A retrieval failure stays distinguishable from a digest failure."""

    chrome_zip = _qualified_zip(packaged_release)
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, state):
        with pytest.raises(producer.QualificationError) as refusal:
            producer.qualify_store_release(
                chrome_zip,
                # Revision B names a fetch revision the repository will not
                # serve the document at.
                _coordinates(packaged_release, fetch_revision="c" * 40),
                temporary_root=tmp_path,
                audit_package=True,
                environment=_gate_environment(base_url),
            )
    assert state.document_requests == 0
    assert refusal.value.step == producer.STEP_LEGAL_RETRIEVAL
    assert refusal.value.exit_code == 11


def test_publication_trust_the_artifact_does_not_carry_is_refused(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """Publication trust provenance refuses under its own step, not the ZIP's."""

    entries = _store_entries(packaged_release["bytes"])
    metadata = json.loads(entries["build-meta.json"].decode("utf-8"))
    assert metadata["signing_parameters"]["mode"] == "verified"
    metadata["signing_parameters"]["trust_sha256"] = "f" * 64
    entries["build-meta.json"] = json.dumps(metadata, indent=2).encode("utf-8") + b"\n"

    chrome_zip = _qualified_zip(
        packaged_release, store_zip=_rebuild_store_zip(entries)
    )
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, _):
        with pytest.raises(producer.QualificationError) as refusal:
            producer.qualify_store_release(
                chrome_zip,
                _coordinates(packaged_release),
                temporary_root=tmp_path,
                audit_package=True,
                environment=_gate_environment(base_url),
            )
    assert refusal.value.step == producer.STEP_SIGNING_RULE
    assert refusal.value.exit_code == 16
    assert refusal.value.exit_code != producer.QUALIFICATION_EXIT_CODES[
        producer.STEP_ARTIFACT_DIGEST
    ]


@pytest.mark.parametrize("fault", ["missing_trust", "wrong_origin", "malformed_trust", "unbound_trust", "raw_rule"])
def test_packaged_publication_authority_refuses_altered_artifact_bytes(
    packaged_release: dict[str, Any], tmp_path: Path, fault: str
) -> None:
    entries = _store_entries(packaged_release["bytes"])
    if fault == "missing_trust":
        del entries["signing-publication-trust.json"]
    elif fault == "wrong_origin":
        release = json.loads(entries["signing-parameter-release.json"])
        release["origin"] = "https://untrusted.example"
        entries["signing-parameter-release.json"] = json.dumps(release).encode()
    elif fault == "malformed_trust":
        entries["signing-publication-trust.json"] = b'{"schema":'
    elif fault == "unbound_trust":
        from app.security.signing_parameter_publications import canonical
        literal = base64.b64encode(canonical(json.loads(entries["signing-publication-trust.json"])))
        assert entries["background.js"].count(literal) == 1
        entries["background.js"] = entries["background.js"].replace(literal, b"altered-public-trust")
    else:
        entries["packaged-signing-rule.json"] = SIGNING_RULE_FIXTURE.read_bytes()
    # Make the artifact internally consistent so the authority check, rather
    # than an earlier output checksum check, has to detect the substitution.
    metadata = json.loads(entries["build-meta.json"])
    metadata["outputs"] = {
        name: "sha256:" + hashlib.sha256(raw).hexdigest()
        for name, raw in entries.items() if name != "build-meta.json"
    }
    entries["build-meta.json"] = json.dumps(metadata, indent=2).encode() + b"\n"
    chrome_zip = _qualified_zip(packaged_release, store_zip=_rebuild_store_zip(entries))
    with pytest.raises(producer.QualificationError) as refusal:
        producer.qualify_packaged_signing_parameters(chrome_zip)
    assert refusal.value.step == producer.STEP_SIGNING_PARAMETERS
    assert refusal.value.exit_code == 16


def test_a_privacy_policy_url_outside_the_legal_instrument_is_refused(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """The shipped URL must be the verified instrument's own public route."""

    entries = _store_entries(packaged_release["bytes"])
    config = json.loads(entries["extension-config.json"].decode("utf-8"))
    assert config["privacy_policy_url"] == PRIVACY_POLICY_URL
    config["privacy_policy_url"] = "https://legal-evidence.example.com/legal/other"
    replacement = json.dumps(config, indent=2).encode("utf-8") + b"\n"
    entries["extension-config.json"] = replacement
    metadata = json.loads(entries["build-meta.json"].decode("utf-8"))
    metadata["outputs"]["extension-config.json"] = (
        f"sha256:{hashlib.sha256(replacement).hexdigest()}"
    )
    entries["build-meta.json"] = json.dumps(metadata, indent=2).encode("utf-8") + b"\n"

    chrome_zip = _qualified_zip(
        packaged_release, store_zip=_rebuild_store_zip(entries)
    )
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, state):
        with pytest.raises(producer.QualificationError) as refusal:
            producer.qualify_store_release(
                chrome_zip,
                _coordinates(packaged_release),
                temporary_root=tmp_path,
                audit_package=True,
                environment=_gate_environment(base_url),
            )
    # The Legal document was retrieved and accepted, so the refusal is the
    # packaged URL disagreeing with it rather than a retrieval failure.
    assert state.document_requests == 1
    assert refusal.value.step == producer.STEP_PRIVACY_POLICY
    assert refusal.value.exit_code == 17


def test_a_development_artifact_can_never_qualify(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """The development path records no bindings, and refuses before retrieval."""

    metadata = packaged_release["development_metadata"]
    assert metadata["legal_bindings"] is None
    assert metadata["signing_rule"] is None
    assert metadata["privacy_policy_configured"] is False

    development_zip = producer.QualifiedChromeZip(
        filename=packaged_release["filename"],
        version=packaged_release["version"],
        sha256=hashlib.sha256(packaged_release["bytes"]).hexdigest(),
        size_bytes=len(packaged_release["bytes"]),
        bytes=packaged_release["bytes"],
        actions_archive_sha256="c" * 64,
        entries={},
        metadata=metadata,
    )
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, state):
        with pytest.raises(producer.QualificationError) as refusal:
            producer.qualify_store_release(
                development_zip,
                _coordinates(packaged_release),
                temporary_root=tmp_path,
                audit_package=True,
                environment=_gate_environment(base_url),
            )
    assert refusal.value.step == producer.STEP_LEGAL_COORDINATES
    assert refusal.value.exit_code == 10
    # No coordinate, and no retrieval, can rescue it: it refused before either.
    assert state.document_requests == 0
    # The release filename is a second, independent barrier: the development
    # bundle is not named as a Store candidate.
    assert producer.AGENT_ZIP.fullmatch(
        f"agent-development-unpacked-{packaged_release['version']}.zip"
    ) is None


def test_a_source_revision_the_artifact_was_not_packaged_against_is_refused(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """Revision A is compared against the artifact before any retrieval runs."""

    chrome_zip = _qualified_zip(packaged_release)
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, state):
        with pytest.raises(producer.QualificationError) as refusal:
            producer.qualify_store_release(
                chrome_zip,
                _coordinates(packaged_release, source_revision="e" * 40),
                temporary_root=tmp_path,
                audit_package=True,
                environment=_gate_environment(base_url),
            )
    assert refusal.value.step == producer.STEP_LEGAL_COORDINATES
    assert state.document_requests == 0


@pytest.mark.parametrize(("field", "replacement", "reason"), [
    ("legal_bindings_digest", "b" * 64, "recomputed here"),
    ("schema", producer.EDITION_BINDINGS_SCHEMA, "schema differs"),
])
def test_the_embedded_block_is_compared_against_the_recomputed_digest(
    packaged_release: dict[str, Any], tmp_path: Path, field: str, replacement: str, reason: str
) -> None:
    """The coordinates and the retrieved document agree; the artifact does not.

    The embedded block is edited in the packaged bytes, which the build
    metadata carries no digest of, so the archive qualifies structurally and
    the recomputed digest is what refuses its claim about which Legal document
    it binds.
    """

    entries = _store_entries(packaged_release["bytes"])
    metadata = json.loads(entries["build-meta.json"].decode("utf-8"))
    assert metadata["legal_bindings"]["legal_bindings_digest"] == (
        packaged_release["legal_digest"]
    )
    metadata["legal_bindings"][field] = replacement
    entries["build-meta.json"] = json.dumps(metadata, indent=2).encode("utf-8") + b"\n"
    disagreeing = _qualified_zip(
        packaged_release, store_zip=_rebuild_store_zip(entries)
    )

    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, state):
        with pytest.raises(producer.QualificationError) as refusal:
            producer.qualify_store_release(
                disagreeing,
                _coordinates(packaged_release),
                temporary_root=tmp_path,
                audit_package=True,
                environment=_gate_environment(base_url),
            )
    # The document really was retrieved and really did match its coordinate,
    # so only the comparison against the embedded block can be refusing.
    assert state.document_requests == 1
    assert refusal.value.step == producer.STEP_LEGAL_DIGEST
    assert refusal.value.exit_code == 12
    assert reason in str(refusal.value)


def test_the_embedded_block_is_compared_against_the_retrieved_document(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """The retrieved bytes decide, and disagreement is a failure, not a warning."""

    served = json.loads(packaged_release["legal_document"])
    served["instruments"]["privacy_policy"]["version"] = "9.9.9"
    canonical = json.dumps(
        served, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    assert hashlib.sha256(canonical).hexdigest() != packaged_release["legal_digest"]

    chrome_zip = _qualified_zip(packaged_release)
    with _legal_repository(
        canonical, packaged_release["legal_source_revision"]
    ) as (base_url, state):
        with pytest.raises(producer.QualificationError) as refusal:
            producer.qualify_store_release(
                chrome_zip,
                _coordinates(packaged_release),
                temporary_root=tmp_path,
                audit_package=True,
                environment=_gate_environment(base_url),
            )
    assert state.document_requests == 1
    assert refusal.value.step == producer.STEP_LEGAL_DIGEST
    assert refusal.value.exit_code == 12


def test_a_duplicated_member_in_the_legal_document_is_refused(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """The serializer alone cannot see a duplicate; the call site's byte
    comparison is what rejects it, so the coordinates are set to the duplicated
    bytes' own digest and canonicality is the only thing left to refuse."""

    document = packaged_release["legal_document"].decode("ascii")
    duplicated = document.replace(
        '"schema":', '"schema":"ofca-legal-instrument-bindings/v1","schema":', 1
    ).encode("ascii")
    assert json.loads(duplicated)["schema"] == "ofca-legal-instrument-bindings/v1"
    duplicated_digest = hashlib.sha256(duplicated).hexdigest()

    chrome_zip = _qualified_zip(packaged_release)
    with _legal_repository(
        duplicated, packaged_release["legal_source_revision"]
    ) as (base_url, state):
        with pytest.raises(producer.QualificationError) as refusal:
            producer.qualify_legal_bindings(
                producer.QualifiedChromeZip(
                    filename=chrome_zip.filename,
                    version=chrome_zip.version,
                    sha256=chrome_zip.sha256,
                    size_bytes=chrome_zip.size_bytes,
                    bytes=chrome_zip.bytes,
                    actions_archive_sha256=chrome_zip.actions_archive_sha256,
                    entries=chrome_zip.entries,
                    metadata=dict(chrome_zip.metadata)
                    | {
                        "legal_bindings": dict(chrome_zip.metadata["legal_bindings"])
                        | {"legal_bindings_digest": duplicated_digest}
                    },
                ),
                _coordinates(packaged_release, expected_digest=duplicated_digest),
                output=tmp_path / "legal-release-bindings.json",
                runner_temp=tmp_path,
                environment=_gate_environment(base_url),
            )
    assert state.document_requests == 1
    assert refusal.value.step == producer.STEP_LEGAL_DIGEST
    assert "not stored in its canonical form" in str(refusal.value)


def test_the_signed_payload_binds_the_qualified_artifact_and_nothing_more(
    packaged_release: dict[str, Any], tmp_path: Path
) -> None:
    """The payload is signed with a key minted here and discarded with the test.

    The release coordinates below are asserted against the qualified release
    rather than the document: the consumer's v1 schema defines no member for
    them, so they gate the signature instead of travelling inside it.
    """

    chrome_zip = _qualified_zip(packaged_release)
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, _):
        release = producer.qualify_store_release(
            chrome_zip,
            _coordinates(packaged_release),
            temporary_root=tmp_path,
            audit_package=True,
            environment=_gate_environment(base_url),
        )

    source = producer.QualifiedSource(
        run_id=42,
        run_attempt=2,
        product_ci_run_id=43,
        source_commit=SOURCE_COMMIT,
        artifact_id=91,
        artifact_name=f"windows-package-{packaged_release['release_tag']}",
        artifact_server_digest="sha256:" + "c" * 64,
        archive_download_url="https://api.github.com/artifact/91",
    )
    projection = producer.ReviewProjection(
        source_commit="e" * 40,
        current_commit="f" * 40,
        digest="1" * 64,
        value={"state": "reviewed"},
    )
    attestation = producer.build_attestation_document(
        source=source,
        release=release,
        projection=projection,
        attestation_id="chrome-extension-99-1",
        signed_at="2026-01-01T00:00:00Z",
    )

    assert set(attestation) <= producer.ATTESTATION_V1_MEMBERS
    assert attestation["commit_hash"] == SOURCE_COMMIT
    assert attestation["artifact"]["filename"] == packaged_release["filename"]
    assert attestation["artifact"]["sha256"] == hashlib.sha256(
        packaged_release["bytes"]
    ).hexdigest()
    bindings = release.legal_bindings
    assert bindings.schema == producer.LEGAL_BINDINGS_SCHEMA
    assert bindings.source_revision == packaged_release["legal_source_revision"]
    assert bindings.fetch_revision == FETCH_REVISION
    assert bindings.source_revision != bindings.fetch_revision
    assert bindings.document_path == LEGAL_DOCUMENT_PATH
    assert bindings.digest == packaged_release["legal_digest"]
    assert release.signing_parameters.trust_sha256 == (
        chrome_zip.metadata["signing_parameters"]["trust_sha256"]
    )
    assert release.privacy_policy.url == PRIVACY_POLICY_URL

    openssl = _openssl_executable()
    private_key, public_key = _ephemeral_signer(tmp_path)
    payload = producer.attestation_signing_payload(attestation)
    signature = producer.sign_ed25519(payload, private_key, openssl=openssl)
    producer.verify_ed25519(payload, signature, public_key, openssl=openssl)


def _ephemeral_signer(directory: Path) -> tuple[Path, Path]:
    """Mint an Ed25519 key inside the test; the production key is never used."""

    private = ed25519.Ed25519PrivateKey.generate()
    private_path = directory / "ephemeral-private.pem"
    public_path = directory / "ephemeral-public.pem"
    private_path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public_path.write_bytes(
        private.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    return private_path, public_path


class _ProducerApi:
    """The Actions API surface the signer reads, and nothing else."""

    def __init__(self, *, archive: bytes, digest: str, release_tag: str) -> None:
        self.archive = archive
        self.digest = digest
        self.release_tag = release_tag
        self.downloads = 0
        self.run: dict[str, Any] = {
            "workflow_id": 77,
            "path": producer.WINDOWS_PACKAGE_WORKFLOW,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "head_branch": release_tag,
            "head_repository": {"full_name": producer.PRODUCT_REPOSITORY},
            "head_sha": SOURCE_COMMIT,
            "run_attempt": 2,
        }
        self.jobs = [
            {
                "name": name,
                "status": "completed",
                "conclusion": "success",
                "run_id": 42,
                "head_sha": SOURCE_COMMIT,
            }
            for name in sorted(producer.REQUIRED_WINDOWS_JOB_NAMES)
        ]
        self.product_ci_jobs = [
            {
                "id": 4300 + index,
                "name": name,
                "run_attempt": 1,
                "status": "completed",
                "conclusion": "success",
                "run_id": 43,
                "head_sha": SOURCE_COMMIT,
            }
            for index, name in enumerate(sorted(producer.REQUIRED_PRODUCT_CI_JOB_NAMES))
        ]
        # This producer run's own jobs, as the Actions API reports them.
        self.producer_jobs = [
            {
                "id": 7000 + offset,
                "name": name,
                "status": "completed",
                "conclusion": "success",
                "run_id": 99,
                "run_attempt": 1,
                "head_sha": PRODUCER_SHA,
            }
            for offset, name in enumerate(sorted(producer.PRODUCER_JOB_NAMES))
        ]

    def get(self, path: str) -> Any:
        if path.endswith("/git/ref/heads/main"):
            return {"object": {"type": "commit", "sha": PRODUCER_SHA}}
        if path.endswith("/actions/runs/42"):
            return self.run
        if path.endswith("/actions/workflows/77"):
            return {"id": 77, "path": producer.WINDOWS_PACKAGE_WORKFLOW}
        if path.endswith("/actions/workflows/ci.yml"):
            return {
                "id": 88,
                "path": producer.PRODUCT_CI_WORKFLOW,
                "state": "active",
            }
        if "/actions/workflows/88/runs?" in path:
            return {
                "total_count": 1,
                "workflow_runs": [
                    {
                        "id": 43,
                        "workflow_id": 88,
                        "path": producer.PRODUCT_CI_WORKFLOW,
                        "event": "push",
                        "status": "completed",
                        "conclusion": "success",
                        "head_branch": producer.PRODUCT_DEFAULT_BRANCH,
                        "head_sha": SOURCE_COMMIT,
                        "run_attempt": 1,
                        "repository": {"full_name": producer.PRODUCT_REPOSITORY},
                        "head_repository": {
                            "full_name": producer.PRODUCT_REPOSITORY
                        },
                    }
                ],
            }
        if path.endswith("/actions/runs/43/jobs?filter=all&per_page=100&page=1"):
            return {
                "total_count": len(self.product_ci_jobs),
                "jobs": self.product_ci_jobs,
            }
        if path.endswith(f"/git/commits/{SOURCE_COMMIT}"):
            return {"tree": {"sha": "1" * 40}}
        for tree_sha, name, kind, mode, sha in (
            ("1", ".github", "tree", "040000", "2"),
            ("2", "workflows", "tree", "040000", "3"),
            ("3", "ci.yml", "blob", "100644", "4"),
        ):
            if path.endswith(f"/git/trees/{tree_sha * 40}"):
                return {"tree": [{"path": name, "type": kind, "mode": mode, "sha": sha * 40}]}
        if path.endswith(f"/git/blobs/{'4' * 40}"):
            source = ("name: CI\njobs:\n" + "".join(
                f"  {name}:\n    runs-on: ubuntu-latest\n"
                for name in sorted(producer.REQUIRED_PRODUCT_CI_JOB_NAMES)
            )).encode()
            return {"encoding": "base64", "size": len(source),
                    "content": base64.b64encode(source).decode()}
        if path.endswith("/actions/runs/42/attempts/2/jobs?per_page=100"):
            return {"total_count": len(self.jobs), "jobs": self.jobs}
        if path.endswith("/actions/runs/99/attempts/1/jobs?per_page=100"):
            return {
                "total_count": len(self.producer_jobs),
                "jobs": self.producer_jobs,
            }
        if path.endswith("/actions/runs/42/artifacts?per_page=100"):
            artifacts = [
                {
                    "id": 90,
                    "name": f"windows-package-unsigned-{self.release_tag}",
                    "expired": False,
                    "digest": "sha256:" + "d" * 64,
                    "archive_download_url": "https://api.github.com/artifact/90",
                },
                {
                    "id": 91,
                    "name": f"windows-package-{self.release_tag}",
                    "expired": False,
                    "digest": self.digest,
                    "archive_download_url": "https://api.github.com/artifact/91",
                },
            ]
            return {"total_count": len(artifacts), "artifacts": artifacts}
        if "/git/ref/tags/" in path:
            return {"object": {"type": "commit", "sha": SOURCE_COMMIT}}
        if "/compare/" in path:
            return {"status": "ahead"}
        raise AssertionError(path)

    def download(self, path: str, destination: Path) -> None:
        assert urllib.parse.urlsplit(path).path.endswith("/91/zip"), path
        self.downloads += 1
        destination.write_bytes(self.archive)


def _signer_environment(base_url: str, temp_parent: Path) -> dict[str, str]:
    return _gate_environment(base_url) | {
        "GITHUB_TOKEN": "synthetic-product-token",
        "GITHUB_REF": f"refs/heads/{producer.PRODUCT_DEFAULT_BRANCH}",
        "GITHUB_SHA": PRODUCER_SHA,
        "PRODUCER_WORKFLOW_SHA": PRODUCER_SHA,
        "PRODUCER_CONTROL_BASELINE_SHA": BASELINE_SHA,
        "GITHUB_RUN_ID": "99",
        "GITHUB_RUN_ATTEMPT": "1",
        "REVIEW_REPOSITORY": "review-owner/evidence-control",
        "REVIEW_DEFAULT_BRANCH": "trunk",
        "REVIEW_PROJECTION_PATH": "projection/review-state.json",
        "REVIEW_PROJECTION_DIGEST_PATH": "projection/review-state.sha256",
        "TMPDIR": str(temp_parent),
        "TEMP": str(temp_parent),
        "TMP": str(temp_parent),
    }


def test_the_qualify_package_command_runs_the_controlled_audit(
    packaged_release: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The audit's only production caller, driven through the CLI the job runs."""

    archive, digest = _actions_artifact(
        packaged_release["bytes"],
        filename=packaged_release["filename"],
        version=packaged_release["version"],
    )
    api = _ProducerApi(
        archive=archive, digest=digest, release_tag=packaged_release["release_tag"]
    )
    audited: list[Path] = []
    real_audit = producer.run_package_audit

    def recording_audit(**kwargs: Any) -> str:
        audited.append(kwargs["artifact"])
        return real_audit(**kwargs)

    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(producer, "GitHubApi", lambda *_, **__: api)
    monkeypatch.setattr(producer, "run_package_audit", recording_audit)

    temp_parent = tmp_path / "qualify-temp"
    temp_parent.mkdir()
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, state):
        for name, value in _signer_environment(base_url, temp_parent).items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
        exit_code = producer.main(
            [
                "qualify-package",
                "--windows-package-run-id",
                "42",
                "--release-tag",
                packaged_release["release_tag"],
                "--legal-repository-revision",
                packaged_release["legal_source_revision"],
                "--legal-bindings-repository-revision",
                FETCH_REVISION,
                "--legal-bindings-path",
                LEGAL_DOCUMENT_PATH,
                "--legal-bindings-digest",
                packaged_release["legal_digest"],
            ]
        )

    assert exit_code == 0
    assert api.downloads == 1
    assert state.document_requests == 1
    assert [path.name for path in audited] == [packaged_release["filename"]]
    reported = capsys.readouterr().out
    assert hashlib.sha256(packaged_release["bytes"]).hexdigest() in reported


def _run_signer(
    packaged_release: dict[str, Any],
    api: "_ProducerApi",
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source_revision: str,
) -> tuple[int, list[str], list[bytes], Path, int]:
    """Drive the real signing command, watching for key use and signatures."""

    decoded: list[str] = []
    signed: list[bytes] = []

    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(producer, "GitHubApi", lambda *_, **__: api)
    monkeypatch.setattr(
        producer,
        "_decode_secret_to_file",
        lambda name, destination: decoded.append(name),
    )
    monkeypatch.setattr(
        producer,
        "sign_ed25519",
        lambda payload, key, **_: signed.append(payload) or b"signature",
    )

    temp_parent = tmp_path / "signer-temp"
    temp_parent.mkdir()
    with _legal_repository(
        packaged_release["legal_document"], packaged_release["legal_source_revision"]
    ) as (base_url, state):
        for name, value in _signer_environment(base_url, temp_parent).items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
        exit_code = producer.main(
            [
                "sign-and-handoff",
                "--windows-package-run-id",
                "42",
                "--release-tag",
                packaged_release["release_tag"],
                "--legal-repository-revision",
                source_revision,
                "--legal-bindings-repository-revision",
                FETCH_REVISION,
                "--legal-bindings-path",
                LEGAL_DOCUMENT_PATH,
                "--legal-bindings-digest",
                packaged_release["legal_digest"],
                "--legal-projection-source-commit",
                "e" * 40,
                "--legal-projection-canonical-sha256",
                "1" * 64,
            ]
        )
        requests = state.document_requests
    return exit_code, decoded, signed, temp_parent, requests


def test_a_failed_qualification_job_stops_the_signer(
    packaged_release: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every dispatch input is correct and the audit job says it failed.

    The signer reads that conclusion from the Actions API for its own run
    rather than from anything the unprivileged job handed it.
    """

    _openssl_executable()
    archive, digest = _actions_artifact(
        packaged_release["bytes"],
        filename=packaged_release["filename"],
        version=packaged_release["version"],
    )
    api = _ProducerApi(
        archive=archive, digest=digest, release_tag=packaged_release["release_tag"]
    )
    qualification = next(
        job
        for job in api.producer_jobs
        if job["name"] == producer.QUALIFICATION_JOB_NAME
    )
    qualification["conclusion"] = "failure"

    exit_code, decoded, signed, temp_parent, requests = _run_signer(
        packaged_release,
        api,
        tmp_path,
        monkeypatch,
        source_revision=packaged_release["legal_source_revision"],
    )

    assert exit_code == 15
    # The Legal chain ran to completion first, so the refusal is the
    # qualification conclusion and nothing earlier.
    assert requests == 1
    assert decoded == []
    assert signed == []
    assert sorted(temp_parent.rglob("*.json")) == []


def test_a_refused_precondition_produces_no_signed_attestation(
    packaged_release: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The signer reaches the artifact and stops before any key material."""

    _openssl_executable()
    archive, digest = _actions_artifact(
        packaged_release["bytes"],
        filename=packaged_release["filename"],
        version=packaged_release["version"],
    )
    api = _ProducerApi(
        archive=archive, digest=digest, release_tag=packaged_release["release_tag"]
    )
    exit_code, decoded, signed, temp_parent, requests = _run_signer(
        packaged_release,
        api,
        tmp_path,
        monkeypatch,
        # A Legal approval revision the artifact was not packaged against, so
        # the chain refuses at its first step.
        source_revision="e" * 40,
    )

    assert exit_code == 10, "the refusal must name the coordinate step"
    # The signer got as far as the artifact itself, so the refusal is the
    # precondition refusing and not an earlier accident.
    assert api.downloads == 1
    assert requests == 0
    assert decoded == [], "key material was decoded past a refused precondition"
    assert signed == [], "a signature was produced past a refused precondition"
    staged = sorted(temp_parent.rglob("*.json"))
    assert staged == [], f"a refused run left staged evidence: {staged}"
