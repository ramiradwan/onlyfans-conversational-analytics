"""Check on the source what the frozen application collects and what it leaves out."""

import ast
from importlib import resources
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

pytestmark = [pytest.mark.ci_tier('fast')]

ROOT = Path(__file__).resolve().parents[1]


def test_timezone_data_loads_without_a_system_zone_database():
    for name in (
        "UTC",
        "Europe/Helsinki",
        "America/New_York",
        "Asia/Kolkata",
        "Pacific/Apia",
    ):
        with (
            resources.files("tzdata.zoneinfo")
            .joinpath(*name.split("/"))
            .open("rb") as stream
        ):
            assert ZoneInfo.from_file(stream, key=name).key == name


def test_frozen_application_retains_timezone_data_and_license_metadata():
    tree = ast.parse((ROOT / "packaging/pyinstaller/brain.spec").read_text())
    calls = {
        (node.func.id, node.args[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.args
        and isinstance(node.args[0], ast.Constant)
    }
    assert ("collect_data_files", "tzdata") in calls
    assert ("copy_metadata", "tzdata") in calls


def _app_modules():
    modules = {}
    for path in sorted((ROOT / "app").rglob("*.py")):
        parts = path.relative_to(ROOT).with_suffix("").parts
        package = parts[-1] == "__init__"
        modules[".".join(parts[:-1] if package else parts)] = (path, package, ast.parse(path.read_bytes()))
    return modules


def _imported(name, package, tree):
    """Modules named by import statements at any depth, as PyInstaller's bytecode scan reads them."""
    anchor = (name if package else name.rpartition(".")[0]).split(".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = anchor[:len(anchor) - node.level + 1] if node.level else []
            origin = ".".join(parts + ([node.module] if node.module else []))
            yield origin
            yield from (f"{origin}.{alias.name}" for alias in node.names)


def _loaded_by_name(tree):
    """Line and name argument of each by-name load, also of a loader passed on, as to asyncio.to_thread."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            values = [node.func, *node.args]
            for index, value in enumerate(values):
                if getattr(value, "id", getattr(value, "attr", None)) in {"import_module", "__import__"}:
                    argument = values[index + 1] if index + 1 < len(values) else None
                    yield node.lineno, argument.value if isinstance(argument, ast.Constant) else None


def test_modules_the_app_loads_by_name_are_reached_by_imports():
    """PyInstaller collects the modules that import statements reach from the entry point, not names in strings."""
    modules = _app_modules()
    packaged, pending = set(), ["app.packaged_entry"]
    while pending:
        name = pending.pop()
        if name in modules and name not in packaged:
            packaged.add(name)
            pending.append(name.rpartition(".")[0])
            pending.extend(_imported(name, *modules[name][1:]))
    unseen = []
    for path, _, tree in modules.values():
        site = path.relative_to(ROOT).as_posix()
        for line, target in _loaded_by_name(tree):
            if not isinstance(target, str) or target.startswith("."):
                unseen.append(f"{site}:{line} loads a name known only at run time")
            elif target.partition(".")[0] == "app" and target not in packaged:
                unseen.append(f"{site}:{line} loads {target}")
    assert not unseen, unseen


def test_base_runtime_adds_no_optional_ml_dependencies():
    requirements = (ROOT / "requirements.txt").read_text().splitlines()
    names = {line.split("==")[0].lower() for line in requirements if "==" in line}
    assert "tzdata==2026.4" in requirements
    assert not names & {
        "spacy",
        "torch",
        "transformers",
        "sentence-transformers",
        "onnxruntime",
        "llama-cpp-python",
    }
