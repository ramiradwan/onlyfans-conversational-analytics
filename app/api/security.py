"""HTTP adapters for runtime-policy authentication and same-origin requests."""

from __future__ import annotations

import hashlib
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Depends, HTTPException, Request
from starlette.requests import HTTPConnection

from app.core.config import settings
from app.persistence.auth import SQLiteAuthenticationStore
from app.security.admission_confirmation import (
    AdmissionConfirmation,
    AdmissionConfirmationError,
    ConfirmationSubject,
    issue_admission_confirmation,
)
from app.security.local_sessions import (
    LocalSessionError,
    build_runtime_policy,
    issue_csrf_token,
    issue_local_session_token,
    verify_csrf_document,
    verify_local_session_token,
)
from app.security.runtime_policy import (
    AuthContext,
    RuntimeAuthorizationDenied,
    RuntimePolicy,
    require_identity,
    require_role,
)
from app.transport.manager import DEV_ACCOUNT_ID, DEV_PRINCIPAL_ID


_DURABLE_WEBAUTHN_SESSION_PREFIX = "webauthn-session:"


def _development_context_allowed() -> bool:
    return (
        settings.websocket_auth_mode == "development_stub"
        and settings.environment.lower() in {"development", "dev", "local", "test"}
        and settings.websocket_bind_host in {"127.0.0.1", "localhost", "::1"}
    )


def local_session_token(
    identity: AuthContext,
    *,
    issued_at: int | None = None,
) -> str:
    return issue_local_session_token(identity, issued_at=issued_at)


def webauthn_session_token(identity: AuthContext, session_value: str) -> str:
    """Seal a durable WebAuthn session without granting a platform identity."""

    if not session_value:
        raise ValueError("durable WebAuthn sessions require a session value")
    envelope = AuthContext(
        principal_id=identity.principal_id,
        creator_account_id=identity.creator_account_id,
        role=identity.role,
        # The legacy sealed envelope requires this claim. It is never returned
        # as WebAuthn authority; the durable policy intentionally leaves it unbound.
        platform_creator_id=identity.creator_account_id,
        session_id=f"{_DURABLE_WEBAUTHN_SESSION_PREFIX}{session_value}",
    )
    return issue_local_session_token(envelope)


def _allows_anonymous_reauthentication(request: HTTPConnection) -> bool:
    path = request.url.path
    # Desktop reads have their own role/generation admission. An expired or
    # foreign operator cookie must not hide the local sign-in projection.
    # Commands still require the current authenticated operator and CSRF.
    return (path == "/" or request.scope.get("method") == "GET" and path in {
            "/inbox", "/analytics", "/graph-explorer", "/settings", "/account"}
        or path.startswith("/api/v1/webauthn/")
        or request.scope.get("method") == "GET" and path in {
            "/api/v1/desktop/setup", "/api/v1/desktop/setup/events"})


def _invalid_session_policy(request: HTTPConnection, detail: str) -> RuntimePolicy:
    if _allows_anonymous_reauthentication(request):
        return build_runtime_policy()
    raise HTTPException(status_code=401, detail=detail)


_BOOT = uuid4().hex


def bridge_binding(identity: AuthContext) -> str:
    fields = (_BOOT, identity.session_id, identity.principal_id, identity.role, identity.creator_account_id)
    return _BOOT + "." + hashlib.sha256(repr(fields).encode()).hexdigest()


def get_runtime_policy(request: Request) -> RuntimePolicy:
    policy = connection_runtime_policy(request)
    marker = request.headers.get("X-Bridge-Binding")
    if marker is not None and (not policy.identity or marker != bridge_binding(policy.identity)):
        raise HTTPException(401, "Session changed")
    return policy


