# PyInstaller one-directory build for Brain.
#
# Build through packaging/build-windows.ps1.  The spec intentionally consumes
# packaging/runtime-files.json instead of maintaining a second data allowlist.
# ruff: noqa

from __future__ import annotations

import json
import runpy
import os
import sys
from pathlib import Path, PurePosixPath

from PyInstaller.config import CONF
from PyInstaller.building.api import COLLECT, EXE, PYZ  # type: ignore[import-not-found]
from PyInstaller.building.build_main import Analysis  # type: ignore[import-not-found]
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata  # type: ignore[import-not-found]


_PROJECT_ROOT = Path(os.environ.get("BRAIN_PROJECT_ROOT", Path.cwd())).resolve()
_SOURCE_ROOT = Path(os.environ.get("BRAIN_SOURCE_ROOT", _PROJECT_ROOT)).resolve()
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.core.customer_release import load_customer_release_config
from contracts.loader import SNAPSHOT_ARCHIVE
from tools.packaging_policy import write_contract_archive


_POLICY_PATH = _PROJECT_ROOT / "packaging" / "runtime-files.json"
_POLICY = json.loads(_POLICY_PATH.read_text(encoding="utf-8"))
_ENTRY = _SOURCE_ROOT / "app" / "packaged_entry.py"
_INTERNAL_PREFIX = "_internal/"

# The packaging wrapper supplies the build mode explicitly.
_build_mode = os.environ.get("BRAIN_BUILD_MODE")
if _build_mode not in {"release", "development"}:
    raise ValueError("Build through packaging/build-windows.ps1 with an explicit build mode")
_customer_release = Path(os.environ.get(
    "BRAIN_BUILD_CUSTOMER_RELEASE_CONFIG", _PROJECT_ROOT / "app" / "core" / "customer-release.json",
)).resolve()
if _customer_release.name != "customer-release.json":
    raise ValueError("The customer release snapshot must preserve the internal basename")
load_customer_release_config(_customer_release, require_hosted=_build_mode == "release")


def _source_relative(staged_relative: str) -> PurePosixPath:
    if not staged_relative.startswith(_INTERNAL_PREFIX):
        raise ValueError(f"not a PyInstaller internal resource: {staged_relative}")
    return PurePosixPath(staged_relative.removeprefix(_INTERNAL_PREFIX))


def _add_file(entries: list[tuple[str, str]], staged_relative: str) -> None:
    source_relative = _source_relative(staged_relative)
    source = _PROJECT_ROOT / source_relative
    if not source.is_file():
        raise FileNotFoundError(f"declared runtime file is absent: {source}")
    entries.append((str(source), str(source_relative.parent)))


def _add_tree(
    entries: list[tuple[str, str]], seen: set[PurePosixPath], staged_relative: str
) -> None:
    source_relative = _source_relative(staged_relative)
    if source_relative in seen:
        return
    source = _PROJECT_ROOT / source_relative
    if not source.is_dir():
        raise FileNotFoundError(f"declared runtime directory is absent: {source}")
    for member in sorted(source.rglob("*")):
        relative = member.relative_to(source)
        if (
            not member.is_file()
            or "__pycache__" in relative.parts
            or member.suffix.lower() in {".pyc", ".pyo"}
        ):
            continue
        entries.append((str(member), str(source_relative / relative.parent)))
    seen.add(source_relative)


_DATAS: list[tuple[str, str]] = []
_DATAS.extend(collect_data_files("tzdata"))
_DATAS.extend(copy_metadata("tzdata"))
_DATAS.extend(copy_metadata("rfc8785"))
for _required_file in _POLICY["required_files"]:
    if _required_file.startswith(_INTERNAL_PREFIX):
        _add_file(_DATAS, _required_file)
# Customer routing is nonsecret release configuration owned by runtime
# composition. It is deliberately explicit until runtime-files.json grows a
# digest-bearing declaration for non-contract configuration files.
_DATAS.append((str(_customer_release), "app/core"))

_SEEN_TREES: set[PurePosixPath] = set()
_add_tree(_DATAS, _SEEN_TREES, _POLICY["frontend"]["dist_path"])
for _catalog in _POLICY["sql_catalogs"]:
    _add_tree(_DATAS, _SEEN_TREES, _catalog["path"])

_contracts = _POLICY["contracts"]
_contract_dir = _source_relative(_contracts["path"])
_source_contracts = _PROJECT_ROOT / _contract_dir
_root_files = {
    path.name for path in _source_contracts.iterdir()
    if path.is_file() and path.suffix.lower() not in {".pyc", ".pyo"}
}
if _root_files != set(_contracts["root_files"]) - {SNAPSHOT_ARCHIVE}:
    raise ValueError("unexpected contracts root inventory")
for _filename in sorted(_root_files):
    _staged = f"{_contracts['path']}/{_filename}"
    if _staged not in _POLICY["required_files"]:
        _add_file(_DATAS, _staged)
_archive = write_contract_archive(_source_contracts, Path(CONF["workpath"]) / SNAPSHOT_ARCHIVE)
_DATAS.append((str(_archive), str(_contract_dir)))

_HIDDEN_IMPORTS = [
    "anyio._backends._asyncio",
    "cryptography.hazmat.bindings._rust",
    "pydantic_core",
    "ofca_native_snow",
    "sqlcipher3.dbapi2",
    "uvicorn.lifespan.off",
    "uvicorn.lifespan.on",
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
]

_EXCLUDES = [
    "black",
    "coverage",
    "hypothesis",
    "IPython",
    "jupyter",
    "matplotlib",
    "maturin",
    "noiseprotocol",
    "noise",
    "mypy",
    "notebook",
    "pip",
    "pytest",
    "pytest_asyncio",
    "ruff",
    "setuptools",
    "tests",
    "torch",
    "transformers",
    "sentence_transformers",
    "wheel",
]

a = Analysis(
    [str(_ENTRY)],
    pathex=[str(_SOURCE_ROOT), str(_PROJECT_ROOT)],
    binaries=(collect_dynamic_libs("cryptography") + collect_dynamic_libs("sqlcipher3")),
    datas=_DATAS,
    hiddenimports=_HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=_EXCLUDES,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

_BRANDING = runpy.run_path(str(_PROJECT_ROOT / "packaging" / "windows_branding.py"))
_VERSION_RESOURCE = _BRANDING["version_resource"](_PROJECT_ROOT / "app" / "core" / "config.py")

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Brain",
    version=_VERSION_RESOURCE,
    icon=str(_PROJECT_ROOT / "packaging" / "windows" / "conversation-analytics.ico"),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Brain",
)
