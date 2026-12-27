"""Immutable analytics snapshots read from signer-v2 canonical history."""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
from app.persistence import sqlite_api as sqlite3
from datetime import datetime
from threading import local

from pydantic import ValidationError

from app.analytics.evidence_contracts import (
    EvidenceLocation, EvidenceMessage, MAX_EVIDENCE_TEXT_CHARS,
)
from app.analytics.query_execution import QuestionBudget, QuestionLimitExceeded
from app.canonical.read_models import AccountReadModel
from app.persistence.history import HistoryRepository


EVIDENCE_CONTEXT_MAX_SIDE = 20
EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT = 128


_LIVE_EVIDENCE = """
    AND m.is_deleted=0 AND c.is_deleted=0
    AND NOT EXISTS (
        SELECT 1 FROM entity_tombstones AS t
        WHERE t.creator_account_id=m.creator_account_id AND t.entity_kind='message' AND t.entity_id=m.message_id)
    AND NOT EXISTS (
        SELECT 1 FROM entity_tombstones AS t
        WHERE t.creator_account_id=m.creator_account_id AND t.entity_kind='chat' AND t.entity_id=m.chat_id)
    AND NOT COALESCE((
        SELECT m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR p.deleted_at>=m.lifecycle_started_at
          FROM participant_deletion_chat_scopes AS p INDEXED BY participant_deletion_chat_scopes_latest
         WHERE p.creator_account_id=m.creator_account_id AND p.chat_id=m.chat_id
         ORDER BY p.deleted_at DESC LIMIT 1),0)
""" + ''.join(
    f"""
    AND NOT EXISTS (
        SELECT 1 FROM deletion_barriers AS b
        WHERE b.creator_account_id=m.creator_account_id AND b.scope_kind='{kind}' AND b.scope_key={key}
          AND (m.lifecycle_origin!='creator_import' OR m.lifecycle_started_at IS NULL OR b.deleted_at>=m.lifecycle_started_at))
"""
    for kind, key in (('account', "'*'"), ('conversation', 'm.chat_id'),
                      ('message', 'm.message_id'), ('participant', 'c.platform_user_id'))
)


class ProcessingScope:
    """A processing pass's canonical scope, bound to the account's source token and revision.

    Each read runs its statements in one read transaction. The comparison runs after that transaction is
    closed, so a commit that moves no source token leaves the scope valid."""

    def __init__(self, source, connection, account_id, identity, token):
        self.source, self.connection, self.account = source, connection, account_id
        self.identity, self.token = identity, token

    def _compare(self, seen):
        from app.analytics.errors import ProjectionUnavailable

        current = self.source._tokens.token(self.connection, self.account)
        if seen != self.token or current != self.token or current.revision != self.identity.revision:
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


class _Build:
    """One build. Its connection can serve a later one too, so what belongs to the build is bound to this object."""

    __slots__ = ("db",)

    def __init__(self, db):
        self.db = db


