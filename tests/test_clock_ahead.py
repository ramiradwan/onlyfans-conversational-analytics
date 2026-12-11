"""A clock-ahead run must move the clock wherever a test reads it, and must fail a test that depends on the date."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tools import test_backend as runner

pytestmark = pytest.mark.ci_tier("fast")

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "tests" / "clock_ahead"
DAY = 86400
OWN_CLOCK_TEST = "tests/test_clock_ahead.py::test_this_process_reads_the_clock_its_run_asked_for"
# SQLite's own clock stays on the real time in a clock-ahead run, so product SQL takes time as a parameter.
# SQLite reads its clock for the time value 'now', for a date function without a time value and for CURRENT_*.
SQL_CLOCK = re.compile(r"""(['"])now\1"""
                       r"""|(?<![.\w])(?:date|time|datetime|julianday|unixepoch)\s*\(\s*\)"""
                       r"""|(?<![.\w])strftime\s*\(\s*(['"])[^'"]*\2\s*\)""", re.IGNORECASE)
SQL_CLOCK_KEYWORD = r"\bCURRENT_(?:TIMESTAMP|DATE|TIME)\b"
# One migration stamps the rows it cancels. Nothing compares that value with an instant from Python.
SQL_CLOCK_READS = {
    "app/persistence/sql/0005_analytics_projection_writer_capability.sql": ["strftime('%Y-%m-%dT%H:%M:%fZ','now')"],
}
# A nested run takes neither the clock, the report folder, the plugins nor the worker identity of this run.
NOT_INHERITED = ("CI_CLOCK_AHEAD_DAYS", "CI_CLOCK_AHEAD_MIN_DAYS", "CI_REPORT_DIR", "PYTEST_PLUGINS",
                 "PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "PYTEST_XDIST_TESTRUNUID")


def environment(days=None, *, site=True, minimum=None):
    """Describe an ordinary or a clock-ahead child process, whichever kind of run this process belongs to."""
    paths = [value for value in os.environ.get("PYTHONPATH", "").split(os.pathsep) if value and Path(value) != SITE]
    if days is not None and site:
        paths.insert(0, str(SITE))
    result = dict(os.environ, PYTEST_ADDOPTS="", PYTHONPATH=os.pathsep.join(paths))
    for name in NOT_INHERITED:
        result.pop(name, None)
    if days is not None:
        result["CI_CLOCK_AHEAD_DAYS"] = str(days)
    if minimum is not None:
        result["CI_CLOCK_AHEAD_MIN_DAYS"] = str(minimum)
    return result


def child_clock(days=None):
    result = subprocess.run([sys.executable, "-c", "import time; print(time.time())"], env=environment(days),
                            capture_output=True, text=True, check=True, timeout=60)
    return float(result.stdout)


def run_pytest(directory, days, *arguments, site=True, minimum=None):
    return subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *arguments], cwd=directory,
                          env=environment(days, site=site, minimum=minimum), capture_output=True, text=True,
                          timeout=120)


def sql_clock_reads(text, suffix):
    """Return the lines of a source text that read SQLite's own clock."""
    # Python names such as current_time are not the SQL keyword, so only a SQL file matches it in any case.
    keyword = re.compile(SQL_CLOCK_KEYWORD, re.IGNORECASE if suffix == ".sql" else 0)
    return sorted({text[text.rfind("\n", 0, match.start()) + 1:].split("\n", 1)[0].strip()
                   for pattern in (SQL_CLOCK, keyword) for match in pattern.finditer(text)})


def require_clock_library():
    assert importlib.util.find_spec("time_machine"), "clock-ahead runs need time-machine from requirements-dev.txt"


def test_python_child_processes_start_on_the_moved_clock():
    require_clock_library()
    real = child_clock()
    assert abs(child_clock(37) - real - 37 * DAY) < 60
    assert abs(child_clock(0) - real) < 60


def test_this_process_reads_the_clock_its_run_asked_for():
    days = int(os.environ.get("CI_CLOCK_AHEAD_DAYS") or 0)
    assert abs(time.time() - child_clock() - days * DAY) < 60
    assert abs(datetime.now(timezone.utc).timestamp() - child_clock() - days * DAY) < 60
    # A child that inherits the run's environment unchanged, as the children of tests do, reads the same clock.
    inherited = subprocess.run([sys.executable, "-c", "import time; print(time.time())"],
                               capture_output=True, text=True, check=True, timeout=60)
    assert abs(float(inherited.stdout) - time.time()) < 60


