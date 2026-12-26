"""One list names the accepted extensions, and a packaged app takes no other."""
import os
from pathlib import Path

import pytest

from app.core import packaged_extension_identity
from app.core.config import settings
from app.core.extension_identity import extension_identity_from_manifest
from app.core.trusted_extensions import STORE_EXTENSIONS, paired_extension, trusted_extensions

pytestmark = pytest.mark.ci_tier("fast")
ROOT = Path(__file__).resolve().parents[1]
# Written out, so that a changed list fails here. Edge Add-ons gave the second one.
CHROME, EDGE = "mldllkjpnnjhdccpofhebhlhigpefcba", "jngpokbfppkgofjcdbaifmbielicomkn"
SOURCES = ("app", "desktop", "docs", "extension", "frontend", "packaging", "shared", "tools")
GENERATED = {"node_modules", "dist", "target", "__pycache__"}


def test_the_list_starts_with_the_identity_of_the_manifest_key():
    assert list(STORE_EXTENSIONS.items()) == [(CHROME, "chrome"), (EDGE, "edge")]
    assert extension_identity_from_manifest(ROOT / "extension" / "manifest.json") == CHROME


def test_the_edge_identity_stands_in_one_place():
    named = []
    for source in SOURCES:
        for directory, children, files in os.walk(ROOT / source):
            children[:] = [child for child in children if child not in GENERATED]
            named += [Path(directory, file) for file in files if EDGE.encode() in Path(directory, file).read_bytes()]
    assert [path.relative_to(ROOT).as_posix() for path in named] == ["app/core/trusted_extensions.py"]


def test_a_source_checkout_also_accepts_its_configured_build(monkeypatch):
    monkeypatch.setattr(settings, "extension_id", "a" * 32)
    assert list(trusted_extensions()) == ["a" * 32, CHROME, EDGE]
    assert paired_extension(None) == "a" * 32 and paired_extension(EDGE) == EDGE


@pytest.mark.parametrize("configured", ["", "development", "q" * 32, "A" * 32, "a" * 32 + "\n"])
def test_a_malformed_setting_adds_no_extension(monkeypatch, configured):
    monkeypatch.setattr(settings, "extension_id", configured)
    assert trusted_extensions() == trusted_extensions(configured) == STORE_EXTENSIONS


def test_a_packaged_app_takes_no_extension_from_a_setting(monkeypatch):
    monkeypatch.setattr(packaged_extension_identity, "EXTENSION_ID", CHROME)
    monkeypatch.setattr(settings, "extension_id", "a" * 32)
    assert trusted_extensions() == trusted_extensions("a" * 32) == STORE_EXTENSIONS
    assert paired_extension(None) == CHROME
