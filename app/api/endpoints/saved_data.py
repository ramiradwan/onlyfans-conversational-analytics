"""Local saved-data access. No caller supplies an owner or receives a Bridge session."""

from __future__ import annotations

from contextlib import contextmanager
from functools import partial
from types import SimpleNamespace
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.api.dependencies import require_analytics_account
from app.api.endpoints import creator_vault
from app.api.endpoints.webauthn import (
    LoginFinishRequest, _validated_finish_body, authentication_store, webauthn_service,
)
from app.api.security import verify_same_origin
from app.bootstrap import analytics_source, canonical_store, transport_manager
from app.core.config import settings
from app.onboarding.admission import AdmissionRefused
from app.onboarding.admission_routes import GENERATION, authorize_desktop_passkey
from app.persistence.account_passkey import AccountPasskeyBindings
from app.persistence.archive_export import CreatorVaultExporter
from app.persistence.auth import AuthenticationStateError, SavedDataOwner, SQLiteAuthenticationStore
from app.persistence.history import mark_stored_versions
from app.persistence.retention import RetentionPolicyError, account_kept_days, due_until
from app.security.account_passkey_windows import WindowsHelloRefused
from app.security.activation_gate import REQUIRED_GRANTS, current_activation
from app.security.signed_objects import SignedObjectRejected
from app.security.installation_key import InstallationKeyAuthority, InstallationKeyError, WindowsCNGInstallationKeyProvider
from app.security.saved_data import SavedDataSessions
from app.security.webauthn import WebAuthnService, WebAuthnVerificationError


PREFIX = "/api/v1/saved-data"
COOKIE = "dipsy_saved_data"
_sessions = SavedDataSessions()


def lock_saved_views() -> None:
    _sessions.lock_all()


def require_local_installation(store: SQLiteAuthenticationStore = Depends(authentication_store)) -> None:
    decision = current_activation()
    if any(condition != REQUIRED_GRANTS for condition in decision.refused_conditions):
        raise HTTPException(503, "Local installation unavailable")
    if decision.production:
        try:
            InstallationKeyAuthority(store, WindowsCNGInstallationKeyProvider()).signing_reference()
        except (InstallationKeyError, OSError):
            raise HTTPException(503, "Local installation unavailable") from None


def _request(request: Request, response: Response) -> None:
    if request.method == "GET" and request.url.path == PREFIX + "/session/events":
        from app.api.endpoints.webauthn import _require_same_origin_read
        _require_same_origin_read(request)
    else:
        verify_same_origin(request)
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix=PREFIX, tags=["Saved data"], dependencies=[
    Depends(_request), Depends(require_local_installation),
])


def _locked() -> HTTPException:
    return HTTPException(403, "Saved data is locked", headers={"Cache-Control": "no-store"})


def _account_passkey(request: Request):
    return getattr(request.app.state, "account_passkey_authority", None)


def _archive_head(db, account):
    row = db.execute("""SELECT h.canonical_revision, p.policy_revision, a.contribution_revision,
            a.safety_revision,
            (SELECT operation_id FROM managed_deletion_operations WHERE creator_account_id=h.creator_account_id
             AND status!='complete' ORDER BY requested_at DESC LIMIT 1)
        FROM account_heads h LEFT JOIN archive_policies p USING(creator_account_id)
        LEFT JOIN analytics_change_heads a USING(creator_account_id)
        WHERE h.creator_account_id=?""", (account,)).fetchone()
    return tuple(row or ())


def _metrics_marker(state, account):
    from app.analytics.message_analysis.read import MessageAnalysisUnavailable

    scheduler = getattr(state, "analytics_scheduler", None)
    if scheduler is None or scheduler.closed or analytics_source.readiness(account) != "ready":
        return None
    try:
        # Saved metrics require a complete answer. Never wait here for the follower.
        return scheduler.rows.read(account, lambda rows: None if rows.counted_from else rows.heads["metrics"], timeout=0)
    except MessageAnalysisUnavailable:
        return None


