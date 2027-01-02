"""Packaged process entry point with configuration-free boot dispatch."""

from __future__ import annotations

import gc
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Sequence

from app.core import failure_report
from app.core.customer_release import (
    load_customer_release_config,
    resolve_hosted_api_origin,
)
from app.core.runtime_paths import runtime_configuration_file
from app.core.server_loop import uvicorn_loop


PROVISIONING_HANDOFF_ENVIRONMENT_VARIABLE = "LOCAL_PROVISIONING_HANDOFF_TOKEN"
PROVISIONING_EXTENSION_ID_ENVIRONMENT_VARIABLE = "LOCAL_PROVISIONING_EXTENSION_ID"
SQLCIPHER_RUNTIME_REPORT_PATH_ENVIRONMENT_VARIABLE = "BRAIN_SQLCIPHER_RUNTIME_REPORT_PATH"
COMPANION_RUNTIME_REPORT_PATH_ENVIRONMENT_VARIABLE = "BRAIN_COMPANION_RUNTIME_REPORT_PATH"

RUNNING_APPLICATION_MUTEX_NAME = "OnlyFansConversationalAnalyticsBrain"

_running_application_mutex: int | None = None


def hold_running_application_mutex() -> bool:
    """Publish the mutex that tells the installer this application is running."""
    global _running_application_mutex
    if sys.platform != "win32":
        return False
    if _running_application_mutex is not None:
        return True
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel.CreateMutexW
    create_mutex.argtypes = (wintypes.LPCVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    handle = create_mutex(None, False, RUNNING_APPLICATION_MUTEX_NAME)
    if not handle:
        return False
    # Bridge holds this same installer signal across backend restarts. Its
    # existence cannot identify a competing writer; the root lease does that.
    _running_application_mutex = handle
    return True


def select_brain_application(
    data_directory: str | Path | None = None,
    *,
    provisioning_completion_exit: Callable[[], None] | None = None,
):
    """Select the boot mode using only the runtime configuration file's presence."""
    if runtime_configuration_file(data_directory).exists():
        # What the import creates stays for the life of the process. Collections
        # would only scan it, while it loads and again after the start.
        collecting = gc.isenabled()
        gc.disable()
        try:
            from app.main import app

            gc.freeze()
        finally:
            if collecting:
                gc.enable()
        return app
    from app.provisioning.app import create_provisioning_app
    from app.provisioning.claim_submission import hosted_transport, installation_proof_authority
    from app.security.grant_refresh import configured_grant_refresh
    from app.provisioning.completion import (
        durable_authentication_store,
        durable_completion_reader,
        durable_finalize_action,
    )

    open_store = durable_authentication_store(data_directory)
    customer_release = load_customer_release_config()
    handoff_token = os.environ.get(PROVISIONING_HANDOFF_ENVIRONMENT_VARIABLE)
    hosted_origin = resolve_hosted_api_origin(customer_release)
    grant_refresh = configured_grant_refresh(
        open_store,
        hosted_origin=hosted_origin,
        transport_factory=hosted_transport,
        proof_authority_factory=installation_proof_authority,
    )
    store = open_store()
    completion_ready = durable_completion_reader(open_store, data_directory=data_directory)
    finalize_action = durable_finalize_action(open_store,
        extension_id=os.environ.get(PROVISIONING_EXTENSION_ID_ENVIRONMENT_VARIABLE, ""),
        data_directory=data_directory, grant_refresh=grant_refresh)
    async def shutdown():
        await grant_refresh.stop()
    application = create_provisioning_app(completion_exit=provisioning_completion_exit, shutdown_action=shutdown)
    if handoff_token is not None:
        from app.onboarding.composition import attach_desktop_setup, build_desktop_setup

        core = build_desktop_setup(store=store, stage="setup",
            extension_id=os.environ.get(PROVISIONING_EXTENSION_ID_ENVIRONMENT_VARIABLE),
            hosted_origin=hosted_origin, authentication_providers=customer_release.authentication_providers,
            finalize=finalize_action, completion_ready=completion_ready,
            completed=application.state.request_setup_completion, account_passkey_release=customer_release.account_passkey)
        coordinator = attach_desktop_setup(application, core=core, launcher_token=handoff_token)
        if core.recovery.initial is not None and customer_release.setup_transfer_receiver_url:
            from app.provisioning.receiving import install_receiving
            from app.provisioning.setup_transfer import DesktopSetupTransfer
            install_receiving(application, coordinator, DesktopSetupTransfer(core.recovery.initial, hosted_setup_url=customer_release.setup_transfer_receiver_url))
    return application


def supervised_server(configuration, application):
    """End presentation responses before Uvicorn drains owned application work."""
    import uvicorn

    class OwnedServer(uvicorn.Server):
        async def shutdown(self, sockets=None):
            coordinator = getattr(application.state, "desktop_coordinator", None)
            if coordinator is not None:
                coordinator.begin_shutdown()
            streams = getattr(application.state, "webauthn_access_streams", None)
            if streams is not None:
                streams.close()
            await super().shutdown(sockets=sockets)

    return OwnedServer(configuration)


class ObservedApplication:
    """Observe ASGI lifecycle completion without changing domain shutdown owners."""

    def __init__(self, application, status, stopped):
        self.application, self.status, self.stopped = application, status, stopped
        self.drained = False

    async def __call__(self, scope, receive, send):
        async def observed_send(message):
            if message["type"] == "lifespan.startup.complete":
                self.status.emit("ready-to-check-listener")
                if self.stopped.is_set():
                    await send({"type": "lifespan.startup.failed", "message": "startup_cancelled"})
                    return
            await send(message)
            if message["type"] == "lifespan.shutdown.complete":
                self.drained = getattr(self.application.state, "runtime_shutdown_drained", False) is True
            elif message["type"] == "lifespan.shutdown.failed":
                self.drained = False
        try:
            await self.application(scope, receive, observed_send if scope["type"] == "lifespan" else send)
        except BaseException as error:
            self.drained = False
            if scope["type"] == "lifespan" and isinstance(error, Exception) and not self.stopped.is_set():
                failure_report.end("start", "program_failed", error)
            raise


@contextmanager
def reporting_its_end():
    """Name the failure that ends the program before it can serve."""
    from app.core.startup_maintenance import StartupRefused
    try:
        yield
    except StartupRefused as refused:
        failure_report.end("start", str(refused), refused.__context__ or refused, needs=refused.needs)
        raise
    except Exception as error:
        failure_report.end("start", "program_failed", error)
        raise


def run_brain() -> int:
    """Run exactly one fixed-origin ASGI worker for the selected boot mode."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from app.core.process_lifetime import parent_lifetime
    from app.core.bootstrap_status import bootstrap_status
    from app.persistence.migrations import startup_migration_supervision
    from app.core.startup_maintenance import (
        acquire_runtime_ownership, admit_retained_schemas, inspect_retained_state, StartupRefused,
    )

    stopped = threading.Event()
    server: uvicorn.Server | None = None
    observed_application = None
    transition = None

    def request_exit() -> None:
        stopped.set()
        if server is not None:
            server.should_exit = True

    def complete_setup() -> None:
        if transition is None or not transition.request():
            request_exit()
    # Observe the parent before root inspection or a migrating constructor.
    with parent_lifetime(request_exit, drained=lambda: observed_application is not None and observed_application.drained), bootstrap_status(stopped) as status, failure_report.connected(status.failure, request_exit), startup_migration_supervision(status.cancelled), reporting_its_end():
        if stopped.is_set():
            return 1
        state = acquire_runtime_ownership()
        if stopped.is_set():
            return 1
        from app.onboarding import timing
        timing.record_to(state.root)
        failure_report.recorded_in(state.root)
        history_checks = {}
        try:
            admit_retained_schemas(state, should_cancel=status.cancelled, on_phase=status.maintenance_phase,
                                   deferred_checks=history_checks)
        except StartupRefused:
            if stopped.is_set():
                return 1
            raise
        if stopped.is_set():
            return 1
        import uvicorn
        status.emit("validating")
        # The supervisor still bounds validating to 300 s and all startup to 900 s.
        with status.heartbeats(), ThreadPoolExecutor(max_workers=3) as inspections:
            def start_checks(checks):
                for check in checks.values():
                    check.start(inspections)
                # Retire the workers after this batch. Context exit still drains on failure.
                inspections.shutdown(wait=False)

            if history_checks:
                start_checks(history_checks)
            application = select_brain_application(provisioning_completion_exit=complete_setup)
            if history_checks:
                application.state.retained_history_checks = history_checks
            if stopped.is_set():
                return 1

            core = getattr(application.state, "desktop_setup_core", None)
            if state.mode != "configured" and core is not None and core.account_passkeys is not None:
                import asyncio
                from app.packaged_transition import SetupRuntimeTransition

                async def load_runtime():
                    checks = {}

                    def validate():
                        configured = inspect_retained_state(state.root)
                        if configured.mode != "configured":
                            raise StartupRefused("retained_configuration_missing")
                        admit_retained_schemas(configured, should_cancel=stopped.is_set, deferred_checks=checks)
                        if stopped.is_set():
                            raise StartupRefused("startup_cancelled")
                    await asyncio.to_thread(validate)
                    if checks:
                        start_checks(checks)
                    application = select_brain_application()
                    if checks:
                        application.state.retained_history_checks = checks
                    return application

                transition = SetupRuntimeTransition(application,
                    load_runtime=load_runtime, exit_for_restart=request_exit)
            served = application if transition is None else transition
            observed_application = ObservedApplication(served, status, stopped)

            # A windowed executable can have no console streams. Its launcher
            # receives startup and shutdown observations on the status pipe.
            log_config = (
                uvicorn.config.LOGGING_CONFIG if sys.stdout is not None and sys.stderr is not None else None
            )
            configuration = uvicorn.Config(
                observed_application, host="127.0.0.1", port=17871, workers=1, access_log=False, lifespan="on",
                ws_max_size=36_864, ws_max_queue=8, ws_per_message_deflate=False,
                loop=uvicorn_loop(), log_config=log_config,
            )
            server = supervised_server(configuration, served)
            if stopped.is_set():
                server.should_exit = True
            if state.mode != "configured":
                # A setup has no saved messages to open.
                failure_report.opened()
            server.run()
            if observed_application.drained:
                from app.persistence.upgrade_lifecycle import record_normal_close
                try:
                    record_normal_close(state.root)
                except Exception:
                    # Without a record the next start runs the whole-file checks.
                    pass
            if status.phase == "ready-to-check-listener":
                status.shutdown_complete(observed_application.drained)
        if failure_report.ending():
            return 78
    return 75 if (state.mode != "configured" and application.state.completion_requested
                  and (transition is None or not transition.configured)) else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Start only an internal Brain process or runtime probe."""
    arguments = tuple(sys.argv[1:] if argv is None else argv)
    if arguments == ("--companion-runtime-report",):
        import json
        from app.security.companion_noise import qualification_report

        rendered_report = json.dumps(qualification_report(), sort_keys=True)
        report_path = os.environ.get(COMPANION_RUNTIME_REPORT_PATH_ENVIRONMENT_VARIABLE)
        if report_path:
            Path(report_path).write_text(rendered_report + "\n", encoding="utf-8")
        if sys.stdout is not None:
            print(rendered_report)
        return 0
    if arguments == ("--sqlcipher-runtime-report",):
        import json
        from app.persistence.sqlcipher_runtime import qualification_report

        rendered_report = json.dumps(qualification_report(), sort_keys=True)
        report_path = os.environ.get(SQLCIPHER_RUNTIME_REPORT_PATH_ENVIRONMENT_VARIABLE)
        if report_path:
            Path(report_path).write_text(rendered_report + "\n", encoding="utf-8")
        print(rendered_report)
        return 0
    published = hold_running_application_mutex()
    if arguments == ("--brain",):
        if sys.platform == "win32" and not published:
            return 78
        # The status pipe already reports why the program ends. Any failure must
        # terminate a windowed frozen process, rather than enter PyInstaller's
        # unhandled-exception dialog.
        try:
            from app.core.startup_maintenance import StartupRefused
            try:
                return run_brain()
            except StartupRefused as error:
                if sys.stderr is not None:
                    import re
                    reason = str(error)
                    print(reason if re.fullmatch(r"[a-z][a-z_]{0,95}", reason) else "startup_refused", file=sys.stderr)
                return 78
        except Exception:
            if sys.stderr is not None:
                import traceback
                traceback.print_exc()
            return 1
    raise SystemExit("Open Conversation Analytics using Bridge.exe. Brain.exe is an internal service.")


if __name__ == "__main__":
    raise SystemExit(main())
