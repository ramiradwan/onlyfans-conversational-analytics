"""Invented typed results against real canonical and disposable SQLite stores."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
import hashlib
import json
from pathlib import Path
import random
from uuid import UUID, uuid4
import zlib

import pytest

from app.analytics.canonical_source import read_transaction_evidence
from app.analytics.nlp_contribution_sources import ContributionSourceGuard
from app.analytics.nlp_findings_store import source_binding
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.core.config import settings
from app.models.knowledge_contributions import (
    AttemptToken, CapabilityBinding, ContributionManifest, InputIdentity, JobSpec, SourceMemberSpec, inventory_digest, members_digest, record_digest,
)
from app.nlp import v2
from app.nlp.profiles import canonical_bytes, read_profile
from app.persistence import sqlite_api
from app.persistence.backup import SQLiteBackupError, backup_canonical_database, restore_backup, restore_backup_pair, verify_backup
from app.persistence.contributions import ContributionRepository, retire_expired, retire_scope, storage_high_water
from app.persistence.text_analysis_preview import TextAnalysisPreviewStore
from app.persistence.retention import CreatorVaultRetention
from app.persistence.retention_restore import restore_canonical_with_deletion_barriers
from app.security.runtime_policy import AuthContext, AuthorizationEpoch, IdentityAccountAuthority, RuntimePolicy
from tests.continuous_analytics_fixture import ACCOUNT, content_identity, NOW, make_fixture, cleanup

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
PROFILE = Path(__file__).resolve().parents[1] / 'shared/nlp/v2/fixtures/joint-profile.json'


def make_data(tmp_path, now=NOW, *, fixture=None, schema=()):
    f = fixture if fixture is not None else make_fixture(tmp_path, conversations=1, messages=2, now=now, schema=schema)
    profile = read_profile(PROFILE.read_bytes())
    policy = RuntimePolicy(AuthContext('principal', ACCOUNT, 'creator'), AuthorizationEpoch(1),
        identity_authority=IdentityAccountAuthority('organization', 'installation', 'key', 'jkt', (), ()))
    repository = ContributionRepository(f.repositories.database, source_guard=ContributionSourceGuard(), clock=lambda: f.clock.now.timestamp())
    budget = QuestionBudget(QuestionLimits(max_records=100_000, wall_clock_ms=30_000))
    with f.repositories.database.read() as db:
        sources = [read_transaction_evidence(db, ACCOUNT, {'conversation_id': 'chat-0', 'message_id': f'm-0-{i}'}, budget, now=now)
                   for i in range(2)]
    identity = content_identity(f.source)
    members = [SourceMemberSpec(ordinal=i, location=s.location.model_dump(), source=source_binding(s), source_revision=s.source_revision,
                               text_sha256=hashlib.sha256(s.text.encode()).hexdigest()) for i, s in enumerate(sources)]
    job_id = str(uuid4())
    spec = JobSpec(request_id=job_id, job_id=job_id, contribution_id=str(uuid4()), installation_id='installation',
        organization_id='organization', creator_account_id=ACCOUNT,
        capability=CapabilityBinding(capability_id='invented', artifact_family='invented-results', artifact_major=1,
            object_sha256='1' * 64, object_reference_id='invented-reference', profile_id='invented', profile_sha256='2' * 64),
        parameter_sha256='3' * 64, policy_identity_sha256='4' * 64,
        algorithm_artifacts_sha256='5' * 64, model_or_rules_identity_sha256='6' * 64,
        input=InputIdentity(canonical_revision=identity.revision,
            canonical_content_sha256=identity.content_digest.removeprefix('sha256:'),
            inventory_sha256=inventory_digest(members), source_count=len(members)),
        algorithm_profile_sha256=profile.identity_digest())
    frames = []
    for source in sources:
        tasks = []
        for binding in profile.bindings:
            component = profile.component(binding.component_id)
            task = dict(task=binding.task, outcome='assessed_no_match', reason='none', findings=[],
                        coverage=dict(source_codepoints=len(source.text), examined=[dict(start=0, end=len(source.text))],
                                      excluded=[], limits_reached=[]))
            tasks.append(dict(source=source_binding(source).model_dump(), profile_sha256=profile.identity_digest(),
                result=dict(component_id=component.component_id, component_sha256=component.identity_digest(),
                            text_sha256=hashlib.sha256(source.text.encode()).hexdigest(), payload=task)))
        frames.append(v2.EnrichmentRecord(source=source_binding(source), profile=profile,
                     analyzed_at='2026-09-18T12:00:00Z', tasks=tuple(v2.StoredTask.model_validate_json(json.dumps(t)) for t in tasks)).model_dump_json().encode())
    yield f, repository, spec, members, profile, frames, policy
    cleanup(f)


@pytest.fixture
def data(tmp_path):
    yield from make_data(tmp_path)


@pytest.fixture
def current_data(tmp_path, analytics_schema):
    # The default runtime measures retention on the wall clock, so the sources are dated from it too.
    yield from make_data(tmp_path, datetime.now(timezone.utc), schema=analytics_schema)


@pytest.fixture
def fractional_data(tmp_path, analytics_schema):
    now = datetime.now(timezone.utc).replace(microsecond=250) - timedelta(seconds=1)
    yield from make_data(tmp_path, now, schema=analytics_schema)


@pytest.fixture
def late_fraction_data(tmp_path, analytics_schema):
    now = datetime.now(timezone.utc).replace(microsecond=999999) - timedelta(seconds=1)
    yield from make_data(tmp_path, now, schema=analytics_schema)


def create(data):
    _, repo, spec, members, profile, _, policy = data
    return repo.create_job(spec, members, profile_bytes=profile.model_dump_json().encode(), policy=policy)


def seal(data):
    (_, repo, _, _, _, _, policy), token = stage_compact(data)
    return token, repo.commit(token, policy=policy)


def test_archive_migration_preserves_existing_seal_and_proofs(tmp_path, monkeypatch):
    from functools import partial
    from shutil import copyfile
    from app.persistence.database import capacity_values
    from app.persistence.migrations import CanonicalMigrationRunner
    from tests import continuous_analytics_fixture as fixtures

    previous = tmp_path / 'old'
    previous.mkdir()
    for path in (Path(__file__).parents[1] / 'app/persistence/sql').glob('*.sql'):
        if int(path.name[:4]) < 49:
            copyfile(path, previous / path.name)
    with monkeypatch.context() as patch:
        patch.setattr(fixtures, 'create_canonical_repositories',
                      partial(fixtures.create_canonical_repositories, migrations_dir=previous))
        fixture = make_data(tmp_path)
        data = next(fixture)
    try:
        _, repo, spec, *_, policy = data
        _, manifest = seal(data)
        with repo.database.read() as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == 48
            header = tuple(db.execute('SELECT * FROM knowledge_seals').fetchone())
            payloads = [tuple(row) for row in db.execute('SELECT * FROM knowledge_results ORDER BY ordinal')]
            before = capacity_values(db, 'canonical_capacity')
        CanonicalMigrationRunner(repo.database).run()
        with repo.database.read() as db:
            assert tuple(db.execute('SELECT * FROM knowledge_seals').fetchone()) == (*header, 90)
            assert [tuple(row) for row in db.execute('SELECT * FROM knowledge_results ORDER BY ordinal')] == payloads
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            assert capacity_values(db, 'canonical_capacity') == before
        assert repo.get_committed(spec.contribution_id, policy=policy) == manifest
    finally:
        next(fixture, None)


def test_closing_gate_retires_results_issued_for_a_longer_archive(data, monkeypatch):
    f, repo, spec, *_, policy = data
    monkeypatch.setenv('OFCA_CREATOR_VAULT_INDEFINITE_GATE', 'open')
    archive = CreatorVaultRetention(repo.database, clock=lambda: f.clock.now)
    archive.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='one-year')
    # Rebuild the fixture identity after the policy change, before issuing the proof.
    identity = content_identity(f.source)
    members = [member.model_copy(update={'source_revision': identity.revision}) for member in data[3]]
    updated = spec.input.model_copy(update=dict(canonical_revision=identity.revision,
        canonical_content_sha256=identity.content_digest.removeprefix('sha256:'),
        inventory_sha256=inventory_digest(members)))
    spec = spec.model_copy(update={'input': updated})
    _, manifest = seal((f, repo, spec, members, *data[4:]))
    f.clock.now += timedelta(days=100)
    assert repo.get_committed(spec.contribution_id, policy=policy) == manifest
    monkeypatch.setenv('OFCA_CREATOR_VAULT_INDEFINITE_GATE', 'closed')
    with repo.database.transaction() as db:
        retire_expired(db, f.clock.now, ACCOUNT, source_sweep=True)
        assert not db.execute('SELECT 1 FROM knowledge_results').fetchone()
        assert db.execute('SELECT 1 FROM account_messages WHERE is_deleted=0').fetchone()
    monkeypatch.setenv('OFCA_CREATOR_VAULT_INDEFINITE_GATE', 'open')
    with pytest.raises(ValueError, match='knowledge_contribution_unavailable'):
        repo.get_committed(spec.contribution_id, policy=policy)


def test_archive_extension_preserves_the_original_sealed_deadline(data, monkeypatch):
    monkeypatch.setenv('OFCA_CREATOR_VAULT_INDEFINITE_GATE', 'open')
    f, repo, spec, *_, policy = data
    _, manifest = seal(data)
    archive = CreatorVaultRetention(repo.database, clock=lambda: f.clock.now)
    archive.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='one-year')
    f.clock.now = datetime.fromtimestamp(manifest.source_valid_until, timezone.utc)
    with repo.database.transaction() as db:
        retire_expired(db, f.clock.now, ACCOUNT)
    assert repo.get_committed(spec.contribution_id, policy=policy) == manifest
    archive.set_policy(ACCOUNT, 'indefinite_until_delete', creator_action_ref='no-limit')
    f.clock.now += timedelta(days=3 * 365)
    with repo.database.transaction() as db:
        retire_expired(db, f.clock.now)
    assert repo.get_committed(spec.contribution_id, policy=policy) == manifest
    archive.set_policy(ACCOUNT, 'finite', finite_horizon_days=90, creator_action_ref='shorten')
    with repo.database.read() as db:
        assert db.execute('SELECT count(*) FROM knowledge_results').fetchone()[0] == 0


def test_saved_legacy_job_validates_and_commits(data):
    from app.analytics.identity import canonical_identity
    from tests.continuous_analytics_fixture import legacy_model

    f, repo, spec, members, profile, frames, policy = data
    legacy = canonical_identity(legacy_model(f.source)).content_digest.removeprefix("sha256:")
    assert legacy != spec.input.canonical_content_sha256
    saved = spec.model_copy(update={"input": spec.input.model_copy(update={"canonical_content_sha256": legacy})})
    restored = JobSpec.model_validate_json(saved.model_dump_json())
    seal((f, repo, restored, members, profile, frames, policy))
    assert repo.get_committed(spec.contribution_id, policy=policy)


def durable_frame(raw):
    return v2.encode_record(v2.read_record(raw), reference_profile=True)


def seal_legacy(data):
    """Populate an origin from before the legacy insert was closed."""
    staged = stage_compact(data)
    with data[1].database.transaction() as db:
        return staged[1], legacy_commit(db, staged)


@pytest.fixture
def compact(current_data):
    return stage_compact(current_data)


def stage_compact(data, *, lease_seconds=60):
    create(data)
    _, repo, spec, _, _, frames, policy = data
    token = repo.claim_attempt(spec.job_id, expected_fence=0, lease_seconds=lease_seconds, policy=policy)
    for ordinal, frame in enumerate(frames):
        repo.stage_member(token, ordinal, frame, policy=policy)
    return data, token


def insert_compact_row(db, table, values, *, replace=False):
    insert = 'INSERT OR REPLACE' if replace else 'INSERT'
    db.execute(f'{insert} INTO {table} ({",".join(values)}) VALUES ({",".join("?" for _ in values)})',
               tuple(values.values()))


def compact_header(db, compact):
    (fixture, _, spec, members, profile, _, _), token = compact
    job = db.execute('SELECT * FROM knowledge_jobs WHERE job_id=?', (spec.job_id,)).fetchone()
    now = fixture.clock.now.timestamp()
    return dict(job_id=spec.job_id, contribution_id=spec.contribution_id, installation_id=spec.installation_id,
                organization_id=spec.organization_id, creator_account_id=spec.creator_account_id,
                account_ref=members[0].source.account_scope if members else 'unused-empty-group-ref',
                spec_sha256=job['spec_sha256'],
                spec_z=zlib.compress(job['spec']), profile_sha256=profile.identity_digest(), authorization_epoch=1,
                sealing_attempt_fence=token.attempt_fence, sealing_job_attempt_id=token.job_attempt_id,
                member_count=len(members), source_valid_until=now + 90 if members else None,
                created_at=job['created_at'], sealed_at=now,
                manifest_sha256='1' * 64, seal_sha256='2' * 64)


def compact_profile(db, compact):
    profile = compact[0][4]
    digest = profile.identity_digest()
    if not db.execute('SELECT 1 FROM knowledge_result_profiles WHERE digest=?', (digest,)).fetchone():
        insert_compact_row(db, 'knowledge_result_profiles', dict(digest=digest, document=canonical_bytes(profile)))


def compact_member(db, compact, ordinal):
    (_, _, spec, members, profile, frames, _), _ = compact
    row = db.execute('SELECT s.participant_id,m.identity,m.producing_attempt_fence,m.producing_job_attempt_id '
                     'FROM knowledge_sources s JOIN knowledge_members m USING(job_id,ordinal) '
                     'WHERE job_id=? AND ordinal=?', (spec.job_id, ordinal)).fetchone()
    member = members[ordinal]
    payload = json.loads(frames[ordinal])
    payload.pop('profile')
    payload.update(schema_version='nlp-result.v4', profile_sha256=profile.identity_digest())
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')
    return dict(job_id=spec.job_id, ordinal=ordinal, creator_account_id=spec.creator_account_id,
                conversation_id=member.location.conversation_id, message_id=member.location.message_id,
                participant_id=row['participant_id'], source_ref=member.source.source_ref,
                source_version=member.source.source_version, source_revision=member.source_revision,
                text_sha256=member.text_sha256, source_member_sha256=json.loads(row['identity'])['source_member_sha256'],
                record_sha256=hashlib.sha256(raw).hexdigest(),
                producing_attempt_fence=row['producing_attempt_fence'],
                producing_job_attempt_id=row['producing_job_attempt_id'], payload=raw)


def insert_compact(db, compact, *, cleanup=True):
    compact_profile(db, compact)
    header = compact_header(db, compact)
    insert_compact_row(db, 'knowledge_seals', header)
    for ordinal in range(header['member_count']):
        insert_compact_row(db, 'knowledge_results', compact_member(db, compact, ordinal))
    if cleanup:
        db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (header['job_id'],))
    return header


@pytest.mark.parametrize('foreign', (False, True))
def test_seal_rejects_missing_or_foreign_attempt(compact, foreign):
    (_, repo, spec, members, profile, _, policy), _ = compact
    attempt_id = str(uuid4())
    if foreign:
        other_id = str(uuid4())
        other = spec.model_copy(update=dict(job_id=other_id, request_id=other_id, contribution_id=str(uuid4())))
        repo.create_job(other, members, profile_bytes=canonical_bytes(profile), policy=policy)
        attempt_id = repo.claim_attempt(other_id, expected_fence=0, lease_seconds=60, policy=policy).job_attempt_id
    with repo.database.transaction() as db:
        compact_profile(db, compact)
        header = compact_header(db, compact)
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_seal_unproved'):
            insert_compact_row(db, 'knowledge_seals', dict(header, sealing_job_attempt_id=attempt_id))


@pytest.mark.parametrize('fault', ('owner', 'fence', 'before_claim', 'lease'))
def test_seal_rejects_stale_owner_fence_and_lease(compact, fault):
    (_, repo, spec, *_), token = compact
    with repo.database.transaction() as db:
        compact_profile(db, compact)
        header = compact_header(db, compact)
        if fault == 'owner':
            db.execute('UPDATE knowledge_jobs SET job_attempt_id=? WHERE job_id=?', (str(uuid4()), spec.job_id))
        elif fault == 'fence':
            db.execute('UPDATE knowledge_jobs SET attempt_fence=attempt_fence+1 WHERE job_id=?', (spec.job_id,))
        elif fault == 'before_claim':
            header['sealed_at'] -= 1
        else:
            header.update(sealed_at=token.lease_expires_at)
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_seal_unproved'):
            insert_compact_row(db, 'knowledge_seals', header)


@pytest.mark.parametrize('future', (False, True))
def test_future_or_missing_producer_refused(compact, future):
    (_, repo, spec, *_), token = compact
    with repo.database.transaction() as db:
        compact_profile(db, compact)
        insert_compact_row(db, 'knowledge_seals', compact_header(db, compact))
        attempt = str(uuid4())
        if future:
            fence = token.attempt_fence + 1
            db.execute('INSERT INTO knowledge_attempts VALUES (?,?,?,?)',
                       (spec.job_id, fence, attempt, token.lease_expires_at))
            staged = dict(db.execute('SELECT * FROM knowledge_members WHERE job_id=? AND ordinal=0',
                                     (spec.job_id,)).fetchone())
            db.execute('DELETE FROM knowledge_members WHERE job_id=? AND ordinal=0', (spec.job_id,))
            insert_compact_row(db, 'knowledge_members',
                               dict(staged, producing_attempt_fence=fence, producing_job_attempt_id=attempt))
        row = dict(compact_member(db, compact, 0), producing_job_attempt_id=attempt)
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_member_unproved'):
            insert_compact_row(db, 'knowledge_results', row)


def licensed_receipt(db, compact, *, authority='license', state='committed', context=b'{}', enrollment_id=None):
    (_, _, spec, *_), _ = compact
    header = compact_header(db, compact)
    insert_compact_row(db, 'text_analysis_intents',
                       dict(job_id=spec.job_id, contribution_id=spec.contribution_id,
                            installation_id=spec.installation_id, external_key=spec.job_id if enrollment_id is None else None,
                            creator_account_id=spec.creator_account_id, principal_id='synthetic',
                            authority_kind=authority, reference_id='synthetic', compact_jws_sha256='1' * 64,
                            context=context, meaning_sha256='2' * 64, spec_sha256=header['spec_sha256'],
                            scope_sha256='3' * 64, parameter_sha256='4' * 64, state=state,
                            enrollment_id=enrollment_id, slot_sha256='5' * 64 if enrollment_id else None,
                            preview_selection_policy=b'{}' if authority == 'preview' else None,
                            confirmation=b'{}', created_at=header['created_at']))


def begin_compact_seal(db, compact, **overrides):
    compact_profile(db, compact)
    header = dict(compact_header(db, compact), **overrides)
    insert_compact_row(db, 'knowledge_seals', header)
    return header


def revisions(db):
    return tuple(db.execute('SELECT change_revision,safety_revision,contribution_revision '
                            'FROM analytics_change_heads WHERE creator_account_id=?', (ACCOUNT,)).fetchone())


def revision_delta(before, after):
    return tuple(end - start for start, end in zip(before, after, strict=True))


def replace_claim_time(db, attempt, claimed_at):
    db.execute('PRAGMA defer_foreign_keys=ON')
    db.execute('DELETE FROM knowledge_attempts WHERE job_id=? AND attempt_fence=?',
               (attempt.job_id, attempt.attempt_fence))
    db.execute('INSERT INTO knowledge_attempts VALUES (?,?,?,?)',
               (attempt.job_id, attempt.attempt_fence, attempt.job_attempt_id, claimed_at))


def reclaim_compact(compact):
    (f, repo, spec, *_, policy), producer = compact
    with repo.database.transaction() as db:
        db.execute('UPDATE knowledge_jobs SET lease_expires_at=? WHERE job_id=?',
                   (f.clock.now.timestamp() - 1, spec.job_id))
    sealer = repo.claim_attempt(spec.job_id, expected_fence=producer.attempt_fence, lease_seconds=60, policy=policy)
    return compact[0], sealer


def test_result_refuses_claim_after_seal(compact):
    (_, repo, *_), token = compact
    with repo.database.transaction() as db:
        header = begin_compact_seal(db, compact)
        db.execute('SAVEPOINT later_claim')
        replace_claim_time(db, token, header['sealed_at'] + 1)
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_member_unproved'):
            insert_compact_row(db, 'knowledge_results', compact_member(db, compact, 0))
        db.execute('ROLLBACK TO later_claim')
        db.execute('RELEASE later_claim')
        for ordinal in range(header['member_count']):
            insert_compact_row(db, 'knowledge_results', compact_member(db, compact, ordinal))


@pytest.mark.parametrize('claim', ('invalid', -float('inf'), float('inf')))
def test_result_refuses_malformed_earlier_producer_claim(current_data, claim):
    compact = stage_compact(current_data)
    (_, repo, *_), producer = compact
    work = reclaim_compact(compact)
    with repo.database.transaction() as db:
        begin_compact_seal(db, work)
        replace_claim_time(db, producer, claim)
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_member_unproved'):
            insert_compact_row(db, 'knowledge_results', compact_member(db, work, 0))


def test_seal_refuses_infinite_expiry_before_retention_and_high_water(current_data):
    compact = stage_compact(current_data)
    (f, repo, *_), _ = compact
    with repo.database.transaction() as db:
        with pytest.raises(sqlite_api.IntegrityError):
            begin_compact_seal(db, compact, source_valid_until=float('inf'))
        retire_expired(db, f.clock.now + timedelta(days=100))
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert storage_high_water(db)['rows'] > 0


@pytest.mark.parametrize(('field', 'value'), (
    ('lease_expires_at', 'invalid'), ('lease_expires_at', float('inf')), ('claimed_at', -float('inf')),
))
def test_seal_refuses_invalid_attempt_times(compact, field, value):
    (_, repo, spec, *_), token = compact
    with repo.database.transaction() as db:
        compact_profile(db, compact)
        if field == 'claimed_at':
            db.execute('PRAGMA defer_foreign_keys=ON')
            db.execute('DELETE FROM knowledge_attempts WHERE job_id=?', (spec.job_id,))
            db.execute('INSERT INTO knowledge_attempts VALUES (?,?,?,?)',
                       (spec.job_id, token.attempt_fence, token.job_attempt_id, value))
        else:
            db.execute('UPDATE knowledge_jobs SET lease_expires_at=? WHERE job_id=?', (value, spec.job_id))
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_seal_unproved'):
            insert_compact_row(db, 'knowledge_seals', compact_header(db, compact))


def test_seal_requires_actual_attempt_with_matching_job_fields(compact):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        compact_profile(db, compact)
        header = compact_header(db, compact)
        db.execute('PRAGMA defer_foreign_keys=ON')
        db.execute('SAVEPOINT missing_attempt')
        db.execute('DELETE FROM knowledge_attempts WHERE job_id=?', (spec.job_id,))
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_seal_unproved'):
            insert_compact_row(db, 'knowledge_seals', header)
        db.execute('ROLLBACK TO missing_attempt')
        db.execute('RELEASE missing_attempt')
        insert_compact_row(db, 'knowledge_seals', header)


@pytest.mark.parametrize('missing', ('sealer', 'producer'))
def test_result_requires_both_actual_attempts(compact, missing):
    (_, repo, spec, *_), producer = compact
    compact = reclaim_compact(compact)
    _, sealer = compact
    with repo.database.transaction() as db:
        begin_compact_seal(db, compact)
        row = compact_member(db, compact, 0)
        db.execute('PRAGMA defer_foreign_keys=ON')
        db.execute('SAVEPOINT missing_attempt')
        db.execute('DELETE FROM knowledge_attempts WHERE job_id=? AND attempt_fence=?',
                   (spec.job_id, (sealer if missing == 'sealer' else producer).attempt_fence))
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_member_unproved'):
            insert_compact_row(db, 'knowledge_results', row)
        db.execute('ROLLBACK TO missing_attempt')
        db.execute('RELEASE missing_attempt')
        insert_compact_row(db, 'knowledge_results', row)
        insert_compact_row(db, 'knowledge_results', compact_member(db, compact, 1))


@pytest.mark.parametrize('origin', ('preview_intent', 'preview_output', 'retired', 'legacy_job', 'legacy_contribution'))
def test_compact_insert_rejects_conflicting_origins(compact, origin):
    (_, repo, spec, members, profile, _, policy), token = compact
    legacy_job = spec.job_id
    legacy_attempt = token
    legacy_contribution = str(uuid4())
    if origin == 'legacy_contribution':
        legacy_job = str(uuid4())
        other = spec.model_copy(update=dict(job_id=legacy_job, request_id=legacy_job, contribution_id=str(uuid4())))
        repo.create_job(other, members, profile_bytes=canonical_bytes(profile), policy=policy)
        legacy_attempt = repo.claim_attempt(legacy_job, expected_fence=0, lease_seconds=60, policy=policy)
        legacy_contribution = spec.contribution_id
    with repo.database.transaction() as db, historical_insert(db):
        compact_profile(db, compact)
        header = compact_header(db, compact)
        db.execute('SAVEPOINT conflicting_origin')
        if origin == 'preview_intent':
            licensed_receipt(db, compact, authority='preview')
        elif origin == 'preview_output':
            db.execute('INSERT INTO text_analysis_preview_outputs VALUES (?,?,?,?,?,?)',
                       (spec.contribution_id, spec.job_id, b'{}', '3' * 64, token.attempt_fence, token.job_attempt_id))
        elif origin == 'retired':
            db.execute('INSERT INTO knowledge_retired_intents VALUES (?,?,?)',
                       (spec.installation_id, spec.job_id, header['spec_sha256']))
        else:
            db.execute('INSERT INTO knowledge_contributions VALUES (?,?,?,?,?,?,?)',
                       (legacy_contribution, legacy_job, b'{}', '4' * 64,
                        legacy_attempt.attempt_fence, legacy_attempt.job_attempt_id, header['source_valid_until']))
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_seal_conflict'):
            insert_compact_row(db, 'knowledge_seals', header)
        db.execute('ROLLBACK TO conflicting_origin')
        db.execute('RELEASE conflicting_origin')
        insert_compact_row(db, 'knowledge_seals', header)
        for ordinal in range(header['member_count']):
            insert_compact_row(db, 'knowledge_results', compact_member(db, compact, ordinal))


@pytest.mark.parametrize('identity', ('job', 'contribution'))
def test_legacy_insert_rejects_compact_collision(compact, identity):
    (_, repo, spec, members, profile, _, policy), token = compact
    other_id = str(uuid4())
    other = spec.model_copy(update=dict(job_id=other_id, request_id=other_id, contribution_id=str(uuid4())))
    repo.create_job(other, members, profile_bytes=canonical_bytes(profile), policy=policy)
    other_attempt = repo.claim_attempt(other_id, expected_fence=0, lease_seconds=60, policy=policy)
    with repo.database.transaction() as db, historical_insert(db):
        header = insert_compact(db, compact, cleanup=False)
        attempt = token if identity == 'job' else other_attempt
        contribution_id = other.contribution_id if identity == 'job' else spec.contribution_id
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_origin_conflict'):
            db.execute('INSERT INTO knowledge_contributions VALUES (?,?,?,?,?,?,?)',
                       (contribution_id, attempt.job_id, b'{}', '4' * 64,
                        attempt.attempt_fence, attempt.job_attempt_id, header['source_valid_until']))
        db.execute('INSERT INTO knowledge_contributions VALUES (?,?,?,?,?,?,?)',
                   (other.contribution_id, other.job_id, b'{}', '4' * 64,
                    other_attempt.attempt_fence, other_attempt.job_attempt_id, header['source_valid_until']))


@pytest.mark.parametrize('collision', ('seal', 'ordinal', 'source_ref'))
def test_live_compact_origin_refuses_replace(compact, collision):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        db.execute('PRAGMA recursive_triggers=OFF')
        db.execute('SAVEPOINT staged_locus')
        ordinal = int(collision == 'source_ref')
        key = spec.job_id, ordinal
        staged_source = dict(db.execute('SELECT * FROM knowledge_sources WHERE job_id=? AND ordinal=?', key).fetchone())
        staged_member = dict(db.execute('SELECT * FROM knowledge_members WHERE job_id=? AND ordinal=?', key).fetchone())
        if collision == 'source_ref':
            db.execute('DELETE FROM knowledge_sources WHERE job_id=? AND ordinal=?', key)
        header = begin_compact_seal(db, compact)
        member = compact_member(db, compact, 0)
        insert_compact_row(db, 'knowledge_results', member)
        if collision == 'seal':
            with pytest.raises(sqlite_api.IntegrityError, match='knowledge_seal_conflict'):
                insert_compact_row(db, 'knowledge_seals', header, replace=True)
        else:
            db.execute('DELETE FROM knowledge_sources WHERE job_id=? AND ordinal=0', (spec.job_id,))
            source_ref = member['source_ref'] if collision == 'source_ref' else 'replacement-source'
            insert_compact_row(db, 'knowledge_sources', dict(staged_source, source_ref=source_ref))
            insert_compact_row(db, 'knowledge_members', staged_member)
            candidate = dict(compact_member(db, compact, ordinal), source_ref=source_ref)
            with pytest.raises(sqlite_api.IntegrityError, match='knowledge_member_unproved'):
                insert_compact_row(db, 'knowledge_results', candidate, replace=True)
        db.execute('ROLLBACK TO staged_locus')
        db.execute('RELEASE staged_locus')
        insert_compact(db, compact)


def test_cleanup_is_not_retirement(compact):
    from app.analytics.nlp_report_maintenance import verify_tracking

    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        licensed_receipt(db, compact)
        before = revisions(db)
        insert_compact(db, compact, cleanup=False)
        published = revisions(db)
        assert revision_delta(before, published) == (2, 0, 2)
        db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (spec.job_id,))
        assert revisions(db) == published
        assert not db.execute('SELECT 1 FROM knowledge_jobs').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_retired_intents').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_retirement_epochs').fetchone()
        assert tuple(db.execute('SELECT state,confirmation FROM text_analysis_intents WHERE job_id=?',
                                (spec.job_id,)).fetchone()) == ('committed', b'{}')
        verify_tracking(db, None)


def test_receipts_survive_cleanup_and_retirement(compact):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        licensed_receipt(db, compact)
        header = insert_compact(db, compact)
        before = revisions(db)
        db.execute('INSERT INTO knowledge_retiring VALUES (?)', (spec.job_id,))
        assert revision_delta(before, revisions(db)) == (4, 4, 4)
        assert tuple(db.execute('SELECT * FROM knowledge_retired_intents').fetchone()) == (
            spec.installation_id, spec.job_id, header['spec_sha256'])
        assert tuple(db.execute('SELECT state,confirmation,terminal_reason FROM text_analysis_intents').fetchone()) == (
            'result_deleted', None, 'source_retired')
        assert tuple(db.execute('SELECT account_ref,epoch FROM knowledge_retirement_epochs').fetchone()) == (
            header['account_ref'], 1)
        assert not db.execute('SELECT 1 FROM knowledge_retiring').fetchone()


@pytest.mark.parametrize('cause', ('edit', 'expiry', 'erase'))
def test_group_sibling_edit_expiry_and_erasure(compact, cause):
    (_, repo, _, *_), _ = compact
    with repo.database.transaction() as db:
        header = insert_compact(db, compact)
        if cause == 'edit':
            db.execute("UPDATE account_messages SET text='changed' WHERE message_id='m-0-0'")
        elif cause == 'expiry':
            cutoff = datetime.fromtimestamp(header['source_valid_until'] + 1, timezone.utc)
            retire_expired(db, cutoff, account_id=ACCOUNT)
        else:
            retire_scope(db, ACCOUNT, 'message', 'm-0-0')
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_results').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_result_profiles').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == header['job_id']


def insert_partial_group(db, compact):
    begin_compact_seal(db, compact)
    insert_compact_row(db, 'knowledge_results', compact_member(db, compact, 0))


def test_incomplete_group_requires_explicit_retirement(compact):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        insert_partial_group(db, compact)
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_seal_incomplete'):
            db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (spec.job_id,))
        retire_scope(db, ACCOUNT, 'message', 'm-0-1')
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_retiring').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == spec.job_id


def test_backup_refuses_incomplete_group(compact, tmp_path):
    (_, repo, *_), _ = compact
    with repo.database.transaction() as db:
        insert_partial_group(db, compact)
    with pytest.raises(SQLiteBackupError, match='backup incomplete knowledge seal'):
        backup_canonical_database(repo.database, tmp_path / 'incomplete.backup')


def test_unpublished_sibling_keeps_erasure_locator(compact):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        insert_partial_group(db, compact)
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_seal_source_unresolved'):
            db.execute('DELETE FROM knowledge_sources WHERE job_id=? AND ordinal=1', (spec.job_id,))
        retire_scope(db, ACCOUNT, 'message', 'm-0-1')
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == spec.job_id


@pytest.mark.parametrize('check', ('cleanup', 'backup'))
def test_running_receipt_blocks_seal_cleanup_and_backup(compact, tmp_path, check):
    (_, repo, spec, *_), _ = compact
    archive = tmp_path / 'before-commit.backup'
    with repo.database.transaction() as db:
        licensed_receipt(db, compact, state='running')
        insert_compact(db, compact, cleanup=False)
        if check == 'cleanup':
            with pytest.raises(sqlite_api.IntegrityError, match='knowledge_seal_receipt_uncommitted'):
                db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (spec.job_id,))
    if check == 'backup':
        with pytest.raises(SQLiteBackupError, match='backup uncommitted knowledge receipt'):
            backup_canonical_database(repo.database, archive)
    with repo.database.transaction() as db:
        assert db.execute('SELECT state FROM knowledge_jobs').fetchone()[0] == 'running'
        db.execute("UPDATE text_analysis_intents SET state='committed' WHERE job_id=?", (spec.job_id,))
        db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (spec.job_id,))
        assert db.execute('SELECT state FROM text_analysis_intents').fetchone()[0] == 'committed'
    backup_canonical_database(repo.database, archive)


@pytest.mark.parametrize('origin', ('preview_intent', 'preview_output', 'retired'))
def test_late_origin_refused_after_final_result(compact, origin):
    (_, repo, spec, *_), token = compact
    with repo.database.transaction() as db:
        header = insert_compact(db, compact, cleanup=origin == 'retired')
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_origin_conflict'):
            if origin == 'preview_intent':
                licensed_receipt(db, compact, authority='preview')
            elif origin == 'preview_output':
                db.execute('INSERT INTO text_analysis_preview_outputs VALUES (?,?,?,?,?,?)',
                           (spec.contribution_id, spec.job_id, b'{}', '3' * 64, token.attempt_fence, token.job_attempt_id))
            else:
                db.execute('INSERT INTO knowledge_retired_intents VALUES (?,?,?)',
                           (spec.installation_id, spec.job_id, header['spec_sha256']))
        db.execute('INSERT INTO knowledge_retiring VALUES (?)', (spec.job_id,))
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == spec.job_id


@pytest.mark.parametrize('paired', (False, True))
def test_generic_restore_refuses_fresh_canonical_target(compact, tmp_path, paired):
    (_, repo, *_), _ = compact
    with repo.database.transaction() as db:
        insert_compact(db, compact, cleanup=False)
    archive = tmp_path / 'before-cleanup.backup'
    backup_canonical_database(repo.database, archive)
    target = tmp_path / 'new.sqlite3'
    with pytest.raises(SQLiteBackupError, match='canonical_restore_requires_reconciliation'):
        if paired:
            restore_backup_pair(archive, target)
        else:
            restore_backup(archive, target, expected_store='canonical')
    assert not target.exists()


@pytest.mark.parametrize('paired', (False, True))
def test_generic_restore_refuses_canonical_overwrite(compact, tmp_path, paired):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        insert_compact(db, compact)
    archive = tmp_path / 'retired-origin.backup'
    backup_canonical_database(repo.database, archive)
    with repo.database.transaction() as db:
        db.execute('INSERT INTO knowledge_retiring VALUES (?)', (spec.job_id,))
    with pytest.raises(SQLiteBackupError, match='canonical_restore_requires_reconciliation'):
        if paired:
            restore_backup_pair(archive, repo.database.path, overwrite=True)
        else:
            restore_backup(archive, repo.database.path, expected_store='canonical', overwrite=True)
    with repo.database.read() as db:
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == spec.job_id


def test_restore_cleans_up_complete_seal_before_resetting_running_jobs(compact, tmp_path):
    (f, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        licensed_receipt(db, compact)
        header = insert_compact(db, compact, cleanup=False)
        published = revisions(db)
    archive = tmp_path / 'before-cleanup.backup'
    backup_canonical_database(repo.database, archive)
    restore_canonical_with_deletion_barriers(archive, repo.database.path, now=f.clock.now)
    with repo.database.read() as db:
        assert not db.execute('SELECT 1 FROM knowledge_jobs').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_retired_intents').fetchone()
        assert db.execute('SELECT seal_sha256 FROM knowledge_seals').fetchone()[0] == header['seal_sha256']
        assert db.execute('SELECT state FROM text_analysis_intents WHERE job_id=?', (spec.job_id,)).fetchone()[0] == 'committed'
        assert revisions(db) == published


@pytest.mark.parametrize('column', ('spec', 'profile', 'context'))
def test_metered_bytes_refuse_storage_class_change(compact, column):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        if column == 'context':
            licensed_receipt(db, compact, context=42)
            table, job_id, error = 'text_analysis_intents', spec.job_id, 'text_analysis_intent_immutable'
        else:
            table, job_id, error = 'knowledge_jobs', str(uuid4()), 'knowledge_job_immutable'
            db.execute("INSERT INTO knowledge_jobs(job_id,installation_id,request_id,contribution_id,creator_account_id,"
                       "spec,spec_sha256,profile,state,created_at) VALUES (?,'installation',?,?,?,42,'spec',42,'pending',0)",
                       (job_id, job_id, str(uuid4()), ACCOUNT))
        repo.verify_capacity_in(db)
        with pytest.raises(sqlite_api.IntegrityError, match=error):
            db.execute(f'UPDATE {table} SET {column}=42.0 WHERE job_id=?', (job_id,))
        assert db.execute(f'SELECT typeof({column}) FROM {table} WHERE job_id=?', (job_id,)).fetchone()[0] == 'integer'
        repo.verify_capacity_in(db)


@pytest.mark.parametrize('trigger', ('text_analysis_intent_receipt', 'text_analysis_intent_immutable'))
def test_capacity_catalog_pins_intent_guards(compact, trigger):
    (_, repo, *_), _ = compact
    with repo.database.transaction() as db:
        db.execute('SAVEPOINT altered_catalog')
        db.execute(f'DROP TRIGGER {trigger}')
        with pytest.raises(ValueError, match='knowledge_durable_catalog'):
            repo.verify_capacity_in(db)
        db.execute('ROLLBACK TO altered_catalog')
        db.execute('RELEASE altered_catalog')
        repo.verify_capacity_in(db)


@contextmanager
def historical_insert(db):
    sql = db.execute("SELECT sql FROM sqlite_master WHERE name='knowledge_legacy_closed'").fetchone()
    if sql is not None:
        db.execute('DROP TRIGGER knowledge_legacy_closed')
    try:
        yield
    finally:
        if sql is not None:
            db.execute(sql[0])


def write_legacy_fixture(db, repo, token, policy, *, return_capture=False):
    row, spec, profile = repo._job(db, token.job_id, policy)
    repo._attempt(row, token)
    identities = [repo._producer(db, token, member, db.execute(
        'SELECT * FROM knowledge_members WHERE job_id=? AND ordinal=?', (token.job_id, member.ordinal)
    ).fetchone()) for member in repo._sources(db, token.job_id)]
    expiry = repo._source_valid_until(db, token.job_id)
    manifest = ContributionManifest(job_id=spec.job_id, contribution_id=spec.contribution_id,
        attempt_fence=token.attempt_fence, job_attempt_id=token.job_attempt_id,
        scope_sha256=record_digest(spec), member_count=len(identities), ordered_members_sha256=members_digest(identities),
        profile_sha256=profile.identity_digest(), authorization_epoch=policy.authorization_epoch.value,
        source_valid_until=expiry)
    with historical_insert(db):
        db.execute('INSERT INTO knowledge_contributions VALUES(?,?,?,?,?,?,?)',
                   (spec.contribution_id, spec.job_id, canonical_bytes(manifest), record_digest(manifest),
                    token.attempt_fence, token.job_attempt_id, expiry))
    db.execute("UPDATE knowledge_jobs SET state='committed',lease_expires_at=NULL,committed_at=? WHERE job_id=?",
               (repo.clock(), spec.job_id))
    return repo._verified(db, spec.contribution_id, policy) if return_capture else manifest


def legacy_commit(db, compact):
    (_, repo, _, *_), token = compact
    return write_legacy_fixture(db, repo, token, compact[0][-1])


@pytest.mark.parametrize('empty', (False, True))
@pytest.mark.parametrize('recursive', (0, 1))
def test_retirement_matches_legacy_revisions_and_epoch(compact, empty, recursive):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        if empty:
            fixture, _, _, _, profile, frames, policy = compact[0]
            token = compact[1]
            job_id = str(uuid4())
            spec = spec.model_copy(update=dict(job_id=job_id, request_id=job_id, contribution_id=str(uuid4()),
                                               input=spec.input.model_copy(update=dict(source_count=0,
                                                                                      inventory_sha256=inventory_digest([])))))
            repo.create_job_in(db, spec, [], profile_bytes=canonical_bytes(profile), policy=policy)
            token = repo.claim_attempt_in(db, job_id, expected_fence=0, lease_seconds=60, policy=policy)
            compact = (fixture, repo, spec, [], profile, frames, policy), token
        db.execute("INSERT INTO knowledge_retirement_epochs VALUES (?,'prior-account-reference',7)", (ACCOUNT,))
        db.execute('SAVEPOINT legacy_retirement')
        legacy_commit(db, compact)
        before = revisions(db)
        db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (spec.job_id,))
        legacy_delta = revision_delta(before, revisions(db))
        legacy_epoch = tuple(db.execute('SELECT account_ref,epoch FROM knowledge_retirement_epochs').fetchone())
        db.execute('ROLLBACK TO legacy_retirement')
        db.execute('RELEASE legacy_retirement')
        insert_compact(db, compact)
        before = revisions(db)
        db.execute('INSERT INTO knowledge_retiring VALUES (?)', (spec.job_id,))
        assert revision_delta(before, revisions(db)) == legacy_delta == ((0, 0, 0) if empty else (4, 4, 4))
        assert tuple(db.execute('SELECT account_ref,epoch FROM knowledge_retirement_epochs').fetchone()) == legacy_epoch


class EarlierOffset(tzinfo):
    def __init__(self, transition):
        self.transition = transition

    def utcoffset(self, instant):
        return timedelta(hours=instant.replace(tzinfo=None) < self.transition)


@pytest.mark.parametrize(('microseconds', 'expires', 'offset_change'), (
    (-501, False, False), (-250, True, False), (0, True, False), (60_000_000, False, True),
))
def test_expiry_matches_legacy_at_same_source_cutoff(fractional_data, microseconds, expires, offset_change):
    compact = stage_compact(fractional_data)
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        db.execute('SAVEPOINT legacy_expiry')
        deadline = legacy_commit(db, compact).source_valid_until
        cutoff = datetime.fromtimestamp(deadline, timezone.utc) + timedelta(microseconds=microseconds)
        if offset_change:
            cutoff = cutoff.replace(tzinfo=EarlierOffset(cutoff.replace(tzinfo=None) - timedelta(days=1)))
        retire_expired(db, cutoff, account_id=ACCOUNT)
        assert bool(db.execute('SELECT 1 FROM knowledge_contributions WHERE job_id=?', (spec.job_id,)).fetchone()) is not expires
        db.execute('ROLLBACK TO legacy_expiry')
        db.execute('RELEASE legacy_expiry')
        compact_profile(db, compact)
        insert_compact_row(db, 'knowledge_seals', dict(compact_header(db, compact), source_valid_until=deadline))
        for ordinal in range(compact_header(db, compact)['member_count']):
            insert_compact_row(db, 'knowledge_results', compact_member(db, compact, ordinal))
        db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (spec.job_id,))
        retire_expired(db, cutoff, account_id=ACCOUNT)
        assert bool(db.execute('SELECT 1 FROM knowledge_seals').fetchone()) is not expires


@pytest.mark.parametrize('cleanup', (False, True))
@pytest.mark.parametrize('account_id', (None, ACCOUNT), ids=('all', 'account'))
def test_expiry_matches_legacy_at_clamped_fraction(late_fraction_data, cleanup, account_id):
    compact = stage_compact(late_fraction_data)
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        db.execute('SAVEPOINT legacy_expiry')
        deadline = legacy_commit(db, compact).source_valid_until
        cutoff = datetime.fromtimestamp(deadline, timezone.utc) - timedelta(microseconds=1250)
        retire_expired(db, cutoff, account_id=account_id)
        assert not db.execute('SELECT 1 FROM knowledge_contributions WHERE job_id=?', (spec.job_id,)).fetchone()
        db.execute('ROLLBACK TO legacy_expiry')
        db.execute('RELEASE legacy_expiry')
        header = begin_compact_seal(db, compact, source_valid_until=deadline)
        for ordinal in range(header['member_count']):
            insert_compact_row(db, 'knowledge_results', compact_member(db, compact, ordinal))
        if cleanup:
            db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (spec.job_id,))
        retire_expired(db, cutoff, account_id=account_id)
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == spec.job_id


@pytest.mark.parametrize(('table', 'verb', 'error'), (
    ('knowledge_seals', 'UPDATE', 'knowledge_seal_immutable'),
    ('knowledge_results', 'UPDATE', 'knowledge_result_immutable'),
    ('knowledge_seals', 'DELETE', 'knowledge_retirement_required'),
    ('knowledge_results', 'DELETE', 'knowledge_result_group_required'),
))
def test_compact_evidence_is_immutable(compact, table, verb, error):
    (_, repo, *_), _ = compact
    statement = f'UPDATE {table} SET job_id=job_id' if verb == 'UPDATE' else f'DELETE FROM {table}'
    with repo.database.transaction() as db:
        insert_compact(db, compact)
        with pytest.raises(sqlite_api.IntegrityError, match=error):
            db.execute(statement)


def test_profile_is_released_only_after_its_last_reference(current_data):
    compact = stage_compact(current_data)
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        header = insert_compact(db, compact)
        db.execute('PRAGMA defer_foreign_keys=ON')
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_profile_referenced'):
            db.execute('DELETE FROM knowledge_result_profiles')
        other_id = terminal_fixture(db, current_data)[1].job_id
        compact_failure(db, other_id, header['profile_sha256'])
        db.execute('INSERT INTO knowledge_retiring VALUES (?)', (spec.job_id,))
        assert db.execute('SELECT digest FROM knowledge_result_profiles').fetchone()[0] == header['profile_sha256']
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_profile_referenced'):
            db.execute('DELETE FROM knowledge_result_profiles')
        db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (other_id,))
        assert not db.execute('SELECT 1 FROM knowledge_result_profiles').fetchone()


def running_locator(db, data, *, account=ACCOUNT, chat='chat-0', message='m-0-0', stage=True, source_count=1):
    # This fixture can retain a locator whose source is absent or has been replaced.
    f, repo, spec, members, profile, frames, policy = data
    member = members[0].model_copy(update={'location': members[0].location.model_copy(
        update=dict(conversation_id=chat, message_id=message))})
    job = str(uuid4())
    spec = spec.model_copy(update=dict(job_id=job, request_id=job, contribution_id=str(uuid4()),
                                       creator_account_id=account, input=spec.input.model_copy(
                                           update=dict(source_count=1, inventory_sha256=inventory_digest([member])))))
    now = f.clock.now.timestamp()
    attempt = AttemptToken(job_id=job, attempt_fence=1, job_attempt_id=str(uuid4()), lease_expires_at=now + 60)
    spec_bytes = canonical_bytes(spec)
    if source_count is None or type(source_count) is bool:
        document = json.loads(spec_bytes)
        if source_count is None:
            document['input'].pop('source_count')
        else:
            document['input']['source_count'] = source_count
        spec_bytes = json.dumps(document).encode()
    insert_compact_row(db, 'knowledge_jobs',
                       dict(job_id=job, request_id=job, installation_id=spec.installation_id,
                            contribution_id=spec.contribution_id, creator_account_id=account,
                            spec=spec_bytes, spec_sha256=hashlib.sha256(spec_bytes).hexdigest(),
                            profile=canonical_bytes(profile), state='running', created_at=now,
                            attempt_fence=1, job_attempt_id=attempt.job_attempt_id, lease_expires_at=now + 60))
    db.execute('INSERT INTO knowledge_attempts VALUES (?,?,?,?)', (job, 1, attempt.job_attempt_id, now))
    member_bytes = canonical_bytes(member)
    db.execute('INSERT INTO knowledge_sources VALUES (?,?,?,?,?,?,?,?)',
               (job, 0, account, chat, message, 'synthetic-fan', member.source.source_ref, member_bytes))
    identity = dict(ordinal=0, source_member_sha256=hashlib.sha256(member_bytes).hexdigest(),
                    record_sha256=hashlib.sha256(frames[0]).hexdigest(), producing_attempt_fence=1,
                    producing_job_attempt_id=attempt.job_attempt_id)
    if stage:
        db.execute('INSERT INTO knowledge_members VALUES (?,?,?,?,?,?)',
                   (job, 0, frames[0], json.dumps(identity).encode(), 1, attempt.job_attempt_id))
    return (f, repo, spec, [member], profile, frames, policy), attempt


def seal_locator(db, data, **locator):
    return insert_compact(db, running_locator(db, data, **locator))


def terminal_fixture(db, data, *, authority='license', **locator):
    work = running_locator(db, data, stage=False, **locator)
    db.execute("INSERT INTO text_analysis_enrollments VALUES ('enrollment','installation','external',?,"
               "'synthetic',X'7B7D','hash',X'7B7D','enabled',0)", (ACCOUNT,))
    licensed_receipt(db, work, authority=authority, state='running', enrollment_id='enrollment')
    return work


def compact_failure(db, job_id, digest):
    db.execute("UPDATE knowledge_jobs SET state='failed',profile=X'',terminal_profile=?,retry_sha256=?, "
               "job_attempt_id=NULL,lease_expires_at=NULL WHERE job_id=?", (digest, '3' * 64, job_id))


@pytest.mark.parametrize('fault', ('preview', 'missing_receipt', 'missing_attempt', 'invalid_lease', 'staged_output'))
def test_compact_failure_requires_eligible_live_attempt(current_data, fault):
    _, repo, _, _, profile, *_ = current_data
    with repo.database.transaction() as db:
        work = (running_locator(db, current_data, stage=False) if fault == 'missing_receipt'
                else terminal_fixture(db, current_data, authority='preview' if fault == 'preview' else 'license'))
        _, token = work
        compact_profile(db, work)
        if fault == 'missing_attempt':
            db.execute('DELETE FROM knowledge_attempts WHERE job_id=?', (token.job_id,))
        elif fault == 'invalid_lease':
            db.execute("UPDATE knowledge_jobs SET lease_expires_at='invalid' WHERE job_id=?", (token.job_id,))
        elif fault == 'staged_output':
            db.execute('INSERT INTO knowledge_members VALUES (?,0,?,?,?,?)',
                       (token.job_id, b'{}', b'{}', token.attempt_fence, token.job_attempt_id))
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_job_immutable'):
            compact_failure(db, token.job_id, profile.identity_digest())


@pytest.mark.parametrize('source_count', (None, True), ids=('missing', 'boolean'))
def test_compact_failure_requires_integer_source_count(current_data, source_count):
    _, repo, _, _, profile, *_ = current_data
    with repo.database.transaction() as db:
        work = terminal_fixture(db, current_data, source_count=source_count)
        compact_profile(db, work)
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_job_immutable'):
            compact_failure(db, work[1].job_id, profile.identity_digest())


SOURCE_TRANSITIONS = (
    'message_delete', 'message_insert', 'message_change', 'chat_delete', 'chat_insert', 'chat_change',
    'account_delete', 'account_move', 'account_insert', 'tombstone_insert', 'tombstone_update',
    'barrier_insert', 'barrier_update', 'participant',
)


@pytest.mark.parametrize('recursive', (0, 1))
@pytest.mark.parametrize('transition', SOURCE_TRANSITIONS)
def test_source_transition_matrix(data, transition, recursive):
    from tests.continuous_analytics_fixture import insert_message

    f, repo, *_ = data
    now = f.clock.now.isoformat()
    owner = 'synthetic-new-owner' if transition == 'account_insert' else ACCOUNT
    chat = 'new-chat' if transition == 'chat_insert' else 'chat-0'
    message = 'new-message' if transition == 'message_insert' else 'm-0-0'
    with repo.database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        origin = seal_locator(db, data, account=owner, chat=chat, message=message)
        if transition == 'message_insert':
            insert_message(db, chat, message, f.clock.now)
        elif transition == 'chat_insert':
            db.execute("INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,content_hash,"
                       "winning_stream_epoch,winning_source_seq,is_deleted,updated_at) "
                       "VALUES (?,?,'full','synthetic-fan','test',1,1,0,?)", (owner, chat, now))
        elif transition == 'chat_delete':
            row = dict(db.execute('SELECT * FROM account_chats WHERE creator_account_id=? AND chat_id=?',
                                  (owner, chat)).fetchone())
            db.execute('PRAGMA defer_foreign_keys=ON')
            db.execute('DELETE FROM account_chats WHERE creator_account_id=? AND chat_id=?', (owner, chat))
            assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
            insert_compact_row(db, 'account_chats', row)
        elif transition == 'account_insert':
            db.execute('INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,1,?)',
                       (owner, now))
        elif transition.startswith('tombstone'):
            key = 'elsewhere' if transition == 'tombstone_update' else message
            db.execute("INSERT INTO entity_tombstones VALUES (?,'message',?,'chat-0',1,1,NULL,?)", (owner, key, now))
            if transition == 'tombstone_update':
                db.execute("UPDATE entity_tombstones SET entity_id=? WHERE entity_id='elsewhere'", (message,))
        elif transition.startswith('barrier'):
            key = 'elsewhere' if transition == 'barrier_update' else message
            db.execute("INSERT INTO deletion_barriers VALUES (?,'message',?,1,?,'test')", (owner, key, now))
            if transition == 'barrier_update':
                db.execute("UPDATE deletion_barriers SET scope_key=? WHERE scope_key='elsewhere'", (message,))
        elif transition == 'participant':
            db.execute("INSERT INTO participant_deletion_chat_scopes VALUES (?,'former','elsewhere',1,?)", (owner, now))
            db.execute("UPDATE participant_deletion_chat_scopes SET chat_id=? WHERE chat_id='elsewhere'", (chat,))
        else:
            statement = {
                'message_delete': "DELETE FROM account_messages WHERE message_id='m-0-0'",
                'message_change': "UPDATE account_messages SET text='revised' WHERE message_id='m-0-0'",
                'chat_change': "UPDATE account_chats SET platform_user_id='revised' WHERE chat_id='chat-0'",
                'account_delete': 'DELETE FROM account_heads WHERE creator_account_id=?',
                'account_move': "UPDATE account_heads SET creator_account_id='moved' WHERE creator_account_id=?",
            }[transition]
            db.execute(statement, (owner,) if transition.startswith('account') else ())
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_results').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == origin['job_id']
        repo.verify_capacity_in(db)


def test_barrier_reimport_and_participant_mapping(data):
    f, repo, *_ = data
    now = f.clock.now
    with repo.database.transaction() as db:
        db.execute("UPDATE account_messages SET lifecycle_origin='creator_import',lifecycle_started_at=? "
                   "WHERE message_id='m-0-0'", (now.isoformat(),))
        origin = seal_locator(db, data)
        before_import = (now - timedelta(seconds=1)).isoformat()
        db.execute("INSERT INTO deletion_barriers VALUES (?,'message','m-0-0',1,?,'test')",
                   (ACCOUNT, before_import))
        assert db.execute('SELECT job_id FROM knowledge_seals').fetchone()[0] == origin['job_id']
        db.execute("INSERT INTO participant_deletion_chat_scopes VALUES (?,'former','elsewhere',1,?)",
                   (ACCOUNT, before_import))
        db.execute("UPDATE participant_deletion_chat_scopes SET chat_id='chat-0' WHERE chat_id='elsewhere'")
        assert db.execute('SELECT job_id FROM knowledge_seals').fetchone()[0] == origin['job_id']
        db.execute("UPDATE participant_deletion_chat_scopes SET deleted_at=? WHERE chat_id='chat-0'",
                   (now.isoformat(),))
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()


@pytest.mark.parametrize('conflict', (False, True))
def test_restore_rejects_retired_compact_origin(compact, tmp_path, conflict):
    (f, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        insert_compact(db, compact)
    archive = tmp_path / 'compact.backup'
    backup_canonical_database(repo.database, archive)
    with repo.database.transaction() as db:
        db.execute('INSERT INTO knowledge_retiring VALUES (?)', (spec.job_id,))
        if conflict:
            db.execute('DELETE FROM knowledge_retired_intents')
            db.execute('INSERT INTO knowledge_retired_intents VALUES (?,?,?)',
                       (spec.installation_id, spec.job_id, 'f' * 64))
    if conflict:
        with pytest.raises(SQLiteBackupError, match='restore_retirement_conflict'):
            restore_canonical_with_deletion_barriers(archive, repo.database.path, now=f.clock.now)
    else:
        restore_canonical_with_deletion_barriers(archive, repo.database.path, now=f.clock.now)
    with repo.database.read() as db:
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_results').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == spec.job_id


def test_backup_witness_binds_exact_compact_payload(compact):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        compact_profile(db, compact)
        insert_compact_row(db, 'knowledge_seals', compact_header(db, compact))
        insert_compact_row(db, 'knowledge_results', compact_member(db, compact, 1))
        result = compact_member(db, compact, 0)
        db.execute('SAVEPOINT payload')
        insert_compact_row(db, 'knowledge_results', result)
        before = storage_high_water(db)
        db.execute('ROLLBACK TO payload')
        db.execute('RELEASE payload')
        # A stored digest cannot substitute for the byte witness.
        original = b'2026-09-18T12:00:00Z'
        assert original in result['payload']
        result['payload'] = result['payload'].replace(original, b'2026-09-18T12:00:01Z')
        insert_compact_row(db, 'knowledge_results', result)
        after = storage_high_water(db)
        assert before['rows'] == after['rows']
        assert before['sha256'] != after['sha256']
        db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (spec.job_id,))


def test_capacity_accounting_adversarial_writes(compact, tmp_path):
    (_, repo, spec, *_), _ = compact
    with repo.database.transaction() as db:
        licensed_receipt(db, compact)
        repo.verify_capacity_in(db)
        db.execute('SAVEPOINT source')
        db.execute('DELETE FROM knowledge_sources WHERE job_id=? AND ordinal=0', (spec.job_id,))
        repo.verify_capacity_in(db)
        db.execute('ROLLBACK TO source')
        db.execute('RELEASE source')
        db.execute('SAVEPOINT failed_job')
        db.execute("UPDATE knowledge_jobs SET state='failed' WHERE job_id=?", (spec.job_id,))
        repo.verify_capacity_in(db)
        db.execute('ROLLBACK TO failed_job')
        db.execute('RELEASE failed_job')
        db.execute("UPDATE text_analysis_intents SET state='running' WHERE job_id=?", (spec.job_id,))
        repo.verify_capacity_in(db)
        db.execute("UPDATE text_analysis_intents SET state='committed' WHERE job_id=?", (spec.job_id,))
        header = insert_compact(db, compact)
        repo.verify_capacity_in(db)
        live, payload = db.execute('SELECT live_jobs,compact_bytes FROM knowledge_meter').fetchone()
        assert live == 0
        assert payload > len(header['spec_z'])
        for statement in ('DELETE FROM knowledge_meter', 'UPDATE knowledge_meter SET singleton=singleton',
                          'INSERT OR REPLACE INTO knowledge_meter SELECT * FROM knowledge_meter',
                          'INSERT OR REPLACE INTO knowledge_result_profiles SELECT * FROM knowledge_result_profiles',
                          'INSERT OR REPLACE INTO knowledge_seals SELECT * FROM knowledge_seals',
                          'INSERT OR REPLACE INTO knowledge_results SELECT * FROM knowledge_results'):
            with pytest.raises(sqlite_api.IntegrityError):
                db.execute(statement)
        repo.verify_capacity_in(db)
        db.execute('UPDATE knowledge_meter SET compact_bytes=compact_bytes+1')
    assert not repo.audit_capacity()
    with pytest.raises(SQLiteBackupError, match='capacity'):
        backup_canonical_database(repo.database, tmp_path / 'refused.backup')
    repo.recompute_capacity()
    assert repo.audit_capacity()
    with repo.database.transaction() as db:
        db.execute('INSERT INTO knowledge_retiring VALUES (?)', (spec.job_id,))
        repo.verify_capacity_in(db)
        assert db.execute('SELECT compact_bytes FROM knowledge_meter').fetchone()[0] == 0


def test_lost_create_response_reuses_durable_intent_and_conflicts(data):
    f, repo, spec, members, profile, _, policy = data
    create(data)  # The response is deliberately discarded.
    reopened = ContributionRepository(f.repositories.database, source_guard=ContributionSourceGuard(), clock=repo.clock)
    assert reopened.create_job(spec, members, profile_bytes=profile.model_dump_json().encode(), policy=policy)['job_id'] == spec.job_id
    changed = spec.model_copy(update={'parameter_sha256': '7' * 64})
    with pytest.raises(ValueError, match='intent_conflict'):
        reopened.create_job(changed, members, profile_bytes=profile.model_dump_json().encode(), policy=policy)
    new_id = str(uuid4())
    rerun = spec.model_copy(update={'request_id': new_id, 'job_id': new_id, 'contribution_id': str(uuid4())})
    assert reopened.create_job(rerun, members, profile_bytes=profile.model_dump_json().encode(), policy=policy)['job_id'] != spec.job_id


def test_stale_attempt_and_reused_member_preserve_original_producer(data):
    f, repo, spec, _, _, frames, policy = data
    create(data)
    first = repo.claim_attempt(spec.job_id, expected_fence=0, lease_seconds=1, policy=policy)
    original = repo.stage_member(first, 0, frames[0], policy=policy)
    f.clock.now += timedelta(seconds=2)
    second = repo.claim_attempt(spec.job_id, expected_fence=1, lease_seconds=60, policy=policy)
    with pytest.raises(ValueError, match='attempt_stale'):
        repo.stage_member(first, 1, frames[1], policy=policy)
    with pytest.raises(ValueError, match='attempt_stale'):
        repo.commit(first, policy=policy)
    assert repo.stage_member(second, 0, frames[0], policy=policy) == original
    newer = repo.stage_member(second, 1, frames[1], policy=policy)
    manifest = repo.commit(second, policy=policy)
    assert manifest.attempt_fence == 2
    durable = [identity.model_copy(update={'record_sha256': hashlib.sha256(
        v2.encode_record(v2.read_record(frame), reference_profile=True)).hexdigest()})
        for identity, frame in zip((original, newer), frames, strict=True)]
    assert manifest.ordered_members_sha256 == members_digest(durable)
    assert repo.commit(second, policy=policy) == manifest
    exported = repo.export_document(spec.contribution_id, policy=policy)
    assert [m['identity']['producing_attempt_fence'] for m in exported['members']] == [1, 2]
    assert exported['members'][0]['identity']['producing_job_attempt_id'] == first.job_attempt_id
    assert exported['manifest']['job_attempt_id'] == second.job_attempt_id


def test_staging_incomplete_or_conflicting_results_are_not_committed(data):
    _, repo, spec, _, _, frames, policy = data
    create(data)
    token = repo.claim_attempt(spec.job_id, expected_fence=0, lease_seconds=60, policy=policy)
    repo.stage_member(token, 0, frames[0], policy=policy)
    with pytest.raises(ValueError, match='member_missing'):
        repo.commit(token, policy=policy)
    with pytest.raises(ValueError, match='contribution_unavailable'):
        repo.get_committed(spec.contribution_id, policy=policy)
    changed = frames[0].replace(b'12:00:00Z', b'12:00:01Z')
    with pytest.raises(ValueError, match='member_conflict'):
        repo.stage_member(token, 0, changed, policy=policy)


def test_crash_after_seal_preserves_exact_results_without_a_projection(data, monkeypatch):
    f, repo, spec, _, profile, frames, policy = data
    _, manifest = seal(data)  # No derived import before reopening the repository.
    repo = ContributionRepository(f.repositories.database, source_guard=ContributionSourceGuard(), clock=repo.clock)
    monkeypatch.setattr(settings, 'environment', 'production')
    assert repo.get_committed(spec.contribution_id, policy=policy) == manifest
    for _ in range(2):
        result = repo.export_document(spec.contribution_id, policy=policy)
        assert [row['record_utf8'].encode() for row in result['members']] == [durable_frame(raw) for raw in frames]
    with pytest.raises(ValueError, match='findings_execution_unavailable'):
        repo.create_job(spec, [], profile_bytes=profile.model_dump_json().encode(), policy=policy)


@pytest.mark.parametrize('kind', ['message', 'conversation', 'participant', 'account'])
def test_source_deletion_erases_whole_contribution_and_blocks_old_intent(data, kind):
    f, repo, spec, _, _, _, policy = data
    seal(data)
    retention = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now)
    getattr(retention, {'message': 'delete_message', 'conversation': 'delete_conversation',
                        'participant': 'delete_participant', 'account': 'delete_all'}[kind])(
        ACCOUNT, *({'message': ['m-0-0'], 'conversation': ['chat-0'], 'participant': ['synthetic-fan'], 'account': []}[kind]))
    with pytest.raises(ValueError, match='contribution_unavailable'):
        repo.get_committed(spec.contribution_id, policy=policy)
    with f.repositories.database.read() as db:
        assert db.execute('SELECT count(*) FROM knowledge_members').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM knowledge_sources').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM knowledge_attempts').fetchone()[0] == 0
    with pytest.raises(ValueError, match='intent_retired'):
        create(data)


def test_source_change_and_retention_expiry_do_not_reuse_stale_output(data):
    f, repo, spec, _, _, _, policy = data
    seal(data)
    f.clock.now += timedelta(days=1000)
    with pytest.raises(ValueError, match='source_expired'):
        repo.get_committed(spec.contribution_id, policy=policy)
    CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).enforce(ACCOUNT)
    with pytest.raises(ValueError, match='contribution_unavailable'):
        repo.get_committed(spec.contribution_id, policy=policy)


@pytest.mark.parametrize('legacy', (False, True), ids=('compact', 'legacy'))
def test_wrong_account_and_producer_tampering_refuse(data, legacy):
    f, repo, spec, _, _, _, policy = data
    (seal_legacy if legacy else seal)(data)
    with pytest.raises(ValueError):
        repo.get_committed(spec.contribution_id, policy=replace(policy, identity=AuthContext('other', 'other', 'creator')))
    if legacy:
        with pytest.raises(Exception, match='knowledge_member_immutable'):
            with f.repositories.database.transaction() as db:
                db.execute('UPDATE knowledge_members SET producing_attempt_fence=2')
        return
    with pytest.raises(Exception, match='knowledge_result_immutable'):
        with f.repositories.database.transaction() as db:
            db.execute('UPDATE knowledge_results SET producing_attempt_fence=2')


def test_backup_export_and_restore_respect_newer_deletion_barriers(data, tmp_path):
    f, repo, spec, _, _, frames, policy = data
    seal(data)
    backup = tmp_path / 'knowledge.backup.sqlite3'
    manifest = backup_canonical_database(f.repositories.database, backup)
    assert verify_backup(backup) == manifest
    with f.repositories.database.read() as db:
        assert db.execute('SELECT count(*) FROM knowledge_seals').fetchone()[0] == 1
        assert manifest.high_water['knowledge_contributions'] == storage_high_water(db)
    exported = repo.export_document(spec.contribution_id, policy=policy)
    assert [m['record_utf8'].encode() for m in exported['members']] == [durable_frame(raw) for raw in frames]
    CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    restore_canonical_with_deletion_barriers(backup, f.repositories.database.path, now=f.clock.now, overwrite=True)
    with pytest.raises(ValueError, match='contribution_unavailable'):
        repo.get_committed(spec.contribution_id, policy=policy)


def test_request_identity_and_unknown_fields_are_closed(data):
    _, _, spec, _, _, _, _ = data
    with pytest.raises(ValueError):
        JobSpec.model_validate({**spec.model_dump(), 'request_id': str(uuid4())})
    with pytest.raises(ValueError):
        JobSpec.model_validate({**spec.model_dump(), 'caller_uri': 'unused'})


def test_competing_claim_and_source_change_invalidate_staged_lineage(data):
    f, repo, spec, _, _, frames, policy = data
    create(data)
    token = repo.claim_attempt(spec.job_id, expected_fence=0, lease_seconds=60, policy=policy)
    with pytest.raises(ValueError, match='attempt_conflict'):
        ContributionRepository(f.repositories.database, source_guard=ContributionSourceGuard(), clock=repo.clock).claim_attempt(
            spec.job_id, expected_fence=0, lease_seconds=60, policy=policy)
    repo.stage_member(token, 0, frames[0], policy=policy)
    with f.repositories.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='changed source' WHERE creator_account_id=? AND message_id='m-0-0'", (ACCOUNT,))
    with pytest.raises(ValueError, match='job_unavailable'):
        repo.stage_member(token, 1, frames[1], policy=policy)
    with pytest.raises(ValueError, match='intent_retired'):
        create(data)


@pytest.mark.parametrize('legacy', (False, True), ids=('compact', 'legacy'))
def test_producer_identity_changes_digest_and_sealed_state_cannot_reopen(data, legacy):
    f, repo, spec, _, _, _, policy = data
    (seal_legacy if legacy else seal)(data)
    from app.models.knowledge_contributions import MemberIdentity
    exported = repo.export_document(spec.contribution_id, policy=policy)
    identities = [MemberIdentity.model_validate_json(json.dumps(m['identity'])) for m in exported['members']]
    changed = identities[0].model_copy(update={'producing_job_attempt_id': str(uuid4())})
    assert members_digest([changed, identities[1]]) != exported['manifest']['ordered_members_sha256']
    if legacy:
        with pytest.raises(Exception, match='knowledge_job_terminal'):
            with f.repositories.database.transaction() as db:
                db.execute("UPDATE knowledge_jobs SET state='pending' WHERE job_id=?", (spec.job_id,))
        return
    with pytest.raises(ValueError, match='knowledge_job_unavailable'):
        repo.claim_attempt(spec.job_id, expected_fence=1, lease_seconds=60, policy=policy)


def test_unrelated_account_revision_change_preserves_fixed_source_population(data):
    f, repo, spec, _, _, frames, policy = data
    create(data)
    token = repo.claim_attempt(spec.job_id, expected_fence=0, lease_seconds=60, policy=policy)
    from tests.continuous_analytics_fixture import insert_message, advance
    with f.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'new-unselected-message', f.clock.now)
        advance(db)
    for ordinal, frame in enumerate(frames):
        repo.stage_member(token, ordinal, frame, policy=policy)
    manifest = repo.commit(token, policy=policy)
    assert manifest.member_count == 2
    assert repo.get_committed(spec.contribution_id, policy=policy) == manifest


def test_positive_typed_findings_and_stable_occurrence_ids_survive_export(data):
    _, repo, spec, _, profile, frames, policy = data
    value = json.loads(frames[0])
    for task in value['tasks']:
        payload = task['result']['payload']
        descriptor = next(t for c in profile.components for t in c.tasks if t.task == payload['task'])
        payload['outcome'] = 'assessed_findings'
        payload['findings'] = ([{'topic_id': descriptor.enabled_ids[0]}] if payload['task'] == 'message_topics' else
                               [{'concept_id': descriptor.enabled_ids[0], 'span': {'start': 0, 'end': 6}}])
    frames[0] = json.dumps(value).encode()
    seal(data)
    first = repo.export_document(spec.contribution_id, policy=policy)
    assert len(first['members'][0]['finding_ids']) == len(set(first['members'][0]['finding_ids'])) == 2
    assert first['members'][0]['record_utf8'].encode() == durable_frame(frames[0])
    assert repo.export_document(spec.contribution_id, policy=policy) == first


def _positive(profile, frame):
    value = json.loads(frame)
    for task in value['tasks']:
        payload = task['result']['payload']
        descriptor = next(t for c in profile.components for t in c.tasks if t.task == payload['task'])
        payload['outcome'] = 'assessed_findings'
        payload['findings'] = ([{'topic_id': descriptor.enabled_ids[0]}] if payload['task'] == 'message_topics' else
                               [{'concept_id': descriptor.enabled_ids[0], 'span': {'start': 0, 'end': 6}}])
    return json.dumps(value).encode()


class _Rollback(Exception):
    pass


def _plan(db, statement, parameters=()):
    return ' | '.join(row[3] for row in db.execute('EXPLAIN QUERY PLAN ' + statement, parameters))


def _executed(db, call):
    statements = []
    db.set_trace_callback(statements.append)
    try:
        call()
    finally:
        db.set_trace_callback(None)
    return statements


_JOB = ('INSERT INTO knowledge_jobs(job_id,installation_id,request_id,contribution_id,creator_account_id,spec,'
        "spec_sha256,profile,state,lease_expires_at,created_at) VALUES(?,?,?,?,'generated',?,'x',?,?,?,0)")
_ENROLLMENT = ('INSERT INTO text_analysis_enrollments(enrollment_id,installation_id,external_key,creator_account_id,'
               "principal_id,meaning,meaning_sha256,context,state,created_at) "
               "VALUES(?,?,?,'generated','principal',?,'x',?,'retired',0)")
_INTENT = ('INSERT INTO text_analysis_intents(job_id,contribution_id,installation_id,external_key,enrollment_id,'
           'slot_sha256,creator_account_id,principal_id,authority_kind,reference_id,compact_jws_sha256,context,'
           'meaning_sha256,spec_sha256,scope_sha256,parameter_sha256,state,confirmation,preview_selection_policy,'
           "created_at) VALUES(?,?,?,?,?,?,'generated','principal',?,'r','x',?,'x','x','x','x',?,?,?,0)")


# The pending preview read before the preview index. It stays here as the oracle.
OLD_PENDING = ('SELECT i.*,c.document_sha256 FROM text_analysis_intents i '
               'JOIN knowledge_jobs j USING(job_id) JOIN text_analysis_preview_capsules c USING(job_id) '
               "WHERE i.installation_id=? AND i.authority_kind='preview' AND i.job_id>? "
               "AND (j.state='pending' OR (j.state='running' AND j.lease_expires_at<=?)) ORDER BY i.job_id LIMIT ?")


def test_pending_preview_read_matches_the_old_statement_and_reads_the_preview_index(data):
    repo = data[1]
    store, rng, now = TextAnalysisPreviewStore(repo), random.Random(9), repo.clock()
    installations, jobs = ('installation', 'second-installation', 'third-installation'), []
    with repo.database.transaction() as db:
        for installation in installations:
            enrollment = f'{installation}-enrollment'
            db.execute(_ENROLLMENT, (enrollment, installation, enrollment, b'meaning', b'context'))
            for _ in range(40):
                job, contribution = (str(UUID(int=rng.getrandbits(128), version=4)) for _ in range(2))
                preview = rng.random() < 0.5
                state = rng.choice(('prepared', 'pending', 'running', 'committed', 'failed'))
                retained = rng.random() < 0.9
                if retained:
                    db.execute(_JOB, (job, installation, job, contribution, b'spec', b'profile', state,
                                      rng.choice((None, now - 5, now, now + 5))))
                    if rng.random() < 0.85:
                        db.execute('INSERT INTO text_analysis_preview_capsules(job_id,document,document_sha256) '
                                   'VALUES(?,?,?)', (job, b'capsule', hashlib.sha256(job.encode()).hexdigest()))
                db.execute(_INTENT, (job, contribution, installation, job if preview else None,
                                     None if preview else enrollment, None if preview else f'{job}-slot',
                                     'preview' if preview else 'license', b'context',
                                     state if retained else 'result_deleted', None, b'policy' if preview else None))
                jobs.append(job)
    pages = [(installation, after, limit) for installation in installations + ('absent',)
             for after in ['', '8'] + sorted(jobs) + ['g'] for limit in (1, 2, 3, 64)]
    expected = {}
    try:
        with repo.database.transaction() as db:
            db.execute('DROP INDEX IF EXISTS text_analysis_intents_preview')
            assert 'USE TEMP B-TREE FOR ORDER BY' in _plan(db, OLD_PENDING, ('installation', '', now, 1))
            for installation, after, limit in pages:
                expected[installation, after, limit] = [(row['job_id'], row['document_sha256']) for row in
                                                        db.execute(OLD_PENDING, (installation, after, now, limit))]
            raise _Rollback
    except _Rollback:
        pass
    assert max(len(rows) for rows in expected.values()) > 3
    with repo.database.read() as db:
        for installation, after, limit in pages:
            assert [(locator.job_id, locator.capsule_sha256) for locator in
                    store.pending_in(db, installation, after_job=after, limit=limit)] == expected[installation, after, limit]
        statement, = [sql for sql in _executed(db, lambda: store.pending_in(db, 'installation', limit=1))
                      if 'text_analysis_preview_capsules' in sql]
        plan = _plan(db, statement)
    assert plan.startswith('SEARCH i USING INDEX text_analysis_intents_preview (installation_id=? AND job_id>?)')
    assert 'TEMP B-TREE' not in plan


@pytest.mark.parametrize('snapshot', ['before_job', 'running', 'committed', 'retired', 'migration'])
def test_restore_preserves_retirement_without_a_deletion_barrier(data, tmp_path, snapshot):
    from app.persistence.contributions import retire_scope
    from app.persistence.retention_restore import restore_migration_backup_with_deletion_barriers

    f, repo, spec, _, _, _, policy = data
    database = repo.database
    backup = tmp_path / 'canonical.backup'
    if snapshot == 'before_job':
        backup_canonical_database(database, backup)
    if snapshot == 'running':
        create(data)
        repo.claim_attempt(spec.job_id, expected_fence=0, lease_seconds=60, policy=policy)
    else:
        seal(data)
    if snapshot == 'migration':
        from tests.test_managed_recovery_publication import _migration_name, _raw_migration_snapshot

        backup = _migration_name(tmp_path, f.clock.now)
        _raw_migration_snapshot(database, backup)
    if snapshot in ('running', 'committed'):
        backup_canonical_database(database, backup)
    with database.transaction() as db:
        retire_scope(db, ACCOUNT, 'message', 'm-0-0')
        assert not db.execute('SELECT 1 FROM deletion_barriers').fetchone()
        retirement = tuple(db.execute('SELECT * FROM knowledge_retired_intents').fetchone())
    if snapshot == 'retired':
        backup_canonical_database(database, backup)
    if snapshot == 'migration':
        restore_migration_backup_with_deletion_barriers(database, backup, now=f.clock.now)
    else:
        restore_canonical_with_deletion_barriers(backup, database.path, now=f.clock.now)
    with database.read() as db:
        assert [tuple(row) for row in db.execute('SELECT * FROM knowledge_retired_intents')] == [retirement]
        assert db.execute("SELECT 1 FROM account_messages WHERE message_id='m-0-0'").fetchone()
        for table in ('knowledge_jobs', 'knowledge_sources', 'knowledge_attempts',
                      'knowledge_members', 'knowledge_contributions'):
            assert not db.execute(f'SELECT 1 FROM {table}').fetchone()
    with pytest.raises(ValueError, match='contribution_unavailable'):
        repo.get_committed(spec.contribution_id, policy=policy)
    with pytest.raises(ValueError, match='intent_retired'):
        create(data)


@pytest.mark.parametrize('conflict', ['ledger', 'job', 'missing_ledger'])
def test_restore_refuses_unverifiable_retirement_before_publish(data, tmp_path, conflict):
    from app.persistence.backup import SQLiteBackupError
    from app.persistence.contributions import retire_scope

    f, repo, spec, *_ = data
    seal(data)
    backup = tmp_path / 'canonical.backup'
    if conflict == 'ledger':
        with repo.database.transaction() as db:
            retire_scope(db, ACCOUNT, 'message', 'm-0-0')
    backup_canonical_database(repo.database, backup)
    with repo.database.transaction() as db:
        retire_scope(db, ACCOUNT, 'message', 'm-0-0')
        if conflict == 'missing_ledger':
            db.execute('DROP TABLE knowledge_retired_intents')
        else:
            db.execute('DELETE FROM knowledge_retired_intents')
            db.execute('INSERT INTO knowledge_retired_intents VALUES (?,?,?)',
                       (spec.installation_id, spec.request_id, 'a' * 64))
    with pytest.raises(SQLiteBackupError, match='current_retention_authority_unavailable|retirement_conflict'):
        restore_canonical_with_deletion_barriers(backup, repo.database.path, now=f.clock.now)
    with repo.database.read() as db:
        assert not db.execute('SELECT 1 FROM knowledge_jobs').fetchone()
        if conflict != 'missing_ledger':
            assert db.execute('SELECT spec_sha256 FROM knowledge_retired_intents').fetchone()[0] == 'a' * 64


@pytest.mark.parametrize('retired', [False, True])
def test_restore_preserves_retirement_without_reusing_a_stale_projection(data, tmp_path, retired):
    from app.persistence.backup import backup_projections_database
    from app.persistence.contributions import retire_scope
    from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers

    f, repo, *_ = data
    seal(data)
    f.follow()
    backup_canonical_database(repo.database, tmp_path / 'canonical.backup')
    backup_projections_database(f.stores.projections.database, tmp_path / 'projection.backup')
    if retired:
        with repo.database.transaction() as db:
            retire_scope(db, ACCOUNT, 'message', 'm-0-0')
    target = tmp_path / 'restored.sqlite3'
    _, projection = restore_backup_pair_with_deletion_barriers(
        tmp_path / 'canonical.backup', repo.database.path,
        projections_backup=tmp_path / 'projection.backup', projections_destination=target, now=f.clock.now,
    )
    assert (projection is None) == retired
    assert target.exists() != retired
    if retired:
        with repo.database.read() as db:
            assert db.execute("SELECT 1 FROM projection_work WHERE work_kind='reseed' AND creator_account_id=?",
                              (ACCOUNT,)).fetchone()


@pytest.mark.parametrize('change', [
    'kind', 'head-delete', 'head-replace', 'head-move', 'chat-move', 'message-replace', 'chat-replace',
    'message-tombstone', 'chat-tombstone', 'moved-tombstone', 'participant-scope',
    'updated-scope', 'message-barrier', 'chat-barrier', 'account-barrier',
    'participant-barrier', 'updated-barrier', 'moved-participant-barrier',
])
def test_live_source_loss_retires_the_entire_job(data, change):
    from app.persistence import sqlite_api
    from tests.test_history_kind_adoption import synthetic_kind

    f, repo, spec, _, _, _, policy = data
    seal(data)
    now = f.clock.now.isoformat()
    def replace_source(table, where):
        # A displacing write must roll back. An explicit delete and reinsert
        # must retire the original result, even if the bytes are identical.
        query = f'SELECT * FROM {table}{where}'
        rows = list(map(tuple, db.execute(query)))
        with pytest.raises(sqlite_api.IntegrityError, match='source_displacing_insert'):
            db.execute(f'INSERT OR REPLACE INTO {table} {query}')
        assert list(map(tuple, db.execute(query))) == rows
        assert db.execute('SELECT job_id FROM knowledge_seals').fetchone()[0] == spec.job_id
        db.execute('PRAGMA defer_foreign_keys=ON')
        db.execute(f'DELETE FROM {table}{where}')
        marks = ','.join('?' for _ in rows[0])
        db.executemany(f'INSERT INTO {table} VALUES({marks})', rows)

    with repo.database.transaction() as db:
        if change == 'kind':
            db.execute("UPDATE account_messages SET event_kind_json=? WHERE message_id='m-0-0'",
                       (json.dumps(synthetic_kind('non_message_event')),))
        elif change == 'head-replace':
            replace_source('account_heads', '')
        elif change == 'head-delete':
            db.execute("DELETE FROM account_heads WHERE creator_account_id=?", (ACCOUNT,))
        elif change == 'head-move':
            db.execute("UPDATE account_heads SET creator_account_id='moved' WHERE creator_account_id=?", (ACCOUNT,))
        elif change == 'chat-move':
            db.execute("PRAGMA defer_foreign_keys=ON")
            db.execute("UPDATE account_chats SET chat_id='moved' WHERE chat_id='chat-0'")
            assert not db.execute("SELECT 1 FROM knowledge_seals").fetchone()
            db.execute("UPDATE account_chats SET chat_id='chat-0' WHERE chat_id='moved'")
        elif change == 'message-replace':
            replace_source('account_messages', " WHERE message_id='m-0-0'")
        elif change == 'chat-replace':
            replace_source('account_chats', " WHERE chat_id='chat-0'")
        elif change.endswith('tombstone'):
            kind, key = ('chat', 'chat-0') if change == 'chat-tombstone' else ('message', 'm-0-0')
            db.execute("INSERT INTO entity_tombstones VALUES (?,?,?,'chat-0',1,1,NULL,?)",
                       (ACCOUNT, kind, 'elsewhere' if change == 'moved-tombstone' else key, now))
            if change == 'moved-tombstone':
                db.execute("UPDATE entity_tombstones SET entity_id='m-0-0' WHERE entity_id='elsewhere'")
        elif change == 'moved-participant-barrier':
            db.execute("INSERT INTO deletion_barriers VALUES ('other','participant','synthetic-fan',1,?,'test')",
                       (now,))
            assert db.execute('SELECT job_id FROM knowledge_seals').fetchone()[0] == spec.job_id
            db.execute("UPDATE deletion_barriers SET creator_account_id=? WHERE creator_account_id='other'", (ACCOUNT,))
        elif change.endswith('scope'):
            db.execute("INSERT INTO participant_deletion_chat_scopes VALUES (?,'former',?,1,?)",
                       (ACCOUNT, 'elsewhere' if change == 'updated-scope' else 'chat-0', now))
            if change == 'updated-scope':
                db.execute("UPDATE participant_deletion_chat_scopes SET chat_id='chat-0' WHERE chat_id='elsewhere'")
        else:
            scope, key = {
                'account-barrier': ('account', '*'),
                'chat-barrier': ('conversation', 'chat-0'),
                'message-barrier': ('message', 'm-0-0'),
                'participant-barrier': ('participant', 'synthetic-fan'),
                'updated-barrier': ('message', 'elsewhere'),
            }[change]
            db.execute("INSERT INTO deletion_barriers VALUES (?,?,?,1,?,'test')", (ACCOUNT, scope, key, now))
            if change == 'updated-barrier':
                db.execute("UPDATE deletion_barriers SET scope_key='m-0-0' WHERE scope_key='elsewhere'")
        assert not db.execute('SELECT 1 FROM knowledge_jobs').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_members').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == spec.request_id
        assert db.execute('SELECT epoch FROM knowledge_retirement_epochs').fetchone()[0] == 1
    with pytest.raises(ValueError, match='contribution_unavailable'):
        repo.get_committed(spec.contribution_id, policy=policy)


@pytest.fixture
def retirement_data(tmp_path, change):
    f = make_fixture(tmp_path, conversations=1, messages=2)
    if change.startswith('prior-import'):
        # Establish the imported lifetime before capturing the job input.
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE account_messages SET lifecycle_origin='creator_import',lifecycle_started_at=?",
                       (f.clock.now.isoformat(),))
            if change == 'prior-import-scope':
                db.execute("INSERT INTO participant_deletion_chat_scopes VALUES (?,'former','elsewhere',1,?)",
                           (ACCOUNT, (f.clock.now - timedelta(days=1)).isoformat()))
    yield from make_data(tmp_path, fixture=f)


@pytest.mark.parametrize('change', ['metadata', 'other-account', 'other-source', 'prior-import-barrier',
                                    'prior-import-scope', 'unrelated-head'])
def test_live_source_retirement_preserves_unaffected_work(retirement_data, change):
    f, repo, spec, _, _, _, policy = retirement_data
    now = f.clock.now.isoformat()
    earlier = (f.clock.now - timedelta(days=1)).isoformat()
    seal(retirement_data)
    with repo.database.transaction() as db:
        if change == 'metadata':
            db.execute("UPDATE account_messages SET updated_at=?,event_kind_json=event_kind_json", (earlier,))
            db.execute("UPDATE account_chats SET display_name='Changed'")
        elif change == 'other-account':
            db.execute("INSERT INTO entity_tombstones VALUES ('other','message','m-0-0','chat-0',1,1,NULL,?)",
                       (now,))
        elif change == 'prior-import-scope':
            db.execute("UPDATE participant_deletion_chat_scopes SET chat_id='chat-0' WHERE chat_id='elsewhere'")
        elif change == 'unrelated-head':
            db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+1")
        else:
            db.execute("INSERT INTO deletion_barriers VALUES (?,'message',?,1,?,'test')",
                       (ACCOUNT, 'm-0-0' if change == 'prior-import-barrier' else 'elsewhere', earlier))
        assert db.execute('SELECT job_id FROM knowledge_seals').fetchone()[0] == spec.job_id
        assert not db.execute('SELECT 1 FROM knowledge_retired_intents').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_retirement_epochs').fetchone()


def test_live_source_retirement_rolls_back_with_a_failed_write(data):
    from tests.test_history_kind_adoption import synthetic_kind

    _, repo, spec, *_ = data
    create(data)
    token = repo.claim_attempt(spec.job_id, expected_fence=0, lease_seconds=60, policy=data[-1])
    change = json.dumps(synthetic_kind('non_message_event'))
    sql = "UPDATE account_messages SET event_kind_json=? WHERE message_id='m-0-0'"
    with pytest.raises(RuntimeError, match='rollback'):
        with repo.database.transaction() as db:
            db.execute(sql, (change,))
            assert not db.execute('SELECT 1 FROM knowledge_jobs').fetchone()
            raise RuntimeError('rollback')
    with repo.database.transaction() as db:
        assert db.execute('SELECT state FROM knowledge_jobs').fetchone()[0] == 'running'
        assert not db.execute('SELECT 1 FROM knowledge_retired_intents').fetchone()
        db.execute(sql, (change,))
    with pytest.raises(ValueError, match='knowledge_job_unavailable'):
        repo.stage_member(token, 0, data[5][0], policy=data[-1])


@pytest.fixture(params=['message', 'conversation', 'account', 'participant'])
def later_import(tmp_path, request):
    f = make_fixture(tmp_path, conversations=1, messages=2)
    retention = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now)
    retention.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='enable')
    kind = request.param
    def erase():
        if kind == 'account':
            return retention.delete_all(ACCOUNT)
        key = {'message': 'm-0-0', 'conversation': 'chat-0', 'participant': 'synthetic-fan'}[kind]
        return getattr(retention, 'delete_' + kind)(ACCOUNT, key)

    # A single-message barrier is permanent. Exercise it on the later
    # import after the original conversation has been removed.
    if kind == 'message':
        retention.delete_conversation(ACCOUNT, 'chat-0')
    else:
        erase()
    f.clock.now += timedelta(seconds=1)
    for index in range(2):
        retention.import_message(
            ACCOUNT, action_ref=f'import-{index}',
            conversation={'chat_id': 'chat-0', 'platform_user_id': 'synthetic-fan'},
            message={'message_id': f'm-0-{index}', 'chat_id': 'chat-0', 'sender_platform_user_id': 'synthetic-fan',
                     'text': 'New import', 'sent_at': f.clock.now.isoformat(),
                     'direction': 'inbound'},
        )
    for data in make_data(tmp_path, fixture=f):
        yield data, erase


@pytest.mark.parametrize('delete_again', [False, True])
def test_live_source_retirement_on_restore_respects_a_later_import(later_import, tmp_path, delete_again):
    data, erase = later_import
    f, repo, spec, *_ = data
    seal(data)
    backup_canonical_database(repo.database, tmp_path / 'canonical.backup')
    if delete_again:
        f.clock.now += timedelta(seconds=1)
        erase()
    restore_canonical_with_deletion_barriers(tmp_path / 'canonical.backup', repo.database.path, now=f.clock.now)
    with repo.database.read() as db:
        assert bool(db.execute("SELECT 1 FROM account_messages WHERE message_id='m-0-0'").fetchone()) != delete_again
        assert bool(db.execute('SELECT 1 FROM knowledge_seals WHERE job_id=?',
                               (spec.job_id,)).fetchone()) != delete_again
        assert bool(db.execute('SELECT 1 FROM knowledge_retired_intents WHERE request_id=?',
                               (spec.request_id,)).fetchone()) == delete_again


def test_live_source_retirement_does_not_scan_unrelated_sources(data):
    f, repo, spec, *_ = data
    create(data)
    now = f.clock.now.isoformat()

    def work(db, kind):
        count = 0

        def step():
            nonlocal count
            count += 1
            return 0

        db.execute('SAVEPOINT measure')
        db.set_progress_handler(step, 1)
        try:
            db.execute("INSERT INTO deletion_barriers VALUES (?,?,'unrelated',1,?,'test')", (ACCOUNT, kind, now))
        finally:
            db.set_progress_handler(None, 0)
            db.execute('ROLLBACK TO measure')
            db.execute('RELEASE measure')
        return count

    with repo.database.transaction() as db:
        kinds = ('message', 'conversation')
        # Warm the connection before comparing identical writes on the same database.
        for kind in kinds:
            work(db, kind)
        before = {kind: work(db, kind) for kind in kinds}
        db.executemany("INSERT INTO knowledge_sources VALUES(?,?,?,?,?,?,?,?)", (
            (spec.job_id, i + 2, ACCOUNT, f'chat-{i + 1}', f'other-{i}', 'p', str(i), b'{}')
            for i in range(2048)
        ))
        for kind in kinds:
            assert work(db, kind) <= before[kind] + 100


def insert_readable_compact(db, staged, *, damage=None):
    from app.models.knowledge_contributions import ContributionManifest, record_digest
    from app.persistence.seal_integrity import SealDigestInput, SealMember, seal_digest

    header = compact_header(db, staged)
    header['source_valid_until'] = staged[0][1]._source_valid_until(db, header['job_id'])
    if damage == 'expiry':
        header['source_valid_until'] += 1
    members = [compact_member(db, staged, ordinal) for ordinal in range(header['member_count'])]
    if damage == 'record_bytes':
        members[0]['payload'] += b' '
    identities = [SealMember.model_validate({key: member[key] for key in SealMember.model_fields})
                  for member in members]
    manifest = ContributionManifest(
        contribution_id=header['contribution_id'], job_id=header['job_id'],
        attempt_fence=header['sealing_attempt_fence'], job_attempt_id=header['sealing_job_attempt_id'],
        scope_sha256=header['spec_sha256'], member_count=header['member_count'],
        ordered_members_sha256=members_digest(identities), profile_sha256=header['profile_sha256'],
        authorization_epoch=header['authorization_epoch'], source_valid_until=header['source_valid_until'])
    header['manifest_sha256'] = record_digest(manifest)
    fields = {key: header[key] for key in SealDigestInput.model_fields.keys() - {'members'}}
    header['seal_sha256'] = seal_digest(SealDigestInput(**fields, members=tuple(identities)))
    if damage == 'unchecked':
        header['seal_sha256'] = 'f' * 64
    compact_profile(db, staged)
    insert_compact_row(db, 'knowledge_seals', header)
    for member in members:
        insert_compact_row(db, 'knowledge_results', member)
    db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (header['job_id'],))
    return manifest


def test_readable_compact_export(compact):
    (_, repo, spec, members, profile, _, policy), _ = compact
    with repo.database.transaction() as db:
        manifest = insert_readable_compact(db, compact)
    exported = repo.export_document(spec.contribution_id, policy=policy)
    assert exported['manifest'] == manifest.model_dump(mode='json')
    assert exported['profile'] == profile.model_dump(mode='json')
    assert [row['source'] for row in exported['members']] == [m.model_dump(mode='json') for m in members]
    for item in exported['members']:
        raw = item['record_utf8'].encode()
        assert json.loads(raw)['schema_version'] == 'nlp-result.v4'
        assert v2.read_record(raw, profile=profile).profile == profile
        assert item['identity']['record_sha256'] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize(('damage', 'reason'), [
    ('record_bytes', 'knowledge_member_corrupt'),
    ('source_content', 'knowledge_source_digest_mismatch'),
    ('source_version', 'knowledge_source_changed'),
    ('profile', 'knowledge_profile_corrupt'),
    ('scope', 'knowledge_scope_invalid'),
    ('member', 'knowledge_inventory_invalid'),
    ('expiry', 'knowledge_manifest_corrupt'),
    ('unchecked', 'knowledge_seal_corrupt'),
])
def test_compact_reader_refuses_damage(compact, monkeypatch, damage, reason):
    (f, repo, spec, _, _, _, policy), _ = compact
    guard = repo.source_guard
    read_source = guard.read_source

    def damaged_source(*args):
        source = read_source(*args)
        if damage == 'source_content':
            return source.model_copy(update={'text': 'different text'})
        return source.model_copy(update={'content_hash': 'different-version'})

    if damage in ('source_content', 'source_version'):
        if damage == 'source_content':
            original = guard.binding
            monkeypatch.setattr(guard, 'binding', lambda source: original(source.model_copy(update={'text': 'Thanks pricing'})))
        monkeypatch.setattr(guard, 'read_source', damaged_source)
    with repo.database.transaction() as db:
        insert_readable_compact(db, compact, damage=damage)
        if damage == 'member':
            db.execute('CREATE TEMP VIEW knowledge_results AS SELECT * FROM main.knowledge_results WHERE ordinal=0')
        if damage == 'profile':
            db.execute("CREATE TEMP VIEW knowledge_result_profiles AS SELECT digest,CAST(document||' ' AS BLOB) AS document "
                       'FROM main.knowledge_result_profiles')
        if damage == 'scope':
            policy = replace(policy, identity_authority=replace(policy.identity_authority, organization_id='other'))

        @contextmanager
        def snapshot(*args, **kwargs):
            yield db

        monkeypatch.setattr(repo.database, 'transaction', snapshot)
        with pytest.raises(ValueError, match=f'^{reason}$'):
            repo.export_document(spec.contribution_id, policy=policy)
        for table in ('knowledge_results', 'knowledge_result_profiles'):
            db.execute(f'DROP VIEW IF EXISTS temp.{table}')


def test_compact_lookup_refuses_duplicate_origin(compact, monkeypatch):
    (_, repo, spec, _, _, _, policy), _ = compact
    with repo.database.transaction() as db:
        insert_readable_compact(db, compact)
        db.execute('CREATE TEMP VIEW knowledge_contributions AS SELECT job_id,contribution_id,manifest_sha256 '
                   'FROM main.knowledge_seals')

        @contextmanager
        def snapshot(*args, **kwargs):
            yield db

        monkeypatch.setattr(repo.database, 'transaction', snapshot)
        with pytest.raises(ValueError, match='knowledge_origin_conflict'):
            repo.export_document(spec.contribution_id, policy=policy)
        db.execute('DROP VIEW temp.knowledge_contributions')


def test_saved_result_page_merges_legacy_and_compact(current_data):
    from types import SimpleNamespace
    from app.services.saved_results import saved_result_page

    _, repo, spec, _, _, _, _ = current_data
    expected = []
    _, _, _, members, profile, frames, policy = current_data
    with repo.database.transaction() as db:
        for index in range(53):
            job = str(uuid4())
            contribution = f'00000000-0000-4000-8000-{index:012x}'
            item = list(current_data)
            item[2] = spec.model_copy(update={'job_id': job, 'request_id': job, 'contribution_id': contribution})
            repo.create_job_in(db, item[2], members, profile_bytes=canonical_bytes(profile), policy=policy)
            token = repo.claim_attempt_in(db, job, expected_fence=0, lease_seconds=60, policy=policy)
            for ordinal, frame in enumerate(frames):
                repo.stage_member_in(db, token, ordinal, frame, policy=policy)
            if index % 2:
                insert_readable_compact(db, (item, token))
            else:
                write_legacy_fixture(db, repo, token, policy)
            expected.append({'contribution_id': contribution, 'kind': 'Full'})
    owner = SimpleNamespace(creator_account_id=spec.creator_account_id, installation_id=spec.installation_id,
                            organization_id=spec.organization_id)
    first = saved_result_page(repo.database, owner)
    assert first == {'items': expected[:50], 'next': expected[49]['contribution_id']}
    assert saved_result_page(repo.database, owner, first['next']) == {'items': expected[50:], 'next': None}


@pytest.mark.parametrize('path', ['saved-page', 'erasure', 'pin-selection', 'source-lookup', 'incremental-skip'])
def test_compact_proof_precedes_reader_decisions(compact, monkeypatch, path):
    from types import SimpleNamespace
    from app.analytics.nlp_erasure import FindingsErasure
    from app.models.knowledge_contributions import record_digest
    from app.analytics.nlp_report_maintenance import ReportMaintenance, ReportMaintenanceRefused, selected_profile
    from app.analytics.nlp_recovery import _binding
    from app.persistence.committed_results import ResultReader
    from app.services.saved_results import saved_result_page

    (f, repo, spec, members, profile, _, policy), _ = compact
    with repo.database.transaction() as db:
        manifest = insert_readable_compact(db, compact, damage='record_bytes' if path == 'source-lookup' else 'unchecked')
        refs = ((manifest.contribution_id, record_digest(manifest)),)
        selection = (1, 'selected', None, profile.identity_digest(), spec.installation_id)
        binding = _binding(refs, None, None, spec.organization_id)
        selection_row = {'selection_binding': binding, 'profile_sha256': profile.identity_digest()}
        member = members[0]

        @contextmanager
        def snapshot(*args, **kwargs):
            yield db

        monkeypatch.setattr(repo.database, 'transaction', snapshot)
        if path == 'saved-page':
            with pytest.raises(ValueError, match='knowledge_seal_corrupt'):
                saved_result_page(repo.database, spec)
        elif path == 'erasure':
            message = member.location.message_id

            reports = SimpleNamespace(execute=lambda *_: db.execute("SELECT ?", (spec.contribution_id,)))
            erasure = SimpleNamespace(clock=lambda: f.clock.now)
            assert FindingsErasure._valid_until(erasure, reports, ResultReader(db), ACCOUNT, member.source.account_scope,
                                                message, f.clock.now + timedelta(days=1)) == (False, None)
        elif path == 'pin-selection':
            fields = db.execute('PRAGMA main.table_info(knowledge_seals)').fetchall()
            columns = ','.join("'9' AS manifest_sha256" if field['name'] == 'manifest_sha256' else field['name']
                               for field in fields)
            db.execute(f'CREATE TEMP VIEW knowledge_seals AS SELECT {columns} FROM main.knowledge_seals')
            with pytest.raises(ReportMaintenanceRefused, match='report_selection_unavailable'):
                selected_profile(db, ACCOUNT, selection, selection_row, {})
            db.execute('DROP VIEW temp.knowledge_seals')
        elif path == 'source-lookup':
            monkeypatch.setattr(repo.source_guard, 'read_source', lambda *_: pytest.fail('unverified source lookup'))
            with pytest.raises(ValueError, match='knowledge_member_corrupt'):
                repo.get_committed(spec.contribution_id, policy=policy)
        else:
            with pytest.raises(ReportMaintenanceRefused, match='report_recovery_invalid'):
                ReportMaintenance._recovery_children(db, ACCOUNT, json.loads(binding), {'unrelated': None},
                                                     repo.source_guard.budget(), False)


@pytest.mark.parametrize(('fault', 'expected'), [('scope', 'invalid'), ('source_version', 'superseded')])
def test_compact_adapter_verdict(compact, fault, expected):
    from app.persistence.committed_results import ResultReader, validate_committed

    (_, repo, spec, _, _, _, _), _ = compact
    guard = repo.source_guard
    with repo.database.transaction() as db:
        insert_readable_compact(db, compact)
        reader = ResultReader(db)
        rows = reader.capture(reader.locate(spec.contribution_id))
        budget = guard.budget()
        live = {location: guard.read_source(db, spec, location, budget, repo.clock()) for location in rows.locations}
        scope = ACCOUNT, spec.installation_id, spec.organization_id
        if fault == 'scope':
            scope = (*scope[:2], 'other')
        else:
            first = next(iter(live))
            live[first] = live[first].model_copy(update={'content_hash': 'different-version'})
        result = validate_committed(rows, live, scope=scope, now=repo.clock(), source_guard=guard)
        assert result.outcome == expected
        reason = 'knowledge_scope_invalid' if fault == 'scope' else 'knowledge_source_changed'
        assert result.reason == reason

@pytest.mark.parametrize('expired', (False, True), ids=('live', 'expired'))
def test_seal_refuses_backdated_clock_sample(current_data, monkeypatch, expired):
    from app.persistence import contributions

    (_, repo, spec, _, _, _, policy), token = stage_compact(current_data, lease_seconds=1 if expired else 60)
    fixture = current_data[0]
    fixture.clock.now += timedelta(milliseconds=125)
    sample = repo.clock()
    delay = 1 if expired else 3
    assert (delay < 2) is expired
    assert (sample + delay >= token.lease_expires_at) is expired
    with repo.database.read() as db:
        kind = type(db)
        claimed_at = db.execute('SELECT claimed_at FROM knowledge_attempts WHERE job_id=?', (spec.job_id,)).fetchone()[0]
    assert claimed_at < sample < token.lease_expires_at
    execute, digest = kind.execute, contributions.seal_digest
    inserts = []

    def advance_after_sampling(seal):
        assert seal.sealed_at == sample
        fixture.clock.now += timedelta(seconds=delay)
        return digest(seal)

    def observe_insert(connection, sql, parameters=()):
        if sql.startswith('INSERT INTO knowledge_seals'):
            inserts.append(sql)
        return execute(connection, sql, parameters)

    monkeypatch.setattr(contributions, 'seal_digest', advance_after_sampling)
    monkeypatch.setattr(kind, 'execute', observe_insert)
    with pytest.raises(ValueError, match='knowledge_sealing_time_invalid'):
        repo.commit(token, policy=policy)
    assert not inserts


def _delay_before_result(current_data, monkeypatch, *, lease, delay, after_members):
    (f, repo, spec, _, _, _, policy), token = stage_compact(current_data, lease_seconds=lease)
    with repo.database.read() as db:
        kind = type(db)
    execute = kind.execute
    attempted = []

    def clock_shift(connection, sql, parameters=()):
        if sql.startswith('INSERT INTO knowledge_results'):
            attempted.append(parameters[1])
        result = execute(connection, sql, parameters)
        if ((after_members == 0 and sql.startswith('INSERT INTO knowledge_seals'))
                or (after_members == 1 and sql.startswith('INSERT INTO knowledge_results') and len(attempted) == 1)):
            f.clock.now += timedelta(seconds=delay)
        return result

    monkeypatch.setattr(kind, 'execute', clock_shift)
    with pytest.raises(ValueError, match='knowledge_sealing_time_invalid'):
        repo.commit(token, policy=policy)
    assert attempted == list(range(after_members))
    with repo.database.read() as db:
        assert not db.execute('SELECT 1 FROM knowledge_results WHERE job_id=?', (spec.job_id,)).fetchone()
        assert db.execute('SELECT count(*) FROM knowledge_members WHERE job_id=?', (spec.job_id,)).fetchone()[0] == 2


def test_result_refuses_lease_expired_since_seal(current_data, monkeypatch):
    _delay_before_result(current_data, monkeypatch, lease=1, delay=1.25, after_members=0)


def test_result_refuses_stale_seal_sample_with_live_lease(current_data, monkeypatch):
    _delay_before_result(current_data, monkeypatch, lease=60, delay=3, after_members=0)


def test_second_result_refuses_stale_seal_sample(current_data, monkeypatch):
    _delay_before_result(current_data, monkeypatch, lease=60, delay=3, after_members=1)


def test_lost_commit_response_reuses_manifest_without_execution_rows(compact):
    (_, repo, spec, _, _, _, policy), token = compact
    manifest = repo.commit(token, policy=policy)
    with repo.database.read() as db:
        for table in ('knowledge_jobs', 'knowledge_sources', 'knowledge_members',
                      'knowledge_attempts', 'knowledge_contributions'):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM knowledge_seals').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM knowledge_retired_intents').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM knowledge_retirement_epochs').fetchone()[0] == 0
        repo.verify_capacity_in(db)
    assert repo.commit(token, policy=policy) == manifest
    assert repo.get_committed(spec.contribution_id, policy=policy) == manifest
    assert create(compact[0])['job_id'] == spec.job_id


def test_legacy_insert_closed(compact):
    (_, repo, spec, _, _, _, policy), token = compact
    with repo.database.transaction() as db:
        with pytest.raises(sqlite_api.IntegrityError, match='knowledge_legacy_closed'):
            db.execute('INSERT INTO knowledge_contributions VALUES(?,?,?,?,?,?,?)',
                       (spec.contribution_id, spec.job_id, b'{}', 'a' * 64, token.attempt_fence,
                        token.job_attempt_id, repo.clock() + 60))


def test_admission_ignores_retained_failures(current_data):
    _, repo, spec, _, _, _, policy = current_data
    # Retained failures exercise the former job-count limit without consuming live slots.
    with repo.database.transaction() as db:
        db.executemany("INSERT INTO knowledge_jobs(job_id,installation_id,request_id,contribution_id,"
                       "creator_account_id,spec,spec_sha256,profile,state,created_at) VALUES(?,?,?,?,?,?,?,?,'failed',?)",
                       ((job, spec.installation_id, job, str(uuid4()), spec.creator_account_id,
                         b'{}', 'b' * 64, b'{}', repo.clock()) for job in (str(uuid4()) for _ in range(4096))))
    _, manifest = seal(current_data)
    assert repo.get_committed(spec.contribution_id, policy=policy) == manifest


def _seal_messages(data, start, stop):
    f, repo, template, _, profile, frames, policy = data
    identity = content_identity(f.source)
    example = v2.read_record(frames[0])
    budget = repo.source_guard.budget()
    with repo.database.transaction() as db:
        sources = [repo.source_guard.read_source(db, template, ('chat-0', f'm-0-{index}'), budget, repo.clock())
                   for index in range(start, stop)]
        members = [SourceMemberSpec(ordinal=ordinal, location=source.location.model_dump(),
            source=source_binding(source), source_revision=source.source_revision,
            text_sha256=hashlib.sha256(source.text.encode()).hexdigest()) for ordinal, source in enumerate(sources)]
        job = str(uuid4())
        spec = template.model_copy(update=dict(job_id=job, request_id=job, contribution_id=str(uuid4()),
            input=InputIdentity(canonical_revision=identity.revision,
                canonical_content_sha256=identity.content_digest.removeprefix('sha256:'),
                inventory_sha256=inventory_digest(members), source_count=len(members))))
        repo.create_job_in(db, spec, members, profile_bytes=canonical_bytes(profile), policy=policy)
        token = repo.claim_attempt_in(db, job, expected_fence=0, lease_seconds=60, policy=policy)
        for member in members:
            tasks = tuple(task.model_copy(update=dict(source=member.source,
                result=task.result.model_copy(update={'text_sha256': member.text_sha256}))) for task in example.tasks)
            frame = v2.encode_record(example.model_copy(update=dict(source=member.source, tasks=tasks)))
            repo.stage_member_in(db, token, member.ordinal, frame, policy=policy)
        return repo.commit_in(db, token, policy=policy)


def test_message_4097_is_analysed(current_data):
    from tests.continuous_analytics_fixture import advance, insert_message

    f, repo, _, _, _, _, policy = current_data
    with repo.database.transaction() as db:
        for index in range(2, 4096):
            insert_message(db, 'chat-0', f'm-0-{index}', f.clock.now - timedelta(days=8), index)
        advance(db)
    for start in range(0, 4096, 512):
        assert _seal_messages(current_data, start, start + 512).member_count == 512
    with repo.database.transaction() as db:
        assert db.execute('SELECT count(DISTINCT message_id) FROM knowledge_results').fetchone()[0] == 4096
        assert not db.execute('SELECT 1 FROM knowledge_jobs').fetchone()
        insert_message(db, 'chat-0', 'm-0-4096', f.clock.now)
        advance(db)
    manifest = _seal_messages(current_data, 4096, 4097)
    assert repo.get_committed(manifest.contribution_id, policy=policy) == manifest
    with repo.database.read() as db:
        assert db.execute('SELECT count(DISTINCT message_id) FROM knowledge_results').fetchone()[0] == 4097
        assert db.execute('SELECT count(*) FROM knowledge_result_profiles').fetchone()[0] == 1


def _sql_literals(source):
    import ast

    def literal(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return ''.join(literal(value) if isinstance(value, ast.Constant) else '?' for value in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = literal(node.left), literal(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    def visit(node):
        value = literal(node)
        if value is not None:
            yield node.lineno, value
        else:
            for child in ast.iter_child_nodes(node):
                yield from visit(child)

    yield from visit(ast.parse(source))


def _normalize_sql(sql):
    import re

    tokens = re.findall(r"""--[^\n]*|/\*.*?\*/|"(?:[^"]|"")*"|'(?:[^']|'')*'|`[^`]*`|\[[^\]]*\]|\w+|[^\s]""",
                        sql, re.S)
    return ' '.join(token.strip("\"'`[]").lower() for token in tokens
                    if not token.startswith(('--', '/*')))


