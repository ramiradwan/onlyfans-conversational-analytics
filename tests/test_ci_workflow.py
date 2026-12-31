"""Behavioural falsifiers for CI's coverage of Windows-only backend tests.

`pytest.ini` carries no OS selection: tests guarded with
`@pytest.mark.skipif(os.name != "nt", ...)` only execute where a job actually
runs on a Windows runner. `windows-package.yml` runs only on an explicit
dispatch, so it never runs on a push or pull request; `ci.yml` is the only
workflow that does, and it must itself contain a job that runs pytest on a
Windows runner.

Jobs are matched by what a step collects rather than by an exact command
string, because marker selection still collects every test path and must not
make a job invisible to these checks.
"""

from __future__ import annotations

import shlex
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [pytest.mark.ci_tier("fast")]


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
PYTEST_INI = ROOT / "pytest.ini"

BACKEND_TEST_COMMAND = "python -m pytest"
BACKEND_DEPENDENCIES = "./tools/ci-backend-dependencies"
PROFILE_COMMAND = "python tools/ci_backend_profiles.py --output-dir artifacts/ci-tests"
FRONTEND_BUILD_COMMAND = "npm run build:assets --prefix frontend"
WINDOWS_PRODUCTION_MARKER = "windows_production"


def test_native_desktop_contracts_are_required_without_installing_or_publishing_packages():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    job = jobs["desktop-native-contracts"]
    assert job["runs-on"] == "windows-latest" and "if" not in job
    assert job["env"]["RUSTUP_TOOLCHAIN"] == "1.98.1"
    command = next(step["run"] for step in job["steps"] if "cargo test" in step.get("run", ""))
    assert "--locked" in command and "--features qualification-tools" in command
    for selector in ("--bin Bridge", "--test process_lifetime", "--test prerequisite", "--test optional_delivery", "--test-threads=1"):
        assert selector in command
    assert "$LASTEXITCODE -ne 0" in command
    assert "--include-ignored" not in command and "Add-AppxPackage" not in command
    assert "desktop-native-contracts" in jobs["required-ci-gate"]["needs"]


def test_required_web_job_qualifies_delivery_without_upload_credentials():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["web-build-and-test"]
    steps = job["steps"]
    install = next(i for i, step in enumerate(steps) if step.get("name") == "Install locked desktop delivery test dependencies")
    execute = next(i for i, step in enumerate(steps) if step.get("name") == "Test desktop serving and publication boundaries")
    assert install < execute
    assert steps[install]["run"] == "npm ci --ignore-scripts --no-audit --no-fund --prefix tools/desktop-delivery"
    assert steps[execute]["run"] == "npm test --prefix tools/desktop-delivery"
    assert "if" not in steps[execute] and not steps[execute].get("continue-on-error")
    assert "secrets." not in json.dumps(job)
FIXED_SQLCIPHER_BUILDER = "packaging\\sqlcipher\\build-fixed-wheel.ps1"
STATEFUL_TIER_A_MARKER = "stateful_tier_a"
STATEFUL_TIER_B_MARKER = "stateful_tier_b"
STATEFUL_AGENT_TIER_A_MARKER = "stateful_agent_tier_a"
TIER_A_TARGETS = {
    "tier_a_general": "tests/stateful/test_brain_ingestion.py::TestBrainIngestionGeneral",
    "tier_a_deletion": "tests/stateful/test_brain_ingestion.py::TestBrainIngestionDeletion",
}
ANALYTICS_DETERMINISM_TARGET = "tests/stateful/test_analytics_determinism.py::TestAnalyticsDeterminism"
ANALYTICS_DETERMINISM_PROFILE = "analytics_determinism_fast"
TIER_B_TARGETS = {
    "tier_b_general": "tests/stateful/test_brain_persistent_ingestion.py::TestPersistentGeneral",
    "tier_b_deletion": "tests/stateful/test_brain_persistent_ingestion.py::TestPersistentDeletion",
    "windows_persistence_smoke": "tests/stateful/test_brain_persistent_ingestion.py::TestWindowsProductionPersistenceSmoke",
}
AGENT_TIER_A_TARGETS = {
    "agent_tier_a_general": "tests/stateful/test_agent_delivery.py::TestAgentDeliveryGeneral",
    "agent_tier_a_deletion": "tests/stateful/test_agent_delivery.py::TestAgentDeliveryDeletion",
}
ANALYTICS_CONVERGENCE_TARGETS = {
    "analytics_convergence_fast": (
        "tests/stateful/test_analytics_equivalence.py::TestAnalyticsConvergence"
    ),
    "analytics_deletion_fast": (
        "tests/stateful/test_analytics_equivalence.py::TestAnalyticsDeletionConvergence"
    ),
}
ANALYTICS_CONVERGENCE_FALSIFIER_TARGETS = (
    "tests/stateful/test_analytics_equivalence.py::test_analytics_convergence_falsifiers_reject_metric_provenance_identity_graph_and_deletion_faults",
    "tests/stateful/test_analytics_equivalence.py::test_shared_oracle_rejects_same_forged_topic_or_entity_graph_in_both_artifacts",
    "tests/stateful/test_analytics_equivalence.py::test_shared_oracle_rejects_same_stale_deleted_message_metric_in_both_artifacts",
    "tests/stateful/test_analytics_equivalence.py::test_active_publication_oracle_rejects_stale_deleted_material_with_current_witness",
    "tests/stateful/test_analytics_equivalence.py::test_deliberate_falsifier_failure_configures_hypothesis_shrink_phase",
)

BROWSER_SUITE_DIRECTORY = "tools/e2e-capture"
BROWSER_SUITE_INVOCATIONS = ("npm test", "npm run test", "playwright test", "node ci/run.mjs")
WINDOWS_ONLY_SPEC_GUARD = 'process.platform !== \'win32\''


def _workflow_document() -> dict[str, Any]:
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{WORKFLOW} is not a mapping document"
    return document


def test_pull_request_body_edits_do_not_rerun_heavy_ci() -> None:
    # BaseLoader preserves YAML's "on" key instead of coercing it to True.
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    events = workflow["on"]["pull_request"]
    assert "edited" not in events.get("types", []), (
        "PR body edits belong to the standalone architecture-impact workflow, not heavy CI"
    )
    assert {"opened", "synchronize", "reopened"} <= set(events["types"])


def _jobs(workflow: dict[str, Any]) -> dict[str, Any]:
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and jobs, "the workflow declares no jobs"
    return jobs


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps") or []
    assert isinstance(steps, list)
    return [step for step in steps if isinstance(step, dict)]


def _runs_on_windows(job: dict[str, Any]) -> bool:
    runner = job.get("runs-on")
    return isinstance(runner, str) and runner.lower().startswith("windows")


def _run_step_indexes(job: dict[str, Any], command: str) -> list[int]:
    return [
        index
        for index, step in enumerate(_steps(job))
        if isinstance(step.get("run"), str) and step["run"].strip() == command
    ]


def _backend_dependency_install_indexes(job: dict[str, Any]) -> list[int]:
    """Find the dependency install even when Windows supplies a wheelhouse."""

    return [
        index
        for index, step in enumerate(_steps(job))
        if step.get("uses") == BACKEND_DEPENDENCIES
        or (isinstance(step.get("run"), str)
            and "python -m pip install" in step["run"] and "requirements-dev.txt" in step["run"])
    ]


def _fixed_sqlcipher_build_indexes(job: dict[str, Any]) -> list[int]:
    return [
        index
        for index, step in enumerate(_steps(job))
        if isinstance(step.get("run"), str) and FIXED_SQLCIPHER_BUILDER in step["run"]
    ]


def _collects_the_whole_suite(command: str) -> bool:
    """Whether a command collects every path in ``testpaths``.

    Marker selection narrows what runs but not what is collected, so those
    steps still import the whole tree and still need the frontend build. A
    step naming explicit test paths collects a subset and does not.
    """

    tokens = shlex.split(command)
    if tokens[:2] == ["python", "tools/test_backend.py"]:
        return True
    if tokens[:3] != ["python", "-m", "pytest"]:
        return False
    remaining = tokens[3:]
    index = 0
    while index < len(remaining):
        if remaining[index] == "-m":
            index += 2
            continue
        if remaining[index].startswith("-"):
            index += 1
            continue
        return False
    return True


def _backend_suite_indexes(job: dict[str, Any]) -> list[int]:
    return [
        index
        for index, step in enumerate(_steps(job))
        if isinstance(step.get("run"), str)
        and _collects_the_whole_suite(step["run"].strip())
    ]


def _assert_a_windows_runner_executes_the_backend_tests(
    workflow: dict[str, Any],
) -> str:
    """The job is identified by what it runs, not by its name.

    Returns the job name so callers can locate it without re-deriving it.
    """

    names = sorted(
        name
        for name, job in _jobs(workflow).items()
        if _runs_on_windows(job)
        and any(
            "--windows-v9-group platform-${{ matrix.shard }}" in str(step.get("run", ""))
            for step in _steps(job)
        )
    )
    assert len(names) == 1, (
        "exactly one ci.yml job must run the Windows platform contract on a Windows "
        f"runner, so tests guarded with skipif(os.name != \"nt\") execute "
        f"somewhere; found {names}"
    )
    return names[0]


def _assert_the_windows_job_installs_dependencies_before_testing(
    workflow: dict[str, Any],
) -> None:
    job_name = _assert_a_windows_runner_executes_the_backend_tests(workflow)
    job = _jobs(workflow)[job_name]

    install = _backend_dependency_install_indexes(job)
    test = _backend_suite_indexes(job)
    assert install, "the Windows job never installs the backend dependencies"
    assert install[0] < test[0], (
        "the Windows job must install backend dependencies before running pytest"
    )


