"""Bound WebSocket sessions and in-memory transport state."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial, wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal
from uuid import UUID, uuid4

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from app.core import failure_report
from app.core.config import settings
from app.core.repeats import QUIET_SECONDS
from app.persistence import sqlite_api as sqlite3
from app.protocol import BRAIN_TO_AGENT_ADAPTER, BRAIN_TO_BRIDGE_ADAPTER
from app.services.agent_configuration import (
    BOOTSTRAP_CONFIG_REVISION,
    AgentConfigurationAuthority,
)
from app.services.command_execution import (
    CommandDeliveryTarget,
    CommandRecord,
    CommandService,
)
from app.persistence.database import LocalSQLite
from app.persistence.auth import SQLiteAuthenticationStore
from app.persistence.companion_pairing import CompanionPairingPersistence, PAIRING_RESOURCE
from app.persistence.history import (
    IngestResult, InvariantViolation, ProjectionCursorStale, ProjectionDamaged, ProjectionReplayPending, StreamKey,
)
from app.persistence.catchup import CatchupPolicy
from app.persistence.catchup_events import subscribe_authority_changes
from app.persistence.migrations import is_unreadable
from app.persistence.nlp_dependencies import model_changes
from app.persistence.store_writer import WriterClosed
from app.provisioning.events import events
from app.provisioning.progress_reporting import (
    OnboardingProgressCoordinator,
)
from app.security.account_bindings import eligible_accounts
from app.security.activation_gate import runtime_is_activated
from app.security.companion_session_authority import CompanionSessionError
from app.transport.companion_records import CompanionRecordError
from app.utils.logger import logger

if TYPE_CHECKING:
    from app.persistence.factory import CanonicalRepositories


DEV_AGENT_AUTH_TICKET = "onlyfans-agent-local-ticket-v2"
DEV_BRIDGE_AUTH_TICKET = "onlyfans-bridge-local-ticket-v2"
DEV_PRINCIPAL_ID = "dev-principal"
DEV_ACCOUNT_ID = "dev-creator-account"
REQUIRED_CONFIG_REVISION = BOOTSTRAP_CONFIG_REVISION
HEARTBEAT_INTERVAL_SECONDS = settings.agent_heartbeat_interval_seconds
LEASE_TIMEOUT_SECONDS = settings.agent_lease_timeout_seconds
LEASE_EXPIRED_CLOSE_CODE = 4001
PRESENCE_TTL_SECONDS = 120
# Failed work on the inbox is repeated and told to the pages like their own failed reads (resultRead.ts).
PROJECTION_RETRY_SECONDS, PROJECTION_RETRY_LIMIT_SECONDS = 2, 30
PROJECTION_FAILURE_QUIET_SECONDS = QUIET_SECONDS


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def agent_authorization(websocket):
    factory = getattr(websocket, "authorization_guard", None)
    return factory() if factory is not None else nullcontext()


def _guard_agent_write(operation):
    @wraps(operation)
    def guarded(self, lease, *args, **kwargs):
        with agent_authorization(lease.websocket):
            if not self.is_current_fence(lease):
                raise AuthorizationError("Agent connection is no longer current")
            return operation(self, lease, *args, **kwargs)

    return guarded



def _authentication_store(path: str) -> SQLiteAuthenticationStore:
    """Open one validated authentication store per path."""

    return SQLiteAuthenticationStore.session_store(Path(path))


def authorized_account_ids() -> frozenset[str]:
    """Return creator accounts with current durable authorization."""

    try:
        store = _authentication_store(str(settings.auth_database_path))
        with store.database.shared_reads():
            accounts = eligible_accounts(store, now=utc_now())
    except (OSError, ValueError, sqlite3.Error):
        return frozenset()
    return frozenset(account.creator_account_id for account in accounts)


@dataclass(slots=True)
class AgentLease:
    websocket: WebSocket
    principal_id: str
    creator_account_id: str
    connection_id: UUID
    fencing_token: str
    agent_installation_id: UUID
    agent_stream_id: UUID
    config_auth_ticket: str
    applied_config_revision: str | None
    last_heartbeat_at: datetime
    lease_timeout_seconds: int = LEASE_TIMEOUT_SECONDS
    status: Literal["connected", "stale", "disconnected"] = "connected"
    refused_coverage_seq: int | None = None
    pending_snapshot_id: UUID | None = None
    acknowledged_source_seq: int = 0
    # Admission fences the old writer before the new socket has its session.
    push_state: Literal["opening", "config_pending", "ready"] = "opening"


class ProgressStream:
    """Keep the latest authorized sample and flush stage changes immediately."""

    def __init__(self, read, deliver, *, clock=None):
        self.read, self.deliver = read, deliver
        self.clock = clock or asyncio.get_running_loop().time
        self.sequence, self.due, self.stage, self.last = 0, 0, None, None
        self.repair = False

    async def publish(self, stage, *, repair=False):
        self.repair |= repair
        remaining = self.due - self.clock()
        if self.sequence and stage == self.stage and remaining > 0:
            return remaining
        sample = await asyncio.to_thread(self.read)
        changed = stage != self.stage and sample["status"] == "current"
        self.stage, self.due = stage, self.clock() + 1
        if self.repair or sample != self.last or changed:
            self.sequence += 1
            self.last, self.repair = sample, False
            await self.deliver(dict(sample, sequence=self.sequence, sampled_at=utc_now().isoformat()))
        return None


def bridge_freshness(value, binding):
    if "state.catchup_freshness.v2" in binding.capabilities:
        return value
    legacy = {key: item for key, item in value.items() if key not in {"unreadable_chats", "proven_until"}}
    if legacy["reason"] in {"chats_unreadable", "history_off"}:
        legacy.update(status="behind", reason="check_incomplete")
    return legacy


def frame_text(adapter: Any, message_type: str, payload: dict[str, Any], correlation_id: UUID | str | None = None) -> str:
    """Return one validated protocol frame as it is sent."""
    document: dict[str, Any] = {
        "type": message_type,
        "protocol_version": "2",
        "message_id": str(uuid4()),
        "payload": payload,
    }
    if correlation_id is not None:
        document["correlation_id"] = str(correlation_id)
    model = adapter.validate_json(json.dumps(document))
    exclude = ({"payload": {"catchup_freshness"}}
               if message_type == "state.snapshot" and "catchup_freshness" not in payload else None)
    return model.model_dump_json(exclude=exclude)


@dataclass(slots=True)
class BridgeBinding:
    websocket: WebSocket
    principal_id: str
    creator_account_id: str
    connection_id: UUID
    bridge_session_id: UUID
    capabilities: tuple[str, ...] = ()
    view_revision: int | None = None
    data_revision: int | None = None
    window: dict = field(default_factory=dict)
    shown: str | None = None
    parent_session_id: str | None = None
    pairing_revision: int | None = None
    marker: str | None = None
    # The frames that wait to be sent, only the newest of each kind.
    waiting: dict = field(default_factory=dict)
    queued: asyncio.Event = field(default_factory=asyncio.Event)
    sender: asyncio.Task | None = None
    startup: Any = None
    # Removals covered by the list handed to the sender. None asks for a list.
    listed: int | None = None
    queue_system_repair: Any = None
    report: ProgressStream | None = None
    model: ProgressStream | None = None
    watching: asyncio.Task | None = None


ADVERTISED_TASK_PURPOSES = frozenset({"browser.access", "browser.identity", "browser.history-permission"})
BROWSER_CONTROL_ACTIONS = frozenset({"capture.pause", "capture.resume", "companion.revoked",
    "browser.open.setup", "browser.open.access", "browser.open.history", "browser.open.creator"})


@dataclass(slots=True)
class BrowserSession:
    """One authenticated companion session that reports browser state and accepts controls."""

    pairing_id: str
    send: Callable[[dict[str, Any]], Awaitable[None]]
    surface: dict[str, Any] | None = None
    full_intent: dict[str, Any] | None = None
    capture_control: dict[str, Any] | None = None
    capture_control_supported: bool = False
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Set only by this session's own advertisement; an older extension never advertises.
    end_control: bool = False
    task_purposes: frozenset[str] = frozenset()
    waiting_control: bool = False


@dataclass(slots=True)
class FailedProjection:
    """Work on one account's inbox that failed, until an attempt succeeds."""

    since: float
    delay: float
    repeat: asyncio.TimerHandle | None = None
    # Only a new start of the program rebuilds a damaged file. None until an error asks for the check.
    damaged: bool | None = None

    def cancel(self) -> None:
        if self.repeat is not None:
            self.repeat.cancel()

    def lasts(self) -> bool:
        return time.monotonic() - self.since >= PROJECTION_FAILURE_QUIET_SECONDS


@dataclass(slots=True)
class PresenceRecord:
    creator_account_id: str
    observation_id: int
    observed_at: datetime
    server_received_at: datetime
    expires_at: datetime
    online_platform_user_ids: list[str]
    freshness: Literal["current", "unknown"] = "current"


@dataclass(frozen=True, slots=True)
class AgentPairingGrant:
    principal_id: str
    creator_account_id: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class AgentConfigGrant:
    creator_account_id: str
    agent_installation_id: UUID
    expires_at: datetime


class AuthenticationError(ValueError):
    """Raised when the development ticket cannot authorize a hello."""


class AuthorizationError(ValueError):
    """Raised when an authenticated development principal cannot access an account."""


async def session_allows(guard) -> bool:
    """Ask a page's session check. An answer in memory needs no thread."""
    if guard is None:
        return True
    held = getattr(guard, "held", None)
    if held is not None and held() is True:
        return True
    return await asyncio.to_thread(guard)


