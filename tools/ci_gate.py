"""Fail-closed aggregate CI result and independent legacy-selection parity.

The two legacy reference reports use the original pytest marker expressions,
without the new classifier. A successful collection is not execution evidence.
Reports from retained dependencies on a failed-jobs rerun remain valid only when
the Actions API identifies that attempt as that job's newest execution.
"""
from __future__ import annotations

import argparse
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from tools.ci_selection import load_manifest as load_backend_manifest
    from tools.ci_windows_shards import SHARD_LANES as WINDOWS_FULL_LANES
    from tools.ci_windows_shards import load_manifest as load_windows_full_manifest
    from tools.ci_windows_shards import validate_inventory as validate_windows_full_inventory
    from tools.engineering_attestation import ContractError, GitHubApi, latest_ci_jobs, load_json_strict
except ModuleNotFoundError:  # Direct `python tools/ci_gate.py` invocation.
    from ci_selection import load_manifest as load_backend_manifest
    from ci_windows_shards import SHARD_LANES as WINDOWS_FULL_LANES
    from ci_windows_shards import load_manifest as load_windows_full_manifest
    from ci_windows_shards import validate_inventory as validate_windows_full_inventory
    from engineering_attestation import ContractError, GitHubApi, latest_ci_jobs, load_json_strict


class GateError(ValueError):
    """A mandatory result or its evidence could not be established."""


@dataclass(frozen=True)
class ReportSpec:
    job: str
    platform: str
    profile: str = ""
    selection_profile: str = ""
    selectors: tuple[str, ...] = ()
    reference: bool = False
    python: str = "3.11"
    implementation: str | None = None
    producer_job: str | None = None
    artifact_job: str | None = None

    @property
    def logical_job(self) -> str:
        if self.producer_job is not None:
            return self.producer_job
        if self.job.startswith("windows-full-regression-"):
            return "windows-full-shards"
        if self.job.startswith("windows-platform-contract-"):
            return "windows-platform-contract"
        return "analytics-integration" if self.job.startswith("analytics-integration-") else self.job


PYTHON313_LOOP_LANE = "windows-python313-loop-contract"
LOOP_TEST_FILE = "tests/test_e2e_text_analysis_fixture.py"
PYTHON313_LOOP_SELECTORS = tuple(LOOP_TEST_FILE + "::" + name for name in (
    "test_loop_observation_classifies_actual_callback_and_delegates_original_context",
    "test_selected_loop_completes_owned_listener_after_peer_reset_or_queued_write",
    "test_listener_gracefully_closes_real_attached_client_before_waiting",
))
PYTHON313_LOOP_CASES = {
    **{PYTHON313_LOOP_SELECTORS[0] + f"[{delegation}-{callback}]":
       "Skipped: Exact callback identities require CPython 3.13"
       for delegation in ("prior", "default") for callback in ("connection_lost", "write", "read")},
    **{PYTHON313_LOOP_SELECTORS[1] + f"[{operation}]":
       "Skipped: Windows socket-loop cleanup requires Server.close_clients"
       for operation in ("reset", "queued_write", "cancel_waiter")},
    **{PYTHON313_LOOP_SELECTORS[2] + f"[{queued}]":
       "Skipped: Server.close_clients requires Python 3.13" for queued in ("False", "True")},
}

