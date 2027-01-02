"""Boot dispatch coverage at the import boundary."""

from __future__ import annotations

import builtins
import ast
import asyncio
import gc
import os
import re
import subprocess
import sys
import types
from contextlib import nullcontext
from unittest.mock import AsyncMock
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import packaged_entry
from app.core.config import Settings
from app.core import server_loop

pytestmark = [pytest.mark.ci_tier('fast'), pytest.mark.windows_compat]


PRODUCT_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('platform', ['win32', 'linux', 'darwin'])
def test_process_entries_share_explicit_windows_loop_and_preserve_other_defaults(platform, monkeypatch):
    import uvicorn

    monkeypatch.setattr(server_loop, 'sys', types.SimpleNamespace(platform=platform))
    expected = 'asyncio:SelectorEventLoop' if platform == 'win32' else 'auto'
    assert server_loop.uvicorn_loop() == expected
    assert server_loop.server_loop_factory() is (asyncio.SelectorEventLoop if platform == 'win32' else None)
    assert packaged_entry.uvicorn_loop is server_loop.uvicorn_loop
    entries = [PRODUCT_ROOT / 'app/packaged_entry.py',
               PRODUCT_ROOT / 'tools/e2e-capture/helpers/brain_entry.py']
    configurations = []

    def configuration(application, **keywords):
        assert keywords['loop'] == expected and keywords['workers'] == 1
        keywords.setdefault("log_config", None)
        selected = uvicorn.Config(application, **keywords)
        configurations.append(selected)
        return selected

    for entry in entries:
        tree = ast.parse(entry.read_text(encoding='utf-8'), filename=str(entry))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
            and node.func.value.id == 'uvicorn' and node.func.attr in ('Config', 'run')]
        assert len(calls) == (1 if entry == entries[0] else 2)
        for call in calls:
            namespace = {'uvicorn': types.SimpleNamespace(Config=configuration, run=configuration),
                'observed_application': object(), 'app': object(), 'uvicorn_loop': server_loop.uvicorn_loop,
                'log_config': None}
            eval(compile(ast.Expression(call), str(entry), 'eval'), namespace)
        if entry == entries[1]:
            runners = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id == 'asyncio' and node.func.attr == 'Runner']
            assert len(runners) == 1
            with eval(compile(ast.Expression(runners[0]), str(entry), 'eval'),
                      {'asyncio': asyncio, 'server_loop_factory': server_loop.server_loop_factory}) as runner:
                if platform == 'win32':
                    assert type(runner.get_loop()) is asyncio.SelectorEventLoop
    if platform == 'win32':
        assert all(config.get_loop_factory() is server_loop.server_loop_factory() for config in configurations)
    else:
        assert all(config.loop == uvicorn.Config(object(), log_config=None).loop for config in configurations)


def test_expected_startup_refusal_returns_a_controlled_process_exit(monkeypatch, capsys):
    from app.core.startup_maintenance import StartupRefused
    monkeypatch.setattr(packaged_entry, "hold_running_application_mutex", lambda: True)
    def refused():
        raise StartupRefused("retained_state_unavailable")
    monkeypatch.setattr(packaged_entry, "run_brain", refused)
    assert packaged_entry.main(("--brain",)) == 78
    assert capsys.readouterr().err == "retained_state_unavailable\n"


def test_startup_refusal_diagnostics_do_not_include_unbounded_exception_material(monkeypatch, capsys):
    from app.core.startup_maintenance import StartupRefused
    monkeypatch.setattr(packaged_entry, "hold_running_application_mutex", lambda: True)
    def refused():
        raise StartupRefused("synthetic unexpected material " + "x" * 1024)
    monkeypatch.setattr(packaged_entry, "run_brain", refused)
    assert packaged_entry.main(("--brain",)) == 78
    assert capsys.readouterr().err == "startup_refused\n"


def test_an_unexpected_error_ends_the_process_without_a_dialog(monkeypatch, capsys):
    """A windowed frozen process shows an error that leaves it in a dialog, and ends only once that is closed."""
    monkeypatch.setattr(packaged_entry, "hold_running_application_mutex", lambda: True)
    def failed():
        raise RuntimeError("synthetic unexpected startup failure")
    monkeypatch.setattr(packaged_entry, "run_brain", failed)
    assert packaged_entry.main(("--brain",)) == 1
    assert "synthetic unexpected startup failure" in capsys.readouterr().err