class InMemoryTransportManager:
    """Account-partitioned sessions, leases, presence, and ingestion cursors."""

    def __init__(
        self,
        repositories: CanonicalRepositories,
        *,
        onboarding_progress: OnboardingProgressCoordinator | None = None,
    ) -> None:
        # Retain the repository aggregate so its disposable TemporaryDirectory
        # remains alive for the full manager lifetime in isolated tests.
        self._repositories = repositories
        self.active_agents: dict[str, AgentLease] = {}
        self.agent_connections: dict[UUID, AgentLease] = {}
        self.bridges: dict[UUID, BridgeBinding] = {}
        self.presence: dict[str, PresenceRecord] = {}
        self._agent_pairing_grants: dict[str, AgentPairingGrant] = {}
        self._agent_config_grants: dict[str, AgentConfigGrant] = {}
        self.history = repositories.history
        self.catchup = self.history.catchup
        self.catchup.policy = CatchupPolicy(**{
            name: getattr(settings, name) for name in CatchupPolicy.__dataclass_fields__
        })
        self._catchup_states: dict[str, str] = {}
        self.projection = repositories.projection
        self.config_authority = AgentConfigurationAuthority(
            repositories.configuration, authorized_accounts=authorized_account_ids
        )
        self.commands = CommandService(repositories.commands)
        self.canonical_database = repositories.database
        self.projection_database = repositories.projection_database
        self._sweeper_task: asyncio.Task[None] | None = None
        self._projection_tasks: dict[
            str, asyncio.Task[dict[str, Any] | None]
        ] = {}
        self._projection_pending_accounts: set[str] = set()
        self._projection_failures: dict[str, FailedProjection] = {}
        self._onboarding_progress = onboarding_progress
        self._pairing_wake = asyncio.Event()
        self._companion_tasks: set[asyncio.Task[None]] = set()
        # Authenticated extension sessions that accept session controls, by account.
        self._browser_sessions: dict[str, dict[int, BrowserSession]] = {}
        self._browser_session_ids = 0
        # Set by the onboarding owner: replays ended tasks dispatched to this session's pairing.
        self.browser_task_advertised: Callable[[BrowserSession], Awaitable[None]] | None = None
        self._catchup_auth_path = Path(settings.auth_database_path).resolve()
        subscribe_authority_changes(self._capture_authority_changed)

    def _capture_authority_changed(self, path, at):
        if Path(path).resolve() != self._catchup_auth_path:
            return
        with self.canonical_database.transaction() as connection:
            accounts = connection.execute("SELECT creator_account_id FROM message_catchup").fetchall()
            for account, in accounts:
                self.catchup.epoch_changed(account, now=at, connection=connection)

    @staticmethod
    def _development_stub_allowed() -> bool:
        auth_mode = settings.websocket_auth_mode
        bind_host = getattr(settings, "websocket_bind_host", "127.0.0.1")
        environment = settings.environment.lower()
        local_hosts = {"127.0.0.1", "localhost", "::1"}
        return (
            auth_mode == "development_stub"
            and environment in {"development", "dev", "local", "test"}
            and bind_host in local_hosts
        )

    def _local_runtime_allowed(self) -> bool:
        return getattr(settings, "websocket_bind_host", "127.0.0.1") in {
            "127.0.0.1",
            "localhost",
            "::1",
        }

    @staticmethod
    def _require_activated_runtime() -> None:
        if not runtime_is_activated():
            raise AuthenticationError("The local runtime is not activated")

    def validate_auth_configuration(self) -> None:
        if not self._local_runtime_allowed():
            raise RuntimeError("Brain runtime authentication requires a loopback bind host")
        if (
            settings.websocket_auth_mode == "development_stub"
            and not self._development_stub_allowed()
        ):
            raise RuntimeError(
                "Development stub authentication requires a local development exposure"

            )

    @staticmethod
    def _ticket_key(ticket: str) -> str:
        return hashlib.sha256(ticket.encode("utf-8")).hexdigest()

    def _expire_auth_grants(self, now: datetime) -> None:
        self._agent_pairing_grants = {
            key: grant
            for key, grant in self._agent_pairing_grants.items()
            if grant.expires_at > now
        }
        self._agent_config_grants = {
            key: grant
            for key, grant in self._agent_config_grants.items()
            if grant.expires_at > now
        }

    @staticmethod
    def _runtime_ticket_secret() -> bytes:
        return settings.security_signing_secret.get_secret_value().encode("utf-8")

    @staticmethod
    def _base64(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")

    @classmethod
    def _issue_runtime_ticket(
        cls,
        *,
        purpose: Literal["agent-reconnect", "agent-config", "bridge-websocket"],
        principal_id: str,
        creator_account_id: str,
        ttl_seconds: int,
        agent_installation_id: UUID | None = None,
        bridge_session_id: UUID | None = None,
        parent_session_id: str | None = None,
        role: Literal["creator", "operator", "agent"] = "agent",
        now: datetime | None = None,
    ) -> str:
        issued_at = now or utc_now()
        issued_timestamp = int(issued_at.timestamp())
        document = {
            "account": creator_account_id,
            "bridge_session": None if bridge_session_id is None else str(bridge_session_id),
            "exp": issued_timestamp + ttl_seconds,
            "iat": issued_timestamp,
            "installation": (
                None if agent_installation_id is None else str(agent_installation_id)
            ),
            "nonce": secrets.token_urlsafe(18),
            "principal": principal_id,
            "purpose": purpose,
            "role": role,
            "v": 2,
        }
        if parent_session_id is not None:
            document["local_session"] = parent_session_id
        payload = json.dumps(document, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
        signature = hmac.new(
            cls._runtime_ticket_secret(), payload, hashlib.sha256
        ).digest()
        return f"local-v2.{cls._base64(payload)}.{cls._base64(signature)}"

    @classmethod
    def _verify_runtime_ticket(
        cls,
        ticket: str,
        *,
        purpose: Literal["agent-reconnect", "agent-config", "bridge-websocket"],
        creator_account_id: str,
        agent_installation_id: UUID | None = None,
        bridge_session_id: UUID | None = None,
        parent_session_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        try:
            prefix, encoded_payload, encoded_signature = ticket.split(".", 2)
            if prefix != "local-v2":
                raise ValueError("prefix")
            payload = base64.urlsafe_b64decode(
                (encoded_payload + "=" * (-len(encoded_payload) % 4)).encode("ascii")
            )
            signature = base64.urlsafe_b64decode(
                (encoded_signature + "=" * (-len(encoded_signature) % 4)).encode("ascii")
            )
            expected = hmac.new(
                cls._runtime_ticket_secret(), payload, hashlib.sha256
            ).digest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError("signature")
            document = json.loads(payload)
            expires_at = int(document["exp"])
            issued_at = int(document["iat"])
        except (ValueError, TypeError, KeyError, UnicodeError, json.JSONDecodeError) as error:
            raise AuthenticationError("Runtime ticket is invalid") from error
        expected_installation = (
            None if agent_installation_id is None else str(agent_installation_id)
        )
        expected_bridge_session = (
            None if bridge_session_id is None else str(bridge_session_id)
        )
        expected = {
            "account": creator_account_id,
            "bridge_session": expected_bridge_session,
            "exp": expires_at,
            "iat": issued_at,
            "installation": expected_installation,
            "nonce": document.get("nonce"),
            "principal": document.get("principal"),
            "purpose": purpose,
            "role": document.get("role"),
            "v": 2,
        }
        if parent_session_id is not None:
            expected["local_session"] = parent_session_id
        if document != expected:
            raise AuthenticationError("Runtime ticket binding is invalid")
        authenticated_at = int((now or utc_now()).timestamp())
        if issued_at > authenticated_at or expires_at <= authenticated_at:
            raise AuthenticationError("Runtime ticket has expired")
        if not isinstance(document["principal"], str) or not document["principal"]:
            raise AuthenticationError("Runtime ticket principal is invalid")
        if not isinstance(document.get("nonce"), str) or not document["nonce"]:
            raise AuthenticationError("Runtime ticket nonce is invalid")
        maximum_lifetime = {
            "agent-reconnect": settings.agent_reconnect_ticket_ttl_seconds,
            "agent-config": settings.agent_config_ticket_ttl_seconds,
            "bridge-websocket": settings.bridge_ticket_ttl_seconds,
        }[purpose]
        if expires_at - issued_at <= 0 or expires_at - issued_at > maximum_lifetime:
            raise AuthenticationError("Runtime ticket lifetime is invalid")
        if purpose.startswith("agent-") and document["role"] != "agent":
            raise AuthenticationError("Runtime ticket role is invalid")
        if purpose == "bridge-websocket" and document["role"] not in {
            "creator",
            "operator",
        }:
            raise AuthenticationError("Runtime ticket role is invalid")
        return document

    @classmethod
    def issue_bridge_ticket(
        cls,
        *,
        principal_id: str,
        creator_account_id: str,
        role: Literal["creator", "operator"],
        bridge_session_id: UUID | None = None,
        parent_session_id: str | None = None,
        ttl_seconds: int | None = None,
        now: datetime | None = None,
    ) -> str:
        return cls._issue_runtime_ticket(
            purpose="bridge-websocket",
            principal_id=principal_id,
            creator_account_id=creator_account_id,
            bridge_session_id=bridge_session_id,
            parent_session_id=parent_session_id,
            role=role,
            ttl_seconds=ttl_seconds or settings.bridge_ticket_ttl_seconds,
            now=now,
        )

    def issue_agent_pairing_ticket(
        self,
        *,
        principal_id: str,
        creator_account_id: str,
        now: datetime | None = None,
    ) -> tuple[str, datetime]:
        if not self._local_runtime_allowed():
            raise AuthenticationError("Local Agent pairing is disabled")
        issued_at = now or utc_now()
        self._expire_auth_grants(issued_at)
        ticket = f"pair-{secrets.token_urlsafe(32)}"
        expires_at = issued_at + timedelta(
            seconds=settings.agent_pairing_ticket_ttl_seconds
        )
        self._agent_pairing_grants[self._ticket_key(ticket)] = AgentPairingGrant(
            principal_id=principal_id,
            creator_account_id=creator_account_id,
            expires_at=expires_at,
        )
        return ticket, expires_at

    def authenticate_agent_handshake(
        self,
        auth_ticket: str,
        requested_account: str,
        agent_installation_id: UUID,
        *,
        now: datetime | None = None,
    ) -> tuple[str, str, str, str]:
        """Consume a pairing ticket or verify a bounded reconnect ticket."""
        self._require_activated_runtime()
        authenticated_at = now or utc_now()
        self._expire_auth_grants(authenticated_at)
        if (
            self._development_stub_allowed()
            and auth_ticket == DEV_AGENT_AUTH_TICKET
            and requested_account == DEV_ACCOUNT_ID
        ):
            principal_id = DEV_PRINCIPAL_ID
            account_id = DEV_ACCOUNT_ID
        elif auth_ticket.startswith("local-v2."):
            document = self._verify_runtime_ticket(
                auth_ticket,
                purpose="agent-reconnect",
                creator_account_id=requested_account,
                agent_installation_id=agent_installation_id,
                now=authenticated_at,
            )
            principal_id = str(document["principal"])
            account_id = requested_account
        else:
            grant = self._agent_pairing_grants.pop(self._ticket_key(auth_ticket), None)
            if grant is None or grant.expires_at <= authenticated_at:
                raise AuthenticationError(
                    "Agent pairing ticket is invalid, expired, or already used"
                )
            if grant.creator_account_id != requested_account:
                raise AuthenticationError("Agent pairing ticket is bound to another account")
            principal_id = grant.principal_id
            account_id = grant.creator_account_id
        reconnect_ticket = self._issue_runtime_ticket(
            purpose="agent-reconnect",
            principal_id=principal_id,
            creator_account_id=account_id,
            agent_installation_id=agent_installation_id,
            ttl_seconds=settings.agent_reconnect_ticket_ttl_seconds,
            now=authenticated_at,
        )
        config_ticket = self._issue_runtime_ticket(
            purpose="agent-config",
            principal_id=principal_id,
            creator_account_id=account_id,
            agent_installation_id=agent_installation_id,
            ttl_seconds=settings.agent_config_ticket_ttl_seconds,
            now=authenticated_at,
        )
        return principal_id, account_id, reconnect_ticket, config_ticket

    @classmethod
    def authenticate(
        cls,
        auth_ticket: str,
        requested_account: str,
        *,
        role: Literal["agent", "bridge"],
        bridge_session_id: UUID | None = None,
        parent_session_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[str, str]:
        cls._require_activated_runtime()
        expected_ticket = (
            DEV_AGENT_AUTH_TICKET if role == "agent" else DEV_BRIDGE_AUTH_TICKET
        )
        if (
            cls._development_stub_allowed()
            and auth_ticket == expected_ticket
            and parent_session_id is None
            and requested_account == DEV_ACCOUNT_ID
        ):
            return DEV_PRINCIPAL_ID, DEV_ACCOUNT_ID
        if role == "bridge":
            try:
                document = cls._verify_runtime_ticket(
                    auth_ticket,
                    purpose="bridge-websocket",
                    creator_account_id=requested_account,
                    bridge_session_id=bridge_session_id,
                    parent_session_id=parent_session_id,
                    now=now,
                )
            except AuthenticationError:
                # A page-bootstrap ticket predates the client-generated page
                # session id. Explicitly session-bound tickets never match
                # this unbound shape and therefore cannot be downgraded.
                document = cls._verify_runtime_ticket(
                    auth_ticket,
                    purpose="bridge-websocket",
                    creator_account_id=requested_account,
                    bridge_session_id=None,
                    parent_session_id=parent_session_id,
                    now=now,
                )
            return str(document["principal"]), requested_account
        raise AuthenticationError("Invalid authentication ticket or unauthorized account")

    def authenticate_agent_config(
        self,
        auth_ticket: str,
        requested_account: str,
        agent_installation_id: UUID,
        *,
        now: datetime | None = None,
    ) -> tuple[str, str]:
        self._require_activated_runtime()
        if (
            self._development_stub_allowed()
            and auth_ticket == DEV_AGENT_AUTH_TICKET
            and requested_account == DEV_ACCOUNT_ID
        ):
            return DEV_PRINCIPAL_ID, DEV_ACCOUNT_ID
        document = self._verify_runtime_ticket(
            auth_ticket,
            purpose="agent-config",
            creator_account_id=requested_account,
            agent_installation_id=agent_installation_id,
            now=now,
        )
        return str(document["principal"]), requested_account

    def authenticate_agent_storage_rotation(
        self,
        *,
        config_auth_ticket: str,
        reconnect_auth_ticket: str,
        requested_account: str,
        agent_installation_id: UUID,
        now: datetime | None = None,
    ) -> tuple[str, str]:
        """Require matching config and reconnect authority before resealing."""

        self._require_activated_runtime()
        authenticated_at = now or utc_now()
        config = self._verify_runtime_ticket(
            config_auth_ticket,
            purpose="agent-config",
            creator_account_id=requested_account,
            agent_installation_id=agent_installation_id,
            now=authenticated_at,
        )
        reconnect = self._verify_runtime_ticket(
            reconnect_auth_ticket,
            purpose="agent-reconnect",
            creator_account_id=requested_account,
            agent_installation_id=agent_installation_id,
            now=authenticated_at,
        )
        if config["principal"] != reconnect["principal"]:
            raise AuthorizationError("Agent storage credentials do not share one principal")
        return str(config["principal"]), requested_account

    async def start(self) -> None:
        self.validate_auth_configuration()
        self.catchup.restart(now=utc_now())
        if self._onboarding_progress is not None:
            try:
                await self._onboarding_progress.start()
            except Exception:
                pass
        if self._sweeper_task is None or self._sweeper_task.done():
            self._sweeper_task = asyncio.create_task(self._sweep(), name="agent-transport-expiry")
        pending_accounts = await asyncio.to_thread(self.projection.pending_accounts)
        indexing = await asyncio.to_thread(self.projection.pending_inbox_accounts)
        for account_id in dict.fromkeys(pending_accounts + indexing):
            self.schedule_projection(account_id)

    async def stop(self) -> None:
        await asyncio.gather(*map(self.disconnect_bridge, tuple(self.bridges)))
        for watcher in self._companion_tasks:
            watcher.cancel()
        await asyncio.gather(*self._companion_tasks, return_exceptions=True)
        if self._onboarding_progress is not None:
            try:
                await self._onboarding_progress.stop()
            except Exception:
                pass
        task = self._sweeper_task
        self._sweeper_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._forget_projection_failures()
        projection_tasks = list(self._projection_tasks.values())
        if projection_tasks:
            await asyncio.gather(*projection_tasks, return_exceptions=True)
            self._forget_projection_failures()

    def _projection_failed(self, account_id: str, damaged: bool | None = None) -> FailedProjection:
        """Start failed work again after a pause, which can't cure a damaged file."""
        failure = self._projection_failures.setdefault(
            account_id, FailedProjection(since=time.monotonic(), delay=PROJECTION_RETRY_SECONDS))
        failure.cancel()
        failure.damaged = damaged
        if not damaged:
            failure.repeat = asyncio.get_running_loop().call_later(failure.delay, self.schedule_projection, account_id)
            failure.delay = min(PROJECTION_RETRY_LIMIT_SECONDS, 2 * failure.delay)
        return failure

    def _forget_projection_failures(self) -> None:
        for failure in self._projection_failures.values():
            failure.cancel()
        self._projection_failures.clear()

    async def _sweep(self) -> None:
        with suppress(WriterClosed):
            while True:
                await asyncio.sleep(1)
                await self.expire(utc_now())

    def reset(self) -> None:
        """Clear replaceable state between isolated application/test runs."""
        self.active_agents.clear()
        self.agent_connections.clear()
        self.bridges.clear()
        self.presence.clear()
        self._catchup_states.clear()
        self._agent_pairing_grants.clear()
        self._agent_config_grants.clear()
        self._pairing_wake = asyncio.Event()
        for sessions in self._browser_sessions.values():
            for session in sessions.values():
                for entry in session.tasks.values():
                    entry["expiry"].cancel()
                    if not entry["ack"].done() and not entry["ack"].get_loop().is_closed():
                        entry["ack"].set_result("unconfirmed")
        self._browser_sessions.clear()
        for task in self._companion_tasks:
            if not task.done() and not task.get_loop().is_closed():
                task.cancel()
        self._companion_tasks.clear()
        self.canonical_database.writer.open()
        self.projection.reset()
        self.history.reset()
        self.commands.reset()
        self.config_authority.reset()
        for task in self._projection_tasks.values():
            if not task.done():
                task.cancel()
        self._projection_tasks.clear()
        self._projection_pending_accounts.clear()
        self._forget_projection_failures()

    def _admit_agent(self, lease: AgentLease, *, catchup: bool, now: datetime | None):
        """Bind the installation's configuration and make this lease the account's current one."""
        creator_account_id = lease.creator_account_id
        with agent_authorization(lease.websocket):
            config_record = self.config_authority.bind_installation(
                creator_account_id,
                lease.agent_installation_id,
                lease.applied_config_revision,
            )
            history_settings = self.history.history_settings(creator_account_id)
            if history_settings["required_config_revision"] is None:
                self.history.bind_history_config(
                    creator_account_id,
                    settings_revision=int(history_settings["settings_revision"]),
                    config_revision=config_record.required_config_revision,
                )
            elif (
                history_settings["required_config_revision"]
                != config_record.required_config_revision
                and (
                    history_settings["effective_config_revision"]
                    != history_settings["required_config_revision"]
                    or history_settings["effective_settings_revision"]
                    != history_settings["settings_revision"]
                )
            ):
                bound_document = self.config_authority.repository.document(
                    creator_account_id, history_settings["required_config_revision"],
                )
                required_document = self.config_authority.repository.document(
                    creator_account_id, config_record.required_config_revision,
                )
                if bound_document is not None and required_document is not None:
                    bound_history = bound_document.history_acquisition.model_dump(mode="json")
                    required_history = required_document.history_acquisition.model_dump(mode="json")
                    if bound_history["authorized_platform_creator_id"] is None:
                        bound_history["authorized_platform_creator_id"] = required_history[
                            "authorized_platform_creator_id"
                        ]
                    if bound_history == required_history:
                        self.history.move_pending_history_config(
                            creator_account_id,
                            settings_revision=int(history_settings["settings_revision"]),
                            old_config_revision=history_settings["required_config_revision"],
                            config_revision=config_record.required_config_revision,
                        )
            if (
                config_record.applied_config_revision
                == config_record.required_config_revision
            ):
                self.history.mark_history_config_applied(
                    creator_account_id,
                    config_record.required_config_revision,
                )
            lease.applied_config_revision = config_record.applied_config_revision
            lease.last_heartbeat_at = now or utc_now()
            previous = self.active_agents.get(creator_account_id)
            if previous is not None:
                previous.status = "disconnected"
            self.active_agents[creator_account_id] = lease
            self.agent_connections[lease.connection_id] = lease
            if lease.acknowledged_source_seq:
                self.history.require_recovery(self.stream_key(lease), lease.acknowledged_source_seq, "rollback")
            self.catchup.admit(creator_account_id, installation=str(lease.agent_installation_id),
                stream=str(lease.agent_stream_id), supported=catchup, now=lease.last_heartbeat_at)
        return config_record

    async def bind_agent(
        self,
        websocket: WebSocket,
        *,
        principal_id: str,
        creator_account_id: str,
        agent_installation_id: UUID,
        agent_stream_id: UUID,
        config_auth_ticket: str = DEV_AGENT_AUTH_TICKET,
        applied_config_revision: str | None,
        capabilities: list[str] | tuple[str, ...] = (),
        acknowledged_source_seq: int = 0,
        now: datetime | None = None,
    ) -> AgentLease:
        lease = AgentLease(
            websocket=websocket,
            principal_id=principal_id,
            creator_account_id=creator_account_id,
            connection_id=uuid4(),
            fencing_token=f"fence-{secrets.token_urlsafe(24)}",
            agent_installation_id=agent_installation_id,
            agent_stream_id=agent_stream_id,
            config_auth_ticket=config_auth_ticket,
            applied_config_revision=applied_config_revision,
            last_heartbeat_at=now or utc_now(),
            acknowledged_source_seq=acknowledged_source_seq,
        )
        try:
            config_record = await self.canonical_database.writer.run(
                self._admit_agent, lease, catchup="history.catchup.v1" in capabilities, now=now)
            await self.broadcast_agent_state(creator_account_id)
            await self.broadcast_catchup(creator_account_id)
            await self._observe_companion_progress(
                lease, config_record,
                echoed_revision=applied_config_revision,
            )
        except BaseException:
            # The caller has no lease to give back, and a started admission still ends.
            await self.disconnect_agent(lease.connection_id)
            raise
        return lease

    async def _observe_companion_progress(
        self, lease: AgentLease, record, *, echoed_revision: str | None,
    ) -> None:
        """Report validated configuration evidence for the current companion session."""
        authority = getattr(lease.websocket, "authority", None)
        if not hasattr(authority, "record_initial_configuration"):
            return
        session = authority.binding
        if (
            lease.principal_id != session.principal_id
            or lease.creator_account_id != session.creator_account_id
            or str(lease.agent_installation_id) != session.agent_installation_id
        ):
            return
        current = (
            echoed_revision is not None
            and echoed_revision == record.required_config_revision
            and record.applied_config_revision == echoed_revision
            and record.last_failure is None
            and self.is_current_fence(lease)
        )
        if not current:
            return

        def still_current():
            latest = self.config_authority.repository.installation(lease.creator_account_id, lease.agent_installation_id)
            return latest == record and self.is_current_fence(lease)

        try:
            if await asyncio.to_thread(authority.record_initial_configuration, still_current):
                events.publish()
        except CompanionSessionError:
            return

    async def bind_bridge(
        self,
        websocket: WebSocket,
        *,
        principal_id: str,
        creator_account_id: str,
        bridge_session_id: UUID,
        capabilities: list[str] | tuple[str, ...] = (),
        parent_session_id: str | None = None,
        connection_id: UUID | None = None,
    ) -> BridgeBinding:
        binding = BridgeBinding(
            websocket=websocket,
            principal_id=principal_id,
            creator_account_id=creator_account_id,
            connection_id=connection_id or uuid4(),
            bridge_session_id=bridge_session_id,
            capabilities=tuple(capabilities),
            parent_session_id=parent_session_id,
        )
        self.bridges[binding.connection_id] = binding
        if "bridge.lifetime" in capabilities:
            binding.sender = asyncio.create_task(self._send_frames(binding))
        return binding

    async def _send_frames(self, binding):
        socket = binding.websocket
        try:
            while True:
                await binding.queued.wait()
                frames, binding.waiting = binding.waiting, {}
                binding.queued.clear()
                for frame, cut in frames.values():
                    # The session may end during the previous send. A removal may then overtake a cold check.
                    guard = getattr(getattr(socket, "state", None), "pairing_reader", None)
                    if not await session_allows(guard):
                        raise AuthorizationError("Session changed")
                    if callable(cut):
                        if not await asyncio.to_thread(cut):
                            continue
                    elif cut and (cut[0] is None or cut != self._removals(binding)):
                        # A removal overtook the frame. The page gets another list, and asks for a search again.
                        binding.listed = None
                        self.schedule_projection(binding.creator_account_id)
                        continue
                    await socket.send_text(frame)
        except Exception as error:
            await self.disconnect_bridge(binding.connection_id, "frames", error)

    def _removals(self, binding):
        """Return the count of the deletions that close the inbox, None while one is pending, and that of all removals."""
        database, account = self.canonical_database, binding.creator_account_id
        return database.projection_deletion_mark(account), database.deletion_count(account)

    def _retire_agent(self, connection_id: UUID) -> AgentLease | None:
        lease = self.agent_connections.pop(connection_id, None)
        if lease is None or self.active_agents.get(lease.creator_account_id) is not lease:
            return None
        lease.status = "disconnected"
        self.catchup.disconnect(lease.creator_account_id, now=utc_now())
        return lease

    async def disconnect_agent(self, connection_id: UUID) -> None:
        lease = await self.canonical_database.writer.run(self._retire_agent, connection_id)
        if lease is not None:
            await self.broadcast_agent_state(lease.creator_account_id)
            await self.broadcast_catchup(lease.creator_account_id)

    async def end_desktop_session(self, binding: BridgeBinding) -> None:
        await self.disconnect_bridge(binding.connection_id, code=1008)

    def open_conversations(self, creator_account_id: str) -> tuple[str, ...]:
        """Return the conversations that connected browsers show for this account."""
        return tuple(sorted({
            binding.shown for binding in tuple(self.bridges.values())
            if binding.creator_account_id == creator_account_id and binding.shown
        }))

    async def disconnect_bridge(self, connection_id: UUID, place="", error=None, *, code: int = 1013) -> None:
        """Take a page off the list and close its connection. Only a page that hears of the end connects again."""
        binding = self.bridges.pop(connection_id, None)
        if binding is None:
            return
        if error:
            logger.warning("bridge_closed_for_another_attempt place=%s error=%s", place, type(error).__name__)
        if binding.watching and binding.watching is not asyncio.current_task():
            binding.watching.cancel()
        if binding.sender and binding.sender is not asyncio.current_task():
            binding.sender.cancel()
        has_account_bridge = any(
            candidate.creator_account_id == binding.creator_account_id
            for candidate in self.bridges.values()
        )
        if not has_account_bridge:
            self._pairing_wake.set()
        try:
            async with asyncio.timeout(2):
                if code != 1008:
                    return await binding.websocket.close(code=code, reason="Rebind")
                try:
                    await self.send_bridge(binding.websocket, "protocol.error", {
                        "code": "unauthorized", "related_message_id": None, "retryable": False,
                        "fatal": True, "detail": "The desktop session has ended",
                    })
                finally:
                    await binding.websocket.close(code=1008, reason="unauthorized")
        except Exception:
            # The connection had already ended, or its end took too long. The page is off the list in both cases.
            pass

    def is_current_fence(self, lease: AgentLease) -> bool:
        return self.active_agents.get(lease.creator_account_id) is lease and lease.status != "disconnected"

    @staticmethod
    def stream_key(lease: AgentLease) -> StreamKey:
        return StreamKey(
            lease.creator_account_id, lease.agent_installation_id, lease.agent_stream_id
        )

    async def resume_state_for(self, lease: AgentLease):
        """Read without holding the writer and recheck the socket before replying."""
        state = await asyncio.to_thread(self.history.resume_state, self.stream_key(lease))
        return state if self.is_current_fence(lease) else None

    @_guard_agent_write
    def ingest_snapshot(self, lease: AgentLease, payload: Any) -> IngestResult:
        key = self.stream_key(lease)
        if payload.frame_kind == "begin":
            return self.history.begin_snapshot(key, payload, agent_baseline=True)
        if payload.frame_kind == "chunk":
            return self.history.add_snapshot_chunk(key, payload, agent_baseline=True)
        if payload.frame_kind == "commit":
            return self.history.commit_snapshot(key, payload, agent_baseline=True)
        raise InvariantViolation(f"unsupported snapshot frame {payload.frame_kind!r}")

    @_guard_agent_write
    def ingest_delta(self, lease: AgentLease, payload: Any) -> IngestResult:
        key = self.stream_key(lease)
        try:
            return self.history.commit_delta(key, payload)
        except InvariantViolation:
            if payload.change.type == "coverage.observed":
                self.history.require_recovery(key, payload.source_seq, "refused_coverage")
            raise

    async def _run_projection_worker(self, account_id: str) -> dict[str, Any] | None:
        latest = None
        while True:
            self._projection_pending_accounts.discard(account_id)
            activation = await asyncio.to_thread(self.projection.catch_up, account_id)
            indexed = False
            while await asyncio.to_thread(self.projection.inbox_index_pending, account_id):
                await asyncio.to_thread(self.projection.index_inbox_slice, account_id)
                indexed = True
                if account_id in self._projection_pending_accounts:
                    break
            changed, unread = bool(activation or indexed), None
            latest = activation or latest
            for binding in tuple(self.bridges.values()):
                if binding.creator_account_id != account_id or not self._needs_list(binding, changed):
                    continue
                try:
                    unread = await self.send_snapshot(binding, again=indexed) or unread
                except AuthorizationError:
                    await self.end_desktop_session(binding)
                except Exception as error:
                    await self.disconnect_bridge(binding.connection_id, "list", error)
            if unread:
                raise unread
            if account_id in self._projection_failures:
                # The failure ends when the state can be read as well.
                await asyncio.to_thread(self._account_state, account_id)
            if self._projection_failures.pop(account_id, None) or changed:
                await self.broadcast_system_state(account_id)
            if activation is None and account_id not in self._projection_pending_accounts:
                return latest

    async def _project(self, account_id: str) -> dict[str, Any] | None:
        """Make one attempt. Failed work starts again, and the pages hear of a failure that lasts."""
        failure = self._projection_failures.get(account_id)
        if failure is not None:
            if failure.damaged:
                raise ProjectionDamaged("projection_damaged")
            failure.cancel()
        try:
            return await self._run_projection_worker(account_id)
        except WriterClosed:
            raise
        except Exception as error:
            failure = self._projection_failures.get(account_id)
            damaged = failure and failure.damaged
            if damaged is None and is_unreadable(error):
                damaged = await asyncio.to_thread(self.projection.damaged)
            if self._projection_failed(account_id, damaged).lasts():
                with suppress(Exception):
                    await self.broadcast_system_state(account_id)
            if damaged:
                failure_report.end("inbox", "inbox_damaged", error)
                raise ProjectionDamaged("projection_damaged") from error
            raise

    def _needs_list(self, binding, changed):
        """Keep convergence behind the state that opens the inbox or announces a removal.

        The watcher can still be reading its first state after binding. It asks for
        any missing list as soon as it reports a ready inbox. A page that already
        received its first list can take ordinary changes while the watcher starts.
        """
        count = self.canonical_database.deletion_count(binding.creator_account_id)
        if binding.startup is not None:
            if binding.startup["inbox"] != "ready" or binding.startup["removals"] != count:
                return False
        elif binding.marker and "startup.ready" in binding.capabilities and binding.listed != count:
            return False
        return changed or binding.listed != count

    async def send_snapshot(self, binding, correlation_id=None, *, again=True):
        """Send the list with the removals before its read. Without `again`, a page does not get the same list twice.

        A removal can overtake the read, and a read can be refused or fail. Then the page is behind,
        and its watcher asks for another list at the next change or repeat of the state.
        The error of a failed read is returned.
        """
        account = binding.creator_account_id
        position = binding.window
        removals = self.canonical_database.named_removals(account)
        mark = self.canonical_database.projection_deletion_mark(account)
        payload = unread = None
        try:
            payload = await asyncio.to_thread(self.projection.window_snapshot, account, **position)
        except (ProjectionCursorStale, ProjectionReplayPending):
            pass
        except Exception as error:
            logger.warning("bridge_list_read_failed error=%s", type(error).__name__)
            unread = error
        if mark is None or payload is None:
            binding.listed = None
            return unread
        if binding.window is not position or self.bridges.get(binding.connection_id) is not binding:
            return
        known = not again and binding.listed == removals["removals"]
        if binding.data_revision is not None and payload["view_revision"] < binding.data_revision + known:
            return
        await self.send_bridge(binding.websocket, "state.snapshot", dict(payload, **removals),
                               correlation_id=correlation_id, mark=mark)

    def schedule_projection(
        self, account_id: str
    ) -> asyncio.Task[dict[str, Any] | None]:
        """Serialize one account's durable projection work outside the event loop."""
        self._projection_pending_accounts.add(account_id)
        existing = self._projection_tasks.get(account_id)
        if existing is not None and not existing.done():
            return existing
        task = asyncio.create_task(
            self._project(account_id),
            name=f"projection:{account_id}",
        )
        self._projection_tasks[account_id] = task

        def completed(done: asyncio.Task[dict[str, Any] | None]) -> None:
            if self._projection_tasks.get(account_id) is done:
                self._projection_tasks.pop(account_id, None)
                self._projection_pending_accounts.discard(account_id)
            try:
                done.result()
            except (asyncio.CancelledError, ProjectionDamaged):
                pass
            except Exception:
                logger.exception("[PROJECTION] Account projection worker failed")

        task.add_done_callback(completed)
        return task

    async def project_committed_state(self, account_id: str) -> dict[str, Any] | None:
        """Compatibility awaitable for callers that explicitly need activation completion."""
        return await asyncio.shield(self.schedule_projection(account_id))

    def _command_delivery(
        self, creator_account_id: str
    ) -> tuple[AgentLease | None, CommandDeliveryTarget | None, str]:
        lease = self.active_agents.get(creator_account_id)
        if lease is None:
            return None, None, "agent_disconnected"
        if self.active_agents.get(creator_account_id) is not lease:
            return None, None, "agent_superseded"
        if lease.status != "connected":
            return None, None, f"agent_{lease.status}"
        if lease.push_state != "ready":
            return None, None, "agent_unavailable"
        return (
            lease,
            CommandDeliveryTarget(
                connection_id=lease.connection_id,
                fencing_token=lease.fencing_token,
                creator_account_id=lease.creator_account_id,
            ),
            "",
        )

    async def issue_command(
        self,
        creator_account_id: str,
        *,
        action: dict[str, Any],
        deadline: datetime,
        command_id: UUID | None = None,
        now: datetime | None = None,
    ) -> CommandRecord:
        """Issue only to the currently fenced, non-stale Agent writer."""

        async with self.canonical_database.writer.turn():
            lease, target, unavailable_reason = self._command_delivery(
                creator_account_id
            )

            async def sender(payload: dict[str, Any]) -> None:
                if lease is None:  # pragma: no cover - target/sender invariant
                    raise RuntimeError("Command delivery target disappeared")
                await self.send_agent(lease.websocket, "command.execute", payload)

            return await self.commands.issue(
                creator_account_id=creator_account_id,
                action=action,
                deadline=deadline,
                target=target,
                sender=sender if target is not None else None,
                unavailable_reason=unavailable_reason,
                command_id=command_id,
                now=now,
            )

    async def reissue_command(
        self,
        command_id: UUID,
        *,
        now: datetime | None = None,
    ) -> CommandRecord:
        """Redeliver one existing command with its original dedup identity."""

        record = self.commands.get(command_id)
        if record is None:
            raise LookupError(f"Unknown command {command_id}")
        async with self.canonical_database.writer.turn():
            lease, target, unavailable_reason = self._command_delivery(
                record.creator_account_id
            )

            async def sender(payload: dict[str, Any]) -> None:
                if lease is None:  # pragma: no cover - target/sender invariant
                    raise RuntimeError("Command delivery target disappeared")
                await self.send_agent(lease.websocket, "command.execute", payload)

            return await self.commands.reissue(
                command_id,
                target=target,
                sender=sender if target is not None else None,
                unavailable_reason=unavailable_reason,
                now=now,
            )

    @_guard_agent_write
    def record_command_result(self, lease: AgentLease, payload: Any):
        return self.commands.record_result(payload)

    def command_record(self, command_id: UUID) -> CommandRecord | None:
        return self.commands.get(command_id)

    def command_log(
        self, creator_account_id: str | None = None
    ) -> list[CommandRecord]:
        return self.commands.list(creator_account_id)

    @_guard_agent_write
    def _record_heartbeat(self, lease: AgentLease, applied_revision: str | None, now: datetime | None):
        with self.canonical_database.shared_reads():
            lease.last_heartbeat_at = now or utc_now()
            self.catchup.heartbeat(lease.creator_account_id, now=lease.last_heartbeat_at)
            previous_record = self.config_authority.installation(
                lease.creator_account_id, lease.agent_installation_id
            )
            record = self.config_authority.record_echo(
                lease.creator_account_id,
                lease.agent_installation_id,
                applied_revision,
            )
            changed = (
                lease.status != "connected"
                or lease.applied_config_revision != record.applied_config_revision
                or previous_record.last_failure != record.last_failure
            )
            lease.applied_config_revision = record.applied_config_revision
            lease.status = "connected"
            if record.applied_config_revision is not None:
                self.history.mark_history_config_applied(
                    lease.creator_account_id, record.applied_config_revision
                )
        return record, changed

    async def heartbeat(
        self,
        lease: AgentLease,
        applied_revision: str | None,
        now: datetime | None = None,
    ) -> None:
        record, changed = await self.canonical_database.writer.run(self._record_heartbeat, lease, applied_revision, now)
        if changed:
            await self.broadcast_agent_state(lease.creator_account_id)
        await self.broadcast_catchup(lease.creator_account_id)
        await self._observe_companion_progress(
            lease, record, echoed_revision=applied_revision
        )

    def required_config_document(self, account_id: str):
        return self.config_authority.required_document(account_id)

    def optional_required_config_revision(self, account_id: str) -> str | None:
        """Return the required config revision, or `None` when there is none."""

        try:
            return self.required_config_document(account_id).config_revision
        except LookupError:
            return None

    @_guard_agent_write
    def _record_presence(
        self,
        lease: AgentLease,
        *,
        observation_id: int,
        observed_at: datetime,
        online_platform_user_ids: list[str],
        now: datetime | None = None,
    ) -> bool:
        received_at = now or utc_now()
        existing = self.presence.get(lease.creator_account_id)
        if existing is not None and (
            observation_id <= existing.observation_id
            or observed_at <= existing.observed_at
        ):
            return False
        if observed_at + timedelta(seconds=PRESENCE_TTL_SECONDS) <= received_at:
            return False
        self.presence[lease.creator_account_id] = PresenceRecord(
            creator_account_id=lease.creator_account_id,
            observation_id=observation_id,
            observed_at=observed_at,
            server_received_at=received_at,
            expires_at=received_at + timedelta(seconds=PRESENCE_TTL_SECONDS),
            online_platform_user_ids=list(online_platform_user_ids),
        )
        return True

    async def observe_presence(self, lease: AgentLease, **observation: Any) -> bool:
        accepted = await self.canonical_database.writer.run(self._record_presence, lease, **observation)
        if accepted:
            await self.broadcast_presence_state(lease.creator_account_id)
        return accepted

    def _expire(self, now: datetime) -> tuple[list[str], list[tuple[str, AgentLease]]]:
        """Store what is due, and return the accounts whose lease changed its state and the retired leases."""
        with self.canonical_database.shared_reads():
            self.commands.expire(now)
            self.catchup.expire(now=now)
        changed: list[str] = []
        expired_leases: list[tuple[str, AgentLease]] = []
        for account_id, lease in list(self.active_agents.items()):
            age = (now - lease.last_heartbeat_at).total_seconds()
            if age >= lease.lease_timeout_seconds * 2:
                self.active_agents.pop(account_id, None)
                self.agent_connections.pop(lease.connection_id, None)
                lease.status = "disconnected"
                expired_leases.append((account_id, lease))
                continue

            # A transport-level disconnect is authoritative until the lease is
            # hard-retired. Only a fresh handshake can make that Agent live again.
            if lease.status == "disconnected":
                continue

            desired: Literal["connected", "stale"]
            if age >= lease.lease_timeout_seconds:
                desired = "stale"
            else:
                desired = "connected"
            if desired != lease.status:
                lease.status = desired
                changed.append(account_id)
        return changed, expired_leases

    async def expire(self, now: datetime) -> None:
        changed, expired_leases = await self.canonical_database.writer.run(self._expire, now)
        for account_id in changed:
            await self.broadcast_agent_state(account_id)
        for account_id, lease in expired_leases:
            try:
                await lease.websocket.close(
                    code=LEASE_EXPIRED_CLOSE_CODE,
                    reason="Agent heartbeat lease expired",
                )
            except Exception:
                # The transport may already have disappeared; lease retirement is authoritative.
                pass
            await self.broadcast_agent_state(account_id)

        for account_id, record in list(self.presence.items()):
            if record.freshness == "current" and now >= record.expires_at:
                record.freshness = "unknown"
                record.online_platform_user_ids = []
                await self.broadcast_presence_state(account_id)
        for account_id in {binding.creator_account_id for binding in self.bridges.values()}:
            await self.broadcast_catchup(account_id, now=now)

    def agent_state_payload(self, account_id: str) -> dict[str, Any]:
        """Return Agent state for one bound account."""

        lease = self.active_agents.get(account_id)
        with self.canonical_database.shared_reads():
            history_settings = self.history.history_settings(account_id)
            required_config_revision = self.optional_required_config_revision(account_id)
            if lease is not None and required_config_revision is not None:
                config_record = self.config_authority.installation(account_id, lease.agent_installation_id)
        if lease is None or required_config_revision is None:
            return {
                "creator_account_id": account_id,
                "status": "disconnected",
                "agent_installation_id": None,
                "connection_id": None,
                "required_config_revision": required_config_revision,
                "applied_config_revision": None,
                "required_history_settings_revision": int(history_settings["settings_revision"]),
                "applied_history_settings_revision": history_settings["effective_settings_revision"],
                "last_heartbeat_at": None,
                "degraded_reason": (
                    "No active Agent lease"
                    if required_config_revision is not None
                    else "No Agent configuration is required for this account"
                ),
                "browser": self.browser_surface(account_id),
            }
        connected = lease.status != "disconnected"
        config_drift = (
            config_record.applied_config_revision
            != config_record.required_config_revision
        )
        history_drift = (
            history_settings["effective_settings_revision"]
            != history_settings["settings_revision"]
        )
        reason = None
        if lease.status == "stale":
            reason = "Agent heartbeat lease is stale"
        elif lease.status == "disconnected":
            reason = "Agent heartbeat lease expired"
        elif config_drift:
            reason = "Agent configuration revision is out of date"
            if config_record.last_failure:
                reason = f"{reason}: {config_record.last_failure}"
        elif history_drift:
            reason = "Historical acquisition settings are waiting for Agent confirmation"
        elif config_record.last_failure:
            reason = f"Agent configuration is degraded: {config_record.last_failure}"
        return {
            "creator_account_id": account_id,
            "status": lease.status,
            "agent_installation_id": str(lease.agent_installation_id) if connected else None,
            "connection_id": str(lease.connection_id) if connected else None,
            "required_config_revision": config_record.required_config_revision,
            "applied_config_revision": config_record.applied_config_revision,
            "required_history_settings_revision": int(history_settings["settings_revision"]),
            "applied_history_settings_revision": history_settings["effective_settings_revision"],
            "last_heartbeat_at": lease.last_heartbeat_at.isoformat(),
            "degraded_reason": reason,
            "browser": self.browser_surface(account_id),
        }

    def presence_state_payload(self, account_id: str) -> dict[str, Any]:
        record = self.presence.get(account_id)
        if record is None:
            return {
                "creator_account_id": account_id,
                "freshness": "unknown",
                "online_platform_user_ids": [],
                "server_received_at": None,
                "expires_at": None,
                "last_observation": None,
            }
        return {
            "creator_account_id": account_id,
            "freshness": record.freshness,
            "online_platform_user_ids": list(record.online_platform_user_ids),
            "server_received_at": record.server_received_at.isoformat(),
            "expires_at": record.expires_at.isoformat(),
            "last_observation": {
                "observation_id": record.observation_id,
                "observed_at": record.observed_at.isoformat(),
            },
        }

    @_guard_agent_write
    def record_refused(self, lease: AgentLease) -> None:
        self.catchup.record_refused(lease.creator_account_id, now=utc_now())

    def capture_state_report(self, request):
        lease = self._catchup_rpc_lease(request)
        with agent_authorization(lease.websocket):
            return self.catchup.report(lease.creator_account_id, request.model_dump(mode="json"), now=utc_now())

    def history_check_begin(self, request):
        lease = self._catchup_rpc_lease(request)
        with agent_authorization(lease.websocket):
            required_revision = self.optional_required_config_revision(lease.creator_account_id)
            if (required_revision is None or request.config_revision != required_revision
                or lease.applied_config_revision != required_revision):
                return {"result": "deferred", "retry_after_seconds": 60, "reason": "not_runnable"}
            return self.catchup.begin(lease.creator_account_id, request.model_dump(mode="json"),
                                      now=utc_now(), required_config_revision=required_revision)

    def _catchup_rpc_lease(self, request):
        lease = self.active_agents.get(request.creator_account_id)
        if (lease is None or not self.is_current_fence(lease)
            or lease.agent_installation_id != request.agent_installation_id
            or lease.config_auth_ticket != request.auth_ticket):
            raise AuthorizationError("Catch-up requires the current Agent session")
        return lease

    async def broadcast_catchup(self, account_id, *, now=None):
        readers = [b for b in self.bridges.values() if b.creator_account_id == account_id]
        if not readers:
            self._catchup_states.pop(account_id, None)
            return
        if not any("state.catchup_freshness" in b.capabilities for b in readers) and not self.catchup.supported(account_id):
            return
        now = now or utc_now()
        authority = self.projection._projection_authority(account_id)
        value = self.catchup.state(account_id, now=now)
        live = self.history.live_freshness(account_id, now, catchup=value)
        signature = json.dumps([live, {k: v for k, v in value.items() if k != "evaluated_at"}], sort_keys=True)
        previous = self._catchup_states.get(account_id)
        if previous == signature:
            return
        try:
            generation = self.projection._active_generation(account_id, authority[1])
        except Exception:
            # The state below says that the inbox can't be read. The catch-up doesn't need it.
            generation = None
        if (self.projection._projection_authority(account_id) != authority
                or self.canonical_database.projection_deletion_fenced(account_id)
                or self.catchup.state(account_id, now=now) != value):
            return
        self._catchup_states[account_id] = signature
        revision = generation["read_revision"] if generation else 0
        await self._broadcast_bridge(account_id, "state.delta", {
            "creator_account_id": account_id, "view_revision": max(1, revision),
            "committed_at": value["evaluated_at"], "changes": [
                {"type": "live_freshness.replace", "live_freshness": live},
                {"type": "catchup_freshness.replace", "catchup_freshness": value},
            ],
        })
        await self.broadcast_system_state(account_id, freshness=live)

    def _account_state(self, account_id: str, freshness=None) -> tuple:
        return (self.history.coverage(account_id, status_only=True), self.projection.state(account_id),
                freshness or self.history.live_freshness(account_id), self.history.history_settings(account_id),
                self.history.account_has_pending_snapshot(account_id))

    def system_state_payload(self, account_id: str, *, freshness=None) -> dict[str, Any]:
        try:
            coverage, projection, freshness, history_settings, pending = self._account_state(account_id, freshness)
        except Exception as error:
            # An account that can't be read has a state too: that of work that failed.
            coverage = freshness = {"status": "unknown"}
            projection, history_settings, pending = {"status": "pending"}, None, False
            if account_id not in self._projection_failures:
                logger.warning("inbox_state_read_failed error=%s", type(error).__name__)
                self._projection_failed(account_id)
        configuration_aligned = (
            history_settings is not None
            and history_settings["desired_state"] == history_settings["effective_state"]
            and history_settings["required_config_revision"] is not None
            and history_settings["required_config_revision"]
            == history_settings["effective_config_revision"]
            and history_settings["effective_settings_revision"] is not None
            and int(history_settings["settings_revision"])
            == int(history_settings["effective_settings_revision"])
        )
        failure = self._projection_failures.get(account_id)
        # No repeat opens an inbox that the archive policy keeps closed.
        failing = failure is not None and failure.lasts() and projection["status"] != "unavailable"
        if pending and not failing:
            processing_mode = "processing_snapshot"
        elif failing or projection["status"] == "pending":
            processing_mode = "resyncing"
        else:
            processing_mode = "realtime"
        up_to_date = (
            coverage["status"] == "complete"
            and projection["status"] == "current"
            and projection["projected_revision"] >= projection["canonical_revision"]
            and freshness["status"] == "current"
            and configuration_aligned
        )
        if failing:
            readiness = "unavailable"
            detail = "projection_failed"
        elif up_to_date:
            readiness = "ready"
            detail = "Coverage, projection, live freshness, and settings are aligned"
        elif projection["status"] in {"unavailable", "degraded"}:
            readiness = "unavailable"
            detail = projection["reason"] or "No valid projection is available"
        else:
            readiness = "degraded"
            reasons = [
                f"coverage={coverage['status']}",
                f"projection={projection['status']}",
                f"live={freshness['status']}",
                f"configuration={'aligned' if configuration_aligned else 'pending'}",
            ]
            detail = ", ".join(reasons)
        return {
            "creator_account_id": account_id,
            "processing_mode": processing_mode,
            "readiness": readiness,
            "updated_at": utc_now().isoformat(),
            "detail": detail,
        }

    async def send_agent(
        self,
        websocket: WebSocket,
        message_type: str,
        payload: dict[str, Any],
        *,
        correlation_id: UUID | str | None = None,
    ) -> dict[str, Any]:
        return await self._send(
            websocket, BRAIN_TO_AGENT_ADAPTER, message_type, payload, correlation_id=correlation_id
        )

    async def send_bridge(
        self,
        websocket: WebSocket,
        message_type: str,
        payload: dict[str, Any],
        *,
        correlation_id: UUID | str | None = None,
        mark: int | None = None,
    ) -> dict[str, Any]:
        session_open = getattr(getattr(websocket, "state", None), "desktop_session_is_open", None)
        if message_type != "protocol.error" and session_open is not None and not session_open():
            raise AuthorizationError("The desktop session has ended")
        binding = next((b for b in self.bridges.values() if b.websocket is websocket), None)
        if (message_type in {"state.snapshot", "state.delta", "inbox.result"}
                and self.canonical_database.projection_deletion_fenced(payload["creator_account_id"])):
            return {}
        negotiated = binding is not None and "state.catchup_freshness" in binding.capabilities
        payload = dict(payload)
        if message_type == "system.state" and binding and binding.startup and "startup" not in payload:
            payload["startup"] = binding.startup
        if message_type == "state.snapshot":
            payload.pop("catchup_freshness", None)
            if negotiated:
                payload["catchup_freshness"] = bridge_freshness(self.catchup.state(binding.creator_account_id, now=utc_now()), binding)
            if binding is not None:
                # The initial read and a repair can overlap. Record both parts before a direct send
                # can yield, even for a page that uses the original revision on the wire.
                binding.data_revision = payload["view_revision"]
                binding.listed = payload.get("removals")
        elif message_type == "state.delta":
            payload["changes"] = [
                {**change, "catchup_freshness": bridge_freshness(change["catchup_freshness"], binding)}
                if change["type"] == "catchup_freshness.replace" else change
                for change in payload["changes"] if negotiated or change["type"] != "catchup_freshness.replace"
            ]
            if not payload["changes"]:
                return {}
        if (binding is not None and message_type in {"state.snapshot", "state.delta"}
                and (binding.marker or negotiated or self.catchup.supported(binding.creator_account_id))):
            if binding.view_revision is not None:
                payload["view_revision"] = max(payload["view_revision"], binding.view_revision + 1)
            binding.view_revision = payload["view_revision"]
        return await self._send(
            websocket, BRAIN_TO_BRIDGE_ADAPTER, message_type, payload, correlation_id=correlation_id, binding=binding,
            mark=mark,
        )

    async def _send(
        self,
        websocket: WebSocket,
        adapter: Any,
        message_type: str,
        payload: dict[str, Any],
        *,
        correlation_id: UUID | str | None,
        binding=None,
        mark: int | None = None,
    ) -> dict[str, Any]:
        serialized = frame_text(adapter, message_type, payload, correlation_id)
        if binding and binding.sender and message_type != "protocol.error":
            cut = None
            if message_type in {"state.snapshot", "state.delta", "inbox.result"}:
                # An expiry can run during every read of a list, so only a removal while the frame waits counts.
                # A deletion that closes the inbox also counts from the caller's `mark`, which is from before the read.
                current, count = self._removals(binding)
                cut = current if mark is None else mark, count
            if message_type in ("report.progress", "model.progress"):
                cut = getattr(websocket.state, message_type.split(".")[0] + "_current")
            if message_type == "state.snapshot":
                # The page gets the newest list, and no change of an earlier one.
                binding.waiting = {key: frame for key, frame in binding.waiting.items()
                                   if key[0] not in {"state.snapshot", "state.delta"}}
            # A frame replaces the waiting one with the same parts, because the page keeps a part that a newer
            # state leaves out. Of its searches the page takes only the answer to the last one.
            key = (message_type, *payload)
            binding.waiting.pop(key, None)
            binding.waiting[key] = serialized, cut
            binding.queued.set()
        else:
            await websocket.send_text(serialized)
        return json.loads(serialized)

    async def broadcast_agent_state(self, account_id: str) -> None:
        await self._broadcast_bridge(account_id, "agent.state", self.agent_state_payload(account_id))

    def register_browser_session(
        self,
        account_id: str,
        pairing_id: str,
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> int:
        """Admit one authenticated companion session for browser status and controls."""
        self._browser_session_ids += 1
        token = self._browser_session_ids
        self._browser_sessions.setdefault(account_id, {})[token] = BrowserSession(
            pairing_id=pairing_id, send=send
        )
        return token

    async def record_browser_surface(
        self, account_id: str, token: int, surface: dict[str, Any], *,
        capture_control_supported: bool = False, capture_control: dict[str, Any] | None = None,
    ) -> None:
        session = self._browser_sessions.get(account_id, {}).get(token)
        if session is None:
            return
        previous = self.browser_surface(account_id)
        session.surface = {**surface, "reported_at": utc_now().isoformat()}
        if capture_control_supported or session.capture_control_supported:
            session.capture_control_supported = True
            session.capture_control = (dict(capture_control) if capture_control is not None
                and capture_control["capture"] == surface["capture"] else None)
        if surface["legal_review_required"] or surface["capture"] == "off":
            session.full_intent = None
        # Keep the newest report last so it is the account's current state.
        sessions = self._browser_sessions[account_id]
        sessions[token] = sessions.pop(token)
        current = self.browser_surface(account_id)
        if previous is None or current is None or any(
            previous[key] != current[key] for key in surface
        ) or any(previous.get(key) != current.get(key) for key in (
            "full_intent", "capture_control", "capture_control_supported"
        )):
            await self.broadcast_agent_state(account_id)

    async def record_browser_intent(self, account_id: str, token: int, intent: dict[str, Any] | None) -> None:
        session = self._browser_sessions.get(account_id, {}).get(token)
        if session is None or session.surface is None:
            return
        before = self.browser_surface(account_id)
        session.full_intent = (dict(intent) if intent is not None
            and not session.surface["legal_review_required"] and session.surface["capture"] != "off" else None)
        after = self.browser_surface(account_id)
        if before != after:
            await self.broadcast_agent_state(account_id)

    async def record_capture_control_status(self, account_id: str, token: int, status: dict[str, Any] | None) -> None:
        session = self._browser_sessions.get(account_id, {}).get(token)
        if session is None or session.surface is None:
            return
        before = self.browser_surface(account_id)
        session.capture_control_supported = True
        session.capture_control = (dict(status) if status is not None
            and status["capture"] == session.surface["capture"] else None)
        if before != self.browser_surface(account_id):
            await self.broadcast_agent_state(account_id)

    async def send_scoped_capture_control(self, account_id: str, command: dict[str, Any]) -> int:
        token = self.browser_task_target(account_id)
        session = self._browser_sessions.get(account_id, {}).get(token)
        if session is None or session.capture_control is None:
            return 0
        scope = session.capture_control
        if (scope["owner_scope"] != command["owner_scope"] or scope["consent_epoch"] != command["consent_epoch"]
            or scope["policy_revision"] != command["policy_revision"]
            or scope["capture"] != ("active" if command["action"] == "pause" else "paused")
            or (command["action"] == "resume" and session.surface["legal_review_required"])):
            return 0
        # A transport exception is not proof of non-delivery. Let the route
        # report uncertainty instead of trying another browser.
        await session.send({"type": "session.control", "id": str(uuid4()),
            "action": "capture.control", "payload": command})
        return 1

    async def unregister_browser_session(self, account_id: str, token: int) -> None:
        sessions = self._browser_sessions.get(account_id)
        removed = None if not sessions else sessions.pop(token, None)
        if removed is None:
            return
        for task in removed.tasks.values():
            task["expiry"].cancel()
            if not task["ack"].done():
                task["ack"].set_result("unconfirmed")
        if not sessions:
            self._browser_sessions.pop(account_id, None)
        await self.broadcast_agent_state(account_id)

    def browser_surface(self, account_id: str) -> dict[str, Any] | None:
        """Return the newest report from an open session, or `None` if none is open."""
        for session in reversed(self._browser_sessions.get(account_id, {}).values()):
            if session.surface is not None:
                return {**session.surface, **({"full_intent": dict(session.full_intent)}
                    if session.full_intent is not None else {}), **({"capture_control": dict(session.capture_control)}
                    if session.capture_control is not None else {}), **({"capture_control_supported": True}
                    if session.capture_control_supported else {})}
        return None

    async def send_browser_control(
        self, account_id: str, action: str, *, pairing_id: str | None = None
    ) -> int:
        """Deliver one control to the account's open sessions; return how many took it.

        The effect is never inferred from delivery. The extension applies the
        control through its own consent or companion controller and reports its
        new state, which reaches Bridge in `agent.state`.
        """
        if action not in BROWSER_CONTROL_ACTIONS:
            raise ValueError("Unknown browser control")
        if action in {"capture.pause", "capture.resume"} and any(
            session.capture_control_supported for session in self._browser_sessions.get(account_id, {}).values()
        ):
            # Never fall back to an unscoped capture action for a modern browser.
            return 0
        delivered = 0
        for session in list(self._browser_sessions.get(account_id, {}).values()):
            if pairing_id is not None and session.pairing_id != pairing_id:
                continue
            if action != "companion.revoked" and session.surface is None:
                continue
            try:
                await session.send(
                    {"type": "session.control", "id": str(uuid4()), "action": action}
                )
                delivered += 1
            except Exception:
                continue
        return delivered

    def browser_task_target(self, account_id: str) -> int | None:
        """A focused task needs one unambiguous authenticated reporting pin."""
        sessions = [(token, session) for token, session in self._browser_sessions.get(account_id, {}).items()
                    if session.surface is not None]
        if len({session.pairing_id for _, session in sessions}) != 1:
            return None
        return sessions[-1][0]

    async def send_browser_task(self, account_id, token, payload, *, authorize, receive):
        session = self._browser_sessions.get(account_id, {}).get(token)
        if session is None or session.surface is None:
            return "unreachable"
        now = utc_now().timestamp()
        for identifier, entry in list(session.tasks.items()):
            if entry["payload"]["task"]["expires_at"] <= now:
                entry["expiry"].cancel()
                if not entry["ack"].done():
                    entry["ack"].set_result("unconfirmed")
                del session.tasks[identifier]
        identifier = payload["task"]["task_id"]
        if payload["task"]["expires_at"] <= now:
            return "unconfirmed"
        if identifier not in session.tasks and len(session.tasks) >= 8:
            return "unconfirmed"
        try:
            authorize()
        except Exception:
            return "unconfirmed"
        previous = session.tasks.get(identifier)
        if previous is not None:
            previous["expiry"].cancel()
            if not previous["ack"].done():
                previous["ack"].set_result("unconfirmed")
        loop = asyncio.get_running_loop()
        ack = loop.create_future()

        def expire():
            entry = session.tasks.get(identifier)
            if entry is not None and entry["ack"] is ack:
                del session.tasks[identifier]
                if not ack.done():
                    ack.set_result("unconfirmed")
        # This bounded in-memory record contains only a task entry and correlation.
        # It cannot survive/reopen a session or establish the Provider's outcome.
        expiry = loop.call_later(payload["task"]["expires_at"] - now, expire)
        session.tasks[identifier] = {"payload": payload, "receive": receive, "ack": ack, "expiry": expiry}
        try:
            await session.send({"type": "session.control", "id": identifier, "action": "browser.task", "payload": payload})
            return await asyncio.wait_for(asyncio.shield(ack), 5)
        except Exception:
            return "unconfirmed"

    async def send_browser_navigation(self, account_id, token, destination):
        if destination not in {"setup", "access", "history", "creator"}:
            raise ValueError("Unknown browser destination")
        session = self._browser_sessions.get(account_id, {}).get(token)
        if session is None or session.surface is None:
            return False
        try:
            await session.send({"type": "session.control", "id": str(uuid4()), "action": "browser.open." + destination})
            return True
        except Exception:
            return False

    async def advertise_browser_tasks(self, account_id, token, value):
        """Record which closed controls and task purposes this one session accepts."""
        if (not isinstance(value, dict) or set(value) != {"controls", "task_purposes"}
                or value["controls"] != ["browser.task.end"] or not isinstance(value["task_purposes"], list)
                or value["task_purposes"] != sorted(set(value["task_purposes"]))
                or not set(value["task_purposes"]) <= ADVERTISED_TASK_PURPOSES):
            raise ValueError("Invalid browser task advertisement")
        session = self._browser_sessions.get(account_id, {}).get(token)
        if session is None:
            raise ValueError("Browser session is closed")
        session.end_control = True
        session.task_purposes = frozenset(value["task_purposes"])
        if self.browser_task_advertised is not None:
            await self.browser_task_advertised(session)

    def advertise_browser_task_waiting(self, account_id, token, value) -> None:
        """Record that this one session accepts the closed waiting-window controls."""
        session = self._browser_sessions.get(account_id, {}).get(token)
        if value != {} or session is None or not session.end_control:
            raise ValueError("Invalid browser task advertisement")
        session.waiting_control = True

    async def send_browser_task_waiting(self, account_id: str, token: int, operation_id: str, *,
                                        expires_at: int | None) -> bool:
        """Ask one advertised session to open, or with no deadline end, an operation's waiting window."""
        session = self._browser_sessions.get(account_id, {}).get(token)
        if session is None or session.surface is None or not session.waiting_control:
            return False
        control = {"type": "session.control", "id": str(uuid4()), "operation_id": operation_id}
        if expires_at is None:
            control["action"] = "browser.task.waiting.end"
        else:
            control |= {"action": "browser.task.waiting", "expires_at": expires_at}
        try:
            await session.send(control)
            return True
        except Exception:
            return False

    async def send_browser_task_end(self, session: BrowserSession, task_id: str, admission_generation: str) -> bool:
        """Notify one advertised session that a task ended. The control carries no outcome."""
        if not session.end_control:
            return False
        entry = session.tasks.pop(task_id, None)
        if entry is not None:
            entry["expiry"].cancel()
            if not entry["ack"].done():
                entry["ack"].set_result("unconfirmed")
        try:
            await session.send({"type": "session.control", "id": str(uuid4()), "action": "browser.task.end",
                                "task_id": task_id, "admission_generation": admission_generation})
            return True
        except Exception:
            return False

    def browser_task_pairing(self, account_id: str, token: int) -> str | None:
        session = self._browser_sessions.get(account_id, {}).get(token)
        return None if session is None else session.pairing_id

    def browser_sessions_for_pairing(self, pairing_id: str) -> list[BrowserSession]:
        return [session for sessions in self._browser_sessions.values() for session in sessions.values()
                if session.pairing_id == pairing_id and session.end_control]

    async def report_browser_task(self, account_id, token, value):
        if (not isinstance(value, dict) or set(value) != {"task_id", "admission_generation", "state", "notification"}
                or not isinstance(value["state"], str) or value["state"] not in {"opening", "checking", "closed"}
                or not isinstance(value["task_id"], str) or not isinstance(value["admission_generation"], str)):
            raise ValueError("Invalid browser task report")
        session = self._browser_sessions.get(account_id, {}).get(token)
        entry = None if session is None else session.tasks.get(value["task_id"])
        if entry is None:
            return  # A closed or expired delivery cannot settle anything.
        payload = entry["payload"]
        if (payload["task"]["admission_generation"] != value["admission_generation"]
                or payload["task"]["expires_at"] <= utc_now().timestamp()):
            return
        notification = value["notification"]
        if value["state"] in {"opening", "closed"}:
            valid = notification is None
        else:
            valid = (isinstance(notification, dict) and set(notification) == {"ceremony_id", "attempt_id", "notification"}
                and notification["ceremony_id"] == payload["ceremony"]["ceremony_id"]
                and notification["attempt_id"] == payload["ceremony"]["attempt_id"]
                and isinstance(notification["notification"], str)
                and notification["notification"] in {"changed", "retired", "unavailable"})
        if not valid:
            raise ValueError("Invalid browser task report")
        await entry["receive"](value)
        if not entry["ack"].done():
            entry["ack"].set_result("unconfirmed" if notification is not None and notification["notification"] != "changed" else "dispatched")

    async def watch_startup(self, binding, states):
        """Tell the page every change of its startup state at once, and see to it that its list follows."""
        if self.bridges.get(binding.connection_id) is not binding:
            # The connection ended while it got its first list.
            return
        account, socket, page = binding.creator_account_id, binding.websocket, getattr(binding.websocket, "state", None)
        loop, changed = asyncio.get_running_loop(), asyncio.Event()
        reader, storage = getattr(page, "publication_reader", None), getattr(page, "storage_reader", None)
        last_heads, removals, model_cut, repair = (None, None), None, None, False

        async def publish(state, new):
            """Send the page what is new. Return the seconds after which there can be more without a signal."""
            nonlocal last_heads, removals, model_cut, repair
            # A removal ends what was told before it.
            known = (None, None) if repair or removals != state.removals else last_heads
            force, repair, removals = repair, False, state.removals
            heads, delays = None, []
            if reader and (state.findings == "ready" or state.analytics == "ready"):
                # The Summary may catch up before the saved report can be read.
                read = reader if state.findings == "ready" else partial(reader, rows_only=True)
                heads = await asyncio.to_thread(read, known[0])
                delays += [page.publication_delay, page.publication_wait]
            if binding.model:
                cut = binding.model, *page.model_stage()
                if force or binding.model.repair or model_cut != cut:
                    delays.append(await cut[0].publish(cut[1], repair=force))
                    model_cut = None if delays[-1] else cut
            if binding.report:
                stage = state.findings, removals, getattr(page, "progress_stage", None)
                delays.append(await binding.report.publish(stage, repair=force))
            settings_cut = None
            if storage and state.inbox == "ready":
                settings_cut = await asyncio.to_thread(storage, known[1])
                delays.append(getattr(page, "storage_delay", None))
            if new or force or (heads, settings_cut) != last_heads:
                # Other senders repeat this state. Only the watcher changes it, so none can overtake it.
                binding.startup = dict(state.fields, binding=binding.marker)
                extra = {name: value for name, value in (("storage", settings_cut), ("publications", heads)) if value}
                payload = dict(self.system_state_payload(account), startup=binding.startup, **extra)
                await self.send_bridge(socket, "system.state", payload)
                if state.inbox != "ready":
                    # An inbox that opens again brings a new list.
                    binding.listed = None
                if state.inbox != "unavailable" and binding.listed != state.removals:
                    # Not every removal asks for the list itself.
                    self.schedule_projection(account)
                last_heads = heads, settings_cut
            return min(filter(None, delays), default=None)

        def queue_repair():
            nonlocal repair
            repair = True
            changed.set()

        async def watch():
            committed, state, wait = partial(loop.call_soon_threadsafe, changed.set), None, None
            try:
                with (states.listen(account, changed.set) as next_state,
                      model_changes.listen(lambda: binding.model and changed.set()),
                      LocalSQLite.observe_path(page.publication_path, committed) if reader else nullcontext(),
                      self.canonical_database.observe_commits(committed) if storage else nullcontext(),
                      LocalSQLite.observe_path(settings.auth_database_path, committed) if storage else nullcontext()):
                    changed.set()
                    while True:
                        with suppress(TimeoutError):
                            async with asyncio.timeout(wait):
                                await changed.wait()
                        changed.clear()
                        new, wait = next_state(), None
                        state = new or state
                        if state:
                            wait = await publish(state, new)
            except Exception as error:
                await self.disconnect_bridge(binding.connection_id, "startup state", error)

        binding.queue_system_repair = queue_repair if reader else None
        binding.watching = asyncio.create_task(watch())

    def _side_frames(self, account, *, system=True):
        # Sample after the asynchronous admission check, including a newly granted permission.
        yield "presence.state", self.presence_state_payload(account)
        try:
            agent = self.agent_state_payload(account)
        except Exception:
            # The page keeps its last one, and the system state tells that the account can't be read.
            agent = None
        if agent:
            yield "agent.state", agent
        if system:
            yield "system.state", None

    async def watch_companion(self, binding: BridgeBinding, *, baseline=False) -> None:
        auth = await asyncio.to_thread(_authentication_store, str(settings.auth_database_path))
        owner = CompanionPairingPersistence(auth)
        if not self._companion_tasks:
            task = asyncio.create_task(self._watch_pairing_heads(owner))
            self._companion_tasks.add(task)
            task.add_done_callback(self._companion_tasks.discard)
        revision, _ = await asyncio.to_thread(owner.head, binding.creator_account_id)
        system = not binding.watching or binding.pairing_revision is not None
        frames = self._side_frames(binding.creator_account_id, system=system) if baseline else ()
        await self._send_pairing_head(binding, revision, binding.view_revision, frames)
        self._pairing_wake.set()

    async def _send_pairing_head(self, binding, revision, view=None, frames=(), *, checkpoint=False, head=None):
        guard = getattr(getattr(binding.websocket, "state", None), "pairing_reader", None)
        if not await session_allows(guard):
            raise AuthorizationError("The pairing session has ended")
        if (self.bridges.get(binding.connection_id) is not binding
                or binding.pairing_revision is not None and revision < binding.pairing_revision):
            return

        async def send_revision():
            delivered = binding.view_revision if view is not None and binding.view_revision is not None else view
            if head is not None and head > (binding.data_revision or 0):
                delivered = (delivered or 0) + 1
            await self.send_bridge(binding.websocket, PAIRING_RESOURCE["channel"], {
                **({"view_revision": delivered} if binding.marker and delivered is not None else {}),
                "creator_account_id": binding.creator_account_id, "revision": revision,
                "changed_at": utc_now().isoformat(),
            })
            binding.pairing_revision = revision

        if checkpoint:
            await send_revision()
        for name, payload in frames:
            if name == "system.state":
                if binding.queue_system_repair:
                    binding.queue_system_repair()
                    continue
                payload = self.system_state_payload(binding.creator_account_id)
            await self.send_bridge(binding.websocket, name, payload)
        if not checkpoint:
            await send_revision()

    async def _watch_pairing_heads(self, owner):
        loop, wake = asyncio.get_running_loop(), self._pairing_wake
        with owner.database.observe_commits(lambda: loop.call_soon_threadsafe(wake.set)):
            checkpoint, expiry = loop.time() + 5, float("inf")
            while True:
                try:
                    async with asyncio.timeout_at(min(checkpoint, expiry)):
                        await wake.wait()
                except TimeoutError:
                    pass
                changed = wake.is_set() or loop.time() >= expiry
                repair = loop.time() >= checkpoint
                if repair:
                    checkpoint = loop.time() + 5
                wake.clear()
                deadline = None
                accounts = {b.creator_account_id for b in self.bridges.values() if b.pairing_revision is not None}
                for account in accounts:
                    try:
                        revision, due = await asyncio.to_thread(owner.head, account)
                    except Exception:
                        due = utc_now() + timedelta(seconds=1)
                        revision = None
                    if due and (deadline is None or due < deadline):
                        deadline = due
                    head = None
                    for binding in tuple(self.bridges.values()):
                        if binding.creator_account_id != account or binding.pairing_revision is None:
                            continue
                        # The checkpoint also repairs the list, so it goes out while the revision can't be read.
                        known = binding.pairing_revision if revision is None else revision
                        check = repair and "companion.checkpoint" in binding.capabilities
                        if not check and (not changed or binding.pairing_revision >= known):
                            continue
                        try:
                            view, frames = None, ()
                            if check and binding.marker:
                                with suppress(Exception):
                                    head = head or getattr(self.history, "account_revision", lambda _: (0, 0))(account)[1]
                                view, frames = binding.view_revision, self._side_frames(account)
                            await self._send_pairing_head(binding, known, view, frames, checkpoint=check,
                                                          head=head if check else None)
                        except AuthorizationError:
                            await self.end_desktop_session(binding)
                        except Exception as error:
                            await self.disconnect_bridge(binding.connection_id, "checkpoint", error)
                expiry = loop.time() + (deadline - utc_now()).total_seconds() if deadline else float("inf")

    async def broadcast_presence_state(self, account_id: str) -> None:
        await self._broadcast_bridge(account_id, "presence.state", self.presence_state_payload(account_id))

    async def broadcast_system_state(self, account_id: str, *, freshness=None) -> None:
        """Re-emit the replaceable readiness signal after any input to it changes."""
        if not any(b.creator_account_id == account_id for b in self.bridges.values()):
            return
        payload = self.system_state_payload(account_id, freshness=freshness)
        await self._broadcast_bridge(account_id, "system.state", payload)

    async def _broadcast_bridge(
        self,
        account_id: str,
        message_type: str,
        payload: dict[str, Any],
    ) -> None:
        stale: list[tuple[UUID, Exception]] = []
        for connection_id, binding in list(self.bridges.items()):
            if binding.creator_account_id != account_id:
                continue
            try:
                await self.send_bridge(binding.websocket, message_type, payload)
            except AuthorizationError:
                await self.end_desktop_session(binding)
            except Exception as error:
                stale.append((connection_id, error))
        for connection_id, error in stale:
            await self.disconnect_bridge(connection_id, "send", error)

    @_guard_agent_write
    def _record_config_applied(self, lease: AgentLease, payload: Any):
        record = self.config_authority.record_report(
            lease.creator_account_id,
            lease.agent_installation_id,
            config_revision=payload.config_revision,
            digest=payload.digest,
            outcome=payload.outcome,
            capability_details=(
                capability.detail for capability in payload.capabilities
            ),
        )
        lease.applied_config_revision = record.applied_config_revision
        if (
            payload.outcome == "applied"
            and record.applied_config_revision == payload.config_revision
        ):
            self.history.mark_history_config_applied(
                lease.creator_account_id, payload.config_revision
            )
        return record

    async def record_config_applied(self, lease: AgentLease, payload: Any) -> None:
        record = await self.canonical_database.writer.run(self._record_config_applied, lease, payload)
        if getattr(lease.websocket, "authority", None) is not None:
            try:
                document = self.config_authority.required_document(
                    lease.creator_account_id
                )
                valid_report = (
                    payload.outcome == "applied"
                    and payload.config_revision == document.config_revision
                    and payload.digest == document.digest
                )
            except Exception:
                valid_report = False
            await self._observe_companion_progress(
                lease, record,
                echoed_revision=payload.config_revision if valid_report else None,
            )
        elif (
            payload.outcome == "applied"
            and record.applied_config_revision == payload.config_revision
        ):
            if self._onboarding_progress is not None:
                try:
                    await asyncio.to_thread(
                        self._onboarding_progress.mark,
                        "first-capture-ready",
                    )
                except Exception:
                    pass
        await self.broadcast_agent_state(lease.creator_account_id)
        # Applying config can flip configuration_aligned; refresh readiness so the
        # dashboard leaves "configuration=pending" without waiting for a reconnect.
        await self.broadcast_system_state(lease.creator_account_id)

    async def complete_agent_handshake(self, lease: AgentLease, announced_revision: str) -> None:
        """Allow pushes after the session and any initial snapshot request."""
        if not self.is_current_fence(lease):
            return
        pending = lease.push_state == "config_pending"
        lease.push_state = "ready"
        if pending:
            await self._send_config_available(lease, announced_revision)

    async def signal_config_available(self, account_id: str) -> bool:
        lease = self.active_agents.get(account_id)
        if lease is None or lease.status == "disconnected":
            return False
        if lease.push_state != "ready":
            # The session may already name this revision. Coalesce changes until
            # its send finishes without making the settings request wait for it.
            lease.push_state = "config_pending"
            return False
        return await self._send_config_available(lease)

    async def _send_config_available(self, lease: AgentLease, announced_revision: str | None = None) -> bool:
        document = self.required_config_document(lease.creator_account_id)
        if document.config_revision == announced_revision:
            return False
        try:
            await self.send_agent(
                lease.websocket,
                "config.available",
                {
                    "connection_id": str(lease.connection_id),
                    "creator_account_id": lease.creator_account_id,
                    "required_config_revision": document.config_revision,
                    "digest": document.digest,
                },
            )
        except (CompanionRecordError, WebSocketDisconnect):
            # The channel can close before its lease cleanup runs. This is a
            # hint about an already committed document; a later authenticated
            # session retrieves that document and reports application normally.
            return False
        return True

    def _change_history_settings(
        self, account_id: str, expected_revision: int, choose: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Store the settings, publish the immutable Agent document that carries them and bind the two."""
        current = self.required_config_document(account_id)
        history_settings = self.history.update_history_settings(
            account_id, expected_revision=expected_revision, values=choose(self.history.history_settings(account_id)),
        )
        document = self.config_authority.publish(
            account_id,
            capture_policy=current.capture_policy.model_dump(mode="json"),
            command_policy=current.command_policy.model_dump(mode="json"),
            history_acquisition={
                "enabled": history_settings["desired_state"] == "running",
                "consent_revision": history_settings["consent_revision"],
                "authorized_platform_creator_id": history_settings[
                    "authorized_platform_creator_id"
                ],
                "recent_window_days": int(history_settings["recent_window_days"]),
                "page_size": int(history_settings["page_size"]),
                "pages_per_wake": int(history_settings["pages_per_wake"]),
                "request_interval_ms": int(history_settings["request_interval_ms"]),
                "retry_limit": int(history_settings["retry_limit"]),
            },
        )
        self.history.bind_history_config(
            account_id,
            settings_revision=int(history_settings["settings_revision"]),
            config_revision=document.config_revision,
        )
        lease = self.active_agents.get(account_id)
        if (
            lease is not None
            and lease.applied_config_revision == document.config_revision
        ):
            self.history.mark_history_config_applied(
                account_id, document.config_revision
            )
        return self.history.history_settings(account_id)

    async def change_history_settings(
        self, account_id: str, *, expected_revision: int, choose: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Change the settings to what `choose` makes of the stored ones, and tell the Agent and the pages."""
        history_settings = await self.canonical_database.writer.run(
            self._change_history_settings, account_id, expected_revision, choose)
        await self.signal_config_available(account_id)
        await self.broadcast_agent_state(account_id)
        return history_settings
