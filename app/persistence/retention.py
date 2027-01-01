"""Creator-controlled archive lifecycle and durable deletion barriers."""
from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import chain, islice
from time import monotonic
from typing import Any, Callable, Literal

from app.persistence import sqlite_api as sqlite3
from app.persistence.database import EXPIRY_WORK, CanonicalSQLite, canonical_validation_cache, retention_utc_us
from app.persistence.deletion_scope import DAY_US, was_deleted

LEGACY_WORKING_DAYS = 30
WORKING_RAW_MAX_DAYS = 90
PARTICIPANT_ANALYTICS_MAX_DAYS = 90
MANAGED_RECOVERY_MAX_DAYS = 30
EXPIRY_GROUP_SIZE = 50
# Reserve time for change finalization and commit, which run after the group budget.
SWEEP_TRANSACTION_SECONDS = 0.5
PolicyType = Literal["disabled", "finite", "export_and_delete", "indefinite_until_delete"]
ScopeKind = Literal["account", "conversation", "message", "participant"]


class RetentionPolicyError(ValueError):
    """Raised when an archive operation violates a lifecycle invariant."""


@dataclass(frozen=True, slots=True)
class ArchivePolicy:
    creator_account_id: str
    enabled: bool
    policy_type: PolicyType
    finite_horizon_days: int | None
    revision: int
    indefinite_gate_open: bool
    shared: bool = False
    working_days: int = WORKING_RAW_MAX_DAYS

    @property
    def analysis_days(self) -> int | None:
        return kept_days(self) if self.shared and self.enabled else PARTICIPANT_ANALYTICS_MAX_DAYS

    @property
    def source_days(self) -> int | None:
        """A result requiring the message ends when either purpose ends.

        Cleanup can lag behind expiry. The analysis limit never extends
        the time available to use the message itself.
        """
        limit = self.analysis_days
        if limit is None:
            return kept_days(self)
        return min(kept_days(self) or limit, limit)

    @property
    def preview_days(self) -> int:
        """Preview samples have a separate, bounded processing interval."""
        return min(self.source_days or PARTICIPANT_ANALYTICS_MAX_DAYS, PARTICIPANT_ANALYTICS_MAX_DAYS)

    def analysis_cutoff(self, now: datetime) -> datetime | None:
        """Exclude analysis at or before this send time. None means no time limit."""
        days = self.source_days
        return None if days is None else _utc(now) - timedelta(days=days)

    def analysis_due(self, sent_at: datetime) -> datetime | None:
        days = self.source_days
        return None if days is None else _utc(sent_at) + timedelta(days=days)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return _utc(value).isoformat()


def _hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def purge_message_conflicts(connection: sqlite3.Connection, account: str, message_ids: str, *parameters) -> None:
    """Seek each affected ID, even when expiry runs in small batches."""
    connection.execute(
        f"""DELETE FROM entity_conflicts WHERE creator_account_id=? AND entity_kind='message'
            AND entity_id IN ({message_ids})""",
        (account, *parameters),
    )


def production_indefinite_gate_open() -> bool:
    return os.getenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "closed") == "open"


def kept_days(policy: ArchivePolicy, working: int = 1, vault: int = 1) -> int | None:
    """Return how many days a message with these purposes stays, or None for one that stays until it is deleted."""
    if vault and policy.policy_type == "indefinite_until_delete":
        return None
    # Only a finite policy has a horizon.
    return max(policy.working_days * working, (policy.finite_horizon_days or 0) * vault)


def account_retention(connection: sqlite3.Connection, account: str) -> ArchivePolicy:
    """Resolve the current period in the same snapshot as the messages it governs."""
    row = connection.execute("SELECT * FROM archive_policies WHERE creator_account_id=?", (account,)).fetchone()
    if row is None:
        return ArchivePolicy(account, False, "disabled", None, 0, False, working_days=LEGACY_WORKING_DAYS)
    # A closed gate restores the working analysis limit for this account.
    # Other accounts must still be able to advance and erase results.
    return CreatorVaultRetention._policy(row)


def account_kept_days(connection: sqlite3.Connection, account: str) -> int | None:
    policy = account_retention(connection, account)
    if policy.policy_type == "indefinite_until_delete" and not production_indefinite_gate_open():
        raise RetentionPolicyError("indefinite archive policy production gate is closed")
    return kept_days(policy)


def analysis_allowed_sql(connection: sqlite3.Connection, alias: str = "m") -> str:
    """Filter analysis-only removals in a query against the canonical messages."""
    if connection.execute("PRAGMA user_version").fetchone()[0] < 48:
        return "1"
    return f"""NOT EXISTS (SELECT 1 FROM analysis_exclusions x
                 WHERE x.creator_account_id={alias}.creator_account_id AND x.message_id={alias}.message_id)"""


def analysis_excluded(connection: sqlite3.Connection, account: str, message_id: str) -> bool:
    return connection.execute("PRAGMA user_version").fetchone()[0] >= 48 and connection.execute(
        "SELECT 1 FROM analysis_exclusions WHERE creator_account_id=? AND message_id=?",
        (account, message_id),
    ).fetchone() is not None


def due_until(days: int | None, now: datetime) -> int:
    """Return the time in microseconds of the newest message that is due at that moment."""
    if days is None:
        return -(2**63)
    # With no valid purpose even a future-dated message must be removed.
    return retention_utc_us(_iso(now)) - days * DAY_US if days else 2**63 - 1