def _jobs_testing_backend(workflow: dict[str, Any]) -> list[str]:
    return sorted(
        name
        for name, job in _jobs(workflow).items()
        if _backend_suite_indexes(job)
    )


def _assert_the_frontend_is_built_before_the_backend_tests_run(
    workflow: dict[str, Any],
) -> None:
    names = _jobs_testing_backend(workflow)
    assert names, f"no ci.yml job runs `{BACKEND_TEST_COMMAND}`"
    for name in names:
        job = _jobs(workflow)[name]
        build = _run_step_indexes(job, FRONTEND_BUILD_COMMAND)
        test = _backend_suite_indexes(job)
        assert build, (
            f"job `{name}` runs `{BACKEND_TEST_COMMAND}` but never builds the "
            f"frontend (`{FRONTEND_BUILD_COMMAND}`)"
        )
        assert build[0] < test[0], (
            f"job `{name}` must build the frontend before pytest runs"
        )


def test_a_windows_runner_executes_the_backend_tests_on_every_push() -> None:
    """Retargeting the Windows job at ubuntu-latest turns the named check red.

    That is the failure mode this check exists to catch: the backend suite
    still runs, still passes, and every `skipif(os.name != \"nt\")` test quietly
    stops executing anywhere in CI.
    """

    workflow = _workflow_document()
    windows_job = _assert_a_windows_runner_executes_the_backend_tests(workflow)

    retargeted = deepcopy(workflow)
    _jobs(retargeted)[windows_job]["runs-on"] = "ubuntu-latest"
    with pytest.raises(AssertionError, match="exactly one ci.yml job must run"):
        _assert_a_windows_runner_executes_the_backend_tests(retargeted)


def test_the_windows_job_installs_backend_dependencies_before_testing() -> None:
    """Moving pytest ahead of the dependency install turns the named check red."""

    workflow = _workflow_document()
    _assert_the_windows_job_installs_dependencies_before_testing(workflow)

    reordered = deepcopy(workflow)
    windows_job = _assert_a_windows_runner_executes_the_backend_tests(reordered)
    steps = _jobs(reordered)[windows_job]["steps"]
    test_index = _backend_suite_indexes(_jobs(reordered)[windows_job])[0]
    steps.insert(0, steps.pop(test_index))
    with pytest.raises(
        AssertionError, match="must install backend dependencies before running pytest"
    ):
        _assert_the_windows_job_installs_dependencies_before_testing(reordered)


def test_windows_ci_builds_the_fixed_wheel_before_resolving_requirements() -> None:
    """Removing the local wheel build makes the Windows requirement unsatisfiable."""

    workflow = _workflow_document()
    windows_job = _assert_a_windows_runner_executes_the_backend_tests(workflow)
    job = _jobs(workflow)[windows_job]
    install = _backend_dependency_install_indexes(job)
    wheel_job = _jobs(workflow).get("fixed-sqlcipher-wheel")
    assert isinstance(wheel_job, dict), "CI must declare the fixed SQLCipher wheel job"
    wheel = _fixed_sqlcipher_build_indexes(wheel_job)
    assert len(wheel) == 1, "CI must construct exactly one fixed SQLCipher wheel"
    assert set(_jobs(workflow)[windows_job]["needs"]) == {"fixed-sqlcipher-wheel", "web-build-assets"}
    assert "Retrieve fixed SQLCipher wheel" in str(_steps(job))
    steps = _steps(job)
    assert steps[install[0]]["uses"] == BACKEND_DEPENDENCIES
    declaration = next(step for step in steps if step.get("name") == "Declare fixed SQLCipher wheelhouse")
    assert steps.index(declaration) < install[0] and "SQLCIPHER_WHEELHOUSE=" in declaration["run"]

    removed = deepcopy(workflow)
    _jobs(removed).pop("fixed-sqlcipher-wheel")
    with pytest.raises(AssertionError, match="construct exactly one fixed SQLCipher wheel"):
        removed_job = _jobs(removed).get("fixed-sqlcipher-wheel")
        assert isinstance(removed_job, dict) and len(_fixed_sqlcipher_build_indexes(removed_job)) == 1, "CI must construct exactly one fixed SQLCipher wheel"


def _assert_fixed_sqlcipher_native_cache(workflow: dict[str, Any]) -> None:
    job = _jobs(workflow)["fixed-sqlcipher-wheel"]
    steps = _steps(job)
    build = steps[_fixed_sqlcipher_build_indexes(job)[0]]
    prepare = next(step for step in steps if step.get("id") == "native-cache")
    cache = next(step for step in steps if step.get("id") == "vcpkg-cache")
    assert "if" not in job and build.get("if") == "steps.wheel-verified.outputs.reused != 'true'", "every run must build a fresh wheel unless independently verified"
    assert steps.index(prepare) < steps.index(cache) < steps.index(build)
    action, _, revision = cache["uses"].partition("@")
    assert action == "actions/cache/restore" and len(revision) == 40
    assert all(character in "0123456789abcdef" for character in revision)
    cache_inputs = cache["with"]
    assert "restore-keys" not in cache_inputs, "native cache must use exact inputs"
    expected_path = r"${{ runner.temp }}\ofca-vcpkg-cache"
    assert cache_inputs["path"] == expected_path, "cache only native dependency archives"
    assert build.get("env", {}).get("VCPKG_BINARY_SOURCES") == (
        f"clear;files,{expected_path},readwrite"
    ), "vcpkg must use only the dedicated cached directory"
    for scope in (workflow, job):
        assert "VCPKG_BINARY_SOURCES" not in scope.get("env", {}), "scope the cache to the wheel build"
    for required in (
        "${{ runner.os }}",
        "${{ runner.arch }}",
        "${{ steps.native-cache.outputs.image-version }}",
    ):
        assert required in cache_inputs["key"], f"cache key must include {required}"
    hashed_inputs = cache_inputs["key"].partition("hashFiles(")[2].partition(")")[0]
    for required in (
        "'packaging/sqlcipher/fixed-runtime-sources.json'",
        "'packaging/sqlcipher/build-fixed-wheel.py'",
        "'packaging/sqlcipher/build-fixed-wheel.ps1'",
    ):
        assert required in hashed_inputs, f"cache key must include {required} in hashFiles"


@pytest.mark.parametrize(
    "omitted",
    [
        "${{ runner.os }}",
        "${{ runner.arch }}",
        "${{ steps.native-cache.outputs.image-version }}",
        "'packaging/sqlcipher/fixed-runtime-sources.json'",
        "'packaging/sqlcipher/build-fixed-wheel.py'",
        "'packaging/sqlcipher/build-fixed-wheel.ps1'",
    ],
)
def test_native_dependency_cache_invalidates_all_build_inputs(omitted: str) -> None:
    workflow = _workflow_document()
    _assert_fixed_sqlcipher_native_cache(workflow)
    changed = deepcopy(workflow)
    cache = next(
        step for step in _steps(_jobs(changed)["fixed-sqlcipher-wheel"])
        if step.get("id") == "vcpkg-cache"
    )
    cache["with"]["key"] = cache["with"]["key"].replace(omitted, "", 1)
    with pytest.raises(AssertionError, match="cache key must include"):
        _assert_fixed_sqlcipher_native_cache(changed)


@pytest.mark.parametrize("mutation", ["skip-wheel", "different-path", "fallback-source", "restore-prefix"])
def test_native_dependency_cache_cannot_replace_or_redirect_the_wheel_build(mutation: str) -> None:
    workflow = _workflow_document()
    _assert_fixed_sqlcipher_native_cache(workflow)
    changed = deepcopy(workflow)
    job = _jobs(changed)["fixed-sqlcipher-wheel"]
    steps = _steps(job)
    build = steps[_fixed_sqlcipher_build_indexes(job)[0]]
    cache = next(step for step in steps if step.get("id") == "vcpkg-cache")
    if mutation == "skip-wheel":
        build["if"] = "steps.vcpkg-cache.outputs.cache-hit != 'true'"
        expected = "every run must build a fresh wheel"
    elif mutation == "different-path":
        cache["with"]["path"] = r"${{ runner.temp }}\ofca-fixed-sqlcipher-wheelhouse"
        expected = "cache only native dependency archives"
    elif mutation == "fallback-source":
        build["env"]["VCPKG_BINARY_SOURCES"] = build["env"]["VCPKG_BINARY_SOURCES"].removeprefix("clear;")
        expected = "vcpkg must use only the dedicated cached directory"
    else:
        cache["with"]["restore-keys"] = "ofca-vcpkg-v1-"
        expected = "native cache must use exact inputs"
    with pytest.raises(AssertionError, match=expected):
        _assert_fixed_sqlcipher_native_cache(changed)


def _tier_b_steps(workflow: dict[str, Any]) -> list[tuple[str, int, dict[str, Any]]]:
    return [
        (job_name, index, step)
        for job_name, job in _jobs(workflow).items()
        for index, step in enumerate(_steps(job))
        if isinstance(step.get("run"), str)
        and any(target in step["run"] for target in TIER_B_TARGETS.values())
    ]


