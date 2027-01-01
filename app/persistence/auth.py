"""Typed durable storage for local authentication authority."""

from __future__ import annotations

from app.persistence.catchup_events import capture_authority_change

import hashlib
import json
import re
import secrets
from contextlib import contextmanager, nullcontext
from app.persistence import sqlite_api as sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, Literal, Protocol
from uuid import UUID, uuid4

from app.persistence.database import AuthSQLite, held_answers
from app.persistence.migrations import MigrationRunner
from app.security.grant_types import (
    ACCOUNT_AUTHORITY_GRANT_TYPES,
    AGENT_PAIRING_GRANT_TYPES,
    ANCHORED_RENEWAL_GRANT_TYPES,
    CREATOR_ACCOUNT_BINDING,
    INSTALLATION_GRANT,
    LICENSE_ENTITLEMENT,
    MAX_GRANT_CHARACTERS,
    MEMBERSHIP_SNAPSHOT,
    VerifiedGrantDenial,
)
from app.security.runtime_policy import (
    AuthContext,
    AuthorizationEpoch,
    CapabilityLicenseAuthority,
    IdentityAccountAuthority,
    RevocationObservation,
    RuntimePolicy,
    StaleRuntimePolicyError,
)


class TicketPurpose(str, Enum):
    BRIDGE_WEBSOCKET = "bridge-websocket"
    AGENT_WEBSOCKET = "agent-websocket"
    AGENT_CONFIG = "agent-config"


class RevocationScopeType(str, Enum):
    PRINCIPAL = "principal"
    CREATOR_ACCOUNT = "creator_account"
    WEBAUTHN_CREDENTIAL = "webauthn_credential"
    AGENT_PAIRING = "agent_pairing"
    BRIDGE_SESSION = "bridge_session"
    VERIFIED_GRANT = "verified_grant"
    INSTALLATION = "installation"


class ProvisioningCandidateState(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    CANCELLED = "cancelled"


class ClaimSubmissionState(str, Enum):
    SUBMITTED = "submitted"
    CONSUMED = "consumed"
    REFUSED = "refused"


OnboardingMilestone = Literal[
    "installed",
    "enrolled",
    "account-bound",
    "first-capture-ready",
]

_ONBOARDING_MILESTONES = frozenset(
    {"installed", "enrolled", "account-bound", "first-capture-ready"}
)


@dataclass(frozen=True, slots=True)
class RevocationKey:
    scope_type: RevocationScopeType
    scope_id: str

    def __post_init__(self) -> None:
        if not self.scope_id:
            raise ValueError("revocation scope_id must not be empty")


@dataclass(frozen=True, slots=True)
class VerifiedGrantReference:
    reference_id: str
    grant_identifier: str
    grant_type: str
    grant_digest: str
    issuer: str
    subject: str
    installation_id: str
    creator_account_id: str | None
    valid_from: datetime
    expires_at: datetime
    verified_at: datetime
    organization_id: str | None = None
    installation_key_id: str | None = None
    installation_key_jkt: str | None = None
    membership_id: str | None = None
    approval_id: str | None = None
    approval_revision: int | None = None
    entitlement_id: str | None = None
    product_id: str | None = None
    allowed_creator_account_ids: tuple[str, ...] | None = None
    membership_roles: tuple[str, ...] | None = None
    # The exact verified compact JWS. Companion pairing binds a Noise session to
    # these bytes, so they are retained as secret data: never rendered, logged,
    # exported, or carried into exception text. References recorded before
    # retention existed hold None and cannot pair until refreshed.
    # Equality uses the verified digest; diagnostic field comparisons must not
    # expand the secret bytes either.
    compact_jws: str | None = field(default=None, repr=False, compare=False)


def _anchor_identity(grant: VerifiedGrantReference) -> tuple[object, ...]:
    return (
        grant.organization_id, grant.installation_id, grant.installation_key_id,
        grant.installation_key_jkt, grant.issuer, grant.subject,
    )


def installation_anchor(
    grant: VerifiedGrantReference,
    references: Iterable[VerifiedGrantReference],
    now: datetime,
) -> VerifiedGrantReference | None:
    """Return the usable installation grant a binding or membership renews on.

    ``references`` must already exclude revoked references. The anchor shares
    the grant's organization, installation, installation key and external
    principal, and is current or graced at ``now``.
    """
    identity = _anchor_identity(grant)
    if grant.grant_type not in ANCHORED_RENEWAL_GRANT_TYPES or not all(identity):
        return None
    usable = [
        candidate for candidate in references
        if candidate.grant_type == INSTALLATION_GRANT
        and _anchor_identity(candidate) == identity
        and candidate.valid_from <= now < candidate.expires_at
    ]
    return max(usable, key=lambda candidate: candidate.expires_at, default=None)


def refresh_window_open(
    grant: VerifiedGrantReference,
    references: Iterable[VerifiedGrantReference],
    now: datetime,
) -> bool:
    """Whether a refresh of ``grant`` may be attempted or committed at ``now``.

    A grant is refreshable while current or graced. A lapsed creator binding or
    membership snapshot stays refreshable while its installation anchor is usable.
    """
    if not grant.valid_from <= now:
        return False
    return now < grant.expires_at or installation_anchor(grant, references, now) is not None


@dataclass(frozen=True, slots=True)
class VerifiedCapabilityLicenseReference:
    """Durable verified commercial authority, separate from ADR-0010 grants."""

    reference_id: str
    license_id: str
    issuance_id: str
    object_digest: str
    compact_jws: str = field(repr=False, compare=False)
    subject: str
    organization_id: str
    installation_id: str
    installation_key_id: str
    installation_key_jkt: str
    seat_id: str
    seat_scope: str
    capability: str
    licensed_major_version: int
    compatible_artifact_family: str
    update_rights: bool
    fallback_major_versions: tuple[int, ...]
    signer_kid: str
    verified_at: datetime
    verification_source: Literal["production", "development", "conformance"]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "fallback_major_versions", tuple(self.fallback_major_versions)
        )


@dataclass(frozen=True, slots=True)
class AuthorizedAccountBinding:
    """One creator account this installation has durably authorized.

    A verified grant reference records what the hosted control plane signed.
    This record states that local finalization accepted the account, and it
    retains the provenance of the grant tuple the acceptance rested on:
    `grant_bundle_sha256` digests the whole tuple and `grant_reference_ids`
    names its members. Eligibility is not stored; it is resolved from this
    record and current grant state.
    """

    creator_account_id: str
    installation_id: str
    platform_creator_id: str
    association_request_id: str
    grant_bundle_sha256: str
    authorized_at: datetime
    grant_reference_ids: tuple[str, ...]
    revoked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class WebAuthnCredential:
    credential_id: str
    principal_id: str
    external_issuer: str
    external_subject: str
    installation_id: str
    public_key: bytes
    signature_count: int
    enrolled_at: datetime


@dataclass(frozen=True, slots=True)
class AgentPairing:
    pairing_id: str
    key_id: str
    principal_id: str
    creator_account_id: str
    agent_installation_id: str
    external_issuer: str
    external_subject: str
    installation_id: str
    public_key: bytes
    key_fingerprint: str
    created_at: datetime
    grant_reference_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class InstallationKeyReservation:
    provider_name: str
    provider_key_name: str
    algorithm: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class InstallationKeyReference:
    provider_name: str
    provider_key_name: str
    algorithm: str
    installation_key_id: str
    installation_key_jkt: str
    public_key_jwk: str
    created_at: datetime
    activated_at: datetime


@dataclass(frozen=True, slots=True)
class WebAuthnChallengeBinding:
    principal_id: str
    credential_id: str | None
    relying_party_id: str
    expected_origin: str
    saved_data_binding: str | None = None


@dataclass(frozen=True, slots=True)
class SavedDataOwner:
    """An enrolled local owner. This value cannot authorize a runtime operation."""

    credential_id: str
    principal_id: str
    creator_account_id: str
    installation_id: str
    installation_key_id: str
    installation_key_jkt: str
    organization_id: str
    account_passkey_binding: str | None = None

    @property
    def binding(self) -> str:
        scope = (self.credential_id, self.principal_id, self.creator_account_id, self.installation_id,
                 self.installation_key_id, self.installation_key_jkt, self.organization_id)
        value = (
            ("saved-data-v1", *scope) if self.account_passkey_binding is None else
            ("account-passkey-saved-data-v1", *scope, self.account_passkey_binding)
        )
        return _secret_digest(json.dumps(value, separators=(",", ":")))


@dataclass(frozen=True, slots=True)
class AgentChallengeBinding:
    principal_id: str
    pairing_id: str
    request_method: str
    request_path: str
    request_body_digest: str
    ticket_purpose: TicketPurpose
    agent_installation_id: str
    creator_account_id: str
    key_id: str
    brain_audience: str


@dataclass(frozen=True, slots=True)
class IssuedChallenge:
    challenge_id: str
    value: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ConsumedChallenge:
    challenge_id: str


@dataclass(frozen=True, slots=True)
class BridgeSessionIssue:
    credential_id: str
    principal_id: str
    creator_account_id: str
    role: str
    expires_at: datetime
    grant_reference_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class IssuedBridgeSession:
    session_id: str
    session_value: str
    csrf_value: str
    policy: RuntimePolicy

    @property
    def principal_id(self) -> str:
        return self.policy.identity.principal_id

    @property
    def creator_account_id(self) -> str:
        return self.policy.identity.creator_account_id

    @property
    def role(self) -> str:
        return self.policy.identity.role

    @property
    def expires_at(self) -> datetime:
        if self.policy.expires_at is None:
            raise RuntimeError("issued Bridge session policy requires an expiry")
        return self.policy.expires_at


@dataclass(frozen=True, slots=True)
class ActiveBridgeSession:
    session_id: str
    policy: RuntimePolicy

    @property
    def principal_id(self) -> str:
        return self.policy.identity.principal_id

    @property
    def creator_account_id(self) -> str:
        return self.policy.identity.creator_account_id

    @property
    def role(self) -> str:
        return self.policy.identity.role

    @property
    def expires_at(self) -> datetime:
        if self.policy.expires_at is None:
            raise RuntimeError("active Bridge session policy requires an expiry")
        return self.policy.expires_at


@dataclass(frozen=True, slots=True)
class TicketIssue:
    purpose: TicketPurpose
    principal_id: str
    role: str
    creator_account_id: str
    expires_at: datetime
    parent_session_id: str | None = None
    parent_pairing_id: str | None = None
    expected_bridge_session_id: str | None = None
    expected_agent_installation_id: str | None = None


@dataclass(frozen=True, slots=True)
class TicketBinding:
    purpose: TicketPurpose
    creator_account_id: str
    role: str
    expected_bridge_session_id: str | None = None
    expected_agent_installation_id: str | None = None


@dataclass(frozen=True, slots=True)
class IssuedTicket:
    ticket_id: str
    value: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ConsumedTicket:
    ticket_id: str
    purpose: TicketPurpose
    parent_session_id: str | None
    parent_pairing_id: str | None
    policy: RuntimePolicy

    @property
    def principal_id(self) -> str:
        return self.policy.identity.principal_id

    @property
    def role(self) -> str:
        return self.policy.identity.role

    @property
    def creator_account_id(self) -> str:
        return self.policy.identity.creator_account_id


@dataclass(frozen=True, slots=True)
class CompanionSessionBinding:
    """Immutable authority selected for one established Noise handshake."""

    session_id: str
    pairing_id: str
    generation: int
    pairing_digest: bytes
    principal_id: str
    creator_account_id: str
    agent_installation_id: str
    grant_reference_ids: tuple[str, ...]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ProvisioningCandidate:
    """One locally detected upstream account awaiting or holding hosted approval.

    Nonsecret recovery/state coordinates only: no claim secret, compact grant,
    or hosted credential ever belongs on this record.
    """

    association_request_id: str
    installation_id: str
    onboarding_transaction_id: str
    organization_id: str
    creator_account_id: str
    state: ProvisioningCandidateState
    requested_at: datetime
    resolved_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ClaimSubmission:
    """One pasted installation claim, recorded before it is consumed.

    The four coordinates are the claim's nonsecret recovery identity: they name
    the claim without carrying it. The claim secret, its challenge, and any
    hosted credential are excluded by construction and must stay excluded.

    `state` distinguishes a claim whose hosted outcome is still unknown
    (`SUBMITTED`) from one that resolved, which is what makes a claim
    interrupted mid-consumption recoverable. `outcome` carries the nonsecret
    refusal reason of a refused claim and is absent otherwise.
    """

    claim_id: str
    onboarding_transaction_id: str
    organization_id: str
    installation_id: str
    submitted_at: datetime
    claim_profile: str = "urn:bridge-clean:installation-claim:v1"
    enrolled_at: datetime | None = None
    state: ClaimSubmissionState = ClaimSubmissionState.SUBMITTED
    outcome: str | None = None
    resolved_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class OnboardingProgressEvent:
    """One closed, content-free report retained until a terminal outcome."""

    milestone: OnboardingMilestone
    event_id: str
    occurred_at: datetime
    onboarding_transaction_id: str
    organization_id: str
    installation_id: str
    correlation_id: str
    attempts: int = 0

    def __post_init__(self) -> None:
        if self.milestone not in _ONBOARDING_MILESTONES:
            raise ValueError("Onboarding progress milestone is invalid")
        _require_uuid7(self.event_id, name="event_id")
        for name in (
            "onboarding_transaction_id",
            "organization_id",
            "installation_id",
            "correlation_id",
        ):
            _require_cross_plane_id(getattr(self, name), name=name)
        _contract_time(self.occurred_at)
        if self.attempts < 0:
            raise ValueError("Onboarding progress attempts must be non-negative")


class AuthenticationStore(Protocol):
    def reserve_installation_key(
        self, reservation: InstallationKeyReservation
    ) -> InstallationKeyReservation: ...

    def installation_key_reservation(
        self,
    ) -> InstallationKeyReservation | None: ...

    def activate_installation_key(
        self, reference: InstallationKeyReference
    ) -> None: ...

    def installation_key_reference(self, *, connection=None) -> InstallationKeyReference | None: ...

    def register_webauthn_credential(self, credential: WebAuthnCredential) -> None: ...

    def record_first_enrollment_context(
        self, *, context: str, challenge: str, authority_digest: str, expires_at: datetime
    ) -> None: ...

    def finish_first_enrollment(
        self, *, context: str, challenge: str, authority_digest: str,
        binding: WebAuthnChallengeBinding, credential: WebAuthnCredential,
        issue: BridgeSessionIssue, validate_current: Callable[[sqlite3.Connection], bool],
    ) -> IssuedBridgeSession: ...

    def webauthn_credential(
        self, credential_id: str, *, principal_id: str
    ) -> WebAuthnCredential | None: ...

    def advance_webauthn_signature_count(
        self,
        credential_id: str,
        *,
        principal_id: str,
        expected_count: int,
        asserted_count: int,
    ) -> bool: ...

    def record_verified_grant(self, grant: VerifiedGrantReference) -> None: ...

    def record_verified_grants(
        self, grants: tuple[VerifiedGrantReference, ...]
    ) -> None: ...

    def record_verified_grant_and_approve_provisioning_candidate(
        self,
        grant: VerifiedGrantReference,
        association_request_id: str,
        *,
        resolved_at: datetime,
    ) -> bool: ...

    def replace_verified_grant(
        self, previous_reference_id: str, grant: VerifiedGrantReference,
        *, expected: VerifiedGrantReference | None = None,
    ) -> None: ...

    def apply_hosted_grant_denial(
        self, expected: VerifiedGrantReference, denial: VerifiedGrantDenial
    ) -> Literal["applied", "already_applied", "stale"]: ...

    def verified_grant(
        self, reference_id: str
    ) -> VerifiedGrantReference | None: ...

    def verified_grants(
        self, *, include_revoked: bool = False, limit: int | None = None
    ) -> tuple[VerifiedGrantReference, ...]: ...

    def record_verified_capability_license(
        self, reference: VerifiedCapabilityLicenseReference
    ) -> None: ...

    def verified_capability_license(
        self, reference_id: str
    ) -> VerifiedCapabilityLicenseReference | None: ...

    def capability_license_by_license_id(
        self, license_id: str
    ) -> VerifiedCapabilityLicenseReference | None: ...

    def companion_pairing_grants_are_eligible(self, grants: tuple[str, ...]) -> bool: ...

    def register_agent_pairing(self, pairing: AgentPairing) -> None: ...

    def activate_agent_pairing(
        self, policy: RuntimePolicy, pairing_id: str
    ) -> bool: ...

    def issue_webauthn_challenge(
        self, binding: WebAuthnChallengeBinding, *, expires_at: datetime
    ) -> IssuedChallenge: ...

    def issue_agent_challenge(
        self, binding: AgentChallengeBinding, *, expires_at: datetime
    ) -> IssuedChallenge: ...

    def consume_webauthn_challenge(
        self, value: str, binding: WebAuthnChallengeBinding
    ) -> ConsumedChallenge | None: ...

    def consume_agent_challenge(
        self, value: str, binding: AgentChallengeBinding
    ) -> ConsumedChallenge | None: ...

    def issue_bridge_session(self, issue: BridgeSessionIssue) -> IssuedBridgeSession: ...

    def read_bridge_session(
        self, session_value: str, *, csrf_value: str | None = None
    ) -> ActiveBridgeSession | None: ...

    def issue_ticket(self, issue: TicketIssue) -> IssuedTicket: ...

    def consume_ticket(
        self, value: str, binding: TicketBinding
    ) -> ConsumedTicket | None: ...

    def build_runtime_policy(
        self,
        identity: AuthContext | None = None,
        *,
        signed_object_digests: tuple[str, ...] = (),
    ) -> RuntimePolicy: ...

    def build_runtime_policy_from_grants(
        self,
        identity: AuthContext,
        grant_reference_ids: tuple[str, ...],
    ) -> RuntimePolicy: ...

    def build_runtime_policy_with_capability(
        self,
        identity: AuthContext,
        grant_reference_ids: tuple[str, ...],
        capability_reference_id: str,
    ) -> RuntimePolicy: ...

    def runtime_policy_is_current(self, policy: RuntimePolicy) -> bool: ...

    def revoke(self, key: RevocationKey, *, reason: str | None = None) -> int: ...

    def revocation_version(self, key: RevocationKey) -> int: ...

    def scope_is_revoked(self, key: RevocationKey) -> bool: ...

    def record_authorized_account_binding(
        self, binding: AuthorizedAccountBinding
    ) -> None: ...

    def authorized_account_bindings(
        self,
    ) -> tuple[AuthorizedAccountBinding, ...]: ...

    def revoke_authorized_account_binding(self, creator_account_id: str) -> bool: ...

    def record_provisioning_candidate(
        self, candidate: ProvisioningCandidate
    ) -> None: ...

    def provisioning_candidate(
        self, association_request_id: str
    ) -> ProvisioningCandidate | None: ...

    def pending_provisioning_candidate(
        self, installation_id: str
    ) -> ProvisioningCandidate | None: ...

    def approve_provisioning_candidate(
        self, association_request_id: str, *, resolved_at: datetime
    ) -> bool: ...

    def cancel_provisioning_candidate(
        self, association_request_id: str, *, resolved_at: datetime
    ) -> bool: ...

    def record_claim_submission(self, submission: ClaimSubmission) -> None: ...

    def resolve_claim_submission(
        self, claim_id: str, *, outcome: str | None, resolved_at: datetime,
        enrolled_at: datetime | None = None,
    ) -> bool: ...

    def claim_submission(self, claim_id: str) -> ClaimSubmission | None: ...

    def unresolved_claim_submissions(self) -> tuple[ClaimSubmission, ...]: ...

    def consumed_claim_submissions(self) -> tuple[ClaimSubmission, ...]: ...

    def enqueue_onboarding_progress(
        self,
        milestone: OnboardingMilestone,
        *,
        event_id: str,
        correlation_id: str,
        occurred_at: datetime,
    ) -> OnboardingProgressEvent | None: ...

    def reconcile_onboarding_progress(
        self, *, observed_at: datetime,
    ) -> None: ...

    def due_onboarding_progress(
        self, *, now: datetime
    ) -> tuple[OnboardingProgressEvent, ...]: ...

    def deliver_onboarding_progress(
        self, event_id: str, *, delivered_at: datetime
    ) -> bool: ...

    def retry_onboarding_progress(
        self, event_id: str, *, next_attempt_at: datetime
    ) -> bool: ...

    def refuse_onboarding_progress(
        self, event_id: str, *, refused_at: datetime
    ) -> bool: ...

    def onboarding_progress_events(self) -> tuple[OnboardingProgressEvent, ...]: ...


class AuthenticationStateError(ValueError):
    """Raised when an authentication object cannot be issued from current state."""


class _ProvisioningCandidateResolutionConflict(Exception):
    """Roll back a compound binding write when approval cannot be applied."""


class _HostedDenialCommitExpired(Exception):
    """Roll back a denial that reaches its boundary during persistence."""


AccountBindingRefusal = Literal[
    "additional_account_binding_unsupported",
    "account_binding_already_recorded",
]


class AccountBindingRefused(AuthenticationStateError):
    """Refusal carrying a fixed message and a nonsecret reason code."""

    def __init__(self, reason: AccountBindingRefusal) -> None:
        super().__init__("Authorized account binding is refused")
        self.reason = reason


_SHA256_TEXT = re.compile(r"[0-9a-f]{64}")


# The stores that answer session checks, one per path for the life of the process.
_session_stores: dict[str | Path, SQLiteAuthenticationStore] = {}


