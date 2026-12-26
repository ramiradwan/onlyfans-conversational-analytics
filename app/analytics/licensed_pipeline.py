"""Production analytics pipeline with fail-closed commercial admission."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from threading import Lock

from app.analytics.pipeline import AnalyticsPipeline
from app.core.config import settings
from app.persistence import sqlite_api as sqlite3
from app.persistence.auth import SQLiteAuthenticationStore
from app.persistence.database import SQLiteConfigurationError
from app.persistence.migrations import MigrationError
from app.security.analysis_authorization import require_stored_analysis_run


@lru_cache(maxsize=4)
def _auth_store(path: str) -> SQLiteAuthenticationStore:
    return SQLiteAuthenticationStore(Path(path))


class LicensedAnalyticsPipeline(AnalyticsPipeline):
    """Require the account's stored analysis authority before any new candidate build."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._auth_anchor_lock = Lock()
        self._auth_anchor: sqlite3.Connection | None = None

    def build_candidate(self, creator_account_id: str, **kwargs):
        store = _auth_store(str(settings.auth_database_path.resolve()))
        require_stored_analysis_run(store, creator_account_id)
        return super().build_candidate(creator_account_id, **kwargs)

    def open_publication_epoch(
        self,
        scheduler_owner_id: str,
        capability_secret: str | None = None,
        *,
        retain_fence_connection: bool = False,
    ) -> str:
        if retain_fence_connection:
            self._retain_auth_anchor()
        try:
            return super().open_publication_epoch(
                scheduler_owner_id,
                capability_secret,
                retain_fence_connection=retain_fence_connection,
            )
        except BaseException:
            if retain_fence_connection:
                self._release_auth_anchor()
            raise

    def revoke_publication_epoch(
        self,
        publication_epoch: str,
        scheduler_owner_id: str,
        capability_secret: str | None = None,
    ) -> None:
        try:
            super().revoke_publication_epoch(
                publication_epoch, scheduler_owner_id, capability_secret
            )
        finally:
            self._release_auth_anchor()

    def close_projection_storage(self) -> None:
        try:
            super().close_projection_storage()
        finally:
            self._release_auth_anchor()

    def _retain_auth_anchor(self) -> None:
        """Hold one idle auth connection so other closes keep the log in place."""
        with self._auth_anchor_lock:
            if self._auth_anchor is not None:
                return
            try:
                store = _auth_store(str(settings.auth_database_path.resolve()))
                if isinstance(store, SQLiteAuthenticationStore):
                    self._auth_anchor = store.database.connect()
            except (sqlite3.Error, SQLiteConfigurationError, MigrationError, OSError):
                # The connection only spares log work. The next epoch open tries again.
                pass

    def _release_auth_anchor(self) -> None:
        with self._auth_anchor_lock:
            connection, self._auth_anchor = self._auth_anchor, None
        if connection is not None:
            connection.close()
