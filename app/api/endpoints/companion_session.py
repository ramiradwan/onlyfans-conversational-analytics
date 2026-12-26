"""Production Agent admission and RPC over an authenticated Noise session."""

from __future__ import annotations

import asyncio
import threading
import re
from contextlib import suppress
from uuid import UUID

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from app.api.endpoints.companion_pairing import _socket_origin
from app.bootstrap import transport_manager
from app.core.config import settings
from app.persistence.auth import SQLiteAuthenticationStore
from app.security.analysis_authorization import current_analysis_readiness
from app.security.companion_noise import create_noise_responder
from app.security.companion_pairing import encode_pairing_id
from app.security.extension_storage import (
    UNLOCK_SCHEMA,
    extension_storage_key_base64,
    open_extension_storage_bootstrap,
    seal_extension_storage_bootstrap,
)
from app.transport.companion_channel import CompanionChannel
from app.transport.companion_records import (
    CompanionRecordError,
    document,
    encode_document,
)


def session_authority():
    from app.security.companion_session_authority import CompanionSessionAuthority

    return CompanionSessionAuthority(
        SQLiteAuthenticationStore(settings.auth_database_path)
    )


def _signing_parameter_owner():
    import app.services.signing_parameters as owner

    return owner


_BACKGROUND = set()


async def _owned(factory):
    """Dispose a native state/authority handle if its worker returns after cancel."""
    abandoned = threading.Event()
    lock = threading.Lock()
    values = []

    def work():
        value = factory()
        with lock:
            values.append(value)
            stop = abandoned.is_set()
        if stop:
            value.close()
        return value

    task = asyncio.create_task(asyncio.to_thread(work))
    _BACKGROUND.add(task)

    def completed(done):
        _BACKGROUND.discard(done)
        with suppress(BaseException):
            done.result()

    task.add_done_callback(completed)
    try:
        return await asyncio.shield(task)
    except BaseException:
        with lock:
            abandoned.set()
            value = values[0] if values else None
        if value is not None:
            cleanup = asyncio.create_task(asyncio.to_thread(value.close))
            _BACKGROUND.add(cleanup)
            cleanup.add_done_callback(completed)
            with suppress(Exception):
                await asyncio.shield(cleanup)
        raise


