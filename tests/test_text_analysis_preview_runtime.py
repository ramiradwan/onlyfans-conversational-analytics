"""Authenticated preview requests through the existing computation owner."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
import hashlib
import json

import pytest

from app.analytics import runtime
from app.analytics.nlp_runtime import FindingsConfiguration
from app.core.config import settings
from app.nlp.profiles import canonical_bytes
from app.security.runtime_policy import authorized_account
from app.services.text_analysis_preview import preview_service
from tests.evidence_cards import card_item
from tests.test_text_analysis_enrollment_runtime import eventually
from tests.continuous_analytics_fixture import ACCOUNT, advance
from tests.test_nlp_artifact_store import example, profile_from
from tests.text_analysis_preview_fixture import make_preview_fixture, close_preview_fixture, preview_http_client, request

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
PATH = '/api/v1/nlp/previews'


@asynccontextmanager
async def configured_preview_runtime(x, path):
    assert x.dependencies.close()
    def baseline(account):
        authorized_account(x.identity.owner.rebuild(x.identity.identity), account)
    configuration = FindingsConfiguration(dependencies=x.construct_dependencies, authorize=baseline,
        execution=x.execution_configuration, preview=x.configuration, clock=lambda: x.f.clock.now, interval=.02)
    with runtime._RUNTIME_LOCK:
        previous_configuration = runtime._DEFAULT_CONFIGURATION
        owned = runtime.configure_default_analytics_runtime(x.source, backend='sqlite', projections_path=path,
            findings=configuration)
        owned_configuration = runtime._DEFAULT_CONFIGURATION
    try:
        await runtime.start_default_analytics_runtime()
        await eventually(lambda: preview_service() is not None)
        service = preview_service()
        assert service.dependencies is owned.findings._service
        yield owned, service
    finally:
        with runtime._RUNTIME_LOCK:
            assert runtime._DEFAULT_CONFIGURATION is owned_configuration, 'Preview fixture configuration owner changed'
            assert runtime._RUNTIME is owned, 'Preview fixture runtime owner changed'
        assert await runtime.shutdown_default_analytics_runtime(timeout=15)
        with runtime._RUNTIME_LOCK:
            assert runtime._DEFAULT_CONFIGURATION is owned_configuration, 'Preview fixture configuration owner changed'
            assert preview_service() is None
            runtime._DEFAULT_CONFIGURATION = previous_configuration


def job_state(x, job):
    with x.repository.database.read() as db:
        return db.execute('SELECT state FROM knowledge_jobs WHERE job_id=?', (job,)).fetchone()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['joint', 'split'])
async def test_http_preview_shared_runtime_commits_only_shown_output_and_baseline_reads(tmp_path, monkeypatch, kind):
    x = make_preview_fixture(tmp_path, kind, findings=True)
    monkeypatch.setattr(settings, 'identity_binding_source', 'verified_grants')
    monkeypatch.setattr(settings, 'auth_database_path', x.auth.database.path)
    body = request(x)
    try:
        async with configured_preview_runtime(x, tmp_path/'preview-runtime.sqlite3') as (owned, service):
            assert not owned.rows._admitted(ACCOUNT)
            with preview_http_client(x, service=service) as client:
                response = await asyncio.to_thread(client.post, PATH, json=body.model_dump(mode='json'))
                assert response.status_code == 200, response.text
                prepared = response.json()
                job = prepared['receipt']['job_id']
                contribution = prepared['receipt']['contribution_id']
                assert job_state(x, job) == 'prepared' and not x.analyzed
                response = await asyncio.to_thread(client.post, PATH+'/'+body.external_key+'/confirm',
                    json=prepared['confirmation'])
                assert response.status_code == 200, response.text
                await eventually(lambda: job_state(x, job) == 'committed')
                response = await asyncio.to_thread(client.get, PATH+'/results/'+contribution)
                assert response.status_code == 200, response.text
                shown = response.json()
                assert {row['kind'] for row in shown['summaries']} == {'topic_category', 'mention_category'}
                assert all(row['evidence'] for row in shown['summaries'])
                with x.repository.database.read() as db:
                    saved = bytes(db.execute('SELECT document FROM text_analysis_preview_outputs').fetchone()[0])
                    assert db.execute('SELECT state FROM text_analysis_preview_admissions').fetchone()[0] == 'spent'
                    assert not db.execute('SELECT 1 FROM knowledge_members').fetchone()
                    assert not db.execute('SELECT 1 FROM knowledge_contributions').fetchone()
                with service.dependencies.findings.database.read() as db:
                    assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
                calls = len(x.analyzed)
                x.authority.revoke(x.reference.reference_id)
                with x.auth.database.transaction() as db:
                    db.execute('DELETE FROM nlp_dependency_profiles')
                def absent(*args, **kwargs):
                    pytest.fail('Saved preview opened an Engine')
                monkeypatch.setattr(x.environment.engine, 'open', absent)
                response = await asyncio.to_thread(client.get, PATH+'/results/'+contribution)
                assert response.status_code == 200 and response.json() == shown
                retried = await asyncio.to_thread(client.post, PATH, json=body.model_dump(mode='json'))
                assert retried.status_code == 200 and retried.json()['receipt']['job_id'] == job
                assert len(x.analyzed) == calls
                with x.repository.database.read() as db:
                    assert bytes(db.execute('SELECT document FROM text_analysis_preview_outputs').fetchone()[0]) == saved
    finally:
        close_preview_fixture(x)


@pytest.mark.asyncio
async def test_preview_runtime_alternates_on_the_same_executor_without_creating_jobs(tmp_path, monkeypatch):
    x = make_preview_fixture(tmp_path)
    try:
        async with configured_preview_runtime(x, tmp_path/'alternation.sqlite3') as (owned, service):
            # Stop the periodic submitter; invoke its actual turn on the same owned executor.
            owned.findings._stop.set()
            if owned.findings._task is not None:
                await owned.findings._task
            owned.findings._stop.clear()
            turns = []
            monkeypatch.setattr(owned.findings, '_preview_turn', lambda: turns.append('preview') or True)
            monkeypatch.setattr(owned.findings, '_enrollment_turn', lambda: turns.append('enrollment'))
            owned.findings._prefer_preview = True
            for _ in range(4):
                await asyncio.wrap_future(owned.findings._executor.submit(owned.findings._turn))
            assert turns == ['preview', 'enrollment', 'preview', 'enrollment']
            with x.repository.database.read() as db:
                assert not db.execute('SELECT 1 FROM knowledge_jobs').fetchone()
    finally:
        close_preview_fixture(x)


def mention_profile(kind):
    from tests.test_recurring_mentions_preview import mentions_only
    joint, payloads = example(kind)
    return mentions_only(joint), payloads


class MentionTurns:
    """Run the runtime's own turns one at a time and record what each one did."""

    def __init__(self, x, findings, service, monkeypatch):
        from tests.test_text_analysis_enrollment_runtime import canonical
        self.x, self.findings, self.service, self.monkeypatch, self.canonical = x, findings, service, monkeypatch, canonical
        self.ran, self.checks, self.reads, self.sources, self.added = [], [], [], 0, 0
        self.requests = []
        scheduler = findings._report_scheduler
        post = scheduler.post_report_maintenance

        def observe_request(loop, account):
            self.requests.append(account)
            return post(loop, account)
        monkeypatch.setattr(scheduler, 'post_report_maintenance', observe_request)
        preview_turn, pending, read = findings._preview_turn, findings._preview_pending, service.pending_locators

        def observed_preview():
            # None stays recorded when the preview turn raises.
            self.ran.append(None)
            self.ran[-1] = preview_turn()
            return self.ran[-1]
        monkeypatch.setattr(findings, '_preview_turn', observed_preview)
        monkeypatch.setattr(findings, '_preview_pending', lambda: self.checks.append(pending()) or self.checks[-1])
        monkeypatch.setattr(service, 'pending_locators', lambda **kwargs: self.reads.append(kwargs) or read(**kwargs))

    def add_sources(self, count):
        from datetime import timedelta
        from tests.continuous_analytics_fixture import insert_message
        with self.x.repository.database.transaction() as db:
            for i in range(self.added, self.added + count):
                insert_message(db, 'chat-0', f'added-{i}', self.x.f.clock.now - timedelta(days=1), i+2)
            advance(db)
        self.added += count

    def preview(self, *, confirm=True):
        body = request(self.x)
        prepared = self.service.prepare(self.x.http_policy(), body)

        def confirmed():
            return self.service.confirm(self.x.http_policy(), body.external_key, prepared.confirmation)
        if confirm:
            confirmed()
        return prepared.receipt.job_id, confirmed

    def during_next_analysis(self, action):
        arrivals, original_open = [action], self.x.environment.engine.open

        @contextmanager
        def opened(*args, **kwargs):
            with original_open(*args, **kwargs) as session:
                analyze = session.analyze

                def arriving(*args, **kwargs):
                    value = analyze(*args, **kwargs)
                    while arrivals:
                        arrivals.pop()()
                    return value
                session.analyze = arriving
                yield session
        self.monkeypatch.setattr(self.x.environment.engine, 'open', opened)

    async def __call__(self):
        """Return whether a preview ran, enrollment sources committed and the pending checks."""
        for record in (self.ran, self.checks, self.reads):
            record.clear()
        self.requests.clear()
        before = len(self.canonical(self.x))
        try:
            await asyncio.wrap_future(self.findings._executor.submit(self.findings._turn))
        finally:
            self.sources = len(self.canonical(self.x)) - before
        return True in self.ran, self.sources, list(self.checks)