class SQLiteAuthenticationStore:
    """SQLite authentication authority with transactional one-time consumers."""

    def __init__(
        self,
        path: str | Path,
        *,
        busy_timeout_ms: int = 5_000,
        clock: Callable[[], datetime] | None = None,
        migrations_dir: str | Path | None = None,
    ) -> None:
        self._initialize(path, busy_timeout_ms=busy_timeout_ms, clock=clock, migrations_dir=migrations_dir)
        with self._admitted_schema() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='pending_pairing_progress'").fetchone():
                return
            pending = db.execute(
                "SELECT 1 FROM pending_pairing_progress UNION ALL SELECT 1 FROM agent_pairings "
                "WHERE confirmed_at IS NOT NULL AND revoked_at IS NULL "
                "AND EXISTS (SELECT 1 FROM provisioning_claim_submissions WHERE state='consumed') AND NOT EXISTS "
                "(SELECT 1 FROM onboarding_progress_outbox WHERE milestone='account-bound') LIMIT 1"
            ).fetchone()
        self.database.finalize_evidence = self._finalize_evidence
        if pending:
            self.reconcile_onboarding_progress(observed_at=self._now())

    def _initialize(self, path, *, busy_timeout_ms=5000, clock=None, migrations_dir=None):
        self.database = AuthSQLite(path, busy_timeout_ms=busy_timeout_ms)
        migration_path = Path(
            migrations_dir or Path(__file__).with_name("auth_sql")
        ).resolve()
        self._migration_runner = MigrationRunner(
            self.database,
            migrations_dir=migration_path,
            lock_path=self.database.path.parent / ".auth-migration.lock",
            backups_dir=self.database.path.parent / "backups",
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @classmethod
    def session_store(cls, path: str | Path) -> SQLiteAuthenticationStore:
        """Use one store for checks and requests, including their first read after a commit."""
        return _session_stores.get(path) or _session_stores.setdefault(path, cls(path))

    @classmethod
    def read_current_bridge_session(cls, path: str | Path, session_value: str) -> ActiveBridgeSession | None:
        """Return a live session. Only a check without an answer in memory reads the store."""
        store = cls.session_store(path)

        def read(connection, now):
            session = store._read_bridge_session(connection, session_value, now=now)
            return session, session and store._session_end(connection, session)

        return store._answer(("session", _secret_digest(session_value)), read)

    @classmethod
    def held_bridge_session(cls, path: str | Path, session_value: str) -> ActiveBridgeSession | None:
        """Return a live session from memory. None means that the store has to be asked."""
        store = _session_stores.get(path)
        return store and store._held_answer(held_answers(store.database.path).current(),
                                            ("session", _secret_digest(session_value)))

    def _held_answer(self, answers, key):
        since, until, answer = answers.get(key, (None, None, None))
        return answer if answer and since <= self._now() < until else None

    def _answer(self, key, read):
        """Answer from memory, or read the answer and when it ends. A refusal is read again each time."""
        answers = held_answers(self.database.path).current()
        answer = self._held_answer(answers, key)
        if not answer:
            with self._admitted_schema(existing_only=True) as connection:
                if connection is None:
                    return None
                # The lower bound is the instant whose grants we checked, even if the clock moves during the read.
                since = self._now()
                answer, until = read(connection, since)
            if answer:
                answers[key] = since, until, answer
        return answer

    @staticmethod
    def _session_end(connection, session: ActiveBridgeSession) -> datetime:
        """The first moment at which the session or one of its grants is over."""
        grant = connection.execute(
            "SELECT MIN(expires_at) FROM bridge_session_grants JOIN verified_grant_references "
            "ON reference_id=grant_reference_id WHERE session_id=?", (session.session_id,)
        ).fetchone()[0]
        return min(session.policy.expires_at, _parse_time(grant)) if grant else session.policy.expires_at

    @contextmanager
    def _admitted_schema(self, *, existing_only=False):
        """Read the store. The first read of a file in this process checks all of it."""
        held, catalog = held_answers(self.database.path), self._migration_runner.migrations_dir
        if self.database.path.is_file():
            with self.database.read_snapshot() as connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                current = connection._secured_file_identity, version, catalog
                if held.checked != current:
                    held.clear()
                    if version and not MigrationRunner.inspect(connection, migrations_dir=catalog).pending_versions:
                        held.checked = current
                if held.checked == current:
                    yield connection
                    return
        held.clear()
        if existing_only:
            yield None
            return
        self._migration_runner.run()
        with self.database.read() as connection:
            yield connection

    def build_runtime_policy(
        self,
        identity: AuthContext | None = None,
        *,
        signed_object_digests: tuple[str, ...] = (),
    ) -> RuntimePolicy:
        with self.database.read() as connection:
            return RuntimePolicy(
                identity=identity,
                authorization_epoch=self._authorization_epoch(connection),
                signed_object_digests=_unique(signed_object_digests),
            )

    def read_epoch(self, connection: sqlite3.Connection | None = None) -> AuthorizationEpoch:
        """Read the epoch in an existing owner transaction when supplied."""
        if connection is not None:
            return self._authorization_epoch(connection)
        with self.database.read() as current:
            return self._authorization_epoch(current)

    @staticmethod
    def _authorization_epoch(connection: sqlite3.Connection) -> AuthorizationEpoch:
        row = connection.execute(
            "SELECT value FROM authorization_epoch WHERE singleton = 1"
        ).fetchone()
        if row is None:
            raise AuthenticationStateError("Authorization epoch is unavailable")
        return AuthorizationEpoch(int(row["value"]))

    @staticmethod
    def _increment_authorization_epoch(connection: sqlite3.Connection) -> None:
        cursor = connection.execute(
            "UPDATE authorization_epoch SET value = value + 1 WHERE singleton = 1"
        )
        if cursor.rowcount != 1:
            raise AuthenticationStateError("Authorization epoch update failed")

    @staticmethod
    def desktop_lock_state(connection: sqlite3.Connection) -> tuple[int, bool]:
        row = connection.execute("SELECT generation, locked FROM desktop_access_lock WHERE singleton=1").fetchone()
        if row is None:
            raise AuthenticationStateError("Desktop lock state is unavailable")
        return int(row["generation"]), bool(row["locked"])

    @capture_authority_change
    def lock_desktop(self, policy: RuntimePolicy, retire_access: Callable[[], None]) -> None:
        """Lock this installation without changing its grants, credentials or pairing."""
        identity = policy.identity
        if identity is None or not identity.session_id:
            raise AuthenticationStateError("An unlocked desktop session is required")
        with self.database.transaction() as connection:
            now = self._now()
            session = self._require_session_current(connection, identity.session_id, now)
            if ((session["principal_id"], session["creator_account_id"], session["role"])
                    != (identity.principal_id, identity.creator_account_id, identity.role)):
                raise AuthenticationStateError("Desktop session changed")
            native_binding = connection.execute(
                "SELECT 1 FROM account_passkey_authority WHERE credential_id=? "
                "AND principal_id=? AND creator_account_id=? AND binding_record IS NOT NULL",
                (session["credential_id"], identity.principal_id, identity.creator_account_id),
            ).fetchone()
            if native_binding is None or self.desktop_lock_state(connection)[1]:
                raise AuthenticationStateError("Account passkey session is unavailable")
            connection.execute("UPDATE desktop_access_lock SET generation=generation+1, locked=1 WHERE singleton=1")
            timestamp = _time_text(now)
            connection.execute("UPDATE bridge_sessions SET revoked_at=? WHERE revoked_at IS NULL", (timestamp,))
            connection.execute(
                "UPDATE runtime_tickets SET invalidated_at=? WHERE parent_session_id IS NOT NULL "
                "AND invalidated_at IS NULL AND consumed_at IS NULL", (timestamp,),
            )
            self._increment_authorization_epoch(connection)
            retire_access()

    def unlock_desktop_after_assertion(self, connection: sqlite3.Connection, expected_generation: int) -> None:
        """Only the fresh ordinary assertion owner calls this in its session issuance transaction."""
        generation, locked = self.desktop_lock_state(connection)
        if generation != expected_generation:
            raise AuthenticationStateError("Desktop lock changed during verification")
        if locked:
            connection.execute("UPDATE desktop_access_lock SET locked=0 WHERE singleton=1")
            self._increment_authorization_epoch(connection)

    def desktop_session_is_open(self, session_id: str) -> bool:
        def read(connection, now):
            row = connection.execute(
                "SELECT revoked_at, expires_at FROM bridge_sessions WHERE session_id=?", (session_id,),
            ).fetchone()
            ends = row and _parse_time(row["expires_at"])
            return bool(row and row["revoked_at"] is None and ends > now
                        and not self.desktop_lock_state(connection)[1]), ends

        return bool(self._answer(("desktop", session_id), read))

    @capture_authority_change
    def reserve_installation_key(
        self, reservation: InstallationKeyReservation
    ) -> InstallationKeyReservation:
        _require_installation_key_reservation(reservation)
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO installation_key_reference (
                    singleton, provider_name, provider_key_name, algorithm, created_at
                ) VALUES (1, ?, ?, ?, ?)
                """,
                (
                    reservation.provider_name,
                    reservation.provider_key_name,
                    reservation.algorithm,
                    _time_text(reservation.created_at),
                ),
            )
            if cursor.rowcount == 1:
                self._increment_authorization_epoch(connection)
            row = connection.execute(
                "SELECT * FROM installation_key_reference WHERE singleton = 1"
            ).fetchone()
        if row is None:
            raise AuthenticationStateError("Installation key reservation failed")
        return _installation_key_reservation(row)

    def installation_key_reservation(
        self,
    ) -> InstallationKeyReservation | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM installation_key_reference WHERE singleton = 1"
            ).fetchone()
        return None if row is None else _installation_key_reservation(row)

    @capture_authority_change
    def activate_installation_key(
        self, reference: InstallationKeyReference
    ) -> None:
        _require_installation_key_reference(reference)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM installation_key_reference WHERE singleton = 1"
            ).fetchone()
            if row is None:
                raise AuthenticationStateError("Installation key is not reserved")
            reservation = _installation_key_reservation(row)
            expected = (
                reference.provider_name,
                reference.provider_key_name,
                reference.algorithm,
                reference.created_at,
            )
            actual = (
                reservation.provider_name,
                reservation.provider_key_name,
                reservation.algorithm,
                reservation.created_at,
            )
            if actual != expected:
                raise AuthenticationStateError(
                    "Installation key does not match its durable reservation"
                )
            if row["activated_at"] is not None:
                if _installation_key_reference(row) != reference:
                    raise AuthenticationStateError(
                        "Installation key reference cannot be replaced"
                    )
                return
            cursor = connection.execute(
                """
                UPDATE installation_key_reference SET
                    installation_key_id = ?, installation_key_jkt = ?,
                    public_key_jwk = ?, activated_at = ?
                WHERE singleton = 1 AND activated_at IS NULL
                """,
                (
                    reference.installation_key_id,
                    reference.installation_key_jkt,
                    reference.public_key_jwk,
                    _time_text(reference.activated_at),
                ),
            )
            if cursor.rowcount != 1:
                raise AuthenticationStateError("Installation key activation failed")
            self._increment_authorization_epoch(connection)

    def installation_key_reference(self, *, connection=None) -> InstallationKeyReference | None:
        with (self.database.read() if connection is None else nullcontext(connection)) as connection:
            row = connection.execute(
                """
                SELECT * FROM installation_key_reference
                WHERE singleton = 1 AND activated_at IS NOT NULL
                """
            ).fetchone()
        return None if row is None else _installation_key_reference(row)

    def installation_id_for_active_key(self) -> str | None:
        """Locate the single recorded installation when binding its two local stores."""
        with self.database.read() as db:
            rows = db.execute(
                """SELECT DISTINCT g.installation_id
                   FROM verified_grant_references AS g
                   JOIN installation_key_reference AS k
                     ON k.installation_key_id = g.installation_key_id AND k.installation_key_jkt = g.installation_key_jkt
                   WHERE k.singleton = 1 AND k.activated_at IS NOT NULL AND g.grant_type = 'installation_grant'
                     AND g.revoked_at IS NULL AND g.compact_jws IS NOT NULL
                   LIMIT 2"""
            ).fetchall()
        return rows[0][0] if len(rows) == 1 else None

    @capture_authority_change
    def register_webauthn_credential(self, credential: WebAuthnCredential) -> None:
        with self.database.transaction() as connection:
            self._register_webauthn_credential(connection, credential)

    def _register_webauthn_credential(
        self, connection: sqlite3.Connection, credential: WebAuthnCredential
    ) -> None:
        if credential.signature_count < 0:
            raise ValueError("signature_count must be non-negative")
        # The immediate transaction serializes competing registration finishes.
        active_credential = connection.execute(
            """
            SELECT 1 FROM webauthn_credentials
            WHERE external_issuer = ? AND external_subject = ?
                AND installation_id = ? AND revoked_at IS NULL
            LIMIT 1
            """,
            (
                credential.external_issuer,
                credential.external_subject,
                credential.installation_id,
            ),
        ).fetchone()
        if active_credential is not None:
            raise AuthenticationStateError("An active WebAuthn credential already exists")
        connection.execute(
            """
            INSERT INTO webauthn_credentials (
                credential_id, principal_id, external_issuer, external_subject,
                installation_id, public_key, signature_count, enrolled_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                credential.credential_id,
                credential.principal_id,
                credential.external_issuer,
                credential.external_subject,
                credential.installation_id,
                credential.public_key,
                credential.signature_count,
                _time_text(credential.enrolled_at),
            ),
        )
        self._ensure_scope(
            connection,
            RevocationKey(
                RevocationScopeType.WEBAUTHN_CREDENTIAL,
                credential.credential_id,
            ),
        )
        self._increment_authorization_epoch(connection)

    def record_first_enrollment_context(
        self, *, context: str, challenge: str, authority_digest: str, expires_at: datetime
    ) -> None:
        with self.database.transaction() as connection:
            now = self._now()
            _require_interval(now, expires_at)
            connection.execute("DELETE FROM first_enrollment_contexts WHERE expires_at <= ?", (_time_text(now),))
            connection.execute(
                "INSERT INTO first_enrollment_contexts VALUES (?, ?, ?, ?, NULL)",
                (_secret_digest(context), _secret_digest(challenge), authority_digest, _time_text(expires_at)),
            )

    @capture_authority_change
    def finish_first_enrollment(
        self, *, context: str, challenge: str, authority_digest: str,
        binding: WebAuthnChallengeBinding, credential: WebAuthnCredential,
        issue: BridgeSessionIssue, validate_current: Callable[[sqlite3.Connection], bool],
    ) -> IssuedBridgeSession:
        """Commit the browser context, ceremony, credential and session together.

        A duplicate never returns a stored session or creates a replacement. If the
        response is lost, the browser reconciles its cookie and otherwise signs in.
        """
        with self.database.transaction() as connection:
            now = self._now()
            row = connection.execute(
                "SELECT * FROM first_enrollment_contexts WHERE context_digest = ?",
                (_secret_digest(context),),
            ).fetchone()
            if (row is None or row["consumed_at"] is not None
                    or _parse_time(row["expires_at"]) <= now
                    or row["challenge_digest"] != _secret_digest(challenge)
                    or row["authority_digest"] != authority_digest
                    or not validate_current(connection)):
                raise AuthenticationStateError("First enrollment authority is unavailable")
            if (issue.credential_id != credential.credential_id
                    or issue.principal_id != credential.principal_id):
                raise AuthenticationStateError("First enrollment scope does not match")
            consumed = self._consume_challenge_in_transaction(
                connection, challenge, {
                    "challenge_kind": "webauthn", "principal_id": binding.principal_id,
                    "credential_id": None, "relying_party_id": binding.relying_party_id,
                    "expected_origin": binding.expected_origin,
                }, issue.grant_reference_ids,
            )
            if consumed is None:
                raise AuthenticationStateError("First enrollment challenge is unavailable")
            self._register_webauthn_credential(connection, credential)
            issued = self._issue_bridge_session(connection, issue)
            connection.execute(
                "UPDATE first_enrollment_contexts SET consumed_at = ? WHERE context_digest = ?",
                (_time_text(now), _secret_digest(context)),
            )
            return issued

    def bridge_session_csrf_is_current(self, policy: RuntimePolicy, value: str) -> bool:
        if policy.identity is None:
            return False
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT csrf_digest FROM bridge_sessions WHERE session_id = ? AND revoked_at IS NULL",
                (policy.identity.session_id,),
            ).fetchone()
            return bool(row is not None and row["csrf_digest"] == _secret_digest(value)
                        and self._policy_is_current(connection, policy, self._now()))

    def latest_session_change(self, principal: str):
        with self.database.read() as db:
            row = db.execute("SELECT rowid,principal_id,revoked_at FROM bridge_sessions ORDER BY rowid DESC LIMIT 1").fetchone()
            return (row[0], row[2]) if row and row[1] == principal else None

    def bridge_session_is_current(
        self, policy: RuntimePolicy, *, connection: sqlite3.Connection | None = None
    ) -> bool:
        """Read a durable session without minting or replaying any credential."""
        if policy.identity is None or policy.identity.session_id is None:
            return False
        with nullcontext(connection) if connection is not None else self.database.transaction() as connection:
            try:
                row = self._require_session_current(connection, policy.identity.session_id, self._now())
            except AuthenticationStateError:
                return False
            return bool((row["principal_id"], row["creator_account_id"], row["role"]) ==
                        (policy.identity.principal_id, policy.identity.creator_account_id, policy.identity.role)
                        and self._policy_is_current(connection, policy, self._now()))

    def webauthn_credential(
        self, credential_id: str, *, principal_id: str
    ) -> WebAuthnCredential | None:
        with self.database.read() as connection:
            row = connection.execute(
                """
                SELECT * FROM webauthn_credentials
                WHERE credential_id = ? AND principal_id = ? AND revoked_at IS NULL
                """,
                (credential_id, principal_id),
            ).fetchone()
        if row is None:
            return None
        return WebAuthnCredential(
            credential_id=row["credential_id"],
            principal_id=row["principal_id"],
            external_issuer=row["external_issuer"],
            external_subject=row["external_subject"],
            installation_id=row["installation_id"],
            public_key=bytes(row["public_key"]),
            signature_count=row["signature_count"],
            enrolled_at=_parse_time(row["enrolled_at"]),
        )

    def advance_webauthn_signature_count(
        self,
        credential_id: str,
        *,
        principal_id: str,
        expected_count: int,
        asserted_count: int,
    ) -> bool:
        if expected_count < 0 or asserted_count < 0:
            raise ValueError("signature counts must be non-negative")
        if asserted_count == 0:
            if expected_count != 0:
                return False
            with self.database.read() as connection:
                row = connection.execute(
                    """
                    SELECT 1 FROM webauthn_credentials
                    WHERE credential_id = ? AND principal_id = ?
                      AND signature_count = 0 AND revoked_at IS NULL
                    """,
                    (credential_id, principal_id),
                ).fetchone()
            return row is not None
        if asserted_count <= expected_count:
            return False
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE webauthn_credentials SET signature_count = ?
                WHERE credential_id = ? AND principal_id = ?
                  AND signature_count = ? AND revoked_at IS NULL
                """,
                (asserted_count, credential_id, principal_id, expected_count),
            )
            if cursor.rowcount == 1:
                self._increment_authorization_epoch(connection)
        return cursor.rowcount == 1

    def record_verified_grant(self, grant: VerifiedGrantReference) -> None:
        self.record_verified_grants((grant,))

    @capture_authority_change
    def record_verified_grants(
        self, grants: tuple[VerifiedGrantReference, ...]
    ) -> None:
        if not grants:
            raise ValueError("verified grant collection must not be empty")
        for grant in grants:
            self._validate_verified_grant(grant)
        with self.database.transaction() as connection:
            for grant in grants:
                self._insert_verified_grant(connection, grant)
            self._increment_authorization_epoch(connection)

    @capture_authority_change
    def record_verified_grant_and_approve_provisioning_candidate(
        self,
        grant: VerifiedGrantReference,
        association_request_id: str,
        *,
        resolved_at: datetime,
    ) -> bool:
        """Commit a verified binding and its candidate approval together.

        Replaying an interrupted acquisition may reverify the same signed
        binding with a later local verification timestamp after an earlier
        release recorded the grant but did not approve its candidate. That
        existing reference is reused; a conflicting reference is still refused
        by the original uniqueness constraint.
        """

        self._validate_verified_grant(grant)
        try:
            with self.database.transaction() as connection:
                try:
                    self._insert_verified_grant(connection, grant)
                except sqlite3.IntegrityError:
                    row = connection.execute(
                        "SELECT * FROM verified_grant_references WHERE reference_id = ?",
                        (grant.reference_id,),
                    ).fetchone()
                    existing = (
                        None if row is None else _verified_grant_reference(row)
                    )
                    if existing is None or replace(
                        existing,
                        verified_at=grant.verified_at,
                    ) != grant:
                        raise
                    # Replays preserve retention state. NULL may mean that a
                    # broader revocation scope cleared the bytes; only a fresh
                    # replacement grant may restore companion eligibility.
                if not self._approve_provisioning_candidate_in_transaction(
                    connection,
                    association_request_id,
                    resolved_at=resolved_at,
                ):
                    raise _ProvisioningCandidateResolutionConflict
                self._increment_authorization_epoch(connection)
        except _ProvisioningCandidateResolutionConflict:
            return False
        return True

    def admit_continuation_binding_in_transaction(
        self,
        connection: sqlite3.Connection,
        grant: VerifiedGrantReference,
        *,
        membership_reference_id: str,
        claim: ClaimSubmission,
        candidate: ProvisioningCandidate,
        key: InstallationKeyReference,
        binding_revoked_at: str | None,
    ) -> None:
        """Admit signed continuation authority inside its workflow transaction.

        The caller holds the exact saved selection in this same write
        transaction and remains responsible for its workflow deadline/state.
        Authorization rows, replacement and candidate approval belong here.
        """
        if not connection.in_transaction:
            raise AuthenticationStateError("Continuation admission requires a transaction")
        self._validate_verified_grant(grant)
        now = self._now()
        if (binding_revoked_at is not None
                or grant.grant_type != "creator_account_binding"
                or grant.organization_id != claim.organization_id
                or grant.installation_id != claim.installation_id
                or grant.creator_account_id != candidate.creator_account_id
                or grant.installation_key_id != key.installation_key_id
                or grant.installation_key_jkt != key.installation_key_jkt
                or not grant.valid_from <= now < grant.expires_at):
            raise AuthenticationStateError("Continuation binding is unavailable")
        if any(self._scope_is_revoked(connection, key) for key in (
                RevocationKey(RevocationScopeType.PRINCIPAL, grant.subject),
                RevocationKey(RevocationScopeType.INSTALLATION, grant.installation_id),
                RevocationKey(RevocationScopeType.CREATOR_ACCOUNT, grant.creator_account_id),
                RevocationKey(RevocationScopeType.VERIFIED_GRANT, grant.reference_id),
                RevocationKey(RevocationScopeType.VERIFIED_GRANT, membership_reference_id))):
            raise AuthenticationStateError("Continuation authority is revoked")
        membership = connection.execute(
            "SELECT * FROM verified_grant_references WHERE reference_id=? AND revoked_at IS NULL",
            (membership_reference_id,),
        ).fetchone()
        if (membership is None or membership["grant_type"] != "membership_snapshot"
                or any(membership[name] != getattr(grant, name) for name in (
                    "organization_id", "installation_id", "installation_key_id", "installation_key_jkt", "issuer", "subject"))
                or self._grant_has_hosted_tombstone(connection, _verified_grant_reference(membership))
                or self._grant_has_hosted_tombstone(connection, grant)):
            raise AuthenticationStateError("Continuation membership is unavailable")
        existing = connection.execute("SELECT * FROM verified_grant_references WHERE reference_id=?",
                                      (grant.reference_id,)).fetchone()
        active = connection.execute(
            "SELECT * FROM verified_grant_references WHERE grant_type='creator_account_binding' "
            "AND organization_id=? AND installation_id=? AND creator_account_id=? AND revoked_at IS NULL",
            (grant.organization_id, grant.installation_id, grant.creator_account_id),
        ).fetchall()
        if len(active) > 1:
            raise AuthenticationStateError("Continuation binding is ambiguous")
        previous = _verified_grant_reference(active[0]) if active else None
        if previous is not None and previous.reference_id != grant.reference_id:
            identity = ("issuer", "subject", "organization_id", "installation_id", "installation_key_id",
                        "installation_key_jkt", "creator_account_id", "approval_id", "approval_revision")
            if (any(getattr(previous, name) != getattr(grant, name) for name in identity)
                    or any(self._scope_is_revoked(connection, key) for key in (
                        RevocationKey(RevocationScopeType.VERIFIED_GRANT, previous.reference_id),
                        RevocationKey(RevocationScopeType.INSTALLATION, previous.installation_id),
                        RevocationKey(RevocationScopeType.CREATOR_ACCOUNT, previous.creator_account_id)))):
                raise AuthenticationStateError("Continuation binding changed")
        if existing is None:
            self._insert_verified_grant(connection, grant)
        elif (existing["revoked_at"] is not None
              or replace(_verified_grant_reference(existing), verified_at=grant.verified_at) != grant):
            raise AuthenticationStateError("Continuation binding changed")
        if previous is not None and previous.reference_id != grant.reference_id:
            connection.execute("UPDATE authorized_account_binding_grants SET grant_reference_id=? WHERE grant_reference_id=?",
                               (grant.reference_id, previous.reference_id))
            self._revoke_in_transaction(connection,
                RevocationKey(RevocationScopeType.VERIFIED_GRANT, previous.reference_id), reason="replaced")
        if candidate.state.value == "pending":
            if not self._approve_provisioning_candidate_in_transaction(
                    connection, candidate.association_request_id, resolved_at=now):
                raise AuthenticationStateError("Continuation target changed")
        elif candidate.state.value != "approved":
            raise AuthenticationStateError("Continuation target changed")
        self._increment_authorization_epoch(connection)

    @capture_authority_change
    def replace_verified_grant(
        self, previous_reference_id: str, grant: VerifiedGrantReference,
        *, expected: VerifiedGrantReference | None = None,
    ) -> None:
        self._validate_verified_grant(grant)
        if previous_reference_id == grant.reference_id:
            raise ValueError("replacement grant must have a new reference")
        with self.database.transaction() as connection:
            previous = connection.execute(
                """
                SELECT * FROM verified_grant_references
                WHERE reference_id = ?
                """,
                (previous_reference_id,),
            ).fetchone()
            if (
                previous is None
                or previous["revoked_at"] is not None
                or previous["grant_type"] != grant.grant_type
            ):
                raise AuthenticationStateError(
                    "Verified grant replacement does not match an active reference"
                )
            previous_grant = _verified_grant_reference(previous)
            keys = [
                RevocationKey(RevocationScopeType.VERIFIED_GRANT, previous_reference_id),
                RevocationKey(RevocationScopeType.INSTALLATION, previous_grant.installation_id),
            ]
            if previous_grant.creator_account_id is not None:
                keys.append(RevocationKey(
                    RevocationScopeType.CREATOR_ACCOUNT, previous_grant.creator_account_id
                ))
            if any(self._scope_is_revoked(connection, key) for key in keys):
                raise AuthenticationStateError("Verified grant replacement authority is revoked")
            deadline: datetime | None = None
            if expected is not None:
                now = self._now()
                deadline = self._refresh_deadline(connection, expected, now)
                if (
                    previous_grant != expected
                    or expected.grant_identifier == grant.grant_identifier
                    or deadline is None
                    or not grant.valid_from <= now < grant.expires_at
                    or any(getattr(expected, field) != getattr(grant, field) for field in _KEPT_BY_A_RENEWAL)
                ):
                    raise AuthenticationStateError("Verified grant replacement context is stale")
            self._insert_verified_grant(connection, grant)
            connection.execute(
                """
                UPDATE authorized_account_binding_grants
                SET grant_reference_id = ?
                WHERE grant_reference_id = ?
                """,
                (grant.reference_id, previous_reference_id),
            )
            self._revoke_in_transaction(
                connection,
                RevocationKey(
                    RevocationScopeType.VERIFIED_GRANT,
                    previous_reference_id,
                ),
                reason="replaced",
            )
            _remove_replaced_grants(connection, previous_reference_id, _time_text(self._now()))
            self._increment_authorization_epoch(connection)
            if expected is not None:
                now = self._now()
                if not (
                    deadline is not None
                    and expected.valid_from <= now < deadline
                    and grant.valid_from <= now < grant.expires_at
                ):
                    raise AuthenticationStateError("Verified grant replacement context is stale")

    @capture_authority_change
    def apply_hosted_grant_denial(
        self, expected: VerifiedGrantReference, denial: VerifiedGrantDenial
    ) -> Literal["applied", "already_applied", "stale"]:
        """Commit verified denial evidence and its authority withdrawal atomically."""
        try:
            return self._apply_hosted_grant_denial(expected, denial)
        except _HostedDenialCommitExpired:
            return "stale"

    def _apply_hosted_grant_denial(
        self, expected: VerifiedGrantReference, denial: VerifiedGrantDenial
    ) -> Literal["applied", "already_applied", "stale"]:
        scope_type, scope_id = _hosted_denial_scope(expected, denial)
        evidence = {
            "grant_reference_id": expected.reference_id,
            "grant_type": expected.grant_type,
            "grant_jti": expected.grant_identifier,
            "grant_digest": expected.grant_digest,
            "scope_type": scope_type,
            "scope_id": scope_id,
            "organization_id": expected.organization_id,
            "installation_id": expected.installation_id,
            "creator_account_id": expected.creator_account_id,
            "effective_at": denial.effective_at,
            "reason_code": denial.reason_code,
            "evidence_id": denial.denial_jti,
            "evidence_sha256": denial.evidence_sha256,
            "denial_issued_at": denial.issued_at,
            "denial_expires_at": denial.expires_at,
            "retain_through": _time_text(expected.expires_at),
        }
        with self.database.transaction() as connection:
            recorded = connection.execute(
                "SELECT * FROM hosted_grant_tombstones WHERE evidence_id = ?",
                (denial.denial_jti,),
            ).fetchone()
            current = connection.execute(
                "SELECT * FROM verified_grant_references WHERE reference_id = ?",
                (expected.reference_id,),
            ).fetchone()
            if current is None or _verified_grant_reference(current) != expected:
                return "stale"
            if recorded is not None:
                return (
                    "already_applied"
                    if all(recorded[name] == value for name, value in evidence.items())
                    else "stale"
                )
            now = self._now()
            instant = now.timestamp()
            keys = [
                RevocationKey(RevocationScopeType.VERIFIED_GRANT, expected.reference_id),
                RevocationKey(RevocationScopeType.INSTALLATION, expected.installation_id),
            ]
            if expected.creator_account_id is not None:
                keys.append(
                    RevocationKey(
                        RevocationScopeType.CREATOR_ACCOUNT, expected.creator_account_id
                    )
                )
            deadline = self._refresh_deadline(connection, expected, now)
            if (
                current["revoked_at"] is not None
                or deadline is None
                or not _hosted_denial_is_current(denial, now)
                or any(self._scope_is_revoked(connection, key) for key in keys)
                or self._grant_has_hosted_tombstone(connection, expected)
            ):
                return "stale"
            connection.execute(
                """
                INSERT INTO hosted_grant_tombstones (
                    tombstone_id, grant_reference_id, grant_type, grant_jti,
                    grant_digest, scope_type, scope_id, organization_id,
                    installation_id, creator_account_id, effective_at,
                    recorded_at, reason_code, source, evidence_id, evidence_sha256,
                    denial_issued_at, denial_expires_at, retain_through
                ) VALUES (
                    :tombstone_id, :grant_reference_id, :grant_type, :grant_jti,
                    :grant_digest, :scope_type, :scope_id, :organization_id,
                    :installation_id, :creator_account_id, :effective_at,
                    :recorded_at, :reason_code, 'hosted_refresh', :evidence_id,
                    :evidence_sha256, :denial_issued_at, :denial_expires_at,
                    :retain_through
                )
                """,
                dict(evidence, tombstone_id=_new_uuid7(now), recorded_at=int(instant)),
            )
            rows = connection.execute(
                """
                SELECT * FROM verified_grant_references
                WHERE organization_id = ? AND installation_id = ?
                  AND revoked_at IS NULL
                """,
                (expected.organization_id, expected.installation_id),
            ).fetchall()
            for row in rows:
                grant = _verified_grant_reference(row)
                if self._grant_has_hosted_tombstone(connection, grant):
                    self._revoke_in_transaction(
                        connection,
                        RevocationKey(RevocationScopeType.VERIFIED_GRANT, grant.reference_id),
                        reason="hosted_grant_denial",
                    )
            if scope_type == "installation":
                self._revoke_in_transaction(
                    connection,
                    RevocationKey(RevocationScopeType.INSTALLATION, expected.installation_id),
                    reason="hosted_grant_denial",
                )
            self._increment_authorization_epoch(connection)
            later = self._now()
            if not (
                expected.valid_from <= later < deadline
                and _hosted_denial_is_current(denial, later)
            ):
                raise _HostedDenialCommitExpired
        return "applied"

    def _refresh_deadline(
        self, connection: sqlite3.Connection, grant: VerifiedGrantReference, now: datetime
    ) -> datetime | None:
        """Return when a refresh answer for ``grant`` stops being committable.

        None means the window is already closed at ``now``. The anchor is read
        inside the caller's transaction, so local revocation and hosted
        withdrawal of the installation grant close the window with it.
        """
        if not grant.valid_from <= now:
            return None
        deadline = grant.expires_at if now < grant.expires_at else None
        if grant.grant_type not in ANCHORED_RENEWAL_GRANT_TYPES or self._scope_is_revoked(
            connection, RevocationKey(RevocationScopeType.INSTALLATION, grant.installation_id)
        ):
            return deadline
        rows = connection.execute(
            """
            SELECT * FROM verified_grant_references
            WHERE grant_type = ? AND installation_id = ? AND revoked_at IS NULL
            """,
            (INSTALLATION_GRANT, grant.installation_id),
        ).fetchall()
        anchor = installation_anchor(grant, (
            candidate for candidate in map(_verified_grant_reference, rows)
            if not self._scope_is_revoked(
                connection, RevocationKey(RevocationScopeType.VERIFIED_GRANT, candidate.reference_id)
            )
            and not self._grant_has_hosted_tombstone(connection, candidate)
        ), now)
        if anchor is not None and (deadline is None or deadline < anchor.expires_at):
            return anchor.expires_at
        return deadline

    @staticmethod
    def _grant_has_hosted_tombstone(
        connection: sqlite3.Connection, grant: VerifiedGrantReference
    ) -> bool:
        # Scope identifiers are never reused. Signed-object expiry and audit
        # retention therefore cannot remove an effective scope withdrawal.
        return connection.execute(
            """
            SELECT 1 FROM hosted_grant_tombstones
            WHERE grant_jti = ? OR (
                organization_id = ? AND installation_id = ? AND (
                    scope_type = 'installation'
                    OR (scope_type = 'membership' AND scope_id = ?
                        AND ? = 'membership_snapshot')
                    OR (scope_type = 'creator-approval' AND scope_id = ?
                        AND creator_account_id = ? AND ? = 'creator_account_binding')
                    OR (scope_type = 'entitlement' AND scope_id = ?
                        AND ? = 'license_entitlement')
                )
            ) LIMIT 1
            """,
            (
                grant.grant_identifier, grant.organization_id, grant.installation_id,
                grant.membership_id, grant.grant_type, grant.approval_id,
                grant.creator_account_id, grant.grant_type, grant.entitlement_id,
                grant.grant_type,
            ),
        ).fetchone() is not None

    def lapsed_account_authority(
        self, connection: sqlite3.Connection, now: datetime | None = None
    ) -> Literal["renewing", "expired", "removed"] | None:
        """Name why account authority has no current grant, inside ``connection``.

        ``removed`` means a required grant was withdrawn, ``expired`` that one
        can no longer renew on this computer, and ``renewing`` that every
        lapsed one still has an open refresh window on the activated key.
        None means the state is not a lapse this method can name.
        """
        if now is None:
            now = self._now()
        key = connection.execute(
            """
            SELECT installation_key_id, installation_key_jkt
            FROM installation_key_reference
            WHERE singleton = 1 AND activated_at IS NOT NULL
            """
        ).fetchone()
        states: set[str | None] = set()
        for grant_type in ACCOUNT_AUTHORITY_GRANT_TYPES:
            rows = connection.execute(
                "SELECT * FROM verified_grant_references WHERE grant_type = ?",
                (grant_type,),
            ).fetchall()
            kept = [
                grant for grant in (
                    _verified_grant_reference(row) for row in rows if row["revoked_at"] is None
                )
                if not self._grant_is_withdrawn(connection, grant)
            ]
            if rows and not kept:
                states.add("removed")
            elif not kept or any(now < grant.valid_from for grant in kept):
                states.add(None)
            elif any(now < grant.expires_at for grant in kept):
                continue
            elif key is not None and any(
                (grant.installation_key_id, grant.installation_key_jkt)
                == (key["installation_key_id"], key["installation_key_jkt"])
                and self._refresh_deadline(connection, grant, now) is not None
                for grant in kept
            ):
                states.add("renewing")
            else:
                states.add("expired")
        if "removed" in states:
            return "removed"
        if "expired" in states:
            return "expired"
        return "renewing" if states == {"renewing"} else None

    def _grant_is_withdrawn(
        self, connection: sqlite3.Connection, grant: VerifiedGrantReference
    ) -> bool:
        scopes = [
            RevocationKey(RevocationScopeType.VERIFIED_GRANT, grant.reference_id),
            RevocationKey(RevocationScopeType.INSTALLATION, grant.installation_id),
        ]
        if grant.creator_account_id:
            scopes.append(
                RevocationKey(RevocationScopeType.CREATOR_ACCOUNT, grant.creator_account_id)
            )
        return any(
            self._scope_is_revoked(connection, scope) for scope in scopes
        ) or self._grant_has_hosted_tombstone(connection, grant)

    def verified_grant(
        self, reference_id: str
    ) -> VerifiedGrantReference | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM verified_grant_references WHERE reference_id = ?",
                (reference_id,),
            ).fetchone()
        return None if row is None else _verified_grant_reference(row)

    def verified_grants(
        self, *, include_revoked: bool = False, limit: int | None = None
    ) -> tuple[VerifiedGrantReference, ...]:
        """Read grant references in stable order, excluding revoked by default."""
        if limit is not None and (
            type(limit) is not int or not 0 < limit <= (1 << 63) - 1
        ):
            raise ValueError("grant reference limit must be a positive SQLite integer")
        where = "" if include_revoked else "WHERE revoked_at IS NULL"
        bounded = "" if limit is None else "LIMIT ?"
        with self.database.read() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM verified_grant_references
                {where} ORDER BY verified_at, reference_id {bounded}
                """,
                () if limit is None else (limit,),
            ).fetchall()
        return tuple(_verified_grant_reference(row) for row in rows)

    @staticmethod
    def _validate_verified_grant(grant: VerifiedGrantReference) -> None:
        _require_interval(grant.valid_from, grant.expires_at)
        if (
            grant.grant_type == "creator_account_binding"
            and grant.creator_account_id is None
        ):
            raise ValueError(
                "creator_account_binding requires an exact creator account"
            )
        if grant.approval_revision is not None and grant.approval_revision <= 0:
            raise ValueError("approval revision must be positive")
        token = grant.compact_jws
        if token is None:
            return
        if not isinstance(token, str) or not token.isascii():
            raise ValueError("retained grant must be a compact JWS")
        if len(token) > MAX_GRANT_CHARACTERS:
            raise ValueError("retained grant exceeds the contract maximum")
        if re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token) is None:
            raise ValueError("retained grant must be a compact JWS")
        if hashlib.sha256(token.encode("ascii")).hexdigest() != grant.grant_digest:
            raise ValueError("retained grant digest does not match")

    @staticmethod
    def _insert_verified_grant(
        connection: sqlite3.Connection, grant: VerifiedGrantReference
    ) -> None:
        if SQLiteAuthenticationStore._grant_has_hosted_tombstone(connection, grant):
            raise AuthenticationStateError("Verified grant authority is revoked")
        allowed_accounts = (
            None
            if grant.allowed_creator_account_ids is None
            else json.dumps(
                list(grant.allowed_creator_account_ids),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        membership_roles = (
            None
            if grant.membership_roles is None
            else json.dumps(
                list(grant.membership_roles),
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        connection.execute(
            """
            INSERT INTO verified_grant_references (
                reference_id, grant_identifier, grant_type, grant_digest,
                issuer, subject, installation_id, creator_account_id,
                valid_from, expires_at, verified_at, organization_id,
                installation_key_id, installation_key_jkt, membership_id,
                approval_id, approval_revision, entitlement_id, product_id,
                allowed_creator_account_ids, membership_roles, compact_jws
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                grant.reference_id,
                grant.grant_identifier,
                grant.grant_type,
                grant.grant_digest,
                grant.issuer,
                grant.subject,
                grant.installation_id,
                grant.creator_account_id,
                _time_text(grant.valid_from),
                _time_text(grant.expires_at),
                _time_text(grant.verified_at),
                grant.organization_id,
                grant.installation_key_id,
                grant.installation_key_jkt,
                grant.membership_id,
                grant.approval_id,
                grant.approval_revision,
                grant.entitlement_id,
                grant.product_id,
                allowed_accounts,
                membership_roles,
                grant.compact_jws,
            ),
        )
        if _is_older_than_ended_grant(connection, grant.reference_id):
            raise AuthenticationStateError("Verified grant is older than an ended one")
        SQLiteAuthenticationStore._ensure_scope(
            connection,
            RevocationKey(RevocationScopeType.VERIFIED_GRANT, grant.reference_id),
        )

    @capture_authority_change
    def register_agent_pairing(self, pairing: AgentPairing) -> None:
        grants = _unique(pairing.grant_reference_ids)
        with self.database.transaction() as connection:
            now = self._now()
            self._require_agent_grants(connection, grants, now, pairing)
            connection.execute(
                """
                INSERT INTO agent_pairings (
                    pairing_id, key_id, principal_id, creator_account_id,
                    agent_installation_id, external_issuer, external_subject,
                    installation_id, public_key, key_fingerprint, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pairing.pairing_id,
                    pairing.key_id,
                    pairing.principal_id,
                    pairing.creator_account_id,
                    pairing.agent_installation_id,
                    pairing.external_issuer,
                    pairing.external_subject,
                    pairing.installation_id,
                    pairing.public_key,
                    pairing.key_fingerprint,
                    _time_text(pairing.created_at),
                ),
            )
            connection.executemany(
                """
                INSERT INTO agent_pairing_grants(pairing_id, grant_reference_id)
                VALUES (?, ?)
                """,
                ((pairing.pairing_id, reference_id) for reference_id in grants),
            )
            self._ensure_scope(
                connection,
                RevocationKey(RevocationScopeType.AGENT_PAIRING, pairing.pairing_id),
            )
            self._increment_authorization_epoch(connection)

    @capture_authority_change
    def activate_agent_pairing(
        self, policy: RuntimePolicy, pairing_id: str
    ) -> bool:
        with self.database.transaction() as connection:
            instant = self._now()
            if not self._policy_is_current(connection, policy, instant):
                raise StaleRuntimePolicyError(
                    "Runtime policy authorization epoch is stale"
                )
            pairing = connection.execute(
                """
                SELECT * FROM agent_pairings
                WHERE pairing_id = ? AND activated_at IS NULL AND revoked_at IS NULL
                  AND pairing_generation IS NULL
                """,
                (pairing_id,),
            ).fetchone()
            if pairing is None:
                return False
            grants = self._pairing_grants(connection, pairing_id)
            self._require_agent_grants(connection, grants, instant, pairing)
            self._snapshot_revocations(
                connection, self._agent_keys(pairing, grants)
            )
            cursor = connection.execute(
                """
                UPDATE agent_pairings SET activated_at = ?
                WHERE pairing_id = ? AND activated_at IS NULL AND revoked_at IS NULL
                  AND created_at <= ?
                """,
                (_time_text(instant), pairing_id, _time_text(instant)),
            )
            if cursor.rowcount == 1:
                self._increment_authorization_epoch(connection)
                self._enqueue_onboarding_progress_in_transaction(
                    connection,
                    "account-bound",
                    event_id=_new_uuid7(instant),
                    correlation_id=_new_uuid7(instant),
                    occurred_at=instant,
                )
            return cursor.rowcount == 1

    def issue_webauthn_challenge(
        self, binding: WebAuthnChallengeBinding, *, expires_at: datetime
    ) -> IssuedChallenge:
        challenge_id, value, digest = _new_secret()
        keys = [RevocationKey(RevocationScopeType.PRINCIPAL, binding.principal_id)]
        if binding.credential_id is not None:
            keys.append(
                RevocationKey(
                    RevocationScopeType.WEBAUTHN_CREDENTIAL,
                    binding.credential_id,
                )
            )
        with self.database.transaction() as connection:
            now = self._now()
            _require_interval(now, expires_at)
            if binding.credential_id is not None:
                row = connection.execute(
                    """
                    SELECT principal_id, revoked_at FROM webauthn_credentials
                    WHERE credential_id = ?
                    """,
                    (binding.credential_id,),
                ).fetchone()
                if (
                    row is None
                    or row["principal_id"] != binding.principal_id
                    or row["revoked_at"] is not None
                ):
                    raise AuthenticationStateError("WebAuthn credential is not active")
            snapshots = self._snapshot_revocations(connection, keys)
            connection.execute(
                """
                INSERT INTO auth_challenges (
                    challenge_id, challenge_kind, secret_digest, principal_id,
                    credential_id, relying_party_id, expected_origin, saved_data_binding,
                    issued_at, expires_at
                ) VALUES (?, 'webauthn', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    challenge_id,
                    digest,
                    binding.principal_id,
                    binding.credential_id,
                    binding.relying_party_id,
                    binding.expected_origin,
                    binding.saved_data_binding,
                    _time_text(now),
                    _time_text(expires_at),
                ),
            )
            self._insert_bindings(connection, "challenge", challenge_id, snapshots)
            _remove_expired_challenges(connection, _time_text(now))
            self._increment_authorization_epoch(connection)
        return IssuedChallenge(challenge_id, value, expires_at)

    def issue_agent_challenge(
        self, binding: AgentChallengeBinding, *, expires_at: datetime
    ) -> IssuedChallenge:
        return self._issue_agent_challenge(binding, expires_at=expires_at)

    def issue_companion_challenge(
        self,
        session: CompanionSessionBinding,
        binding: AgentChallengeBinding,
        *,
        expires_at: datetime,
    ) -> IssuedChallenge:
        return self._issue_agent_challenge(
            binding, expires_at=expires_at, companion=session
        )

    def _issue_agent_challenge(
        self,
        binding: AgentChallengeBinding,
        *,
        expires_at: datetime,
        companion: CompanionSessionBinding | None = None,
    ) -> IssuedChallenge:
        if binding.ticket_purpose is TicketPurpose.BRIDGE_WEBSOCKET:
            raise ValueError("Agent challenge requires an Agent ticket purpose")
        challenge_id, value, digest = _new_secret()
        with self.database.transaction() as connection:
            now = self._now()
            _require_interval(now, expires_at)
            if companion is None:
                pairing, grants = self._require_pairing_current(
                    connection, binding.pairing_id, now
                )
            else:
                pairing, grants = self._require_companion_session_current(
                    connection, companion, now
                )
                if (
                    binding.pairing_id != companion.pairing_id
                    or expires_at > companion.expires_at
                ):
                    raise AuthenticationStateError(
                        "Companion challenge binding does not match"
                    )
            expected = (
                binding.principal_id,
                binding.creator_account_id,
                binding.agent_installation_id,
                binding.key_id,
            )
            actual = (
                pairing["principal_id"],
                pairing["creator_account_id"],
                pairing["agent_installation_id"],
                pairing["key_id"],
            )
            if expected != actual:
                raise AuthenticationStateError("Agent challenge binding does not match")
            keys = self._agent_keys(pairing, grants)
            snapshots = self._snapshot_revocations(connection, keys)
            connection.execute(
                """
                INSERT INTO auth_challenges (
                    challenge_id, challenge_kind, secret_digest, principal_id,
                    pairing_id, request_method, request_path, request_body_digest,
                    ticket_purpose, agent_installation_id, creator_account_id,
                    key_id, brain_audience, issued_at, expires_at, companion_session_id
                ) VALUES (?, 'agent', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    challenge_id,
                    digest,
                    binding.principal_id,
                    binding.pairing_id,
                    binding.request_method,
                    binding.request_path,
                    binding.request_body_digest,
                    binding.ticket_purpose.value,
                    binding.agent_installation_id,
                    binding.creator_account_id,
                    binding.key_id,
                    binding.brain_audience,
                    _time_text(now),
                    _time_text(expires_at),
                    None if companion is None else companion.session_id,
                ),
            )
            self._insert_bindings(connection, "challenge", challenge_id, snapshots)
            _remove_expired_challenges(connection, _time_text(now))
            self._increment_authorization_epoch(connection)
        return IssuedChallenge(challenge_id, value, expires_at)

    def consume_webauthn_challenge(
        self, value: str, binding: WebAuthnChallengeBinding
    ) -> ConsumedChallenge | None:
        expected = {
            "challenge_kind": "webauthn",
            "principal_id": binding.principal_id,
            "credential_id": binding.credential_id,
            "relying_party_id": binding.relying_party_id,
            "expected_origin": binding.expected_origin,
            "saved_data_binding": binding.saved_data_binding,
        }
        return self._consume_challenge(value, expected, ())

    def consume_agent_challenge(
        self, value: str, binding: AgentChallengeBinding
    ) -> ConsumedChallenge | None:
        return self._consume_agent_challenge(value, binding)

    def consume_companion_challenge(
        self,
        session: CompanionSessionBinding,
        value: str,
        binding: AgentChallengeBinding,
    ) -> ConsumedChallenge | None:
        return self._consume_agent_challenge(value, binding, companion=session)

    def _consume_agent_challenge(
        self,
        value: str,
        binding: AgentChallengeBinding,
        *,
        companion: CompanionSessionBinding | None = None,
    ) -> ConsumedChallenge | None:
        expected = {
            "challenge_kind": "agent",
            "principal_id": binding.principal_id,
            "pairing_id": binding.pairing_id,
            "request_method": binding.request_method,
            "request_path": binding.request_path,
            "request_body_digest": binding.request_body_digest,
            "ticket_purpose": binding.ticket_purpose.value,
            "agent_installation_id": binding.agent_installation_id,
            "creator_account_id": binding.creator_account_id,
            "key_id": binding.key_id,
            "brain_audience": binding.brain_audience,
            "companion_session_id": None if companion is None else companion.session_id,
        }
        with self.database.read() as connection:
            grants = (
                self._pairing_grants(connection, binding.pairing_id)
                if companion is None
                else companion.grant_reference_ids
            )
        return self._consume_challenge(value, expected, grants, companion=companion)

    def saved_data_owner(self, connection: sqlite3.Connection) -> SavedDataOwner | None:
        """Read retained proof of ownership; the old session secret is never accepted.

        Enrollment and successful full logins already commit the credential, account
        and verified grant receipts together. Older installations have the same proof.
        A later refusal, account reassignment or key change takes precedence.
        """
        owners = connection.execute("""
            SELECT DISTINCT s.credential_id, s.principal_id, s.creator_account_id,
                   c.installation_id, k.installation_key_id, k.installation_key_jkt,
                   g.organization_id, c.external_issuer, c.external_subject
            FROM bridge_sessions s
            JOIN webauthn_credentials c ON c.credential_id=s.credential_id
              AND c.principal_id=s.principal_id AND c.revoked_at IS NULL
            JOIN bridge_session_grants sg ON sg.session_id=s.session_id
            JOIN verified_grant_references g ON g.reference_id=sg.grant_reference_id
              AND g.creator_account_id=s.creator_account_id AND g.installation_id=c.installation_id
              AND g.issuer=c.external_issuer AND g.subject=c.external_subject
            JOIN installation_key_reference k ON k.singleton=1 AND k.activated_at IS NOT NULL
              AND k.installation_key_id=g.installation_key_id AND k.installation_key_jkt=g.installation_key_jkt
            WHERE s.role='creator' AND g.grant_type=? AND g.organization_id IS NOT NULL
              AND g.valid_from <= s.issued_at AND s.issued_at < g.expires_at
        """, (CREATOR_ACCOUNT_BINDING,)).fetchall()
        if len(owners) != 1:
            return None
        row = owners[0]
        owner = SavedDataOwner(row["credential_id"], row["principal_id"], row["creator_account_id"],
            row["installation_id"], row["installation_key_id"], row["installation_key_jkt"], row["organization_id"])
        return owner if self._saved_data_scope_current(
            connection, owner, external_issuer=row["external_issuer"], external_subject=row["external_subject"],
        ) else None

    def account_passkey_owner(
        self, connection: sqlite3.Connection, *, creator_account_id: str, installation_id: str,
        installation_key_jkt: str, credential_id: str, binding_digest: str,
    ) -> tuple[SavedDataOwner, str]:
        """Resolve the passkey's local owner from the grant committed by Connect."""
        rows = connection.execute(
            """
            SELECT g.issuer,g.subject,g.organization_id,k.installation_key_id
            FROM authorized_account_bindings a
            JOIN authorized_account_binding_grants ag ON ag.creator_account_id=a.creator_account_id
            JOIN verified_grant_references g ON g.reference_id=ag.grant_reference_id
            JOIN installation_key_reference k ON k.singleton=1 AND k.activated_at IS NOT NULL
            WHERE a.creator_account_id=? AND a.installation_id=? AND a.revoked_at IS NULL
              AND g.grant_type=? AND g.creator_account_id=a.creator_account_id
              AND g.installation_id=a.installation_id AND g.organization_id IS NOT NULL
              AND g.installation_key_id=k.installation_key_id AND g.installation_key_jkt=k.installation_key_jkt
              AND g.valid_from <= a.authorized_at AND a.authorized_at < g.expires_at
              AND k.installation_key_jkt=?
            """,
            (creator_account_id, installation_id, CREATOR_ACCOUNT_BINDING, installation_key_jkt),
        ).fetchall()
        if len(rows) != 1:
            raise AuthenticationStateError("Account passkey requires the committed creator connection")
        row = rows[0]
        owner = SavedDataOwner(
            credential_id, row["subject"], creator_account_id, installation_id, row["installation_key_id"],
            installation_key_jkt, row["organization_id"], account_passkey_binding=binding_digest,
        )
        if not self.account_passkey_owner_current(connection, owner, external_issuer=row["issuer"]):
            raise AuthenticationStateError("Account passkey creator authority changed")
        return owner, row["issuer"]

    def account_passkey_owner_current(
        self, connection: sqlite3.Connection, owner: SavedDataOwner, *, external_issuer: str,
    ) -> bool:
        account = connection.execute(
            """
            SELECT installation_id FROM authorized_account_bindings
            WHERE creator_account_id=? AND revoked_at IS NULL
            """,
            (owner.creator_account_id,),
        ).fetchone()
        return bool(
            account is not None and account["installation_id"] == owner.installation_id
            and self._saved_data_scope_current(
                connection, owner, external_issuer=external_issuer, external_subject=owner.principal_id,
            )
        )

    def _saved_data_scope_current(
        self, connection: sqlite3.Connection, owner: SavedDataOwner, *, external_issuer: str, external_subject: str,
    ) -> bool:
        """Keep the retained owner's latest authority and revocation checks shared."""
        account = connection.execute(
            "SELECT installation_id, revoked_at FROM authorized_account_bindings WHERE creator_account_id=?",
            (owner.creator_account_id,),
        ).fetchone()
        if account and (account["installation_id"] != owner.installation_id or account["revoked_at"]):
            return False
        scopes = (
            (RevocationScopeType.PRINCIPAL, owner.principal_id),
            (RevocationScopeType.PRINCIPAL, external_subject),
            (RevocationScopeType.CREATOR_ACCOUNT, owner.creator_account_id),
            (RevocationScopeType.INSTALLATION, owner.installation_id),
            (RevocationScopeType.WEBAUTHN_CREDENTIAL, owner.credential_id),
        )
        if any(self._scope_is_revoked(connection, RevocationKey(kind, value)) for kind, value in scopes):
            return False
        # Inspect the latest effective decision, even if it has since expired.
        # A role reduction or withdrawal must never uncover an older owner grant.
        now = _time_text(self._now())
        for kind in ACCOUNT_AUTHORITY_GRANT_TYPES:
            rows = connection.execute("""
                SELECT * FROM verified_grant_references
                WHERE installation_id=? AND grant_type=? AND valid_from <= ?
                  AND (grant_type != ? OR creator_account_id=?)
                ORDER BY valid_from DESC, verified_at DESC LIMIT 2
            """, (owner.installation_id, kind, now, CREATOR_ACCOUNT_BINDING, owner.creator_account_id)).fetchall()
            if not rows or (len(rows) > 1 and (rows[0]["valid_from"], rows[0]["verified_at"]) ==
                            (rows[1]["valid_from"], rows[1]["verified_at"])):
                return False
            grant = _verified_grant_reference(rows[0])
            if (rows[0]["revoked_at"] is not None or self._grant_is_withdrawn(connection, grant)
                or (grant.issuer, grant.subject) != (external_issuer, external_subject)
                or grant.organization_id != owner.organization_id
                or (grant.installation_key_id, grant.installation_key_jkt) !=
                   (owner.installation_key_id, owner.installation_key_jkt)):
                return False
            if kind == MEMBERSHIP_SNAPSHOT and (
                "owner" not in (grant.membership_roles or ())
                or owner.creator_account_id not in (grant.allowed_creator_account_ids or ())
            ):
                return False
        return True

    def issue_bridge_session(self, issue: BridgeSessionIssue) -> IssuedBridgeSession:
        with self.database.transaction() as connection:
            return self._issue_bridge_session(connection, issue)

    def _issue_bridge_session(
        self, connection: sqlite3.Connection, issue: BridgeSessionIssue
    ) -> IssuedBridgeSession:
        if self.desktop_lock_state(connection)[1]:
            raise AuthenticationStateError("The desktop is locked")
        if issue.role not in {"creator", "operator"}:
            raise ValueError("Bridge session role must be creator or operator")
        grants = _unique(issue.grant_reference_ids)
        session_id, session_value, session_digest = _new_secret()
        _, csrf_value, csrf_digest = _new_secret()
        now = self._now()
        _require_interval(now, issue.expires_at)
        credential = connection.execute(
            """
            SELECT principal_id, external_issuer, external_subject,
                   installation_id, revoked_at
            FROM webauthn_credentials WHERE credential_id = ?
            """,
            (issue.credential_id,),
        ).fetchone()
        if (
            credential is None
            or credential["principal_id"] != issue.principal_id
            or credential["revoked_at"] is not None
        ):
            raise AuthenticationStateError("WebAuthn credential is not active")
        self._require_bridge_grants(
            connection,
            grants,
            now,
            external_issuer=credential["external_issuer"],
            external_subject=credential["external_subject"],
            installation_id=credential["installation_id"],
            creator_account_id=issue.creator_account_id,
        )
        keys = [
            RevocationKey(RevocationScopeType.PRINCIPAL, issue.principal_id),
            RevocationKey(
                RevocationScopeType.CREATOR_ACCOUNT, issue.creator_account_id
            ),
            RevocationKey(
                RevocationScopeType.WEBAUTHN_CREDENTIAL, issue.credential_id
            ),
            RevocationKey(
                RevocationScopeType.INSTALLATION, credential["installation_id"]
            ),
            RevocationKey(RevocationScopeType.BRIDGE_SESSION, session_id),
            *self._grant_keys(grants),
        ]
        snapshots = self._snapshot_revocations(connection, keys)
        connection.execute(
            """
            INSERT INTO bridge_sessions (
                session_id, secret_digest, csrf_digest, credential_id,
                principal_id, creator_account_id, role, issued_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                session_digest,
                csrf_digest,
                issue.credential_id,
                issue.principal_id,
                issue.creator_account_id,
                issue.role,
                _time_text(now),
                _time_text(issue.expires_at),
            ),
        )
        self._insert_grants(
            connection, "bridge_session_grants", "session_id", session_id, grants
        )
        self._insert_bindings(connection, "bridge_session", session_id, snapshots)
        _remove_ended_sessions(connection, session_id, _time_text(now))
        self._increment_authorization_epoch(connection)
        policy = self._runtime_policy(
            connection,
            identity=AuthContext(
                principal_id=issue.principal_id,
                creator_account_id=issue.creator_account_id,
                role=issue.role,  # type: ignore[arg-type]
                session_id=session_id,
                session_expires_at=int(issue.expires_at.timestamp()),
            ),
            expires_at=issue.expires_at,
            revocations=snapshots,
            grant_reference_ids=grants,
        )
        return IssuedBridgeSession(
            session_id,
            session_value,
            csrf_value,
            policy,
        )

    def read_bridge_session(
        self, session_value: str, *, csrf_value: str | None = None
    ) -> ActiveBridgeSession | None:
        with self.database.read() as connection:
            return self._read_bridge_session(connection, session_value, now=self._now(), csrf_value=csrf_value)

    def _read_bridge_session(self, connection, session_value, *, now, csrf_value=None):
        row = connection.execute(
            """
            SELECT * FROM bridge_sessions WHERE secret_digest = ?
            """,
            (_secret_digest(session_value),),
        ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        if csrf_value is not None and row["csrf_digest"] != _secret_digest(csrf_value):
            return None
        policy = self._runtime_policy(
            connection,
            identity=AuthContext(
                principal_id=row["principal_id"],
                creator_account_id=row["creator_account_id"],
                role=row["role"],
                session_id=row["session_id"],
                session_expires_at=int(_parse_time(row["expires_at"]).timestamp()),
            ),
            expires_at=_parse_time(row["expires_at"]),
            revocations=self._object_revocations(
                connection, "bridge_session", row["session_id"]
            ),
            grant_reference_ids=self._session_grants(
                connection, row["session_id"]
            ),
        )
        if not self._policy_is_current(connection, policy, now):
            return None
        return ActiveBridgeSession(row["session_id"], policy)

    def issue_ticket(self, issue: TicketIssue) -> IssuedTicket:
        return self._issue_ticket(issue)

    def issue_companion_ticket(
        self, session: CompanionSessionBinding, issue: TicketIssue
    ) -> IssuedTicket:
        if issue.purpose is TicketPurpose.BRIDGE_WEBSOCKET:
            raise AuthenticationStateError(
                "Companion session cannot issue a Bridge ticket"
            )
        return self._issue_ticket(issue, companion=session)

    def _issue_ticket(
        self, issue: TicketIssue, *, companion: CompanionSessionBinding | None = None
    ) -> IssuedTicket:
        self._validate_ticket_issue(issue)
        ticket_id, value, digest = _new_secret()
        with self.database.transaction() as connection:
            now = self._now()
            _require_interval(now, issue.expires_at)
            if issue.purpose is TicketPurpose.BRIDGE_WEBSOCKET:
                parent = self._require_session_current(
                    connection, issue.parent_session_id or "", now
                )
                actual = (
                    parent["principal_id"],
                    parent["creator_account_id"],
                    parent["role"],
                )
                grants = self._session_grants(connection, parent["session_id"])
                if issue.expires_at > _parse_time(parent["expires_at"]):
                    raise AuthenticationStateError(
                        "Ticket cannot outlive its Bridge session"
                    )
                keys = self._object_keys(
                    connection, "bridge_session", parent["session_id"]
                )
            else:
                if companion is None:
                    parent, grants = self._require_pairing_current(
                        connection, issue.parent_pairing_id or "", now
                    )
                else:
                    parent, grants = self._require_companion_session_current(
                        connection, companion, now
                    )
                    if (
                        issue.parent_pairing_id != companion.pairing_id
                        or issue.expires_at > companion.expires_at
                    ):
                        raise AuthenticationStateError(
                            "Companion ticket binding does not match"
                        )
                actual = (
                    parent["principal_id"],
                    parent["creator_account_id"],
                    issue.role,
                )
                keys = self._agent_keys(parent, grants)
                if (
                    issue.expected_agent_installation_id
                    != parent["agent_installation_id"]
                ):
                    raise AuthenticationStateError(
                        "Ticket Agent installation does not match pairing"
                    )
            expected = (issue.principal_id, issue.creator_account_id, issue.role)
            if actual != expected:
                raise AuthenticationStateError("Ticket parent binding does not match")
            keys = [
                *keys,
                *self._grant_keys(grants),
            ]
            snapshots = self._snapshot_revocations(connection, keys)
            connection.execute(
                """
                INSERT INTO runtime_tickets (
                    ticket_id, secret_digest, purpose, principal_id, role,
                    creator_account_id, parent_session_id, parent_pairing_id,
                    expected_bridge_session_id, expected_agent_installation_id,
                    issued_at, expires_at, companion_session_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket_id,
                    digest,
                    issue.purpose.value,
                    issue.principal_id,
                    issue.role,
                    issue.creator_account_id,
                    issue.parent_session_id,
                    issue.parent_pairing_id,
                    issue.expected_bridge_session_id,
                    issue.expected_agent_installation_id,
                    _time_text(now),
                    _time_text(issue.expires_at),
                    None if companion is None else companion.session_id,
                ),
            )
            self._insert_grants(
                connection, "runtime_ticket_grants", "ticket_id", ticket_id, grants
            )
            self._insert_bindings(connection, "ticket", ticket_id, snapshots)
            _remove_expired_tickets(connection, _time_text(now))
            self._increment_authorization_epoch(connection)
        return IssuedTicket(ticket_id, value, issue.expires_at)

    def consume_ticket(
        self, value: str, binding: TicketBinding
    ) -> ConsumedTicket | None:
        return self._consume_ticket(value, binding)

    def consume_companion_ticket(
        self, session: CompanionSessionBinding, value: str, binding: TicketBinding
    ) -> ConsumedTicket | None:
        return self._consume_ticket(value, binding, companion=session)

    def _consume_ticket(
        self,
        value: str,
        binding: TicketBinding,
        *,
        companion: CompanionSessionBinding | None = None,
    ) -> ConsumedTicket | None:
        with self.database.transaction() as connection:
            now = self._now()
            row = connection.execute(
                "SELECT * FROM runtime_tickets WHERE secret_digest = ?",
                (_secret_digest(value),),
            ).fetchone()
            if row is None:
                return None
            if row["companion_session_id"] != (
                None if companion is None else companion.session_id
            ):
                return None
            if companion is not None:
                self._require_companion_session_current(connection, companion, now)
                if row["parent_pairing_id"] != companion.pairing_id:
                    return None
            expected = (
                binding.purpose.value,
                binding.creator_account_id,
                binding.role,
                binding.expected_bridge_session_id,
                binding.expected_agent_installation_id,
            )
            actual = (
                row["purpose"],
                row["creator_account_id"],
                row["role"],
                row["expected_bridge_session_id"],
                row["expected_agent_installation_id"],
            )
            grants = self._ticket_grants(connection, row["ticket_id"])
            policy = self._runtime_policy(
                connection,
                identity=AuthContext(
                    principal_id=row["principal_id"],
                    creator_account_id=row["creator_account_id"],
                    role=row["role"],
                ),
                expires_at=_parse_time(row["expires_at"]),
                revocations=self._object_revocations(
                    connection, "ticket", row["ticket_id"]
                ),
                grant_reference_ids=grants,
            )
            if (
                expected != actual
                or row["consumed_at"] is not None
                or row["invalidated_at"] is not None
                or not self._policy_is_current(connection, policy, now)
            ):
                return None
            cursor = connection.execute(
                """
                UPDATE runtime_tickets SET consumed_at = ?
                WHERE ticket_id = ? AND consumed_at IS NULL AND invalidated_at IS NULL
                """,
                (_time_text(now), row["ticket_id"]),
            )
            if cursor.rowcount != 1:
                return None
            self._increment_authorization_epoch(connection)
            policy = self._runtime_policy(
                connection,
                identity=policy.identity,
                expires_at=policy.expires_at,
                revocations=policy.revocations,
                grant_reference_ids=policy.signed_object_reference_ids,
            )
            return ConsumedTicket(
                row["ticket_id"],
                TicketPurpose(row["purpose"]),
                row["parent_session_id"],
                row["parent_pairing_id"],
                policy,
            )

    def runtime_policy_is_current(self, policy: RuntimePolicy) -> bool:
        with self.database.read() as connection:
            return self._policy_is_current(connection, policy, self._now())

    def companion_session_policy(
        self, session: CompanionSessionBinding
    ) -> RuntimePolicy:
        with self.database.transaction() as connection:
            return self._companion_session_policy(connection, session)

    @contextmanager
    def companion_session_operation(self, session: CompanionSessionBinding):
        """Serialize a synchronous protected write with all auth revocations."""
        with self.database.transaction() as connection:
            yield self._companion_session_policy(connection, session)

    def close_companion_session(self, session_id: str) -> None:
        with self.database.transaction() as connection:
            now = _time_text(self._now())
            for table in ("auth_challenges", "runtime_tickets"):
                connection.execute(
                    f"UPDATE {table} SET invalidated_at = COALESCE(invalidated_at, ?) "
                    "WHERE companion_session_id = ? AND consumed_at IS NULL",
                    (now, session_id),
                )
            self._increment_authorization_epoch(connection)

    def record_companion_configuration(self, session: CompanionSessionBinding, *, current: Callable[[], bool]) -> bool:
        """Record a current configuration echo once for the exact authenticated pairing."""
        with self.database.transaction() as connection:
            now = self._now()
            pairing, _ = self._require_companion_session_current(connection, session, now)
            recorded = pairing["first_configuration_at"] or pairing["companion_confirmation_method"] != "browser_verified"
            if recorded and connection.execute(
                "SELECT 1 FROM onboarding_progress_outbox WHERE milestone='first-capture-ready'"
            ).fetchone():
                return False
            connection._configuration_proof = (session, current)
            if recorded:
                return False
            connection.execute(
                "INSERT INTO pending_pairing_progress VALUES (?, ?) ON CONFLICT(creator_account_id) "
                "DO UPDATE SET configuration_pin=excluded.configuration_pin",
                (session.creator_account_id, session.pairing_id),
            )
            return connection.execute(
                "UPDATE agent_pairings SET first_configuration_at=? WHERE pairing_id=? "
                "AND companion_confirmation_method='browser_verified' AND first_configuration_at IS NULL",
                (_time_text(now), session.pairing_id),
            ).rowcount == 1

    def _companion_session_policy(
        self, connection: sqlite3.Connection, session: CompanionSessionBinding
    ) -> RuntimePolicy:
        row, grants = self._require_companion_session_current(
            connection, session, self._now()
        )
        return self._runtime_policy(
            connection,
            identity=AuthContext(
                principal_id=session.principal_id,
                creator_account_id=session.creator_account_id,
                role="agent",
                session_id=session.session_id,
            ),
            expires_at=session.expires_at,
            revocations=self._snapshot_revocations(
                connection, self._agent_keys(row, grants)
            ),
            grant_reference_ids=grants,
        )

    def _require_companion_session_current(
        self,
        connection: sqlite3.Connection,
        session: CompanionSessionBinding,
        now: datetime,
    ) -> tuple[sqlite3.Row, tuple[str, ...]]:
        row = connection.execute(
            "SELECT * FROM agent_pairings WHERE pairing_id = ?", (session.pairing_id,)
        ).fetchone()
        if (
            self.desktop_lock_state(connection)[1]
            or now >= session.expires_at
            or row is None
            or row["revoked_at"] is not None
            or row["pairing_generation"] != session.generation
            or row["pairing_digest"] != session.pairing_digest
            or row["protected_brain_noise_static_private_key"] is None
            or row["principal_id"] != session.principal_id
            or row["creator_account_id"] != session.creator_account_id
            or row["agent_installation_id"] != session.agent_installation_id
        ):
            raise AuthenticationStateError("Companion session authority is unavailable")
        grants = _unique(session.grant_reference_ids)
        if len(grants) != 2:
            raise AuthenticationStateError(
                "Companion session grant authority is invalid"
            )
        self._require_retained_pairing_grants(connection, grants, now)
        self._require_agent_grants(connection, grants, now, row)
        for reference_id in grants:
            grant = connection.execute(
                "SELECT * FROM verified_grant_references WHERE reference_id = ?",
                (reference_id,),
            ).fetchone()
            if any(
                grant[field] != row[pinned]
                for field, pinned in (
                    ("organization_id", "companion_organization_id"),
                    ("installation_key_id", "companion_installation_key_id"),
                    ("installation_key_jkt", "companion_installation_key_jkt"),
                )
            ):
                raise AuthenticationStateError(
                    "Companion session grant identity changed"
                )
            if session.expires_at > _parse_time(str(grant["expires_at"])):
                raise AuthenticationStateError(
                    "Companion session exceeds grant lifetime"
                )
        key = connection.execute(
            "SELECT * FROM installation_key_reference WHERE singleton = 1 AND activated_at IS NOT NULL"
        ).fetchone()
        if key is None or any(
            key[field] != row[pinned]
            for field, pinned in (
                ("installation_key_id", "companion_installation_key_id"),
                ("installation_key_jkt", "companion_installation_key_jkt"),
            )
        ):
            raise AuthenticationStateError(
                "Companion session installation identity changed"
            )
        approved = connection.execute(
            "SELECT 1 FROM authorized_account_bindings AS binding "
            "JOIN provisioning_candidates AS candidate ON candidate.association_request_id = binding.association_request_id "
            "WHERE binding.creator_account_id = ? AND binding.installation_id = ? "
            "AND binding.revoked_at IS NULL AND candidate.state = 'approved' "
            "AND candidate.creator_account_id = binding.creator_account_id "
            "AND candidate.installation_id = binding.installation_id AND candidate.organization_id = ?",
            (
                row["creator_account_id"],
                row["installation_id"],
                row["companion_organization_id"],
            ),
        ).fetchone()
        if approved is None:
            raise AuthenticationStateError(
                "Companion session account authority is unavailable"
            )
        self._snapshot_revocations(connection, self._agent_keys(row, grants))
        return row, grants

    def build_runtime_policy_from_grants(
        self,
        identity: AuthContext,
        grant_reference_ids: tuple[str, ...],
        *,
        connection: sqlite3.Connection | None = None,
    ) -> RuntimePolicy:
        references = _unique(grant_reference_ids)
        if not references:
            raise ValueError("runtime policy requires verified grant references")
        if connection is not None and (not self.database.owns_connection(connection) or not connection.in_transaction):
            raise ValueError("Runtime policy requires an owned authentication snapshot")
        with nullcontext(connection) if connection is not None else self.database.read() as connection:
            if identity.role == "agent" and self.desktop_lock_state(connection)[1]:
                raise AuthenticationStateError("The desktop is locked")
            now = self._now()
            rows = [
                connection.execute(
                    """
                    SELECT reference_id, grant_type, creator_account_id,
                           allowed_creator_account_ids, expires_at, organization_id,
                           installation_id, installation_key_id, installation_key_jkt
                    FROM verified_grant_references
                    WHERE reference_id = ?
                    """,
                    (reference_id,),
                ).fetchone()
                for reference_id in references
            ]
            if any(row is None for row in rows) or not self._grants_are_current(
                connection, references, now
            ):
                raise AuthenticationStateError(
                    "Runtime policy verified grants are not current"
                )
            for row in rows:
                if row is None:
                    raise AuthenticationStateError(
                        "Runtime policy verified grant is unavailable"
                    )
                scoped_account = row["creator_account_id"]
                if (
                    scoped_account is not None
                    and scoped_account != identity.creator_account_id
                ):
                    raise AuthenticationStateError(
                        "Runtime policy verified grant has a different account scope"
                    )
                allowed = row["allowed_creator_account_ids"]
                if allowed is not None:
                    values = json.loads(allowed)
                    if identity.creator_account_id not in values:
                        raise AuthenticationStateError(
                            "Runtime policy membership does not allow the account"
                        )
            expiry = min(_parse_time(row["expires_at"]) for row in rows if row)
            revocations = tuple(
                RevocationObservation(
                    scope_type=RevocationScopeType.VERIFIED_GRANT.value,
                    scope_id=reference_id,
                    version=self._revocation_version(connection, key),
                )
                for reference_id in references
                for key in (
                    RevocationKey(
                        RevocationScopeType.VERIFIED_GRANT,
                        reference_id,
                    ),
                )
            )
            grant_types = tuple(sorted(str(row["grant_type"]) for row in rows if row))
            identity_authority: IdentityAccountAuthority | None = None
            if set(ACCOUNT_AUTHORITY_GRANT_TYPES).issubset(grant_types):
                authority_rows = [
                    row
                    for row in rows
                    if row is not None
                    and row["grant_type"] in ACCOUNT_AUTHORITY_GRANT_TYPES
                ]
                modern_bindings = all(
                    row["organization_id"] is not None
                    and row["installation_key_id"] is not None
                    and row["installation_key_jkt"] is not None
                    for row in authority_rows
                )
                bindings = {
                    (
                        row["organization_id"],
                        row["installation_id"],
                        row["installation_key_id"],
                        row["installation_key_jkt"],
                    )
                    for row in authority_rows
                }
                if modern_bindings and len(bindings) != 1:
                    raise AuthenticationStateError(
                        "Runtime policy identity/account authority bindings are inconsistent"
                    )
                if modern_bindings:
                    organization_id, installation_id, key_id, key_jkt = next(iter(bindings))
                    identity_authority = IdentityAccountAuthority(
                        organization_id=str(organization_id),
                        installation_id=str(installation_id),
                        installation_key_id=str(key_id),
                        installation_key_jkt=str(key_jkt),
                        grant_reference_ids=tuple(
                            str(row["reference_id"])
                            for row in rows
                            if row is not None
                            and row["grant_type"] in ACCOUNT_AUTHORITY_GRANT_TYPES
                        ),
                        grant_types=tuple(
                            sorted(
                                str(row["grant_type"])
                                for row in rows
                                if row is not None
                                and row["grant_type"] in ACCOUNT_AUTHORITY_GRANT_TYPES
                            )
                        ),
                    )
            return self._runtime_policy(
                connection,
                identity=identity,
                expires_at=expiry,
                revocations=revocations,
                grant_reference_ids=references,
                identity_authority=identity_authority,
            )

    def build_runtime_policy_with_capability(
        self,
        identity: AuthContext,
        grant_reference_ids: tuple[str, ...],
        capability_reference_id: str,
        *,
        connection: sqlite3.Connection | None = None,
    ) -> RuntimePolicy:
        policy = self.build_runtime_policy_from_grants(identity, grant_reference_ids, connection=connection)
        with nullcontext(connection) if connection is not None else self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM capability_license_references WHERE reference_id = ?",
                (capability_reference_id,),
            ).fetchone()
            if row is None:
                raise AuthenticationStateError("CapabilityLicense reference is unavailable")
            reference = _verified_capability_license_reference(row)
            if self._authorization_epoch(connection) != policy.authorization_epoch:
                raise AuthenticationStateError("Runtime policy authority changed during composition")
        authority = CapabilityLicenseAuthority(
            reference_id=reference.reference_id,
            object_digest=reference.object_digest,
            license_id=reference.license_id,
            issuance_id=reference.issuance_id,
            subject=reference.subject,
            organization_id=reference.organization_id,
            installation_id=reference.installation_id,
            installation_key_id=reference.installation_key_id,
            installation_key_jkt=reference.installation_key_jkt,
            seat_id=reference.seat_id,
            seat_scope=reference.seat_scope,
            capability=reference.capability,
            licensed_major_version=reference.licensed_major_version,
            compatible_artifact_family=reference.compatible_artifact_family,
            update_rights=reference.update_rights,
            fallback_major_versions=reference.fallback_major_versions,
            signer_kid=reference.signer_kid,
        )
        return replace(
            policy,
            signed_object_digests=_unique((*policy.signed_object_digests, reference.object_digest)),
            commercial_authority=authority,
        )

    @capture_authority_change
    def revoke(self, key: RevocationKey, *, reason: str | None = None) -> int:
        with self.database.transaction() as connection:
            version = self._revoke_in_transaction(connection, key, reason=reason)
            self._increment_authorization_epoch(connection)
            return version

    def _revoke_in_transaction(
        self,
        connection: sqlite3.Connection,
        key: RevocationKey,
        *,
        reason: str | None,
    ) -> int:
        timestamp = _time_text(self._now())
        connection.execute(
            """
            INSERT INTO auth_revocation_state (
                scope_type, scope_id, version, revoked_at, reason
            ) VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(scope_type, scope_id) DO UPDATE SET
                version = auth_revocation_state.version + 1,
                revoked_at = excluded.revoked_at,
                reason = excluded.reason
            """,
            (key.scope_type.value, key.scope_id, timestamp, reason),
        )
        for table, object_type, id_column, invalidated_column in (
            ("bridge_sessions", "bridge_session", "session_id", "revoked_at"),
            ("auth_challenges", "challenge", "challenge_id", "invalidated_at"),
            ("runtime_tickets", "ticket", "ticket_id", "invalidated_at"),
        ):
            connection.execute(
                f"""
                UPDATE {table} SET {invalidated_column} = COALESCE({invalidated_column}, ?)
                WHERE {id_column} IN (
                    SELECT object_id FROM auth_revocation_bindings
                    WHERE object_type = ? AND scope_type = ? AND scope_id = ?
                )
                """,
                (timestamp, object_type, key.scope_type.value, key.scope_id),
            )
        direct_table = {
            RevocationScopeType.WEBAUTHN_CREDENTIAL: (
                "webauthn_credentials",
                "credential_id",
            ),
            RevocationScopeType.AGENT_PAIRING: ("agent_pairings", "pairing_id"),
            RevocationScopeType.BRIDGE_SESSION: ("bridge_sessions", "session_id"),
            RevocationScopeType.VERIFIED_GRANT: (
                "verified_grant_references",
                "reference_id",
            ),
        }.get(key.scope_type)
        if direct_table is not None:
            table, id_column = direct_table
            # A revoked grant may no longer authorize a companion session, so the
            # retained bytes are erased by the statement that revokes it. Refresh
            # supersedes through this path too, leaving only the replacement current.
            cleared = {
                "verified_grant_references": ", compact_jws = NULL",
                "agent_pairings": ", protected_brain_noise_static_private_key = NULL",
            }.get(table, "")
            connection.execute(
                f"UPDATE {table} SET revoked_at = COALESCE(revoked_at, ?){cleared} "
                f"WHERE {id_column} = ?",
                (timestamp, key.scope_id),
            )
        # A scope that advances over a grant withdraws that grant's authority to
        # open a companion session, so its retained bytes go with it even though
        # the reference itself stays the authorization record it always was.
        scoped_column = {
            RevocationScopeType.CREATOR_ACCOUNT: "creator_account_id",
            RevocationScopeType.INSTALLATION: "installation_id",
        }.get(key.scope_type)
        if scoped_column is not None:
            connection.execute(
                f"UPDATE verified_grant_references SET compact_jws = NULL "
                f"WHERE {scoped_column} = ? AND compact_jws IS NOT NULL",
                (key.scope_id,),
            )
        # Staging keys cannot survive withdrawal of their frozen authority,
        # including the interval between confirmation and final admission.
        window_scope = {
            RevocationScopeType.INSTALLATION: "? IN (installation_id, agent_installation_id)",
            RevocationScopeType.CREATOR_ACCOUNT: "creator_account_id = ?",
            RevocationScopeType.PRINCIPAL: "? IN (confirmation_principal_id, opening_principal_id)",
            RevocationScopeType.BRIDGE_SESSION: "? IN (confirmation_session_id, opening_session_id)",
            RevocationScopeType.VERIFIED_GRANT: (
                "? IN (installation_grant_reference_id, creator_account_binding_reference_id)"
            ),
        }.get(key.scope_type)
        connection.execute(
            f"""
                UPDATE companion_pairing_windows
                SET state = 'revoked', version = version + 1,
                    wrapped_brain_noise_private_key = NULL,
                    confirmation_principal_id = NULL,
                    confirmation_session_id = NULL, confirmed_at = NULL,
                    terminal_at = ?, terminal_reason = 'authority_revoked'
                WHERE state IN ('open', 'offered', 'awaiting_confirmation', 'confirmed')
                  AND (({window_scope or '0'}) OR confirmation_session_id IN (
                      SELECT session_id FROM bridge_sessions WHERE revoked_at IS NOT NULL
                  ) OR opening_session_id IN (
                      SELECT session_id FROM bridge_sessions WHERE revoked_at IS NOT NULL
                  ))
                """,
            (timestamp, key.scope_id) if window_scope is not None else (timestamp,),
        )
        # Pins outlive the confirming browser session and ordinary grant refresh,
        # but explicit identity, account, installation, or pin revocation erases
        # the private Noise key in the same transaction that invalidates tickets.
        pin_scope = {
            RevocationScopeType.INSTALLATION: "? IN (installation_id, agent_installation_id)",
            RevocationScopeType.CREATOR_ACCOUNT: "creator_account_id = ?",
            RevocationScopeType.PRINCIPAL: "? IN (principal_id, confirmation_principal_id)",
        }.get(key.scope_type)
        if pin_scope is not None:
            connection.execute(
                f"UPDATE agent_pairings SET revoked_at = COALESCE(revoked_at, ?), "
                f"protected_brain_noise_static_private_key = NULL "
                f"WHERE pairing_generation IS NOT NULL AND ({pin_scope})",
                (timestamp, key.scope_id),
            )
        return self._revocation_version(connection, key)

    def revocation_version(self, key: RevocationKey) -> int:
        with self.database.read() as connection:
            return self._revocation_version(connection, key)

    def scope_is_revoked(self, key: RevocationKey) -> bool:
        """Report whether one revocation scope has been revoked."""

        with self.database.read() as connection:
            return self._scope_is_revoked(connection, key)

    @staticmethod
    def _scope_is_revoked(connection: sqlite3.Connection, key: RevocationKey) -> bool:
        row = connection.execute(
            """
            SELECT revoked_at FROM auth_revocation_state
            WHERE scope_type = ? AND scope_id = ?
            """,
            (key.scope_type.value, key.scope_id),
        ).fetchone()
        return row is not None and row["revoked_at"] is not None

    @staticmethod
    def _revocation_version(connection: sqlite3.Connection, key: RevocationKey) -> int:
        row = connection.execute(
            """
            SELECT version FROM auth_revocation_state
            WHERE scope_type = ? AND scope_id = ?
            """,
            (key.scope_type.value, key.scope_id),
        ).fetchone()
        return 0 if row is None else int(row["version"])

    def _consume_challenge(
        self,
        value: str,
        expected: dict[str, object],
        grants: tuple[str, ...],
        *, companion: CompanionSessionBinding | None = None,
    ) -> ConsumedChallenge | None:
        with self.database.transaction() as connection:
            return self._consume_challenge_in_transaction(
                connection, value, expected, grants, companion=companion
            )

    def _consume_challenge_in_transaction(
        self, connection: sqlite3.Connection, value: str,
        expected: dict[str, object], grants: tuple[str, ...],
        *, companion: CompanionSessionBinding | None = None,
    ) -> ConsumedChallenge | None:
        now = self._now()
        if companion is not None:
            self._require_companion_session_current(connection, companion, now)
        row = connection.execute(
            "SELECT * FROM auth_challenges WHERE secret_digest = ?",
            (_secret_digest(value),),
        ).fetchone()
        if row is None or any(row[key] != value for key, value in expected.items()):
            return None
        revocations = self._object_revocations(
            connection, "challenge", row["challenge_id"]
        )
        if (
            row["consumed_at"] is not None
            or row["invalidated_at"] is not None
            or not self._authorization_inputs_are_current(
                connection,
                expires_at=_parse_time(row["expires_at"]),
                grant_reference_ids=grants,
                revocations=revocations,
                now=now,
            )
        ):
            return None
        cursor = connection.execute(
            """
            UPDATE auth_challenges SET consumed_at = ?
            WHERE challenge_id = ? AND consumed_at IS NULL AND invalidated_at IS NULL
            """,
            (_time_text(now), row["challenge_id"]),
        )
        if cursor.rowcount != 1:
            return None
        self._increment_authorization_epoch(connection)
        return ConsumedChallenge(row["challenge_id"])

    def _require_session_current(
        self, connection: sqlite3.Connection, session_id: str, now: datetime
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM bridge_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None or row["revoked_at"] is not None:
            raise AuthenticationStateError("Bridge session is not active")
        policy = self._runtime_policy(
            connection,
            identity=AuthContext(
                principal_id=row["principal_id"],
                creator_account_id=row["creator_account_id"],
                role=row["role"],
                session_id=session_id,
                session_expires_at=int(_parse_time(row["expires_at"]).timestamp()),
            ),
            expires_at=_parse_time(row["expires_at"]),
            revocations=self._object_revocations(
                connection, "bridge_session", session_id
            ),
            grant_reference_ids=self._session_grants(connection, session_id),
        )
        if not self._policy_is_current(connection, policy, now):
            raise AuthenticationStateError("Bridge session is not active")
        return row

    def _require_pairing_current(
        self, connection: sqlite3.Connection, pairing_id: str, now: datetime
    ) -> tuple[sqlite3.Row, tuple[str, ...]]:
        row = connection.execute(
            "SELECT * FROM agent_pairings WHERE pairing_id = ?", (pairing_id,)
        ).fetchone()
        grants = self._pairing_grants(connection, pairing_id)
        if (
            row is None
            or row["pairing_generation"] is not None
            or row["activated_at"] is None
            or _parse_time(row["activated_at"]) > now
            or row["revoked_at"] is not None
        ):
            raise AuthenticationStateError("Agent pairing is not active")
        self._require_agent_grants(connection, grants, now, row)
        keys = self._agent_keys(row, grants)
        snapshots = self._snapshot_revocations(connection, keys)
        if any(snapshot.version != 0 for snapshot in snapshots):
            raise AuthenticationStateError("Agent pairing is revoked")
        return row, grants

    def _snapshot_revocations(
        self, connection: sqlite3.Connection, keys: Iterable[RevocationKey]
    ) -> tuple[RevocationObservation, ...]:
        snapshots: list[RevocationObservation] = []
        for key in _unique_keys(keys):
            self._ensure_scope(connection, key)
            row = connection.execute(
                """
                SELECT version, revoked_at FROM auth_revocation_state
                WHERE scope_type = ? AND scope_id = ?
                """,
                (key.scope_type.value, key.scope_id),
            ).fetchone()
            if row["revoked_at"] is not None:
                raise AuthenticationStateError("Authentication scope is revoked")
            snapshots.append(
                RevocationObservation(
                    key.scope_type.value,
                    key.scope_id,
                    int(row["version"]),
                )
            )
        return tuple(snapshots)

    @staticmethod
    def _ensure_scope(connection: sqlite3.Connection, key: RevocationKey) -> None:
        connection.execute(
            """
            INSERT OR IGNORE INTO auth_revocation_state(scope_type, scope_id, version)
            VALUES (?, ?, 0)
            """,
            (key.scope_type.value, key.scope_id),
        )

    @staticmethod
    def _insert_bindings(
        connection: sqlite3.Connection,
        object_type: str,
        object_id: str,
        snapshots: tuple[RevocationObservation, ...],
    ) -> None:
        connection.executemany(
            """
            INSERT INTO auth_revocation_bindings (
                object_type, object_id, scope_type, scope_id, observed_version
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                (
                    object_type,
                    object_id,
                    snapshot.scope_type,
                    snapshot.scope_id,
                    snapshot.version,
                )
                for snapshot in snapshots
            ),
        )

    @staticmethod
    def _insert_grants(
        connection: sqlite3.Connection,
        table: str,
        id_column: str,
        object_id: str,
        grants: tuple[str, ...],
    ) -> None:
        connection.executemany(
            f"INSERT INTO {table}({id_column}, grant_reference_id) VALUES (?, ?)",
            ((object_id, reference_id) for reference_id in grants),
        )

    def _require_grants_current(
        self,
        connection: sqlite3.Connection,
        grants: tuple[str, ...],
        now: datetime,
    ) -> None:
        if not self._grants_are_current(connection, grants, now):
            raise AuthenticationStateError("Verified grant reference is not current")

    def _require_grants_for_account(
        self,
        connection: sqlite3.Connection,
        grants: tuple[str, ...],
        now: datetime,
        creator_account_id: str,
    ) -> None:
        self._require_grants_current(connection, grants, now)
        for reference_id in grants:
            row = connection.execute(
                """
                SELECT grant_type, creator_account_id
                FROM verified_grant_references
                WHERE reference_id = ?
                """,
                (reference_id,),
            ).fetchone()
            stored_account = row["creator_account_id"]
            exact_binding_mismatch = (
                row["grant_type"] == CREATOR_ACCOUNT_BINDING
                and stored_account != creator_account_id
            )
            scoped_reference_mismatch = (
                row["grant_type"] != CREATOR_ACCOUNT_BINDING
                and stored_account not in {None, creator_account_id}
            )
            if exact_binding_mismatch or scoped_reference_mismatch:
                raise AuthenticationStateError(
                    "Verified grant reference has a different creator account"
                )

    def _require_bridge_grants(
        self,
        connection: sqlite3.Connection,
        grants: tuple[str, ...],
        now: datetime,
        *,
        external_issuer: str,
        external_subject: str,
        installation_id: str,
        creator_account_id: str,
    ) -> None:
        self._require_grants_for_account(
            connection, grants, now, creator_account_id
        )
        self._require_grant_types(connection, grants, ACCOUNT_AUTHORITY_GRANT_TYPES)
        for reference_id in grants:
            row = connection.execute(
                """
                SELECT issuer, subject, installation_id
                FROM verified_grant_references WHERE reference_id = ?
                """,
                (reference_id,),
            ).fetchone()
            if (
                row["issuer"] != external_issuer
                or row["subject"] != external_subject
                or row["installation_id"] != installation_id
            ):
                raise AuthenticationStateError(
                    "Verified grant reference does not match the local credential"
                )

    def _require_agent_grants(
        self,
        connection: sqlite3.Connection,
        grants: tuple[str, ...],
        now: datetime,
        pairing: AgentPairing | sqlite3.Row,
    ) -> None:
        creator_account_id = _record_value(pairing, "creator_account_id")
        external_issuer = _record_value(pairing, "external_issuer")
        external_subject = _record_value(pairing, "external_subject")
        installation_id = _record_value(pairing, "installation_id")
        self._require_grants_for_account(
            connection, grants, now, creator_account_id
        )
        self._require_grant_types(connection, grants, AGENT_PAIRING_GRANT_TYPES)
        for reference_id in grants:
            row = connection.execute(
                """
                SELECT issuer, subject, installation_id
                FROM verified_grant_references WHERE reference_id = ?
                """,
                (reference_id,),
            ).fetchone()
            if (
                row["issuer"] != external_issuer
                or row["subject"] != external_subject
                or row["installation_id"] != installation_id
            ):
                raise AuthenticationStateError(
                    "Verified grant reference does not match the pairing authority"
                )

    @staticmethod
    def _require_grant_types(
        connection: sqlite3.Connection,
        grants: tuple[str, ...],
        required: tuple[str, ...],
    ) -> None:
        found = {
            row["grant_type"]
            for reference_id in grants
            for row in connection.execute(
                """
                SELECT grant_type FROM verified_grant_references
                WHERE reference_id = ?
                """,
                (reference_id,),
            ).fetchall()
        }
        if not set(required) <= found:
            raise AuthenticationStateError(
                "Required verified grant reference types are missing"
            )

    @capture_authority_change
    def record_verified_capability_license(
        self, reference: VerifiedCapabilityLicenseReference
    ) -> None:
        _validate_capability_license_reference(reference)
        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM capability_license_references WHERE license_id = ?",
                (reference.license_id,),
            ).fetchone()
            if existing is not None:
                current = _verified_capability_license_reference(existing)
                if (
                    current.object_digest != reference.object_digest
                    or current.compact_jws != reference.compact_jws
                    or replace(current, verified_at=reference.verified_at)
                    != replace(reference, verified_at=reference.verified_at)
                ):
                    raise AuthenticationStateError(
                        "CapabilityLicense identifier is already bound to different signed bytes"
                    )
                self._complete_capability_license_deliveries(connection, reference)
                return
            digest_row = connection.execute(
                "SELECT license_id FROM capability_license_references WHERE object_digest = ?",
                (reference.object_digest,),
            ).fetchone()
            if digest_row is not None:
                raise AuthenticationStateError(
                    "CapabilityLicense signed bytes are already bound to another identifier"
                )
            connection.execute(
                """
                INSERT INTO capability_license_references (
                    reference_id, license_id, issuance_id, object_digest, compact_jws,
                    subject, organization_id, installation_id, installation_key_id,
                    installation_key_jkt, seat_id, seat_scope, capability,
                    licensed_major_version, compatible_artifact_family, update_rights,
                    fallback_major_versions, signer_kid, verified_at, verification_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reference.reference_id,
                    reference.license_id,
                    reference.issuance_id,
                    reference.object_digest,
                    reference.compact_jws,
                    reference.subject,
                    reference.organization_id,
                    reference.installation_id,
                    reference.installation_key_id,
                    reference.installation_key_jkt,
                    reference.seat_id,
                    reference.seat_scope,
                    reference.capability,
                    reference.licensed_major_version,
                    reference.compatible_artifact_family,
                    1 if reference.update_rights else 0,
                    json.dumps(list(reference.fallback_major_versions), separators=(",", ":")),
                    reference.signer_kid,
                    _time_text(reference.verified_at),
                    reference.verification_source,
                ),
            )
            self._complete_capability_license_deliveries(connection, reference)
            self._increment_authorization_epoch(connection)

    @staticmethod
    def _complete_capability_license_deliveries(
        connection: sqlite3.Connection, reference: VerifiedCapabilityLicenseReference
    ) -> None:
        connection.execute(
            "UPDATE capability_license_redemption_journal SET completed_reference_id=? "
            "WHERE response_object_digest=?",
            (reference.reference_id, reference.object_digest),
        )
        connection.execute(
            """
            UPDATE capability_license_activation_deliveries
            SET completed_reference_id=?, retry_at=NULL, failure_count=0
            WHERE EXISTS (
                SELECT 1 FROM capability_license_redemption_journal j
                WHERE j.provider_origin=capability_license_activation_deliveries.provider_origin
                  AND j.response_object_digest=?
                  AND json_extract(j.request_json,'$.request.continuation') =
                      json_extract(capability_license_activation_deliveries.redemption_json,'$.continuation')
            )
            """,
            (reference.reference_id, reference.object_digest),
        )
        connection.execute(
            "DELETE FROM capability_license_pending_deliveries WHERE response_object_digest=?",
            (reference.object_digest,),
        )

    def verified_capability_license(
        self, reference_id: str
    ) -> VerifiedCapabilityLicenseReference | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM capability_license_references WHERE reference_id = ?",
                (reference_id,),
            ).fetchone()
        return None if row is None else _verified_capability_license_reference(row)

    def capability_license_by_license_id(
        self, license_id: str
    ) -> VerifiedCapabilityLicenseReference | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM capability_license_references WHERE license_id = ?",
                (license_id,),
            ).fetchone()
        return None if row is None else _verified_capability_license_reference(row)

    def companion_pairing_grants_are_eligible(
        self, grants: tuple[str, ...]
    ) -> bool:
        """Report whether these grants can authorize a companion session.

        A companion session transmits the grants themselves, so a digest is
        not enough: both required grant types must hold retained bytes. A
        reference recorded before retention existed keeps every authority
        ADR 0008 gives it and is simply not eligible until it is refreshed.
        This is a retention/currentness precondition, not account or identity
        authorization; companion admission must recheck those in its transaction.
        """

        with self.database.read() as connection:
            try:
                self._require_retained_pairing_grants(
                    connection, _unique(grants), self._now()
                )
            except AuthenticationStateError:
                return False
            return True

    def _require_retained_pairing_grants(
        self, connection: sqlite3.Connection, grants: tuple[str, ...], now: datetime
    ) -> None:
        self._require_grants_current(connection, grants, now)
        found = SQLiteAuthenticationStore._retained_pairing_grant_types(
            connection, grants
        )
        if not set(AGENT_PAIRING_GRANT_TYPES) <= found:
            raise AuthenticationStateError(
                "Companion pairing requires refreshed verified grants"
            )

    @staticmethod
    def _retained_pairing_grant_types(
        connection: sqlite3.Connection, grants: tuple[str, ...]
    ) -> set[str]:
        return {
            str(row["grant_type"])
            for reference_id in grants
            for row in connection.execute(
                """
                SELECT grant_type FROM verified_grant_references
                WHERE reference_id = ? AND compact_jws IS NOT NULL
                """,
                (reference_id,),
            ).fetchall()
        }

    @staticmethod
    def _grants_are_current(
        connection: sqlite3.Connection,
        grants: tuple[str, ...],
        now: datetime,
    ) -> bool:
        timestamp = _time_text(now)
        for reference_id in grants:
            row = connection.execute(
                """
                SELECT 1 FROM verified_grant_references
                WHERE reference_id = ? AND revoked_at IS NULL
                  AND valid_from <= ? AND expires_at > ?
                """,
                (reference_id, timestamp, timestamp),
            ).fetchone()
            if row is None:
                return False
        return True

    @staticmethod
    def _object_revocations(
        connection: sqlite3.Connection,
        object_type: str,
        object_id: str,
    ) -> tuple[RevocationObservation, ...]:
        rows = connection.execute(
            """
            SELECT scope_type, scope_id, observed_version
            FROM auth_revocation_bindings
            WHERE object_type = ? AND object_id = ?
            ORDER BY scope_type, scope_id
            """,
            (object_type, object_id),
        ).fetchall()
        return tuple(
            RevocationObservation(
                scope_type=row["scope_type"],
                scope_id=row["scope_id"],
                version=int(row["observed_version"]),
            )
            for row in rows
        )

    def _runtime_policy(
        self,
        connection: sqlite3.Connection,
        *,
        identity: AuthContext,
        expires_at: datetime | None = None,
        revocations: tuple[RevocationObservation, ...] = (),
        grant_reference_ids: tuple[str, ...] = (),
        signed_object_digests: tuple[str, ...] = (),
        identity_authority: IdentityAccountAuthority | None = None,
    ) -> RuntimePolicy:
        references = _unique(grant_reference_ids)
        grant_digests: list[str] = []
        for reference_id in references:
            row = connection.execute(
                """
                SELECT grant_digest FROM verified_grant_references
                WHERE reference_id = ?
                """,
                (reference_id,),
            ).fetchone()
            if row is None:
                raise AuthenticationStateError(
                    "Runtime policy signed-object reference is unavailable"
                )
            grant_digests.append(row["grant_digest"])
        return RuntimePolicy(
            identity=identity,
            authorization_epoch=self._authorization_epoch(connection),
            signed_object_digests=_unique((*signed_object_digests, *grant_digests)),
            signed_object_reference_ids=references,
            expires_at=expires_at,
            revocations=revocations,
            identity_authority=identity_authority,
        )

    def runtime_policy_is_current_in(
        self, connection: sqlite3.Connection, policy: RuntimePolicy, *, now: datetime
    ) -> bool:
        """Check current inputs using the caller's held auth connection."""
        return self._policy_is_current(connection, policy, now)

    def _policy_is_current(
        self,
        connection: sqlite3.Connection,
        policy: RuntimePolicy,
        now: datetime,
    ) -> bool:
        if policy.authorization_epoch != self._authorization_epoch(connection):
            return False
        return self._authorization_inputs_are_current(
            connection,
            expires_at=policy.expires_at,
            grant_reference_ids=policy.signed_object_reference_ids,
            revocations=policy.revocations,
            now=now,
        )

    def _authorization_inputs_are_current(
        self,
        connection: sqlite3.Connection,
        *,
        expires_at: datetime | None,
        grant_reference_ids: tuple[str, ...],
        revocations: tuple[RevocationObservation, ...],
        now: datetime,
    ) -> bool:
        if expires_at is not None and now >= expires_at:
            return False
        if not self._grants_are_current(connection, grant_reference_ids, now):
            return False
        for observed in revocations:
            row = connection.execute(
                """
                SELECT version, revoked_at FROM auth_revocation_state
                WHERE scope_type = ? AND scope_id = ?
                """,
                (observed.scope_type, observed.scope_id),
            ).fetchone()
            if (
                row is None
                or row["revoked_at"] is not None
                or int(row["version"]) != observed.version
            ):
                return False
        return True

    @staticmethod
    def _object_keys(
        connection: sqlite3.Connection, object_type: str, object_id: str
    ) -> list[RevocationKey]:
        rows = connection.execute(
            """
            SELECT scope_type, scope_id FROM auth_revocation_bindings
            WHERE object_type = ? AND object_id = ?
            """,
            (object_type, object_id),
        ).fetchall()
        return [
            RevocationKey(RevocationScopeType(row["scope_type"]), row["scope_id"])
            for row in rows
        ]

    @staticmethod
    def _grant_keys(grants: tuple[str, ...]) -> list[RevocationKey]:
        return [
            RevocationKey(RevocationScopeType.VERIFIED_GRANT, reference_id)
            for reference_id in grants
        ]

    def _agent_keys(
        self, pairing: sqlite3.Row, grants: tuple[str, ...]
    ) -> list[RevocationKey]:
        return [
            RevocationKey(RevocationScopeType.PRINCIPAL, pairing["principal_id"]),
            RevocationKey(
                RevocationScopeType.CREATOR_ACCOUNT,
                pairing["creator_account_id"],
            ),
            RevocationKey(
                RevocationScopeType.INSTALLATION,
                pairing["agent_installation_id"],
            ),
            RevocationKey(
                RevocationScopeType.INSTALLATION,
                pairing["installation_id"],
            ),
            RevocationKey(RevocationScopeType.AGENT_PAIRING, pairing["pairing_id"]),
            *self._grant_keys(grants),
        ]

    @staticmethod
    def _pairing_grants(
        connection: sqlite3.Connection, pairing_id: str
    ) -> tuple[str, ...]:
        rows = connection.execute(
            """
            SELECT grant_reference_id FROM agent_pairing_grants
            WHERE pairing_id = ? ORDER BY grant_reference_id
            """,
            (pairing_id,),
        ).fetchall()
        return tuple(row["grant_reference_id"] for row in rows)

    @staticmethod
    def _session_grants(
        connection: sqlite3.Connection, session_id: str
    ) -> tuple[str, ...]:
        rows = connection.execute(
            """
            SELECT grant_reference_id FROM bridge_session_grants
            WHERE session_id = ? ORDER BY grant_reference_id
            """,
            (session_id,),
        ).fetchall()
        return tuple(row["grant_reference_id"] for row in rows)

    @staticmethod
    def _ticket_grants(
        connection: sqlite3.Connection, ticket_id: str
    ) -> tuple[str, ...]:
        rows = connection.execute(
            """
            SELECT grant_reference_id FROM runtime_ticket_grants
            WHERE ticket_id = ? ORDER BY grant_reference_id
            """,
            (ticket_id,),
        ).fetchall()
        return tuple(row["grant_reference_id"] for row in rows)

    @staticmethod
    def _validate_ticket_issue(issue: TicketIssue) -> None:
        if issue.purpose is TicketPurpose.BRIDGE_WEBSOCKET:
            valid = (
                issue.parent_session_id is not None
                and issue.parent_pairing_id is None
                and issue.expected_bridge_session_id == issue.parent_session_id
                and issue.expected_agent_installation_id is None
            )
        else:
            valid = (
                issue.parent_session_id is None
                and issue.parent_pairing_id is not None
                and issue.expected_bridge_session_id is None
                and issue.expected_agent_installation_id is not None
                and issue.role == "agent"
            )
        if not valid:
            raise ValueError("Ticket parent and expected binding do not match purpose")

    def record_provisioning_candidate(
        self, candidate: ProvisioningCandidate
    ) -> None:
        """Persist one newly detected candidate as the installation's pending slot.

        Fails closed if another candidate is already pending for the same
        installation: a new/different candidate requires the caller to cancel
        the pending transaction first (competition is scoped to one candidate).
        Approved rows are never touched here and are never overwritten.
        """

        _require_provisioning_candidate(candidate)
        with self.database.transaction() as connection:
            existing = connection.execute(
                """
                SELECT 1 FROM provisioning_candidates
                WHERE installation_id = ? AND state = 'pending'
                """,
                (candidate.installation_id,),
            ).fetchone()
            if existing is not None:
                raise AuthenticationStateError(
                    "A provisioning candidate is already pending for this installation"
                )
            connection.execute(
                """
                INSERT INTO provisioning_candidates (
                    association_request_id, installation_id,
                    onboarding_transaction_id, organization_id,
                    creator_account_id, state, requested_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    candidate.association_request_id,
                    candidate.installation_id,
                    candidate.onboarding_transaction_id,
                    candidate.organization_id,
                    candidate.creator_account_id,
                    candidate.state.value,
                    _time_text(candidate.requested_at),
                ),
            )
            self._increment_authorization_epoch(connection)

    def provisioning_candidate(
        self, association_request_id: str
    ) -> ProvisioningCandidate | None:
        with self.database.read() as connection:
            row = connection.execute(
                """
                SELECT * FROM provisioning_candidates
                WHERE association_request_id = ?
                """,
                (association_request_id,),
            ).fetchone()
        return None if row is None else _provisioning_candidate(row)

    def pending_provisioning_candidate(
        self, installation_id: str
    ) -> ProvisioningCandidate | None:
        with self.database.read() as connection:
            row = connection.execute(
                """
                SELECT * FROM provisioning_candidates
                WHERE installation_id = ? AND state = 'pending'
                """,
                (installation_id,),
            ).fetchone()
        return None if row is None else _provisioning_candidate(row)

    @capture_authority_change
    def approve_provisioning_candidate(
        self, association_request_id: str, *, resolved_at: datetime
    ) -> bool:
        """Atomically transition one pending candidate to approved.

        This is the approval transition: it only ever succeeds against a row
        that is still `pending`. A candidate already resolved (approved or
        cancelled) by a competing transition is left untouched and this
        returns False rather than resurrecting or double-applying it.
        """

        return self._resolve_provisioning_candidate(
            association_request_id,
            resolved_state=ProvisioningCandidateState.APPROVED,
            resolved_at=resolved_at,
        )

    def cancel_provisioning_candidate(
        self, association_request_id: str, *, resolved_at: datetime
    ) -> bool:
        return self._resolve_provisioning_candidate(
            association_request_id,
            resolved_state=ProvisioningCandidateState.CANCELLED,
            resolved_at=resolved_at,
        )

    def _resolve_provisioning_candidate(
        self,
        association_request_id: str,
        *,
        resolved_state: ProvisioningCandidateState,
        resolved_at: datetime,
    ) -> bool:
        with self.database.transaction() as connection:
            resolved = self._resolve_provisioning_candidate_in_transaction(
                connection,
                association_request_id,
                resolved_state=resolved_state,
                resolved_at=resolved_at,
            )
            if resolved:
                self._increment_authorization_epoch(connection)
        return resolved

    @staticmethod
    def _approve_provisioning_candidate_in_transaction(
        connection: sqlite3.Connection,
        association_request_id: str,
        *,
        resolved_at: datetime,
    ) -> bool:
        return SQLiteAuthenticationStore._resolve_provisioning_candidate_in_transaction(
            connection,
            association_request_id,
            resolved_state=ProvisioningCandidateState.APPROVED,
            resolved_at=resolved_at,
        )

    @staticmethod
    def _resolve_provisioning_candidate_in_transaction(
        connection: sqlite3.Connection,
        association_request_id: str,
        *,
        resolved_state: ProvisioningCandidateState,
        resolved_at: datetime,
    ) -> bool:
        cursor = connection.execute(
            """
            UPDATE provisioning_candidates
            SET state = ?, resolved_at = ?
            WHERE association_request_id = ? AND state = 'pending'
            """,
            (
                resolved_state.value,
                _time_text(resolved_at),
                association_request_id,
            ),
        )
        return cursor.rowcount == 1

    def record_claim_submission(self, submission: ClaimSubmission) -> None:
        """Persist one pasted claim's coordinates before it is consumed.

        The row is written unresolved so that a claim whose hosted outcome never
        arrives is still recoverable from durable state. Only the nonsecret
        coordinates are stored; the claim secret and challenge are not columns
        of this table and must never become columns of it.

        A resubmission of the same claim reopens the existing row rather than
        adding a second one, except once the claim is recorded as consumed:
        that outcome is terminal and a later attempt cannot erase it. Different
        coordinates under a recorded claim identifier are refused. Nothing here
        is an authorization input, so the authorization epoch is not touched.
        """

        with self.database.transaction() as connection:
            self._record_claim_submission_in_transaction(connection, submission)

    def _record_claim_submission_in_transaction(self, connection, submission):
        _require_claim_submission(submission)
        existing = connection.execute(
            "SELECT * FROM provisioning_claim_submissions WHERE claim_id = ?",
            (submission.claim_id,),
        ).fetchone()
        if existing is None:
            connection.execute(
                """
                INSERT INTO provisioning_claim_submissions (
                    claim_id, onboarding_transaction_id, organization_id,
                    installation_id, state, outcome, submitted_at, resolved_at,
                    claim_profile, enrolled_at
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, NULL, ?, NULL)
                """,
                (
                    submission.claim_id,
                    submission.onboarding_transaction_id,
                    submission.organization_id,
                    submission.installation_id,
                    ClaimSubmissionState.SUBMITTED.value,
                    _time_text(submission.submitted_at),
                    submission.claim_profile,
                ),
            )
            self._enqueue_onboarding_progress_in_transaction(
                connection,
                "installed",
                event_id=_new_uuid7(submission.submitted_at),
                correlation_id=_new_uuid7(submission.submitted_at),
                occurred_at=submission.submitted_at,
                claim=submission,
            )
            return
        recorded = _claim_submission(existing)
        if _claim_coordinates(recorded) != _claim_coordinates(submission):
            raise AuthenticationStateError(
                "Claim submission coordinates do not match the recorded claim"
            )
        if recorded.state is ClaimSubmissionState.CONSUMED:
            return
        connection.execute(
            """
            UPDATE provisioning_claim_submissions
            SET state = ?, outcome = NULL, submitted_at = ?, resolved_at = NULL
            WHERE claim_id = ?
            """,
            (
                ClaimSubmissionState.SUBMITTED.value,
                _time_text(submission.submitted_at),
                submission.claim_id,
            ),
        )

    def resolve_claim_submission(
        self, claim_id: str, *, outcome: str | None, resolved_at: datetime,
        enrolled_at: datetime | None = None,
    ) -> bool:
        """Record what became of one submitted claim.

        `outcome` is None when the hosted plane consumed the claim, and a
        nonsecret refusal reason otherwise. A claim already recorded as consumed
        is left untouched. Returns whether a row moved.
        """

        if outcome is not None and not outcome:
            raise ValueError("Claim submission outcome must not be empty")
        if enrolled_at is not None:
            _time_text(enrolled_at)
        if outcome is not None and enrolled_at is not None:
            raise ValueError("Refused claim cannot record enrollment time")
        state = (
            ClaimSubmissionState.CONSUMED
            if outcome is None
            else ClaimSubmissionState.REFUSED
        )
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE provisioning_claim_submissions
                SET state = ?, outcome = ?, resolved_at = ?,
                    enrolled_at = COALESCE(enrolled_at, ?)
                WHERE claim_id = ? AND state <> ?
                """,
                (
                    state.value,
                    outcome,
                    _time_text(resolved_at),
                    None if enrolled_at is None else _time_text(enrolled_at),
                    claim_id,
                    ClaimSubmissionState.CONSUMED.value,
                ),
            )
            if cursor.rowcount == 1 and state is ClaimSubmissionState.CONSUMED:
                self._enqueue_onboarding_progress_in_transaction(
                    connection,
                    "enrolled",
                    event_id=_new_uuid7(resolved_at),
                    correlation_id=_new_uuid7(resolved_at),
                    occurred_at=resolved_at,
                )
        return cursor.rowcount == 1

    def claim_submission(self, claim_id: str) -> ClaimSubmission | None:
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM provisioning_claim_submissions WHERE claim_id = ?",
                (claim_id,),
            ).fetchone()
        return None if row is None else _claim_submission(row)

    def unresolved_claim_submissions(self) -> tuple[ClaimSubmission, ...]:
        """Return every claim whose hosted outcome is still unknown."""

        with self.database.read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM provisioning_claim_submissions
                WHERE state = ?
                ORDER BY submitted_at, claim_id
                """,
                (ClaimSubmissionState.SUBMITTED.value,),
            ).fetchall()
        return tuple(_claim_submission(row) for row in rows)

    def consumed_claim_submissions(self) -> tuple[ClaimSubmission, ...]:
        """Return the durable coordinates of claims consumed by the hosted plane.

        A consumed claim is the local enrollment record.  Its coordinates may
        start a creator-association request, unlike an unresolved claim whose
        remote outcome is still unknown.
        """

        with self.database.read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM provisioning_claim_submissions
                WHERE state = ?
                ORDER BY submitted_at, claim_id
                """,
                (ClaimSubmissionState.CONSUMED.value,),
            ).fetchall()
        return tuple(_claim_submission(row) for row in rows)

    def enqueue_onboarding_progress(
        self,
        milestone: OnboardingMilestone,
        *,
        event_id: str,
        correlation_id: str,
        occurred_at: datetime,
    ) -> OnboardingProgressEvent | None:
        """Insert one milestone after its durable local prerequisite exists.

        The claim coordinates are the only cross-plane correlation source. No
        caller can supply an account identifier or an open metadata object.
        """

        if milestone not in _ONBOARDING_MILESTONES:
            raise ValueError("Onboarding progress milestone is invalid")
        _require_uuid7(event_id, name="event_id")
        _require_cross_plane_id(correlation_id, name="correlation_id")
        occurred_text = _contract_time(occurred_at)
        next_attempt_text = _time_text(occurred_at)
        with self.database.transaction() as connection:
            claims = connection.execute(
                """
                SELECT * FROM provisioning_claim_submissions
                WHERE state = ?
                ORDER BY submitted_at, claim_id
                """,
                (ClaimSubmissionState.CONSUMED.value,),
            ).fetchall()
            if len(claims) != 1:
                return None
            claim = _claim_submission(claims[0])
            if milestone in {"account-bound", "first-capture-ready"}:
                binding = connection.execute(
                    """
                    SELECT 1
                    FROM authorized_account_bindings AS binding
                    JOIN provisioning_candidates AS candidate
                      ON candidate.association_request_id = binding.association_request_id
                    JOIN agent_pairings AS pairing
                      ON pairing.creator_account_id = binding.creator_account_id
                     AND pairing.installation_id = binding.installation_id
                    WHERE binding.installation_id = ?
                      AND candidate.onboarding_transaction_id = ?
                      AND candidate.organization_id = ?
                      AND binding.revoked_at IS NULL
                      AND pairing.activated_at IS NOT NULL
                      AND pairing.revoked_at IS NULL
                    """,
                    (
                        claim.installation_id,
                        claim.onboarding_transaction_id,
                        claim.organization_id,
                    ),
                ).fetchone()
                if binding is None:
                    return None
            if milestone == "first-capture-ready":
                entitlement = connection.execute(
                    """
                    SELECT 1
                    FROM verified_grant_references AS entitlement
                    JOIN installation_key_reference AS installation_key
                      ON installation_key.singleton = 1
                    WHERE entitlement.grant_type = ?
                      AND entitlement.organization_id = ?
                      AND entitlement.installation_id = ?
                      AND entitlement.installation_key_id =
                          installation_key.installation_key_id
                      AND entitlement.installation_key_jkt =
                          installation_key.installation_key_jkt
                      AND installation_key.activated_at IS NOT NULL
                      AND entitlement.revoked_at IS NULL
                      AND entitlement.valid_from <= ?
                      AND entitlement.expires_at > ?
                    """,
                    (
                        LICENSE_ENTITLEMENT,
                        claim.organization_id,
                        claim.installation_id,
                        occurred_text,
                        occurred_text,
                    ),
                ).fetchone()
                if entitlement is None:
                    return None
            connection.execute(
                """
                INSERT OR IGNORE INTO onboarding_progress_outbox (
                    milestone, event_id, occurred_at, onboarding_transaction_id,
                    organization_id, installation_id, correlation_id, state,
                    attempts, next_attempt_at, delivered_at, refused_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, NULL, NULL)
                """,
                (
                    milestone,
                    event_id,
                    occurred_text,
                    claim.onboarding_transaction_id,
                    claim.organization_id,
                    claim.installation_id,
                    correlation_id,
                    next_attempt_text,
                ),
            )
            row = connection.execute(
                "SELECT * FROM onboarding_progress_outbox WHERE milestone = ?",
                (milestone,),
            ).fetchone()
        return None if row is None else _onboarding_progress_event(row)

    @staticmethod
    def _companion_progress_pairing(
        connection: sqlite3.Connection,
        claim: ClaimSubmission,
        now: datetime,
        *,
        pairing_id: str | None = None,
    ) -> sqlite3.Row | None:
        """Find an admitted pin for the exact consumed claim and approved binding."""
        instant = _time_text(now)
        pairings = connection.execute(
            """
            SELECT pairing.* FROM agent_pairings AS pairing
            JOIN authorized_account_bindings AS binding
              ON binding.creator_account_id = pairing.creator_account_id
             AND binding.installation_id = pairing.installation_id
            JOIN provisioning_candidates AS candidate
              ON candidate.association_request_id = binding.association_request_id
             AND candidate.creator_account_id = binding.creator_account_id
             AND candidate.installation_id = binding.installation_id
            JOIN installation_key_reference AS installation_key
              ON installation_key.singleton = 1
             AND installation_key.activated_at IS NOT NULL
             AND installation_key.installation_key_id = pairing.companion_installation_key_id
             AND installation_key.installation_key_jkt = pairing.companion_installation_key_jkt
            WHERE candidate.state = 'approved'
              AND candidate.onboarding_transaction_id = ?
              AND candidate.organization_id = ?
              AND candidate.installation_id = ?
              AND pairing.installation_id = ?
              AND pairing.companion_organization_id = ?
              AND binding.revoked_at IS NULL
              AND pairing.revoked_at IS NULL
              AND pairing.pairing_generation IS NOT NULL
              AND pairing.pairing_digest IS NOT NULL
              AND pairing.confirmed_at IS NOT NULL
              AND pairing.confirmation_principal_id IS NOT NULL
              AND pairing.confirmation_session_id IS NOT NULL
              AND pairing.protected_brain_noise_static_private_key IS NOT NULL
              AND pairing.principal_id = 'agent:' || pairing.agent_installation_id
              AND (? IS NULL OR pairing.pairing_id = ?)
              AND NOT EXISTS (
                  SELECT 1 FROM auth_revocation_state AS scope
                  WHERE scope.revoked_at IS NOT NULL AND (
                      (scope.scope_type = 'agent_pairing' AND scope.scope_id = pairing.pairing_id)
                      OR (scope.scope_type = 'installation' AND scope.scope_id IN (pairing.installation_id, pairing.agent_installation_id))
                      OR (scope.scope_type = 'creator_account' AND scope.scope_id = pairing.creator_account_id)
                      OR (scope.scope_type = 'principal' AND scope.scope_id = pairing.principal_id)
                  )
              )
            ORDER BY pairing.confirmed_at DESC
            """,
            (claim.onboarding_transaction_id, claim.organization_id,
             claim.installation_id, claim.installation_id, claim.organization_id,
             pairing_id, pairing_id),
        ).fetchall()
        return next(
            (
                pairing
                for pairing in pairings
                if SQLiteAuthenticationStore._companion_progress_grants_current(
                    connection, pairing, instant
                )
            ),
            None,
        )

    @staticmethod
    def _companion_progress_grants_current(
        connection: sqlite3.Connection, pairing: sqlite3.Row, instant: str
    ) -> bool:
        """Select each pin grant as ``session_authority`` does and require it unrevoked.

        The selected binding grant must also belong to the account binding.
        """
        for kind in AGENT_PAIRING_GRANT_TYPES:
            grant = connection.execute(
                "SELECT reference_id FROM verified_grant_references WHERE grant_type = ? "
                "AND installation_id = ? AND organization_id = ? AND installation_key_id = ? "
                "AND installation_key_jkt = ? AND issuer = ? AND subject = ? "
                "AND creator_account_id IS ? AND compact_jws IS NOT NULL "
                "AND revoked_at IS NULL AND valid_from <= ? AND expires_at > ? "
                "ORDER BY verified_at DESC, reference_id DESC LIMIT 1",
                (
                    kind,
                    pairing["installation_id"],
                    pairing["companion_organization_id"],
                    pairing["companion_installation_key_id"],
                    pairing["companion_installation_key_jkt"],
                    pairing["external_issuer"],
                    pairing["external_subject"],
                    (
                        pairing["creator_account_id"]
                        if kind == CREATOR_ACCOUNT_BINDING
                        else None
                    ),
                    instant,
                    instant,
                ),
            ).fetchone()
            if grant is None or SQLiteAuthenticationStore._scope_is_revoked(
                connection,
                RevocationKey(RevocationScopeType.VERIFIED_GRANT, grant["reference_id"]),
            ):
                return False
            if kind == CREATOR_ACCOUNT_BINDING and connection.execute(
                "SELECT 1 FROM authorized_account_binding_grants "
                "WHERE creator_account_id = ? AND grant_reference_id = ?",
                (pairing["creator_account_id"], grant["reference_id"]),
            ).fetchone() is None:
                return False
        return True

    def _enqueue_companion_progress_in_transaction(
        self, connection: sqlite3.Connection, milestone: OnboardingMilestone,
        *, now: datetime, pairing_id: str | None = None,
    ) -> None:
        if connection.execute("SELECT 1 FROM onboarding_progress_outbox WHERE milestone=?", (milestone,)).fetchone():
            return
        claims = connection.execute(
            "SELECT * FROM provisioning_claim_submissions WHERE state = 'consumed'"
        ).fetchall()
        if len(claims) != 1:
            return
        claim = _claim_submission(claims[0])
        if self._companion_progress_pairing(connection, claim, now, pairing_id=pairing_id) is None:
            return
        self._enqueue_onboarding_progress_in_transaction(
            connection, milestone, event_id=_new_uuid7(now),
            correlation_id=_new_uuid7(now), occurred_at=now, claim=claim,
            companion=True,
        )

    def reconcile_onboarding_progress(
        self, *, observed_at: datetime,
    ) -> None:
        with self.database.transaction() as connection:
            self._finalize_evidence(connection, observed_at)

    def _finalize_evidence(self, connection, observed_at=None):
        proof = connection._configuration_proof
        pending = connection.execute("SELECT 1 FROM pending_pairing_progress LIMIT 1").fetchone()
        if not (proof or observed_at or pending):
            return
        now = observed_at or self._now()
        self._enqueue_companion_progress_in_transaction(connection, "account-bound", now=now)
        if proof:
            session, current = proof
            self._require_companion_session_current(connection, session, now)
            self._enqueue_companion_progress_in_transaction(
                connection, "first-capture-ready", now=now, pairing_id=session.pairing_id,
            )
            if not current():
                raise AuthenticationStateError("Configuration is no longer current")
        if pending:
            connection.execute("DELETE FROM pending_pairing_progress")

    def due_onboarding_progress(
        self, *, now: datetime
    ) -> tuple[OnboardingProgressEvent, ...]:
        with self.database.read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM onboarding_progress_outbox
                WHERE state = 'pending' AND next_attempt_at <= ?
                ORDER BY occurred_at,
                    CASE milestone
                        WHEN 'installed' THEN 1
                        WHEN 'enrolled' THEN 2
                        WHEN 'account-bound' THEN 3
                        WHEN 'first-capture-ready' THEN 4
                    END
                """,
                (_time_text(now),),
            ).fetchall()
        return tuple(_onboarding_progress_event(row) for row in rows)

    @staticmethod
    def _enqueue_onboarding_progress_in_transaction(
        connection: sqlite3.Connection,
        milestone: OnboardingMilestone,
        *,
        event_id: str,
        correlation_id: str,
        occurred_at: datetime,
        claim: ClaimSubmission | None = None,
        companion: bool = False,
    ) -> None:
        """Atomically couple a lifecycle transition to its closed outbox row."""

        if claim is None:
            claims = connection.execute(
                """
                SELECT * FROM provisioning_claim_submissions
                WHERE state = ?
                ORDER BY submitted_at, claim_id
                """,
                (ClaimSubmissionState.CONSUMED.value,),
            ).fetchall()
            if len(claims) != 1:
                return
            claim = _claim_submission(claims[0])
        if milestone == "account-bound" and not companion:
            binding = connection.execute(
                """
                SELECT 1
                FROM authorized_account_bindings AS binding
                JOIN provisioning_candidates AS candidate
                  ON candidate.association_request_id = binding.association_request_id
                JOIN agent_pairings AS pairing
                  ON pairing.creator_account_id = binding.creator_account_id
                 AND pairing.installation_id = binding.installation_id
                WHERE binding.installation_id = ?
                  AND candidate.onboarding_transaction_id = ?
                  AND candidate.organization_id = ?
                  AND binding.revoked_at IS NULL
                  AND pairing.activated_at IS NOT NULL
                  AND pairing.revoked_at IS NULL
                """,
                (
                    claim.installation_id,
                    claim.onboarding_transaction_id,
                    claim.organization_id,
                ),
            ).fetchone()
            if binding is None:
                return
        connection.execute(
            """
            INSERT OR IGNORE INTO onboarding_progress_outbox (
                milestone, event_id, occurred_at, onboarding_transaction_id,
                organization_id, installation_id, correlation_id, state,
                attempts, next_attempt_at, delivered_at, refused_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, NULL, NULL)
            """,
            (
                milestone,
                event_id,
                _contract_time(occurred_at),
                claim.onboarding_transaction_id,
                claim.organization_id,
                claim.installation_id,
                correlation_id,
                _time_text(occurred_at),
            ),
        )

    def deliver_onboarding_progress(
        self, event_id: str, *, delivered_at: datetime
    ) -> bool:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE onboarding_progress_outbox
                SET state = 'delivered', attempts = attempts + 1,
                    next_attempt_at = NULL, delivered_at = ?, refused_at = NULL
                WHERE event_id = ? AND state = 'pending'
                """,
                (_time_text(delivered_at), event_id),
            )
        return cursor.rowcount == 1

    def retry_onboarding_progress(
        self, event_id: str, *, next_attempt_at: datetime
    ) -> bool:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE onboarding_progress_outbox
                SET attempts = attempts + 1, next_attempt_at = ?
                WHERE event_id = ? AND state = 'pending'
                """,
                (_time_text(next_attempt_at), event_id),
            )
        return cursor.rowcount == 1

    def refuse_onboarding_progress(
        self, event_id: str, *, refused_at: datetime
    ) -> bool:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE onboarding_progress_outbox
                SET state = 'refused', attempts = attempts + 1,
                    next_attempt_at = NULL, delivered_at = NULL, refused_at = ?
                WHERE event_id = ? AND state = 'pending'
                """,
                (_time_text(refused_at), event_id),
            )
        return cursor.rowcount == 1

    def onboarding_progress_events(self) -> tuple[OnboardingProgressEvent, ...]:
        with self.database.read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM onboarding_progress_outbox
                ORDER BY occurred_at,
                    CASE milestone
                        WHEN 'installed' THEN 1
                        WHEN 'enrolled' THEN 2
                        WHEN 'account-bound' THEN 3
                        WHEN 'first-capture-ready' THEN 4
                    END
                """
            ).fetchall()
        return tuple(_onboarding_progress_event(row) for row in rows)

    @capture_authority_change
    def record_authorized_account_binding(
        self, binding: AuthorizedAccountBinding,
        *, validate_current: Callable[[], None] | None = None,
    ) -> None:
        """Durably authorize one creator account for this installation.

        Pilot cardinality: at most one authorized account exists per
        installation. A second, different account is refused, and so is a
        repeat of an account already recorded, rather than overwriting the
        provenance of the first. Revoked rows still count, so revoking one
        account does not open a slot for another.
        """

        _require_authorized_account_binding(binding)
        with self.database.transaction() as connection:
            # BEGIN IMMEDIATE excludes concurrent authority changes while the
            # caller rechecks its exact verified tuple and this write commits.
            if validate_current is not None:
                validate_current()
            existing = connection.execute(
                "SELECT creator_account_id FROM authorized_account_bindings"
            ).fetchall()
            if any(
                str(row["creator_account_id"]) == binding.creator_account_id
                for row in existing
            ):
                raise AccountBindingRefused("account_binding_already_recorded")
            if existing:
                raise AccountBindingRefused(
                    "additional_account_binding_unsupported"
                )
            connection.execute(
                """
                INSERT INTO authorized_account_bindings (
                    creator_account_id, installation_id, platform_creator_id,
                    association_request_id, grant_bundle_sha256, authorized_at,
                    revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    binding.creator_account_id,
                    binding.installation_id,
                    binding.platform_creator_id,
                    binding.association_request_id,
                    binding.grant_bundle_sha256,
                    _time_text(binding.authorized_at),
                ),
            )
            self._insert_grants(
                connection,
                "authorized_account_binding_grants",
                "creator_account_id",
                binding.creator_account_id,
                _unique(binding.grant_reference_ids),
            )
            self._ensure_scope(
                connection,
                RevocationKey(
                    RevocationScopeType.CREATOR_ACCOUNT,
                    binding.creator_account_id,
                ),
            )
            self._increment_authorization_epoch(connection)

    def authorized_account_bindings(
        self, *, connection: sqlite3.Connection | None = None
    ) -> tuple[AuthorizedAccountBinding, ...]:
        """Return every authorized account binding, revoked ones included.

        Eligibility is decided by the resolver, not here: a caller that needs
        the currently eligible accounts must apply the revocation and validity
        predicates rather than treating this collection as an allowlist.
        """

        with nullcontext(connection) if connection is not None else self.database.read() as connection:
            rows = connection.execute(
                """
                SELECT * FROM authorized_account_bindings
                ORDER BY authorized_at, creator_account_id
                """
            ).fetchall()
            return tuple(
                _authorized_account_binding(
                    row,
                    grants=tuple(
                        str(grant["grant_reference_id"])
                        for grant in connection.execute(
                            """
                            SELECT grant_reference_id
                            FROM authorized_account_binding_grants
                            WHERE creator_account_id = ?
                            ORDER BY grant_reference_id
                            """,
                            (row["creator_account_id"],),
                        ).fetchall()
                    ),
                )
                for row in rows
            )

    @capture_authority_change
    def revoke_authorized_account_binding(self, creator_account_id: str) -> bool:
        """Revoke one authorized account binding and its account scope."""

        with self.database.transaction() as connection:
            timestamp = _time_text(self._now())
            cursor = connection.execute(
                """
                UPDATE authorized_account_bindings SET revoked_at = ?
                WHERE creator_account_id = ? AND revoked_at IS NULL
                """,
                (timestamp, creator_account_id),
            )
            if cursor.rowcount != 1:
                return False
            self._revoke_in_transaction(
                connection,
                RevocationKey(
                    RevocationScopeType.CREATOR_ACCOUNT, creator_account_id
                ),
                reason="account_binding_revoked",
            )
            self._increment_authorization_epoch(connection)
        return True

    def _now(self) -> datetime:
        value = self._clock()
        _time_text(value)
        return value.astimezone(timezone.utc)


