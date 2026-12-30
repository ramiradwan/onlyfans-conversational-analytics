"""Bring the analysis rows to the committed state of the messages, one small group of work at a time.

A group is read and analyzed on a snapshot of both files. Its transaction then changes the rows together with the
position of the account, so the rows always belong to the stored position, wherever a process ends.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from itertools import chain
import json
import logging
from math import inf
from time import perf_counter
from typing import NamedTuple

from app.analytics.message_analysis.check import plan_check
from app.analytics.message_analysis.position import (
    EXPIRY_MARGIN_US, Group, Head, Outcome, Work, continues, places_of, read_heads, score_cutoff,
)
from app.persistence.deletion_scope import DAY_US, microseconds, moment
from app.analytics.message_analysis.rows import (
    MessageAnalyzer, Missing, Row, counts, digest, mark_missing, person, put, read_messages, remove,
    set_person,
)
from app.analytics.opaque_refs import account_ref, conversation_ref
from app.persistence.database import LocalSQLite
from app.persistence.retention import account_retention, analysis_allowed_sql

logger = logging.getLogger(__name__)

# What a write transaction with its commit should take.
WRITE_SECONDS = 0.1
CHANGES, ANALYZED, COMPARED = 256, 200, 1_000
# What restarts the filler from the newest message.
FROM_THE_TOP = dict(fill_sent_at=None, fill_place=None)


class MessageAnalysisWorker:
    """Find and do the most urgent group of work in one analytics file. For one thread."""

    def __init__(self, messages: LocalSQLite, rows: LocalSQLite, analyzer: MessageAnalyzer,
                 admitted: Callable[[str], bool], clock: Callable[[], datetime]) -> None:
        self._messages, self._rows, self._analyzer, self._admitted, self._clock = messages, rows, analyzer, admitted, clock
        self._analyzer_no: int | None = None
        # The last applied change past the stored position and that position.
        # Whoever finds another position in the file starts from it.
        self._cursors: dict[int, tuple[tuple, tuple]] = {}
        # The day on which failed messages were last tried again, or how far that is.
        self._retried: dict[int, tuple[int | None, int]] = {}
        # Which accounts may be analyzed in this step.
        self._answers: dict[str, bool] = {}
        self._write_seconds = WRITE_SECONDS
        self._fill_limit = ANALYZED

    def step(self) -> Group | None:
        """Do one group of work, or return None when nothing is left to do now."""
        now = microseconds(self._clock())
        self._answers.clear()
        if self._analyzer_no is None:
            self._register_analyzer()
        with self._messages.read_snapshot() as source, self._rows.read_snapshot() as db:
            heads = {digest(account_ref(account)): head for account, head in read_heads(source).items()}
            works = [Work(heads.pop(position["account_ref"], None), position, now)
                     for position in db.execute("SELECT * FROM message_analysis_accounts ORDER BY account_no").fetchall()]
            group = None if heads else self._next(source, db, works)
        if heads:
            self._add_accounts(heads, now)
            return self.step()
        if group is not None:
            self._write(group)
        return group

    def _register_analyzer(self) -> None:
        """A new analyzer version replaces the rows of the earlier one, newest first."""
        with self._rows.transaction() as db:
            db.execute("INSERT INTO message_analysis_analyzers(config_digest) VALUES (?) ON CONFLICT DO NOTHING",
                       (self._analyzer.config_digest,))
            number = db.execute("SELECT analyzer_no FROM message_analysis_analyzers WHERE config_digest=?",
                                (self._analyzer.config_digest,)).fetchone()[0]
            db.execute("""UPDATE message_analysis_accounts SET analyzer_no=?1,filling=ifnull(filling,'renewed'),
                fill_sent_at=NULL,fill_place=NULL WHERE analyzer_no IS NOT ?1""", (number,))
        self._analyzer_no = number

    def _add_accounts(self, heads: dict[bytes, Head], now: int) -> None:
        with self._rows.transaction() as db:
            db.executemany("""INSERT INTO message_analysis_accounts(
                account_ref,epoch,revision,mark,applied,filling,analyzer_no,check_day) VALUES (?,?,?,?,?,'missing',?,?)""",
                [(reference, head.epoch, head.revision, head.mark, head.revision, self._analyzer_no, now // DAY_US)
                 for reference, head in heads.items()])

    def _next(self, source, db, works: list[Work]) -> Group | None:
        present = [work for work in works if work.head is not None]
        plans = chain(
            (self._follow(source, db, work) for work in present),
            (self._leave(db, work) for work in works if work.head is None),
            (plan(source, db, work) for plan in (self._expire, self._retry, self._fill, self._check) for work in present))
        return next((group for group in plans if group is not None), None)

    def _write(self, group: Group) -> None:
        work, count = group.work, 0
        # Analysis ran outside the write transaction. Drop a result prepared under
        # a superseded period or before an exclusion, even if no follower has caught up.
        if work.head is not None and any(result is not None for _, result in group.outcomes):
            with self._messages.read_snapshot() as source:
                if account_retention(source, work.head.account) != work.head.policy:
                    return
        with self._rows.transaction() as db:
            position = db.execute("SELECT * FROM message_analysis_accounts WHERE account_no=?", (work.account_no,)).fetchone()
            if position is None or tuple(position) != tuple(work.position):
                return
            # A message can expire during analysis or while waiting for the writer.
            # Retry from the same position so the rest of the batch is still applied.
            if work.head is not None:
                cutoff = microseconds(score_cutoff(work.head.policy, self._clock()))
                if any(row is not None and row.at <= cutoff for _, row in group.outcomes):
                    return
            began = perf_counter()
            until = began + min(self._write_seconds, WRITE_SECONDS)
            for place, outcome in group.outcomes:
                if count and perf_counter() > until:
                    break
                if isinstance(outcome, Row):
                    put(db, work.account_no, self._analyzer_no, place, outcome)
                elif outcome is not None:
                    mark_missing(db, work.account_no, place, outcome)
                elif place is not None:
                    remove(db, work.account_no, place)
                count += 1
            writing = perf_counter() - began
            group.also(db)
            values = dict(expired_at=max(position["expired_at"], work.cut))
            if work.head is not None:
                values |= dict(epoch=work.head.epoch, revision=work.head.revision, mark=work.head.mark)
            values |= group.position(count)
            stored = db.execute(f"UPDATE message_analysis_accounts SET {','.join(name + '=?' for name in values)}"
                                " WHERE account_no=? RETURNING *", (*values.values(), work.account_no)).fetchone()
        held = perf_counter() - began
        if held > WRITE_SECONDS or count < len(group.outcomes):
            # The slower the disk commits, the smaller the next group.
            self._write_seconds = min(WRITE_SECONDS, max(0.01, self._write_seconds * WRITE_SECONDS / held))
        if group.filling and count and writing > 0:
            # Project the measured row rate onto the time left after allowing for
            # the commit. Try at least one more row when the time limit stopped us.
            self._fill_limit = int(min(ANALYZED, 1 + max(count, count * self._write_seconds / writing)))
        group.committed(count, stored and tuple(stored))

    def _may_analyze(self, work: Work) -> bool:
        """Ask at most once in a step, and only when there is something to analyze."""
        account = work.head.account
        if account not in self._answers:
            self._answers[account] = self._admitted(account)
        return self._answers[account]

    def _analyze(self, source, work: Work, places: Iterable[int]) -> dict[int, Outcome]:
        """What these row numbers should have now."""
        outcomes: dict[int, Outcome] = dict.fromkeys(places)
        account = work.head.account
        cut = max(work.cut, microseconds(score_cutoff(work.head.policy, self._clock())))
        errors: list[str] = []
        for place, message in read_messages(source, account, outcomes, cut).items():
            failed = False
            if self._may_analyze(work):
                try:
                    outcomes[place] = self._analyzer(account, message)
                    continue
                except Exception as error:
                    errors.append(type(error).__name__)
                    failed = True
            outcomes[place] = Missing(digest(conversation_ref(account, message["chat_id"])), message["at"], failed)
        if errors:
            logger.warning("message_analysis_failed count=%d error=%s", len(errors), errors[-1])
        return outcomes

    def _leave(self, db, work: Work) -> Group:
        """Retire an account whose rows cannot be used, one bounded group at a time."""
        self._cursors.pop(work.account_no, None)
        self._retried.pop(work.account_no, None)
        places = _removals(db, work.account_no)

        def forget(db):
            db.execute("DELETE FROM message_analysis_accounts WHERE account_no=?", (work.account_no,))

        # If cleanup stops here, the messages file can still be at the same revision when analysis resumes.
        reset = dict(filling="missing") | FROM_THE_TOP
        if work.head is not None:
            # Keep the read fence, even if the original file comes back. Never
            # adopt the replacement's mark until a fresh account is registered.
            reset["compared"] = 0
            work = Work(None, work.position, work.now)
        if not places:
            return Group(work, also=forget)
        return Group(work, [(place, None) for place in places],
                     position=lambda count: reset, can_rest=True)

    def _follow(self, source, db, work: Work) -> Group | None:
        """Apply the changes since the stored position, in the order of their revisions."""
        position, head = work.position, work.head
        if position["compared"] is not None:
            return self._leave(db, work)
        if (position["epoch"], position["revision"], position["mark"], position["applied"]) == (
                head.epoch, head.revision, head.mark, head.revision):
            return None
        if not continues(source, position, head):
            # Two histories can give different messages the same stream position.
            return self._leave(db, work)
        cursor, known = self._cursors.get(work.account_no, (None, None))
        if known != tuple(position) or cursor[0] <= position["applied"]:
            cursor = (position["applied"] + 1, "", "", 0)
        changes = source.execute("""SELECT revision,scope,scope_key,locator FROM canonical_change_record
            WHERE creator_account_id=? AND pending_from IS NULL AND (revision,scope,scope_key,locator)>(?,?,?,?)
            ORDER BY revision,scope,scope_key,locator LIMIT ?""", (head.account, *cursor, CHANGES)).fetchall()
        complete = len(changes) < CHANGES
        chats = _chats(source, head.account, [change["scope_key"] for change in changes if change["locator"] == ""])
        people = {}
        for index, change in enumerate(changes):
            if change["scope"] == "conversation" and change["locator"] == "":
                participant, unlisted = chats.get(change["scope_key"], (None, True))
                if unlisted and index:
                    changes, complete = changes[:index], False
                    break
                if change["scope_key"] in chats:
                    people[digest(conversation_ref(head.account, change["scope_key"]))] = person(
                        head.account, change["scope_key"], participant)
                if unlisted:
                    outcomes, whole = self._compare_chat(source, db, work, change["scope_key"])
                    return self._applying(work, outcomes, changes, lambda count: int(whole and count == len(outcomes)),
                                          complete, people)
        places = [None if change["locator"] == "" else change["locator"] for change in changes]
        outcomes = self._analyze(source, work, (place for place in places if place is not None))
        return self._applying(work, [(place, outcomes.get(place)) for place in places], changes,
                              lambda count: count, complete, people)

    def _applying(self, work, outcomes, changes, applied, complete, people) -> Group:
        """A group of changes. ``applied`` tells how many of them a number of outcomes completes."""
        def position(count):
            done = applied(count)
            if complete and done == len(changes):
                return dict(applied=work.head.revision)
            return dict(applied=changes[done - 1]["revision"] - 1) if done else {}

        def committed(count, stored):
            if applied(count):
                self._cursors[work.account_no] = tuple(changes[applied(count) - 1]), stored

        def set_people(db):
            for chat, participant in people.items():
                set_person(db, work.account_no, chat, participant)

        return Group(work, outcomes, position, committed, set_people)

    def _compare_chat(self, source, db, work: Work, chat: str) -> tuple[list, bool]:
        """What differs between a chat's rows and its messages, and whether that is all."""
        reference = digest(conversation_ref(work.head.account, chat))
        present = {place: Identity(*identity) for place, kind, *identity in source.execute(f"""
            SELECT m.rowid,m.event_kind_json,retention_utc_us(m.sent_at),
                   m.winning_stream_epoch,m.winning_source_seq,m.message_id,m.direction='inbound'
            FROM account_messages m JOIN account_chats c USING (creator_account_id,chat_id)
            WHERE m.creator_account_id=? AND m.chat_id=? AND m.is_deleted=0 AND c.is_deleted=0
                AND retention_utc_us(m.sent_at)>? AND {analysis_allowed_sql(source)}""",
            (work.head.account, chat, work.cut)) if counts(kind, chat)}
        if not present:
            # Only the row numbers matter. Take the last messages first so none has a successor to update.
            places = places_of(db, """SELECT place FROM (
                SELECT place FROM message_analysis WHERE chat_no=(
                    SELECT chat_no FROM message_analysis_chats WHERE account_no=?1 AND conversation_ref=?2)
                ORDER BY at DESC,stream_epoch DESC,source_seq DESC,message_id DESC,place DESC LIMIT ?3)
                UNION ALL SELECT place FROM message_analysis_missing WHERE account_no=?1 AND conversation_ref=?2 LIMIT ?3""",
                               work.account_no, reference, COMPARED)
            return [(place, None) for place in places], len(places) < COMPARED
        stored = {place: Identity(*identity) for place, *identity in db.execute("""
            SELECT m.place,m.at,m.stream_epoch,m.source_seq,m.message_id,m.inbound
            FROM message_analysis m JOIN message_analysis_chats c USING (chat_no)
            WHERE c.account_no=? AND c.conversation_ref=?""", (work.account_no, reference))}
        missing = {place: Missing(reference, *rest) for place, *rest in db.execute(
            "SELECT place,at,failed FROM message_analysis_missing WHERE account_no=? AND conversation_ref=?", (work.account_no, reference))}
        outcomes = [(place, None) for place in (*stored, *missing) if place not in present]
        waiting = {place: Missing(reference, message.at, False) for place, message in present.items()}
        # A failed message may have changed, so it is analyzed again.
        outcomes += [(place, message) for place, message in waiting.items()
                     if missing.get(place) != message and not present[place].same(stored.get(place))]
        return outcomes, True

    def _expire(self, source, db, work: Work) -> Group | None:
        if work.cut < work.position["expired_at"] - EXPIRY_MARGIN_US:
            # The clock was ahead and has removed rows too early.
            return Group(work, position=lambda count: dict(expired_at=work.cut, filling="missing") | FROM_THE_TOP)
        places = _removals(db, work.account_no, work.cut)
        return Group(work, [(place, None) for place in places]) if places else None

    def _retry(self, source, db, work: Work) -> Group | None:
        """Analyze messages that had to wait, and once a day those whose analysis failed."""
        today = work.now // DAY_US
        day, after = self._retried.get(work.account_no, (None, 0))
        query = "SELECT place FROM message_analysis_missing WHERE account_no=? AND failed=? AND place>? ORDER BY place LIMIT ?"
        places = places_of(db, query, work.account_no, 0, 0, ANALYZED)
        if places and self._may_analyze(work):
            return Group(work, list(self._analyze(source, work, places).items()))
        if places or day == today:
            return None
        places = places_of(db, query, work.account_no, 1, after, ANALYZED)
        if not places:
            self._retried[work.account_no] = today, 0
        if not places or not self._may_analyze(work):
            return None

        def committed(count, stored):
            self._retried[work.account_no] = None, places[count - 1]

        return Group(work, list(self._analyze(source, work, places).items()), committed=committed, can_rest=True)

    def _fill(self, source, db, work: Work) -> Group | None:
        """Add rows for messages that have none of this analyzer version, from the newest to the oldest."""
        position, account = work.position, work.head.account
        if position["filling"] is None or not self._may_analyze(work):
            return None
        oldest = moment(work.cut).isoformat()
        since = ("~", 0) if position["fill_sent_at"] is None else (position["fill_sent_at"], position["fill_place"])
        page = source.execute("""SELECT rowid,sent_at FROM account_messages
            WHERE creator_account_id=? AND is_deleted=0 AND sent_at>? AND (sent_at,rowid)<(?,?)
            ORDER BY sent_at DESC,rowid DESC LIMIT ?""", (account, oldest, *since, COMPARED)).fetchall()
        complete = len(page) < COMPARED
        done = set(places_of(db, """SELECT place FROM message_analysis WHERE +account_no=? AND analyzer_no=?
            AND place IN (SELECT value FROM json_each(?))""", work.account_no, self._analyzer_no, json.dumps([row[0] for row in page])))
        lacking = [index for index, row in enumerate(page) if row[0] not in done]
        limit = min(ANALYZED, self._fill_limit)
        if len(lacking) > limit:
            page, complete = page[:lacking[limit]], False
            lacking = lacking[:limit]

        def filled(count):
            if complete and count == len(lacking):
                return dict(filling=None)
            last = len(page) - 1 if count == len(lacking) else lacking[count - 1]
            return dict(fill_sent_at=page[last][1], fill_place=page[last][0])

        outcomes = self._analyze(source, work, (page[index][0] for index in lacking))
        return Group(work, list(outcomes.items()), filled, can_rest=True, filling=True)

    def _check(self, source, db, work: Work) -> Group | None:
        position = work.position
        if position["filling"] is not None or (position["check_stage"], position["check_day"]) == (None, work.now // DAY_US):
            return None
        if not self._may_analyze(work):
            return None
        return plan_check(source, db, work, self._analyzer_no, lambda places: self._analyze(source, work, places))


def _removals(db, account_no: int, through: float = inf) -> list[int]:
    # Retire an account backwards to avoid rewriting its successors. On expiry, overdue messages block
    # reads and must leave before messages still in the early removal margin.
    order = "DESC" if through == inf else "ASC"
    return places_of(db, f"""SELECT place,at FROM message_analysis WHERE account_no=?1 AND at<=?2
        UNION ALL SELECT place,at FROM message_analysis_missing WHERE account_no=?1 AND at<=?2
        ORDER BY at {order} LIMIT ?3""", account_no, through, COMPARED)


class Identity(NamedTuple):
    """A message within one chat of a verified history."""

    at: int
    stream_epoch: int
    source_seq: int
    message_id: str
    inbound: int

    def same(self, stored: Identity | None) -> bool:
        """Imports have no stream position that distinguishes them from earlier imports."""
        return self == stored and (self.stream_epoch, self.source_seq) != (0, 0)


def _chats(source, account: str, chats: list[str]) -> dict[str, tuple[str | None, bool]]:
    """The person of each chat, and whether its deleted messages may be missing in the change record."""
    return {chat: (participant, bool(unlisted)) for chat, participant, unlisted in source.execute("""SELECT chat_id,platform_user_id,
            EXISTS (SELECT 1 FROM deletion_barriers b WHERE b.creator_account_id=c.creator_account_id
                AND b.scope_kind='conversation' AND b.scope_key=c.chat_id)
            OR EXISTS (SELECT 1 FROM participant_deletion_chat_scopes p WHERE p.creator_account_id=c.creator_account_id
                AND p.chat_id=c.chat_id)
        FROM account_chats c WHERE creator_account_id=? AND is_deleted=0 AND chat_id IN (SELECT value FROM json_each(?))""",
        (account, json.dumps(chats)))}

