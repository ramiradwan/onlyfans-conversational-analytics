"""Continue a test world in a process that ends right before or right after one of its commits."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parents[1]))

from app.analytics.database import ProjectionsDatabase
from app.analytics.message_analysis import follow
from app.analytics.message_analysis.rows import MessageAnalyzer
from app.persistence.database import CanonicalSQLite
from app.persistence.retention import CreatorVaultRetention


def main() -> None:
    folder, now, file, number, moment, message = sys.argv[1:]
    messages = CanonicalSQLite(Path(folder) / "canonical.sqlite3")
    rows = ProjectionsDatabase(Path(folder) / "analytics-projections.sqlite3")
    left = int(number)
    database = rows if file == "rows" else messages
    begin = database.transaction

    @contextmanager
    def transaction(**options):
        nonlocal left
        with begin(**options) as db:
            yield db
            left -= 1
            if left == 0 and moment == "before":
                os._exit(91)
        if left == 0:
            os._exit(91)

    database.transaction = transaction
    if file == "messages":
        CreatorVaultRetention(messages, clock=lambda: datetime.fromisoformat(now)).delete_message("first", message)
    follow.CHANGES, follow.ANALYZED, follow.COMPARED = 5, 9, 16
    worker = follow.MessageAnalysisWorker(messages, rows, MessageAnalyzer(), lambda account: True, lambda: datetime.fromisoformat(now))
    while worker.step() is not None:
        pass


if __name__ == "__main__":
    main()
