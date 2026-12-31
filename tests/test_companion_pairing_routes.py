"""Pairing adapters enforce origins, bounded input and disconnect fences."""

from __future__ import annotations

import base64
import asyncio
import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from noise.connection import Keypair, NoiseConnection
from starlette.websockets import WebSocketDisconnect

from app.api.endpoints import companion_pairing as routes
from app.api.security import csrf_token
from app.core import packaged_extension_identity
from app.core.trusted_extensions import STORE_EXTENSIONS
from app.security.companion_pairing import (
    NOISE_KEY_PURPOSE,
    CompanionPairingError,
    encode_pairing_id,
)
from app.security.local_data_key import protect_local_secret
from app.security.runtime_policy import AuthContext, AuthorizationEpoch, RuntimePolicy
from app.security import companion_pairing_proof as proof
from test_companion_pairing_service import (
    local,
    contract,
    grant_references,
    _agent_confirmation,
    _agent_noise_key,
)

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier('fast')]

ORIGIN = "http://bridge.localhost:17871"
EXTENSION = "a" * 32
CHROME, EDGE = (
    next(identity for identity, browser in STORE_EXTENSIONS.items() if browser == name)
    for name in ("chrome", "edge")
)
PAIRING_BYTES = b"p" * 32
PAIRING_ID = base64.urlsafe_b64encode(PAIRING_BYTES).rstrip(b"=").decode("ascii")
POLICY = RuntimePolicy(
    AuthContext("operator", "account", "creator", session_id="durable-session"),
    AuthorizationEpoch(1),
)
AGENT_NOISE = X25519PrivateKey.from_private_bytes(b"a" * 32)
BRAIN_NOISE = X25519PrivateKey.from_private_bytes(b"b" * 32)
REQUEST = {
    "type": "pair.request",
    "agent_installation_id": "agent",
    "agent_identity_jwk": {},
    "agent_noise_key": encode_pairing_id(AGENT_NOISE.public_key().public_bytes_raw()),
    "agent_nonce": "nonce",
}
CONFIRM = {"type": "pair.confirm", "pairing_id": PAIRING_ID, "agent_proof": "proof"}
CHANNEL_PROLOGUE = bytes.fromhex(
    json.loads(
        (
            Path(__file__).parents[1]
            / "shared/fixtures/protocol/companion-pairing-channel.json"
        ).read_bytes()
    )["prologue_hex"]
)


class ClearAgent:
    """The exchange of an extension that sends its messages as text frames."""

    steps = ("service", "claim", "offer")

    def __init__(self, socket, key=AGENT_NOISE):
        self.socket = socket
        self.frames = []

    def send(self, document):
        self.frames.append(json.dumps(document).encode())
        self.socket.send_text(self.frames[-1].decode())

    def receive(self):
        document = self.socket.receive_json()
        self.frames.append(json.dumps(document).encode())
        return document


class ChannelAgent:
    """The same exchange inside the channel, driven by an independent Noise peer."""

    steps = ("service", "claim", "handshake", "request", "offer")

    def __init__(self, socket, key=AGENT_NOISE, prologue=CHANNEL_PROLOGUE):
        self.socket = socket
        self.key = key
        self.prologue = prologue
        self.noise = None
        self.frames = []

    def send_frame(self, frame):
        self.frames.append(bytes(frame))
        self.socket.send_bytes(self.frames[-1])

    def receive_frame(self):
        self.frames.append(self.socket.receive_bytes())
        return self.frames[-1]

    def initiate(self, payload=b""):
        """Exchange the two keys and return the first handshake frame, not yet sent."""
        self.send_frame(self.key.public_key().public_bytes_raw())
        brain_noise_key = self.receive_frame()
        self.noise = NoiseConnection.from_name(b"Noise_KK_25519_ChaChaPoly_SHA256")
        self.noise.set_as_initiator()
        self.noise.set_keypair_from_private_bytes(
            Keypair.STATIC, self.key.private_bytes_raw()
        )
        self.noise.set_keypair_from_public_bytes(Keypair.REMOTE_STATIC, brain_noise_key)
        self.noise.set_prologue(self.prologue)
        self.noise.start_handshake()
        return bytes(self.noise.write_message(payload))

    def connect(self):
        self.send_frame(self.initiate())
        assert bytes(self.noise.read_message(self.receive_frame())) == b""
        assert self.noise.handshake_finished

    def seal(self, message):
        return bytes(self.noise.encrypt(message))

    def send(self, document):
        if self.noise is None:
            self.connect()
        self.send_frame(self.seal(json.dumps(document).encode()))

    def receive(self):
        return json.loads(bytes(self.noise.decrypt(self.receive_frame())))


@pytest.fixture(params=[ClearAgent, ChannelAgent], ids=["clear", "channel"])
def agent_type(request):
    """Run one behaviour over both carriers of the exchange."""
    return request.param


