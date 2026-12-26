"""Backend test process configuration.

The application defaults to durable SQLite in production.  The shared test
application is deliberately disposable; restart/durability tests construct
explicit temporary SQLite repositories themselves.
"""

from __future__ import annotations

import os
import gc
import runpy
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest


# A clock-ahead run moves the wall clock before any test module is imported. The directory on PYTHONPATH
# starts workers and Python child processes on the same moved clock.
_CLOCK_AHEAD_SITE = Path(__file__).resolve().parent / "clock_ahead"
_CLOCK_AHEAD_LIMIT = 36500


def _clock_ahead_days(name):
    try:
        days = int(os.environ.get(name) or 0)
    except ValueError:
        days = -1
    if not 0 <= days <= _CLOCK_AHEAD_LIMIT:
        raise pytest.UsageError(f"{name} must be a whole number of days from 0 to {_CLOCK_AHEAD_LIMIT}")
    return days


CLOCK_AHEAD_DAYS = _clock_ahead_days("CI_CLOCK_AHEAD_DAYS")
# A run that sets the minimum fails unless each of its pytest processes is that far ahead of a real clock.
CLOCK_AHEAD_MIN_DAYS = _clock_ahead_days("CI_CLOCK_AHEAD_MIN_DAYS")
_CLOCK_MOVED_HERE = False
if CLOCK_AHEAD_DAYS:
    _python_path = [value for value in os.environ.get("PYTHONPATH", "").split(os.pathsep) if value]
    if str(_CLOCK_AHEAD_SITE) not in _python_path:
        os.environ["PYTHONPATH"] = os.pathsep.join([str(_CLOCK_AHEAD_SITE), *_python_path])
    _before = time.time()
    if not runpy.run_path(str(_CLOCK_AHEAD_SITE / "sitecustomize.py"))["start"]():
        raise pytest.UsageError("CI_CLOCK_AHEAD_DAYS needs time-machine from requirements-dev.txt")
    # False in a process that started on the moved clock, as workers and child processes do.
    _CLOCK_MOVED_HERE = time.time() - _before > 43200


os.environ.setdefault("CANONICAL_PERSISTENCE_BACKEND", "memory")
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("WEBSOCKET_AUTH_MODE", "development_stub")
os.environ.setdefault(
    "OFCA_TEST_DATABASE_MASTER_KEY_HEX",
    "4d7d278b49d90e4d747ac36d4f65661ec089df85a8f6f22851a628c880f7a4e2",
)

# Application modules construct some stores while the test collection graph is
# imported. Keep those stores in one isolated process-lifetime directory so a
# test run can never open or modify database files in the source checkout.
_TEST_DATABASE_DIRECTORY = tempfile.TemporaryDirectory(prefix="ofca-tests-")
_TEST_DATABASE_ROOT = Path(_TEST_DATABASE_DIRECTORY.name)
for _environment_name, _filename in (
    ("AUTH_DATABASE_PATH", "auth.sqlite3"),
    ("CANONICAL_DATABASE_PATH", "canonical.sqlite3"),
    ("PROJECTION_DATABASE_PATH", "projections.sqlite3"),
    ("ANALYTICS_PROJECTION_DATABASE_PATH", "analytics-projections.sqlite3"),
):
    os.environ[_environment_name] = str(_TEST_DATABASE_ROOT / _filename)


def _days_ahead_of_a_real_clock():
    """Compare this process's clock with a Python child process that keeps the real one."""
    environment = {name: value for name, value in os.environ.items() if name != "CI_CLOCK_AHEAD_DAYS"}
    real = subprocess.run([sys.executable, "-c", "import time; print(time.time())"], env=environment,
                          capture_output=True, text=True, check=True, timeout=60)
    return (time.time() - float(real.stdout)) / 86400


def pytest_configure(config):
    if _CLOCK_MOVED_HERE and hasattr(config, "workerinput"):
        # A worker imports its plugins before this file, so its interpreter has to start on the moved clock.
        raise pytest.UsageError("a pytest-xdist worker of a clock-ahead run started on the real clock")
    if CLOCK_AHEAD_MIN_DAYS:
        ahead = _days_ahead_of_a_real_clock()
        if ahead < CLOCK_AHEAD_MIN_DAYS - 0.5:
            raise pytest.UsageError(f"CI_CLOCK_AHEAD_MIN_DAYS asks for a clock {CLOCK_AHEAD_MIN_DAYS} days ahead "
                                    f"of a real one, and this clock is {ahead:.1f} days ahead")


def pytest_report_header(config):
    if CLOCK_AHEAD_DAYS:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return f"clock: {CLOCK_AHEAD_DAYS} days ahead, now reads {now}"
    return None


def pytest_collection_finish():
    from tests import kept_connections, loop_writes

    loop_writes.install()
    kept_connections.install()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown():
    from tests import loop_writes

    result = yield
    found = loop_writes.take()
    assert not found, f"{found}\nSee tests/loop_writes.py."
    return result


@pytest.fixture
def _collect_test_resource_cycles():
    """Collect released resource owners before fixture setup."""
    gc.collect()


@pytest.fixture(scope="module")
def text_analysis_authority_setup(tmp_path_factory):
    from tests.test_text_analysis_execution_authority import make_authority_basis

    root = tmp_path_factory.mktemp("analysis-authority")
    auth, _, *basis = make_authority_basis(root)
    path = auth.database.path
    assert not path.with_name(path.name + "-wal").exists()
    return path, tuple(basis)


@pytest.fixture(scope="module")
def analytics_schema(tmp_path_factory):
    from app.analytics.database import ProjectionsDatabase
    from app.persistence.factory import create_canonical_repositories

    root = tmp_path_factory.mktemp("analytics-schema")
    repositories = create_canonical_repositories("sqlite", canonical_path=root / "canonical.sqlite3")
    projection = ProjectionsDatabase(root / "analytics.sqlite3")
    paths = (repositories.database.path, repositories.projection_database.path, projection.path)
    assert all(not path.with_name(path.name + "-wal").exists() for path in paths)
    return paths


@pytest.fixture(scope="module")
def auth_schema(tmp_path_factory):
    from app.persistence.auth import SQLiteAuthenticationStore

    path = tmp_path_factory.mktemp("auth-schema") / "auth.sqlite3"
    SQLiteAuthenticationStore(path)
    assert not path.with_name(path.name + "-wal").exists()
    return path