@router.get("/session/events")
def saved_session_events(request: Request, store: SQLiteAuthenticationStore = Depends(authentication_store)):
    """Observe only the currently open archive. It has no head until its store is open."""
    from app.api.endpoints.webauthn import AccessEventResponse, access_streams
    from app.persistence.database import LocalSQLite
    token = request.cookies.get(COOKIE, "")
    opened = canonical_store.readiness() == "ready"
    path = transport_manager.canonical_database.path if opened else settings.canonical_database_path
    with store.database.transaction(immediate=False) as connection:
        watched = _access_owner(request, store, connection)

    def read():
        if not _sessions.is_open(token):
            return ("locked",)
        with store.database.transaction(immediate=False) as connection:
            owner = _access_owner(request, store, connection)
            if owner is None or not _sessions.is_open(token, owner):
                return ("locked",)
        if canonical_store.readiness() != "ready":
            return "available", ()
        with transport_manager.canonical_database.read_snapshot() as db:
            head = _archive_head(db, owner.creator_account_id)
        marker = _metrics_marker(request.app.state, owner.creator_account_id)
        return ("available", (*head, marker)) if _sessions.is_open(token, owner) else ("locked",)

    @contextmanager
    def observe(wake):
        scheduler = getattr(request.app.state, "analytics_scheduler", None)
        analytics = scheduler.rows.projections.path if scheduler else settings.analytics_projection_database_path
        with LocalSQLite.observe_path(path, wake), LocalSQLite.observe_path(analytics, wake):
            yield

    observed = SimpleNamespace(observe_commits=observe)
    return AccessEventResponse(access_streams(request.app), read, observed, lambda: None,
        stores=partial(request.app.state.startup_states.listen, watched and watched.creator_account_id))


def start_account_passkey_withdrawals(application) -> None:
    authority = getattr(application.state, "account_passkey_authority", None)
    if authority is not None:
        authority.start(_sessions)


def _access_owner(request, store, connection) -> SavedDataOwner | None:
    authority = _account_passkey(request)
    if authority is None:
        if AccountPasskeyBindings(store).has_retained_authority(connection):
            return None
        return store.saved_data_owner(connection)
    try:
        active = authority.active(connection)
    except (AuthenticationStateError, SignedObjectRejected):
        return None
    return None if active is None else active[0].owner


def _owner(request: Request, store: SQLiteAuthenticationStore) -> SavedDataOwner:
    with store.database.transaction(immediate=False) as connection:
        owner = _access_owner(request, store, connection)
    if owner is None:
        raise _locked()
    return owner


@router.post("/available")
def available(request: Request, store: SQLiteAuthenticationStore = Depends(authentication_store)) -> dict[str, bool]:
    with store.database.transaction(immediate=False) as connection:
        owner = _access_owner(request, store, connection)
        if owner is None:
            return {"available": False}
        result = {"available": True}
        if store.lapsed_account_authority(connection) == "expired":
            result["authorization_expired"] = True
        return result


def pushed_entry(request: Request, store: SQLiteAuthenticationStore) -> dict[str, bool]:
    """The answer of `available` for a stream. Where that request is refused, there is nothing to open."""
    try:
        require_local_installation(store)
    except HTTPException:
        return {"available": False}
    return available(request, store)


@router.post("/login/begin")
def begin(request: Request, store: SQLiteAuthenticationStore = Depends(authentication_store),
          service: WebAuthnService = Depends(webauthn_service)) -> dict[str, object]:
    owner = _owner(request, store)
    if owner.account_passkey_binding is not None:
        return {"windows_hello": True}
    try:
        return service.begin_saved_data(owner)
    except AuthenticationStateError:
        raise _locked() from None


@router.post("/login/finish")
async def finish(request: Request, response: Response, store: SQLiteAuthenticationStore = Depends(authentication_store),
                 service: WebAuthnService = Depends(webauthn_service)) -> dict:
    body = await _validated_finish_body(request, LoginFinishRequest)
    owner = _owner(request, store)
    if owner.account_passkey_binding is not None:
        raise _locked()
    try:
        service.verify_saved_data(owner, body.assertion())
    except (WebAuthnVerificationError, AuthenticationStateError):
        raise _locked() from None
    with store.database.transaction() as connection:
        if _access_owner(request, store, connection) != owner:
            raise _locked()
        lifetime = min(settings.bridge_session_ttl_seconds, 900)
        token, csrf = _sessions.issue(owner, lifetime)
    return _session_cookie(response, token, csrf, lifetime)


