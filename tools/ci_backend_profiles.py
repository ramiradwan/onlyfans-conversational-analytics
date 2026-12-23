"""Run the required backend-fast profiles in separate pytest processes."""

import argparse
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.ci_gate import SPECS


def invocations(output, work):
    for lane, spec in SPECS.items():
        if spec.job != "backend-fast" or not spec.selection_profile:
            continue
        report = output / lane
        temp = work / lane
        environment = dict(os.environ, CI_TEST_LANE=lane, CI_REPORT_DIR=str(report),
                           TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
                           HYPOTHESIS_STORAGE_DIRECTORY=str(temp / "hypothesis"))
        environment.pop("PYTEST_ADDOPTS", None)
        environment.pop("HYPOTHESIS_PROFILE", None)
        environment.pop("GITHUB_STEP_SUMMARY", None)
        if spec.profile:
            environment["HYPOTHESIS_PROFILE"] = spec.profile
        command = [sys.executable, "-m", "pytest", "--override-ini=addopts=", "-p", "tools.ci_pytest",
                   "--durations=50", "--durations-min=0.25", f"--junitxml={report / 'junit.xml'}",
                   f"--ci-profile={spec.selection_profile}", f"--basetemp={temp / 'pytest'}", *spec.selectors, "-vv"]
        if not spec.profile.startswith("agent_"):
            command.append("--hypothesis-show-statistics")
        yield lane, report, command, environment


def run_profile(lane, report, command, environment):
    report.mkdir(parents=True, exist_ok=True)
    Path(environment["TEMP"]).mkdir(parents=True, exist_ok=True)
    log = report / "profile.log"
    with log.open("wb") as stream:
        code = subprocess.run(command, cwd=ROOT, env=environment, stdout=stream, stderr=subprocess.STDOUT).returncode
    print(f"{lane}: exit {code}", flush=True)
    if code:
        print(log.read_text(encoding="utf-8", errors="replace"), flush=True)
    return code


def run_profiles(output, *, workers=4):
    with tempfile.TemporaryDirectory(prefix="ci-profiles-") as temp, ThreadPoolExecutor(max_workers=workers) as pool:
        commands = list(invocations(output.resolve(), Path(temp)))
        jobs = [pool.submit(run_profile, *command) for command in commands]
        results = [job.result() for job in jobs]
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            for _, report, _, _ in commands:
                path = report / "summary.md"
                if path.is_file():
                    stream.write(path.read_text(encoding="utf-8") + "\n")
    return next((code for code in results if code), 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    raise SystemExit(run_profiles(parser.parse_args().output_dir))