def test_only_checked_writer_inserts_seals():
    import inspect
    import re

    sites = []
    app = PROFILE.parents[4] / 'app'
    insert = re.compile(r'\b(?:insert(?: or \w+)?|replace) into (?:\w+ \. )?knowledge_seals\b')
    for pattern in ('*.py', '*.sql'):
        for path in app.rglob(pattern):
            raw = path.read_text(encoding='utf-8')
            literals = _sql_literals(raw) if path.suffix == '.py' else [(1, raw)]
            for line, sql in literals:
                if 'into' in sql.lower():
                    sites.extend((path.relative_to(app).as_posix(), line)
                                 for _ in insert.finditer(_normalize_sql(sql)))
    migration = 'persistence/sql/0049_archive_results.sql'
    assert [path for path, _ in sites] == ['persistence/contributions.py', migration]
    # The migration may only copy the previously checked rows with their original policy.
    sql = (app / migration).read_text(encoding='utf-8')
    assert 'CREATE TABLE retained_seals AS SELECT * FROM knowledge_seals;' in sql
    assert 'INSERT INTO knowledge_seals SELECT *,90 FROM retained_seals;' in sql
    _, line = sites[0]
    source, start = inspect.getsourcelines(ContributionRepository.commit_in)
    assert start <= line < start + len(source)
    before = ''.join(source[:line - start])
    assert before.index('self._immediate_transaction(db)') < before.index('self._promotion_members(')


