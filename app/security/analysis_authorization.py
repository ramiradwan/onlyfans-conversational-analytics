"""Commercial admission for new local analytics processing."""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Literal

from app.persistence import sqlite_api as sqlite3
from app.persistence.auth import (
    AuthenticationStateError,
    AuthorizedAccountBinding,
    SQLiteAuthenticationStore,
)
from app.security.runtime_policy import (
    AnalysisRunContext,
    AuthContext,
    RuntimeAuthorizationDenied,
    RuntimePolicy,
    require_analysis_run,
    require_identity,
    require_role,
)

_ANALYSIS_CAPABILITY = "analysis-run"
_ANALYSIS_ARTIFACT_FAMILY = "analysis-artifact"
_ANALYSIS_MAJOR_VERSION = 3
_CREATOR_REBUILD: ContextVar[RuntimePolicy | None] = ContextVar("creator_rebuild", default=None)

CommercialReadiness = Literal["required", "active", "unavailable"]
AnalysisAdmissionReadiness = Literal["blocked", "admitted"]


@dataclass(frozen=True, slots=True)
class AnalysisReadiness:
    """Closed, nonsecret customer-safe view of commercial analysis readiness."""

    commercial_authority: CommercialReadiness
    analysis_admission: AnalysisAdmissionReadiness


def _denied(message: str) -> RuntimeAuthorizationDenied:
    return RuntimeAuthorizationDenied(message)


def _bound_capability_licenses(
    connection: sqlite3.Connection,
    policy: RuntimePolicy,
) -> list[sqlite3.Row]:
    """Return verified local commercial references bound to this runtime.

    Commercial activation is intentionally evaluated separately from whether the
    locally selected analysis major is currently admissible.  This keeps an
    accepted commercial authority visible as active even when analysis is
    independently blocked by version/capability policy.
    """

    identity_authority = policy.identity_authority
    if identity_authority is None:
        raise _denied("Current identity/account authority is required")
    try:
        return connection.execute(
            """
            SELECT reference_id, licensed_major_version, fallback_major_versions
            FROM capability_license_references
            WHERE organization_id = ?
              AND installation_id = ?
              AND installation_key_id = ?
              AND installation_key_jkt = ?
              AND capability = ?
              AND compatible_artifact_family = ?
            ORDER BY reference_id
            """,
            (
                identity_authority.organization_id,
                identity_authority.installation_id,
                identity_authority.installation_key_id,
                identity_authority.installation_key_jkt,
                _ANALYSIS_CAPABILITY,
                _ANALYSIS_ARTIFACT_FAMILY,
            ),
        ).fetchall()
    except Exception as error:
        raise _denied("CapabilityLicense authority is unavailable") from error


def _allows_analysis_version(license_row: sqlite3.Row) -> bool:
    try:
        fallback = json.loads(str(license_row["fallback_major_versions"]))
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise _denied("CapabilityLicense authority is invalid") from error
    if not isinstance(fallback, list) or any(
        isinstance(value, bool) or not isinstance(value, int) or value < 1
        for value in fallback
    ):
        raise _denied("CapabilityLicense authority is invalid")
    licensed_major = license_row["licensed_major_version"]
    if (
        isinstance(licensed_major, bool)
        or not isinstance(licensed_major, int)
        or licensed_major < 1
    ):
        raise _denied("CapabilityLicense authority is invalid")
    return (
        licensed_major == _ANALYSIS_MAJOR_VERSION
        or _ANALYSIS_MAJOR_VERSION in fallback
    )