class FakeService:
    def __init__(self):
        self.window = SimpleNamespace(
            pairing_id=PAIRING_BYTES,
            brain_noise_public_key=BRAIN_NOISE.public_key().public_bytes_raw(),
            wrapped_brain_noise_private_key=protect_local_secret(
                BRAIN_NOISE.private_bytes_raw(), purpose=NOISE_KEY_PURPOSE
            ),
        )
        self.state = None
        self.calls = []
        self.claims = 0
        self.aborted = threading.Event()
        self.offered = threading.Event()
        self.agent_confirmed = threading.Event()
        self.offer_entered = threading.Event()
        self.offer_release = None
        self.claim_entered = threading.Event()
        self.claim_release = None
        self.late_completed = threading.Event()

    def public(self):
        return {
            "pairing_id": PAIRING_ID,
            "creator_account_id": "account",
            "generation": 1,
            "version": 1,
            "state": "open",
            "expires_at": "2026-09-12T12:00:00+00:00",
            "comparison_code": None,
            "agent_identity_thumbprint": None,
        }

    def open(self, policy, creator_account_id):
        self.calls.append(("open", policy, creator_account_id))
        return self.public()

    def status(self, policy, pairing_id):
        self.calls.append(("status", policy, pairing_id))
        return self.public()

    def confirm(self, policy, pairing_id, version, **verified):
        self.calls.append(("confirm", policy, pairing_id, version, *verified.values()))
        return self.public()

    def cancel(self, policy, pairing_id, version, decline=False):
        self.calls.append(("cancel", policy, pairing_id, version, decline))
        return self.public()

    def claim(self, extension_id):
        assert extension_id == EXTENSION
        self.claim_entered.set()
        if self.claim_release is not None:
            self.claim_release.wait(TEST_WAIT_SECONDS)
        self.claims += 1
        if self.claims > 1:
            self.state = "cancelled"
            raise CompanionPairingError()
        return self.window

    def offer(self, window, request):
        self.offer_entered.set()
        if self.offer_release is not None:
            self.offer_release.wait(TEST_WAIT_SECONDS)
        if self.aborted.is_set():
            self.late_completed.set()
            raise CompanionPairingError()
        self.offered.set()
        return {
            "type": "pair.offer",
            "pairing_id": PAIRING_ID,
            "generation": 1,
            "creator_account_id": "account",
            "brain_noise_key": "key",
            "brain_nonce": "nonce",
            "installation_jwk": {},
            "installation_grant": "grant",
            "creator_account_binding": "binding",
            "brain_proof": "proof",
        }

    def confirm_agent(self, pairing_id, document):
        if document != CONFIRM:
            raise CompanionPairingError("pairing_message_invalid")
        self.agent_confirmed.set()

    def outcome(self, pairing_id):
        return self.state

    def abort(self, pairing_id):
        assert pairing_id == PAIRING_BYTES
        self.aborted.set()
        self.state = "cancelled"


@pytest.fixture
def application(monkeypatch):
    service = FakeService()
    monkeypatch.setattr(routes.settings, "bridge_origin", ORIGIN)
    monkeypatch.setattr(routes.settings, "extension_id", EXTENSION)
    monkeypatch.setattr(routes.settings, "websocket_bind_host", "127.0.0.1")
    monkeypatch.setattr(routes, "require_activated_runtime", lambda: None)
    monkeypatch.setattr(routes, "get_runtime_policy", lambda request: POLICY)
    monkeypatch.setattr(routes, "companion_pairing_service", lambda: service)
    monkeypatch.setattr(routes, "OUTCOME_POLL_SECONDS", 0.005)
    app = FastAPI()
    app.include_router(routes.router)
    return app, service


def http_headers():
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf_token(POLICY)}


def patch_route_asyncio(monkeypatch, **overrides):
    monkeypatch.setattr(routes, "asyncio", SimpleNamespace(**(vars(routes.asyncio) | overrides)))


def defer_route_timeout(monkeypatch, seconds):
    deadline = None
    loop = None

    def timeout(delay):
        nonlocal deadline, loop
        if delay != seconds or deadline is not None:
            return asyncio.timeout(delay)
        loop = asyncio.get_running_loop()
        deadline = asyncio.timeout(None)
        return deadline

    def expire():
        assert deadline is not None
        loop.call_soon_threadsafe(deadline.reschedule, loop.time())

    patch_route_asyncio(monkeypatch, timeout=timeout)
    return expire


def socket_headers(**extras):
    return {
        "Host": "127.0.0.1:17871",
        "Origin": f"chrome-extension://{EXTENSION}",
        **extras,
    }


def client_for(application, **kwargs):
    return TestClient(
        application, base_url=ORIGIN, client=("127.0.0.1", 50000), **kwargs
    )


def test_http_routes_use_current_policy_csrf_versions_and_no_store(application):
    app, service = application
    with client_for(app) as client:
        result = client.post(
            "/api/v1/companion/pairings",
            json={"creator_account_id": "account"},
            headers=http_headers(),
        )
        assert result.status_code == 201
        for suffix in ("confirm", "cancel", "decline"):
            response = client.post(
                f"/api/v1/companion/pairings/{PAIRING_ID}/{suffix}",
                json={"version": 3},
                headers=http_headers(),
            )
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
        response = client.get(f"/api/v1/companion/pairings/{PAIRING_ID}")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
    assert service.calls == [
        ("open", POLICY, "account"),
        ("confirm", POLICY, PAIRING_ID, 3),
        ("cancel", POLICY, PAIRING_ID, 3, False),
        ("cancel", POLICY, PAIRING_ID, 3, True),
        ("status", POLICY, PAIRING_ID),
    ]


@pytest.mark.parametrize("bridge_ready", [False, True])
def test_pairing_opens_without_announcing_an_uncommitted_result(application, monkeypatch, bridge_ready):
    from app.bootstrap import _TransportReference, bridge_store, canonical_store

    app, service = application
    notices = []

    def notice(account_id, *, delay_seconds=0.0):
        notices.append((account_id, delay_seconds))

    monkeypatch.setattr(canonical_store, "value", None)
    monkeypatch.setattr(bridge_store, "value", SimpleNamespace(notify_companion_changed=notice) if bridge_ready else None)
    monkeypatch.setattr(routes, "transport_manager", _TransportReference())
    with client_for(app) as client:
        reply = client.post("/api/v1/companion/pairings", json={"creator_account_id": "account"}, headers=http_headers())
    assert reply.status_code == 201
    assert reply.json() == service.public()
    assert service.calls == [("open", POLICY, "account")]
    assert notices == []


@pytest.mark.parametrize(
    "case",
    ["no-origin", "other-origin", "other-host", "missing-csrf", "bad-csrf", "query"],
)
def test_http_mutations_require_exact_origin_and_csrf(application, case):
    app, service = application
    headers = http_headers()
    path = "/api/v1/companion/pairings"
    if case == "no-origin":
        headers.pop("Origin")
    elif case == "other-origin":
        headers["Origin"] = "https://hostile.example"
    elif case == "other-host":
        headers["Host"] = "hostile.example"
    elif case == "missing-csrf":
        headers.pop("X-CSRF-Token")
    elif case == "bad-csrf":
        headers["X-CSRF-Token"] = "secret-sentinel"
    else:
        path += "?auth_ticket=secret-sentinel"
    with client_for(app) as client:
        response = client.post(
            path, json={"creator_account_id": "account"}, headers=headers
        )
    assert response.status_code == 403
    assert response.json() == {"detail": "pairing_account_refused"}
    assert response.headers["cache-control"] == "no-store"
    assert service.calls == []