def _hosted_denial_is_current(denial: VerifiedGrantDenial, now: datetime) -> bool:
    instant = now.timestamp()
    return (
        denial.issued_at <= instant + 60
        and instant < denial.expires_at
        and denial.effective_at <= instant
    )


def _hosted_denial_scope(
    grant: VerifiedGrantReference, denial: VerifiedGrantDenial
) -> tuple[str, str]:
    reasons = {
        INSTALLATION_GRANT: {"revoked"},
        MEMBERSHIP_SNAPSHOT: {"revoked", "membership_removed", "role_reduced"},
        CREATOR_ACCOUNT_BINDING: {"revoked", "approval_revoked"},
        LICENSE_ENTITLEMENT: {"revoked", "entitlement_inactive"},
    }
    if (
        denial.grant_type != grant.grant_type
        or denial.revoked_jti != grant.grant_identifier
        or denial.reason_code not in reasons.get(grant.grant_type, set())
        or not grant.organization_id
        or not grant.installation_id
        or not _SHA256_TEXT.fullmatch(denial.evidence_sha256)
        or not _SHA256_TEXT.fullmatch(grant.grant_digest)
        or any(
            type(value) is not int or value < 0
            for value in (denial.issued_at, denial.expires_at, denial.effective_at)
        )
        or denial.expires_at != denial.issued_at + 600
    ):
        raise AuthenticationStateError("Verified grant denial metadata is invalid")
    _require_uuid7(denial.denial_jti, name="denial identifier")
    _require_uuid7(denial.revoked_jti, name="denied grant identifier")
    if grant.grant_type == INSTALLATION_GRANT:
        return "installation", grant.installation_id
    selected = {
        "membership_removed": ("membership", grant.membership_id),
        "approval_revoked": ("creator-approval", grant.approval_id),
        "entitlement_inactive": ("entitlement", grant.entitlement_id),
    }.get(denial.reason_code)
    if selected is None:
        return "jti", grant.grant_identifier
    if not selected[1]:
        raise AuthenticationStateError("Verified grant denial scope is incomplete")
    return selected[0], selected[1]


