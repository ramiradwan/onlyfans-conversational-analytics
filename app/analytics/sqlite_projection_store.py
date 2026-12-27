"""Witnessed immutable SQLite generations for projections and graph rows."""

from __future__ import annotations


from app.core.lifecycle_receipts import startup_timed, startup_span, startup_count

import json
import logging
from contextlib import contextmanager
import secrets
from app.persistence import sqlite_api as sqlite3
import time
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
from typing import Callable
from uuid import uuid4
from weakref import WeakSet

from pydantic import ValidationError

from app.analytics.cancellation import CancellationCheck, check_cancelled
from app.analytics.database import (
    GENERATION_VERIFICATION_CACHE_KIB, PERSISTED_GENERATION_READ_CACHE_KIB,
    ProjectionsDatabase, generation_retirement_cache, generation_verification_cache,
    startup_validation_cache,
)
from app.analytics.errors import CanonicalRevisionChanged, ProjectionBuildCancelled
from app.analytics.generation_reference import GenerationReference, stored_reference, validate_live
from app.analytics.graph_analysis_facts import AnalysisArtifact, write_analysis
from app.analytics.graph_privacy import safe_graph_records
from app.analytics.graph_digest import (
    GRAPH_SEGMENT_ROOT_PIPELINE_REVISION,
    projection_graph_digest,
)
from app.analytics.projection_encoding import (
    projection_document,
    projection_storage_document,
)
from app.analytics.graph_store import (
    GraphDeadlineExceeded,
    GraphReferentialIntegrityError,
)
from app.analytics.identity import (
    CanonicalIdentity,
    pipeline_identity_digest,
)
from app.analytics.opaque_refs import (
    AccountPartitionRef,
    account_ref,
    validated_account_ref,
)
from app.analytics.ownership import (
    capability_digest,
    current_build_owner,
    process_is_definitely_dead,
)
from app.analytics.projection_store import (
    CLEAR_PIPELINE_REVISION,
    ProjectionRevisionConflict,
    empty_projection,
    projection_content_digest,
    verified_build_source,
)
from app.analytics.sqlite_graph_store import (
    SQLiteGraphGenerationWriter,
    SQLiteGraphReader,
    _edge,
    _edge_parameters,
    _graph_digest,
    _json,
    _node,
    _node_parameters,
)
from app.models.analytics import AnalyticsProjection, RebuildArtifact
from app.persistence.projection_activation import (
    ProjectionActivationConflict,
    ProjectionActivationIntent,
    ProjectionActivationRepository,
)
from app.persistence.database import SQLiteConfigurationError, SQLiteFileChangedError, StartupValidationUnavailable
from app.persistence.private_files import PrivateFileSecurityError


PROJECTION_BUILD_VERSION = "analytics.projection.v3"
LOGGER = logging.getLogger(__name__)
CrashHook = Callable[[str, str], None]
CanonicalIdentityReader = Callable[[str], CanonicalIdentity | None]


class ProjectionValidationError(RuntimeError):
    """Raised when persisted rows do not reproduce their validated metadata."""


class ProjectionReconciliationError(RuntimeError):
    """Raised when durable activation records contradict each other."""


class VerifiedProjectionOpenError(RuntimeError):
    """The database passed SQLite checks but startup could not finish."""


# The lazy store closes the database after one of these.
_STORAGE_FAILURES = (
    sqlite3.DatabaseError,
    OSError,
    PrivateFileSecurityError,
    SQLiteConfigurationError,
    ProjectionValidationError,
    GraphReferentialIntegrityError,
    ValidationError,
    VerifiedProjectionOpenError,
)


@contextmanager
def _interruptible(connection, stopped):
    """Let a stop end the statements of this block, and no later one on a connection that is reused."""
    connection.set_progress_handler(stopped, 1_000)
    try:
        yield
    finally:
        connection.set_progress_handler(None, 0)