@pytest.mark.parametrize(
    "body",
    [
        b'{"creator_account_id":"account","creator_account_id":"secret-sentinel"}',
        b'{"creator_account_id":"account","extra":"secret-sentinel"}',
        b'{"creator_account_id":true}',
        b'{"creator_account_id":NaN}',
        b"[]",
        b'{"creator_account_id":"\xff"}',
        b" " * 2049,
    ],
    ids=["duplicate", "extra", "type", "non-json", "array", "invalid-utf8", "oversize"],
)
def test_http_body_is_strict_bounded_and_payload_free(application, body):
    app, service = application
    with client_for(app) as client:
        response = client.post(
            "/api/v1/companion/pairings", content=body, headers=http_headers()
        )
    assert response.status_code == 400
    assert response.json() == {"detail": "pairing_message_invalid"}
    assert service.calls == []


@pytest.mark.parametrize("version", [True, -1, 2**53, 1.0, "1"])
def test_http_versions_do_not_coerce_untrusted_values(application, version):
    app, service = application
    with client_for(app) as client:
        response = client.post(
            f"/api/v1/companion/pairings/{PAIRING_ID}/confirm",
            json={"version": version},
            headers=http_headers(),
        )
    assert response.status_code == 400
    assert service.calls == []


def test_http_authentication_activation_and_internal_failures_are_fixed(
    application, monkeypatch
):
    app, service = application
    with client_for(app) as client:
        monkeypatch.setattr(
            routes,
            "get_runtime_policy",
            lambda request: RuntimePolicy(None, AuthorizationEpoch(1)),
        )
        response = client.get(f"/api/v1/companion/pairings/{PAIRING_ID}")
        assert response.status_code == 401
        assert response.json() == {"detail": "pairing_account_refused"}
        monkeypatch.setattr(routes, "get_runtime_policy", lambda request: POLICY)

        def unavailable():
            raise HTTPException(503, "private-activation-sentinel")

        monkeypatch.setattr(routes, "require_activated_runtime", unavailable)
        response = client.get(f"/api/v1/companion/pairings/{PAIRING_ID}")
        assert response.status_code == 503
        assert response.json() == {"detail": "pairing_storage_refused"}
        monkeypatch.setattr(routes, "require_activated_runtime", lambda: None)

        def failed(*args):
            raise RuntimeError("private-database-sentinel")

        monkeypatch.setattr(service, "status", failed)
        response = client.get(f"/api/v1/companion/pairings/{PAIRING_ID}")
        assert response.status_code == 503
        assert response.json() == {"detail": "pairing_storage_refused"}


def test_http_status_does_not_export_new_service_fields(application, monkeypatch):
    app, service = application
    monkeypatch.setattr(
        service,
        "status",
        lambda *args: {**service.public(), "compact_jws": "secret-sentinel"},
    )
    with client_for(app) as client:
        response = client.get(f"/api/v1/companion/pairings/{PAIRING_ID}")
    assert response.status_code == 503
    assert response.json() == {"detail": "pairing_storage_refused"}


@pytest.mark.parametrize(
    "case",
    [
        "no-origin",
        "other-extension",
        "null-origin",
        "other-host",
        "bridge-host",
        "localhost-alias",
        "query",
        "authorization",
        "cookie",
        "subprotocol",
        "remote-client",
        "nonloopback-bind",
        "unpackaged-id",
    ],
)
def test_websocket_refuses_untrusted_origins_and_ambient_credentials(
    application, monkeypatch, case
):
    app, service = application
    headers = socket_headers()
    path = "/ws/agent/pairing"
    client_address = ("127.0.0.1", 50000)
    if case == "no-origin":
        headers.pop("Origin")
    elif case == "other-extension":
        headers["Origin"] = "chrome-extension://" + "b" * 32
    elif case == "null-origin":
        headers["Origin"] = "null"
    elif case == "other-host":
        headers["Host"] = "hostile.example:17871"
    elif case == "bridge-host":
        headers["Host"] = "bridge.localhost:17871"
    elif case == "localhost-alias":
        headers["Host"] = "localhost:17871"
    elif case == "query":
        path += "?auth_ticket=secret-sentinel"
    elif case == "authorization":
        headers["Authorization"] = "Bearer secret-sentinel"
    elif case == "cookie":
        headers["Cookie"] = "auth_ticket=secret-sentinel"
    elif case == "subprotocol":
        headers["Sec-WebSocket-Protocol"] = "secret-sentinel"
    elif case == "remote-client":
        client_address = ("192.0.2.1", 50000)
    elif case == "nonloopback-bind":
        monkeypatch.setattr(routes.settings, "websocket_bind_host", "0.0.0.0")
    else:
        monkeypatch.setattr(routes.settings, "extension_id", "development")
        headers["Origin"] = "chrome-extension://development"
    with TestClient(app, base_url=ORIGIN, client=client_address) as client:
        with pytest.raises(WebSocketDisconnect) as caught:
            with client.websocket_connect(path, headers=headers):
                pytest.fail("untrusted pairing socket was accepted")
    assert caught.value.code == 1008
    assert caught.value.reason == "pairing_account_refused"
    assert service.claims == 0


def test_a_packaged_app_admits_the_store_extensions_and_none_from_a_setting(application, monkeypatch):
    app, service = application
    monkeypatch.setattr(packaged_extension_identity, "EXTENSION_ID", next(iter(STORE_EXTENSIONS)))
    with client_for(app) as client:
        for identity in STORE_EXTENSIONS:
            with client.websocket_connect(
                "/ws/agent/pairing", headers=socket_headers(Origin=f"chrome-extension://{identity}")
            ):
                pass
        assert routes.settings.extension_id == EXTENSION
        with pytest.raises(WebSocketDisconnect) as caught:
            with client.websocket_connect("/ws/agent/pairing", headers=socket_headers()):
                pytest.fail("an extension named by a setting was accepted")
    assert caught.value.reason == "pairing_account_refused"
    assert service.claims == 0


