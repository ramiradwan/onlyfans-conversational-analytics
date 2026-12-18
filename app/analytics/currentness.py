"""Bounded currentness proofs for scheduler reconciliation of unchanged content."""

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import RLock
from typing import Callable
import time

from app.analytics.cancellation import check_cancelled
from app.analytics.identity import CanonicalIdentity
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS, same_pipeline
from app.analytics.opaque_refs import account_ref
from app.analytics.validation_receipt import content_stamp, generation_binding

MAX_CURRENTNESS = 8
CURRENTNESS_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class CurrentnessProof:
    snapshot: tuple
    expires_at: float
    source_due_at: datetime | None


class GenerationCurrentness:
    def __init__(self, *, monotonic=time.monotonic):
        self.clock = monotonic
        self.entries: OrderedDict[str, CurrentnessProof] = OrderedDict()
        self.lock = RLock()

    def _snapshot(self, store, account, identity, revision, config):
        with store.database.read() as db:
            db.execute('BEGIN')
            row = db.execute("""SELECT * FROM projection_generations
                WHERE creator_account_id=? AND status='active'""", (account_ref(account),)).fetchone()
            if (row is None or db._secured_file_identity != store._opening_file_identity
                    or row['canonical_revision'] != identity.revision
                    or row['canonical_content_digest'] != identity.content_digest
                    or not same_pipeline(row['pipeline_revision'], revision) or row['pipeline_config_digest'] != config):
                return None
            if '+nlp.snapshot.v1' in row['pipeline_revision']:
                return None
            witness = store.activation.get(row['generation_id'])
            if (not store._intent_matches(row, witness, require_completed=True)
                    or witness.creator_account_id != account):
                return None
            stamp = content_stamp(db)
            binding = generation_binding(row)
            return row['generation_id'], binding, stamp, witness

    def checked_predecessor(self, key, snapshot, retention_clock):
        """Share the exact verified binding with a subsequent candidate build."""
        if snapshot[2] is None:
            return False
        with self.lock:
            proof = self.entries.get(key)
            return (proof is not None and proof.snapshot == snapshot
                    and self.clock() < proof.expires_at
                    and (proof.source_due_at is None or proof.source_due_at > retention_clock()))

    def matches(self, store, account: str, identity: CanonicalIdentity, revision: str,
                config: str, retention_clock: Callable[[], datetime], *,
                cancellation_check=None, confirm_identity=None) -> bool:
        """Reuse a checked positive result only while its actual storage stamp matches."""

        check_cancelled(cancellation_check)
        startup_reader = getattr(store, '_startup_projection', None)
        startup = (startup_reader(account, identity, retention_clock, materialize=False,
                                  cancellation_check=cancellation_check,
                                  confirm_identity=confirm_identity) if callable(startup_reader) else None)
        snapshot = self._snapshot(store, account, identity, revision, config)
        if snapshot is None:
            return False
        if startup is not None:
            return startup[0] == snapshot[0]
        key = account_ref(account)
        with self.lock:
            for expired in [key for key, value in self.entries.items()
                            if self.clock() >= value.expires_at]:
                self.entries.pop(expired, None)
            proof = self.entries.get(key)
            if (proof is not None and snapshot[2] is not None
                    and proof.snapshot == snapshot):
                if proof.source_due_at is not None and proof.source_due_at <= retention_clock():
                    self.entries.pop(key, None)
                    return False
                self.entries.move_to_end(key)
                return True
            self.entries.pop(key, None)
        values = store._validate_persisted_generation(
            snapshot[0], materialize_projection=False, cancellation_check=cancellation_check,
            capture_publication=True,
        )
        if not store._verified_publication_is_live(values['publication'], account, identity,
                                                   confirm_identity=confirm_identity):
            return False
        first = values['first_source_at']
        due = first + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS) if first else None
        if due is not None and due <= retention_clock():
            return False
        after = self._snapshot(store, account, identity, revision, config)
        check_cancelled(cancellation_check)
        if after is None or after[:2] != snapshot[:2] or after[3] != snapshot[3]:
            return False
        if after == snapshot and snapshot[2] is not None:
            with self.lock:
                self.entries[key] = CurrentnessProof(snapshot, self.clock() + CURRENTNESS_SECONDS, due)
                self.entries.move_to_end(key)
                while len(self.entries) > MAX_CURRENTNESS:
                    self.entries.popitem(last=False)
        return True