def _assert_windows_tier_b_qualification(workflow: dict[str, Any]) -> None:
    windows_job = "windows-qualification"
    job = _jobs(workflow)[windows_job]
    steps = _steps(job)
    install = _backend_dependency_install_indexes(job)
    runtime_indexes = [
        index
        for index, step in enumerate(steps)
        if "tools/qualify_sqlcipher_runtime.py" in str(step.get("run", ""))
    ]
    assert len(runtime_indexes) == 1, "Windows CI must dynamically qualify SQLCipher"
    assert install[0] < runtime_indexes[0], "qualify SQLCipher after installing its fixed wheel"
    evidence = [
        step
        for step in steps
        if step.get("name") == "Retain Windows persistence evidence"
    ]
    assert len(evidence) == 1, "Windows CI must retain persistence runner evidence"
    evidence_with = evidence[0].get("with", {})
    assert evidence_with.get("name") == "windows-persistence-evidence-${{ env.PRODUCT_SHA }}"
    assert evidence_with.get("if-no-files-found") == "error"
    evidence_paths = str(evidence_with.get("path", ""))
    assert "fixed-sqlcipher-runtime-evidence.json" in evidence_paths
    assert "windows-persistence-ci-source.json" in evidence_paths
    for profile in ("general", "deletion", "smoke"):
        assert f"tier-b-{profile}-junit.xml" in evidence_paths
    found = _tier_b_steps(workflow)
    assert len(found) == 3, f"expected three explicit Brain Tier B steps, found {found}"
    for profile, target in TIER_B_TARGETS.items():
        matches = [item for item in found if target in item[2]["run"]]
        assert len(matches) == 1, f"{target} must run exactly once"
        job_name, index, step = matches[0]
        assert job_name == windows_job and _runs_on_windows(job)
        assert step.get("env", {}).get("HYPOTHESIS_PROFILE") == profile
        assert "--override-ini=addopts=" in step["run"]
        assert "--junitxml" in step["run"]
        assert runtime_indexes[0] < index, "Tier B must run after SQLCipher qualification"


def test_windows_ci_qualifies_the_fixed_runtime_and_every_tier_b_profile() -> None:
    """Removing a persistent profile or its native-runtime probe turns CI red."""

    workflow = _workflow_document()
    _assert_windows_tier_b_qualification(workflow)

    broken = deepcopy(workflow)
    job_name, index, _ = _tier_b_steps(broken)[1]
    del _jobs(broken)[job_name]["steps"][index]
    with pytest.raises(AssertionError, match="three explicit Brain Tier B steps"):
        _assert_windows_tier_b_qualification(broken)


def test_windows_hang_diagnostics_preserve_bounded_job_limits_and_test_execution() -> None:
    jobs = _jobs(_workflow_document())
    expected_limits = {"windows-platform-contract": 60, "analytics-windows-contract": 20,
                       "windows-full-shards": 90, "analytics-scale-qualification": 45, "windows-qualification": 60}
    execution_lanes = set()
    for name, minutes in expected_limits.items():
        job = jobs[name]
        assert job["timeout-minutes"] == minutes
        assert job["env"]["CI_PYTEST_LIVE_PROGRESS"] == "1"
        assert job["env"]["CI_PYTEST_WATCHDOG_SECONDS"] == "600"
        for step in _steps(job):
            environment = step.get("env", {})
            if "CI_TEST_LANE" not in environment:
                continue
            options = shlex.split(environment["PYTEST_ADDOPTS"])
            if "--collect-only" in str(step.get("run", "")):
                assert not any("faulthandler_" in option for option in options)
                continue
            execution_lanes.add(environment["CI_TEST_LANE"])
            assert "faulthandler_timeout=0" in options
            assert not any("faulthandler_exit_on_timeout" in option for option in options)
            assert step.get("continue-on-error", False) is False
        upload = next(step for step in _steps(job) if step.get("name") == "Retain backend timing and selection")
        assert upload["if"] == "always()"
        assert upload["with"]["path"] == "artifacts/ci-tests/"
    assert execution_lanes == {
        "candidate-platform-${{ matrix.shard }}", "windows-production-boot", "windows-persistence-general",
        "windows-persistence-deletion", "windows-persistence-smoke", "candidate-analytics-${{ matrix.shard }}",
        "candidate-full-${{ matrix.shard }}", "analytics-scale-qualification-${{ matrix.shard }}",
        "windows-python313-loop-contract",
    }


def test_windows_platform_groups_are_independent_and_auxiliary_work_runs_once() -> None:
    jobs = _jobs(_workflow_document())
    job = jobs["windows-platform-contract"]
    assert job["name"] == "windows-platform-contract-${{ matrix.shard }}"
    assert job["strategy"] == {"fail-fast": False, "max-parallel": 6, "matrix": {"shard": [1, 2, 3, 4, 5, 6]}}
    assert set(job["needs"]) == {"fixed-sqlcipher-wheel", "web-build-assets"}
    steps = {step["name"]: step for step in _steps(job)}
    primary = steps["Test Windows platform contract"]
    assert primary["run"] == "python tools/test_backend.py --lane windows-full-regression --windows-v9-group platform-${{ matrix.shard }}"
    assert "if" not in primary and not primary.get("continue-on-error")
    assert primary["env"]["CI_TEST_LANE"] == "candidate-platform-${{ matrix.shard }}"
    assert primary["env"]["CI_REPORT_DIR"] == "artifacts/ci-tests/candidate-platform-${{ matrix.shard }}"
    qualifier = jobs["windows-qualification"]
    assert "strategy" not in qualifier and not qualifier.get("continue-on-error")
    auxiliary = {step["name"]: step for step in _steps(qualifier)}
    for name in (
        "Collect independent legacy Windows selection", "Validate exhaustive Windows shard inventory",
        "Test Windows production boot", "Test Windows persistent SQLCipher general profile",
        "Test Windows persistent SQLCipher deletion profile", "Test Windows persistent SQLCipher smoke profile",
        "Setup CPython 3.13 for socket-loop contracts", "Install isolated socket-loop test dependencies",
        "Test CPython 3.13 socket-loop contracts",
    ):
        assert name not in steps
        assert "if" not in auxiliary[name] and not auxiliary[name].get("continue-on-error")
        assert sum(step.get("name") == name for j in jobs.values() for step in _steps(j)) == 1
    artifact = steps["Retain backend timing and selection"]
    assert artifact["with"]["name"] == "ci-tests-candidate-platform-${{ matrix.shard }}-${{ env.PRODUCT_SHA }}-${{ github.run_id }}-${{ github.run_attempt }}"
    assert artifact["if"] == "always()"


def _assert_windows_pr_cutover(workflow: dict[str, Any]) -> None:
    assert workflow["env"]["CI_POLICY_VERSION"] == "sharded-v11-pr-cutover"
    triggers = workflow["on"]
    assert set(triggers) == {"push", "pull_request", "workflow_dispatch"}, "Product CI must not schedule duplicate exhaustive runs"
    assert triggers["push"] == {"branches": ["main"]}
    assert triggers["pull_request"] == {"branches": ["main"], "types": ["opened", "synchronize", "reopened"]}
    dispatch = triggers["workflow_dispatch"]
    assert set(dispatch) == {"inputs"}
    assert set(dispatch["inputs"]) == {"browser_qualification", "browser_serial_control", "force_sqlcipher_cold"}
    for declaration in dispatch["inputs"].values():
        assert declaration["type"] == "boolean" and declaration["default"] is False
        assert declaration.get("required", False) is False
    jobs = _jobs(workflow)
    assert jobs["windows-full-shards"]["if"] == "${{ always() && !cancelled() && (github.event_name == 'push' || github.event_name == 'workflow_dispatch') && needs.fixed-sqlcipher-wheel.result == 'success' }}", "exhaustive Windows must run on main and manual only"
    for name in ("windows-platform-contract", "analytics-windows-contract", "browser-reporting-safety", "browser-e2e-execution"):
        if name in {"windows-platform-contract", "analytics-windows-contract"}:
            assert jobs[name]["if"] == "${{ always() && !cancelled() && (true) && needs.fixed-sqlcipher-wheel.result == 'success' }}"
        else:
            assert "if" not in jobs[name], "focused Windows and browser acceptance must remain mandatory on PRs"
        assert jobs[name].get("continue-on-error", False) is False
    browser = jobs["windows-browser-e2e"]
    assert browser["if"] == "${{ always() }}", "browser aggregate must evaluate every producer result"
    assert set(browser["needs"]) == {"browser-reporting-safety", "browser-e2e-execution", "browser-e2e-serial-control"}
    assert browser.get("continue-on-error", False) is False
    aggregate = jobs["windows-full-regression"]
    assert aggregate["if"] == "${{ always() }}", "stable Windows aggregate must always report"
    assert aggregate["needs"] == "windows-full-shards"
    assert _steps(aggregate)[0]["run"] == (
        'case "$GITHUB_EVENT_NAME" in\n'
        "  pull_request) test '${{ needs.windows-full-shards.result }}' = 'skipped' ;;\n"
        "  push|workflow_dispatch) test '${{ needs.windows-full-shards.result }}' = 'success' ;;\n"
        '  *) echo "Unsupported Product CI event"; exit 1 ;;\n'
        "esac\n"
    ), "stable aggregate must reject unexpected skips and unsupported events"
    assert jobs["required-ci-gate"]["if"] == "${{ always() }}"
    assert {"windows-full-shards", "windows-full-regression", "windows-platform-contract", "analytics-windows-contract",
            "windows-browser-e2e"} <= set(jobs["required-ci-gate"]["needs"])
    for alias in ("build-and-test", "windows-tests"):
        assert jobs[alias]["if"] == "${{ always() }}"
        assert jobs[alias]["needs"] == "required-ci-gate"
        assert _steps(jobs[alias])[0]["run"] == "test '${{ needs.required-ci-gate.result }}' = 'success'"


