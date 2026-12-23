"""Real disposable-store recovery with invented canonical findings."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
from uuid import uuid4

import pytest

from app.analytics.factory import create_analytics_stores
from app.analytics.nlp_report_read import _canonical
from app.analytics.nlp_read_projection import _labels
from app.analytics.nlp_literals import POLICY, _POLICY_BYTES
from app.analytics.errors import ProjectionUnavailable
from app.analytics.nlp_recovery import RecoveryCoordinator
from app.models.knowledge_contributions import record_digest
from app.persistence.auth import SQLiteAuthenticationStore
from app.persistence.nlp_dependencies import DependencyPersistence
from app.persistence.retention import CreatorVaultRetention
from tests.continuous_analytics_fixture import ACCOUNT, content_identity, insert_message, advance
from tests.test_knowledge_contributions import data, durable_frame, seal, seal_legacy, _positive
from tests.test_nlp_canonical_execution import execution as licensed_execution, authority_basis

from tests.wait_support import TEST_WAIT_SECONDS

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]


@pytest.mark.parametrize('when',['begin','visibility','same_owner_other_principal'])
def test_current_enrollment_guard_fences_replacement_without_narrowing_saved_scope(licensed_execution,when):
    from app.models.text_analysis_jobs import EnrollmentIntent
    from app.security.text_analysis_policy import encode_run_context
    x=licensed_execution()
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    with x.repository.database.read() as db:
        manifest=x.repository.get_committed(db.execute('SELECT contribution_id FROM knowledge_seals').fetchone()[0],policy=x.policy)
    refs=((manifest.contribution_id,record_digest(manifest)),)
    x.runner.findings.mode(ACCOUNT,'paused')
    coordinator=RecoveryCoordinator(x.repository,DependencyPersistence(x.auth),x.f.source,x.f.stores.projections,
        policy=x.policy,clock=lambda:x.f.clock.now)
    # A paused projection alone cannot override an active canonical enrollment.
    with pytest.raises(ValueError, match='nlp_recovery_selection_busy'):
        coordinator.begin(ACCOUNT,x.profile,refs,intent=str(uuid4()))
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db,x.enrollment.enrollment_id,'paused',policy=x.policy)
    ticket=None
    if when == 'visibility':
        ticket=coordinator.begin(ACCOUNT,x.profile,refs,intent=str(uuid4()))
    target=x.enrollment.enrollment_id
    with x.repository.database.transaction() as db:
        if when != 'same_owner_other_principal':
            x.jobs.set_enrollment_mode_in(db,target,'retired',policy=x.policy)
            other=x.jobs.enroll_in(db,EnrollmentIntent(external_key=str(uuid4()),
                run_context=encode_run_context(x.context),parameters=x.owner.parameters),policy=x.policy)
            target=other.enrollment_id
            x.jobs.set_enrollment_mode_in(db,target,'paused',policy=x.policy)
        db.execute('INSERT INTO text_analysis_account_current VALUES(?,?,?,?,?)',
            (x.context.installation_id,ACCOUNT,x.context.principal_id,1,target))
    if when == 'same_owner_other_principal':
        coordinator.policy=replace(x.policy,identity=replace(x.policy.identity,principal_id='another-current-principal'))
        ticket=coordinator.begin(ACCOUNT,x.profile,refs,intent=str(uuid4()))
        with coordinator.visibility(ticket):
            pass
    else:
        with pytest.raises(ValueError,match='current_owner_conflict'):
            if ticket is None:
                coordinator.begin(ACCOUNT,x.profile,refs,intent=str(uuid4()))
            else:
                with coordinator.visibility(ticket):
                    pass


def literal_report_rows(db):
    return tuple(db.execute(
        'SELECT f.category_id,f.literal_key,u.key,f.subject_id FROM nlp_report_findings f '
        'JOIN nlp_subjects u ON (u.id,u.account_ref)=(f.subject_id,f.account_ref) '
        'ORDER BY f.message_id,f.span_start,f.span_end,f.category_id'
    ))


def prepare(data, *, loss=False):
    f, repo, spec, members, profile, frames, policy = data
    frames[:] = [_positive(profile, raw) for raw in frames]
    _, manifest = seal(data)
    with f.repositories.database.transaction() as db:
        insert_message(db, 'chat-0', 'pending-source', f.clock.now)
        advance(db)
    authentication = SQLiteAuthenticationStore(f.stores.database.path.parent / 'auth.sqlite3')
    authority = DependencyPersistence(authentication)
    authority.initialize('f' * 64)
    policy = replace(policy, authorization_epoch=authentication.build_runtime_policy(policy.identity).authorization_epoch)
    coordinator = RecoveryCoordinator(repo, authority, f.source, f.stores.projections,
        policy=policy, clock=lambda: f.clock.now)
    refs = ((spec.contribution_id, record_digest(manifest)),)
    if loss:
        original = coordinator.finish(complete(coordinator, coordinator.begin(ACCOUNT, profile, refs,
            intent=str(uuid4()), normalization=_POLICY_BYTES)))
        with f.stores.database.read() as db:
            f.previous_recovery = original['publication'], literal_report_rows(db)
            old_store = db.execute('SELECT store_id FROM projection_store_identity').fetchone()[0]
            assert not db.execute('SELECT 1 FROM projection_generations').fetchone()
        path = f.stores.database.path
        f.stores.projections.close()
        for suffix in ('', '-wal', '-shm'):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
        f.stores = create_analytics_stores('sqlite', projections_path=path,
            canonical_database=f.repositories.database, activation=f.repositories.projection_activation,
            canonical_identity_reader=f.source.read_identity, retention_clock=lambda: f.clock.now)
        with f.stores.database.read() as db:
            assert db.execute('SELECT store_id FROM projection_store_identity').fetchone()[0] != old_store
            assert not db.execute('SELECT 1 FROM nlp_report_sources').fetchone()
        coordinator = RecoveryCoordinator(repo, authority, f.source, f.stores.projections,
            policy=policy, clock=lambda: f.clock.now)
    return coordinator, refs


def test_recovery_refuses_storage_before_committing_the_selection_or_mirror(data, monkeypatch):
    coordinator, refs = prepare(data)
    f, repo, _, _, profile, *_ = data
    with repo.database.read() as db:
        _, used = repo._capacity(db)
    monkeypatch.setattr(repo, 'max_storage_bytes', used)
    with pytest.raises(ValueError, match='knowledge_storage_full'):
        coordinator.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    with repo.database.read() as db:
        assert not db.execute('SELECT 1 FROM findings_selections').fetchone()
        assert repo._capacity(db)[1] == used
    with f.stores.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_accounts').fetchone()


def complete(coordinator, ticket):
    for _ in range(32):
        if ticket.phase == 'complete':
            return ticket
        ticket = coordinator.step(ticket, limit=1)
    pytest.fail('bounded recovery did not finish')


@pytest.mark.parametrize('policy_supported', [False, True])
def test_recover_pinned_members_after_loss_without_dispatch_or_graph(data, policy_supported):
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from tests.test_report_maintenance import Lifecycle

    c, refs = prepare(data)
    f, repo, spec, members, profile, frames, _ = data
    ticket = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()),
                     normalization=_POLICY_BYTES if policy_supported else None)
    # Start with a new analytics file. Neither caller nor scheduler resubmits the pins.
    path = f.stores.database.path.with_name('replacement.sqlite3')
    f.stores.projections.close()
    f.stores = create_analytics_stores('sqlite', projections_path=path,
        canonical_database=f.repositories.database, activation=f.repositories.projection_activation,
        canonical_identity_reader=f.source.read_identity, retention_clock=lambda: f.clock.now)
    reports = ReportMaintenance(repo.database, Lifecycle(f.stores.projections), clock=lambda: f.clock.now.timestamp())
    assert reports.run(ACCOUNT).reconstructed
    from app.analytics.nlp_report_read import _canonical, _report_state
    from app.analytics.opaque_refs import account_ref
    with repo.database.read_snapshot() as db:
        selected = _canonical(db, ACCOUNT, {})
    assert selected.profile == profile and selected.mode == 'paused'
    assert selected.scope == (ACCOUNT, spec.installation_id, spec.organization_id)
    assert bool(selected.recovery['normalization']) is policy_supported
    with f.stores.database.read_snapshot() as db:
        assert _report_state(db, account_ref(ACCOUNT), selected, f.clock.now)['scan_complete']
    expected = {member.location.message_id: hashlib.sha256(durable_frame(raw)).hexdigest() for member, raw in zip(members, frames)}
    with f.stores.database.read() as db:
        assert dict(db.execute("SELECT message_id,record_sha256 FROM nlp_report_sources WHERE status='record'")) == expected
        assert {r[0] for r in db.execute("SELECT contribution_id FROM nlp_report_sources WHERE status='record'")} == {
            spec.contribution_id}
        assert db.execute("SELECT count(*) FROM nlp_report_sources WHERE status='pending'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM nlp_report_findings WHERE task='message_topics'").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM nlp_report_findings WHERE task='concept_mentions'").fetchone()[0] == 2
        assert db.execute("SELECT count(literal_key) FROM nlp_report_findings").fetchone()[0] == 2 * policy_supported
        assert not db.execute("SELECT 1 FROM nlp_jobs").fetchone()
        assert not db.execute("SELECT 1 FROM projection_generations").fetchone()
    assert reports.run(ACCOUNT).outcome == 'idle'
    with repo.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','m-0-0',2,1)", (ACCOUNT,))
    result = reports.run(ACCOUNT)
    assert result.outcome == 'applied' and not result.reconstructed and result.sources == 1
    with f.stores.database.read() as db:
        assert dict(db.execute("SELECT message_id,record_sha256 FROM nlp_report_sources WHERE status='record'")) == expected
        assert db.execute('SELECT count(*) FROM nlp_report_findings').fetchone()[0] == 4
    with repo.database.transaction() as db:
        insert_message(db, 'chat-0', 'unrelated', f.clock.now)
        advance(db)
    with pytest.MonkeyPatch.context() as patch:
        from app.analytics import nlp_report_maintenance
        patch.setattr(nlp_report_maintenance, 'validate_committed',
                      lambda *a, **k: pytest.fail('unrelated arrival reproved retained origin'))
        result = reports.run(ACCOUNT)
        assert not result.reconstructed and result.sources == 1
    with repo.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='replaced',content_hash='update' WHERE message_id='m-0-0'")
        advance(db)
    assert reports.run(ACCOUNT).outcome == 'applied'
    with f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
    with pytest.raises(ValueError):
        with c.visibility(ticket):
            pytest.fail('A retired origin must veto the ticket')


def test_full_projection_loss_recovers_paused_current_population_and_literals(data, tmp_path, monkeypatch):
    c, refs = prepare(data, loss=True)
    f, repo, spec, _, profile, frames, policy = data
    ticket = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()), normalization=_POLICY_BYTES)
    # A lost page response and a new facade do not dispatch processing.
    c.step(ticket, limit=1)
    reopened = DependencyPersistence(SQLiteAuthenticationStore(c.authority.database.path))
    assert reopened.gate is c.authority.gate
    c = RecoveryCoordinator(repo, reopened, f.source, f.stores.projections, policy=c.policy, clock=lambda: f.clock.now)
    ticket = complete(c, ticket)
    output = c.finish(ticket)
    assert c.findings.state(ACCOUNT)['mode'] == 'paused'
    assert output['literal_availability'] == 'current'
    with f.stores.database.read() as db:
        assert {r[0] for r in db.execute("SELECT record_sha256 FROM nlp_report_sources WHERE status='record'")} == {
            hashlib.sha256(durable_frame(raw)).hexdigest() for raw in frames}
        assert db.execute('SELECT count(*) FROM nlp_report_sources').fetchone()[0] == 3
        assert not db.execute('SELECT 1 FROM projection_generations').fetchone()
        from app.nlp.normalization import subject_key

        literals = literal_report_rows(db)
        previous, rows = f.previous_recovery
        assert previous.publication_id != output['publication'].publication_id
        assert len(literals) == len(rows) == 2
        assert [row[:3] for row in literals] == [row[:3] for row in rows]
        for publication_rows in (rows, literals):
            ids_by_key = {}
            keys_by_id = {}
            for _, spelling, key, identifier in publication_rows:
                assert key == subject_key(spelling)
                assert ids_by_key.setdefault(key, identifier) == identifier
                assert keys_by_id.setdefault(identifier, key) == key
        assert not db.execute("SELECT 1 FROM nlp_jobs WHERE state='running'").fetchone()
    assert record_digest(repo.get_committed(spec.contribution_id, policy=policy)) == refs[0][1]
    assert [m['record_utf8'].encode() for m in repo.export_document(spec.contribution_id, policy=policy)['members']] == [durable_frame(raw) for raw in frames]
    from app.analytics.pipeline import AnalyticsPipeline
    from app.analytics.query_runtime import QuestionResources
    from app.models.insights import FindingsRequest, FindingsCategoryFilter
    from app.analytics import licensed_pipeline
    from app.core.config import settings
    from tests.test_text_analysis_identity import make_identity_fixture
    scope = dict(installation_id=spec.installation_id, organization_id=spec.organization_id,
                 installation_key_id='key', installation_key_jkt='jkt')
    reader = make_identity_fixture(tmp_path / 'reader.sqlite3', creator_account_id=ACCOUNT,
                                   scope=scope, now=f.clock.now)
    monkeypatch.setattr(licensed_pipeline, '_auth_store', lambda _: reader.auth)
    monkeypatch.setattr(settings, 'identity_binding_source', 'verified_grants')
    resources = QuestionResources(f.source, AnalyticsPipeline(f.source, projections=c.projections), clock=lambda: f.clock.now)
    try:
        from app.analytics.errors import ProjectionUnavailable
        from app.models.nlp_literals import LiteralFindingsRequest

        stale = LiteralFindingsRequest(request_version='analytics-findings-request.v1',
            expected_publication_id=previous.publication_id, subject_id=rows[0][3], category_id=rows[0][0],
            expected_normalization_sha256='sha256:' + POLICY.sha256)
        with pytest.raises(ProjectionUnavailable):
            resources.findings(reader.policy, stale)
        request = FindingsRequest(request_version='analytics-findings-request.v1',
            expected_publication_id=output['publication'].publication_id,
            category_filter=FindingsCategoryFilter(task='message_topics', category_id='topic.synthetic'))
        response = resources.findings(reader.policy, request)
        assert response.schema_version == 'analytics-findings.v5'
        assert all(t.eligible_messages == 3 and t.complete_messages == 2 and t.pending_messages == 1
                   for t in response.tasks)
        assert all(row.label_status == 'id_only' for t in response.tasks for row in t.rows)
        assert response.tasks[0].complete_messages == 2
        assert response.tasks[0].rows[0].supporting_messages == 2
        assert response.evidence_page.total == 2
    finally:
        resources.close()
        assert resources.wait_closed()


def test_remove_invalidates_old_ticket_but_fresh_explicit_intent_recovers(data):
    c, refs = prepare(data)
    profile = data[4]
    old = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    with c.authority.gate:
        c.findings.mode(ACCOUNT, 'removed')
    with pytest.raises(ValueError, match='selection_changed'):
        c.step(old)
    with pytest.raises(ValueError, match='intent_stale'):
        c.begin(ACCOUNT, profile, refs, intent=old.intent)
    new = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    output = c.finish(complete(c, new))
    assert output['literal_availability'] == 'unavailable'
    assert c.findings.state(ACCOUNT)['mode'] == 'paused'


@pytest.mark.parametrize('phase', ['commit', 'finish'])
@pytest.mark.parametrize('mutation', ['remove', 'withdraw'])
def test_final_visibility_rechecks_actual_authority_and_selection(data, phase, mutation, monkeypatch):
    c, refs = prepare(data)
    profile = data[4]
    ticket = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()), normalization=_POLICY_BYTES)
    if phase == 'finish':
        ticket = complete(c, ticket)
    original = c.commit_guard
    calls = []

    @contextmanager
    def raced(value):
        calls.append(1)
        with c.authority.gate:
            if mutation == 'remove':
                c.findings.mode(ACCOUNT, 'removed')
            else:
                c.authority.update(lambda state: {**state, 'epoch': state['epoch'] + 1,
                    'withdrawals': [profile.identity_digest()]})
        with original(value):
            yield

    monkeypatch.setattr(c, 'commit_guard', raced)
    with pytest.raises((ValueError, ProjectionUnavailable)):
        c.step(ticket) if phase == 'commit' else c.finish(ticket)
    assert calls == [1]
    with c.projections.database.read() as db:
        if phase == 'commit':
            assert not db.execute('SELECT 1 FROM nlp_report_state').fetchone()
        assert not db.execute('SELECT 1 FROM projection_generations').fetchone()


def test_canonical_retirement_cancel_and_busy_selection_refuse(data):
    c, refs = prepare(data)
    f, _, _, _, profile, _, _ = data
    ticket = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    c.findings.mode(ACCOUNT, 'enabled')
    with pytest.raises(ValueError, match='busy'):
        c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    c.findings.mode(ACCOUNT, 'paused')
    ticket = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now).delete_message(ACCOUNT, 'm-0-0')
    with pytest.raises(ValueError):
        c.step(ticket)
    with c.authority.database.transaction() as db:
        db.execute('UPDATE authorization_epoch SET value=value+1 WHERE singleton=1')
    with pytest.raises(ValueError, match='read_authority_changed'):
        c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    c.cancelled = lambda: True
    with pytest.raises(ValueError, match='cancelled'):
        c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))


@pytest.mark.parametrize('identical', [True, False])
def test_whole_pinned_selection_conflicts_or_keeps_every_exact_origin(data, identical):
    from app.models.knowledge_contributions import inventory_digest
    c, refs = prepare(data)
    f, repo, spec, members, profile, frames, policy = data
    intent = str(uuid4())
    identity = content_identity(f.source)
    members = [m.model_copy(update={'source_revision': identity.revision}) for m in members]
    other = spec.model_copy(update={'request_id': intent, 'job_id': intent, 'contribution_id': str(uuid4()),
        'input': spec.input.model_copy(update={'canonical_revision': identity.revision,
            'canonical_content_sha256': identity.content_digest.removeprefix('sha256:'),
            'inventory_sha256': inventory_digest(members)})})
    repo.create_job(other, members, profile_bytes=profile.model_dump_json().encode(), policy=policy)
    token = repo.claim_attempt(intent, expected_fence=0, lease_seconds=60, policy=policy)
    for ordinal, raw in enumerate(frames):
        if not identical:
            value = json.loads(raw)
            for task in value['tasks']:
                task['result']['payload'].update(outcome='assessed_no_match', findings=[])
            raw = json.dumps(value).encode()
        repo.stage_member(token, ordinal, raw, policy=policy)
    manifest = repo.commit(token, policy=policy)
    references = refs + ((other.contribution_id, record_digest(manifest)),)
    if not identical:
        with pytest.raises(ValueError, match='result_conflict'):
            c.begin(ACCOUNT, profile, references, intent=str(uuid4()))
        assert f.stores.database.active_generation(ACCOUNT) is None
    else:
        ticket = complete(c, c.begin(ACCOUNT, profile, references, intent=str(uuid4())))
        c.finish(ticket)
        with repo.database.read() as db:
            assert len(_canonical(db, ACCOUNT, {}).recovery['references']) == 2
            assert db.execute('SELECT count(*) FROM knowledge_results').fetchone()[0] == 4
        with c.projections.database.read() as db:
            assert db.execute("SELECT count(*) FROM nlp_report_sources WHERE status='record'").fetchone()[0] == 2


def test_original_presentation_and_unavailable_normalization_do_not_relabel_saved_view(data):
    from app.nlp.presentation import frozen_labels
    c, refs = prepare(data)
    profile = data[4]
    labels = json.dumps(frozen_labels(profile, lambda identity: None if identity['task_contract'] == 'concept_mentions.v1'
        else {**identity, 'display_label': 'Frozen label'})).encode()
    first = c.finish(complete(c, c.begin(ACCOUNT, profile, refs, intent=str(uuid4()), presentation=labels)))
    with c.repository.database.read() as db:
        old_labels = _labels(_canonical(db, ACCOUNT, {})).values()
        assert any(x['display_label'] == 'Frozen label' for x in old_labels)
        assert any(x['label_status'] == 'id_only' for x in old_labels)
    second = c.finish(complete(c, c.begin(ACCOUNT, profile, refs, intent=str(uuid4()), normalization=b'unsupported')))
    assert second['literal_availability'] == 'unavailable'
    assert first['publication'] != second['publication']
    with c.repository.database.read() as db:
        assert all(x['label_status'] == 'id_only' for x in _labels(_canonical(db, ACCOUNT, {})).values())


@pytest.mark.parametrize('literal', [False, True])
@pytest.mark.parametrize('mutation', ['remove', 'withdraw'])
def test_real_dependency_mutations_share_visibility_gate_across_facades(data, literal, mutation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace
    from app.nlp.profiles import ResourcePolicy
    from app.nlp.release_catalog import canonical, CATALOG_TYPE
    from app.services.nlp_dependencies import DependencyService
    from tests.test_nlp_profile_authentication import keys, sign
    c, refs = prepare(data)
    profile = data[4]
    ticket = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    facade = DependencyPersistence(SQLiteAuthenticationStore(c.authority.database.path))
    service = DependencyService(facade, SimpleNamespace(limits=SimpleNamespace(maximum_store_bytes=0)),
        c.findings, c.source, None, keys=keys(), approvals=None, engine_provider=None,
        resource_policy=ResourcePolicy(download_bytes=1024, installed_bytes=1024, temporary_bytes=1024,
            transition_peak_memory_bytes=1024, inference_threads=2),
        spool_root=c.projections.database.path.parent / 'unused-spool', clock=lambda: 1000)
    assert service.gate is facade.gate is c.authority.gate
    contended = Event()
    def change():
        acquired = service.gate.acquire(blocking=False)
        if acquired:
            service.gate.release()
        assert not acquired
        contended.set()
        if mutation == 'remove':
            service.remove(ACCOUNT)
        else:
            service.learn(sign(canonical({'schema_version': 'nlp-release-catalog.v1', 'sequence': 1,
                'issued_at': 900, 'expires_at': 2000, 'profiles': [],
                'withdrawals': [profile.identity_digest()]}), typ=CATALOG_TYPE))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with (c.commit_guard(ticket) if literal else c.visibility(ticket)):
            future = pool.submit(change)
            assert contended.wait(TEST_WAIT_SECONDS)
            assert not future.done()
        future.result(timeout=5)
    with pytest.raises(ValueError):
        c.step(ticket)


@pytest.mark.parametrize('damage', ['malformed', 'extra', 'digest', 'source'])
def test_recovery_refuses_damaged_captured_members_before_publication(data, damage, monkeypatch):
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from app.nlp import v2
    from tests.test_report_maintenance import Lifecycle

    c, refs = prepare(data)
    f, repo, _, _, profile, _, _ = data
    c.begin(ACCOUNT, profile, refs, intent=str(uuid4()), normalization=_POLICY_BYTES)
    maintenance = ReportMaintenance(repo.database, Lifecycle(f.stores.projections), clock=lambda: f.clock.now.timestamp())
    recovery_children = maintenance._recovery_children
    read_record = v2.read_record
    decode_attempts = []

    def damaged(*args):
        children, related = recovery_children(*args)
        key, = children
        child = children[key]
        first, second = child.result.sources
        row = dict(first)
        if damage == 'malformed':
            row['payload'] = b'{'
        elif damage == 'extra':
            row['payload'] = json.dumps(dict(json.loads(row['payload']), extra=True)).encode()
        elif damage == 'digest':
            row['payload'] += b' '
        else:
            row['message_id'] = second['message_id']
        children[key] = replace(child, result=replace(child.result, sources=(row, second)))

        def watch_decode(frame, **kwargs):
            if frame == row['payload']:
                decode_attempts.append(None)
            return read_record(frame, **kwargs)

        patch.setattr(v2, 'read_record', watch_decode)
        return children, related

    with monkeypatch.context() as patch:
        patch.setattr(maintenance, '_recovery_children', damaged)
        result = maintenance.run(ACCOUNT)
        assert not decode_attempts
        assert result.reason == 'report_recovery_invalid'
    with f.stores.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_report_state').fetchone()
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
    assert maintenance.run(ACCOUNT).findings == 4


@pytest.mark.parametrize('damage', ['malformed', 'extra', 'digest', 'source'])
def test_recovery_refuses_damaged_stored_members_before_publication(data, damage):
    from app.analytics.nlp_report_maintenance import ReportMaintenance, ReportMaintenanceRefused
    from tests.test_report_maintenance import Lifecycle

    c, refs = prepare(data)
    f, repo, _, _, profile, _, _ = data
    c.begin(ACCOUNT, profile, refs, intent=str(uuid4()), normalization=_POLICY_BYTES)
    maintenance = ReportMaintenance(repo.database, Lifecycle(f.stores.projections), clock=lambda: f.clock.now.timestamp())
    with repo.database.read() as db:
        first, second = db.execute('SELECT payload,message_id FROM knowledge_results ORDER BY ordinal').fetchall()
    column, original, untrusted = {
        'malformed': ('payload', first['payload'], b'{'),
        'extra': ('payload', first['payload'], json.dumps(dict(json.loads(first['payload']), extra=True)).encode()),
        'digest': ('payload', first['payload'], first['payload'] + b' '),
        'source': ('message_id', first['message_id'], second['message_id']),
    }[damage]

    def replace_evidence(value):
        with repo.database.transaction() as db:
            trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='knowledge_result_fixed'").fetchone()[0]
            db.execute('DROP TRIGGER knowledge_result_fixed')
            db.execute(f'UPDATE knowledge_results SET {column}=? WHERE ordinal=0', (value,))
            db.execute(trigger)

    replace_evidence(untrusted)
    with repo.database.read() as db, pytest.raises(ReportMaintenanceRefused, match='report_recovery_invalid'):
        maintenance._recovery_children(db, ACCOUNT, {'references': refs}, {}, repo._budget(), True)
    assert maintenance.run(ACCOUNT).reason == 'report_selection_unavailable'
    with f.stores.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_report_state').fetchone()
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
    replace_evidence(original)
    assert maintenance.run(ACCOUNT).findings == 4


@pytest.mark.parametrize('reuse', [False, True])
def test_expiry_after_actual_writer_or_reader_acquisition_refuses(data, reuse, monkeypatch):
    c, refs = prepare(data)
    f, _, _, _, profile, _, _ = data
    ticket = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()), normalization=_POLICY_BYTES)
    if reuse:
        ticket = complete(c, ticket)
    with c.projections.database.read() as db:
        before = [tuple(r) for r in db.execute('SELECT * FROM nlp_report_state')]
    expires = f.clock.now + timedelta(seconds=1)
    c.policy = replace(c.policy, expires_at=expires)
    entered = []
    method = 'read_snapshot' if reuse else 'transaction'
    original = getattr(c.projections.database, method)

    @contextmanager
    def expire(*args, **kwargs):
        with original(*args, **kwargs) as db:
            entered.append(True)
            f.clock.now = expires + timedelta(seconds=1)
            yield db

    monkeypatch.setattr(c.projections.database, method, expire)
    with pytest.raises(ValueError, match='nlp_recovery_read_expired'):
        c.finish(ticket) if reuse else c.step(ticket)
    assert entered == [True]
    with c.projections.database.read() as db:
        assert [tuple(r) for r in db.execute('SELECT * FROM nlp_report_state')] == before


@pytest.mark.parametrize('boundary', ['begin_expiry', 'begin_epoch', 'visibility_expiry', 'literal_source_expiry'])
def test_fresh_read_authorization_after_owner_or_source_guard_wait(data, boundary, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    c, refs = prepare(data)
    f, _, _, _, profile, _, _ = data
    begins = boundary.startswith('begin_')
    ticket = None if begins else c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    expires = f.clock.now + timedelta(seconds=1)
    c.policy = replace(c.policy, expires_at=expires)
    attempted, yielded = Event(), Event()
    if boundary == 'literal_source_expiry':
        original = c.repository.read_committed
        @contextmanager
        def waiting(*args, **kwargs):
            attempted.set()
            with original(*args, **kwargs) as value:
                yield value
        monkeypatch.setattr(c.repository, 'read_committed', waiting)
        held = c.repository.database.transaction()
    else:
        original = c.authority.recovery_visibility
        @contextmanager
        def waiting(*args, **kwargs):
            attempted.set()
            with original(*args, **kwargs):
                yield
        monkeypatch.setattr(c.authority, 'recovery_visibility', waiting)
        held = c.authority.gate
    def operation():
        if begins:
            return c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
        with (c.commit_guard(ticket) if boundary == 'literal_source_expiry' else c.visibility(ticket)):
            yielded.set()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with held:
            future = pool.submit(operation)
            assert attempted.wait(TEST_WAIT_SECONDS)
            if boundary == 'begin_epoch':
                with c.authority.database.transaction() as db:
                    db.execute('UPDATE authorization_epoch SET value=value+1 WHERE singleton=1')
            else:
                f.clock.now = expires + timedelta(seconds=1)
        with pytest.raises(ValueError, match='read_authority_changed|read_expired'):
            future.result(timeout=5)
    assert not yielded.is_set()
    if begins:
        with c.projections.database.read() as db:
            assert not db.execute('SELECT 1 FROM nlp_accounts').fetchone()


def test_recovery_rechecks_canonical_choice_even_if_the_mirror_lags(data):
    c, refs = prepare(data)
    profile = data[4]
    intent = str(uuid4())
    ticket = c.begin(ACCOUNT, profile, refs, intent=intent, normalization=_POLICY_BYTES)
    installation = c.policy.identity_authority.installation_id

    def choice():
        with c.repository.database.read() as db:
            row = db.execute(
                "SELECT selection_version,state,enrollment_id,profile_sha256,recovery_intent,selection_binding "
                "FROM findings_selections WHERE creator_account_id=? AND installation_id=?",
                (ACCOUNT, installation),
            ).fetchone()
            return tuple(row) if row else None

    first = choice()
    assert first and first[1:5] == ('selected', None, profile.identity_digest(), intent)
    assert json.loads(first[5])['references'] == [list(pair) for pair in refs]
    assert c.begin(ACCOUNT, profile, refs, intent=intent, normalization=_POLICY_BYTES) == ticket
    assert choice() == first
    with pytest.raises(ValueError, match='intent_conflict'):
        c.begin(ACCOUNT, profile, refs, intent=intent)
    with pytest.raises(ValueError, match='selection_changed'):
        c.step(replace(ticket, normalization=None))
    with c.repository.database.transaction() as db:
        db.execute("UPDATE findings_selections SET selection_version=selection_version+1, "
                   "state='removed',profile_sha256=NULL,selection_binding=NULL")
    assert c.findings.state(ACCOUNT)['mode'] == 'paused'
    with pytest.raises(ValueError, match='selection_changed'):
        c.step(ticket)
    with pytest.raises(ValueError, match='intent_stale'):
        c.begin(ACCOUNT, profile, refs, intent=intent)
    updated = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    assert choice()[0] > first[0] + 1
    assert choice()[4] == updated.intent
    with pytest.raises(ValueError, match='selection_changed'):
        c.step(ticket)


def test_removing_recovered_view_survives_loss_of_the_projection(data):
    c, refs = prepare(data)
    f, repo, _, _, profile, _, _ = data
    ticket = c.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    with c.authority.gate:
        c.findings.mode(ACCOUNT, 'removed')
    path = f.stores.database.path
    f.stores.projections.close()
    for suffix in ('', '-wal', '-shm'):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    f.stores = create_analytics_stores('sqlite', projections_path=path,
        canonical_database=f.repositories.database, activation=f.repositories.projection_activation,
        canonical_identity_reader=f.source.read_identity, retention_clock=lambda: f.clock.now)
    recreated = RecoveryCoordinator(repo, c.authority, f.source, f.stores.projections,
        policy=c.policy, clock=lambda: f.clock.now)
    with pytest.raises(ValueError, match='intent_stale'):
        recreated.begin(ACCOUNT, profile, refs, intent=ticket.intent)
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from tests.test_report_maintenance import Lifecycle
    reports = ReportMaintenance(repo.database, Lifecycle(f.stores.projections), clock=lambda: f.clock.now.timestamp())
    assert reports.run(ACCOUNT).reconstructed
    with f.stores.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_accounts").fetchone()
        assert tuple(db.execute('SELECT selection_state,availability FROM nlp_report_state').fetchone()) == (
            'removed', 'unavailable')
        assert not db.execute('SELECT 1 FROM nlp_report_sources').fetchone()
    fresh = recreated.begin(ACCOUNT, profile, refs, intent=str(uuid4()))
    assert fresh.intent != ticket.intent
    assert recreated.findings.state(ACCOUNT)['mode'] == 'paused'
    assert reports.run(ACCOUNT).reconstructed
    with f.stores.database.read() as db:
        assert db.execute("SELECT count(*) FROM nlp_report_sources WHERE status='record'").fetchone()[0] == 2


def test_compact_recovery_rebuild_matches_legacy(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from app.persistence import contributions
    from app.persistence.committed_results import RecoveryMember
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from app.analytics.nlp_recovery import _binding
    from app.persistence.findings_selection import select_in
    from tests.test_report_maintenance import Lifecycle
    from tests.test_knowledge_contributions import make_data, stage_compact, insert_readable_compact

    attempt_id = uuid4()
    monkeypatch.setattr(contributions, 'uuid4', lambda: attempt_id)

    def read(data, compact):
        f, repo, spec, _, profile, frames, policy = data
        frames[:] = [_positive(profile, raw) for raw in frames]
        if compact:
            staged = stage_compact(data)
            with repo.database.transaction() as db:
                manifest = insert_readable_compact(db, staged)
        else:
            _, manifest = seal_legacy(data)
        export = repo.export_document(spec.contribution_id, policy=policy)
        refs = ((manifest.contribution_id, record_digest(manifest)),)
        with repo.database.transaction() as db:
            select_in(db, spec.installation_id, ACCOUNT, profile.identity_digest(), intent=str(uuid4()),
                      binding=_binding(refs, None, _POLICY_BYTES, spec.organization_id))
        reports = ReportMaintenance(repo.database, Lifecycle(f.stores.projections), clock=lambda: f.clock.now.timestamp())
        assert reports.run(ACCOUNT).findings == 4
        with f.stores.database.read() as db:
            findings = literal_report_rows(db)
            rows = tuple(tuple(row) for row in db.execute(
                'SELECT message_id,source_ref,source_version,status,coverage,topic_coverage '
                'FROM nlp_report_sources ORDER BY message_id'))
        with repo.read_validated(spec.contribution_id, policy=policy) as (_, result):
            capture = result.capture
            records = tuple(RecoveryMember(capture.seal, member, record)
                            for member, (record, _) in zip(capture.seal.members, result.records, strict=True))
        return capture.evidence, records, (export['profile'], [m['source'] for m in export['members']], findings, rows)

    with ExitStack() as stack:
        legacy = stack.enter_context(contextmanager(make_data)(tmp_path / 'legacy'))
        compact = stack.enter_context(contextmanager(make_data)(tmp_path / 'compact'))
        compact = (compact[0], compact[1], legacy[2], *compact[3:])
        legacy_evidence, legacy_records, legacy_rows = read(legacy, False)
        compact_evidence, compact_records, compact_rows = read(compact, True)
        assert legacy_evidence == compact_evidence
        assert legacy_rows == compact_rows
        for original, referenced in zip(legacy_records, compact_records, strict=True):
            assert original.matches(referenced)
            assert original.member.frame != referenced.member.frame
            assert not original.matches(replace(referenced, record=referenced.record.model_copy(
                update={'analyzed_at': '2026-09-18T12:00:01Z'})))
            assert not original.matches(replace(referenced, seal=replace(referenced.seal,
                manifest=referenced.seal.manifest.model_copy(update={'authorization_epoch': 2}))))
            assert not referenced.matches(replace(referenced, member=replace(referenced.member,
                frame=referenced.member.frame + b' ')))


@pytest.mark.parametrize('check', ['authorizer', 'unrelated'])
def test_compact_recovery_checks_proof_without_decoding_unneeded_payload(data, monkeypatch, check):
    from app.analytics.nlp_report_maintenance import ReportMaintenance
    from app.analytics.nlp_recovery import _binding
    from app.nlp import v2
    from app.persistence.findings_selection import select_in
    from tests.test_knowledge_contributions import insert_readable_compact, stage_compact
    from tests.test_report_maintenance import Lifecycle, TRACKED, IMMUTABLE, IDENTITY, READ_GUARDS, recorded

    f, repo, spec, _, profile, frames, _ = data
    frames[:] = [_positive(profile, raw) for raw in frames]
    staged = stage_compact(data)
    with repo.database.transaction() as db:
        manifest = insert_readable_compact(db, staged)
        refs = ((spec.contribution_id, record_digest(manifest)),)
        select_in(db, spec.installation_id, ACCOUNT, profile.identity_digest(), intent=str(uuid4()),
                  binding=_binding(refs, None, _POLICY_BYTES, spec.organization_id))
    reports = ReportMaintenance(repo.database, Lifecycle(f.stores.projections), clock=lambda: f.clock.now.timestamp())
    if check == 'authorizer':
        reads = {}
        with recorded(repo.database, reads):
            assert reports.run(ACCOUNT).findings == 4
        assert {'knowledge_meter', 'knowledge_retiring'} <= set(reads)
        assert set(reads) <= TRACKED | IMMUTABLE | IDENTITY | READ_GUARDS
        return
    assert reports.run(ACCOUNT).findings == 4
    with repo.database.transaction() as db:
        insert_message(db, 'chat-0', 'unrelated', f.clock.now)
        advance(db)
    monkeypatch.setattr(v2, 'read_record', lambda *a, **k: pytest.fail('unrelated arrival decoded a pinned payload'))
    result = reports.run(ACCOUNT)
    assert result.outcome == 'applied' and not result.reconstructed and result.sources == 1
