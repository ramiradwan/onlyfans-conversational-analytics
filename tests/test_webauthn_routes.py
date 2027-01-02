from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import Depends, FastAPI
from starlette.requests import Request
from fastapi.testclient import TestClient

from app.api.activation import require_activated_runtime
from app.api import security as api_security
from app.api.endpoints import webauthn as webauthn_endpoints
from app.api.security import (
    csrf_token,
    get_authenticated_runtime_policy,
    get_runtime_policy,
    webauthn_session_token,
)
from app.core.config import settings
from app.persistence.auth import (
    BridgeSessionIssue,
    InstallationKeyReference,
    InstallationKeyReservation,
    RevocationKey,
    RevocationScopeType,
    SQLiteAuthenticationStore,
    VerifiedGrantReference,
    WebAuthnCredential,
)
from app.security.runtime_policy import AuthContext, RuntimePolicy
from app.security.webauthn import (
    RegistrationAuthority,
    WebAuthnAuthorityDecision,
    WebAuthnAuthorityPort,
    WebAuthnAuthorityResult,
    WebAuthnService,
)

pytestmark = [pytest.mark.ci_tier('fast')]


@pytest.mark.parametrize("path,method,allowed", [
    ("/account", "GET", True),
    ("/account", "POST", False),
    ("/api/v1/desktop/setup", "GET", True),
    ("/api/v1/desktop/setup/events", "GET", True),
    ("/api/v1/desktop/setup/commands", "POST", False),
    ("/api/v1/desktop/setup/operations/one/reconcile", "POST", False),
    ("/api/v1/desktop/setup/operations/one", "GET", False),
    ("/api/v1/desktop/setup", "POST", False),
])
def test_stale_operator_cookie_allows_only_read_only_native_sign_in_projection(monkeypatch, store, path, method, allowed):
    from fastapi import HTTPException
    monkeypatch.setattr(api_security, "build_runtime_policy", store.build_runtime_policy)
    request = Request({"type": "http", "method": method, "path": path,
        "headers": [(b"cookie", (settings.bridge_session_cookie_name + "=stale-other-installation").encode())]})
    if allowed:
        assert api_security.get_runtime_policy(request).identity is None
    else:
        with pytest.raises(HTTPException) as error:
            api_security.get_runtime_policy(request)
        assert error.value.status_code == 401


INSTANT = datetime(2026, 8, 13, 9, 0, tzinfo=timezone.utc)
ORIGIN = "http://bridge.localhost:17871"
RP_ID = "bridge.localhost"
PRINCIPAL_ID = "principal-http"
ACCOUNT_ID = "creator-http"
ISSUER = "https://identity.example"
SUBJECT = "subject-http"
INSTALLATION_ID = "installation-http"
INSTALLATION_KEY_ID = "installation-key-http"
INSTALLATION_KEY_JKT = "installation-thumbprint-http"
CREDENTIAL_BYTES = b"credential-http"
CREDENTIAL_ID = base64.urlsafe_b64encode(CREDENTIAL_BYTES).rstrip(b"=").decode()


@pytest.fixture
def store(tmp_path: Path) -> SQLiteAuthenticationStore:
    return _seeded_store(tmp_path / "auth.sqlite3", INSTANT)


def _seeded_store(path: Path, instant: datetime) -> SQLiteAuthenticationStore:
    authentication_store = SQLiteAuthenticationStore(path, clock=lambda: instant)
    authentication_store.reserve_installation_key(
        InstallationKeyReservation(
            provider_name="test-provider",
            provider_key_name="test-key",
            algorithm="ES256",
            created_at=instant - timedelta(minutes=10),
        )
    )
    authentication_store.activate_installation_key(
        InstallationKeyReference(
            provider_name="test-provider",
            provider_key_name="test-key",
            algorithm="ES256",
            installation_key_id=INSTALLATION_KEY_ID,
            installation_key_jkt=INSTALLATION_KEY_JKT,
            public_key_jwk='{"kty":"EC"}',
            created_at=instant - timedelta(minutes=10),
            activated_at=instant - timedelta(minutes=9),
        )
    )
    for grant_type in (
        "installation_grant",
        "membership_snapshot",
        "creator_account_binding",
    ):
        authentication_store.record_verified_grant(
            VerifiedGrantReference(
                reference_id=f"{grant_type}-http",
                grant_identifier=f"{grant_type}-identifier-http",
                grant_type=grant_type,
                grant_digest=hashlib.sha256(grant_type.encode()).hexdigest(),
                issuer=ISSUER,
                subject=SUBJECT,
                installation_id=INSTALLATION_ID,
                creator_account_id=(
                    ACCOUNT_ID if grant_type == "creator_account_binding" else None
                ),
                valid_from=instant - timedelta(hours=1),
                expires_at=instant + timedelta(hours=1),
                verified_at=instant - timedelta(minutes=5),
                organization_id="organization-http",
                installation_key_id=INSTALLATION_KEY_ID,
                installation_key_jkt=INSTALLATION_KEY_JKT,
                membership_id=(
                    "membership-http" if grant_type == "membership_snapshot" else None
                ),
                allowed_creator_account_ids=(
                    (ACCOUNT_ID,) if grant_type == "membership_snapshot" else None
                ),
                membership_roles=(
                    ("owner",) if grant_type == "membership_snapshot" else None
                ),
            )
        )
    return authentication_store


