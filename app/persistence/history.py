"""Authoritative protocol-v2 history ingestion and account-level canonical state."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from threading import BoundedSemaphore, Lock
from collections.abc import Callable
from contextlib import ExitStack
from app.persistence import sqlite_api as sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, NamedTuple
from uuid import UUID, uuid4

from app.persistence.database import (
    CHANGE_VIEWS_KEPT,
    INBOX_SPACE, inbox_title,
    PROJECTION_KEY_SCOPE,
    READING_ROWS_REMOVED,
    REPLAYED_ROWS_REMOVED,
    CanonicalSQLite,
    LocalSQLite,
    ProjectionsSQLite,
    SQLiteFileChangedError,
    observing_damage,
    retention_utc_us,
)
from app.persistence.managed_recovery import migration_backups_dir, remove_set_aside_stores
from app.persistence.migrations import MigrationChecksumError, MigrationRunner, can_pass, is_unreadable
from app.persistence.message_observations import observe_message, observe_snapshot
from app.persistence.deletion_scope import was_deleted
from app.persistence.retention import RetentionPolicyError, account_kept_days, due_until, purge_message_conflicts
from app.persistence.catchup import CatchupLedger, CatchupEvidenceError


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _hash(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def mark_stored_versions(connection, account_id, items, *, key="message_id") -> None:
    """Mark only the messages in this page, including marks made after projection."""
    marked = {row[0] for row in connection.execute(
        """SELECT entity_id FROM entity_conflicts WHERE creator_account_id=?
           AND entity_kind='message' AND entity_id IN (SELECT value FROM json_each(?))
           AND reason='stored_version_kept'""",
        (account_id, _json([item[key] for item in items])),
    )}
    for item in items:
        if item[key] in marked:
            item["stored_version_kept"] = True


def _iso(value: datetime | str) -> str:
    if isinstance(value, str):
        return value
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.isoformat()


_REFRESH_TOMBSTONE = """
    ON CONFLICT(creator_account_id,entity_kind,entity_id) DO UPDATE SET
        stream_epoch=excluded.stream_epoch,source_seq=excluded.source_seq,
        event_id=excluded.event_id,
        deleted_at=CASE WHEN retention_utc_us(excluded.deleted_at)>retention_utc_us(deleted_at)
                        THEN excluded.deleted_at ELSE deleted_at END"""


def _staged_chat(record: dict[str, Any]) -> tuple[Any, ...]:
    if record["tombstone"]:
        return (record["chat_id"], 1, None, None, None, None, None)
    chat = record["chat"]
    return (
        chat["chat_id"],
        0,
        chat["record_kind"],
        chat.get("platform_user_id"),
        chat.get("display_name"),
        chat.get("updated_at"),
        _hash(chat),
    )


def _staged_message(record: dict[str, Any]) -> tuple[Any, ...]:
    if record["tombstone"]:
        return (
            record["message_id"], record["chat_id"], 1,
            None, None, None, None, None, None, None,
        )
    message = dict(record["message"])
    message.pop("record_kind", None)
    message.pop("observation", None)
    if message.get("event_kind") is None:
        message.pop("event_kind", None)
    return (
        message["message_id"],
        message["chat_id"],
        0,
        message["sender_platform_user_id"],
        message["text"],
        message["sent_at"],
        message["direction"],
        message.get("upstream_updated_at"),
        _hash(message),
        _json(message["event_kind"]) if message.get("event_kind") is not None else None,
    )


@dataclass(frozen=True, slots=True)
class StreamKey:
    creator_account_id: str
    agent_installation_id: UUID
    agent_stream_id: UUID

    def sql(self) -> tuple[str, str, str]:
        return (
            self.creator_account_id,
            str(self.agent_installation_id),
            str(self.agent_stream_id),
        )


@dataclass(frozen=True, slots=True)
class IngestResult:
    status: Literal["accepted", "duplicate", "gap", "rejected"]
    committed_source_seq: int
    snapshot_id: UUID | None = None
    next_expected_chunk_index: int | None = None
    snapshot_committed: bool = False
    canonical_revision: int | None = None
    code: str | None = None
    retryable: bool = False
    detail: str | None = None
    upload_missing: bool = False

    @classmethod
    def missing_upload(cls, checkpoint: int, snapshot_id: UUID) -> IngestResult:
        return cls("rejected", checkpoint, snapshot_id=snapshot_id, upload_missing=True,
                   code="snapshot_incomplete", detail="snapshot begin is missing")


class InvariantViolation(ValueError):
    pass


def _unread_reason_column(connection):
    # A restore may still be projecting a previous catalog.
    return "unread_reason" if connection.execute("PRAGMA user_version").fetchone()[0] >= 42 else "NULL"


def _conversation_coverage(
    member: sqlite3.Row | tuple[Any, ...] | None,
    db, account, chat, *,
    generation_exists: bool,
    generation_closed_at: str | None,
) -> dict[str, Any]:
    refused = member is not None and member[3] == "refused"
    if member is not None and member[0] is not None:
        earliest = member[1]
        if (was_deleted(db, account, chat, at=earliest)
                or (earliest is not None and retention_utc_us(earliest) <= due_until(account_kept_days(db, account), utc_now()))):
            member = (None, None, member[2])
    if member is None or member[0] is None:
        return {
            "status": "unknown" if not generation_exists else "partial",
            "boundary": None,
            "earliest_available_at": None if member is None else member[1],
            "latest_acquired_at": None if member is None else member[2],
            "data_as_of": generation_closed_at,
            "reason_code": "chat_unreadable" if refused else "not_observed",
        }
    complete = member[2] is not None
    return {
        "status": "complete" if complete else "partial",
        "boundary": "history_start",
        "earliest_available_at": member[1],
        "latest_acquired_at": member[2],
        "data_as_of": generation_closed_at or member[0],
        "reason_code": None if complete else "chat_unreadable" if refused else "head_not_reconciled",
    }

class HistoryRepository:
    """All acknowledged source effects commit through this repository."""

    def __init__(self, database: CanonicalSQLite) -> None:
        self.database = database
        self.catchup = CatchupLedger(database, reconcile=self._reconcile_on_admission)

    def reset(self) -> None:
        """Remove v2 history state while retaining configuration and command audit data."""
        with self.database.transaction() as connection:
            for table in (
                "message_check_chats",
                "message_checks",
                "message_catchup",
                "capture_report_receipts",
                "capture_daily_counters",
                "projection_activation_intents",
                "projection_work",
                "live_ingest_state",
                "account_coverage_heads",
                "coverage_members",
                "coverage_generations",
                "entity_conflicts",
                "entity_tombstones",
                "account_messages",
                "account_chats",
                "committed_snapshots",
                "raw_ingest_events",
                "snapshot_coverage_records",
                "snapshot_message_records",
                "snapshot_chat_records",
                "snapshot_chunks",
                "snapshot_uploads",
                "stream_epochs",
                "ingest_checkpoints",
                "ingest_streams",
                "history_settings",
                "account_heads",
            ):
                connection.execute(f"DELETE FROM {table}")

    def checkpoint(self, key: StreamKey) -> int | None:
        with self.database.read() as connection:
            return self._current_checkpoint(connection, key)

    def pending_snapshot(self, key: StreamKey) -> tuple[UUID, int] | None:
        return self.resume_state(key)[1]

    def resume_state(self, key: StreamKey) -> tuple[int | None, tuple[UUID, int] | None]:
        """Resume from a checkpoint and upload observed together."""
        with self.database.read_snapshot() as connection:
            checkpoint = self._current_checkpoint(connection, key)
            row = connection.execute(
                """SELECT snapshot_id, next_chunk_index FROM snapshot_uploads
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                     AND state='staging' ORDER BY created_at DESC LIMIT 1""",
                key.sql(),
            ).fetchone()
            return checkpoint, None if row is None else (UUID(row[0]), int(row[1]))

    def account_has_pending_snapshot(self, account_id: str) -> bool:
        with self.database.read() as connection:
            return connection.execute(
                """SELECT 1 FROM snapshot_uploads
                    WHERE creator_account_id=? AND state='staging' LIMIT 1""",
                (account_id,),
            ).fetchone() is not None

    @staticmethod
    def _require_stream_identity(key: StreamKey, payload: Any) -> None:
        if (
            str(payload.creator_account_id) != key.creator_account_id
            or payload.agent_installation_id != key.agent_installation_id
            or payload.agent_stream_id != key.agent_stream_id
        ):
            raise InvariantViolation("ingest payload identity does not match the bound stream")

    @staticmethod
    def _ensure_account(connection: sqlite3.Connection, account_id: str, now: str) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO account_heads(creator_account_id, updated_at) VALUES (?, ?)",
            (account_id, now),
        )
        connection.execute(
            """INSERT OR IGNORE INTO account_coverage_heads
               (creator_account_id, coverage_revision, updated_at) VALUES (?, 0, ?)""",
            (account_id, now),
        )
        connection.execute(
            """INSERT OR IGNORE INTO history_settings(
                   creator_account_id, settings_revision, consent_policy_version,
                   consent_revision, authorized_platform_creator_id, desired_state,
                   effective_state, required_config_revision, effective_config_revision,
                   effective_settings_revision, recent_window_days, page_size,
                   pages_per_wake, request_interval_ms, retry_limit, updated_at
               ) VALUES (?,0,'history-consent-v1',NULL,NULL,'not_started',
                         'not_applied',NULL,NULL,NULL,30,100,2,500,3,?)""",
            (account_id, now),
        )

    @staticmethod
    def _ensure_stream(connection: sqlite3.Connection, key: StreamKey, now: str) -> int:
        HistoryRepository._ensure_account(connection, key.creator_account_id, now)
        connection.execute(
            """INSERT OR IGNORE INTO ingest_streams(
                   creator_account_id, agent_installation_id, agent_stream_id, created_at
               ) VALUES (?,?,?,?)""",
            (*key.sql(), now),
        )
        row = connection.execute(
            """SELECT stream_epoch FROM stream_epochs
               WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?""",
            key.sql(),
        ).fetchone()
        if row is None:
            epoch = int(
                connection.execute(
                    "SELECT COALESCE(MAX(stream_epoch),0)+1 FROM stream_epochs WHERE creator_account_id=?",
                    (key.creator_account_id,),
                ).fetchone()[0]
            )
            connection.execute(
                """INSERT INTO stream_epochs(
                       creator_account_id,agent_installation_id,agent_stream_id,stream_epoch,activated_at
                   ) VALUES (?,?,?,?,?)""",
                (*key.sql(), epoch, now),
            )
            return epoch
        return int(row[0])

    @staticmethod
    def _current_checkpoint(connection: sqlite3.Connection, key: StreamKey) -> int | None:
        row = connection.execute(
            """SELECT committed_source_seq FROM ingest_checkpoints
               WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?""",
            key.sql(),
        ).fetchone()
        return None if row is None else int(row[0])

    @staticmethod
    def _advance_checkpoint(
        connection: sqlite3.Connection, key: StreamKey, sequence: int, now: str
    ) -> None:
        connection.execute(
            """INSERT INTO ingest_checkpoints(
                   creator_account_id,agent_installation_id,agent_stream_id,
                   committed_source_seq,committed_at
               ) VALUES (?,?,?,?,?)
               ON CONFLICT(creator_account_id,agent_installation_id,agent_stream_id)
               DO UPDATE SET committed_source_seq=excluded.committed_source_seq,
                             committed_at=excluded.committed_at""",
            (*key.sql(), sequence, now),
        )

    @staticmethod
    def _latest_recovery(connection, key):
        # Older backup catalogs can still be opened for projection and upgrade.
        if connection.execute("PRAGMA user_version").fetchone()[0] < 43:
            return None
        return connection.execute(
            """SELECT through_seq,reason,snapshot_id,discard_coverage_through_seq
                 FROM ingest_recovery
                WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                ORDER BY through_seq DESC LIMIT 1""", key.sql(),
        ).fetchone()

    @staticmethod
    def _remove_replaced_recoveries(connection, key, checkpoint):
        """Keep the newest recovery and the last one that the checkpoint has passed."""
        connection.execute(
            """DELETE FROM ingest_recovery
                WHERE creator_account_id=?1 AND agent_installation_id=?2 AND agent_stream_id=?3
                  AND through_seq NOT IN (
                      SELECT MAX(through_seq) FROM ingest_recovery
                       WHERE creator_account_id=?1 AND agent_installation_id=?2 AND agent_stream_id=?3
                      UNION ALL
                      SELECT IFNULL(MAX(through_seq),0) FROM ingest_recovery
                       WHERE creator_account_id=?1 AND agent_installation_id=?2 AND agent_stream_id=?3
                         AND through_seq<=?4)""",
            (*key.sql(), checkpoint),
        )

    def _invalidate_reading(self, connection, account, now):
        connection.execute(
            """UPDATE coverage_generations SET state='superseded',reason_code='conversation_evidence_missing'
                WHERE creator_account_id=? AND generation_id IN (
                    SELECT active_generation_id FROM account_coverage_heads WHERE creator_account_id=?)""",
            (account, account),
        )
        connection.execute(
            """UPDATE account_coverage_heads SET active_generation_id=NULL,last_complete_generation_id=NULL,
                      coverage_revision=coverage_revision+1,updated_at=? WHERE creator_account_id=?""",
            (now, account),
        )
        self.catchup.reading_changed(connection, account, now)
        self._remove_replaced_readings(connection, account)

    @staticmethod
    def _remove_replaced_readings(connection, account):
        """Keep the current, the last complete and the newest reading.

        After a withdrawal the newest one shows a repair snapshot which readings are too old to start again.
        The chats of a removed reading count as changed, so call this where the revision advances.
        """
        replaced = connection.execute(
            """SELECT creator_account_id,generation_id
                 FROM coverage_generations g JOIN account_coverage_heads h USING (creator_account_id)
                WHERE creator_account_id=?1 AND g.generation_id IS NOT h.active_generation_id
                  AND g.generation_id IS NOT h.last_complete_generation_id
                  AND g.generation_id<>(SELECT generation_id FROM coverage_generations
                       WHERE creator_account_id=?1 ORDER BY retention_utc_us(as_of) DESC,generation_id LIMIT 1)""",
            (account,),
        ).fetchall()
        removed = 0
        for reading in replaced:
            for table in ("coverage_members", "coverage_generations"):
                removed += connection.execute(
                    f"DELETE FROM {table} WHERE creator_account_id=? AND generation_id=?", tuple(reading),
                ).rowcount
            if removed >= READING_ROWS_REMOVED:
                break

    def _record_delivery_gap(self, connection, key, sequence, change, previous, now):
        # A later gap may extend a discarded proof range but never shorten it.
        discard = change["discard_coverage_through_seq"]
        if previous is not None:
            discard = max(discard, previous["discard_coverage_through_seq"])
        if previous and previous["through_seq"] == sequence - 1 and previous["reason"] == change["reason"]:
            # One expired backlog is one interval. Keep the individual event
            # receipts for replay, without rebuilding the same partial view.
            connection.execute(
                """UPDATE ingest_recovery SET through_seq=?,discard_coverage_through_seq=?
                    WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=? AND through_seq=?""",
                (sequence, discard, *key.sql(), sequence - 1),
            )
            if not connection.execute(
                """SELECT 1 FROM account_coverage_heads
                    WHERE creator_account_id=? AND active_generation_id IS NOT NULL""",
                (key.creator_account_id,),
            ).fetchone():
                return False
        else:
            connection.execute(
                """INSERT INTO ingest_recovery(creator_account_id,agent_installation_id,agent_stream_id,
                          first_seq,through_seq,reason,discard_coverage_through_seq) VALUES (?,?,?,?,?,?,?)""",
                (*key.sql(), sequence, sequence, change["reason"], discard),
            )
            self._remove_replaced_recoveries(connection, key, sequence - 1)
        self._invalidate_reading(connection, key.creator_account_id, now)
        return True

    def require_recovery(self, key: StreamKey, through: int, reason: Literal["rollback", "refused_coverage"]) -> bool:
        """Withdraw proof before requesting a repair, even if the agent never replies."""
        now = _iso(utc_now())
        with self.database.transaction() as connection:
            checkpoint = self._current_checkpoint(connection, key) or 0
            if through <= checkpoint:
                return False
            if reason == "refused_coverage" and through != checkpoint + 1:
                raise InvariantViolation("only the next coverage event can be refused")
            self._ensure_stream(connection, key, now)
            inserted = connection.execute(
                """INSERT INTO ingest_recovery(creator_account_id,agent_installation_id,agent_stream_id,
                          first_seq,through_seq,reason) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(creator_account_id,agent_installation_id,agent_stream_id,through_seq)
                   DO UPDATE SET first_seq=excluded.first_seq,reason=excluded.reason,snapshot_id=NULL,
                                 discard_coverage_through_seq=NULL
                   WHERE excluded.reason='rollback' AND (reason<>'rollback' OR first_seq<>excluded.first_seq)""",
                (*key.sql(), checkpoint + 1, through, reason),
            )
            if not inserted.rowcount:
                return False
            self._remove_replaced_recoveries(connection, key, checkpoint)
            account = key.creator_account_id
            self._invalidate_reading(connection, account, now)
            revision = self._canonical_revision(connection, account, now)
            connection.execute(
                """INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,created_at)
                   VALUES (?,?,'coverage',?)""", (account, revision, now),
            )
            return True

    @staticmethod
    def _require_staged_position(recovery, checkpoint, snapshot_id, through, *, agent_baseline):
        """A lease can resume staged work only at its authorized delivery position."""
        if recovery and recovery["through_seq"] > checkpoint:
            expected = checkpoint if recovery["discard_coverage_through_seq"] is None else recovery["through_seq"]
            if recovery["snapshot_id"] != str(snapshot_id) or expected != through:
                raise InvariantViolation("snapshot does not match the outstanding repair")
        elif agent_baseline and through != checkpoint:
            raise InvariantViolation("an ordinary baseline must use the committed checkpoint")

    def begin_snapshot(self, key: StreamKey, payload: Any, *, agent_baseline: bool = False) -> IngestResult:
        self._require_stream_identity(key, payload)
        if agent_baseline and payload.record_counts.coverage_evidence:
            raise InvariantViolation("delivery baselines cannot supply coverage evidence")
        now = _iso(utc_now())
        fingerprint = _hash(payload.model_dump(
            mode="json", exclude_none=True,
            include={"through_seq", "chunk_count", "record_counts", "max_frame_bytes",
                     "replaces_snapshot_id", "discard_coverage_through_seq"},
        ))
        with self.database.transaction() as connection:
            self._ensure_stream(connection, key, now)
            starting_checkpoint = self._current_checkpoint(connection, key)
            checkpoint = starting_checkpoint or 0
            existing = connection.execute(
                """SELECT begin_fingerprint,next_chunk_index,state,through_seq FROM snapshot_uploads
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                     AND snapshot_id=?""",
                (*key.sql(), str(payload.snapshot_id)),
            ).fetchone()
            if existing is not None:
                if existing[0] != fingerprint:
                    return IngestResult(
                        "rejected", self._current_checkpoint(connection, key) or 0,
                        snapshot_id=payload.snapshot_id, code="chunk_conflict",
                        detail="snapshot begin was reused with different metadata",
                    )
                if existing[2] == "staging" and agent_baseline:
                    self._require_staged_position(self._latest_recovery(connection, key), checkpoint,
                                                  payload.snapshot_id, existing[3], agent_baseline=True)
                return IngestResult(
                    "duplicate", checkpoint,
                    snapshot_id=payload.snapshot_id,
                    next_expected_chunk_index=int(existing[1]),
                    snapshot_committed=existing[2] == "committed",
                )
            pending = connection.execute(
                """SELECT snapshot_id FROM snapshot_uploads
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                     AND state='staging' LIMIT 1""",
                key.sql(),
            ).fetchone()
            if pending is None and payload.replaces_snapshot_id is not None:
                # Deletion can retire the offered upload while the extension
                # prepares its replacement. Rebind before choosing a baseline.
                return IngestResult.missing_upload(starting_checkpoint or 0, payload.replaces_snapshot_id)
            if pending is not None and UUID(pending[0]) != payload.replaces_snapshot_id:
                return IngestResult(
                    "rejected", starting_checkpoint or 0,
                    snapshot_id=payload.snapshot_id, code="invariant_failed",
                    detail="replacement does not identify the pending snapshot",
                )
            recovery = self._latest_recovery(connection, key)
            discard = payload.discard_coverage_through_seq
            if recovery and recovery["through_seq"] > checkpoint:
                # If the agent lost a staged refusal manifest, first replace
                # that upload at the checkpoint. Replaying the refused delta
                # will then request the same one-event repair again.
                replace_only = pending is not None and recovery["reason"] == "refused_coverage" and discard is None
                expected = checkpoint if replace_only else recovery["through_seq"]
                if payload.through_seq != expected or (discard is None and not replace_only):
                    raise InvariantViolation("repair must cover exactly the missing or refused sequence range")
                if discard is not None:
                    # Superseding a repair must not readmit older queued proof.
                    prior = connection.execute(
                        """SELECT discard_coverage_through_seq FROM ingest_recovery
                            WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                              AND through_seq<=? ORDER BY through_seq DESC LIMIT 1""",
                        (*key.sql(), checkpoint),
                    ).fetchone()
                    discard = max(discard, recovery["discard_coverage_through_seq"] or 0, prior[0] if prior else 0)
                connection.execute(
                    """UPDATE ingest_recovery SET snapshot_id=?,discard_coverage_through_seq=?
                        WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=? AND through_seq=?""",
                    (str(payload.snapshot_id), discard, *key.sql(), recovery["through_seq"]),
                )
            elif discard is not None:
                raise InvariantViolation("no repair is pending")
            elif (agent_baseline or pending is not None) and payload.through_seq != checkpoint:
                raise InvariantViolation("an ordinary baseline must use the committed checkpoint")
            if pending is not None:
                # Cascades only to this upload's chunks and staged entities.
                connection.execute(
                    """DELETE FROM snapshot_uploads WHERE creator_account_id=? AND agent_installation_id=?
                         AND agent_stream_id=? AND snapshot_id=? AND state='staging'""",
                    (*key.sql(), pending[0]),
                )
            connection.execute(
                """INSERT INTO snapshot_uploads(
                       creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,
                       starting_checkpoint,through_seq,chunk_count,expected_chats,expected_messages,
                       expected_coverage_evidence,begin_fingerprint,state,created_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,'staging',?)""",
                (
                    *key.sql(), str(payload.snapshot_id), starting_checkpoint, payload.through_seq,
                    payload.chunk_count, payload.record_counts.chats,
                    payload.record_counts.messages,
                    payload.record_counts.coverage_evidence, fingerprint, now,
                ),
            )
            return IngestResult(
                "accepted", self._current_checkpoint(connection, key) or 0,
                snapshot_id=payload.snapshot_id, next_expected_chunk_index=0,
            )

    def add_snapshot_chunk(self, key: StreamKey, payload: Any, *, agent_baseline: bool = False) -> IngestResult:
        self._require_stream_identity(key, payload)
        if len(_json(payload.model_dump(mode="json")).encode("utf-8")) > 512 * 1024:
            raise InvariantViolation("snapshot frame exceeds 512 KiB")
        now = _iso(utc_now())
        records = payload.records
        fingerprint = _hash({"entity_kind": payload.entity_kind, "records": records})
        with self.database.transaction() as connection:
            upload = connection.execute(
                """SELECT chunk_count,next_chunk_index,state,last_entity_kind,through_seq,expected_coverage_evidence
                     FROM snapshot_uploads
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                     AND snapshot_id=?""",
                (*key.sql(), str(payload.snapshot_id)),
            ).fetchone()
            checkpoint = self._current_checkpoint(connection, key) or 0
            if upload is None:
                return IngestResult.missing_upload(checkpoint, payload.snapshot_id)
            recovery = self._latest_recovery(connection, key)
            if agent_baseline and upload[2] == "staging":
                self._require_staged_position(recovery, checkpoint, payload.snapshot_id, upload[4], agent_baseline=True)
            if agent_baseline or recovery:
                if upload[5] or payload.entity_kind == "coverage_evidence":
                    raise InvariantViolation("delivery baselines cannot supply coverage evidence")
                if payload.entity_kind == "message" and any(not item["tombstone"] for item in records):
                    raise InvariantViolation("delivery baselines cannot restore message bodies")
            existing = connection.execute(
                """SELECT fingerprint FROM snapshot_chunks
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                     AND snapshot_id=? AND chunk_index=?""",
                (*key.sql(), str(payload.snapshot_id), payload.chunk_index),
            ).fetchone()
            if existing is not None:
                if existing[0] != fingerprint:
                    return IngestResult("rejected", checkpoint, snapshot_id=payload.snapshot_id,
                                        code="chunk_conflict", detail="chunk index was reused with different records")
                return IngestResult("duplicate", checkpoint, snapshot_id=payload.snapshot_id,
                                    next_expected_chunk_index=int(upload[1]),
                                    snapshot_committed=upload[2] == "committed")
            if upload[2] == "committed":
                return IngestResult("rejected", checkpoint, snapshot_id=payload.snapshot_id,
                                    next_expected_chunk_index=int(upload[1]),
                                    snapshot_committed=True, code="chunk_conflict",
                                    detail="committed snapshot has no matching chunk fingerprint")
            if payload.chunk_index != int(upload[1]) or payload.chunk_index >= int(upload[0]):
                return IngestResult("gap", checkpoint, snapshot_id=payload.snapshot_id,
                                    next_expected_chunk_index=int(upload[1]), code="sequence_gap",
                                    retryable=True, detail=f"expected snapshot chunk {upload[1]}")
            kind_order = {"chat": 0, "message": 1, "coverage_evidence": 2}
            if upload[3] is not None and kind_order[payload.entity_kind] < kind_order[str(upload[3])]:
                return IngestResult(
                    "rejected",
                    checkpoint,
                    snapshot_id=payload.snapshot_id,
                    next_expected_chunk_index=int(upload[1]),
                    code="invariant_failed",
                    detail="snapshot chunks must be ordered chat, message, coverage_evidence",
                )
            connection.execute(
                """INSERT INTO snapshot_chunks(
                       creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,
                       chunk_index,entity_kind,record_count,fingerprint,committed_at
                   ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (*key.sql(), str(payload.snapshot_id), payload.chunk_index,
                 payload.entity_kind, len(records), fingerprint, now),
            )
            try:
                if payload.entity_kind == "chat":
                    connection.executemany(
                        """INSERT INTO snapshot_chat_records(
                               creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,
                               chat_id,chunk_index,record_json,is_tombstone,record_kind,
                               platform_user_id,display_name,upstream_updated_at,content_hash
                           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        [
                            (
                                *key.sql(),
                                str(payload.snapshot_id),
                                staged[0],
                                payload.chunk_index,
                                _json(record),
                                *staged[1:],
                            )
                            for record in records
                            for staged in (_staged_chat(record),)
                        ],
                    )
                elif payload.entity_kind == "message":
                    staged_messages = connection.executemany(
                        """INSERT INTO snapshot_message_records(
                               creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,
                               message_id,chat_id,chunk_index,record_json,is_tombstone,
                               sender_platform_user_id,text,sent_at,direction,
                               upstream_updated_at,content_hash,event_kind_json
                           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        [
                            (
                                *key.sql(),
                                str(payload.snapshot_id),
                                staged[0],
                                staged[1],
                                payload.chunk_index,
                                _json(record),
                                *staged[2:],
                            )
                            for record in records
                            for staged in (_staged_message(record),)
                        ],
                    )
                    if staged_messages.rowcount != len(records) and connection.execute(
                            "PRAGMA user_version").fetchone()[0] >= 41:
                        # Covered rows are the only intentional omissions from the receipt.
                        expected = sum(record["tombstone"] or not was_deleted(
                            connection, key.creator_account_id, record["message"]["chat_id"],
                            participant=record["message"]["sender_platform_user_id"],
                            at=record["message"]["sent_at"], message=record["message"]["message_id"],
                        ) for record in records)
                        if staged_messages.rowcount != expected:
                            raise InvariantViolation("snapshot message was not stored")
                else:
                    connection.executemany(
                        """INSERT INTO snapshot_coverage_records(
                               creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,
                               evidence_id,chunk_index,record_index,record_json
                           ) VALUES (?,?,?,?,?,?,?,?)""",
                        [(*key.sql(), str(payload.snapshot_id), _hash(record),
                          payload.chunk_index, index, _json(record))
                         for index, record in enumerate(records)],
                    )
            except sqlite3.IntegrityError as error:
                raise InvariantViolation("snapshot contains a duplicate entity identifier") from error
            counts_column = {
                "chat": "received_chats",
                "message": "received_messages",
                "coverage_evidence": "received_coverage_evidence",
            }[payload.entity_kind]
            connection.execute(
                f"""UPDATE snapshot_uploads
                    SET next_chunk_index=next_chunk_index+1,
                        last_entity_kind=?,
                        {counts_column}={counts_column}+?
                    WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                      AND snapshot_id=?""",
                (payload.entity_kind, len(records), *key.sql(), str(payload.snapshot_id)),
            )
            return IngestResult("accepted", checkpoint, snapshot_id=payload.snapshot_id,
                                next_expected_chunk_index=payload.chunk_index + 1)

    @staticmethod
    def _canonical_revision(connection: sqlite3.Connection, account_id: str, now: str) -> int:
        row = connection.execute(
            """UPDATE account_heads SET canonical_revision=canonical_revision+1, updated_at=?
               WHERE creator_account_id=? RETURNING canonical_revision""",
            (now, account_id),
        ).fetchone()
        if row is None:
            raise RuntimeError("account head is missing")
        from app.core.lifecycle_receipts import end_canonical
        end_canonical(connection, int(row[0]))
        return int(row[0])

    @staticmethod
    def _tombstoned(connection: sqlite3.Connection, account_id: str, kind: str, entity_id: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM entity_tombstones WHERE creator_account_id=? AND entity_kind=? AND entity_id=?",
            (account_id, kind, entity_id),
        ).fetchone() is not None

    def _merge_chat(
        self, connection: sqlite3.Connection, account_id: str, chat: dict[str, Any],
        epoch: int, source_seq: int, event_id: str | None, now: str,
    ) -> bool:
        if self._tombstoned(connection, account_id, "chat", chat["chat_id"]):
            return False
        content_hash = _hash(chat)
        row = connection.execute(
            """SELECT record_kind,platform_user_id,upstream_updated_at,content_hash,is_deleted
               FROM account_chats
               WHERE creator_account_id=? AND chat_id=?""",
            (account_id, chat["chat_id"]),
        ).fetchone()
        if row is None and was_deleted(connection, account_id, chat["chat_id"],
                                       participant=chat.get("platform_user_id"), at=chat.get("updated_at")):
            return False
        incoming_full = chat["record_kind"] == "full"
        should_write = row is None
        if row is not None:
            if row[4]:
                return False
            if row[3] == content_hash:
                return False
            incoming_platform_id = chat.get("platform_user_id")
            if row[1] is not None and incoming_platform_id is not None and row[1] != incoming_platform_id:
                raise InvariantViolation("chat platform identity conflicts with canonical identity")
            if row[0] == "full" and not incoming_full:
                return False
            if row[0] == "placeholder" and incoming_full:
                should_write = True
            elif incoming_full:
                existing_time = datetime.fromisoformat(row[2])
                incoming_time = datetime.fromisoformat(chat["updated_at"])
                # Activity time does not order display name changes.
                if incoming_time <= existing_time:
                    return False
                should_write = True
            else:
                return False
        if should_write:
            stored = connection.execute(
                """INSERT INTO account_chats(
                       creator_account_id,chat_id,record_kind,platform_user_id,display_name,
                       upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,
                       winning_event_id,is_deleted,updated_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,0,?)
                   ON CONFLICT(creator_account_id,chat_id) DO UPDATE SET
                       record_kind=excluded.record_kind,platform_user_id=excluded.platform_user_id,
                       display_name=excluded.display_name,upstream_updated_at=excluded.upstream_updated_at,
                       content_hash=excluded.content_hash,winning_stream_epoch=excluded.winning_stream_epoch,
                       winning_source_seq=excluded.winning_source_seq,winning_event_id=excluded.winning_event_id,
                       is_deleted=0,updated_at=excluded.updated_at""",
                (account_id, chat["chat_id"], chat["record_kind"], chat.get("platform_user_id"),
                 chat.get("display_name"), chat.get("updated_at"), content_hash, epoch, source_seq,
                 event_id, now),
            )
            if not stored.rowcount:
                raise InvariantViolation("chat was not stored")
            return True
        return False

    def _return_chat(self, connection, account, chat, participant, sent, epoch, seq, event, now):
        if not was_deleted(connection, account, chat, participant=participant) or not self._merge_chat(
            connection, account, {"chat_id": chat, "record_kind": "placeholder", "platform_user_id": None,
                                  "display_name": None, "updated_at": sent}, epoch, seq, event, now,
        ):
            raise InvariantViolation("message references an unknown or deleted chat")

    def _merge_message(
        self, connection: sqlite3.Connection, account_id: str, message: dict[str, Any],
        epoch: int, source_seq: int, event_id: str | None, now: str,
        check_id: str | None = None,
    ) -> tuple[bool, bool]:
        """Return whether the view changed and whether to disregard the observation."""
        if was_deleted(connection, account_id, message["chat_id"], participant=message["sender_platform_user_id"],
                       at=message["sent_at"], message=message["message_id"]):
            return False, True
        parent = connection.execute(
            "SELECT is_deleted FROM account_chats WHERE creator_account_id=? AND chat_id=?",
            (account_id, message["chat_id"]),
        ).fetchone()
        if parent is None:
            person = message["sender_platform_user_id"] if message["direction"] == "inbound" else None
            self._return_chat(connection, account_id, message["chat_id"], person, message["sent_at"],
                              epoch, source_seq, event_id, now)
            self._add_missing_members(connection, account_id, message["chat_id"], now)
        elif parent[0]:
            raise InvariantViolation("message references an unknown or deleted chat")
        clean = dict(message)
        clean.pop("record_kind", None)
        clean.pop("observation", None)
        if clean.get("event_kind") is None:
            clean.pop("event_kind", None)
        content_hash = _hash(clean)
        row = connection.execute(
            """SELECT content_hash,is_deleted,chat_id,sender_platform_user_id,
                      sent_at,direction,text,event_kind_json FROM account_messages
               WHERE creator_account_id=? AND message_id=?""",
            (account_id, message["message_id"]),
        ).fetchone()
        if row is not None:
            if row[1]:
                return False, True
            core = (message["chat_id"], message["sender_platform_user_id"], message["sent_at"], message["direction"])
            if row[2] != message["chat_id"]:
                raise InvariantViolation("immutable message identifier has conflicting content")
            if tuple(row[2:6]) != core or row[6] != message["text"]:
                marked = connection.execute(
                    """INSERT INTO entity_conflicts(
                           creator_account_id,entity_kind,entity_id,existing_hash,incoming_hash,
                           stream_epoch,source_seq,observed_at,reason
                       ) SELECT ?1,'message',?2,?3,?4,?5,?6,?7,'stored_version_kept'
                         WHERE NOT EXISTS (SELECT 1 FROM entity_conflicts
                           WHERE creator_account_id=?1 AND entity_kind='message' AND entity_id=?2
                             AND reason='stored_version_kept')""",
                    (account_id, message["message_id"], row[0], content_hash, epoch, source_seq, now),
                )
                return bool(marked.rowcount), True
            if clean.get("event_kind") is None or row[7] == _json(clean["event_kind"]):
                return False, False
        stored = connection.execute(
            """INSERT INTO account_messages(
                   creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,direction,
                   upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,
                   winning_event_id,is_deleted,updated_at,event_kind_json
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)
               ON CONFLICT(creator_account_id,message_id) DO UPDATE SET
                   content_hash=excluded.content_hash,
                   winning_stream_epoch=excluded.winning_stream_epoch,
                   winning_source_seq=excluded.winning_source_seq,
                   winning_event_id=excluded.winning_event_id,is_deleted=0,updated_at=excluded.updated_at,
                   event_kind_json=excluded.event_kind_json""",
            (account_id, message["message_id"], message["chat_id"],
             message["sender_platform_user_id"], message["text"], message["sent_at"],
             message["direction"], message.get("upstream_updated_at"), content_hash,
             epoch, source_seq, event_id, now,
             _json(clean["event_kind"]) if clean.get("event_kind") is not None else None),
        )
        if not stored.rowcount:
            raise InvariantViolation("message was not stored")
        self.catchup.attribute_insert(connection, account_id, check_id, message["sent_at"])
        return True, False

    @staticmethod
    def _add_missing_members(connection, account_id, conversation_id, now):
        for_chat = "" if conversation_id is None else " AND a.chat_id=?"
        params = (account_id,) if conversation_id is None else (account_id, conversation_id)
        added = connection.execute(
            """INSERT INTO coverage_members(creator_account_id,generation_id,conversation_id)
               SELECT a.creator_account_id,g.generation_id,a.chat_id
                 FROM account_coverage_heads h JOIN coverage_generations g
                   ON g.creator_account_id=h.creator_account_id AND g.generation_id=h.active_generation_id
                 JOIN account_chats a ON a.creator_account_id=h.creator_account_id
                WHERE h.creator_account_id=? AND g.inventory_ended_at IS NOT NULL
                  AND a.is_deleted=0 AND a.lifecycle_origin='ordinary'
                  AND NOT EXISTS (SELECT 1 FROM coverage_members m
                      WHERE m.creator_account_id=a.creator_account_id AND m.generation_id=g.generation_id
                        AND m.conversation_id=a.chat_id)""" + for_chat, params,
        ).rowcount
        if added:
            connection.execute(
                """UPDATE account_coverage_heads SET coverage_revision=coverage_revision+1,updated_at=?
                    WHERE creator_account_id=?""", (now, account_id),
            )
        return added

    def _reconcile_on_admission(self, connection, account_id, now):
        # Older stores may have closed a reading without all their stored chats.
        if self._add_missing_members(connection, account_id, None, now):
            revision = self._canonical_revision(connection, account_id, now)
            connection.execute(
                """INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,created_at)
                   VALUES (?,?,'coverage',?)""", (account_id, revision, now),
            )

    @staticmethod
    def _delete_entity(
        connection: sqlite3.Connection, account_id: str, kind: str, entity_id: str,
        chat_id: str | None, epoch: int, source_seq: int, event_id: str | None, now: str,
        *, restoring: bool = False,
    ) -> bool:
        existing = connection.execute(
            """SELECT chat_id,deleted_at,stream_epoch,source_seq,event_id FROM entity_tombstones
               WHERE creator_account_id=? AND entity_kind=? AND entity_id=?""",
            (account_id, kind, entity_id),
        ).fetchone()
        if existing is not None:
            if existing[0] != chat_id:
                raise InvariantViolation("tombstone identity was reused with a different conversation")
            if restoring and (existing[1:] == (now, epoch, source_seq, event_id)
                              or datetime.fromisoformat(existing[1]) > datetime.fromisoformat(now)):
                return False
        # A message ID is permanent. A chat can also contain a genuinely
        # later import in another copy of the store.
        if kind == "message" and not restoring:
            canonical_message = connection.execute(
                """SELECT chat_id FROM account_messages
                   WHERE creator_account_id=? AND message_id=?""",
                (account_id, entity_id),
            ).fetchone()
            if canonical_message is not None and canonical_message[0] != chat_id:
                raise InvariantViolation("message tombstone conflicts with canonical conversation")
        removed = 0
        parameters = (account_id, entity_id)
        if kind == "chat":
            where = "creator_account_id=? AND chat_id=?"
            removed = connection.execute(
                """UPDATE account_chats SET is_deleted=1,updated_at=?
                   WHERE creator_account_id=? AND chat_id=? AND is_deleted=0
                     AND (?=0 OR lifecycle_origin!='creator_import' OR sent_before_deletion(lifecycle_started_at,?))""",
                (now, *parameters, restoring, now),
            ).rowcount
            if restoring:
                where += """ AND (lifecycle_origin!='creator_import' OR sent_before_deletion(sent_at,?)
                                  OR sent_before_deletion(lifecycle_started_at,?))"""
                parameters += (now, now)
            # Each erased ID must stay suppressed even if its next delivery
            # or a pending snapshot places it in a different chat.
            connection.execute(
                f"""INSERT INTO entity_tombstones(
                       creator_account_id,entity_kind,entity_id,chat_id,stream_epoch,source_seq,event_id,deleted_at)
                    SELECT creator_account_id,'message',message_id,chat_id,?,?,?,?
                    FROM account_messages WHERE {where}
                    ON CONFLICT(creator_account_id,entity_kind,entity_id) DO NOTHING""",
                (epoch, source_seq, event_id, now, *parameters),
            )
        else:
            where = "creator_account_id=? AND message_id=?"
        purge_message_conflicts(connection, account_id, f"SELECT message_id FROM account_messages WHERE {where}",
                                *parameters)
        removed += connection.execute(
            f"DELETE FROM account_messages WHERE {where}", parameters,
        ).rowcount
        if existing is not None and not removed and not restoring:
            return False
        connection.execute(
            """INSERT INTO entity_tombstones(
                   creator_account_id,entity_kind,entity_id,chat_id,stream_epoch,source_seq,event_id,deleted_at
               ) VALUES (?,?,?,?,?,?,?,?)""" + _REFRESH_TOMBSTONE,
            (account_id, kind, entity_id, chat_id, epoch, source_seq, event_id, now),
        )
        return True

    def _merge_staged_snapshot_entities(
        self,
        connection: sqlite3.Connection,
        key: StreamKey,
        snapshot_id: str,
        *,
        epoch: int,
        source_seq: int,
        now: str,
    ) -> bool:
        """Validate and merge one staged snapshot with set-based SQLite work."""
        scope = (*key.sql(), snapshot_id)
        account_id = key.creator_account_id
        invalid_chat = connection.execute(
            """SELECT 1 FROM snapshot_chat_records
               WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                 AND snapshot_id=?
                 AND (is_tombstone IS NULL OR (
                     is_tombstone=0 AND (
                         record_kind IS NULL OR content_hash IS NULL OR (
                             record_kind='full' AND (
                                 platform_user_id IS NULL OR upstream_updated_at IS NULL
                             )
                         )
                     )
                 )) LIMIT 1""",
            scope,
        ).fetchone()
        invalid_message = connection.execute(
            """SELECT 1 FROM snapshot_message_records
               WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                 AND snapshot_id=?
                 AND (is_tombstone IS NULL OR (
                     is_tombstone=0 AND (
                         sender_platform_user_id IS NULL OR text IS NULL OR sent_at IS NULL
                         OR direction IS NULL OR content_hash IS NULL
                     )
                 )) LIMIT 1""",
            scope,
        ).fetchone()
        if invalid_chat is not None or invalid_message is not None:
            raise InvariantViolation("snapshot staging material is incomplete or obsolete")

        platform_conflict = connection.execute(
            """SELECT 1
                 FROM snapshot_chat_records s
                 JOIN account_chats c
                   ON c.creator_account_id=s.creator_account_id AND c.chat_id=s.chat_id
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=0
                  AND c.is_deleted=0 AND c.platform_user_id IS NOT NULL
                  AND s.platform_user_id IS NOT NULL
                  AND c.platform_user_id<>s.platform_user_id
                LIMIT 1""",
            scope,
        ).fetchone()
        if platform_conflict is not None:
            raise InvariantViolation("chat platform identity conflicts with canonical identity")

        connection.execute("DROP TABLE IF EXISTS temp.snapshot_changed_chats")
        connection.execute("DROP TABLE IF EXISTS temp.snapshot_changed_messages")
        connection.execute(
            "CREATE TEMP TABLE snapshot_changed_chats(chat_id TEXT PRIMARY KEY, erase INTEGER DEFAULT 0) WITHOUT ROWID"
        )
        connection.execute(
            """INSERT INTO snapshot_changed_chats(chat_id)
               SELECT s.chat_id
                 FROM snapshot_chat_records s
                 LEFT JOIN account_chats c
                   ON c.creator_account_id=s.creator_account_id AND c.chat_id=s.chat_id
                 LEFT JOIN entity_tombstones t
                   ON t.creator_account_id=s.creator_account_id
                  AND t.entity_kind='chat' AND t.entity_id=s.chat_id
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=0
                  AND t.entity_id IS NULL
                  AND (
                      c.chat_id IS NULL OR (
                          c.is_deleted=0 AND c.content_hash<>s.content_hash AND (
                              (c.record_kind='placeholder' AND s.record_kind='full') OR
                              (c.record_kind='full' AND s.record_kind='full'
                               AND retention_utc_us(s.upstream_updated_at)>retention_utc_us(c.upstream_updated_at))
                          )
                      )
                  )""",
            scope,
        )
        connection.execute(
            """INSERT INTO snapshot_changed_chats(chat_id,erase)
               SELECT s.chat_id,1 FROM snapshot_chat_records s
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=1
                  AND (NOT EXISTS (
                      SELECT 1 FROM entity_tombstones WHERE creator_account_id=s.creator_account_id
                       AND entity_kind='chat' AND entity_id=s.chat_id
                  ) OR EXISTS (
                      SELECT 1 FROM account_chats WHERE creator_account_id=s.creator_account_id
                       AND chat_id=s.chat_id AND is_deleted=0
                  ) OR EXISTS (
                      SELECT 1 FROM account_messages WHERE creator_account_id=s.creator_account_id
                       AND chat_id=s.chat_id AND is_deleted=0
                  ))""", scope,
        )
        for (chat_id,) in connection.execute("SELECT chat_id FROM snapshot_changed_chats WHERE erase=1"):
            self._delete_entity(connection, account_id, "chat", chat_id, chat_id, epoch, source_seq, None, now)
        connection.execute(
            """INSERT INTO account_chats(
                   creator_account_id,chat_id,record_kind,platform_user_id,display_name,
                   upstream_updated_at,content_hash,winning_stream_epoch,winning_source_seq,
                   winning_event_id,is_deleted,updated_at
               )
               SELECT ?,s.chat_id,s.record_kind,s.platform_user_id,s.display_name,
                      s.upstream_updated_at,s.content_hash,?,?,NULL,0,?
                 FROM snapshot_chat_records s
                 JOIN snapshot_changed_chats x ON x.chat_id=s.chat_id AND x.erase=0
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=?
               ON CONFLICT(creator_account_id,chat_id) DO UPDATE SET
                   record_kind=excluded.record_kind,
                   platform_user_id=excluded.platform_user_id,
                   display_name=excluded.display_name,
                   upstream_updated_at=excluded.upstream_updated_at,
                   content_hash=excluded.content_hash,
                   winning_stream_epoch=excluded.winning_stream_epoch,
                   winning_source_seq=excluded.winning_source_seq,
                   winning_event_id=NULL,is_deleted=0,updated_at=excluded.updated_at""",
            (account_id, epoch, source_seq, now, *scope),
        )

        missing = connection.execute(
            """SELECT s.chat_id,
                      CASE WHEN count(DISTINCT s.sender_platform_user_id) FILTER (WHERE s.direction='inbound')=1
                           THEN min(s.sender_platform_user_id) FILTER (WHERE s.direction='inbound') END,
                      max(s.sent_at)
                 FROM snapshot_message_records s
                 LEFT JOIN entity_tombstones t
                   ON t.creator_account_id=s.creator_account_id
                  AND t.entity_kind='message' AND t.entity_id=s.message_id
                 LEFT JOIN account_chats c
                   ON c.creator_account_id=s.creator_account_id AND c.chat_id=s.chat_id
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=0
                  AND t.entity_id IS NULL AND (c.chat_id IS NULL OR c.is_deleted=1)
                GROUP BY s.chat_id""",
            scope,
        ).fetchall()
        for chat, participant, sent in missing:
            self._return_chat(connection, account_id, chat, participant, sent, epoch, source_seq, None, now)
            connection.execute("INSERT INTO snapshot_changed_chats(chat_id) VALUES (?)", (chat,))


        tombstone_parent_conflict = connection.execute(
            """SELECT 1
                 FROM snapshot_message_records s
                 JOIN account_messages m
                   ON m.creator_account_id=s.creator_account_id AND m.message_id=s.message_id
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=1
                  AND m.chat_id<>s.chat_id LIMIT 1""",
            scope,
        ).fetchone()
        prior_tombstone_conflict = connection.execute(
            """SELECT 1
                 FROM snapshot_message_records s
                 JOIN entity_tombstones t
                   ON t.creator_account_id=s.creator_account_id
                  AND t.entity_kind='message' AND t.entity_id=s.message_id
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=1
                  AND t.chat_id<>s.chat_id LIMIT 1""",
            scope,
        ).fetchone()
        if tombstone_parent_conflict is not None or prior_tombstone_conflict is not None:
            raise InvariantViolation("message tombstone conflicts with canonical conversation")

        immutable_conflict = connection.execute(
            """SELECT 1
                 FROM snapshot_message_records s
                 JOIN account_messages m
                   ON m.creator_account_id=s.creator_account_id AND m.message_id=s.message_id
                 LEFT JOIN entity_tombstones t
                   ON t.creator_account_id=s.creator_account_id
                  AND t.entity_kind='message' AND t.entity_id=s.message_id
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=0
                  AND t.entity_id IS NULL AND m.is_deleted=0
                  AND (m.chat_id<>s.chat_id OR m.sender_platform_user_id<>s.sender_platform_user_id
                       OR m.sent_at<>s.sent_at OR m.direction<>s.direction)
                LIMIT 1""",
            scope,
        ).fetchone()
        if immutable_conflict is not None:
            raise InvariantViolation("immutable message identifier has conflicting content")

        connection.execute(
            """CREATE TEMP TABLE snapshot_changed_messages AS
               SELECT s.chat_id,s.message_id,s.is_tombstone AS erase,m.message_id IS NULL AS missing,
                      s.rowid AS staged,
                      CASE WHEN m.text<>s.text THEN CASE WHEN EXISTS (
                          SELECT 1 FROM entity_conflicts WHERE creator_account_id=s.creator_account_id
                          AND entity_kind='message' AND entity_id=s.message_id AND reason='stored_version_kept'
                      ) THEN 'repeat' ELSE 'new' END END AS mark
                 FROM snapshot_message_records s
                 LEFT JOIN account_messages m
                   ON m.creator_account_id=s.creator_account_id AND m.message_id=s.message_id
                 LEFT JOIN entity_tombstones t
                   ON t.creator_account_id=s.creator_account_id
                  AND t.entity_kind='message' AND t.entity_id=s.message_id
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=?
                  AND ((s.is_tombstone=1 AND (t.entity_id IS NULL OR m.is_deleted=0))
                    OR (s.is_tombstone=0 AND t.entity_id IS NULL AND (m.message_id IS NULL
                        OR (m.is_deleted=0 AND (m.text<>s.text OR (s.event_kind_json IS NOT NULL
                            AND m.event_kind_json IS NOT s.event_kind_json))))))""", scope,
        )
        expected, disputed, marks = connection.execute(
            """SELECT count(*) FILTER (WHERE erase=0 AND missing=1), count(mark), count(*) FILTER (WHERE mark='new')
               FROM snapshot_changed_messages"""
        ).fetchone()
        if disputed:
            # Only a new mark needs a page refresh. Both new and repeated disputes
            # must leave staging before any event kind or observation is merged.
            marked = connection.execute(
                """INSERT INTO entity_conflicts(
                       creator_account_id,entity_kind,entity_id,existing_hash,incoming_hash,
                       stream_epoch,source_seq,observed_at,reason
                   ) SELECT s.creator_account_id,'message',s.message_id,m.content_hash,s.content_hash,
                            ?,?,?,'stored_version_kept'
                     FROM snapshot_changed_messages x
                     CROSS JOIN snapshot_message_records s ON s.rowid=x.staged
                     CROSS JOIN account_messages m ON m.creator_account_id=s.creator_account_id AND m.message_id=x.message_id
                     WHERE x.mark='new'""", (epoch, source_seq, now),
            )
            discarded = connection.execute(
                """DELETE FROM snapshot_message_records WHERE rowid IN
                   (SELECT staged FROM snapshot_changed_messages WHERE mark IS NOT NULL)"""
            )
            if marked.rowcount != marks or discarded.rowcount != disputed:
                raise InvariantViolation("snapshot message conflict was not recorded")
            connection.execute("DELETE FROM snapshot_changed_messages WHERE mark='repeat'")
        stored = connection.execute(
            """INSERT INTO account_messages(
                   creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,
                   direction,upstream_updated_at,content_hash,winning_stream_epoch,
                   winning_source_seq,winning_event_id,is_deleted,updated_at,event_kind_json
               )
               SELECT ?,s.message_id,s.chat_id,s.sender_platform_user_id,s.text,s.sent_at,
                      s.direction,s.upstream_updated_at,s.content_hash,?,?,NULL,0,?,s.event_kind_json
                 FROM snapshot_changed_messages x
                 CROSS JOIN snapshot_message_records s ON s.message_id=x.message_id
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=? AND x.erase=0 AND x.missing=1""",
            (account_id, epoch, source_seq, now, *scope),
        )
        if stored.rowcount != expected:
            raise InvariantViolation("snapshot message was not stored")
        connection.execute(
            """UPDATE account_messages AS m
                  SET event_kind_json=s.event_kind_json,content_hash=s.content_hash,
                      winning_stream_epoch=?,winning_source_seq=?,winning_event_id=NULL,updated_at=?
                 FROM snapshot_changed_messages x
                 CROSS JOIN snapshot_message_records s ON s.message_id=x.message_id
                WHERE s.creator_account_id=? AND s.agent_installation_id=?
                  AND s.agent_stream_id=? AND s.snapshot_id=? AND x.erase=0 AND x.missing=0
                  AND m.creator_account_id=s.creator_account_id AND m.message_id=s.message_id""",
            (epoch, source_seq, now, *scope),
        )
        connection.execute(
            """INSERT INTO entity_tombstones(
                   creator_account_id,entity_kind,entity_id,chat_id,stream_epoch,
                   source_seq,event_id,deleted_at
               )
               SELECT ?, 'message', message_id, chat_id, ?, ?, NULL, ?
                 FROM snapshot_changed_messages WHERE erase=1""" + _REFRESH_TOMBSTONE,
            (account_id, epoch, source_seq, now),
        )
        connection.execute(
            """DELETE FROM account_messages
                WHERE creator_account_id=? AND message_id IN (
                    SELECT message_id FROM snapshot_changed_messages WHERE erase=1
                )""", (account_id,),
        )
        purge_message_conflicts(connection, account_id,
            "SELECT message_id FROM snapshot_changed_messages WHERE erase=1")
        observe_snapshot(connection, scope, now)
        return bool(connection.execute(
            "SELECT EXISTS(SELECT 1 FROM snapshot_changed_chats) OR EXISTS(SELECT 1 FROM snapshot_changed_messages)"
        ).fetchone()[0])

    def _record_entity_conflict(
        self,
        key: StreamKey,
        *,
        entity_kind: Literal["chat", "message"],
        entity_id: str,
        incoming_hash: str,
        source_seq: int,
        reason: str,
    ) -> None:
        table = "account_chats" if entity_kind == "chat" else "account_messages"
        id_column = "chat_id" if entity_kind == "chat" else "message_id"
        now = _iso(utc_now())
        with self.database.transaction() as connection:
            existing = connection.execute(
                f"""SELECT content_hash FROM {table}
                    WHERE creator_account_id=? AND {id_column}=? AND is_deleted=0""",
                (key.creator_account_id, entity_id),
            ).fetchone()
            epoch = connection.execute(
                """SELECT stream_epoch FROM stream_epochs
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?""",
                key.sql(),
            ).fetchone()
            if existing is None or existing[0] == incoming_hash:
                return
            connection.execute(
                """INSERT OR IGNORE INTO entity_conflicts(
                       creator_account_id,entity_kind,entity_id,existing_hash,incoming_hash,
                       stream_epoch,source_seq,observed_at,reason
                   ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    key.creator_account_id,
                    entity_kind,
                    entity_id,
                    existing[0],
                    incoming_hash,
                    0 if epoch is None else int(epoch[0]),
                    source_seq,
                    now,
                    reason,
                ),
            )

    def _record_delta_conflict(self, key: StreamKey, payload: Any, reason: str) -> None:
        change = payload.model_dump(mode="json")["change"]
        if change["type"] == "chat.upsert":
            entity_kind: Literal["chat", "message"] = "chat"
            material = change["chat"]
            entity_id = material["chat_id"]
        elif change["type"] == "message.upsert":
            entity_kind = "message"
            material = dict(change["message"])
            material.pop("record_kind", None)
            material.pop("observation", None)
            entity_id = material["message_id"]
        else:
            return
        self._record_entity_conflict(
            key,
            entity_kind=entity_kind,
            entity_id=entity_id,
            incoming_hash=_hash(material),
            source_seq=int(payload.source_seq),
            reason=reason,
        )

    def _record_snapshot_conflicts(
        self, key: StreamKey, snapshot_id: str, reason: str
    ) -> None:
        now = _iso(utc_now())
        with self.database.transaction() as connection:
            upload = connection.execute(
                """SELECT through_seq FROM snapshot_uploads
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                     AND snapshot_id=?""",
                (*key.sql(), snapshot_id),
            ).fetchone()
            epoch = connection.execute(
                """SELECT stream_epoch FROM stream_epochs
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?""",
                key.sql(),
            ).fetchone()
            if upload is None:
                return
            common = (
                key.creator_account_id,
                0 if epoch is None else int(epoch[0]),
                int(upload[0]),
                now,
                reason,
                *key.sql(),
                snapshot_id,
            )
            connection.execute(
                """INSERT OR IGNORE INTO entity_conflicts(
                       creator_account_id,entity_kind,entity_id,existing_hash,incoming_hash,
                       stream_epoch,source_seq,observed_at,reason
                   )
                   SELECT ?, 'chat', s.chat_id, c.content_hash, s.content_hash, ?, ?, ?, ?
                     FROM snapshot_chat_records s
                     JOIN account_chats c
                       ON c.creator_account_id=s.creator_account_id AND c.chat_id=s.chat_id
                    WHERE s.creator_account_id=? AND s.agent_installation_id=?
                      AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=0
                      AND c.is_deleted=0 AND c.platform_user_id IS NOT NULL
                      AND s.platform_user_id IS NOT NULL
                      AND c.platform_user_id<>s.platform_user_id""",
                common,
            )
            connection.execute(
                """INSERT OR IGNORE INTO entity_conflicts(
                       creator_account_id,entity_kind,entity_id,existing_hash,incoming_hash,
                       stream_epoch,source_seq,observed_at,reason
                   )
                   SELECT ?, 'message', s.message_id, m.content_hash, s.content_hash, ?, ?, ?, ?
                     FROM snapshot_message_records s
                     JOIN account_messages m
                       ON m.creator_account_id=s.creator_account_id AND m.message_id=s.message_id
                     LEFT JOIN entity_tombstones t
                       ON t.creator_account_id=s.creator_account_id
                      AND t.entity_kind='message' AND t.entity_id=s.message_id
                    WHERE s.creator_account_id=? AND s.agent_installation_id=?
                      AND s.agent_stream_id=? AND s.snapshot_id=? AND s.is_tombstone=0
                      AND t.entity_id IS NULL AND m.is_deleted=0
                      AND (m.chat_id<>s.chat_id OR m.sender_platform_user_id<>s.sender_platform_user_id
                           OR m.sent_at<>s.sent_at OR m.direction<>s.direction)""",
                common,
            )

    def commit_snapshot(self, key: StreamKey, payload: Any, *, agent_baseline: bool = False) -> IngestResult:
        try:
            return self._commit_snapshot(key, payload, agent_baseline=agent_baseline)
        except InvariantViolation as error:
            self._record_snapshot_conflicts(key, str(payload.snapshot_id), str(error))
            raise

    def _commit_snapshot(self, key: StreamKey, payload: Any, *, agent_baseline: bool) -> IngestResult:
        self._require_stream_identity(key, payload)
        now = _iso(utc_now())
        with self.database.deletion_transaction(key.creator_account_id) as connection:
            from app.core.lifecycle_receipts import begin_canonical
            begin_canonical(connection, key.creator_account_id, "authorized_agent", str(payload.snapshot_id))
            upload = connection.execute(
                """SELECT through_seq,chunk_count,next_chunk_index,expected_chats,expected_messages,
                          expected_coverage_evidence,received_chats,received_messages,
                          received_coverage_evidence,state,starting_checkpoint
                   FROM snapshot_uploads WHERE creator_account_id=? AND agent_installation_id=?
                     AND agent_stream_id=? AND snapshot_id=?""",
                (*key.sql(), str(payload.snapshot_id)),
            ).fetchone()
            checkpoint = self._current_checkpoint(connection, key) or 0
            if upload is None:
                return IngestResult.missing_upload(checkpoint, payload.snapshot_id)
            if int(payload.chunk_count) != int(upload[1]):
                return IngestResult("rejected", checkpoint, snapshot_id=payload.snapshot_id,
                                    next_expected_chunk_index=int(upload[2]), code="chunk_conflict",
                                    detail="snapshot commit chunk_count conflicts with begin")
            if upload[9] == "committed":
                return IngestResult("duplicate", checkpoint, snapshot_id=payload.snapshot_id,
                                    next_expected_chunk_index=int(upload[2]), snapshot_committed=True)
            current_checkpoint = self._current_checkpoint(connection, key)
            if current_checkpoint != upload[10]:
                return IngestResult(
                    "rejected",
                    0 if current_checkpoint is None else current_checkpoint,
                    snapshot_id=payload.snapshot_id,
                    next_expected_chunk_index=int(upload[2]),
                    code="invariant_failed",
                    detail="stream checkpoint changed while snapshot was staged",
                )
            if (
                int(upload[1]) != int(upload[2])
                or int(upload[3]) != int(upload[6])
                or int(upload[4]) != int(upload[7])
                or int(upload[5]) != int(upload[8])
            ):
                return IngestResult("rejected", checkpoint, snapshot_id=payload.snapshot_id,
                                    next_expected_chunk_index=int(upload[2]), code="snapshot_incomplete",
                                    detail="snapshot chunks or record counts are incomplete")
            through_seq = int(upload[0])
            if through_seq < checkpoint:
                return IngestResult("rejected", checkpoint, snapshot_id=payload.snapshot_id,
                                    code="invariant_failed", detail="snapshot through_seq is behind checkpoint")
            recovery = self._latest_recovery(connection, key)
            self._require_staged_position(recovery, checkpoint, payload.snapshot_id, through_seq,
                                          agent_baseline=agent_baseline)
            if agent_baseline:
                # Restart can expose staging written outside this lease. Only
                # deletion markers count, including after a retention sweep.
                markers = connection.execute(
                    """SELECT count(*) FROM snapshot_message_records
                        WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                          AND snapshot_id=? AND is_tombstone=1""", (*key.sql(), str(payload.snapshot_id)),
                ).fetchone()[0]
                if upload[5] or markers != upload[7]:
                    return IngestResult("rejected", checkpoint, snapshot_id=payload.snapshot_id,
                                        code="invariant_failed", detail="staging contains non-baseline records")
            elif connection.execute("PRAGMA user_version").fetchone()[0] >= 41:
                accounted = connection.execute(
                    """SELECT omitted_messages+(SELECT count(*) FROM snapshot_message_records
                           WHERE creator_account_id=?1 AND agent_installation_id=?2
                             AND agent_stream_id=?3 AND snapshot_id=?4)
                       FROM snapshot_uploads WHERE creator_account_id=?1 AND agent_installation_id=?2
                         AND agent_stream_id=?3 AND snapshot_id=?4""",
                    (*key.sql(), str(payload.snapshot_id)),
                ).fetchone()[0]
                if accounted != upload[7]:
                    return IngestResult("rejected", checkpoint, snapshot_id=payload.snapshot_id,
                                        code="snapshot_incomplete", detail="staged messages are incomplete")
            epoch = self._ensure_stream(connection, key, now)
            changed = self._merge_staged_snapshot_entities(
                connection,
                key,
                str(payload.snapshot_id),
                epoch=epoch,
                source_seq=through_seq,
                now=now,
            )
            coverage_scopes: set[str | None] = set()
            if self._add_missing_members(connection, key.creator_account_id, None, now):
                coverage_scopes.add(None)
            for row in connection.execute(
                """SELECT record_json FROM snapshot_coverage_records
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                     AND snapshot_id=? ORDER BY chunk_index,record_index""",
                (*key.sql(), str(payload.snapshot_id)),
            ):
                evidence = json.loads(row[0])
                if evidence["type"].startswith("check."):
                    self.catchup.apply_evidence(connection, key.creator_account_id, evidence, now, snapshot=True)
                    continue
                if self._apply_coverage(connection, key.creator_account_id, evidence, now, snapshot=True):
                    coverage_scopes.add(evidence.get("conversation_id"))
            if coverage_scopes:
                self._remove_replaced_readings(connection, key.creator_account_id)
            revision = None
            if changed or coverage_scopes:
                account = key.creator_account_id
                revision = self._canonical_revision(connection, account, now)
                if connection.execute("PRAGMA user_version").fetchone()[0] < 33:
                    connection.execute(
                        """INSERT INTO projection_work(
                               creator_account_id,canonical_revision,work_kind,conversation_id,created_at
                           ) VALUES (?,?,'reseed',NULL,?)""", (account, revision, now),
                    )
                else:
                    if changed:
                        connection.execute(
                            """INSERT INTO projection_work(
                                   creator_account_id,canonical_revision,work_kind,conversation_id,
                                   created_at,message_ids,erase
                               )
                               SELECT ?,?,'entity',chat_id,?,
                                      CASE WHEN MAX(whole)=0 THEN
                                          json_group_array(message_id) FILTER (WHERE message_id IS NOT NULL)
                                      END,MAX(erase)
                                 FROM (
                                     SELECT chat_id,NULL AS message_id,erase,erase AS whole
                                       FROM snapshot_changed_chats
                                     UNION ALL
                                     SELECT chat_id,message_id,erase,0 FROM snapshot_changed_messages
                                 ) GROUP BY chat_id""",
                            (account, revision, now),
                        )
                    if coverage_scopes:
                        connection.executemany(
                            """INSERT INTO projection_work(
                                   creator_account_id,canonical_revision,work_kind,conversation_id,created_at
                               ) VALUES (?,?,'coverage',?,?)""",
                            ((account, revision, cid, now)
                             for cid in ([None] if None in coverage_scopes else coverage_scopes)),
                        )
            connection.execute(
                """INSERT INTO committed_snapshots(
                       creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,
                       through_seq,chat_count,message_count,coverage_evidence_count,committed_at
                   ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (*key.sql(), str(payload.snapshot_id), through_seq, int(upload[3]),
                 int(upload[4]), int(upload[5]), now),
            )
            self._advance_checkpoint(connection, key, through_seq, now)
            connection.execute(
                """UPDATE snapshot_uploads SET state='committed',committed_at=?
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=?
                     AND snapshot_id=?""",
                (now, *key.sql(), str(payload.snapshot_id)),
            )
            connection.execute(
                """DELETE FROM snapshot_chat_records WHERE creator_account_id=?
                   AND agent_installation_id=? AND agent_stream_id=? AND snapshot_id=?""",
                (*key.sql(), str(payload.snapshot_id)),
            )
            connection.execute(
                """DELETE FROM snapshot_message_records WHERE creator_account_id=?
                   AND agent_installation_id=? AND agent_stream_id=? AND snapshot_id=?""",
                (*key.sql(), str(payload.snapshot_id)),
            )
            connection.execute(
                """DELETE FROM snapshot_coverage_records WHERE creator_account_id=?
                   AND agent_installation_id=? AND agent_stream_id=? AND snapshot_id=?""",
                (*key.sql(), str(payload.snapshot_id)),
            )
            return IngestResult("accepted", through_seq, snapshot_id=payload.snapshot_id,
                                next_expected_chunk_index=int(upload[2]), snapshot_committed=True,
                                canonical_revision=revision)

    def _apply_coverage(
        self, connection: sqlite3.Connection, account_id: str, evidence: dict[str, Any], now: str, *, snapshot=False,
    ) -> bool:
        kind = evidence["type"]
        generation_id = str(evidence["generation_id"])
        if snapshot:
            # Recover only a reading under the current consent. Its evidence
            # may predate a pause or the application of the latest settings.
            revision = connection.execute(
                """SELECT h.consent_revision,g.authorization_revision
                   FROM history_settings h LEFT JOIN coverage_generations g
                     ON g.creator_account_id=h.creator_account_id AND g.generation_id=?
                   WHERE h.creator_account_id=? AND h.authorized_platform_creator_id IS NOT NULL
                     AND h.consent_revision IS NOT NULL AND h.desired_state IN ('running','paused')""",
                (generation_id, account_id),
            ).fetchone()
            if revision is None or revision[0] != evidence.get("authorization_revision", revision[1]):
                return False
        if kind == "generation.started":
            existing = connection.execute(
                """SELECT authorization_revision,as_of FROM coverage_generations
                   WHERE creator_account_id=? AND generation_id=?""",
                (account_id, generation_id),
            ).fetchone()
            if existing:
                if existing[0] != evidence["authorization_revision"] or existing[1] != evidence["as_of"]:
                    raise InvariantViolation("coverage generation identity was reused")
                return False
            if snapshot and connection.execute(
                """SELECT 1 FROM coverage_generations
                    WHERE creator_account_id=? AND retention_utc_us(as_of)>=retention_utc_us(?)""",
                (account_id, evidence["as_of"]),
            ).fetchone():
                # An old reading may have been removed here. It can't replace a newer one.
                return False
            if not snapshot and connection.execute(
                """SELECT 1 FROM history_settings WHERE creator_account_id=? AND consent_revision=?
                    AND authorized_platform_creator_id IS NOT NULL AND desired_state='running'
                    AND effective_state='running' AND required_config_revision=effective_config_revision
                    AND effective_settings_revision=settings_revision""",
                (account_id, evidence["authorization_revision"]),
            ).fetchone() is None:
                raise InvariantViolation(
                    "coverage generation is not authorized by the current applied consent/config"
                )
            connection.execute(
                """UPDATE coverage_generations SET state='superseded',reason_code='new_generation'
                   WHERE creator_account_id=? AND state IN ('discovering','backfilling')""",
                (account_id,),
            )
            connection.execute(
                """INSERT INTO coverage_generations(
                       creator_account_id,generation_id,authorization_revision,as_of,state
                   ) VALUES (?,?,?,?,'discovering')""",
                (account_id, generation_id, evidence["authorization_revision"], evidence["as_of"]),
            )
            self.catchup.reading_changed(connection, account_id, now)
            connection.execute(
                """UPDATE account_coverage_heads SET active_generation_id=?,coverage_revision=coverage_revision+1,
                   updated_at=? WHERE creator_account_id=?""",
                (generation_id, now, account_id),
            )
            return True
        generation = connection.execute(
            """SELECT g.state,g.as_of,g.inventory_ended_at,g.closed_at
               FROM coverage_generations g JOIN account_coverage_heads h
                 ON g.creator_account_id=h.creator_account_id AND g.generation_id=h.active_generation_id
               JOIN history_settings s ON s.creator_account_id=h.creator_account_id
                  AND s.consent_revision=g.authorization_revision
               WHERE h.creator_account_id=? AND g.generation_id=?
                 AND s.authorized_platform_creator_id IS NOT NULL AND s.desired_state IN ('running','paused')""",
            (account_id, generation_id),
        ).fetchone()
        if generation is None:
            if snapshot:
                return False
            raise InvariantViolation("coverage evidence requires the active generation under current consent")
        conversation_id = evidence.get("conversation_id")
        if kind == "inventory.member":
            existing = connection.execute(
                """SELECT 1 FROM coverage_members
                   WHERE creator_account_id=? AND generation_id=? AND conversation_id=?""",
                (account_id, generation_id, conversation_id),
            ).fetchone()
            if existing is not None:
                return False
            if generation[3] is not None and generation[2] is None:
                raise InvariantViolation("closed reading has no completed inventory")
            chat = connection.execute(
                "SELECT 1 FROM account_chats WHERE creator_account_id=? AND chat_id=? AND is_deleted=0",
                (account_id, conversation_id),
            ).fetchone()
            if chat is None and not was_deleted(connection, account_id, conversation_id):
                raise InvariantViolation("inventory member references an unknown conversation")
            connection.execute(
                """INSERT INTO coverage_members(
                       creator_account_id,generation_id,conversation_id
                   ) VALUES (?,?,?)""", (account_id, generation_id, conversation_id)
            )
            changed = True
        elif kind == "inventory.ended":
            if generation[2] is not None:
                if generation[2] == evidence["observed_at"]:
                    return False
                raise InvariantViolation("inventory.ended was replayed with conflicting evidence")
            if generation[0] != "discovering":
                raise InvariantViolation("inventory can only end while discovery is active")
            connection.execute(
                """UPDATE coverage_generations SET inventory_ended_at=?,state='backfilling'
                   WHERE creator_account_id=? AND generation_id=?""",
                (evidence["observed_at"], account_id, generation_id),
            )
            self._add_missing_members(connection, account_id, None, now)
            changed = True
        elif kind in {"conversation.history_started", "conversation.head_reconciled"}:
            if generation[2] is None:
                raise InvariantViolation("conversation evidence requires inventory end")
            member = connection.execute(
                """SELECT history_started_at,earliest_observed_at,head_reconciled_through,unread_reason
                   FROM coverage_members
                   WHERE creator_account_id=? AND generation_id=? AND conversation_id=?""",
                (account_id, generation_id, conversation_id),
            ).fetchone()
            if member is None:
                raise InvariantViolation("conversation evidence requires inventory membership")
            if kind == "conversation.history_started":
                if member[0] is not None:
                    if member[0] == evidence["observed_at"] and member[1] == evidence.get("earliest_observed_at"):
                        return False
                    raise InvariantViolation("conversation history boundary evidence conflicts")
                # Snapshots keep a replacement head in its original slot.
                # A history marker after it cannot undo a later withdrawal.
                connection.execute(
                    """UPDATE coverage_members SET history_started_at=?,earliest_observed_at=?
                       WHERE creator_account_id=? AND generation_id=? AND conversation_id=?""",
                    (evidence["observed_at"], evidence.get("earliest_observed_at"),
                     account_id, generation_id, conversation_id),
                )
            else:
                through, reason = evidence["reconciled_through"], evidence.get("unread_reason")
                if (member[2], member[3]) == (through, reason):
                    return False
                if through is not None and datetime.fromisoformat(through) < datetime.fromisoformat(generation[1]):
                    raise InvariantViolation("conversation head must reconcile at or beyond generation as_of")
                connection.execute(
                    """UPDATE coverage_members SET head_reconciled_through=?,unread_reason=?
                       WHERE creator_account_id=? AND generation_id=? AND conversation_id=?""",
                    (through, reason, account_id, generation_id, conversation_id),
                )
            changed = True
        elif kind == "generation.closed":
            if generation[3] is not None:
                if generation[3] == evidence["closed_at"]:
                    return False
                raise InvariantViolation("generation.closed was replayed with conflicting evidence")
            if generation[0] not in {"discovering", "backfilling"}:
                raise InvariantViolation("coverage generation cannot be closed from its current state")
            if generation[2] is None:
                complete = False
                reason = "inventory_not_frozen"
            else:
                self._add_missing_members(connection, account_id, None, now)
                complete = self._reading(connection, account_id, generation_id)["is_complete"]
                reason = None if complete else "conversation_evidence_missing"
            state = "complete" if complete else "partial"
            connection.execute(
                """UPDATE coverage_generations SET state=?,closed_at=?,reason_code=?
                   WHERE creator_account_id=? AND generation_id=?""",
                (state, evidence["closed_at"], reason, account_id, generation_id),
            )
            connection.execute(
                """UPDATE account_coverage_heads SET
                       active_generation_id=?,
                       last_complete_generation_id=CASE WHEN ? THEN ? ELSE last_complete_generation_id END,
                       coverage_revision=coverage_revision+1,updated_at=?
                   WHERE creator_account_id=?""",
                (generation_id, 1 if complete else 0, generation_id, now, account_id),
            )
            return True
        else:
            raise InvariantViolation(f"unsupported coverage evidence {kind}")
        if changed:
            completed = generation[3] is not None and self._reading(connection, account_id, generation_id)["is_complete"]
            connection.execute(
                """UPDATE account_coverage_heads SET coverage_revision=coverage_revision+1,updated_at=?,
                       last_complete_generation_id=CASE WHEN ? THEN ? ELSE last_complete_generation_id END
                   WHERE creator_account_id=?""", (now, completed, generation_id, account_id),
            )
        return changed

    def commit_delta(self, key: StreamKey, payload: Any) -> IngestResult:
        try:
            return self._commit_delta(key, payload)
        except InvariantViolation as error:
            self._record_delta_conflict(key, payload, str(error))
            raise

    def _commit_delta(self, key: StreamKey, payload: Any) -> IngestResult:
        self._require_stream_identity(key, payload)
        now = _iso(utc_now())
        document = payload.model_dump(mode="json", exclude_unset=True)
        fingerprint = _hash({"source_seq": payload.source_seq, "change": document["change"]})
        transaction = (self.database.deletion_transaction(key.creator_account_id)
                       if document["change"]["type"].endswith(".delete") else self.database.transaction())
        with transaction as connection:
            from app.core.lifecycle_receipts import begin_canonical
            begin_canonical(connection, key.creator_account_id, "authorized_agent", str(payload.event_id))
            epoch = self._ensure_stream(connection, key, now)
            checkpoint = self._current_checkpoint(connection, key)
            if checkpoint is None:
                return IngestResult("gap", 0, code="sequence_gap", retryable=True,
                                    detail="a committed snapshot is required before deltas")
            prior = connection.execute(
                """SELECT source_seq,fingerprint FROM raw_ingest_events
                   WHERE creator_account_id=? AND agent_installation_id=? AND agent_stream_id=? AND event_id=?""",
                (*key.sql(), str(payload.event_id)),
            ).fetchone()
            if prior is not None:
                if int(prior[0]) != payload.source_seq or prior[1] != fingerprint:
                    return IngestResult("rejected", checkpoint, code="invariant_failed",
                                        detail="event_id was reused with different content")
                return IngestResult("duplicate", checkpoint)
            if payload.source_seq <= checkpoint:
                sequence_owner = connection.execute(
                    """SELECT event_id FROM raw_ingest_events
                       WHERE creator_account_id=? AND agent_installation_id=?
                         AND agent_stream_id=? AND source_seq=?""",
                    (*key.sql(), payload.source_seq),
                ).fetchone()
                if sequence_owner is not None and sequence_owner[0] != str(payload.event_id):
                    return IngestResult(
                        "rejected", checkpoint, code="invariant_failed",
                        detail="source_seq was already committed for a different event_id",
                    )
                return IngestResult("duplicate", checkpoint)
            if payload.source_seq != checkpoint + 1:
                return IngestResult("gap", checkpoint, code="sequence_gap", retryable=True,
                                    detail=f"expected source sequence {checkpoint + 1}")
            change = document["change"]
            kind = change["type"]
            recovery = self._latest_recovery(connection, key)
            if recovery and recovery["through_seq"] > checkpoint:
                if recovery["reason"] == "refused_coverage" and kind == "coverage.observed":
                    raise InvariantViolation("coverage repair is pending")
                return IngestResult("gap", checkpoint, code="sequence_gap", retryable=True,
                                    detail="a recovery snapshot is required before deltas")
            # Events already queued at repair still have their original IDs and
            # sequence numbers. Commit the observations without their old proof.
            stale = recovery is not None and payload.source_seq <= recovery["discard_coverage_through_seq"]
            if stale:
                document.pop("check_id", None)
            changed = False
            ignore_observation = False
            conversation_id: str | None = None
            if kind == "delivery.gap":
                changed = self._record_delivery_gap(connection, key, payload.source_seq, change, recovery, now)
            elif kind == "chat.upsert":
                changed = self._merge_chat(connection, key.creator_account_id, change["chat"], epoch,
                                           payload.source_seq, str(payload.event_id), now)
                conversation_id = change["chat"]["chat_id"]
                if changed:
                    self._add_missing_members(
                        connection, key.creator_account_id, conversation_id, now
                    )
            elif kind == "chat.delete":
                conversation_id = change["chat_id"]
                changed = self._delete_entity(connection, key.creator_account_id, "chat",
                                              conversation_id, conversation_id, epoch, payload.source_seq,
                                              str(payload.event_id), now)
            elif kind == "message.upsert":
                conversation_id = change["message"]["chat_id"]
                changed, ignore_observation = self._merge_message(
                    connection, key.creator_account_id, change["message"], epoch,
                    payload.source_seq, str(payload.event_id), now, document.get("check_id"),
                )
                # The fingerprint identifies a retry. Only scope and original time are
                # needed for erasure. Never keep a second copy of the message here.
                scope = {name: change["message"][name] for name in
                         ("message_id", "chat_id", "sender_platform_user_id", "sent_at")}
                document = {"body_discarded": True, "change": {"type": kind, "message": scope}}
            elif kind == "message.delete":
                conversation_id = change["chat_id"]
                changed = self._delete_entity(connection, key.creator_account_id, "message",
                                              change["message_id"], conversation_id, epoch,
                                              payload.source_seq, str(payload.event_id), now)
            elif kind == "coverage.observed" and stale:
                document = {"coverage_discarded": True, "change": {"type": kind}}
            elif kind == "coverage.observed":
                conversation_id = change["evidence"].get("conversation_id")
                if change["evidence"]["type"].startswith("check."):
                    try:
                        changed = self.catchup.apply_evidence(connection, key.creator_account_id,
                            change["evidence"], now, key=key, checkpoint=checkpoint)
                    except CatchupEvidenceError as error:
                        raise InvariantViolation(str(error)) from error
                else:
                    changed = self._apply_coverage(connection, key.creator_account_id, change["evidence"], now)
                    if changed:
                        self._remove_replaced_readings(connection, key.creator_account_id)
            else:
                raise InvariantViolation(f"unsupported ingest change {kind}")
            connection.execute(
                """INSERT INTO raw_ingest_events(
                       creator_account_id,agent_installation_id,agent_stream_id,event_id,source_seq,
                       origin,observed_at,fingerprint,event_json,committed_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (*key.sql(), str(payload.event_id), payload.source_seq, payload.acquisition_origin,
                 now, fingerprint, _json(document), now),
            )
            if kind == "message.upsert" and not ignore_observation:
                observe_message(connection, key, str(payload.event_id), change["message"], now)
            revision = None
            if changed:
                revision = self._canonical_revision(connection, key.creator_account_id, now)
                work_kind = "coverage" if kind in {"coverage.observed", "delivery.gap"} else "entity"
                work = (key.creator_account_id, revision, work_kind, conversation_id, now)
                if work_kind == "entity" and connection.execute("PRAGMA user_version").fetchone()[0] >= 33:
                    ids = None if kind == "chat.delete" else []
                    if kind.startswith("message."):
                        ids = [change.get("message", change)["message_id"]]
                    connection.execute(
                        """INSERT INTO projection_work(
                               creator_account_id,canonical_revision,work_kind,conversation_id,
                               created_at,message_ids,erase
                           ) VALUES (?,?,?,?,?,?,?)""",
                        (*work, None if ids is None else _json(ids), int(kind.endswith(".delete"))),
                    )
                else:
                    connection.execute(
                        """INSERT INTO projection_work(
                               creator_account_id,canonical_revision,work_kind,conversation_id,created_at
                           ) VALUES (?,?,?,?,?)""", work,
                    )
            if payload.acquisition_origin == "passive" and kind != "delivery.gap":
                expires = _iso(utc_now() + timedelta(seconds=120))
                connection.execute(
                    """INSERT INTO live_ingest_state(
                           creator_account_id,last_observed_at,last_committed_at,expires_at,pending_event_count
                       ) VALUES (?,?,?,?,0)
                       ON CONFLICT(creator_account_id) DO UPDATE SET
                           last_observed_at=excluded.last_observed_at,
                           last_committed_at=excluded.last_committed_at,
                           expires_at=excluded.expires_at,pending_event_count=0""",
                    (key.creator_account_id, now, now, expires),
                )
            self._advance_checkpoint(connection, key, payload.source_seq, now)
            return IngestResult("accepted", payload.source_seq, canonical_revision=revision)

    def account_revision(self, account_id: str) -> tuple[int, int]:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT canonical_revision,view_revision FROM account_heads WHERE creator_account_id=?",
                (account_id,),
            ).fetchone()
            return (0, 0) if row is None else (int(row[0]), int(row[1]))

    @staticmethod
    def _reading(connection, account, generation):
        if connection.execute("PRAGMA user_version").fetchone()[0] >= 42:
            return connection.execute(
                """SELECT *,total=complete AS is_complete FROM reading_progress
                   WHERE creator_account_id=? AND generation_id=?""", (account, generation),
            ).fetchone()
        # A restore can still project from an earlier catalog.
        return connection.execute(
            """SELECT g.*,COUNT(m.conversation_id) AS total,
                      COUNT(m.head_reconciled_through) FILTER (WHERE m.history_started_at IS NOT NULL) AS complete,
                      0 AS refused,g.state='complete' AS is_complete
                 FROM coverage_generations g LEFT JOIN coverage_members m USING(creator_account_id,generation_id)
                WHERE g.creator_account_id=? AND g.generation_id=? GROUP BY g.generation_id""",
            (account, generation),
        ).fetchone()

    def coverage(self, account_id: str, *, status_only=False) -> dict[str, Any]:
        def read(connection):
            head = connection.execute(
                """SELECT active_generation_id,last_complete_generation_id
                   FROM account_coverage_heads WHERE creator_account_id=?""",
                (account_id,),
            ).fetchone()
            settings = connection.execute(
                """SELECT desired_state,effective_state FROM history_settings
                   WHERE creator_account_id=?""",
                (account_id,),
            ).fetchone()
            desired = None if settings is None else settings[0]
            effective = None if settings is None else settings[1]
            if head is None or head[0] is None:
                recovering = connection.execute("PRAGMA user_version").fetchone()[0] >= 43 and connection.execute(
                    "SELECT 1 FROM ingest_recovery WHERE creator_account_id=? LIMIT 1", (account_id,)
                ).fetchone() is not None
                phase = "paused" if desired == "paused" else "not_started"
                reason = "conversation_evidence_missing" if recovering else None
                if desired == "revoked":
                    reason = "consent_revoked"
                elif desired == "running" and effective != "running":
                    reason = "configuration_not_applied"
                elif recovering and desired == "running":
                    phase = "repairing"
                return {
                    "status": "partial" if recovering else "unknown", "phase": phase, "generation_id": None,
                    "as_of": None, "discovered_conversations": None,
                    "complete_conversations": 0, "complete_as_of": None,
                    "reason": reason,
                }
            generation = self._reading(connection, account_id, head[0])
            total, complete = generation["total"], generation["complete"]
            closed = generation["closed_at"] is not None and generation["inventory_ended_at"] is not None
            status = "complete" if closed and generation["is_complete"] else "partial"
            if status_only:
                return {"status": status}
            if closed:
                phase = "complete" if total == complete + generation["refused"] else "repairing"
                reason = None if status == "complete" else "conversation_evidence_missing"
            else:
                phase = "blocked" if generation["closed_at"] else generation["state"]
                reason = generation["reason_code"]
            if status != "complete" and desired in {"paused", "revoked"}:
                phase = "paused"
                reason = "consent_revoked" if desired == "revoked" else "history_sync_paused"
            elif status != "complete" and desired == "running" and effective != "running":
                reason = reason or "configuration_not_applied"
            complete_as_of = generation["as_of"] if status == "complete" else None
            if complete_as_of is None and head[1] is not None:
                previous = connection.execute(
                    """SELECT as_of FROM coverage_generations
                       WHERE creator_account_id=? AND generation_id=?""",
                    (account_id, head[1]),
                ).fetchone()
                if previous is not None:
                    complete_as_of = previous[0]
            return {
                "status": status, "phase": phase, "generation_id": generation["generation_id"],
                "as_of": generation["as_of"],
                "discovered_conversations": total, "complete_conversations": complete,
                "complete_as_of": complete_as_of, "reason": reason,
            }

        return self.database.read_or_transaction(read)

    def conversation_coverage(self, account_id: str, conversation_id: str) -> dict[str, Any]:
        with self.database.read() as connection:
            row = connection.execute(
                f"""SELECT m.history_started_at,m.earliest_observed_at,m.head_reconciled_through,
                          {_unread_reason_column(connection)},g.closed_at
                   FROM account_coverage_heads h
                   JOIN coverage_generations g ON g.creator_account_id=h.creator_account_id
                                               AND g.generation_id=h.active_generation_id
                   LEFT JOIN coverage_members m ON m.creator_account_id=g.creator_account_id
                                               AND m.generation_id=g.generation_id
                                               AND m.conversation_id=?
                   WHERE h.creator_account_id=?""",
                (conversation_id, account_id),
            ).fetchone()
            return _conversation_coverage(row, connection, account_id, conversation_id,
                                          generation_exists=row is not None,
                                          generation_closed_at=row[4] if row else None)

    def live_freshness(self, account_id: str, now: datetime | None = None, *, catchup=None) -> dict[str, Any]:
        now = now or utc_now()
        # Reuse the supported check and ingest-state read within this synchronous operation.
        with self.database.shared_reads():
            if self.catchup.supported(account_id):
                status = catchup if catchup is not None else self.catchup.state(account_id, now=now)
                with self.database.read() as connection:
                    row = connection.execute("SELECT last_observed_at,last_committed_at,pending_event_count,expires_at FROM live_ingest_state WHERE creator_account_id=?", (account_id,)).fetchone()
                return {"status": "current" if status["status"] == "current" else "delayed",
                        "last_observed_at": None if row is None else row[0],
                        "last_committed_at": None if row is None else row[1], "expires_at": None if row is None else row[3],
                        "pending_count": None if row is None else row[2], "reason": status["reason"]}
            with self.database.read() as connection:
                row = connection.execute(
                    """SELECT last_observed_at,last_committed_at,expires_at,pending_event_count
                       FROM live_ingest_state WHERE creator_account_id=?""", (account_id,)
                ).fetchone()
                if row is None:
                    return {"status": "unknown", "last_observed_at": None, "last_committed_at": None,
                            "expires_at": None, "pending_count": None, "reason": "no_live_observation"}
                current = datetime.fromisoformat(row[2]) > now and int(row[3] or 0) == 0
                return {"status": "current" if current else "delayed", "last_observed_at": row[0],
                        "last_committed_at": row[1], "expires_at": row[2],
                        "pending_count": row[3], "reason": None if current else "live_observation_expired"}

    def history_settings(self, account_id: str) -> dict[str, Any]:
        with self.database.read() as connection:
            current = connection.execute(
                "SELECT * FROM history_settings WHERE creator_account_id=?", (account_id,)
            ).fetchone()
            if current is not None:
                return dict(current)
        now = _iso(utc_now())
        with self.database.transaction() as connection:
            self._ensure_account(connection, account_id, now)
            row = connection.execute("SELECT * FROM history_settings WHERE creator_account_id=?", (account_id,)).fetchone()
            return dict(row)

    def update_history_settings(self, account_id: str, *, expected_revision: int, values: dict[str, Any]) -> dict[str, Any]:
        now = _iso(utc_now())
        with self.database.transaction() as connection:
            self._ensure_account(connection, account_id, now)
            row = connection.execute(
                "SELECT settings_revision FROM history_settings WHERE creator_account_id=?",
                (account_id,),
            ).fetchone()
            if int(row[0]) != expected_revision:
                raise LookupError("settings_revision_conflict")
            previous = connection.execute("SELECT consent_revision,authorized_platform_creator_id,desired_state FROM history_settings WHERE creator_account_id=?", (account_id,)).fetchone()
            if tuple(previous) != (values.get("consent_revision"), values.get("authorized_platform_creator_id"), values["desired_state"]):
                if tuple(previous[:2]) != (values.get("consent_revision"), values.get("authorized_platform_creator_id")):
                    self.catchup.reading_changed(connection, account_id, now)
                self.catchup.epoch_changed(account_id, now=datetime.fromisoformat(now), connection=connection)
            connection.execute(
                """UPDATE history_settings SET
                       settings_revision=settings_revision+1,
                       consent_policy_version=?,consent_revision=?,
                       authorized_platform_creator_id=?,desired_state=?,
                       required_config_revision=NULL,
                       recent_window_days=?,page_size=?,pages_per_wake=?,
                       request_interval_ms=?,retry_limit=?,updated_at=?
                   WHERE creator_account_id=?""",
                (
                    values["consent_policy_version"], values.get("consent_revision"),
                    values.get("authorized_platform_creator_id"), values["desired_state"],
                    values["recent_window_days"], values["page_size"],
                    values["pages_per_wake"], values["request_interval_ms"],
                    values["retry_limit"], now, account_id,
                ),
            )
        return self.history_settings(account_id)

    def bind_history_config(
        self,
        account_id: str,
        *,
        settings_revision: int,
        config_revision: str,
    ) -> dict[str, Any]:
        """Bind an immutable Agent config to the still-current desired settings revision."""
        now = _iso(utc_now())
        with self.database.transaction() as connection:
            self._ensure_account(connection, account_id, now)
            cursor = connection.execute(
                """UPDATE history_settings SET required_config_revision=?,updated_at=?
                   WHERE creator_account_id=? AND settings_revision=?
                     AND required_config_revision IS NULL""",
                (config_revision, now, account_id, settings_revision),
            )
            if cursor.rowcount != 1:
                row = connection.execute(
                    """SELECT settings_revision,required_config_revision FROM history_settings
                       WHERE creator_account_id=?""",
                    (account_id,),
                ).fetchone()
                if int(row[0]) != settings_revision or row[1] != config_revision:
                    raise LookupError("history_settings_changed_during_publication")
        return self.history_settings(account_id)

    def move_pending_history_config(
        self,
        account_id: str,
        *,
        settings_revision: int,
        old_config_revision: str,
        config_revision: str,
    ) -> bool:
        """Move a still-pending binding after its documents have been compared."""
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """UPDATE history_settings SET required_config_revision=?,updated_at=?
                   WHERE creator_account_id=? AND settings_revision=?
                     AND required_config_revision=? AND required_config_revision!=?
                     AND (effective_config_revision IS NOT required_config_revision
                          OR effective_settings_revision IS NOT settings_revision)""",
                (config_revision, _iso(utc_now()), account_id, settings_revision,
                 old_config_revision, config_revision),
            )
            return cursor.rowcount == 1

    def mark_history_config_applied(
        self, account_id: str, config_revision: str
    ) -> dict[str, Any]:
        """Advance desired history settings to effective only after Agent confirmation."""
        settings = self.history_settings(account_id)
        # The Agent repeats its revision with every heartbeat, also one that does not concern history.
        if settings["required_config_revision"] != config_revision or (
                settings["effective_config_revision"] == config_revision
                and settings["effective_settings_revision"] == settings["settings_revision"]):
            return settings
        now = _iso(utc_now())
        with self.database.transaction() as connection:
            self._ensure_account(connection, account_id, now)
            row = connection.execute(
                """SELECT desired_state,settings_revision,required_config_revision
                   FROM history_settings WHERE creator_account_id=?""",
                (account_id,),
            ).fetchone()
            if row[2] == config_revision:
                desired = str(row[0])
                effective = "not_applied" if desired == "not_started" else desired
                connection.execute(
                    """UPDATE history_settings SET effective_state=?,
                           effective_config_revision=?,effective_settings_revision=?,updated_at=?
                        WHERE creator_account_id=?""",
                    (effective, config_revision, int(row[1]), now, account_id),
                )
        return self.history_settings(account_id)


class ProjectionCursorStale(ValueError):
    """Raised when a page cursor targets a projection generation that is no longer active."""


class ProjectionReplayPending(LookupError):
    """Canonical deletion work is newer than the activated projection."""


class ProjectionDamaged(RuntimeError):
    """The inbox file is damaged. Only a new start makes it again."""


class ProjectionConversationMissing(LookupError):
    """The active projection has no such conversation."""


PROJECTION_BATCH_SIZE = 256
CONVERSATION_BATCH_SIZE = 64


def _quarantine_projection_files(path: Path) -> None:
    """Move a projection database and its WAL/SHM sidecars aside for rebuild.

    Requires no open connections to the path; raises otherwise.
    """
    nonce = uuid4().hex
    with LocalSQLite.exclusive_lifecycle(path) as target:
        # A start can judge the file without its sidecars, but not the sidecars without their file.
        for suffix in ("-wal", "-shm", ""):
            source = Path(f"{target}{suffix}")
            if source.exists():
                os.replace(
                    source,
                    target.with_name(f".{target.name}.{nonce}.quarantine{suffix}"),
                )


class _DueTime(NamedTuple):
    """The time of the newest messages that are due, as each reader compares it."""

    second: str
    end_of_second: str
    exact: int
    rank: bytes


# Stored times are UTC, so their text decides, except in the second that ends the kept period.
_KEPT = "sent_at>=? AND (sent_at>? OR retention_utc_us(sent_at)>?)"
_UNDATED = b"\xff" * 8
# The place of a chat whose messages are all due is the one that it gets when they are removed.
_KEPT_ORDER = """(SELECT cid,rank,unread FROM inbox_order WHERE account=?1 AND slot=?2 AND rank<?7
    UNION ALL SELECT cid,CAST(?4||cid AS BLOB),unread FROM inbox_order
        WHERE account=?1 AND slot=?2 AND rank>=?3 AND rank<?4
    UNION ALL SELECT cid,rank,unread FROM inbox_order WHERE account=?1 AND slot=?2 AND rank>=?4)"""


def _due_time(authority: dict[str, Any]) -> _DueTime:
    days, now = authority["kept_days"], utc_now()
    if authority["swept_at"]:
        now = max(now, datetime.fromisoformat(authority["swept_at"]))
    exact = due_until(days, now)
    if days is None:
        return _DueTime("", "", exact, _UNDATED)
    second = (datetime(1970, 1, 1) + timedelta(microseconds=exact)).isoformat()[:19]
    return _DueTime(second, f"{second}~", exact, ((1 << 63) - exact // 1000).to_bytes(8, "big"))


class InboxSearch:
    capacity = BoundedSemaphore(8)
    waiting = {}
    lock = Lock()
    wake = None

    @classmethod
    def available(cls, resource):
        with cls.lock:
            ready = [entry for entry, key in cls.waiting.items() if key == resource]
            for entry in ready:
                del cls.waiting[entry]
        for entry in ready:
            entry.wake()

    def _wait(self, resource=None):
        with self.lock:
            self.waiting.pop(self, None)
            if resource and self.wake:
                self.waiting[self] = resource

    def __init__(self, owner, account):
        self.owner, self.account = owner, account
        self.db = self.query = self.cut = None
        self.lent, self.anchors = ExitStack(), {}

    def close(self):
        self._wait()
        self.anchors.clear()
        if self.db is not None:
            self.lent.__exit__(*sys.exc_info())
            self.db = self.query = self.cut = None
            self.capacity.release()
            self.available(self.capacity)

    def _changes(self, db, cut):
        if not self.cut or not 0 < (gap := cut["read_revision"] - self.cut["read_revision"]) <= CHANGE_VIEWS_KEPT:
            return None
        # A chat that was due by the old limit can be kept by the new one, without a change of its own.
        if any(cut[name] != self.cut[name] for name in ("kept_days", "swept_at")):
            return None
        rows = db.execute("""SELECT read_revision, generation_id, touched_conversations_json FROM projection_change_log
            WHERE creator_account_id=? AND projection_slot IN (0,1) AND read_revision BETWEEN ? AND ?
            AND change_kind='incremental' ORDER BY read_revision""",
            (self.account, self.cut["read_revision"] + 1, cut["read_revision"])).fetchall()
        if len(rows) != gap or rows[-1][1] != cut["generation_id"]:
            return None
        keys = set()
        for index, (revision, _, changes) in enumerate(rows, self.cut["read_revision"] + 1):
            ids = json.loads(changes)["conversation_ids"]
            if revision != index or ids is None:
                return None
            keys.update(ids)
        return list(keys)

    def _index(self, slot, query, cursor, keys, due):
        db = self.db
        where, param = "cid>?", cursor
        if keys is not None:
            where, param = "cid IN (SELECT value FROM json_each(?))", _json(keys)
            for (unread,) in db.execute(f"DELETE FROM matches WHERE {where} RETURNING unread", (param,)):
                self.total -= 1
                self.unread -= unread
        rows = db.execute(f"""SELECT cid,rank,unread,document_json FROM inbox_order
            CROSS JOIN conversation_summaries ON (creator_account_id,projection_slot,conversation_id)=(account,slot,cid)
            WHERE account=? AND slot=? AND {where} ORDER BY cid LIMIT 100""", (self.account, slot, param)).fetchall()
        for cid, rank, unread, document in rows:
            item = self.owner._kept_summary(db, self.account, slot, document, due)
            if due.rank <= rank < _UNDATED:
                rank = _UNDATED + cid.encode()
            text = (item["latest_message"] or {}).get("text") or ""
            preview = re.sub(f"[{INBOX_SPACE}]+", " ", re.sub("<[^>]+>", " ", text)).strip(INBOX_SPACE)
            if any(query in value.lower() for value in (inbox_title(item), item["platform_user_id"] or "", preview)):
                db.execute("INSERT INTO matches VALUES(?,?,?)", (cid, rank, unread))
                self.total += 1
                self.unread += unread
        return rows[-1][0] if len(rows) == 100 else None

    @observing_damage(lambda self: self.owner.database)
    def page(self, query, unread, after, active):
        _, cut = self.owner._projection_authority(self.account, require_replay=True)
        query = query.strip(INBOX_SPACE).lower()
        if query != self.query:
            self.close()
        if self.db is None:
            self._wait(self.capacity)
            if not self.capacity.acquire(False):
                raise ProjectionReplayPending("search_busy")
            try:
                self._wait()
                self.db = self.lent.enter_context(self.owner.database.lend(require_wal=True))
                self.db.execute("PRAGMA temp_store=MEMORY")
            except Exception:
                if self.db is None:
                    self.capacity.release()
                self.close()
                raise
        db = self.db
        db.execute("BEGIN")
        try:
            self._wait((self.owner, self.account))
            slot = self.owner._inbox_slot(db, self.account, cut)
            self._wait()
            due = _due_time(cut)
            if self.cut != cut:
                keys = self._changes(db, cut)
                if keys is None:
                    db.execute("DROP TABLE IF EXISTS temp.matches")
                    db.execute("CREATE TEMP TABLE matches(cid TEXT PRIMARY KEY,rank BLOB UNIQUE,unread INTEGER)")
                    db.execute("CREATE INDEX matched_unread ON matches(unread,rank)")
                    self.total = self.unread = 0
                    cursor = ""
                    while cursor is not None:
                        if not active():
                            return None
                        cursor = self._index(slot, query, cursor, None, due)
                else:
                    for offset in range(0, len(keys), 100):
                        if not active():
                            return None
                        self._index(slot, query, "", keys[offset:offset + 100], due)
            # Chats can fall due between two pages of one search.
            while keys := [row[0] for row in db.execute(
                    "SELECT cid FROM matches WHERE rank>=? AND rank<? LIMIT 100", (due.rank, _UNDATED))]:
                if not active():
                    return None
                self._index(slot, query, "", keys, due)
            start = self.anchors.get((unread, after), b"" if after is None else None)
            clause = "AND unread=1" if unread else ""
            rows = db.execute(f"""SELECT cid,rank,document_json FROM matches
                CROSS JOIN conversation_summaries ON (creator_account_id,projection_slot,conversation_id)=(?,?,cid)
                WHERE rank>? {clause} ORDER BY rank LIMIT 51""", (self.account, slot, start)).fetchall()
            if len(rows) > 50:
                self.anchors[unread, rows[49][0]] = rows[49][1]
            items = [self.owner._kept_summary(db, self.account, slot, row[2], due) for row in rows[:50]]
            db.commit()
            self.owner.confirm_page_authority(self.account, cut)
            if not active() or self.owner.canonical.database.projection_deletion_fenced(self.account):
                return None
            self.query, self.cut = query, cut
            return dict(creator_account_id=self.account, items=items, total=self.unread if unread else self.total, more=len(rows) > 50)
        except ProjectionReplayPending:
            db.rollback()
            raise
        finally:
            if db.in_transaction or not active():
                self.close()


class ProjectionRepository:
    """Disposable generation-based read models built from canonical account truth."""

    def __init__(
        self,
        database: ProjectionsSQLite,
        canonical: HistoryRepository,
    ) -> None:
        self.database = database
        self.canonical = canonical

    @classmethod
    def create(
        cls,
        path: str | Path,
        canonical: HistoryRepository,
    ) -> "ProjectionRepository":
        return cls(cls.open_database(path), canonical)

    @staticmethod
    def open_database(path: str | Path) -> ProjectionsSQLite:
        migrations_dir = Path(__file__).with_name("projection_sql")

        def _open() -> ProjectionsSQLite:
            database = ProjectionsSQLite(path, key_scope=PROJECTION_KEY_SCOPE)
            MigrationRunner(
                database,
                migrations_dir=migrations_dir,
                lock_path=database.path.parent / ".projection-migration.lock",
                backups_dir=migration_backups_dir(database.path.parent, "projections.sqlite3"),
            ).run()
            return database

        try:
            database = _open()
        except (sqlite3.DatabaseError, MigrationChecksumError) as error:
            if can_pass(error):
                # A lock, a full drive or a disk error says nothing about the file.
                raise
            # The read model is rebuildable derived state. Quarantine an
            # unreadable or schema-drifted file, recreate it empty and remove the
            # old one; canonical catch-up repopulates it. Canonical corruption is
            # never recovered this way.
            _quarantine_projection_files(Path(path))
            database = _open()
            remove_set_aside_stores(database.path.parent)
        return database

    def reset(self) -> None:
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM projection_change_log")
            connection.execute("DELETE FROM projection_analytics")
            connection.execute("DELETE FROM projection_messages")
            connection.execute("DELETE FROM conversation_summaries")
            connection.execute("DELETE FROM projection_accounts")

    def damaged(self) -> bool:
        """Ask the question that makes a new start replace this file. An error in shared work can come from the canonical one."""
        try:
            with self.database.read() as connection:
                return connection.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok"
        except Exception as error:
            return is_unreadable(error)

    def page_reads(self):
        """Share a canonical handle only while delivering one synchronous page."""
        return self.canonical.database.shared_reads()

    def page_retry_check(self, account_id: str) -> Callable[[], bool]:
        """Only restart across forward activation in the same erasure scope."""
        def basis():
            with self.canonical.database.read() as db:
                row = db.execute("""SELECT a.view_revision,e.epoch,h.safety_revision,
                           coalesce((SELECT max(deletion_revision) FROM deletion_barriers
                                     WHERE creator_account_id=?),0)
                    FROM account_heads a JOIN canonical_change_epochs e USING(creator_account_id)
                    JOIN analytics_change_heads h USING(creator_account_id)
                    WHERE a.creator_account_id=?""", (account_id, account_id)).fetchone()
                return (*row, account_kept_days(db, account_id)) if row else None

        initial = basis()

        def safe():
            current = basis()
            return (initial is not None and current is not None and current[0] > initial[0]
                    and current[1:] == initial[1:])

        return safe

    def _projection_authority(
        self, account_id: str, *, require_replay: bool = False
    ) -> tuple[int, dict[str, Any] | None]:
        """Read the canonical activation pointer that makes a projection generation visible."""
        # End this snapshot before another authority check reuses the handle.
        with self.canonical.database.read() as connection, connection:
            connection.execute("BEGIN")
            head = connection.execute(
                """SELECT canonical_revision,view_revision FROM account_heads
                   WHERE creator_account_id=?""",
                (account_id,),
            ).fetchone()
            if head is None:
                return 0, None
            intent = connection.execute(
                """SELECT generation_id,target_canonical_revision,
                          activated_view_revision,projection_committed_at
                     FROM projection_activation_intents
                    WHERE creator_account_id=? AND state='activated'
                      AND activated_view_revision=?
                    ORDER BY target_canonical_revision DESC LIMIT 1""",
                (account_id, int(head[1])),
            ).fetchone()
            revision, closed, swept_at, only_sweeps = int(head[0]), False, None, False
            if intent is None or int(intent[1]) < revision:
                closed, swept_at, only_sweeps = self.canonical.database.removals_pending_in(connection, account_id)
            try:
                days = account_kept_days(connection, account_id)
            except RetentionPolicyError:
                closed = True
            if closed:
                if require_replay:
                    raise ProjectionReplayPending("projection_unavailable")
                intent = None
            elif only_sweeps and intent is not None:
                # The readers already leave out what the replay will remove.
                revision = int(intent[1])
        if intent is None or intent[0] is None or intent[2] is None:
            return revision, None
        return revision, {
            "generation_id": str(intent[0]),
            "projected_revision": int(intent[1]),
            "read_revision": int(intent[2]),
            "generated_at": intent[3],
            "kept_days": days,
            # After the clock was set back, the inbox still holds what a later time has removed.
            "swept_at": swept_at if swept_at and swept_at > _iso(utc_now()) else None,
        }

    @staticmethod
    def _readable_projection_account(
        connection: sqlite3.Connection,
        account_id: str,
        authority: dict[str, Any] | None,
    ) -> sqlite3.Row | None:
        """Return only the projection generation activated by canonical SQLite."""
        if authority is None:
            return None
        # A replay of expired messages also changes the open generation, before its activation.
        return connection.execute(
            """SELECT generation_id,?3,read_revision,generated_at,status,projection_slot
                 FROM projection_accounts
                WHERE creator_account_id=?1 AND generation_id=?2 AND projected_revision>=?3 AND read_revision=?4""",
            (account_id, authority["generation_id"], authority["projected_revision"], authority["read_revision"]),
        ).fetchone()

    @staticmethod
    def _projection_state_document(
        canonical_revision: int,
        account: sqlite3.Row | None,
        *,
        missing_reason: str,
        refused: bool = False,
    ) -> dict[str, Any]:
        if account is None:
            # Without a stored record nothing is missing. A stored record waits for its replay.
            status = "unavailable" if refused else "pending" if canonical_revision else "current"
            return {
                "status": status,
                "canonical_revision": canonical_revision,
                "projected_revision": 0,
                "projected_at": None,
                "reason": None if status == "current" else missing_reason,
            }
        projected = int(account[1])
        stored_status = str(account[4])
        if stored_status == "degraded":
            status = "degraded"
            reason = "projection_degraded"
        elif projected == canonical_revision:
            status = "current"
            reason = None
        else:
            status = "pending"
            reason = "projection_lag"
        return {
            "status": status,
            "canonical_revision": canonical_revision,
            "projected_revision": projected,
            "projected_at": account[3],
            "reason": reason,
        }

    def state(self, account_id: str, *, require_replay: bool = False) -> dict[str, Any]:
        canonical_revision, authority = self._projection_authority(account_id, require_replay=require_replay)
        with self.database.read() as connection:
            connection.execute("BEGIN")
            raw_account = connection.execute(
                "SELECT 1 FROM projection_accounts WHERE creator_account_id=?",
                (account_id,),
            ).fetchone()
            account = self._readable_projection_account(connection, account_id, authority)
        return self._projection_state_document(
            canonical_revision,
            account,
            missing_reason=(
                "projection_missing" if raw_account is None else "projection_activation_pending"
            ),
            refused=authority is None and self._policy_refused(account_id),
        )

    def _policy_refused(self, account_id: str) -> bool:
        """Say whether the archive policy keeps the inbox closed, which no replay ends."""
        with self.canonical.database.read() as connection:
            try:
                account_kept_days(connection, account_id)
            except RetentionPolicyError:
                return True
        return False

    def pending_accounts(self) -> list[str]:
        """Return accounts whose durable projection/activation work needs recovery."""
        with self.canonical.database.read() as connection:
            rows = connection.execute(
                """SELECT creator_account_id FROM projection_work
                     WHERE completed_at IS NULL
                   UNION
                   SELECT creator_account_id FROM projection_activation_intents
                     WHERE state='pending'
                   ORDER BY creator_account_id"""
            ).fetchall()
        return [str(row[0]) for row in rows]

    def pending_inbox_accounts(self):
        with self.database.read() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT account FROM inbox_build")]

    def inbox_index_pending(self, account_id):
        with self.database.read() as db:
            return db.execute("SELECT 1 FROM inbox_build WHERE account=? LIMIT 1", (account_id,)).fetchone() is not None

    def index_inbox_slice(self, account_id, limit=100):
        if not 1 <= limit <= 100:
            raise ValueError("Invalid index slice")
        with self.database.transaction() as db:
            progress = db.execute("SELECT slot,through FROM inbox_build WHERE account=? LIMIT 1", (account_id,)).fetchone()
            if progress is None:
                return 0
            slot, through = progress
            keys = db.execute(
                """SELECT conversation_id FROM conversation_summaries
                   WHERE creator_account_id=? AND projection_slot=? AND conversation_id>?
                   ORDER BY conversation_id LIMIT ?""", (account_id, slot, through, limit),
            ).fetchall()
            if keys:
                db.execute(
                    """INSERT OR IGNORE INTO inbox_order SELECT * FROM inbox_source
                       WHERE account=? AND slot=? AND cid>? AND cid<=?""", (account_id, slot, through, keys[-1][0]),
                )
                db.execute("UPDATE inbox_build SET through=? WHERE account=? AND slot=?", (keys[-1][0], account_id, slot))
            if len(keys) < limit:
                db.execute("DELETE FROM inbox_build WHERE account=? AND slot=?", (account_id, slot))
        if len(keys) < limit:
            InboxSearch.available((self, account_id))
        return len(keys)

    def _inbox_slot(self, db, account, authority):
        active = self._readable_projection_account(db, account, authority)
        if active is None or self.canonical.database.projection_deletion_fenced(account):
            raise ProjectionReplayPending("projection_unavailable")
        slot = int(active[5])
        if db.execute("SELECT 1 FROM inbox_build WHERE account=? AND slot=?", (account, slot)).fetchone():
            raise ProjectionReplayPending("index_pending")
        return slot

    def inbox_window(self, account, *, after=None, unread=False, selected=None, limit=50, start="00"):
        if not 1 <= limit <= 50:
            raise ValueError("Invalid window size")
        _, authority = self._projection_authority(account, require_replay=True)
        with self.database.read_snapshot() as db:
            slot = self._inbox_slot(db, account, authority)
            due = _due_time(authority)
            order = (account, slot, due.rank, _UNDATED)
            scope = (authority["generation_id"], unread)
            if after is not None and after[:2] != scope:
                raise ProjectionCursorStale("cursor_stale")
            total, count = db.execute("SELECT total,unread FROM inbox_counts WHERE account=? AND slot=?",
                                      (account, slot)).fetchone()
            predicate = "AND unread=1" if unread else ""
            floor = after[2] if after else bytes.fromhex(start)
            above = db.execute(f"SELECT rank FROM {_KEPT_ORDER} WHERE rank<?5 ORDER BY rank DESC LIMIT ?6",
                               (*order, floor, 2 * limit, min(floor, due.rank))).fetchall()
            previous = above[limit - 1][0].hex() if len(above) == 2 * limit else "00" if above else None
            keys = db.execute(
                f"""SELECT cid,rank FROM {_KEPT_ORDER} WHERE rank>{"" if after else "="}?5 {predicate}
                    ORDER BY rank LIMIT ?6""", (*order, floor, limit + 1, due.rank),
            ).fetchall()

            def summary(cid):
                row = db.execute(
                    """SELECT document_json FROM conversation_summaries WHERE creator_account_id=?
                       AND projection_slot=? AND conversation_id=?""", (account, slot, cid),
                ).fetchone()
                return self._kept_summary(db, account, slot, row[0], due) if row else None

            items = [summary(key[0]) for key in keys[:limit]]
            choice = summary(selected) if selected is not None else None
            cursor = (*scope, keys[limit - 1][1]) if len(keys) > limit else None
        self.confirm_page_authority(account, authority)
        if self.canonical.database.projection_deletion_fenced(account):
            raise ProjectionReplayPending("projection_unavailable")
        return dict(items=items, selected=choice, next=cursor, total=total, unread=count, generation=authority,
                    rank=keys[0][1].hex() if keys else None, previous=previous, following=keys[limit][1].hex() if cursor else None)

    def _kept_summary(self, connection, account, slot, document, due):
        """Read the summary of a chat as it is without its due messages."""
        item = json.loads(document)
        # A retained summary can outlive the earliest message between sweeps.
        coverage = item["coverage"]
        earliest = coverage["earliest_available_at"]
        if earliest is not None and retention_utc_us(earliest) <= due.exact:
            coverage.update(status="partial", boundary=None, earliest_available_at=None)
            if coverage["reason_code"] != "chat_unreadable":
                coverage["reason_code"] = "not_observed"
        newest = item["last_message_at"]
        if newest is not None and retention_utc_us(newest) <= due.exact:
            kept, _ = self._kept_messages(connection, (account, slot, item["conversation_id"]), None, 1, due)
            item["latest_message"] = kept[0] if kept else None
            item["last_message_at"] = kept[0]["sent_at"] if kept else None
        return item

    def active_generation(self, account_id: str) -> dict[str, Any] | None:
        _, authority = self._projection_authority(account_id)
        return self._active_generation(account_id, authority)

    def _active_generation(self, account_id, authority):
        with self.database.read() as connection:
            connection.execute("BEGIN")
            row = self._readable_projection_account(connection, account_id, authority)
        if row is None:
            return None
        return {
            "generation_id": row[0],
            "projected_revision": int(row[1]),
            "read_revision": int(row[2]),
            "generated_at": row[3],
        }

    @staticmethod
    def _metric(
        value: int | None,
        *,
        basis: str,
        observed_range: dict[str, str | None],
        complete_range: dict[str, str | None] | None,
        sample_size: int,
        as_of: str,
        projection_revision: int,
    ) -> dict[str, Any]:
        return {
            "value": value,
            "basis": basis,
            "observed_range": observed_range,
            "complete_range": complete_range,
            "sample_size": sample_size,
            "as_of": as_of,
            "projection_revision": projection_revision,
        }

    def _ensure_activation_intent(
        self, account_id: str, target_revision: int, now: str
    ) -> None:
        with self.canonical.database.transaction() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO projection_activation_intents(
                       creator_account_id,target_canonical_revision,state,requested_at
                   ) VALUES (?,?,'pending',?)""",
                (account_id, target_revision, now),
            )

    def _activate_committed_projection(
        self,
        account_id: str,
        *,
        target_revision: int,
        generation_id: str,
        read_revision: int,
        committed_at: str,
        both_through: int = 0,
        finish_reseed: bool = False,
    ) -> None:
        """Converge the canonical activation intent after projection commit/restart."""
        with self.canonical.database.deletion_transaction(account_id, removes=False) as connection:
            head = connection.execute(
                "SELECT view_revision FROM account_heads WHERE creator_account_id=?",
                (account_id,),
            ).fetchone()
            if head is None:
                raise RuntimeError("projection activation account is missing")
            current_view = int(head[0])
            if current_view > read_revision:
                raise RuntimeError("projection activation would regress the Bridge revision")
            connection.execute(
                """UPDATE account_heads SET view_revision=MAX(view_revision,?),updated_at=?
                   WHERE creator_account_id=?""",
                (read_revision, committed_at, account_id),
            )
            connection.execute(
                """UPDATE projection_work INDEXED BY projection_work_pending SET completed_at=?
                   WHERE creator_account_id=? AND completed_at IS NULL
                     AND canonical_revision<=? AND NOT (? AND work_kind='reseed')""",
                (committed_at, account_id, target_revision, finish_reseed),
            )
            self._forget_applied_keys(connection, account_id, both_through)
            # Both slots hold this work, so no replay starts before it. A deletion that is
            # under way still reads from its full replay when that was done.
            connection.execute(
                """DELETE FROM projection_work WHERE work_id IN (
                       SELECT work_id FROM projection_work AS work
                        WHERE creator_account_id=? AND canonical_revision<=? AND completed_at IS NOT NULL
                          AND NOT (work_kind='reseed' AND conversation_id IS NULL AND EXISTS (
                              SELECT 1 FROM managed_deletion_operations AS operation
                               WHERE operation.creator_account_id=work.creator_account_id
                                 AND operation.requested_at=work.created_at AND operation.status<>'complete'))
                        ORDER BY canonical_revision LIMIT ?)""",
                (account_id, both_through, REPLAYED_ROWS_REMOVED),
            )
            connection.execute(
                """UPDATE projection_activation_intents
                      SET state='superseded'
                    WHERE creator_account_id=? AND state='pending'
                      AND target_canonical_revision<?""",
                (account_id, target_revision),
            )
            connection.execute(
                """DELETE FROM projection_activation_intents
                    WHERE creator_account_id=?1 AND target_canonical_revision IN (
                       SELECT target_canonical_revision FROM projection_activation_intents
                        WHERE creator_account_id=?1 AND target_canonical_revision<?2
                        ORDER BY target_canonical_revision LIMIT ?3)""",
                (account_id, target_revision, REPLAYED_ROWS_REMOVED),
            )
            connection.execute(
                """INSERT INTO projection_activation_intents(
                       creator_account_id,target_canonical_revision,state,requested_at,
                       generation_id,activated_view_revision,projection_committed_at,activated_at
                   ) VALUES (?,?,'activated',?,?,?,?,?)
                   ON CONFLICT(creator_account_id,target_canonical_revision) DO UPDATE SET
                       state='activated',generation_id=excluded.generation_id,
                       activated_view_revision=excluded.activated_view_revision,
                       projection_committed_at=excluded.projection_committed_at,
                       activated_at=excluded.activated_at""",
                (
                    account_id,
                    target_revision,
                    committed_at,
                    generation_id,
                    read_revision,
                    committed_at,
                    committed_at,
                ),
            )

    @staticmethod
    def _delete_projection_conversations(
        connection: sqlite3.Connection,
        account_id: str,
        projection_slot: int,
        conversation_ids: list[str],
    ) -> None:
        if not conversation_ids:
            return
        placeholders = ",".join("?" for _ in conversation_ids)
        parameters: list[Any] = [account_id, projection_slot, *conversation_ids]
        for table in (
            "projection_messages",
            "conversation_summaries",
        ):
            connection.execute(
                f"DELETE FROM {table} WHERE creator_account_id=? AND projection_slot=? "
                f"AND conversation_id IN ({placeholders})",
                parameters,
            )

    def _project_conversation_entities(
        self,
        canonical_connection: sqlite3.Connection,
        projection_connection: sqlite3.Connection,
        account_id: str,
        projection_slot: int,
        conversation_ids: list[str],
        *,
        message_ids: list[str] | None = None,
        totals: list[int] | None = None,
        replayed: set[str] | None = None,
    ) -> None:
        if not conversation_ids:
            return
        if message_ids is None:
            placeholders = ",".join("?" for _ in conversation_ids)
            cursor = canonical_connection.execute(
                f"""SELECT chat_id,message_id,text,sent_at,direction
                      FROM account_messages
                     WHERE creator_account_id=? AND is_deleted=0
                       AND chat_id IN ({placeholders})
                     ORDER BY chat_id,sent_at,message_id""",
                (account_id, *conversation_ids),
            )
        elif message_ids:
            placeholders = ",".join("?" for _ in message_ids)
            cursor = canonical_connection.execute(
                f"""SELECT chat_id,message_id,text,sent_at,direction
                      FROM account_messages
                     WHERE creator_account_id=? AND message_id IN ({placeholders}) AND is_deleted=0""",
                (account_id, *message_ids),
            )
        else:
            return
        while rows := cursor.fetchmany(PROJECTION_BATCH_SIZE):
            if message_ids is not None:
                rows = [row for row in rows if row[0] == conversation_ids[0]]
            for _, message_id, _, _, direction in rows:
                if replayed is not None:
                    replayed.add(message_id)
                if totals is not None:
                    totals[1] += 1
                    totals[2 if direction == "inbound" else 3] += 1
            projection_connection.executemany(
                """INSERT INTO projection_messages(
                       creator_account_id,projection_slot,conversation_id,message_id,text,sent_at,
                       direction,sentiment
                   ) VALUES (?,?,?,?,?,?,?,'unknown')""",
                ((account_id, projection_slot, *row) for row in rows),
            )

    def _write_conversation_summaries(
        self,
        canonical_connection: sqlite3.Connection,
        projection_connection: sqlite3.Connection,
        account_id: str,
        projection_slot: int,
        chat_rows: list[sqlite3.Row],
        *,
        active_generation: str | None,
        generation_closed_at: str | None,
    ) -> None:
        if not chat_rows:
            return
        ids = [str(row[0]) for row in chat_rows]
        placeholders = ",".join("?" for _ in ids)
        members: dict[str, sqlite3.Row] = {}
        if active_generation is not None:
            members = {
                str(row[0]): row[1:]
                for row in canonical_connection.execute(
                    f"""SELECT conversation_id,history_started_at,earliest_observed_at,
                                head_reconciled_through,{_unread_reason_column(canonical_connection)}
                           FROM coverage_members
                          WHERE creator_account_id=? AND generation_id=?
                            AND conversation_id IN ({placeholders})""",
                    (account_id, active_generation, *ids),
                )
            }
        documents: list[tuple[str, int, str, str]] = []
        for chat in chat_rows:
            conversation_id = str(chat[0])
            latest = projection_connection.execute(
                """SELECT message_id,text,sent_at,direction,sentiment FROM projection_messages
                   WHERE creator_account_id=? AND projection_slot=? AND conversation_id=?
                   ORDER BY sent_at DESC,message_id DESC LIMIT 1""",
                (account_id, projection_slot, conversation_id),
            ).fetchone()
            document = {
                "conversation_id": conversation_id,
                "platform_user_id": chat[1],
                "display_name": chat[2],
                "unread_count": 0,
                "last_message_at": None if latest is None else latest[2],
                "latest_message": None
                if latest is None
                else {
                    "message_id": latest[0],
                    "text": latest[1],
                    "sent_at": latest[2],
                    "direction": latest[3],
                    "sentiment": latest[4],
                },
                "coverage": _conversation_coverage(
                    members.get(conversation_id), canonical_connection, account_id, conversation_id,
                    generation_exists=active_generation is not None,
                    generation_closed_at=generation_closed_at,
                ),
            }
            documents.append((account_id, projection_slot, conversation_id, _json(document)))
        projection_connection.executemany(
            """INSERT INTO conversation_summaries(
                   creator_account_id,projection_slot,conversation_id,document_json
               ) VALUES (?,?,?,?)
               ON CONFLICT(creator_account_id,projection_slot,conversation_id) DO UPDATE SET
                   document_json=excluded.document_json""",
            documents,
        )

    @staticmethod
    def _remove_messages(connection, account_id, slot, ids, totals):
        placeholders = ",".join("?" for _ in ids)
        params = (account_id, slot, *ids)
        removed = connection.execute(
            f"""DELETE FROM projection_messages WHERE creator_account_id=? AND projection_slot=?
                AND message_id IN ({placeholders}) RETURNING direction""", params,
        )
        for (direction,) in removed:
            if totals is not None:
                totals[1] -= 1
                totals[2 if direction == "inbound" else 3] -= 1

    def _process_conversation_ids(
        self,
        canonical_connection: sqlite3.Connection,
        projection_connection: sqlite3.Connection,
        account_id: str,
        projection_slot: int,
        conversation_ids: list[str],
        rebuild_ids: list[str],
        *,
        active_generation: str | None,
        generation_closed_at: str | None,
        replace_existing: bool = True,
        keyed_ids: list[str] | None = None,
        totals: list[int] | None = None,
        replayed: set[str] | None = None,
    ) -> None:
        if not conversation_ids:
            return
        placeholders = ",".join("?" for _ in conversation_ids)
        chat_rows = canonical_connection.execute(
            f"""SELECT chat_id,platform_user_id,display_name
                  FROM account_chats
                 WHERE creator_account_id=? AND is_deleted=0
                   AND chat_id IN ({placeholders}) ORDER BY chat_id""",
            (account_id, *conversation_ids),
        ).fetchall()
        keyed = set(keyed_ids or ())
        whole = [cid for cid in rebuild_ids if cid not in keyed]
        if totals is not None:
            previous = projection_connection.execute(
                f"""SELECT COUNT(*) FROM conversation_summaries
                    WHERE creator_account_id=? AND projection_slot=? AND conversation_id IN ({placeholders})""",
                (account_id, projection_slot, *conversation_ids),
            ).fetchone()[0]
            totals[0] += len(chat_rows) - previous
        if replace_existing and whole:
            if totals is not None:
                marks = ",".join("?" for _ in whole)
                for direction, count in projection_connection.execute(
                    f"""SELECT direction,COUNT(*) FROM projection_messages
                        WHERE creator_account_id=? AND projection_slot=? AND conversation_id IN ({marks})
                        GROUP BY direction""", (account_id, projection_slot, *whole),
                ):
                    totals[1] -= count
                    totals[2 if direction == "inbound" else 3] -= count
            self._delete_projection_conversations(projection_connection, account_id, projection_slot, whole)

        def summaries(rows):
            self._write_conversation_summaries(
                canonical_connection, projection_connection, account_id, projection_slot, rows,
                active_generation=active_generation, generation_closed_at=generation_closed_at,
            )

        rebuild = set(rebuild_ids)
        if rebuild:
            summaries([row for row in chat_rows if row[0] in rebuild])
        parents = {row[0] for row in chat_rows if row[0] in rebuild}
        # A legacy rebuild can receive a moved identifier from a later batch.
        message_chats = rebuild_ids if replayed is not None else (keyed_ids or ())
        for cid in message_chats:
            messages = projection_connection.execute(
                "SELECT message_id FROM projection_touched_messages WHERE conversation_id=?",
                (cid,),
            )
            parent = [cid] if cid in keyed and cid in parents else []
            while batch := messages.fetchmany(PROJECTION_BATCH_SIZE):
                # A later import can reuse an erased identifier under a different parent.
                ids = [row[0] for row in batch if replayed is None or row[0] not in replayed]
                if not ids:
                    continue
                self._remove_messages(projection_connection, account_id, projection_slot, ids, totals)
                self._project_conversation_entities(
                    canonical_connection, projection_connection, account_id, projection_slot,
                    parent, message_ids=ids, totals=totals, replayed=replayed,
                )
        self._project_conversation_entities(
            canonical_connection, projection_connection, account_id, projection_slot,
            [cid for cid in whole if cid in parents], totals=totals, replayed=replayed,
        )
        summaries(chat_rows)

    @staticmethod
    def _clear_projection_slot(
        connection: sqlite3.Connection, account_id: str, projection_slot: int
    ) -> None:
        for table in (
            "projection_messages",
            "conversation_summaries",
        ):
            connection.execute(
                f"DELETE FROM {table} WHERE creator_account_id=? AND projection_slot=?",
                (account_id, projection_slot),
            )
        connection.execute(
            """DELETE FROM projection_analytics
                WHERE creator_account_id=? AND projection_slot=?""",
            (account_id, projection_slot),
        )

    def _materialize_standby(self, connection, account_id, source_slot):
        target_slot = 1 - source_slot
        self._clear_projection_slot(connection, account_id, target_slot)
        connection.execute(
            """INSERT INTO projection_accounts
               SELECT creator_account_id,?,'standby:'||generation_id,projected_revision,read_revision-1,generated_at,status
               FROM projection_accounts WHERE creator_account_id=? AND projection_slot=?
               ON CONFLICT(creator_account_id,projection_slot) DO UPDATE SET
                 generation_id=excluded.generation_id,projected_revision=excluded.projected_revision,
                 read_revision=excluded.read_revision,generated_at=excluded.generated_at,status=excluded.status""",
            (target_slot, account_id, source_slot),
        )
        for table, columns in (
            ("conversation_summaries", "conversation_id,document_json"),
            ("projection_messages", "conversation_id,message_id,text,sent_at,direction,sentiment"),
            ("projection_analytics", "document_json"),
        ):
            connection.execute(
                f"""INSERT INTO {table}(creator_account_id,projection_slot,{columns})
                    SELECT creator_account_id,?,{columns} FROM {table}
                    WHERE creator_account_id=? AND projection_slot=?""",
                (target_slot, account_id, source_slot),
            )

    def _finish_reseed(self, account_id, slot, revision, now):
        # The prior read revision must survive until canonical activation commits.
        with self.database.transaction() as connection:
            self._materialize_standby(connection, account_id, slot)
        with self.canonical.database.transaction() as connection:
            connection.execute(
                """UPDATE projection_work INDEXED BY projection_work_pending SET completed_at=?
                   WHERE creator_account_id=? AND completed_at IS NULL AND canonical_revision<=?""",
                (now, account_id, revision),
            )
            self._forget_applied_keys(connection, account_id, revision)

    @staticmethod
    def _forget_applied_keys(connection, account_id, revision):
        if revision and connection.execute("PRAGMA user_version").fetchone()[0] >= 33:
            connection.execute(
                """UPDATE projection_work INDEXED BY projection_work_evidence
                   SET message_ids=NULL,erase=0 WHERE creator_account_id=? AND canonical_revision<=?
                     AND (message_ids IS NOT NULL OR erase=1)""", (account_id, revision),
            )

    def catch_up(self, account_id: str) -> dict[str, Any] | None:
        """Replay durable work into the inactive slot, then canonically activate it."""
        with self.canonical.database.lend() as canonical_connection:
            canonical_connection.execute("BEGIN")
            work = canonical_connection.execute(
                """SELECT MAX(canonical_revision) FROM projection_work INDEXED BY projection_work_pending
                    WHERE creator_account_id=? AND completed_at IS NULL""",
                (account_id,),
            ).fetchone()
            target_revision = None if work is None or work[0] is None else int(work[0])
            pending_intent = canonical_connection.execute(
                """SELECT MAX(target_canonical_revision)
                     FROM projection_activation_intents
                    WHERE creator_account_id=? AND state='pending'""",
                (account_id,),
            ).fetchone()
            pending_target = None if pending_intent is None else pending_intent[0]
            head = canonical_connection.execute(
                """SELECT canonical_revision,view_revision FROM account_heads
                    WHERE creator_account_id=?""",
                (account_id,),
            ).fetchone()
            current_view = 0 if head is None else int(head[1])
            activated = canonical_connection.execute(
                """SELECT generation_id,target_canonical_revision FROM projection_activation_intents
                    WHERE creator_account_id=? AND state='activated'
                      AND activated_view_revision=?
                    ORDER BY target_canonical_revision DESC LIMIT 1""",
                (account_id, current_view),
            ).fetchone()
            active_generation_id = None if activated is None else activated[0]
            active_revision = 0 if activated is None else int(activated[1])

            with self.database.read() as connection:
                slots = connection.execute(
                    """SELECT generation_id,projected_revision,read_revision,generated_at,
                              status,projection_slot
                         FROM projection_accounts WHERE creator_account_id=?
                        ORDER BY projection_slot""",
                    (account_id,),
                ).fetchall()
            active_projection = next(
                (
                    row
                    for row in slots
                    if active_generation_id is not None
                    and str(row[0]) == str(active_generation_id)
                    and int(row[2]) == current_view
                ),
                None,
            )

            if target_revision is None and activated is not None and active_projection is None:
                # Completed work was lost with the inbox file that held its result.
                target_revision = int(head[0])
            recovery_target = target_revision if target_revision is not None else pending_target
            keyed = canonical_connection.execute("PRAGMA user_version").fetchone()[0] >= 33
            closed, swept_at, _ = self.canonical.database.removals_pending_in(canonical_connection, account_id)
            erasure = closed or swept_at is not None
            committed = None
            # With no prior activation, only an intent with completed work can resume.
            if recovery_target is not None and (activated is not None or target_revision is None):
                committed = max(
                    (
                        row
                        for row in slots
                        if head is not None and int(recovery_target) <= row[1] <= head[0]
                        and current_view <= row[2] <= current_view + 1
                    ),
                    key=lambda row: (int(row[1]), int(row[2])),
                    default=None,
                )
                if committed is not None and not erasure and (
                    int(committed[2]) > current_view
                    or (
                        active_projection is not None
                        and int(active_projection[1]) >= int(recovery_target)
                    )
                ):
                    finish = canonical_connection.execute(
                        """SELECT 1 FROM projection_work INDEXED BY projection_work_pending
                           WHERE creator_account_id=? AND completed_at IS NULL AND work_kind='reseed'
                           AND canonical_revision<=? LIMIT 1""", (account_id, committed[1]),
                    ).fetchone() is not None and any(row[1] < committed[1] for row in slots)
                    canonical_connection.rollback()
                    self._activate_committed_projection(
                        account_id,
                        target_revision=int(committed[1]),
                        generation_id=str(committed[0]),
                        read_revision=int(committed[2]),
                        committed_at=str(committed[3]),
                        both_through=min(int(row[1]) for row in slots),
                        finish_reseed=finish,
                    )
                    if finish:
                        self._finish_reseed(account_id, committed[5], committed[1], committed[3])
                    return {"view_revision": int(committed[2])}

            if target_revision is None:
                canonical_connection.rollback()
                return None

            active_slot = None if active_projection is None else int(active_projection[5])
            if active_slot is not None:
                build_slot = 1 - active_slot
            elif slots:
                # Erasure can leave both slots at the same projected revision.
                candidate = max(slots, key=lambda row: (row[2] == current_view + 1, row[1]))
                build_slot = int(candidate[5])
            else:
                build_slot = 0
            base_projection = next(
                (row for row in slots if int(row[5]) == build_slot), None
            )
            base_revision = 0 if base_projection is None else int(base_projection[1])
            if erasure:
                base_revision = min(base_revision, active_revision)
            replay = canonical_connection.execute(
                """SELECT MAX(CASE WHEN work_kind='reseed' THEN 1 ELSE 0 END),
                          MAX(CASE WHEN work_kind='coverage' AND conversation_id IS NULL
                                   THEN 1 ELSE 0 END)
                     FROM projection_work
                    WHERE creator_account_id=? AND canonical_revision>?
                      AND canonical_revision<=?""",
                (account_id, base_revision, target_revision),
            ).fetchone()
            full_reseed = base_projection is None or active_projection is None or bool(replay[0])
            finish_reseed = full_reseed and active_slot is not None and not closed
            has_global_coverage = bool(replay[1])

            now = _iso(utc_now())
            self._ensure_activation_intent(account_id, target_revision, now)
            generation_id = str(uuid4())
            next_view = current_view + 1
            coverage_head = canonical_connection.execute(
                """SELECT active_generation_id FROM account_coverage_heads
                   WHERE creator_account_id=?""",
                (account_id,),
            ).fetchone()
            active_generation = None if coverage_head is None else coverage_head[0]
            generation_closed_at = None
            complete_reading = False
            if active_generation is not None:
                generation = self.canonical._reading(canonical_connection, account_id, active_generation)
                if generation is not None:
                    generation_closed_at = generation["closed_at"]
                    complete_reading = (generation_closed_at is not None and generation["inventory_ended_at"] is not None
                                        and generation["is_complete"])

            with self.database.transaction() as projection_connection:
                projection_connection.execute(
                    """DELETE FROM projection_change_log
                        WHERE creator_account_id=? AND (read_revision<=? OR projection_slot=? AND read_revision>=?)""",
                    (account_id, next_view - CHANGE_VIEWS_KEPT, build_slot, next_view),
                )
                projection_connection.execute(
                    """INSERT INTO projection_accounts(
                           creator_account_id,projection_slot,generation_id,projected_revision,
                           read_revision,generated_at,status
                       ) VALUES (?,?,?,?,?,?,'current')
                       ON CONFLICT(creator_account_id,projection_slot) DO UPDATE SET
                           generation_id=excluded.generation_id,
                           projected_revision=excluded.projected_revision,
                           read_revision=excluded.read_revision,
                           generated_at=excluded.generated_at,status='current'""",
                    (
                        account_id,
                        build_slot,
                        generation_id,
                        target_revision,
                        next_view,
                        now,
                    ),
                )
                projection_connection.execute(
                    """CREATE TEMP TABLE projection_touched_conversations(
                           conversation_id TEXT PRIMARY KEY, rebuild_entities INTEGER NOT NULL
                       ) WITHOUT ROWID"""
                )
                projection_connection.execute(
                    """CREATE TEMP TABLE projection_touched_messages(
                           conversation_id TEXT, message_id TEXT,
                           PRIMARY KEY(conversation_id,message_id)
                       ) WITHOUT ROWID"""
                )
                work_keys = "message_ids" if keyed else "NULL"
                cursor = canonical_connection.execute(
                    f"""SELECT work_kind,conversation_id,{work_keys}
                       FROM projection_work
                      WHERE creator_account_id=? AND canonical_revision>?
                        AND canonical_revision<=? ORDER BY canonical_revision""",
                    (account_id, base_revision, target_revision),
                )
                replay_slots = [build_slot]
                if erasure and not full_reseed and keyed:
                    replay_slots.append(active_slot)
                while rows := cursor.fetchmany(PROJECTION_BATCH_SIZE):
                    # Coverage, keyed replay and whole conversation removal in increasing precedence.
                    projection_connection.executemany(
                        """INSERT INTO projection_touched_conversations VALUES (?,?)
                           ON CONFLICT(conversation_id) DO UPDATE SET
                             rebuild_entities=MAX(rebuild_entities,excluded.rebuild_entities)""",
                        ((chat, 0 if kind == "coverage" else 2 if keys is None else 1)
                         for kind, chat, keys in rows if chat is not None),
                    )
                    projection_connection.executemany(
                        """INSERT OR IGNORE INTO projection_touched_messages
                           SELECT ?,value FROM json_each(?)""",
                        ((chat, keys) for _, chat, keys in rows if keys is not None and chat is not None),
                    )

                metric_names = ("total_conversations", "total_messages", "inbound_messages", "outbound_messages")
                totals = None
                if full_reseed:
                    self._clear_projection_slot(projection_connection, account_id, build_slot)
                    chat_cursor = canonical_connection.execute(
                        """SELECT chat_id FROM account_chats
                           WHERE creator_account_id=? AND is_deleted=0 ORDER BY chat_id""",
                        (account_id,),
                    )
                    while chat_rows := chat_cursor.fetchmany(CONVERSATION_BATCH_SIZE):
                        ids = [str(row[0]) for row in chat_rows]
                        self._process_conversation_ids(
                            canonical_connection, projection_connection, account_id, build_slot, ids, ids,
                            active_generation=active_generation, generation_closed_at=generation_closed_at,
                            replace_existing=False,
                        )
                    change_kind = "reseed"
                else:
                    previous = projection_connection.execute(
                        "SELECT document_json FROM projection_analytics WHERE creator_account_id=? AND projection_slot=?",
                        (account_id, build_slot),
                    ).fetchone()
                    if previous is not None:
                        document = json.loads(previous[0])
                        totals = [document[name]["value"] for name in metric_names]
                    replayed = {slot: set() for slot in replay_slots} if erasure else {}
                    touched_cursor = projection_connection.execute(
                        """SELECT conversation_id,rebuild_entities
                           FROM projection_touched_conversations ORDER BY conversation_id"""
                    )
                    while touched := touched_cursor.fetchmany(CONVERSATION_BATCH_SIZE):
                        ids = [row[0] for row in touched]
                        rebuild_ids = [cid for cid, mode in touched if mode]
                        keyed_ids = [cid for cid, mode in touched if mode == 1]
                        # Imports under an upstream tombstone are counted but have no visible parent.
                        placeholders = ",".join("?" for _ in ids)
                        hidden = canonical_connection.execute(
                            f"""SELECT entity_id FROM entity_tombstones WHERE creator_account_id=?
                                 AND entity_kind='chat' AND entity_id IN ({placeholders})""",
                            (account_id, *ids),
                        )
                        for (cid,) in hidden:
                            if not projection_connection.execute(
                                """SELECT 1 FROM conversation_summaries WHERE creator_account_id=?
                                   AND projection_slot=? AND conversation_id=?""", (account_id, build_slot, cid),
                            ).fetchone():
                                totals = None
                                break
                            # A new tombstone can share a batch with a subsequent import.
                            if totals is not None and committed is None:
                                for (direction,) in canonical_connection.execute(
                                    """SELECT m.direction FROM account_messages AS m
                                       JOIN account_chats AS c USING (creator_account_id,chat_id)
                                       WHERE m.creator_account_id=? AND m.chat_id=?
                                         AND m.is_deleted=0 AND c.is_deleted=1""",
                                    (account_id, cid),
                                ):
                                    totals[1] += 1
                                    totals[2 if direction == "inbound" else 3] += 1
                        for slot in replay_slots:
                            # A committed candidate already includes the deletion in its totals.
                            adjust = slot == build_slot and committed is None
                            self._process_conversation_ids(
                                canonical_connection, projection_connection, account_id, slot, ids, rebuild_ids,
                                active_generation=active_generation, generation_closed_at=generation_closed_at,
                                keyed_ids=keyed_ids, totals=totals if adjust else None, replayed=replayed.get(slot),
                            )
                        if erasure and not keyed:
                            self._delete_projection_conversations(projection_connection, account_id, active_slot, ids)
                    change_kind = "incremental"
                    if has_global_coverage:
                        chat_cursor = canonical_connection.execute(
                            """SELECT chat_id FROM account_chats
                               WHERE creator_account_id=? AND is_deleted=0 ORDER BY chat_id""",
                            (account_id,),
                        )
                        while chat_rows := chat_cursor.fetchmany(CONVERSATION_BATCH_SIZE):
                            ids = [str(row[0]) for row in chat_rows]
                            for slot in replay_slots:
                                self._process_conversation_ids(
                                    canonical_connection, projection_connection, account_id, slot, ids, [],
                                    active_generation=active_generation, generation_closed_at=generation_closed_at,
                                )
                        change_kind = "coverage_refresh"

                if totals is None:
                    messages, inbound, outbound, start, end = canonical_connection.execute(
                        """SELECT COUNT(*),COALESCE(SUM(direction='inbound'),0),
                                  COALESCE(SUM(direction='outbound'),0),MIN(sent_at),MAX(sent_at)
                             FROM account_messages WHERE creator_account_id=? AND is_deleted=0""",
                        (account_id,),
                    ).fetchone()
                    chats = canonical_connection.execute(
                        """SELECT COUNT(*) FROM account_chats
                           WHERE creator_account_id=? AND is_deleted=0""",
                        (account_id,),
                    ).fetchone()[0]
                    totals = [chats, messages, inbound, outbound]
                else:
                    start, end = canonical_connection.execute(
                        """SELECT (SELECT sent_at FROM account_messages
                                   WHERE creator_account_id=? AND is_deleted=0 ORDER BY sent_at LIMIT 1),
                                  (SELECT sent_at FROM account_messages
                                   WHERE creator_account_id=? AND is_deleted=0 ORDER BY sent_at DESC LIMIT 1)""",
                        (account_id, account_id),
                    ).fetchone()
                observed_range = {"start": start, "end": end}
                basis = "complete" if complete_reading else "synced_subset"
                complete_range = dict(observed_range) if basis == "complete" else None
                analytics = {
                    name: self._metric(
                        value, basis=basis, observed_range=observed_range, complete_range=complete_range,
                        sample_size=totals[0] if name == "total_conversations" else totals[1], as_of=now,
                        projection_revision=target_revision,
                    ) for name, value in zip(metric_names, totals, strict=True)
                }
                projection_connection.executemany(
                    """INSERT INTO projection_analytics(
                           creator_account_id,projection_slot,document_json
                       ) VALUES (?,?,?)
                       ON CONFLICT(creator_account_id,projection_slot) DO UPDATE SET
                           document_json=excluded.document_json""",
                    [(account_id, slot, _json(analytics)) for slot in replay_slots],
                )
                touched_count = int(
                    projection_connection.execute(
                        "SELECT COUNT(*) FROM projection_touched_conversations"
                    ).fetchone()[0]
                )
                touched_ids = None
                if touched_count <= 100:
                    touched_ids = [
                        str(row[0])
                        for row in projection_connection.execute(
                            """SELECT conversation_id
                               FROM projection_touched_conversations ORDER BY conversation_id"""
                        )
                    ]
                projection_connection.execute(
                    """INSERT INTO projection_change_log(
                           creator_account_id,projection_slot,read_revision,generation_id,
                           projected_revision,change_kind,touched_conversations_json,committed_at
                       ) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        account_id,
                        build_slot,
                        next_view,
                        generation_id,
                        target_revision,
                        change_kind,
                        _json({"count": touched_count, "conversation_ids": touched_ids}),
                        now,
                    ),
                )
                if full_reseed and not finish_reseed:
                    self._materialize_standby(projection_connection, account_id, build_slot)
                elif len(replay_slots) == 2:
                    projection_connection.execute(
                        """UPDATE projection_accounts SET projected_revision=?,generated_at=?
                           WHERE creator_account_id=? AND projection_slot=?""",
                        (target_revision, now, account_id, active_slot),
                    )
            canonical_connection.rollback()

        self._activate_committed_projection(
            account_id,
            target_revision=target_revision,
            generation_id=generation_id,
            read_revision=next_view,
            committed_at=now,
            both_through=(target_revision if full_reseed and not finish_reseed or len(replay_slots) == 2
                          else active_revision),
            finish_reseed=finish_reseed,
        )
        if finish_reseed:
            self._finish_reseed(account_id, build_slot, target_revision, now)
        return {"view_revision": next_view}

    def conversation_exists(self, account_id: str, conversation_id: str) -> bool:
        _, authority = self._projection_authority(account_id, require_replay=True)
        with self.database.read() as connection:
            connection.execute("BEGIN")
            account = self._readable_projection_account(connection, account_id, authority)
            return account is not None and self._conversation_exists_in(
                connection, account_id, int(account[5]), conversation_id,
            )

    @staticmethod
    def _conversation_exists_in(connection, account_id, slot, conversation_id):
        return connection.execute(
            """SELECT 1 FROM conversation_summaries
               WHERE creator_account_id=? AND projection_slot=? AND conversation_id=?""",
            (account_id, slot, conversation_id),
        ).fetchone() is not None

    def message_page(
        self,
        account_id: str,
        conversation_id: str,
        *,
        limit: int,
        cursor: Callable[[], tuple[tuple[str, str] | None, str | None, int | None]],
        around: str | None = None,
        prepare: Callable[[list[dict[str, Any]], bool, dict[str, Any]], None] | None = None,
    ) -> tuple[list[dict[str, Any]], bool, dict[str, Any], dict[str, Any], dict[str, Any]]:
        _, authority = self._projection_authority(account_id, require_replay=True)
        with self.database.read() as connection:
            connection.execute("BEGIN")
            account = self._readable_projection_account(connection, account_id, authority)
            if account is None or not self._conversation_exists_in(connection, account_id, int(account[5]), conversation_id):
                raise ProjectionConversationMissing
            before, expected_generation, expected_revision = cursor()
            due = _due_time(authority)
            if around:
                scope = (account_id, int(account[5]), conversation_id)
                point = connection.execute(
                    f"""SELECT sent_at,message_id FROM projection_messages
                       WHERE creator_account_id=? AND projection_slot=? AND conversation_id=? AND message_id=?
                         AND {_KEPT}""",
                    (*scope, around, *due[:3]),
                ).fetchone()
                if point:
                    boundary = connection.execute(
                        """SELECT sent_at,message_id FROM projection_messages
                           WHERE creator_account_id=? AND projection_slot=? AND conversation_id=?
                             AND (sent_at,message_id)>(?,?) ORDER BY sent_at,message_id LIMIT 1 OFFSET ?""",
                        (*scope, *point, limit // 2),
                    ).fetchone()
                    before = tuple(boundary) if boundary else None
            items, has_more, generation = self._message_rows_in(
                connection, account, account_id, conversation_id,
                before, limit, expected_generation, expected_revision, due,
            )
            # A fresh snapshot observes deletion or activation that raced the page read.
            connection.rollback()
            with self.canonical.database.shared_reads():
                coverage = self.canonical.conversation_coverage(account_id, conversation_id)
                with self.canonical.database.read() as canonical:
                    mark_stored_versions(canonical, account_id, items)
                if prepare is not None:
                    prepare(items, has_more, generation)
                revision, current = self._projection_authority(account_id, require_replay=True)
                connection.execute("BEGIN")
                current_account = self._readable_projection_account(connection, account_id, current)
                if current != authority or current_account is None:
                    raise ProjectionCursorStale("cursor_stale")
        state = self._projection_state_document(revision, current_account, missing_reason="projection_missing")
        return items, has_more, generation, coverage, state

    def confirm_page_authority(self, account_id: str, generation: dict[str, Any]) -> None:
        database = self.canonical.database
        with database.shared_reads(), database.read() as connection:
            if database._observe_private_files() != connection._secured_file_identities:
                raise SQLiteFileChangedError("page_authority_files_changed")
            _, current = self._projection_authority(account_id, require_replay=True)
        if current is None or current["generation_id"] != generation["generation_id"]:
            raise ProjectionCursorStale("cursor_stale")

    def message_rows(
        self,
        account_id: str,
        conversation_id: str,
        *,
        before: tuple[str, str] | None,
        limit: int,
        expected_generation: str | None = None,
        expected_revision: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
        _, authority = self._projection_authority(account_id, require_replay=True)
        with self.database.read() as connection:
            connection.execute("BEGIN")
            account = self._readable_projection_account(connection, account_id, authority)
            if account is None:
                raise LookupError("projection_unavailable")
            return self._message_rows_in(
                connection, account, account_id, conversation_id,
                before, limit, expected_generation, expected_revision, _due_time(authority),
            )

    def _message_rows_in(self, connection, account, account_id, conversation_id, before, limit,
                         expected_generation, expected_revision, due):
        if (
            (expected_generation is not None and account[0] != expected_generation)
            or (expected_revision is not None and int(account[1]) != expected_revision)
        ):
            raise ProjectionCursorStale("cursor_stale")
        items, has_more = self._kept_messages(
            connection, (account_id, int(account[5]), conversation_id), before, limit, due)
        return items, has_more, {
            "generation_id": account[0],
            "projected_revision": int(account[1]),
            "read_revision": int(account[2]),
            "generated_at": account[3],
        }

    @staticmethod
    def _kept_messages(connection, scope, before, limit, due):
        """Read the newest messages of a chat before that place, and whether older ones follow."""
        parameters: list[Any] = [*scope, *due[:3]]
        predicate = ""
        if before is not None:
            predicate = " AND (sent_at,message_id)<(?,?)"
            parameters.extend(before)
        parameters.append(limit + 1)
        rows = connection.execute(
            f"""SELECT message_id,text,sent_at,direction,sentiment
                FROM projection_messages
                WHERE creator_account_id=? AND projection_slot=?
                  AND conversation_id=? AND {_KEPT} {predicate}
                ORDER BY sent_at DESC,message_id DESC LIMIT ?""",
            parameters,
        ).fetchall()
        has_more = len(rows) > limit
        selected = rows[:limit]
        items = [
            {
                "message_id": row[0],
                "text": row[1],
                "sent_at": row[2],
                "direction": row[3],
                "sentiment": row[4],
            }
            for row in reversed(selected)
        ]
        return items, has_more

    @staticmethod
    def _leave_due_out(connection, scope, analytics, due):
        """Take the due messages out of the numbers of the last replay."""
        gone = dict(connection.execute(
            f"""SELECT direction,count(*) FROM projection_messages WHERE creator_account_id=? AND projection_slot=?
                AND sent_at<=? AND NOT ({_KEPT}) GROUP BY direction""", (*scope, due.end_of_second, *due[:3]),
        ).fetchall())
        if not gone:
            return
        kept = f"SELECT sent_at FROM projection_messages WHERE creator_account_id=? AND projection_slot=? AND {_KEPT}"
        first, last = connection.execute(
            f"SELECT ({kept} ORDER BY sent_at LIMIT 1),({kept} ORDER BY sent_at DESC LIMIT 1)",
            (*scope, *due[:3]) * 2,
        ).fetchone()
        for name, metric in analytics.items():
            metric["observed_range"] = {"start": first, "end": last}
            if metric["complete_range"] is not None:
                metric["complete_range"] = {"start": first, "end": last}
            if name != "total_conversations":
                metric["value"] -= sum(gone.values()) if name == "total_messages" else gone.get(name[:-9], 0)
                metric["sample_size"] -= sum(gone.values())

    def window_snapshot(self, account_id: str, *, start="00", selected=None) -> dict[str, Any]:
        with self.page_reads():
            return self._window_snapshot(account_id, start, selected)

    def _window_snapshot(self, account_id, start, selected):
        coverage = self.canonical.coverage(account_id)
        live = self.canonical.live_freshness(account_id)
        canonical_revision, authority = self._projection_authority(account_id, require_replay=True)
        page = None
        if authority:
            page = self.inbox_window(account_id, start=start, selected=selected)
            if page["generation"] != authority:
                raise ProjectionCursorStale("cursor_stale")
        with self.database.read() as connection:
            connection.execute("BEGIN")
            raw_account = connection.execute(
                "SELECT 1 FROM projection_accounts WHERE creator_account_id=?",
                (account_id,),
            ).fetchone()
            account = self._readable_projection_account(connection, account_id, authority)
            if account is None:
                conversations = []
                analytics_row = None
            else:
                conversations = page["items"] if page else []
                analytics_row = connection.execute(
                    """SELECT document_json FROM projection_analytics
                        WHERE creator_account_id=? AND projection_slot=?""",
                    (account_id, int(account[5])),
                ).fetchone()
            if analytics_row is not None:
                analytics = json.loads(analytics_row[0])
                for metric in analytics.values():
                    metric["projection_revision"] = int(account[1])
                self._leave_due_out(connection, (account_id, int(account[5])), analytics,
                                    _due_time(authority))
        projection = self._projection_state_document(
            canonical_revision,
            account,
            missing_reason=(
                "projection_missing" if raw_account is None else "projection_activation_pending"
            ),
        )
        now = _iso(utc_now())
        if analytics_row is None:
            empty_range = {"start": None, "end": None}
            analytics = {
                name: self._metric(
                    None,
                    basis="synced_subset",
                    observed_range=empty_range,
                    complete_range=None,
                    sample_size=0,
                    as_of=now,
                    projection_revision=0,
                )
                for name in (
                    "total_conversations",
                    "total_messages",
                    "inbound_messages",
                    "outbound_messages",
                )
            }
        if (authority and account is None) or self._projection_authority(account_id, require_replay=True)[1] != authority:
            raise ProjectionCursorStale("cursor_stale")
        window = dict(
            start=start, rank=page["rank"] if page else None, total=page["total"] if page else 0, unread=page["unread"] if page else 0,
            selected=page["selected"] if page else None, previous=page["previous"] if page else None,
            next=page["following"] if page else None, generation=authority["generation_id"] if authority else None,
            revision=authority["read_revision"] if authority else 0,
        )
        return {
            "window": window,
            "creator_account_id": account_id,
            "view_revision": 0 if account is None else int(account[2]),
            "generated_at": now if account is None else account[3],
            "conversations": conversations,
            "analytics": analytics,
            "coverage": coverage,
            "projection": projection,
            "live_freshness": live,
        }