# Frozen from the old explicit CI invocations. A classifier or manifest edit
# cannot silently remove one of these profiles from mandatory PR coverage.
SPECS = {
    "backend-fast": ReportSpec("backend-fast", "Linux"),
    **{f"analytics-integration-{n}": ReportSpec(f"analytics-integration-{n}", "Linux") for n in range(1, 5)},
    **{f"windows-platform-contract-{n}": ReportSpec(f"windows-platform-contract-{n}", "Windows") for n in (1, 2, 3)},
    PYTHON313_LOOP_LANE: ReportSpec("windows-platform-contract-1", "Windows",
                                  selectors=PYTHON313_LOOP_SELECTORS, python="3.13", implementation="CPython"),
    "analytics-windows-contract": ReportSpec("analytics-windows-contract", "Windows"),
    "analytics-scale-qualification": ReportSpec("analytics-scale-qualification", "Windows"),
    **{lane: ReportSpec(lane, "Windows") for lane in WINDOWS_FULL_LANES},
    "legacy-linux-reference": ReportSpec("backend-fast", "Linux", reference=True),
    "legacy-windows-reference": ReportSpec("windows-platform-contract-1", "Windows", reference=True),
    "backend-fast-brain-general": ReportSpec("backend-fast", "Linux", "tier_a_general", "tier_a_general", ("tests/stateful/test_brain_ingestion.py::TestBrainIngestionGeneral",)),
    "backend-fast-brain-deletion": ReportSpec("backend-fast", "Linux", "tier_a_deletion", "tier_a_deletion", ("tests/stateful/test_brain_ingestion.py::TestBrainIngestionDeletion",)),
    "backend-fast-agent-general": ReportSpec("backend-fast", "Linux", "agent_tier_a_general", "agent_tier_a_general", ("tests/stateful/test_agent_delivery.py::TestAgentDeliveryGeneral",)),
    "backend-fast-agent-deletion": ReportSpec("backend-fast", "Linux", "agent_tier_a_deletion", "agent_tier_a_deletion", ("tests/stateful/test_agent_delivery.py::TestAgentDeliveryDeletion",)),
    "backend-fast-analytics-determinism": ReportSpec("backend-fast", "Linux", "analytics_determinism_fast", "analytics_determinism_fast", ("tests/stateful/test_analytics_determinism.py::TestAnalyticsDeterminism",)),
    "backend-fast-analytics-convergence": ReportSpec("backend-fast", "Linux", "analytics_convergence_fast", "analytics_convergence_fast", ("tests/stateful/test_analytics_equivalence.py::TestAnalyticsConvergence",)),
    "backend-fast-analytics-deletion": ReportSpec("backend-fast", "Linux", "analytics_deletion_fast", "analytics_deletion_fast", ("tests/stateful/test_analytics_equivalence.py::TestAnalyticsDeletionConvergence",)),
    "backend-fast-analytics-falsifiers": ReportSpec("backend-fast", "Linux", "", "analytics_oracle_falsifiers", tuple(
        "tests/stateful/test_analytics_equivalence.py::" + name for name in (
            "test_analytics_convergence_falsifiers_reject_metric_provenance_identity_graph_and_deletion_faults",
            "test_shared_oracle_rejects_same_forged_topic_or_entity_graph_in_both_artifacts",
            "test_shared_oracle_rejects_same_stale_deleted_message_metric_in_both_artifacts",
            "test_active_publication_oracle_rejects_stale_deleted_material_with_current_witness",
            "test_deliberate_falsifier_failure_configures_hypothesis_shrink_phase",
        )
    )),
    "backend-fast-contract-integrity": ReportSpec("backend-fast", "Linux"),
    "windows-production-boot": ReportSpec("windows-platform-contract-1", "Windows"),
    "windows-persistence-general": ReportSpec("windows-platform-contract-1", "Windows", "tier_b_general", "tier_b_general", ("tests/stateful/test_brain_persistent_ingestion.py::TestPersistentGeneral",)),
    "windows-persistence-deletion": ReportSpec("windows-platform-contract-1", "Windows", "tier_b_deletion", "tier_b_deletion", ("tests/stateful/test_brain_persistent_ingestion.py::TestPersistentDeletion",)),
    "windows-persistence-smoke": ReportSpec("windows-platform-contract-1", "Windows", "windows_persistence_smoke", "windows_persistence_smoke", ("tests/stateful/test_brain_persistent_ingestion.py::TestWindowsProductionPersistenceSmoke",)),
}
ACTUAL_JOBS = {spec.job for spec in SPECS.values()} | {
    "web-build-and-test", "desktop-native-contracts", "fixed-sqlcipher-wheel", "windows-browser-e2e", "windows-full-regression"
}
NEEDED_JOBS = {spec.logical_job for spec in SPECS.values()} | {
    "web-build-and-test", "desktop-native-contracts", "fixed-sqlcipher-wheel", "windows-browser-e2e", "windows-full-regression"
}
WINDOWS_PLATFORM_LANES = tuple(f"windows-platform-contract-{n}" for n in (1, 2, 3))
LEGACY_EXCLUDED = {"slow", "stateful_tier_a", "stateful_tier_b", "stateful_agent_tier_a"}
SCALE_LANE = "analytics-scale-qualification"
# These two files retain their existing packaged-runtime qualification boundary.
# Every other slow case, including newly added modules, must execute on main and
# manual runs. Do not freeze today's analytics file list into an accidental opt-out.
SEPARATELY_QUALIFIED_SLOW_FILES = (
    "tests/test_packaged_runtime.py", "tests/test_installation_key.py",
)
SUPPORTED_EVENTS = {"pull_request", "push", "workflow_dispatch"}
# Exact pre-existing skips reviewed at the Windows cutover. Keys bind a test
# identity to its required execution platform; arbitrary new skips fail closed.
# Raw audit: PR/manual pairs 36979816565/36979861591,
# 37138860551/37138944934 and 37150620596/37150647474; receipt SHA-256
# fa230a70cabe1ea85e2ae0904bc41eaacaa26e4f8f5f6f70127f5e102a2160db.
PR_SKIP_BASELINE: dict[tuple[str, str], str] = {
    ("tests/stateful/test_agent_delivery.py::test_agent_falsifier_probe_shrinks_a_real_oracle_fault", "Linux"):
        "Skipped: run only by local evidence collection",
    ("tests/test_analytics_closure_process.py::test_proc_observation_only_accepts_disappearance[FileNotFoundError]", "Windows"):
        "Skipped: Linux process filesystem observation",
    ("tests/test_analytics_closure_process.py::test_proc_observation_only_accepts_disappearance[OSError]", "Windows"):
        "Skipped: Linux process filesystem observation",
    ("tests/test_analytics_closure_process.py::test_proc_observation_only_accepts_disappearance[PermissionError]", "Windows"):
        "Skipped: Linux process filesystem observation",
    ("tests/test_analytics_closure_process.py::test_proc_observation_only_accepts_disappearance[ProcessLookupError]", "Windows"):
        "Skipped: Linux process filesystem observation",
    ("tests/test_legal_instrument_approval.py::test_recorded_state_matches_the_upstream_policy_manifest", "Linux"):
        "Skipped: OFCA_LEGAL_POLICY_MANIFEST is unset, so risk-disclosure.lock.json is unrefuted",
    ("tests/test_legal_instrument_approval.py::test_served_disclosure_matches_the_upstream_source_it_is_taken_from", "Linux"):
        "Skipped: OFCA_LEGAL_POLICY_MANIFEST is unset, so risk-disclosure.lock.json is unrefuted",
    ("tests/test_nlp_process_owners.py::test_joined_process_with_exit_code_259_is_absent_while_handle_is_retained", "Linux"):
        "Skipped: Windows retained process-object semantics",
    ("tests/test_packaged_runtime.py::test_frozen_executable_loads_the_production_companion_noise_factory", "Windows"):
        "Skipped: packaged runtime artifact is unavailable; set BRAIN_PACKAGED_ARTIFACT_DIR to the Brain artifact directory",
    ("tests/test_packaged_runtime.py::test_frozen_executable_reports_the_fixed_sqlcipher_runtime", "Windows"):
        "Skipped: packaged runtime artifact is unavailable; set BRAIN_PACKAGED_ARTIFACT_DIR to the Brain artifact directory",
    ("tests/test_packaging_smoke.py::test_a_required_platform_key_still_installs_where_one_is_usable", "Windows"):
        "Skipped: this machine has no usable hardware-backed platform key",
    ("tests/test_packaging_smoke.py::test_platform_capability_probe_leaves_no_persisted_key", "Windows"):
        "Skipped: the platform crypto provider is unavailable on this machine",
    ("tests/test_projection_v2.py::test_beta_hundred_thousand_message_brain_qualification", "Linux"):
        "Skipped: set RUN_BETA_QUALIFICATION=1 for the 100,000-message Beta gate",
}
# These Windows exceptions were observed only in their focused contract lane.
# A test gaining another Windows obligation cannot carry its exception there.
PR_WINDOWS_SKIP_LANES = {
    node: ("analytics-windows-contract" if reason == "Skipped: Linux process filesystem observation"
           else "windows-platform-contract")
    for (node, platform), reason in PR_SKIP_BASELINE.items() if platform == "Windows"
}