def _exact(value, fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise CompanionRecordError()
    return value


class ProtectedSocket:
    """Protocol-v2 adapter. Its only network output is the encrypted channel."""

    def __init__(self, channel):
        self.channel = channel
        self.authority = channel.authority
        self.queue = asyncio.Queue(maxsize=8)
        self.client = channel.websocket.client

    def authorization_guard(self):
        return self.authority.operation()

    async def accept(self):
        self.channel.check()

    async def receive_text(self):
        value = await self.queue.get()
        self.channel.check()
        await asyncio.to_thread(self.authority.current_policy)
        return encode_document(value).decode("utf-8")

    async def send_text(self, raw):
        await self.channel.send(document(raw))

    async def close(self, code=1000, reason=""):
        await self.channel.close(code)


class SessionRPC:
    METHODS = frozenset({
        "agent.challenge", "agent.authenticate", "capture.state.report",
        "history.check.begin", "agent.analysis.readiness", "agent.config.get",
        "agent.storage.unseal", "agent.storage.rotate", "agent.surface.report", "agent.presentation.intent", "agent.capture-control.status",
        "agent.browser-task.report", "agent.browser-task.capabilities",
        "agent.browser-task.waiting", "agent.signing-rule.resolve",
    })

    def __init__(self, authority, pin):
        self.authority, self.pin = authority, pin
        self.auth_ticket = None
        self.reconnect_ticket = None
        self.config_ticket = None
        self.capabilities = frozenset()

    async def resolve_signing_parameters(self, params, *, startup=None):
        from app.protocol.signing_parameters import SigningParameterResolveRequest, CAPABILITY, RETRY_MS
        request = SigningParameterResolveRequest.model_validate_json(encode_document(params))
        if self.auth_ticket is None or CAPABILITY not in self.capabilities:
            raise CompanionRecordError()
        def admitted():
            self.authority.validate_config(request.auth_ticket, request.creator_account_id, str(request.agent_installation_id))
            policy = self.authority.current_policy()
            if policy.identity is None or policy.identity.role != "agent" or policy.identity.creator_account_id != self.pin.creator_account_id:
                raise CompanionRecordError()
        await asyncio.to_thread(admitted)
        owner = None
        if startup is None:
            with suppress(ImportError):
                owner = await asyncio.to_thread(_signing_parameter_owner)
        elif not startup.cancelled():
            # Leave room for resolution and the authority recheck within dispatch.
            with suppress(TimeoutError):
                async with asyncio.timeout(1):
                    owner = await asyncio.shield(startup)
        service = owner.signing_parameter_service() if owner is not None else None
        result = ({"schema": "signing-parameter-resolution/v1", "status": "unavailable", "keyset": None,
                   "catalog": None, "reason": "storage", "retry_after_ms": RETRY_MS}
                  if service is None else await service.resolve(request.request))
        await asyncio.to_thread(admitted)
        return result

    def hello(self, ticket, account, installation):
        result = self.authority.accept_hello(ticket, account, str(installation))
        self.reconnect_ticket, self.config_ticket = result[2:]
        return result

    def _bootstrap(self, ticket, kind):
        return seal_extension_storage_bootstrap(
            extension_id=self.pin.extension_id,
            creator_account_id=self.pin.creator_account_id,
            credential_kind=kind,
            auth_ticket=ticket,
        )

    def call(self, method, params):
        policy = self.authority.current_policy()
        if method == "agent.challenge":
            _exact(params, ())
            return self.authority.challenge()
        if method == "agent.authenticate":
            _exact(params, ("challenge_id", "signature"))
            result = self.authority.authenticate(
                params["challenge_id"], params["signature"]
            )
            self.auth_ticket = result["auth_ticket"]
            return {
                **result,
                "storage_bootstrap": self._bootstrap(self.auth_ticket, "pairing"),
            }
        if self.auth_ticket is None:
            raise CompanionRecordError()
        if method in {"capture.state.report", "history.check.begin"}:
            from app.protocol.config import CaptureStateReportRequest, HistoryCheckBeginRequest

            model = CaptureStateReportRequest if method == "capture.state.report" else HistoryCheckBeginRequest
            request = model.model_validate_json(encode_document(params))
            self.authority.validate_config(request.auth_ticket, request.creator_account_id, str(request.agent_installation_id))
            operation = transport_manager.capture_state_report if method == "capture.state.report" else transport_manager.history_check_begin
            return operation(request)
        if method == "agent.analysis.readiness":
            _exact(params, ())
            identity = policy.identity
            if (
                identity is None
                or identity.role != "agent"
                or identity.creator_account_id != self.pin.creator_account_id
            ):
                raise CompanionRecordError()
            readiness = current_analysis_readiness(
                self.authority.authentication,
                identity,
            )
            return {
                "schema": "ofca-analysis-readiness/v1",
                "commercial_authority": readiness.commercial_authority,
                "analysis_admission": readiness.analysis_admission,
            }
        if method == "agent.config.get":
            from app.protocol import AgentConfigGetRequest

            _exact(
                params,
                (
                    "operation",
                    "protocol_version",
                    "auth_ticket",
                    "agent_installation_id",
                    "creator_account_id",
                    "current_etag",
                    "current_config_revision",
                    "supported_config_schema_versions",
                ),
            )
            request = AgentConfigGetRequest.model_validate_json(encode_document(params))
            self.authority.validate_config(
                request.auth_ticket,
                request.creator_account_id,
                str(request.agent_installation_id),
            )
            config = transport_manager.required_config_document(
                request.creator_account_id
            )
            matched = (
                request.current_etag is not None
                and request.current_etag.removeprefix("W/").strip('"') == config.etag
            )
            return {
                "status": 304 if matched else 200,
                "etag": config.etag,
                "document": None if matched else config.model_dump(mode="json"),
            }
        if method == "agent.storage.unseal":
            _exact(params, ("storage_bootstrap",))
            current = open_extension_storage_bootstrap(
                params["storage_bootstrap"], expected_extension_id=self.pin.extension_id
            )
            if current.creator_account_id != self.pin.creator_account_id:
                raise CompanionRecordError()
            with self.authority.operation():
                key = extension_storage_key_base64(
                    settings.auth_database_path,
                    extension_id=self.pin.extension_id,
                    creator_account_id=self.pin.creator_account_id,
                )
            return {
                "schema": UNLOCK_SCHEMA,
                "creator_account_id": self.pin.creator_account_id,
                "credential_kind": "pairing",
                "auth_ticket": self.auth_ticket,
                "storage_key_base64": key,
            }
        if method == "agent.storage.rotate":
            _exact(
                params,
                (
                    "protocol_version",
                    "creator_account_id",
                    "agent_installation_id",
                    "reconnect_auth_ticket",
                    "storage_bootstrap",
                    "config_auth_ticket",
                ),
            )
            if (
                params["protocol_version"] != "2"
                or params["reconnect_auth_ticket"] != self.reconnect_ticket
                or self.reconnect_ticket is None
            ):
                raise CompanionRecordError()
            self.authority.validate_config(
                params["config_auth_ticket"],
                params["creator_account_id"],
                params["agent_installation_id"],
            )
            current = open_extension_storage_bootstrap(
                params["storage_bootstrap"], expected_extension_id=self.pin.extension_id
            )
            if current.creator_account_id != self.pin.creator_account_id:
                raise CompanionRecordError()
            return {
                "schema": "ofca-extension-storage-rotation/v1",
                "storage_bootstrap": self._bootstrap(
                    self.reconnect_ticket, "reconnect"
                ),
            }
        raise CompanionRecordError()


_SURFACE_FIELDS = (
    "schema",
    "capture",
    "site_access",
    "history_permission",
    "legal_review_required",
    "history_error_code",
)
SURFACE_SCHEMA = "ofca-browser-surface/v2"


def browser_surface(params) -> dict:
    """Validate one closed, identifier-free browser state report."""
    _exact(params, _SURFACE_FIELDS)
    if (
        params["schema"] != SURFACE_SCHEMA
        or params["capture"] not in {"active", "paused", "off"}
        or params["site_access"] not in {"granted", "needs_approval", "reload_required"}
        or params["history_permission"] not in {"granted", "missing"}
        or type(params["legal_review_required"]) is not bool
        or (params["history_error_code"] is not None and (type(params["history_error_code"]) is not str
            or params["history_error_code"] not in {"identity_required", "unsupported_revision", "history_unavailable", "history_dependency_wait", "software_update_required"}))
    ):
        raise CompanionRecordError()
    return {key: params[key] for key in _SURFACE_FIELDS if key != "schema"}


def full_presentation_intent(params) -> dict | None:
    """Only a presentation request, no account, consent or authorization input."""
    _exact(params, ("full_intent",))
    intent = params["full_intent"]
    if intent is None:
        return None
    _exact(intent, ("request_id", "journey_id", "disclosure_bundle_id"))
    try:
        for key in ("request_id", "journey_id"):
            value = intent[key]
            if not isinstance(value, str) or str(UUID(value, version=4)) != value:
                raise CompanionRecordError()
        if not isinstance(intent["disclosure_bundle_id"], str) or not re.fullmatch(
                r"[a-f0-9]{64}", intent["disclosure_bundle_id"]):
            raise CompanionRecordError()
    except (TypeError, ValueError):
        raise CompanionRecordError() from None
    return dict(intent)


def capture_control_status(params) -> dict | None:
    _exact(params, ("status",))
    status = params["status"]
    if status is None:
        return None
    _exact(status, ("owner_scope", "consent_epoch", "policy_revision", "capture", "receipt"))
    def valid_uuid(value):
        return isinstance(value, str) and re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value) is not None
    if (not isinstance(status["owner_scope"], str) or not re.fullmatch(r"[0-9a-f]{64}", status["owner_scope"])
        or not valid_uuid(status["consent_epoch"]) or not isinstance(status["policy_revision"], str)
        or not re.fullmatch(r"[0-9]{1,10}", status["policy_revision"])
        or status["capture"] not in ("active", "paused")):
        raise CompanionRecordError()
    receipt = status["receipt"]
    if receipt is not None:
        _exact(receipt, ("operation_id", "action", "previous_consent_epoch", "outcome"))
        if (not valid_uuid(receipt["operation_id"]) or not valid_uuid(receipt["previous_consent_epoch"])
            or receipt["action"] not in ("pause", "resume") or receipt["outcome"] not in ("applied", "refused")):
            raise CompanionRecordError()
        applied = receipt["outcome"] == "applied"
        if (applied == (receipt["previous_consent_epoch"] == status["consent_epoch"])
            or (applied and status["capture"] != ("paused" if receipt["action"] == "pause" else "active"))):
            raise CompanionRecordError()
    return dict(status)