def oldest_eligible_at(connection: sqlite3.Connection, account: str, policy: ArchivePolicy,
                       now: datetime, *, analysis: bool = False) -> datetime | None:
    """Seek the first live message in each indexed purpose range."""
    allowed = analysis_allowed_sql(connection) if analysis else "1"
    first = []
    for working, vault in ((0, 1), (1, 0), (1, 1)):
        cutoff = due_until(kept_days(policy, working, vault), now)
        if analysis:
            cutoff = max(cutoff, due_until(policy.analysis_days, now))
        row = connection.execute(
            f"""SELECT a.source_event_at FROM archive_membership a
                CROSS JOIN account_messages m USING (creator_account_id,message_id)
                WHERE a.creator_account_id=? AND a.working_purpose=? AND a.vault_purpose=?
                  AND retention_utc_us(a.source_event_at)>? AND m.is_deleted=0 AND {allowed}
                ORDER BY retention_utc_us(a.source_event_at),a.message_id LIMIT 1""",
            (account, working, vault, cutoff),
        ).fetchone()
        if row:
            first.append(datetime.fromisoformat(row[0]).astimezone(timezone.utc))
    return min(first, default=None)


def storage_heads(database, account, *, creator=True, connection=None):
    """Fingerprint only the rows that determine the current settings responses."""
    if connection is None:
        with database.read_snapshot() as db:
            return storage_heads(database, account, creator=creator, connection=db)

    def cut(*queries):
        rows = [tuple(connection.execute(sql, (account,)).fetchone() or ()) for sql in queries]
        return hashlib.sha256(json.dumps(rows).encode()).hexdigest()

    history = cut("SELECT * FROM history_settings WHERE creator_account_id=?")
    vault = None
    if creator:
        vault = cut("SELECT * FROM archive_policies WHERE creator_account_id=?",
            "SELECT sent_at FROM account_messages WHERE creator_account_id=? AND is_deleted=0 ORDER BY sent_at LIMIT 1",
            "SELECT target_revision,completed_revision FROM derived_deletion_work WHERE creator_account_id=?",
            """SELECT o.operation_id,o.status,o.deletion_revision,
                   (SELECT completed_at FROM projection_work WHERE creator_account_id=o.creator_account_id
                    AND work_kind='reseed' AND conversation_id IS NULL AND created_at=o.requested_at
                    ORDER BY work_id DESC LIMIT 1),
                   (SELECT 1 FROM derived_deletion_acknowledgements WHERE operation_id=o.operation_id
                    AND creator_account_id=o.creator_account_id AND deletion_revision=o.deletion_revision)
               FROM managed_deletion_operations o WHERE creator_account_id=? AND status!='complete'
               ORDER BY requested_at DESC LIMIT 1""") + str(int(production_indefinite_gate_open()))
    return dict(history=history, vault=vault)