def _new_secret() -> tuple[str, str, str]:
    object_id = str(uuid4())
    value = secrets.token_urlsafe(32)
    return object_id, value, _secret_digest(value)


def _new_uuid7(now: datetime) -> str:
    _time_text(now)
    milliseconds = int(now.timestamp() * 1_000)
    if not 0 <= milliseconds < 1 << 48:
        raise ValueError("Onboarding progress time is outside UUIDv7 range")
    value = (
        (milliseconds << 80)
        | (0x7 << 76)
        | (secrets.randbits(12) << 64)
        | (0b10 << 62)
        | secrets.randbits(62)
    )
    return str(UUID(int=value))


def _secret_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _time_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("authentication timestamps must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _contract_time(value: datetime) -> str:
    _time_text(value)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _require_provisioning_candidate(candidate: ProvisioningCandidate) -> None:
    if not all(
        (
            candidate.association_request_id,
            candidate.installation_id,
            candidate.onboarding_transaction_id,
            candidate.organization_id,
            candidate.creator_account_id,
        )
    ):
        raise ValueError("Provisioning candidate fields must not be empty")
    if candidate.state is not ProvisioningCandidateState.PENDING:
        raise ValueError("A newly recorded provisioning candidate must start pending")
    if candidate.resolved_at is not None:
        raise ValueError("A newly recorded provisioning candidate must not be resolved")
    _time_text(candidate.requested_at)


def _provisioning_candidate(row: sqlite3.Row) -> ProvisioningCandidate:
    resolved = row["resolved_at"]
    return ProvisioningCandidate(
        association_request_id=str(row["association_request_id"]),
        installation_id=str(row["installation_id"]),
        onboarding_transaction_id=str(row["onboarding_transaction_id"]),
        organization_id=str(row["organization_id"]),
        creator_account_id=str(row["creator_account_id"]),
        state=ProvisioningCandidateState(str(row["state"])),
        requested_at=_parse_time(str(row["requested_at"])),
        resolved_at=None if resolved is None else _parse_time(str(resolved)),
    )


def _require_claim_submission(submission: ClaimSubmission) -> None:
    if not all(_claim_coordinates(submission)):
        raise ValueError("Claim submission coordinates must not be empty")
    if submission.state is not ClaimSubmissionState.SUBMITTED:
        raise ValueError("A newly recorded claim submission must start submitted")
    if submission.outcome is not None or submission.resolved_at is not None:
        raise ValueError("A newly recorded claim submission must not be resolved")
    if submission.enrolled_at is not None:
        raise ValueError("A newly recorded claim submission must not be enrolled")
    if submission.claim_profile not in {
        "urn:bridge-clean:installation-claim:v1",
        "urn:bridge-clean:installation-claim:v2",
    }:
        raise ValueError("Claim submission profile is invalid")
    _time_text(submission.submitted_at)


def _claim_coordinates(submission: ClaimSubmission) -> tuple[str, str, str, str, str]:
    return (
        submission.claim_id,
        submission.onboarding_transaction_id,
        submission.organization_id,
        submission.installation_id,
        submission.claim_profile,
    )


def _claim_submission(row: sqlite3.Row) -> ClaimSubmission:
    outcome = row["outcome"]
    resolved = row["resolved_at"]
    return ClaimSubmission(
        claim_id=str(row["claim_id"]),
        onboarding_transaction_id=str(row["onboarding_transaction_id"]),
        organization_id=str(row["organization_id"]),
        installation_id=str(row["installation_id"]),
        submitted_at=_parse_time(str(row["submitted_at"])),
        claim_profile=str(row["claim_profile"]),
        enrolled_at=(
            None if row["enrolled_at"] is None else _parse_time(str(row["enrolled_at"]))
        ),
        state=ClaimSubmissionState(str(row["state"])),
        outcome=None if outcome is None else str(outcome),
        resolved_at=None if resolved is None else _parse_time(str(resolved)),
    )


def _onboarding_progress_event(row: sqlite3.Row) -> OnboardingProgressEvent:
    milestone = str(row["milestone"])
    if milestone not in _ONBOARDING_MILESTONES:
        raise AuthenticationStateError("Stored onboarding milestone is invalid")
    return OnboardingProgressEvent(
        milestone=milestone,  # type: ignore[arg-type]
        event_id=str(row["event_id"]),
        occurred_at=_parse_time(str(row["occurred_at"])),
        onboarding_transaction_id=str(row["onboarding_transaction_id"]),
        organization_id=str(row["organization_id"]),
        installation_id=str(row["installation_id"]),
        correlation_id=str(row["correlation_id"]),
        attempts=int(row["attempts"]),
    )


def _require_uuid7(value: str, *, name: str) -> None:
    if re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        value,
    ) is None:
        raise ValueError(f"{name} must be a lowercase UUIDv7")


