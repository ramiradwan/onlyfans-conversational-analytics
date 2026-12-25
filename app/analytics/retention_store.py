"""Retention-aware wrappers for disposable analytics projection storage."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock, Timer
from typing import Callable

from app.analytics.database import ProjectionsDatabase
from app.analytics.historical_derivation import (
    HistoricalDerivationProvenance,
    provenance_for_projection,
)
from app.analytics.graph_analysis_versions import remove_generations
from app.analytics.identity import CanonicalIdentity
from app.analytics.projection_store import CLEAR_PIPELINE_REVISION, empty_projection
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS

BOUNDED_PIPELINE_PREFIX = "analytics.pipeline.v3+"
from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore
from app.analytics.sqlite_projection_store import (
    ProjectionValidationError, SQLiteAnalyticsProjectionStore, VerifiedProjectionOpenError,
)
from app.models.analytics import AnalyticsProjection, RebuildArtifact
from app.persistence.projection_activation import (
    ProjectionActivationConflict,
    ProjectionActivationRepository,
)


MAX_RETENTION_TIMER_SECONDS = 86_400.0


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("analytics_retention_time_timezone_required")
    return value.astimezone(timezone.utc)


def _stored_time(value: str) -> datetime:
    return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def generation_retention(connection, now: datetime, *, retired_only=False, detached_restore=False):
    """Use the generation's bound first source, including on detached restore."""
    from app.analytics.projection_verification import read_projection_source_time

    if detached_restore:
        status = "1"
    else:
        status = "g.status='retired'" if retired_only else "g.status IN ('active','retired')"
    if connection.execute("PRAGMA user_version").fetchone()[0] >= 9:
        rows = connection.execute(f"""
            SELECT g.generation_id,g.creator_account_id,g.status,g.pipeline_revision,
                   q.first_source,q.source_message_count
              FROM projection_generations g LEFT JOIN projection_query_metadata q
                USING(generation_id,creator_account_id)
             WHERE {status}""")
    else:
        rows = connection.execute(f"""
            SELECT g.generation_id,g.creator_account_id,g.status,p.document_json
              FROM projection_generations g LEFT JOIN analytics_projections p
                USING(generation_id,creator_account_id)
             WHERE {status}""")
    for row in rows:
        if "document_json" in row.keys():
            if row["document_json"] is None:
                yield row, True, None
                continue
            revision, first = read_projection_source_time(row["document_json"])
        else:
            if row["source_message_count"] is None or (row["source_message_count"] and not row["first_source"]):
                yield row, True, None
                continue
            revision = row["pipeline_revision"]
            first = _stored_time(row["first_source"]) if row["first_source"] else None
        expired, due = RetentionBoundSQLiteAnalyticsProjectionStore._source_retention_state(
            revision, first, now=now)
        yield row, expired, due