def required_report_lanes(event: str) -> set[str]:
    if event not in SUPPORTED_EVENTS:
        raise GateError(f"unsupported CI event {event!r}")
    omitted = {SCALE_LANE, *WINDOWS_FULL_LANES} if event == "pull_request" else set()
    return set(SPECS) - omitted


def _integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise GateError(f"{label} must be a positive integer")
    return int(value)


def _unique_strings(value: Any, label: str) -> set[str]:
    if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
        raise GateError(f"{label} must be a list of nonempty strings")
    if len(value) != len(set(value)):
        raise GateError(f"{label} contains duplicate identities")
    return set(value)


def validate_needs(needs: Any, jobs: dict[str, dict[str, Any]], *, event: str = "push",
                   needed_jobs=None, actual_jobs=None, full_jobs=None) -> None:
    required_report_lanes(event)
    needed_jobs = NEEDED_JOBS if needed_jobs is None else needed_jobs
    actual_jobs = ACTUAL_JOBS if actual_jobs is None else actual_jobs
    full_jobs = WINDOWS_FULL_LANES if full_jobs is None else full_jobs
    if not isinstance(needs, dict) or set(needs) != needed_jobs:
        raise GateError("gate dependencies do not match the mandatory execution jobs")
    for name, result in needs.items():
        expected = "skipped" if event == "pull_request" and name in {
            SCALE_LANE, "windows-full-shards",
        } else "success"
        if not isinstance(result, dict) or result.get("result") != expected:
            raise GateError(f"mandatory dependency {name} did not have required result {expected!r}")
    for name in sorted(actual_jobs):
        if event == "pull_request" and name in full_jobs:
            # A job-level matrix condition can skip before shard expansion.
            # If an actual shard exists, it must still be a completed skip.
            if name not in jobs:
                continue
            expected = "skipped"
        else:
            expected = "skipped" if name == SCALE_LANE and event == "pull_request" else "success"
        job = jobs.get(name, {})
        if job.get("status") != "completed" or job.get("conclusion") != expected:
            raise GateError(f"latest mandatory job {name} did not complete with required result {expected!r}")
    if event == "pull_request":
        for name, job in jobs.items():
            if (name == SCALE_LANE or name.startswith(("windows-full-regression-", SCALE_LANE + "-"))) and (
                job.get("status") != "completed" or job.get("conclusion") != "skipped"
            ):
                raise GateError(f"pull-request exhaustive Windows execution did not remain skipped for {name}")


def inventory(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = report.get("collected")
    if not isinstance(rows, list):
        raise GateError("report is missing collection inventory")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("nodeid"), str) or not row["nodeid"]:
            raise GateError("invalid collected test identity")
        if row["nodeid"] in result:
            raise GateError("duplicate collected test identity")
        _unique_strings(row.get("markers"), "markers")
        result[row["nodeid"]] = row
    return result