@pytest.mark.parametrize(
    "case", ["oversize", "multibyte-oversize", "duplicate", "binary", "wrong-type"]
)
def test_websocket_frame_limits_and_closed_first_type(application, case):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            if case == "oversize":
                websocket.send_text(" " * 36865)
            elif case == "multibyte-oversize":
                websocket.send_text("é" * 18433)
            elif case == "duplicate":
                websocket.send_text('{"type":"pair.request","type":"pair.request"}')
            elif case == "binary":
                websocket.send_bytes(b"secret-sentinel")
            else:
                websocket.send_json(
                    {"type": "agent.hello", "auth_ticket": "secret-sentinel"}
                )
            with pytest.raises(WebSocketDisconnect) as caught:
                websocket.receive_json()
    assert caught.value.code == 1008
    assert caught.value.reason == "pairing_message_invalid"
    assert service.claims == 0


def refusal(receive):
    with pytest.raises(WebSocketDisconnect) as caught:
        receive()
    assert caught.value.code == 1008
    return caught.value.reason


def test_clear_exchange_is_refused_for_the_edge_extension(application):
    app, service = application
    headers = socket_headers(Origin=f"chrome-extension://{EDGE}")
    with client_for(app) as client:
        with client.websocket_connect("/ws/agent/pairing", headers=headers) as websocket:
            agent = ClearAgent(websocket)
            agent.send(REQUEST)
            assert refusal(agent.receive) == "pairing_message_invalid"
    assert service.claims == 0


@pytest.mark.parametrize("length", [0, 31, 33, 48])
def test_channel_refuses_a_first_frame_of_the_wrong_length(application, length):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            websocket.send_bytes(b"k" * length)
            assert refusal(websocket.receive_bytes) == "pairing_message_invalid"
    assert service.claims == 0


def test_channel_refuses_every_small_order_key_before_a_claim(application, contract):
    app, service = application
    points = [
        bytes.fromhex(point)
        for point in contract["profile"]["small_order_noise_keys"]["keys"]
    ]
    with client_for(app) as client:
        for point in points:
            for key in (point, point[:31] + bytes([point[31] | 0x80])):
                with client.websocket_connect(
                    "/ws/agent/pairing", headers=socket_headers()
                ) as websocket:
                    websocket.send_bytes(key)
                    assert refusal(websocket.receive_bytes) == "pairing_key_refused"
    assert service.claims == 0


def test_a_refused_first_frame_leaves_a_running_pairing_alone(application):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as first:
            agent = ChannelAgent(first)
            agent.send(REQUEST)
            agent.receive()
            with client.websocket_connect(
                "/ws/agent/pairing", headers=socket_headers()
            ) as second:
                second.send_bytes(bytes(32))
                assert refusal(second.receive_bytes) == "pairing_key_refused"
            agent.send(CONFIRM)
            assert service.agent_confirmed.wait(TEST_WAIT_SECONDS)
            service.state = "confirmed"
            assert agent.receive()["outcome"] == "confirmed"
    assert service.claims == 1


@pytest.fixture
def responders(monkeypatch):
    """Every native handle that the route opened."""
    opened = []
    create = routes.create_pairing_channel_responder

    def record(*args):
        opened.append(create(*args))
        return opened[-1]

    monkeypatch.setattr(routes, "create_pairing_channel_responder", record)
    return opened


def changed(frame):
    return frame[:-1] + bytes([frame[-1] ^ 1])


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("changed", "pairing_key_refused"),
        ("short", "pairing_key_refused"),
        ("long", "pairing_key_refused"),
        ("empty", "pairing_key_refused"),
        ("with-payload", "pairing_key_refused"),
        ("session-prologue", "pairing_key_refused"),
        ("text", "pairing_key_refused"),
    ],
)
def test_channel_refuses_a_handshake_that_is_not_its_own(
    application, responders, case, reason
):
    app, service = application
    prologue = CHANNEL_PROLOGUE
    if case == "session-prologue":
        prologue = proof.session_prologue(b"d" * 32)
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = ChannelAgent(websocket, prologue=prologue)
            frame = agent.initiate(b"early" if case == "with-payload" else b"")
            if case == "text":
                websocket.send_json(REQUEST)
            else:
                websocket.send_bytes(
                    {
                        "changed": changed(frame),
                        "short": frame[:-1],
                        "long": frame + b"x",
                        "empty": b"",
                    }.get(case, frame)
                )
            assert refusal(websocket.receive_bytes) == reason
        assert service.aborted.wait(TEST_WAIT_SECONDS)
    assert not service.offered.is_set()
    assert [responder.closed() for responder in responders] == [True]