def _policy(store: SQLiteAuthenticationStore) -> RuntimePolicy:
    return store.build_runtime_policy(
        AuthContext(
            principal_id=PRINCIPAL_ID,
            creator_account_id=ACCOUNT_ID,
            role="creator",
            platform_creator_id="platform-http",
            session_id="bootstrap-session-http",
        )
    )


def _service(store: SQLiteAuthenticationStore) -> WebAuthnService:
    return WebAuthnService(
        store,
        relying_party_id=RP_ID,
        expected_origin=ORIGIN,
        relying_party_name="Local analytics",
        challenge_ttl_seconds=300,
        session_ttl_seconds=3_600,
        clock=lambda: INSTANT,
    )


@pytest.fixture
def label_store(tmp_path):
    from test_continuation_selection import NOW, add_candidate, enroll, finalize_fixture

    store = SQLiteAuthenticationStore(tmp_path / "labels.sqlite3", clock=lambda: NOW)
    enroll(store)
    add_candidate(store, approved=True)
    finalize_fixture(store)
    return store


def _completed_label(store, *, display_name="Creator Example", binding_changes=None,
                     scope_changes=None, malformed=False):
    from test_desktop_browser_tasks import observation

    generation, journey, operation = (str(uuid4()) for _ in range(3))
    browser = observation(SimpleNamespace(task_id=str(uuid4()), journey_id=journey, generation=generation))
    browser.update(creator_account_id="creator-1", creator_display_name=display_name, creator_username="creator_example")
    scope = {"creator_account_id": "creator-1", "association_request_id": "request-1", "browser": browser,
             **(scope_changes or {})}
    key = store.installation_key_reference()
    binding = {"intended_creator_id": "creator-1", "installation_id": "installation-1",
               "installation_key_id": key.installation_key_id, "installation_key_jkt": key.installation_key_jkt,
               "organization_id": "organization-1", **(binding_changes or {})}
    # Display metadata fixture only; registration authority is independently supplied.
    with store.database.transaction() as connection:
        connection.execute("INSERT INTO desktop_setup_journeys (journey_id,created_at) VALUES (?,?)", (journey, 1))
        connection.execute("INSERT INTO desktop_setup_operations "
            "(operation_id,journey_id,action,request_digest,generation,scope_digest,source_revision,"
            "owner_scope_json,state,reason,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (operation, journey, "account.connect", "a" * 64, generation, "b" * 64, 1,
             "{" if malformed else json.dumps(scope), "completed", "account_connected", 1, 2))
        connection.execute("INSERT INTO desktop_browser_ceremonies "
            "(operation_id,hosted_operation_id,binding_json) VALUES (?,?,?)",
            (operation, str(uuid4()), json.dumps(binding)))


@pytest.mark.parametrize("binding_changes,scope_changes", [
    ({"intended_creator_id": "other"}, {}), ({"installation_id": "other"}, {}),
    ({"installation_key_id": "other"}, {}), ({"installation_key_jkt": "other"}, {}),
    ({"organization_id": "other"}, {}), ({}, {"creator_account_id": "other"}),
    ({}, {"association_request_id": "other"}),
])
def test_passkey_label_ignores_completed_operation_in_foreign_scope(label_store, binding_changes, scope_changes):
    from app.onboarding.browser_tasks import saved_creator_label

    _completed_label(label_store, binding_changes=binding_changes, scope_changes=scope_changes)
    assert saved_creator_label(label_store, "creator-1") is None


def test_passkey_label_requires_unique_current_unrevoked_creator(label_store):
    from app.onboarding.browser_tasks import saved_creator_label

    _completed_label(label_store)
    _completed_label(label_store, malformed=True)
    assert saved_creator_label(label_store, "creator-1")["display_name"] == "Creator Example"
    assert saved_creator_label(label_store, "other") is None
    _completed_label(label_store, display_name="Conflicting label")
    assert saved_creator_label(label_store, "creator-1") is None