def validate_report(report: dict[str, Any], spec: ReportSpec) -> dict[str, str]:
    """Return each selected node's executed, xfailed or skipped outcome."""
    if (report.get("complete") is not True or type(report.get("exit_code")) is not int
            or report.get("exit_code") != 0
            or report.get("collection_errors") != []
            or report.get("collect_only") is not spec.reference):
        raise GateError(f"{report['lane']}: incomplete, failed, or wrong-mode pytest evidence")
    elapsed = report.get("wall_seconds")
    if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or not math.isfinite(elapsed) or elapsed < 0:
        raise GateError(f"{report['lane']}: invalid pytest elapsed time")
    if (report.get("platform") != spec.platform or report.get("profile") != spec.profile
            or report.get("selection_profile", "") != spec.selection_profile
            or not str(report.get("python", "")).startswith(spec.python + ".")
            or spec.implementation is not None and report.get("python_implementation") != spec.implementation):
        raise GateError(f"{report['lane']}: platform, Python, or profile mismatch")
    if spec.implementation is not None and not re.fullmatch(r"3\.13\.[0-9]+", str(report.get("python", ""))):
        raise GateError(f"{report['lane']}: invalid CPython version")
    rows = inventory(report)
    selected = _unique_strings(report.get("selected"), "selected")
    deselected = _unique_strings(report.get("deselected"), "deselected")
    if not selected or selected & deselected or selected | deselected != set(rows):
        raise GateError(f"{report['lane']}: selection does not partition the collected tests")
    phases = report.get("reports")
    if not isinstance(phases, list):
        raise GateError("missing pytest phase outcomes")
    if spec.reference:
        if phases:
            raise GateError("collection reference unexpectedly claims executed tests")
        return {}
    by_node: dict[str, dict[str, Any]] = {node: {} for node in selected}
    subtest_counts: Counter[str] = Counter()
    for phase in phases:
        if not isinstance(phase, dict) or phase.get("nodeid") not in selected:
            raise GateError("execution outcome has no selected test identity")
        node, when, outcome = phase["nodeid"], phase.get("when"), phase.get("outcome")
        if when not in {"setup", "call", "teardown"} or outcome not in {"passed", "skipped"}:
            raise GateError(f"{node}: failed or invalid pytest phase")
        if outcome == "skipped" and (
            not isinstance(phase.get("skip_reason"), str) or not phase["skip_reason"].strip()
        ):
            raise GateError(f"{node}: skipped phase has no structured skip reason")
        if "subtest" in phase:
            child = phase["subtest"]
            if (not isinstance(child, dict) or set(child) != {"index", "msg", "kwargs"}
                    or type(child["index"]) is not int
                    or child["index"] != subtest_counts[node] + 1
                    or child["msg"] is not None and not isinstance(child["msg"], str)
                    or not isinstance(child["kwargs"], dict)
                    or any(not isinstance(k, str) or not isinstance(v, str)
                           for k, v in child["kwargs"].items())):
                raise GateError(f"{node}: invalid or duplicate subtest identity")
            if when != "call" or outcome != "passed":
                raise GateError(f"{node}: subtest did not pass its call")
            subtest_counts[node] += 1
            continue
        if when in by_node[node]:
            raise GateError(f"{node}: duplicate pytest phase")
        by_node[node][when] = phase
    outcomes = {}
    for node, phases_by_name in by_node.items():
        if not {"setup", "teardown"} <= set(phases_by_name):
            raise GateError(f"{node}: incomplete pytest execution")
        setup = phases_by_name["setup"]
        call = phases_by_name.get("call")
        if setup["outcome"] == "passed" and call is None:
            raise GateError(f"{node}: successful setup without a call outcome")
        if setup["outcome"] == "skipped" and call is not None:
            raise GateError(f"{node}: skipped setup with a call outcome")
        if subtest_counts[node] and (setup["outcome"] != "passed" or call is None
                                     or call["outcome"] != "passed"):
            raise GateError(f"{node}: subtests have no successful parent call")
        terminal = call if call is not None else setup
        if phases_by_name["teardown"]["outcome"] != "passed":
            raise GateError(f"{node}: teardown did not pass")
        outcomes[node] = ("executed" if terminal["outcome"] == "passed" else
                          "xfailed" if terminal.get("wasxfail") else "skipped")
    return outcomes


def load_reports(directory: Path, *, source_commit: str, run_id: int,
                 jobs: dict[str, dict[str, Any]], event: str = "push",
                 specs=None, expected_lanes=None) -> dict[str, dict[str, Any]]:
    specs = SPECS if specs is None else specs
    expected_lanes = required_report_lanes(event) if expected_lanes is None else expected_lanes
    chosen = {}
    identities = set()
    paths = sorted(directory.rglob("*.json"))
    if not paths:
        raise GateError("no pytest evidence artifacts were downloaded")
    for path in paths:
        try:
            report = load_json_strict(path.read_bytes(), label="pytest evidence")
        except (OSError, UnicodeError, ValueError, ContractError) as exc:
            raise GateError(f"malformed evidence file: {path.name}") from exc
        if not isinstance(report, dict) or report.get("schema") != "ci-test-report/v1":
            raise GateError(f"unrecognized pytest evidence: {path.name}")
        lane = report.get("lane")
        if lane not in expected_lanes:
            raise GateError(f"unexpected report lane {lane!r}")
        spec = specs[lane]
        attempt = _integer(report.get("run_attempt"), "report attempt")
        if (report.get("source_commit") != source_commit
                or _integer(report.get("workflow_run_id"), "report run") != run_id
                or report.get("job_id") != spec.logical_job):
            raise GateError(f"{lane}: report source, run, or job identity mismatch")
        expected_artifact = f"ci-tests-{spec.artifact_job or spec.job}-{source_commit}-{run_id}-{attempt}"
        relative = path.relative_to(directory)
        if len(relative.parts) < 2 or relative.parts[0] != expected_artifact:
            raise GateError(f"{lane}: artifact and report job/attempt identity mismatch")
        if (lane, attempt) in identities:
            raise GateError(f"{lane}: duplicate report for job execution")
        identities.add((lane, attempt))
        latest_attempt = jobs[spec.job]["run_attempt"]
        if attempt > latest_attempt:
            raise GateError(f"{lane}: evidence is newer than the Actions job execution")
        if attempt == latest_attempt:
            validate_report(report, spec)
            chosen[lane] = report
    if set(chosen) != expected_lanes:
        raise GateError("missing evidence for latest job executions: " + ", ".join(sorted(expected_lanes - set(chosen))))
    return chosen


