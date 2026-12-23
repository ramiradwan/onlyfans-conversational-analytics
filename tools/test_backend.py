"""Run the same backend lanes locally and in Actions.

Examples:
  python tools/test_backend.py fast
  python tools/test_backend.py integration --shard 2 -- -x
  python tools/test_backend.py stateful --profile analytics_convergence_fast
  python tools/test_backend.py list windows-analytics
  python tools/test_backend.py windows-platform-contract --shard 2
  python tools/test_backend.py list all --validate
  python tools/test_backend.py list windows-full-regression --shard 1 --validate
  python tools/test_backend.py windows-full-regression --shard 2
  python tools/test_backend.py windows-full-regression --windows-v9-group full-2 --workers 4
  python tools/test_backend.py update-windows-v9-manifest --inventory raw/report.json
  python tools/test_backend.py validate-windows-v9-manifest --inventory raw/report.json

Use the repository's Python environment and build the frontend before full
collection, just as for bare ``python -m pytest``. Arguments after ``--`` go
unchanged to pytest, so a file/node ID or ``-k`` can narrow a lane locally.
"""

from __future__ import annotations

import argparse
import ast
import json
import locale
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.ci_selection import LANES, LEGACY_EXCLUDED, SelectionError, load_manifest
from tools import ci_windows_shards as windows_shards
from tools import ci_windows_v9 as windows_v9


ALIASES = {"backend-fast": "fast", "analytics-integration": "integration",
           "windows-platform-contract": "windows-platform", "analytics-windows-contract": "windows-analytics",
           "windows-full-regression": "legacy-windows"}


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument("command", nargs="?", help="Lane name, list, update-manifest, update-windows-manifest, or validate-windows-manifest")
    result.add_argument("list_lane", nargs="?", help="Lane to inspect after list (default: all)")
    result.add_argument("--lane", choices=(*LANES, *ALIASES), help="Alternative to the positional lane name")
    result.add_argument("--list", dest="list_only", action="store_true", help="Collect and print the selected lane without executing tests")
    result.add_argument("--shard", type=int, choices=range(1, 5))
    result.add_argument("--profile", help="Exact checked-in Hypothesis profile, or analytics_oracle_falsifiers")
    result.add_argument("--output-dir", type=Path, help="JUnit and CI report directory")
    result.add_argument("--manifest", type=Path, default=ROOT / "ci/backend-test-shards.json")
    result.add_argument("--windows-v9-group", choices=windows_v9.GROUPS, help="Select a production v9 Windows shard (complete raw inventory)")
    result.add_argument("--windows-v9-manifest", type=Path, default=ROOT / windows_v9.PATH)
    result.add_argument("--windows-manifest", type=Path, default=ROOT / "ci/windows-full-test-shards.json")
    result.add_argument("--inventory", type=Path, help="Complete raw unsharded Windows collection report for update-windows-manifest")
    result.add_argument("--validate", action="store_true", help="Check full manifest inventory while listing all tests")
    result.add_argument("--rebalance", action="store_true", help="Reassign all integration files, only with measured --timings")
    result.add_argument("--timings", type=Path, help="Downloaded CI report directory, report.json, or file-to-seconds JSON")
    result.add_argument("--timings-manifest", type=Path, help="Windows shard manifest from the source timing run")
    result.add_argument("--dry-run", action="store_true", help="Print the command or manifest diff without running/writing")
    result.add_argument("--workers", type=int, default=None,
                        help="pytest-xdist workers for a non-stateful lane, then one serial process (default: CI_PYTEST_WORKERS or 0)")
    result.add_argument("--work-dir", type=Path, help="Parent directory for per-phase temporary files and reports")
    result.add_argument("--contention", type=float, default=None,
                        help="update-windows-manifest: measured parallel slowdown; weighs non-serial tests by it over --workers")
    result.add_argument("--dist", default=None,
                        help="pytest-xdist scheduler for the parallel phase: load or worksteal (default: CI_PYTEST_DIST or load)")
    result.add_argument("--clock-ahead-days", type=int, default=None,
                        help="Run the lane with the wall clock moved ahead by this many days (default: CI_CLOCK_AHEAD_DAYS or 0)")
    return result


