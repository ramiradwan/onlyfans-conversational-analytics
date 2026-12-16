"""Registered children whose whole input is their one source."""
from dataclasses import replace
from uuid import uuid4

import pytest

from app.analytics import nlp_contribution_sources, nlp_preview_scope, query_identity, source_snapshot
from app.models.knowledge_contributions import (
    JobSpec, SourceScopedInput, SourceScopedJobSpec, inventory_digest, record_digest,
)
from app.models.text_analysis_jobs import EnrollmentIntent, ExecutionParameters, SourceScopedPlan
from app.nlp import v2
from app.nlp.profiles import canonical_bytes
from app.persistence.committed_results import ResultReader
from app.persistence.contributions import _load
from tests.continuous_analytics_fixture import ACCOUNT, advance, insert_message
from tests.test_text_analysis_jobs import (  # noqa: F401
    authority_basis, contribution_data, execution, prepare, seal_child,
)

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


def scoped_plan(x, members=None):
    members = list(members or x.members)
    parameters = {k: v for k, v in x.plan.model_dump(mode='python').items() if k != 'input'}
    return SourceScopedPlan(**parameters, input=SourceScopedInput(
        canonical_revision=members[0].source_revision, inventory_sha256=inventory_digest(members)))


def refuse_account_scans(monkeypatch):
    calls = []

    def refused(*args, **kwargs):
        calls.append(True)
        raise AssertionError('account scan')
    for module in (source_snapshot, nlp_contribution_sources, nlp_preview_scope, query_identity):
        monkeypatch.setattr(module, 'scan_identity', refused)
    return calls


def enroll(x):
    parameters = ExecutionParameters.model_validate({k: v for k, v in x.plan.model_dump().items() if k != 'input'})
    intent = EnrollmentIntent(external_key=str(uuid4()), run_context=x.intent.run_context, parameters=parameters)
    with x.repo.database.transaction() as db:
        return x.store.enroll_in(db, intent, policy=x.policy)


def prepare_child(x, enrollment, plan, members=None):
    with x.repo.database.transaction() as db:
        return x.store.prepare_child_in(db, enrollment.enrollment_id, plan, list(members or x.members),
                                        profile_bytes=x.profile.model_dump_json().encode(), policy=x.policy)


def stored_spec(x, job_id):
    with x.repo.database.read() as db:
        row = db.execute('SELECT spec,spec_sha256 FROM knowledge_jobs WHERE job_id=?', (job_id,)).fetchone()
        intent = db.execute('SELECT spec_sha256 FROM text_analysis_intents WHERE job_id=?', (job_id,)).fetchone()
        if row is None:
            origin = ResultReader(db).locate(job_id, by_job=True)
            assert origin.error is None
            return canonical_bytes(origin.spec), origin.header['spec_sha256'], intent[0]
    return bytes(row[0]), row[1], intent[0]


def head_revision(x):
    with x.repo.database.read() as db:
        return db.execute('SELECT canonical_revision FROM account_heads WHERE creator_account_id=?',
                          (ACCOUNT,)).fetchone()[0]


def test_a_registered_child_prepares_commits_and_exports_without_an_account_scan(execution, monkeypatch):
    x = execution(one=True)
    calls = refuse_account_scans(monkeypatch)
    child = prepare_child(x, enroll(x), scoped_plan(x))
    manifest = seal_child(x, child)
    raw, digest, intent_digest = stored_spec(x, child.job_id)
    spec = _load(JobSpec, raw)
    assert type(spec) is SourceScopedJobSpec and spec.input.source_count == 1
    assert canonical_bytes(spec) == raw and record_digest(spec) == digest == intent_digest == manifest.scope_sha256
    baseline = replace(x.policy, text_analysis_authority=None, text_analysis_fence=None)
    saved = x.repo.export_document(child.contribution_id, policy=baseline)
    assert saved['members'][0]['record_utf8'].encode() == v2.encode_record(
        v2.read_record(x.frames[0]), reference_profile=True)
    assert calls == []


@pytest.mark.parametrize('kind', ['license', 'preview'])
def test_a_v1_job_document_decodes_to_the_same_bytes_and_digests(execution, kind):
    x = execution(kind)
    receipt = prepare(x)
    raw, digest, intent_digest = stored_spec(x, receipt.job_id)
    decoded = _load(JobSpec, raw)
    assert type(decoded) is JobSpec and decoded == JobSpec.model_validate_json(raw)
    assert canonical_bytes(decoded) == raw and record_digest(decoded) == digest == intent_digest
    with pytest.raises(ValueError):
        SourceScopedJobSpec.model_validate_json(raw)


def test_the_two_job_versions_stay_closed(execution):
    x = execution(one=True)
    child = prepare_child(x, enroll(x), scoped_plan(x))
    raw, _, _ = stored_spec(x, child.job_id)
    with pytest.raises(ValueError):
        JobSpec.model_validate_json(raw)
    widened = raw.replace(b'"inventory_sha256"', b'"canonical_content_sha256":"' + b'0' * 64 + b'","inventory_sha256"')
    with pytest.raises(ValueError):
        _load(JobSpec, widened)


