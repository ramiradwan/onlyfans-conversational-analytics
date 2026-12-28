"""Settle committed synthetic messages with the same worker as the app, without starting a thread."""

from app.analytics.message_analysis.follow import MessageAnalysisWorker
from app.analytics.message_analysis.rows import MessageAnalyzer


def follow(runtime):
    projections = runtime.rows.projections
    projections.ensure_ready()
    worker = MessageAnalysisWorker(runtime.source.history.database, projections.database,
                                   MessageAnalyzer(), runtime.rows._admitted, runtime.questions.clock)
    for _ in range(10_000):
        if worker.step() is None:
            return
    raise AssertionError("Synthetic messages did not settle")