def _analysis_context(policy: RuntimePolicy) -> AnalysisRunContext:
    identity = policy.identity_authority
    commercial = policy.commercial_authority
    return AnalysisRunContext(
        organization_id=(
            identity.organization_id if identity is not None else "missing"
        ),
        installation_id=(
            identity.installation_id if identity is not None else "missing"
        ),
        installation_key_id=(
            identity.installation_key_id if identity is not None else "missing"
        ),
        installation_key_jkt=(
            identity.installation_key_jkt if identity is not None else "missing"
        ),
        seat_id=commercial.seat_id if commercial is not None else "missing",
        seat_scope=(
            commercial.seat_scope if commercial is not None else "missing"
        ),
        capability=_ANALYSIS_CAPABILITY,
        selected_major_version=_ANALYSIS_MAJOR_VERSION,
        artifact_family=_ANALYSIS_ARTIFACT_FAMILY,
    )


def require_current_analysis_run(policy: RuntimePolicy) -> None:
    """Require current identity/account and CapabilityLicense authority."""

    require_analysis_run(policy, _analysis_context(policy))


def _current_account_binding(
    store: SQLiteAuthenticationStore,
    connection: sqlite3.Connection,
    identity: AuthContext,
) -> AuthorizedAccountBinding:
    bindings = tuple(
        binding
        for binding in store.authorized_account_bindings(connection=connection)
        if binding.creator_account_id == identity.creator_account_id
        and binding.revoked_at is None
    )
    if len(bindings) != 1:
        raise _denied("Current identity/account authority is required")
    return bindings[0]


def _current_identity_policy(
    store: SQLiteAuthenticationStore,
    connection: sqlite3.Connection,
    identity: AuthContext,
) -> RuntimePolicy:
    if identity.role != "agent":
        raise _denied("Agent authority is required for analysis scheduling")

    binding = _current_account_binding(store, connection, identity)
    try:
        policy = store.build_runtime_policy_from_grants(
            identity,
            tuple(binding.grant_reference_ids),
            connection=connection,
        )
    except (AuthenticationStateError, ValueError) as error:
        raise _denied("Current identity/account authority is required") from error

    authority = policy.identity_authority
    if authority is None or authority.installation_id != binding.installation_id:
        raise _denied("Current identity/account authority is required")
    return policy


def _current_commercial_policy(
    store: SQLiteAuthenticationStore,
    connection: sqlite3.Connection,
    identity: AuthContext,
    licenses: Sequence[sqlite3.Row],
) -> RuntimePolicy:
    """Compose current commercial authority without deciding analysis admission."""

    if not licenses:
        raise _denied("CapabilityLicense authority is required")
    if len(licenses) != 1:
        raise _denied("CapabilityLicense authority is ambiguous")

    binding = _current_account_binding(store, connection, identity)
    try:
        policy = store.build_runtime_policy_with_capability(
            identity,
            tuple(binding.grant_reference_ids),
            str(licenses[0]["reference_id"]),
            connection=connection,
        )
    except (AuthenticationStateError, ValueError) as error:
        raise _denied("CapabilityLicense authority is unavailable") from error
    if not store.runtime_policy_is_current_in(connection, policy, now=store._now()):
        raise _denied("Runtime policy authority is not current")
    return policy


def _current_analysis_policy(
    store: SQLiteAuthenticationStore,
    connection: sqlite3.Connection,
    identity: AuthContext,
    licenses: Sequence[sqlite3.Row],
) -> RuntimePolicy:
    policy = _current_commercial_policy(
        store, connection, identity, [row for row in licenses if _allows_analysis_version(row)]
    )
    require_current_analysis_run(policy)
    return policy


def current_analysis_readiness(
    store: SQLiteAuthenticationStore,
    identity: AuthContext,
) -> AnalysisReadiness:
    """Evaluate commercial activation and analysis admission independently.

    The returned values contain no authority material.  Commercial activation is
    active only after a verified local CapabilityLicense reference can be
    reconstructed for the current account/installation/key.  Licensed-analysis
    admission is then evaluated as a separate predicate for the current Product
    major and artifact family.
    """

    with store.database.read_snapshot() as connection:
        try:
            identity_policy = _current_identity_policy(store, connection, identity)
            licenses = _bound_capability_licenses(connection, identity_policy)
            _current_commercial_policy(store, connection, identity, licenses)
        except RuntimeAuthorizationDenied as error:
            if str(error) == "CapabilityLicense authority is required":
                return AnalysisReadiness("required", "blocked")
            return AnalysisReadiness("unavailable", "blocked")

        try:
            _current_analysis_policy(store, connection, identity, licenses)
        except RuntimeAuthorizationDenied:
            return AnalysisReadiness("active", "blocked")
        return AnalysisReadiness("active", "admitted")