def _durable_policy(identity: AuthContext, read) -> RuntimePolicy | None:
    """Return the policy of the stored session when it belongs to the identity in the token."""
    active = read(settings.auth_database_path, identity.session_id.removeprefix(_DURABLE_WEBAUTHN_SESSION_PREFIX))
    stored = active and active.policy.identity
    return active.policy if stored and stored.same_operator(identity) else None


def held_runtime_policy(request: HTTPConnection) -> RuntimePolicy | None:
    """Return the policy of a live session from memory. None means that `connection_runtime_policy` has to answer."""
    try:
        identity, _ = verify_local_session_token(request.cookies.get(settings.bridge_session_cookie_name, ""))
    except LocalSessionError:
        return None
    if not (identity.session_id or "").startswith(_DURABLE_WEBAUTHN_SESSION_PREFIX):
        return None
    return _durable_policy(identity, SQLiteAuthenticationStore.held_bridge_session)


def connection_runtime_policy(request: HTTPConnection) -> RuntimePolicy:
    """Build one policy from current durable state and an optional session identity."""

    token = request.cookies.get(settings.bridge_session_cookie_name)
    if token is None:
        if _development_context_allowed():
            return build_runtime_policy(
                AuthContext(
                    DEV_PRINCIPAL_ID,
                    DEV_ACCOUNT_ID,
                    "creator",
                    settings.development_platform_creator_id,
                    "development-session",
                )
            )
        return build_runtime_policy()
    try:
        identity, digest = verify_local_session_token(token)
    except LocalSessionError as error:
        return _invalid_session_policy(request, str(error))
    if (identity.session_id or "").startswith(_DURABLE_WEBAUTHN_SESSION_PREFIX):
        policy = _durable_policy(identity, SQLiteAuthenticationStore.read_current_bridge_session)
        return policy or _invalid_session_policy(request, "Authenticated session is invalid")
    return build_runtime_policy(identity, signed_object_digests=(digest,))


def get_authenticated_runtime_policy(
    policy: RuntimePolicy = Depends(get_runtime_policy),
) -> RuntimePolicy:
    """Require the identity subset before account-scoped authorization."""

    try:
        require_identity(policy)
    except RuntimeAuthorizationDenied as error:
        raise HTTPException(status_code=401, detail=str(error)) from error
    return policy


def require_creator(policy: RuntimePolicy) -> None:
    try:
        require_role(policy, "creator")
    except RuntimeAuthorizationDenied as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


def verify_same_origin(request: Request) -> None:
    if _development_context_allowed():
        return
    expected = urlsplit(settings.bridge_origin)
    expected_origin = f"{expected.scheme}://{expected.netloc}"
    if (
        request.headers.get("host", "").lower() != expected.netloc.lower()
        or request.headers.get("origin") != expected_origin
    ):
        raise HTTPException(status_code=403, detail="Request origin is not authorized")


def csrf_token(policy: RuntimePolicy, *, issued_at: int | None = None) -> str:
    return issue_csrf_token(policy, issued_at=issued_at)


def verify_csrf_token(policy: RuntimePolicy, token: str | None) -> None:
    if policy.identity is None:
        raise HTTPException(status_code=403, detail="CSRF token does not match the session")
    if token is not None and len(token) == 43 and "." not in token:
        store = SQLiteAuthenticationStore.session_store(settings.auth_database_path)
        if store.bridge_session_csrf_is_current(policy, token):
            return
        raise HTTPException(status_code=403, detail="CSRF token does not match the session")
    try:
        verify_csrf_document(policy, token)
    except LocalSessionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


def confirm_admission(
    request: Request,
    csrf: str | None,
    subject: ConfirmationSubject,
) -> tuple[AdmissionConfirmation, str]:
    """Mint one confirmation for a same-origin, CSRF-checked session request."""

    policy = get_authenticated_runtime_policy(get_runtime_policy(request))
    require_creator(policy)
    verify_same_origin(request)
    verify_csrf_token(policy, csrf)
    try:
        return issue_admission_confirmation(policy, subject)
    except AdmissionConfirmationError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