def test_passkey_label_is_not_exposed_after_binding_revocation(label_store):
    from app.onboarding.browser_tasks import saved_creator_label

    _completed_label(label_store)
    label_store.revoke_authorized_account_binding("creator-1")
    assert saved_creator_label(label_store, "creator-1") is None


def test_registration_uses_verified_display_name_without_changing_stable_identity(label_store, monkeypatch):
    from app.security.webauthn import configured_webauthn_service
    from test_continuation_selection import NOW

    _completed_label(label_store)
    monkeypatch.setattr(settings, "bridge_origin", ORIGIN)
    authority = RegistrationAuthority(
        principal_id=PRINCIPAL_ID, external_issuer=ISSUER, external_subject=SUBJECT,
        installation_id="installation-1", creator_account_id="creator-1", grant_reference_ids=("fixture-authority",),
    )
    baseline = configured_webauthn_service(label_store, clock=lambda: NOW).begin_registration(authority)
    labeled = webauthn_endpoints.webauthn_service(label_store).begin_registration(authority)
    assert labeled["user"]["displayName"] == "Conversation Analytics — Creator Example"
    assert labeled["user"]["id"] == baseline["user"]["id"]
    assert labeled["user"]["name"] == "Creator Example"
    assert labeled["rp"]["id"] == baseline["rp"]["id"] == RP_ID
    assert labeled["authenticatorSelection"] == baseline["authenticatorSelection"]


def _application(
    *,
    policy: RuntimePolicy | Callable[[], RuntimePolicy] | None = None,
    authority_port: object | None = None,
    service: WebAuthnService | None = None,
) -> FastAPI:
    application = FastAPI()
    application.include_router(webauthn_endpoints.router)
    application.dependency_overrides[require_activated_runtime] = lambda: None
    if policy is not None:
        application.dependency_overrides[get_runtime_policy] = (
            policy if callable(policy) else lambda: policy
        )
    if authority_port is not None:
        application.dependency_overrides[
            webauthn_endpoints.webauthn_authority_port
        ] = lambda: authority_port
    if service is not None:
        application.dependency_overrides[webauthn_endpoints.webauthn_service] = (
            lambda: service
        )
    return application


class _RefusingPort:
    def __init__(self, result: WebAuthnAuthorityResult) -> None:
        self._decision = WebAuthnAuthorityDecision(result)

    def registration_authority(
        self, policy: RuntimePolicy
    ) -> WebAuthnAuthorityDecision:
        return self._decision

    def session_authority(self, policy: RuntimePolicy) -> WebAuthnAuthorityDecision:
        return self._decision


class _AuthorizedRegistrationPort:
    def registration_authority(
        self, policy: RuntimePolicy, *, connection=None
    ) -> WebAuthnAuthorityDecision:
        return WebAuthnAuthorityDecision(
            WebAuthnAuthorityResult.AUTHORIZED,
            RegistrationAuthority(
                principal_id=PRINCIPAL_ID,
                external_issuer=ISSUER,
                external_subject=SUBJECT,
                installation_id=INSTALLATION_ID,
                creator_account_id=ACCOUNT_ID,
                grant_reference_ids=("installation_grant-http", "membership_snapshot-http", "creator_account_binding-http"),
            ),
        )

    def session_authority(self, policy: RuntimePolicy) -> WebAuthnAuthorityDecision:
        return WebAuthnAuthorityDecision(WebAuthnAuthorityResult.CREDENTIAL_MISSING)


def _finish_body(*, login: bool) -> dict[str, object]:
    response = (
        {
            "clientDataJSON": "placeholder",
            "authenticatorData": "placeholder",
            "signature": "placeholder",
            "userHandle": None,
        }
        if login
        else {
            "clientDataJSON": "placeholder",
            "attestationObject": "placeholder",
        }
    )
    return {
        "id": "placeholder",
        "rawId": "placeholder",
        "type": "public-key",
        "response": response,
    }


def test_login_begin_succeeds_without_a_bridge_session_cookie_with_real_authority_port(
    monkeypatch: pytest.MonkeyPatch,
    store: SQLiteAuthenticationStore,
) -> None:
    monkeypatch.setattr(settings, "websocket_auth_mode", "local_session")
    monkeypatch.setattr(api_security, "build_runtime_policy", store.build_runtime_policy)
    _register_public_key(store, ec.generate_private_key(ec.SECP256R1()))
    with TestClient(
        _application(
            authority_port=WebAuthnAuthorityPort(store, clock=lambda: INSTANT),
            service=_service(store),
        ),
        base_url=ORIGIN,
    ) as client:
        response = client.post(
            "/api/v1/webauthn/login/begin",
            headers={"Origin": ORIGIN},
        )

    assert response.status_code == 200
    assert response.json()["challenge"]