def test_channel_refuses_a_handshake_sent_before_the_brain_key(
    application, monkeypatch
):
    app, service = application
    # The early frame alone may end the step, so its timeout is out of reach.
    monkeypatch.setattr(routes, "STEP_TIMEOUT_SECONDS", 3600)
    service.claim_release = threading.Event()
    try:
        with client_for(app) as client:
            with client.websocket_connect(
                "/ws/agent/pairing", headers=socket_headers()
            ) as websocket:
                websocket.send_bytes(AGENT_NOISE.public_key().public_bytes_raw())
                assert service.claim_entered.wait(TEST_WAIT_SECONDS)
                websocket.send_bytes(b"h" * 48)
                assert refusal(websocket.receive_bytes) == "pairing_state_refused"
                service.claim_release.set()
                assert service.aborted.wait(TEST_WAIT_SECONDS)
        assert not service.offered.is_set()
    finally:
        service.claim_release.set()


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("other-noise-key", "pairing_key_refused"),
        ("text", "pairing_message_invalid"),
        ("changed", "pairing_message_invalid"),
        ("empty", "pairing_message_invalid"),
        ("shorter-than-a-tag", "pairing_message_invalid"),
        ("oversize", "pairing_message_invalid"),
        ("not-json", "pairing_message_invalid"),
        ("duplicate-field", "pairing_message_invalid"),
    ],
)
def test_channel_refuses_a_request_it_cannot_trust(
    application, responders, case, reason
):
    app, service = application
    other = encode_pairing_id(BRAIN_NOISE.public_key().public_bytes_raw())
    messages = {
        "other-noise-key": json.dumps({**REQUEST, "agent_noise_key": other}).encode(),
        "oversize": json.dumps(REQUEST).encode().ljust(36_849),
        "not-json": b"\xff",
        "duplicate-field": b'{"type":"pair.request","type":"pair.request"}',
    }
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = ChannelAgent(websocket)
            agent.connect()
            if case == "text":
                websocket.send_json(REQUEST)
            elif case == "empty":
                websocket.send_bytes(b"")
            elif case == "shorter-than-a-tag":
                websocket.send_bytes(b"s" * 15)
            elif case == "changed":
                websocket.send_bytes(changed(agent.seal(json.dumps(REQUEST).encode())))
            else:
                websocket.send_bytes(agent.seal(messages[case]))
            assert refusal(websocket.receive_bytes) == reason
        assert service.aborted.wait(TEST_WAIT_SECONDS)
    assert not service.offered.is_set()
    assert [responder.closed() for responder in responders] == [True]


def test_channel_accepts_a_request_of_the_largest_size(application):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = ChannelAgent(websocket)
            agent.connect()
            frame = agent.seal(json.dumps(REQUEST).encode().ljust(36_848))
            assert len(frame) == routes.FRAME_MAX_BYTES
            websocket.send_bytes(frame)
            assert agent.receive()["type"] == "pair.offer"


@pytest.mark.parametrize("case", ["text", "changed", "replayed"])
def test_channel_refuses_a_confirmation_it_cannot_trust(application, case):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = ChannelAgent(websocket)
            agent.send(REQUEST)
            request = agent.frames[-1]
            agent.receive()
            if case == "text":
                websocket.send_json(CONFIRM)
            elif case == "changed":
                websocket.send_bytes(changed(agent.seal(json.dumps(CONFIRM).encode())))
            else:
                websocket.send_bytes(request)
            assert refusal(websocket.receive_bytes) == "pairing_message_invalid"
        assert service.aborted.wait(TEST_WAIT_SECONDS)
    assert not service.agent_confirmed.is_set()


def test_clear_exchange_refuses_a_binary_frame_after_its_first(application):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = ClearAgent(websocket)
            agent.send(REQUEST)
            agent.receive()
            websocket.send_bytes(json.dumps(CONFIRM).encode())
            assert service.aborted.wait(TEST_WAIT_SECONDS)
            assert refusal(websocket.receive_bytes) == "pairing_message_invalid"
    assert not service.agent_confirmed.is_set()


@pytest.mark.parametrize("outcome", ["cancelled", "expired"])
def test_a_window_that_ends_before_the_handshake_sends_nothing_in_clear(
    application, outcome
):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            ChannelAgent(websocket).initiate()
            service.state = outcome
            assert refusal(websocket.receive_bytes) == "pairing_state_refused"
    assert not service.offered.is_set()


@pytest.mark.parametrize("outcome", ["cancelled", "declined", "expired"])
def test_a_window_that_ends_later_reports_its_outcome(
    application, agent_type, outcome
):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = agent_type(websocket)
            agent.send(REQUEST)
            agent.receive()
            service.state = outcome
            assert agent.receive()["outcome"] == outcome
    assert not service.agent_confirmed.is_set()


def test_websocket_first_frame_deadline_does_not_claim_a_window(
    application, monkeypatch
):
    app, service = application
    monkeypatch.setattr(routes, "STEP_TIMEOUT_SECONDS", 0.03)
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            with pytest.raises(WebSocketDisconnect) as caught:
                websocket.receive_json()
    assert caught.value.code == 1008
    assert service.claims == 0


def test_websocket_confirmation_deadline_aborts_window(
    application, monkeypatch, agent_type
):
    app, service = application
    input_step = routes._input_step

    async def await_confirmation(*args):
        if not service.offered.is_set():
            return await input_step(*args)
        with monkeypatch.context() as step:
            step.setattr(routes, "STEP_TIMEOUT_SECONDS", 0.05)
            return await input_step(*args)

    monkeypatch.setattr(routes, "_input_step", await_confirmation)
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = agent_type(websocket)
            agent.send(REQUEST)
            assert agent.receive()["type"] == "pair.offer"
            with pytest.raises(WebSocketDisconnect):
                agent.receive()
        assert service.aborted.wait(TEST_WAIT_SECONDS)


def test_websocket_result_wait_preserves_confirmed_pairing(application, agent_type):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = agent_type(websocket)
            agent.send(REQUEST)
            assert agent.receive()["type"] == "pair.offer"
            agent.send(CONFIRM)
            assert service.agent_confirmed.wait(TEST_WAIT_SECONDS)
            service.state = "confirmed"
            assert agent.receive() == {
                "type": "pair.result",
                "pairing_id": PAIRING_ID,
                "outcome": "confirmed",
            }
    assert not service.aborted.is_set()


@pytest.mark.parametrize(
    "extra_frame", [False, True], ids=["disconnect", "extra-frame"]
)
def test_waiting_for_operator_aborts_on_disconnect_or_unexpected_frame(
    application, agent_type, extra_frame
):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = agent_type(websocket)
            agent.send(REQUEST)
            agent.receive()
            agent.send(CONFIRM)
            assert service.agent_confirmed.wait(TEST_WAIT_SECONDS)
            if extra_frame:
                agent.send(CONFIRM)
                with pytest.raises(WebSocketDisconnect):
                    agent.receive()
            else:
                websocket.close()
        assert service.aborted.wait(TEST_WAIT_SECONDS)


