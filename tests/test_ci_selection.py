"""Counterexamples for loss of CI ownership and local/hosted selector drift."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import ci_selection as selection
from tools import test_backend as runner

pytestmark = pytest.mark.ci_tier("fast")


def manifest():
    return {"schema_version": 1, "assignment_basis": {"status": "provisional_unmeasured"},
            "integration_shards": {"tests/test_storage.py": 1, "tests/test_other.py": 2},
            "windows_contracts": {"platform": [], "analytics": [
                {"selector": "tests/test_storage.py::test_restart", "reason": "File reopening on Windows"}]},
            "stateful_profiles": {"tier_b_general": {"hypothesis_profile": "tier_b_general", "selectors": [
                "tests/test_generated.py::TestPersistentGeneral"]},
                "analytics_oracle_falsifiers": {"hypothesis_profile": None, "selectors": [
                    "tests/test_generated.py::test_oracle"]}}}


class Item:
    def __init__(self, nodeid, *scopes):
        self.nodeid = nodeid
        self.scopes = [SimpleNamespace(own_markers=list(scope)) for scope in scopes]

    def iter_markers(self):
        return (mark for owner in reversed(self.scopes) for mark in owner.own_markers)

    def get_closest_marker(self, name):
        return next((mark for mark in self.iter_markers() if mark.name == name), None)

    def listchain(self):
        return self.scopes


def mark(name, *args):
    return getattr(pytest.mark, name)(*args).mark if args else getattr(pytest.mark, name).mark


def test_required_large_case_cannot_be_demoted_to_scale():
    item = Item("tests/test_storage.py::test_large_bounded_read", [mark("ci_tier", "scale")])
    with pytest.raises(selection.SelectionError, match="moving an existing default test"):
        selection.describe_item(item, manifest())


def test_nearest_tier_overrides_module_but_never_overrides_frozen_legacy_scope():
    item = Item("tests/test_storage.py::test_qualification", [mark("ci_tier", "integration")],
                [mark("ci_tier", "scale"), mark("slow")])
    result = selection.describe_item(item, manifest())
    assert result["tier"] == "scale"
    assert not result["legacy_linux"] and not result["legacy_windows"]
    assert selection.select_item(result, "scale")
    assert not selection.select_item(result, "integration", shard=1)


@pytest.mark.parametrize("marks,error", [([], "declare exactly one"),
    ([mark("ci_tier", "fast"), mark("ci_tier", "integration")], "conflicting")])
def test_missing_or_conflicting_declarations_fail_collection(marks, error):
    with pytest.raises(selection.SelectionError, match=error):
        selection.describe_item(Item("tests/test_storage.py::test_new", marks), manifest())


def test_new_integration_file_cannot_silently_land_in_fast_lane():
    with pytest.raises(selection.SelectionError, match="unassigned integration"):
        selection.describe_item(Item("tests/test_new.py::test_work", [mark("ci_tier", "integration")]), manifest())


def test_windows_native_case_needs_positive_contract_and_keeps_platform_obligation():
    item = Item("tests/test_storage.py::test_restart", [mark("ci_tier", "integration"), mark("windows_compat")])
    metadata = selection.describe_item(item, manifest())
    assert selection.select_item(metadata, "windows-analytics")
    assert selection.select_item(metadata, "integration", shard=1)
    assert not selection.select_item(metadata, "integration", shard=2)
    changed = manifest()
    changed["windows_contracts"]["analytics"].clear()
    with pytest.raises(selection.SelectionError, match="missing a Windows contract"):
        selection.describe_item(item, changed)


def test_windows_production_does_not_silently_enter_linux_lane():
    item = Item("tests/test_storage.py::test_restart", [mark("ci_tier", "integration"), mark("windows_production")])
    metadata = selection.describe_item(item, manifest())
    assert metadata["legacy_windows"] and not metadata["legacy_linux"]
    assert selection.select_item(metadata, "windows-analytics")
    assert not selection.select_item(metadata, "integration")


def test_selectors_match_parameterized_cases_without_similar_name_collisions():
    assert selection.matches("tests/test_storage.py::test_restart[sqlite]", "tests/test_storage.py::test_restart")
    assert not selection.matches("tests/test_storage.py::test_restart_without_write", "tests/test_storage.py::test_restart")


def test_parameter_byte_escapes_remain_exact_while_path_separators_normalize():
    metadata = selection.describe_item(Item(r"tests\test_storage.py::test_bytes[\xff]", [mark("ci_tier", "integration")]), manifest())
    assert metadata["nodeid"] == r"tests/test_storage.py::test_bytes[\xff]"


def test_checked_in_windows_contract_keeps_platform_dependent_parameter_identities():
    real = selection.load_manifest(runner.ROOT)
    cases = {
        "tests/test_grant_verifier.py::test_grant_profile_vectors_match_expected_outcomes":
            ("creator_account_binding/valid-current", r"creator_account_binding\valid-current"),
        "tests/test_engineering_attestation.py::test_zip_reader_rejects_unsafe_duplicate_encrypted_and_symlink_entries":
            (r"PK\x01\x02\x14\x03", r"PK\x01\x02\x14\x00"),
    }
    for selector, platform_ids in cases.items():
        for parameter_id in platform_ids:
            nodeid = f"{selector}[{parameter_id}]"
            item = Item(nodeid, [mark("ci_tier", "fast")], [mark("windows_compat")])
            metadata = selection.describe_item(item, real)
            assert metadata["nodeid"] == nodeid
            assert selection.select_item(metadata, "windows-platform")
            assert selection.select_item(metadata, "fast")
        weakened = json.loads(json.dumps(real))
        weakened["windows_contracts"]["platform"] = [
            entry for entry in weakened["windows_contracts"]["platform"]
            if entry["selector"] != selector
        ]
        with pytest.raises(selection.SelectionError, match="missing a Windows contract"):
            selection.describe_item(item, weakened)


def test_stateful_profile_remains_an_explicit_obligation():
    item = Item("tests/test_generated.py::TestPersistentGeneral::runTest", [
        mark("ci_tier", "stateful"), mark("stateful_tier_b")])
    metadata = selection.describe_item(item, manifest())
    assert metadata["stateful_profiles"] == ["tier_b_general"]
    assert not metadata["legacy_default"]
    assert selection.select_item(metadata, "stateful", profile="tier_b_general")
    with pytest.raises(selection.SelectionError, match="requires --profile"):
        selection.select_item(metadata, "stateful")


def test_manifest_update_preserves_existing_assignments_and_only_assigns_new_files():
    before = manifest()
    files = {"tests/test_storage.py": 2, "tests/test_other.py": 20, "tests/test_new.py": 6}
    after = runner.updated_manifest(before, files)
    assert after["integration_shards"]["tests/test_storage.py"] == 1
    assert after["integration_shards"]["tests/test_other.py"] == 2
    assert after["integration_shards"]["tests/test_new.py"] == 3
    assert runner.updated_manifest(after, files) == after
    assert before == manifest()


def test_rebalance_requires_complete_measured_timings_and_is_deterministic():
    files = {"tests/test_storage.py": 2, "tests/test_other.py": 20}
    with pytest.raises(selection.SelectionError, match="every integration file"):
        runner.updated_manifest(manifest(), files, timings={"tests/test_storage.py": 8}, rebalance=True)
    timings = {"tests/test_storage.py": 10.0, "tests/test_other.py": 50.0}
    result = runner.updated_manifest(manifest(), files, timings=timings, rebalance=True)
    assert result["integration_shards"] == {"tests/test_other.py": 1, "tests/test_storage.py": 2}
    assert result["assignment_basis"]["status"] == "measured"


def test_runner_uses_exact_profile_and_only_collects_its_declared_targets(monkeypatch):
    monkeypatch.setenv("HYPOTHESIS_PROFILE", "unrelated_profile")
    args = runner.parser().parse_args(["stateful", "--profile", "tier_b_general"])
    command, environment = runner.build_command(args, ["-x"], manifest())
    assert environment["HYPOTHESIS_PROFILE"] == "tier_b_general"
    assert "tests/test_generated.py::TestPersistentGeneral" in command
    assert command[-1] == "-x"
    assert "--override-ini=addopts=" in command
    assert command[command.index("--ci-profile") + 1] == "tier_b_general"
    args.profile = "analytics_oracle_falsifiers"
    _, environment = runner.build_command(args, [], manifest())
    assert "HYPOTHESIS_PROFILE" not in environment


def test_runner_list_is_collection_only_and_workflow_alias_uses_same_selector():
    args = runner.parser().parse_args(["list", "integration", "--shard", "3"])
    listed, _ = runner.build_command(args, [], manifest())
    args = runner.parser().parse_args(["--lane", "analytics-integration", "--shard", "3"])
    executed, _ = runner.build_command(args, [], manifest())
    assert listed[:-2] == executed
    assert listed[-2:] == ["--collect-only", "-q"]
    args = runner.parser().parse_args(["integration", "--shard", "3", "--list"])
    aliased, _ = runner.build_command(args, [], manifest())
    assert aliased == listed


@pytest.mark.parametrize("shard", [1, 2, 3])
def test_windows_platform_shard_cli_preserves_full_collection_and_report_identity(shard, monkeypatch):
    monkeypatch.delenv("CI_TEST_LANE", raising=False)
    args = runner.parser().parse_args(["--lane", "windows-platform-contract", "--shard", str(shard)])
    command, environment = runner.build_command(args, [], manifest())
    assert command[command.index("--ci-lane") + 1] == "windows-platform"
    assert command[command.index("--ci-shard") + 1] == str(shard)
    assert "--ci-validate" in command
    assert environment["CI_TEST_LANE"] == f"windows-platform-contract-{shard}"
    args = runner.parser().parse_args(["list", "windows-platform", "--shard", str(shard)])
    listed, _ = runner.build_command(args, [], manifest())
    assert listed == command + ["--collect-only", "-q"]


def test_windows_platform_partition_keeps_whole_files_and_linux_owners():
    value = manifest()
    value["windows_contracts"]["platform"] = [{"selector": "tests/test_other.py", "reason": "native file lifecycle"}]
    value["windows_platform_shards"] = {"tests/test_other.py": 3}
    items = [Item(f"tests/test_other.py::test_work[{n}]", [mark("ci_tier", "integration")]) for n in range(2)]
    rows = [selection.describe_item(item, value) for item in items]
    assert all(row["shard"] == 2 and row["windows_platform_shard"] == 3 for row in rows)
    assert all(selection.select_item(row, "integration", shard=2) for row in rows)
    assert all(selection.select_item(row, "windows-platform", shard=3) for row in rows)
    assert not any(selection.select_item(row, "windows-platform", shard=n) for row in rows for n in (1, 2))
    assert all(selection.select_item(row, "windows-platform") for row in rows)
    rows[0]["windows_platform_shard"] = None
    with pytest.raises(selection.SelectionError, match="missing its shard"):
        selection.select_item(rows[0], "windows-platform", shard=1)


@pytest.mark.parametrize("owners", [{}, {"tests/test_other.py": 4}, {"tests/test_other.py": True},
                                   {"tests/test_other.py": 1, "tests/test_stale.py": 2}])
def test_windows_platform_manifest_rejects_incomplete_or_invalid_file_owners(tmp_path, owners):
    value = manifest()
    value["windows_contracts"]["platform"] = [{"selector": "tests/test_other.py", "reason": "native lifecycle"}]
    value["windows_platform_shards"] = owners
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(selection.SelectionError, match="Every Windows platform contract file"):
        selection.load_manifest(tmp_path, path)


@pytest.mark.parametrize("lane,shard", [("windows-platform", 4), ("windows-analytics", 1), ("fast", 1)])
def test_windows_shards_reject_invalid_lane_and_shard_combinations(lane, shard):
    args = runner.parser().parse_args([lane, "--shard", str(shard)])
    with pytest.raises(selection.SelectionError):
        runner.build_command(args, [], manifest())
    with pytest.raises(selection.SelectionError):
        selection.select_item({}, lane, shard=shard)


def test_runner_targeted_profile_reproduction_does_not_union_all_profile_targets():
    args = runner.parser().parse_args(["stateful", "--profile", "tier_b_general"])
    target = "tests/test_generated.py::TestPersistentGeneral::runTest"
    command, _ = runner.build_command(args, [target, "-vv"], manifest())
    assert target in command
    assert "tests/test_generated.py::TestPersistentGeneral" not in command


def test_runner_clears_inherited_profile_for_normal_lanes(monkeypatch):
    monkeypatch.setenv("HYPOTHESIS_PROFILE", "tier_b_general")
    args = runner.parser().parse_args(["fast"])
    _, environment = runner.build_command(args, [], manifest())
    assert "HYPOTHESIS_PROFILE" not in environment


def test_prerequisite_errors_give_exact_bootstrap_commands_without_building(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda _: None)
    errors = runner.prerequisite_errors("fast", None, [], root=tmp_path)
    assert any("npm run build --prefix frontend" in error for error in errors)
    assert any("npm run build --prefix extension" in error for error in errors)
    assert any("Node.js 22" in error for error in errors)
    assert runner.prerequisite_errors("fast", None, ["tests/test_pure.py"], root=tmp_path) == []
    assert any("npm ci --prefix extension" in error for error in runner.prerequisite_errors(
        "stateful", "agent_tier_a_general", [], root=tmp_path))
    assert any("OpenSSL" in error for error in errors)
    assert not any("OpenSSL" in error for error in runner.prerequisite_errors(
        "fast", None, [], root=tmp_path, execute=False))


def test_report_timings_include_setup_teardown_and_ignore_other_platforms(tmp_path):
    for number, (platform, durations, selection_profile, targets, selected) in enumerate([
        ("Linux", [1, 2, 3], "", [], ["tests/test_storage.py::test_restart"]),
        ("Linux", [2, 4, 6], "", [], ["tests/test_storage.py::test_restart"]),
        ("Windows", [100, 200, 300], "", [], ["tests/test_storage.py::test_restart"]),
        ("Linux", [100, 200, 300], "analytics_oracle_falsifiers", [], ["tests/test_storage.py::test_restart"]),
        ("Linux", [100, 200, 300], "", ["tests/test_storage.py::test_restart"], ["tests/test_storage.py::test_restart"]),
        ("Linux", [100, 200, 300], "", [], []),
    ]):
        target = tmp_path / str(number) / "report.json"
        target.parent.mkdir()
        target.write_text(json.dumps({"schema": "ci-test-report/v1", "platform": platform,
            "lane": "analytics-integration-1", "collect_only": False, "exit_code": 0,
            "complete": True, "profile": "", "collection_errors": [], "partial": False,
            "selection_profile": selection_profile, "selection": {"targets": targets},
            "collected": [{"nodeid": "tests/test_storage.py::test_restart", "markers": []}], "selected": selected,
            "reports": [{"nodeid": "tests/test_storage.py::test_restart", "when": phase, "duration": duration}
                        for phase, duration in zip(("setup", "call", "teardown"), durations)]}), encoding="utf-8")
    assert runner.read_timings(tmp_path) == {"tests/test_storage.py": 9}


def test_integration_timings_use_complete_integration_cases_in_mixed_tier_file(tmp_path):
    first, second, fast = [f"tests/test_mixed.py::test_{name}" for name in ("one", "two", "fast")]
    report = {"schema": "ci-test-report/v1", "platform": "Linux", "lane": "analytics-integration-1",
              "collect_only": False, "exit_code": 0, "complete": True, "profile": "",
              "collection_errors": [], "partial": False, "selection": {"targets": ["tests"]},
              "collected": [{"nodeid": nodeid, "markers": [], "tier": tier}
                            for nodeid, tier in [(first, "integration"), (second, "integration"), (fast, "fast")]],
              "selected": [first, second], "reports": [
                  {"nodeid": nodeid, "when": "call", "duration": 3} for nodeid in (first, second)]}
    report["reports"].append({"nodeid": first, "when": "call", "duration": 2, "subtest": {"index": 1}})
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    assert runner.read_timings(path) == {"tests/test_mixed.py": 6}
    report["selected"].remove(second)
    path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(selection.SelectionError, match="No successful Linux"):
        runner.read_timings(path)


def test_streamed_log_keeps_failure_output_and_exit_code(tmp_path, capsys):
    import os
    import sys
    environment = os.environ.copy()
    environment.pop("PYTHONIOENCODING", None)
    environment["PYTHONUTF8"] = "0"
    # A subprocess inside pytest must retain normal locale decoding. Forcing
    # only PYTHONIOENCODING changes its writer to UTF-8 and breaks this on
    # Windows cp1252 (the real Import Linter regression returned stdout=None).
    source = ("import subprocess,sys; "
              "result=subprocess.run([sys.executable,'-c','print(chr(233))'],capture_output=True,text=True,check=True); "
              "assert result.stdout.strip()==chr(233),repr(result.stdout); "
              "print('failure context '+chr(233)); sys.exit(3)")
    status = runner.run_streaming([sys.executable, "-c", source], environment, tmp_path)
    assert status == 3
    assert "failure context \u00e9" in capsys.readouterr().out
    assert "failure context \u00e9" in (tmp_path / "run.log").read_text(encoding="utf-8")


def test_full_validation_detects_stale_selectors_but_local_narrowing_is_supported():
    value = manifest()
    value["integration_shards"] = {"tests/test_storage.py": 1}
    metadata = selection.describe_item(Item("tests/test_storage.py::test_restart", [mark("ci_tier", "integration")]), value)
    selection.validate_inventory([metadata], value)
    with pytest.raises(selection.SelectionError, match="Stale stateful"):
        selection.validate_inventory([metadata], value, complete=True)


def test_checked_in_manifest_assignments_match_explicit_module_declarations():
    real = selection.load_manifest(runner.ROOT)
    assert set(runner.integration_files(runner.ROOT)) == set(real["integration_shards"])


def test_local_parallel_command_selects_scheduler_and_separates_serial(tmp_path):
    from tools import test_backend_parallel as parallel
    from types import SimpleNamespace

    args = SimpleNamespace(workers=3, dist="load")
    command = parallel.build_command(tmp_path, args, serial=False)
    assert command[command.index("-n") + 1] == "3"
    assert "--dist=load" in command
    assert "--maxschedchunk=1" in command
    assert command[command.index("-m", 3) + 1] == parallel.EXPRESSION + " and not serial"
    command = parallel.build_command(tmp_path, args, serial=True)
    assert command[command.index("-n") + 1] == "0"
    assert command[command.index("-m", 3) + 1] == parallel.EXPRESSION + " and serial"
    assert all(option in command for option in parallel.EXCLUSIONS)
    args.dist = "loadfile"
    assert "--dist=loadfile" in parallel.build_command(tmp_path, args, serial=False)


def test_local_parallel_junit_preserves_subtests_and_teardown_errors(tmp_path):
    from tools import test_backend_parallel as parallel
    import xml.etree.ElementTree as ET

    first = tmp_path / "first.xml"
    first.write_text('<testsuites><testsuite tests="3" failures="1" errors="1" skipped="0" time="2">'
                     '<testcase classname="tests.test_one.TestGroup" name="test_case[a.b]" time="1"/>'
                     '<testcase classname="tests.test_one.TestGroup" name="test_case[a.b]" time="0"><error/></testcase>'
                     '<testcase classname="tests.test_one" name="test_child (x=1)" time="1"><failure/></testcase>'
                     '</testsuite></testsuites>', encoding="utf-8")
    output = tmp_path / "merged.xml"
    parallel.merge_junit([first], output, 3.5)
    outcomes = parallel.junit_outcomes(output)
    assert outcomes["tests/test_one.py::TestGroup::test_case[a.b]"] == "error"
    assert outcomes["tests/test_one.py::test_child (x=1)"] == "failure"
    assert parallel.junit_nodeid(ET.Element(
        "testcase", classname="tests.test_one.TimingChecks", name="test_clock")) == "tests/test_one.py::TimingChecks::test_clock"
    assert len(list(ET.parse(output).iter("testcase"))) == 3
    assert ET.parse(output).getroot().get("time") == "3.5"
    with pytest.raises(ValueError, match="Missing JUnit"):
        parallel.merge_junit([tmp_path / "missing.xml"], output, 1)


def test_local_parallel_worker_environment_is_disjoint_and_does_not_mutate_parent(tmp_path):
    from tools import test_backend_parallel as parallel
    import os

    before = dict(os.environ)
    a = parallel.worker_environment(tmp_path / "a", 0, 20000, 128)
    b = parallel.worker_environment(tmp_path / "b", 1, 20000, 128)
    assert a["TEMP"] == a["TMP"] != b["TEMP"]
    assert int(a["LOCAL_BACKEND_PORT_END"]) < int(b["LOCAL_BACKEND_PORT_START"])
    assert a["PYTHONDONTWRITEBYTECODE"] == "1"
    assert dict(os.environ) == before
    with pytest.raises(ValueError, match="port"):
        parallel.worker_environment(tmp_path / "bad", 1000, 65000, 128)


@pytest.mark.parametrize("autoload", ["0", "1"])
@pytest.mark.parametrize("dist", ["load", "worksteal"])
def test_local_parallel_executes_every_node_and_waits_for_serial(tmp_path, monkeypatch, autoload, dist):
    from tools import test_backend_parallel as parallel
    import json

    (tmp_path / "app").mkdir()
    (tmp_path / "app/__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n ci_tier(name): owner\n serial: exclusive\n", encoding="utf-8")
    source = '''import os, time
from pathlib import Path
import pytest
pytestmark = pytest.mark.ci_tier("fast")
@pytest.mark.parametrize("case", range(4))
def test_parallel(tmp_path, unused_tcp_port, case):
    assert Path(os.environ["TEMP"]).is_dir()
    assert int(os.environ["LOCAL_BACKEND_PORT_START"]) <= unused_tcp_port <= int(os.environ["LOCAL_BACKEND_PORT_END"])
    Path("worker-" + os.environ["PYTEST_XDIST_WORKER"]).touch()
    active = Path("active-" + str(os.getpid()) + "-" + str(case))
    active.touch()
    time.sleep(0.4)
    active.unlink()
@pytest.mark.serial
def test_serial():
    assert not list(Path(".").glob("active-*"))
'''
    for name in ("test_a.py", "test_b.py"):
        (tmp_path / name).write_text(source, encoding="utf-8")
    if autoload == "1":
        monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    else:
        monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    status = parallel.main(["--workers", "2", "--dist", dist, "--work-dir", str(tmp_path / "work")], root=tmp_path)
    assert status == 0
    summary = json.loads((tmp_path / "work/summary.json").read_text(encoding="utf-8"))
    assert summary["selected"] == 10
    assert summary["missing"] == summary["unexpected"] == []
    assert len(parallel.junit_outcomes(tmp_path / "work/junit.xml")) == 10
    assert len(list(tmp_path.glob("worker-*"))) == 2


def test_lane_worker_count_comes_from_option_or_ci_environment(monkeypatch):
    def count(*argv):
        return runner.worker_count(runner.parser().parse_args(list(argv)))

    monkeypatch.delenv("CI_PYTEST_WORKERS", raising=False)
    assert count("windows-full-regression", "--shard", "1") == 0
    monkeypatch.setenv("CI_PYTEST_WORKERS", "4")
    assert count("windows-full-regression", "--shard", "1") == 4
    assert count("fast", "--workers", "2") == 2
    assert count("fast", "--workers", "0") == 0
    # One process keeps generated-state profiles, scale timing and listings unchanged.
    assert count("stateful", "--profile", "tier_a_general") == count("scale") == count("list", "fast") == 0
    with pytest.raises(selection.SelectionError, match="stateful and scale"):
        count("scale", "--workers", "2")
    for value in ("-1", "many"):
        monkeypatch.setenv("CI_PYTEST_WORKERS", value)
        with pytest.raises(selection.SelectionError, match="non-negative"):
            count("fast")


def test_lane_scheduler_comes_from_option_or_ci_environment_and_is_closed(monkeypatch):
    def scheduler(workers, *argv):
        return runner.lane_scheduler(runner.parser().parse_args(list(argv)), workers)

    monkeypatch.delenv("CI_PYTEST_DIST", raising=False)
    assert scheduler(4, "windows-full-regression", "--shard", "1") == "load"
    assert scheduler(0, "fast") == "load"
    monkeypatch.setenv("CI_PYTEST_DIST", "")
    assert scheduler(4, "fast") == "load"
    monkeypatch.setenv("CI_PYTEST_DIST", "worksteal")
    assert scheduler(4, "windows-full-regression", "--shard", "2") == "worksteal"
    assert scheduler(4, "fast", "--dist", "load") == "load"
    for value in ("loadfile", "each", "Worksteal"):
        monkeypatch.setenv("CI_PYTEST_DIST", value)
        with pytest.raises(selection.SelectionError, match="load, worksteal"):
            scheduler(4, "fast")
    monkeypatch.delenv("CI_PYTEST_DIST")
    with pytest.raises(selection.SelectionError, match="load, worksteal"):
        scheduler(4, "fast", "--dist", "loadscope")
    with pytest.raises(selection.SelectionError, match="parallel workers"):
        scheduler(0, "fast", "--dist", "worksteal")


def test_local_parallel_rejects_incomplete_worker_evidence():
    from tools import test_backend_parallel as parallel

    with pytest.raises(ValueError, match="selection"):
        parallel.validate_execution(["a::test_one"], [{"selected": [], "reports": [], "complete": True}])
    with pytest.raises(ValueError, match="executed"):
        parallel.validate_execution(["a::test_one"], [{"selected": ["a::test_one"], "reports": [], "complete": True}])


def test_scale_shards_keep_report_maintenance_together_and_include_new_cases(monkeypatch):
    monkeypatch.delenv("CI_TEST_LANE", raising=False)
    cases = [Item(f"tests/test_{name}.py::test_large", [mark("ci_tier", "scale"), mark("slow")])
             for name in ("report_maintenance", "new", "retention_cost")]
    assert selection.select_items(cases, manifest(), "scale")[0] == cases
    for shard, expected in ((1, cases[:1]), (2, cases[1:])):
        assert selection.select_items(cases, manifest(), "scale", shard=shard)[0] == expected
        args = runner.parser().parse_args(["scale", "--shard", str(shard)])
        command, environment = runner.build_command(args, [], manifest())
        assert command[command.index("--ci-shard") + 1] == str(shard)
        assert environment["CI_TEST_LANE"] == f"analytics-scale-qualification-{shard}"
        assert runner.worker_count(args) == 0
    with pytest.raises(selection.SelectionError):
        runner.build_command(runner.parser().parse_args(["scale", "--shard", "3"]), [], manifest())