def test_registration_begin_succeeds_without_a_bridge_session_cookie(
    monkeypatch: pytest.MonkeyPatch,
    store: SQLiteAuthenticationStore,
) -> None:
    monkeypatch.setattr(settings, "websocket_auth_mode", "local_session")
    monkeypatch.setattr(settings, "auth_database_path", store.database.path)
    monkeypatch.setattr(api_security, "build_runtime_policy", store.build_runtime_policy)
    application = _application(
        authority_port=WebAuthnAuthorityPort(store, clock=lambda: INSTANT),
        service=_service(store),
    )

    with TestClient(application, base_url=ORIGIN) as client:
        assert settings.bridge_session_cookie_name not in client.cookies
        response = client.post(
            "/api/v1/webauthn/registration/begin",
            headers={"Origin": ORIGIN},
        )

    assert response.status_code == 200
    assert response.json()["challenge"]


def test_login_finish_without_a_prior_session_mints_grant_authority_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    instant = datetime.now(timezone.utc)
    store = _seeded_store(tmp_path / "webauthn-login.sqlite3", instant)
    monkeypatch.setattr(settings, "websocket_auth_mode", "local_session")
    monkeypatch.setattr(settings, "auth_database_path", store.database.path)
    monkeypatch.setattr(settings, "local_principal_id", "configured-principal")
    monkeypatch.setattr(settings, "local_bridge_role", "operator")
    monkeypatch.setattr(api_security, "build_runtime_policy", store.build_runtime_policy)
    private_key = ec.generate_private_key(ec.SECP256R1())
    _register_public_key(store, private_key)
    application = _application()

    @application.get("/test/session-identity")
    def session_identity(
        policy: RuntimePolicy = Depends(get_authenticated_runtime_policy),
    ) -> dict[str, str | None]:
        assert policy.identity is not None
        return {
            "principal_id": policy.identity.principal_id,
            "creator_account_id": policy.identity.creator_account_id,
            "role": policy.identity.role,
            "platform_creator_id": policy.identity.platform_creator_id,
        }

    with TestClient(application, base_url=ORIGIN) as client:
        assert settings.bridge_session_cookie_name not in client.cookies
        begun = client.post(
            "/api/v1/webauthn/login/begin", headers={"Origin": ORIGIN}
        )
        finished = client.post(
            "/api/v1/webauthn/login/finish",
            json=_authentication_payload(private_key, begun.json()["challenge"]),
            headers={"Origin": ORIGIN},
        )
        session_cookie = finished.cookies[settings.bridge_session_cookie_name]
        authenticated = client.get(
            "/test/session-identity",
            headers={
                "Cookie": f"{settings.bridge_session_cookie_name}={session_cookie}"
            },
        )
        session_state = client.get("/api/v1/webauthn/session-state", headers={
            "Cookie": f"{settings.bridge_session_cookie_name}={session_cookie}", "Sec-Fetch-Site": "same-origin"})
        assert session_state.status_code == 200
        assert session_state.json()["enrolled"] is True and session_state.json()["authenticated"] is True
        assert set(session_state.json()) == {"enrolled", "authenticated", "csrf_token"}
        assert session_state.headers["cache-control"] == "no-store"
        denied_state = client.get("/api/v1/webauthn/session-state", headers={
            "Cookie": f"{settings.bridge_session_cookie_name}={session_cookie}", "Sec-Fetch-Site": "cross-site"})
        assert denied_state.status_code == 403 and "csrf_token" not in denied_state.json()
        reauthentication = client.post(
            "/api/v1/webauthn/login/begin",
            headers={
                "Cookie": f"{settings.bridge_session_cookie_name}={session_cookie}",
                "Origin": ORIGIN,
                "X-CSRF-Token": session_state.json()["csrf_token"],
            },
        )
        with store.database.read() as connection:
            session_id = connection.execute(
                "SELECT session_id FROM bridge_sessions"
            ).fetchone()["session_id"]
        store.revoke(
            RevocationKey(RevocationScopeType.BRIDGE_SESSION, session_id),
            reason="test revocation",
        )
        revoked = client.get(
            "/test/session-identity",
            headers={
                "Cookie": f"{settings.bridge_session_cookie_name}={session_cookie}"
            },
        )
        recovery = client.post(
            "/api/v1/webauthn/login/begin",
            headers={
                "Cookie": f"{settings.bridge_session_cookie_name}={session_cookie}",
                "Origin": ORIGIN,
            },
        )

    assert begun.status_code == 200
    assert finished.status_code == 200
    assert authenticated.status_code == 200
    assert revoked.status_code == 401
    assert revoked.json() == {"detail": "Authenticated session is invalid"}
    assert recovery.status_code == 200
    assert recovery.json()["challenge"]
    assert reauthentication.status_code == 200
    assert authenticated.json() == {
        "principal_id": PRINCIPAL_ID,
        "creator_account_id": ACCOUNT_ID,
        "role": "creator",
        "platform_creator_id": None,
    }


