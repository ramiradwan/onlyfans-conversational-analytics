"""Composition and readiness for the canonical and bridge stores."""

from __future__ import annotations

from functools import lru_cache
from typing import Callable, Literal

from app.core.config import settings


StartupStoreState = Literal["starting", "ready", "unavailable"]


class StoreUnavailable(RuntimeError):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class StartupStore:
    def __init__(self, failure_detail: str):
        self.failure_detail = failure_detail
        self.value = None
        self.failed = False
        self.storage_state: Callable[[], StartupStoreState] | None = None
        self.account_fenced: Callable[[str], bool] | None = None

    def readiness(self, account: str | None = None) -> StartupStoreState:
        if self.failed:
            return "unavailable"
        state = self.storage_state() if self.storage_state is not None else "ready"
        if self.value is None:
            return "unavailable" if state == "unavailable" else "starting"
        if state == "ready" and account is not None and self.account_fenced is not None and self.account_fenced(account):
            return "starting"
        return state

    def require(self, account: str | None = None):
        state = self.readiness(account)
        if state != "ready":
            raise StoreUnavailable(self.failure_detail if state == "unavailable" else "starting")
        return self.value


canonical_store = StartupStore("storage_unavailable")
bridge_store = StartupStore("projection_unavailable")
analytics_source = StartupStore("analytics_projection_storage_unavailable")


def new_transport(repositories):
    from app.provisioning.progress_reporting import configured_runtime_onboarding_progress
    from app.transport.account_bound_manager import AccountBoundTransportManager

    return AccountBoundTransportManager(
        repositories, onboarding_progress=configured_runtime_onboarding_progress(),
    )


@lru_cache(maxsize=1)
def _analytic_history(history):
    from app.analytics.canonical_source import HistoryAnalyticsSource

    return HistoryAnalyticsSource(history)


def history_source():
    return _analytic_history(canonical_store.require())


class _TransportReference:
    browser_task_advertised = None

    @property
    def history(self):
        return canonical_store.require()

    @property
    def canonical_database(self):
        return self.history.database

    @property
    def bridges(self):
        manager = bridge_store.value
        return manager.bridges if manager is not None else {}

    def notify_companion_changed(self, account_id: str, *, delay_seconds: float = 0.0) -> None:
        manager = bridge_store.value
        if manager is not None:
            manager.notify_companion_changed(account_id, delay_seconds=delay_seconds)

    def __getattr__(self, name):
        return getattr(bridge_store.require(), name)


if settings.canonical_persistence_backend == "memory":
    from app.persistence.factory import create_canonical_repositories

    repositories = create_canonical_repositories()
    transport_manager = new_transport(repositories)
    canonical_store.value = repositories.history
    bridge_store.value = transport_manager
    analytics_source.value = repositories.history
else:
    transport_manager = _TransportReference()