class BrowserSessionLink:
    """Admit an authenticated session for browser status reports and controls."""

    def __init__(self, channel, rpc, pin, manager=None):
        self.channel, self.rpc, self.pin = channel, rpc, pin
        self.manager = manager or transport_manager
        self.token = None

    async def report(self, params):
        await self.authorized()
        surface = browser_surface(params)
        if self.token is None:
            self.token = self.manager.register_browser_session(
                self.pin.creator_account_id,
                encode_pairing_id(self.pin.pairing_id),
                self.channel.send,
            )
        await self.manager.record_browser_surface(self.pin.creator_account_id, self.token, surface)
        return {}

    async def authorized(self):
        # Only an authenticated Agent identity for this pin may report or be controlled.
        if self.rpc.auth_ticket is None:
            raise CompanionRecordError()
        identity = (
            await asyncio.to_thread(self.channel.authority.current_policy)
        ).identity
        if (
            identity is None
            or identity.role != "agent"
            or identity.creator_account_id != self.pin.creator_account_id
        ):
            raise CompanionRecordError()

    async def presentation_intent(self, params):
        await self.authorized()
        if self.token is None:
            raise CompanionRecordError()
        await self.manager.record_browser_intent(
            self.pin.creator_account_id, self.token, full_presentation_intent(params))
        return {}

    async def capture_status(self, params):
        await self.authorized()
        if isinstance(params, dict) and "surface" in params:
            _exact(params, ("surface", "status"))
            surface = browser_surface(params["surface"])
            status = capture_control_status({"status": params["status"]})
            if self.token is None:
                self.token = self.manager.register_browser_session(
                    self.pin.creator_account_id, encode_pairing_id(self.pin.pairing_id), self.channel.send
                )
            await self.manager.record_browser_surface(self.pin.creator_account_id, self.token, surface,
                capture_control_supported=True, capture_control=status)
        else:
            if self.token is None:
                raise CompanionRecordError()
            await self.manager.record_capture_control_status(
                self.pin.creator_account_id, self.token, capture_control_status(params))
        return {}

    async def task_report(self, params):
        await self.authorized()
        if self.token is None:
            raise CompanionRecordError()
        await self.manager.report_browser_task(self.pin.creator_account_id, self.token, params)
        return {}

    async def capabilities(self, params):
        await self.authorized()
        if self.token is None:
            raise CompanionRecordError()
        await self.manager.advertise_browser_tasks(self.pin.creator_account_id, self.token, params)
        return {}

    async def waiting(self, params):
        await self.authorized()
        if self.token is None:
            raise CompanionRecordError()
        self.manager.advertise_browser_task_waiting(self.pin.creator_account_id, self.token, params)
        return {}

    async def close(self):
        if self.token is not None:
            token, self.token = self.token, None
            await self.manager.unregister_browser_session(
                self.pin.creator_account_id, token
            )


