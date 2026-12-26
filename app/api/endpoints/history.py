"""Authenticated history settings and stable projection message pages."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from functools import partial
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response

from app.api.activation import require_activated_runtime
from app.bootstrap import bridge_store, transport_manager
from app.api.security import (
    get_authenticated_runtime_policy,
    require_creator,
    verify_same_origin,
    verify_csrf_token,
)
from app.security.runtime_policy import RuntimePolicy
from app.security.account_bindings import AccountResolutionRefused, eligible_account_for_policy
from app.core.config import settings
from app.models.history import (
    HistorySettingsResponse,
    MessagePageResponse,
    UpdateHistorySettingsRequest,
)
from app.persistence.history import ProjectionConversationMissing, ProjectionCursorStale, ProjectionReplayPending
from app.persistence.auth import SQLiteAuthenticationStore
from app.services.paging_cursor import (
    InvalidMessageCursor,
    MessageCursor,
    MessageCursorCodec,
)


router = APIRouter(
    prefix="/api/v1",
    tags=["History"],
    dependencies=[Depends(require_activated_runtime)],
)
cursor_codec = MessageCursorCodec(settings.security_signing_secret.get_secret_value())


def _public_settings(document: dict[str, Any]) -> HistorySettingsResponse:
    return HistorySettingsResponse.model_validate_json(
        json.dumps({
            name: document[name]
            for name in HistorySettingsResponse.model_fields
        })
    )


def _settings_response(
    document: dict[str, Any], response: Response
) -> HistorySettingsResponse:
    public = _public_settings(document)
    response.headers["Cache-Control"] = "no-store"
    response.headers["ETag"] = f'"{public.settings_revision}"'
    return public


async def _change_settings(policy, expected_revision, choose, response) -> HistorySettingsResponse:
    try:
        changed = await bridge_store.require().change_history_settings(
            policy.identity.creator_account_id, expected_revision=expected_revision, choose=choose)
    except LookupError as error:
        code = 412 if str(error) == "settings_revision_conflict" else 409
        raise HTTPException(status_code=code, detail=str(error)) from error
    return _settings_response(changed, response)


def _expected_revision(if_match: str | None) -> int:
    if if_match is None:
        raise HTTPException(status_code=428, detail="If-Match is required")
    value = if_match.removeprefix("W/").strip().strip('"')
    try:
        revision = int(value)
    except ValueError as error:
        raise HTTPException(status_code=400, detail="If-Match must be a settings revision") from error
    if revision < 0:
        raise HTTPException(status_code=400, detail="If-Match must be non-negative")
    return revision


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=MessagePageResponse,
)
def get_message_page(
    conversation_id: str,
    response: Response,
    before: str | None = Query(None),
    around: str | None = None,
    generation: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
) -> MessagePageResponse:
    response.headers["Cache-Control"] = "no-store"
    account_id = policy.identity.creator_account_id
    projection_repository = bridge_store.require(account_id).projection

    with projection_repository.page_reads():
        unbound = before is None and around is None and generation is None
        retry = projection_repository.page_retry_check(account_id) if unbound else None
        try:
            return _message_page(projection_repository, account_id, conversation_id, before, limit,
                                 around=around, requested_generation=generation)
        except ProjectionCursorStale as error:
            if retry is None or not retry():
                raise HTTPException(status_code=409, detail="cursor_stale") from error
        # No client cursor binds a first page. Repeat the fetch and authority check.
        try:
            page = _message_page(projection_repository, account_id, conversation_id, before, limit)
        except ProjectionCursorStale as error:
            raise HTTPException(status_code=409, detail="cursor_stale") from error
        if not retry():
            raise HTTPException(status_code=409, detail="cursor_stale")
        return page


def _message_page(projection_repository, account_id, conversation_id, before, limit, *,
                  around=None, requested_generation=None):
    def decode_cursor():
        if around is not None or requested_generation is not None:
            if not around or not requested_generation or before is not None:
                raise HTTPException(status_code=400, detail="cursor_invalid")
            return None, requested_generation, None
        if before is None:
            return None, None, None
        try:
            cursor = cursor_codec.decode(before)
        except InvalidMessageCursor as error:
            raise HTTPException(status_code=400, detail="cursor_invalid") from error
        if (
            cursor.account_id != account_id
            or cursor.conversation_id != conversation_id
        ):
            raise HTTPException(status_code=400, detail="cursor_invalid")
        return (cursor.sent_at, cursor.message_id), cursor.projection_generation, cursor.projection_revision

    older_cursor = None

    def prepare_cursor(items, has_more, generation):
        nonlocal older_cursor
        if has_more and items:
            oldest = items[0]
            older_cursor = cursor_codec.encode(MessageCursor(
                account_id=account_id,
                conversation_id=conversation_id,
                projection_generation=generation["generation_id"],
                projection_revision=generation["projected_revision"],
                sent_at=oldest["sent_at"],
                message_id=oldest["message_id"],
            ))

    try:
        items, has_more, generation, coverage, projection = projection_repository.message_page(
            account_id, conversation_id, limit=limit, cursor=decode_cursor, prepare=prepare_cursor, around=around,
        )
    except ProjectionConversationMissing as error:
        raise HTTPException(status_code=404, detail="Conversation was not found") from error
    except (ProjectionCursorStale, ProjectionReplayPending):
        raise
    except LookupError as error:
        raise HTTPException(status_code=503, detail="projection_unavailable") from error

    page = MessagePageResponse.model_validate_json(
        json.dumps({
            "creator_account_id": account_id,
            "conversation_id": conversation_id,
            "projection_generation": generation["generation_id"],
            "read_revision": generation["read_revision"],
            "generated_at": generation["generated_at"],
            "items": items,
            "older_cursor": older_cursor,
            "has_older_stored_items": has_more,
            "conversation_coverage": coverage,
            "projection": projection,
        })
    )

    projection_repository.confirm_page_authority(account_id, generation)
    return page


@router.get("/settings/history", response_model=HistorySettingsResponse)
def get_history_settings(
    response: Response,
    policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
) -> HistorySettingsResponse:
    return _settings_response(
        transport_manager.history.history_settings(policy.identity.creator_account_id),
        response,
    )

@router.put("/settings/history", response_model=HistorySettingsResponse)
async def update_history_settings(
    request: Request,
    settings_request: UpdateHistorySettingsRequest,
    response: Response,
    policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
    if_match: str | None = Header(None, alias="If-Match"),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
) -> HistorySettingsResponse:
    require_creator(policy)
    verify_same_origin(request)
    verify_csrf_token(policy, csrf)
    expected_revision = _expected_revision(if_match)
    return await _change_settings(
        policy, expected_revision, partial(_requested_settings, policy, settings_request), response)


def _requested_settings(
    policy: RuntimePolicy, settings_request: UpdateHistorySettingsRequest, current: dict[str, Any],
) -> dict[str, Any]:
    """Check the request against the stored settings, and return what it makes of them."""
    consent_revision = current["consent_revision"]
    authorized_platform_creator_id = current["authorized_platform_creator_id"]
    if settings_request.accept_consent:
        if settings_request.consent_policy_version != current["consent_policy_version"]:
            raise HTTPException(status_code=422, detail="Current consent policy must be accepted")
        consent_revision = f"consent-{uuid4()}"
        authorized_platform_creator_id = policy.identity.platform_creator_id
        if authorized_platform_creator_id is None:
            # Passkeys authenticate the local session. Resolve its platform
            # authority from the current approved account binding separately.
            try:
                account = eligible_account_for_policy(
                    SQLiteAuthenticationStore(settings.auth_database_path),
                    policy,
                    now=datetime.now(timezone.utc),
                )
            except AccountResolutionRefused as error:
                raise HTTPException(
                    status_code=403,
                    detail="A verified platform creator binding is required",
                ) from error
            authorized_platform_creator_id = account.platform_creator_id
    elif settings_request.consent_policy_version not in {None, current["consent_policy_version"]}:
        raise HTTPException(status_code=422, detail="Consent policy version is invalid")
    if settings_request.desired_state == "running" and (
        consent_revision is None or authorized_platform_creator_id is None
    ):
        raise HTTPException(status_code=422, detail="Consent is required to start historical sync")
    return {
        "consent_policy_version": current["consent_policy_version"],
        "consent_revision": consent_revision,
        "authorized_platform_creator_id": authorized_platform_creator_id,
        "desired_state": settings_request.desired_state,
        "recent_window_days": settings_request.recent_window_days,
        "page_size": settings_request.page_size,
        "pages_per_wake": settings_request.pages_per_wake,
        "request_interval_ms": settings_request.request_interval_ms,
        "retry_limit": settings_request.retry_limit,
    }


@router.delete("/settings/history/consent", response_model=HistorySettingsResponse)
async def revoke_history_settings(
    request: Request,
    response: Response,
    policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
    if_match: str | None = Header(None, alias="If-Match"),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
) -> HistorySettingsResponse:
    require_creator(policy)
    verify_same_origin(request)
    verify_csrf_token(policy, csrf)
    expected_revision = _expected_revision(if_match)
    return await _change_settings(policy, expected_revision, lambda current: {
        **current,
        "consent_revision": None,
        "authorized_platform_creator_id": None,
        "desired_state": "revoked",
    }, response)