def test_the_variable_alone_moves_the_clock_of_a_pytest_run():
    moved = run_pytest(ROOT, 37, OWN_CLOCK_TEST, site=False)
    assert moved.returncode == 0 and "clock: 37 days ahead" in moved.stdout, moved.stdout + moved.stderr
    ordinary = run_pytest(ROOT, None, OWN_CLOCK_TEST)
    assert ordinary.returncode == 0 and "days ahead" not in ordinary.stdout, ordinary.stdout + ordinary.stderr
    for malformed in ("soon", "-1", "36501"):
        refused = run_pytest(ROOT, malformed, OWN_CLOCK_TEST, site=False)
        assert refused.returncode == 4, refused.stdout + refused.stderr
        assert "CI_CLOCK_AHEAD_DAYS must be" in refused.stdout + refused.stderr


def test_a_worker_starts_on_the_moved_clock():
    # A worker imports its plugins before the conftest. The conftest refuses to move a worker's clock itself.
    workers = run_pytest(ROOT, 37, "-n", "1", OWN_CLOCK_TEST, site=False)
    assert workers.returncode == 0 and "1 passed" in workers.stdout, workers.stdout + workers.stderr


def test_a_required_minimum_fails_a_run_whose_clock_is_not_moved():
    moved = run_pytest(ROOT, 37, OWN_CLOCK_TEST, site=False, minimum=1)
    assert moved.returncode == 0, moved.stdout + moved.stderr
    ordinary = run_pytest(ROOT, None, OWN_CLOCK_TEST, minimum=1)
    assert ordinary.returncode == 4, ordinary.stdout + ordinary.stderr
    assert "CI_CLOCK_AHEAD_MIN_DAYS asks for" in ordinary.stdout + ordinary.stderr


def test_a_fixture_that_expires_fails_only_on_the_moved_clock(tmp_path):
    require_clock_library()
    issued = datetime.fromtimestamp(child_clock(), timezone.utc)
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_expiry.py").write_text(
        "from datetime import datetime, timedelta, timezone\n\n"
        f"ISSUED = datetime.fromisoformat({issued.isoformat()!r})\n\n\n"
        "def test_fixture_is_inside_its_window():\n"
        "    assert datetime.now(timezone.utc) < ISSUED + timedelta(days=30), 'the fixture expired'\n",
        encoding="utf-8")
    # Warnings are errors in these runs: starting on the moved clock must not add one.
    for days in (None, 29):
        inside = run_pytest(tmp_path, days, "-W", "error", "test_expiry.py")
        assert inside.returncode == 0, inside.stdout + inside.stderr
    expired = run_pytest(tmp_path, 31, "-W", "error", "test_expiry.py")
    assert expired.returncode == 1, expired.stdout + expired.stderr
    assert "AssertionError: the fixture expired" in expired.stdout and "1 failed" in expired.stdout


def test_product_sql_does_not_read_sqlites_own_clock():
    found = {}
    for path in sorted((ROOT / "app").rglob("*")):
        if path.suffix in {".py", ".sql"}:
            reads = sql_clock_reads(path.read_text(encoding="utf-8"), path.suffix)
            if reads:
                found[path.relative_to(ROOT).as_posix()] = reads
    assert found == SQL_CLOCK_READS
    for statement in ("SELECT datetime('now')", "strftime('%s',\n 'now')", "DEFAULT CURRENT_TIMESTAMP",
                      "WHERE due < unixepoch()", "julianday( )", "SELECT datetime()", "SELECT DATE('NOW', '-1 day')",
                      'time("now")', "strftime('%s')", "datetime(coalesce(?, 'now'))",
                      "execute('SELECT date(?)', ('now',))"):
        assert sql_clock_reads(statement, ".py"), statement
    assert sql_clock_reads("DEFAULT current_timestamp", ".sql")
    for statement in ("julianday(sent_at)", "current_time = now or utc_now()", "started = time.time()",
                      "day = sent_at.date()", "sent_at.strftime('%Y')", "datetime(sent_at, '-1 day')"):
        assert not sql_clock_reads(statement, ".py"), statement


def test_product_code_does_not_read_the_clock_ahead_setting():
    for path in sorted((ROOT / "app").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "CI_CLOCK_AHEAD" not in text and "time_machine" not in text, path.relative_to(ROOT).as_posix()


def test_runner_passes_the_requested_days_to_the_lane(monkeypatch):
    monkeypatch.delenv("CI_CLOCK_AHEAD_DAYS", raising=False)
    _, moved = runner.build_command(runner.parser().parse_args(["fast", "--clock-ahead-days", "400"]), [], {})
    assert moved["CI_CLOCK_AHEAD_DAYS"] == "400"
    _, ordinary = runner.build_command(runner.parser().parse_args(["fast"]), [], {})
    assert "CI_CLOCK_AHEAD_DAYS" not in ordinary
    with pytest.raises(runner.SelectionError, match="clock-ahead-days"):
        runner.build_command(runner.parser().parse_args(["fast", "--clock-ahead-days", "-1"]), [], {})