def _matches(node: str, selector: str) -> bool:
    return node == selector or node.startswith(selector + "::") or node.startswith(selector + "[")


def _exact_selection(report: dict[str, Any], expected: set[str], label: str) -> None:
    actual = set(report["selected"])
    if actual != expected:
        raise GateError(f"{label}: selection parity failed; missing={sorted(expected - actual)[:8]}, extra={sorted(actual - expected)[:8]}")


def _skip_reason(report: dict[str, Any], node: str) -> str | None:
    for phase in report["reports"]:
        if phase["nodeid"] == node and phase["outcome"] == "skipped" and not phase.get("wasxfail"):
            return phase.get("skip_reason")
    return None


def _validate_python313_loop_coverage(reports, inventories, outcomes, *, owner_lane=None) -> set[str]:
    lane = PYTHON313_LOOP_LANE
    report = reports[lane]
    expected = set(PYTHON313_LOOP_CASES)
    for system, rows in inventories.items():
        actual = {node for node in rows if any(_matches(node, selector) for selector in PYTHON313_LOOP_SELECTORS)}
        if actual != expected:
            raise GateError(f"{system}: CPython loop inventory differs from the eleven required cases")
    if (_raw_inventory_signature(inventory(report)) != _raw_inventory_signature(
            {node: inventories["Windows"][node] for node in expected})
            or set(report["selected"]) != expected or report["deselected"] != []):
        raise GateError("CPython loop counterpart requires the exact eleven-case inventory")
    selection = report.get("selection", {})
    if (not isinstance(selection, dict) or set(selection) != {"keyword", "marker", "targets"}
            or report.get("partial") is not False or selection.get("keyword") != ""
            or selection.get("marker") != "" or selection.get("targets") != list(PYTHON313_LOOP_SELECTORS)):
        raise GateError("CPython loop counterpart has a narrowed or changed selection")
    owner = reports[owner_lane or WINDOWS_PLATFORM_LANES[0]]
    if any(report.get(key) != owner.get(key) for key in
           ("source_commit", "workflow_run_id", "run_attempt", "job_id")):
        raise GateError("CPython loop counterpart must match its current producer execution")
    if (len(report["reports"]) != 3 * len(expected)
            or any(outcome != "executed" for outcome in outcomes[lane].values())
            or any(phase.get("wasxfail") is not None or phase.get("outcome") != "passed"
                   or "subtest" in phase
                   for phase in report["reports"])):
        raise GateError("CPython loop counterpart requires successful execution without skips or xfails")
    for other, observed in outcomes.items():
        if other == lane:
            continue
        for node in expected & set(observed):
            if observed[node] == "skipped":
                if (not re.fullmatch(r"3\.11\.[0-9]+", str(reports[other].get("python", "")))
                        or _skip_reason(reports[other], node) != PYTHON313_LOOP_CASES[node]):
                    raise GateError(f"{node}: CPython loop version skip reason changed")
            if observed[node] == "xfailed":
                raise GateError(f"{node}: CPython loop coverage cannot use an xfail")
    return expected


def _raw_inventory_signature(rows: dict[str, dict[str, Any]]) -> dict[str, frozenset[str]]:
    """Compare raw pytest identities and markers without trusting CI taxonomy."""
    for node, row in rows.items():
        if row.get("path") != node.split("::", 1)[0]:
            raise GateError(f"{node}: raw Windows inventory has an inconsistent file path")
    return {node: frozenset(row["markers"]) for node, row in rows.items()}


def _windows_full_owners(reports: dict[str, dict[str, Any]],
                         reference: dict[str, dict[str, Any]], legacy: set[str]) -> dict[str, str]:
    """Prove exact raw legacy coverage, then bind whole files to the manifest."""
    signature = _raw_inventory_signature(reference)
    owners: dict[str, str] = {}
    file_owners: dict[str, set[str]] = {}
    for lane in WINDOWS_FULL_LANES:
        if _raw_inventory_signature(inventory(reports[lane])) != signature:
            raise GateError(f"{lane}: collection differs from the independent Windows reference")
        for node in _unique_strings(reports[lane].get("selected"), "selected"):
            if node in owners:
                raise GateError("Windows full regression must have exactly one owner per legacy test")
            owners[node] = lane
            file_owners.setdefault(node.split("::", 1)[0], set()).add(lane)
    if set(owners) != legacy:
        raise GateError("Windows full regression union must equal the independent legacy selection")
    if any(len(lanes) != 1 for lanes in file_owners.values()):
        raise GateError("Windows full regression must keep every test file in exactly one shard")
    try:
        manifest = load_windows_full_manifest(Path(__file__).resolve().parents[1])
    except (ValueError, OSError) as exc:
        raise GateError(f"invalid Windows full regression manifest: {exc}") from exc
    assignments = manifest["files"]
    if set(assignments) != set(file_owners):
        raise GateError("Windows full regression manifest files differ from the independent legacy selection")
    for path, lanes in file_owners.items():
        if lanes != {f"windows-full-regression-{assignments[path]}"}:
            raise GateError(f"{path}: Windows full regression owner differs from the checked-in manifest")
    return owners