def test_second_connection_cancels_window_and_first_socket(application, agent_type):
    app, service = application
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as first:
            agent = agent_type(first)
            agent.send(REQUEST)
            agent.receive()
            with client.websocket_connect(
                "/ws/agent/pairing", headers=socket_headers()
            ) as second:
                with pytest.raises(WebSocketDisconnect):
                    late = agent_type(second)
                    late.send(REQUEST)
                    late.receive()
            result = agent.receive()
            assert result["type"] == "pair.result"
            assert result["outcome"] == "cancelled"
        assert service.state == "cancelled"
        assert service.claims == 2


@pytest.mark.parametrize("phase", ["claim", "offer"])
def test_timeout_fences_late_thread_completion(
    application, monkeypatch, agent_type, phase
):
    app, service = application
    release = threading.Event()
    entered = getattr(service, f"{phase}_entered")
    setattr(service, f"{phase}_release", release)
    steps = iter(agent_type.steps)

    async def wait_for_step(tasks, *, timeout=None, return_when):
        if timeout is not None and next(steps) == phase:
            assert await asyncio.to_thread(entered.wait, 5)
            timeout = 0
        return await asyncio.wait(tasks, timeout=timeout, return_when=return_when)

    patch_route_asyncio(monkeypatch, wait=wait_for_step)
    try:
        with client_for(app) as client:
            with client.websocket_connect(
                "/ws/agent/pairing", headers=socket_headers()
            ) as websocket:
                with pytest.raises(WebSocketDisconnect):
                    agent = agent_type(websocket)
                    agent.send(REQUEST)
                    agent.receive()
                assert entered.is_set()
                if phase == "offer":
                    assert service.aborted.wait(TEST_WAIT_SECONDS)
                release.set()
                assert service.aborted.wait(TEST_WAIT_SECONDS)
                if phase == "offer":
                    assert service.late_completed.wait(TEST_WAIT_SECONDS)
                assert not service.offered.is_set()
    finally:
        release.set()


def test_disconnect_aborts_while_signing_thread_is_still_working(
    application, monkeypatch, agent_type
):
    app, service = application
    monkeypatch.setattr(routes, "STEP_TIMEOUT_SECONDS", 3600)
    service.offer_release = threading.Event()
    try:
        with client_for(app) as client:
            with client.websocket_connect(
                "/ws/agent/pairing", headers=socket_headers()
            ) as websocket:
                agent_type(websocket).send(REQUEST)
                assert service.offer_entered.wait(TEST_WAIT_SECONDS)
                websocket.close()
                assert service.aborted.wait(TEST_WAIT_SECONDS)
            service.offer_release.set()
            assert service.late_completed.wait(TEST_WAIT_SECONDS)
            assert not service.offered.is_set()
    finally:
        service.offer_release.set()


@pytest.mark.parametrize("operation", ["open", "confirm", "status"])
def test_http_deadline_covers_service_work_and_fences_late_mutation(
    application, monkeypatch, operation
):
    app, service = application
    release = threading.Event()
    entered = threading.Event()
    finished = threading.Event()
    expire = defer_route_timeout(monkeypatch, routes.STEP_TIMEOUT_SECONDS)

    def slow(*args):
        entered.set()
        expire()
        assert release.wait(5)
        finished.set()
        return service.public()

    monkeypatch.setattr(service, operation, slow)
    try:
        with client_for(app) as client:
            if operation == "open":
                response = client.post(
                    "/api/v1/companion/pairings",
                    json={"creator_account_id": "account"},
                    headers=http_headers(),
                )
            elif operation == "confirm":
                response = client.post(
                    f"/api/v1/companion/pairings/{PAIRING_ID}/confirm",
                    json={"version": 1},
                    headers=http_headers(),
                )
            else:
                response = client.get(f"/api/v1/companion/pairings/{PAIRING_ID}")
            assert entered.is_set()
            assert response.status_code == 408
            assert response.json() == {"detail": "pairing_state_refused"}
            if operation == "confirm":
                assert service.aborted.wait(TEST_WAIT_SECONDS)
            release.set()
            assert finished.wait(TEST_WAIT_SECONDS)
            if operation != "status":
                assert service.aborted.wait(TEST_WAIT_SECONDS)
            else:
                assert not service.aborted.is_set()
    finally:
        release.set()


async def test_http_disconnect_fences_late_open_worker(monkeypatch):
    service = FakeService()
    release = threading.Event()
    entered = threading.Event()
    disconnected = asyncio.Event()

    async def receive():
        await disconnected.wait()
        return {"type": "http.disconnect"}

    def slow():
        entered.set()
        release.wait(TEST_WAIT_SECONDS)
        return service.public()

    task = asyncio.create_task(
        routes._http_call(
            SimpleNamespace(receive=receive),
            slow,
            service=service,
            operation="open",
            pairing_id=None,
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, TEST_WAIT_SECONDS)
        disconnected.set()
        with pytest.raises(routes._Refusal):
            await task
        release.set()
        assert await asyncio.to_thread(service.aborted.wait, TEST_WAIT_SECONDS)
    finally:
        release.set()


def test_whole_window_deadline_bounds_operator_wait(
    application, monkeypatch, agent_type
):
    app, service = application
    expire = defer_route_timeout(monkeypatch, routes.WINDOW_TIMEOUT_SECONDS)
    operator_wait_started = threading.Event()

    async def wait_for_operator(tasks, *, timeout=None, return_when):
        if timeout is None:
            operator_wait_started.set()
            expire()
        return await asyncio.wait(tasks, timeout=timeout, return_when=return_when)

    patch_route_asyncio(monkeypatch, wait=wait_for_operator)
    with client_for(app) as client:
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers()
        ) as websocket:
            agent = agent_type(websocket)
            agent.send(REQUEST)
            agent.receive()
            agent.send(CONFIRM)
            assert service.agent_confirmed.wait(TEST_WAIT_SECONDS)
            with pytest.raises(WebSocketDisconnect):
                agent.receive()
        assert operator_wait_started.is_set()
        assert service.aborted.wait(TEST_WAIT_SECONDS)