def test_windows_pr_cutover_preserves_blocking_checks_and_main_execution() -> None:
    _assert_windows_pr_cutover(_workflow_document())


@pytest.mark.parametrize("fault", ["matrix-if", "focused-if", "aggregate-if", "aggregate-success", "nightly", "alias",
                                   "browser-aggregate-if", "browser-execution-if", "extra-input", "missing-input", "input-type", "input-default"])
def test_windows_pr_cutover_falsifiers_refuse_lost_coverage_or_hidden_failures(fault: str) -> None:
    workflow = deepcopy(_workflow_document())
    jobs = _jobs(workflow)
    if fault == "matrix-if":
        jobs["windows-full-shards"]["if"] = "${{ github.event_name != 'pull_request' }}"
    elif fault == "focused-if":
        jobs["analytics-windows-contract"]["if"] = "false"
    elif fault == "aggregate-if":
        jobs["windows-full-regression"]["if"] = "${{ success() }}"
    elif fault == "aggregate-success":
        _steps(jobs["windows-full-regression"])[0]["run"] = "true"
    elif fault == "nightly":
        workflow["on"]["schedule"] = [{"cron": "17 3 * * *"}]
    elif fault == "browser-aggregate-if":
        jobs["windows-browser-e2e"]["if"] = "${{ success() }}"
    elif fault == "browser-execution-if":
        jobs["browser-e2e-execution"]["if"] = "false"
    elif fault == "extra-input":
        workflow["on"]["workflow_dispatch"]["inputs"]["unreviewed"] = {"type": "boolean", "default": False}
    elif fault == "missing-input":
        del workflow["on"]["workflow_dispatch"]["inputs"]["browser_qualification"]
    elif fault == "input-type":
        workflow["on"]["workflow_dispatch"]["inputs"]["browser_serial_control"]["type"] = "string"
    elif fault == "input-default":
        workflow["on"]["workflow_dispatch"]["inputs"]["browser_serial_control"]["default"] = True
    else:
        _steps(jobs["windows-tests"])[0]["run"] = "true"
    with pytest.raises(AssertionError):
        _assert_windows_pr_cutover(workflow)


def test_partial_persistence_evidence_retains_available_profiles_and_source_receipt() -> None:
    steps = _steps(_jobs(_workflow_document())["windows-qualification"])
    copy = next(step for step in steps if step.get("name") == "Preserve persistence evidence filenames")
    assert copy["if"] == "always()"
    command = copy["run"]
    assert 'foreach ($profile in @("general", "deletion", "smoke"))' in command
    assert command.index("Test-Path -LiteralPath $source -PathType Leaf") < command.index("Copy-Item")
    assert 'tier-b-$profile-junit.xml' in command
    assert "Write-Warning" in command
    receipt = next(step for step in steps if step.get("name") == "Record Windows persistence CI source")
    assert receipt["if"] == "always()"
    upload = next(step for step in steps if step.get("name") == "Retain Windows persistence evidence")
    assert upload["if"] == "always()"
    assert upload["with"]["if-no-files-found"] == "error"


def test_the_frontend_is_built_before_the_backend_tests_run() -> None:
    """Moving pytest ahead of the frontend build turns the named check red.

    app/api/endpoints/frontend.py resolves app/static/dist at module import
    time, and that directory is a frontend build output rather than a
    tracked file. On a fresh checkout it does not exist until the frontend
    is built, so importing app.main - and therefore collecting the backend
    test suite - fails without this ordering.
    """

    workflow = _workflow_document()
    _assert_the_frontend_is_built_before_the_backend_tests_run(workflow)

    reordered = deepcopy(workflow)
    job_name = _jobs_testing_backend(reordered)[0]
    steps = _jobs(reordered)[job_name]["steps"]
    test_index = _backend_suite_indexes(_jobs(reordered)[job_name])[0]
    steps.insert(0, steps.pop(test_index))
    with pytest.raises(
        AssertionError, match="must build the frontend before pytest runs"
    ):
        _assert_the_frontend_is_built_before_the_backend_tests_run(reordered)


def test_every_pytest_job_builds_the_frontend_not_just_the_intersection() -> None:
    """A pytest job that never builds the frontend at all turns the check red.

    An intersection-based check (jobs that both build the frontend AND run
    pytest) cannot see this defect: a job that runs pytest without ever
    building the frontend is simply absent from that intersection, so the
    check would pass while the job fails on a fresh checkout. The check must
    instead require the ordering from every job that runs pytest.
    """

    workflow = _workflow_document()
    pytest_jobs = _jobs_testing_backend(workflow)
    assert len(pytest_jobs) > 1, "need at least two pytest jobs to isolate one"

    stripped = deepcopy(workflow)
    job_name = _assert_a_windows_runner_executes_the_backend_tests(stripped)
    job = _jobs(stripped)[job_name]
    build_indexes = set(_run_step_indexes(job, FRONTEND_BUILD_COMMAND))
    assert build_indexes, f"job `{job_name}` is expected to build the frontend"
    job["steps"] = [
        step for index, step in enumerate(job["steps"]) if index not in build_indexes
    ]

    with pytest.raises(AssertionError, match="never builds the frontend"):
        _assert_the_frontend_is_built_before_the_backend_tests_run(stripped)


def _marker_expression(command: str) -> str | None:
    """The ``-m`` value of a pytest command, ignoring the interpreter's own."""

    tokens = shlex.split(command)[3:]
    for index, token in enumerate(tokens):
        if token == "-m" and index + 1 < len(tokens):
            return tokens[index + 1]
    return None


def _selects_production_boot(expression: str) -> bool:
    return (
        WINDOWS_PRODUCTION_MARKER in expression
        and f"not {WINDOWS_PRODUCTION_MARKER}" not in expression
    )


def test_the_production_boot_tests_are_selected_on_windows() -> None:
    """Production persistence derives its keys from Windows DPAPI.

    These tests are selected positively by a Windows job rather than skipped
    everywhere, so the assertions stay required. A dedicated invocation whose
    marker matches nothing exits 5, which fails the job rather than quietly
    dropping the coverage.
    """

    jobs = _jobs(_workflow_document())
    selecting = sorted(
        name
        for name, job in jobs.items()
        if _runs_on_windows(job)
        and any(
            _selects_production_boot(expression)
            for expression in (
                _marker_expression(step["run"].strip())
                for step in _steps(job)
                if isinstance(step.get("run"), str)
            )
            if expression is not None
        )
    )
    assert selecting, (
        f"no Windows job selects `{WINDOWS_PRODUCTION_MARKER}`, so the production "
        f"boot tests would stop executing anywhere in CI"
    )


def _windows_only_sources() -> list[str]:
    """Browser-suite sources that refuse to run off Windows, read from source.

    Derived at check time rather than listed here: a literal list would keep
    asserting the suite is Windows-only after the guard was removed from it.
    Both the specs and the helpers they share are scanned, because a spec
    inherits the constraint from any helper it calls.
    """

    directory = ROOT / BROWSER_SUITE_DIRECTORY
    return sorted(
        f"{path.parent.name}/{path.name}"
        for pattern in ("tests/*.mjs", "lib/*.mjs")
        for path in directory.glob(pattern)
        if WINDOWS_ONLY_SPEC_GUARD in path.read_text(encoding="utf-8")
    )


def _runs_the_browser_suite(step: dict[str, Any]) -> bool:
    command = step.get("run")
    if not isinstance(command, str):
        return False
    directory = str(step.get("working-directory", "")).replace("\\", "/").strip("/")
    if directory != BROWSER_SUITE_DIRECTORY:
        return False
    return any(invocation in command for invocation in BROWSER_SUITE_INVOCATIONS)


def _jobs_running_the_browser_suite(workflow: dict[str, Any]) -> list[str]:
    return sorted(
        name
        for name, job in _jobs(workflow).items()
        if any(_runs_the_browser_suite(step) for step in _steps(job))
    )


def _assert_the_browser_suite_runs_on_windows(workflow: dict[str, Any]) -> None:
    names = _jobs_running_the_browser_suite(workflow)
    assert names, (
        f"no ci.yml job runs the `{BROWSER_SUITE_DIRECTORY}` suite, so the "
        f"browser acceptance specs would stop executing in CI"
    )
    for name in names:
        assert _runs_on_windows(_jobs(workflow)[name]), (
            f"job `{name}` runs the `{BROWSER_SUITE_DIRECTORY}` suite on a "
            f"non-Windows runner, where {_windows_only_sources()} throw"
        )


def test_the_browser_suite_runs_where_its_windows_only_specs_can_execute() -> None:
    """Retargeting the browser job at ubuntu-latest turns the named check red.

    A spec that refuses to run off Windows fails the job rather than skipping,
    so routing the suite to a Linux runner is a defect the workflow cannot
    express as a passing run.
    """

    workflow = _workflow_document()
    assert _windows_only_sources(), (
        "no Playwright spec carries the Windows-only guard, so this check "
        "could only ever return one answer"
    )
    _assert_the_browser_suite_runs_on_windows(workflow)

    retargeted = deepcopy(workflow)
    job_name = _jobs_running_the_browser_suite(retargeted)[0]
    _jobs(retargeted)[job_name]["runs-on"] = "ubuntu-latest"
    with pytest.raises(AssertionError, match="on a non-Windows runner"):
        _assert_the_browser_suite_runs_on_windows(retargeted)


