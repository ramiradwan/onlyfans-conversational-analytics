"""The thread that keeps the analysis rows at the committed state of the messages."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import logging
import sqlite3
from threading import Event, Thread
from time import monotonic, perf_counter
from typing import Any

from app.analytics.message_analysis.follow import MessageAnalysisWorker
from app.analytics.message_analysis.read import message_analysis_follows
from app.analytics.message_analysis.rows import MessageAnalyzer
from app.persistence.database import LocalSQLite

logger = logging.getLogger(__name__)

# The longest wait without a commit. Rows are removed a minute before they expire, so this has to be shorter.
IDLE_SECONDS = 30.0
UNADMITTED_SECONDS = 5.0
CHECKPOINT_GROUPS = 16
# How long a group waits for another writer of the analytics file. Closing waits for this at most.
BUSY_MILLISECONDS = 500
REFUSED_SECONDS = 0.1
FOLLOWS_SECONDS = 0.05


class MessageAnalysisFollower:
    """Follow the messages while ``enabled``. Otherwise remove what an earlier run has left, and end."""

    def __init__(self, messages: LocalSQLite, projections: Any, admitted: Callable[[str], bool],
                 clock: Callable[[], datetime], *, enabled: bool) -> None:
        self._messages, self._projections, self._admitted, self._clock, self._enabled = messages, projections, admitted, clock, enabled
        self._wake, self._stopped, self._refused, self._analyze = Event(), Event(), False, False
        self._thread: Thread | None = None

    def start(self, *, analyze: bool = True) -> None:
        """Follow the messages. Rows are only removed until ``analyze`` is given."""
        self._analyze = self._analyze or analyze
        self._wake.set()
        if self._thread is None and not self._stopped.is_set():
            self._thread = Thread(target=self._run, name="message-analysis", daemon=True)
            self._thread.start()

    def close(self, timeout: float) -> bool:
        """End after the current group of work. Return whether the thread has ended."""
        self._stopped.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)
        return self._thread is None or not self._thread.is_alive()

    def follows(self, account: str, timeout: float) -> bool:
        """Whether what is committed now has reached the rows. Wait for it, but not longer than this."""
        until = monotonic() + timeout
        while True:
            rows = self._projections.database
            if rows is not None and message_analysis_follows(rows, self._messages, account):
                return True
            if monotonic() + FOLLOWS_SECONDS > until or self._stopped.wait(FOLLOWS_SECONDS):
                return False

    def _may_analyze(self, account: str) -> bool:
        admitted = self._analyze and self._admitted(account)
        self._refused = self._refused or not admitted
        return admitted

    def _run(self) -> None:
        delay = 1.0
        with self._messages.observe_commits(self._wake.set):
            while not self._stopped.is_set():
                rows = self._projections.database
                if rows is None:
                    # The app opens and, if necessary, replaces the analytics file.
                    self._stopped.wait(1.0)
                    continue
                try:
                    with self._messages.update_connections(), rows.update_connections():
                        if self._work(rows):
                            return
                    delay = 1.0
                except Exception as error:
                    if self._stopped.is_set():
                        continue
                    logger.warning("message_analysis_interrupted error=%s", type(error).__name__)
                    self._stopped.wait(delay)
                    delay = min(delay * 2, 60.0)

    def _work(self, rows: LocalSQLite) -> bool:
        """Work on this file until it is replaced. Return True when nothing will be left to do."""
        worker = MessageAnalysisWorker(self._messages, rows, MessageAnalyzer(), self._may_analyze, self._clock)
        groups, prepared = 0, False
        while not self._stopped.is_set() and self._projections.database is rows:
            self._wake.clear()
            self._refused = False
            began = perf_counter()
            try:
                if not prepared:
                    self._prepare(rows)
                    prepared = True
                group = worker.step() if self._enabled else worker.leave()
            except Exception as error:
                if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                    raise
                # Another writer holds the file. Nothing was written, and this worker still knows how far it has come.
                # A connection is closed after a failure, so the next ones need their settings again.
                prepared = False
                self._stopped.wait(REFUSED_SECONDS)
                continue
            groups += group is not None
            if groups and (group is None or groups >= CHECKPOINT_GROUPS):
                with rows.read() as db:
                    db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                groups = 0
            if group is None:
                if not self._enabled:
                    return True
                self._pause(UNADMITTED_SECONDS if self._refused else IDLE_SECONDS)
            elif group.can_rest:
                self._pause(perf_counter() - began)
        return False

    def _prepare(self, rows: LocalSQLite) -> None:
        with rows.read() as db:
            db.execute(f"PRAGMA busy_timeout={BUSY_MILLISECONDS}")
        for database in (self._messages, rows):
            with database.read() as db:
                # Closing doesn't wait for the end of a long statement.
                db.set_progress_handler(self._stopped.is_set, 100_000)

    def _pause(self, seconds: float) -> None:
        """Wait for the next commit of the messages, but not longer than this."""
        if not self._stopped.is_set():
            self._wake.wait(seconds)