@pytest.mark.parametrize('version', [[], {}, None, 'knowledge-job.v3', 1], ids=['list', 'object', 'missing', 'future', 'number'])
def test_invalid_job_version_is_a_validation_error(execution, version):
    import json

    x = execution(one=True)
    child = prepare_child(x, enroll(x), scoped_plan(x))
    raw, _, _ = stored_spec(x, child.job_id)
    assert type(_load(JobSpec, raw)) is SourceScopedJobSpec
    document = json.loads(raw)
    if version is None:
        del document['schema_version']
    else:
        document['schema_version'] = version
    with pytest.raises(ValueError):
        _load(JobSpec, json.dumps(document).encode())


def test_an_unrelated_arrival_leaves_the_child_identity_alone(execution):
    x = execution(one=True)
    enrollment = enroll(x)
    # The plan is built from a read before the arrival. The child is created after it.
    plan = scoped_plan(x)
    with x.repo.database.transaction() as db:
        insert_message(db, 'chat-0', 'unrelated-arrival', x.f.clock.now)
        advance(db)
    revision = head_revision(x)
    assert revision > x.members[0].source_revision
    child = prepare_child(x, enrollment, plan)
    later = [member.model_copy(update={'source_revision': revision}) for member in x.members]
    assert prepare_child(x, enrollment, scoped_plan(x, later), later) == child
    manifest = seal_child(x, child)
    assert manifest.contribution_id == child.contribution_id


def test_a_v1_child_created_after_an_unrelated_arrival_is_refused(execution):
    x = execution(one=True)
    enrollment = enroll(x)
    with x.repo.database.transaction() as db:
        insert_message(db, 'chat-0', 'unrelated-arrival', x.f.clock.now)
        advance(db)
    with pytest.raises(ValueError, match='knowledge_input_changed'):
        prepare_child(x, enrollment, x.plan)


def test_a_plan_newer_than_the_source_read_is_refused(execution):
    x = execution(one=True)
    enrollment = enroll(x)
    newer = [member.model_copy(update={'source_revision': head_revision(x) + 1}) for member in x.members]
    with pytest.raises(ValueError, match='knowledge_input_changed'):
        prepare_child(x, enrollment, scoped_plan(x, newer), newer)


def test_an_edited_source_refuses_the_child(execution):
    x = execution(one=True)
    enrollment = enroll(x)
    plan = scoped_plan(x)
    with x.repo.database.transaction() as db:
        db.execute("UPDATE account_messages SET text=text || ' edited',content_hash='edited-source' "
                   'WHERE creator_account_id=? AND message_id=?', (ACCOUNT, x.members[0].location.message_id))
        advance(db)
    with pytest.raises(ValueError, match='knowledge_source_changed'):
        prepare_child(x, enrollment, plan)


def test_a_source_scoped_job_needs_a_registered_child(execution, contribution_data):
    x = execution(one=True)
    _, repo, original, members, profile, _, policy = contribution_data
    job_id = str(uuid4())
    spec = SourceScopedJobSpec(**{**original.model_dump(mode='python'), 'schema_version': 'knowledge-job.v2',
        'request_id': job_id, 'job_id': job_id, 'contribution_id': str(uuid4()),
        'input': SourceScopedInput(canonical_revision=members[0].source_revision,
                                   inventory_sha256=inventory_digest(members[:1]))})
    with pytest.raises(ValueError, match='knowledge_source_scope_invalid'):
        repo.create_job(spec, members[:1], profile_bytes=canonical_bytes(profile), policy=policy)


def test_the_preview_path_still_scans_the_account(execution, monkeypatch):
    x = execution('preview')
    calls, scan = [], nlp_contribution_sources.scan_identity

    def counted(*args, **kwargs):
        calls.append(True)
        return scan(*args, **kwargs)
    monkeypatch.setattr(nlp_contribution_sources, 'scan_identity', counted)
    assert prepare(x).state == 'prepared'
    assert calls


@pytest.mark.parametrize('value', [True, 1.0, 0, 2])
def test_one_source_requires_an_integer_one(value):
    with pytest.raises(ValueError):
        SourceScopedInput(canonical_revision=1, inventory_sha256='0'*64, source_count=value)


