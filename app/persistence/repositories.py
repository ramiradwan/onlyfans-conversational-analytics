"""SQLite implementations of the existing canonical repository contracts."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from app.persistence import sqlite_api as sqlite3
from app.persistence.database import CanonicalSQLite
from app.protocol import AgentConfigDocumentResponse
from app.services.agent_configuration import (
    AgentConfigRepository,
    ConfigInstallationRecord,
    config_document_digest,
)
from app.services.command_execution import (
    CommandRecord,
    CommandRepository,
    CommandResultReceipt,
    CommandResultRecord,
    CommandTransition,
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _load(value: str | None) -> Any:
    return None if value is None else json.loads(value)


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("persisted timestamps must include a timezone")
    return value.isoformat()


def _datetime(value: str) -> datetime:
    return datetime.fromisoformat(value)


class SQLiteAgentConfigRepository(AgentConfigRepository):
    """Immutable configuration documents and required/applied installation state."""

    def __init__(self, database: CanonicalSQLite) -> None:
        self.database = database

    @staticmethod
    def _sequence(revision: str) -> int:
        prefix, separator, value = revision.rpartition("-")
        if not separator or prefix != "config" or not value.isdigit():
            raise ValueError("Config revisions must use the monotonic config-N form")
        return int(value)

    def add_document(self, document: AgentConfigDocumentResponse) -> None:
        with self.database.transaction() as connection:
            self._insert_document(connection, document)

    def publish_document(self, document: AgentConfigDocumentResponse) -> None:
        """Insert and require a publication in one SQLite transaction."""
        with self.database.transaction() as connection:
            self._insert_document(connection, document)
            self._require(connection, document.creator_account_id, document.config_revision)

    def _insert_document(
        self, connection: sqlite3.Connection, document: AgentConfigDocumentResponse
    ) -> None:
        existing = connection.execute(
            """
            SELECT 1 FROM config_documents
            WHERE creator_account_id = ? AND config_revision = ?
            """,
            (document.creator_account_id, document.config_revision),
        ).fetchone()
        if existing is not None:
            raise ValueError(
                f"Configuration revision {document.config_revision} is immutable"
            )
        if document.digest != config_document_digest(document):
            raise ValueError("Configuration digest does not match its immutable content")
        sequence = self._sequence(document.config_revision)
        last = connection.execute(
            """
            SELECT MAX(revision_sequence) FROM config_documents
            WHERE creator_account_id = ?
            """,
            (document.creator_account_id,),
        ).fetchone()[0]
        if last is not None and sequence <= int(last):
            raise ValueError("Configuration revision must increase monotonically")
        connection.execute(
            """
            INSERT INTO config_documents (
                creator_account_id, config_revision, revision_sequence,
                config_schema_version, digest, etag, issued_at, document_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                document.creator_account_id,
                document.config_revision,
                sequence,
                document.config_schema_version,
                document.digest,
                document.etag,
                _timestamp(document.issued_at),
                document.model_dump_json(),
            ),
        )

    def document(
        self, creator_account_id: str, revision: str
    ) -> AgentConfigDocumentResponse | None:
        with self.database.read() as connection:
            row = connection.execute(
                """
                SELECT document_json FROM config_documents
                WHERE creator_account_id = ? AND config_revision = ?
                """,
                (creator_account_id, revision),
            ).fetchone()
            return (
                None
                if row is None
                else AgentConfigDocumentResponse.model_validate_json(row[0])
            )

    def required_document(self, creator_account_id: str) -> AgentConfigDocumentResponse:
        with self.database.read() as connection:
            row = connection.execute(
                """
                SELECT document_json
                FROM config_required
                JOIN config_documents USING (creator_account_id, config_revision)
                WHERE creator_account_id = ?
                """,
                (creator_account_id,),
            ).fetchone()
            if row is None:
                raise LookupError(
                    f"No required Agent configuration for {creator_account_id}"
                )
            return AgentConfigDocumentResponse.model_validate_json(row[0])

    def next_revision(self, creator_account_id: str) -> str:
        with self.database.read() as connection:
            last = connection.execute(
                """
                SELECT MAX(revision_sequence) FROM config_documents
                WHERE creator_account_id = ?
                """,
                (creator_account_id,),
            ).fetchone()[0]
            return f"config-{(0 if last is None else int(last)) + 1}"

    def set_required(self, creator_account_id: str, revision: str) -> None:
        with self.database.transaction() as connection:
            self._set_required(connection, creator_account_id, revision)

    @staticmethod
    def _set_required(
        connection: sqlite3.Connection, creator_account_id: str, revision: str
    ) -> None:
        known = connection.execute(
            """
            SELECT 1 FROM config_documents
            WHERE creator_account_id = ? AND config_revision = ?
            """,
            (creator_account_id, revision),
        ).fetchone()
        if known is None:
            raise LookupError(f"Unknown configuration revision {revision}")
        connection.execute(
            """
            INSERT INTO config_required (creator_account_id, config_revision)
            VALUES (?, ?)
            ON CONFLICT (creator_account_id)
            DO UPDATE SET config_revision = excluded.config_revision
            """,
            (creator_account_id, revision),
        )

    def installation(
        self, creator_account_id: str, agent_installation_id: UUID
    ) -> ConfigInstallationRecord | None:
        with self.database.read() as connection:
            row = connection.execute(
                """
                SELECT required_config_revision, applied_config_revision, last_failure
                FROM config_installations
                WHERE creator_account_id = ? AND agent_installation_id = ?
                """,
                (creator_account_id, str(agent_installation_id)),
            ).fetchone()
            if row is None:
                return None
            return ConfigInstallationRecord(
                creator_account_id=creator_account_id,
                agent_installation_id=agent_installation_id,
                required_config_revision=row["required_config_revision"],
                applied_config_revision=row["applied_config_revision"],
                last_failure=row["last_failure"],
            )

    def save_installation(self, record: ConfigInstallationRecord) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO config_installations (
                    creator_account_id, agent_installation_id,
                    required_config_revision, applied_config_revision, last_failure
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (creator_account_id, agent_installation_id)
                DO UPDATE SET required_config_revision = excluded.required_config_revision,
                              applied_config_revision = excluded.applied_config_revision,
                              last_failure = excluded.last_failure
                """,
                (
                    record.creator_account_id,
                    str(record.agent_installation_id),
                    record.required_config_revision,
                    record.applied_config_revision,
                    record.last_failure,
                ),
            )

    def require_for_account(self, creator_account_id: str, revision: str) -> None:
        with self.database.transaction() as connection:
            self._require(connection, creator_account_id, revision)

    def _require(
        self, connection: sqlite3.Connection, creator_account_id: str, revision: str
    ) -> None:
        self._set_required(connection, creator_account_id, revision)
        connection.execute(
            """
            UPDATE config_installations SET required_config_revision = ?
            WHERE creator_account_id = ?
            """,
            (revision, creator_account_id),
        )

    def reset(self) -> None:
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM config_installations")
            connection.execute("DELETE FROM config_required")
            connection.execute("DELETE FROM config_documents")


class SQLiteCommandRepository(CommandRepository):
    """Copy-isolated command audit records persisted as one transaction per save."""

    def __init__(self, database: CanonicalSQLite) -> None:
        self.database = database

    def get(self, command_id: UUID) -> CommandRecord | None:
        with self.database.read() as connection:
            return self._get(connection, command_id)

    @staticmethod
    def _get(connection: sqlite3.Connection, command_id: UUID) -> CommandRecord | None:
        row = connection.execute(
            "SELECT * FROM commands WHERE command_id = ?", (str(command_id),)
        ).fetchone()
        if row is None:
            return None
        transitions = [
            CommandTransition(
                state=item["state"],
                occurred_at=_datetime(item["occurred_at"]),
                detail=item["detail"],
            )
            for item in connection.execute(
                """
                SELECT state, occurred_at, detail FROM command_transitions
                WHERE command_id = ? ORDER BY transition_index
                """,
                (str(command_id),),
            )
        ]
        result_row = connection.execute(
            "SELECT * FROM command_results WHERE command_id = ?", (str(command_id),)
        ).fetchone()
        result = (
            None
            if result_row is None
            else CommandResultRecord(
                result_id=UUID(result_row["result_id"]),
                status=result_row["status"],
                completed_at=_datetime(result_row["completed_at"]),
                output=_load(result_row["output_json"]),
                error=_load(result_row["error_json"]),
                recorded_at=_datetime(result_row["recorded_at"]),
            )
        )
        receipts = [
            CommandResultReceipt(
                result_id=UUID(item["result_id"]),
                received_at=_datetime(item["received_at"]),
                duplicate=bool(item["duplicate"]),
                late=bool(item["late"]),
            )
            for item in connection.execute(
                """
                SELECT result_id, received_at, duplicate, late
                FROM command_result_receipts
                WHERE command_id = ? ORDER BY receipt_index
                """,
                (str(command_id),),
            )
        ]
        return CommandRecord(
            command_id=command_id,
            creator_account_id=row["creator_account_id"],
            action=_load(row["action_json"]),
            deadline=_datetime(row["deadline"]),
            idempotency_policy=row["idempotency_policy"],
            issued_at=_datetime(row["issued_at"]),
            state=row["state"],
            connection_id=(
                None if row["connection_id"] is None else UUID(row["connection_id"])
            ),
            fencing_token=row["fencing_token"],
            delivery_attempts=int(row["delivery_attempts"]),
            failure_reason=row["failure_reason"],
            result=result,
            result_apply_count=int(row["result_apply_count"]),
            transitions=transitions,
            receipts=receipts,
        )

    def save(self, record: CommandRecord) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO commands (
                    command_id, creator_account_id, action_json, deadline,
                    idempotency_policy, issued_at, state, connection_id,
                    fencing_token, delivery_attempts, failure_reason, result_apply_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (command_id) DO UPDATE SET
                    creator_account_id = excluded.creator_account_id,
                    action_json = excluded.action_json,
                    deadline = excluded.deadline,
                    idempotency_policy = excluded.idempotency_policy,
                    issued_at = excluded.issued_at,
                    state = excluded.state,
                    connection_id = excluded.connection_id,
                    fencing_token = excluded.fencing_token,
                    delivery_attempts = excluded.delivery_attempts,
                    failure_reason = excluded.failure_reason,
                    result_apply_count = excluded.result_apply_count
                """,
                (
                    str(record.command_id),
                    record.creator_account_id,
                    _json(record.action),
                    _timestamp(record.deadline),
                    record.idempotency_policy,
                    _timestamp(record.issued_at),
                    record.state,
                    None if record.connection_id is None else str(record.connection_id),
                    record.fencing_token,
                    record.delivery_attempts,
                    record.failure_reason,
                    record.result_apply_count,
                ),
            )
            connection.execute(
                "DELETE FROM command_transitions WHERE command_id = ?",
                (str(record.command_id),),
            )
            connection.executemany(
                """
                INSERT INTO command_transitions (
                    command_id, transition_index, state, occurred_at, detail
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(record.command_id),
                        index,
                        transition.state,
                        _timestamp(transition.occurred_at),
                        transition.detail,
                    )
                    for index, transition in enumerate(record.transitions)
                ],
            )
            connection.execute(
                "DELETE FROM command_results WHERE command_id = ?",
                (str(record.command_id),),
            )
            if record.result is not None:
                connection.execute(
                    """
                    INSERT INTO command_results (
                        command_id, result_id, status, completed_at,
                        output_json, error_json, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(record.command_id),
                        str(record.result.result_id),
                        record.result.status,
                        _timestamp(record.result.completed_at),
                        (
                            None
                            if record.result.output is None
                            else _json(record.result.output)
                        ),
                        (
                            None
                            if record.result.error is None
                            else _json(record.result.error)
                        ),
                        _timestamp(record.result.recorded_at),
                    ),
                )
            connection.execute(
                "DELETE FROM command_result_receipts WHERE command_id = ?",
                (str(record.command_id),),
            )
            connection.executemany(
                """
                INSERT INTO command_result_receipts (
                    command_id, receipt_index, result_id, received_at, duplicate, late
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(record.command_id),
                        index,
                        str(receipt.result_id),
                        _timestamp(receipt.received_at),
                        int(receipt.duplicate),
                        int(receipt.late),
                    )
                    for index, receipt in enumerate(record.receipts)
                ],
            )

    def list(self, creator_account_id: str | None = None) -> list[CommandRecord]:
        with self.database.read() as connection:
            if creator_account_id is None:
                rows = connection.execute(
                    "SELECT command_id FROM commands ORDER BY rowid"
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT command_id FROM commands
                    WHERE creator_account_id = ? ORDER BY rowid
                    """,
                    (creator_account_id,),
                ).fetchall()
            return [
                record
                for row in rows
                if (record := self._get(connection, UUID(row["command_id"]))) is not None
            ]

    def reset(self) -> None:
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM commands")
