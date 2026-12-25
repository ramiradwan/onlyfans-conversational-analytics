"""Replaceable account-session dependencies for the analytics HTTP endpoints.

Account authority for analytics reads comes from the same runtime policy used
by the other HTTP surfaces.
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from app.api.security import get_authenticated_runtime_policy
from app.security.runtime_policy import (
    RuntimeAuthorizationDenied,
    RuntimePolicy,
    authorized_account,
)


def _detail(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def get_authenticated_account_session(
    policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
) -> RuntimePolicy:
    """Authenticate the analytics HTTP surface with one runtime policy."""

    return policy


def account_bound_to_session(
    policy: RuntimePolicy,
    requested_account_id: str | None,
) -> str:
    """Resolve one account partition from a complete runtime policy."""

    try:
        return authorized_account(policy, requested_account_id)
    except RuntimeAuthorizationDenied as error:
        raise HTTPException(
            status_code=403,
            detail=_detail(
                "account_binding_mismatch",
                "The authenticated session cannot access that account.",
            ),
        ) from error


def require_analytics_account(account: str, *, runtime: bool = True, scoped: bool = False) -> None:
    from app.analytics.errors import ProjectionUnavailable
    from app.bootstrap import StoreUnavailable, analytics_source, canonical_store
    from app.persistence import sqlite_api
    from app.persistence.database import SQLiteConfigurationError

    availability, headers = "building", {"Cache-Control": "no-store"}
    try:
        if runtime:
            analytics_source.require(None if scoped else account)
        database = canonical_store.require().database
        if scoped:
            return
        if not database.deletion_fenced(account):
            with database.read() as connection:
                if not database.deletion_pending_in(connection, account):
                    return
    except StoreUnavailable as error:
        if error.detail != "starting":
            availability = "error"
            if error.retrying:
                headers["Retry-After"] = "5"
    except (sqlite_api.Error, SQLiteConfigurationError):
        availability = "error"
    error = ProjectionUnavailable(availability=availability)
    raise HTTPException(503, detail={
        "code": error.code, "message": error.public_message,
        "availability": error.availability, "retryable": error.retryable,
    }, headers=headers)


def get_analytics_account_session(
    request: Request,
    policy: RuntimePolicy = Depends(get_authenticated_account_session),
):
    yield from _checked_session(request, policy, scoped=False)


def get_scoped_analytics_session(
    request: Request,
    policy: RuntimePolicy = Depends(get_authenticated_account_session),
):
    """The reader checks erasure against its pinned membership."""
    yield from _checked_session(request, policy, scoped=True)


def _checked_session(request, policy, *, scoped):
    from app.api.security import get_runtime_policy
    from app.core.config import settings

    account = account_bound_to_session(policy, None)
    require_analytics_account(account, scoped=scoped)
    yield policy
    if settings.bridge_session_cookie_name in request.cookies:
        current = get_runtime_policy(request)
        if current.identity != policy.identity or account_bound_to_session(current, None) != account:
            raise HTTPException(401, "Session changed")