class SQLiteAnalyticsProjectionStore:
    """Only exposes generations backed by an exact completed canonical witness."""

    _STARTUP_PROJECTION_BYTES = 64 * 1024 * 1024

    def __init__(
        self,
        database: ProjectionsDatabase | str | Path,
        *,
        activation: ProjectionActivationRepository,
        canonical_identity_reader: CanonicalIdentityReader,
        crash_hook: CrashHook | None = None,
        reconcile: bool = True,
        owner_id: str | None = None,
        lease_seconds: float = 120.0,
        rollback_retention: int = 1,
        gc_batch_size: int = 8,
        busy_timeout_ms: int = 5_000,
        contributions=None,
        startup_pipeline: tuple[str, str] | None = None,
    ) -> None:
        self._startup_pipeline = startup_pipeline
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        if rollback_retention < 0 or gc_batch_size <= 0:
            raise ValueError("generation retention and GC batch must be bounded")
        startup_rows = None
        startup_file_identity = None
        if isinstance(database, ProjectionsDatabase):
            self.database = database
        elif reconcile:
            def read_startup(connection):
                try:
                    return self._read_startup_generations(connection), connection._secured_file_identity
                except Exception as error:
                    raise VerifiedProjectionOpenError("verified startup rows unavailable") from error

            try:
                self.database, (startup_rows, startup_file_identity) = (
                    ProjectionsDatabase.open_with_validated_read(
                        database, read_startup, busy_timeout_ms=busy_timeout_ms, contributions=contributions)
                )
            except StartupValidationUnavailable:
                self.database = ProjectionsDatabase(database, busy_timeout_ms=busy_timeout_ms, contributions=contributions)
        else:
            self.database = ProjectionsDatabase(database, busy_timeout_ms=busy_timeout_ms, contributions=contributions)
        if startup_file_identity is None:
            startup_file_identity = self.database._restrict_permissions()
        self._opening_file_identity = startup_file_identity
        self._question_connections = WeakSet()
        self._question_connections_lock = RLock()
        self._question_connections_closed = False
        self.activation = activation
        self.canonical_identity_reader = canonical_identity_reader
        self.crash_hook = crash_hook
        self.build_owner = current_build_owner(owner_id)
        self.owner_id = self.build_owner.owner_id
        self._direct_publication_secret = secrets.token_hex(32)
        self._locally_fenced_epochs: set[str] = set()
        self.lease_seconds = lease_seconds
        self.rollback_retention = rollback_retention
        self.gc_batch_size = gc_batch_size
        from app.analytics.validation_receipt import ValidationReceipts
        self._validation_receipts = ValidationReceipts()
        self._active_analysis = None
        self._startup_lock = RLock()
        self._startup_projections = {}
        self._startup_payloads = OrderedDict()
        self._startup_payload_bytes = 0
        self.reuse_validation_receipts = True
        from app.analytics.currentness import GenerationCurrentness
        self._currentness = GenerationCurrentness()
        self.graph = SQLiteGraphReader(
            self.database,
            active_generation_resolver=self._active_generation_for_graph,
        )
        if reconcile:
            try:
                if startup_rows is None:
                    self.reconcile_startup()
                else:
                    self._reconcile_checked_startup(startup_rows)
                if self.database._restrict_permissions() != startup_file_identity:
                    raise SQLiteFileChangedError("projection_file_changed_during_startup")
            except BaseException:
                self.close()
                raise

    def _retain_startup_verification(self, generation, witness, stamp, values):
        from app.analytics.generation_verification import StartupVerification
        from app.analytics.validation_receipt import ValidationReceipt, generation_binding, RECEIPT_SECONDS

        if stamp is None or len(stamp) != 4 or generation['status'] != 'active':
            return
        if not self._intent_matches(generation, witness, require_completed=True):
            return
        stat = Path(self.database.path).stat()
        if not stat.st_ino or values.get("projection") is None:
            return
        receipt = ValidationReceipt(generation['generation_id'], tuple(stamp), generation_binding(generation),
                                    time.monotonic() + RECEIPT_SECONDS)
        saved = StartupVerification(receipt, tuple(sorted(dict(generation).items())), witness,
            (stat.st_dev, stat.st_ino), generation['creator_account_id'], int(generation['canonical_revision']),
            generation['canonical_content_digest'], generation['pipeline_revision'], generation['pipeline_config_digest'])
        with self._startup_lock:
            self._forget_startup_payload(saved.account_ref)
            self._startup_projections[saved.account_ref] = (saved, values["first_source_at"])
            values["startup_verification"] = saved
            if values.get("analysis_proof") is not None:
                self._active_analysis = saved.receipt.generation_id, receipt.binding, receipt.stamp, values["analysis_proof"]

    def _startup_binding_matches(self, generation, witness, candidate):
        stat = Path(self.database.path).stat()
        return (candidate.database_identity == (stat.st_dev, stat.st_ino)
                and candidate.row == tuple(sorted(dict(generation).items()))
                and candidate.witness == witness)

    def _startup_verification_matches(self, connection, generation, witness, candidate):
        from app.analytics.validation_receipt import content_stamp

        return (self._startup_binding_matches(generation, witness, candidate)
                and candidate.receipt.stamp == content_stamp(connection))

    def _summary_verified(self, db, row, witness):
        from app.analytics.validation_receipt import content_stamp, matches_summary

        stamp = content_stamp(db)
        if stamp is None or db._secured_file_identity != self._opening_file_identity:
            return False
        if matches_summary(db, row, stamp):
            return True
        # A failed receipt write leaves the completed startup proof in this process.
        with self._startup_lock:
            entry = self._startup_projections.get(row["creator_account_id"])
        if not entry or not self._startup_binding_matches(row, witness, entry[0]):
            return False
        verified = entry[0].receipt.stamp
        return verified[:3] == stamp[:3] and verified[3] <= stamp[3]

    def _remember_startup_payload(self, partition, entry, projection, check):
        if not isinstance(projection, AnalyticsProjection):
            return
        from app.analytics.projection_encoding import projection_chunks

        payload = bytearray()
        for chunk in projection_chunks(projection, check=check):
            payload.extend(chunk.encode("utf-8"))
            if len(payload) > self._STARTUP_PROJECTION_BYTES:
                return
        with self._startup_lock:
            if self._startup_projections.get(partition) is not entry or len(payload) > self._STARTUP_PROJECTION_BYTES:
                return
            self._forget_startup_payload(partition)
            self._startup_payloads[partition] = bytes(payload)
            self._startup_payload_bytes += len(payload)
            while self._startup_payload_bytes > self._STARTUP_PROJECTION_BYTES:
                _, removed = self._startup_payloads.popitem(last=False)
                self._startup_payload_bytes -= len(removed)

    def _forget_startup_payload(self, partition):
        self._startup_payload_bytes -= len(self._startup_payloads.pop(partition, b""))

    @staticmethod
    def _startup_retention_valid(first, clock):
        from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS

        return clock is None or first is None or first + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS) > clock()

    def _startup_live(self, connection, account, identity, clock, row, witness, candidate, first,
                      confirm_identity=None):
        return (
            row is not None
            and identity is not None
            and identity == CanonicalIdentity(row["canonical_revision"], row["canonical_content_digest"])
            and self._intent_matches(row, witness, require_completed=True)
            and witness.creator_account_id == account
            and self._startup_verification_matches(connection, row, witness, candidate)
            and (confirm_identity is None or confirm_identity())
            and self.canonical_identity_reader(account) == identity
            and self._startup_retention_valid(first, clock)
            and self.activation.get(row["generation_id"]) == witness
        )

    def _verified_publication_is_live(self, publication, account, identity, *, confirm_identity=None):
        from app.analytics.validation_receipt import content_stamp

        checked_row, witness, file_identity, stamp = publication
        with self.database.read() as connection:
            connection.execute("BEGIN")
            row = self._startup_active_row(connection, account_ref(account))
            return (
                row is not None
                and dict(row) == checked_row
                and connection._secured_file_identity == file_identity
                and content_stamp(connection) == stamp
                and self._intent_matches(row, witness, require_completed=True)
                and witness.creator_account_id == account
                and identity == CanonicalIdentity(row["canonical_revision"], row["canonical_content_digest"])
                and (confirm_identity is None or confirm_identity())
                and self.canonical_identity_reader(account) == identity
                and self.activation.get(row["generation_id"]) == witness
            )

    def _startup_active_row(self, connection, partition):
        return connection.execute(
            "SELECT * FROM projection_generations WHERE creator_account_id=? AND status='active'", (partition,),
        ).fetchone()

    def _startup_projection(self, account, identity, clock, *, materialize, cancellation_check=None,
                            confirm_identity=None):
        """Share checked startup content while publication and storage bindings agree."""
        partition = account_ref(account)
        with self._startup_lock:
            entry = self._startup_projections.get(partition)
            payload = self._startup_payloads.get(partition)
            if payload is not None:
                self._startup_payloads.move_to_end(partition)
        if entry is None:
            return None
        candidate, first = entry
        identity = identity or self.canonical_identity_reader(account)
        check = lambda: check_cancelled(cancellation_check)
        check()
        current = None
        with self.database.read() as connection:
            connection.execute("BEGIN")
            row = self._startup_active_row(connection, partition)
            if (not materialize and row is not None and identity is not None
                    and row["canonical_revision"] < identity.revision):
                return None, None
            witness = self.activation.get(row["generation_id"]) if row is not None else None
            if self._startup_live(connection, account, identity, clock, row, witness, candidate, first,
                                  confirm_identity):
                current = candidate
                if materialize:
                    projection = (AnalyticsProjection.model_validate_json(payload) if payload is not None
                                  else _materialize_verified_projection(connection, row, check))
                else:
                    projection = None
        if row is None:
            return None, None
        if current is None:
            values = self._validate_persisted_generation(
                row["generation_id"], materialize_projection=materialize, cancellation_check=cancellation_check,
                capture_startup=(dict(row), witness),
            )
            current = values.get("startup_verification")
            projection = values["projection"]
            first = values["first_source_at"]
        if materialize and payload is None:
            with self._startup_lock:
                entry = self._startup_projections.get(partition)
            if entry is not None and entry[0] is current:
                try:
                    self._remember_startup_payload(partition, entry, projection, check)
                except ProjectionBuildCancelled:
                    raise
                except Exception:
                    startup_count("startup_handoff_unavailable")
        check()
        with self.database.read() as connection:
            connection.execute("BEGIN")
            live = self._startup_active_row(connection, partition)
            live_witness = self.activation.get(live["generation_id"]) if live is not None else None
            if current is None or not self._startup_live(connection, account, identity, clock, live, live_witness,
                                                        current, first, confirm_identity):
                return None, None
        startup_count("startup_materialization_hits")
        return current.receipt.generation_id, projection

    @contextmanager
    def open_analysis_predecessor(self, account, compatible_outputs, check):
        from app.analytics.graph_analysis_facts import descriptor_values, read_verified_conversation
        from app.analytics.projection_verification import read_projection_model
        from app.analytics.validation_receipt import content_stamp, generation_binding

        partition = account_ref(account)
        with self.database.read() as connection:
            connection.execute("BEGIN")
            row = self._startup_active_row(connection, partition)
            if (row is None or row["graph_layout"] != "analysis"
                    or connection._secured_file_identity != self._opening_file_identity):
                yield None
                return
            generation = row["generation_id"]
            witness = self.activation.get(generation)
            if not self._intent_matches(row, witness, require_completed=True) or witness.creator_account_id != account:
                yield None
                return
            with self._startup_lock:
                entry = self._startup_projections.get(partition)
                proof = self._active_analysis
            trusted = (proof is not None and proof[:3] == (generation, generation_binding(row), content_stamp(connection)))
            startup = entry is not None and self._startup_verification_matches(connection, row, witness, entry[0])
            if not trusted and not startup:
                stamp = content_stamp(connection)
                if stamp is None:
                    yield None
                    return
                snapshot = generation, generation_binding(row), stamp, witness
                clock = getattr(self, "_retention_clock", None) or _now
                verified = self._currentness.checked_predecessor(partition, snapshot, clock)
                try:
                    if not verified:
                        values = recompute_generation(connection, generation, check=check, materialize_projection=False)
                        verify_generation_values(row, values)
                except (ProjectionValidationError, GraphReferentialIntegrityError, ValueError):
                    yield None
                    return
            if self.activation.get(generation) != witness:
                yield None
                return
            raw = connection.execute("SELECT document_json FROM analytics_projections WHERE generation_id=? "
                                     "AND creator_account_id=?", (generation, partition)).fetchone()
            from app.analytics.graph_analysis_versions import hydrate
            model = read_projection_model(raw["document_json"])
            parent = proof[3] if trusted else None
            if parent is None:
                model = hydrate(connection, generation, model)
            reuse_outputs = compatible_outputs(model)
            if (not trusted and startup and all(reuse_outputs)
                    and connection.execute("PRAGMA user_version").fetchone()[0] >= 46):
                from app.analytics.graph_analysis_verification import restore_parent, HashBudgetExceeded
                try:
                    parent = restore_parent(connection, row, model, check)
                except HashBudgetExceeded:
                    parent = None
                if parent is not None:
                    if self.activation.get(generation) != witness:
                        yield None
                        return
                    with self._startup_lock:
                        if self._startup_projections.get(partition) is entry and self._active_analysis is proof:
                            self._active_analysis = generation, generation_binding(row), entry[0].receipt.stamp, parent
                            trusted = True
            if not any(reuse_outputs):
                yield None
                return
            metrics = (parent.by_ref if parent else
                       {item.conversation_ref: item for item in model.conversation_metrics})
            descriptors = descriptor_values(item.model_dump(mode="json") for item in model.analyzers)

            def read(reference):
                item = metrics.get(reference)
                return (read_verified_conversation(connection, generation, item, descriptors, check, materialize=False,
                                                   proof=parent)
                        if item is not None else None)

            def expiring(cutoff):
                for record in connection.execute("""SELECT conversation_ref FROM analysis_messages
                        WHERE creator_account_id=? AND valid_to IS NULL AND sent_at<=?""",
                        (partition, cutoff)):
                    check()
                    yield record[0]

            read.expiring = expiring
            read.proof = parent
            if parent:
                read.retention_cutoff = connection.execute(
                    "SELECT retention_cutoff FROM analysis_publications WHERE generation_id=?", (generation,)
                ).fetchone()[0]
            read.generation = generation
            read.publication = row
            read.verified = trusted
            read.metrics = metrics
            yield read, reuse_outputs

    def predecessor_update_reuse_prepared(
        self, account_id, identity, revision, config, retention_clock
    ) -> bool:
        """Reuse a resident verified predecessor without running recovery again.

        This is deliberately not a currentness predicate.  It is true only when
        the active generation is older than the live canonical identity or
        has rows leaving the window at a later cut, and its
        process-local verification is still bound to the active
        generation, current pipeline, completed activation witness and source
        selection. This cannot authorize serving a past-due generation.
        Missing or ambiguous state falls back to recovery.
        """
        partition = account_ref(account_id)
        with self.database.read() as connection:
            connection.execute('BEGIN')
            generation = connection.execute(
                "SELECT * FROM projection_generations WHERE creator_account_id=? "
                "AND status='active' AND activated_at IS NOT NULL", (partition,)
            ).fetchone()
            if generation is None or connection._secured_file_identity != self._opening_file_identity:
                return False
            canonical_revision = int(generation['canonical_revision'])
            from app.analytics.historical_derivation import published_cutoff, same_pipeline

            stored = generation["pipeline_revision"]
            old_cut, new_cut = published_cutoff(stored), published_cutoff(revision)
            rolling = (old_cut is not None and new_cut is not None and new_cut > old_cut
                       and same_pipeline(stored, revision) and canonical_revision <= identity.revision)
            if (not rolling and (canonical_revision >= identity.revision or stored != revision)
                    or generation['pipeline_config_digest'] != config):
                return False
            witness = self.activation.get(generation['generation_id'])
            if (not self._intent_matches(generation, witness, require_completed=True)
                    or witness.creator_account_id != account_id):
                return False
            with self._startup_lock:
                entry = self._startup_projections.get(partition)
                proof = self._active_analysis
            if proof is not None and generation["graph_layout"] == "analysis":
                from app.analytics.validation_receipt import content_stamp, generation_binding
                if proof[:3] == (generation["generation_id"], generation_binding(generation), content_stamp(connection)):
                    first = proof[3].creator.active_from
                    if not rolling or first and first <= new_cut:
                        return True
            if entry is not None:
                candidate, first = entry
                if (not self._startup_verification_matches(connection, generation, witness, candidate)
                        or not self._startup_retention_valid(first, retention_clock)):
                    return False
            return generation["graph_layout"] == "analysis" and entry is not None

    def generation_references_supported(self) -> bool:
        return True

    def check_generation_reference(self, account_id, reference):
        from app.analytics.generation_reference import check_reference

        check_reference(self, account_id, reference)

    def read_generation_artifact(self, account_id, reference):
        from app.analytics.generation_reference import read_referenced_artifact

        return read_referenced_artifact(self, account_id, reference)

    def question_pricing(self, account_id, snapshot, references, budget):
        from app.analytics.query_publication import published_pricing

        return published_pricing(self, account_id, snapshot, references, budget)

    @contextmanager
    def question_publications(self, account_id, budget, *, lease=None):
        """One bounded autocommit connection; both publication reads remain live."""
        from app.analytics.errors import ProjectionUnavailable
        if lease is not None and lease.database is not self.database:
            raise ProjectionUnavailable(availability="error")
        with self._question_connections_lock:
            if self._question_connections_closed:
                raise ProjectionUnavailable(availability="error")
        with (self.database.read() if lease is None else lease.read()) as connection:
            checks = 0
            def read(account, identity, current_budget):
                nonlocal checks
                if account != account_id or current_budget is not budget:
                    raise ValueError("publication_scope_binding_changed")
                with self._question_connections_lock:
                    if self._question_connections_closed:
                        raise ProjectionUnavailable(availability="error")
                if checks and lease is not None:
                    lease.close_cursors()
                # Opening secured these files; the final read checks live permissions
                # again without reopening or caching an earlier authorization result.
                observed = (lease.observe() if checks and lease is not None
                            else self.database._restrict_permissions() if checks
                            else connection._secured_file_identity)
                if observed != self._opening_file_identity:
                    raise ProjectionUnavailable(availability="error")
                checks += 1
                if connection.in_transaction:
                    raise ProjectionUnavailable(availability="error")
                return self.question_snapshot(account, identity, budget, connection=connection)
            yield read
        budget.check()

    def question_connection_database(self, account_id, budget):
        from app.analytics.errors import ProjectionUnavailable
        budget.check()
        with self._question_connections_lock:
            if self._question_connections_closed or not self.database.path.exists():
                raise ProjectionUnavailable(availability="error")
        return self.database

    def register_question_connections(self, pool):
        from app.analytics.errors import ProjectionUnavailable
        with self._question_connections_lock:
            if self._question_connections_closed:
                raise ProjectionUnavailable(availability="error")
            self._question_connections.add(pool)

    def question_snapshot(self, account_id, canonical_identity, budget, *, connection=None):
        """Return witnessed metadata for a bounded live-source question read."""

        from app.analytics.query_publication import published_snapshot

        return published_snapshot(self, account_id, canonical_identity, budget, connection=connection)

    def projection_currentness(self, account_id, identity, revision, config, retention_clock,
                               cancellation_check=None, *, confirm_identity=None):
        return self._currentness.matches(
            self, account_id, identity, revision, config, retention_clock,
            cancellation_check=cancellation_check, confirm_identity=confirm_identity,
        )

    def _validate_read(self, row, account, db, witness, first, *, summary=False, handles=None):
        from app.analytics.errors import ProjectionUnavailable
        from app.analytics.query_canonical import retained_membership
        from app.analytics.source_tokens import check_published_cut

        generation = row["generation_id"]
        cut = json.loads(row["canonical_high_water_json"])["cut"]
        if (not self._intent_matches(row, witness, require_completed=True)
                or witness.creator_account_id != account or self.activation.get(generation) != witness
                or self.database._restrict_permissions() != self._opening_file_identity
                or not self._startup_retention_valid(first, getattr(self, "_retention_clock", None))):
            raise ProjectionUnavailable()
        if handles is not None:
            from app.analytics.query_publication import refuse_replaced

            fresh, canonical = handles
            with fresh:
                fresh.execute("BEGIN")
                active = self._startup_active_row(fresh, account_ref(account))
                if active is None or active["generation_id"] != generation:
                    refuse_replaced(row, active)
                if dict(active) != dict(row) or (summary and not self._summary_verified(fresh, active, witness)):
                    raise ProjectionUnavailable()
            if canonical._secured_file_identity != self.activation.database._restrict_permissions():
                raise ProjectionUnavailable()
            with canonical:
                canonical.execute("BEGIN")
                check_published_cut(canonical, account, row["canonical_revision"], cut,
                    membership=retained_membership(db, generation, account))
            return
        with self.database.read() as fresh:
            if fresh.execute("SELECT 1 FROM projection_generations WHERE generation_id=? "
                             "AND creator_account_id=? AND status='active'",
                             (generation, account_ref(account))).fetchone() is None:
                raise ProjectionUnavailable()
        with self.activation.database.read_snapshot() as canonical:
            check_published_cut(canonical, account, row["canonical_revision"], cut,
                membership=retained_membership(db, generation, account))

    def published_read(self, account, consume, *, summary=False):
        """Keep the selected generation alive through the final safety check.

        Without a consumer, a supported summary read returns the generation row once its first checks
        pass, and any other read returns None.
        """
        from app.analytics.errors import ProjectionUnavailable
        from app.analytics.query_contracts import utc_instant

        partition = account_ref(account)
        with self.database.read() as db:
            db.execute("BEGIN")
            row = self._startup_active_row(db, partition)
            if row is None:
                return None
            cut = json.loads(row["canonical_high_water_json"]).get("cut")
            if not cut:
                return None
            generation = row["generation_id"]
            meta = db.execute("SELECT first_source FROM projection_query_metadata WHERE generation_id=?",
                              (generation,)).fetchone()
            if meta is None:
                raise ProjectionUnavailable()
            first = utc_instant(meta[0]) if meta[0] else None
            if summary and row["graph_layout"] == "analysis" and db.execute("PRAGMA user_version").fetchone()[0] in (47, 48, 49, 50, 51, 52, 53):
                from app.analytics.summary_buckets import consume_summary

                # The payload stays pinned on db. The other handles take independent
                # snapshots before and after assembly, including a new witness read.
                with self.database.read() as fresh, self.activation.database.read_snapshot() as canonical:
                    canonical.rollback()
                    handles = fresh, canonical
                    with self.activation.read_scope(connection=canonical):
                        witness = self.activation.get(generation)
                        self._validate_read(row, account, db, witness, first, handles=handles)
                        if not self._summary_verified(db, row, witness):
                            raise ProjectionUnavailable()
                        if consume is None:
                            return row
                        result = consume_summary(db, row, consume)
                        self._validate_read(row, account, db, witness, first, summary=True, handles=handles)
                        return result
            if consume is None:
                return None
            witness = self.activation.get(generation)
            self._validate_read(row, account, db, witness, first)
            with self._startup_lock:
                entry = self._startup_projections.get(partition)
            if entry and self._startup_verification_matches(db, row, witness, entry[0]):
                projection = _materialize_verified_projection(db, row, lambda: None)
            else:
                values = recompute_generation(db, generation)
                verify_generation_values(row, values)
                projection = values["projection"]
            result = consume(projection)
            self._validate_read(row, account, db, witness, first)
            return result

    def get(
        self,
        creator_account_id: str,
        *,
        canonical_identity: CanonicalIdentity | None = None,
        cancellation_check: CancellationCheck | None = None,
    ) -> AnalyticsProjection | None:
        partition_ref = account_ref(creator_account_id)
        identity = canonical_identity or self.canonical_identity_reader(creator_account_id)
        if identity is None:
            return None
        clock = getattr(self, "_retention_clock", None)
        for _ in range(2):
            generation_id = self._matching_active_generation(
                creator_account_id, partition_ref, canonical_identity=identity, cancellation_check=cancellation_check,
            )
            if generation_id is None:
                return None
            try:
                startup = self._startup_projection(creator_account_id, identity, clock, materialize=True,
                                                   cancellation_check=cancellation_check)
                if startup is not None:
                    if startup[0] == generation_id:
                        return startup[1]
                    continue
                values = self._validate_persisted_generation(generation_id, capture_publication=True,
                                                             cancellation_check=cancellation_check)
            except ProjectionValidationError:
                # A retired predecessor may already have been reclaimed.
                if self._generation(generation_id) is not None:
                    raise
                continue
            live = self._verified_publication_is_live(values["publication"], creator_account_id, identity)
            check_cancelled(cancellation_check)
            if live:
                if not self._startup_retention_valid(values["first_source_at"], clock):
                    return None
                return values["projection"]
        return None

    def get_artifact(
        self,
        creator_account_id: str,
        *,
        canonical_identity: CanonicalIdentity | None = None,
    ) -> RebuildArtifact | None:
        partition_ref = account_ref(creator_account_id)
        generation_id = self._matching_active_generation(
            creator_account_id,
            partition_ref,
            canonical_identity=canonical_identity,
        )
        if generation_id is None:
            return None
        values = self._validate_persisted_generation(generation_id, materialize_graph=True)
        artifact = RebuildArtifact(projection=values["projection"], nodes=values["nodes"], edges=values["edges"])
        artifact._build_evidence = values.get("graph_build_evidence")
        return artifact

    def replace(
        self,
        projection: AnalyticsProjection,
        *,
        creator_account_id: str,
        canonical_identity: CanonicalIdentity | None = None,
    ) -> bool:
        if projection.graph.node_count or projection.graph.edge_count:
            raise ValueError("graph content must be replaced as one artifact")
        if projection.account_ref != account_ref(creator_account_id):
            raise ProjectionActivationConflict("canonical account is unavailable")
        identity = canonical_identity or self.canonical_identity_reader(
            creator_account_id
        )
        if identity is None:
            raise ProjectionActivationConflict("canonical account is unavailable")
        return self.replace_artifact(
            RebuildArtifact(projection=projection, nodes=[], edges=[]),
            creator_account_id=creator_account_id,
            canonical_identity=identity,
        )

    def active_generation_reference(
        self,
        creator_account_id: str,
        *,
        canonical_identity: CanonicalIdentity | None = None,
        cancellation_check: CancellationCheck | None = None,
    ) -> GenerationReference | None:
        """Identify the live generation under the visibility and age rules of get(), without checking its content."""
        partition_ref = account_ref(creator_account_id)

        def match():
            return self._matching_active_generation(
                creator_account_id, partition_ref, canonical_identity=canonical_identity,
                cancellation_check=cancellation_check,
            )

        for _ in range(2):
            generation_id = match()
            if generation_id is None:
                return None
            reference = stored_reference(self, generation_id, partition_ref)
            # A clear or an expiry may have replaced it between the two reads.
            if reference is not None and match() == generation_id:
                return reference
        return None

    def next_projection_generation(self, creator_account_id: str) -> int:
        partition_ref = account_ref(creator_account_id)
        with self.database.read() as connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] < 7:
                rows = connection.execute(
                    "SELECT document_json FROM analytics_projections WHERE creator_account_id=?",
                    (partition_ref,),
                )
                return max((AnalyticsProjection.model_validate_json(row[0]).projection_generation
                            for row in rows), default=0) + 1
            row = connection.execute(
                """SELECT MAX(q.projection_generation), COUNT(*), COUNT(q.generation_id)
                   FROM analytics_projections p
                   JOIN projection_generations g USING (generation_id,creator_account_id)
                   LEFT JOIN projection_query_metadata q USING (generation_id,creator_account_id)
                   WHERE g.creator_account_id=?""", (partition_ref,),
            ).fetchone()
        if row[1] != row[2]:
            raise ProjectionValidationError("projection_sequence_metadata_missing")
        return int(row[0] or 0) + 1

    def replace_artifact(
        self,
        artifact: RebuildArtifact,
        *,
        creator_account_id: str,
        canonical_identity: CanonicalIdentity | None = None,
        force: bool = False,
        cancellation_check: CancellationCheck | None = None,
    ) -> bool:
        if artifact.nodes or artifact.edges:
            raise ProjectionActivationConflict("graph build required")
        if artifact.projection.account_ref != account_ref(creator_account_id):
            raise ProjectionActivationConflict("canonical account is unavailable")
        identity = canonical_identity or self.canonical_identity_reader(
            creator_account_id
        )
        if identity is None:
            raise ProjectionActivationConflict("canonical account is unavailable")
        if not force and self.get_artifact(creator_account_id, canonical_identity=identity) == artifact:
            return False
        generation_id = self.stage_artifact(
            artifact,
            creator_account_id=creator_account_id,
            canonical_identity=identity,
            cancellation_check=cancellation_check,
        )
        return self.publish_generation(
            generation_id,
            creator_account_id=creator_account_id,
            canonical_identity=identity,
            cancellation_check=cancellation_check,
        )

    def _accepts_candidate(self, account, identity, proof):
        if getattr(proof, "cut", None) is not None:
            allowed = self.activation.accepts_cut(account, identity, proof)
            if allowed is not None:
                return allowed
        return self.canonical_identity_reader(account) == identity

    def stage_built_artifact(self, artifact, **kwargs):
        """Validate a privately owned build without cloning its complete graph."""

        return self.stage_artifact(artifact, _copy_graph=False, **kwargs)

    def stage_artifact(
        self,
        artifact: RebuildArtifact,
        *,
        creator_account_id: str,
        canonical_identity: CanonicalIdentity,
        publication_epoch: str | None = None,
        cancellation_check: CancellationCheck | None = None,
        _copy_graph: bool = True,
        source_identity_proof=None,
        removals=None,
        reading=None,
        predecessor: str | None = None,
    ) -> str:
        """Persist and validate an inactive generation from one canonical snapshot.

        A predecessor is the live generation that the build only identified. It must still be the live one, and its
        content is checked if writing or validating the new generation fails.
        """

        check = lambda: check_cancelled(cancellation_check)
        analysis = isinstance(artifact, AnalysisArtifact)
        content = canonical_identity.content_digest
        if analysis and _copy_graph:
            raise ProjectionValidationError("analysis_requires_deterministic_build")
        check_cancelled(cancellation_check)
        projection = artifact.projection
        partition_ref = account_ref(creator_account_id)
        if projection.account_ref != partition_ref:
            raise ProjectionValidationError("projection account reference differs")
        if canonical_identity.revision != projection.source_revision:
            raise ProjectionValidationError("canonical and projection revisions differ")
        if projection.canonical_content_digest != canonical_identity.content_digest:
            raise ProjectionValidationError("canonical projection identity differs")
        if not self._accepts_candidate(creator_account_id, canonical_identity, source_identity_proof):
            raise ProjectionActivationConflict("canonical identity changed")
        current_pipeline = None
        if analysis:
            safe_artifact = artifact
            if (artifact.graph.account_ref != partition_ref
                    or artifact.graph.summary(projection.source_revision) != projection.graph
                    or projection_graph_digest(
                        projection.pipeline_revision, artifact.graph,
                        check=lambda: check_cancelled(cancellation_check),
                    ) != projection.graph_digest):
                raise ProjectionValidationError("analysis_graph_identity_invalid")
            with self.database.read() as connection:
                current_row = connection.execute(
                    """SELECT g.*,q.projection_digest
                       FROM projection_generations g
                       JOIN projection_query_metadata q
                         USING(generation_id,creator_account_id)
                       WHERE g.creator_account_id=? AND g.status='active'""",
                    (partition_ref,),
                ).fetchone()
            if current_row is not None:
                witness = self.activation.get(current_row["generation_id"])
                if (self._intent_matches(current_row, witness, require_completed=True)
                        and witness.creator_account_id == creator_account_id
                        and int(current_row["canonical_revision"]) == canonical_identity.revision
                        and current_row["canonical_content_digest"]
                            == canonical_identity.content_digest):
                    current_pipeline = (
                        current_row["pipeline_revision"],
                        current_row["pipeline_config_digest"],
                    )
                    same_content = (
                        current_row["projection_digest"]
                        == projection.projection_digest
                    )
                else:
                    same_content = False
            else:
                same_content = False
        else:
            source = verified_build_source(artifact)
            if source is not None:
                content = source
            if projection.pipeline_revision != CLEAR_PIPELINE_REVISION and hasattr(self.activation, "graph_source_digest"):
                if self.activation.graph_source_digest(creator_account_id) != content:
                    raise ProjectionActivationConflict("graph source content differs")
            safe_nodes, safe_edges = (safe_graph_records(artifact.nodes, artifact.edges)
                                      if _copy_graph else (artifact.nodes, artifact.edges))
            safe_artifact = RebuildArtifact(projection=projection, nodes=safe_nodes, edges=safe_edges)
            self._validate_artifact_shape(safe_artifact, owned_graph=_copy_graph)
            current = self.get_artifact(creator_account_id, canonical_identity=canonical_identity)
            current_projection = current.projection if current is not None else None
            current_pipeline = (
                None if current_projection is None else
                (current_projection.pipeline_revision,
                 current_projection.pipeline_config_digest)
            )
            same_content = current == safe_artifact
        if (current_pipeline
                == (projection.pipeline_revision, projection.pipeline_config_digest)
                and not same_content):
            raise ProjectionRevisionConflict(
                "the same canonical and pipeline identity produced different content")
        # Artifact validation already checked this exact privately owned graph.
        graph_digest = projection.graph_digest
        pipeline_digest = pipeline_identity_digest(projection)
        if pipeline_digest != projection.pipeline_identity_digest:
            raise ProjectionValidationError("pipeline identity differs")
        if publication_epoch is None:
            publication_epoch = self.open_publication_epoch(
                self.owner_id, self._direct_publication_secret
            )
        generation_id = str(uuid4())
        now = _now()
        lease_expires = now + timedelta(seconds=self.lease_seconds)
        from app.persistence.json_header import json_validation_scope

        with self.database.transaction() as connection, json_validation_scope(
            lambda: check_cancelled(cancellation_check)
        ):
            active = connection.execute(
                """
                SELECT *
                FROM projection_generations
                WHERE creator_account_id=? AND status='active'
                """,
                (partition_ref,),
            ).fetchone()
            if active is not None and int(active["canonical_revision"]) > (
                projection.source_revision
            ):
                raise ProjectionRevisionConflict("projection revision moved backwards")
            expected_id = None if active is None else active["generation_id"]
            if predecessor is not None and predecessor != expected_id:
                raise CanonicalRevisionChanged()
            expected_revision = (
                None if active is None else int(active["canonical_revision"])
            )
            row_layout = analysis and connection.execute("PRAGMA user_version").fetchone()[0] >= 46
            parent = None
            if (row_layout and active is not None and artifact.changes.continuous
                    and artifact.changes.parent == expected_id
                    and projection.pipeline_config_digest == active["pipeline_config_digest"]):
                from app.analytics.validation_receipt import content_stamp, generation_binding
                with self._startup_lock:
                    cached = self._active_analysis
                if cached and cached[:3] == (expected_id, generation_binding(active), content_stamp(connection)):
                    parent = cached[3], cached[2][:3]
            if (row_layout and artifact.changes.components is not None
                    and artifact.changes.parent != expected_id
                    and (artifact.changes.partial or len(artifact.changes.components) != len(artifact.facts))):
                raise CanonicalRevisionChanged()
            layout_column = ", graph_layout" if analysis else ""
            layout_value = ", 'analysis'" if analysis else ""
            connection.execute(
                f"""
                INSERT INTO projection_generations (
                    generation_id, creator_account_id, status, schema_version,
                    build_version, canonical_revision, canonical_content_digest,
                    canonical_high_water_json, pipeline_revision,
                    pipeline_config_digest, pipeline_identity_digest,
                    expected_active_generation_id, expected_active_revision,
                    publication_epoch, owner_id, owner_pid,
                    owner_process_started_at, owner_instance_nonce,
                    owner_capability_digest,
                    lease_expires_at, started_at{layout_column}
                ) VALUES (?, ?, 'building', 3, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{layout_value})
                """,
                (
                    generation_id,
                    partition_ref,
                    PROJECTION_BUILD_VERSION,
                    canonical_identity.revision,
                    canonical_identity.content_digest,
                    _json(
                        {
                            "view_revision": canonical_identity.revision,
                            **({"source_rows": 1} if row_layout and removals is not None
                               else {"content_digest": content}),
                            **({"removals": removals} if removals is not None else {}),
                            **({"reading": reading} if reading is not None else {}),
                            **({"cut": source_identity_proof.cut,
                                "source_schema": source_identity_proof.token.schema}
                               if getattr(source_identity_proof, "cut", None) else {}),
                        }
                    ),
                    projection.pipeline_revision,
                    projection.pipeline_config_digest,
                    pipeline_digest,
                    expected_id,
                    expected_revision,
                    publication_epoch,
                    self.owner_id,
                    self.build_owner.pid,
                    self.build_owner.process_started_at,
                    self.build_owner.instance_nonce,
                    self.build_owner.capability_digest,
                    _timestamp(lease_expires),
                    _timestamp(now),
                ),
            )
            connection.execute(
                """
                INSERT INTO analytics_projections (
                    generation_id, creator_account_id, source_revision,
                    pipeline_revision, pipeline_config_digest,
                    content_digest, document_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    generation_id,
                    partition_ref,
                    projection.source_revision,
                    projection.pipeline_revision,
                    projection.pipeline_config_digest,
                    projection.projection_digest,
                    projection_storage_document(
                        projection.model_copy(update={"conversation_metrics": []}) if row_layout else projection,
                        compact_enrichments=analysis,
                        check=lambda: check_cancelled(cancellation_check),
                    ),
                ),
            )
        writer = SQLiteGraphGenerationWriter(
            self.database,
            generation_id=generation_id,
            partition_key=partition_ref,
            owner=self.build_owner,
            lease_seconds=self.lease_seconds,
        )
        with self._checking_predecessor(creator_account_id, predecessor, cancellation_check), writer.lease_session(check):
            stats = dict(
                source_revision=projection.source_revision,
                node_count=projection.graph.node_count if analysis else len(safe_nodes),
                edge_count=projection.graph.edge_count if analysis else len(safe_edges),
                graph_digest=graph_digest,
            )
            if analysis:
                write_analysis(writer, artifact.facts, projection.pipeline_config_digest, check,
                               artifact.changes, **({"stats": stats} if row_layout else {}))
            else:
                writer._replace_validated_records(safe_nodes, safe_edges)
            if not row_layout:
                writer.write_stats(**stats)
            self._checkpoint("built", generation_id)
            check_cancelled(cancellation_check)
            if analysis:
                writer.analysis_parent = parent
                writer.checkpoint = self._checkpoint
                writer.validate(cancellation_check=cancellation_check)
            else:
                writer.validate()
            receipt = getattr(writer, "validation_receipt", None)
            self._validation_receipts.put(receipt)
        self._checkpoint("validated", generation_id)
        check_cancelled(cancellation_check)
        return generation_id

    def open_publication_epoch(
        self,
        scheduler_owner_id: str,
        capability_secret: str,
        *,
        retain_fence_connection: bool = False,
    ) -> str:
        epoch = str(uuid4())
        digest = capability_digest(capability_secret)
        self.activation.register_publication_epoch(
            epoch, scheduler_owner_id, digest
        )
        wal_anchor_retained = False
        try:
            if retain_fence_connection:
                self.activation.prepare_publication_epoch_fence(
                    epoch, scheduler_owner_id, digest
                )
                self.database.retain_wal_anchor()
                wal_anchor_retained = True
            with self.database.transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO projection_publication_epochs (
                        publication_epoch, scheduler_owner_id,
                        scheduler_capability_digest, state, opened_at
                    ) VALUES (?, ?, ?, 'open', ?)
                    """,
                    (
                        epoch,
                        scheduler_owner_id,
                        digest,
                        _timestamp(_now()),
                    ),
                )
        except BaseException:
            if wal_anchor_retained:
                self.database.release_wal_anchor()
            self.activation.revoke_publication_epoch(
                epoch, scheduler_owner_id, digest
            )
            raise
        return epoch

    def revoke_publication_epoch(
        self,
        publication_epoch: str,
        scheduler_owner_id: str,
        capability_secret: str,
    ) -> None:
        self.fence_publication_epoch(publication_epoch)
        digest = capability_digest(capability_secret)
        # Canonical authority is fenced first. A subsequent disposable-store
        # failure cannot leave this epoch eligible for restart activation.
        self.activation.revoke_publication_epoch(
            publication_epoch, scheduler_owner_id, digest
        )
        with self.database.transaction() as connection:
            updated = connection.execute(
                """
                UPDATE projection_publication_epochs
                SET state='revoked', revoked_at=?
                WHERE publication_epoch=? AND scheduler_owner_id=?
                  AND scheduler_capability_digest=? AND state='open'
                """,
                (_timestamp(_now()), publication_epoch, scheduler_owner_id, digest),
            )
            if updated.rowcount != 1:
                row = connection.execute(
                    """
                    SELECT state FROM projection_publication_epochs
                    WHERE publication_epoch=? AND scheduler_owner_id=?
                      AND scheduler_capability_digest=?
                    """,
                    (publication_epoch, scheduler_owner_id, digest),
                ).fetchone()
                if row is None or row["state"] != "revoked":
                    raise ProjectionActivationConflict("publication epoch unavailable")
        self.activation.release_publication_epoch_fence(publication_epoch)
        self.database.release_wal_anchor()

    def passive_wal_checkpoint(self):
        """Checkpoint scheduler-owned WAL outside latency-sensitive publication."""

        return self.database.passive_wal_checkpoint()

    def close(self) -> None:
        with self._question_connections_lock:
            self._question_connections_closed = True
            pools = list(self._question_connections)
        error = None
        for pool in pools:
            try:
                pool.invalidate_database(self.database)
            except BaseException as failure:
                error = error or failure
        with self._startup_lock:
            self._active_analysis = None
            self._startup_projections.clear()
            self._startup_payloads.clear()
            self._startup_payload_bytes = 0
        try:
            self.database.release_wal_anchor()
        except BaseException as failure:
            error = error or failure
        if error is not None:
            raise error

    def fence_publication_epoch(self, publication_epoch: str) -> None:
        self._locally_fenced_epochs.add(publication_epoch)

    def publish_generation(
        self,
        generation_id: str,
        *,
        creator_account_id: str,
        canonical_identity: CanonicalIdentity,
        cancellation_check: CancellationCheck | None = None,
        source_identity_proof: object | None = None,
    ) -> bool:
        """Reserve, complete, then locally activate after observing the witness."""

        check_cancelled(cancellation_check)
        generation = self._generation(generation_id)
        if generation is None:
            raise KeyError("projection_generation_missing")
        if generation["status"] == "active":
            existing_intent = self.activation.get(generation_id)
            if existing_intent is not None and existing_intent.state == "reserved":
                self.activation.cancel(existing_intent.intent_id)
                self._retire(generation_id, allow_active=True)
                raise ProjectionActivationConflict(
                    "active generation lacks completed witness"
                )
            return False
        partition_ref = account_ref(creator_account_id)
        if generation["creator_account_id"] != partition_ref:
            raise ProjectionActivationConflict("projection account differs")
        self._require_live_owner(generation)
        self._require_generation_identity(generation, canonical_identity)
        # The final activation gate verifies stored content before changing visibility.
        if not self._accepts_candidate(creator_account_id, canonical_identity, source_identity_proof):
            raise ProjectionActivationConflict("canonical identity changed")
        with self.database.read() as connection:
            epoch = connection.execute(
                """
                SELECT scheduler_capability_digest
                FROM projection_publication_epochs
                WHERE publication_epoch=? AND state='open'
                """,
                (generation["publication_epoch"],),
            ).fetchone()
        if epoch is None:
            raise ProjectionActivationConflict("publication epoch revoked")
        if '+nlp.snapshot.v1' in generation['pipeline_revision']:
            raise ProjectionActivationConflict('unsupported_pipeline_revision')
        intent = self.activation.reserve(
            creator_account_id=creator_account_id,
            account_ref=partition_ref,
            generation_id=generation_id,
            canonical_identity=canonical_identity,
            projection_digest=generation["projection_digest"],
            graph_digest=generation["graph_digest"],
            pipeline_revision=generation["pipeline_revision"],
            pipeline_config_digest=generation["pipeline_config_digest"],
            pipeline_identity_digest=generation["pipeline_identity_digest"],
            expected_previous_generation_id=generation[
                "expected_active_generation_id"
            ],
            expected_previous_revision=(
                None
                if generation["expected_active_revision"] is None
                else int(generation["expected_active_revision"])
            ),
            publication_epoch=generation["publication_epoch"],
            writer_owner=self.build_owner,
            publication_capability_digest=epoch["scheduler_capability_digest"],
            source_identity_proof=source_identity_proof,
        )
        self._checkpoint("canonical_intent_reserved", generation_id)
        pending_now = _now()
        with self.database.transaction() as connection:
            updated = connection.execute(
                """
                UPDATE projection_generations
                SET status='activation_pending', activation_intent_id=?,
                    witness_sequence=?, lease_expires_at=?
                WHERE generation_id=? AND status='validated'
                  AND owner_id=? AND owner_pid=?
                  AND owner_process_started_at=? AND owner_instance_nonce=?
                  AND owner_capability_digest=?
                """,
                (
                    intent.intent_id,
                    intent.witness_sequence,
                    _timestamp(pending_now + timedelta(seconds=self.lease_seconds)),
                    generation_id,
                    self.build_owner.owner_id,
                    self.build_owner.pid,
                    self.build_owner.process_started_at,
                    self.build_owner.instance_nonce,
                    self.build_owner.capability_digest,
                ),
            )
            if updated.rowcount != 1:
                raise ProjectionActivationConflict("generation ownership differs")
        self._checkpoint("intent_reserved", generation_id)
        check_cancelled(cancellation_check)
        observed_generation = self._generation(generation_id)
        if not self._intent_matches(observed_generation, intent):
            self.activation.cancel(intent.intent_id)
            self._retire(generation_id)
            raise ProjectionActivationConflict("local activation identity changed")
        completed = self.activation.complete(
            intent, source_identity_proof=source_identity_proof
        )
        if completed.state != "completed":
            raise ProjectionActivationConflict("canonical completion failed")
        self._checkpoint("canonical_completed", generation_id)
        try:
            check_cancelled(cancellation_check)
            changed = self._activate_completed_generation(
                generation_id,
                creator_account_id=creator_account_id,
                canonical_identity=canonical_identity,
                source_identity_proof=source_identity_proof,
                cancellation_check=cancellation_check,
            )
        except BaseException:
            try:
                self.activation.reconcile_completed(completed)
            finally:
                self._retire(generation_id, allow_active=True)
            raise
        self._checkpoint("activated", generation_id)
        self.collect_garbage(partition_ref)
        from app.core.lifecycle_receipts import emit
        emit("cleanup_complete", account_id=creator_account_id,
             canonical_revision=canonical_identity.revision, generation_id=generation_id)
        return changed

    def discard_generation(self, generation_id: str) -> None:
        generation = self._generation(generation_id)
        if generation is None:
            return
        if generation["status"] == "retired":
            return
        now = _now()
        owned = self._owner_matches(generation)
        if generation["status"] == "active" or not owned:
            raise ProjectionActivationConflict("generation discard ownership differs")
        intent = self.activation.get(generation_id)
        if intent is not None and intent.state == "reserved":
            try:
                self.activation.cancel(intent.intent_id)
            except ProjectionActivationConflict:
                pass
        with self.database.transaction() as connection:
            updated = connection.execute(
                """
                UPDATE projection_generations
                SET status='retired', retired_at=?
                WHERE generation_id=?
                  AND status IN ('building','validated','activation_pending')
                  AND owner_id=? AND owner_pid=?
                  AND owner_process_started_at=? AND owner_instance_nonce=?
                  AND owner_capability_digest=?
                """,
                (
                    _timestamp(now),
                    generation_id,
                    self.build_owner.owner_id,
                    self.build_owner.pid,
                    self.build_owner.process_started_at,
                    self.build_owner.instance_nonce,
                    self.build_owner.capability_digest,
                ),
            )
            if updated.rowcount != 1:
                raise ProjectionActivationConflict("generation discard ownership differs")
            row = connection.execute(
                "SELECT creator_account_id FROM projection_generations WHERE generation_id=?",
                (generation_id,),
            ).fetchone()
        if row is not None:
            self.collect_garbage(validated_account_ref(row[0]))

    def clear(self, creator_account_id: str) -> None:
        identity = self.canonical_identity_reader(creator_account_id)
        if identity is None:
            return
        current = self.get_artifact(
            creator_account_id,
            canonical_identity=identity,
        )
        if (
            current is None
            or current.projection.pipeline_revision == CLEAR_PIPELINE_REVISION
        ):
            return
        self.replace_artifact(
            RebuildArtifact(
                projection=empty_projection(current.projection),
                nodes=[],
                edges=[],
            ),
            creator_account_id=creator_account_id,
            canonical_identity=identity,
            force=True,
        )

    def reconcile_startup(self) -> dict[str, int]:
        """Quarantine unwitnessed active rows and recover only exact identities."""

        with self._startup_lock:
            self._active_analysis = None
            self._startup_projections.clear()
            self._startup_payloads.clear()
            self._startup_payload_bytes = 0
        with self.database.read() as connection:
            with startup_validation_cache(connection):
                with startup_span("startup.sqlite_integrity"):
                    integrity = connection.execute("PRAGMA integrity_check").fetchall()
                if len(integrity) != 1 or integrity[0][0] != "ok":
                    raise ProjectionValidationError("projection_integrity_invalid")
                with startup_span("startup.foreign_keys"):
                    if connection.execute("PRAGMA foreign_key_check").fetchall():
                        raise GraphReferentialIntegrityError("projection_foreign_key_invalid")
            rows = self._read_startup_generations(connection)
        return self._reconcile_checked_startup(rows)

    def _reconcile_checked_startup(self, rows):
        try:
            return self._reconcile_startup_rows(rows)
        except Exception as error:
            raise VerifiedProjectionOpenError("projection reconciliation did not finish") from error

    @staticmethod
    def _read_startup_generations(connection):
        with startup_span("startup.reconciliation_read"):
            return connection.execute(
                """
                SELECT * FROM projection_generations
                ORDER BY creator_account_id, canonical_revision, started_at, generation_id
                """
            ).fetchall()

    def _recoverable_cut(self, row, account, identity):
        from app.analytics.errors import ProjectionUnavailable
        from app.analytics.source_tokens import check_published_cut

        watermark = json.loads(row["canonical_high_water_json"])
        cut = watermark.get("cut")
        if not cut and self.canonical_identity_reader(account) != identity:
            return False
        if cut or watermark.get("source_rows") == 1:
            try:
                from app.analytics.query_canonical import removals_match, retained_membership
                with self.activation.database.read_snapshot() as db, self.database.read() as analytics:
                    analytics.execute("BEGIN")
                    if cut:
                        check_published_cut(db, account, identity.revision, cut,
                            membership=retained_membership(analytics, row["generation_id"], account))
                    current = True
                    if row["graph_layout"] == "graph" and row["pipeline_revision"] != CLEAR_PIPELINE_REVISION:
                        from app.analytics.canonical_source import HistoryAnalyticsSource

                        actual = HistoryAnalyticsSource._untracked_identity(db, account)
                        current = (actual is not None and actual.content_digest == watermark.get("content_digest")
                                   and removals_match(db, account, watermark))
                    elif row["graph_layout"] == "analysis":
                        from app.analytics.query_facts import selection_matches

                        current = watermark.get("source_rows") == 1 and selection_matches(db, analytics, account, row)
                if not current:
                    # An invalid source selection cannot substitute for checking
                    # the persisted active generation on this start.
                    if row["status"] == "active":
                        self._validate_persisted_generation(row["generation_id"], materialize_projection=False)
                    return False
            except (ProjectionUnavailable, ProjectionValidationError, GraphReferentialIntegrityError,
                    ValueError, TypeError):
                return False
            return True
        if row["pipeline_revision"] != CLEAR_PIPELINE_REVISION and hasattr(self.activation, "graph_source_digest"):
            return self.activation.graph_source_digest(account) == watermark.get("content_digest")
        return True

    def _reuse_publication(self, generation, intent):
        from app.analytics.historical_derivation import same_pipeline
        from app.analytics.projection_verification import read_projection_model
        from app.analytics.validation_receipt import content_stamp, matches_publication

        if self._startup_pipeline is None:
            return False
        revision, config = self._startup_pipeline
        if (not same_pipeline(generation["pipeline_revision"], revision)
                or generation["pipeline_config_digest"] != config
                or "startup_receipt" not in generation.keys() or not generation["startup_receipt"]
                or generation["graph_layout"] != "analysis"):
            return False
        with self.database.read() as db:
            db.execute("BEGIN")
            row = self._startup_active_row(db, generation["creator_account_id"])
            if (db._secured_file_identity != self._opening_file_identity
                    or row is None or dict(row) != dict(generation)):
                return False
            stamp = content_stamp(db)
            if not matches_publication(db, row, stamp) or not self.activation.is_latest_witness(intent):
                return False
            raw = db.execute("SELECT document_json FROM analytics_projections WHERE generation_id=?",
                             (row["generation_id"],)).fetchone()
            from app.analytics.graph_analysis_versions import hydrate
            projection = hydrate(db, row["generation_id"], read_projection_model(raw[0]))
            first = projection.creator_metrics.active_from
            if not self._startup_retention_valid(first, self._retention_clock):
                return False
            values = dict(projection=projection, first_source_at=first)
            self._retain_startup_verification(row, intent, stamp, values)
            return "startup_verification" in values

    def _save_startup_receipt(self, generation, intent, values):
        """Publish the completed read proof only if its exact selection is still active."""
        from app.analytics.validation_receipt import content_stamp, generation_binding, publication_receipt, stored_reply_proof

        verified = values.get("startup_verification")
        if (verified is None or generation["graph_layout"] != "analysis"
                or "startup_receipt" not in generation.keys()
                or not self._startup_retention_valid(values["first_source_at"], getattr(self, "_retention_clock", None))):
            return
        partition = generation["creator_account_id"]
        with self.database.transaction() as db:
            row = self._startup_active_row(db, partition)
            if (row is None or db._secured_file_identity != self._opening_file_identity
                    or not self._startup_verification_matches(db, row, intent, verified)
                    or not self.activation.is_latest_witness(intent)):
                return
            stamp = verified.receipt.stamp
            binding = generation_binding(dict(row, startup_receipt=None))
            replies = values.get("reply_proof", b"")
            if replies != stored_reply_proof(db, row["generation_id"]):
                raise ValueError("startup_reply_index_changed")
            receipt = publication_receipt(db, stamp, binding, replies)
            if receipt is None or receipt == row["startup_receipt"]:
                return
            db.execute("UPDATE projection_generations SET startup_receipt=? WHERE generation_id=?",
                       (receipt, row["generation_id"]))
            if content_stamp(db) != stamp:
                raise ValueError("startup_receipt_stamp_changed")
        self._retain_startup_verification(dict(row, startup_receipt=receipt), intent, stamp, values)

    @startup_timed('startup.store_reconciliation')
    def _reconcile_startup_rows(self, rows) -> dict[str, int]:
        with self._startup_lock:
            self._active_analysis = None
            self._startup_projections.clear()
            self._startup_payloads.clear()
            self._startup_payload_bytes = 0
        counts = {"retired": 0, "activated": 0, "completed": 0, "cancelled": 0}
        now = _now()

        # Active rows are never trusted merely because their local status says active.
        for generation in [row for row in rows if row["status"] == "active"]:
            identity = CanonicalIdentity(
                int(generation["canonical_revision"]),
                generation["canonical_content_digest"],
            )
            intent = self.activation.get(generation["generation_id"])
            valid = (
                self._intent_matches(generation, intent, require_completed=True)
                and intent is not None
                and self._recoverable_cut(generation, intent.creator_account_id, identity)
            )
            if valid:
                try:
                    if self._reuse_publication(generation, intent):
                        startup_count("startup_publication_hits")
                        continue
                except Exception:
                    startup_count("startup_publication_unavailable")
                try:
                    values = self._validate_persisted_generation(generation["generation_id"],
                        materialize_projection=False, capture_startup=(dict(generation), intent))
                    for attempt in range(2):
                        try:
                            self._save_startup_receipt(generation, intent, values)
                            break
                        except (sqlite3.Error, OSError, ValueError) as error:
                            if attempt or isinstance(error, ValueError):
                                startup_count("startup_receipt_unavailable")
                                break
                except (ProjectionValidationError, GraphReferentialIntegrityError, ValueError):
                    valid = False
            if not valid:
                if intent is not None and intent.state == "reserved":
                    try:
                        self.activation.cancel(intent.intent_id)
                        counts["cancelled"] += 1
                    except ProjectionActivationConflict:
                        pass
                elif intent is not None and intent.state == "completed":
                    try:
                        self.activation.reconcile_completed(intent)
                        counts["cancelled"] += 1
                    except ProjectionActivationConflict:
                        pass
                self._retire(generation["generation_id"], allow_active=True)
                counts["retired"] += 1

        for generation in [row for row in rows if row["status"] != "active"]:
            status = generation["status"]
            identity = CanonicalIdentity(
                int(generation["canonical_revision"]),
                generation["canonical_content_digest"],
            )
            intent = self.activation.get(generation["generation_id"])
            lease_expired = datetime.fromisoformat(generation["lease_expires_at"]) <= now
            owner_dead = process_is_definitely_dead(generation["owner_pid"])
            if status == "building":
                if lease_expired or owner_dead:
                    retired = self._retire_if_still_stale(
                        generation,
                        owner_dead=owner_dead,
                    )
                    counts["retired"] += int(retired)
                continue
            if status == "retired":
                continue
            if intent is None:
                if lease_expired or owner_dead:
                    self._retire(generation["generation_id"])
                    counts["retired"] += 1
                continue
            if not self._intent_matches(generation, intent):
                if intent.state == "reserved":
                    self.activation.cancel(intent.intent_id)
                    counts["cancelled"] += 1
                elif intent.state == "completed":
                    self.activation.reconcile_completed(intent)
                    counts["cancelled"] += 1
                self._retire(generation["generation_id"])
                counts["retired"] += 1
                continue
            if (self.canonical_identity_reader(intent.creator_account_id) != identity
                    or not self._recoverable_cut(generation, intent.creator_account_id, identity)):
                if intent.state == "reserved":
                    try:
                        self.activation.cancel(intent.intent_id)
                        counts["cancelled"] += 1
                    except ProjectionActivationConflict:
                        pass
                elif intent.state == "completed":
                    try:
                        self.activation.reconcile_completed(intent)
                        counts["cancelled"] += 1
                    except ProjectionActivationConflict:
                        pass
                self._retire(generation["generation_id"])
                counts["retired"] += 1
                continue
            with self.database.read() as connection:
                epoch_open = connection.execute(
                    """
                    SELECT 1 FROM projection_publication_epochs
                    WHERE publication_epoch=? AND state='open'
                    """,
                    (generation["publication_epoch"],),
                ).fetchone()
            canonical_epoch_open = bool(
                intent.publication_capability_digest
                and self.activation.publication_epoch_is_open(
                    generation["publication_epoch"],
                    intent.publication_capability_digest,
                )
            )
            if epoch_open is None or not canonical_epoch_open:
                if intent.state == "reserved":
                    try:
                        self.activation.cancel(intent.intent_id)
                        counts["cancelled"] += 1
                    except ProjectionActivationConflict:
                        pass
                elif intent.state == "completed":
                    try:
                        self.activation.reconcile_completed(intent)
                        counts["cancelled"] += 1
                    except ProjectionActivationConflict:
                        pass
                self._retire(generation["generation_id"])
                counts["retired"] += 1
                continue
            current_owner_live = self._owner_matches(generation) and not lease_expired
            if not current_owner_live and not lease_expired and not owner_dead:
                # A second store in the same live process cannot take over by
                # copying the persisted owner fields. The original capability
                # or a positively reclaimable lease remains authoritative.
                continue
            try:
                self._validate_persisted_generation(generation["generation_id"])
                if status == "validated":
                    self._attach_intent(generation["generation_id"], intent)
                if intent.state == "reserved":
                    intent = self.activation.complete(intent)
                    counts["completed"] += 1
                if intent.state != "completed":
                    raise ProjectionReconciliationError("activation witness is terminal")
                if self._activate_completed_generation(
                    generation["generation_id"],
                    creator_account_id=intent.creator_account_id,
                    canonical_identity=identity,
                    require_current_owner=current_owner_live,
                ):
                    counts["activated"] += 1
            except (
                ProjectionActivationConflict,
                ProjectionReconciliationError,
                ProjectionValidationError,
                GraphReferentialIntegrityError,
                ValueError,
            ):
                if intent is not None and intent.state == "reserved":
                    try:
                        self.activation.cancel(intent.intent_id)
                        counts["cancelled"] += 1
                    except ProjectionActivationConflict:
                        pass
                elif intent is not None and intent.state == "completed":
                    try:
                        self.activation.reconcile_completed(intent)
                        counts["cancelled"] += 1
                    except ProjectionActivationConflict:
                        pass
                self._retire(generation["generation_id"])
                counts["retired"] += 1

        known = {row["generation_id"] for row in rows}
        for intent in self.activation.pending():
            if intent.generation_id not in known:
                self.activation.cancel(intent.intent_id)
                counts["cancelled"] += 1
        accounts = sorted({row["creator_account_id"] for row in rows})
        for account_id in accounts:
            self.collect_garbage(validated_account_ref(account_id))
        return counts

    @startup_timed('startup.garbage_collection')
    def collect_garbage(self, partition_ref: AccountPartitionRef | str) -> int:
        """Delete one bounded retired-generation batch for a validated partition."""

        partition_ref = validated_account_ref(partition_ref)
        eligible_rows = """
            FROM projection_generations
            WHERE creator_account_id=? AND status='retired' AND (
                validated_at IS NULL OR EXISTS(
                    SELECT 1 FROM projection_generations live WHERE live.creator_account_id=projection_generations.creator_account_id
                      AND live.status='active'
                      AND (json_extract(live.canonical_high_water_json,'$.cut[9]') >
                           coalesce(json_extract(projection_generations.canonical_high_water_json,'$.cut[9]'),0))
                ) OR generation_id NOT IN (
                    SELECT generation_id FROM projection_generations
                    WHERE creator_account_id=? AND status='retired' AND validated_at IS NOT NULL
                    ORDER BY COALESCE(retired_at, started_at) DESC, generation_id DESC LIMIT ?
                )
            )
        """
        parameters = (partition_ref, partition_ref, self.rollback_retention)
        with self.database.read() as connection:
            eligible = connection.execute(
                f"SELECT 1 {eligible_rows} LIMIT 1", parameters,
            ).fetchone()
        if eligible is None:
            return 0

        with self.proof_keeping_transaction() as connection:
            with generation_retirement_cache(connection):
                rows = connection.execute(
                    f"""
                    SELECT generation_id {eligible_rows}
                    ORDER BY (validated_at IS NULL) DESC, COALESCE(retired_at, started_at) DESC, generation_id DESC
                    LIMIT ?
                    """,
                    (*parameters, self.gc_batch_size),
                ).fetchall()
                graph_tables = ("graph_owned_edges", "graph_owned_nodes")
                for row in rows:
                    # Remove outgoing references before their endpoints in this transaction.
                    for table in graph_tables:
                        connection.execute(
                            f"DELETE FROM {table} WHERE generation_id=? AND creator_account_id=?",
                            (row[0], partition_ref),
                        )
                    connection.execute(
                        "DELETE FROM projection_generations WHERE generation_id=? AND status='retired'",
                        (row[0],),
                    )
        return len(rows)

    @contextmanager
    def proof_keeping_transaction(self):
        """Hand the proof of the active publication on past writes that touch nothing it covers.

        The proof must match before the first write. It takes the new stamp only after the commit.
        """
        from app.analytics.validation_receipt import content_stamp

        with self.database.transaction() as connection:
            with self._startup_lock:
                proof = self._active_analysis
            kept = (proof is not None and connection._secured_file_identity == self._opening_file_identity
                    and proof[2] == content_stamp(connection))
            yield connection
            stamp = content_stamp(connection) if kept else None
        if stamp is not None:
            with self._startup_lock:
                if self._active_analysis is proof:
                    self._active_analysis = (*proof[:2], stamp, proof[3])

    def _validate_and_mark_generation(self, generation_id: str) -> None:
        self._validate_persisted_generation(generation_id, allow_building=True)
        with self.database.transaction() as connection:
            values = recompute_generation(connection, generation_id)
            updated = connection.execute(
                """
                UPDATE projection_generations
                SET status='validated', projection_digest=?, graph_digest=?,
                    node_count=?, edge_count=?, validated_at=?, lease_expires_at=?
                WHERE generation_id=? AND status='building' AND owner_id=?
                  AND owner_pid=? AND owner_process_started_at=?
                  AND owner_instance_nonce=? AND owner_capability_digest=?
                """,
                (
                    values["projection_digest"],
                    values["graph_digest"],
                    values["node_count"],
                    values["edge_count"],
                    _timestamp(_now()),
                    _timestamp(_now() + timedelta(seconds=self.lease_seconds)),
                    generation_id,
                    self.owner_id,
                    self.build_owner.pid,
                    self.build_owner.process_started_at,
                    self.build_owner.instance_nonce,
                    self.build_owner.capability_digest,
                ),
            )
            if updated.rowcount != 1:
                raise ProjectionValidationError("generation build ownership was lost")

    @startup_timed('startup.persisted_validation')
    def _validate_persisted_generation(
        self,
        generation_id: str,
        *,
        allow_building: bool = False,
        materialize_graph: bool = False,
        materialize_projection: bool = True,
        deadline: float | None = None,
        cancellation_check: CancellationCheck | None = None,
        capture_startup=None,
        capture_publication=False,
    ) -> dict[str, object]:
        def check() -> None:
            _check_operation_budget(deadline, cancellation_check)

        try:
            check()
            with self.database.read() as connection, _interruptible(
                connection,
                lambda: int(
                    (deadline is not None and time.monotonic() > deadline)
                    or (
                        cancellation_check is not None
                        and cancellation_check()
                    )
                ),
            ):
                connection.execute("BEGIN")
                generation = connection.execute(
                    "SELECT * FROM projection_generations WHERE generation_id=?",
                    (generation_id,),
                ).fetchone()
                if generation is None:
                    raise KeyError("projection_generation_missing")
                if generation["status"] == "building" and not allow_building:
                    raise ProjectionValidationError("projection_generation_unvalidated")
                from app.analytics.validation_receipt import content_stamp
                initial_stamp = None
                if capture_startup is not None:
                    try:
                        initial_stamp = content_stamp(connection)
                    except Exception:
                        startup_count("startup_handoff_unavailable")
                if capture_publication:
                    publication = (dict(generation), self.activation.get(generation_id),
                                   connection._secured_file_identity, content_stamp(connection))
                values = recompute_generation(
                    connection,
                    generation_id,
                    check=check, materialize_graph=materialize_graph,
                    materialize_projection=materialize_projection,
                    capture_analysis=capture_startup is not None,
                    cache_kib=(PERSISTED_GENERATION_READ_CACHE_KIB
                        if not materialize_projection and not materialize_graph
                        else GENERATION_VERIFICATION_CACHE_KIB),
                )
                if capture_publication:
                    values["publication"] = publication
                verify_generation_values(generation, values)
                if materialize_graph and generation["graph_layout"] == "graph":
                    source = json.loads(generation["canonical_high_water_json"]).get("content_digest")
                    if source:
                        from app.analytics.source_tokens import _graph_build_evidence

                        values["graph_build_evidence"] = _graph_build_evidence(source, values["projection_digest"])
                check()
                if capture_startup is not None:
                    try:
                        expected_row, witness = capture_startup
                        if dict(generation) == expected_row and initial_stamp is not None:
                            self._retain_startup_verification(
                                generation, witness, initial_stamp, values,
                            )
                    except Exception:
                        startup_count("startup_handoff_unavailable")
                from app.core.lifecycle_receipts import emit
                emit("persisted_validation", generation_id=generation_id,
                     canonical_revision=int(generation["canonical_revision"]),
                     canonical_content_digest=generation["canonical_content_digest"],
                     projection_digest=values["projection_digest"],
                     graph_digest=values["graph_digest"])
                return values
        except GraphDeadlineExceeded:
            raise
        except (ProjectionValidationError, GraphReferentialIntegrityError):
            raise
        except sqlite3.OperationalError as error:
            if "interrupted" in str(error).lower():
                check()
                raise GraphDeadlineExceeded("graph_deadline_exceeded") from None
            raise
        except (ValueError, TypeError, KeyError):
            raise ProjectionValidationError("projection_generation_invalid") from None

    @contextmanager
    def _checking_predecessor(self, creator_account_id, generation_id, cancellation_check):
        """Run the check that a full rebuild skipped if the new generation fails for a reason of its own.

        Only a failure of that check is damage. Otherwise the original error goes on.
        """
        try:
            yield
        except (ProjectionBuildCancelled, CanonicalRevisionChanged, *_STORAGE_FAILURES):
            raise
        except Exception:
            if generation_id is not None:
                validate_live(self, creator_account_id, generation_id, materialize_projection=False,
                              cancellation_check=cancellation_check)
            raise

    @staticmethod
    def _retire_active_generation(connection, generation_id, account_ref, retired_at) -> None:
        if generation_id is None:
            return
        updated = connection.execute(
            "UPDATE projection_generations SET status='retired', retired_at=? "
            "WHERE generation_id=? AND creator_account_id=? AND status='active'",
            (retired_at, generation_id, account_ref),
        )
        if updated.rowcount != 1:
            raise ProjectionActivationConflict("active generation changed")
    def _activate_completed_generation(
        self,
        generation_id: str,
        *,
        creator_account_id: str,
        canonical_identity: CanonicalIdentity,
        require_current_owner: bool = True,
        source_identity_proof=None,
        cancellation_check=None,
    ) -> bool:
        generation = self._generation(generation_id)
        if generation is None:
            raise KeyError("projection_generation_missing")
        if require_current_owner:
            self._require_live_owner(generation)
        intent = self.activation.get(generation_id)
        if not self._intent_matches(generation, intent, require_completed=True):
            raise ProjectionReconciliationError("completed witness does not match")
        if (
            intent is None
            or intent.publication_capability_digest is None
            or not self.activation.publication_epoch_is_open(
                intent.publication_epoch,
                intent.publication_capability_digest,
            )
        ):
            raise ProjectionActivationConflict("publication epoch revoked")
        if not self._accepts_candidate(creator_account_id, canonical_identity, source_identity_proof):
            raise ProjectionActivationConflict("canonical identity changed")
        now = _timestamp(_now())
        with self.database.transaction() as connection, generation_verification_cache(connection):
            candidate = connection.execute(
                """
                SELECT * FROM projection_generations
                WHERE generation_id=? AND creator_account_id=?
                  AND status='activation_pending'
                """,
                (generation_id, generation["creator_account_id"]),
            ).fetchone()
            if not self._intent_matches(candidate, intent, require_completed=True):
                raise ProjectionReconciliationError("activation witness CAS differs")
            if '+nlp.snapshot.v1' in candidate['pipeline_revision']:
                raise ProjectionActivationConflict('unsupported_pipeline_revision')
            reused = self.reuse_validation_receipts and self._validation_receipts.take(connection, candidate)
            if not reused:
                self._validate_persisted_generation(generation_id, materialize_projection=False)
            current = connection.execute(
                """
                SELECT generation_id, canonical_revision
                FROM projection_generations
                WHERE creator_account_id=? AND status='active'
                """,
                (generation["creator_account_id"],),
            ).fetchone()
            if current is not None and current["generation_id"] == generation_id:
                return False
            current_id = None if current is None else current["generation_id"]
            current_revision = (
                None if current is None else int(current["canonical_revision"])
            )
            expected_id = candidate["expected_active_generation_id"]
            expected_revision = candidate["expected_active_revision"]
            expected_revision = (
                None if expected_revision is None else int(expected_revision)
            )
            # This in-transaction CAS prevents a delayed revision from rolling
            # back a newer generation activated after the build snapshot.
            if current_id != expected_id or current_revision != expected_revision:
                raise ProjectionActivationConflict("active generation changed")
            if current_revision is not None and current_revision > (
                int(generation["canonical_revision"])
            ):
                raise ProjectionActivationConflict("projection revision is stale")
            epoch = connection.execute(
                """
                SELECT scheduler_capability_digest FROM projection_publication_epochs
                WHERE publication_epoch=? AND state='open'
                """,
                (candidate["publication_epoch"],),
            ).fetchone()
            if epoch is None:
                raise ProjectionActivationConflict("publication epoch revoked")
            if (
                intent is None
                or intent.publication_capability_digest
                != epoch["scheduler_capability_digest"]
            ):
                raise ProjectionReconciliationError("activation capability differs")
            if candidate["publication_epoch"] in self._locally_fenced_epochs:
                raise ProjectionActivationConflict("publication epoch revoked")
            if (
                intent is None
                or intent.expected_previous_generation_id != expected_id
                or intent.expected_previous_revision != expected_revision
                or intent.publication_epoch != candidate["publication_epoch"]
                or intent.creator_account_id != creator_account_id
            ):
                raise ProjectionReconciliationError("activation witness CAS differs")
            if candidate["publication_epoch"] in self._locally_fenced_epochs:
                raise ProjectionActivationConflict("publication epoch revoked")
            if (getattr(source_identity_proof, "cut", None) is not None
                    and self.activation.accepts_cut(creator_account_id, canonical_identity, source_identity_proof) is False):
                raise ProjectionActivationConflict("source changed during activation")
            check_cancelled(cancellation_check)
            with generation_retirement_cache(connection):
                self._retire_active_generation(
                    connection,
                    expected_id,
                    generation["creator_account_id"],
                    now,
                )
            receipt_clause = ""
            receipt_parameters = ()
            if "startup_receipt" in candidate.keys() and candidate["graph_layout"] == "analysis":
                from app.analytics.validation_receipt import (
                    content_stamp, generation_binding, publication_receipt, stored_reply_proof,
                )
                stamp = reused.stamp if reused else None
                if not reused and connection.execute("PRAGMA user_version").fetchone()[0] in (47, 48, 49, 50, 51, 52, 53):
                    # The activation transaction just performed the full check.
                    stamp = content_stamp(connection)
                if stamp:
                    binding = reused.binding if reused else generation_binding(candidate)
                    replies = reused.replies if reused else stored_reply_proof(connection, generation_id)
                    receipt_clause = ", startup_receipt=?"
                    receipt_parameters = (publication_receipt(connection, stamp, binding, replies),)
            owner_clause = """
                  AND owner_id=? AND owner_pid=?
                  AND owner_process_started_at=? AND owner_instance_nonce=?
                  AND owner_capability_digest=?
            """ if require_current_owner else ""
            owner_parameters: tuple[object, ...] = (
                (
                    self.build_owner.owner_id,
                    self.build_owner.pid,
                    self.build_owner.process_started_at,
                    self.build_owner.instance_nonce,
                    self.build_owner.capability_digest,
                )
                if require_current_owner
                else ()
            )
            updated = connection.execute(
                f"""
                UPDATE projection_generations
                SET status='active', activated_at=?{receipt_clause}
                WHERE generation_id=? AND status='activation_pending'
                  AND activation_intent_id=? AND witness_sequence=?
                  {owner_clause}
                """,
                (
                    now,
                    *receipt_parameters,
                    generation_id,
                    intent.intent_id if intent is not None else "",
                    intent.witness_sequence if intent is not None else -1,
                    *owner_parameters,
                ),
            )
            if updated.rowcount != 1:
                raise ProjectionReconciliationError("local activation CAS failed")
            if receipt_clause and connection.execute("PRAGMA user_version").fetchone()[0] >= 46:
                from app.analytics.validation_receipt import content_stamp
                stamp = content_stamp(connection)
                if stamp is None:
                    raise ProjectionReconciliationError("activation guards changed")
                connection.execute("UPDATE projection_generations SET startup_receipt=? WHERE generation_id=?",
                    (publication_receipt(connection, stamp, binding, replies), generation_id))
            from app.core.lifecycle_receipts import stage
            stage(connection, "activation_commit", account_id=creator_account_id,
                  canonical_revision=canonical_identity.revision, generation_id=generation_id,
                  canonical_content_digest=canonical_identity.content_digest,
                  projection_digest=candidate["projection_digest"],
                  graph_digest=candidate["graph_digest"])
            proof = None
            if receipt_clause and reused and reused.proof is not None:
                from app.analytics.validation_receipt import generation_binding
                row = connection.execute("SELECT * FROM projection_generations WHERE generation_id=?",
                                         (generation_id,)).fetchone()
                proof = generation_id, generation_binding(row), stamp, reused.proof
        with self._startup_lock:
            self._active_analysis = proof
        if expected_id is not None:
            self._forget_startup_projection(expected_id, generation['creator_account_id'])
        return True

    def _attach_intent(
        self, generation_id: str, intent: ProjectionActivationIntent
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                UPDATE projection_generations
                SET status='activation_pending', activation_intent_id=?,
                    witness_sequence=?
                WHERE generation_id=? AND status='validated'
                """,
                (intent.intent_id, intent.witness_sequence, generation_id),
            )

    def _matching_active_generation(
        self,
        creator_account_id: str,
        partition_ref: str,
        *,
        canonical_identity: CanonicalIdentity | None = None,
        deadline: float | None = None,
        cancellation_check: CancellationCheck | None = None,
    ) -> str | None:
        _check_operation_budget(deadline, cancellation_check)
        expected = canonical_identity or self.canonical_identity_reader(
            creator_account_id
        )
        if expected is None:
            return None
        # Re-read authoritative identity even when the caller supplied its
        # snapshot; both must still agree at the visibility check.
        if self.canonical_identity_reader(creator_account_id) != expected:
            return None
        _check_operation_budget(deadline, cancellation_check)
        generation = self._active_generation_row(partition_ref)
        if generation is None:
            return None
        if (
            int(generation["canonical_revision"]) != expected.revision
            or generation["canonical_content_digest"] != expected.content_digest
        ):
            return None
        intent = self.activation.get(generation["generation_id"])
        _check_operation_budget(deadline, cancellation_check)
        if not self._intent_matches(generation, intent, require_completed=True):
            return None
        if intent is None or intent.creator_account_id != creator_account_id:
            return None
        return generation["generation_id"]

    def _active_generation_for_graph(
        self,
        account_partition_ref: str,
        *,
        deadline: float | None = None,
        cancellation_check: CancellationCheck | None = None,
        validate_rows: bool = False,
    ) -> str | None:
        generation = self._active_generation_row(account_partition_ref)
        if generation is None:
            return None
        intent = self.activation.get(generation["generation_id"])
        if (
            intent is None
            or intent.account_ref != account_partition_ref
            or account_ref(intent.creator_account_id) != account_partition_ref
        ):
            return None
        generation_id = self._matching_active_generation(
            intent.creator_account_id,
            account_partition_ref,
            deadline=deadline,
            cancellation_check=cancellation_check,
        )
        if generation_id is not None and validate_rows:
            self._validate_persisted_generation(
                generation_id,
                deadline=deadline,
                cancellation_check=cancellation_check,
            )
        return generation_id

    def _require_generation_identity(
        self, generation: sqlite3.Row, identity: CanonicalIdentity
    ) -> None:
        if (
            int(generation["canonical_revision"]) != identity.revision
            or generation["canonical_content_digest"] != identity.content_digest
        ):
            raise ProjectionActivationConflict("generation canonical identity differs")

    @staticmethod
    def _intent_matches(
        generation: sqlite3.Row | None,
        intent: ProjectionActivationIntent | None,
        *,
        require_completed: bool = False,
    ) -> bool:
        if generation is None or intent is None:
            return False
        if require_completed and intent.state != "completed":
            return False
        local_intent = generation["activation_intent_id"]
        local_sequence = generation["witness_sequence"]
        if require_completed and (
            local_intent != intent.intent_id
            or local_sequence is None
            or int(local_sequence) != intent.witness_sequence
        ):
            return False
        return bool(
            (local_intent is None or local_intent == intent.intent_id)
            and (local_sequence is None or int(local_sequence) == intent.witness_sequence)
            and intent.account_ref == generation["creator_account_id"]
            and intent.generation_id == generation["generation_id"]
            and intent.canonical_revision == int(generation["canonical_revision"])
            and intent.canonical_content_digest
            == generation["canonical_content_digest"]
            and intent.projection_digest == generation["projection_digest"]
            and intent.graph_digest == generation["graph_digest"]
            and intent.pipeline_revision == generation["pipeline_revision"]
            and intent.pipeline_config_digest
            == generation["pipeline_config_digest"]
            and intent.pipeline_identity_digest
            == generation["pipeline_identity_digest"]
            and intent.expected_previous_generation_id
            == generation["expected_active_generation_id"]
            and intent.expected_previous_revision
            == (
                None
                if generation["expected_active_revision"] is None
                else int(generation["expected_active_revision"])
            )
            and intent.publication_epoch == generation["publication_epoch"]
            and intent.writer_owner_id == generation["owner_id"]
            and intent.writer_owner_pid == int(generation["owner_pid"])
            and intent.writer_process_started_at
            == generation["owner_process_started_at"]
            and intent.writer_instance_nonce == generation["owner_instance_nonce"]
            and intent.writer_capability_digest
            == generation["owner_capability_digest"]
        )

    def _active_generation_row(self, creator_account_id: str) -> sqlite3.Row | None:
        with self.database.read() as connection:
            return connection.execute(
                """
                SELECT * FROM projection_generations
                WHERE creator_account_id=? AND status='active'
                """,
                (creator_account_id,),
            ).fetchone()

    def _generation(self, generation_id: str) -> sqlite3.Row | None:
        with self.database.read() as connection:
            return connection.execute(
                "SELECT * FROM projection_generations WHERE generation_id=?",
                (generation_id,),
            ).fetchone()

    def _owner_matches(self, generation: sqlite3.Row) -> bool:
        return (
            generation["owner_id"] == self.build_owner.owner_id
            and int(generation["owner_pid"]) == self.build_owner.pid
            and generation["owner_process_started_at"]
            == self.build_owner.process_started_at
            and generation["owner_instance_nonce"]
            == self.build_owner.instance_nonce
            and generation["owner_capability_digest"]
            == self.build_owner.capability_digest
        )

    def _require_live_owner(self, generation: sqlite3.Row) -> None:
        if not self._owner_matches(generation):
            raise ProjectionActivationConflict("generation ownership differs")

    def _retire_if_still_stale(
        self,
        generation: sqlite3.Row,
        *,
        owner_dead: bool,
    ) -> bool:
        with self.database.transaction() as connection:
            now = _now()
            clauses = [
                "generation_id=?",
                "status='building'",
                "owner_id=?",
                "owner_pid=?",
                "owner_process_started_at=?",
                "owner_instance_nonce=?",
                "owner_capability_digest=?",
            ]
            parameters: list[object] = [
                _timestamp(now),
                generation["generation_id"],
                generation["owner_id"],
                generation["owner_pid"],
                generation["owner_process_started_at"],
                generation["owner_instance_nonce"],
                generation["owner_capability_digest"],
            ]
            if owner_dead:
                clauses.append("lease_expires_at=?")
                parameters.append(generation["lease_expires_at"])
            else:
                clauses.append("lease_expires_at<=?")
                parameters.append(_timestamp(now))
            updated = connection.execute(
                f"""
                UPDATE projection_generations
                SET status='retired', retired_at=?
                WHERE {' AND '.join(clauses)}
                """,
                parameters,
            )
            return updated.rowcount == 1

    def _retire(self, generation_id: str, *, allow_active: bool = False) -> None:
        with self.database.transaction() as connection:
            statuses = "('building','validated','activation_pending','active')" if allow_active else "('building','validated','activation_pending')"
            account = connection.execute("SELECT creator_account_id FROM projection_generations WHERE generation_id=?",
                                         (generation_id,)).fetchone()
            updated = connection.execute(
                f"""
                UPDATE projection_generations
                SET status='retired', retired_at=?
                WHERE generation_id=? AND status IN {statuses}
                """,
                (_timestamp(_now()), generation_id),
            )
        if updated.rowcount:
            self._forget_startup_projection(generation_id, account[0])

    def _forget_startup_projection(self, generation_id, account):
        with self._startup_lock:
            if self._active_analysis and self._active_analysis[0] == generation_id:
                self._active_analysis = None
            entry = self._startup_projections.get(account)
            if entry is not None and entry[0].receipt.generation_id == generation_id:
                self._startup_projections.pop(account)
                self._forget_startup_payload(account)

    @staticmethod
    def _validate_artifact_shape(artifact: RebuildArtifact, *, owned_graph: bool = False) -> None:
        projection = artifact.projection
        if projection.graph.source_revision != projection.source_revision:
            raise ProjectionValidationError("graph and projection revisions differ")
        if projection.graph.node_count != len(artifact.nodes):
            raise ProjectionValidationError("graph node coverage differs")
        if projection.graph.edge_count != len(artifact.edges):
            raise ProjectionValidationError("graph edge coverage differs")
        node_counts = Counter(item.kind.value for item in artifact.nodes)
        edge_counts = Counter(item.relation.value for item in artifact.edges)
        if projection.graph.node_counts_by_kind != dict(sorted(node_counts.items())):
            raise ProjectionValidationError("graph node-kind coverage differs")
        if projection.graph.edge_counts_by_relation != dict(sorted(edge_counts.items())):
            raise ProjectionValidationError("graph relation coverage differs")
        node_ids = {item.node_id for item in artifact.nodes}
        if len(node_ids) != len(artifact.nodes):
            raise ProjectionValidationError("graph node identities are duplicated")
        if any(
            item.partition_key != projection.account_ref
            for item in artifact.nodes
        ) or any(
            item.partition_key != projection.account_ref
            for item in artifact.edges
        ):
            raise ProjectionValidationError("graph account scope differs")
        if any(
            item.source_id not in node_ids or item.target_id not in node_ids
            for item in artifact.edges
        ):
            raise GraphReferentialIntegrityError("graph endpoint is absent")
        if _projection_digest(projection) != projection.projection_digest:
            raise ProjectionValidationError("projection content digest differs")
        if projection.graph_digest != projection_graph_digest(
            projection.pipeline_revision, artifact.nodes, artifact.edges,
            check=lambda: None,
        ):
            raise ProjectionValidationError("graph projection digest differs")

    def _checkpoint(self, stage: str, generation_id: str) -> None:
        if self.crash_hook is not None:
            self.crash_hook(stage, generation_id)


@startup_timed('startup.generation_links', counter='startup.generation_links.calls')
def _validate_generation_links(
    connection, generation_id, account_id, check,
):
    """Check the candidate's referential closure without scanning other accounts."""

    check()
    epoch = connection.execute(
        """SELECT 1 FROM projection_generations g
           JOIN projection_publication_epochs e ON e.publication_epoch=g.publication_epoch
           WHERE g.generation_id=? AND g.creator_account_id=?""",
        (generation_id, account_id),
    ).fetchone()
    if epoch is None:
        raise GraphReferentialIntegrityError("projection_epoch_absent")
    schema_version = connection.execute("PRAGMA user_version").fetchone()[0]
    missing = connection.execute("""SELECT 1 FROM graph_edges AS e
        LEFT JOIN graph_nodes AS source ON source.generation_id=e.generation_id
            AND source.creator_account_id=e.creator_account_id AND source.node_id=e.source_id
        LEFT JOIN graph_nodes AS target ON target.generation_id=e.generation_id
            AND target.creator_account_id=e.creator_account_id AND target.node_id=e.target_id
        WHERE e.generation_id=? AND e.creator_account_id=?
          AND (source.node_id IS NULL OR target.node_id IS NULL) LIMIT 1""",
        (generation_id, account_id)).fetchone()
    check()
    if missing is not None:
        raise GraphReferentialIntegrityError("graph_endpoint_absent")
    tables = ["analytics_projections", "graph_nodes", "graph_edges", "graph_partition_stats"]
    if schema_version >= 7:
        tables.extend(("projection_query_metadata", "graph_algorithm_metrics"))
    for table in tables:
        check()
        for comparison in ("<", ">"):
            foreign = connection.execute(
                f"SELECT 1 FROM {table} WHERE generation_id=? AND creator_account_id{comparison}? LIMIT 1",
                (generation_id, account_id),
            ).fetchone()
            if foreign is not None:
                raise GraphReferentialIntegrityError("projection_account_mismatch")


def verify_generation_values(generation, values):
    """Check recomputed values against their exact persisted generation identity."""
    projection = values["projection"]
    if (
        projection.account_ref != generation["creator_account_id"]
        or projection.source_revision != int(generation["canonical_revision"])
        or projection.pipeline_revision != generation["pipeline_revision"]
        or projection.pipeline_config_digest
        != generation["pipeline_config_digest"]
        or projection.canonical_content_digest
        != generation["canonical_content_digest"]
        or projection.graph_digest != values["graph_digest"]
        or pipeline_identity_digest(projection)
        != generation["pipeline_identity_digest"]
        or projection.pipeline_identity_digest
        != generation["pipeline_identity_digest"]
    ):
        raise ProjectionValidationError("projection_identity_invalid")
    if generation["status"] != "building" and (
        values["projection_digest"] != generation["projection_digest"]
        or values["graph_digest"] != generation["graph_digest"]
        or values["node_count"] != int(generation["node_count"])
        or values["edge_count"] != int(generation["edge_count"])
    ):
        raise ProjectionValidationError("projection_digest_invalid")


def _materialize_verified_projection(db, generation, check):
    """Read projection data from an independently checked snapshot."""
    from app.analytics.graph_analysis_facts import descriptor_values, read_verified_conversation
    from app.analytics.projection_verification import read_projection_model

    generation_id = generation["generation_id"]
    account = generation["creator_account_id"]
    raw = db.execute("SELECT document_json FROM analytics_projections WHERE generation_id=? AND creator_account_id=?",
                     (generation_id, account)).fetchone()
    projection = read_projection_model(raw["document_json"])
    if "graph_layout" in generation.keys() and generation["graph_layout"] == "analysis":
        if db.execute("PRAGMA user_version").fetchone()[0] < 46:
            return recompute_generation(db, generation_id, check=check)["projection"]
        from app.analytics.graph_analysis_versions import hydrate
        projection = hydrate(db, generation_id, projection)
        descriptors = descriptor_values(item.model_dump(mode="json") for item in projection.analyzers)
        messages = []
        for metrics in projection.conversation_metrics:
            conversation = read_verified_conversation(db, generation_id, metrics, descriptors, check)
            messages.extend(item.enrichment for item, _ in conversation.rows)
    else:
        return projection
    check()
    return projection.model_copy(update={"message_enrichments": messages})


def recompute_generation(
    connection: sqlite3.Connection,
    generation_id: str,
    *,
    check: Callable[[], None] | None = None,
    materialize_graph: bool = False,
    materialize_projection: bool = True,
    cache_kib: int = GENERATION_VERIFICATION_CACHE_KIB,
    analysis_parent=None,
    capture_analysis=False,
) -> dict[str, object]:
    """Verify stored data with a connection-local page-cache target."""

    startup_count("persisted_recomputations")
    startup_count("materialized_projections", int(materialize_projection))
    startup_count("materialized_graphs", int(materialize_graph))
    with startup_span("startup.full_recomputation", generation_id=generation_id,
                      materialize_projection=materialize_projection, materialize_graph=materialize_graph), generation_verification_cache(connection, cache_kib=cache_kib):
        return _recompute_generation(connection, generation_id, check=check,
                                     materialize_graph=materialize_graph,
                                     materialize_projection=materialize_projection, analysis_parent=analysis_parent,
                                     capture_analysis=capture_analysis)


def _recompute_generation(
    connection: sqlite3.Connection,
    generation_id: str,
    *,
    check: Callable[[], None] | None = None,
    materialize_graph: bool = False,
    materialize_projection: bool = True,
    analysis_parent=None,
    capture_analysis=False,
) -> dict[str, object]:
    """Recompute all row-derived validation values; stored digest fields are ignored."""

    run_check = check or (lambda: None)
    run_check()
    generation = connection.execute(
        "SELECT * FROM projection_generations WHERE generation_id=?",
        (generation_id,),
    ).fetchone()
    if generation is None:
        raise KeyError("projection_generation_missing")
    if '+nlp.snapshot.v1' in generation['pipeline_revision']:
        raise ProjectionValidationError('retired projection format')
    run_check()
    account_id = generation["creator_account_id"]
    projection_row = connection.execute(
        """
        SELECT * FROM analytics_projections
        WHERE generation_id=? AND creator_account_id=?
        """,
        (generation_id, account_id),
    ).fetchone()
    if projection_row is None:
        raise ProjectionValidationError("projection document is missing")
    if materialize_graph and not materialize_projection:
        raise ValueError("projection_materialization_required")

    from app.analytics.projection_verification import verify_projection_document
    if "graph_layout" in generation.keys() and generation["graph_layout"] == "analysis":
        from app.analytics.graph_analysis_verification import verify_analysis

        return verify_analysis(connection, generation, projection_row, run_check, parent=analysis_parent,
                               capture=capture_analysis and connection.execute("PRAGMA user_version").fetchone()[0] >= 46,
                               materialize_graph=materialize_graph,
                               materialize_projection=materialize_projection)
    verified_document = verify_projection_document(
        projection_row["document_json"], check=run_check, materialize=materialize_projection,
    )
    projection = verified_document.projection if materialize_projection else verified_document.header
    first_source_at = verified_document.first_source_at
    projection_digest = verified_document.digest
    run_check()
    if (
        projection_digest != projection.projection_digest
        or projection_digest != projection_row["content_digest"]
        or projection.pipeline_revision != projection_row["pipeline_revision"]
        or projection.pipeline_config_digest
        != projection_row["pipeline_config_digest"]
        or projection.canonical_content_digest
        != generation["canonical_content_digest"]
        or projection.account_ref != generation["creator_account_id"]
        or projection.graph.account_ref != generation["creator_account_id"]
        or projection.pipeline_identity_digest
        != generation["pipeline_identity_digest"]
    ):
        raise ProjectionValidationError("projection row digest differs")
    from app.analytics.graph_verification import verify_graph_rows

    _validate_generation_links(connection, generation_id, account_id, run_check)
    verified = verify_graph_rows(connection, generation_id, account_id, materialize=materialize_graph, check=run_check)
    node_counts, edge_counts = verified.node_counts, verified.edge_counts
    graph_digest = (verified.segment_root if GRAPH_SEGMENT_ROOT_PIPELINE_REVISION in projection.pipeline_revision
                    else verified.digest)
    node_count, edge_count = sum(node_counts.values()), sum(edge_counts.values())
    run_check()
    if projection.graph_digest != graph_digest:
        raise ProjectionValidationError("graph document digest differs")
    stats = connection.execute(
        """
        SELECT * FROM graph_partition_stats
        WHERE generation_id=? AND creator_account_id=?
        """,
        (generation_id, account_id),
    ).fetchone()
    if (
        stats is None
        or int(stats["source_revision"]) != projection.source_revision
        or int(stats["node_count"]) != node_count
        or int(stats["edge_count"]) != edge_count
        or stats["graph_digest"] != graph_digest
        or projection.graph.node_count != node_count
        or projection.graph.edge_count != edge_count
    ):
        raise ProjectionValidationError("graph row coverage or digest differs")
    run_check()
    if projection.graph.node_counts_by_kind != dict(sorted(node_counts.items())):
        raise ProjectionValidationError("node-kind coverage differs")
    if projection.graph.edge_counts_by_relation != dict(sorted(edge_counts.items())):
        raise ProjectionValidationError("edge-kind coverage differs")
    return {
        "projection": projection,
        "first_source_at": first_source_at,
        "nodes": verified.nodes,
        "edges": verified.edges,
        "projection_digest": projection_digest,
        "graph_digest": graph_digest,
        "node_count": node_count,
        "edge_count": edge_count,
    }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("projection_time_timezone_required")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _check_operation_budget(
    deadline: float | None,
    cancellation_check: CancellationCheck | None,
) -> None:
    check_cancelled(cancellation_check)
    if deadline is not None and time.monotonic() > deadline:
        raise GraphDeadlineExceeded("graph_deadline_exceeded")


def _projection_digest(projection: AnalyticsProjection) -> str:
    return projection_content_digest(projection)