def _windows_platform_owners(reports: dict[str, dict[str, Any]], expected: set[str],
                             assignments: dict[str, int]) -> dict[str, str]:
    """Bind the exact existing platform contract to three whole-file owners."""
    owners: dict[str, str] = {}
    for lane in WINDOWS_PLATFORM_LANES:
        report = reports[lane]
        for node in _unique_strings(report.get("selected"), "selected"):
            if node in owners:
                raise GateError("Windows platform contract must have exactly one owner per selected test")
            owners[node] = lane
    if set(owners) != expected:
        raise GateError("Windows platform contract selection parity failed: shard union differs from the existing contract")
    for node, lane in owners.items():
        assignment = assignments.get(node.split("::", 1)[0])
        if type(assignment) is not int or assignment not in (1, 2, 3):
            raise GateError(f"{node}: Windows platform contract has no valid whole-file shard owner")
        if lane != f"windows-platform-contract-{assignment}":
            raise GateError(f"{node}: Windows platform contract owner differs from the checked-in manifest")
    return owners


def _common_selection(reports, inventories, specs):
    references = {"Linux": reports["legacy-linux-reference"], "Windows": reports["legacy-windows-reference"]}
    legacy = {}
    for system, rows in inventories.items():
        expected = {node for node, row in rows.items()
                    if not set(row["markers"]) & LEGACY_EXCLUDED
                    and not (system == "Linux" and "windows_production" in row["markers"])}
        _exact_selection(references[system], expected, f"independent {system} legacy reference")
        legacy[system] = expected
    linux_lanes = ["backend-fast"] + [f"analytics-integration-{n}" for n in range(1, 5)]
    linux_owners = Counter(node for lane in linux_lanes for node in reports[lane]["selected"])
    if set(linux_owners) != legacy["Linux"] or any(count != 1 for count in linux_owners.values()):
        raise GateError("Linux default coverage must equal the independent legacy selection with exactly one owner")
    for lane in linux_lanes:
        rows = inventory(reports[lane])
        if _raw_inventory_signature(rows) != _raw_inventory_signature(inventories["Linux"]):
            raise GateError(f"{lane}: collection differs from the independent Linux reference")
    for lane, spec in specs.items():
        if spec.selectors:
            expected = {node for node in inventories[spec.platform]
                        if any(_matches(node, selector) for selector in spec.selectors)}
            if not expected or any(not any(_matches(node, selector) for node in expected) for selector in spec.selectors):
                raise GateError(f"{lane}: a mandatory explicit profile selector no longer collects")
            _exact_selection(reports[lane], expected, lane)
    contract_expected = {node for node, row in inventories["Linux"].items()
                         if _matches(node, "tests/test_contract_snapshot.py") and "contract_integrity" in row["markers"]}
    _exact_selection(reports["backend-fast-contract-integrity"], contract_expected, "contract integrity")
    boot_expected = {node for node, row in inventories["Windows"].items()
                     if "windows_production" in row["markers"] and not {"slow", "stateful_tier_b"} & set(row["markers"])}
    _exact_selection(reports["windows-production-boot"], boot_expected, "Windows production boot")
    return legacy, linux_lanes, linux_owners


def _validate_profiles_and_scale(reports, inventories, outcomes, specs, event, *, scale_lanes=(SCALE_LANE,)):
    for lane, spec in specs.items():
        if spec.selectors and any(value == "skipped" for value in outcomes[lane].values()):
            raise GateError(f"{lane}: a mandatory explicit profile test was skipped")
    scale_expected = set()
    if event != "pull_request":
        scale_expected = {node for node, row in inventories["Windows"].items()
                          if "slow" in row["markers"]
                          and not any(_matches(node, path) for path in SEPARATELY_QUALIFIED_SLOW_FILES)}
        if not scale_expected:
            raise GateError("analytics scale qualification no longer collects any independent slow cases")
        expected = (scale_expected,)
        if len(scale_lanes) == 2:
            maintenance = {node for node in scale_expected if _matches(node, "tests/test_report_maintenance.py")}
            expected = (maintenance, scale_expected - maintenance)
        for lane, nodes in zip(scale_lanes, expected, strict=True):
            _exact_selection(reports[lane], nodes, "analytics scale qualification" if lane == SCALE_LANE else lane)
            if any(value == "skipped" for value in outcomes[lane].values()):
                raise GateError("analytics scale qualification skipped a mandatory case")
    return scale_expected