def _require_cross_plane_id(value: str, *, name: str) -> None:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,127}", value) is None:
        raise ValueError(f"{name} must be a closed cross-plane identifier")


def _require_authorized_account_binding(binding: AuthorizedAccountBinding) -> None:
    if not all(
        (
            binding.creator_account_id,
            binding.installation_id,
            binding.platform_creator_id,
            binding.association_request_id,
        )
    ):
        raise ValueError("Authorized account binding fields must not be empty")
    if _SHA256_TEXT.fullmatch(binding.grant_bundle_sha256) is None:
        raise ValueError("Grant bundle digest must be lowercase SHA-256")
    if not binding.grant_reference_ids:
        raise ValueError("Authorized account binding requires its grant references")
    if binding.revoked_at is not None:
        raise ValueError("A newly recorded account binding must not be revoked")
    _time_text(binding.authorized_at)


def _authorized_account_binding(
    row: sqlite3.Row, *, grants: tuple[str, ...]
) -> AuthorizedAccountBinding:
    revoked = row["revoked_at"]
    return AuthorizedAccountBinding(
        creator_account_id=str(row["creator_account_id"]),
        installation_id=str(row["installation_id"]),
        platform_creator_id=str(row["platform_creator_id"]),
        association_request_id=str(row["association_request_id"]),
        grant_bundle_sha256=str(row["grant_bundle_sha256"]),
        authorized_at=_parse_time(str(row["authorized_at"])),
        grant_reference_ids=grants,
        revoked_at=None if revoked is None else _parse_time(str(revoked)),
    )


