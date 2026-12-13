"""Invented typed results against real canonical and disposable SQLite stores."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import random
from uuid import UUID, uuid4

import pytest

from app.analytics.canonical_source import read_transaction_evidence
from app.analytics.nlp_contribution_sources import ContributionSourceGuard
from app.analytics.database import ProjectionsDatabase
from app.analytics.nlp_contribution_replay import replay_contribution
from app.analytics.nlp_findings_store import FindingsStore, source_binding
from app.analytics.query_execution import QuestionBudget, QuestionLimits
from app.core.config import settings
from app.models.knowledge_contributions import (
    CapabilityBinding, InputIdentity, JobSpec, SourceMemberSpec, inventory_digest, members_digest,
)
from app.nlp import v2
from app.nlp.profiles import read_profile
from app.persistence.backup import backup_canonical_database, verify_backup
from app.persistence.contributions import ContributionRepository
from app.persistence.text_analysis_preview import TextAnalysisPreviewStore
from app.persistence.retention import CreatorVaultRetention
from app.persistence.retention_restore import restore_canonical_with_deletion_barriers
from app.security.runtime_policy import AuthContext, AuthorizationEpoch, IdentityAccountAuthority, RuntimePolicy
from tests.continuous_analytics_fixture import ACCOUNT, NOW, make_fixture, cleanup

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
PROFILE = Path(__file__).resolve().parents[1] / 'shared/nlp/v2/fixtures/joint-profile.json'


def make_data(tmp_path, now=NOW, *, fixture=None):
    f = fixture if fixture is not None else make_fixture(tmp_path, conversations=1, messages=2, now=now)
    profile = read_profile(PROFILE.read_bytes())
    policy = RuntimePolicy(AuthContext('principal', ACCOUNT, 'creator'), AuthorizationEpoch(1),
        identity_authority=IdentityAccountAuthority('organization', 'installation', 'key', 'jkt', (), ()))
    repository = ContributionRepository(f.repositories.database, source_guard=ContributionSourceGuard(), clock=lambda: f.clock.now.timestamp())
    budget = QuestionBudget(QuestionLimits(max_records=100_000, wall_clock_ms=30_000))
    with f.repositories.database.read() as db:
        sources = [read_transaction_evidence(db, ACCOUNT, {'conversation_id': 'chat-0', 'message_id': f'm-0-{i}'}, budget)
                   for i in range(2)]
    identity = f.source.read_identity(ACCOUNT)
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
def current_data(tmp_path):
    # The default runtime measures retention on the wall clock, so the sources are dated from it too.
    yield from make_data(tmp_path, datetime.now(timezone.utc))


def create(data):
    _, repo, spec, members, profile, _, policy = data
    return repo.create_job(spec, members, profile_bytes=profile.model_dump_json().encode(), policy=policy)


def seal(data):
    _, repo, spec, _, _, frames, policy = data
    create(data)
    token = repo.claim_attempt(spec.job_id, expected_fence=0, lease_seconds=60, policy=policy)
    for ordinal, frame in enumerate(frames):
        repo.stage_member(token, ordinal, frame, policy=policy)
    return token, repo.commit(token, policy=policy)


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
    assert manifest.ordered_members_sha256 == members_digest([original, newer])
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


def test_crash_after_seal_replay_is_exact_idempotent_and_rebuilds_deleted_projection(data, tmp_path, monkeypatch):
    f, repo, spec, _, profile, frames, policy = data
    _, manifest = seal(data)  # No derived import before reopening the repository.
    repo = ContributionRepository(f.repositories.database, source_guard=ContributionSourceGuard(), clock=repo.clock)
    monkeypatch.setattr(settings, 'environment', 'production')
    assert repo.get_committed(spec.contribution_id, policy=policy) == manifest
    path = tmp_path / 'replay.sqlite3'
    for attempt in range(2):
        projections = ProjectionsDatabase(path)
        findings = FindingsStore(projections)
        findings.select(ACCOUNT, profile, mode='paused')
        page = replay_contribution(repo, findings, spec.contribution_id, policy=policy, limit=1)
        assert page['imported'] == 1 and not page['complete']
        # Lost page response redelivery neither changes completion nor repeats work.
        assert replay_contribution(repo, findings, spec.contribution_id, policy=policy, limit=1)['imported'] == 0
        assert replay_contribution(repo, findings, spec.contribution_id, policy=policy,
                                   after_ordinal=page['after_ordinal'])['complete']
        with projections.read() as db:
            saved = [bytes(r[0]) for r in db.execute('SELECT document FROM nlp_records ORDER BY record_digest')]
            assert saved == sorted(frames, key=lambda b: hashlib.sha256(b).hexdigest())
            assert db.execute('SELECT count(*) FROM nlp_jobs WHERE state="running"').fetchone()[0] == 0
        if attempt == 0:
            # All connections are context-owned and closed; delete only this fixture DB.
            path.unlink()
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


def test_wrong_account_and_producer_tampering_refuse(data):
    f, repo, spec, _, _, _, policy = data
    seal(data)
    with pytest.raises(ValueError):
        repo.get_committed(spec.contribution_id, policy=replace(policy, identity=AuthContext('other', 'other', 'creator')))
    with pytest.raises(Exception, match='knowledge_member_immutable'):
        with f.repositories.database.transaction() as db:
            db.execute('UPDATE knowledge_members SET producing_attempt_fence=2')


def test_backup_export_and_restore_respect_newer_deletion_barriers(data, tmp_path):
    f, repo, spec, _, _, frames, policy = data
    seal(data)
    backup = tmp_path / 'knowledge.backup.sqlite3'
    manifest = backup_canonical_database(f.repositories.database, backup)
    assert verify_backup(backup) == manifest
    assert manifest.high_water['knowledge_contributions']['rows'] > 0
    exported = repo.export_document(spec.contribution_id, policy=policy)
    assert [m['record_utf8'].encode() for m in exported['members']] == frames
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


def test_producer_identity_changes_digest_and_sealed_state_cannot_reopen(data):
    f, repo, spec, _, _, _, policy = data
    seal(data)
    from app.models.knowledge_contributions import MemberIdentity
    exported = repo.export_document(spec.contribution_id, policy=policy)
    identities = [MemberIdentity.model_validate_json(json.dumps(m['identity'])) for m in exported['members']]
    changed = identities[0].model_copy(update={'producing_job_attempt_id': str(uuid4())})
    assert members_digest([changed, identities[1]]) != exported['manifest']['ordered_members_sha256']
    with pytest.raises(Exception, match='knowledge_job_terminal'):
        with f.repositories.database.transaction() as db:
            db.execute("UPDATE knowledge_jobs SET state='pending' WHERE job_id=?", (spec.job_id,))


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


def test_positive_typed_findings_and_stable_occurrence_ids_survive_export_and_replay(data, tmp_path):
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
    findings = FindingsStore(ProjectionsDatabase(tmp_path / 'positive-replay.sqlite3'))
    findings.select(ACCOUNT, profile, mode='paused')
    replay_contribution(repo, findings, spec.contribution_id, policy=policy)
    assert repo.export_document(spec.contribution_id, policy=policy) == first
    with findings.database.read() as db:
        assert bytes(db.execute('SELECT document FROM nlp_records WHERE record_digest=?',
                                (hashlib.sha256(frames[0]).hexdigest(),)).fetchone()[0]) == frames[0]


def _positive(profile, frame):
    value = json.loads(frame)
    for task in value['tasks']:
        payload = task['result']['payload']
        descriptor = next(t for c in profile.components for t in c.tasks if t.task == payload['task'])
        payload['outcome'] = 'assessed_findings'
        payload['findings'] = ([{'topic_id': descriptor.enabled_ids[0]}] if payload['task'] == 'message_topics' else
                               [{'concept_id': descriptor.enabled_ids[0], 'span': {'start': 0, 'end': 6}}])
    return json.dumps(value).encode()


def _additional(data, message_ids):
    f, repo, spec, _, profile, frames, policy = data
    from tests.continuous_analytics_fixture import insert_message, advance
    with f.repositories.database.transaction() as db:
        for mid in message_ids:
            insert_message(db, 'chat-0', mid, f.clock.now)
        advance(db)
    budget = repo.source_guard.budget()
    with f.repositories.database.read() as db:
        sources = [read_transaction_evidence(db, ACCOUNT, {'conversation_id': 'chat-0', 'message_id': mid}, budget)
                   for mid in message_ids]
    identity = f.source.read_identity(ACCOUNT)
    members, results = [], []
    for ordinal, source in enumerate(sources):
        binding = source_binding(source)
        members.append(SourceMemberSpec(ordinal=ordinal, location=source.location.model_dump(), source=binding,
            source_revision=source.source_revision, text_sha256=hashlib.sha256(source.text.encode()).hexdigest()))
        frame = json.loads(_positive(profile, frames[0]))
        frame['source'] = binding.model_dump(mode='json')
        for task in frame['tasks']:
            task['source'] = binding.model_dump(mode='json')
        results.append(json.dumps(frame).encode())
    new_id = str(uuid4())
    other = spec.model_copy(update={'request_id': new_id, 'job_id': new_id, 'contribution_id': str(uuid4()),
        'input': InputIdentity(canonical_revision=identity.revision,
            canonical_content_sha256=identity.content_digest.removeprefix('sha256:'),
            inventory_sha256=inventory_digest(members), source_count=len(members))})
    repo.create_job(other, members, profile_bytes=profile.model_dump_json().encode(), policy=policy)
    token = repo.claim_attempt(other.job_id, expected_fence=0, lease_seconds=60, policy=policy)
    for ordinal, frame in enumerate(results):
        repo.stage_member(token, ordinal, frame, policy=policy)
    return other, repo.commit(token, policy=policy), results


@pytest.mark.parametrize('retirement', ['delete', 'edit'])
@pytest.mark.parametrize('partial', [False, True])
def test_origin_retirement_fences_saved_publication_freeze_and_bounded_erasure(data, retirement, partial):
    f, repo, spec, _, profile, frames, policy = data
    frames[:] = [_positive(profile, frame) for frame in frames]
    seal(data)
    other, _, other_frames = _additional(data, ['independent-d'])
    findings = FindingsStore(f.stores.database)
    findings.select(ACCOUNT, profile, mode='paused')
    replay_contribution(repo, findings, spec.contribution_id, policy=policy, limit=1 if partial else 64)
    replay_contribution(repo, findings, other.contribution_id, policy=policy)
    from app.analytics.nlp_findings_store import checked_snapshot, require_current_snapshot, bind_generation
    identity = f.source.read_identity(ACCOUNT)
    frozen = findings.freeze(ACCOUNT, identity)
    with f.stores.database.read() as db:
        assert len(checked_snapshot(db, frozen)['records']) == (2 if partial else 3)
    from app.analytics.pipeline import AnalyticsPipeline
    from app.analytics.nlp_findings_store import check_generation
    pipeline = AnalyticsPipeline(f.source, projections=f.stores.projections, enrichment=f.pipeline.enrichment,
        clock=lambda: f.clock.now, nlp_findings=frozen, nlp_authorize=lambda: None, nlp_admit=lambda: None)
    pipeline.rebuild_account(ACCOUNT)
    published = f.stores.database.active_generation(ACCOUNT).generation_id
    if retirement == 'delete':
        target = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-1' if partial else 'm-0-0')
    else:
        with f.repositories.database.transaction() as db:
            db.execute('UPDATE account_messages SET text=? WHERE creator_account_id=? AND message_id=?',
                       ('edited', ACCOUNT, 'm-0-1' if partial else 'm-0-0'))
        target = 0
    # No cleanup has run. The remaining old source is still live but its whole origin is retired.
    with f.stores.database.transaction() as db:
        generation = db.execute('SELECT * FROM projection_generations WHERE generation_id=?', (published,)).fetchone()
        with pytest.raises(ValueError, match='origin_retired'):
            check_generation(db, generation, current=True, verify_records=False)
        with pytest.raises(ValueError, match='origin_retired'):
            check_generation(db, generation, current=False)
        with pytest.raises(ValueError, match='origin_retired'):
            checked_snapshot(db, frozen)
        with pytest.raises(ValueError, match='origin_retired'):
            require_current_snapshot(db, frozen)
        with pytest.raises(ValueError, match='origin_retired'):
            bind_generation(db, 'not-published', frozen, 'base', identity)
    current = findings.freeze(ACCOUNT, f.source.read_identity(ACCOUNT))
    with f.stores.database.read() as db:
        value = checked_snapshot(db, current)
        assert value['records'] == [hashlib.sha256(other_frames[0]).hexdigest()]
        assert all(v['assessed'] == 1 and v['missing'] >= 1 for v in value['coverage'].values())
    # A reopened projection has no implicit access to a stored canonical path.
    reopened = ProjectionsDatabase(f.stores.database.path)
    with pytest.raises(ValueError, match='checker_unavailable'):
        FindingsStore(reopened).freeze(ACCOUNT, f.source.read_identity(ACCOUNT))
    reopened.bind_contribution_origins(repo.origin_is_live, repo.origin_epoch)
    assert FindingsStore(reopened).freeze(ACCOUNT, f.source.read_identity(ACCOUNT)) == current
    from app.analytics.nlp_erasure import FindingsErasure
    erasure = FindingsErasure(f.source, f.stores.projections, clock=lambda: f.clock.now)
    for _ in range(80):
        if erasure.step(ACCOUNT, target, account_wide=0):
            break
    else:
        pytest.fail('bounded erasure did not finish')
    with f.stores.database.read() as db:
        assert [bytes(r[0]) for r in db.execute('SELECT document FROM nlp_records')] == other_frames
    assert replay_contribution(repo, findings, other.contribution_id, policy=policy)['imported'] == 0


@pytest.mark.parametrize("event", ["edit", "expiry"])
def test_origin_read_refuses_changes_before_its_result_is_used(data, event):
    from app.models.knowledge_contributions import record_digest
    from app.analytics.opaque_refs import account_ref

    fixture, repo, _, _, _, _, _ = data
    spec, manifest, frames = _additional(data, ["origin-proof"])
    with repo.database.read() as db:
        store = db.execute("SELECT store_id FROM knowledge_store_identity").fetchone()[0]
    key = store, spec.contribution_id, record_digest(manifest), account_ref(ACCOUNT), hashlib.sha256(frames[0]).hexdigest()
    with pytest.raises(ValueError, match="nlp_snapshot_stale" if event == "edit" else "nlp_origin_retired"):
        with repo.origin_snapshot():
            assert repo.origin_is_live(*key) == 1
            assert repo.origin_is_live(*key) == 1
            if event == "edit":
                with repo.database.transaction() as writer:
                    writer.execute("UPDATE account_messages SET text='revised fictional source' WHERE creator_account_id=?",
                                   (ACCOUNT,))
            else:
                fixture.clock.now += timedelta(days=91)
    assert repo.origin_is_live(*key) == 0


def test_origin_lookup_uses_digest_index_constant_query_count_and_fresh_ttl(data, monkeypatch):
    f, repo, _, _, _, _, policy = data
    spec, manifest, frames = _additional(data, [f'bounded-{i}' for i in range(16)])
    from app.models.knowledge_contributions import record_digest
    from app.analytics.opaque_refs import account_ref
    with f.repositories.database.read() as db:
        store = db.execute('SELECT store_id FROM knowledge_store_identity').fetchone()[0]
        plan = ' '.join(str(tuple(r)) for r in db.execute("EXPLAIN QUERY PLAN SELECT document FROM knowledge_members INDEXED BY knowledge_member_digest "
            "WHERE job_id=? AND json_extract(identity,'$.record_sha256')=?", (spec.job_id, hashlib.sha256(frames[0]).hexdigest())))
        assert 'knowledge_member_digest' in plan
    queries = []
    connect = f.repositories.database.connect
    def traced():
        db = connect()
        db.set_trace_callback(queries.append)
        return db
    monkeypatch.setattr(f.repositories.database, 'connect', traced)
    for frame in frames:
        before = len(queries)
        assert repo.origin_is_live(store, spec.contribution_id, record_digest(manifest), account_ref(ACCOUNT), hashlib.sha256(frame).hexdigest()) == 1
        statements = queries[before:]
        assert len([q for q in statements if q.lstrip().upper().startswith('SELECT')]) <= 6
        assert not any('FROM knowledge_sources s LEFT JOIN account_messages' in q for q in statements)
    f.clock.now += timedelta(days=91)
    assert repo.origin_is_live(store, spec.contribution_id, record_digest(manifest), account_ref(ACCOUNT), hashlib.sha256(frames[0]).hexdigest()) == 0


@pytest.mark.parametrize('lazy', [False, True])
def test_factory_reopen_binds_canonical_owner_before_reads_and_retirement(data, lazy):
    from app.analytics.factory import create_analytics_stores
    from app.analytics.nlp_findings_store import checked_snapshot
    f, repo, spec, _, profile, _, policy = data
    seal(data)
    findings = FindingsStore(f.stores.database)
    findings.select(ACCOUNT, profile, mode='paused')
    replay_contribution(repo, findings, spec.contribution_id, policy=policy)
    frozen = findings.freeze(ACCOUNT, f.source.read_identity(ACCOUNT))
    stores = create_analytics_stores('sqlite', projections_path=f.stores.database.path,
        canonical_database=f.repositories.database, activation=f.repositories.projection_activation,
        canonical_identity_reader=f.source.read_identity, retention_clock=lambda: f.clock.now, lazy=lazy)
    try:
        if lazy:
            stores.projections.ensure_ready()
            database = stores.projections._store.database
        else:
            database = stores.database
        with database.read() as db:
            assert len(checked_snapshot(db, frozen)['records']) == 2
        CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
        with database.read() as db, pytest.raises(ValueError, match='origin_retired'):
            checked_snapshot(db, frozen)
    finally:
        stores.projections.close()


def test_default_runtime_reopen_has_read_fence_without_execution_configuration(current_data):
    from app.analytics.runtime import configure_default_analytics_runtime, reset_analytics_runtimes
    from app.analytics.nlp_findings_store import checked_snapshot
    f, repo, spec, _, profile, _, policy = current_data
    seal(current_data)
    findings = FindingsStore(f.stores.database)
    findings.select(ACCOUNT, profile, mode='paused')
    replay_contribution(repo, findings, spec.contribution_id, policy=policy)
    frozen = findings.freeze(ACCOUNT, f.source.read_identity(ACCOUNT))
    try:
        runtime = configure_default_analytics_runtime(f.source, backend='sqlite',
            projections_path=f.stores.database.path, canonical_database=f.repositories.database,
            activation=f.repositories.projection_activation, post_commit_rebuild_enabled=False)
        assert runtime.findings is None
        projections = runtime.pipeline.projections
        projections.ensure_ready()
        with projections._store.database.read() as db:
            assert len(checked_snapshot(db, frozen)['records']) == 2
        projections.close()
    finally:
        reset_analytics_runtimes()


def test_unbound_factory_owner_refuses_saved_origins_without_quarantine(data):
    from app.analytics.factory import create_analytics_stores
    from app.analytics.nlp_contribution_origins import OriginCheckerUnavailable
    from app.analytics.nlp_findings_store import checked_snapshot
    f, repo, spec, _, profile, _, policy = data
    seal(data)
    findings = FindingsStore(f.stores.database)
    findings.select(ACCOUNT, profile, mode='paused')
    replay_contribution(repo, findings, spec.contribution_id, policy=policy)
    frozen = findings.freeze(ACCOUNT, f.source.read_identity(ACCOUNT))
    from app.analytics.pipeline import AnalyticsPipeline
    pipeline = AnalyticsPipeline(f.source, projections=f.stores.projections, enrichment=f.pipeline.enrichment,
        clock=lambda: f.clock.now, nlp_findings=frozen, nlp_authorize=lambda: None, nlp_admit=lambda: None)
    pipeline.rebuild_account(ACCOUNT)
    active = f.stores.database.active_generation(ACCOUNT)
    stores = create_analytics_stores('sqlite', projections_path=f.stores.database.path,
        activation=f.repositories.projection_activation, canonical_identity_reader=f.source.read_identity,
        retention_clock=lambda: f.clock.now, lazy=True)
    try:
        with pytest.raises(OriginCheckerUnavailable):
            stores.projections.ensure_ready()
        assert not stores.projections._needs_recovery
        assert not list(f.stores.database.path.parent.glob('*.corrupt*'))
        with f.stores.database.read() as db:
            assert len(checked_snapshot(db, frozen)['records']) == 2
        assert f.stores.database.active_generation(ACCOUNT) == active
    finally:
        stores.projections.close()


def test_identical_record_keeps_live_exact_origin_and_refuses_unknown_owner(data):
    from app.analytics.nlp_findings_store import checked_snapshot
    f, repo, spec, members, profile, frames, policy = data
    seal(data)
    selected = [members[1].model_copy(update={'ordinal': 0})]
    intent = str(uuid4())
    other = spec.model_copy(update={'request_id': intent, 'job_id': intent, 'contribution_id': str(uuid4()),
        'input': spec.input.model_copy(update={'source_count': 1, 'inventory_sha256': inventory_digest(selected)})})
    repo.create_job(other, selected, profile_bytes=profile.model_dump_json().encode(), policy=policy)
    token = repo.claim_attempt(intent, expected_fence=0, lease_seconds=60, policy=policy)
    repo.stage_member(token, 0, frames[1], policy=policy)
    repo.commit(token, policy=policy)
    findings = FindingsStore(f.stores.database)
    findings.select(ACCOUNT, profile, mode='paused')
    replay_contribution(repo, findings, spec.contribution_id, policy=policy)
    assert replay_contribution(repo, findings, other.contribution_id, policy=policy)['imported'] == 0
    CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    frozen = findings.freeze(ACCOUNT, f.source.read_identity(ACCOUNT))
    with f.stores.database.read() as db:
        assert checked_snapshot(db, frozen)['records'] == [hashlib.sha256(frames[1]).hexdigest()]
    original = repo.origin_is_live
    f.stores.database.bind_contribution_origins(lambda *args: None, repo.origin_epoch)
    with f.stores.database.read() as db, pytest.raises(ValueError, match='checker_unavailable'):
        checked_snapshot(db, frozen)
    f.stores.database.bind_contribution_origins(original, repo.origin_epoch)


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
    f.pipeline.project_account(ACCOUNT)
    backup_canonical_database(repo.database, tmp_path / 'canonical.backup')
    backup_projections_database(f.stores.database, tmp_path / 'projection.backup')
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
    from tests.test_history_kind_adoption import synthetic_kind

    f, repo, spec, _, _, _, policy = data
    seal(data)
    now = f.clock.now.isoformat()
    with repo.database.transaction() as db:
        if change == 'kind':
            db.execute("UPDATE account_messages SET event_kind_json=? WHERE message_id='m-0-0'",
                       (json.dumps(synthetic_kind('non_message_event')),))
        elif change == 'head-replace':
            db.execute("INSERT OR REPLACE INTO account_heads SELECT * FROM account_heads")
        elif change == 'head-delete':
            db.execute("DELETE FROM account_heads WHERE creator_account_id=?", (ACCOUNT,))
        elif change == 'head-move':
            db.execute("UPDATE account_heads SET creator_account_id='moved' WHERE creator_account_id=?", (ACCOUNT,))
        elif change == 'chat-move':
            db.execute("PRAGMA defer_foreign_keys=ON")
            db.execute("UPDATE account_chats SET chat_id='moved' WHERE chat_id='chat-0'")
            assert not db.execute("SELECT 1 FROM knowledge_jobs").fetchone()
            db.execute("UPDATE account_chats SET chat_id='chat-0' WHERE chat_id='moved'")
        elif change == 'message-replace':
            db.execute("INSERT OR REPLACE INTO account_messages SELECT * FROM account_messages WHERE message_id='m-0-0'")
        elif change == 'chat-replace':
            db.execute("INSERT OR REPLACE INTO account_chats SELECT * FROM account_chats WHERE chat_id='chat-0'")
        elif change.endswith('tombstone'):
            kind, key = ('chat', 'chat-0') if change == 'chat-tombstone' else ('message', 'm-0-0')
            db.execute("INSERT INTO entity_tombstones VALUES (?,?,?,'chat-0',1,1,NULL,?)",
                       (ACCOUNT, kind, 'elsewhere' if change == 'moved-tombstone' else key, now))
            if change == 'moved-tombstone':
                db.execute("UPDATE entity_tombstones SET entity_id='m-0-0' WHERE entity_id='elsewhere'")
        elif change == 'moved-participant-barrier':
            db.execute("INSERT INTO deletion_barriers VALUES ('other','participant','synthetic-fan',1,?,'test')",
                       (now,))
            assert db.execute('SELECT job_id FROM knowledge_jobs').fetchone()[0] == spec.job_id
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
        assert not db.execute('SELECT 1 FROM knowledge_contributions').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_members').fetchone()
        assert db.execute('SELECT request_id FROM knowledge_retired_intents').fetchone()[0] == spec.request_id
        assert db.execute('SELECT epoch FROM knowledge_retirement_epochs').fetchone()[0] == 1
    with pytest.raises(ValueError, match='contribution_unavailable'):
        repo.get_committed(spec.contribution_id, policy=policy)


@pytest.mark.parametrize('change', ['metadata', 'other-account', 'other-source', 'prior-import-barrier',
                                    'prior-import-scope', 'unrelated-head'])
def test_live_source_retirement_preserves_unaffected_work(data, change):
    f, repo, spec, _, _, _, policy = data
    now = f.clock.now.isoformat()
    earlier = (f.clock.now - timedelta(days=1)).isoformat()
    if change.startswith('prior-import'):
        # Creator-import metadata is part of the lifetime, established before execution.
        with repo.database.transaction() as db:
            db.execute("UPDATE account_messages SET lifecycle_origin='creator_import',lifecycle_started_at=?", (now,))
            if change == 'prior-import-scope':
                db.execute("INSERT INTO participant_deletion_chat_scopes VALUES (?,'former','elsewhere',1,?)",
                           (ACCOUNT, earlier))
    seal(data)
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
        assert db.execute('SELECT job_id FROM knowledge_contributions').fetchone()[0] == spec.job_id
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

    erase()
    f.clock.now += timedelta(seconds=1)
    for index in range(1 if kind == 'message' else 2):
        retention.import_message(
            ACCOUNT, action_ref=f'import-{index}',
            conversation={'chat_id': 'chat-0', 'platform_user_id': 'synthetic-fan'},
            message={'message_id': f'm-0-{index}', 'chat_id': 'chat-0', 'sender_platform_user_id': 'synthetic-fan',
                     'text': 'New import', 'sent_at': (f.clock.now - timedelta(days=1)).isoformat(),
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
        assert bool(db.execute('SELECT 1 FROM knowledge_contributions WHERE job_id=?',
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