class RetentionBoundSQLiteAnalyticsProjectionStore(SQLiteAnalyticsProjectionStore):
    """Fail closed and replace participant-linked generations at their source-time bound."""

    def __init__(
        self,
        database: ProjectionsDatabase | str | Path,
        *,
        activation: ProjectionActivationRepository,
        canonical_identity_reader: Callable[[str], CanonicalIdentity | None],
        clock: Callable[[], datetime] = utc_now,
        builds: bool = True,
        **kwargs,
    ) -> None:
        self._builds = builds
        self._retention_clock = clock
        self._retention_lock = RLock()
        self._expiring_accounts: set[str] = set()
        self._retention_timers: dict[str | tuple[str], Timer] = {}
        self._retention_closed = False
        super().__init__(
            database,
            activation=activation,
            canonical_identity_reader=canonical_identity_reader,
            **kwargs,
        )
        try:
            self._arm_existing_retention()
        except BaseException as error:
            self.close()
            if isinstance(error, Exception):
                raise VerifiedProjectionOpenError("projection retention setup failed") from error
            raise

    def close(self) -> None:
        self.close_retention_scheduler()
        super().close()

    def _reconcile_startup_rows(self, rows) -> dict[str, int]:
        """Check what an earlier run has published. Remove it when nothing is built any more."""
        if self._builds:
            return super()._reconcile_startup_rows(rows)
        for intent in [self.activation.get(row["generation_id"]) for row in rows]:
            if intent is not None and intent.state == "completed":
                self.activation.reconcile_completed(intent)
        for intent in self.activation.pending():
            self.activation.cancel(intent.intent_id)
        if rows:
            with self.database.transaction() as connection:
                remove_generations(connection, _utc(self._retention_clock()))
        return {"retired": len(rows)}

    def stage_artifact(self, artifact: RebuildArtifact, **kwargs) -> str:
        expired, _ = self._artifact_retention_state(
            artifact.projection,
            now=_utc(self._retention_clock()),
        )
        if expired:
            raise ProjectionActivationConflict("analytics retention window expired")
        return super().stage_artifact(artifact, **kwargs)

    def publish_generation(self, generation_id: str, **kwargs) -> bool:
        state = self._stored_retention_state(generation_id, now=_utc(self._retention_clock()))
        if state is None:
            self.discard_generation(generation_id)
            raise ProjectionActivationConflict("analytics retention projection missing")
        expired, _ = state
        if expired:
            self.discard_generation(generation_id)
            raise ProjectionActivationConflict("analytics retention window expired")
        changed = super().publish_generation(generation_id, **kwargs)
        if changed:
            creator_account_id = kwargs.get("creator_account_id")
            if isinstance(creator_account_id, str) and creator_account_id:
                self._arm_retention_timer(creator_account_id, generation_id)
        return changed

    def _matching_active_generation(
        self,
        creator_account_id: str,
        partition_ref: str,
        **kwargs,
    ) -> str | None:
        generation_id = super()._matching_active_generation(
            creator_account_id,
            partition_ref,
            **kwargs,
        )
        if generation_id is None or creator_account_id in self._expiring_accounts:
            return generation_id
        try:
            state = self._stored_retention_state(
                generation_id, now=_utc(self._retention_clock())
            )
        except ValueError as error:
            raise ProjectionValidationError(
                "projection_generation_invalid"
            ) from error
        if state is None:
            return None
        expired, _ = state
        if not expired:
            self._purge_expired_retired_generations()
            return generation_id
        self._expire_active_generation(creator_account_id, generation_id)
        return None

    def close_retention_scheduler(self) -> None:
        with self._retention_lock:
            self._retention_closed = True
            timers = list(self._retention_timers.values())
            self._retention_timers.clear()
        for timer in timers:
            timer.cancel()

    def _arm_existing_retention(self) -> None:
        self.reconcile_retention(startup=True)

    def reconcile_retention(self, *, startup=False) -> None:
        """Enforce recorded deadlines even if no relative wake was delivered."""
        with self.database.read() as connection:
            states = list(generation_retention(connection, _utc(self._retention_clock())))
        active = set()
        retired = []
        deadlines = {}
        for row, expired, due in states:
            partition, generation = row["creator_account_id"], row["generation_id"]
            if row["status"] == "active":
                active.add(partition)
                if expired or startup:
                    intent = self.activation.get(generation)
                    if intent is not None and intent.creator_account_id:
                        self._arm_retention_timer(intent.creator_account_id, generation)
            elif expired:
                retired.append(generation)
            elif due is not None:
                deadlines[partition] = min(deadlines.get(partition, due), due)
        self._delete_retired(retired)
        # An interrupted first build may have no canonical activation witness.
        for partition in deadlines.keys() - active:
            with self._retention_lock:
                if (partition,) not in self._retention_timers and self._active_generation_row(partition) is None:
                    self._set_retention_timer((partition,), None, deadlines[partition])

    def _arm_retention_timer(
        self, creator_account_id: str, generation_id: str
    ) -> None:
        state = self._stored_retention_state(generation_id, now=_utc(self._retention_clock()))
        if state is None:
            return
        expired, due = state
        with self._retention_lock:
            orphan = self._retention_timers.pop((self._partition_ref(creator_account_id),), None)
            if orphan is not None:
                orphan.cancel()
            previous = self._retention_timers.pop(creator_account_id, None)
            if previous is not None:
                previous.cancel()
            if self._retention_closed:
                return
        if expired:
            self._expire_active_generation(creator_account_id, generation_id)
            return
        retired_due = self._purge_expired_retired_generations(self._partition_ref(creator_account_id))
        if retired_due is not None and (due is None or retired_due < due):
            due = retired_due
        if due is not None:
            self._set_retention_timer(creator_account_id, generation_id, due)

    def _set_retention_timer(self, creator_account_id, generation_id, due):
        remaining = max(
            0.0,
            (due - _utc(self._retention_clock())).total_seconds(),
        )
        delay = min(remaining, MAX_RETENTION_TIMER_SECONDS)
        timer = Timer(
            delay,
            self._retention_timer_fired,
            args=(creator_account_id, generation_id),
        )
        timer.daemon = True
        with self._retention_lock:
            if self._retention_closed:
                return
            self._retention_timers[creator_account_id] = timer
        timer.start()

    def _retention_timer_fired(
        self, creator_account_id: str | tuple[str], generation_id: str | None
    ) -> None:
        try:
            with self._retention_lock:
                if self._retention_closed or creator_account_id not in self._retention_timers:
                    return
                if isinstance(creator_account_id, tuple):
                    self._retention_timers.pop(creator_account_id)
                    self.reconcile_retention()
                    return
                active = self._active_generation_row(self._partition_ref(creator_account_id))
                if active is None or str(active["generation_id"]) != generation_id:
                    return
                self._arm_retention_timer(creator_account_id, generation_id)
        except Exception:
            # Every read path independently fails closed on an expired generation;
            # startup re-arms enforcement if this best-effort wake encounters I/O.
            return

    def _active_generation_for_graph(self, account_partition_ref: str, **kwargs):
        generation_id = super()._active_generation_for_graph(
            account_partition_ref, **kwargs
        )
        if generation_id is None:
            return None
        try:
            state = self._stored_retention_state(
                generation_id, now=_utc(self._retention_clock())
            )
        except ValueError:
            return None
        if state is None:
            return None
        expired, _ = state
        if not expired:
            return generation_id
        intent = self.activation.get(generation_id)
        if intent is not None and intent.creator_account_id:
            self._expire_active_generation(intent.creator_account_id, generation_id)
        return None

    def retention_due_at(self, creator_account_id: str) -> datetime | None:
        partition_ref = self._partition_ref(creator_account_id)
        generation = self._active_generation_row(partition_ref)
        if generation is None:
            return None
        projection = self._projection_for_generation(str(generation["generation_id"]))
        if projection is None:
            return None
        _, due = self._artifact_retention_state(
            projection,
            now=_utc(self._retention_clock()),
        )
        return due

    def historical_derivation(
        self, creator_account_id: str
    ) -> HistoricalDerivationProvenance | None:
        """Return durable provenance without treating processing time as retention authority."""

        partition_ref = self._partition_ref(creator_account_id)
        generation_id = self._matching_active_generation(
            creator_account_id,
            partition_ref,
        )
        if generation_id is None:
            return None
        projection = self._projection_for_generation(generation_id)
        if projection is None:
            return None
        with self.database.read() as connection:
            generation = connection.execute(
                "SELECT started_at FROM projection_generations WHERE generation_id=?",
                (generation_id,),
            ).fetchone()
        if generation is None:
            return None
        return provenance_for_projection(
            projection,
            derived_at=_stored_time(str(generation["started_at"])),
        )

    def enforce_retention(self, creator_account_id: str) -> bool:
        """Replace an expired active payload with a witnessed empty generation."""
        partition_ref = self._partition_ref(creator_account_id)
        generation = self._active_generation_row(partition_ref)
        if generation is None:
            self._purge_expired_retired_generations()
            return False
        generation_id = str(generation["generation_id"])
        state = self._stored_retention_state(
            generation_id, now=_utc(self._retention_clock())
        )
        if state is None:
            return False
        expired, _ = state
        if not expired:
            self._purge_expired_retired_generations()
            return False
        self._expire_active_generation(creator_account_id, generation_id)
        return True

    def _expire_active_generation(
        self, creator_account_id: str, generation_id: str
    ) -> None:
        with self._retention_lock:
            partition_ref = self._partition_ref(creator_account_id)
            active = self._active_generation_row(partition_ref)
            if active is None or str(active["generation_id"]) != generation_id:
                return
            state = self._stored_retention_state(
                generation_id, now=_utc(self._retention_clock())
            )
            if state is None or not state[0]:
                return
            identity = self.canonical_identity_reader(creator_account_id)
            published = CanonicalIdentity(active["canonical_revision"], active["canonical_content_digest"])
            if identity != published:
                # The obsolete generation cannot witness a clear for another identity.
                intent = self.activation.get(generation_id)
                if self._intent_matches(active, intent, require_completed=True):
                    self.activation.reconcile_completed(intent)
                self._retire(generation_id, allow_active=True)
            else:
                projection = self._projection_for_generation(generation_id)
                if projection is None:
                    return
                cleared = RebuildArtifact(
                    projection=empty_projection(projection),
                    nodes=[],
                    edges=[],
                )
                self._expiring_accounts.add(creator_account_id)
                try:
                    super().replace_artifact(
                        cleared,
                        creator_account_id=creator_account_id,
                        canonical_identity=identity,
                        force=True,
                    )
                finally:
                    self._expiring_accounts.discard(creator_account_id)
            with self.database.transaction() as connection:
                connection.execute(
                    "DELETE FROM projection_generations WHERE generation_id=? AND status='retired'",
                    (generation_id,),
                )
            self._purge_expired_retired_generations()
            with self._retention_lock:
                timer = self._retention_timers.pop(creator_account_id, None)
            if timer is not None:
                timer.cancel()

    def _purge_expired_retired_generations(self, partition: str | None = None) -> datetime | None:
        expired_ids = []
        earliest = None
        with self.database.read() as connection:
            for row, expired, due in generation_retention(connection, _utc(self._retention_clock()), retired_only=True):
                if expired:
                    expired_ids.append(row["generation_id"])
                elif row["creator_account_id"] == partition and due is not None:
                    earliest = due if earliest is None else min(earliest, due)
        self._delete_retired(expired_ids)
        return earliest

    def _delete_retired(self, expired_ids):
        if expired_ids:
            with self.database.transaction() as connection:
                connection.executemany(
                    "DELETE FROM projection_generations WHERE generation_id=? AND status='retired'",
                    ((generation,) for generation in expired_ids),
                )

    def _stored_retention_state(self, generation_id: str, *, now: datetime) -> tuple[bool, datetime | None] | None:
        from app.analytics.projection_verification import read_projection_source_time

        with self.database.read() as connection:
            row = connection.execute(
                "SELECT document_json FROM analytics_projections WHERE generation_id=?",
                (generation_id,),
            ).fetchone()
        if row is None:
            return None
        revision, first = read_projection_source_time(row["document_json"])
        return self._source_retention_state(revision, first, now=now)

    def _projection_for_generation(
        self, generation_id: str
    ) -> AnalyticsProjection | None:
        try:
            return self._validate_persisted_generation(generation_id)["projection"]
        except (KeyError, ProjectionValidationError, ValueError):
            return None

    @staticmethod
    def _artifact_retention_state(
        projection: AnalyticsProjection,
        *,
        now: datetime,
    ) -> tuple[bool, datetime | None]:
        first = getattr(projection.message_enrichments, "first_source_at", None)
        if first is None and projection.message_enrichments:
            first = min(_utc(item.sent_at) for item in projection.message_enrichments)
        return RetentionBoundSQLiteAnalyticsProjectionStore._source_retention_state(
            projection.pipeline_revision, first, now=now)

    @staticmethod
    def _source_retention_state(revision: str, first: datetime | None, *, now: datetime) -> tuple[bool, datetime | None]:
        if revision == CLEAR_PIPELINE_REVISION:
            return False, None
        if not revision.startswith(BOUNDED_PIPELINE_PREFIX):
            return True, None
        if first is None:
            return False, None
        due = _utc(first) + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)
        return due <= now, due

    @staticmethod
    def _partition_ref(creator_account_id: str) -> str:
        from app.analytics.opaque_refs import account_ref

        return account_ref(creator_account_id)


