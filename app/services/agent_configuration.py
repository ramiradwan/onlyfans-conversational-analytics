"""Brain-owned immutable Agent configuration authority."""

from __future__ import annotations

import asyncio
import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import AbstractSet, Any, Callable, Iterable, Mapping
from uuid import UUID

from app.core.config import settings
from app.protocol import AgentConfigDocumentResponse


DEVELOPMENT_BOOTSTRAP_ACCOUNT_ID = "dev-creator-account"
BOOTSTRAP_CONFIG_REVISION = "config-11"
BOOTSTRAP_ISSUED_AT = datetime(2026, 9, 29, tzinfo=timezone.utc)
LEGACY_ACCOUNT_POLICY_REVISION = "config-10"
BOOTSTRAP_CAPTURE_POLICY = {
    "observation_interval_seconds": 30,
    "rules": [
        {
            "resource": "chats",
            "url_pattern": "/api2/v2/chats",
            "enabled": True,
        },
        {
            "resource": "chats",
            "url_pattern": "/api2/v2/users/*/chats",
            "enabled": True,
        },
        {
            "resource": "messages",
            "url_pattern": "/api2/v2/chats/*/messages",
            "enabled": True,
        },
        {
            "resource": "messages",
            "url_pattern": "/ws3",
            "enabled": True,
        },
        {
            "resource": "messages",
            "url_pattern": "/ws3/*",
            "enabled": True,
        },
    ],
}
BOOTSTRAP_COMMAND_POLICY = {
    # The distributed Agent declares no command capability and refuses a document
    # that authorizes one, which would leave it on its bundled policy and capture
    # nothing. A command action is published to an installation that declares it.
    "allowed_actions": [],
    "max_text_length": 1000,
    "require_idempotency": True,
}
BOOTSTRAP_HISTORY_ACQUISITION_POLICY = {
    "enabled": False,
    "consent_revision": None,
    "authorized_platform_creator_id": None,
    "recent_window_days": 30,
    "page_size": 100,
    "pages_per_wake": 2,
    "request_interval_ms": 500,
    "retry_limit": 3,
}


def _digest_content(document: AgentConfigDocumentResponse | dict[str, Any]) -> dict[str, Any]:
    if isinstance(document, AgentConfigDocumentResponse):
        content = document.model_dump(mode="json")
    else:
        content = dict(document)
    content.pop("digest", None)
    content.pop("etag", None)
    return content