@pytest.mark.parametrize(
    ("identity", "agent_type"),
    [(CHROME, ClearAgent), (CHROME, ChannelAgent), (EDGE, ChannelAgent)],
    ids=["chrome-clear", "chrome-channel", "edge-channel"],
)
def test_real_routes_bind_signed_pairing_and_admit_only_after_bridge_confirmation(
    local, application, monkeypatch, identity, agent_type
):
    app, _ = application
    monkeypatch.setattr(routes, "companion_pairing_service", lambda: local.service)
    monkeypatch.setattr(routes, "get_runtime_policy", lambda request: local.policy)
    headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf_token(local.policy)}
    verified = threading.Event()
    confirm_agent = local.service.confirm_agent

    def confirmed(*args):
        confirm_agent(*args)
        verified.set()

    monkeypatch.setattr(local.service, "confirm_agent", confirmed)
    with client_for(app) as client:
        opened = client.post(
            "/api/v1/companion/pairings",
            json={"creator_account_id": local.account},
            headers=headers,
        )
        assert opened.status_code == 201
        public_id = opened.json()["pairing_id"]
        raw_id = base64.urlsafe_b64decode(public_id + "=")
        with client.websocket_connect(
            "/ws/agent/pairing", headers=socket_headers(Origin=f"chrome-extension://{identity}")
        ) as websocket:
            agent = agent_type(websocket, _agent_noise_key(local))
            agent.send(local.request)
            offer = agent.receive()
            assert offer["type"] == "pair.offer"
            window = local.service.persistence.window(raw_id)
            assert proof.verify_pairing_proof(
                offer["installation_jwk"],
                "brain",
                window.pairing_digest,
                offer["brain_proof"],
            )
            agent.send(_agent_confirmation(local, window))
            assert verified.wait(TEST_WAIT_SECONDS)
            status = client.get(f"/api/v1/companion/pairings/{public_id}")
            assert status.status_code == 200
            assert status.json()["state"] == "awaiting_confirmation"
            assert status.json()["comparison_code"] == proof.comparison_code(
                window.pairing_digest
            )
            assert local.service.persistence.companion_pin(raw_id) is None
            admitted = client.post(
                f"/api/v1/companion/pairings/{public_id}/confirm",
                json={"version": status.json()["version"]},
                headers=headers,
            )
            assert admitted.status_code == 200
            assert admitted.json()["state"] == "admitted"
            assert agent.receive() == {
                "type": "pair.result",
                "pairing_id": public_id,
                "outcome": "confirmed",
            }
            with pytest.raises(WebSocketDisconnect) as closed:
                agent.receive()
            assert closed.value.code == 1000
        # What a listener on the connection can read, by name only if this fails.
        readable = {
            name
            for name, value in {
                "account": offer["creator_account_id"],
                "pairing": public_id,
                "installation grant": offer["installation_grant"],
                "account binding": offer["creator_account_binding"],
                "installation key": offer["installation_jwk"]["x"],
                "agent installation": local.request["agent_installation_id"],
                "agent identity key": local.request["agent_identity_jwk"]["x"],
                "nonce": local.request["agent_nonce"],
                "message type": "pair.",
            }.items()
            if any(value.encode() in frame for frame in agent.frames)
        }
        assert len(readable) == (9 if agent_type is ClearAgent else 0), readable
        assert local.service.persistence.companion_pin(raw_id).extension_id == identity
        assert local.service.persistence.window(raw_id) is None
        rendered = opened.text + status.text + admitted.text
        for grant in local.grants.values():
            if grant.compact_jws in rendered:
                pytest.fail(
                    "Bridge pairing status exposed retained grant", pytrace=False
                )


def test_confirmed_outcome_racing_worker_completion_preserves_delivered_pairing(
    application, monkeypatch, agent_type
):
    app, service = application
    release = threading.Event()

    def pending_worker(*args):
        service.state = "confirmed"
        release.wait(TEST_WAIT_SECONDS)

    monkeypatch.setattr(service, "confirm_agent", pending_worker)
    try:
        with client_for(app) as client:
            with client.websocket_connect(
                "/ws/agent/pairing", headers=socket_headers()
            ) as websocket:
                agent = agent_type(websocket)
                agent.send(REQUEST)
                agent.receive()
                agent.send(CONFIRM)
                assert agent.receive()["outcome"] == "confirmed"
                with pytest.raises(WebSocketDisconnect) as caught:
                    agent.receive()
                assert caught.value.code == 1000
                assert not service.aborted.is_set()
                release.set()
    finally:
        release.set()


async def test_disconnect_during_result_delivery_aborts_pending_pin(monkeypatch):
    service = FakeService()
    incoming = asyncio.Queue()
    await incoming.put({"type": "websocket.receive", "text": json.dumps(REQUEST)})

    class Socket:
        def __init__(self):
            self.closed = []

        async def accept(self):
            pass

        async def receive(self):
            return await incoming.get()

        async def send_text(self, encoded):
            document = json.loads(encoded)
            if document["type"] == "pair.offer":
                await incoming.put(
                    {"type": "websocket.receive", "text": json.dumps(CONFIRM)}
                )
            else:
                await incoming.put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.sleep(0)

        async def close(self, **kwargs):
            self.closed.append(kwargs)

    socket = Socket()
    monkeypatch.setattr(routes, "_socket_origin", lambda websocket: EXTENSION)
    monkeypatch.setattr(routes.settings, "extension_id", EXTENSION)
    monkeypatch.setattr(routes, "companion_pairing_service", lambda: service)
    monkeypatch.setattr(
        service, "confirm_agent", lambda *args: setattr(service, "state", "confirmed")
    )
    monkeypatch.setattr(routes, "OUTCOME_POLL_SECONDS", 0.001)
    await asyncio.wait_for(routes.companion_pairing_socket(socket), timeout=TEST_WAIT_SECONDS)
    assert service.aborted.is_set()
    assert socket.closed == [{"code": 1008, "reason": "pairing_state_refused"}]


class SilentPeer:
    """A socket whose peer sends its channel key and then nothing more."""

    def __init__(self):
        self.key_sent = False
        self.answered = asyncio.Event()

    async def accept(self):
        pass

    async def receive(self):
        if self.key_sent:
            await asyncio.Event().wait()
        self.key_sent = True
        key = AGENT_NOISE.public_key().public_bytes_raw()
        return {"type": "websocket.receive", "bytes": key}

    async def send_bytes(self, frame):
        self.answered.set()

    async def close(self, **kwargs):
        pass