NEW_START = """
import json, sys
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.api.activation import require_activated_runtime
from app.api.endpoints import webauthn
from app.core.config import settings

application = FastAPI()
application.include_router(webauthn.router)
application.dependency_overrides[require_activated_runtime] = lambda: None
with TestClient(application, base_url=sys.argv[1]) as client:
    print(json.dumps(client.get("/api/v1/webauthn/session-state", headers={
        "Cookie": settings.bridge_session_cookie_name + "=" + sys.stdin.read(),
        "Sec-Fetch-Site": "same-origin"}).json()))
"""


@pytest.mark.parametrize("secret", ["kept", "changed"])
def test_a_new_start_of_the_program_keeps_her_signed_in(tmp_path, secret):
    """Nothing of the sign-in is only in memory: the store holds it, and the secret is in the settings file."""
    store = _seeded_store(tmp_path / "auth.sqlite3", datetime.now(timezone.utc))
    _register_public_key(store, ec.generate_private_key(ec.SECP256R1()))
    session = store.issue_bridge_session(BridgeSessionIssue(
        CREDENTIAL_ID, PRINCIPAL_ID, ACCOUNT_ID, "creator", datetime.now(timezone.utc) + timedelta(minutes=50),
        ("installation_grant-http", "membership_snapshot-http", "creator_account_binding-http")))
    environment = os.environ | {
        "AUTH_DATABASE_PATH": str(store.database.path),
        "WEBSOCKET_AUTH_MODE": "local_session", "LOCAL_PRINCIPAL_ID": "configured-principal",
        "LOCAL_SESSION_BOOTSTRAP_TOKEN": "a-bootstrap-token-of-this-test-alone",
        "SECURITY_SIGNING_SECRET": settings.security_signing_secret.get_secret_value() if secret == "kept" else "x" * 40}
    started = subprocess.run([sys.executable, "-c", NEW_START, ORIGIN], cwd=Path(__file__).resolve().parents[1],
                             input=webauthn_session_token(session.policy.identity, session.session_value),
                             env=environment, capture_output=True, text=True, check=True, timeout=60)
    state = json.loads(started.stdout.splitlines()[-1])
    assert (state["enrolled"], state["authenticated"]) == (True, secret == "kept")


def test_identity_carrying_webauthn_request_rejects_wrong_csrf_value(
    store: SQLiteAuthenticationStore,
) -> None:
    application = _application(
        policy=_policy(store),
        authority_port=_AuthorizedRegistrationPort(),
        service=_service(store),
    )

    with TestClient(application, base_url=ORIGIN) as client:
        for path in ("registration/begin", "login/windows-hello", "login/initial"):
            response = client.post(
                f"/api/v1/webauthn/{path}",
                headers={"Origin": ORIGIN, "X-CSRF-Token": "wrong"},
            )
            assert response.status_code == 403, path
            assert response.json() == {"detail": "CSRF token is invalid"}, path


def test_port_refusal_is_non_successful_and_issues_no_session(
    store: SQLiteAuthenticationStore,
) -> None:
    policy = _policy(store)
    application = _application(
        policy=lambda: _policy(store),
        authority_port=_RefusingPort(WebAuthnAuthorityResult.REQUIRED_GRANT_REVOKED),
        service=_service(store),
    )
    with TestClient(application, base_url=ORIGIN) as client:
        response = client.post(
            "/api/v1/webauthn/login/finish",
            json=_finish_body(login=True),
            headers={"X-CSRF-Token": csrf_token(policy)},
        )

    with store.database.read() as connection:
        session_count = connection.execute(
            "SELECT COUNT(*) FROM bridge_sessions"
        ).fetchone()[0]
    assert response.status_code == 403
    assert session_count == 0
    assert "set-cookie" not in response.headers


def test_registration_routes_complete_one_http_ceremony(
    store: SQLiteAuthenticationStore,
) -> None:
    policy = _policy(store)
    private_key = ec.generate_private_key(ec.SECP256R1())
    application = _application(
        policy=lambda: _policy(store),
        authority_port=WebAuthnAuthorityPort(store, clock=lambda: INSTANT),
        service=_service(store),
    )
    headers = {"X-CSRF-Token": csrf_token(policy)}
    with TestClient(application, base_url=ORIGIN) as client:
        begun = client.post(
            "/api/v1/webauthn/registration/begin", headers=headers
        )
        finished = client.post(
            "/api/v1/webauthn/registration/finish",
            json=_registration_payload(private_key, begun.json()["challenge"]),
            headers={**headers, "Cookie": "__Host-first_enrollment=" + begun.cookies["__Host-first_enrollment"]},
        )

    assert begun.status_code == 200
    assert begun.headers["cache-control"] == "no-store"
    assert finished.status_code == 200
    assert finished.json()["status"] == "registered"
    assert finished.json()["profile"] == "local-first-enrollment-result.v1"
    assert len(finished.json()["csrf_token"]) == 43
    assert settings.bridge_session_cookie_name in finished.cookies
    with store.database.read() as connection:
        assert connection.execute("SELECT count(*) FROM bridge_sessions").fetchone()[0] == 1
    assert store.webauthn_credential(CREDENTIAL_ID, principal_id=PRINCIPAL_ID)