def config_document_digest(document: AgentConfigDocumentResponse | dict[str, Any]) -> str:
    """Return the digest of the normalized immutable document content."""
    encoded = json.dumps(
        _digest_content(document),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _ensure_dependency_closed_capture_policy(capture_policy: dict[str, Any]) -> None:
    rules = capture_policy.get("rules")
    if not isinstance(rules, list):
        return
    enabled_resources = {
        rule.get("resource")
        for rule in rules
        if isinstance(rule, dict) and rule.get("enabled") is True
    }
    if "messages" in enabled_resources and "chats" not in enabled_resources:
        raise ValueError("Enabled message capture requires enabled chat capture")


def _config_revision_sequence(revision: str) -> int:
    prefix, separator, value = revision.rpartition("-")
    if not separator or prefix != "config" or not value.isdigit():
        raise ValueError("Config revisions must use the monotonic config-N form")
    return int(value)


def build_config_document(
    *,
    creator_account_id: str,
    config_revision: str,
    issued_at: datetime,
    capture_policy: dict[str, Any],
    command_policy: dict[str, Any],
    history_acquisition: dict[str, Any] | None = None,
    config_schema_version: str = "2",
) -> AgentConfigDocumentResponse:
    """Normalize a document once, then seal it with its content digest."""
    draft = {
        "operation": "agent.config.document",
        "protocol_version": "2",
        "creator_account_id": creator_account_id,
        "config_revision": config_revision,
        "config_schema_version": config_schema_version,
        "digest": "sha256:" + ("0" * 64),
        "etag": config_revision,
        "issued_at": issued_at,
        "capture_policy": capture_policy,
        "command_policy": command_policy,
        "history_acquisition": history_acquisition or BOOTSTRAP_HISTORY_ACQUISITION_POLICY,
    }
    normalized = AgentConfigDocumentResponse.model_validate(draft)
    draft["digest"] = config_document_digest(normalized)
    return AgentConfigDocumentResponse.model_validate(draft)


@dataclass(frozen=True, slots=True)
class ConfigInstallationRecord:
    creator_account_id: str
    agent_installation_id: UUID
    required_config_revision: str
    applied_config_revision: str | None = None
    last_failure: str | None = None


class AgentConfigRepository(ABC):
    """DB-swappable persistence contract for documents and installation state."""

    @abstractmethod
    def add_document(self, document: AgentConfigDocumentResponse) -> None:
        raise NotImplementedError

    @abstractmethod
    def document(
        self, creator_account_id: str, revision: str
    ) -> AgentConfigDocumentResponse | None:
        raise NotImplementedError

    @abstractmethod
    def required_document(self, creator_account_id: str) -> AgentConfigDocumentResponse:
        raise NotImplementedError

    @abstractmethod
    def next_revision(self, creator_account_id: str) -> str:
        raise NotImplementedError

    @abstractmethod
    def set_required(self, creator_account_id: str, revision: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def installation(
        self, creator_account_id: str, agent_installation_id: UUID
    ) -> ConfigInstallationRecord | None:
        raise NotImplementedError

    @abstractmethod
    def save_installation(self, record: ConfigInstallationRecord) -> None:
        raise NotImplementedError

    @abstractmethod
    def require_for_account(self, creator_account_id: str, revision: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def reset(self) -> None:
        raise NotImplementedError


class InMemoryAgentConfigRepository(AgentConfigRepository):
    """Immutable JSON-backed repository used until shared DB wiring is selected."""

    def __init__(self) -> None:
        self._documents: dict[tuple[str, str], str] = {}
        self._required: dict[str, str] = {}
        self._last_sequence: dict[str, int] = {}
        self._installations: dict[tuple[str, UUID], ConfigInstallationRecord] = {}

    @staticmethod
    def _sequence(revision: str) -> int:
        return _config_revision_sequence(revision)

    def add_document(self, document: AgentConfigDocumentResponse) -> None:
        key = (document.creator_account_id, document.config_revision)
        if key in self._documents:
            raise ValueError(f"Configuration revision {document.config_revision} is immutable")
        if document.digest != config_document_digest(document):
            raise ValueError("Configuration digest does not match its immutable content")
        sequence = self._sequence(document.config_revision)
        if sequence <= self._last_sequence.get(document.creator_account_id, -1):
            raise ValueError("Configuration revision must increase monotonically")
        self._documents[key] = document.model_dump_json()
        self._last_sequence[document.creator_account_id] = sequence

    def document(
        self, creator_account_id: str, revision: str
    ) -> AgentConfigDocumentResponse | None:
        encoded = self._documents.get((creator_account_id, revision))
        return AgentConfigDocumentResponse.model_validate_json(encoded) if encoded else None

    def required_document(self, creator_account_id: str) -> AgentConfigDocumentResponse:
        revision = self._required.get(creator_account_id)
        if revision is None:
            raise LookupError(f"No required Agent configuration for {creator_account_id}")
        document = self.document(creator_account_id, revision)
        if document is None:
            raise RuntimeError("Required configuration points at a missing immutable document")
        return document

    def next_revision(self, creator_account_id: str) -> str:
        return f"config-{self._last_sequence.get(creator_account_id, 0) + 1}"

    def set_required(self, creator_account_id: str, revision: str) -> None:
        if self.document(creator_account_id, revision) is None:
            raise LookupError(f"Unknown configuration revision {revision}")
        self._required[creator_account_id] = revision

    def installation(
        self, creator_account_id: str, agent_installation_id: UUID
    ) -> ConfigInstallationRecord | None:
        record = self._installations.get((creator_account_id, agent_installation_id))
        return replace(record) if record is not None else None

    def save_installation(self, record: ConfigInstallationRecord) -> None:
        self._installations[(record.creator_account_id, record.agent_installation_id)] = replace(
            record
        )

    def require_for_account(self, creator_account_id: str, revision: str) -> None:
        self.set_required(creator_account_id, revision)
        for key, record in list(self._installations.items()):
            if record.creator_account_id == creator_account_id:
                self._installations[key] = replace(
                    record, required_config_revision=revision
                )

    def reset(self) -> None:
        self._documents.clear()
        self._required.clear()
        self._last_sequence.clear()
        self._installations.clear()


def _development_bootstrap_allowed() -> bool:
    return (
        settings.environment.lower() in {"development", "dev", "local", "test"}
        and settings.websocket_auth_mode == "development_stub"
    )


class AgentConfigurationAuthority:
    """Own immutable documents and required-versus-applied installation state.

    `bootstrap_account_id` is `None` until an authorized account is supplied; an
    installation with no authorized account holds no bootstrap configuration.
    `authorized_accounts` reports the accounts an installation authorizes at the
    moment it is asked, which is how an account authorized after construction
    reaches configuration. `authorized_platform_identities` supplies the
    independently verified platform identity pin for passive Full capture.
    """

    def __init__(
        self,
        repository: AgentConfigRepository,
        *,
        bootstrap_account_id: str | None = None,
        authorized_accounts: Callable[[], AbstractSet[str]] | None = None,
        authorized_platform_identities: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self.repository = repository
        self._publish_lock = asyncio.Lock()
        self._authorized_accounts = authorized_accounts
        self._authorized_platform_identities = authorized_platform_identities
        # The authorized account is supplied by the caller. No account is derived
        # from installation identity, and an installation may authorize none.
        if bootstrap_account_id is None and _development_bootstrap_allowed():
            bootstrap_account_id = DEVELOPMENT_BOOTSTRAP_ACCOUNT_ID
        self.bootstrap_account_id = bootstrap_account_id
        if self.bootstrap_account_id is not None:
            self.bootstrap()

    def _account_is_authorized(self, account_id: str) -> bool:
        if self._authorized_accounts is None:
            return account_id == self.bootstrap_account_id
        return account_id in self._authorized_accounts()

    def _authorized_platform_identity(self, account_id: str) -> str | None:
        if self._authorized_platform_identities is not None:
            identity = self._authorized_platform_identities().get(account_id)
            if identity is not None:
                if not isinstance(identity, str) or not identity:
                    raise ValueError("Authorized platform identity must be a non-empty string")
                return identity
        if (
            _development_bootstrap_allowed()
            and account_id == DEVELOPMENT_BOOTSTRAP_ACCOUNT_ID
        ):
            identity = settings.development_platform_creator_id
            if not isinstance(identity, str) or not identity:
                raise ValueError("Development platform identity must be a non-empty string")
            return identity
        return None

    def _bind_platform_identity(
        self,
        account_id: str,
        history_acquisition: dict[str, Any],
    ) -> dict[str, Any]:
        policy = dict(history_acquisition)
        expected = self._authorized_platform_identity(account_id)
        supplied = policy.get("authorized_platform_creator_id")
        if expected is None:
            if self._authorized_platform_identities is not None:
                raise LookupError(
                    f"No authorized platform identity is available for {account_id}"
                )
            return policy
        if supplied is not None and supplied != expected:
            raise ValueError(
                "History platform identity disagrees with durable account authorization"
            )
        policy["authorized_platform_creator_id"] = expected
        return policy

    def _bootstrap_document(
        self,
        account_id: str,
        revision: str,
        issued_at: datetime,
    ) -> AgentConfigDocumentResponse:
        return build_config_document(
            creator_account_id=account_id,
            config_revision=revision,
            issued_at=issued_at,
            capture_policy=BOOTSTRAP_CAPTURE_POLICY,
            command_policy=BOOTSTRAP_COMMAND_POLICY,
            history_acquisition=self._bind_platform_identity(
                account_id, BOOTSTRAP_HISTORY_ACQUISITION_POLICY
            ),
        )

    def _validate_current_bootstrap_integrity(
        self,
        account_id: str,
        document: AgentConfigDocumentResponse,
    ) -> None:
        if (
            document.config_revision != BOOTSTRAP_CONFIG_REVISION
            or document.issued_at != BOOTSTRAP_ISSUED_AT
        ):
            return
        expected = self._bootstrap_document(
            account_id, BOOTSTRAP_CONFIG_REVISION, BOOTSTRAP_ISSUED_AT
        )
        if document.digest != expected.digest:
            raise RuntimeError("Persisted bootstrap configuration content has changed")

    def _identity_upgrade_required(
        self,
        account_id: str,
        document: AgentConfigDocumentResponse,
    ) -> bool:
        expected = self._authorized_platform_identity(account_id)
        if expected is None:
            if self._authorized_platform_identities is not None:
                raise LookupError(
                    f"No authorized platform identity is available for {account_id}"
                )
            return False
        supplied = document.history_acquisition.authorized_platform_creator_id
        if supplied is None:
            return True
        if supplied != expected:
            raise ValueError(
                "History platform identity disagrees with durable account authorization"
            )
        return False

    def _publish_required_document(
        self,
        document: AgentConfigDocumentResponse,
    ) -> None:
        publish_document = getattr(self.repository, "publish_document", None)
        if callable(publish_document):
            publish_document(document)
            return
        self.repository.add_document(document)
        self.repository.require_for_account(
            document.creator_account_id, document.config_revision
        )

    def _migration_revision(self, account_id: str) -> str:
        next_revision = self.repository.next_revision(account_id)
        if (
            _config_revision_sequence(next_revision)
            <= _config_revision_sequence(BOOTSTRAP_CONFIG_REVISION)
            and self.repository.document(account_id, BOOTSTRAP_CONFIG_REVISION) is None
        ):
            return BOOTSTRAP_CONFIG_REVISION
        return next_revision

    def _publish_bootstrap_revision_upgrade(
        self,
        account_id: str,
    ) -> AgentConfigDocumentResponse:
        revision = self._migration_revision(account_id)
        document = self._bootstrap_document(
            account_id,
            revision,
            (
                BOOTSTRAP_ISSUED_AT
                if revision == BOOTSTRAP_CONFIG_REVISION
                else datetime.now(timezone.utc)
            ),
        )
        self._publish_required_document(document)
        return document

    def _publish_identity_upgrade(
        self,
        account_id: str,
        current: AgentConfigDocumentResponse,
        *,
        capture_policy: dict[str, Any] | None = None,
    ) -> AgentConfigDocumentResponse:
        document = build_config_document(
            creator_account_id=account_id,
            config_revision=self.repository.next_revision(account_id),
            issued_at=datetime.now(timezone.utc),
            capture_policy=(
                capture_policy
                if capture_policy is not None
                else current.capture_policy.model_dump(mode="json")
            ),
            command_policy=current.command_policy.model_dump(mode="json"),
            history_acquisition=self._bind_platform_identity(
                account_id,
                current.history_acquisition.model_dump(mode="json"),
            ),
            config_schema_version=current.config_schema_version,
        )
        self._publish_required_document(document)
        return document

    @staticmethod
    def _live_socket_upgrade_required(document: AgentConfigDocumentResponse) -> bool:
        rules = document.capture_policy.rules
        return any(
            rule.resource == "messages" and rule.url_pattern == "/ws3" and rule.enabled
            for rule in rules
        ) and not any(
            rule.resource == "messages" and rule.url_pattern == "/ws3/*"
            for rule in rules
        )

    def _publish_live_socket_upgrade(
        self, account_id: str, current: AgentConfigDocumentResponse
    ) -> AgentConfigDocumentResponse:
        capture_policy = current.capture_policy.model_dump(mode="json")
        rules = capture_policy["rules"]
        index = next(
            index for index, rule in enumerate(rules)
            if rule["resource"] == "messages" and rule["url_pattern"] == "/ws3"
            and rule["enabled"]
        )
        rules.insert(index + 1, {
            "resource": "messages", "url_pattern": "/ws3/*", "enabled": True,
        })
        return self._publish_identity_upgrade(
            account_id, current, capture_policy=capture_policy
        )

    def bootstrap(self) -> None:
        account_id = self.bootstrap_account_id
        if account_id is None:
            raise RuntimeError("No account is authorized for Agent configuration")
        self.bootstrap_account(account_id)

    def bootstrap_account(self, account_id: str) -> None:
        """Require current capture policy and platform identity without collisions.

        Legacy config-10 documents retain account policies during this upgrade.
        Other older revisions advance to the current bootstrap. Policy copies
        add the platform's live socket path or missing identity once.
        Fixed bootstrap content remains immutable at the same revision.
        """

        try:
            required = self.repository.required_document(account_id)
        except LookupError:
            required = None

        if required is not None:
            self._validate_current_bootstrap_integrity(account_id, required)
            if (
                required.config_revision != LEGACY_ACCOUNT_POLICY_REVISION
                and _config_revision_sequence(required.config_revision)
                < _config_revision_sequence(BOOTSTRAP_CONFIG_REVISION)
            ):
                self._publish_bootstrap_revision_upgrade(account_id)
            elif self._live_socket_upgrade_required(required):
                self._publish_live_socket_upgrade(account_id, required)
            elif self._identity_upgrade_required(account_id, required):
                self._publish_identity_upgrade(account_id, required)
            return

        current = self._bootstrap_document(
            account_id, BOOTSTRAP_CONFIG_REVISION, BOOTSTRAP_ISSUED_AT
        )
        existing_current = self.repository.document(
            account_id, BOOTSTRAP_CONFIG_REVISION
        )
        if existing_current is not None:
            if existing_current.issued_at == BOOTSTRAP_ISSUED_AT:
                if existing_current.digest != current.digest:
                    raise RuntimeError(
                        "Persisted bootstrap configuration content has changed"
                    )
                self.repository.require_for_account(
                    account_id, BOOTSTRAP_CONFIG_REVISION
                )
                return
            revision = self.repository.next_revision(account_id)
            current = self._bootstrap_document(
                account_id, revision, datetime.now(timezone.utc)
            )
        elif (
            _config_revision_sequence(self.repository.next_revision(account_id))
            > _config_revision_sequence(BOOTSTRAP_CONFIG_REVISION)
        ):
            current = self._bootstrap_document(
                account_id,
                self.repository.next_revision(account_id),
                datetime.now(timezone.utc),
            )
        self._publish_required_document(current)

    def reset(self) -> None:
        self.repository.reset()
        if self.bootstrap_account_id is not None and (
            _development_bootstrap_allowed()
            or self._account_is_authorized(self.bootstrap_account_id)
        ):
            self.bootstrap()

    def required_document(self, creator_account_id: str) -> AgentConfigDocumentResponse:
        """Return the required document, migrating authorized accounts when needed."""

        try:
            current = self.repository.required_document(creator_account_id)
        except LookupError:
            if not self._account_is_authorized(creator_account_id):
                raise
            self.bootstrap_account(creator_account_id)
            return self.repository.required_document(creator_account_id)
        if self._account_is_authorized(creator_account_id):
            self.bootstrap_account(creator_account_id)
            return self.repository.required_document(creator_account_id)
        return current

    async def publish(
        self,
        creator_account_id: str,
        *,
        capture_policy: dict[str, Any],
        command_policy: dict[str, Any],
        history_acquisition: dict[str, Any] | None = None,
        issued_at: datetime | None = None,
    ) -> AgentConfigDocumentResponse:
        _ensure_dependency_closed_capture_policy(capture_policy)
        async with self._publish_lock:
            policy = self._bind_platform_identity(
                creator_account_id,
                history_acquisition or BOOTSTRAP_HISTORY_ACQUISITION_POLICY,
            )
            document = build_config_document(
                creator_account_id=creator_account_id,
                config_revision=self.repository.next_revision(creator_account_id),
                issued_at=issued_at or datetime.now(timezone.utc),
                capture_policy=capture_policy,
                command_policy=command_policy,
                history_acquisition=policy,
            )
            publish_document = getattr(self.repository, "publish_document", None)
            if callable(publish_document):
                publish_document(document)
            else:
                self.repository.add_document(document)
                self.repository.require_for_account(
                    creator_account_id, document.config_revision
                )
            return document

    def bind_installation(
        self,
        creator_account_id: str,
        agent_installation_id: UUID,
        applied_config_revision: str | None,
    ) -> ConfigInstallationRecord:
        required = self.required_document(creator_account_id).config_revision
        saved = record = self.repository.installation(
            creator_account_id, agent_installation_id
        )
        if record is None:
            record = ConfigInstallationRecord(
                creator_account_id=creator_account_id,
                agent_installation_id=agent_installation_id,
                required_config_revision=required,
            )
        record = replace(record, required_config_revision=required)
        record = self._record_echo(record, applied_config_revision)
        # The Agent repeats its revision with every heartbeat.
        if record != saved:
            self.repository.save_installation(record)
        return record

    def record_echo(
        self,
        creator_account_id: str,
        agent_installation_id: UUID,
        applied_config_revision: str | None,
    ) -> ConfigInstallationRecord:
        return self.bind_installation(
            creator_account_id, agent_installation_id, applied_config_revision
        )

    def _record_echo(
        self, record: ConfigInstallationRecord, applied_config_revision: str | None
    ) -> ConfigInstallationRecord:
        if applied_config_revision is None:
            return replace(record, applied_config_revision=None)
        known = self.repository.document(
            record.creator_account_id, applied_config_revision
        )
        if known is None:
            return replace(
                record,
                last_failure=(
                    f"Agent reported unknown configuration {applied_config_revision}"
                ),
            )
        if (
            record.applied_config_revision is not None
            and _config_revision_sequence(applied_config_revision)
            < _config_revision_sequence(record.applied_config_revision)
        ):
            # Heartbeats can arrive after a newer exact acknowledgement. They
            # describe an old frame, not a rollback of effective settings.
            return record
        return replace(
            record,
            applied_config_revision=applied_config_revision,
            last_failure=None,
        )

    def record_report(
        self,
        creator_account_id: str,
        agent_installation_id: UUID,
        *,
        config_revision: str,
        digest: str,
        outcome: str,
        capability_details: Iterable[str | None],
    ) -> ConfigInstallationRecord:
        record = self.repository.installation(
            creator_account_id, agent_installation_id
        )
        if record is None:
            record = self.bind_installation(
                creator_account_id, agent_installation_id, None
            )
        document = self.repository.document(creator_account_id, config_revision)
        if document is None or document.digest != digest:
            record = replace(
                record, last_failure="Agent reported an unknown revision or digest"
            )
        elif (
            outcome == "applied"
            and record.applied_config_revision is not None
            and _config_revision_sequence(config_revision)
            < _config_revision_sequence(record.applied_config_revision)
        ):
            # A late acknowledgement is harmless and must never regress the
            # installation/effective history revision.
            pass
        elif outcome == "applied":
            record = replace(
                record,
                applied_config_revision=config_revision,
                last_failure=None,
            )
        else:
            details = [detail for detail in capability_details if detail]
            record = replace(
                record,
                last_failure=(
                    "; ".join(details)
                    if details
                    else f"Configuration activation outcome was {outcome}"
                ),
            )
        self.repository.save_installation(record)
        return record

    def installation(
        self, creator_account_id: str, agent_installation_id: UUID
    ) -> ConfigInstallationRecord:
        record = self.repository.installation(
            creator_account_id, agent_installation_id
        )
        if record is None:
            return self.bind_installation(
                creator_account_id, agent_installation_id, None
            )
        return record
