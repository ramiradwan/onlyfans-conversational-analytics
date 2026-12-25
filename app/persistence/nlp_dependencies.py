"""Encrypted dependency authority and restart intents, independent of data cache."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager

from app.core.readiness import Listeners
from app.nlp.profiles import canonical_bytes, artifact_closure_digest, read_profile
from app.nlp.release_catalog import canonical, require, MAX_PROFILES

model_changes = Listeners()  # For the pages that show the model.


class DependencyPersistence:
    def __init__(self, authentication):
        self.authentication = authentication
        self.model_stage = None
        self.model_revision = 0
        self.database = authentication.database
        self.gate = self.database.dependency_authority_gate

    def read_epoch(self):
        return self.authentication.read_epoch().value

    @staticmethod
    def _authority(db):
        row = db.execute('SELECT * FROM nlp_dependency_authority WHERE singleton=1').fetchone()
        require(row is not None, 'nlp_authority_missing')
        require(hashlib.sha256(row['state_json'].encode()).hexdigest() == row['state_sha256'])
        return json.loads(row['state_json'])

    @contextmanager
    def recovery_visibility(self, profile_digest, *, expected=None):
        """Fence a read reconstruction commit without admitting execution."""
        with self.gate, self.database.transaction() as db:
            state = self._authority(db)
            require(state['schema'] == 'nlp-dependency-authority.v1'
                    and type(state['epoch']) is int and state['epoch'] >= 0
                    and type(state['withdrawals']) is list, 'nlp_authority_missing')
            require(state['trust_sha256'] is not None, 'nlp_authority_missing')
            require(profile_digest not in state['withdrawals'], 'nlp_profile_withdrawn')
            read_epoch = self.authentication.read_epoch(db).value
            barrier = (state['epoch'], state['trust_sha256'], state['catalog_sha256'], tuple(state['withdrawals']), read_epoch)
            require(expected is None or barrier == expected, 'nlp_recovery_authority_changed')
            yield barrier
            require(self._authority(db) == state, 'nlp_recovery_authority_changed')

    def initialize(self, trust_sha256):
        with self.database.transaction() as db:
            row = db.execute('SELECT * FROM nlp_dependency_authority WHERE singleton=1').fetchone()
            if row is None:
                # Schema sentinel distinguishes first use from lost authority.
                raise ValueError('nlp_authority_missing')
            value = json.loads(row['state_json'])
            require(hashlib.sha256(row['state_json'].encode()).hexdigest() == row['state_sha256'])
            require(value['trust_sha256'] in (None, trust_sha256), 'nlp_trust_changed')
            if value['trust_sha256'] is None:
                value['trust_sha256'] = trust_sha256
                self._save(db, value)
            return value

    @staticmethod
    def _save(db, state):
        raw = canonical(state)
        require(len(raw) <= 4 * 1024 * 1024)
        cursor = db.execute('UPDATE nlp_dependency_authority SET state_json=?,state_sha256=? WHERE singleton=1',
                            (raw.decode(), hashlib.sha256(raw).hexdigest()))
        require(cursor.rowcount == 1, 'nlp_authority_missing')

    def authority(self, *, connections=None):
        with self.gate, self.database.read(connections=connections) as db:
            return self._authority(db)

    def update(self, transform):
        with self.gate, self.database.transaction() as db:
            row = db.execute('SELECT * FROM nlp_dependency_authority WHERE singleton=1').fetchone()
            require(row is not None, 'nlp_authority_missing')
            require(hashlib.sha256(row['state_json'].encode()).hexdigest() == row['state_sha256'])
            state = transform(json.loads(row['state_json']))
            self._save(db, state)
            return state

    def operations(self):
        with self.database.read() as db:
            return [json.loads(r[0]) for r in db.execute('SELECT document FROM nlp_dependency_operations ORDER BY operation_id')]

    def acquisition_snapshot(self):
        """Read authority and operation journals from one short SQLite snapshot."""
        with self.gate, self.database.read() as db:
            db.execute('BEGIN')
            try:
                state = self._authority(db)
                operations = [json.loads(r[0]) for r in db.execute(
                    'SELECT document FROM nlp_dependency_operations ORDER BY operation_id')]
                return state, operations
            finally:
                db.rollback()

    def operation(self, value):
        raw = canonical(value)
        require(len(raw) <= 1024 * 1024)
        with self.database.transaction() as db:
            db.execute("DELETE FROM nlp_dependency_operations WHERE operation_id IN "
                "(SELECT operation_id FROM nlp_dependency_operations WHERE "
                "json_extract(document,'$.state') IN ('complete','refused','cancelled') "
                "AND coalesce(json_extract(document,'$.in_flight'),0)=0 "
                "ORDER BY operation_id LIMIT max(0,(SELECT count(*) FROM nlp_dependency_operations)-30))")
            exists = db.execute('SELECT 1 FROM nlp_dependency_operations WHERE operation_id=?', (value['id'],)).fetchone()
            require(exists or db.execute('SELECT count(*) FROM nlp_dependency_operations').fetchone()[0] < 32,
                    'nlp_operation_limit')
            db.execute('INSERT INTO nlp_dependency_operations VALUES(?,?) ON CONFLICT(operation_id) '
                       'DO UPDATE SET document=excluded.document', (value['id'], raw.decode()))

        if value['kind'] == 'acquire':
            self.model_stage = value['id'], value['state'], value.get('in_flight', False)
            self.tell_model_change()

    def tell_model_change(self):
        self.model_revision += 1
        model_changes.tell()

    def install(self, profile, closure, *, planned=False):
        raw = canonical_bytes(profile)
        with self.database.transaction() as db:
            # Removed cache metadata is disposable; authority tombstones are separate.
            db.execute("DELETE FROM nlp_dependency_profiles WHERE state='removed' AND digest<>?",
                       (profile.identity_digest(),))
            exists = db.execute('SELECT 1 FROM nlp_dependency_profiles WHERE digest=?', (profile.identity_digest(),)).fetchone()
            require(exists or db.execute('SELECT count(*) FROM nlp_dependency_profiles').fetchone()[0] < MAX_PROFILES,
                    'nlp_profile_limit')
            state = 'planned' if planned else 'available'
            if planned:
                db.execute("INSERT INTO nlp_dependency_profiles VALUES(?,?,?,?) ON CONFLICT(digest) "
                           "DO UPDATE SET state=CASE WHEN state='removed' THEN 'planned' ELSE state END",
                           (profile.identity_digest(), raw, closure, state))
            else:
                db.execute("INSERT INTO nlp_dependency_profiles VALUES(?,?,?,?) ON CONFLICT(digest) "
                           "DO UPDATE SET state='available'", (profile.identity_digest(), raw, closure, state))

    def profiles(self):
        with self.database.read() as db:
            rows = db.execute('SELECT * FROM nlp_dependency_profiles').fetchall()
        values = []
        for row in rows:
            profile = read_profile(bytes(row['document']))
            require(profile.identity_digest() == row['digest'] and artifact_closure_digest(tuple(
                a for a in profile.artifacts if a.role in ('weights','tokenizer','configuration'))) == row['closure_digest'],
                'nlp_profile_storage')
            values.append((profile, row['closure_digest'], row['state']))
        return values

    def removed(self, digest):
        with self.database.transaction() as db:
            db.execute("UPDATE nlp_dependency_profiles SET state='removed' WHERE digest=?", (digest,))

    def removing(self, closure):
        with self.database.transaction() as db:
            db.execute("UPDATE nlp_dependency_profiles SET state='removing' WHERE closure_digest=?", (closure,))