class HistoryAnalyticsSource:
    """Expose signer canonical history through the analytics read-source contract."""

    def __init__(
        self,
        history: HistoryRepository,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        self.history = history
        self.connection = connection
        from app.analytics.source_tokens import SourceTokens
        self._tokens = SourceTokens()
        self._question_scope_local = local()

    def _read(self):
        return self._snapshot() if self.connection is not None else self.history.database.read()

    @contextmanager
    def _snapshot(self, *, require_wal=False):
        db = self.connection
        if db is None:
            with self.history.database.read_snapshot(require_wal=require_wal) as owned:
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

    @contextmanager
    def build_snapshot(self):
        """Keep lazy conversation loads on the transaction that supplied the token."""
        if getattr(self._question_scope_local, "build", None) is not None:
            yield
            return
        # Witness checks need the live head even while the build snapshot stays pinned.
        with self._snapshot(require_wal=True) as db:
            build = self._question_scope_local.build = _Build(db)
            try:
                yield
            finally:
                del self._question_scope_local.build
                build.db = None

    def _build_read(self):
        from contextlib import nullcontext
        build = getattr(self._question_scope_local, 'build', None)
        return nullcontext(build.db) if build is not None else self._snapshot()

    def _tracked_token(self, db, account):
        from app.analytics.errors import ProjectionUnavailable

        token = self._tokens.token(db, account)
        if token is None and db.execute(
            "SELECT 1 FROM account_heads WHERE creator_account_id=?", (account,)
        ).fetchone():
            raise ProjectionUnavailable(availability="error",
                reason_code="analytics_question_source_tracking_unavailable")
        return token

    def analytics_snapshot(self, account_id: str, *, cancellation_check=None):
        from app.analytics.cancellation import check_cancelled
        from app.analytics.errors import CanonicalAccountNotFound, CanonicalRevisionChanged
        from app.analytics.source_snapshot import SourceCatalog, cancellable_source_read
        from app.analytics.source_tokens import publication_cut, source_identity_proof

        build = getattr(self._question_scope_local, "build", None)
        with self._build_read() as db, cancellable_source_read(db, cancellation_check):
            token = self._tracked_token(db, account_id)
            if token is None:
                raise CanonicalAccountNotFound()
            identity = token.identity
            cut = publication_cut(db, account_id) if build is not None else None
            proof = source_identity_proof(account_id, token, identity, cut=cut) if self.connection is None else None

        @contextmanager
        def snapshot():
            check_cancelled(cancellation_check)
            if build is not None:
                if (getattr(self._question_scope_local, "build", None) is not build
                        or not build.db.in_transaction):
                    raise CanonicalRevisionChanged()
                if self.connection is not None and self._tokens.token(build.db, account_id) != token:
                    raise CanonicalRevisionChanged()
                yield build.db
                return
            with self.build_snapshot(), self._build_read() as current:
                if self._tokens.token(current, account_id) != token:
                    raise CanonicalRevisionChanged()
                yield current

        def chats():
            with snapshot() as current:
                return [row[0] for row in current.execute("SELECT chat_id FROM account_chats "
                    "WHERE creator_account_id=? AND is_deleted=0 ORDER BY chat_id", (account_id,))]

        def load(chat, *, header_only=False):
            with snapshot():
                return self.conversation_read_model(account_id, chat, cancellation_check=cancellation_check,
                                                    header_only=header_only)

        return SourceCatalog(identity, chats, load, lambda key: load(key, header_only=True), proof, build)

    @staticmethod
    def _untracked_identity(db, account):
        from app.analytics.source_snapshot import scan_identity
        head = db.execute("SELECT canonical_revision FROM account_heads WHERE creator_account_id=?", (account,)).fetchone()
        return scan_identity(db, account, head[0])[0] if head else None

    def build_still_valid(self, account_id, identity, proof):
        from app.analytics.source_tokens import allows_publication

        with self.history.database.read_snapshot() as db:
            return allows_publication(db, account_id, identity, proof, self._tokens.token(db, account_id))

    def verify_identity_proof(self, account_id: str, identity, proof):
        if self.connection is not None:
            return None
        from app.analytics.source_tokens import publication_cut, verify_source_identity_proof

        with self.history.database.read_snapshot() as db:
            current = self._tokens.token(db, account_id)
            if getattr(proof, "cut", None) is not None and publication_cut(db, account_id) != proof.cut:
                return False
            return verify_source_identity_proof(account_id, identity, proof, current)

    def read_identity(self, account_id: str):
        with self._snapshot() as db:
            token = self._tokens.token(db, account_id)
            return token.identity if token else None

    def observed_token_in(self, db, account_id):
        """Observe the current source change token without loading an account identity."""
        if not self.history.database.owns_connection(db) or not db.in_transaction:
            raise ValueError("canonical_snapshot_required")
        return self._tokens.token(db, account_id)

    def prepare_question_identity(self, account_id: str, *, cancellation_check=None,
                                  budget=None, return_proof=False):
        """Confirm the source again outside the preparation snapshot."""
        from app.analytics.cancellation import check_cancelled
        from app.analytics.errors import CanonicalRevisionChanged
        from app.analytics.source_tokens import source_identity_proof
        from app.analytics.query_sql import bounded_sql
        from contextlib import nullcontext

        if self.connection is not None:
            raise ValueError("question_live_read_required")
        if budget is not None:
            budget.check()
        check_cancelled(cancellation_check)
        scoped = (getattr(self._question_scope_local, "connection", None)
                  if budget is not None and getattr(self._question_scope_local, "lease", None) is None else None)
        with nullcontext(scoped) if scoped is not None else self._read() as db, (
                bounded_sql(db, budget) if budget is not None and scoped is None else nullcontext()):
            db.execute("BEGIN")
            try:
                token = self._tracked_token(db, account_id)
                if token is None:
                    return None
            finally:
                db.rollback()
            if self._tokens.token(db, account_id) != token:
                raise CanonicalRevisionChanged()
            if budget is not None:
                budget.check()
            check_cancelled(cancellation_check)
            return source_identity_proof(account_id, token, token.identity) if return_proof else token.identity

    def conversation_read_model(self, account_id: str, conversation_id: str, *, cancellation_check=None, header_only=False):
        from app.analytics.cancellation import check_cancelled
        from app.analytics.source_snapshot import read_conversation, cancellable_source_read

        with self._build_read() as connection, cancellable_source_read(connection, cancellation_check):
            return read_conversation(connection, account_id, conversation_id, header_only=header_only,
                check=lambda: check_cancelled(cancellation_check))

    @contextmanager
    def use_question_connection(self, lease):
        """Bind a runtime-owned read lease only to this thread's question scope."""
        if (lease.database is not self.history.database
                or getattr(self._question_scope_local, 'lease', None) is not None):
            raise ValueError('question_connection_binding_invalid')
        self._question_scope_local.lease = lease
        try:
            yield
        finally:
            del self._question_scope_local.lease

    @contextmanager
    def published_questions(self):
        self._question_scope_local.published = True
        try:
            yield
        finally:
            del self._question_scope_local.published

    @contextmanager
    def open_question_scope(self, account_id, budget, *, verify_source_token=False,
                            prepare_identity=False):
        """Pin live canonical identity and bound every source read."""

        from app.analytics.query_canonical import CanonicalQuestionScope
        from app.analytics.query_sql import bounded_sql

        if self.connection is not None:
            raise ValueError("question_live_read_required")
        interrupted = []
        lease = getattr(self._question_scope_local, 'lease', None)
        with lease.read() if lease is not None else self.history.database.read() as connection, bounded_sql(connection, budget, interrupted=interrupted):
            if getattr(self._question_scope_local, "connection", None) is not None:
                raise RuntimeError("nested_question_scope")
            self._question_scope_local.connection = connection
            self._question_scope_local.interrupted = interrupted
            try:
                budget.consume(2)
                prepared = (self.prepare_question_identity(account_id, budget=budget, return_proof=True)
                            if prepare_identity else None)
                scope = CanonicalQuestionScope(connection, account_id, budget,
                    published=getattr(self._question_scope_local, "published", False))
                token = self._tokens.token(connection, account_id)
                if prepare_identity:
                    from app.analytics.source_tokens import SourceIdentityProof, verify_source_identity_proof
                    if (not isinstance(prepared, SourceIdentityProof)
                            or verify_source_identity_proof(account_id, prepared.identity, prepared, token) is not True):
                        from app.analytics.errors import ProjectionUnavailable
                        raise ProjectionUnavailable(availability="building")
                    scope.identity = prepared.identity
                else:
                    scope.identity = token.identity if token else None
                if scope.identity is None:
                    from app.analytics.errors import ProjectionUnavailable
                    raise ProjectionUnavailable(availability="error",
                        reason_code="analytics_question_source_tracking_unavailable")
                scope.check(budget)
                yield scope
                if lease is not None:
                    lease.close_cursors()
                    lease.observe()
                scope.check(budget)
                if verify_source_token or (scope.published and scope.cut is None):
                    budget.consume(2)
                    # This scope does not open a transaction: recheck the live
                    # account token after every admitted source has been read.
                    current = self._tokens.token(connection, account_id)
                    if current != token or current.revision != scope.identity.revision:
                        from app.analytics.errors import ProjectionUnavailable
                        raise ProjectionUnavailable(availability="building")
                    scope.check(budget)
            finally:
                del self._question_scope_local.connection
                del self._question_scope_local.interrupted

    @contextmanager
    def open_processing_scope(self, account_id, budget, *, prepare_identity=True):
        """Bound a processing pass's canonical reads to the account's source token and revision.

        Only processing passes open this form. Its reads run through `ProcessingScope.read`, and no
        transaction stays open between them. Question readers keep `open_question_scope`."""

        from app.analytics.errors import CanonicalAccountNotFound, ProjectionUnavailable
        from app.analytics.query_sql import bounded_sql
        from app.analytics.source_tokens import SourceIdentityProof, verify_source_identity_proof

        if self.connection is not None or getattr(self._question_scope_local, 'lease', None) is not None:
            raise ValueError("question_live_read_required")
        interrupted = []
        with self.history.database.read() as connection, bounded_sql(connection, budget, interrupted=interrupted):
            if getattr(self._question_scope_local, "connection", None) is not None:
                raise RuntimeError("nested_question_scope")
            self._question_scope_local.connection = connection
            self._question_scope_local.interrupted = interrupted
            try:
                budget.consume(2)
                # Preparation reads in its own transaction and compares the token after closing it.
                prepared = (self.prepare_question_identity(account_id, budget=budget, return_proof=True)
                            if prepare_identity else None)
                token = self._tokens.token(connection, account_id)
                if token is None:
                    if connection.execute("SELECT 1 FROM account_heads WHERE creator_account_id=?",
                                          (account_id,)).fetchone() is None:
                        raise CanonicalAccountNotFound()
                    raise ProjectionUnavailable(availability="building")
                if prepare_identity and (not isinstance(prepared, SourceIdentityProof)
                        or verify_source_identity_proof(account_id, prepared.identity, prepared, token) is not True):
                    raise ProjectionUnavailable(availability="building")
                scope = ProcessingScope(self, connection, account_id, prepared.identity if prepare_identity else token, token)
                yield scope
                budget.consume(2)
                scope.check(budget)
            finally:
                del self._question_scope_local.connection
                del self._question_scope_local.interrupted

    def read_evidence_message(
        self, account_id: str, location: EvidenceLocation, budget: QuestionBudget,
        *, exclude_system: bool = False, incoming_participant: bool = False,
    ) -> EvidenceMessage | None:
        """Read one live, undeleted source by its indexed canonical identity."""

        if self.connection is not None:
            raise ValueError("evidence_live_read_required")
        location = EvidenceLocation.model_validate(location)
        budget.check()

        def read_row(connection):
            from app.analytics.evidence import EvidenceUnavailable

            budget.consume(2)
            token = self._tokens.token(connection, account_id)
            if token is None:
                raise EvidenceUnavailable()
            row = _read_evidence_row(connection, account_id, location, exclude_system=exclude_system,
                                     incoming_participant=incoming_participant)
            return row, f"{token.schema}:{token.value}:{token.revision}"

        scoped = getattr(self._question_scope_local, "connection", None)
        if scoped is not None:
            try:
                row, source_state_token = read_row(scoped)
            except sqlite3.OperationalError:
                interrupted = self._question_scope_local.interrupted
                if interrupted:
                    raise interrupted[0] from None
                budget.check()
                raise
        else:
            with self.history.database.read() as connection:
                budget.check()
                timeout_ms = max(1, int(budget.remaining_seconds() * 1000))
                connection.execute(f"PRAGMA busy_timeout={timeout_ms}")
                connection.execute("PRAGMA query_only=ON")
                interrupted = []

                def progress() -> int:
                    try:
                        budget.check()
                    except Exception as error:
                        interrupted.append(error)
                        return 1
                    return 0

                connection.set_progress_handler(progress, 100)
                try:
                    row, source_state_token = read_row(connection)
                except sqlite3.OperationalError:
                    if interrupted:
                        raise interrupted[0] from None
                    budget.check()
                    raise
                finally:
                    connection.set_progress_handler(None, 0)
        budget.check()
        if row is None:
            return None
        return EvidenceMessage(
            account_id=account_id, location=location, source_revision=row[0],
            text=row[1], sent_at=row[2], direction=row[3], sender_id=row[4],
            upstream_updated_at=row[5], content_hash=row[6],
            stream_epoch=row[7], source_sequence=row[8],
            source_state_token=source_state_token,
        )

    def evidence_context_locations(self, db, account_id, location, before, after, budget, *, cutoff, now, report=None):
        """Seek UTC time buckets, then order bounded candidates at full precision."""
        from app.analytics.evidence import EvidenceUnavailable
        from app.analytics.query_contracts import utc_instant

        if any(type(n) is not int or not 0 <= n <= EVIDENCE_CONTEXT_MAX_SIDE for n in (before, after)):
            raise ValueError('evidence_context_limit_invalid')
        if (self.connection is not None or not self.history.database.owns_connection(db)
                or not db.in_transaction):
            raise EvidenceUnavailable()
        location = EvidenceLocation.model_validate(location)
        record_limit = min(budget.limits.max_records,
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
            (cutoff.isoformat(), now.isoformat())).fetchone()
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
                if live is not None:
                    key = exact_key(row)
                    if cutoff < key[0] <= now:
                        found.append(key)
            buckets[at] = found
            return found

        from app.analytics.opaque_refs import account_ref
        partition = account_ref(account_id) if report is not None else None
        anchor_key = exact_key(anchor[1:])
        if report is not None:
            lower, upper = cutoff.timestamp(), now.timestamp()
            stamp = anchor_key[0].timestamp()
            if not lower < stamp <= upper:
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
                    if row is None or utc_instant(row[0]).timestamp() != at:
                        raise EvidenceUnavailable()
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
                    if next_row is None or not lower < next_row[0] <= upper:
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
                if next_row is None or not limits[0] <= next_row[0] <= limits[1]:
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
        from contextlib import nullcontext
        scoped = getattr(self._question_scope_local, 'connection', None)
        with nullcontext(scoped) if scoped is not None else self._read() as db:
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
        with self._read() as connection:
            return connection.execute(
                "SELECT 1 FROM account_heads WHERE creator_account_id=?",
                (creator_account_id,),
            ).fetchone() is not None

    def account_revisions(self) -> list[tuple[str, int]]:
        with self._read() as connection:
            return [
                (str(row[0]), int(row[1]))
                for row in connection.execute(
                    """SELECT creator_account_id,canonical_revision FROM account_heads
                       ORDER BY creator_account_id"""
                )
            ]

    def account_revision_page(self, *, after: str | None = None, limit: int = 64) -> list[tuple[str, int]]:
        """Read one ordered page from the authoritative account registry."""
        if (type(limit) is not int or not 1 <= limit <= 64
                or (after is not None and (type(after) is not str or not after or len(after) > 1024))):
            raise ValueError('analytics_account_page_invalid')
        with self._read() as connection:
            if after is None:
                return [(str(row[0]), int(row[1])) for row in connection.execute(
                    'SELECT creator_account_id,canonical_revision FROM account_heads '
                    'ORDER BY creator_account_id LIMIT ?', (limit,))]
            return [(str(row[0]), int(row[1])) for row in connection.execute(
                'SELECT creator_account_id,canonical_revision FROM account_heads '
                'WHERE creator_account_id>? ORDER BY creator_account_id LIMIT ?', (after, limit))]

    def account_read_model(self, creator_account_id: str) -> AccountReadModel:
        from app.analytics.source_coverage import AcquisitionCoverage
        from app.analytics.source_snapshot import message_kind_column

        with self._snapshot() as connection:
            head = connection.execute(
                """SELECT canonical_revision FROM account_heads
                   WHERE creator_account_id=?""",
                (creator_account_id,),
            ).fetchone()
            if head is None:
                return AccountReadModel()

            token = self._tracked_token(connection, creator_account_id)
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
            messages = connection.execute(
                f"""SELECT chat_id,message_id,text,sent_at,direction,
                          winning_stream_epoch,winning_source_seq,{kind_column},sender_platform_user_id
                     FROM account_messages
                    WHERE creator_account_id=? AND is_deleted=0
                    ORDER BY chat_id,sent_at,winning_stream_epoch,
                             winning_source_seq,message_id""",
                (creator_account_id,),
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
                    "sent_at": self._iso(str(row[3])),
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

    def canonical_content_digest(self, creator_account_id: str) -> str | None:
        if not self.account_exists(creator_account_id):
            return None
        account = self.account_read_model(creator_account_id)
        encoded = json.dumps(
            {
                "canonical_revision": account.view_revision,
                "conversations": account.conversations,
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return "sha256:" + hashlib.sha256(
            b"ofca:canonical-account:v2\0" + encoded
        ).hexdigest()

    @staticmethod
    def _iso(value: str) -> str:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("canonical message timestamp must include a timezone")
        return parsed.isoformat()


@dataclass(frozen=True, slots=True)
class UnreadableEvidence:
    direction: str
    sender_id: str = field(repr=False)


def read_transaction_evidence(connection, account_id, location, budget, *, exclude_system=False,
                              incoming_participant=False, distinguish_unreadable=False, ordinary_only=False):
    """Resolve live evidence on the caller's existing canonical transaction."""
    location = EvidenceLocation.model_validate(location)
    budget.consume(2)
    row = _read_evidence_row(connection, account_id, location, exclude_system=exclude_system,
                             incoming_participant=incoming_participant, distinguish_unreadable=distinguish_unreadable,
                             ordinary_only=ordinary_only)
    budget.check()
    if row is None:
        return None
    if distinguish_unreadable:
        if row[1] is not None:
            try:
                return _transaction_message(account_id, location, row)
            except ValidationError:
                pass
        return UnreadableEvidence(direction=row[3], sender_id=row[4])
    return _transaction_message(account_id, location, row)


def _transaction_message(account_id, location, row):
    return EvidenceMessage(account_id=account_id, location=location, source_revision=row[0],
        text=row[1], sent_at=row[2], direction=row[3], sender_id=row[4],
        upstream_updated_at=row[5], content_hash=row[6], stream_epoch=row[7], source_sequence=row[8])


_EVIDENCE_COLUMNS = """h.canonical_revision,m.text,m.sent_at,m.direction,
    m.sender_platform_user_id,m.upstream_updated_at,m.content_hash,m.winning_stream_epoch,m.winning_source_seq"""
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


def read_incoming_participant_evidence(connection, account_id, locations, budget):
    """Read a bounded page of live messages from known correspondents in this transaction."""
    return {key: message for key, (message, _) in
            read_report_evidence(connection, account_id, locations, budget, incoming_only=True).items()}


REPORT_EVIDENCE_RECORD_COST = 2


def read_report_evidence(connection, account_id, locations, budget, *, incoming_only=False, after=None):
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
    for row in _evidence_page(connection, account_id, requested, incoming_only=incoming_only):
        budget.check()
        key = row["chat_id"], row["message_id"]
        message = _transaction_message(account_id, requested[key], row)
        if after is not None:
            if message.sent_at.timestamp() <= after:
                continue
            budget.consume(REPORT_EVIDENCE_RECORD_COST)
        result[key] = message, bool(row['participant'] and row['sender_platform_user_id'].strip())
    budget.check()
    return result


def incoming_participant_times(connection, account_id, locations):
    """Read the report eligibility and time without returning any message text."""
    if not locations or len(locations) > 64:
        raise ValueError("incoming_evidence_page_limit")
    return {(row["chat_id"], row["message_id"]): datetime.fromisoformat(row["sent_at"])
            for row in _evidence_page(connection, account_id, locations, times_only=True)}


def _evidence_page(connection, account_id, requested, *, times_only=False, incoming_only=True, ordinary_only=False):
    from app.analytics.query_facts import imported_history_kind

    placeholders = ",".join("(?,?)" for _ in requested)
    params = [part for key in requested for part in key]
    columns = "m.sent_at,m.sender_platform_user_id" if times_only else _EVIDENCE_COLUMNS
    participant = "m.direction='inbound' AND length(trim(m.sender_platform_user_id))>0 AND m.sender_platform_user_id=c.platform_user_id"
    restriction = f"AND {participant}" if incoming_only else ""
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
        (*params, account_id, MAX_EVIDENCE_TEXT_CHARS, 4 * MAX_EVIDENCE_TEXT_CHARS),
    )
    for row in rows:
        if (not incoming_only or row["sender_platform_user_id"].strip()) and imported_history_kind(row["event_kind_json"], row["chat_id"]) != "system":
            yield row


def _read_evidence_row(connection, account_id, location, *, exclude_system, incoming_participant=False,
                       distinguish_unreadable=False, ordinary_only=False):
    if incoming_participant:
        return next(_evidence_page(connection, account_id, [(location.conversation_id, location.message_id)],
                                   ordinary_only=ordinary_only), None)
    kind_column = ",m.event_kind_json" if exclude_system else ""
    columns = _EVIDENCE_COLUMNS
    restriction = f'AND {_EVIDENCE_TEXT_BOUNDS}'
    if distinguish_unreadable:
        columns = columns.replace('m.text', f'CASE WHEN {_EVIDENCE_TEXT_BOUNDS} THEN m.text END')
        restriction = ''
    if ordinary_only:
        restriction += " AND m.lifecycle_origin='ordinary'"
    text_bounds = (MAX_EVIDENCE_TEXT_CHARS, MAX_EVIDENCE_TEXT_CHARS * 4)
    location_params = (account_id, location.message_id, location.conversation_id)
    params = (*text_bounds, *location_params) if distinguish_unreadable else (*location_params, *text_bounds)
    row = connection.execute(
        f"""SELECT {columns}{kind_column} FROM {_EVIDENCE_TABLES}
            WHERE m.creator_account_id=? AND m.message_id=? AND m.chat_id=?
              {restriction} {_LIVE_EVIDENCE}
            LIMIT 1""", params,
    ).fetchone()
    if exclude_system and row is not None:
        from app.analytics.query_facts import imported_history_kind
        if imported_history_kind(row['event_kind_json'], location.conversation_id) == 'system':
            return None
    return row