def test_dropping_the_browser_suite_from_ci_turns_the_check_red() -> None:
    """Deleting the job must fail rather than pass vacuously.

    The Windows-runner assertion iterates the jobs that run the suite, so with
    no such job it holds trivially. This is the check that notices.
    """

    workflow = _workflow_document()
    stripped = deepcopy(workflow)
    for name in _jobs_running_the_browser_suite(stripped):
        del _jobs(stripped)[name]
    with pytest.raises(AssertionError, match="no ci.yml job runs the"):
        _assert_the_browser_suite_runs_on_windows(stripped)


def test_non_windows_jobs_deselect_the_production_boot_tests() -> None:
    """A job that collects the whole suite off Windows must exclude them.

    Without the exclusion the suite fails on the unsupported platform, which
    is the failure this reconciliation removes.
    """

    jobs = _jobs(_workflow_document())
    for name, job in jobs.items():
        if _runs_on_windows(job):
            continue
        for index in _backend_suite_indexes(job):
            command = _steps(job)[index]["run"].strip()
            if "tools/test_backend.py" in command:
                assert "--lane backend-fast" in command or "--lane analytics-integration" in command
                continue
            expression = _marker_expression(command)
            assert expression is not None and (
                f"not {WINDOWS_PRODUCTION_MARKER}" in expression
            ), (
                f"job `{name}` runs the backend suite on a non-Windows runner "
                f"without deselecting `{WINDOWS_PRODUCTION_MARKER}`"
            )


def _profile_steps(workflow):
    from tools.ci_backend_profiles import invocations

    for job, spec in _jobs(workflow).items():
        for index, step in enumerate(_steps(spec)):
            if step.get("run") != PROFILE_COMMAND:
                yield job, index, step
                continue
            assert job == "backend-fast" and not step.get("if") and not step.get("continue-on-error")
            for _, _, command, environment in invocations(Path("artifacts/ci-tests"), Path("tmp")):
                yield job, index, {"run": " ".join(command[1:]),
                                   "env": {"HYPOTHESIS_PROFILE": environment.get("HYPOTHESIS_PROFILE")}}


def _tier_a_steps(workflow: dict[str, Any]) -> list[tuple[str, int, dict[str, Any]]]:
    return [
        (job_name, index, step)
        for job_name, index, step in _profile_steps(workflow)
        if isinstance(step.get("run"), str)
        and any(target in step["run"] for target in TIER_A_TARGETS.values())
    ]


def _assert_tier_a_profiles_are_required_once(workflow: dict[str, Any]) -> None:
    found = _tier_a_steps(workflow)
    assert len(found) == 2, f"expected two explicit Brain Tier A steps, found {found}"
    for profile, target in TIER_A_TARGETS.items():
        matches = [item for item in found if target in item[2]["run"]]
        assert len(matches) == 1, f"{target} must run exactly once"
        job_name, index, step = matches[0]
        job = _jobs(workflow)[job_name]
        assert not _runs_on_windows(job), "high-volume Tier A belongs in the required Linux lane"
        assert step.get("env", {}).get("HYPOTHESIS_PROFILE") == profile
        assert "--override-ini=addopts=" in step["run"]
        installs = _backend_dependency_install_indexes(job)
        assert installs and installs[0] < index, "Tier A must run after backend dependencies install"


def test_brain_tier_a_profiles_run_once_in_the_required_linux_job() -> None:
    workflow = _workflow_document()
    _assert_tier_a_profiles_are_required_once(workflow)

    missing = deepcopy(workflow)
    job_name, index, _ = _tier_a_steps(missing)[0]
    del _jobs(missing)[job_name]["steps"][index]
    with pytest.raises(AssertionError, match="two explicit Brain Tier A steps"):
        _assert_tier_a_profiles_are_required_once(missing)


def _assert_analytics_determinism_profile(workflow: dict[str, Any]) -> None:
    matches = [
        (job_name, step)
        for job_name, _, step in _profile_steps(workflow)
        if isinstance(step.get("run"), str) and ANALYTICS_DETERMINISM_TARGET in step["run"]
    ]
    assert len(matches) == 1, "analytics determinism must run in exactly one explicit CI step"
    job_name, step = matches[0]
    assert not _runs_on_windows(_jobs(workflow)[job_name])
    assert step.get("env", {}).get("HYPOTHESIS_PROFILE") == ANALYTICS_DETERMINISM_PROFILE
    assert "--override-ini=addopts=" in step["run"]


def test_analytics_determinism_profile_runs_once_in_the_required_linux_job() -> None:
    """Analytics determinism is explicit CI evidence, not a default rerun."""

    workflow = _workflow_document()
    _assert_analytics_determinism_profile(workflow)

    missing = deepcopy(workflow)
    job_name, index, _ = next(item for item in _profile_steps(missing)
                              if ANALYTICS_DETERMINISM_TARGET in item[2].get("run", ""))
    del _jobs(missing)[job_name]["steps"][index]
    with pytest.raises(AssertionError, match="analytics determinism must run"):
        _assert_analytics_determinism_profile(missing)


def test_agent_tier_a_profiles_run_once_and_default_backend_excludes_them() -> None:
    workflow = _workflow_document()
    for profile, target in AGENT_TIER_A_TARGETS.items():
        (job, _, step), = [item for item in _profile_steps(workflow) if target in item[2].get("run", "")]
        assert job == "backend-fast" and step["env"]["HYPOTHESIS_PROFILE"] == profile
    assert f"not {STATEFUL_AGENT_TIER_A_MARKER}" in PYTEST_INI.read_text(encoding="utf-8")
    for job in _jobs(workflow).values():
        for index in _backend_suite_indexes(job):
            expression = _marker_expression(_steps(job)[index]["run"].strip())
            if expression is not None and not _selects_production_boot(expression):
                assert f"not {STATEFUL_AGENT_TIER_A_MARKER}" in expression


def _analytics_convergence_steps(workflow: dict[str, Any]) -> list[tuple[str, int, dict[str, Any]]]:
    return [
        (job_name, index, step)
        for job_name, index, step in _profile_steps(workflow)
        if isinstance(step.get("run"), str)
        and any(target in step["run"] for target in ANALYTICS_CONVERGENCE_TARGETS.values())
    ]


def _assert_analytics_convergence_profiles_are_required_once(workflow: dict[str, Any]) -> None:
    matches = _analytics_convergence_steps(workflow)
    assert len(matches) == 2, "analytics convergence must run two explicit CI profiles"
    for profile, target in ANALYTICS_CONVERGENCE_TARGETS.items():
        selected = [item for item in matches if target in item[2]["run"]]
        assert len(selected) == 1, f"{target} must run exactly once"
        job_name, _, step = selected[0]
        assert not _runs_on_windows(_jobs(workflow)[job_name])
        assert step.get("env", {}).get("HYPOTHESIS_PROFILE") == profile
        assert "--override-ini=addopts=" in step["run"]


def test_analytics_convergence_and_deletion_profiles_run_once_in_linux_ci() -> None:
    """The two expensive profiles need explicit execution, not default collection."""

    workflow = _workflow_document()
    _assert_analytics_convergence_profiles_are_required_once(workflow)

    missing = deepcopy(workflow)
    job_name, index, _ = _analytics_convergence_steps(missing)[0]
    del _jobs(missing)[job_name]["steps"][index]
    with pytest.raises(AssertionError, match="analytics convergence must run two explicit"):
        _assert_analytics_convergence_profiles_are_required_once(missing)


def _assert_analytics_convergence_falsifiers_required_once(workflow: dict[str, Any]) -> None:
    """Require one Linux invocation of both marker-excluded falsifiers."""

    matches = [
        (job_name, step)
        for job_name, _, step in _profile_steps(workflow)
        if isinstance(step.get("run"), str)
        and ANALYTICS_CONVERGENCE_FALSIFIER_TARGETS[0] in step["run"]
    ]
    assert len(matches) == 1, "analytics oracle falsifiers must run exactly once"
    job_name, step = matches[0]
    assert not _runs_on_windows(_jobs(workflow)[job_name])
    assert all(target in step["run"] for target in ANALYTICS_CONVERGENCE_FALSIFIER_TARGETS)


def test_analytics_convergence_permanent_falsifiers_run_once_in_linux_ci() -> None:
    """The ordinary suite excludes these expensive negative controls."""

    workflow = _workflow_document()
    _assert_analytics_convergence_falsifiers_required_once(workflow)

    missing = deepcopy(workflow)
    job_name, index, _ = next(item for item in _profile_steps(missing)
                              if ANALYTICS_CONVERGENCE_FALSIFIER_TARGETS[0] in item[2].get("run", ""))
    del _jobs(missing)[job_name]["steps"][index]
    with pytest.raises(AssertionError, match="analytics oracle falsifiers"):
        _assert_analytics_convergence_falsifiers_required_once(missing)


def test_ordinary_backend_suites_exclude_explicit_tier_a_tests() -> None:
    assert f"not {STATEFUL_TIER_A_MARKER}" in PYTEST_INI.read_text(encoding="utf-8")
    for job_name, job in _jobs(_workflow_document()).items():
        for index in _backend_suite_indexes(job):
            expression = _marker_expression(_steps(job)[index]["run"].strip())
            if expression is not None and not _selects_production_boot(expression):
                assert f"not {STATEFUL_TIER_A_MARKER}" in expression, (
                    f"job `{job_name}` ordinary backend suite reruns Tier A"
                )