def worker_count(args: argparse.Namespace) -> int:
    value = args.workers if args.workers is not None else os.environ.get("CI_PYTEST_WORKERS", "0") or "0"
    try:
        workers = int(value)
    except ValueError:
        raise SelectionError("CI_PYTEST_WORKERS must be a non-negative integer") from None
    if workers < 0:
        raise SelectionError("--workers must be a non-negative integer")
    if lane_name(args) in {"stateful", "scale"} or args.command == "list" or args.list_only:
        if args.workers:
            raise SelectionError("--workers applies to executed lanes other than stateful and scale")
        return 0
    return workers


def lane_scheduler(args: argparse.Namespace, workers: int) -> str:
    from tools.test_backend_parallel import LANE_SCHEDULERS

    value = args.dist if args.dist is not None else os.environ.get("CI_PYTEST_DIST", "") or "load"
    if value not in LANE_SCHEDULERS:
        raise SelectionError(f"CI_PYTEST_DIST and --dist must be one of {', '.join(LANE_SCHEDULERS)}")
    if args.dist is not None and not workers:
        raise SelectionError("--dist applies only to lanes run on parallel workers")
    return value


def integration_files(root: Path) -> dict[str, int]:
    """Read explicit declarations without importing tests or starting runtimes."""
    result = {}
    for path in sorted((root / "tests").rglob("test_*.py")):
        if "fixtures" in path.parts or "architecture_invalid" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        declarations = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute) and node.func.attr == "ci_tier"]
        if any(node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "integration"
               for node in declarations):
            result[path.relative_to(root).as_posix()] = max(1, sum(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
                for node in ast.walk(tree)))
    return result


def updated_manifest(manifest: dict[str, Any], files: dict[str, int], *,
                     timings: dict[str, float] | None = None, rebalance: bool = False) -> dict[str, Any]:
    """Keep existing assignments unless a reviewer explicitly requests balancing."""
    result = json.loads(json.dumps(manifest))
    if rebalance and (timings is None or set(files) - set(timings)):
        raise SelectionError("Rebalancing requires measured timing seconds for every integration file")
    if timings is not None and any(not isinstance(value, (float, int)) or isinstance(value, bool)
                                   or value < 0 or not math.isfinite(value) for value in timings.values()):
        raise SelectionError("Timing values must be finite non-negative seconds")
    assignments = {} if rebalance else {path: shard for path, shard in manifest["integration_shards"].items() if path in files}
    weights = timings or files
    fallback = statistics.median(timings.values()) if timings else None
    weight = lambda path: float(weights.get(path, fallback if fallback is not None else files[path]))
    loads = {shard: sum(weight(path) for path, owner in assignments.items() if owner == shard)
             for shard in range(1, 5)}
    pending = set(files) - set(assignments)
    for path in sorted(pending, key=lambda name: (-weight(name), name)):
        shard = min(loads, key=lambda number: (loads[number], number))
        assignments[path] = shard
        loads[shard] += weight(path)
    result["integration_shards"] = dict(sorted(assignments.items()))
    if rebalance:
        result["assignment_basis"] = {"status": "measured", "method": "reviewed file-duration longest-first allocation",
                                      "timing_seconds": dict(sorted(timings.items()))}
    elif assignments != manifest["integration_shards"]:
        result["assignment_basis"]["status"] = "provisional_unmeasured"
        result["assignment_basis"]["method"] = "preserved existing assignments; new files assigned deterministically by declared test counts"
    return result


def lane_name(args: argparse.Namespace) -> str:
    raw_lane = args.lane or (args.list_lane or "all" if args.command == "list" else args.command)
    return ALIASES.get(raw_lane, raw_lane)


def explicit_targets(extra: list[str]) -> list[str]:
    return [value for value in extra if not value.startswith("-")
            and (value.endswith(".py") or ".py::" in value or (ROOT / value).is_dir())]


