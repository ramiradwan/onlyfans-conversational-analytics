"""Narrow ownership and lifecycle checks for the explicit analytics runtime."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

import app.main as main_module
from app.analytics import runtime as analytics_runtime

pytestmark = [pytest.mark.ci_tier('fast')]


class _EmptyCanonicalSource:
    """Sufficient explicit source for registry-only lifecycle coverage."""

    history = main_module.history_source.history

    def account_exists(self, creator_account_id: str) -> bool:
        return False

    def account_revisions(self) -> list[tuple[str, int]]:
        return []

    def account_read_model(self, creator_account_id: str):
        raise AssertionError("registry setup must not read canonical state")


def test_bootstrap_injects_navigation_without_source_reads_or_findings_runtime() -> None:
    from app.analytics.nlp_navigation import NavigationRegistry
    from tests.test_nlp_navigation import declaration

    source = _EmptyCanonicalSource()
    registry = NavigationRegistry((declaration(),))
    try:
        first = analytics_runtime.configure_default_analytics_runtime(
            source, backend='memory', findings_navigation=registry)
        assert first.questions.findings_navigation is registry
        assert first.findings is None
        assert analytics_runtime.configure_default_analytics_runtime(
            source, backend='memory', findings_navigation=registry) is first
        replacement = analytics_runtime.configure_default_analytics_runtime(source, backend='memory')
        assert first.questions.closed
        assert replacement.questions.findings_navigation != registry
        assert replacement.findings is None
        with pytest.raises(ValueError, match='findings_navigation_invalid'):
            analytics_runtime.configure_default_analytics_runtime(
                source, backend='memory', findings_navigation=object())
    finally:
        analytics_runtime.reset_analytics_runtimes()
        main_module.configure_analytics_runtime()


def test_reconfiguring_bootstrap_source_closes_and_unregisters_previous_runtime() -> None:
    first_source = _EmptyCanonicalSource()
    second_source = _EmptyCanonicalSource()
    try:
        first = analytics_runtime.configure_default_analytics_runtime(
            first_source,
            backend="memory",
        )
        second = analytics_runtime.configure_default_analytics_runtime(
            second_source,
            backend="memory",
        )

        assert first.scheduler.closed
        assert second.source is second_source
        assert analytics_runtime.analytics_runtime() is second
    finally:
        analytics_runtime.reset_analytics_runtimes()
        main_module.configure_analytics_runtime()


@pytest.mark.asyncio
async def test_reconfiguration_waits_for_the_previous_reader(monkeypatch):
    from app.analytics.errors import ProjectionBackpressure, ProjectionCoordinatorClosed

    first = analytics_runtime.configure_default_analytics_runtime(_EmptyCanonicalSource(), backend="memory")
    first.rows.projections.ensure_ready()
    barrier = threading.Barrier(3)
    release = threading.Event()

    def blocked():
        barrier.wait(10)
        assert release.wait(10)

    tasks = [asyncio.create_task(first.scheduler.run_read(blocked)) for _ in range(2)]
    try:
        await asyncio.to_thread(barrier.wait, 10)
        with pytest.raises(ProjectionBackpressure):
            await first.scheduler.run_read(lambda: None)
        tasks[0].cancel()
        with pytest.raises(ProjectionCoordinatorClosed):
            analytics_runtime.configure_default_analytics_runtime(_EmptyCanonicalSource(), backend="memory")
        assert first.rows.opened
        assert first.scheduler.closed
        assert analytics_runtime._RUNTIME is first
        with pytest.raises(ProjectionCoordinatorClosed):
            await first.scheduler.run_read(lambda: None)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert await analytics_runtime.shutdown_default_analytics_runtime()
        main_module.configure_analytics_runtime()
    assert not first.rows.opened


def test_bootstrap_registers_the_explicit_read_source_without_service_discovery() -> None:
    analytics_runtime.reset_analytics_runtimes()
    configured = main_module.configure_analytics_runtime()

    assert configured.source is main_module.history_source
    assert not hasattr(main_module.transport_manager, "ingestion")
    assert analytics_runtime.analytics_runtime() is configured


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True])
@pytest.mark.parametrize("failure", ["close", "wait"])
async def test_shutdown_keeps_the_owner_until_all_reads_have_finished(monkeypatch, synchronous, failure):
    from app.analytics.errors import ProjectionCoordinatorClosed

    source = _EmptyCanonicalSource()
    owned = analytics_runtime.configure_default_analytics_runtime(source, backend="memory")
    owned.rows.projections.ensure_ready()

    def fail():
        raise RuntimeError("native close unavailable")

    try:
        with monkeypatch.context() as held:
            if failure == "close":
                held.setattr(owned.questions, "close", fail)
            else:
                held.setattr(owned.questions, "wait_closed", lambda timeout: False)
            if synchronous:
                analytics_runtime.reset_analytics_runtimes()
            else:
                assert not await analytics_runtime.shutdown_default_analytics_runtime(timeout=0.1)
            assert owned.scheduler.closed and owned.rows.opened
            assert analytics_runtime._RUNTIME is owned
            with pytest.raises(ProjectionCoordinatorClosed):
                analytics_runtime.configure_default_analytics_runtime(source, backend="memory")
            assert analytics_runtime._RUNTIME is owned
        assert await analytics_runtime.shutdown_default_analytics_runtime()
        assert analytics_runtime._RUNTIME is None and not owned.rows.opened
    finally:
        analytics_runtime.reset_analytics_runtimes()
        main_module.configure_analytics_runtime()


@pytest.mark.asyncio
async def test_shutdown_reports_false_when_native_close_crosses_original_deadline(monkeypatch):
    owned = analytics_runtime.configure_default_analytics_runtime(_EmptyCanonicalSource(), backend="memory")
    now = [0.0]
    close = owned.questions.close

    def slow():
        close()
        now[0] = 1.0

    try:
        monkeypatch.setattr(owned.questions, "close", slow)
        monkeypatch.setattr(analytics_runtime, "time", SimpleNamespace(monotonic=lambda: now[0]))
        assert not await analytics_runtime.shutdown_default_analytics_runtime(timeout=0.1)
        assert analytics_runtime._RUNTIME is owned
        assert await analytics_runtime.shutdown_default_analytics_runtime()
        assert analytics_runtime._RUNTIME is None
    finally:
        analytics_runtime.reset_analytics_runtimes()
        main_module.configure_analytics_runtime()
