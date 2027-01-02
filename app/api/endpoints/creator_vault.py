"""Authenticated Creator Vault lifecycle controls."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api.activation import require_activated_runtime
from app.bootstrap import transport_manager
from app.core import failure_report
from app.api.security import (
    get_authenticated_runtime_policy,
    require_creator,
    verify_same_origin,
    verify_csrf_token,
)
from app.persistence.archive_export import CreatorVaultExporter
from app.persistence.deletion_operations import (
    ManagedDeletionOperation,
    ManagedDeletionOperations,
)
from app.persistence.retention import (
    CreatorVaultRetention,
    PARTICIPANT_ANALYTICS_MAX_DAYS,
    SWEEP_TRANSACTION_SECONDS,
    RetentionPolicyError,
    production_indefinite_gate_open,
    storage_heads,
)
from app.security.runtime_policy import RuntimePolicy


router = APIRouter(
    prefix="/api/v1/settings/creator-vault",
    tags=["Creator Vault"],
    dependencies=[Depends(require_activated_runtime)],
)

CommandAction = Literal[
    "enable_finite",
    "enable_indefinite",
    "disable",
    "delete_message",
    "delete_conversation",
    "delete_participant",
    "delete_all",
    "unlink",
]


class VaultPolicyResponse(BaseModel):
    enabled: bool
    policy_type: Literal[
        "disabled", "finite", "export_and_delete", "indefinite_until_delete"
    ]
    finite_horizon_days: int | None
    revision: int
    shared: bool
    working_days: Literal[30, 90]
    oldest_message_at: datetime | None


class VaultDeletionOperationResponse(BaseModel):
    operation_id: str
    status: Literal["pending", "incomplete", "complete"]
    deletion_revision: int


class VaultCapabilitiesResponse(BaseModel):
    finite_retention: bool = True
    indefinite_retention: bool
    deletion_scopes: list[Literal["message", "conversation", "participant", "all"]]
    export: bool = True


class VaultStatusResponse(BaseModel):
    creator_account_id: str
    policy: VaultPolicyResponse
    capabilities: VaultCapabilitiesResponse
    deletion_operation: VaultDeletionOperationResponse | None = None


class VaultCommandRequest(BaseModel):
    # Never interpret a retired preserve request as confirmation to delete.
    model_config = ConfigDict(extra="forbid")
    action: CommandAction
    finite_horizon_days: int | None = Field(default=None, gt=0, le=36500)
    target_id: str | None = None
    expected_revision: int | None = Field(default=None, ge=0)


class VaultCommandResponse(BaseModel):
    action: CommandAction
    status: VaultStatusResponse
    deletion_revision: int | None = None
    deletion_operation: VaultDeletionOperationResponse | None = None


def _retention() -> CreatorVaultRetention:
    return CreatorVaultRetention(transport_manager.canonical_database)


def _deletions() -> ManagedDeletionOperations:
    return ManagedDeletionOperations(transport_manager.canonical_database)


def _operation_response(operation: ManagedDeletionOperation) -> VaultDeletionOperationResponse:
    return VaultDeletionOperationResponse(
        operation_id=operation.operation_id,
        status=operation.status,
        deletion_revision=operation.deletion_revision,
    )


def _status(account_id: str) -> VaultStatusResponse:
    database = transport_manager.canonical_database
    before = storage_heads(database, account_id)["vault"]
    for _ in range(3):
        retention = _retention()
        policy = retention.policy(account_id)
        oldest = (None if policy.policy_type == "indefinite_until_delete" and not production_indefinite_gate_open()
                  else retention.oldest_message_at(account_id))
        outstanding = _deletions().outstanding(account_id)
        after = storage_heads(database, account_id)["vault"]
        if before == after:
            break
        before = after
    else:
        raise HTTPException(503, detail="Stored messages are changing")
    return VaultStatusResponse(
        creator_account_id=account_id,
        policy=VaultPolicyResponse(
            enabled=policy.enabled,
            policy_type=policy.policy_type,
            finite_horizon_days=policy.finite_horizon_days,
            revision=policy.revision,
            shared=policy.shared,
            working_days=policy.working_days,
            oldest_message_at=oldest,
        ),
        capabilities=VaultCapabilitiesResponse(
            indefinite_retention=production_indefinite_gate_open(),
            deletion_scopes=["message", "conversation", "participant", "all"],
        ),
        deletion_operation=(
            None if outstanding is None else _operation_response(outstanding)
        ),
    )


def _target(request: VaultCommandRequest) -> str:
    if request.target_id is None or not request.target_id.strip():
        raise HTTPException(status_code=422, detail="target_id is required for this action")
    return request.target_id.strip()


def _reject_unexpected(
    request: VaultCommandRequest,
    *,
    allow_horizon: bool = False,
    allow_target: bool = False,
) -> None:
    if not allow_horizon and request.finite_horizon_days is not None:
        raise HTTPException(status_code=422, detail="finite_horizon_days is not valid for this action")
    if not allow_target and request.target_id is not None:
        raise HTTPException(status_code=422, detail="target_id is not valid for this action")


async def _finish_deletion(
    account_id: str,
    operation_id: str | None,
    operations: ManagedDeletionOperations,
) -> ManagedDeletionOperation | None:
    from app.services.derived_deletion import DerivedDeletionService
    from app.analytics.runtime import reconcile_findings_erasure, request_report_maintenance

    loop = asyncio.get_running_loop()

    async def project_committed(account):
        return await transport_manager.project_committed_state(account)

    service = DerivedDeletionService(
        operations,
        project_committed=project_committed,
        reconcile_findings=reconcile_findings_erasure,
        maintain_reports=lambda account: request_report_maintenance(account, loop=loop),
    )
    if operation_id is not None:
        failure_report.remove_record()
    operation = (await service.finish(account_id, operation_id)).operation
    if operation is None and operation_id is not None:
        raise RuntimeError("managed deletion operation disappeared")
    return operation


@router.get("", response_model=VaultStatusResponse)
def get_creator_vault_status(
    response: Response,
    policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
) -> VaultStatusResponse:
    require_creator(policy)
    assert policy.identity is not None
    response.headers["Cache-Control"] = "no-store"
    return _status(policy.identity.creator_account_id)


def _apply_command(account_id: str, command: VaultCommandRequest) -> tuple[int | None, str | None] | None:
    """Store one command, and return its deletion revision and the operation that a full removal has opened."""
    retention = _retention()
    deletion_revision: int | None = None
    operation_id: str | None = None
    action_ref = f"creator-control:{command.action}:{uuid4()}"

    try:
        if (production_indefinite_gate_open()
                and command.action in {"enable_finite", "enable_indefinite", "disable", "unlink"}
                and command.expected_revision is None):
            raise HTTPException(status_code=422, detail="expected_revision is required for archive changes")
        if command.action in {"enable_finite", "enable_indefinite", "disable"}:
            _reject_unexpected(command, allow_horizon=command.action == "enable_finite")
            if command.action == "enable_finite":
                if command.finite_horizon_days is None:
                    raise HTTPException(422, detail="finite_horizon_days is required for finite retention")
                if production_indefinite_gate_open() and command.finite_horizon_days < PARTICIPANT_ANALYTICS_MAX_DAYS:
                    raise HTTPException(422, detail="archive_period_too_short")
                policy_type = "finite"
            elif command.action == "enable_indefinite":
                if not production_indefinite_gate_open():
                    raise HTTPException(409, detail="indefinite_retention_unavailable")
                policy_type = "indefinite_until_delete"
            else:
                policy_type = "disabled"
            saved = retention.set_policy(
                account_id, policy_type, finite_horizon_days=command.finite_horizon_days,
                creator_action_ref=action_ref, expected_revision=command.expected_revision,
                sweep_seconds=SWEEP_TRANSACTION_SECONDS,
            )
            if saved is None:
                return None
        elif command.action == "delete_message":
            _reject_unexpected(command, allow_target=True)
            deletion_revision = retention.delete_message(account_id, _target(command))
        elif command.action == "delete_conversation":
            _reject_unexpected(command, allow_target=True)
            deletion_revision = retention.delete_conversation(account_id, _target(command))
        elif command.action == "delete_participant":
            _reject_unexpected(command, allow_target=True)
            deletion_revision = retention.delete_participant(account_id, _target(command))
        else:
            _reject_unexpected(command)
            operation_id = str(uuid4())
            if command.action == "unlink":
                deletion_revision = retention.unlink(
                    account_id, provenance=f"unlink_delete:{operation_id}", expected_revision=command.expected_revision
                )
            else:
                deletion_revision = retention.delete_all(account_id, provenance=f"creator_delete:{operation_id}")
    except RetentionPolicyError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    finally:
        from app.analytics.runtime import invalidate_question_sources
        invalidate_question_sources(account_id)
    return deletion_revision, operation_id


@router.post("/commands", response_model=VaultCommandResponse)
async def apply_creator_vault_command(
    request: Request,
    command: VaultCommandRequest,
    response: Response,
    policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
) -> VaultCommandResponse:
    require_creator(policy)
    verify_same_origin(request)
    verify_csrf_token(policy, csrf)
    assert policy.identity is not None
    account_id = policy.identity.creator_account_id
    writer = transport_manager.canonical_database.writer
    deletion_operation: ManagedDeletionOperation | None = None
    # Yield the writer between expiry batches. Every pass checks the confirmed revision.
    while (result := await writer.run(_apply_command, account_id, command)) is None:
        transport_manager.schedule_projection(account_id)
    deletion_revision, operation_id = result
    if operation_id is not None:
        deletion_operation = await _finish_deletion(account_id, operation_id, _deletions())
    elif command.action in {"delete_message", "delete_conversation", "delete_participant"}:
        await _finish_deletion(account_id, None, _deletions())
    elif command.action in {"enable_finite", "enable_indefinite", "disable"}:
        # A policy can remove messages, and it closes the inbox while an earlier removal waits for its replay.
        transport_manager.schedule_projection(account_id)

    response.headers["Cache-Control"] = "no-store"
    return VaultCommandResponse(
        action=command.action,
        status=await writer.run(_status, account_id),
        deletion_revision=deletion_revision,
        deletion_operation=(
            None if deletion_operation is None else _operation_response(deletion_operation)
        ),
    )


@router.post(
    "/deletions/{operation_id}/retry",
    response_model=VaultDeletionOperationResponse,
)
async def retry_creator_vault_deletion(
    operation_id: str,
    request: Request,
    response: Response,
    policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
) -> VaultDeletionOperationResponse:
    require_creator(policy)
    verify_same_origin(request)
    verify_csrf_token(policy, csrf)
    assert policy.identity is not None
    account_id = policy.identity.creator_account_id
    operations = _deletions()
    operation = await transport_manager.canonical_database.writer.run(operations.get, account_id, operation_id)
    if operation is None:
        raise HTTPException(status_code=404, detail="deletion_operation_not_found")
    if operation.status != "complete":
        operation = await _finish_deletion(account_id, operation_id, operations)
        assert operation is not None
    response.headers["Cache-Control"] = "no-store"
    return _operation_response(operation)


@router.get("/export")
def export_creator_vault(
    policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
) -> JSONResponse:
    require_creator(policy)
    assert policy.identity is not None
    try:
        export = CreatorVaultExporter(transport_manager.canonical_database).build(
            policy.identity.creator_account_id
        )
    except RetentionPolicyError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return JSONResponse(
        content=export.document(),
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="creator-vault-export.json"',
        },
    )
