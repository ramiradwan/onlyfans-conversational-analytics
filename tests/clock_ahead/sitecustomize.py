"""Start this interpreter on a wall clock moved ahead by CI_CLOCK_AHEAD_DAYS days.

Python imports ``sitecustomize`` from ``PYTHONPATH`` at startup. ``tests/conftest.py`` puts this directory
there for a clock-ahead run, so pytest-xdist workers and the Python child processes of tests read the
same moved clock as the test process. An interpreter that ignores ``PYTHONPATH``, that finds another
``sitecustomize`` first, or that has no time-machine installed, keeps the real clock.
"""

import os


def start():
    """Move the clock once in this process. Return the number of days it is ahead."""
    days = int(os.environ.get("CI_CLOCK_AHEAD_DAYS") or 0)
    if days <= 0:
        return 0
    try:
        import time_machine
    except ImportError:
        return 0
    if not time_machine.escape_hatch.is_travelling():
        import datetime

        # time_machine is also a pytest plugin, and this import comes before pytest can rewrite the plugin's
        # assertions. The marker keeps a pytest that starts later from warning about that.
        time_machine.__doc__ = f"{time_machine.__doc__ or ''}\nPYTEST_DONT_REWRITE"
        time_machine.travel(datetime.timedelta(days=days), tick=True).start()
    return days


try:
    start()
except (ValueError, OverflowError):
    # tests/conftest.py rejects a malformed or oversized value. A child process only keeps the real clock.
    pass