@pytest.mark.parametrize('statement', (
    """db.execute('INSERT INTO "knowledge_seals" SELECT * FROM knowledge_seals WHERE 0')""",
    """db.execute('REPLACE INTO knowledge_seals SELECT * FROM knowledge_seals WHERE 0')""",
    """db.execute('INSERT INTO ' + 'knowledge_' 'seals SELECT * FROM knowledge_seals WHERE 0')""",
), ids=('quoted', 'replace', 'split'))
def test_insert_site_check_detects_sql_literal_forms(monkeypatch, statement):
    writer = PROFILE.parents[4] / 'app/persistence/contributions.py'
    read = Path.read_text

    def add_statement(path, *args, **kwargs):
        contents = read(path, *args, **kwargs)
        if path == writer:
            return f'{contents}\n\ndef extra_insert(db):\n    {statement}\n'
        return contents

    monkeypatch.setattr(Path, 'read_text', add_statement)
    with pytest.raises(AssertionError, match='contributions.py'):
        test_only_checked_writer_inserts_seals()


@pytest.mark.parametrize('failure', ('clock', 'authority'))
def test_promotion_rechecks_after_readback(compact, monkeypatch, failure):
    from app.persistence import contributions

    (f, repo, spec, _, _, _, policy), token = compact
    validate = contributions.validate_committed
    readback = False

    def checked(*args, **kwargs):
        nonlocal readback
        result = validate(*args, **kwargs)
        assert result.outcome == 'valid'
        readback = True
        if failure == 'clock':
            f.clock.now += timedelta(seconds=61)
        return result

    scope = repo._write_scope

    def authorize(db, spec, policy, phase):
        if readback and failure == 'authority':
            raise ValueError('authority_revoked')
        return scope(db, spec, policy, phase)

    with monkeypatch.context() as patch:
        patch.setattr(contributions, 'validate_committed', checked)
        patch.setattr(repo, '_write_scope', authorize)
        with pytest.raises(ValueError, match='knowledge_attempt_stale|authority_revoked'):
            repo.commit(token, policy=policy)
    with repo.database.read() as db:
        assert not db.execute('SELECT 1 FROM knowledge_seals WHERE job_id=?', (spec.job_id,)).fetchone()
        assert db.execute('SELECT state FROM knowledge_jobs WHERE job_id=?', (spec.job_id,)).fetchone()[0] == 'running'