def validate_coverage(reports: dict[str, dict[str, Any]], *, event: str = "push") -> dict[str, int]:
    if set(reports) != required_report_lanes(event):
        raise GateError("execution report set does not match the CI event")
    references = {
        "Linux": reports["legacy-linux-reference"],
        "Windows": reports["legacy-windows-reference"],
    }
    inventories = {system: inventory(report) for system, report in references.items()}
    # PRs omit exhaustive execution, but their independent Windows collection
    # must still prove that a subsequent main push can select every shard.
    try:
        partition = load_windows_full_manifest(Path(__file__).resolve().parents[1])
        validate_windows_full_inventory(inventories["Windows"].values(), partition, complete=True)
    except (ValueError, OSError) as exc:
        raise GateError(f"invalid Windows full regression manifest inventory: {exc}") from exc
    legacy, linux_lanes, linux_owners = _common_selection(reports, inventories, SPECS)
    shadow_owners = (_windows_full_owners(reports, inventories["Windows"], legacy["Windows"])
                     if event != "pull_request" else {})

    windows_lanes = [*WINDOWS_PLATFORM_LANES, "analytics-windows-contract", "windows-production-boot"]
    windows_union = set().union(*(set(reports[lane]["selected"]) for lane in windows_lanes))
    windows_rows = inventory(reports[WINDOWS_PLATFORM_LANES[0]])
    contract_lanes = (*WINDOWS_PLATFORM_LANES, "analytics-windows-contract")
    for lane in contract_lanes:
        if _raw_inventory_signature(inventory(reports[lane])) != _raw_inventory_signature(inventories["Windows"]):
            raise GateError("Windows contract collection differs from independent Windows reference")
    try:
        backend_manifest = load_backend_manifest(Path(__file__).resolve().parents[1])
        contracts = backend_manifest["windows_contracts"]
        platform_assignments = backend_manifest["windows_platform_shards"]
        if not isinstance(platform_assignments, dict):
            raise ValueError("Windows platform shard assignments must be an object")
    except (ValueError, OSError, KeyError) as exc:
        raise GateError(f"invalid Windows contract manifest: {exc}") from exc
    contract_rows = [inventory(reports[lane]) for lane in contract_lanes]
    for node in legacy["Windows"]:
        declared = [contract for contract, selectors in contracts.items()
                    if any(_matches(node, entry["selector"]) for entry in selectors)]
        if len(declared) > 1:
            raise GateError(f"{node}: independent Windows contract selectors overlap")
        expected_contract = declared[0] if declared else None
        native = bool({"windows_compat", "windows_production"} & set(inventories["Windows"][node]["markers"]))
        for rows in contract_rows:
            if rows[node].get("windows_contract") != expected_contract:
                raise GateError(f"{node}: Windows contract classification differs from the independent manifest")
            if native and rows[node].get("windows_compat") is not True:
                raise GateError(f"{node}: raw native Windows marker contradicts classifier flags")
            if expected_contract == "platform" and (
                type(rows[node].get("windows_platform_shard")) is not int
                or rows[node]["windows_platform_shard"] != platform_assignments.get(node.split("::", 1)[0])
            ):
                raise GateError(f"{node}: Windows platform shard classification differs from the independent manifest")
    required_windows = {node for node in legacy["Windows"]
                        if windows_rows[node].get("windows_compat") is True
                        or {"windows_compat", "windows_production"} & set(inventories["Windows"][node]["markers"])
                        or windows_rows[node].get("windows_contract")
                        or "windows_production" in windows_rows[node]["markers"]
                        or node not in inventories["Linux"]}
    platform_expected = {node for node in legacy["Windows"] if windows_rows[node].get("windows_contract") == "platform"}
    _windows_platform_owners(reports, platform_expected, platform_assignments)
    analytics_expected = {node for node in legacy["Windows"] if windows_rows[node].get("windows_contract") == "analytics"}
    _exact_selection(reports["analytics-windows-contract"], analytics_expected, "analytics-windows-contract")
    if not required_windows <= windows_union:
        raise GateError("mandatory Windows execution is missing: " + ", ".join(sorted(required_windows - windows_union)[:8]))
    if not legacy["Windows"] <= set(linux_owners) | windows_union:
        raise GateError("Windows legacy tests are missing from the new required lanes")

    outcomes = {lane: validate_report(report, SPECS[lane]) for lane, report in reports.items()}
    loop_coverage = _validate_python313_loop_coverage(reports, inventories, outcomes)
    if any(value != "executed" for value in outcomes["windows-production-boot"].values()):
        raise GateError("Windows production boot requires actual execution of every selected case")
    shadow = {node: outcomes[lane][node] for node, lane in shadow_owners.items()}
    for node in legacy["Linux"] | legacy["Windows"]:
        if node in loop_coverage:
            continue
        lanes = windows_lanes if node in required_windows else linux_lanes + windows_lanes
        observed = [outcomes[lane][node] for lane in lanes if node in outcomes[lane]]
        if not any(value in {"executed", "xfailed"} for value in observed):
            if event == "pull_request":
                platform = "Windows" if node in required_windows else "Linux"
                allowed = PR_SKIP_BASELINE.get((node, platform))
                reasons = [_skip_reason(reports[lane], node)
                           for lane in lanes if node in outcomes[lane]]
                if not observed or not allowed or any(reason != allowed for reason in reasons):
                    raise GateError(f"{node}: selected coverage has an unreviewed pull-request skip")
                if platform == "Windows" and {
                    SPECS[lane].logical_job for lane in lanes if node in outcomes[lane]
                } != {PR_WINDOWS_SKIP_LANES.get(node)}:
                    raise GateError(f"{node}: reviewed Windows skip moved out of its approved execution lane")
                if platform == "Windows" and windows_rows[node].get("windows_contract") != (
                    "analytics" if allowed == "Skipped: Linux process filesystem observation" else "platform"
                ):
                    raise GateError(f"{node}: reviewed skip moved out of its required Windows contract")
                if allowed == "Skipped: Linux process filesystem observation" and not any(
                    outcomes[lane].get(node) == "executed" for lane in linux_lanes
                ):
                    raise GateError(f"{node}: reviewed Windows skip requires actual Linux execution")
                continue
            # A pre-existing skip is retained only with independent old-path
            # execution corroboration. Collection alone cannot authorize it.
            owner = shadow_owners.get(node)
            old_reason = _skip_reason(reports[owner], node) if owner else None
            corroborated = any(_skip_reason(reports[lane], node) == old_reason
                               for lane in lanes if node in outcomes[lane])
            if not observed or shadow.get(node) != "skipped" or not old_reason or not corroborated:
                raise GateError(f"{node}: selected coverage became skipped or lost its required OS")
    scale_expected = _validate_profiles_and_scale(reports, inventories, outcomes, SPECS, event)
    return {"legacy_linux": len(legacy["Linux"]), "legacy_windows": len(legacy["Windows"]),
            "required_windows": len(required_windows), "scale": len(scale_expected), "reports": len(reports)}