def test_consumed_http_login_challenge_cannot_be_replayed(
    store: SQLiteAuthenticationStore,
) -> None:
    private_key = ec.generate_private_key(ec.SECP256R1())
    _register_public_key(store, private_key)
    policy = _policy(store)
    application = _application(
        policy=lambda: _policy(store),
        authority_port=WebAuthnAuthorityPort(store, clock=lambda: INSTANT),
        service=_service(store),
    )
    headers = {"X-CSRF-Token": csrf_token(policy)}
    with TestClient(application, base_url=ORIGIN) as client:
        begun = client.post("/api/v1/webauthn/login/begin", headers=headers)
        assertion = _authentication_payload(private_key, begun.json()["challenge"])
        first = client.post(
            "/api/v1/webauthn/login/finish", json=assertion, headers=headers
        )
        replay = client.post(
            "/api/v1/webauthn/login/finish", json=assertion, headers=headers
        )

    with store.database.read() as connection:
        session_count = connection.execute(
            "SELECT COUNT(*) FROM bridge_sessions"
        ).fetchone()[0]
    assert begun.status_code == 200
    assert first.status_code == 200
    assert first.json()["csrf_token"]
    assert settings.bridge_session_cookie_name in first.headers["set-cookie"]
    assert "HttpOnly" in first.headers["set-cookie"]
    assert "Secure" in first.headers["set-cookie"]
    assert "SameSite=strict" in first.headers["set-cookie"]
    assert replay.status_code == 400
    assert replay.json() == {"detail": "WebAuthn ceremony could not be completed"}
    assert "challenge is invalid" not in replay.text
    assert session_count == 1


@pytest.mark.parametrize(
    "result",
    [
        result
        for result in WebAuthnAuthorityResult
        if result is not WebAuthnAuthorityResult.AUTHORIZED
    ],
)
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/v1/webauthn/registration/begin", None),
        ("/api/v1/webauthn/registration/finish", _finish_body(login=False)),
        ("/api/v1/webauthn/login/begin", None),
        ("/api/v1/webauthn/login/finish", _finish_body(login=True)),
    ],
)
def test_internal_authority_result_identifier_never_appears_in_response_body(
    store: SQLiteAuthenticationStore,
    result: WebAuthnAuthorityResult,
    path: str,
    body: dict[str, object] | None,
) -> None:
    policy = _policy(store)
    application = _application(
        policy=policy,
        authority_port=_RefusingPort(result),
        service=_service(store),
    )
    with TestClient(application, base_url=ORIGIN) as client:
        response = client.post(
            path,
            json=body,
            headers={"X-CSRF-Token": csrf_token(policy)},
        )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "WebAuthn is not available for this session"
    }
    assert result.value not in response.text


@pytest.mark.parametrize(
    ("login", "field_path", "maximum"),
    [
        (False, ("id",), 2_048),
        (False, ("rawId",), 2_048),
        (False, ("response", "clientDataJSON"), 100_000),
        (False, ("response", "attestationObject"), 100_000),
        (True, ("id",), 2_048),
        (True, ("rawId",), 2_048),
        (True, ("response", "clientDataJSON"), 100_000),
        (True, ("response", "authenticatorData"), 100_000),
        (True, ("response", "signature"), 100_000),
        (True, ("response", "userHandle"), 100_000),
    ],
)
def test_invalid_webauthn_proof_is_not_echoed_by_request_validation(
    store: SQLiteAuthenticationStore,
    login: bool,
    field_path: tuple[str, ...],
    maximum: int,
) -> None:
    policy = _policy(store)
    marker = "proof-must-not-leak-" + "x" * maximum
    body = _finish_body(login=login)
    target = body
    for key in field_path[:-1]:
        child = target[key]
        assert isinstance(child, dict)
        target = child
    target[field_path[-1]] = marker
    application = _application(
        policy=policy,
        authority_port=_RefusingPort(WebAuthnAuthorityResult.REQUIRED_GRANT_REVOKED),
        service=_service(store),
    )

    with TestClient(application, base_url=ORIGIN) as client:
        response = client.post(
            (
                "/api/v1/webauthn/login/finish"
                if login
                else "/api/v1/webauthn/registration/finish"
            ),
            json=body,
            headers={"X-CSRF-Token": csrf_token(policy)},
        )

    assert response.status_code == 422
    assert response.json() == {"detail": "WebAuthn request is invalid"}
    assert response.headers["cache-control"] == "no-store"
    assert marker not in response.text