def enable_mentions(x, service):
    from uuid import uuid4
    from app.models.text_analysis_enrollment import EnrollmentCommand
    current = service.read_current(x.http_policy())
    service.command(x.http_policy(), EnrollmentCommand(command_key=str(uuid4()),
        expected_enrollment_id=current.enrollment_id, expected_mode_version=current.mode_version,
        action='enable', expected_profile_sha256=x.profile.identity_digest()))


@asynccontextmanager
async def mention_turns(tmp_path, monkeypatch, *, enabled=True):
    """A mention-only fixture with the periodic loop stopped.

    An enabled enrollment has its first two sources committed before the loop stops.
    """
    from datetime import timedelta
    from app.nlp.preview_parameters import RECURRENCE_SELECTION_POLICY
    from tests.test_text_analysis_enrollment_runtime import canonical, verified_grants
    x = make_preview_fixture(tmp_path, profile_factory=mention_profile,
                             selection_policy=RECURRENCE_SELECTION_POLICY, findings=True)
    try:
        verified_grants(monkeypatch, x)
        with x.repository.database.transaction() as db:
            db.execute('UPDATE account_messages SET sent_at=? WHERE creator_account_id=?',
                       ((x.f.clock.now - timedelta(days=2)).isoformat(), ACCOUNT))
            advance(db)
        if enabled:
            enable_mentions(x, x.license_service)
        async with configured_preview_runtime(x, tmp_path/'yield.sqlite3') as (owned, service):
            findings = owned.findings
            if enabled:
                await eventually(lambda: len(canonical(x)) == 2)
            findings._stop.set()
            if findings._task is not None:
                await findings._task
            findings._stop.clear()
            yield MentionTurns(x, findings, service, monkeypatch)
    finally:
        close_preview_fixture(x)