def build_current_analysis_policy(
    store: SQLiteAuthenticationStore,
    identity: AuthContext,
) -> RuntimePolicy:
    """Compose current authority for one account's new analysis work.

    The durable account binding supplies the full current grant tuple. Exactly
    one persisted verified CapabilityLicense must match that tuple's
    installation/key plus the locally selected capability, artifact family,
    and major version. Ambiguity fails closed; no recency rule is used.
    Nothing is kept between calls. An answer holds for the snapshot it read, and
    a later change counts from the next one.
    """

    with store.database.read_snapshot() as connection:
        identity_policy = _current_identity_policy(store, connection, identity)
        licenses = _bound_capability_licenses(connection, identity_policy)
        return _current_analysis_policy(store, connection, identity, licenses)


def creator_rebuild_policy(store: SQLiteAuthenticationStore, session: RuntimePolicy) -> RuntimePolicy:
    """Bind one explicit rebuild to the live creator session and its exact grants."""
    require_role(session, "creator")
    identity = require_identity(session)
    if not session.signed_object_reference_ids:
        raise _denied("Current creator session is required")

    with store.database.read_snapshot() as connection:
        try:
            if store.desktop_lock_state(connection)[1]:
                raise AuthenticationStateError("The desktop is locked")
            identity_policy = store.build_runtime_policy_from_grants(
                identity, session.signed_object_reference_ids, connection=connection)
        except (AuthenticationStateError, ValueError) as error:
            raise _denied("Current identity/account authority is required") from error
        licenses = _bound_capability_licenses(connection, identity_policy)
        admitted = _current_analysis_policy(store, connection, identity, licenses)
        if (set(admitted.signed_object_reference_ids) != set(session.signed_object_reference_ids)
                or session.expires_at is None or admitted.expires_at is None):
            raise _denied("Creator rebuild authority has changed")
        # A queued request may span an unrelated epoch change. Check the original
        # session, expiry and revocation observations against the current epoch,
        # and check them last because the session may expire meanwhile.
        live = replace(session, authorization_epoch=admitted.authorization_epoch)
        if not store.bridge_session_is_current(live, connection=connection):
            raise _denied("Current creator session is required")
    return replace(admitted, expires_at=min(session.expires_at, admitted.expires_at),
                   revocations=tuple(dict.fromkeys((*admitted.revocations, *session.revocations))))


@contextmanager
def creator_rebuild_scope(store: SQLiteAuthenticationStore, session: RuntimePolicy):
    """Make the creator's authority available only within this worker operation."""
    creator_rebuild_policy(store, session)
    token = _CREATOR_REBUILD.set(session)
    try:
        yield
    finally:
        _CREATOR_REBUILD.reset(token)


def require_stored_analysis_run(
    store: SQLiteAuthenticationStore,
    creator_account_id: str,
) -> RuntimePolicy:
    """Require the account's stored authority right before new analysis work.

    A creator's rebuild rests on its own session. Other work rests on the
    account's binding, grants and licence, and needs no connected Agent.
    """

    session = _CREATOR_REBUILD.get()
    if session is None:
        return build_current_analysis_policy(store, AuthContext("local-analysis", creator_account_id, "agent"))
    if require_identity(session).creator_account_id != creator_account_id:
        raise _denied("Creator rebuild authority has changed")
    return creator_rebuild_policy(store, session)