def build_command(args: argparse.Namespace, extra: list[str], manifest: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    listing = args.command == "list" or args.list_only
    lane = lane_name(args)
    if lane not in LANES:
        raise SelectionError("Choose a lane, for example: python tools/test_backend.py fast")
    if args.list_lane and not listing:
        raise SelectionError("Pytest arguments must follow --")
    if args.shard is not None and lane not in {"integration", "windows-platform", "legacy-windows", "scale"}:
        raise SelectionError("--shard is only valid for integration, scale, windows-platform or windows-full-regression")
    if lane == "scale" and args.shard not in (None, 1, 2):
        raise SelectionError("Scale has exactly two shards")
    if lane == "windows-platform" and args.shard not in (None, 1, 2, 3):
        raise SelectionError("Windows platform contract has exactly three shards: --shard 1, 2 or 3")
    if lane == "legacy-windows" and args.shard not in (None, *windows_shards.SHARDS):
        raise SelectionError("Full Windows regression has exactly three shards: --shard 1, 2 or 3")
    if args.profile is not None and lane != "stateful":
        raise SelectionError("--profile is only valid for stateful")
    if args.validate and (not listing or (lane != "all" and not (lane == "legacy-windows" and args.shard)) or extra):
        raise SelectionError("Use list all --validate or list windows-full-regression --shard N --validate without pytest selection arguments")
    if args.rebalance or args.timings or args.inventory or args.contention is not None:
        raise SelectionError("--rebalance, --timings, --inventory and --contention belong to manifest update commands")
    if args.windows_v9_group and (lane != "legacy-windows" or args.shard or args.profile or explicit_targets(extra) or extra):
        raise SelectionError("--windows-v9-group requires the raw Windows lane without narrowing or extra pytest arguments")
    environment = os.environ.copy()
    environment.pop("HYPOTHESIS_PROFILE", None)
    if args.clock_ahead_days is not None:
        if args.clock_ahead_days < 0:
            raise SelectionError("--clock-ahead-days must be a non-negative whole number of days")
        # tests/conftest.py reads this variable and moves the clock for the whole pytest process tree.
        environment["CI_CLOCK_AHEAD_DAYS"] = str(args.clock_ahead_days)
    if lane == "stateful":
        profile = manifest["stateful_profiles"].get(args.profile)
        if profile is None:
            raise SelectionError("Choose --profile from: " + ", ".join(manifest["stateful_profiles"]))
        if profile["hypothesis_profile"]:
            environment["HYPOTHESIS_PROFILE"] = profile["hypothesis_profile"]
        else:
            environment.pop("HYPOTHESIS_PROFILE", None)
    identity = {"fast": "backend-fast", "windows-platform": "windows-platform-contract",
                "windows-analytics": "analytics-windows-contract"}.get(lane, lane)
    if lane == "integration" and args.shard:
        identity = f"analytics-integration-{args.shard}"
    elif lane == "scale" and args.shard:
        identity = f"analytics-scale-qualification-{args.shard}"
    elif lane == "windows-platform" and args.shard:
        identity = f"windows-platform-contract-{args.shard}"
    elif lane == "stateful":
        identity = args.profile
    elif lane == "legacy-windows":
        identity = "windows-full-regression" + (f"-{args.shard}" if args.shard else "")
    if args.windows_v9_group:
        identity = f"candidate-{args.windows_v9_group}"
    environment.setdefault("CI_TEST_LANE", identity)
    output = args.output_dir or Path(environment.get("CI_REPORT_DIR", ROOT / "artifacts/ci-tests" / identity))
    command = [sys.executable, "-m", "pytest", "-p", "tools.ci_pytest", "--override-ini=addopts=",
               "--ci-output-dir", str(output),
               "--junitxml", str(output / "junit.xml"), "--durations=50", "--durations-min=0.25"]
    if lane == "legacy-windows":
        command.extend(["-m", windows_shards.LEGACY_WINDOWS_EXPRESSION])
        if args.windows_v9_group:
            command.extend(["--ci-windows-v9", args.windows_v9_group, "--ci-windows-v9-manifest", str(args.windows_v9_manifest)])
        elif args.shard:
            command.extend(["--ci-windows-shard", str(args.shard), "--ci-windows-manifest", str(args.windows_manifest)])
    else:
        command.extend(["--ci-lane", lane, "--ci-manifest", str(args.manifest)])
        if args.shard:
            command.extend(["--ci-shard", str(args.shard)])
    if args.profile:
        command.extend(["--ci-profile", args.profile])
        # Loading a different module registers a different Hypothesis profile;
        # collect only this profile's selectors, as in the original workflow.
        if not explicit_targets(extra):
            command.extend(manifest["stateful_profiles"][args.profile]["selectors"])
    full_inventory = lane != "stateful" and not explicit_targets(extra) and not any(
        value == "--ignore" or value.startswith("--ignore=") or value == "--ignore-glob"
        or value.startswith("--ignore-glob=") for value in extra)
    if (args.validate or full_inventory) and (lane != "legacy-windows" or args.shard):
        command.append("--ci-validate")
    if listing:
        command.extend(["--collect-only", "-q"])
    command.extend(extra)
    return command, environment


def prerequisite_errors(lane: str, profile: str | None, targets: list[str], *, root: Path = ROOT,
                        execute: bool = True) -> list[str]:
    """Explain missing local bootstrap inputs before a long collection fails."""
    errors = []
    full_collection = not targets and lane != "stateful"
    needs_agent = profile in {"agent_tier_a_general", "agent_tier_a_deletion"}
    if full_collection and not (root / "app/static/dist/index.html").is_file():
        errors.append("Frontend build missing: run npm ci --prefix frontend && npm run build --prefix frontend")
    if full_collection and not (root / "extension/dist/manifest.json").is_file():
        errors.append("Extension build missing: run npm ci --prefix extension && npm run build --prefix extension")
    if (full_collection or needs_agent) and not (root / "extension/node_modules").is_dir():
        errors.append("Extension test dependencies missing: run npm ci --prefix extension")
    if (full_collection or needs_agent) and shutil.which("node") is None:
        errors.append("Node.js is missing from PATH: install the CI Node.js 22 runtime and reopen your terminal")
    if (execute and full_collection and lane != "windows-analytics"
            and shutil.which("openssl") is None):
        if os.name == "nt":
            errors.append('OpenSSL is missing from PATH. With Git for Windows installed, run: '
                          '$env:Path = "C:\\Program Files\\Git\\usr\\bin;$env:Path" '
                          '(otherwise install Git for Windows first: winget install --id Git.Git)')
        else:
            errors.append("OpenSSL is missing from PATH; on Ubuntu run sudo apt-get install openssl")
    return errors


def read_timings(path: Path) -> dict[str, float]:
    """Import real phase timings; median repeated samples without mixing OSes."""
    paths = sorted(path.rglob("report.json")) if path.is_dir() else [path]
    samples: dict[str, list[float]] = {}
    for report_path in paths:
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise SelectionError(f"Expected a timing mapping or CI report object: {report_path}")
        if not path.is_dir() and isinstance(payload, dict) and "schema" not in payload:
            return payload
        if payload.get("schema") != "ci-test-report/v1":
            continue
        if (payload.get("platform") != "Linux" or payload.get("collect_only")
                or payload.get("exit_code") != 0 or not payload.get("complete")
                or payload.get("profile") or payload.get("selection_profile") or payload.get("collection_errors")):
            continue
        if payload.get("partial") and payload.get("lane") not in {
                "legacy-linux", "backend-linux", "build-and-test-test-backend"}:
            continue
        narrowing = payload.get("selection", {})
        if narrowing.get("keyword") or any("::" in target for target in narrowing.get("targets", [])):
            continue
        # Only complete required file populations are useful for balancing.
        # This catches positional parameter/class slices and --deselect even
        # when a producer's generic partial flag did not record them.
        expected_by_file: dict[str, set[str]] = {}
        for row in payload.get("collected", []):
            # Integration lanes intentionally omit fast cases in mixed-tier
            # modules. Require the whole integration population of that file,
            # not its separately executed fast population.
            if (payload.get("lane", "").startswith("analytics-integration-")
                    and "tier" in row and row["tier"] != "integration"):
                continue
            if not set(row["markers"]) & (LEGACY_EXCLUDED | {"windows_production"}):
                expected_by_file.setdefault(row["nodeid"].split("::", 1)[0], set()).add(row["nodeid"])
        selected_by_file: dict[str, set[str]] = {}
        for nodeid in payload.get("selected", []):
            selected_by_file.setdefault(nodeid.split("::", 1)[0], set()).add(nodeid)
        totals: dict[str, float] = {}
        for phase in payload.get("reports", []):
            if "subtest" in phase:
                continue  # The parent call already includes child execution.
            file = phase["nodeid"].split("::", 1)[0]
            if not expected_by_file.get(file) or selected_by_file.get(file) != expected_by_file[file]:
                continue
            totals[file] = totals.get(file, 0.0) + float(phase["duration"])
        for file, seconds in totals.items():
            samples.setdefault(file, []).append(seconds)
    if not samples:
        raise SelectionError("No successful Linux execution reports found; collect-only, failed, partial and stateful runs do not supply shard timings")
    return {file: statistics.median(seconds) for file, seconds in sorted(samples.items())}


def run_streaming(command: list[str], environment: dict[str, str], output: Path, *, append: bool = False) -> int:
    """Retain the same diagnostic log locally while streaming normal pytest UI."""
    output.mkdir(parents=True, exist_ok=True)
    # Do not force Python stdio to UTF-8: on Windows that changes descendant
    # writers without changing subprocess.run(text=True)'s locale decoder.
    # The resulting reader-thread UnicodeDecodeError can even yield stdout=None.
    environment = dict(environment, PYTHONUNBUFFERED="1")
    encoding = environment.get("PYTHONIOENCODING", "").split(":", 1)[0] or None
    if encoding is None and environment.get("PYTHONUTF8") in {"0", "1"}:
        encoding = "utf-8" if environment["PYTHONUTF8"] == "1" else locale.getencoding()
    with (output / "run.log").open("a" if append else "w", encoding="utf-8") as log:
        process = subprocess.Popen(command, cwd=ROOT, env=environment, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, encoding=encoding, errors="replace")
        try:
            assert process.stdout is not None
            for line in process.stdout:
                print(line, end="", flush=True)
                log.write(line)
                log.flush()
            return process.wait()
        except KeyboardInterrupt:
            # The child normally receives the console interrupt too. Give
            # pytest time to flush its partial report before stopping our child.
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            return 130
        finally:
            if process.stdout is not None:
                process.stdout.close()


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    split = values.index("--") if "--" in values else len(values)
    args = parser().parse_args(values[:split])
    extra = values[split + 1:] if split < len(values) else []
    try:
        if args.timings_manifest and (args.command != "update-windows-v9-manifest" or not args.rebalance):
            raise SelectionError("--timings-manifest applies only to a measured Windows rebalance")
        if args.command in {"validate-windows-v9-manifest", "update-windows-v9-manifest"}:
            if (extra or args.lane or args.list_lane or args.shard or args.profile or args.validate or args.list_only
                    or args.windows_v9_group or args.workers is not None or args.contention is not None or not args.inventory):
                raise SelectionError("Production v9 maintenance requires --inventory <raw Windows report>; update accepts --rebalance --timings <complete report directory> and --dry-run")
            plan = windows_v9.load_manifest(ROOT, args.windows_v9_manifest, allow_previous=args.rebalance)
            raw = windows_shards.read_inventory(args.inventory)
            contracts = load_manifest(ROOT, args.manifest)["windows_contracts"]
            if args.command == "validate-windows-v9-manifest":
                if args.rebalance or args.timings or args.dry_run:
                    raise SelectionError("Validation does not accept update options")
                groups = windows_v9.groups(raw["collected"], plan, contracts)
                print(f"Validated production v9: {len(groups)} shards, {len(set().union(*groups.values()))} default nodes")
                return 0
            if args.rebalance != bool(args.timings):
                raise SelectionError("Use --rebalance with a complete same-source --timings directory")
            sample_plan = windows_v9.load_manifest(ROOT, args.timings_manifest, allow_previous=True) if args.timings_manifest else plan
            timings = windows_v9.read_timings(args.timings, raw, sample_plan, contracts) if args.timings else None
            updated = windows_v9.updated_manifest(plan, raw, contracts, rebalance=args.rebalance, timings=timings)
            content = json.dumps(updated, indent=2) + "\n"
            if args.dry_run:
                import difflib
                print("".join(difflib.unified_diff(args.windows_v9_manifest.read_text(encoding="utf-8").splitlines(True), content.splitlines(True), fromfile=str(args.windows_v9_manifest), tofile="updated v9 manifest")), end="")
            else:
                args.windows_v9_manifest.write_text(content, encoding="utf-8")
                print(f"Updated production v9 manifest: {args.windows_v9_manifest}")
            return 0
        if args.command == "validate-windows-manifest":
            if (extra or args.lane or args.list_lane or args.shard or args.profile or args.validate
                    or args.list_only or args.rebalance or args.timings or args.dry_run or not args.inventory):
                raise SelectionError("validate-windows-manifest requires --inventory <raw-unsharded-Windows-report.json>; optional --windows-manifest")
            inventory = windows_shards.read_inventory(args.inventory)
            partition = windows_shards.load_manifest(ROOT, args.windows_manifest)
            windows_shards.validate_inventory(inventory["collected"], partition, complete=True)
            print(f"Validated full Windows inventory: {len(partition['files'])} files, "
                  f"{len(inventory['selected'])} default tests, {len(windows_shards.SHARDS)} exhaustive shards")
            return 0
        if args.command == "update-windows-manifest":
            if (extra or args.lane or args.list_lane or args.shard or args.profile or args.validate or args.list_only
                    or not args.inventory or (args.workers is None) != (args.contention is None)):
                raise SelectionError("update-windows-manifest requires --inventory <raw-unsharded-report.json>; optional --timings, --rebalance, "
                                     "--workers with --contention, --windows-manifest and --dry-run")
            previous = windows_shards.load_manifest(ROOT, args.windows_manifest) if args.windows_manifest.exists() else None
            inventory = windows_shards.read_inventory(args.inventory)
            timings = windows_shards.read_inventory(args.timings, execution=True) if args.timings else None
            model = None if args.workers is None else windows_shards.phase_model(args.workers, args.contention)
            updated = windows_shards.updated_manifest(previous, inventory, timing_report=timings,
                                                      rebalance=args.rebalance, model=model)
            content = json.dumps(updated, indent=2) + "\n"
            if args.dry_run:
                import difflib
                original = args.windows_manifest.read_text(encoding="utf-8") if args.windows_manifest.exists() else ""
                print("".join(difflib.unified_diff(original.splitlines(True), content.splitlines(True),
                                                  fromfile=str(args.windows_manifest), tofile="updated Windows manifest")), end="")
            else:
                args.windows_manifest.write_text(content, encoding="utf-8")
                print(f"Updated {args.windows_manifest}; review owners and assignment_basis.unmeasured_files")
            return 0
        # The exhaustive reference must still run with missing or invalid tier
        # metadata. Loading its manifest would couple the two parity oracles.
        manifest = {} if lane_name(args) == "legacy-windows" else load_manifest(ROOT, args.manifest)
        if args.command == "update-manifest":
            if extra or args.lane or args.list_lane or args.shard or args.profile or args.validate or args.list_only or args.inventory:
                raise SelectionError("update-manifest accepts only --manifest, --timings, --rebalance and --dry-run")
            timings = read_timings(args.timings) if args.timings else None
            updated = updated_manifest(manifest, integration_files(ROOT), timings=timings, rebalance=args.rebalance)
            content = json.dumps(updated, indent=2) + "\n"
            if args.dry_run:
                import difflib
                print("".join(difflib.unified_diff(args.manifest.read_text(encoding="utf-8").splitlines(True),
                                                  content.splitlines(True), fromfile=str(args.manifest), tofile="updated manifest")), end="")
            else:
                args.manifest.write_text(content, encoding="utf-8")
                print(f"Updated {args.manifest}; existing assignments {'rebalanced from measurements' if args.rebalance else 'preserved'}")
            return 0
        command, environment = build_command(args, extra, manifest)
        workers = worker_count(args)
        dist = lane_scheduler(args, workers)
        print(subprocess.list2cmdline(command), flush=True)
        if workers:
            print(f"Parallel phase: {workers} pytest-xdist workers ({dist}); serial-marked tests then run in one process",
                  flush=True)
        if args.dry_run:
            return 0
        errors = prerequisite_errors(lane_name(args), args.profile, explicit_targets(extra),
                                     execute=not (args.command == "list" or args.list_only))
        if errors:
            raise SelectionError("\n".join(errors))
        output = Path(command[command.index("--ci-output-dir") + 1])
        if not workers:
            return run_streaming(command, environment, output)
        from tools import test_backend_parallel as parallel

        output.mkdir(parents=True, exist_ok=True)
        (output / "run.log").write_text("", encoding="utf-8")

        def run_phase(phase_command: list[str], phase_environment: dict[str, str]) -> int:
            print(subprocess.list2cmdline(phase_command), flush=True)
            return run_streaming(phase_command, phase_environment, output, append=True)

        work_root = args.work_dir or Path(tempfile.gettempdir()) / "ofca-ci"
        try:
            return parallel.run_lane(command, environment, output, workers=workers,
                                     work_root=work_root.resolve(), run=run_phase, dist=dist)
        except ValueError as error:
            print(f"Backend parallel evidence error: {error}", file=sys.stderr)
            return 2
    except (SelectionError, windows_shards.WindowsShardError, OSError, json.JSONDecodeError) as error:
        print(f"Backend CI selection error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