def _require_installation_key_reservation(
    reservation: InstallationKeyReservation,
) -> None:
    if not all(
        (
            reservation.provider_name,
            reservation.provider_key_name,
            reservation.algorithm,
        )
    ):
        raise ValueError("Installation key reservation fields must not be empty")
    _time_text(reservation.created_at)


def _require_installation_key_reference(
    reference: InstallationKeyReference,
) -> None:
    _require_installation_key_reservation(
        InstallationKeyReservation(
            reference.provider_name,
            reference.provider_key_name,
            reference.algorithm,
            reference.created_at,
        )
    )
    if not all(
        (
            reference.installation_key_id,
            reference.installation_key_jkt,
            reference.public_key_jwk,
        )
    ):
        raise ValueError("Installation key reference fields must not be empty")
    _time_text(reference.activated_at)
    if reference.activated_at < reference.created_at:
        raise ValueError("Installation key activation predates its reservation")


def _installation_key_reservation(row: sqlite3.Row) -> InstallationKeyReservation:
    return InstallationKeyReservation(
        provider_name=str(row["provider_name"]),
        provider_key_name=str(row["provider_key_name"]),
        algorithm=str(row["algorithm"]),
        created_at=_parse_time(str(row["created_at"])),
    )


def _installation_key_reference(row: sqlite3.Row) -> InstallationKeyReference:
    if row["activated_at"] is None:
        raise AuthenticationStateError("Installation key is not active")
    return InstallationKeyReference(
        provider_name=str(row["provider_name"]),
        provider_key_name=str(row["provider_key_name"]),
        algorithm=str(row["algorithm"]),
        installation_key_id=str(row["installation_key_id"]),
        installation_key_jkt=str(row["installation_key_jkt"]),
        public_key_jwk=str(row["public_key_jwk"]),
        created_at=_parse_time(str(row["created_at"])),
        activated_at=_parse_time(str(row["activated_at"])),
    )


