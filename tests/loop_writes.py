"""Fails a test in which the program starts a change of a store on the event loop.

The change holds its thread until it commits. On the event loop, every other request, frame and timer waits with it.
A change belongs in a thread: `CanonicalSQLite.writer` runs those of the message store in their order.
"""

from __future__ import annotations

import asyncio
import sys
from inspect import CO_ASYNC_GENERATOR, CO_COROUTINE
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

# The functions that still do it, by the reason why each group can. Take out a name when its change moves to a thread.
REMAINING = {
    "It runs before the program answers its first request.": {
        "app/main.py:_start_durable_history.<locals>.open_inbox",
        "app/main.py:startup_event",
        "app/transport/manager.py:InMemoryTransportManager.start",
    },
    "Its read stores the settings that an account starts with, once for each account.": {
        "app/transport/manager.py:InMemoryTransportManager._send_pairing_head",
        "app/transport/manager.py:InMemoryTransportManager.broadcast_agent_state",
        "app/transport/manager.py:InMemoryTransportManager.watch_startup.<locals>.publish",
    },
    "Nothing in the program calls it.": {
        "app/services/command_execution.py:CommandService.issue",
    },
    "It is a short step of a sign-in, a pairing or a set-up, in a store that no ordinary removal holds.": {
        "app/api/endpoints/saved_data.py:finish",
        "app/api/endpoints/webauthn.py:finish_login",
        "app/api/endpoints/webauthn.py:finish_registration",
        "app/onboarding/authentication.py:DesktopAuthentication._read",
        "app/onboarding/authentication.py:DesktopAuthentication._recover_closed",
        "app/onboarding/authentication.py:DesktopAuthentication.execute",
        "app/onboarding/authentication.py:DesktopAuthentication.retire_for_browser_recheck",
        "app/onboarding/browser_routes.py:browser_router.<locals>.closed",
        "app/onboarding/browser_routes.py:browser_router.<locals>.observe",
        "app/onboarding/browser_routes.py:browser_router.<locals>.open_task",
        "app/onboarding/ceremonies.py:BrowserCeremonies._read",
        "app/onboarding/companion.py:companion_task_router.<locals>.send",
        "app/onboarding/coordinator.py:DesktopOnboardingCoordinator._run",
        "app/onboarding/coordinator.py:DesktopOnboardingCoordinator._watch",
        "app/onboarding/decisions.py:DesktopDecisions.execute",
        "app/onboarding/decisions.py:DesktopDecisions.refresh",
        "app/onboarding/pairing.py:DesktopPairing.compare",
        "app/onboarding/pairing.py:DesktopPairing.execute",
        "app/onboarding/runtime.py:RuntimeSetupOwner.execute",
        "app/provisioning/desktop_onboarding.py:ProvisioningSetupOwner._connect",
        "app/provisioning/desktop_onboarding.py:ProvisioningSetupOwner._prepare_browser_recheck",
        "app/provisioning/desktop_onboarding.py:ProvisioningSetupOwner._terminal_initial_read",
        "app/provisioning/desktop_onboarding.py:ProvisioningSetupOwner.execute",
        "app/provisioning/initial_handoff.py:InitialInstallationEnrollment._prepare",
        "app/provisioning/initial_handoff.py:InitialInstallationEnrollment._recover",
        "app/provisioning/initial_handoff.py:InitialInstallationEnrollment._run",
        "app/provisioning/initial_handoff.py:InitialInstallationEnrollment.read_browser_entry",
        "app/provisioning/installation_continuation.py:RegisteredInstallationContinuation._binding",
        "app/provisioning/installation_continuation.py:RegisteredInstallationContinuation._observe",
        "app/provisioning/installation_continuation.py:RegisteredInstallationContinuation._read",
        "app/provisioning/installation_continuation.py:RegisteredInstallationContinuation.prepare",
        "app/provisioning/receiving.py:install_receiving.<locals>.prepare_entry",
        "app/provisioning/setup_transfer.py:DesktopSetupTransfer.prepare",
        "app/provisioning/setup_transfer.py:DesktopSetupTransfer.prepare_attachment",
        "app/provisioning/setup_transfer.py:DesktopSetupTransfer.stage",
        "app/provisioning/setup_transfer.py:install_routes.<locals>.continue_setup",
        "app/provisioning/setup_transfer.py:install_routes.<locals>.prepare",
        "app/provisioning/setup_transfer.py:install_routes.<locals>.sign",
    },
}
_LISTED = frozenset().union(*REMAINING.values())
_seen: dict[str, str] = {}


def _step(frame):
    try:
        path = Path(frame.f_code.co_filename).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return None
    return f"{path}:{frame.f_code.co_qualname}"


def _note(connection):
    """Remember the coroutine that starts the change, or the function that the loop has called."""
    if asyncio._get_running_loop() is None:
        return
    steps, frame, step = [], sys._getframe(2), None
    while frame is not None and frame.f_code is not asyncio.Handle._run.__code__:
        step = _step(frame) or step
        if step and step not in steps:
            steps.append(step)
        if frame.f_code.co_flags & (CO_COROUTINE | CO_ASYNC_GENERATOR):
            break
        frame = frame.f_back
    if step is not None and step.startswith("app/") and step not in _LISTED:
        store = Path(str(connection._tracked_path)).name
        _seen.setdefault(step, f"{step} changes {store} on the event loop:\n  " + "\n  ".join(reversed(steps)))


def install():
    from app.persistence.database import _TrackedConnection as tracked

    if "execute" in vars(tracked):
        return
    execute = tracked.execute

    def noted(self, sql, *parameters):
        if sql.startswith("BEGIN IMMEDIATE"):
            _note(self)
        return execute(self, sql, *parameters)

    tracked.execute = noted


def take():
    """Return what was seen since the last call."""
    found = "\n".join(_seen.values())
    _seen.clear()
    return found