def test_tier_b_is_explicit_windows_qualification_not_an_ordinary_suite() -> None:
    workflow = _workflow_document()
    serialized = WORKFLOW.read_text(encoding="utf-8")
    for profile, target in TIER_B_TARGETS.items():
        assert profile in serialized and target in serialized
    assert f"not {STATEFUL_TIER_B_MARKER}" in PYTEST_INI.read_text(encoding="utf-8")
    for job in _jobs(workflow).values():
        for index in _backend_suite_indexes(job):
            expression = _marker_expression(_steps(job)[index]["run"].strip())
            if expression is not None and not _selects_production_boot(expression):
                assert f"not {STATEFUL_TIER_B_MARKER}" in expression


def _assert_web_feedback_keeps_its_checks(workflow: dict[str, Any]) -> None:
    jobs = _jobs(workflow)
    web = jobs["web-build-and-test"]
    assert not web.get("needs"), "web feedback must not wait for backend execution"
    assert "if" not in web and not web.get("continue-on-error")
    runs = [step for step in _steps(web) if isinstance(step.get("run"), str)]
    expected = {
        ("", "npm ci --no-audit --no-fund --prefix frontend"),
        ("frontend", "npm run check:architecture"),
        ("", "npm run typecheck:design-sync --prefix frontend"),
        ("frontend", "npm run check:unused"),
        ("", "npm ci --no-audit --no-fund --prefix extension"),
        ("extension", "npm run check:architecture"),
        ("", "npm run build --prefix frontend"),
        ("", "git diff --exit-code -- frontend/src/theme/generated"),
        ("", "npm test --prefix frontend"),
        ("", "npm test --prefix extension"),
        ("", "npm ci --ignore-scripts --no-audit --no-fund --prefix tools/desktop-delivery"),
        ("", "npm test --prefix tools/desktop-delivery"),
        ("", "node --test app/provisioning/*.test.mjs"),
        ("", "npm ci --no-audit --no-fund --prefix tools/analytics_cosmos_node"),
        ("", "npm test --prefix tools/analytics_cosmos_node"),
        ("", "node --test shared/onboarding/*.test.mjs"),
        ("", "node --test tools/e2e-capture/lib/catchup-diagnostics.test.mjs"),
        ("", "node --test tools/legal-release-bindings/verify.test.mjs"),
        ("", "node --test tools/packaged-signing-rule/verify.test.mjs"),
        ("", "npm run build --prefix extension\nnpm run audit --prefix extension"),
        ("", "{\n"
             "  echo '### Extension package: this change'\n"
             "  npm run --silent compare:package --prefix extension -- --from=\"$(git merge-base origin/main $(git rev-parse HEAD^@))\" || true\n"
             "  echo '### Extension package: since the released version'\n"
             "  npm run --silent compare:package --prefix extension || true\n"
             "} 2>&1 | tee -a \"$GITHUB_STEP_SUMMARY\""),
        ("", "npm run qualify:snapshot:ci --prefix extension"),
    }
    assert {(step.get("working-directory", ""), step["run"].strip()) for step in runs} == expected, (
        "web checks must retain their complete JavaScript coverage without Python bootstrap or duplicate lint/typecheck"
    )
    assert len(runs) == len(expected), "web checks must run once"
    assert all("if" not in step and not step.get("continue-on-error") for step in runs)
    assert not any("setup-python@" in str(step.get("uses", "")) for step in _steps(web))
    # The frontend build already performs these checks; a second step adds latency.
    build = json.loads((ROOT / "frontend/package.json").read_text())["scripts"]["build"]
    assert "npm run typecheck" in build and "npm run lint" in build
    assert "web-build-and-test" in jobs["required-ci-gate"]["needs"]


def test_frontend_consumers_compile_the_same_assets_without_repeating_validation() -> None:
    scripts = json.loads((ROOT / "frontend/package.json").read_text())["scripts"]
    full = scripts["build"].split(" && ")
    assert scripts["build:assets"].split(" && ") == [
        command for command in full if command not in {"npm run lint", "npm run typecheck"}
    ]
    jobs = _jobs(_workflow_document())
    for name in (
        "backend-fast", "analytics-integration", "windows-platform-contract", "analytics-windows-contract",
        "windows-full-shards", "analytics-scale-qualification", "browser-e2e-execution", "browser-e2e-serial-control",
    ):
        commands = [step.get("run", "") for step in _steps(jobs[name])]
        assert commands.count("npm run build:assets --prefix frontend") == 1
        assert "npm run build --prefix frontend" not in commands
        assert "npm run lint --prefix frontend" not in commands
        assert "npm run typecheck --prefix frontend" not in commands


@pytest.mark.parametrize("mutation", ["drop", "skip", "ignore", "wait", "duplicate", "bootstrap"])
def test_web_feedback_stays_independent_and_keeps_every_js_check(mutation: str) -> None:
    workflow = _workflow_document()
    _assert_web_feedback_keeps_its_checks(workflow)
    broken = deepcopy(workflow)
    web = _jobs(broken)["web-build-and-test"]
    check = next(step for step in _steps(web) if step.get("name") == "Test frontend")
    if mutation == "drop":
        web["steps"].remove(check)
    elif mutation == "skip":
        check["if"] = "false"
    elif mutation == "ignore":
        check["continue-on-error"] = True
    elif mutation == "wait":
        web["needs"] = "backend-fast"
    elif mutation == "duplicate":
        web["steps"].append({"run": "npm run lint --prefix frontend"})
    else:
        web["steps"].insert(1, {"run": "python -m pip install -r requirements-dev.txt"})
    with pytest.raises(AssertionError):
        _assert_web_feedback_keeps_its_checks(broken)


def _assert_python_guards_have_one_required_owner(workflow: dict[str, Any]) -> None:
    jobs = _jobs(workflow)
    backend = jobs["backend-fast"]
    assert "backend-fast" in jobs["required-ci-gate"]["needs"]
    assert "if" not in backend and not backend.get("continue-on-error")
    commands = (
        "python tools/check_docs.py",
        "python tools/validate_architecture_boundaries.py",
        "python tools/check_boundary_declaration.py",
        "lint-imports",
    )
    for command in commands:
        owners = [(name, step) for name, job in jobs.items() for step in _steps(job)
                  if str(step.get("run", "")).strip().startswith(command)]
        expected_owner = "backend-fast" if command == "lint-imports" else "candidate-preflight"
        assert len(owners) == 1 and owners[0][0] == expected_owner, "Python guard must have one mandatory owner"
        assert expected_owner in jobs["required-ci-gate"]["needs"]
        owner = jobs[expected_owner]
        assert "if" not in owner and not owner.get("continue-on-error")
        step = owners[0][1]
        assert not step.get("continue-on-error"), "Python guard failures must block"
        if "check_boundary_declaration" in command:
            assert step.get("if") == "github.event_name == 'pull_request'"
        else:
            assert "if" not in step, "Python guard cannot be skipped"
        if expected_owner == "backend-fast":
            assert _backend_dependency_install_indexes(backend)[0] < _steps(backend).index(step)
        else:
            setup = next(s for s in _steps(owner) if s.get("name") == "Setup Python")
            assert _steps(owner).index(setup) < _steps(owner).index(step)


@pytest.mark.parametrize("mutation", ["drop", "skip", "ignore", "optional-owner"])
def test_moved_python_guards_remain_mandatory_once(mutation: str) -> None:
    workflow = _workflow_document()
    _assert_python_guards_have_one_required_owner(workflow)
    broken = deepcopy(workflow)
    jobs = _jobs(broken)
    step = next(step for step in _steps(jobs["backend-fast"]) if step.get("run") == "lint-imports")
    if mutation == "drop":
        jobs["backend-fast"]["steps"].remove(step)
    elif mutation == "skip":
        step["if"] = "false"
    elif mutation == "ignore":
        step["continue-on-error"] = True
    else:
        jobs["required-ci-gate"]["needs"].remove("backend-fast")
    with pytest.raises(AssertionError):
        _assert_python_guards_have_one_required_owner(broken)


def _assert_browser_execution_is_isolated_and_gated(workflow: dict[str, Any]) -> None:
    jobs = _jobs(workflow)
    execution = jobs["browser-e2e-execution"]
    assert execution["name"] == "browser-e2e-${{ matrix.lane }}"
    assert execution["runs-on"] == "windows-latest"
    assert execution["strategy"] == {"fail-fast": False, "max-parallel": 2, "matrix": {"lane": ["core", "catchup"]}}
    assert execution["timeout-minutes"] == 45
    assert set(execution["needs"]) == {"fixed-sqlcipher-wheel", "browser-reporting-safety"}
    assert "if" not in execution and not execution.get("continue-on-error")
    safety = jobs["browser-reporting-safety"]
    assert "if" not in safety and not safety.get("continue-on-error")
    steps = _steps(safety)
    for command in (
        "npm run test:ci-tools --prefix tools/e2e-capture",
        "npm run test:ci-sentinels --prefix tools/e2e-capture",
        "node --test extension/tests/stable-connection-diagnostic.test.mjs extension/tests/worker-recovery-diagnostic.test.mjs",
        "python -m pytest --override-ini=addopts= tools/e2e-capture/tests/test_session_diagnostics.py",
    ):
        found = [step for step in steps if step.get("run") == command]
        assert len(found) == 1, "reporter and session diagnostic safeguards must execute explicitly"
        assert "if" not in found[0] and not found[0].get("continue-on-error")
    steps = _steps(execution)
    test = next(step for step in steps if step.get("id") == "browser-execution")
    assert "node ci/run.mjs --lane $env:BROWSER_CI_LANE --output-dir $env:BROWSER_CI_REPORT_DIR" in test["run"]
    assert test.get("working-directory") == BROWSER_SUITE_DIRECTORY
    assert "if" not in test and not test.get("continue-on-error")
    assert "if ($exitCode -ne 0) { exit $exitCode }" in test["run"]
    for command in ("npm run build:assets --prefix frontend", "npm run build --prefix extension"):
        assert any(command in str(step.get("run", "")) for step in steps[:steps.index(test)])
    aggregate = jobs["windows-browser-e2e"]
    assert aggregate.get("if") == "${{ always() }}"
    assert set(aggregate["needs"]) == {"browser-reporting-safety", "browser-e2e-execution", "browser-e2e-serial-control"}
    assert "windows-browser-e2e" in jobs["required-ci-gate"]["needs"]