class CreatorVaultRetention:
    """Canonical archive policy, expiry, import, and deletion operations."""

    def __init__(
        self,
        database: CanonicalSQLite,
        *,
        indefinite_gate: Callable[[], bool] = production_indefinite_gate_open,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.database = database
        self._indefinite_gate = indefinite_gate
        self._clock = clock

    def policy(self, creator_account_id: str) -> ArchivePolicy:
        now = _iso(self._clock())
        with self.database.transaction() as connection:
            self._ensure_policy(connection, creator_account_id, now)
            row = connection.execute(
                "SELECT * FROM archive_policies WHERE creator_account_id=?",
                (creator_account_id,),
            ).fetchone()
            assert row is not None
            return self._policy(row, gate_open=self._indefinite_gate())

    def oldest_message_at(self, account: str) -> datetime | None:
        with self.database.read_snapshot() as db:
            return oldest_eligible_at(db, account, account_retention(db, account), self.now())

    def set_policy(
        self,
        creator_account_id: str,
        policy_type: PolicyType,
        *,
        finite_horizon_days: int | None = None,
        creator_action_ref: str,
        expected_revision: int | None = None,
        sweep_seconds: float = math.inf,
    ) -> ArchivePolicy | None:
        """Return None if the writer needs another turn to finish the previous period's cleanup."""
        if not creator_action_ref.strip():
            raise RetentionPolicyError("creator action reference is required")
        if policy_type == "finite":
            if finite_horizon_days is None or finite_horizon_days <= 0:
                raise RetentionPolicyError("finite archive policy requires a positive horizon")
        elif finite_horizon_days is not None:
            raise RetentionPolicyError("only finite archive policy accepts a horizon")
        gate_open = self._indefinite_gate()
        if policy_type == "indefinite_until_delete" and not gate_open:
            raise RetentionPolicyError("indefinite archive policy production gate is closed")
        account = creator_account_id
        with self.database.deletion_transaction(account) as connection:
            current = self.now()
            now = _iso(current)
            self._ensure_policy(connection, account, now)
            row = connection.execute(
                "SELECT * FROM archive_policies WHERE creator_account_id=?", (account,)
            ).fetchone()
            old = self._policy(row, gate_open=gate_open)
            if expected_revision is not None and old.revision != expected_revision:
                raise RetentionPolicyError("archive_policy_changed")
            enabled = policy_type != "disabled"
            supports_shared = gate_open and "shared_archive" in row.keys()
            new = ArchivePolicy(account, enabled, policy_type, finite_horizon_days,
                                old.revision + 1, policy_type == "indefinite_until_delete",
                                supports_shared and policy_type != "export_and_delete", old.working_days)
            # Retire expired sources under the old decision. The final check and
            # change share the write lock, including against a concurrent import.
            if due_until(kept_days(new), current) < due_until(kept_days(old), current):
                due = self._due_messages(connection, account, old, current)
                with canonical_validation_cache(connection):
                    _, finished = self._expire_messages(connection, account, due, now, monotonic() + sweep_seconds)
                if not finished:
                    return None
            if due_until(new.source_days, current) < due_until(old.source_days, current):
                from app.persistence.contributions import retire_expired
                retire_expired(connection, current, account)
            if connection.execute("PRAGMA user_version").fetchone()[0] >= 33:
                # An earlier sweep may still be waiting for inbox replay.
                connection.execute(
                    f"""UPDATE projection_work SET erase=1
                        WHERE creator_account_id=? AND completed_at IS NULL AND {EXPIRY_WORK}""",
                    (account,),
                )
            connection.execute(
                """UPDATE archive_policies
                   SET vault_enabled=?,policy_type=?,finite_horizon_days=?,activated_at=?,
                       creator_action_ref=?,policy_revision=?,indefinite_gate_state=?,updated_at=?
                   WHERE creator_account_id=?""",
                (int(enabled), policy_type, finite_horizon_days, now if enabled else None,
                 creator_action_ref, new.revision, "open" if new.indefinite_gate_open else "closed",
                 now, account),
            )
            if "shared_archive" in row.keys():
                connection.execute("UPDATE archive_policies SET shared_archive=? WHERE creator_account_id=?",
                                   (int(new.shared), account))
            if enabled != old.enabled:
                self._update_membership(connection, account, enabled, new.revision, now)
            if supports_shared:
                self._invalidate_analysis(connection, account, now)
            if policy_type == "finite" or supports_shared:
                self._enforce_in_transaction(connection, account, current, sweep_seconds if supports_shared else math.inf)
            return new

    @staticmethod
    def _update_membership(connection, account, enabled, revision, now):
        connection.execute(
            """UPDATE archive_membership SET vault_purpose=?,vault_policy_revision=?,updated_at=?
               WHERE creator_account_id=?""", (int(enabled), revision if enabled else None, now, account),
        )

    @staticmethod
    def _invalidate_analysis(connection, account, now, message_id=None):
        """Publish the new decision to the same consumers as a change of source."""
        if message_id is None:
            connection.execute("INSERT INTO canonical_change_requests VALUES (?,'account','')", (account,))
        connection.execute("INSERT INTO analytics_change_source_requests VALUES (?,?,?,1,1)",
                           (account, "account" if message_id is None else "message", message_id or "*"))
        connection.execute("UPDATE account_heads SET canonical_revision=canonical_revision+1,updated_at=? "
                           "WHERE creator_account_id=?", (now, account))
        # Use the existing removal notification to invalidate open results
        # even when an exclusion leaves the original message in the inbox.
        connection.execute(
            """INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,created_at,erase)
               SELECT creator_account_id,canonical_revision,'entity',?,1 FROM account_heads
               WHERE creator_account_id=?""", (now, account),
        )

    def exclude_analysis(self, account: str, message_id: str) -> None:
        """Remove results for one message without deleting the original or changing its archive choice."""
        from app.persistence.contributions import retire_scope

        with self.database.deletion_transaction(account) as connection:
            now = _iso(self.now())
            self._ensure_policy(connection, account, now)
            if not connection.execute(
                "INSERT OR IGNORE INTO analysis_exclusions VALUES (?,?)", (account, message_id)
            ).rowcount:
                return
            retire_scope(connection, account, "message", message_id)
            connection.execute("UPDATE archive_policies SET policy_revision=policy_revision+1 "
                               "WHERE creator_account_id=?", (account,))
            self._invalidate_analysis(connection, account, now, message_id)

    def unlink(self, creator_account_id: str, *, provenance: str = "unlink_delete",
               expected_revision: int | None = None) -> int:
        return self._delete_scope(creator_account_id, "account", "*", provenance, unlink=True,
                                  expected_revision=expected_revision)

    def delete_message(self, creator_account_id: str, message_id: str, *, provenance: str = "creator_delete") -> int:
        return self._delete_scope(creator_account_id, "message", message_id, provenance)

    def delete_conversation(self, creator_account_id: str, conversation_id: str, *, provenance: str = "creator_delete") -> int:
        return self._delete_scope(creator_account_id, "conversation", conversation_id, provenance)

    def delete_participant(self, creator_account_id: str, participant_id: str, *, provenance: str = "creator_delete") -> int:
        return self._delete_scope(creator_account_id, "participant", participant_id, provenance)

    def delete_all(self, creator_account_id: str, *, provenance: str = "creator_delete") -> int:
        return self._delete_scope(creator_account_id, "account", "*", provenance)

    def now(self) -> datetime:
        return self._clock()

    def enforce(self, creator_account_id: str, *, now: datetime | None = None) -> list[str]:
        return self.enforce_within(creator_account_id, math.inf, now=now)[0]

    def enforce_within(self, creator_account_id: str, seconds: float, *,
                       now: datetime | None = None) -> tuple[list[str], bool]:
        """Remove what is due in one transaction that ends after the group that reaches the time limit.

        Return the removed messages and whether the work is done. Only a transaction that removed something
        leaves work for another one.
        """
        current = now or self.now()
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        with self.database.deletion_transaction(creator_account_id) as connection:
            return self._enforce_in_transaction(connection, creator_account_id, current, seconds)

    def _enforce_in_transaction(
        self, connection: sqlite3.Connection, creator_account_id: str, current: datetime,
        seconds: float = math.inf,
    ) -> tuple[list[str], bool]:
        deadline = monotonic() + seconds
        from app.persistence.contributions import retire_expired
        retire_expired(connection, current, creator_account_id, source_sweep=True)
        self._ensure_policy(connection, creator_account_id, _iso(current))
        row = connection.execute(
            "SELECT * FROM archive_policies WHERE creator_account_id=?",
            (creator_account_id,),
        ).fetchone()
        assert row is not None
        # Gate rollback restricts reads and analysis. Maintenance must still
        # run for every account without changing an existing message choice.
        policy = self._policy(row, gate_open=self._indefinite_gate())
        due = self._due_messages(connection, creator_account_id, policy, current)
        cutoff = _iso(current - timedelta(days=MANAGED_RECOVERY_MAX_DAYS))
        with canonical_validation_cache(connection):
            # An import that came after `current` was read is older than the barrier that removes it.
            removed_at = _iso(max(current, self.now()))
            expired, finished = self._expire_messages(connection, creator_account_id, due, removed_at, deadline)
            if not finished:
                return expired, False
            while connection.execute(
                """DELETE FROM raw_ingest_events WHERE rowid IN (
                       SELECT rowid FROM raw_ingest_events WHERE creator_account_id=? AND committed_at<? LIMIT ?)""",
                (creator_account_id, cutoff, EXPIRY_GROUP_SIZE),
            ).rowcount == EXPIRY_GROUP_SIZE:
                if monotonic() >= deadline:
                    return expired, False
        connection.execute("DELETE FROM snapshot_uploads WHERE creator_account_id=? AND created_at<?",
                           (creator_account_id, cutoff))
        connection.execute("DELETE FROM committed_snapshots WHERE creator_account_id=? AND committed_at<?",
                           (creator_account_id, cutoff))
        return expired, True

    @staticmethod
    def _due_messages(connection: sqlite3.Connection, account: str, policy: ArchivePolicy,
                      current: datetime) -> Iterator[tuple[str, str]]:
        """Walk the due index in fixed order. Finish each query before deleting its results."""
        for working, vault in ((0, 0), (0, 1), (1, 0), (1, 1)):
            cutoff = due_until(kept_days(policy, working, vault), current)
            after = (-(2**63), "")
            while True:
                rows = connection.execute(
                    """SELECT m.chat_id,a.message_id,retention_utc_us(a.source_event_at)
                       FROM archive_membership AS a CROSS JOIN account_messages AS m USING(creator_account_id,message_id)
                       WHERE a.creator_account_id=? AND a.working_purpose=? AND a.vault_purpose=?
                         AND retention_utc_us(a.source_event_at)<=?
                         AND (retention_utc_us(a.source_event_at),a.message_id)>(?,?)
                       ORDER BY retention_utc_us(a.source_event_at),a.message_id LIMIT ?""",
                    (account, working, vault, cutoff, *after, EXPIRY_GROUP_SIZE + 1),
                ).fetchall()
                for chat, message, _ in rows:
                    yield chat, message
                if len(rows) <= EXPIRY_GROUP_SIZE:
                    break
                after = (rows[-1][2], rows[-1][1])

    @staticmethod
    def _expire_messages(connection: sqlite3.Connection, account: str, due: Iterable[tuple[str, str]],
                         now: str, deadline: float) -> tuple[list[str], bool]:
        """Remove messages in groups, each with its own barrier, and queue one replay per chat."""
        rows = iter(due)
        first = next(rows, None)
        if first is None:
            return [], True
        head, revision = connection.execute(
            """SELECT canonical_revision,(SELECT COALESCE(MAX(deletion_revision),0) FROM deletion_barriers
                                          WHERE creator_account_id=?1)
               FROM account_heads WHERE creator_account_id=?1""", (account,),
        ).fetchone()
        chats: dict[str, list[str]] = {}
        expired: list[str] = []
        removed = 0
        while first is not None and (not removed or monotonic() < deadline):
            group = []
            for chat_id, message_id in chain((first,), islice(rows, EXPIRY_GROUP_SIZE - 1)):
                chats.setdefault(chat_id, []).append(message_id)
                group.append(message_id)
            keys = json.dumps(group)
            # The barrier triggers read the message, so its row goes afterwards.
            connection.execute(
                """INSERT INTO deletion_barriers(
                       creator_account_id,scope_kind,scope_key,deletion_revision,deleted_at,provenance)
                   SELECT ?,'message',value,?+key,?,'retention_expiry' FROM json_each(?) WHERE 1
                   ON CONFLICT(creator_account_id,scope_kind,scope_key) DO UPDATE SET
                       deletion_revision=excluded.deletion_revision,deleted_at=excluded.deleted_at,
                       provenance=excluded.provenance""",
                (account, revision + len(expired) + 1, now, keys),
            )
            # The delete triggers retire the results that used the message.
            removed += connection.execute(
                """DELETE FROM account_messages WHERE creator_account_id=?
                   AND message_id IN (SELECT value FROM json_each(?))""", (account, keys),
            ).rowcount
            expired += group
            first = next(rows, None)
        # Each barrier trigger queued a full replay at a revision of its own. Any other number of them stays,
        # because a full replay takes longer but leaves nothing out.
        queued = """projection_work WHERE creator_account_id=? AND canonical_revision>?
                    AND work_kind='reseed' AND conversation_id IS NULL AND completed_at IS NULL"""
        if connection.execute(f"SELECT count(*) FROM {queued}", (account, head)).fetchone()[0] == len(expired):
            connection.execute(f"DELETE FROM {queued}", (account, head))
        keyed = connection.execute("PRAGMA user_version").fetchone()[0] >= 33
        connection.executemany(
            f"""INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,
                                            conversation_id,created_at{",message_ids" if keyed else ""})
                SELECT creator_account_id,canonical_revision,'entity',?,?{",?" if keyed else ""}
                FROM account_heads WHERE creator_account_id=?""",
            [(chat_id, now, *([json.dumps(ids)] if keyed else ()), account) for chat_id, ids in chats.items()],
        )
        purge_message_conflicts(connection, account, "SELECT value FROM json_each(?)", json.dumps(expired))
        return expired, first is None

    def import_message(self, creator_account_id: str, *, action_ref: str,
                       message: dict[str, Any], conversation: dict[str, Any]) -> None:
        from app.persistence.history import HistoryRepository

        if not action_ref.strip():
            raise RetentionPolicyError("creator import action reference is required")
        with self.database.transaction() as connection:
            current = self.now()
            now = _iso(current)
            self._ensure_policy(connection, creator_account_id, now)
            policy = account_retention(connection, creator_account_id)
            if not policy.enabled:
                raise RetentionPolicyError("creator import requires an enabled archive policy")
            chat_id = str(conversation["chat_id"])
            # Import is another delivery of the original message. Its timestamp
            # cannot move forward just because it arrived through another path.
            if was_deleted(connection, creator_account_id, chat_id, message=message["message_id"],
                           participant=message["sender_platform_user_id"], at=message["sent_at"], imported_at=now):
                raise RetentionPolicyError("message was deleted")
            days = account_kept_days(connection, creator_account_id)
            if retention_utc_us(message["sent_at"]) <= due_until(days, current):
                raise RetentionPolicyError("message is outside the archive period")
            chat = {
                "chat_id": chat_id,
                "record_kind": conversation.get("record_kind", "full"),
                "platform_user_id": conversation.get("platform_user_id"),
                "display_name": conversation.get("display_name"),
                "updated_at": conversation.get("updated_at", now),
            }
            connection.execute(
                """INSERT INTO account_chats(
                       creator_account_id,chat_id,record_kind,platform_user_id,display_name,
                       upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,
                       winning_event_id,is_deleted,updated_at,lifecycle_origin,lifecycle_started_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,0,?,'creator_import',?)
                   ON CONFLICT(creator_account_id,chat_id) DO NOTHING""",
                (creator_account_id, chat_id, chat["record_kind"], chat["platform_user_id"],
                 chat["display_name"], chat["updated_at"], _hash(chat), 0, 0,
                 f"creator-import:{action_ref}", now, now),
            )
            clean = dict(message)
            clean.pop("record_kind", None)
            clean["sent_at"] = _iso(datetime.fromisoformat(clean["sent_at"])).replace("+00:00", "Z")
            connection.execute(
                """INSERT INTO account_messages(
                       creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,
                       direction,upstream_updated_at,content_hash,winning_stream_epoch,
                       winning_source_seq,winning_event_id,is_deleted,updated_at,
                       lifecycle_origin,lifecycle_started_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?,'creator_import',?)""",
                (creator_account_id, clean["message_id"], chat_id,
                 clean["sender_platform_user_id"], clean["text"], clean["sent_at"],
                 clean["direction"], clean.get("upstream_updated_at"), _hash(clean), 0, 0,
                 f"creator-import:{action_ref}", now, now),
            )
            revision = HistoryRepository._canonical_revision(connection, creator_account_id, now)
            if connection.execute("PRAGMA user_version").fetchone()[0] < 33:
                self._queue_reseed(connection, creator_account_id, now)
            else:
                connection.execute(
                    """INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,
                           conversation_id,created_at,message_ids) VALUES (?,?,'entity',?,?,json_array(?))""",
                    (creator_account_id, revision, chat_id, now, clean["message_id"]),
                )

    def barriers(self, creator_account_id: str) -> list[dict[str, Any]]:
        with self.database.read() as connection:
            return [dict(row) for row in connection.execute(
                """SELECT * FROM deletion_barriers WHERE creator_account_id=?
                   ORDER BY deletion_revision,scope_kind,scope_key""", (creator_account_id,))]

    def _delete_scope(self, creator_account_id: str, scope_kind: ScopeKind,
                      scope_key: str, provenance: str, *, unlink: bool = False,
                      expected_revision: int | None = None) -> int:
        if not provenance.strip():
            raise RetentionPolicyError("deletion provenance is required")
        now = self._clock()
        with self.database.deletion_transaction(creator_account_id) as connection:
            from app.core.lifecycle_receipts import begin_canonical, end_canonical, enabled
            begin_canonical(connection, creator_account_id, "creator_vault", f"{scope_kind}:{scope_key}")
            self._ensure_policy(connection, creator_account_id, _iso(now))
            if unlink:
                policy = connection.execute(
                    "SELECT * FROM archive_policies WHERE creator_account_id=?", (creator_account_id,),
                ).fetchone()
                if expected_revision is not None and policy["policy_revision"] != expected_revision:
                    raise RetentionPolicyError("archive_policy_changed")
                connection.execute(
                    """UPDATE archive_policies SET vault_enabled=0,policy_type='disabled',finite_horizon_days=NULL,
                       activated_at=NULL,creator_action_ref=?,policy_revision=policy_revision+1,
                       indefinite_gate_state='closed',shared_archive=0,updated_at=?
                       WHERE creator_account_id=?""", (provenance, _iso(now), creator_account_id),
                )
            revision = self._record_barrier(connection, creator_account_id, scope_kind,
                                            scope_key, provenance, now)
            self._purge_scope(connection, creator_account_id, scope_kind, scope_key)
            if enabled():
                head = connection.execute(
                    "SELECT canonical_revision FROM account_heads WHERE creator_account_id=?",
                    (creator_account_id,),
                ).fetchone()
                end_canonical(connection, int(head[0]))
            return revision

    @staticmethod
    def _ensure_policy(connection: sqlite3.Connection, creator_account_id: str, now: str) -> None:
        # Even an ignored head insert runs the account's change tracking triggers.
        if connection.execute(
            "SELECT 1 FROM account_heads JOIN archive_policies USING(creator_account_id) WHERE creator_account_id=?",
            (creator_account_id,),
        ).fetchone():
            return
        connection.execute(
            "INSERT OR IGNORE INTO account_heads(creator_account_id,updated_at) VALUES (?,?)",
            (creator_account_id, now),
        )
        connection.execute(
            "INSERT OR IGNORE INTO archive_policies(creator_account_id,updated_at) VALUES (?,?)",
            (creator_account_id, now),
        )

    @staticmethod
    def _purge_raw_scope(connection, account, kind, key, owned):
        """A live deletion removes all matching events, even those with no canonical row."""
        where = "creator_account_id=?"
        parameters = [account]
        if kind != "account":
            keys = [(kind, key), *(("conversation", chat) for chat in owned)]
            where = """rowid IN (
                SELECT e.rowid FROM json_each(?) k CROSS JOIN raw_event_references r
                CROSS JOIN raw_ingest_events e
                USING(creator_account_id, agent_installation_id, agent_stream_id, event_id)
                WHERE r.creator_account_id=? AND r.scope_kind=json_extract(k.value,'$[0]')
                  AND r.scope_key=json_extract(k.value,'$[1]'))"""
            parameters.insert(0, json.dumps(keys))
        count, newest = connection.execute(
            f"""SELECT count(*),max(CASE WHEN json_extract(event_json,'$.change.type')='message.upsert'
                         THEN retention_utc_us_or_null(json_extract(event_json,'$.change.message.sent_at')) END)
                FROM raw_ingest_events WHERE {where}""", parameters,
        ).fetchone()
        if count:
            connection.execute(f"DELETE FROM raw_ingest_events WHERE {where}", parameters)
        return newest

    @staticmethod
    def _record_barrier(connection: sqlite3.Connection, creator_account_id: str,
                        scope_kind: ScopeKind, scope_key: str, provenance: str,
                        now: datetime) -> int:
        conversations = CreatorVaultRetention._deletion_conversations(
            connection, creator_account_id, scope_kind, scope_key
        )
        # Never reopen an interval on clock rollback, including a deliberate
        # import already in the store when its creator requests deletion.
        previous, revision = connection.execute(
            """SELECT (SELECT deleted_at FROM deletion_barriers
                       WHERE creator_account_id=?1 AND scope_kind=?2 AND scope_key=?3),
                      COALESCE(MAX(deletion_revision),0)+1 FROM deletion_barriers WHERE creator_account_id=?1""",
            (creator_account_id, scope_kind, scope_key),
        ).fetchone()
        if previous:
            now = max(now, datetime.fromisoformat(previous))
        current = connection.execute("PRAGMA user_version").fetchone()[0] >= 41
        owned = []
        refresh = []
        if scope_kind == "participant" and current:
            # The barrier trigger creates missing mappings. Only a live deletion
            # can advance existing ones after checking current ownership.
            for chat, mapped in connection.execute(
                """SELECT DISTINCT c.chat_id, EXISTS (
                       SELECT 1 FROM participant_deletion_chat_scopes p
                       WHERE p.creator_account_id=c.creator_account_id
                         AND p.participant_scope_key=c.participant_scope_key AND p.chat_id=c.chat_id)
                   FROM participant_deletion_candidates c
                   WHERE c.creator_account_id=? AND c.participant_scope_key=?""", (creator_account_id, scope_key)):
                owned.append(chat)
                if mapped:
                    refresh.append(chat)
            # The site uses the participant ID as the chat ID. Prefer evidence of a different owner.
            if scope_key not in owned and not connection.execute(
                """SELECT 1 FROM account_chats WHERE creator_account_id=?1 AND chat_id=?2 AND platform_user_id<>?2
                   UNION ALL SELECT 1 FROM account_messages WHERE creator_account_id=?1 AND chat_id=?2
                       AND direction='inbound' AND sender_platform_user_id<>?2
                   UNION ALL SELECT 1 FROM snapshot_chat_records WHERE creator_account_id=?1 AND chat_id=?2
                       AND is_tombstone=0 AND platform_user_id<>?2
                   UNION ALL SELECT 1 FROM snapshot_message_records WHERE creator_account_id=?1 AND chat_id=?2
                       AND is_tombstone=0 AND direction='inbound' AND sender_platform_user_id<>?2
                   LIMIT 1""", (creator_account_id, scope_key),
            ).fetchone():
                owned.append(scope_key)
                refresh.append(scope_key)
                if scope_key not in conversations and connection.execute(
                    "SELECT 1 FROM account_chats WHERE creator_account_id=? AND chat_id=?",
                    (creator_account_id, scope_key),
                ).fetchone():
                    conversations.append(scope_key)
        where = "creator_account_id=?"
        parameters = [creator_account_id]
        if scope_kind == "message":
            where += " AND message_id=? AND lifecycle_origin='creator_import'"
            parameters.append(scope_key)
        elif conversations is not None:
            where += " AND chat_id IN (SELECT value FROM json_each(?))"
            parameters.append(json.dumps(conversations))
        if scope_kind == "participant" and current:
            # In a mixed chat, other people's sends must not extend this cutoff.
            where += " AND (sender_platform_user_id=? OR chat_id IN (SELECT value FROM json_each(?)))"
            parameters.extend([scope_key, json.dumps(owned)])
        sent, imported = connection.execute(
            f"""SELECT max(retention_utc_us_or_null(sent_at)),
                       max(CASE WHEN lifecycle_origin='creator_import' THEN retention_utc_us_or_null(lifecycle_started_at) END)
                FROM account_messages WHERE {where}""", parameters,
        ).fetchone()
        raw = None
        if current and scope_kind != "message":
            raw = CreatorVaultRetention._purge_raw_scope(connection, creator_account_id, scope_kind, scope_key, owned)
        for instant in (sent, imported, raw):
            if instant is not None:
                now = max(now, datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=instant))
        if scope_kind == "participant":
            # The barrier erases owned chats before _purge_scope sees the sender's remaining messages.
            if not current:
                owned = [row[0] for row in connection.execute(
                    "SELECT chat_id FROM account_chats WHERE creator_account_id=? AND platform_user_id=?",
                    (creator_account_id, scope_key),
                )]
            purge_message_conflicts(connection, creator_account_id,
                """SELECT message_id FROM account_messages WHERE creator_account_id=?
                   AND chat_id IN (SELECT value FROM json_each(?))""", creator_account_id, json.dumps(owned))
        # The prior cutoff already tells us which set of deletion triggers to prepare.
        if previous:
            connection.execute(
                """UPDATE deletion_barriers SET deletion_revision=?,deleted_at=?,provenance=?
                   WHERE creator_account_id=? AND scope_kind=? AND scope_key=?""",
                (revision, _iso(now), provenance, creator_account_id, scope_kind, scope_key),
            )
        else:
            connection.execute(
                """INSERT INTO deletion_barriers(
                       creator_account_id,scope_kind,scope_key,deletion_revision,deleted_at,provenance)
                   VALUES (?,?,?,?,?,?)""",
                (creator_account_id, scope_kind, scope_key, revision, _iso(now), provenance),
            )
        if refresh:
            connection.executemany("INSERT INTO participant_deletion_refresh VALUES (?,?,?,?,?)",
                ((creator_account_id, scope_key, chat, revision, _iso(now)) for chat in refresh))
        if conversations is not None:
            CreatorVaultRetention._scope_barrier_replay(
                connection, creator_account_id, conversations, _iso(now), scope_kind, scope_key,
            )
        return revision

    @staticmethod
    def _deletion_conversations(connection, account, kind, key):
        if kind == "account":
            return None
        if kind == "conversation":
            return [key]
        if kind == "message":
            rows = connection.execute(
                "SELECT chat_id FROM account_messages WHERE creator_account_id=? AND message_id=?",
                (account, key),
            )
        else:
            rows = connection.execute(
                # Deduplicate after the seeks. A merge can scan the account in chat order.
                """SELECT DISTINCT chat_id FROM (
                       SELECT chat_id FROM account_chats
                       WHERE creator_account_id=? AND platform_user_id=?
                       UNION ALL
                       SELECT chat_id FROM account_messages
                       WHERE creator_account_id=? AND sender_platform_user_id=?
                       UNION ALL
                       SELECT p.chat_id FROM participant_deletion_chat_scopes p
                       CROSS JOIN account_chats c INDEXED BY canonical_change_fan_chats
                       USING(creator_account_id,chat_id)
                       WHERE p.creator_account_id=? AND p.participant_scope_key=? AND c.platform_user_id IS NULL
                   ) ORDER BY chat_id""",
                (account, key, account, key, account, key),
            )
        return [row[0] for row in rows]

    @staticmethod
    def _scope_barrier_replay(connection, account, conversations, now, kind, key):
        # The barrier trigger allocates a fresh canonical revision in this transaction.
        revision = connection.execute(
            "SELECT canonical_revision FROM account_heads WHERE creator_account_id=?",
            (account,),
        ).fetchone()[0]
        conversations = conversations or [None]
        if connection.execute("PRAGMA user_version").fetchone()[0] < 33:
            connection.execute(
                """DELETE FROM projection_work
                   WHERE creator_account_id=? AND canonical_revision=?
                     AND work_kind='reseed' AND conversation_id IS NULL AND completed_at IS NULL""",
                (account, revision),
            )
            connection.executemany(
                """INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,conversation_id,created_at)
                   VALUES (?,?,'entity',?,?)""",
                [(account, revision, conversation, now) for conversation in conversations],
            )
            return
        message_ids = json.dumps([key]) if kind == "message" else None
        first, *rest = conversations
        scoped = connection.execute(
            """UPDATE projection_work SET work_kind='entity',conversation_id=?,message_ids=?,erase=1
               WHERE creator_account_id=? AND canonical_revision=?
                 AND work_kind='reseed' AND conversation_id IS NULL AND completed_at IS NULL""",
            (first, message_ids, account, revision),
        )
        if scoped.rowcount != 1:
            raise RetentionPolicyError("expected one pending deletion work item")
        connection.executemany(
            """INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,
                                           conversation_id,created_at,message_ids,erase)
               VALUES (?,?,'entity',?,?,?,1)""",
            [(account, revision, conversation, now, message_ids) for conversation in rest],
        )
        if kind == "participant":
            # The barrier already removed owned chats. Only authored messages remain.
            # Seek by sender before grouping by chat.
            connection.execute(
                """UPDATE projection_work AS work SET message_ids=remaining.ids
                   FROM (SELECT chat_id,json_group_array(message_id) AS ids
                         FROM account_messages INDEXED BY canonical_change_fan_messages
                         WHERE creator_account_id=? AND sender_platform_user_id=?
                         GROUP BY chat_id) AS remaining
                   WHERE work.creator_account_id=? AND work.canonical_revision=?
                     AND work.conversation_id=remaining.chat_id""",
                (account, key, account, revision),
            )

    @staticmethod
    def _purge_scope(connection: sqlite3.Connection, creator_account_id: str,
                     scope_kind: ScopeKind, scope_key: str) -> None:
        from app.persistence.contributions import retire_scope
        retire_scope(connection, creator_account_id, scope_kind, scope_key)
        if scope_kind == "account":
            connection.execute("DELETE FROM entity_conflicts WHERE creator_account_id=? AND entity_kind='message'",
                               (creator_account_id,))
            connection.execute("DELETE FROM account_messages WHERE creator_account_id=?", (creator_account_id,))
            connection.execute("DELETE FROM account_chats WHERE creator_account_id=?", (creator_account_id,))
            return
        # The mapping already erased owned chats. Only a sender in another chat needs a second purge.
        if scope_kind == "participant" and not connection.execute(
            "SELECT 1 FROM account_messages WHERE creator_account_id=? AND sender_platform_user_id=? LIMIT 1",
            (creator_account_id, scope_key),
        ).fetchone():
            return
        column = {"message": "message_id", "conversation": "chat_id",
                  "participant": "sender_platform_user_id"}[scope_kind]
        purge_message_conflicts(connection, creator_account_id,
            f"SELECT message_id FROM account_messages WHERE creator_account_id=? AND {column}=?",
            creator_account_id, scope_key)
        connection.execute(
            f"DELETE FROM account_messages WHERE creator_account_id=? AND {column}=?",
            (creator_account_id, scope_key),
        )
        if scope_kind == "conversation":
            connection.execute("DELETE FROM account_chats WHERE creator_account_id=? AND chat_id=?",
                               (creator_account_id, scope_key))

    @staticmethod
    def _queue_reseed(connection: sqlite3.Connection, creator_account_id: str, now: str) -> None:
        row = connection.execute(
            "SELECT canonical_revision FROM account_heads WHERE creator_account_id=?",
            (creator_account_id,),
        ).fetchone()
        if row is not None:
            connection.execute(
                """INSERT OR IGNORE INTO projection_work(
                       creator_account_id,canonical_revision,work_kind,conversation_id,created_at)
                   VALUES (?,?,'reseed',NULL,?)""",
                (creator_account_id, int(row[0]), now),
            )

    @staticmethod
    def _policy(row: sqlite3.Row, *, gate_open: bool | None = None) -> ArchivePolicy:
        return ArchivePolicy(
            creator_account_id=str(row["creator_account_id"]),
            enabled=bool(row["vault_enabled"]),
            policy_type=str(row["policy_type"]),  # type: ignore[arg-type]
            finite_horizon_days=(None if row["finite_horizon_days"] is None
                                 else int(row["finite_horizon_days"])),
            revision=int(row["policy_revision"]),
            indefinite_gate_open=row["indefinite_gate_state"] == "open",
            working_days=row["working_days"] if "working_days" in row.keys() else LEGACY_WORKING_DAYS,
            shared=("shared_archive" in row.keys() and bool(row["shared_archive"])
                    and (production_indefinite_gate_open() if gate_open is None else gate_open)),
        )
