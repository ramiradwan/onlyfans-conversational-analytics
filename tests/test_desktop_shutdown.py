"""Real HTTP event streams must finish before the owned application drains."""
import asyncio
from contextlib import asynccontextmanager
import json
import socket
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
import uvicorn
import websockets

from app.onboarding.admission_routes import COOKIE_NAMES, CSRF, GENERATION, ORIGIN, csrf_token
from app.onboarding.coordinator import CommandRefused
from app.onboarding.routes import desktop_router
from app.provisioning.events import events
from app.packaged_entry import supervised_server, ObservedApplication
from app.packaged_transition import SetupRuntimeTransition
from app.core.bootstrap_status import BootstrapStatus
from test_desktop_coordinator import command, setup as coordinator_setup

from tests.test_websocket_transport import fixture
from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat, pytest.mark.serial]


@pytest.mark.asyncio
async def test_account_passkey_setup_drains_before_configured_routes_on_same_listener():
    order = []
    draining = asyncio.Event()
    release = asyncio.Event()
    setup_closed = asyncio.Event()
    access = object()
    restart = Mock()
    stage = Mock(side_effect=lambda _: order.append("access-staged"))
    continue_presentation = Mock(side_effect=lambda *_: order.append("presentation-continued"))

    @asynccontextmanager
    async def setup_lifecycle(application):
        yield
        assert setup_closed.is_set()
        order.append("setup-drained")

    setup = FastAPI(lifespan=setup_lifecycle)
    setup.state.desktop_setup_core = SimpleNamespace(account_passkeys=SimpleNamespace(
        take_initial_access=Mock(return_value=(SimpleNamespace(identifier="fixture", generation="generation"), access)),
    ))
    setup.state.desktop_admissions = SimpleNamespace(continue_in_runtime=continue_presentation)
    setup.state.desktop_coordinator = SimpleNamespace(begin_shutdown=draining.set)

    @setup.get("/state")
    async def hold_setup():
        try:
            await draining.wait()
            await release.wait()
            return {"mode": "setup"}
        finally:
            setup_closed.set()

    @asynccontextmanager
    async def runtime_lifecycle(application):
        order.append("runtime-started")
        yield
        order.append("runtime-drained")

    runtime = FastAPI(lifespan=runtime_lifecycle)
    runtime.state.account_passkey_authority = SimpleNamespace(stage_initial=stage)

    @runtime.get("/state")
    async def read_runtime():
        return {"mode": "runtime"}

    async def load_runtime():
        assert order == ["setup-drained"]
        return runtime

    transition = SetupRuntimeTransition(setup, load_runtime=load_runtime, exit_for_restart=restart)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.setblocking(False)
    port = listener.getsockname()[1]
    server = supervised_server(uvicorn.Config(
        transition, host="127.0.0.1", port=port, lifespan="on", log_level="critical",
    ), transition)
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5), httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", trust_env=False,
        ) as client:
            while not server.started:
                await asyncio.sleep(.01)
            hold = asyncio.create_task(client.get("/state"))
            while transition._idle.is_set():
                await asyncio.sleep(.01)
            assert transition.request()
            await draining.wait()
            assert (await client.get("/state")).status_code == 503
            assert not order
            release.set()
            assert (await hold).json() == {"mode": "setup"}
            while not transition.configured and not restart.called:
                await asyncio.sleep(.01)
            restart.assert_not_called()
            assert (await client.get("/state")).json() == {"mode": "runtime"}
            assert order == ["setup-drained", "runtime-started", "presentation-continued", "access-staged"]
            stage.assert_called_once_with(access)
            continue_presentation.assert_called_once_with("fixture", "generation")
    finally:
        release.set()
        server.should_exit = True
        await asyncio.wait_for(serving, 5)
        listener.close()
    assert order[-1] == "runtime-drained"