class RetentionBoundLazySQLiteAnalyticsProjectionStore(
    LazySQLiteAnalyticsProjectionStore
):
    """Lazy disposable store that opens the retention-aware SQLite implementation."""

    def __init__(self, *args, clock: Callable[[], datetime] = utc_now, builds: bool = True, **kwargs) -> None:
        self._retention_clock = clock
        self._builds = builds
        super().__init__(*args, **kwargs)

    def close(self) -> None:
        with self._lock:
            store = self._store
        if isinstance(store, RetentionBoundSQLiteAnalyticsProjectionStore):
            store.close_retention_scheduler()
        super().close()

    def reconcile_retention(self) -> None:
        self._write("reconcile_retention", None)

    def _mark_failed_unlocked(self, failed_store, *, quarantine):
        if isinstance(failed_store, RetentionBoundSQLiteAnalyticsProjectionStore):
            failed_store.close_retention_scheduler()
        return super()._mark_failed_unlocked(failed_store, quarantine=quarantine)

    def _open_store(self) -> RetentionBoundSQLiteAnalyticsProjectionStore:
        return RetentionBoundSQLiteAnalyticsProjectionStore(
            self.path,
            activation=self.activation,
            canonical_identity_reader=self.canonical_identity_reader,
            lease_seconds=self.lease_seconds,
            rollback_retention=self.rollback_retention,
            gc_batch_size=self.gc_batch_size,
            clock=self._retention_clock,
            builds=self._builds,
            startup_pipeline=self._startup_pipeline,
            busy_timeout_ms=self.busy_timeout_ms,
            contributions=self.contributions,
        )