def test_promotion_refuses_a_deferred_transaction(compact):
    (_, repo, _, _, _, _, policy), token = compact
    with repo.database.transaction(immediate=False) as db:
        with pytest.raises(ValueError, match='knowledge_immediate_transaction_required'):
            repo.commit_in(db, token, policy=policy)


def test_caught_promotion_failure_poisons_the_writer(compact, monkeypatch):
    from app.persistence.database import SQLiteConfigurationError

    (_, repo, spec, _, _, _, policy), token = compact

    def interrupted(*args):
        raise RuntimeError('interrupted after readback')

    monkeypatch.setattr(repo, '_finish_promotion', interrupted)
    with pytest.raises(SQLiteConfigurationError, match='requires rollback'):
        with repo.database.transaction() as db:
            with pytest.raises(RuntimeError, match='interrupted after readback'):
                repo.commit_in(db, token, policy=policy)
    with repo.database.read() as db:
        assert db.execute('SELECT state FROM knowledge_jobs WHERE job_id=?', (spec.job_id,)).fetchone()[0] == 'running'
        assert not db.execute('SELECT 1 FROM knowledge_results LIMIT 1').fetchone()

def test_saved_marker_follows_sealed_result_and_message_revision(data, monkeypatch):
    from types import SimpleNamespace
    from contextlib import nullcontext
    from app.api.endpoints import saved_data
    from app.startup_state import StartupStates

    fixture, repo, spec, *_ = data
    owner = SimpleNamespace(creator_account_id=spec.creator_account_id, installation_id=spec.installation_id,
                            organization_id=spec.organization_id)
    monkeypatch.setattr(saved_data, "transport_manager", SimpleNamespace(canonical_database=repo.database))
    monkeypatch.setattr(saved_data, "_access_owner", lambda *_: owner)
    monkeypatch.setattr(saved_data, "_sessions", SimpleNamespace(is_open=lambda *_: True))
    store = SimpleNamespace(database=SimpleNamespace(transaction=lambda **_: nullcontext(None)))
    monkeypatch.setattr(saved_data, "analytics_source", SimpleNamespace(readiness=lambda _: "ready"))
    state = SimpleNamespace(startup_states=StartupStates(lambda: None),
                            analytics_scheduler=SimpleNamespace(rows=fixture.rows, closed=False))
    request = SimpleNamespace(app=SimpleNamespace(state=state), cookies={})
    watch = saved_data.saved_session_events(request, store)
    before = watch.read()
    seal(data)
    sealed = watch.read()
    assert sealed != before
    wake = []
    with watch.database.observe_commits(lambda: wake.append(True)):
        fixture.follow()
        assert wake
    after = watch.read()
    assert after != sealed and after == watch.read()
    with repo.database.transaction() as db:
        db.execute("""INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at)
                      VALUES ('unrelated',1,?)""", (fixture.clock.now.isoformat(),))
    assert watch.read() == after
    state.analytics_scheduler.closed = True
    assert watch.read() == sealed
    state.analytics_scheduler.closed = False
    fixture.clock.now += timedelta(days=90)
    assert watch.read() == sealed
    fixture.clock.now -= timedelta(days=90)
    assert watch.read() == after
    with repo.database.transaction() as db:
        assert db.execute("""UPDATE account_heads SET canonical_revision=canonical_revision+1
                             WHERE creator_account_id=?""", (owner.creator_account_id,)).rowcount == 1
    assert watch.read() != after
    monkeypatch.setattr(saved_data._sessions, "is_open", lambda *_: False)
    monkeypatch.setattr(fixture.rows, "read", lambda *_a, **_kw: pytest.fail("locked archive read"))
    assert watch.read() == ("locked",)


