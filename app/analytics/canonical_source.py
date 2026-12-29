"""Read canonical history for evidence, processing and offline exports."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import json
from datetime import datetime

from pydantic import ValidationError

from app.analytics.evidence_contracts import (
    EvidenceLocation, EvidenceMessage, MAX_EVIDENCE_TEXT_CHARS,
)
from app.analytics.query_canonical import LIVE_MESSAGE
from app.analytics.query_execution import QuestionBudget, QuestionLimitExceeded
from app.analytics.query_sql import bounded_sql, source_snapshot
from app.analytics.source_tokens import SourceTokens
from app.canonical.read_models import AccountReadModel
from app.persistence import sqlite_api as sqlite3
from app.persistence.history import HistoryRepository


EVIDENCE_CONTEXT_MAX_SIDE = 20
EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT = 128


_LIVE_EVIDENCE = ' AND m.is_deleted=0 AND c.is_deleted=0' + LIVE_MESSAGE


class ProcessingScope:
    """A processing pass's canonical scope, bound to the account's source token and revision.

    Each read runs its statements in one read transaction. The comparison runs after that transaction is
    closed, so a commit that moves no source token leaves the scope valid."""

    def __init__(self, source, connection, account_id, token):
        self.source, self.connection, self.account = source, connection, account_id
        self.token = token

    def _compare(self, seen):
        from app.analytics.errors import ProjectionUnavailable

        current = self.source._tokens.token(self.connection, self.account)
        if seen != self.token or current != self.token:
            raise ProjectionUnavailable(availability="building")

    def check(self, budget):
        budget.check()
        self._compare(self.token)

    @contextmanager
    def read(self):
        """One read in one read transaction. The caller writes or calls a worker only after it."""
        self.connection.execute("BEGIN")
        try:
            seen = self.source._tokens.token(self.connection, self.account)
            yield
        finally:
            self.connection.rollback()
        self._compare(seen)


class HistoryAnalyticsSource:
    """Expose signer canonical history through the analytics read-source contract."""

    def __init__(
        self,
        history: HistoryRepository | None = None,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        if history is None and connection is None:
            raise ValueError("canonical_source_required")
        self._history = history
        self.connection = connection
        self._tokens = SourceTokens()

    @property
    def history(self) -> HistoryRepository:
        """A detached export has no repository from which to open a live connection."""
        if self._history is None:
            raise ValueError("canonical_repository_required")
        return self._history

    def _read(self):
        return self._snapshot() if self.connection is not None else self.history.database.read()

    @contextmanager
    def _snapshot(self):
        db = self.connection
        if db is None:
            with self.history.database.read_snapshot() as owned:
                yield owned
        elif db.in_transaction:
            yield db
        else:
            db.execute("BEGIN")
            try:
                yield db
            finally:
                if db.in_transaction:
                    db.execute("ROLLBACK")

    @staticmethod
    def _untracked_identity(db, account):
        from app.analytics.source_snapshot import scan_identity
        head = db.execute("SELECT canonical_revision FROM account_heads WHERE creator_account_id=?", (account,)).fetchone()
        return scan_identity(db, account, head[0]) if head else None

    def read_identity(self, account_id: str):
        with self._snapshot() as db:
            token = self._tokens.token(db, account_id)
            return token.identity if token else None

    def observed_token_in(self, db, account_id):
        """Observe the current source change token without loading an account identity."""
        if not self.history.database.owns_connection(db) or not db.in_transaction:
            raise ValueError("canonical_snapshot_required")
        return self._tokens.token(db, account_id)

    @contextmanager
    def open_processing_scope(self, account_id, budget):
        """Recheck the account token after each read and at the end of the pass."""
        from app.analytics.errors import CanonicalAccountNotFound, ProjectionUnavailable

        if self.connection is not None:
            raise ValueError("question_live_read_required")
        with self.history.database.read() as connection, bounded_sql(connection, budget):
            budget.consume(2)
            token = self._tokens.token(connection, account_id)
            if token is None:
                if connection.execute("SELECT 1 FROM account_heads WHERE creator_account_id=?",
                                      (account_id,)).fetchone() is None:
                    raise CanonicalAccountNotFound()
                raise ProjectionUnavailable(availability="building")
            scope = ProcessingScope(self, connection, account_id, token)
            yield scope
            budget.consume(2)
            scope.check(budget)

    def read_evidence_message(
        self, account_id: str, location: EvidenceLocation, budget: QuestionBudget,
        *, now: datetime, exclude_system: bool = False, incoming_participant: bool = False,
    ) -> EvidenceMessage | None:
        """Read one live, undeleted source by its indexed canonical identity."""

        if self.connection is not None:
            raise ValueError("evidence_live_read_required")
        location = EvidenceLocation.model_validate(location)
        with source_snapshot(self.history.database, budget) as connection:
            return read_transaction_evidence(
                connection, account_id, location, budget, source_tokens=self._tokens,
                exclude_system=exclude_system, incoming_participant=incoming_participant, now=now,
            )

    def read_erasure_message(self, account_id, location, budget, *, connection, now):
        """Use the erasure page's own transaction, with a separate deadline for this message."""
        if (self.connection is not None or not self.history.database.owns_connection(connection)
                or not connection.in_transaction):
            raise ValueError("canonical_snapshot_required")
        with bounded_sql(connection, budget):
            return read_transaction_evidence(
                connection, account_id, location, budget, source_tokens=self._tokens, exclude_system=True, now=now,
            )

    def evidence_context_locations(self, db, account_id, location, before, after, budget, *,
                                   cutoff, now, report=None, reserve=0):
        """Seek UTC time buckets, then order bounded candidates at full precision."""
        from app.analytics.evidence import EvidenceUnavailable
        from app.analytics.query_contracts import utc_instant
        from app.persistence.retention import analysis_excluded

        if any(type(n) is not int or not 0 <= n <= EVIDENCE_CONTEXT_MAX_SIDE for n in (before, after)):
            raise ValueError('evidence_context_limit_invalid')
        if (self.connection is not None or not self.history.database.owns_connection(db)
                or not db.in_transaction):
            raise EvidenceUnavailable()
        location = EvidenceLocation.model_validate(location)
        record_limit = min(budget.limits.max_records - reserve,
                           budget.records_examined + EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT)

        def consume(count=1):
            if budget.records_examined + count > record_limit:
                raise QuestionLimitExceeded()
            budget.consume(count)

        consume(2)
        anchor = db.execute("""SELECT julianday(sent_at),sent_at,winning_stream_epoch,
            winning_source_seq,message_id FROM account_messages
            WHERE creator_account_id=? AND chat_id=? AND message_id=? AND is_deleted=0""",
            (account_id, location.conversation_id, location.message_id)).fetchone()
        if anchor is None or anchor[0] is None:
            raise EvidenceUnavailable()
        limits = db.execute('SELECT julianday(?),julianday(?)',
            (cutoff.isoformat() if cutoff is not None else None, now.isoformat())).fetchone()
        consume()
        if db.execute("""SELECT 1 FROM account_messages INDEXED BY account_messages_context
                WHERE creator_account_id=? AND chat_id=? AND is_deleted=0
                AND julianday(sent_at) IS NULL LIMIT 1""",
                (account_id, location.conversation_id)).fetchone() is not None:
            raise EvidenceUnavailable()

        def exact_key(row):
            return (utc_instant(row[0]), int(row[1]), int(row[2]), str(row[3]))

        buckets = {}
        def load_bucket(at):
            if at in buckets:
                return buckets[at]
            consume()
            remaining = (record_limit - budget.records_examined) // 2
            rows = db.execute("""SELECT sent_at,winning_stream_epoch,winning_source_seq,message_id
                FROM account_messages INDEXED BY account_messages_context
                WHERE creator_account_id=? AND chat_id=? AND is_deleted=0
                  AND julianday(sent_at)=?
                ORDER BY winning_stream_epoch,winning_source_seq,message_id LIMIT ?""",
                (account_id, location.conversation_id, at, max(1, remaining + 1))).fetchall()
            consume(len(rows) * 2)
            found = []
            for row in rows:
                budget.check()
                live = db.execute(f"""SELECT 1 FROM account_messages AS m JOIN account_chats AS c
                    ON c.creator_account_id=m.creator_account_id AND c.chat_id=m.chat_id
                    WHERE m.creator_account_id=? AND m.chat_id=? AND m.message_id=?
                    {_LIVE_EVIDENCE} LIMIT 1""",
                    (account_id, location.conversation_id, row[3])).fetchone()
                if live is not None and not analysis_excluded(db, account_id, row[3]):
                    key = exact_key(row)
                    if (cutoff is None or cutoff < key[0]) and key[0] <= now:
                        found.append(key)
            buckets[at] = found
            return found

        from app.analytics.opaque_refs import account_ref
        partition = account_ref(account_id) if report is not None else None
        anchor_key = exact_key(anchor[1:])
        if report is not None:
            lower, upper = cutoff.timestamp() if cutoff is not None else None, now.timestamp()
            stamp = anchor_key[0].timestamp()
            if (lower is not None and stamp <= lower) or stamp > upper:
                raise EvidenceUnavailable()

            def pinned_bucket(at):
                consume()
                rows = report.execute("""SELECT message_id FROM nlp_report_sources
                    WHERE account_ref=? AND conversation_id=? AND sent_at=? LIMIT ?""",
                    (partition, location.conversation_id, at, (record_limit - budget.records_examined) // 2 + 1)).fetchall()
                consume(len(rows) * 2)
                keys = []
                for item in rows:
                    row = db.execute("""SELECT sent_at,winning_stream_epoch,winning_source_seq,message_id
                        FROM account_messages WHERE creator_account_id=? AND chat_id=? AND message_id=?
                        AND is_deleted=0""", (account_id, location.conversation_id, item[0])).fetchone()
                    if row is None or utc_instant(row[0]).timestamp() != at or analysis_excluded(db, account_id, item[0]):
                        # Skip stale neighbors. The anchor must still belong to its exact bucket below.
                        continue
                    keys.append(exact_key(row))
                return keys

            initial = pinned_bucket(stamp)
        else:
            initial = load_bucket(anchor[0])
        if anchor_key not in initial:
            raise EvidenceUnavailable()

        def side(count, older):
            found = [key for key in initial if (key < anchor_key if older else key > anchor_key)]
            at = stamp if report is not None else anchor[0]
            relation, order = ('<', 'DESC') if older else ('>', 'ASC')
            while len(found) <= count:
                consume()
                if report is not None:
                    next_row = report.execute(f"""SELECT sent_at FROM nlp_report_sources
                        WHERE account_ref=? AND conversation_id=? AND sent_at {relation} ?
                        ORDER BY sent_at {order} LIMIT 1""", (partition, location.conversation_id, at)).fetchone()
                    if next_row is None or (lower is not None and next_row[0] <= lower) or next_row[0] > upper:
                        break
                    at = next_row[0]
                    found.extend(pinned_bucket(at))
                    continue
                next_row = db.execute(f"""SELECT julianday(sent_at) FROM account_messages
                    INDEXED BY account_messages_context
                    WHERE creator_account_id=? AND chat_id=? AND is_deleted=0
                      AND julianday(sent_at) {relation} ?
                    ORDER BY julianday(sent_at) {order} LIMIT 1""",
                    (account_id, location.conversation_id, at)).fetchone()
                if next_row is None or (limits[0] is not None and next_row[0] < limits[0]) or next_row[0] > limits[1]:
                    break
                at = next_row[0]
                found.extend(load_bucket(at))
            found.sort(reverse=older)
            return found[:count], len(found) > count

        earlier, has_earlier = side(before, True)
        later, has_later = side(after, False)
        keys = list(reversed(earlier)) + [anchor_key] + later
        budget.check()
        return tuple(EvidenceLocation(conversation_id=location.conversation_id, message_id=key[3])
                     for key in keys), len(earlier), has_earlier, has_later

    def nlp_location_page(self, account_id, after=None, *, limit=64):
        """Page locators only; live evidence admission remains a separate read."""
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError('nlp_page_limit')
        after = after or ('','')
        if len(after) != 2 or any(type(v) is not str for v in after):
            raise ValueError('nlp_cursor_invalid')
        with self._read() as db:
            rows = db.execute('SELECT chat_id,message_id FROM account_messages '
                'WHERE creator_account_id=? AND message_id>? '
                'ORDER BY message_id LIMIT ?', (account_id,after[1],limit)).fetchall()
        return tuple(EvidenceLocation(conversation_id=r[0],message_id=r[1]) for r in rows)

    def erasure_source_identity(self, account_id):
        """Capture guarded source tracking without materializing an account."""
        with self._read() as db:
            token = self._tokens.token(db, account_id)
            if token is None:
                raise ValueError("nlp_erasure_source_tracking_unavailable")
            return f"{token.schema}:{token.value}:{token.revision}"

    @contextmanager
    def dependency_selection_guard(self, account_id, expected_token):
        """Serialize a short dependent selection with canonical lifecycle writers."""
        if self.connection is not None:
            raise ValueError('nlp_selection_live_source_required')
        # The same writer can record a selection against this exact source cut.
        with self.history.database.transaction() as db:
            token = self._tokens.token(db, account_id)
            exists = db.execute('SELECT 1 FROM account_heads WHERE creator_account_id=?', (account_id,)).fetchone()
            if (exists is None or token is None or
                    f'{token.schema}:{token.value}:{token.revision}' != expected_token):
                raise ValueError('nlp_selection_source_changed')
            yield db

    def account_revision(self, account_id: str) -> int | None:
        with self._read() as connection:
            row = connection.execute("SELECT canonical_revision FROM account_heads WHERE creator_account_id=?", (account_id,)).fetchone()
        return None if row is None else int(row[0])

    def account_exists(self, creator_account_id: str) -> bool:
        return self.account_revision(creator_account_id) is not None

    def account_read_model(self, creator_account_id: str, *, cutoff: datetime | None = None) -> AccountReadModel:
        from app.analytics.errors import ProjectionUnavailable
        from app.analytics.source_coverage import AcquisitionCoverage
        from app.analytics.source_snapshot import instant, message_kind_column
        from app.persistence.deletion_scope import retention_utc_us
        from app.persistence.retention import analysis_allowed_sql

        with self._snapshot() as connection:
            head = connection.execute(
                """SELECT canonical_revision FROM account_heads
                   WHERE creator_account_id=?""",
                (creator_account_id,),
            ).fetchone()
            if head is None:
                return AccountReadModel()

            token = self._tokens.token(connection, creator_account_id)
            if token is None:
                raise ProjectionUnavailable(availability="error",
                    reason_code="analytics_question_source_tracking_unavailable")
            account = AccountReadModel(view_revision=int(head[0]), source_token=token.value)
            coverage = AcquisitionCoverage(connection, creator_account_id)
            chat_rows = connection.execute(
                """SELECT chat_id,platform_user_id,display_name,upstream_updated_at
                     FROM account_chats
                    WHERE creator_account_id=? AND is_deleted=0 ORDER BY chat_id""",
                (creator_account_id,),
            ).fetchall()
            for row in chat_rows:
                account.conversations[str(row[0])] = {
                    "acquisition_coverage": coverage.conversation(str(row[0])),
                    "conversation_id": str(row[0]),
                    "platform_user_id": row[1] or f"placeholder:{row[0]}",
                    **({"participant_missing": True} if row[1] is None else {}),
                    "display_name": row[2],
                    "unread_count": 0,
                    "last_message_at": None,
                    "messages": [],
                }

            kind_column = message_kind_column(connection)
            # Filter before reading a body, including in an offline rebuild.
            earliest = None if cutoff is None else retention_utc_us(cutoff.isoformat())
            messages = connection.execute(
                f"""SELECT chat_id,message_id,text,sent_at,direction,
                          winning_stream_epoch,winning_source_seq,{kind_column},sender_platform_user_id
                     FROM account_messages AS m
                    WHERE creator_account_id=? AND is_deleted=0
                      AND (?2 IS NULL OR retention_utc_us(sent_at)>?2)
                      AND {analysis_allowed_sql(connection)}
                    ORDER BY chat_id,sent_at,winning_stream_epoch,
                             winning_source_seq,message_id""",
                (creator_account_id, earliest),
            ).fetchall()
            ordinals: dict[str, int] = {}
            for row in messages:
                conversation_id = str(row[0])
                conversation = account.conversations.get(conversation_id)
                if conversation is None:
                    continue
                ordinal = ordinals.get(conversation_id, 0)
                ordinals[conversation_id] = ordinal + 1
                message = {
                    "message_id": str(row[1]),
                    "source_ordinal": ordinal,
                    "text": str(row[2]),
                    "sent_at": instant(str(row[3])),
                    "direction": str(row[4]),
                    "sender_platform_user_id": row[8],
                    "sentiment": None,
                    **({"event_kind": json.loads(row[7])} if row[7] is not None else {}),
                }
                conversation["messages"].append(message)
                conversation["last_message_at"] = message["sent_at"]
            from app.analytics.identity import model_content_identity

            account.source_digest = model_content_identity(account).content_digest
            return account


@dataclass(frozen=True, slots=True)
class UnreadableEvidence:
    direction: str
    sender_id: str = field(repr=False)


def read_transaction_evidence(connection, account_id, location, budget, *, now: datetime, exclude_system=False,
                              incoming_participant=False, distinguish_unreadable=False, ordinary_only=False,
                              source_tokens: SourceTokens | None = None):
    """Read the message and any required source token from the same canonical transaction."""
    location = EvidenceLocation.model_validate(location)
    budget.consume(2)
    source_state_token = None
    if source_tokens is not None:
        token = source_tokens.token(connection, account_id)
        if token is None:
            from app.analytics.evidence import EvidenceUnavailable
            raise EvidenceUnavailable()
        source_state_token = f"{token.schema}:{token.value}:{token.revision}"
    from app.persistence.retention import account_retention

    cutoff = account_retention(connection, account_id).analysis_cutoff(now)
    row = _read_evidence_row(connection, account_id, location, exclude_system=exclude_system, after=cutoff,
                             incoming_participant=incoming_participant, distinguish_unreadable=distinguish_unreadable,
                             ordinary_only=ordinary_only)
    budget.check()
    if row is None:
        return None
    if not distinguish_unreadable or row[1] is not None:
        try:
            return _transaction_message(account_id, location, row, source_state_token=source_state_token,
                                        stored_version_kept=bool(row["stored_version_kept"]))
        except ValidationError:
            if not distinguish_unreadable:
                raise
    return UnreadableEvidence(direction=row[3], sender_id=row[4])


def _transaction_message(account_id, location, row, *, source_state_token=None, stored_version_kept=False):
    return EvidenceMessage(account_id=account_id, location=location, source_revision=row[0],
        text=row[1], sent_at=row[2], direction=row[3], sender_id=row[4],
        source_state_token=source_state_token, stored_version_kept=stored_version_kept,
        upstream_updated_at=row[5], content_hash=row[6], stream_epoch=row[7], source_sequence=row[8])


_EVIDENCE_COLUMNS = """h.canonical_revision,m.text,m.sent_at,m.direction,
    m.sender_platform_user_id,m.upstream_updated_at,m.content_hash,m.winning_stream_epoch,m.winning_source_seq"""
# Only the live lookup needs the notice. Keep it out of the positional inputs to the analysis scans.
_LIVE_EVIDENCE_COLUMNS = _EVIDENCE_COLUMNS + """, EXISTS (
    SELECT 1 FROM entity_conflicts AS e WHERE e.creator_account_id=m.creator_account_id
    AND e.entity_kind='message' AND e.entity_id=m.message_id AND e.reason='stored_version_kept'
) AS stored_version_kept"""
_EVIDENCE_TABLES = """account_messages AS m
    JOIN account_heads AS h ON h.creator_account_id=m.creator_account_id
    JOIN account_chats AS c ON c.creator_account_id=m.creator_account_id AND c.chat_id=m.chat_id"""
_EVIDENCE_TEXT_BOUNDS = "length(m.text)<=? AND length(CAST(m.text AS BLOB))<=?"


def first_creator_evidence_location(connection, account_id, locations, budget):
    """Find the first live creator reply in the supplied order without reading text."""
    if not locations:
        return None

    from app.analytics.query_facts import imported_history_kind

    budget.check()
    placeholders = ','.join('(?,?)' for _ in locations)
    keys = [(location.conversation_id, location.message_id) for location in locations]
    # CROSS JOIN keeps the locations as the outer loop. Without it a full page makes the planner
    # read every message the creator sent.
    rows = connection.execute(
        f"""WITH requested(chat,message) AS (VALUES {placeholders})
            SELECT m.chat_id,m.message_id,m.event_kind_json FROM requested CROSS JOIN {_EVIDENCE_TABLES}
             WHERE requested.chat=m.chat_id AND requested.message=m.message_id AND m.creator_account_id=?
               AND m.direction='outbound' AND m.sender_platform_user_id=? {_LIVE_EVIDENCE}""",
        (*(part for key in keys for part in key), account_id, account_id),
    )
    eligible = {(chat, message) for chat, message, kind in rows if imported_history_kind(kind, chat) != 'system'}
    for key, location in zip(keys, locations, strict=True):
        if key in eligible:
            return location
        # A skipped location still costs the same as a full evidence read.
        budget.consume(2)
        budget.check()
    return None


def read_incoming_participant_evidence(connection, account_id, locations, budget, *, after=None):
    """Read a bounded page of live messages from known correspondents in this transaction."""
    return {key: message for key, (message, _) in
            read_report_evidence(connection, account_id, locations, budget, incoming_only=True, after=after).items()}


REPORT_EVIDENCE_RECORD_COST = 2


def read_report_evidence(connection, account_id, locations, budget, *, incoming_only=False, after=None, titles=None):
    """Return live non-system messages and their recurring-mention eligibility for one page."""
    if len(locations) > 64:
        raise ValueError("incoming_evidence_page_limit")
    requested = {}
    for item in locations:
        loc = EvidenceLocation.model_validate(item)
        requested[(loc.conversation_id, loc.message_id)] = loc
    budget.check()
    if not requested:
        return {}
    if after is None:
        budget.consume(REPORT_EVIDENCE_RECORD_COST * len(requested))
    result = {}
    columns = _EVIDENCE_COLUMNS if titles is None else _LIVE_EVIDENCE_COLUMNS + ",c.display_name,c.platform_user_id"
    for row in _evidence_page(connection, account_id, requested, columns=columns, incoming_only=incoming_only, after=after):
        budget.check()
        key = row["chat_id"], row["message_id"]
        if titles is not None:
            from app.persistence.database import inbox_title
            titles[key[0]] = inbox_title(row)
        message = _transaction_message(account_id, requested[key], row,
                                       stored_version_kept=titles is not None and bool(row["stored_version_kept"]))
        if after is not None:
            budget.consume(REPORT_EVIDENCE_RECORD_COST)
        result[key] = message, bool(row['participant'] and row['sender_platform_user_id'].strip())
    budget.check()
    return result


def incoming_participant_times(connection, account_id, locations):
    """Read the report eligibility and time without returning any message text."""
    if not locations or len(locations) > 64:
        raise ValueError("incoming_evidence_page_limit")
    return {(row["chat_id"], row["message_id"]): datetime.fromisoformat(row["sent_at"])
            for row in _evidence_page(connection, account_id, locations, columns="m.sent_at,m.sender_platform_user_id")}


def _evidence_page(connection, account_id, requested, *, columns=_EVIDENCE_COLUMNS, incoming_only=True,
                   ordinary_only=False, after=None):
    from app.persistence.database import retention_utc_us
    from app.persistence.retention import analysis_allowed_sql
    from app.analytics.query_facts import imported_history_kind

    placeholders = ",".join("(?,?)" for _ in requested)
    params = [part for key in requested for part in key]
    participant = "m.direction='inbound' AND length(trim(m.sender_platform_user_id))>0 AND m.sender_platform_user_id=c.platform_user_id"
    restriction = f"AND {analysis_allowed_sql(connection)}"
    params.append(account_id)
    if after is not None:
        restriction += " AND retention_utc_us(m.sent_at)>?"
        params.append(retention_utc_us(after.isoformat()))
    if incoming_only:
        restriction += f" AND {participant}"
    if ordinary_only:
        restriction += " AND m.lifecycle_origin='ordinary'"
    # CROSS JOIN keeps the requested page as the outer loop. Without it a full page makes the planner
    # read every message of the account once per page.
    rows = connection.execute(
        f"""WITH requested(chat,message) AS (VALUES {placeholders})
            SELECT {columns},m.event_kind_json,m.chat_id,m.message_id,({participant}) AS participant
              FROM requested CROSS JOIN {_EVIDENCE_TABLES}
             WHERE requested.chat=m.chat_id AND requested.message=m.message_id
               AND m.creator_account_id=? {restriction}
               AND {_EVIDENCE_TEXT_BOUNDS} {_LIVE_EVIDENCE}""",
        (*params, MAX_EVIDENCE_TEXT_CHARS, 4 * MAX_EVIDENCE_TEXT_CHARS),
    )
    for row in rows:
        if (not incoming_only or row["sender_platform_user_id"].strip()) and imported_history_kind(row["event_kind_json"], row["chat_id"]) != "system":
            yield row


def _read_evidence_row(connection, account_id, location, *, exclude_system, incoming_participant=False,
                       distinguish_unreadable=False, ordinary_only=False, after=None):
    from app.persistence.retention import analysis_allowed_sql

    if incoming_participant:
        return next(_evidence_page(connection, account_id, [(location.conversation_id, location.message_id)],
                                   columns=_LIVE_EVIDENCE_COLUMNS, ordinary_only=ordinary_only, after=after), None)
    kind_column = ",m.event_kind_json" if exclude_system else ""
    columns = _LIVE_EVIDENCE_COLUMNS
    restriction = f'AND {_EVIDENCE_TEXT_BOUNDS}'
    if distinguish_unreadable:
        columns = columns.replace('m.text', f'CASE WHEN {_EVIDENCE_TEXT_BOUNDS} THEN m.text END')
        restriction = ''
    if ordinary_only:
        restriction += " AND m.lifecycle_origin='ordinary'"
    text_bounds = (MAX_EVIDENCE_TEXT_CHARS, MAX_EVIDENCE_TEXT_CHARS * 4)
    location_params = (account_id, location.message_id, location.conversation_id)
    if after is not None:
        restriction = "AND retention_utc_us(m.sent_at)>retention_utc_us(?) " + restriction
        location_params += (after.isoformat(),)
    params = (*text_bounds, *location_params) if distinguish_unreadable else (*location_params, *text_bounds)
    row = connection.execute(
        f"""SELECT {columns}{kind_column} FROM {_EVIDENCE_TABLES}
            WHERE m.creator_account_id=? AND m.message_id=? AND m.chat_id=?
              AND {analysis_allowed_sql(connection)} {restriction} {_LIVE_EVIDENCE}
            LIMIT 1""", params,
    ).fetchone()
    if exclude_system and row is not None:
        from app.analytics.query_facts import imported_history_kind
        if imported_history_kind(row['event_kind_json'], location.conversation_id) == 'system':
            return None
    return row