def _session_cookie(response: Response, token: str, csrf: str, lifetime: int) -> dict:
    response.set_cookie(COOKIE, token, secure=True, httponly=True, samesite="strict", path=PREFIX)
    return {"csrf_token": csrf, "expires_in": lifetime}


@router.post("/login/windows-hello")
def login_windows_hello(request: Request, response: Response) -> dict:
    authority = _account_passkey(request)
    if authority is None:
        raise _locked()
    lifetime = min(settings.bridge_session_ttl_seconds, 900)
    try:
        authorize = authorize_desktop_passkey(request)
        token, csrf = authority.unlock(_sessions, authorize=authorize, lifetime=lifetime,
                                      generation=request.headers[GENERATION])
    except WindowsHelloRefused as error:
        raise HTTPException(409, error.reason, headers={"Cache-Control": "no-store"}) from None
    except (AdmissionRefused, AuthenticationStateError, SignedObjectRejected, WebAuthnVerificationError):
        raise _locked() from None
    return _session_cookie(response, token, csrf, lifetime)


@contextmanager
def _opened(request: Request, store: SQLiteAuthenticationStore):
    # Hold the installation's authority fence until the canonical read or delete commits.
    with store.database.transaction() as connection:
        owner = _access_owner(request, store, connection)
        token = request.cookies.get(COOKIE, "")
        csrf = request.headers.get("x-csrf-token", "")
        if owner is None or not _sessions.accepts(owner, token, csrf):
            raise _locked()
        yield owner, connection


@contextmanager
def _stored_policy():
    try:
        yield creator_vault._retention()
    except RetentionPolicyError:
        raise HTTPException(409, "The stored retention policy is unavailable") from None


def _enforce_retention(account: str) -> None:
    # After an unfinished removal the readiness check that follows refuses.
    with _stored_policy() as retention:
        retention.enforce_within(account, 1)


@router.post("/view")
def view(request: Request, after: str = Body("", embed=True),
         store: SQLiteAuthenticationStore = Depends(authentication_store)) -> dict:
    with _opened(request, store) as (owner, _):
        account = owner.creator_account_id
        with _stored_policy() as retention, retention.database.transaction(immediate=False) as db:
            # A sweep can take a while, so leave out what it has yet to remove.
            due = due_until(account_kept_days(db, account), retention.now())
            # Every retained message is a deletion target. Only readable archive rows
            # have text here, including an empty string for a message without words.
            rows = db.execute("""
                SELECT m.message_id AS id, m.sent_at,
                    CASE WHEN m.is_deleted=0 AND a.vault_purpose=1 AND p.vault_enabled=1
                         THEN m.text END AS text
                FROM account_messages m
                LEFT JOIN archive_membership a USING(creator_account_id, message_id)
                LEFT JOIN archive_policies p USING(creator_account_id)
                WHERE m.creator_account_id=? AND m.message_id>? AND retention_utc_us(m.sent_at)>?
                ORDER BY m.message_id LIMIT 51
            """, (account, after, due)).fetchall()
            messages = [dict(row) for row in rows[:50]]
            mark_stored_versions(db, account, [m for m in messages if m["text"] is not None], key="id")
            head = _archive_head(db, account)
        from hashlib import sha256
        return {"revision": sha256(repr(head).encode()).hexdigest(), "messages": messages,
                "next": rows[49]["id"] if len(rows) > 50 else None, "deletion_pending": bool(head and head[-1])}