# Every Settings field name, uppercased: the environment surface cleared from
# the child process below.
_SETTINGS_ENVIRONMENT_NAMES = {name.upper() for name in Settings.model_fields}

_FRESH_PROCESS_PROBE = """\
import sys

from app import packaged_entry

application = packaged_entry.select_brain_application()
boot_mode = "provisioning" if application.openapi_url is None else "configured"
print(f"boot_mode={boot_mode}")
print(f"config_imported={str('app.core.config' in sys.modules).lower()}")

from fastapi.testclient import TestClient

with TestClient(application) as client:
    response = client.get("/health")
    print(f"health_status={response.status_code}")
"""


@pytest.mark.parametrize("desktop_launcher", [False, True])
def test_fresh_process_unconfigured_provisioning_does_not_import_config(
    tmp_path, desktop_launcher,
) -> None:
    """A fresh interpreter with no runtime.env boots provisioning without
    reaching app.core.config: the provisioning import graph must not cross
    into configured-runtime settings before a bootstrap token can exist.
    """
    data_directory = tmp_path / "runtime-data"
    data_directory.mkdir()
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _SETTINGS_ENVIRONMENT_NAMES
    }
    environment["LOCAL_ANALYTICS_DATA_DIR"] = str(data_directory)
    # First-run journeys now open isolated SQLCipher storage. Keep the explicit
    # test-only key in its permitted mode without supplying runtime settings.
    environment["ENVIRONMENT"] = "test"
    if desktop_launcher:
        environment[packaged_entry.PROVISIONING_HANDOFF_ENVIRONMENT_VARIABLE] = "x" * 43

    result = subprocess.run(
        [sys.executable, "-c", _FRESH_PROCESS_PROBE],
        cwd=PRODUCT_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "boot_mode=provisioning" in result.stdout
    assert "config_imported=false" in result.stdout
    assert "health_status=200" in result.stdout


def test_missing_runtime_configuration_selects_provisioning_without_main_import(
    tmp_path, monkeypatch
) -> None:
    original_import = builtins.__import__

    def fail_if_runtime_is_imported(name, *args, **kwargs):
        if name == "app.main":
            raise AssertionError("app.main import boundary was crossed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail_if_runtime_is_imported)

    application = packaged_entry.select_brain_application(tmp_path)

    assert application.openapi_url is None


@pytest.mark.parametrize("hosted_configured", ["none", "api-only", "transfer"])
@pytest.mark.parametrize("saved_setup", ["absent", "available", "provider-refused"])
def test_composed_native_admission_resolves_hardware_only_for_saved_setup(
    tmp_path: Path, monkeypatch, hosted_configured: str, saved_setup: str,
) -> None:
    """Real composition and native admission retain the existing key boundary."""
    from app.core.customer_release import CustomerReleaseConfig
    from app.persistence.onboarding import OnboardingJourneyStore
    from app.provisioning import claim_submission
    from app.provisioning.completion import durable_authentication_store
    from app.onboarding.admission_routes import ORIGIN
    from app.security.installation_key import InstallationKeyAuthority, InstallationKeyUnavailable
    from test_continuation_selection import add_candidate, enroll
    from test_provisioning_claim_submission import EmulatedPlatformProvider

    token = "t" * 32
    monkeypatch.setenv(packaged_entry.PROVISIONING_HANDOFF_ENVIRONMENT_VARIABLE, token)
    release = CustomerReleaseConfig(
        "https://api.example.test/public/onboarding/setup" if hosted_configured == "transfer" else "",
        "https://api.example.test" if hosted_configured != "none" else "",
    )
    monkeypatch.setattr(packaged_entry, "load_customer_release_config", lambda: release)
    store = durable_authentication_store(tmp_path)()
    provider = EmulatedPlatformProvider()
    original_key = None
    if saved_setup != "absent":
        original_key = InstallationKeyAuthority(store, provider).ensure_ready()
        enroll(store)
        add_candidate(store)
    provider_calls: list[str] = []

    def resolve_provider():
        provider_calls.append("open")
        if saved_setup == "provider-refused":
            raise InstallationKeyUnavailable("Test provider is unavailable")
        return provider

    def forbid_new_key(*_):
        pytest.fail("Saved setup must reopen the existing key")

    monkeypatch.setattr(claim_submission, "WindowsCNGInstallationKeyProvider", resolve_provider)
    monkeypatch.setattr(provider, "create_non_exportable_key", forbid_new_key)
    application = packaged_entry.select_brain_application(tmp_path)
    assert provider_calls == []
    with TestClient(application, base_url=ORIGIN) as client:
        assert client.get("/api/v1/desktop/setup-transfer/entry").status_code == (
            405 if hosted_configured == "transfer" else 404
        )
        issued = client.post("/api/v1/desktop/entry", json={}, headers={"Authorization": "Desktop " + token})
        assert issued.status_code == 200
        consumed = client.post("/api/v1/desktop/entry/consume", json={"code": issued.json()["entry_code"]}, headers={"Origin": ORIGIN})
        assert consumed.status_code == 200
        assert provider_calls == []
        assert store.installation_key_reference() == original_key
        # Presentation admission is read-only. The native owner's explicit
        # domain command reopens a saved key, never a page visit or locator.
        owner = application.state.desktop_setup_owner
        from app.onboarding.coordinator import CommandRefused
        def select():
            with store.database.transaction() as connection:
                return owner.admit(connection, None, action="account.connect", scope={"creator_account_id":"creator-1"})
        if saved_setup == "provider-refused":
            with pytest.raises(CommandRefused): select()
            with store.database.read() as connection:
                assert connection.execute("SELECT count(*) FROM onboarding_journeys").fetchone()[0] == 0
        else:
            selected = select()
            journey = OnboardingJourneyStore(store).require_current(selected.scope["source_journey_id"])
            assert journey["kind"] == ("initial-enrollment" if saved_setup == "absent" else "registered-continuation")
        assert provider_calls == ([] if saved_setup == "absent" else ["open"])


def test_runtime_configuration_presence_selects_runtime_application(tmp_path, monkeypatch) -> None:
    configuration = tmp_path / "runtime.env"
    configuration.touch()
    sentinel = object()
    main_module = types.ModuleType("app.main")
    main_module.app = sentinel

    monkeypatch.setitem(sys.modules, "app.main", main_module)

    assert packaged_entry.select_brain_application(tmp_path) is sentinel


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("enabled", [True, False])
def test_runtime_application_is_imported_without_garbage_collections(tmp_path, monkeypatch, enabled, fails) -> None:
    (tmp_path / "runtime.env").touch()
    sentinel, collecting = object(), []

    class MainModule(types.ModuleType):
        def __getattr__(self, name):
            if name != "app":
                raise AttributeError(name)
            collecting.append(gc.isenabled())
            if fails:
                raise RuntimeError("import failed")
            return sentinel

    monkeypatch.setitem(sys.modules, "app.main", MainModule("app.main"))
    before = gc.isenabled()
    gc.unfreeze()
    try:
        gc.enable() if enabled else gc.disable()
        with pytest.raises(RuntimeError, match="import failed") if fails else nullcontext():
            assert packaged_entry.select_brain_application(tmp_path) is sentinel
        assert collecting == [False]
        assert gc.isenabled() is enabled
        assert (gc.get_freeze_count() == 0) is fails
    finally:
        gc.enable() if before else gc.disable()
        gc.unfreeze()


_RUNNING_MUTEX_PROBE = """\
import ctypes
import sys
from ctypes import wintypes

from app import packaged_entry

if "--hold" in sys.argv:
    packaged_entry.hold_running_application_mutex()

open_mutex = ctypes.windll.kernel32.OpenMutexW
open_mutex.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
open_mutex.restype = wintypes.HANDLE
SYNCHRONIZE = 0x00100000
handle = open_mutex(
    SYNCHRONIZE, False, packaged_entry.RUNNING_APPLICATION_MUTEX_NAME
)
print(f"published={str(bool(handle)).lower()}")
"""


def _run_mutex_probe(*arguments: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", _RUNNING_MUTEX_PROBE, *arguments],
        cwd=PRODUCT_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.skipif(os.name != "nt", reason="the mutex is a Windows installer signal")
def test_running_application_mutex_is_published_only_while_held() -> None:
    """The installer's running-application signal exists only when the app runs."""

    assert "published=false" in _run_mutex_probe()
    assert "published=true" in _run_mutex_probe("--hold")


def test_main_publishes_the_running_application_mutex(monkeypatch) -> None:
    """Both process modes reach the mutex before dispatching."""

    published: list[bool] = []

    def record() -> bool:
        published.append(True)
        return True

    monkeypatch.setattr(packaged_entry, "hold_running_application_mutex", record)
    monkeypatch.setattr(packaged_entry, "run_brain", lambda: 0)

    assert packaged_entry.main(["--brain"]) == 0
    assert published == [True]


def test_installer_mutex_directive_matches_the_packaged_name() -> None:
    """The uninstaller guard is inert if the two names drift apart."""

    script = (PRODUCT_ROOT / "packaging" / "inno" / "brain.iss").read_text(
        encoding="utf-8"
    )
    defined = re.findall(r'^#define AppMutexName "([^"]+)"$', script, re.MULTILINE)
    assert defined == [packaged_entry.RUNNING_APPLICATION_MUTEX_NAME]
    # The directive and the uninstall-side check both resolve to that one define,
    # so neither can drift from the name the application publishes.
    assert "AppMutex={#AppMutexName}" in script
    assert "OpenRunningApplicationMutex(Synchronize, False, '{#AppMutexName}')" in script


@pytest.mark.parametrize("targeted", [False, True])
def test_composed_fresh_native_admission_keeps_extension_journey(tmp_path, monkeypatch, targeted):
    from uuid import uuid4
    from app.core.customer_release import CustomerReleaseConfig
    from app.onboarding.admission_routes import ORIGIN
    from app.provisioning import claim_submission
    from app.provisioning.completion import durable_authentication_store
    token = "t" * 32
    journey = str(uuid4()) if targeted else None
    monkeypatch.setenv(packaged_entry.PROVISIONING_HANDOFF_ENVIRONMENT_VARIABLE, token)
    monkeypatch.setattr(packaged_entry, "load_customer_release_config", lambda: CustomerReleaseConfig("", ""))
    def no_hardware(): pytest.fail("Presentation admission cannot touch hardware keys")
    monkeypatch.setattr(claim_submission, "WindowsCNGInstallationKeyProvider", no_hardware)
    application = packaged_entry.select_brain_application(tmp_path)
    with TestClient(application, base_url=ORIGIN) as client:
        issued = client.post("/api/v1/desktop/entry", json={"journey_id":journey}, headers={"Authorization":"Desktop "+token})
        assert issued.status_code == 200
        body = {"code":issued.json()["entry_code"]}
        selected = client.post("/api/v1/desktop/entry/consume", json=body, headers={"Origin":ORIGIN})
        assert selected.status_code == 200 and selected.json()["journey_id"] == journey
        assert client.post("/api/v1/desktop/entry/consume", json=body, headers={"Origin":ORIGIN}).status_code == 401
    store = durable_authentication_store(tmp_path)()
    assert store.installation_key_reference() is None
    assert not (tmp_path/"runtime.env").exists()
    with store.database.read() as connection:
        assert connection.execute("SELECT count(*) FROM onboarding_journeys").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM desktop_admission_sessions").fetchone()[0] == 1


@pytest.mark.parametrize("stage", ["setup", "runtime"])
@pytest.mark.parametrize("hosted", [False, True])
def test_boot_roots_share_owned_setup_services_and_close_once(tmp_path, monkeypatch, stage, hosted):
    from app.onboarding.runtime import RuntimeSetupOwner
    from app.provisioning.desktop_onboarding import ProvisioningSetupOwner
    application = _start_root(stage, tmp_path, monkeypatch, hosted=hosted)
    core = application.state.desktop_setup_core
    assert core.admissions.stage == stage
    assert core.tasks.admissions is core.admissions
    assert core.coordinator is application.state.desktop_coordinator
    assert core.coordinator.owner is application.state.desktop_setup_owner
    assert core.recovery.browser_tasks is core.tasks
    assert core.recovery.ceremonies is core.ceremonies
    assert (core.ceremonies is not None) == hosted
    if stage == "setup":
        assert type(core.coordinator.owner) is ProvisioningSetupOwner
    else:
        owner = core.coordinator.owner
        assert type(owner) is RuntimeSetupOwner and owner.setup_owner is core.recovery
        assert owner.pairing is not None
        assert (owner.activation is not None) == hosted
        if hosted:
            assert owner.activation.registered is not core.recovery.registered
            assert owner.activation.registered.retain_current_binding
    if hosted:
        assert not core.recovery.registered.retain_current_binding
        assert core.recovery.initial.authorize_scope.__self__ is core.recovery
        assert core.ceremonies.client.key is core.recovery.key
        assert core.ceremonies.authentication.choices == {"google": True, "microsoft-personal": False, "telegram": False, "tiktok": False, "default": True}
    # Observe the real graph's shutdown, including the separate activation
    # continuation, instead of substituting a model of its ownership.
    services = [core.coordinator, core.coordinator.owner]
    if hosted:
        services.extend([core.recovery.initial, core.recovery.registered, core.ceremonies])
        if stage == "runtime":
            services.append(core.coordinator.owner.activation.registered)
    stopped = []
    for service in services:
        service.stop = AsyncMock(wraps=service.stop)
        stopped.append(service.stop)
    async def close():
        core.coordinator.start()
        await asyncio.gather(core.close(), core.close())
        await core.close()
    asyncio.run(close())
    assert all(stop.await_count == 1 for stop in stopped)
    assert core.coordinator._closed and not core.coordinator._workers
    assert core.admissions.authentication.installation_key_reference() is None


# The contract families a hosted runtime start builds. Each keeps its documents for the process.
_HOSTED_START_FAMILIES = (
    ("activation_reconciliation", "_contract"), ("activation_review_replacement", "contract"),
    ("browser_authentication", "_contract"), ("browser_ceremony", "_contract"),
    ("browser_ceremony_replacement", "_contract"), ("desktop_decision", "_contract"),
    ("initial_handoff", "_validators"), ("installation_continuation", "_contract"),
    ("source_replacement", "_contract"),
)


def _cold_contract_families():
    import importlib
    families = [getattr(importlib.import_module("app.security." + module), name)
                for module, name in _HOSTED_START_FAMILIES]
    for family in families:
        family.cache_clear()
    return families


def _start_root(stage, directory, monkeypatch, *, hosted=True):
    """Compose one boot root as its process does, with or without a configured Provider."""
    from fastapi import FastAPI
    from app.core.customer_release import CustomerReleaseConfig
    release = CustomerReleaseConfig(
        "https://provider.example.test/public/onboarding/setup" if hosted else "",
        "https://provider.example.test" if hosted else "",
        ("google", "default"))
    if stage == "setup":
        monkeypatch.setenv(packaged_entry.PROVISIONING_HANDOFF_ENVIRONMENT_VARIABLE, "t" * 32)
        monkeypatch.setattr(packaged_entry, "load_customer_release_config", lambda: release)
        return packaged_entry.select_brain_application(directory)
    from app.api.endpoints import desktop_onboarding
    monkeypatch.setattr(desktop_onboarding, "settings", types.SimpleNamespace(
        auth_database_path=str(directory / "auth.sqlite3"), extension_id=""))
    monkeypatch.setattr(desktop_onboarding, "load_customer_release_config", lambda: release)
    application = FastAPI()
    desktop_onboarding.configure_desktop_setup(application, launcher_token="t" * 32)
    return application


def _close_root(application):
    core = application.state.desktop_setup_core
    async def close():
        core.coordinator.start()
        await core.close()
    asyncio.run(close())


def _same_length_change(data):
    """Other bytes of the same size, so that only the digest tells them apart."""
    return data[:-1] + bytes([data[-1] ^ 1])


def _after_each_full_check(monkeypatch, action):
    from contracts import loader
    full_check = loader._verify_manifest

    def checked(root, *args):
        manifest = full_check(root, *args)
        action()
        return manifest
    monkeypatch.setattr(loader, "_verify_manifest", checked)


@pytest.mark.parametrize("stage", ["setup", "runtime"])
def test_hosted_start_checks_the_contract_snapshot_once(tmp_path, monkeypatch, stage):
    families = _cold_contract_families()
    checks = []
    _after_each_full_check(monkeypatch, lambda: checks.append(True))
    application = _start_root(stage, tmp_path, monkeypatch)
    assert len(checks) == 1
    built = sum(family.cache_info().currsize for family in families)
    # Source replacement keeps one entry per kind, and only the runtime root builds activation.
    assert built == (len(families) + 1 if stage == "runtime" else len(families) - 1)
    _close_root(application)


@pytest.fixture(scope="module")
def contract_copy(tmp_path_factory):
    """One copy of the contract snapshot for the tests that change its files and restore them."""
    import shutil
    snapshot = (tmp_path_factory.mktemp("snapshot") / "contracts").resolve()
    shutil.copytree(PRODUCT_ROOT / "contracts", snapshot, ignore=shutil.ignore_patterns("__pycache__"))
    return snapshot


def test_hosted_start_stops_on_a_contract_file_that_differs_from_the_pin(tmp_path, monkeypatch, contract_copy):
    from contracts import loader
    from contracts.loader import ContractsIntegrityError
    snapshot = contract_copy
    monkeypatch.setattr(loader, "_contracts_root", lambda root=None: snapshot)
    # No client reads these three. The decision proof profile is read by the third client built.
    changed = snapshot / "grant-profile-v1/creator_account_binding/valid-current/payload.json"
    missing = snapshot / "permit-consumption/duplicate-reservation.expected.json"
    added = snapshot / "permit-consumption/added.json"
    read_later = snapshot / "profiles/desktop-decision-proof/v1/profile.json"
    original = {path: path.read_bytes() for path in (changed, missing, read_later)}

    def refused(name, refusal):
        _cold_contract_families()
        (tmp_path / name).mkdir()
        try:
            with pytest.raises(ContractsIntegrityError, match=refusal):
                _start_root("runtime", tmp_path / name, monkeypatch)
        finally:
            for path, data in original.items():
                path.write_bytes(data)
            added.unlink(missing_ok=True)

    changed.write_bytes(_same_length_change(original[changed]))
    refused("changed", "digest mismatch: grant-profile-v1/creator_account_binding/valid-current/payload.json")
    missing.unlink()
    refused("missing", "missing vendored file: permit-consumption/duplicate-reservation.expected.json")
    added.write_bytes(b"{}")
    refused("added", "selected export does not match manifest: permit-consumption/added.json")
    # Changed while the start runs, after a check found the file intact.
    with monkeypatch.context() as patch:
        _after_each_full_check(patch, lambda: read_later.write_bytes(_same_length_change(original[read_later])))
        refused("changed-later", "digest mismatch: profiles/desktop-decision-proof/v1/profile.json")
    # The same process composes again after its refusals, with a full check of its own. The two
    # families the last refused start built before it stopped are still kept.
    from app.security import browser_ceremony, browser_ceremony_replacement
    assert browser_ceremony._contract.cache_info().currsize == 1
    assert browser_ceremony_replacement._contract.cache_info().currsize == 1
    checks = []
    _after_each_full_check(monkeypatch, lambda: checks.append(True))
    (tmp_path / "repeated").mkdir()
    _close_root(_start_root("runtime", tmp_path / "repeated", monkeypatch))
    assert len(checks) == 1
    _cold_contract_families()


# The first two clients have read every schema when the third is built. No client reads the payload.
_READ_BEFORE = "schemas/common/v1/definitions.schema.json"
_NEVER_READ = "grant-profile-v1/creator_account_binding/valid-current/payload.json"


def _compose_while_changing(stage, snapshot, relative, directory, monkeypatch):
    """Compose the root on the copy, changing the file between its second and third client."""
    from app.onboarding import composition
    from contracts import loader
    monkeypatch.setattr(loader, "_contracts_root", lambda root=None: snapshot)
    original = (snapshot / relative).read_bytes()
    build = composition.DesktopDecisionClient

    def change_then_build(*arguments, **options):
        (snapshot / relative).write_bytes(_same_length_change(original))
        return build(*arguments, **options)
    _cold_contract_families()
    checks = []
    with monkeypatch.context() as patch:
        _after_each_full_check(patch, lambda: checks.append(True))
        patch.setattr(composition, "DesktopDecisionClient", change_then_build)
        application = _start_root(stage, directory, monkeypatch)
    assert len(checks) == 1
    return application, lambda: (snapshot / relative).write_bytes(original)


@pytest.mark.parametrize("relative", [_READ_BEFORE, _NEVER_READ])
def test_pinned_signing_trust_refuses_after_a_contract_file_changed_during_the_runtime_composition(
        tmp_path, monkeypatch, contract_copy, relative):
    """One activation condition, the one that checks the snapshot. No store or key provider is
    supplied, so the activation as a whole stays refused and only this condition is read."""
    from datetime import datetime, timezone
    from app.security.activation_gate import (
        PINNED_SIGNING_TRUST, ActivationInputs, RuntimeConfiguration, evaluate_activation)

    def pinned_signing_trust():
        """The condition's outcome as a production runtime start evaluates it after its composition."""
        decision = evaluate_activation(ActivationInputs(
            configuration=RuntimeConfiguration(
                environment="production", deployable=True, websocket_auth_mode="local_session",
                websocket_bind_host="127.0.0.1", bridge_origin="http://bridge.localhost:17871",
                identity_binding_source="verified_grants", principal_id="principal-fixture-001"),
            store=None, key_provider=None, now=datetime.now(timezone.utc)))
        assert decision.production and not decision.activated
        return next(outcome for outcome in decision.outcomes if outcome.condition == PINNED_SIGNING_TRUST)

    application, restore = _compose_while_changing("runtime", contract_copy, relative, tmp_path, monkeypatch)
    try:
        refusal = pinned_signing_trust()
        assert not refusal.satisfied
        assert refusal.detail == f"pinned trust set is unusable: digest mismatch: {relative}"
    finally:
        restore()
    assert pinned_signing_trust().satisfied
    _close_root(application)
    _cold_contract_families()


def test_grant_client_built_after_a_setup_composition_checks_the_snapshot_again(
        tmp_path, monkeypatch, contract_copy):
    from app.security.hosted_grants import HostedGrantClient
    from contracts.loader import ContractsIntegrityError
    # The setup root evaluates no activation. Its next full check is the next trust set load.
    application, restore = _compose_while_changing("setup", contract_copy, _NEVER_READ, tmp_path, monkeypatch)
    core = application.state.desktop_setup_core
    parts = (core.ceremonies.client.transport, core.recovery.key, core.admissions.authentication)
    try:
        with pytest.raises(ContractsIntegrityError, match=f"digest mismatch: {_NEVER_READ}"):
            HostedGrantClient(*parts)
    finally:
        restore()
    HostedGrantClient(*parts)
    _close_root(application)
    _cold_contract_families()


def test_setup_core_shutdown_survives_cancelled_waiter(tmp_path):
    from app.onboarding.composition import build_desktop_setup
    from app.persistence.auth import SQLiteAuthenticationStore
    core = build_desktop_setup(store=SQLiteAuthenticationStore(tmp_path / "auth.sqlite3"),
        stage="setup", extension_id=None, hosted_origin="", authentication_providers=("default",),
        finalize=lambda **kwargs: None, completion_ready=lambda: False)
    async def close():
        entered, release = asyncio.Event(), asyncio.Event()
        original = core.coordinator.owner.stop
        async def drain():
            entered.set()
            await release.wait()
            await original()
        core.coordinator.owner.stop = AsyncMock(side_effect=drain)
        waiter = asyncio.create_task(core.close())
        await entered.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not core._close_task.done()
        release.set()
        await core.close()
        assert core.coordinator.owner.stop.await_count == 1
    asyncio.run(close())


@pytest.mark.parametrize("arguments", [[], ["--open-workspace", "ofca://onboarding/?journey=anything"]])
def test_brain_has_no_user_launcher_mode(arguments, monkeypatch):
    monkeypatch.setattr(packaged_entry, "hold_running_application_mutex", lambda: None)
    with pytest.raises(SystemExit, match="Bridge.exe"):
        packaged_entry.main(arguments)