@pytest.mark.parametrize("mutation", ["omit-lane", "unbounded", "skip-safety", "drop-session", "omit-safety-need", "ignore-test", "skip-aggregate"])
def test_browser_split_cannot_bypass_isolation_or_reporting_safety(mutation: str) -> None:
    workflow = _workflow_document()
    _assert_browser_execution_is_isolated_and_gated(workflow)
    broken = deepcopy(workflow)
    jobs = _jobs(broken)
    execution = jobs["browser-e2e-execution"]
    if mutation == "omit-lane":
        execution["strategy"]["matrix"]["lane"].remove("catchup")
    elif mutation == "unbounded":
        execution["strategy"]["max-parallel"] = 8
    elif mutation == "skip-safety":
        jobs["browser-reporting-safety"]["if"] = "false"
    elif mutation == "drop-session":
        safety = jobs["browser-reporting-safety"]
        safety["steps"] = [step for step in _steps(safety) if "test_session_diagnostics.py" not in str(step.get("run", ""))]
    elif mutation == "omit-safety-need":
        execution["needs"].remove("browser-reporting-safety")
    elif mutation == "ignore-test":
        next(step for step in _steps(execution) if step.get("id") == "browser-execution")["continue-on-error"] = True
    else:
        jobs["windows-browser-e2e"]["if"] = "success()"
    with pytest.raises(AssertionError):
        _assert_browser_execution_is_isolated_and_gated(broken)


def test_reporting_safety_python_pins_match_the_existing_development_requirements() -> None:
    safety = _jobs(_workflow_document())["browser-reporting-safety"]
    install = next(step["run"] for step in _steps(safety) if step.get("name") == "Install pinned reporting dependencies")
    assert "starlette==1.8.0" in install
    requirements = (ROOT / "requirements-dev.txt").read_text().splitlines()
    for name in ("pytest", "pytest-asyncio"):
        pin = next(line for line in requirements if line.startswith(f"{name}=="))
        assert pin in install


def _assert_browser_serial_control_is_explicit_and_equivalent(workflow: dict[str, Any]) -> None:
    jobs = _jobs(workflow)
    expected = json.loads(json.dumps(jobs["browser-e2e-execution"]).replace("${{ matrix.lane }}", "legacy"))
    expected["name"] = "browser-e2e-serial-control"
    expected["if"] = "${{ github.event_name == 'workflow_dispatch' && inputs.browser_serial_control }}"
    del expected["strategy"]
    scenarios = next(step for step in expected["steps"] if step.get("name") == "Run Product #5 evidence scenarios")
    del scenarios["if"]
    assert jobs["browser-e2e-serial-control"] == expected, "control bootstrap and journeys must match the split execution"
    assert "browser-e2e-serial-control" in jobs["windows-browser-e2e"]["needs"]
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    for name in ("browser_qualification", "browser_serial_control"):
        assert inputs[name]["type"] == "boolean" and inputs[name]["default"] is False
    assert workflow["env"]["BROWSER_QUALIFICATION"] == "${{ github.event_name == 'workflow_dispatch' && inputs.browser_qualification }}"
    assert workflow["env"]["BROWSER_SERIAL_CONTROL"] == "${{ github.event_name == 'workflow_dispatch' && inputs.browser_serial_control }}"
    safety = _steps(jobs["browser-reporting-safety"])
    guard = next(step for step in safety if step.get("name") == "Validate browser qualification request")
    assert guard == {
        "name": "Validate browser qualification request",
        "run": "if [[ \"$BROWSER_SERIAL_CONTROL\" == 'true' && \"$BROWSER_QUALIFICATION\" != 'true' ]]; then\n"
               "  echo '::error::browser_serial_control requires browser_qualification'\n"
               "  exit 1\nfi\n",
    }, "a serial request without strict qualification must fail before browser execution"


@pytest.mark.parametrize("mutation", ["drop-condition", "skip-qualification", "ignore-control", "drop-control-need", "cheaper-bootstrap"])
def test_browser_serial_control_is_opt_in_same_run_and_requires_qualification(mutation: str) -> None:
    workflow = _workflow_document()
    _assert_browser_serial_control_is_explicit_and_equivalent(workflow)
    broken = deepcopy(workflow)
    jobs = _jobs(broken)
    control = jobs["browser-e2e-serial-control"]
    if mutation == "drop-condition":
        del control["if"]
    elif mutation == "skip-qualification":
        next(step for step in _steps(jobs["browser-reporting-safety"]) if step.get("name") == "Validate browser qualification request")["run"] = "true"
    elif mutation == "ignore-control":
        control["continue-on-error"] = True
    elif mutation == "drop-control-need":
        jobs["windows-browser-e2e"]["needs"].remove("browser-e2e-serial-control")
    else:
        control["steps"] = [step for step in _steps(control) if step.get("name") != "Build production Bridge"]
    with pytest.raises(AssertionError):
        _assert_browser_serial_control_is_explicit_and_equivalent(broken)


def _assert_browser_assembly_provenance(workflow: dict[str, Any]) -> None:
    steps = _steps(_jobs(workflow)["windows-browser-e2e"])
    validator = next(step for step in steps if "tools/ci_browser_gate.py" in str(step.get("run", "")))
    assert "--verified-output artifacts/browser-evidence/assembly-receipt.json" in validator["run"]
    upload = next(step for step in steps if step.get("name") == "Retain verified browser assembly provenance")
    assert upload["with"]["path"] == "artifacts/browser-evidence/assembly-receipt.json"
    assert upload["with"]["name"] == "browser-e2e-verified-${{ env.PRODUCT_SHA }}-${{ github.run_id }}-${{ github.run_attempt }}"
    assert "if" not in upload and not upload.get("continue-on-error")
    assert steps.index(validator) < steps.index(upload)
    legal = next(step for step in steps if step.get("name") == "Upload Product #5 Legal evidence bundle")
    assert steps.index(upload) < steps.index(legal)


@pytest.mark.parametrize("mutation", ["discard-proof", "raw-output", "unbound-name", "ignore-upload"])
def test_browser_bundle_retains_independent_same_run_assembly_proof(mutation: str) -> None:
    workflow = _workflow_document()
    _assert_browser_assembly_provenance(workflow)
    broken = deepcopy(workflow)
    steps = _steps(_jobs(broken)["windows-browser-e2e"])
    validator = next(step for step in steps if "tools/ci_browser_gate.py" in str(step.get("run", "")))
    upload = next(step for step in steps if step.get("name") == "Retain verified browser assembly provenance")
    if mutation == "discard-proof":
        validator["run"] = validator["run"].split(" --verified-output")[0]
    elif mutation == "raw-output":
        upload["with"]["path"] = "artifacts/browser-evidence/"
    elif mutation == "unbound-name":
        upload["with"]["name"] = "browser-e2e-verified"
    else:
        upload["continue-on-error"] = True
    with pytest.raises(AssertionError):
        _assert_browser_assembly_provenance(broken)


def _assert_python313_loop_counterpart(workflow: dict[str, Any]) -> None:
    from tools.ci_gate import PYTHON313_LOOP_SELECTORS

    job = _jobs(workflow)["windows-qualification"]
    assert job["timeout-minutes"] == 60 and job["if"] == "${{ always() && !cancelled() && (true) && needs.fixed-sqlcipher-wheel.result == 'success' }}"
    steps = _steps(job)
    names = ("Setup CPython 3.13 for socket-loop contracts", "Install isolated socket-loop test dependencies",
             "Test CPython 3.13 socket-loop contracts")
    indexes = []
    for name in names:
        matches = [index for index, step in enumerate(steps) if step.get("name") == name]
        assert len(matches) == 1
        indexes.append(matches[0])
        assert "if" not in steps[matches[0]] and not steps[matches[0]].get("continue-on-error")
    assert indexes == sorted(indexes)
    setup, install, execute = (steps[index] for index in indexes)
    assert setup["with"]["python-version"] == "3.13" and setup["id"] == "loop-python"
    assert setup["uses"] == "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"
    assert "-m venv $root" in install["run"] and "pytest==9.1.1" in install["run"]
    assert "requirements" not in install["run"] and "SQLCIPHER" not in install["run"]
    assert "steps.loop-python.outputs.python-path" in install["run"]
    assert 'Test-Path -LiteralPath $root' in install["run"]
    assert 'ci_tier(name): explicit CI owner' in install["run"]
    assert execute["env"] == {
        "CI_TEST_LANE": "windows-python313-loop-contract",
        "CI_REPORT_DIR": "artifacts/ci-tests/windows-python313-loop-contract",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "-p tools.ci_pytest --durations=50 --durations-min=0.25 "
            "--junitxml=artifacts/ci-tests/windows-python313-loop-contract/junit.xml "
            "-o faulthandler_timeout=0",
    }
    command = execute["run"]
    assert '-m pytest --noconftest --rootdir "$env:GITHUB_WORKSPACE"' in command
    assert '-c (Join-Path $root "pytest.ini") --override-ini=addopts=' in command
    assert command.strip().endswith("exit $LASTEXITCODE")
    selected = [line.strip().removesuffix("`").strip() for line in command.splitlines()
                if line.strip().startswith("tests/")]
    assert selected == list(PYTHON313_LOOP_SELECTORS)
    assert "-k " not in command and " -m '" not in command
    for name in ("Collect independent legacy Windows selection", "Test Windows production boot",
                 "Test Windows persistent SQLCipher general profile", "Test Windows persistent SQLCipher deletion profile",
                 "Test Windows persistent SQLCipher smoke profile"):
        assert next(i for i, step in enumerate(steps) if step.get("name") == name) < indexes[0]
    assert next(step for step in steps if step.get("name") == "Setup Python")["with"]["python-version"] == "3.11"
    upload = next(i for i, step in enumerate(steps) if step.get("name") == "Retain backend timing and selection")
    assert indexes[-1] < upload
    assert steps[upload]["with"]["path"] == "artifacts/ci-tests/"