def test_received_deletion_retires_sealed_results_and_analysis_rows(data):
    from tests.test_projection_v2 import STREAM, commit_seed, envelope, identity

    f, repo, spec, *_ = data
    key = commit_seed(f.repositories, account_id=ACCOUNT, chats=[])
    seal(data)
    f.follow()
    with repo.database.read() as db:
        places = dict(db.execute('SELECT message_id,rowid FROM account_messages'))
        assert db.execute('SELECT 1 FROM knowledge_results').fetchone()
    with f.stores.projections.database.read_snapshot() as db:
        assert {r[0] for r in db.execute('SELECT place FROM message_analysis')} == set(places.values())

    deletion = envelope('ingest.delta', {
        **identity(STREAM, account_id=ACCOUNT), 'event_id': str(uuid4()), 'source_seq': 1,
        'acquisition_origin': 'passive',
        'change': {'type': 'message.delete', 'message_id': 'm-0-0', 'chat_id': 'chat-0'},
    })
    assert f.repositories.history.commit_delta(key, deletion).status == 'accepted'
    with repo.database.read() as db:
        assert not db.execute("SELECT 1 FROM account_messages WHERE message_id='m-0-0'").fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_results').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_seals').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == spec.request_id
    f.follow()
    with f.stores.projections.database.read_snapshot() as db:
        assert [r[0] for r in db.execute('SELECT place FROM message_analysis')] == [places['m-0-1']]
