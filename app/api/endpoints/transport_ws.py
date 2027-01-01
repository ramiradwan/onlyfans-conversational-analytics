"""ADR-aligned Agent and Bridge transports."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from datetime import datetime
from time import monotonic
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import ValidationError

from app.bootstrap import StoreUnavailable, bridge_store, transport_manager
from app.api.activation import admit_companion_socket
from app.api.security import bridge_binding, connection_runtime_policy, held_runtime_policy
from app.core.config import settings
from app.persistence import sqlite_api as sqlite3
from app.persistence.database import SQLiteConfigurationError
from app.protocol import (
    AGENT_TO_BRAIN_ADAPTER,
    BRAIN_TO_BRIDGE_ADAPTER,
    BRIDGE_TO_BRAIN_ADAPTER,
    MAX_SNAPSHOT_FRAME_BYTES,
)
from app.persistence.history import InboxSearch, InvariantViolation, ProjectionCursorStale, ProjectionReplayPending
from app.security.analysis_authorization import require_current_analysis_run
from app.security.local_sessions import build_runtime_policy
from app.security.runtime_policy import (
    AuthContext,
    RuntimeAuthorizationDenied,
)
from app.utils.logger import logger
from app.transport.manager import (
    HEARTBEAT_INTERVAL_SECONDS,
    LEASE_TIMEOUT_SECONDS,
    AgentLease,
    AuthenticationError,
    AuthorizationError,
    BridgeBinding,
    InMemoryTransportManager,
    ProgressStream,
    _authentication_store,
    frame_text,
    session_allows,
    utc_now,
)


router = APIRouter()

# A page reads once for each change of the analysis rows, so it isn't told of more than one change in this time.
ROWS_SECONDS = 0.75

AGENT_TYPES = {
    "agent.hello",
    "agent.heartbeat",
    "ingest.snapshot",
    "ingest.delta",
    "presence.observed",
    "config.applied",
    "command.result",
}
# While the inbox is closed, the session is checked and the state repeated at this interval.
STATE_REPEAT_SECONDS = 5
# A page that asks for them gets a sign of life at this interval, and derives from it how long a silence may last.
BRIDGE_HEARTBEAT_SECONDS = 5
BRIDGE_TYPES = {"bridge.hello", "state.resync", "inbox.search", "report.watch"}
KNOWN_SERVER_TYPES = {
    "inbox.result", "report.progress",
    "agent.session",
    "bridge.session",
    "bridge.heartbeat",
    "sync.required",
    "ingest.ack",
    "ingest.rejected",
    "state.snapshot",
    "state.delta",
    "presence.state",
    "agent.state",
    "system.state",
    "companion.state",
    "protocol.error",
    "config.available",
    "command.execute",
    "command.result.ack",
}


def _safe_document(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _safe_uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _classify_validation_error(
    raw: str, role: Literal["agent", "bridge"]
) -> tuple[str, UUID | None, str]:
    document = _safe_document(raw)
    if document is None:
        return "validation_failed", None, "Frame is not a JSON object"
    message_id = _safe_uuid(document.get("message_id"))
    if document.get("protocol_version") != "2":
        return "unsupported_version", message_id, "Only protocol version 2 is supported"
    message_type = document.get("type")
    allowed = AGENT_TYPES if role == "agent" else BRIDGE_TYPES
    other = BRIDGE_TYPES if role == "agent" else AGENT_TYPES
    if message_type in other or message_type in KNOWN_SERVER_TYPES:
        return "wrong_role", message_id, f"{message_type!s} is not allowed on the {role} endpoint"
    if message_type not in allowed:
        return "validation_failed", message_id, "Unknown or malformed message discriminator"
    return "validation_failed", message_id, "Message failed protocol v2 validation"


async def _tell_page(websocket: WebSocket, message_type: str, payload: dict[str, Any], correlation_id=None) -> None:
    """Send a frame that needs no open store."""
    await websocket.send_text(frame_text(BRAIN_TO_BRIDGE_ADAPTER, message_type, payload, correlation_id))


async def _beat(websocket: WebSocket) -> None:
    """Show the page that its connection lives. Only the connection itself can hold a beat back."""
    with suppress(RuntimeError, OSError, WebSocketDisconnect):
        while True:
            await asyncio.sleep(BRIDGE_HEARTBEAT_SECONDS)
            await _tell_page(websocket, "bridge.heartbeat", {})


async def _protocol_error(
    websocket: WebSocket,
    role: Literal["agent", "bridge"],
    *,
    code: str,
    related_message_id: UUID | None,
    detail: str,
    fatal: bool,
    retryable: bool = False,
) -> None:
    payload = {
        "code": code,
        "related_message_id": str(related_message_id) if related_message_id else None,
        "retryable": retryable,
        "fatal": fatal,
        "detail": detail,
    }
    try:
        sender = transport_manager.send_agent if role == "agent" else _tell_page
        await sender(websocket, "protocol.error", payload, correlation_id=related_message_id)
    finally:
        if fatal:
            close_code = 1008 if code in {"unauthorized", "identity_conflict"} else 1002
            await websocket.close(code=close_code, reason=code)


async def _invalid_ingest(
    websocket: WebSocket,
    lease: AgentLease,
    document: dict[str, Any],
    *,
    code: str = "invalid_payload",
    detail: str = "Ingest message failed protocol v2 validation",
    retryable: bool = False,
    recovering: bool = False,
) -> bool:
    message_id = _safe_uuid(document.get("message_id"))
    if message_id is None:
        return False
    payload = document.get("payload")
    event_id = _safe_uuid(payload.get("event_id")) if isinstance(payload, dict) else None
    # A retry, rebind or requested snapshot can resume delivery without a new check.
    if not retryable and code != "stale_fence" and not recovering:
        with suppress(AuthorizationError):
            await transport_manager.canonical_database.writer.run(transport_manager.record_refused, lease)
            await transport_manager.broadcast_catchup(lease.creator_account_id)
    await transport_manager.send_agent(
        websocket,
        "ingest.rejected",
        {
            "connection_id": str(lease.connection_id),
            "creator_account_id": lease.creator_account_id,
            "rejected_message_id": str(message_id),
            "event_id": str(event_id) if event_id else None,
            "code": code,
            "retryable": retryable,
            "detail": detail,
        },
        correlation_id=message_id,
    )
    return True


def _identity_matches_agent(message: Any, lease: AgentLease) -> tuple[bool, str]:
    payload = message.payload
    if payload.creator_account_id != lease.creator_account_id:
        return False, "creator_account_id conflicts with the immutable socket binding"
    if payload.connection_id != lease.connection_id:
        return False, "connection_id conflicts with the immutable socket binding"
    if payload.fencing_token != lease.fencing_token:
        return False, "fencing token is stale"
    if message.type in {"ingest.snapshot", "ingest.delta"}:
        if payload.agent_installation_id != lease.agent_installation_id:
            return False, "agent_installation_id conflicts with the immutable socket binding"
        if payload.agent_stream_id != lease.agent_stream_id:
            return False, "agent_stream_id conflicts with the immutable socket binding"
    return True, ""


async def _handle_agent_message(websocket: WebSocket, lease: AgentLease, message: Any) -> bool:
    if message.type == "agent.hello":
        await _protocol_error(
            websocket,
            "agent",
            code="validation_failed",
            related_message_id=message.message_id,
            detail="agent.hello is only valid as the first frame",
            fatal=True,
        )
        return False

    matches, detail = _identity_matches_agent(message, lease)
    if matches and transport_manager.is_current_fence(lease):
        try:
            return await _take_agent_message(websocket, lease, message)
        except AuthorizationError:
            # The lease ended while the message waited for its turn.
            pass
    if message.type in {"ingest.snapshot", "ingest.delta"} and (
        "fenc" in detail or not transport_manager.is_current_fence(lease)
    ):
        await _invalid_ingest(
            websocket,
            lease,
            {
                "message_id": str(message.message_id),
                "payload": message.payload.model_dump(mode="json"),
            },
            code="stale_fence",
            detail="The Agent connection no longer owns the active fencing token",
        )
        return True
    if lease.connection_id not in transport_manager.agent_connections:
        # The lease has expired. Without an error the extension connects again.
        return False
    await _protocol_error(
        websocket,
        "agent",
        code="identity_conflict",
        related_message_id=message.message_id,
        detail=detail or "The Agent connection has been superseded",
        fatal=True,
    )
    return False


async def _require_snapshot(websocket, lease, reason, checkpoint, pending_snapshot):
    lease.pending_snapshot_id = pending_snapshot[0] if pending_snapshot else None
    await transport_manager.send_agent(
        websocket,
        "sync.required",
        {
            "connection_id": str(lease.connection_id),
            "creator_account_id": lease.creator_account_id,
            "reason": reason,
            "expected_agent_stream_id": str(lease.agent_stream_id),
            "expected_next_source_seq": (checkpoint or 0) + 1,
            "pending_snapshot_id": (
                None if pending_snapshot is None else str(pending_snapshot[0])
            ),
            "next_expected_chunk_index": (
                0 if pending_snapshot is None else pending_snapshot[1]
            ),
            "snapshot": {
                "include_chats": True,
                "include_messages": True,
                "include_coverage_evidence": False,
                "max_records_per_chunk": 100,
                "max_frame_bytes": MAX_SNAPSHOT_FRAME_BYTES,
            },
        },
    )


async def _take_agent_message(websocket: WebSocket, lease: AgentLease, message: Any) -> bool:
    if message.type == "agent.heartbeat":
        await transport_manager.heartbeat(lease, message.payload.applied_config_revision)
        return True

    if message.type == "presence.observed":
        accepted = await transport_manager.observe_presence(
            lease,
            observation_id=message.payload.observation_id,
            observed_at=message.payload.observed_at,
            online_platform_user_ids=message.payload.online_platform_user_ids,
        )
        if not accepted:
            await _protocol_error(
                websocket,
                "agent",
                code="validation_failed",
                related_message_id=message.message_id,
                detail="Presence observation is duplicate, out of order, or already expired",
                fatal=False,
            )
        return True

    if message.type in {"ingest.snapshot", "ingest.delta"}:
        live = message.type == "ingest.delta"
        refused = lease.refused_coverage_seq
        if live and refused is not None and message.payload.source_seq >= refused:
            # Other frames can already be in flight. They depend on the refused
            # sequence. A gap response would start another repair for each one.
            return await _invalid_ingest(websocket, lease, message.model_dump(mode="json"),
                                         code="invariant_failed", detail="Coverage repair is pending", recovering=True)
        ingest = transport_manager.ingest_delta if live else transport_manager.ingest_snapshot
        try:
            outcome = await transport_manager.canonical_database.writer.run(ingest, lease, message.payload)
        except (InvariantViolation, sqlite3.IntegrityError, ValueError) as error:
            repair = (live and refused is None and isinstance(error, InvariantViolation)
                      and message.payload.change.type == "coverage.observed")
            await _invalid_ingest(
                websocket,
                lease,
                {
                    "message_id": str(message.message_id),
                    "payload": message.payload.model_dump(mode="json"),
                },
                code="stale_fence" if isinstance(error, AuthorizationError) else "invariant_failed",
                detail=str(error) or "Canonical ingestion invariant failed",
                recovering=repair,
            )
            if repair:
                lease.refused_coverage_seq = message.payload.source_seq
                transport_manager.schedule_projection(lease.creator_account_id)
                _schedule_report_maintenance(lease.creator_account_id, lease.principal_id)
                state = await transport_manager.resume_state_for(lease)
                if state is None:
                    return False
                await _require_snapshot(websocket, lease, "invariant_failed", *state)
            return True

        if outcome.status in {"gap", "rejected"}:
            rebind = outcome.upload_missing and outcome.snapshot_id == lease.pending_snapshot_id
            await _invalid_ingest(
                websocket,
                lease,
                {
                    "message_id": str(message.message_id),
                    "payload": message.payload.model_dump(mode="json"),
                },
                code=outcome.code or "invariant_failed",
                detail=outcome.detail or "Ingestion commit failed",
                retryable=outcome.retryable,
                recovering=rebind,
            )
            # Deletion can discard an upload we already acknowledged or offered
            # to resume. Only a new handshake can tell the agent whether to
            # restart the snapshot or replay deltas from a surviving checkpoint.
            if rebind:
                await websocket.close(code=1013, reason="Rebind")
                return False
            return True

        # A new delta can arrive after the repair snapshot froze its through_seq.
        # Allow another repair only once this refusal is durably covered.
        if outcome.snapshot_committed and refused is not None and outcome.committed_source_seq >= refused:
            lease.refused_coverage_seq = None
        snapshot_progress = None
        if message.type == "ingest.snapshot":
            if not outcome.snapshot_committed:
                lease.pending_snapshot_id = outcome.snapshot_id
            elif lease.pending_snapshot_id == outcome.snapshot_id:
                lease.pending_snapshot_id = None
            snapshot_progress = {
                "snapshot_id": str(message.payload.snapshot_id),
                "next_expected_chunk_index": outcome.next_expected_chunk_index or 0,
                "committed": outcome.snapshot_committed,
            }
        await transport_manager.send_agent(
            websocket,
            "ingest.ack",
            {
                "connection_id": str(lease.connection_id),
                "creator_account_id": lease.creator_account_id,
                "agent_stream_id": str(lease.agent_stream_id),
                "snapshot_id": (
                    str(outcome.snapshot_id) if outcome.snapshot_id is not None else None
                ),
                "committed_source_seq": outcome.committed_source_seq,
                "snapshot_progress": snapshot_progress,
            },
            correlation_id=message.message_id,
        )
        if outcome.canonical_revision is not None:
            transport_manager.schedule_projection(lease.creator_account_id)
            _schedule_report_maintenance(
                lease.creator_account_id,
                lease.principal_id,
            )
        else:
            # A projected record brings its freshness with the snapshot it produces.
            await transport_manager.broadcast_catchup(lease.creator_account_id)
        return True

    if message.type == "config.applied":
        await transport_manager.record_config_applied(lease, message.payload)
        return True

    if message.type == "command.result":
        recorded = await transport_manager.canonical_database.writer.run(
            transport_manager.record_command_result, lease, message.payload)
        await transport_manager.send_agent(
            websocket,
            "command.result.ack",
            {
                "connection_id": str(lease.connection_id),
                "creator_account_id": lease.creator_account_id,
                "command_id": str(recorded.command_id),
                "result_id": str(recorded.result_id),
                "recorded_at": recorded.recorded_at.isoformat(),
            },
            correlation_id=message.message_id,
        )
        return True

    return True


def _schedule_report_maintenance(
    account_id: str,
    principal_id: str,
) -> None:
    """Queue new analytics work only under current local commercial authority."""

    from app.analytics.runtime import request_report_maintenance

    try:
        policy = build_runtime_policy(
            AuthContext(
                principal_id=principal_id,
                creator_account_id=account_id,
                role="agent",
            )
        )
        require_current_analysis_run(policy)
    except RuntimeAuthorizationDenied:
        logger.warning(
            "[ANALYTICS] post-commit report maintenance denied: "
            "analysis_run_not_authorized"
        )
        return
    except Exception:
        logger.exception(
            "[ANALYTICS] post-commit authorization evaluation failed"
        )
        return

    try:
        request_report_maintenance(account_id)
    except Exception:
        logger.exception(
            "[ANALYTICS] post-commit report maintenance scheduling failed"
        )


async def _agent_socket(websocket: WebSocket, *, authenticate=None) -> None:
    await websocket.accept()
    lease: AgentLease | None = None
    try:
        raw = await websocket.receive_text()
        try:
            hello = AGENT_TO_BRAIN_ADAPTER.validate_json(raw)
        except ValidationError:
            code, message_id, detail = _classify_validation_error(raw, "agent")
            await _protocol_error(
                websocket,
                "agent",
                code=code,
                related_message_id=message_id,
                detail=detail,
                fatal=True,
            )
            return
        if hello.type != "agent.hello":
            await _protocol_error(
                websocket,
                "agent",
                code="pre_handshake",
                related_message_id=hello.message_id,
                detail="agent.hello must be the first frame",
                fatal=True,
            )
            return
        try:
            arguments = (hello.payload.auth_ticket, hello.payload.requested_creator_account_id,
                         hello.payload.agent_installation_id)
            principal_id, account_id, reconnect_auth_ticket, config_auth_ticket = (
                await asyncio.to_thread(authenticate, *arguments) if authenticate is not None
                else transport_manager.authenticate_agent_handshake(*arguments)
            )
        except AuthenticationError as error:
            await _protocol_error(
                websocket,
                "agent",
                code="unauthorized",
                related_message_id=hello.message_id,
                detail=str(error),
                fatal=True,
            )
            return
        lease = await transport_manager.bind_agent(
            websocket,
            principal_id=principal_id,
            creator_account_id=account_id,
            agent_installation_id=hello.payload.agent_installation_id,
            agent_stream_id=hello.payload.agent_stream_id,
            config_auth_ticket=config_auth_ticket,
            applied_config_revision=hello.payload.applied_config_revision,
            capabilities=hello.payload.capabilities,
            acknowledged_source_seq=hello.payload.last_acknowledged_source_seq,
        )
        state = await transport_manager.resume_state_for(lease)
        if state is None:
            return
        checkpoint, pending_snapshot = state
        if hello.payload.last_acknowledged_source_seq > (checkpoint or 0):
            transport_manager.schedule_projection(account_id)
            _schedule_report_maintenance(account_id, principal_id)
        resume_action = (
            "resume"
            if checkpoint is not None
            and pending_snapshot is None
            and hello.payload.last_acknowledged_source_seq <= checkpoint
            else "snapshot_required"
        )
        required_config = transport_manager.required_config_document(account_id)
        await transport_manager.send_agent(
            websocket,
            "agent.session",
            {
                "connection_id": str(lease.connection_id),
                "fencing_token": lease.fencing_token,
                "creator_account_id": account_id,
                "agent_installation_id": str(lease.agent_installation_id),
                "agent_stream_id": str(lease.agent_stream_id),
                "committed_source_seq": checkpoint or 0,
                "resume_action": resume_action,
                "pending_snapshot_id": (
                    None if pending_snapshot is None else str(pending_snapshot[0])
                ),
                "next_expected_chunk_index": (
                    0 if pending_snapshot is None else pending_snapshot[1]
                ),
                "required_config_revision": required_config.config_revision,
                "reconnect_auth_ticket": reconnect_auth_ticket,
                "config_auth_ticket": lease.config_auth_ticket,
                "lease": {
                    "heartbeat_interval_seconds": HEARTBEAT_INTERVAL_SECONDS,
                    "lease_timeout_seconds": LEASE_TIMEOUT_SECONDS,
                },
            },
            correlation_id=hello.message_id,
        )

        if resume_action == "snapshot_required" and transport_manager.is_current_fence(lease):
            await _require_snapshot(websocket, lease, "missing_checkpoint" if checkpoint is None else "local_reset",
                                    checkpoint, pending_snapshot)
        await transport_manager.complete_agent_handshake(lease, required_config.config_revision)
        while True:
            raw = await websocket.receive_text()
            raw_document = _safe_document(raw)
            if (
                raw_document is not None
                and raw_document.get("type") == "ingest.snapshot"
                and len(raw.encode("utf-8")) > MAX_SNAPSHOT_FRAME_BYTES
            ):
                if await _invalid_ingest(
                    websocket,
                    lease,
                    raw_document,
                    code="frame_too_large",
                    detail="Snapshot frame exceeds the 512 KiB protocol limit",
                ):
                    continue
            try:
                message = AGENT_TO_BRAIN_ADAPTER.validate_json(raw)
            except ValidationError:
                document = raw_document
                if (
                    document is not None
                    and document.get("type") in {"ingest.snapshot", "ingest.delta"}
                    and await _invalid_ingest(websocket, lease, document)
                ):
                    continue
                code, message_id, detail = _classify_validation_error(raw, "agent")
                fatal = code in {"unsupported_version", "wrong_role"}
                await _protocol_error(
                    websocket,
                    "agent",
                    code=code,
                    related_message_id=message_id,
                    detail=detail,
                    fatal=fatal,
                )
                if fatal:
                    return
                continue
            if not await _handle_agent_message(websocket, lease, message):
                return
    except WebSocketDisconnect:
        pass
    finally:
        if lease is not None:
            await transport_manager.disconnect_agent(lease.connection_id)
            # A save that ends after its connection has no one to answer, and its repeat changes nothing.
            transport_manager.schedule_projection(lease.creator_account_id)


def _identity_matches_bridge(message: Any, binding: BridgeBinding) -> bool:
    payload = message.payload
    return (
        payload.connection_id == binding.connection_id
        and payload.bridge_session_id == binding.bridge_session_id
        and payload.creator_account_id == binding.creator_account_id
    )


def _guard_pairing_reader(websocket, binding):
    if settings.bridge_session_cookie_name in websocket.cookies or binding.marker:
        def matched(policy):
            identity = policy and policy.identity
            if (identity is not None and identity.role in ("creator", "operator")
                    and identity.creator_account_id == binding.creator_account_id
                    and identity.principal_id == binding.principal_id
                    and (not binding.marker or binding.marker == bridge_binding(identity))):
                return policy
            return None

        def matched_policy():
            return matched(connection_runtime_policy(websocket))

        def current():
            return matched_policy() is not None

        current.held = lambda: matched(held_runtime_policy(websocket)) is not None
        websocket.state.pairing_reader = current
        if binding.marker and "analytics.heads" in binding.capabilities:
            def heads_policy():
                from app.api.activation import require_activated_runtime
                from app.api.security import get_authenticated_runtime_policy

                # The live session is held until the access store changes or a grant expires.
                # Admit before sampling, then recheck before returning anything new.
                admission = matched_policy()
                if admission is None or websocket.headers.get("sec-fetch-site") not in (None, "same-origin"):
                    return None
                require_activated_runtime()
                return get_authenticated_runtime_policy(admission)

            def read_publications(known=None, *, rows_only=False):
                from app.api.dependencies import account_bound_to_session, require_analytics_account
                from app.analytics.publication_events import publication_heads

                websocket.state.publication_delay = websocket.state.publication_wait = None

                def sample(account, deleting):
                    scheduler = getattr(websocket.app.state, "analytics_scheduler", None)
                    if scheduler is None or scheduler.closed:
                        return None
                    rows = scheduler.rows
                    database = rows.projections.database
                    if database is None:
                        return None
                    if deleting and binding.report:
                        websocket.state.progress_stage = (True,)
                    heads = publication_heads(database, account, deleting=deleting,
                        now=websocket.app.state.report_clock().timestamp(),
                        stage=(lambda value: setattr(websocket.state, "progress_stage", value)) if binding.report else None,
                        schedule=lambda delay: setattr(websocket.state, "publication_delay", delay))
                    if heads is None:
                        return None
                    wait = websocket.state.rows_told + ROWS_SECONDS - monotonic() if known else 0
                    if wait > 0:
                        # The newest state is read and sent when the time is over.
                        websocket.state.publication_wait = wait
                        return dict(known, findings=heads["findings"])
                    return dict(rows.heads(account, known), findings=heads["findings"])

                try:
                    policy = heads_policy()
                    if policy is None:
                        return None
                    account = account_bound_to_session(policy, binding.creator_account_id)
                    canonical = transport_manager.canonical_database
                    # The gate and the subsequent deletion check share a connection, not a snapshot.
                    with canonical.shared_reads():
                        require_analytics_account(account, scoped=rows_only)
                        with canonical.read() as db:
                            deleting = canonical.deletion_pending_in(db, account)
                    heads = sample(account, deleting)
                    if known is not None and heads == known:
                        return known
                    if websocket.state.publication_wait is None:
                        websocket.state.rows_told = monotonic()
                    return heads if current() else None
                except (HTTPException, StoreUnavailable, SQLiteConfigurationError, sqlite3.Error):
                    return None

            def read_text_analysis(db):
                from app.persistence.text_analysis_heads import text_analysis_head
                from app.services.text_analysis_execution import execution_service
                from app.services.text_analysis_native_acquisition import native_text_analysis_acquisition
                from app.services.text_analysis_preview import preview_service

                return text_analysis_head(db, _authentication_store(str(settings.auth_database_path)),
                    binding.creator_account_id, now=utc_now(),
                    # These start after the page connects, without a commit.
                    services=[service() is not None
                              for service in (execution_service, preview_service, native_text_analysis_acquisition)],
                    schedule=lambda delay: setattr(websocket.state, "storage_delay", delay))

            def read_storage(known=None):
                from app.api.security import require_creator
                from app.persistence.retention import storage_heads

                websocket.state.storage_delay = None

                try:
                    policy = heads_policy()
                    if policy is None:
                        return None
                    creator = policy.identity.role == "creator"
                    if creator:
                        require_creator(policy)
                    canonical = transport_manager.canonical_database
                    with canonical.read_snapshot() as db:
                        heads = storage_heads(canonical, binding.creator_account_id, creator=creator, connection=db)
                        if "text_analysis.heads" in binding.capabilities:
                            heads["text_analysis"] = read_text_analysis(db)
                    if heads == known:
                        return known
                    return heads if current() else None
                except (HTTPException, StoreUnavailable, SQLiteConfigurationError, sqlite3.Error):
                    return None

            if "storage.heads" in binding.capabilities:
                websocket.state.storage_reader = read_storage

            def model_stage():
                from app.services.nlp_dependencies import dependency_service
                service = dependency_service()
                return (service.persistence.model_stage, service.persistence.model_revision) if service else (None, 0)

            def read_report(model=False):
                from app.api.endpoints.paid_insights import read_progress
                from app.api.security import get_authenticated_runtime_policy

                stream = "model" if model else "report"
                active = getattr(binding, stream, None)
                def admitted():
                    return current() and getattr(binding, stream, None) is active
                setattr(websocket.state, stream + "_current", admitted)
                try:
                    admission = matched_policy()
                    if admission is None or websocket.headers.get("sec-fetch-site") not in (None, "same-origin"):
                        return dict(status="denied", value=None)
                    policy = get_authenticated_runtime_policy(admission)
                    def erasing():
                        return not model and (getattr(websocket.state, "progress_stage", (False,))[0]
                            or transport_manager.canonical_database.deletion_fenced(binding.creator_account_id))
                    if erasing():
                        return dict(status="invalidated", value=None)
                    if model:
                        from app.api.activation import require_activated_runtime
                        from app.api.endpoints.nlp_dependencies import status
                        require_activated_runtime()
                        value = status(policy=policy)
                    else:
                        value = read_progress(policy, lambda: connection_runtime_policy(websocket)).model_dump(mode="json")
                    if not current():
                        return dict(status="denied", value=None)
                    def still_current():
                        latest = matched_policy()
                        return (latest is not None and latest.authorization_epoch == policy.authorization_epoch
                                and getattr(binding, stream, None) is active and not erasing())

                    setattr(websocket.state, stream + "_current", still_current)
                    return dict(status="current", value=value)
                except (ValueError, sqlite3.Error, OSError):
                    return dict(status="error", value=None)
                except HTTPException as error:
                    status = {401: "denied", 403: "denied", 404: "inactive"}.get(error.status_code, "error")
                    return dict(status=status, value=None)

            websocket.state.model_stage = model_stage
            websocket.state.model_reader = lambda: read_report(True)
            websocket.state.progress_reader = read_report
            websocket.state.publication_reader = read_publications
            scheduler = getattr(websocket.app.state, "analytics_scheduler", None)
            websocket.state.publication_path = (scheduler.rows.projections.path if scheduler is not None
                                                else settings.analytics_projection_database_path)


async def _await_inbox(websocket: WebSocket, account_id: str, marker: str | None, admitted) -> None:
    """Return when the inbox is open. Until then the page only gets the state of the start, from memory.

    The state goes out when it changes, and again after `STATE_REPEAT_SECONDS` without a change.
    """
    changed, refusing, repeat, repeat_at = asyncio.Event(), None, False, None
    loop = asyncio.get_running_loop()

    async def tell(state):
        if marker:
            await _tell_page(websocket, "system.state", {
                "creator_account_id": account_id, "processing_mode": "processing_snapshot", "readiness": "degraded",
                "updated_at": utc_now().isoformat(), "detail": None, "startup": dict(state.fields, binding=marker),
            })

    async def refuse():
        while True:
            document = _safe_document(await websocket.receive_text()) or {}
            await _protocol_error(websocket, "bridge", code="pre_handshake",
                                  related_message_id=_safe_uuid(document.get("message_id")),
                                  detail="The inbox is not open", fatal=False, retryable=True)

    with websocket.app.state.startup_states.listen(account_id, changed.set) as next_state:
        try:
            while True:
                changed.clear()
                if state := next_state(repeat):
                    if state.inbox == "ready":
                        break
                    await tell(state)
                    repeat_at = loop.time() + STATE_REPEAT_SECONDS
                if refusing is None:
                    refusing = asyncio.create_task(refuse())
                    refusing.add_done_callback(lambda _: changed.set())
                with suppress(TimeoutError):
                    async with asyncio.timeout_at(repeat_at):
                        await changed.wait()
                repeat = not changed.is_set()
                if refusing.done():
                    return await refusing
                await asyncio.to_thread(admitted)
        finally:
            if refusing is not None:
                refusing.cancel()
                await asyncio.gather(refusing, return_exceptions=True)
    await tell(state)


async def _bridge_socket(websocket: WebSocket) -> None:
    await websocket.accept()
    binding: BridgeBinding | None = None
    search = latest = worker = beat = None
    wake = asyncio.Event()

    def resume():
        if latest is not None:
            wake.set()

    async def serve():
        nonlocal latest
        try:
            while True:
                await wake.wait()
                wake.clear()
                request = latest
                if request is None:
                    return
                p = request.payload
                mark = transport_manager.canonical_database.projection_deletion_mark(account_id)
                try:
                    if p.query is None:
                        search.close()
                        continue
                    if mark is not None and not await session_allows(websocket.state.pairing_reader):
                        await transport_manager.end_desktop_session(binding)
                        return
                    result = mark is not None and await asyncio.to_thread(
                        search.page, p.query, p.unread, p.after, lambda: latest is request)
                    if result and latest is request:
                        transport_manager.projection.confirm_page_authority(account_id, search.cut)
                        result = await transport_manager.send_bridge(websocket, "inbox.result", result,
                                                                     correlation_id=request.message_id, mark=mark)
                    if not result and latest is request:
                        # A deletion withholds the answer until it ends.
                        await asyncio.sleep(0.1)
                        wake.set()
                        continue
                except ProjectionReplayPending:
                    if transport_manager.canonical_database.projection_deletion_mark(account_id) != mark:
                        wake.set()
                    continue
                except ProjectionCursorStale:
                    search.close()
                if latest is request:
                    latest = None
                    wake.clear()
        except Exception as error:
            await transport_manager.disconnect_bridge(binding.connection_id, "search", error)
        finally:
            search.close()

    try:
        raw = await websocket.receive_text()
        try:
            hello = BRIDGE_TO_BRAIN_ADAPTER.validate_json(raw)
        except ValidationError:
            code, message_id, detail = _classify_validation_error(raw, "bridge")
            await _protocol_error(
                websocket,
                "bridge",
                code=code,
                related_message_id=message_id,
                detail=detail,
                fatal=True,
            )
            return
        if hello.type != "bridge.hello":
            await _protocol_error(
                websocket,
                "bridge",
                code="pre_handshake",
                related_message_id=hello.message_id,
                detail="bridge.hello must be the first frame",
                fatal=True,
            )
            return
        try:
            parent_session_id = None
            native = getattr(websocket.app.state, "account_passkey_authority", None)
            if native is not None:
                def desktop_session():
                    identity = connection_runtime_policy(websocket).identity
                    if (
                        identity is None
                        or not identity.session_id
                        or identity.creator_account_id != hello.payload.requested_creator_account_id
                        or not native.store.desktop_session_is_open(identity.session_id)
                    ):
                        raise AuthenticationError("The desktop session has ended")
                    return identity.session_id

                parent_session_id = await asyncio.to_thread(desktop_session)
                websocket.state.desktop_session_is_open = lambda: native.store.desktop_session_is_open(parent_session_id)
            # The class needs no open store.
            principal_id, account_id = InMemoryTransportManager.authenticate(
                hello.payload.auth_ticket,
                hello.payload.requested_creator_account_id,
                role="bridge",
                bridge_session_id=hello.payload.bridge_session_id,
                parent_session_id=parent_session_id,
            )
            marker = ends_at = None

            def admitted():
                nonlocal ends_at
                if native is not None:
                    desktop_session()
                if "bridge.lifetime" not in hello.payload.capabilities:
                    return None
                identity = connection_runtime_policy(websocket).identity
                if (not identity or identity.principal_id != principal_id or identity.creator_account_id != account_id
                        or marker not in (None, bridge_binding(identity))):
                    raise AuthenticationError("Session changed")
                ends_at = identity.session_expires_at
                return bridge_binding(identity)

            marker = await asyncio.to_thread(admitted)
            if ("inbox.window" in hello.payload.capabilities and not marker
                    or hello.payload.window and "inbox.window" not in hello.payload.capabilities):
                await websocket.close(code=1008)
                return
            connection_id = uuid4()
            beats = "bridge.heartbeat" in hello.payload.capabilities
            # The page can run on another device with another clock, so it gets no time of day.
            remaining = {"session_remaining_seconds": max(0, ends_at - int(utc_now().timestamp()))} if (
                ends_at is not None and "session.remaining" in hello.payload.capabilities) else {}
            await _tell_page(websocket, "bridge.session", {
                "connection_id": str(connection_id),
                **({"binding": marker} if marker else {}),
                "bridge_session_id": str(hello.payload.bridge_session_id),
                "creator_account_id": account_id,
                "negotiated_protocol_version": "2",
                "server_version": settings.version,
                **({"heartbeat_interval_seconds": BRIDGE_HEARTBEAT_SECONDS} if beats else {}),
                **remaining,
            }, hello.message_id)
            if beats:
                beat = asyncio.create_task(_beat(websocket))
            await _await_inbox(websocket, account_id, marker if "startup.ready" in hello.payload.capabilities else None,
                               admitted)
        except (AuthenticationError, HTTPException):
            await _protocol_error(
                websocket,
                "bridge",
                code="unauthorized",
                related_message_id=hello.message_id,
                detail="The desktop session could not be verified",
                fatal=True,
            )
            return
        binding = await transport_manager.bind_bridge(
            websocket,
            principal_id=principal_id,
            creator_account_id=account_id,
            bridge_session_id=hello.payload.bridge_session_id,
            capabilities=hello.payload.capabilities,
            parent_session_id=parent_session_id,
            connection_id=connection_id,
        )
        binding.marker = marker
        if hello.payload.window:
            binding.window = hello.payload.window.model_dump(exclude={"shown"})
            binding.shown = hello.payload.window.shown
        _guard_pairing_reader(websocket, binding)
        # The list needs only the inbox. The startup states can wait for an answer about the analysis.
        if bridge_store.readiness(account_id) == "ready":
            await transport_manager.send_snapshot(binding, again=False)
        if marker and "startup.ready" in binding.capabilities:
            await transport_manager.watch_startup(binding, websocket.app.state.startup_states)
        await transport_manager.watch_companion(binding, baseline=True)
        # A fresh bind (reload / deep-link) that lands while durable projection work
        # is still pending would otherwise be stranded on the stale bind-time
        # readiness above: nothing re-drives the projection until the next commit.
        # Schedule a convergence pass so a caught-up generation re-broadcasts both
        # state.snapshot and a corrected system.state. It is a no-op when current.
        transport_manager.schedule_projection(account_id)

        while True:
            raw = await websocket.receive_text()
            try:
                message = BRIDGE_TO_BRAIN_ADAPTER.validate_json(raw)
            except ValidationError:
                code, message_id, detail = _classify_validation_error(raw, "bridge")
                fatal = code in {"unsupported_version", "wrong_role"}
                await _protocol_error(
                    websocket,
                    "bridge",
                    code=code,
                    related_message_id=message_id,
                    detail=detail,
                    fatal=fatal,
                )
                if fatal:
                    return
                continue
            if message.type == "bridge.hello":
                await _protocol_error(
                    websocket,
                    "bridge",
                    code="validation_failed",
                    related_message_id=message.message_id,
                    detail="bridge.hello is only valid as the first frame",
                    fatal=True,
                )
                return
            if not _identity_matches_bridge(message, binding):
                await _protocol_error(
                    websocket,
                    "bridge",
                    code="identity_conflict",
                    related_message_id=message.message_id,
                    detail="state.resync identity conflicts with the immutable socket binding",
                    fatal=True,
                )
                return
            if message.type in ("report.watch", "model.watch"):
                stream = message.type.split(".")[0]
                channel = stream + ".progress"
                if not binding.queue_system_repair or channel not in binding.capabilities:
                    await websocket.close(code=1008)
                    return

                async def deliver(sample, request=message.message_id, name=channel):
                    await transport_manager.send_bridge(websocket, name,
                        dict(sample, creator_account_id=account_id), correlation_id=request)

                reader = websocket.state.model_reader if stream == "model" else websocket.state.progress_reader
                setattr(binding, stream, ProgressStream(reader, deliver) if message.payload.active else None)
                if message.payload.active:
                    binding.queue_system_repair()
                continue
            if message.type == "inbox.search":
                if not binding.marker or "inbox.search" not in binding.capabilities:
                    await websocket.close(code=1008)
                    return
                if worker is None:
                    search = InboxSearch(transport_manager.projection, account_id)
                    loop = asyncio.get_running_loop()
                    search.wake = lambda: loop.call_soon_threadsafe(resume)
                    worker = asyncio.create_task(serve())
                if latest is None or latest.message_id != message.message_id:
                    latest = message
                resume()
                continue
            if message.payload.window or message.payload.reason == "window":
                if "inbox.window" not in binding.capabilities or not message.payload.window:
                    await websocket.close(code=1008)
                    return
                binding.shown = message.payload.window.shown
                window = message.payload.window.model_dump(exclude={"shown"})
                if message.payload.reason == "window" and window == binding.window:
                    continue
                binding.window = window
            ready = bridge_store.readiness(binding.creator_account_id) == "ready"
            if ready:
                await transport_manager.send_snapshot(binding, message.message_id)
            if not ready or binding.listed is None:
                transport_manager.schedule_projection(binding.creator_account_id)
            if binding.marker and message.payload.reason != "window":
                await transport_manager.watch_companion(binding, baseline=True)
    except AuthorizationError:
        if binding is not None:
            await transport_manager.end_desktop_session(binding)
    except WebSocketDisconnect:
        pass
    finally:
        if beat:
            beat.cancel()
        if worker:
            latest = None
            wake.set()
            await worker
        if binding is not None:
            await transport_manager.disconnect_bridge(binding.connection_id)


@router.websocket("/ws/agent", name="agentWebSocket")
async def agent_websocket(websocket: WebSocket) -> None:
    if not await admit_companion_socket(websocket):
        return
    from app.api.endpoints.companion_session import companion_session_socket

    await companion_session_socket(websocket)


@router.websocket("/ws/bridge", name="bridgeWebSocket")
async def bridge_websocket(websocket: WebSocket) -> None:
    await _bridge_socket(websocket)


async def close_locked_desktop_views(store) -> None:
    bindings = [
        binding for binding in tuple(transport_manager.bridges.values())
        if binding.parent_session_id and not store.desktop_session_is_open(binding.parent_session_id)
    ]
    await asyncio.gather(*(transport_manager.end_desktop_session(binding) for binding in bindings))


async def signal_config_available(account_id: str) -> bool:
    """Repeat the current required revision to the active Agent lease."""
    return await transport_manager.signal_config_available(account_id)

async def deliver_command(
    account_id: str,
    *,
    conversation_id: str,
    text: str,
    deadline: datetime,
    command_id: UUID | None = None,
) -> UUID | None:
    """Validate and deliver a command envelope to the fenced Agent."""
    lease = transport_manager.active_agents.get(account_id)
    if lease is None or lease.status == "disconnected" or lease.push_state != "ready":
        return None
    resolved_command_id = command_id or uuid4()
    await transport_manager.send_agent(
        lease.websocket,
        "command.execute",
        {
            "connection_id": str(lease.connection_id),
            "fencing_token": lease.fencing_token,
            "creator_account_id": lease.creator_account_id,
            "command_id": str(resolved_command_id),
            "deadline": deadline.isoformat(),
            "idempotency_policy": "deduplicate",
            "action": {
                "type": "message.send",
                "conversation_id": conversation_id,
                "text": text,
                "media_url": None,
            },
        },
    )
    return resolved_command_id
