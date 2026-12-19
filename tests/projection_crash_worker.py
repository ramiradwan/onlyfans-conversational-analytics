"""Subprocess helper that terminates at a durable projection activation boundary."""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from app.analytics.identity import canonical_identity
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.pipeline import AnalyticsPipeline
from app.analytics.sqlite_projection_store import SQLiteAnalyticsProjectionStore
from app.persistence.factory import create_canonical_repositories


def main() -> None:
    stage, canonical_value, projections_value = sys.argv[1:4]
    canonical_path = Path(canonical_value)
    repositories = create_canonical_repositories(
        "sqlite",
        canonical_path=canonical_path,
        projection_path=canonical_path.with_name("history-projections.sqlite3"),
    )
    history_source = HistoryAnalyticsSource(repositories.history)

    def identity_reader(account_id: str):
        if not history_source.account_exists(account_id):
            return None
        return canonical_identity(history_source.account_read_model(account_id))

    activated = False

    def terminate(observed: str, generation_id: str) -> None:
        nonlocal activated
        del generation_id
        if observed == 'activated':
            activated = True
        if observed == stage:
            os._exit(91)

    if stage == "verification_receipt":
        from app.persistence.database import _TrackedConnection
        execute = _TrackedConnection.execute

        def stop_after_write(connection, sql, *args, **kwargs):
            result = execute(connection, sql, *args, **kwargs)
            if sql.startswith("UPDATE projection_generations SET startup_receipt="):
                terminate(stage, "")
            return result

        _TrackedConnection.execute = stop_after_write
    elif stage in ("verification_intervals", "verification_components"):
        from app.analytics.graph_analysis_delta import Transition
        method = "__init__" if stage == "verification_intervals" else "finish"
        original = getattr(Transition, method)

        def stop_after_check(*args, **kwargs):
            original(*args, **kwargs)
            terminate(stage, "")

        setattr(Transition, method, stop_after_check)

    store = SQLiteAnalyticsProjectionStore(
        Path(projections_value),
        activation=repositories.projection_activation,
        canonical_identity_reader=identity_reader,
        crash_hook=terminate,
        # The worker can be CPU-starved while the parent runs the other
        # subprocess crash cases.  Keep the lease comfortably longer than a
        # single validation pass; the dead-owner probe still verifies eager
        # reclaim independently of lease expiry.
        lease_seconds=5.0,
    )
    from tests.continuous_analytics_fixture import ACCOUNT, NOW, OwnedGraphProjector

    incremental = '--retained-analysis' in sys.argv
    if incremental and stage == 'collected':
        collect = store.collect_garbage

        def finish_collection(partition):
            collect(partition)
            if activated:
                terminate('collected', '')

        store.collect_garbage = finish_collection
    clock = {'clock': lambda: NOW} if incremental else {}
    AnalyticsPipeline(
        history_source,
        graph_projector=OwnedGraphProjector() if "--owned-graph" in sys.argv else None,
        projections=store,
        graph=store.graph,
        **clock,
    ).project_account(ACCOUNT if incremental else 'account-a', force=incremental)
    raise RuntimeError(f"crash stage was not reached: {stage}")


if __name__ == "__main__":
    main()
