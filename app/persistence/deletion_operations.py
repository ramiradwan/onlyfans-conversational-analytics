"""Durable truthfulness for whole-Vault deletion completion."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
import hashlib
import json

from app.persistence.database import CanonicalSQLite, PROJECTION_DELETION_PENDING_SQL
from app.persistence.managed_recovery import has_set_aside_store

DeletionStatus = Literal["pending", "incomplete", "complete"]


def deletion_evidence(db, account_id, target_revision):
    """Bind the store, the pair and the barriers at the target revision.

    Later changes of the account leave it unchanged. Two histories of one store differ in it when a barrier at the
    target revision differs in scope or time. Histories with the same barriers there are not told apart.
    """
    row = db.execute(
        """SELECT i.store_id,i.restore_incarnation,p.incarnation,p.valid FROM knowledge_store_identity i
           LEFT JOIN authoritative_pair p ON p.singleton=i.singleton WHERE i.singleton=1""").fetchone()
    if row is None:
        raise ValueError("nlp_erasure_source_changed")
    # A restore can leave several barriers at one revision. All of them count, in a fixed order.
    barriers = db.execute(
        "SELECT scope_kind,scope_key,deleted_at FROM deletion_barriers WHERE creator_account_id=? "
        "AND deletion_revision=? ORDER BY scope_kind,scope_key", (account_id, target_revision)).fetchall()
    return hashlib.sha256(json.dumps(
        [account_id, target_revision, *row, [list(barrier) for barrier in barriers]]).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ManagedDeletionOperation:
    operation_id: str
    creator_account_id: str
    deletion_revision: int
    status: DeletionStatus


class ManagedDeletionOperations:
    def __init__(self, database: CanonicalSQLite) -> None:
        self.database = database

    def evidence(self, account_id, target_revision):
        with self.database.read() as db:
            return deletion_evidence(db, account_id, target_revision)

    def safety(self, account_id):
        with self.database.read() as db:
            row = db.execute("SELECT safety_revision,safety_identity FROM analytics_change_heads "
                             "WHERE creator_account_id=?", (account_id,)).fetchone()
            return tuple(row) if row else None

    def message_barriers(self, account_id, target_revision, *, limit, after=None, recorded=None):
        """Return the next message barriers in revision order, with the evidence of the same snapshot.

        The page starts after a revision. Without one it starts after the acknowledged revision, or after the recorded
        revision when that is lower. Each entry is a revision and a message. The page is None when the range names more
        than messages, a message that is in the store again, or nothing. The other values are the evidence of the
        target, the evidence of the recorded revision in the same history, and the revision the page starts after.
        """
        with self.database.read_snapshot() as db:
            evidence = deletion_evidence(db, account_id, target_revision)
            earlier = None if recorded is None else deletion_evidence(db, account_id, recorded)
            low = after
            if low is None:
                work = db.execute("SELECT completed_revision FROM derived_deletion_work WHERE creator_account_id=?",
                                  (account_id,)).fetchone()
                if work is None:
                    return None, evidence, earlier, None
                low = work[0] if recorded is None else min(work[0], recorded)
                if db.execute(
                        "SELECT 1 FROM deletion_barriers WHERE creator_account_id=? AND deletion_revision>? "
                        "AND deletion_revision<=? AND scope_kind!='message' LIMIT 1",
                        (account_id, low, target_revision)).fetchone():
                    return None, evidence, earlier, low
            # The page ends with a whole revision.
            barriers = db.execute(
                "SELECT b.deletion_revision,b.scope_kind,b.scope_key,EXISTS(SELECT 1 FROM account_messages m "
                "WHERE m.creator_account_id=b.creator_account_id AND m.message_id=b.scope_key AND m.is_deleted=0) "
                "FROM deletion_barriers b WHERE b.creator_account_id=?1 AND b.deletion_revision>?2 "
                "AND b.deletion_revision<=(SELECT max(deletion_revision) FROM (SELECT deletion_revision "
                "FROM deletion_barriers WHERE creator_account_id=?1 AND deletion_revision>?2 AND deletion_revision<=?3 "
                "ORDER BY deletion_revision LIMIT ?4)) ORDER BY b.deletion_revision",
                (account_id, low, target_revision, limit)).fetchall()
            if not barriers or any(kind != "message" or stored for _, kind, _, stored in barriers):
                return None, evidence, earlier, low
            return [(revision, key) for revision, _, key, _ in barriers], evidence, earlier, low

    def single_source(self, account_id, contributions):
        """True when each result was written for one message, by what the store keeps of it after its retirement."""
        with self.database.read() as db:
            return all(db.execute(
                "SELECT 1 FROM text_analysis_intents WHERE contribution_id=? AND creator_account_id=? "
                "AND enrollment_id IS NOT NULL", (contribution, account_id)).fetchone()
                for contribution in contributions)

    def get(self, creator_account_id: str, operation_id: str) -> ManagedDeletionOperation | None:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM managed_deletion_operations WHERE creator_account_id=? AND operation_id=?",
                (creator_account_id, operation_id),
            ).fetchone()
            if row is None:
                return None
            work = connection.execute(
                "SELECT completed_at FROM projection_work WHERE creator_account_id=? "
                "AND work_kind='reseed' AND conversation_id IS NULL AND created_at=? ORDER BY work_id DESC LIMIT 1",
                (creator_account_id, row["requested_at"]),
            ).fetchone()
            ack = connection.execute(
                "SELECT 1 FROM derived_deletion_acknowledgements WHERE operation_id=? "
                "AND creator_account_id=? AND deletion_revision=?",
                (operation_id, creator_account_id, row["deletion_revision"]),
            ).fetchone()
            # Completing the operation releases the row of its replay, which an inbox update then removes.
            finished = (work["completed_at"] if work is not None
                        else row["updated_at"] if row["status"] == "complete" else None)
            ready = finished is not None and ack is not None
            # Readers use the new store meanwhile, but an unusable store's old file can still hold the content.
            if ready and (row["status"] == "complete" or not has_set_aside_store(self.database.path.parent)):
                connection.execute(
                    "UPDATE managed_deletion_operations SET status='complete',last_error_code=NULL,updated_at=? WHERE operation_id=?",
                    (str(finished), operation_id),
                )
            elif not ready and row["status"] == "complete":
                connection.execute(
                    "UPDATE managed_deletion_operations SET status='incomplete',last_error_code='derived_receipt_missing' WHERE operation_id=?",
                    (operation_id,),
                )
            row = connection.execute(
                "SELECT * FROM managed_deletion_operations WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
            return self._operation(row)

    def outstanding(self, creator_account_id: str) -> ManagedDeletionOperation | None:
        with self.database.read() as connection:
            row = connection.execute(
                """SELECT operation_id FROM managed_deletion_operations
                   WHERE creator_account_id=? AND status!='complete'
                   ORDER BY requested_at DESC LIMIT 1""",
                (creator_account_id,),
            ).fetchone()
        if row is None:
            return None
        operation = self.get(creator_account_id, str(row[0]))
        return None if operation is not None and operation.status == "complete" else operation

    def fenced_accounts(self) -> frozenset[str]:
        with self.database.read() as db:
            return frozenset(row[0] for row in db.execute(
                "SELECT creator_account_id FROM derived_deletion_work WHERE completed_revision<target_revision"
            ))

    def pending_accounts(self, *, limit=4):
        with self.database.transaction() as db:
            accounts = [
                row[0]
                for row in db.execute(
                    "SELECT w.creator_account_id FROM derived_deletion_work w "
                    "WHERE completed_revision<target_revision OR EXISTS(SELECT 1 FROM managed_deletion_operations o "
                    "WHERE o.creator_account_id=w.creator_account_id AND o.status!='complete') "
                    f"OR EXISTS({PROJECTION_DELETION_PENDING_SQL.format(value=1, account='w.creator_account_id')}) "
                    "ORDER BY attempted_at,w.creator_account_id LIMIT ?",
                    (limit,),
                )
            ]
            now = datetime.now(timezone.utc).isoformat()
            db.executemany(
                "UPDATE derived_deletion_work SET attempted_at=? WHERE creator_account_id=?",
                [(now, account) for account in accounts],
            )
            return accounts

    def target(self, account_id, *, pending_only=False):
        with self.database.read() as db:
            row = db.execute(
                "SELECT target_revision,completed_revision FROM derived_deletion_work WHERE creator_account_id=?",
                (account_id,),
            ).fetchone()
            if row is None or (pending_only and row[1] == row[0]):
                return None
            wide = db.execute(
                "SELECT b.deletion_revision FROM deletion_barriers b JOIN derived_deletion_work w USING(creator_account_id) "
                "WHERE b.creator_account_id=? AND b.scope_kind='account' AND b.scope_key='*' AND b.deletion_revision>w.completed_revision",
                (account_id,),
            ).fetchone()
            return row[0], wide[0] if wide else 0

    def acknowledge(self, account_id, target_revision, store_identity, receipt):
        if not store_identity or not receipt:
            raise ValueError("deletion_receipt_invalid")
        with self.database.deletion_transaction(account_id) as db:
            work = db.execute(
                "SELECT * FROM derived_deletion_work WHERE creator_account_id=?",
                (account_id,),
            ).fetchone()
            if work is None or work["target_revision"] != target_revision:
                return False
            value = json.loads(receipt)
            if (
                value.get("target_revision") != target_revision
                or value.get("store_identity") != store_identity
                or type(value.get("account_revision")) is not int
            ):
                raise ValueError("deletion_receipt_invalid")
            if (store_identity != "absent"
                    and value.get("deletion_evidence") != deletion_evidence(db, account_id, target_revision)):
                return False
            for row in db.execute(
                "SELECT * FROM managed_deletion_operations WHERE creator_account_id=? AND deletion_revision<=?",
                (account_id, target_revision),
            ):
                old = db.execute(
                    "SELECT * FROM derived_deletion_acknowledgements WHERE operation_id=?",
                    (row["operation_id"],),
                ).fetchone()
                if old is None:
                    if row["deletion_revision"] > value["account_revision"]:
                        return False
                    db.execute(
                        "INSERT INTO derived_deletion_acknowledgements VALUES(?,?,?,?,?)",
                        (
                            row["operation_id"],
                            account_id,
                            row["deletion_revision"],
                            store_identity,
                            receipt,
                        ),
                    )
            db.execute(
                "UPDATE derived_deletion_work SET completed_revision=? WHERE creator_account_id=? AND target_revision=?",
                (target_revision, account_id, target_revision),
            )
        return True

    def mark_incomplete(
        self, creator_account_id: str, operation_id: str, error_code: str
    ) -> ManagedDeletionOperation:
        if not error_code or len(error_code) > 64:
            raise ValueError("deletion error code must be 1-64 characters")
        with self.database.transaction() as connection:
            row = connection.execute(
                """SELECT * FROM managed_deletion_operations
                   WHERE creator_account_id=? AND operation_id=?""",
                (creator_account_id, operation_id),
            ).fetchone()
            if row is None:
                raise LookupError(operation_id)
            if row["status"] != "complete":
                connection.execute(
                    """UPDATE managed_deletion_operations
                       SET status='incomplete',last_error_code=?,updated_at=?
                       WHERE operation_id=?""",
                    (
                        error_code,
                        datetime.now(timezone.utc).isoformat(),
                        operation_id,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM managed_deletion_operations WHERE operation_id=?",
                    (operation_id,),
                ).fetchone()
            assert row is not None
            return self._operation(row)

    @staticmethod
    def _operation(row) -> ManagedDeletionOperation:
        return ManagedDeletionOperation(
            operation_id=str(row["operation_id"]),
            creator_account_id=str(row["creator_account_id"]),
            deletion_revision=int(row["deletion_revision"]),
            status=str(row["status"]),  # type: ignore[arg-type]
        )