@pytest.mark.asyncio
@pytest.mark.parametrize(('prefer_preview', 'expected'), [
    # Per turn: whether a preview ran, enrollment sources committed, pending checks.
    (False, [(False, 1, [True]), (True, 0, []), (False, 2, [False, False])]),
    # After a preview turn that found none, one more enrollment turn comes first.
    (True, [(False, 1, [True]), (False, 1, [True]), (True, 0, []), (False, 1, [False])]),
])
async def test_pending_preview_ends_mention_residence_before_next_claim(tmp_path, monkeypatch, prefer_preview, expected):
    async with mention_turns(tmp_path, monkeypatch) as turn:
        turn.add_sources(3)
        job, confirm = turn.preview(confirm=False)
        # The preview becomes pending while the first source of the first turn runs.
        turn.during_next_analysis(confirm)
        turn.findings._prefer_preview = prefer_preview
        observed, states = [], []
        for _ in expected:
            observed.append(await turn())
            states.append(job_state(turn.x, job))
        assert observed == expected
        shown = [step[0] for step in expected].index(True)
        assert states[:shown] == ['pending'] * shown and states[shown] in ('committed', 'failed')


@pytest.mark.asyncio
async def test_preview_that_fails_to_start_ends_no_further_residence(tmp_path, monkeypatch):
    async with mention_turns(tmp_path, monkeypatch) as turn:
        turn.add_sources(4)
        job, confirm = turn.preview(confirm=False)
        turn.during_next_analysis(confirm)

        def refused(*args, **kwargs):
            raise ValueError('knowledge_attempt_conflict')
        monkeypatch.setattr(turn.service, 'claim', refused)
        turn.findings._prefer_preview = False
        assert await turn() == (False, 1, [True]) and turn.reads == [{'limit': 1}]
        with pytest.raises(ValueError, match='knowledge_attempt_conflict'):
            await turn()
        assert turn.ran == [None] and turn.sources == 0 and job_state(turn.x, job) == 'pending'
        # The preview stays pending, and the next residence neither ends for it nor reads for it.
        assert await turn() == (False, 3, [False, False, False]) and not turn.reads
        assert job_state(turn.x, job) == 'pending'