@router.post("/export")
def export(request: Request, store: SQLiteAuthenticationStore = Depends(authentication_store)) -> JSONResponse:
    with _opened(request, store) as (owner, _):
        with _stored_policy() as retention:
            archive = CreatorVaultExporter(retention.database, clock=retention.now).build(owner.creator_account_id)
        return JSONResponse(archive.document(), headers={"Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="creator-vault-export.json"'})


def _delete_saved_messages(request: Request, store: SQLiteAuthenticationStore) -> tuple[str, str]:
    with _opened(request, store) as (owner, _):
        account = owner.creator_account_id
        pending = creator_vault._deletions().outstanding(account)
        operation_id = pending.operation_id if pending else str(uuid4())
        if not pending:
            creator_vault._retention().delete_all(account, provenance=f"creator_delete:{operation_id}")
        from app.analytics.runtime import invalidate_question_sources
        invalidate_question_sources(account)
        return account, operation_id


@router.post("/delete")
async def delete(request: Request, store: SQLiteAuthenticationStore = Depends(authentication_store)) -> dict[str, str]:
    account, operation_id = await transport_manager.canonical_database.writer.run(_delete_saved_messages, request, store)
    # An accepted deletion can finish after the session ends. Reuse the durable retry journal.
    operation = await creator_vault._finish_deletion(account, operation_id, creator_vault._deletions())
    assert operation is not None
    return {"status": operation.status}


@router.post("/results")
def results(request: Request, after: UUID | None = None, store: SQLiteAuthenticationStore = Depends(authentication_store)) -> dict:
    from app.services.saved_results import saved_result_page

    with _opened(request, store) as (owner, _):
        _enforce_retention(owner.creator_account_id)
        require_analytics_account(owner.creator_account_id, runtime=False)
        return saved_result_page(transport_manager.canonical_database, owner, str(after) if after else "")


@router.post("/metrics")
def metrics(request: Request, store: SQLiteAuthenticationStore = Depends(authentication_store)) -> dict:
    from app.analytics.errors import AnalyticsError
    from app.services.insights_service import saved_metrics

    with _opened(request, store) as (owner, _):
        _enforce_retention(owner.creator_account_id)
        require_analytics_account(owner.creator_account_id)
        try:
            document = saved_metrics(owner.creator_account_id)
        except (AnalyticsError, ValueError):
            raise HTTPException(409, "Saved metrics could not be verified") from None
        if document is None:
            raise HTTPException(404, "No saved metrics are available")
        return document


@router.post("/results/{kind}/{identifier}")
def result(request: Request, kind: Literal["Full", "Preview"], identifier: UUID,
           store: SQLiteAuthenticationStore = Depends(authentication_store)) -> dict:
    from app.services.saved_results import saved_result_document

    with _opened(request, store) as (owner, connection):
        _enforce_retention(owner.creator_account_id)
        require_analytics_account(owner.creator_account_id, runtime=False)
        try:
            return saved_result_document(transport_manager.canonical_database, store, connection, owner, str(identifier), kind)
        except ValueError:
            raise HTTPException(404, "This saved result is unavailable") from None


def _delete_saved_message(request: Request, message_id: str, store: SQLiteAuthenticationStore) -> str:
    with _opened(request, store) as (owner, _):
        account = owner.creator_account_id
        with transport_manager.canonical_database.read() as db:
            exists = db.execute("""SELECT 1 FROM account_messages WHERE creator_account_id=?
                                   AND message_id=?""", (account, message_id)).fetchone()
        if not exists:
            raise HTTPException(404, "This saved message is unavailable")
        creator_vault._retention().delete_message(account, message_id)
        from app.analytics.runtime import invalidate_question_sources
        invalidate_question_sources(account)
        return account


@router.post("/messages/delete")
async def delete_message(request: Request, message_id: str = Body(embed=True, min_length=1),
                         store: SQLiteAuthenticationStore = Depends(authentication_store)) -> dict[str, bool]:
    account = await transport_manager.canonical_database.writer.run(_delete_saved_message, request, message_id, store)
    await creator_vault._finish_deletion(account, None, creator_vault._deletions())
    return {"deleted": True}


@router.post("/lock")
def lock(request: Request, response: Response) -> dict[str, bool]:
    from app.provisioning.events import events
    _sessions.close(request.cookies.get(COOKIE, ""))
    events.publish()
    response.delete_cookie(COOKIE, path=PREFIX, secure=True, httponly=True, samesite="strict")
    return {"locked": True}