def test_upgrade_preserves_a_v1_child_and_enables_v2(tmp_path, monkeypatch, request):
    from functools import partial
    import shutil
    from app.persistence import migrations
    from app.persistence.backup import backup_canonical_database, verify_backup
    from tests import continuous_analytics_fixture as fixtures

    from app.analytics import canonical_source
    # The historic reader used the same live-source rules without this later index hint.
    live = canonical_source._LIVE_EVIDENCE
    monkeypatch.setattr(canonical_source, '_LIVE_EVIDENCE',
                        live.replace(' INDEXED BY participant_deletion_chat_scopes_latest', ''))
    previous = tmp_path / 'previous'
    previous.mkdir()
    for source in migrations.CANONICAL_MIGRATIONS_DIR.glob('*.sql'):
        if int(source.name[:4]) <= 21:
            shutil.copy2(source, previous / source.name)
    with monkeypatch.context() as patch:
        patch.setattr(fixtures, 'create_canonical_repositories',
                      partial(fixtures.create_canonical_repositories, migrations_dir=previous))
        x = request.getfixturevalue('execution')(one=True)
    # Simulate the former writer's full sums only while seeding the old catalog.
    monkeypatch.setattr(x.repo, '_capacity', x.repo._scan_capacity)
    enrollment = enroll(x)
    with pytest.raises(ValueError, match='knowledge_source_scope_schema'):
        prepare_child(x, enrollment, scoped_plan(x))
    with x.repo.database.read() as db:
        assert db.execute('SELECT count(*) FROM text_analysis_intents').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM knowledge_jobs').fetchone()[0] == 0
    from app.persistence import contributions
    from tests.test_knowledge_contributions import write_legacy_fixture

    def old_capacity(db, table):
        jobs, used = x.repo._scan_capacity(db)
        return dict(live_jobs=jobs, live_bytes=used, storage_units=used, exempt_bytes=0)

    def old_job(db, job_id, policy):
        row = db.execute('SELECT * FROM knowledge_jobs WHERE job_id=?', (job_id,)).fetchone()
        spec = _load(JobSpec, row['spec'])
        x.repo._scope(policy, spec)
        return row, spec, x.profile

    with monkeypatch.context() as patch:
        patch.setattr(contributions, 'capacity_values', old_capacity)
        patch.setattr(ResultReader, 'locate', lambda *args, **kwargs: None)
        patch.setattr(x.repo, '_job', old_job)
        old = prepare_child(x, enrollment, x.plan)
        from tests.test_text_analysis_jobs import activate

        activate(x, old)
        with x.held() as current, x.repo.database.transaction() as db:
            token = x.repo.claim_attempt_in(db, old.job_id, expected_fence=0, lease_seconds=60, policy=current)
            x.repo.stage_member_in(db, token, 0, x.frames[0], policy=current)
            write_legacy_fixture(db, x.repo, token, current)
    identity = stored_spec(x, old.job_id)
    # Result reads expect the migrated catalog, so the stored row is compared across the upgrade.
    query = 'SELECT * FROM knowledge_contributions WHERE contribution_id=?'
    with x.repo.database.read() as db:
        stored = dict(db.execute(query, (old.contribution_id,)).fetchone())

    monkeypatch.delattr(x.repo, '_capacity')
    assert migrations.MigrationRunner(x.repo.database).run()[0] == 22
    with x.repo.database.read() as db:
        row = db.execute(query, (old.contribution_id,)).fetchone()
        assert {key: row[key] for key in stored} == stored
    original = x.repo.export_document(old.contribution_id, policy=x.policy)
    monkeypatch.setattr(canonical_source, '_LIVE_EVIDENCE', live)
    assert prepare_child(x, enrollment, scoped_plan(x)).job_id == old.job_id
    assert stored_spec(x, old.job_id) == identity
    assert x.repo.export_document(old.contribution_id, policy=x.policy) == original
    _, _, _, members, _, frames, _ = request.getfixturevalue('contribution_data')
    x.members = [members[1].model_copy(update={'ordinal': 0})]
    x.frames = frames[1:]
    new = prepare_child(x, enrollment, scoped_plan(x))
    seal_child(x, new)
    assert new.job_id != old.job_id
    assert type(_load(JobSpec, stored_spec(x, new.job_id)[0])) is SourceScopedJobSpec
    assert x.repo.export_document(new.contribution_id, policy=x.policy)
    assert x.repo.export_document(old.contribution_id, policy=x.policy) == original
    backup = tmp_path / 'mixed.backup'
    assert backup_canonical_database(x.repo.database, backup) == verify_backup(backup, expected_store='canonical')


def test_a_v1_child_keeps_its_slot_after_an_unrelated_arrival(execution):
    x = execution(one=True)
    enrollment = enroll(x)
    old = prepare_child(x, enrollment, x.plan)
    old_identity = stored_spec(x, old.job_id)
    with x.repo.database.transaction() as db:
        insert_message(db, 'chat-0', 'unrelated-arrival', x.f.clock.now)
        advance(db)
    revision = head_revision(x)
    assert revision > x.members[0].source_revision
    later = [x.members[0].model_copy(update={'source_revision': revision})]
    assert prepare_child(x, enrollment, scoped_plan(x, later), later) == old
    assert stored_spec(x, old.job_id) == old_identity
    assert seal_child(x, old).contribution_id == old.contribution_id


@pytest.mark.parametrize('kind', ['license', 'preview'])
def test_an_explicit_job_rejects_source_scoped_input(execution, kind):
    x = execution(kind, one=True)
    x.plan = scoped_plan(x)
    with pytest.raises(ValueError, match='canonical_content_sha256'):
        prepare(x)
