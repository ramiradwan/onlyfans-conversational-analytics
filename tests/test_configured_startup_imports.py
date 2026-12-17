import os
import asyncio
from pathlib import Path
import subprocess
import sys

import pytest

pytestmark = pytest.mark.ci_tier("integration")


@pytest.mark.asyncio
async def test_durable_shell_does_not_wait_for_signing_configuration(monkeypatch):
    from starlette.datastructures import State

    from app import main
    from app.services import signing_parameters

    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked_signing(_factory):
        entered.set()
        await release.wait()

    async def idle(*args):
        pass

    monkeypatch.setattr(main.settings, "canonical_persistence_backend", "sqlite")
    monkeypatch.setattr(main, "activate_runtime", lambda: None)
    monkeypatch.setattr(main, "start_grant_refresh", lambda: None)
    monkeypatch.setattr(main.broadcast, "connect", idle)
    monkeypatch.setattr(main, "_start_durable_history", idle)
    monkeypatch.setattr(signing_parameters, "start_signing_parameters", blocked_signing)
    for name in ("canonical_store", "bridge_store", "analytics_source"):
        monkeypatch.setattr(main, name, type(getattr(main, name))("fixture"))
    monkeypatch.setattr(main.app, "state", State())

    startup = asyncio.create_task(main.startup_event())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert startup.done()
        assert not main.app.state.signing_parameters_startup.done()
    finally:
        release.set()
        await startup
        if main.app.state.signing_parameters_startup is not None:
            await main.app.state.signing_parameters_startup


def test_configured_application_defers_optional_analysis_services():
    program = """
import sys
from app.main import app

paths = app.openapi()['paths']
assert '/api/v1/startup/readiness' in paths
assert '/api/v1/nlp/dependencies' in paths
assert '/api/v1/nlp/execution' in paths
assert '/api/v1/nlp/previews' in paths
assert '/api/v1/nlp/text-analysis-acquisition/{kind}' in paths
optional_services = {
    'app.services.nlp_dependencies',
    'app.services.text_analysis_execution',
    'app.services.text_analysis_preview',
    'app.services.text_analysis_native_acquisition',
}
assert not (loaded := optional_services.intersection(sys.modules)), sorted(loaded)
"""
    result = subprocess.run(
        [sys.executable, "-c", program],
        cwd=Path(__file__).resolve().parents[1],
        env=dict(os.environ, CANONICAL_PERSISTENCE_BACKEND="sqlite"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_wiring_retention_does_not_import_analytics_runtime():
    program = """
import asyncio
import sys
from types import SimpleNamespace

from app.bootstrap import canonical_store
from app.services.retention_maintenance import start_default_retention_maintenance, shutdown_default_retention_maintenance

async def check():
    canonical_store.value = SimpleNamespace(database=object())
    try:
        await start_default_retention_maintenance(
            initial_sweep_applied=True,
            startup_cancel=lambda: False,
            deletion_ready=lambda: False,
        )
        assert 'app.analytics.runtime' not in sys.modules
    finally:
        assert await shutdown_default_retention_maintenance()

asyncio.run(check())
"""
    result = subprocess.run(
        [sys.executable, "-c", program],
        cwd=Path(__file__).resolve().parents[1],
        env=dict(os.environ, CANONICAL_PERSISTENCE_BACKEND="sqlite"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