@pytest.mark.asyncio
@pytest.mark.parametrize('cleared', ['none_found', 'completed'])
async def test_pending_preview_ends_a_residence_again_after_the_stall_clears(tmp_path, monkeypatch, cleared):
    from app.analytics.nlp_preview_execution import PreviewComputeOwner
    async with mention_turns(tmp_path, monkeypatch) as turn:
        first, _ = turn.preview()
        claim, refusals = turn.service.claim, [ValueError('knowledge_attempt_conflict')]

        def refused_once(*args, **kwargs):
            if refusals:
                raise refusals.pop()
            return claim(*args, **kwargs)
        monkeypatch.setattr(turn.service, 'claim', refused_once)
        turn.findings._prefer_preview = True
        with pytest.raises(ValueError, match='knowledge_attempt_conflict'):
            await turn()
        assert await turn() == (False, 0, [])
        if cleared == 'none_found':
            # Finished outside the runtime, so the next preview turn finds no pending preview.
            owner = PreviewComputeOwner(turn.service, turn.findings._service, turn.x.source,
                                        clock=lambda: turn.x.f.clock.now)
            binding = turn.service.bind_pending(turn.service.pending_locators(limit=1)[0])
            assert (await asyncio.to_thread(owner.run, binding)).state in ('committed', 'failed')
        assert await turn() == (cleared == 'completed', 0, [])
        assert job_state(turn.x, first) in ('committed', 'failed')
        turn.add_sources(3)
        turn.preview()
        assert await turn() == (False, 1, [True])


@pytest.mark.asyncio
@pytest.mark.parametrize('ready_at_first_call', [True, False])
async def test_new_enrollment_publishes_after_a_short_call_then_holds_the_residence(
        tmp_path, monkeypatch, ready_at_first_call):
    from datetime import timedelta
    from app.analytics.nlp_processing import FindingsRunner
    async with mention_turns(tmp_path, monkeypatch, enabled=False) as turn:
        calls, original = [], FindingsRunner.process_batch

        def batch(runner, account, **kwargs):
            unready, service, held = not ready_at_first_call and not calls, runner.dependencies, {}
            calls.append([kwargs['maximum'], None])
            if unready:
                # Dependencies still being prepared: no prepared component is available, and the call
                # returns at its readiness check.
                with service.gate:
                    held = dict(service.available)
                    service.available.clear()
            try:
                calls[-1][1] = original(runner, account, **kwargs)
            finally:
                if held:
                    with service.gate:
                        service.available.update(held)
            return calls[-1][1]
        monkeypatch.setattr(FindingsRunner, 'process_batch', batch)
        turn.add_sources(4)
        enable_mentions(turn.x, turn.findings._execution_service)
        if not ready_at_first_call:
            assert await turn() == (False, 0, []) and calls == [[2, False]]
            assert turn.requests == [ACCOUNT]
            # The attempt begun before the readiness check holds its source until its lease ends.
            assert await turn() == (False, 0, []) and calls[-1] == [2, False]
            turn.x.f.clock.now += timedelta(seconds=121)
        assert await turn() == (False, 2, [False]) and calls[-1] == [2, True]
        # The first inventory completion also posts once, even if preparation is delayed.
        assert turn.requests == [ACCOUNT] * (2 + int(ready_at_first_call))
        assert await turn() == (False, 4, [False, False, False, False]) and calls[-1] == [251, True]
        assert turn.requests == [ACCOUNT] * 4
        assert len(calls) == (2 if ready_at_first_call else 4)


def ranked_preview_profile(kind):
    profile, payloads = example(kind)
    document = profile.model_dump(mode='json')
    for component in document['components']:
        for task in component['tasks']:
            task['enabled_ids'] = (
                ['topic.a', 'topic.b', 'topic.c', 'topic.unused']
                if task['task'] == 'message_topics'
                else ['concept.echo', 'concept.hidden', 'concept.unused']
            )
        component['executed_labels'] = [
            dict(task=task['task'], label_id=category, description='Synthetic ' + category)
            for task in component['tasks'] for category in task['enabled_ids']
        ]
    return profile_from(document), payloads


