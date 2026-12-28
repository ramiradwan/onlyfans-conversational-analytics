"""The thread that keeps the analysis rows at the committed state of the messages."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from functools import cached_property
import logging
import sqlite3
from threading import Event, Thread
from time import monotonic, perf_counter
from typing import Any, TypeVar

from app.analytics.graph_analysis_versions import remove_left_versions
from app.analytics.message_analysis.follow import MessageAnalysisWorker
from app.analytics.message_analysis.position import RESULT_RETENTION, read_heads
from app.analytics.message_analysis.read import (
    MessageAnalysis, MessageAnalysisUnavailable, message_analysis_follows, read_message_analysis, source_snapshot,
)
from app.analytics.message_analysis.rows import MessageAnalyzer, message_day, microseconds
from app.analytics.source_tokens import publication_cut
from app.core.readiness import erasure_due
from app.persistence.database import CanonicalSQLite, LocalSQLite

logger = logging.getLogger(__name__)

# The longest wait without a commit. Rows are removed a minute before they expire, so this has to be shorter.
IDLE_SECONDS = 30.0
UNADMITTED_SECONDS = 5.0
CHECKPOINT_GROUPS = 16
# How long a group waits for another writer of the analytics file. Closing waits for this at most.
BUSY_MILLISECONDS = 500
REFUSED_SECONDS = 0.1
FOLLOWS_SECONDS = 0.05
# How long a reader waits for the changes that were committed before it.
READ_SECONDS = 1.0
# How soon the work goes on after someone has freed space on a full disk.
FULL_SECONDS = 5.0
# The pause after another failure. It doubles until something has succeeded.
FAILED_SECONDS = 1.0
LONGEST_FAILED_SECONDS = 60.0

Answer = TypeVar("Answer")


@dataclass
class Goal:
    """Where the rows of an account have to be for its removals up to this one."""

    removal: int
    revision: int
    reached: bool = False


class MessageAnalysisFollower:
    """Follow the messages and answer from the rows while ``enabled``. Otherwise remove what an earlier run has left, and end."""

    def __init__(self, messages: CanonicalSQLite, projections: Any, admitted: Callable[[str], bool],
                 clock: Callable[[], datetime], *, enabled: bool) -> None:
        self._messages, self._projections, self._admitted, self._clock, self.enabled = messages, projections, admitted, clock, enabled
        self._wake, self._stopped, self._refused, self._analyze = Event(), Event(), False, False
        self._thread: Thread | None = None
        self._disk_full = False
        self._delay = FAILED_SECONDS
        self._goals: dict[str, Goal] = {}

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

    def follows(self, account: str, removal: int, timeout: float) -> bool:
        """Whether the rows have been complete at the revision of the first call for this removal, or at a later one.

        Wait for it, but not longer than this. The erasure worker is told when it happens.
        """
        until, goal = monotonic() + timeout, self._goals.get(account)
        if goal is None or goal.removal != removal:
            with self._messages.read_snapshot() as source:
                head = read_heads(source, account).get(account)
            goal = self._goals[account] = Goal(removal, head.revision if head else 0)
        while not self._reached(account, goal, self._projections.database, self._messages):
            if monotonic() + FOLLOWS_SECONDS > until or self._stopped.wait(FOLLOWS_SECONDS):
                return False
        return True

    @staticmethod
    def _reached(account: str, goal: Goal, rows: LocalSQLite | None, messages: LocalSQLite) -> bool:
        # Later saves put the rows behind again, so the goal remembers that they were there.
        if not goal.reached and rows is not None and message_analysis_follows(rows, messages, account, goal.revision):
            goal.reached = True
            erasure_due.tell()
        return goal.reached

    @property
    def opened(self) -> bool:
        return self._projections.database is not None

    def read(self, account: str, consume: Callable[[MessageAnalysis], Answer], timeout: float = READ_SECONDS) -> Answer:
        """Answer from the rows at the committed state of the messages, without anything that was removed meanwhile.

        Rows that are behind are waited for, but not longer than this.
        """
        until = monotonic() + timeout
        while True:
            try:
                return self._read(account, consume)
            except MessageAnalysisUnavailable as error:
                if error.reason != "behind" or monotonic() + FOLLOWS_SECONDS > until or self._stopped.wait(FOLLOWS_SECONDS):
                    raise

    def _read(self, account: str, consume: Callable[[MessageAnalysis], Answer]) -> Answer:
        with self.snapshot(account) as (state, _):
            return consume(state)

    @contextmanager
    def snapshot(self, account: str, *, verify=None, budget=None):
        """Pin both files for one read and check the removal fence and expiry again on success."""
        rows = self._projections.database
        if rows is None:
            raise MessageAnalysisUnavailable("opening")
        with read_message_analysis(rows, self._messages, account, self._analyzer, expired_at=self._clock() - RESULT_RETENTION,
                                   admitted=self._admitted, budget=budget) as state:
            cut = publication_cut(state.messages, account)
            yield state, cut
        if not self._same_removals(account, cut, verify, budget):
            raise MessageAnalysisUnavailable("behind")
        if state.oldest <= microseconds(self._clock() - RESULT_RETENTION):
            raise MessageAnalysisUnavailable("expired")

    def _same_removals(self, account: str, cut: tuple | None, verify=None, budget=None) -> bool:
        # A removal can have raised its fence while both files still show the old revision.
        if cut is None or self._messages.committing_deletion == account:
            return False
        with source_snapshot(self._messages, budget) as source:
            return publication_cut(source, account) == cut and (verify is None or verify(source))

    def heads(self, account: str, known: dict[str, Any] | None) -> dict[str, Any]:
        """What tells a page that the rows have moved. While they can't answer, the ``known`` state stands, or no marker is told."""
        # Read before the rows, so the days that are told reflect at least this many removals.
        removals = self._messages.deletion_count(account)
        try:
            heads = self.read(account, lambda state: state.heads, 0.0 if known else READ_SECONDS)
        except MessageAnalysisUnavailable:
            heads = known or {}
        else:
            if heads["counting"]:
                heads["counting"]["removals"] = removals
        return dict(heads, disk_full=self._disk_full)

    def days(self, account: str, start: datetime | None, end: datetime | None) -> list[date] | None:
        """The first and the last UTC day of a period with messages that are counted, or will be. None of the rows are read."""
        if self._messages.committing_deletion == account:
            return None
        oldest = self._clock() - RESULT_RETENTION
        start = oldest if start is None else max(start, oldest)
        with self._messages.read_snapshot() as source:
            cut = publication_cut(source, account)
            edges = [message_day(source, account, start, end, order) for order in ("ASC", "DESC")]
        if not self._same_removals(account, cut):
            return None
        return [day for day in edges if day is not None]

    @cached_property
    def _analyzer(self) -> MessageAnalyzer:
        return MessageAnalyzer()

    def _may_analyze(self, account: str) -> bool:
        admitted = self._analyze and self._admitted(account)
        self._refused = self._refused or not admitted
        return admitted

    def _run(self) -> None:
        with self._messages.observe_commits(self._wake.set):
            while not self._stopped.is_set():
                rows = self._projections.database
                if rows is None:
                    # The app opens and, if necessary, replaces the analytics file.
                    self._stopped.wait(1.0)
                    continue
                try:
                    if self._work(rows):
                        return
                except Exception as error:
                    if self._stopped.is_set():
                        continue
                    self._tell_disk_full(rows, (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF == sqlite3.SQLITE_FULL)
                    logger.warning("message_analysis_interrupted error=%s", type(error).__name__)
                    if self._disk_full:
                        self._stopped.wait(FULL_SECONDS)
                        continue
                    pause, self._delay = self._delay, min(self._delay * 2, LONGEST_FAILED_SECONDS)
                    # A commit ends the pause, but commits that follow each other don't make the attempts more frequent.
                    self._stopped.wait(FAILED_SECONDS)
                    self._pause(pause - FAILED_SECONDS)

    def _tell_disk_full(self, rows: LocalSQLite, full: bool) -> None:
        if full != self._disk_full:
            self._disk_full = full
            # Whoever follows the file reads the heads again, and they say it.
            rows.wake_observers()

    def _work(self, rows: LocalSQLite) -> bool:
        """Work on this file until it is replaced. Return True when nothing will be left to do."""
        # Closing doesn't wait for the end of a long statement.
        messages = self._messages.ending_with(self._stopped)
        file = rows.ending_with(self._stopped, busy_timeout_ms=BUSY_MILLISECONDS)
        worker = MessageAnalysisWorker(messages, file, self._analyzer, self._may_analyze, self._clock)
        groups, left = 0, self.enabled
        while not self._stopped.is_set() and self._projections.database is rows:
            self._wake.clear()
            self._refused = False
            began = perf_counter()
            try:
                group = worker.step() if self.enabled else worker.leave()
                if group is None and left:
                    left = remove_left_versions(file, stopped=self._stopped)
                    groups += left
            except Exception as error:
                if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                    raise
                # Another writer holds the file. Nothing was written, and this worker still knows how far it has come.
                self._stopped.wait(REFUSED_SECONDS)
                continue
            self._tell_disk_full(rows, False)
            for account, goal in tuple(self._goals.items()):
                self._reached(account, goal, file, messages)
            self._delay = FAILED_SECONDS
            groups += group is not None
            if groups and (group is None or groups >= CHECKPOINT_GROUPS):
                with file.read() as db:
                    db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                groups = 0
            if group is None:
                if not self.enabled:
                    return True
                self._pause(perf_counter() - began if left else UNADMITTED_SECONDS if self._refused else IDLE_SECONDS)
            elif group.can_rest:
                self._pause(perf_counter() - began)
        return False

    def _pause(self, seconds: float) -> None:
        """Wait for the next commit of the messages, but not longer than this."""
        if not self._stopped.is_set():
            self._wake.wait(seconds)