def _register_public_key(
    store: SQLiteAuthenticationStore,
    private_key: ec.EllipticCurvePrivateKey,
) -> None:
    store.register_webauthn_credential(
        WebAuthnCredential(
            credential_id=CREDENTIAL_ID,
            principal_id=PRINCIPAL_ID,
            external_issuer=ISSUER,
            external_subject=SUBJECT,
            installation_id=INSTALLATION_ID,
            public_key=private_key.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            ),
            signature_count=0,
            enrolled_at=INSTANT - timedelta(minutes=1),
        )
    )


@pytest.mark.parametrize("legacy_credential", [False, True])
def test_account_passkey_release_disables_localhost_enrollment_and_login_before_native_binding(
    store: SQLiteAuthenticationStore, legacy_credential: bool,
) -> None:
    if legacy_credential:
        _register_public_key(store, ec.generate_private_key(ec.SECP256R1()))
    policy = _policy(store)
    application = _application(
        policy=lambda: policy,
        authority_port=WebAuthnAuthorityPort(store, clock=lambda: INSTANT),
        service=_service(store),
    )
    application.state.account_passkey_authority = SimpleNamespace(requires_native=lambda _credential: False)
    headers = {"X-CSRF-Token": csrf_token(policy)}
    with TestClient(application, base_url=ORIGIN) as browser:
        base = "/api/v1/webauthn"
        state = browser.get(base + "/session-state").json()
        assert state["native_required"] is True and not state["enrolled"] and not state["authenticated"]
        for path in ("/registration/begin", "/registration/finish", "/login/begin", "/login/finish"):
            response = browser.post(base + path, json={}, headers=headers)
            assert response.status_code == 403
            assert "set-cookie" not in response.headers
    with store.database.read() as connection:
        assert connection.execute("SELECT count(*) FROM auth_challenges").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM bridge_sessions").fetchone()[0] == 0


def _registration_payload(
    private_key: ec.EllipticCurvePrivateKey,
    challenge: str,
    *,
    credential_bytes: bytes = CREDENTIAL_BYTES,
) -> dict[str, object]:
    public_numbers = private_key.public_key().public_numbers()
    cose_key = {
        1: 2,
        3: -7,
        -1: 1,
        -2: public_numbers.x.to_bytes(32, "big"),
        -3: public_numbers.y.to_bytes(32, "big"),
    }
    authenticator_data = b"".join(
        (
            hashlib.sha256(RP_ID.encode()).digest(),
            b"\x45",
            (0).to_bytes(4, "big"),
            bytes(16),
            len(credential_bytes).to_bytes(2, "big"),
            credential_bytes,
            _cbor(cose_key),
        )
    )
    attestation = _cbor(
        {"fmt": "none", "authData": authenticator_data, "attStmt": {}}
    )
    return {
        "id": _encode(credential_bytes),
        "rawId": _encode(credential_bytes),
        "type": "public-key",
        "response": {
            "clientDataJSON": _client_data("webauthn.create", challenge),
            "attestationObject": _encode(attestation),
        },
    }


def _authentication_payload(
    private_key: ec.EllipticCurvePrivateKey,
    challenge: str,
    *, counter: int = 1,
) -> dict[str, object]:
    encoded_client_data = _client_data("webauthn.get", challenge)
    raw_client_data = _decode(encoded_client_data)
    authenticator_data = b"".join(
        (
            hashlib.sha256(RP_ID.encode()).digest(),
            b"\x05",
            counter.to_bytes(4, "big"),
        )
    )
    signature = private_key.sign(
        authenticator_data + hashlib.sha256(raw_client_data).digest(),
        ec.ECDSA(hashes.SHA256()),
    )
    return {
        "id": CREDENTIAL_ID,
        "rawId": CREDENTIAL_ID,
        "type": "public-key",
        "response": {
            "clientDataJSON": encoded_client_data,
            "authenticatorData": _encode(authenticator_data),
            "signature": _encode(signature),
            "userHandle": _encode(hashlib.sha256(PRINCIPAL_ID.encode()).digest()),
        },
    }


def _client_data(kind: str, challenge: str) -> str:
    return _encode(
        json.dumps(
            {
                "type": kind,
                "challenge": challenge,
                "origin": ORIGIN,
                "crossOrigin": False,
            },
            separators=(",", ":"),
        ).encode()
    )