def no_full_preview_records(x, findings):
    with x.repository.database.read() as db:
        assert not db.execute('SELECT 1 FROM knowledge_members').fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_contributions').fetchone()
    with findings.database.read() as db:
        assert not db.execute("SELECT 1 FROM nlp_report_sources WHERE status='record'").fetchone()
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()


def preview_durable_state(x):
    tables = ('knowledge_jobs', 'knowledge_attempts', 'text_analysis_intents',
              'text_analysis_preview_requests', 'text_analysis_preview_admissions',
              'text_analysis_preview_capsules', 'text_analysis_preview_outputs')
    with x.repository.database.read() as db:
        return {table: tuple(tuple(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY 1'))
                for table in tables}


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['joint', 'split'])
async def test_nonwinning_positive_preview_is_shown_only_through_commit_and_original_replay(
    tmp_path, monkeypatch, kind
):
    x = make_preview_fixture(tmp_path, kind, profile_factory=ranked_preview_profile)
    monkeypatch.setattr(settings, 'identity_binding_source', 'verified_grants')
    monkeypatch.setattr(settings, 'auth_database_path', x.auth.database.path)
    original_open = x.environment.engine.open
    emitted = []
    active_findings = []

    @contextmanager
    def positive_candidates(*args, **kwargs):
        with original_open(*args, **kwargs) as session:
            analyze = session.analyze

            def selected(worker_request, cancelled, **bounds):
                value = json.loads(analyze(worker_request, cancelled, **bounds))
                assert len(value['items']) == len(worker_request.items)
                for item, source in zip(value['items'], worker_request.items):
                    item['request_item_id'] = source.request_item_id
                    for task in item['tasks']:
                        payload = task['payload']
                        if payload['task'] == 'message_topics':
                            other = 'topic.b' if source.text.endswith('zero') else 'topic.c'
                            findings = [dict(topic_id='topic.a'), dict(topic_id=other)]
                        else:
                            findings = [
                                dict(concept_id='concept.echo', span=dict(start=2, end=6)),
                                dict(concept_id='concept.echo', span=dict(start=7, end=11)),
                                dict(concept_id='concept.hidden', span=dict(start=12, end=18)),
                            ]
                        payload.update(outcome='assessed_findings', findings=findings)
                        emitted.append((payload['task'], tuple(
                            finding.get('topic_id', finding.get('concept_id')) for finding in findings
                        )))
                no_full_preview_records(x, active_findings[0])
                return json.dumps(value).encode()

            session.analyze = selected
            yield session

    monkeypatch.setattr(x.environment.engine, 'open', positive_candidates)
    path = tmp_path / 'ranked-preview-runtime.sqlite3'
    body = request(x)
    try:
        with x.repository.database.transaction() as db:
            for ordinal, suffix in enumerate(('zero', 'one')):
                text = '😀 echo echo hidden ' + suffix
                db.execute('UPDATE account_messages SET text=?,content_hash=? '
                           'WHERE creator_account_id=? AND message_id=?',
                           (text, hashlib.sha256(text.encode()).hexdigest(), ACCOUNT, f'm-0-{ordinal}'))
            advance(db)
        async with configured_preview_runtime(x, path) as (_, service):
            active_findings.append(service.dependencies.findings)
            committed_frames = []
            original_commit = service.commit

            def observed_commit(binding, token, frame, **bounds):
                no_full_preview_records(x, service.dependencies.findings)
                committed_frames.append(frame)
                return original_commit(binding, token, frame, **bounds)

            monkeypatch.setattr(service, 'commit', observed_commit)
            with preview_http_client(x, service=service) as client:
                prepared = await asyncio.to_thread(client.post, PATH, json=body.model_dump(mode='json'))
                assert prepared.status_code == 200, prepared.text
                preparation = prepared.json()
                job = preparation['receipt']['job_id']
                contribution = preparation['receipt']['contribution_id']
                assert not emitted and job_state(x, job) == 'prepared'
                confirmed = await asyncio.to_thread(client.post, PATH + '/' + body.external_key + '/confirm',
                                                    json=preparation['confirmation'])
                assert confirmed.status_code == 200, confirmed.text
                await eventually(lambda: job_state(x, job) == 'committed')
                shown_response = await asyncio.to_thread(client.get, PATH + '/results/' + contribution)
                assert shown_response.status_code == 200, shown_response.text
                shown = shown_response.json()
                output = service.read_shown(x.http_policy(), contribution)
                frame = canonical_bytes(output)
                assert committed_frames == [frame]
                summaries = {summary.kind: summary for summary in output.summaries}
                topic, mention = summaries['topic_category'], summaries['mention_category']
                assert (topic.label.category_id, topic.supporting_messages, topic.additional_categories) == ('topic.a', 2, 2)
                assert (mention.label.category_id, mention.supporting_messages, mention.occurrences,
                        mention.additional_categories) == ('concept.echo', 2, 4, 1)
                assert all(summary.ranking_scope == 'frozen_scope' for summary in summaries.values())
                assert all(task.assessed == task.eligible == 2 for task in output.tasks)
                assert {entry.ordinal for entry in topic.evidence} == {0, 1}
                assert {(entry.ordinal, entry.reference.span.start, entry.reference.span.end)
                        for entry in mention.evidence} == {(ordinal, start, end)
                            for ordinal in (0, 1) for start, end in ((2, 6), (7, 11))}
                assert {category for task, categories in emitted if task == 'message_topics'
                        for category in categories} == {'topic.a', 'topic.b', 'topic.c'}
                assert {category for task, categories in emitted if task == 'concept_mentions'
                        for category in categories} == {'concept.echo', 'concept.hidden'}
                for entry in mention.evidence:
                    resolved = await asyncio.to_thread(client.post, PATH + '/results/' + contribution + '/evidence',
                                                       json=entry.reference.model_dump(mode='json'))
                    assert resolved.status_code == 200, resolved.text
                    assert resolved.json()['conversation_title']
                    assert card_item(resolved)['reference'] == entry.reference.model_dump(mode='json')
                    assert card_item(resolved)['text'][entry.reference.span.start:entry.reference.span.end] == 'echo'
                hidden = mention.evidence[0].reference.model_dump(mode='json')
                hidden['span'] = dict(start=12, end=18)
                refused = await asyncio.to_thread(client.post, PATH + '/results/' + contribution + '/evidence', json=hidden)
                assert refused.status_code == 409
                view = await asyncio.to_thread(client.get, PATH + '/results/' + contribution + '/view')
                assert view.status_code == 200 and view.json()['output'] == shown
                # Declared category inventories remain input disclosure, including unused categories.
                assert {task['task']: task['enabled_ids'] for task in view.json()['disclosure']['tasks']} == {
                    'message_topics': ['topic.a', 'topic.b', 'topic.c', 'topic.unused'],
                    'concept_mentions': ['concept.echo', 'concept.hidden', 'concept.unused'],
                }
                assert all(set(entry) == {'ordinal', 'task', 'assessment', 'reason', 'coverage'}
                           for entry in shown['examination'])
                outcome_response = await asyncio.to_thread(client.get, PATH + '/' + body.external_key)
                assert outcome_response.status_code == 200
                outcome = outcome_response.json()
            no_full_preview_records(x, service.dependencies.findings)
            with x.repository.database.read() as db:
                row = db.execute('SELECT document,document_sha256 FROM text_analysis_preview_outputs').fetchone()
                assert bytes(row[0]) == frame and row[1] == hashlib.sha256(frame).hexdigest()
                assert db.execute('SELECT state FROM text_analysis_preview_admissions').fetchone()[0] == 'spent'
            durable = preview_durable_state(x)
        calls = tuple(emitted)

        def no_engine(*args, **kwargs):
            pytest.fail('Saved preview replay opened an Engine')

        monkeypatch.setattr(x.environment.engine, 'open', no_engine)
        async with configured_preview_runtime(x, path) as (_, service):
            with preview_http_client(x, service=service) as client:
                read = await asyncio.to_thread(client.get, PATH + '/results/' + contribution)
                assert read.status_code == 200 and read.json() == shown
                read = await asyncio.to_thread(client.get, PATH + '/results/' + contribution + '/view')
                assert read.status_code == 200 and read.json()['output'] == shown
                retried = await asyncio.to_thread(client.post, PATH, json=body.model_dump(mode='json'))
                assert retried.status_code == 200 and retried.json() == outcome
                retried = await asyncio.to_thread(client.post, PATH + '/' + body.external_key + '/confirm',
                                                  json=preparation['confirmation'])
                assert retried.status_code == 200 and retried.json() == outcome
            assert canonical_bytes(service.read_shown(x.http_policy(), contribution)) == frame
            no_full_preview_records(x, service.dependencies.findings)
            assert preview_durable_state(x) == durable
            assert tuple(emitted) == calls
    finally:
        close_preview_fixture(x)