def _validate_capability_license_reference(
    reference: VerifiedCapabilityLicenseReference,
) -> None:
    for name in (
        "reference_id",
        "license_id",
        "issuance_id",
        "object_digest",
        "compact_jws",
        "subject",
        "organization_id",
        "installation_id",
        "installation_key_id",
        "installation_key_jkt",
        "seat_id",
        "seat_scope",
        "capability",
        "compatible_artifact_family",
        "signer_kid",
    ):
        if not getattr(reference, name):
            raise ValueError(f"CapabilityLicense {name} must not be empty")
    if _SHA256_TEXT.fullmatch(reference.object_digest) is None:
        raise ValueError("CapabilityLicense object_digest is invalid")
    if hashlib.sha256(reference.compact_jws.encode("ascii")).hexdigest() != reference.object_digest:
        raise ValueError("CapabilityLicense object digest does not match signed bytes")
    _require_uuid7(reference.license_id, name="license_id")
    _require_uuid7(reference.issuance_id, name="issuance_id")
    if reference.capability != "analysis-run":
        raise ValueError("CapabilityLicense capability is unsupported")
    if reference.licensed_major_version < 1:
        raise ValueError("CapabilityLicense licensed major version is invalid")
    if any(
        isinstance(value, bool) or not isinstance(value, int) or value < 1
        for value in reference.fallback_major_versions
    ) or len(set(reference.fallback_major_versions)) != len(reference.fallback_major_versions):
        raise ValueError("CapabilityLicense fallback major versions are invalid")
    if reference.verification_source not in {"production", "development", "conformance"}:
        raise ValueError("CapabilityLicense verification source is invalid")
    _time_text(reference.verified_at)