async def test_a_second_cancel_still_closes_the_channel_and_aborts_the_window(
    application, monkeypatch
):
    _, service = application
    create, abort = routes.create_pairing_channel_responder, service.abort
    entered, release = threading.Event(), threading.Event()
    channels = []

    def recorded(*keys):
        channels.append(create(*keys))
        return channels[-1]

    def slow_abort(pairing_id):
        entered.set()
        release.wait(TEST_WAIT_SECONDS)
        abort(pairing_id)

    monkeypatch.setattr(routes, "_socket_origin", lambda websocket: EXTENSION)
    monkeypatch.setattr(routes, "create_pairing_channel_responder", recorded)
    monkeypatch.setattr(service, "abort", slow_abort)
    peer = SilentPeer()
    task = asyncio.create_task(routes.companion_pairing_socket(peer))
    try:
        await asyncio.wait_for(peer.answered.wait(), TEST_WAIT_SECONDS)
        assert not channels[0].closed()
        task.cancel()
        assert await asyncio.to_thread(entered.wait, TEST_WAIT_SECONDS)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert channels[0].closed()
    finally:
        release.set()
    assert await asyncio.to_thread(service.aborted.wait, TEST_WAIT_SECONDS)


async def test_a_channel_that_opens_after_a_cancel_is_closed(application, monkeypatch):
    _, service = application
    create = routes.create_pairing_channel_responder
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    channels = []

    def delayed(*keys):
        entered.set()
        release.wait(TEST_WAIT_SECONDS)
        channels.append(create(*keys))
        returned.set()
        return channels[-1]

    monkeypatch.setattr(routes, "_socket_origin", lambda websocket: EXTENSION)
    monkeypatch.setattr(routes, "create_pairing_channel_responder", delayed)
    task = asyncio.create_task(routes.companion_pairing_socket(SilentPeer()))
    try:
        assert await asyncio.to_thread(entered.wait, TEST_WAIT_SECONDS)
        task.cancel()
        await task
        assert service.aborted.is_set()
    finally:
        release.set()
    assert await asyncio.to_thread(returned.wait, TEST_WAIT_SECONDS)
    async with asyncio.timeout(TEST_WAIT_SECONDS):
        while not channels[0].closed():
            await asyncio.sleep(0.005)


def test_confirm_forwards_a_browser_verified_code_without_adapter_notices(
    application, monkeypatch
):
    app, service = application
    notices = []
    monkeypatch.setattr(routes, "transport_manager", SimpleNamespace(
        notify_companion_changed=lambda account, **options: notices.append((account, options))))
    with client_for(app) as client:
        opened = client.post(
            "/api/v1/companion/pairings",
            json={"creator_account_id": "account"},
            headers=http_headers(),
        )
        confirmed = client.post(
            f"/api/v1/companion/pairings/{PAIRING_ID}/confirm",
            json={"version": 3, "agent_comparison_code": "042917"},
            headers=http_headers(),
        )
    assert opened.status_code == 201
    assert confirmed.status_code == 200
    assert service.calls[-1] == ("confirm", POLICY, PAIRING_ID, 3, "042917")
    assert notices == []


@pytest.mark.parametrize(
    ("suffix", "body"),
    [
        ("confirm", {"version": 3, "agent_comparison_code": "12345"}),
        ("confirm", {"version": 3, "agent_comparison_code": 123456}),
        ("confirm", {"version": 3, "agent_comparison_code": "12a456"}),
        ("cancel", {"version": 3, "agent_comparison_code": "123456"}),
        ("confirm", {"agent_comparison_code": "123456"}),
    ],
    ids=["short", "number", "letters", "not-confirm", "no-version"],
)
def test_browser_verified_code_is_strict(application, suffix, body):
    app, service = application
    with client_for(app) as client:
        response = client.post(
            f"/api/v1/companion/pairings/{PAIRING_ID}/{suffix}",
            json=body,
            headers=http_headers(),
        )
    assert response.status_code == 400
    assert service.calls == []


def test_revocation_reports_starting_until_bridge_is_ready(application, monkeypatch):
    from app.bootstrap import _TransportReference, bridge_store

    app, service = application
    monkeypatch.setattr(bridge_store, "value", None)
    monkeypatch.setattr(bridge_store, "failed", False)
    monkeypatch.setattr(routes, "transport_manager", _TransportReference())
    monkeypatch.setattr(service, "revoke", lambda *args: service.calls.append(args), raising=False)
    with client_for(app) as client:
        response = client.post(
            f"/api/v1/companion/pins/{PAIRING_ID}/revoke",
            json={"version": 4},
            headers=http_headers(),
        )
    assert response.status_code == 503
    assert response.json() == {"detail": "starting"}
    assert response.headers["cache-control"] == "no-store"
    assert service.calls == []


def test_revocation_notifies_the_pin_sessions_before_it_commits(application, monkeypatch):
    app, service = application
    order = []

    async def notify(account, action, **options):
        order.append(("notice", account, action, options))
        return 1

    def revoke(policy, pairing_id, version):
        order.append(("revoke", pairing_id, version))
        return {**service.public(), "state": "revoked"}

    monkeypatch.setattr(routes.transport_manager, "send_browser_control", notify)
    monkeypatch.setattr(service, "revoke", revoke, raising=False)
    with client_for(app) as client:
        response = client.post(
            f"/api/v1/companion/pins/{PAIRING_ID}/revoke",
            json={"version": 4},
            headers=http_headers(),
        )
    assert response.status_code == 200
    assert order == [
        ("notice", "account", "companion.revoked", {"pairing_id": PAIRING_ID}),
        ("revoke", PAIRING_ID, 4),
    ]

def test_current_window_read_uses_the_same_session_policy(application):
    app, service = application
    with client_for(app) as client:
        response = client.get("/api/v1/companion/pairings/current")
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert service.calls == [("status", POLICY, None)]