@pytest.mark.parametrize("fault", ["omit", "wrong-version", "optional", "too-early", "dependencies", "no-isolation",
                                  "no-reporter", "narrowed", "wrong-root", "lost-exit", "lost-artifact"])
def test_python313_loop_counterpart_is_required_isolated_and_after_original_profiles(fault):
    workflow = _workflow_document()
    _assert_python313_loop_counterpart(workflow)
    broken = deepcopy(workflow)
    steps = _jobs(broken)["windows-qualification"]["steps"]
    setup = next(step for step in steps if step.get("id") == "loop-python")
    install = next(step for step in steps if step.get("name") == "Install isolated socket-loop test dependencies")
    execute = next(step for step in steps if step.get("name") == "Test CPython 3.13 socket-loop contracts")
    if fault == "omit":
        steps.remove(execute)
    elif fault == "wrong-version":
        setup["with"]["python-version"] = "3.11"
    elif fault == "optional":
        execute["if"] = "false"
    elif fault == "too-early":
        steps.remove(setup)
        steps.insert(0, setup)
    elif fault == "dependencies":
        install["run"] += "\npython -m pip install -r requirements-dev.txt"
    elif fault == "no-isolation":
        execute["run"] = execute["run"].replace("--noconftest", "")
    elif fault == "no-reporter":
        execute["env"]["PYTEST_ADDOPTS"] = ""
    elif fault == "narrowed":
        execute["run"] = execute["run"].replace(
            "test_selected_loop_completes_owned_listener_after_peer_reset_or_queued_write `",
            "test_selected_loop_completes_owned_listener_after_peer_reset_or_queued_write[reset] `")
    elif fault == "wrong-root":
        execute["run"] = execute["run"].replace('$env:GITHUB_WORKSPACE', '$env:RUNNER_TEMP')
    elif fault == "lost-exit":
        execute["run"] = execute["run"].replace("exit $LASTEXITCODE", "exit 0")
    else:
        next(step for step in steps if step.get("name") == "Retain backend timing and selection")["with"]["path"] = "artifacts/ci-tests/windows-platform-contract/"
    with pytest.raises(AssertionError):
        _assert_python313_loop_counterpart(broken)


def test_attested_wheel_reuse_is_optional_and_published_only_from_protected_main():
    job = _jobs(_workflow_document())["fixed-sqlcipher-wheel"]
    steps = _steps(job)
    by_name = {step["name"]: step for step in steps}
    restore = by_name["Restore attested fixed wheel cache"]
    verify = by_name["Verify cached fixed SQLCipher wheel"]
    build = by_name["Build fixed SQLCipher wheel"]
    native = by_name["Cache native dependencies"]
    envelope = by_name["Record fixed SQLCipher CI source"]
    assert job["permissions"] == {"contents": "read", "attestations": "read"}
    assert not any("actions/attest@" in step.get("uses", "") for step in steps)
    assert steps.index(restore) < steps.index(verify) < steps.index(build) < steps.index(envelope)
    assert restore["uses"].startswith("actions/cache/restore@")
    assert restore["with"]["key"] == "ofca-sqlcipher-wheel-v1-${{ steps.wheel-input.outputs.fingerprint }}"
    assert "restore-keys" not in restore["with"]
    cold = "(github.event_name != 'workflow_dispatch' || !inputs.force_sqlcipher_cold)"
    assert restore["if"] == "steps.wheel-input.outputs.fingerprint != '' && " + cold
    assert native["if"] == "steps.wheel-verified.outputs.reused != 'true' && " + cold
    assert verify["if"] == "steps.wheel-restore.outputs.cache-hit == 'true'"
    assert "ci_sqlcipher_cache.py restore" in verify["run"]
    assert "if ($LASTEXITCODE -eq 0)" in verify["run"]
    assert build["if"] == "steps.wheel-verified.outputs.reused != 'true'"
    assert not build.get("continue-on-error")
    assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" in by_name["Save native dependencies on protected main"]["if"]
    assert "if" not in envelope and not envelope.get("continue-on-error")
    assert "if" not in by_name["Retain fixed SQLCipher wheel and provenance"]
    assert "workflow_run_attempt" in envelope["run"] and "source_commit = $env:PRODUCT_SHA" in envelope["run"]

    publisher = yaml.safe_load((WORKFLOW.parent / "sqlcipher-cache-publish.yml").read_text(encoding="utf-8"))
    assert publisher["on"] == {"workflow_run": {"workflows": ["CI"], "types": ["completed"], "branches": ["main"]}}
    assert publisher["permissions"] == {"contents": "read"}
    job = publisher["jobs"]["publish"]
    assert job["permissions"] == {"contents": "read", "actions": "read", "attestations": "write", "id-token": "write"}
    condition = job["if"]
    for clause in ("github.event.workflow_run.event == 'push'", "github.event.workflow_run.conclusion == 'success'",
                   "github.event.workflow_run.head_branch == 'main'", "github.event.workflow_run.head_repository.full_name == github.repository",
                   "github.event.workflow_run.head_sha == github.sha", "github.ref == 'refs/heads/main'", "github.ref_protected"):
        assert clause in condition
    steps = _steps(job)
    by_name = {step["name"]: step for step in steps}
    checkout = by_name["Checkout exact protected main source"]
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
    retrieve = by_name["Retrieve exact upstream wheel"]
    assert retrieve["with"]["name"] == "fixed-sqlcipher-wheel-${{ github.sha }}"
    assert retrieve["with"]["run-id"] == "${{ github.event.workflow_run.id }}"
    stage = by_name["Verify successful main CI and stage fresh wheel"]
    assert "ci_sqlcipher_cache.py publish-stage" in stage["run"]
    attest = by_name["Attest protected main wheel manifest"]
    save = by_name["Save attested fixed wheel cache"]
    assert steps.index(retrieve) < steps.index(stage) < steps.index(attest) < steps.index(save)
    assert attest["if"] == "steps.stage.outputs.fingerprint != ''"
    assert save["if"] == "steps.attest.outcome == 'success'"
    assert attest["with"]["subject-path"].endswith("wheel-cache-manifest.json")
    assert save["with"]["path"] == restore["with"]["path"]
    assert save["with"]["key"] == "ofca-sqlcipher-wheel-v1-${{ steps.stage.outputs.fingerprint }}"


def test_active_product_ci_source_qualifies_under_v10_policy():
    from tools import engineering_attestation as attestation
    fixture = ROOT / "tests/fixtures/product-ci-sharded-v10-pr-cutover.yml"
    policy = (ROOT / "tests/fixtures/product-ci-sharded-v10-pr-cutover-policy.json").read_bytes()
    assert attestation.product_ci_job_policy(fixture.read_bytes(), policy) == attestation.REQUIRED_SHARDED_V10_PRODUCT_CI_JOB_NAMES


def test_active_product_ci_source_qualifies_under_v11_policy():
    from tools import engineering_attestation as attestation
    source = WORKFLOW.read_bytes()
    policy = (ROOT / attestation.PRODUCT_CI_POLICY_PATH).read_bytes()
    assert attestation.product_ci_job_policy(source, policy) == attestation.REQUIRED_SHARDED_V11_PRODUCT_CI_JOB_NAMES


@pytest.mark.parametrize("filename", ["ci.yml", "clock-ahead.yml", "visual-capture.yml"])
def test_ci_npm_installs_disable_audit_and_funding_requests(filename):
    workflow = yaml.safe_load(WORKFLOW.with_name(filename).read_text(encoding="utf-8"))
    installs = [line.split() for job in _jobs(workflow).values() for step in _steps(job)
                for line in step.get("run", "").splitlines() if line.strip().startswith("npm ci ")]
    assert installs and all({"--no-audit", "--no-fund"} <= set(command) for command in installs)


@pytest.mark.parametrize("old,new", [("max-parallel: 2", "max-parallel: 1"),
                                      ("fail-fast: false", "fail-fast: true"),
                                      ("- 2", "- 3")])
def test_scale_matrix_requires_both_producers(old, new):
    from tools import engineering_attestation as attestation

    source = WORKFLOW.read_text(encoding="utf-8")
    block = source.split("  analytics-scale-qualification:\n", 1)[1].split("  browser-reporting-safety:\n", 1)[0]
    assert old in block
    changed = source.replace(block, block.replace(old, new, 1), 1)
    with pytest.raises(attestation.ContractError):
        attestation.product_ci_job_policy(changed.encode(), (ROOT / attestation.PRODUCT_CI_POLICY_PATH).read_bytes())