def _verified_capability_license_reference(
    row: sqlite3.Row,
) -> VerifiedCapabilityLicenseReference:
    try:
        fallback = json.loads(str(row["fallback_major_versions"]))
    except json.JSONDecodeError as error:
        raise AuthenticationStateError(
            "CapabilityLicense fallback versions are invalid"
        ) from error
    if not isinstance(fallback, list) or not all(
        isinstance(value, int) and not isinstance(value, bool) for value in fallback
    ):
        raise AuthenticationStateError("CapabilityLicense fallback versions are invalid")
    return VerifiedCapabilityLicenseReference(
        reference_id=str(row["reference_id"]),
        license_id=str(row["license_id"]),
        issuance_id=str(row["issuance_id"]),
        object_digest=str(row["object_digest"]),
        compact_jws=str(row["compact_jws"]),
        subject=str(row["subject"]),
        organization_id=str(row["organization_id"]),
        installation_id=str(row["installation_id"]),
        installation_key_id=str(row["installation_key_id"]),
        installation_key_jkt=str(row["installation_key_jkt"]),
        seat_id=str(row["seat_id"]),
        seat_scope=str(row["seat_scope"]),
        capability=str(row["capability"]),
        licensed_major_version=int(row["licensed_major_version"]),
        compatible_artifact_family=str(row["compatible_artifact_family"]),
        update_rights=bool(row["update_rights"]),
        fallback_major_versions=tuple(fallback),
        signer_kid=str(row["signer_kid"]),
        verified_at=_parse_time(str(row["verified_at"])),
        verification_source=str(row["verification_source"]),  # type: ignore[arg-type]
    )


def _verified_grant_reference(row: sqlite3.Row) -> VerifiedGrantReference:
    allowed_value = row["allowed_creator_account_ids"]
    allowed_accounts: tuple[str, ...] | None = None
    if allowed_value is not None:
        parsed = json.loads(str(allowed_value))
        if not isinstance(parsed, list) or not all(
            isinstance(value, str) for value in parsed
        ):
            raise AuthenticationStateError(
                "Verified grant account scope is invalid"
            )
        allowed_accounts = tuple(parsed)
    roles_value = row["membership_roles"]
    membership_roles: tuple[str, ...] | None = None
    if roles_value is not None:
        parsed = json.loads(str(roles_value))
        if not isinstance(parsed, list) or not all(
            isinstance(value, str) for value in parsed
        ):
            raise AuthenticationStateError("Verified grant membership roles are invalid")
        membership_roles = tuple(parsed)
    return VerifiedGrantReference(
        reference_id=str(row["reference_id"]),
        grant_identifier=str(row["grant_identifier"]),
        grant_type=str(row["grant_type"]),
        grant_digest=str(row["grant_digest"]),
        issuer=str(row["issuer"]),
        subject=str(row["subject"]),
        installation_id=str(row["installation_id"]),
        creator_account_id=(
            None
            if row["creator_account_id"] is None
            else str(row["creator_account_id"])
        ),
        valid_from=_parse_time(str(row["valid_from"])),
        expires_at=_parse_time(str(row["expires_at"])),
        verified_at=_parse_time(str(row["verified_at"])),
        organization_id=(
            None if row["organization_id"] is None else str(row["organization_id"])
        ),
        installation_key_id=(
            None
            if row["installation_key_id"] is None
            else str(row["installation_key_id"])
        ),
        installation_key_jkt=(
            None
            if row["installation_key_jkt"] is None
            else str(row["installation_key_jkt"])
        ),
        membership_id=(
            None if row["membership_id"] is None else str(row["membership_id"])
        ),
        approval_id=(
            None if row["approval_id"] is None else str(row["approval_id"])
        ),
        approval_revision=(
            None
            if row["approval_revision"] is None
            else int(row["approval_revision"])
        ),
        entitlement_id=(
            None if row["entitlement_id"] is None else str(row["entitlement_id"])
        ),
        product_id=(
            None if row["product_id"] is None else str(row["product_id"])
        ),
        allowed_creator_account_ids=allowed_accounts,
        membership_roles=membership_roles,
        compact_jws=(
            None if row["compact_jws"] is None else str(row["compact_jws"])
        ),
    )


def _require_interval(start: datetime, end: datetime) -> None:
    if end <= start:
        raise ValueError("expiry must be later than issue time")
    _time_text(start)
    _time_text(end)


def _unique(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def _unique_keys(values: Iterable[RevocationKey]) -> tuple[RevocationKey, ...]:
    return tuple(dict.fromkeys(values))


def _record_value(record: AgentPairing | sqlite3.Row, name: str) -> str:
    if isinstance(record, AgentPairing):
        return str(getattr(record, name))
    return str(record[name])


# A write also removes what nothing needs any more, at most this many records of a kind, so an earlier store is
# cleared step by step. A record that is gone is refused.
_REMOVED_PER_WRITE = 32

# What the signed text says of a grant. Only a membership names its person there, so the same installation grant,
# account approval or licence can be recorded for somebody else. Its `issuer` and `subject` come from the caller.
_SIGNED_FIELDS = (
    "grant_type", "organization_id", "installation_id", "installation_key_id", "installation_key_jkt",
    "creator_account_id", "membership_id", "approval_id", "approval_revision", "entitlement_id", "product_id",
)
_KEPT_BY_A_RENEWAL = ("issuer", "subject", *_SIGNED_FIELDS)
_OLDER_IN_LINE = "g.valid_from<p.valid_from AND " + " AND ".join(f"g.{field} IS p.{field}" for field in _SIGNED_FIELDS)


def _remove_expired_challenges(connection: sqlite3.Connection, now: str) -> None:
    for challenge in _expired_names(connection, "auth_challenges", "challenge_id", now):
        _remove_record(connection, "challenge", ("auth_challenges",), "challenge_id", challenge)


def _remove_expired_tickets(connection: sqlite3.Connection, now: str) -> None:
    for ticket in _expired_names(connection, "runtime_tickets", "ticket_id", now):
        _remove_record(connection, "ticket", ("runtime_ticket_grants", "runtime_tickets"), "ticket_id", ticket)


def _remove_ended_sessions(connection: sqlite3.Connection, newest: str, now: str) -> None:
    """Remove the ended sessions that prove the same owner of the saved data as the newest one.

    A session stays while a ticket is bound to it or an unfinished pairing depends on it.
    """
    if _many_tickets_left(connection, now):
        return
    owner = """SELECT grant_type,organization_id,installation_key_jkt,allowed_creator_account_ids FROM bridge_session_grants
        JOIN verified_grant_references ON reference_id=grant_reference_id WHERE session_id="""
    for session, in connection.execute(f"""
        SELECT s.session_id FROM bridge_sessions s JOIN bridge_sessions n ON n.session_id=:newest
        WHERE (s.revoked_at IS NOT NULL OR s.expires_at<=:now)
          AND (s.credential_id,s.creator_account_id,s.role)=(n.credential_id,n.creator_account_id,n.role)
          AND NOT EXISTS ({owner}s.session_id EXCEPT {owner}n.session_id)
          AND NOT EXISTS ({owner}n.session_id EXCEPT {owner}s.session_id)
          AND NOT EXISTS (SELECT 1 FROM auth_revocation_bindings b
            WHERE b.scope_type='bridge_session' AND b.scope_id=s.session_id AND b.object_id<>s.session_id)
          AND NOT EXISTS (SELECT 1 FROM companion_pairing_windows
            WHERE s.session_id IN (opening_session_id,confirmation_session_id)
              AND state IN ('open','offered','awaiting_confirmation','confirmed'))
        LIMIT :step""", dict(newest=newest, now=now, step=_REMOVED_PER_WRITE)).fetchall():
        _remove_record(connection, "bridge_session", ("bridge_session_grants", "bridge_sessions"), "session_id", session)
        connection.execute("DELETE FROM auth_revocation_state WHERE scope_type='bridge_session' AND scope_id=?", (session,))


def _remove_replaced_grants(connection: sqlite3.Connection, replaced: str, now: str) -> None:
    """Remove the replaced grants that were signed before the one replaced last.

    That one stays, because `_is_older_than_ended_grant` needs it to refuse the removed ones.
    """
    if _many_tickets_left(connection, now):
        return
    for grant, in connection.execute(f"""
        SELECT g.reference_id FROM verified_grant_references p JOIN verified_grant_references g ON {_OLDER_IN_LINE}
        JOIN auth_revocation_state r ON r.scope_type='verified_grant' AND r.scope_id=g.reference_id AND r.reason='replaced'
        WHERE p.reference_id=:replaced
          -- Keep the decision that hides an older proof of ownership on the same installation key.
          AND NOT EXISTS (SELECT 1 FROM verified_grant_references u WHERE u.revoked_at IS NULL
            AND u.grant_type=g.grant_type AND u.installation_id=g.installation_id AND u.valid_from<=g.valid_from
            AND u.installation_key_id=g.installation_key_id AND u.installation_key_jkt=g.installation_key_jkt)
          AND NOT EXISTS (SELECT 1 FROM auth_revocation_bindings WHERE scope_type='verified_grant' AND scope_id=g.reference_id)
          AND NOT EXISTS (SELECT 1 FROM agent_pairing_grants WHERE grant_reference_id=g.reference_id)
          AND NOT EXISTS (SELECT 1 FROM authorized_account_binding_grants WHERE grant_reference_id=g.reference_id)
          AND NOT EXISTS (SELECT 1 FROM companion_pairing_windows
            WHERE g.reference_id IN (installation_grant_reference_id,creator_account_binding_reference_id))
          -- A pending request can still receive the same approval for this account.
          AND NOT EXISTS (SELECT 1 FROM provisioning_candidates c WHERE c.state='pending' AND g.grant_type='creator_account_binding'
            AND c.installation_id=g.installation_id AND c.organization_id=g.organization_id AND c.creator_account_id=g.creator_account_id)
        LIMIT :step""", dict(replaced=replaced, step=_REMOVED_PER_WRITE)).fetchall():
        connection.execute("DELETE FROM verified_grant_references WHERE reference_id=?", (grant,))
        connection.execute("DELETE FROM auth_revocation_state WHERE scope_type='verified_grant' AND scope_id=?", (grant,))


def _is_older_than_ended_grant(connection: sqlite3.Connection, reference_id: str) -> bool:
    """Whether a grant of the same line that was signed later has already ended, for any reason."""
    return connection.execute(f"""
        SELECT 1 FROM verified_grant_references g JOIN verified_grant_references p ON {_OLDER_IN_LINE}
        WHERE g.reference_id=? AND p.revoked_at IS NOT NULL LIMIT 1""", (reference_id,)).fetchone() is not None


def _many_tickets_left(connection: sqlite3.Connection, now: str) -> bool:
    _remove_expired_tickets(connection, now)
    # Foreign keys to a session and a grant have no index, so each deleted one has every ticket read.
    return connection.execute("SELECT 1 FROM runtime_tickets LIMIT 1 OFFSET ?", (_REMOVED_PER_WRITE,)).fetchone() is not None


def _expired_names(connection: sqlite3.Connection, table: str, key: str, now: str) -> list[str]:
    rows = connection.execute(f"SELECT {key} FROM {table} WHERE expires_at<=? LIMIT ?", (now, _REMOVED_PER_WRITE))
    return [name for name, in rows.fetchall()]


def _remove_record(connection: sqlite3.Connection, kind: str, tables: tuple[str, ...], key: str, name: str) -> None:
    connection.execute("DELETE FROM auth_revocation_bindings WHERE object_type=? AND object_id=?", (kind, name))
    for table in tables:
        connection.execute(f"DELETE FROM {table} WHERE {key}=?", (name,))