@pytest.mark.asyncio
@pytest.mark.parametrize("held_stream", [False, True])
async def test_real_server_closes_presentation_before_draining_accepted_work(tmp_path, auth_schema, held_stream):
    coordinator, owner, session, _ = coordinator_setup.__wrapped__(tmp_path, auth_schema)
    owner.release = asyncio.Event()
    accepted = await coordinator.command(session, command(coordinator.read(session)))
    await asyncio.wait_for(owner.started.wait(), TEST_WAIT_SECONDS)
    draining = asyncio.Event()
    listeners_before = len(events._listeners)

    @asynccontextmanager
    async def lifecycle(application):
        application.state.runtime_shutdown_drained = False
        coordinator.start()
        try:
            yield
        finally:
            draining.set()
            await coordinator.stop()
            application.state.runtime_shutdown_drained = True

    application = FastAPI(lifespan=lifecycle)
    application.state.desktop_coordinator = coordinator
    application.include_router(desktop_router(coordinator))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.setblocking(False)
    port = listener.getsockname()[1]
    status = BootstrapStatus(None, threading.Event())
    status.emit("starting")
    observed = ObservedApplication(application, status, threading.Event())
    configuration = uvicorn.Config(observed, host="127.0.0.1", port=port,
                                   access_log=False, log_level="critical", lifespan="on")
    server = supervised_server(configuration, application)
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False,
        headers={"Host": "bridge.localhost:17871", "Origin": ORIGIN,
                 GENERATION: session.generation, CSRF: csrf_token(session.identifier),
                 "Cookie": COOKIE_NAMES["desktop"] + "=" + session.identifier})
    response = None
    try:
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            while not server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(.01)
        if held_stream:
            response = await client.send(client.build_request("GET", "/api/v1/desktop/setup/events"), stream=True)
            assert response.status_code == 200
            lines = response.aiter_lines()
            assert await asyncio.wait_for(anext(lines), TEST_WAIT_SECONDS) == "event: setup-frame.v1"
        server.should_exit = True
        # The open response must not prevent lifespan cleanup from beginning.
        # A held setup stream can also notice shutdown at its 15-second repair.
        await asyncio.wait_for(draining.wait(), 5 if held_stream else TEST_WAIT_SECONDS)
        assert not serving.done(), "accepted owner work was abandoned"
        assert not observed.drained, "drain was acknowledged before accepted work finished"
        with pytest.raises(CommandRefused, match="refused"):
            await coordinator.command(session, command(coordinator.read(session)))
        owner.release.set()
        await asyncio.wait_for(serving, TEST_WAIT_SECONDS)
        assert observed.drained
        assert coordinator.receipt(session, accepted["operation_id"])["state"] == owner.result.state
        if response is not None:
            async def remaining_frames():
                async for _ in lines:
                    pass
            await asyncio.wait_for(remaining_frames(), TEST_WAIT_SECONDS)
        assert len(events._listeners) == listeners_before
    finally:
        owner.release.set()
        if response is not None:
            await response.aclose()
        await client.aclose()
        server.should_exit = True
        server.force_exit = True  # Failure cleanup for this owned test only.
        await asyncio.wait_for(serving, TEST_WAIT_SECONDS)
        await coordinator.stop()
        listener.close()


@pytest.mark.asyncio
async def test_a_server_that_stops_ends_the_connection_of_every_page():
    from app import main
    from app.bootstrap import bridge_store, transport_manager

    transport_manager.reset()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = supervised_server(uvicorn.Config(
        main.app, access_log=False, log_level="critical", lifespan="on"), SimpleNamespace(state=SimpleNamespace()))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    bridge_store.storage_state = lambda: "ready"
    pages = []
    try:
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            while not server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(.01)
            for _ in range(3):
                pages.append(await websockets.connect(f"ws://127.0.0.1:{port}/ws/bridge", proxy=None))
                await pages[-1].send(json.dumps(fixture("bridge.hello")))
                while json.loads(await pages[-1].recv())["type"] != "companion.state":
                    pass
            assert len(transport_manager.bridges) == 3
            server.should_exit = True
            for page in pages:
                with pytest.raises(websockets.ConnectionClosed):
                    while True:
                        await page.recv()
            await serving
        # The page empties itself at this code, which only the server sends.
        assert [page.close_code for page in pages] == [1012] * 3
        assert not transport_manager.bridges
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, TEST_WAIT_SECONDS)
        bridge_store.storage_state = None
        transport_manager.reset()
        listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["owner_not_drained", "shutdown_handler_failed"])
async def test_real_lifespan_never_confirms_failed_owner_shutdown(failure):
    @asynccontextmanager
    async def lifecycle(application):
        application.state.runtime_shutdown_drained = False
        yield
        if failure == "shutdown_handler_failed":
            application.state.runtime_shutdown_drained = True
            raise RuntimeError("synthetic owned shutdown failure")
    application = FastAPI(lifespan=lifecycle)
    status = BootstrapStatus(None, threading.Event())
    status.emit("starting")
    observed = ObservedApplication(application, status, threading.Event())
    configuration = uvicorn.Config(observed, host="127.0.0.1", port=0,
        access_log=False, log_level="critical", lifespan="on")
    server = supervised_server(configuration, application)
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            while not server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(.01)
        server.should_exit = True
        await asyncio.wait_for(serving, TEST_WAIT_SECONDS)
        assert not observed.drained
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, TEST_WAIT_SECONDS)