async def _serve(channel, pin, *, signing_startup=None):
    from app.api.endpoints.transport_ws import _agent_socket

    socket = ProtectedSocket(channel)
    rpc = SessionRPC(channel.authority, pin)
    inbound = asyncio.Queue(maxsize=8)
    browser = BrowserSessionLink(channel, rpc, pin)

    async def read():
        while True:
            value = await channel.receive()
            inbound.put_nowait(value)

    async def dispatch():
        identifiers = set()
        while True:
            value = await inbound.get()
            if value.get("type") != "rpc.request":
                if value.get("type") == "agent.hello":
                    rpc.capabilities = frozenset(value.get("payload", {}).get("capabilities", []))
                socket.queue.put_nowait(value)
                continue
            _exact(value, ("type", "id", "method", "params"))
            if (
                not isinstance(value["id"], str)
                or str(UUID(value["id"])) != value["id"]
            ):
                raise CompanionRecordError()
            if value["id"] in identifiers or len(identifiers) >= 1_024:
                raise CompanionRecordError()
            identifiers.add(value["id"])
            try:
                if not isinstance(value["method"], str):
                    raise CompanionRecordError()
                if value["method"] not in SessionRPC.METHODS:
                    await channel.send(
                        {"type": "rpc.response", "id": value["id"], "error": "unknown_method"}
                    )
                    continue
                async with asyncio.timeout(10):
                    if value["method"] == "agent.surface.report":
                        result = await browser.report(value["params"])
                    elif value["method"] == "agent.presentation.intent":
                        result = await browser.presentation_intent(value["params"])
                    elif value["method"] == "agent.capture-control.status":
                        result = await browser.capture_status(value["params"])
                    elif value["method"] == "agent.signing-rule.resolve":
                        result = await rpc.resolve_signing_parameters(value["params"], startup=signing_startup)
                    elif value["method"] == "agent.browser-task.report":
                        result = await browser.task_report(value["params"])
                    elif value["method"] == "agent.browser-task.capabilities":
                        result = await browser.capabilities(value["params"])
                    elif value["method"] == "agent.browser-task.waiting":
                        result = await browser.waiting(value["params"])
                    elif value["method"] in {"capture.state.report", "history.check.begin"}:
                        result = await transport_manager.canonical_database.writer.run(
                            rpc.call, value["method"], value["params"]
                        )
                    else:
                        result = await asyncio.to_thread(
                            rpc.call, value["method"], value["params"]
                        )
            except Exception:
                # Diagnostics and wire errors never contain the request or provider failure.
                await channel.send(
                    {
                        "type": "rpc.response",
                        "id": value["id"],
                        "error": "session_request_refused",
                    }
                )
                raise CompanionRecordError() from None
            await channel.send(
                {"type": "rpc.response", "id": value["id"], "result": result}
            )
            if value["method"] in {"capture.state.report", "history.check.begin"}:
                await transport_manager.broadcast_catchup(pin.creator_account_id)

    tasks = [
        asyncio.create_task(read()),
        asyncio.create_task(dispatch()),
        asyncio.create_task(_agent_socket(socket, authenticate=rpc.hello)),
        asyncio.create_task(channel.watch_authority()),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        try:
            with suppress(Exception):
                await browser.close()
            await channel.close(1008)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def companion_session_socket(websocket: WebSocket):
    noise = authority = channel = None
    try:
        extension_id = _socket_origin(websocket)
        await websocket.accept()
        deadline = asyncio.get_running_loop().time() + 2
        async with asyncio.timeout_at(deadline):
            first = await websocket.receive_bytes()
            if not 33 <= len(first) <= 4_096:
                raise CompanionRecordError()
            provider = await asyncio.to_thread(session_authority)
            snapshot = await asyncio.to_thread(provider.prepare, first[:32])
            if snapshot.pin.extension_id != extension_id:
                raise CompanionRecordError()
            noise = await _owned(lambda: create_noise_responder(snapshot.pin))
            noise.consume_first_handshake(first[32:])
            await websocket.send_bytes(noise.produce_responder_handshake())
            noise.enter_transport()
            confirmation = await websocket.receive_bytes()
            if (
                not 17 <= len(confirmation) <= 4_096
                or noise.decrypt_transport(confirmation) != b"\x00client-ready"
            ):
                raise CompanionRecordError()
            authority = await _owned(lambda: provider.authorize(snapshot))
            await websocket.send_bytes(noise.encrypt_transport(b"\x00server-ready"))
            authorization = encode_document(snapshot.authorization)
            if len(authorization) > 36_847:
                raise CompanionRecordError()

            def authorize_record():
                with authority.operation():
                    return noise.encrypt_transport(b"\x01" + authorization)

            frame = await asyncio.to_thread(authorize_record)
            if asyncio.get_running_loop().time() >= deadline:
                raise CompanionRecordError()
            await websocket.send_bytes(frame)
        channel = CompanionChannel(websocket, noise, authority, snapshot.expires_at)
        await _serve(channel, snapshot.pin,
                     signing_startup=getattr(websocket.app.state, "signing_parameters_startup", None))
    except (Exception, asyncio.CancelledError):
        with suppress(Exception):
            async with asyncio.timeout(2):
                await websocket.close(code=1008, reason="session_refused")
    finally:
        if channel is not None:
            await channel.close()
        else:
            if noise is not None:
                noise.close()
            if authority is not None:
                with suppress(Exception):
                    await asyncio.shield(asyncio.to_thread(authority.close))
