"""Isolated release source for Windows packaging falsifiers."""

from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@contextmanager
def configured_release_source(module, destination: Path):
    """Keep synthetic routing and all build output out of the real checkout."""
    original = module.ROOT
    subprocess.run(
        ["git", "clone", "--shared", "--no-checkout", "--quiet", str(original), str(destination)],
        capture_output=True, check=True,
    )
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=original, capture_output=True, check=True,
    ).stdout.decode().split("\0")
    for relative in filter(None, tracked):
        source = original / relative
        if source.is_file():
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    # These generated inputs are deliberately absent from the Git inventory.
    for relative in ("extension/node_modules", "app/static/dist"):
        source = original / relative
        if source.is_dir():
            shutil.copytree(source, destination / relative, dirs_exist_ok=True)
    native = destination / "desktop/src-tauri/target/x86_64-pc-windows-msvc/release/Bridge.exe"
    native.parent.mkdir(parents=True, exist_ok=True)
    native.write_bytes(b"native-desktop-build-fixture")
    # Exercise the public Store build with complete synthetic release inputs.
    (destination / "extension/desktop-download.json").write_text(json.dumps({
        "schema": "ofca-customer-release/v1",
        "desktop_app_download_url": "https://downloads.example.com/desktop",
    }), encoding="utf-8")
    config = destination / "app/core/customer-release.json"
    config.write_text(json.dumps({
        "schema": "ofca-customer-release/v2",
        "setup_transfer_receiver_url": "https://setup.example.com/public/onboarding/setup",
        "hosted_api_origin": "https://setup.example.com",
        "authentication_providers": ["default"],
    }), encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        for name, value in vars(module).copy().items():
            if isinstance(value, Path) and value.is_relative_to(original):
                patch.setattr(module, name, destination / value.relative_to(original))
        yield destination


def write_pyinstaller_standin(tmp_path: Path, root: Path, *, executable: Path | None = None) -> Path:
    """Provide a valid policy staging tree without installing PyInstaller in .venv."""

    standin = tmp_path / "pyinstaller_standin.py"
    standin.write_text(
        f"""
import shutil
import sys
from pathlib import Path

root = Path({str(root)!r})
sys.path.insert(0, str(root))
from contracts.loader import SNAPSHOT_ARCHIVE
from tools.packaging_policy import load_runtime_policy, write_contract_archive
arguments = sys.argv[1:]
dist = Path(arguments[arguments.index('--distpath') + 1])
stage = dist / 'Brain'
(stage / '_internal').mkdir(parents=True)
if {executable is not None!r}:
    shutil.copyfile(Path({str(executable)!r}), stage / 'Brain.exe')
    shutil.copyfile(stage / 'Brain.exe', root / 'desktop/src-tauri/target/x86_64-pc-windows-msvc/release/Bridge.exe')
else:
    (stage / 'Brain.exe').write_bytes(b'frozen-brain')
contracts = stage / '_internal' / 'contracts'
contracts.mkdir()
for name in load_runtime_policy()['contracts']['root_files']:
    if name != SNAPSHOT_ARCHIVE:
        shutil.copyfile(root / 'contracts' / name, contracts / name)
write_contract_archive(root / 'contracts', contracts / SNAPSHOT_ARCHIVE)
def ignored_data(directory, names):
    return [name for name in names if name == '__pycache__' or (
        (Path(directory) / name).is_file() and Path(name).suffix.lower() in ('.pyc', '.pyo')
    )]
for relative in (
    'app/templates',
    'app/onboarding',
    'app/static/dist',
    'app/persistence/sql',
    'app/persistence/auth_sql',
    'app/persistence/projection_sql',
    'app/analytics/sql',
    'shared/onboarding',
    'shared/desktop-onboarding',
    'shared/browser-tasks',
):
    source = root / relative
    shutil.copytree(source, stage / '_internal' / relative, ignore=ignored_data)
provisioning = stage / '_internal' / 'app' / 'provisioning'
provisioning.mkdir()
shutil.copyfile(root / 'app' / 'provisioning' / 'creator-platform-data-risk-disclosure.html', provisioning / 'creator-platform-data-risk-disclosure.html')
core = stage / '_internal' / 'app' / 'core'
core.mkdir()
shutil.copyfile(root / 'app' / 'core' / 'customer-release.json', core / 'customer-release.json')
shutil.copyfile(root / 'app' / 'core' / 'signing-parameter-release.json', core / 'signing-parameter-release.json')
security = stage / '_internal' / 'app' / 'security'
security.mkdir(parents=True, exist_ok=True)
shutil.copyfile(root / 'app' / 'security' / 'signing-publication-trust.json', security / 'signing-publication-trust.json')
""".strip()
        + "\n",
        encoding="utf-8",
    )
    command = tmp_path / "pyinstaller.cmd"
    command.write_text(
        f'@echo off\r\n"{sys.executable}" -B "{standin}" %*\r\n', encoding="ascii"
    )
    return command