def write_summary(path: str | None, *, jobs: dict[str, dict[str, Any]],
                  reports: dict[str, dict[str, Any]], message: str, specs=None, actual_jobs=None) -> None:
    """A missing optional summary destination never changes the gate result."""
    if not path:
        return
    specs = SPECS if specs is None else specs
    actual_jobs = ACTUAL_JOBS if actual_jobs is None else actual_jobs
    lines = ["## Required CI", "", message, "", "| Job | Latest result | Test selections |", "| --- | --- | ---: |"]
    for name in sorted(actual_jobs):
        job = jobs.get(name, {})
        url = job.get("html_url", "")
        label = f"[{name}]({url})" if isinstance(url, str) and url.startswith(
            "https://github.com/ramiradwan/onlyfans-conversational-analytics/actions/runs/"
        ) else name
        lane_reports = [report for lane, report in reports.items()
                        if specs[lane].job == name and not specs[lane].reference]
        selections = str(sum(len(report["selected"]) for report in lane_reports)) if lane_reports else "—"
        result = job.get("conclusion") or job.get("status") or "unavailable"
        lines.append(f"| {label} | {result} | {selections} |")
    lines.extend(["", "Test selections include explicit profile and platform repetitions. Collection-only references are excluded.", ""])
    try:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write("\n".join(lines))
    except OSError as exc:
        print(f"Could not append optional Required CI summary: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--needs-json", required=True)
    parser.add_argument("--reports-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    jobs: dict[str, dict[str, Any]] = {}
    reports: dict[str, dict[str, Any]] = {}
    specs, actual_jobs = SPECS, ACTUAL_JOBS
    try:
        policy = os.environ.get("CI_POLICY_VERSION", "sharded-v8-pr-cutover")
        if policy == "sharded-v11-pr-cutover":
            from tools import ci_gate_v9 as v9
            # Direct script invocation needs the repository package on sys.path.
            specs, actual_jobs = v9.SPECS, v9.ACTUAL
            validate_dependencies, read_reports, validate = v9.validate_needs, v9.load_reports, v9.validate_coverage
        elif policy == "sharded-v8-pr-cutover":
            validate_dependencies, read_reports, validate = validate_needs, load_reports, validate_coverage
        else:
            raise GateError("unsupported active CI gate policy")
        source = os.environ.get("PRODUCT_SHA", "")
        if not re.fullmatch(r"[0-9a-f]{40}", source):
            raise GateError("PRODUCT_SHA must identify the tested source commit")
        run_id = _integer(os.environ.get("GITHUB_RUN_ID"), "workflow run")
        attempt = _integer(os.environ.get("GITHUB_RUN_ATTEMPT"), "workflow attempt")
        event = os.environ.get("GITHUB_EVENT_NAME", "")
        required_report_lanes(event)
        client = GitHubApi(os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
        jobs = latest_ci_jobs(client, run_id=run_id, run_attempt=attempt, source_commit=source)
        validate_dependencies(load_json_strict(args.needs_json.encode(), label="gate dependencies"), jobs, event=event)
        reports = read_reports(args.reports_dir, source_commit=source, run_id=run_id, jobs=jobs, event=event)
        counts = validate(reports, event=event)
        message = "Required CI passed: " + ", ".join(f"{name}={value}" for name, value in counts.items())
        result = 0
    except (GateError, ContractError, ValueError, OSError) as exc:
        message = f"Required CI failed: {exc}"
        result = 1
    print(message)
    write_summary(os.environ.get("GITHUB_STEP_SUMMARY"), jobs=jobs, reports=reports, message=message, specs=specs, actual_jobs=actual_jobs)
    return result


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.ci_gate import main as package_main
    raise SystemExit(package_main())