def _cbor(value: object) -> bytes:
    if isinstance(value, int):
        return _cbor_head(0, value) if value >= 0 else _cbor_head(1, -1 - value)
    if isinstance(value, bytes):
        return _cbor_head(2, len(value)) + value
    if isinstance(value, str):
        encoded = value.encode()
        return _cbor_head(3, len(encoded)) + encoded
    if isinstance(value, dict):
        return _cbor_head(5, len(value)) + b"".join(
            _cbor(key) + _cbor(item) for key, item in value.items()
        )
    raise TypeError(f"unsupported CBOR test value: {type(value)!r}")


def _cbor_head(major: int, argument: int) -> bytes:
    if argument < 24:
        return bytes([(major << 5) | argument])
    if argument < 256:
        return bytes([(major << 5) | 24, argument])
    if argument < 65_536:
        return bytes([(major << 5) | 25]) + argument.to_bytes(2, "big")
    return bytes([(major << 5) | 26]) + argument.to_bytes(4, "big")


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def test_second_registration_is_refused_and_original_passkey_still_signs_in(
    store: SQLiteAuthenticationStore,
) -> None:
    private_key = ec.generate_private_key(ec.SECP256R1())
    application = _application(
        policy=lambda: _policy(store),
        authority_port=WebAuthnAuthorityPort(store, clock=lambda: INSTANT),
        service=_service(store),
    )
    headers = {"X-CSRF-Token": csrf_token(_policy(store))}
    with TestClient(application, base_url=ORIGIN) as client:
        first = client.post("/api/v1/webauthn/registration/begin", headers=headers)
        pending = client.post("/api/v1/webauthn/registration/begin", headers=headers)
        assert first.status_code == pending.status_code == 200
        assert "excludeCredentials" not in first.json()
        finished = client.post("/api/v1/webauthn/registration/finish",
            headers={**headers, "Cookie": "__Host-first_enrollment=" + first.cookies["__Host-first_enrollment"]},
            json=_registration_payload(private_key, first.json()["challenge"]))
        assert finished.status_code == 200
        for route, body in [
            ("begin", None),
            ("finish", _registration_payload(private_key, pending.json()["challenge"])),
        ]:
            refused = client.post(f"/api/v1/webauthn/registration/{route}", headers=headers, **({"json": body} if body else {}))
            assert refused.status_code == 403
            assert refused.json() == {"detail": "WebAuthn is not available for this session"}
            assert "set-cookie" not in refused.headers
        login = client.post("/api/v1/webauthn/login/begin", headers=headers)
        assert login.status_code == 200
        signed_in = client.post("/api/v1/webauthn/login/finish", headers=headers,
            json=_authentication_payload(private_key, login.json()["challenge"]))
        assert signed_in.status_code == 200
        assert settings.bridge_session_cookie_name in signed_in.cookies
    with store.database.read() as connection:
        assert connection.execute("SELECT COUNT(*) FROM webauthn_credentials WHERE revoked_at IS NULL").fetchone()[0] == 1


def test_registration_finish_maps_atomic_duplicate_refusal_to_generic_400(
    store: SQLiteAuthenticationStore,
) -> None:
    # Both requests obtained authority before either finish committed.
    application = _application(
        policy=lambda: _policy(store), authority_port=_AuthorizedRegistrationPort(),
        service=_service(store),
    )
    headers = {"X-CSRF-Token": csrf_token(_policy(store))}
    with TestClient(application, base_url=ORIGIN) as client:
        pending = [client.post("/api/v1/webauthn/registration/begin", headers=headers) for _ in range(2)]
        assert all(response.status_code == 200 for response in pending)
        first = client.post("/api/v1/webauthn/registration/finish",
            headers={**headers, "Cookie": "__Host-first_enrollment=" + pending[0].cookies["__Host-first_enrollment"]},
            json=_registration_payload(ec.generate_private_key(ec.SECP256R1()), pending[0].json()["challenge"]))
        assert first.status_code == 200
        second = client.post("/api/v1/webauthn/registration/finish",
            headers={**headers, "Cookie": "__Host-first_enrollment=" + pending[1].cookies["__Host-first_enrollment"]},
            json=_registration_payload(ec.generate_private_key(ec.SECP256R1()), pending[1].json()["challenge"], credential_bytes=b"second-synthetic-credential"))
        assert second.status_code == 400
        assert second.json() == {"detail": "WebAuthn ceremony could not be completed"}
        assert "set-cookie" not in second.headers
    with store.database.read() as connection:
        rows = connection.execute("SELECT credential_id FROM webauthn_credentials WHERE revoked_at IS NULL").fetchall()
        assert [row["credential_id"] for row in rows] == [CREDENTIAL_ID]
