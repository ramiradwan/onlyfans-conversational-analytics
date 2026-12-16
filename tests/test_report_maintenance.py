"""Report reconstruction, dependency coverage and comparison with an independent reader."""
import hashlib
import json
import re
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics.factory import create_analytics_stores
from app.analytics.nlp_canonical_execution import CanonicalFindingsExecution
from app.analytics.nlp_contribution_sources import ContributionSourceGuard
from app.analytics.nlp_processing import FindingsRunner
from app.analytics.nlp_report_maintenance import (
    CONTRACT, COVERAGE, RETENTION_SECONDS, ReportMaintenance, TRACKING_SHA256, tracking_digest,
)
from app.analytics.nlp_findings_store import digest
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionLimitExceeded
from app.models.knowledge_contributions import ContributionManifest, record_digest
from app.models.text_analysis_jobs import EnrollmentIntent, ExecutionParameters
from app.nlp import v2
from app.nlp.profiles import artifact_closure_digest, canonical_bytes, read_profile
from app.persistence import sqlite_api
from app.persistence.contributions import ContributionRepository
from app.persistence.retention import CreatorVaultRetention
from app.persistence.text_analysis_authority import FixtureTextAnalysisLifecycle
from app.persistence.text_analysis_jobs import TextAnalysisJobStore
from app.security.runtime_policy import AuthContext
from app.security.text_analysis_policy import encode_run_context
from tests import report_oracle
from tests.continuous_analytics_fixture import ACCOUNT, advance, cleanup, make_fixture
from tests.test_history_kind_adoption import synthetic_kind
from tests.test_nlp_processing_publication import ConformanceAdapter, FixtureDependencies, failed_response
from tests.test_text_analysis_execution_authority import basis as authority_basis

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat]
ROOT = Path(__file__).resolve().parents[1]
NUL_LITERAL = '\0' + 'é' * 253 + '\\"\n'
WORDS = ('echo', 'café', 'café', 'Café', 'wave', 'ping', NUL_LITERAL)
CHATS = {'chat-a': 'fan-1', 'chat-b': 'fan-2', 'chat-c': 'fan-1', 'chat-d': 'fan-3', 'chat-e': ' '}
# Chat, message, sender, text, age in days, direction, system event.
MESSAGES = (
    ('chat-a', 'a1', 'fan-1', 'echo café [blank]   wave', 80, 'inbound', False),
    ('chat-a', 'a2', 'creator', 'echo echo', 9, 'outbound', False),
    ('chat-a', 'a3', 'fan-1', 'Café echo [partial] tail', 10, 'inbound', False),
    ('chat-a', 'a4', 'intruder', 'echo wave', 8, 'inbound', False),
    ('chat-b', 'b1', 'fan-2', 'café echo  wave  ', 5, 'inbound', False),
    ('chat-b', 'b2', 'fan-2', 'echo', 4, 'inbound', True),
    ('chat-b', 'b3', 'fan-2', '[uncertain] echo', 4, 'inbound', False),
    ('chat-b', 'b4', 'fan-2', '[unprocessed] wave', 3, 'inbound', False),
    ('chat-b', 'b5', 'fan-2', 'x' * 257 + ' echo', 3, 'inbound', False),
    ('chat-c', 'c1', 'fan-1', 'echo ping', 2, 'inbound', False),
    ('chat-c', 'c2', 'fan-1', '[worker] echo', 2, 'inbound', False),
    ('chat-c', 'c3', 'fan-1', 'ping ' + 'y' * 700, 2, 'inbound', False),
    ('chat-c', 'c4', 'fan-1', '[limit] ping', 1, 'inbound', False),
    ('chat-d', 'd1', 'fan-3', 'ping wave', 1, 'inbound', False),
    ('chat-d', 'd2', 'fan-3', ' \t ', 1, 'inbound', False),
    ('chat-e', 'e1', ' ', 'echo wave', 1, 'inbound', False),
)
LIMITED = hashlib.sha256('[limit] ping'.encode()).hexdigest()


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


class MentionAdapter(ConformanceAdapter):
    """Mentions of fixed words, with outcomes chosen by markers in the text."""

    def __call__(self, request, cancelled):
        text = request.items[0].text
        if '[worker]' in text:
            return failed_response(super().__call__(request, cancelled))
        value = json.loads(super().__call__(request, cancelled))
        topic = next(t['payload'] for t in value['items'][0]['tasks'] if t['payload']['task'] == 'message_topics')
        if 'echo' in text:
            topic.update(outcome='assessed_findings', findings=[{'topic_id': 'topic.synthetic'}])
        payload = next(t['payload'] for t in value['items'][0]['tasks'] if t['payload']['task'] == 'concept_mentions')
        outcome = next((name for name in ('partial', 'uncertain', 'unprocessed') if f'[{name}]' in text), None)
        limit = len(text) - 1 if outcome == 'partial' else len(text)
        findings = []
        for word in WORDS:
            start = text.find(word)
            while start >= 0:
                end = start + len(word)
                spans = [(start, end)]
                if word == 'wave' and start and text[start - 1] == ' ':
                    spans.append((start - 1, end + (end < len(text) and text[end] == ' ')))
                concepts = ('concept.synthetic', 'concept.second') if word == 'echo' else ('concept.synthetic',)
                findings.extend({'concept_id': concept, 'span': {'start': a, 'end': b}}
                                for a, b in spans if b <= limit for concept in concepts)
                start = text.find(word, start + 1)
        blank = text.find('[blank]')
        if blank >= 0:
            findings.append({'concept_id': 'concept.synthetic', 'span': {'start': blank + 7, 'end': blank + 9}})
        long = text.find('x' * 257)
        if long >= 0:
            findings.append({'concept_id': 'concept.synthetic', 'span': {'start': long, 'end': long + 257}})
        if outcome in ('uncertain', 'unprocessed'):
            payload.update(outcome=outcome, findings=[])
        elif outcome == 'partial':
            payload['coverage'].update(examined=[{'start': 0, 'end': limit}],
                                       excluded=[{'start': limit, 'end': len(text)}])
            payload.update(outcome='partial', findings=findings)
        else:
            payload.update(outcome='assessed_findings' if findings else 'assessed_no_match', findings=findings)
        return json.dumps(value).encode()


class Lifecycle:
    """A store opened without a lease, offered the way the lazy store offers its lease."""

    def __init__(self, store):
        self.store = store

    @contextmanager
    def lifecycle_store(self):
        yield self.store


def _profile():
    value = json.loads(canonical_bytes(read_profile((ROOT / 'shared/nlp/v2/fixtures/joint-profile.json').read_bytes())))
    component = value['components'][0]
    component['max_source_codepoints'] = 600
    next(t for t in component['tasks'] if t['task'] == 'concept_mentions')['enabled_ids'].append('concept.second')
    component['executed_labels'].append(
        {'task': 'concept_mentions', 'label_id': 'concept.second', 'description': 'Second synthetic label'})
    return read_profile(json.dumps(value).encode())


def _insert_chat(db, now, chat, user):
    db.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,display_name,
        content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
        VALUES (?,?,'full',?,NULL,'chat-hash',1,1,0,?)""", (ACCOUNT, chat, user, now.isoformat()))


def _insert_message(db, now, index, chat, message, sender, text, days, direction, system):
    db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,text,
        sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at,event_kind_json)
        VALUES (?,?,?,?,?,?,?,?,1,1,0,?,?)""",
        (ACCOUNT, message, chat, sender, text, (now - timedelta(days=days, minutes=index)).isoformat(), direction,
         'hash-' + message, now.isoformat(),
         json.dumps(synthetic_kind('non_message_event', chat)) if system else None))


def build(path, basis, messages=MESSAGES, *, profile=None, fixture=None, presentation=None, select_queue=True):
    # Whole seconds keep window and expiry boundaries exact.
    now = fixture.clock.now if fixture else datetime.now(timezone.utc).replace(microsecond=0)
    f = fixture or make_fixture(path, conversations=0, messages=0, now=now)
    profile = profile or _profile()
    auth, authority, _, reference, context, original_policy, evidence, _ = basis
    closure = artifact_closure_digest(tuple(a for a in profile.artifacts
                                            if a.role in ('weights', 'tokenizer', 'configuration')))
    context = replace(context, creator_account_id=ACCOUNT, algorithm_profile_sha256=profile.identity_digest(),
                      algorithm_artifacts_sha256=closure)
    policy = replace(auth.build_runtime_policy(AuthContext('person', ACCOUNT, 'creator')),
                     identity_authority=original_policy.identity_authority, text_analysis_authority=reference)
    with auth.database.transaction() as db:
        db.execute("INSERT OR REPLACE INTO nlp_dependency_profiles VALUES(?,?,?,'available')",
                   (profile.identity_digest(), canonical_bytes(profile), closure))
    evidence = replace(evidence, authorization_epoch=policy.authorization_epoch.value,
                       context_sha256=hashlib.sha256(encode_run_context(context)).hexdigest())
    repository = ContributionRepository(f.repositories.database, source_guard=ContributionSourceGuard(),
                                        clock=lambda: f.clock.now.timestamp())
    jobs = TextAnalysisJobStore(repository)
    parameters = ExecutionParameters(parameter_sha256='1' * 64, algorithm_profile_sha256=profile.identity_digest(),
        policy_identity_sha256=context.policy_identity_sha256, algorithm_artifacts_sha256=closure,
        model_or_rules_identity_sha256='2' * 64)
    with repository.database.transaction() as db:
        enrollment = jobs.enroll_in(db, EnrollmentIntent(external_key=str(uuid4()),
            run_context=encode_run_context(context), parameters=parameters), policy=policy)
        raw = canonical_bytes(profile)
        # The rows an enrollment command writes.
        db.execute('INSERT INTO text_analysis_enrollment_capsules VALUES(?,?,?,?,?,?)',
                   (enrollment.enrollment_id, raw, _sha(raw), b'{}', _sha(b'{}'), '0' * 64))
        from app.persistence.findings_selection import select_in
        select_in(db, context.installation_id, ACCOUNT, profile.identity_digest(),
                  enrollment=enrollment.enrollment_id, binding=presentation)
        if fixture is None:
            for chat, user in CHATS.items():
                _insert_chat(db, now, chat, user)
            for index, item in enumerate(messages):
                _insert_message(db, now, index, *item)
            advance(db)
    owner = CanonicalFindingsExecution(repository, authority, enrollment_id=enrollment.enrollment_id,
        identity_policy=policy, current_evidence=evidence,
        lifecycle=FixtureTextAnalysisLifecycle(auth.database, repository.database), fixture_only=True)
    adapter = MentionAdapter(profile)
    runner = FindingsRunner(f.source, f.stores.projections, authorize=lambda account: None,
        dependencies=FixtureDependencies(adapter), clock=lambda: f.clock.now,
        lease_clock=lambda: f.clock.now.timestamp(), canonical_execution=owner)
    if select_queue:
        runner.findings.select(ACCOUNT, profile)
    else:
        assert json.loads(runner.findings.state(ACCOUNT)['profile_json']) == json.loads(canonical_bytes(profile))
    x = SimpleNamespace(f=f, policy=policy, repository=repository, jobs=jobs, enrollment=enrollment,
                        runner=runner, adapter=adapter, profile=profile, now=now, cut=now.timestamp(),
                        installation=context.installation_id)
    x.maintenance = ReportMaintenance(repository.database, Lifecycle(f.stores.projections), clock=lambda: x.cut)
    return x


@pytest.fixture
def env(tmp_path, authority_basis, monkeypatch):
    original = v2.encode_record

    def encode(record):
        if any(task.result.text_sha256 == LIMITED for task in record.tasks):
            raise ValueError('limit')
        return original(record)

    monkeypatch.setattr(v2, 'encode_record', encode)
    made = []

    def make(**kwargs):
        made.append(build(tmp_path / f'env{len(made)}', authority_basis, **kwargs))
        return made[-1]
    yield make
    for x in made:
        cleanup(x.f)


def drain(x):
    while x.runner.process_batch(ACCOUNT, maximum=1):
        pass


def sent_at(x, message):
    index = next(i for i, item in enumerate(MESSAGES) if item[1] == message)
    return x.now - timedelta(days=MESSAGES[index][4], minutes=index)


def maintained(x, cut):
    x.cut = cut
    result = x.maintenance.run(ACCOUNT)
    while result.more:
        result = x.maintenance.run(ACCOUNT)
    assert result.outcome in ('applied', 'idle'), result
    return read_report_of(x)


def read_report(connection, account_id, cut):
    """Rows, coverage, evidence and the effective window at a cut, from the report tables alone."""
    ref = account_ref(account_id)
    window = (ref, cut - RETENTION_SECONDS, cut)
    state = connection.execute('SELECT availability,unavailable_reason,complete FROM nlp_report_state '
                               'WHERE account_ref=?', (ref,)).fetchone()
    if state is None or state[0] != 'available':
        return {'availability': 'unavailable', 'reason': None if state is None else state[1]}
    counts, eligible, low, high = dict.fromkeys(COVERAGE, 0), 0, None, None
    for coverage, count, first, last in connection.execute(
            'SELECT coverage,count(*),min(sent_at),max(sent_at) FROM nlp_report_sources '
            'WHERE account_ref=? AND participant=1 AND sent_at>? AND sent_at<=? GROUP BY coverage', window):
        counts[coverage] = count
        eligible += count
        low = first if low is None else min(low, first)
        high = last if high is None else max(high, last)
    unrepresentable = connection.execute(
        "SELECT coalesce(sum(unrepresentable),0) FROM nlp_report_sources "
        "WHERE account_ref=? AND participant=1 AND sent_at>? AND sent_at<=? AND status='record'", window).fetchone()[0]
    ranked = connection.execute(
        'SELECT literal_key,count(DISTINCT speaker_ref),count(DISTINCT message_id),count(*) FROM '
        '(SELECT DISTINCT literal_key,message_id,span_start,span_end,speaker_ref FROM nlp_report_findings '
        ' JOIN nlp_report_sources USING(account_ref,message_id) '
        ' WHERE account_ref=? AND phrase_id IS NOT NULL AND sent_at>? AND sent_at<=?) '
        'GROUP BY literal_key HAVING count(DISTINCT speaker_ref)>=2 '
        'ORDER BY count(DISTINCT speaker_ref) DESC,count(DISTINCT message_id) DESC,literal_key', window).fetchall()
    events = {}
    for key, source, start, end, assessment in connection.execute(
            'SELECT literal_key,source_ref,span_start,span_end,min(coverage) FROM nlp_report_findings '
            'JOIN nlp_report_sources USING(account_ref,message_id) '
            'WHERE account_ref=? AND phrase_id IS NOT NULL AND sent_at>? AND sent_at<=? '
            'GROUP BY literal_key,source_ref,span_start,span_end ORDER BY literal_key,source_ref,span_start,span_end',
            window):
        events.setdefault(key, []).append((source, start, end, assessment))
    rows, evidence = [], []
    for key, senders, messages, occurrences in ranked:
        phrase_id = 'sha256:' + digest(['recurring-mention.v1', ref, key])
        rows.append((phrase_id, key, senders, messages, occurrences))
        evidence.extend((phrase_id, assessment, source, start, end) for source, start, end, assessment in events[key])
    coverage = {f'{name}_messages': counts[name] for name in COVERAGE}
    coverage.update(eligible_messages=eligible, scan_complete=bool(state[2]),
                    unrepresentable_occurrences=unrepresentable)
    return {'availability': 'available', 'rows': rows, 'coverage': coverage, 'evidence': evidence,
            'effective': (low, high)}


def read_report_of(x):
    with x.f.stores.projections.database.read_snapshot() as db:
        return read_report(db, ACCOUNT, x.cut)


def oracle(x, cut, *, scan_complete=True):
    with x.repository.database.read_snapshot() as c:
        return report_oracle.report(c, ACCOUNT, cut, scan_complete=scan_complete)


def route_oracle(x, cut, *, scan_complete):
    return oracle(x, cut, scan_complete=scan_complete)


def differences(left, right):
    return sorted(key for key in set(left) | set(right) if left.get(key) != right.get(key))


def dirty(x):
    with x.repository.database.read() as db:
        return [tuple(row) for row in db.execute(
            'SELECT scope_kind,scope_key,last_change_revision,change_flags FROM analytics_dirty_scopes '
            "WHERE creator_account_id=? AND consumer='findings' ORDER BY scope_kind,scope_key", (ACCOUNT,))]


def report_rows(x):
    with x.f.stores.projections.database.read() as db:
        return ([tuple(row) for row in db.execute('SELECT * FROM nlp_report_sources ORDER BY message_id')],
                [tuple(row) for row in db.execute('SELECT * FROM nlp_report_findings ORDER BY 1,2,3,4,5')],
                dict(db.execute('SELECT * FROM nlp_report_state').fetchone()))


def test_all_task_rows_match_sealed_results_and_retract_together(env):
    import unicodedata

    x = env()
    drain(x)
    assert x.maintenance.run(ACCOUNT).complete
    with x.repository.database.read() as db:
        records = {key: json.loads(raw) for key, raw in db.execute(
            'SELECT s.message_id,m.document FROM knowledge_members m JOIN knowledge_sources s USING(job_id,ordinal) '
            'JOIN knowledge_contributions c USING(job_id)')}
    expected = set()
    states = {}
    for chat, key, sender, text, _, direction, system in MESSAGES:
        if system:
            continue
        participant = bool(direction == 'inbound' and sender.strip() and sender == CHATS[chat])
        if key in records:
            coverage = {}
            for entry in records[key]['tasks']:
                payload = entry['result']['payload']
                task = payload['task']
                outcome = payload['outcome']
                coverage[task] = {'assessed_no_match': 'complete', 'assessed_findings': 'complete',
                                  'unprocessed': 'pending'}.get(outcome, outcome)
                for finding in payload['findings']:
                    if task == 'message_topics':
                        expected.add((key, task, finding['topic_id'], -1, -1, None, None, False))
                    else:
                        start, end = finding['span']['start'], finding['span']['end']
                        literal = unicodedata.normalize('NFC', text[start:end].strip())
                        reason = 'empty_key' if not literal else 'key_too_long' if len(literal) > 256 else None
                        expected.add((key, task, finding['concept_id'], start, end, None if reason else literal,
                                      reason, bool(participant and not reason)))
            states[key] = (direction, participant, coverage['concept_mentions'], coverage['message_topics'])
        else:
            assert key in ('c2', 'c3', 'c4')
            gap = {'c2': 'pending', 'c3': 'unsupported', 'c4': 'failed'}[key]
            states[key] = (direction, participant, gap, gap)

    def verify():
        with x.f.stores.database.read() as db:
            assert {row[0]: tuple(row)[1:] for row in db.execute(
                'SELECT message_id,direction,participant,coverage,topic_coverage FROM nlp_report_sources')} == states
            actual = [tuple(row) for row in db.execute(
                'SELECT message_id,task,category_id,span_start,span_end,literal_key,reason,phrase_id IS NOT NULL '
                'FROM nlp_report_findings')]
            assert len(actual) == len(expected) and set(actual) == expected
            assert not db.execute('PRAGMA foreign_key_check').fetchall()

    verify()
    assert any(row[1] == 'message_topics' and row[0] == 'a2' for row in expected)
    assert any(row[1] == 'concept_mentions' and row[0] == 'a2' for row in expected)
    assert {row[6] for row in expected} == {None, 'empty_key', 'key_too_long'}
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='revised',content_hash='revision' WHERE message_id='a2'")
        advance(db)
    assert x.maintenance.run(ACCOUNT).complete
    states['a2'] = ('outbound', False, 'pending', 'pending')
    expected = {row for row in expected if row[0] != 'a2'}
    verify()


def test_literal_and_observation_pages_match_sealed_occurrences(env, monkeypatch):
    from app.analytics import nlp_literal_read as literals, nlp_literals, nlp_observation_read as links
    from app.analytics.query_execution import QuestionBudget, QuestionLimits
    from app.models.nlp_literals import LiteralFindingsRequest
    from app.models.nlp_observations import ObservationLinksRequest
    from app.nlp import normalization
    from app.nlp.presentation import frozen_labels

    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    ref = account_ref(ACCOUNT)
    labels = {(r['task_contract'], r['category_id']): r for r in frozen_labels(x.profile)}
    with x.repository.database.read() as db:
        records = [v2.read_record(bytes(row[0])) for row in db.execute('SELECT document FROM knowledge_members')]
    budget = QuestionBudget(QuestionLimits())
    pins = dict(request_version='analytics-findings-request.v1', expected_publication_id=uuid4().hex)
    with x.f.stores.database.read_snapshot() as db:
        state = db.execute('SELECT * FROM nlp_report_state').fetchone()
        namespace = state['literal_namespace']
        descriptor = next(t for b in x.profile.bindings for t in x.profile.component(b.component_id).tasks
                          if t.task == b.task == 'concept_mentions')
        expected, topics, skipped, topic_sources = [], [], [], set()
        for record in records:
            source = record.source.source_ref
            for task in record.tasks:
                payload = task.result.payload
                for item in payload.findings:
                    if payload.task == 'message_topics':
                        topics.append((source, item.topic_id))
                        topic_sources.add(source)
                        continue
                    category = item.concept_id
                    text = next(m[3] for m in MESSAGES if report_oracle.ref('message', ACCOUNT, m[0], m[1]) == source)
                    start, end = item.span.start, item.span.end
                    key = normalization.normalize_literal_key(text[start:end])
                    if not 0 < len(key) <= 256:
                        skipped.append((source, category))
                        continue
                    type_id = normalization.literal_type_id(descriptor.task_contract, descriptor.taxonomy, category)
                    node = normalization.provisional_literal_node(namespace, type_id, key)
                    expected.append((source, node.node_id, category, start, end))
        expected.sort()
        assert skipped and expected and topics
        for category in (None, dict(task='message_topics', category_id='topic.synthetic')):
            request = LiteralFindingsRequest(**pins, category_filter=category, row_limit=100, evidence_limit=100)
            result = literals.aggregate_literals(db, state, x.profile, labels, request, budget)
            wanted = [r for r in expected if not category or r[0] in topic_sources]
            assert [(r['source_ref'], r['node_id'], r['category_id'], r['span_start'], r['span_end'])
                    for r in result['evidence']] == wanted
            assert result['evidence_total'] == len(wanted)
            assert result['normalization_coverage']['mapped_occurrences'] == len(expected)
            assert result['normalization_coverage']['unrepresentable_occurrences'] == len(skipped)
            for row in result['row_page']['items']:
                selected = [r for r in wanted if 'sha256:' + r[1] == row['node_id']]
                assert row['occurrences'] == len(selected)
                assert row['supporting_messages'] == len({r[0] for r in selected})
            assert result['row_page']['total'] == len({r[1] for r in wanted})

        ordered = sorted(result['row_page']['items'], key=lambda row: (
            -row['supporting_conversations'], -row['supporting_messages'], -row['occurrences'], row['node_id']))
        assert ordered == result['row_page']['items']
        node = ordered[0]['node_id']
        request = LiteralFindingsRequest(**pins, row_limit=1, row_offset=1, evidence_limit=1, node_id=node,
                                         expected_normalization_sha256='sha256:' + nlp_literals.POLICY.sha256)
        page = literals.aggregate_literals(db, state, x.profile, labels, request, budget)
        assert page['row_page']['total'] == len({r[1] for r in expected})
        assert page['evidence_total'] == sum('sha256:' + r[1] == node for r in expected)
        assert len(page['evidence']) == 1 and 'sha256:' + page['evidence'][0]['node_id'] == node
        from app.analytics.errors import InvalidAnalyticsRequest
        for changes in (dict(node_id='sha256:' + '0' * 64), dict(evidence_offset=1000), dict(row_offset=1000)):
            with pytest.raises(InvalidAnalyticsRequest):
                literals.aggregate_literals(db, state, x.profile, labels, request.model_copy(update=changes), budget)

        def observe(focus):
            request = ObservationLinksRequest(**pins, focus=focus, evidence_limit=100,
                expected_normalization_sha256='sha256:' + nlp_literals.POLICY.sha256 if focus['kind'] == 'literal' else None)
            return links.aggregate_observations(db, state, x.profile, labels, request, budget)

        topic = observe(dict(kind='category', selection=dict(task='message_topics', category_id='topic.synthetic')))
        assert [(r['source_ref'], r['category_id']) for r in topic['evidence']] == sorted(topics)
        category = observe(dict(kind='category', selection=dict(task='concept_mentions',
                                                               category_id='concept.synthetic')))
        assert category['support']['occurrences'] == sum(r[2] == 'concept.synthetic' for r in expected)
        assert category['focus_coverage']['unrepresentable_occurrences'] == sum(
            r[1] == 'concept.synthetic' for r in skipped)
        for node in {r[1] for r in expected}:
            result = observe(dict(kind='literal', node_id='sha256:' + node))
            selected = [r for r in expected if r[1] == node]
            assert [(r['source_ref'], r['node_id'], r['category_id'], r['span_start'], r['span_end'])
                    for r in result['evidence']] == selected
            assert result['support']['occurrences'] == len(selected)
            assert result['focus_coverage']['mapped_occurrences'] == sum(r[2] == selected[0][2] for r in expected)
        monkeypatch.setattr(nlp_literals, 'MAX_OCCURRENCES', len(expected)+len(skipped)-1)
        assert literals.literal_unavailable(db, ref) == 'capacity'
        monkeypatch.setattr(nlp_literals, 'MAX_OCCURRENCES', len(expected)+len(skipped))
        assert literals.literal_unavailable(db, ref) is None
        monkeypatch.setattr(nlp_literals, 'MAX_RECORDS', len(records)-1)
        assert literals.literal_unavailable(db, ref) == 'capacity'


def test_literal_nodes_use_saved_namespace_and_typed_category_across_rebuilds(env):
    from app.nlp import normalization

    x = env()
    drain(x)
    descriptor = next(t for b in x.profile.bindings for t in x.profile.component(b.component_id).tasks
                      if t.task == b.task == 'concept_mentions')
    ref = account_ref(ACCOUNT)
    with x.f.stores.database.read() as db:
        namespace = db.execute('SELECT namespace FROM nlp_literal_accounts WHERE account_ref=?', (ref,)).fetchone()[0]

    def nodes():
        result = {}
        with x.f.stores.database.read() as db:
            state = db.execute('SELECT literal_namespace FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
            assert state[0] == namespace
            for row in db.execute('SELECT task,category_id,literal_key,node_id FROM nlp_report_findings'):
                task, category, key, node = row
                if key is None:
                    assert node is None
                    continue
                assert task == 'concept_mentions'
                type_id = normalization.literal_type_id(descriptor.task_contract, descriptor.taxonomy, category)
                assert node == normalization.provisional_literal_node(namespace, type_id, key).node_id
                result[category, key] = node
        return result

    assert x.maintenance.run(ACCOUNT).complete
    before = nodes()
    assert before['concept.synthetic', 'echo'] != before['concept.second', 'echo']
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'account','*',1,0)", (ACCOUNT,))
    assert x.maintenance.run(ACCOUNT).reconstructed
    assert nodes() == before


def test_category_pages_match_sealed_reference_across_windows_and_groups(env):
    from app.analytics import nlp_read_projection as reports
    from app.analytics.canonical_source import read_transaction_evidence
    from app.analytics.errors import InvalidAnalyticsRequest
    from tests.category_reference import NavigationAccumulator, _effective, _select, _summarize
    from app.analytics.opaque_refs import conversation_ref
    from app.analytics.query_execution import QuestionBudget, QuestionLimits
    from app.models.insights import FindingsRequest
    from app.nlp.presentation import frozen_labels

    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    budget = QuestionBudget(QuestionLimits())
    sources = []
    with x.repository.database.read_snapshot() as db:
        records = {key: v2.read_record(bytes(raw)) for key, raw in db.execute(
            'SELECT s.message_id,m.document FROM knowledge_members m JOIN knowledge_sources s USING(job_id,ordinal) '
            'JOIN knowledge_contributions c USING(job_id)')}
        for chat, key, _, _, _, direction, system in MESSAGES:
            if system:
                continue
            message = read_transaction_evidence(db, ACCOUNT, dict(conversation_id=chat, message_id=key), budget)
            status = {'c2': 'pending', 'c3': 'unsupported', 'c4': 'failed'}.get(key, 'record')
            sources.append((dict(status=status, direction=direction, record_digest=key), message.reference(), message.location))

    labels = {(r['task_contract'], r['category_id']): r for r in frozen_labels(x.profile)}
    navigation = SimpleNamespace(groups=[
        SimpleNamespace(task='concept_mentions', group_id='either', member_ids=['concept.synthetic', 'concept.second']),
        SimpleNamespace(task='concept_mentions', group_id='one', member_ids=['concept.second']),
        SimpleNamespace(task='message_topics', group_id='topic', member_ids=['topic.synthetic'])])
    category = dict(task='concept_mentions', category_id='concept.second')
    start = sent_at(x, 'a3')
    filters = [{}, dict(start_date=start, end_date=x.now, direction='inbound'),
               dict(start_date=start, end_date=start), dict(direction='outbound'),
               dict(conversation_ref=conversation_ref(ACCOUNT, 'chat-b'), category_filter=category),
               dict(category_filter=dict(task='message_topics', category_id='topic.synthetic')),
               dict(conversation_ref=conversation_ref(ACCOUNT, 'missing'))]
    with x.f.stores.database.read_snapshot() as db:
        state = db.execute('SELECT * FROM nlp_report_state').fetchone()
        for options in filters:
            request = FindingsRequest(request_version='analytics-findings-request.v1', expected_publication_id=uuid4().hex,
                                      conversation_limit=2, evidence_limit=3, **options)
            current = NavigationAccumulator(navigation)
            population = _select(sources, request.start_date, request.end_date, request.direction)
            selected = [s for s in population if request.conversation_ref in (None, s[1].conversation_ref)]
            tasks, hits = _summarize(x.profile, {'scan_complete': True}, labels, selected, records,
                                             budget, navigation=current)
            expected = sorted(hit[:6] for hit in hits)
            conversations = [s[1].conversation_ref for s in population]
            if request.category_filter:
                wanted = (request.category_filter.task, request.category_filter.category_id)
                expected = [hit for hit in expected if hit[:2] == wanted]
                _, all_hits = _summarize(x.profile, {'scan_complete': True}, labels, population, records, budget)
                allowed = {hit[6].conversation_ref for hit in all_hits if hit[:2] == wanted}
                conversations = [key for key in conversations if key in allowed]
            counts = sorted((key, conversations.count(key)) for key in set(conversations))
            for offset in range(0, max(len(expected), len(counts)) + 3, 2):
                req = request.model_copy(update={'conversation_offset': offset, 'evidence_offset': offset})
                result = reports.aggregate_categories(db, state, x.profile, labels, req, budget, navigation=navigation)
                assert result['tasks'] == tasks and result['current_groups'] == current.rows(tasks)
                assert result['effective_window'] == _effective(selected)
                page = result['conversation_page']
                assert page['total'] == len(counts)
                assert [(r['conversation_ref'], r['eligible_messages']) for r in page['items']] == counts[offset:offset+2]
                assert result['evidence_total'] == len(expected)
                assert [(r['task'], r['category_id'], r['source_ref'], r['span_start'], r['span_end'], r['assessment'])
                        for r in result['evidence']] == expected[offset:offset+3]
            if request.start_date and request.start_date != request.end_date:
                previous = _select(sources, start - (x.now-start), start, request.direction, end_exclusive=True)
                groups = NavigationAccumulator(navigation)
                prior, _ = _summarize(x.profile, {'scan_complete': True}, labels, previous, records, budget,
                                              navigation=groups)
                assert result['comparison']['tasks'] == prior
                assert result['comparison']['effective_window'] == _effective(previous)
                assert result['previous_groups'] == groups.rows(prior)
            else:
                assert result['comparison']['availability'] == 'unavailable'
                assert result['previous_groups'] is None
        invalid = FindingsRequest(request_version='analytics-findings-request.v1', expected_publication_id=uuid4().hex,
                                  category_filter=dict(task='concept_mentions', category_id='unknown'))
        with pytest.raises(InvalidAnalyticsRequest):
            reports.aggregate_categories(db, state, x.profile, labels, invalid, budget)


def test_ranked_pages_match_independent_population_and_spans(env, monkeypatch):
    from app.analytics import nlp_report_read as read
    from app.analytics.errors import InvalidAnalyticsRequest

    x = env()
    drain(x)
    cut = x.now.timestamp()
    maintained(x, cut)
    expected = oracle(x, cut)
    ref = account_ref(ACCOUNT)
    window = (ref, cut - RETENTION_SECONDS, cut)

    with x.f.stores.projections.database.read_snapshot() as db:
        state = db.execute('SELECT * FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
        coverage, effective = read._coverage(db, window, state)
        assert coverage == expected['coverage']
        assert (effective.start.timestamp(), effective.end.timestamp()) == expected['effective']
        limit = db.execute('SELECT count(*) FROM nlp_report_findings WHERE phrase_id IS NOT NULL').fetchone()[0]
        monkeypatch.setattr(read, 'MAX_REPORT_LITERALS', limit)
        read._require_literal_capacity(db, ref)

        class IndexedPages:
            def execute(self, sql, params):
                plan = [step[-1] for step in db.execute('EXPLAIN QUERY PLAN ' + sql, params)]
                # Avoid joining every source to every phrase before planner statistics exist.
                assert any('SEARCH f USING' in step and 'nlp_report_phrase' in step for step in plan)
                assert all('message_id=?' in step for step in plan if step.startswith('SEARCH s '))
                if 'exact AS' in sql:
                    assert any('nlp_report_phrase (account_ref=? AND phrase_id=?)' in step for step in plan)
                return db.execute(sql, params)

        def check_pages(offset, phrase=None):
            request = SimpleNamespace(row_offset=offset, row_limit=1, phrase_id=phrase,
                                      evidence_offset=offset, evidence_limit=1)
            rows, total, evidence, count = read._read_pages(IndexedPages(), window, request)
            assert total == len(expected['rows'])
            assert [tuple(row.values()) for row in rows] == expected['rows'][offset:offset+1]
            hits = [e for e in expected['evidence'] if not phrase or e[0] == phrase]
            assert count == len(hits)
            assert [(e['phrase_id'], e['assessment'], e['source_ref'], e['span_start'], e['span_end'])
                    for e in evidence] == hits[offset:offset+1]
            return count

        assert check_pages(0) > len(expected['rows']) >= 2
        for offset in range(1, len(expected['evidence']) + 1):
            check_pages(offset)
        for phrase, *_ in expected['rows']:
            count = check_pages(0, phrase)
            check_pages(count - 1, phrase)
        with pytest.raises(InvalidAnalyticsRequest):
            check_pages(0, 'sha256:' + '0' * 64)
        monkeypatch.setattr(read, 'MAX_REPORT_LITERALS', limit - 1)
        with pytest.raises(read.ReportReadUnavailable) as failure:
            read._require_literal_capacity(db, ref)
        assert failure.value.code == 'report_capacity_exceeded'


def test_report_store_wait_is_bounded_and_cannot_start_recovery(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from app.analytics.errors import ProjectionStorageUnavailable
    from app.analytics.query_execution import QuestionBudget, QuestionLimits
    from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore

    x = env()
    owner = LazySQLiteAnalyticsProjectionStore(x.f.stores.database.path, activation=x.f.repositories.projection_activation,
                                               canonical_identity_reader=x.f.source.read_identity)
    monkeypatch.setattr(owner, '_open_checked_store', lambda: pytest.fail('read opened an unprepared store'))

    def borrow():
        with owner.lifecycle_store(budget=QuestionBudget(QuestionLimits(wall_clock_ms=50))):
            pytest.fail('borrowed unprepared store')

    with pytest.raises(ProjectionStorageUnavailable):
        borrow()
    with ThreadPoolExecutor(max_workers=1) as pool, owner._lock:
        with pytest.raises(QuestionLimitExceeded):
            pool.submit(borrow).result(timeout=2)
    assert not owner.recovery_count
    owner.close()


def _reader(x, tmp_path, monkeypatch, *, authentication=None):
    from app.analytics import licensed_pipeline
    from app.analytics.nlp_report_read import read_report as read
    from app.analytics.query_execution import QuestionBudget, QuestionLimits
    from app.core.config import settings
    from tests.test_text_analysis_identity import make_identity_fixture

    context = x.runner.canonical_execution.context
    scope = {name: getattr(context, name) for name in
             ('organization_id', 'installation_id', 'installation_key_id', 'installation_key_jkt')}
    monkeypatch.setattr(settings, 'identity_binding_source', 'verified_grants')
    identity = make_identity_fixture(tmp_path / 'reader.sqlite3', creator_account_id=ACCOUNT, now=x.now, scope=scope,
                                     authentication=authentication)
    monkeypatch.setattr(licensed_pipeline, '_auth_store', lambda _: identity.auth)
    resources = SimpleNamespace(source=x.f.source, pipeline=x.f.pipeline, report_clock=lambda: x.f.clock.now)

    def publication(interrupt=lambda: None, *, policy=identity.policy):
        def query(db, state, selected):
            assert db.in_transaction and state['account_ref'] == account_ref(ACCOUNT)
            assert selected.profile == x.profile
            interrupt()
            return state['publication_id']
        return read(resources, policy, QuestionBudget(QuestionLimits(wall_clock_ms=10000)), query)

    return publication, identity


@contextmanager
def report_session(fixture, adapter, tmp_path, monkeypatch, *, presentation=None):
    """Use a real enrollment, selected profile and independent authenticated read session."""
    from app.analytics.query_runtime import QuestionResources
    from tests.test_text_analysis_execution_authority import make_authority_basis

    x = build(tmp_path, make_authority_basis(tmp_path), fixture=fixture, profile=adapter.profile,
              presentation=presentation)
    x.runner.dependencies.adapter = x.adapter = adapter
    _, identity = _reader(x, tmp_path, monkeypatch)
    x.read_identity = identity
    x.read_policy = identity.policy
    x.resources = QuestionResources(fixture.source, fixture.pipeline, clock=lambda: fixture.clock.now)
    try:
        yield x
    finally:
        x.resources.close()
        assert x.resources.wait_closed()


def test_serving_overlaps_ordinary_arrival_but_refuses_edits_and_reselection(env, tmp_path, monkeypatch):
    from app.analytics.nlp_report_read import ReportReadUnavailable
    x = env()
    drain(x)
    maintained(x, x.cut)
    publication, _ = _reader(x, tmp_path, monkeypatch)
    first = publication()

    def arrive():
        with x.repository.database.transaction() as db:
            _insert_message(db, x.now, 90, 'chat-d', 'extra', CHATS['chat-d'], 'new', 0, 'inbound', False)
            advance(db)
    assert publication(arrive) == publication() == first

    def edit():
        with x.repository.database.transaction() as db:
            _message_update('text', 'changed')(db)
    with pytest.raises(ReportReadUnavailable, match='.') as error:
        publication(edit)
    assert error.value.code == 'report_canonical_changed'
    with pytest.raises(ReportReadUnavailable):
        publication()
    maintained(x, x.cut)
    assert publication() != first

    def remove():
        with x.repository.database.transaction() as db:
            db.execute("UPDATE findings_selections SET state='removed',enrollment_id=NULL,profile_sha256=NULL,"
                       "selection_version=selection_version+1 WHERE creator_account_id=?", (ACCOUNT,))
    with pytest.raises(ReportReadUnavailable):
        publication(remove)
    with pytest.raises(ReportReadUnavailable):
        publication()


@pytest.mark.parametrize('fault', ['tracking', 'restore', 'audit', 'accounting', 'erasure', 'partial', 'store', 'future'])
def test_report_read_refuses_untrusted_state_without_self_repair(env, tmp_path, monkeypatch, fault):
    from app.analytics.nlp_report_read import ReportReadUnavailable
    x = env()
    maintained(x, x.cut)
    publication, _ = _reader(x, tmp_path, monkeypatch)
    assert publication()
    if fault in ('tracking', 'restore'):
        with x.repository.database.transaction() as db:
            if fault == 'tracking':
                db.execute('DROP TRIGGER analytics_change_heads_delete')
            else:
                db.execute('UPDATE knowledge_store_identity SET restore_incarnation=?', (uuid4().hex,))
    else:
        with x.f.stores.database.transaction() as db:
            if fault == 'audit':
                db.execute("UPDATE analytics_capacity SET audit_failed=1 WHERE name='report_rows'")
            elif fault == 'accounting':
                db.execute('DROP TRIGGER analytics_capacity_nlp_report_findings_immutable')
            elif fault == 'erasure':
                db.execute("INSERT INTO nlp_erasure_state(account_ref,target_revision,account_wide,phase) "
                           "VALUES(?,1,0,'index')", (account_ref(ACCOUNT),))
            elif fault == 'partial':
                db.execute('UPDATE nlp_report_state SET complete=0')
            elif fault == 'store':
                db.execute('UPDATE projection_store_identity SET store_id=?', (uuid4().hex,))
            else:
                db.execute('UPDATE nlp_report_state SET applied_change_revision=applied_change_revision+1')
    with pytest.raises(ReportReadUnavailable):
        publication()


@pytest.mark.parametrize('kind', ['session', 'reference'])
def test_report_rechecks_durable_session_even_without_notifications(env, tmp_path, monkeypatch, kind):
    from app.analytics.nlp_report_read import ReportReadUnavailable
    from app.persistence.auth import RevocationKey, RevocationScopeType
    x = env()
    maintained(x, x.cut)
    publication, identity = _reader(x, tmp_path, monkeypatch)
    assert publication()

    def revoke():
        if kind == 'session':
            identity.auth.revoke(RevocationKey(RevocationScopeType.BRIDGE_SESSION, identity.policy.identity.session_id))
        else:
            with identity.auth.database.transaction() as db:
                db.execute("INSERT INTO text_analysis_authority_references VALUES(?, 'license', 'o', 'i', '', "
                           "?, ?, 'test', 1, 'active', 1)",
                           (x.runner.canonical_execution.context.reference_id, 'a' * 64, 'b' * 64))
            from app.persistence.text_analysis_authority import TextAnalysisAuthorityStore
            TextAnalysisAuthorityStore(identity.auth).revoke(x.runner.canonical_execution.context.reference_id)
    with pytest.raises(ReportReadUnavailable):
        publication(revoke)
    with pytest.raises(ReportReadUnavailable):
        publication()


def test_declared_presentation_requires_the_selected_catalogue():
    from app.analytics.nlp_report_maintenance import selected_profile, ReportMaintenanceRefused
    from tests.test_nlp_presentation import presentation_example

    profile, _ = presentation_example()
    row = dict(profile=canonical_bytes(profile), profile_sha256=profile.identity_digest(), selection_binding=None)
    with pytest.raises(ReportMaintenanceRefused, match='report_selection_unavailable'):
        selected_profile(None, ACCOUNT, (1, 'selected', 'selected-enrollment'), row, {})


def test_read_rechecks_live_withdrawal_and_clock_after_query(env, tmp_path, monkeypatch):
    from app.analytics.nlp_report_read import ReportReadUnavailable
    from app.persistence.nlp_dependencies import DependencyPersistence
    x = env()
    maintained(x, x.cut)
    publication, identity = _reader(x, tmp_path, monkeypatch)
    assert publication()
    later = x.now + timedelta(seconds=2)
    with pytest.raises(ReportReadUnavailable):
        publication(lambda: setattr(x.f.clock, 'now', later), policy=replace(identity.policy, expires_at=later))
    x.f.clock.now = x.now
    with x.f.stores.database.transaction() as db:
        db.execute('UPDATE nlp_report_state SET earliest_expiry=?', (later.timestamp(),))
    with pytest.raises(ReportReadUnavailable) as expired:
        publication(lambda: setattr(x.f.clock, 'now', later))
    assert expired.value.code == 'report_expired'
    x.f.clock.now = x.now

    def withdraw():
        DependencyPersistence(identity.auth).update(lambda state: {
            **state, 'epoch': state['epoch'] + 1, 'withdrawals': [x.profile.identity_digest()]})
    with pytest.raises(ReportReadUnavailable):
        publication(withdraw)
    with pytest.raises(ReportReadUnavailable):
        publication()


def test_each_cut_equals_the_oracle_including_window_boundaries(env):
    x = env()
    drain(x)
    cuts = [sent_at(x, 'd1').timestamp(), x.now.timestamp(),
            (sent_at(x, 'a1') + timedelta(days=90)).timestamp(), (x.now + timedelta(days=11)).timestamp()]
    for cut in cuts:
        with x.repository.database.transaction() as db:
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'account','*',1,0)", (ACCOUNT,))
        expected = oracle(x, cut)
        assert differences(maintained(x, cut), expected) == [], cut
        x.f.clock.now = datetime.fromtimestamp(cut, timezone.utc)
    sources, _, state = report_rows(x)
    assert 'a1' not in {row[1] for row in sources}
    assert state['earliest_expiry'] == (sent_at(x, 'a3') + timedelta(days=90)).timestamp()


def test_expired_rows_leave_without_a_dirty_entry(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    with x.repository.database.read() as db:
        heads = tuple(db.execute('SELECT change_revision,dirty_count FROM analytics_change_heads '
                                 'WHERE creator_account_id=?', (ACCOUNT,)).fetchone())
    assert heads[1] == 0
    x.cut = (sent_at(x, 'a1') + timedelta(days=90)).timestamp() - 1
    assert x.maintenance.accounts_with_work() == []
    x.cut += 1
    assert x.maintenance.accounts_with_work() == [ACCOUNT]
    assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    assert 'a1' not in {row[1] for row in report_rows(x)[0]}
    with x.repository.database.read() as db:
        assert tuple(db.execute('SELECT change_revision,dirty_count FROM analytics_change_heads '
                                'WHERE creator_account_id=?', (ACCOUNT,)).fetchone()) == heads
        # The copied value is the commit's source expiry.
        expiry = db.execute("SELECT k.source_valid_until FROM knowledge_contributions AS k JOIN knowledge_sources AS s "
                            "USING(job_id) WHERE s.message_id='a3'").fetchone()[0]
    assert report_rows(x)[2]['earliest_expiry'] == expiry


def test_reimported_message_after_a_barrier_returns_to_the_population(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    retention.delete_message(ACCOUNT, 'a1')
    assert ('message', 'a1') in {row[:2] for row in dirty(x)}
    # The canonical row is gone and the scope retracts by key.
    report = maintained(x, x.now.timestamp())
    assert 'a1' not in {row[1] for row in report_rows(x)[0]}
    assert differences(report, oracle(x, x.now.timestamp())) == []
    retention.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='enable-import')
    x.f.clock.now += timedelta(seconds=1)
    retention.import_message(ACCOUNT, action_ref='reimport',
        conversation={'chat_id': 'chat-a', 'platform_user_id': 'fan-1'},
        message={'message_id': 'a1', 'chat_id': 'chat-a', 'sender_platform_user_id': 'fan-1',
                 'text': MESSAGES[0][3], 'sent_at': sent_at(x, 'a1').isoformat(), 'direction': 'inbound'})
    assert ('message', 'a1') in {row[:2] for row in dirty(x)}
    cut = x.f.clock.now.timestamp()
    report = maintained(x, cut)
    assert {row[1]: row[7] for row in report_rows(x)[0]}['a1'] == 'pending'
    assert differences(report, oracle(x, cut)) == []


def test_conversation_and_account_scopes_retract_rows_no_message_scope_names(env):
    x = env()
    drain(x)
    with x.repository.database.transaction() as db:
        _insert_message(db, x.now, 32, 'chat-b', 'pending', 'fan-2', 'echo', 1, 'inbound', False)
        advance(db)
    maintained(x, x.now.timestamp())
    assert any(row[1] == 'pending' and row[7] == 'pending' for row in report_rows(x)[0])
    with x.repository.database.transaction() as db:
        _barrier('conversation', 'chat-b')(db)
    # Four committed results retire in the barrier transaction. The
    # pending message has no result and only the conversation scope covers it.
    assert {row[:2] for row in dirty(x)} == {
        ('conversation', 'chat-b'), ('message', 'b1'), ('message', 'b3'),
        ('message', 'b4'), ('message', 'b5'),
    }
    report = maintained(x, x.now.timestamp())
    assert not [row for row in report_rows(x)[0] if row[2] == 'chat-b']
    assert differences(report, oracle(x, x.now.timestamp())) == []
    with x.repository.database.transaction() as db:
        _barrier('account', '*')(db)
    report = maintained(x, x.now.timestamp())
    assert report_rows(x)[:2] == ([], [])
    assert differences(report, oracle(x, x.now.timestamp())) == []


# Tracked writes. Each is observed in a transaction that is rolled back.

class _Rollback(Exception):
    pass


def _scopes(db):
    return {(row[0], row[1], row[2]): (row[3], row[4]) for row in db.execute(
        "SELECT creator_account_id,scope_kind,scope_key,last_change_revision,change_flags "
        "FROM analytics_dirty_scopes WHERE consumer='findings'")}


def _safety(db):
    return {row[0]: row[1] for row in db.execute('SELECT creator_account_id,safety_revision FROM analytics_change_heads')}


def observe(x, write):
    seen = {}
    try:
        with x.repository.database.transaction() as db:
            scopes, safety = _scopes(db), _safety(db)
            write(db)
            after, advanced = _scopes(db), _safety(db)
            seen['scopes'] = {key: value for key, value in after.items() if scopes.get(key) != value}
            seen['safety'] = any(advanced[account] > safety.get(account, 0) for account in advanced)
            raise _Rollback
    except _Rollback:
        pass
    return seen


def _job(db, message, state='committed'):
    return db.execute('SELECT s.job_id FROM knowledge_sources AS s JOIN knowledge_jobs AS j USING(job_id) '
                      'WHERE s.message_id=? AND j.state=?', (message, state)).fetchone()[0]


def _barrier(kind, key, deleted_at='2000-01-01T00:00:00+00:00'):
    return lambda db: db.execute(
        'INSERT INTO deletion_barriers(creator_account_id,scope_kind,scope_key,deletion_revision,deleted_at,provenance) '
        'VALUES(?,?,?,90,?,?)', (ACCOUNT, kind, key, deleted_at, 'test'))


def _tombstone(kind, key):
    return lambda db: db.execute(
        'INSERT INTO entity_tombstones(creator_account_id,entity_kind,entity_id,chat_id,stream_epoch,source_seq,'
        'event_id,deleted_at) VALUES(?,?,?,NULL,1,1,NULL,?)', (ACCOUNT, kind, key, '2000-01-01T00:00:00+00:00'))


def _message_update(column, value, message='a1'):
    return lambda db: db.execute(f'UPDATE account_messages SET {column}=? WHERE creator_account_id=? AND message_id=?',
                                 (value, ACCOUNT, message))


def _chat_update(column, value, chat='chat-d'):
    return lambda db: db.execute(f'UPDATE account_chats SET {column}=? WHERE creator_account_id=? AND chat_id=?',
                                 (value, ACCOUNT, chat))


def _many(*writes):
    def run(db):
        for write in writes:
            write(db)
    return run


M, C, A = 'message', 'conversation', 'account'
# Name: write, the scopes it must record and whether it advances the safety revision.
WRITES = {
    'message insert': (lambda db: _insert_message(db, datetime.now(timezone.utc), 0, 'chat-a', 'new', 'fan-1', 'echo',
                                                  1, 'inbound', False), {(M, 'new')}, False),
    'message text': (_message_update('text', 'other'), {(M, 'a1')}, True),
    # A committed message also triggers a job retirement. Isolate the source
    # trigger by editing a message whose processing has not begun.
    'pending message text': (_message_update('text', 'edited', 'untouched'), {(M, 'untouched')}, True),
    'message event kind': (_message_update('event_kind_json', json.dumps(synthetic_kind('non_message_event', 'chat-a'))),
                           {(M, 'a1')}, True),
    'message lifecycle': (_message_update('lifecycle_started_at', '1999-01-01T00:00:00+00:00'), {(M, 'a1')}, True),
    'message upsert': (lambda db: db.execute(
        "INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,"
        "direction,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at) "
        "SELECT creator_account_id,message_id,chat_id,sender_platform_user_id,'upserted',sent_at,direction,"
        "content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at FROM account_messages "
        "WHERE creator_account_id=? AND message_id='a1' "
        "ON CONFLICT(creator_account_id,message_id) DO UPDATE SET text=excluded.text", (ACCOUNT,)), {(M, 'a1')}, True),
    'message delete': (lambda db: db.execute("DELETE FROM account_messages WHERE creator_account_id=? AND message_id='a1'",
                                             (ACCOUNT,)), {(M, 'a1')}, True),
    'message updated_at': (_message_update('updated_at', '2001-01-01T00:00:00+00:00'), set(), False),
    'chat insert': (lambda db: _insert_chat(db, datetime.now(timezone.utc), 'chat-other', 'fan-8'),
                    {(C, 'chat-other')}, False),
    # The new participant has a barrier, so this write brings the chat's rows under it.
    'chat participant': (_chat_update('platform_user_id', 'fan-9'), {(C, 'chat-d')}, True),
    'chat is_deleted': (_chat_update('is_deleted', 1), {(C, 'chat-d')}, True),
    'chat display name': (_chat_update('display_name', 'Shown'), set(), False),
    'chat record kind': (_chat_update('record_kind', 'placeholder'), set(), False),
    'chat delete': (lambda db: db.execute("DELETE FROM account_chats WHERE creator_account_id=? AND chat_id='chat-new'",
                                          (ACCOUNT,)), {(C, 'chat-new')}, True),
    'account insert and delete': (_many(
        lambda db: db.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) "
                              "VALUES('new-account',1,'2000-01-01T00:00:00+00:00')"),
        lambda db: db.execute("DELETE FROM account_heads WHERE creator_account_id='new-account'")),
        {('new-account', A, '*')}, True),
    'account revision': (lambda db: advance(db), set(), False),
    'message tombstone': (_tombstone('message', 'a1'), {(M, 'a1')}, True),
    'chat tombstone': (_tombstone('chat', 'chat-a'), {(C, 'chat-a')}, True),
    'message barrier': (_barrier('message', 'a1'), {(M, 'a1')}, True),
    'conversation barrier': (_barrier('conversation', 'chat-b'), {(C, 'chat-b')}, True),
    'participant barrier': (_barrier('participant', 'fan-1'), {(C, 'chat-a'), (C, 'chat-c')}, True),
    'account barrier': (_barrier('account', '*'), {(A, '*')}, True),
    'barrier upsert': (lambda db: db.execute(
        "INSERT INTO deletion_barriers(creator_account_id,scope_kind,scope_key,deletion_revision,deleted_at,provenance) "
        "VALUES(?,'message','gone',91,'2001-01-01T00:00:00+00:00','test') "
        "ON CONFLICT(creator_account_id,scope_kind,scope_key) DO UPDATE SET deleted_at=excluded.deleted_at", (ACCOUNT,)),
        {(M, 'gone')}, True),
    'participant scope': (lambda db: db.execute(
        "INSERT INTO participant_deletion_chat_scopes VALUES(?,'fan-2','chat-b',90,'2000-01-01T00:00:00+00:00')",
        (ACCOUNT,)), {(C, 'chat-b')}, True),
    'committed result removed': (lambda db: db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (_job(db, 'b1'),)),
                                 {(M, 'b1')}, True),
    'terminal gap removed': (lambda db: db.execute('DELETE FROM knowledge_jobs WHERE job_id=?',
                                                   (_job(db, 'c3', 'failed'),)), {(M, 'c3')}, False),
    'selection replaced': (lambda db: db.execute(
        "UPDATE findings_selections SET selection_version=selection_version+1 WHERE creator_account_id=?", (ACCOUNT,)),
        {(A, '*')}, True),
    'selection removed': (lambda db: db.execute("DELETE FROM findings_selections WHERE creator_account_id=?", (ACCOUNT,)),
                          {(A, '*')}, True),
    'selection added': (lambda db: db.execute(
        "INSERT INTO findings_selections VALUES('other-installation',?,1,'removed',NULL,NULL,NULL,NULL)", (ACCOUNT,)),
        {(A, '*')}, False),
    'pause and resume': (_many(
        lambda db: db.execute("UPDATE text_analysis_enrollments SET state='paused' WHERE creator_account_id=?", (ACCOUNT,)),
        lambda db: db.execute("UPDATE text_analysis_enrollments SET state='enabled' WHERE creator_account_id=?", (ACCOUNT,))),
        set(), False),
    'enrollment retired': (lambda db: db.execute(
        "UPDATE text_analysis_enrollments SET state='retired' WHERE creator_account_id=?", (ACCOUNT,)), {(A, '*')}, True),
}


def _isolated_writes(x):
    drain(x)
    with x.repository.database.transaction() as db:
        _insert_chat(db, x.now, 'chat-new', 'fan-7')
        _insert_chat(db, x.now, 'chat-pending', 'fan-7')
        _insert_message(db, x.now, 0, 'chat-pending', 'untouched', 'fan-7', 'sample', 0, 'inbound', False)
        _barrier('participant', 'fan-9')(db)
        _barrier('message', 'gone')(db)
        _tombstone('message', 'a2')(db)
        db.execute("INSERT INTO participant_deletion_chat_scopes VALUES(?,'fan-7','chat-isolated',90,'2000-01-01')",
                   (ACCOUNT,))
        db.execute("INSERT INTO participant_deletion_chat_scopes VALUES(?,'fixture-reimport','chat-reimport',1,'2000-01-01')",
                   (ACCOUNT,))
        imported = db.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,
            platform_user_id,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at,
            lifecycle_origin,lifecycle_started_at)
            VALUES(?,'chat-reimport','full','fixture-reimport','fixture',1,1,0,?,'creator_import',?)""",
            (ACCOUNT, x.now.isoformat(), x.now.isoformat()))
        assert imported.rowcount == 1
        db.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES('other-account',1,'2000-01-01')")
        seal = tuple(db.execute('SELECT * FROM knowledge_contributions WHERE job_id=?', (_job(db, 'a3'),)).fetchone())
        db.execute('DELETE FROM knowledge_contributions WHERE job_id=?', (_job(db, 'a3'),))
        db.execute("UPDATE text_analysis_intents SET terminal_reason='source_retired' WHERE job_id=?",
                   (_job(db, 'c4', 'failed'),))
        staged = _job(db, 'c3', 'failed')
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name='knowledge_job_terminal'").fetchone()[0]
        db.execute('DROP TRIGGER knowledge_job_terminal')
        db.execute("UPDATE knowledge_jobs SET state='running' WHERE job_id=?", (staged,))
        db.execute(sql)
    maintained(x, x.now.timestamp())
    assert x.maintenance.run('other-account').outcome == 'applied'
    with x.repository.database.read() as db:
        assert not _scopes(db)
        assert db.execute('SELECT count(*) FROM analytics_change_heads WHERE change_revision<>findings_applied_revision').fetchone()[0] == 0
    def participant_barrier_with_old_mapping(db):
        db.execute("INSERT OR IGNORE INTO deletion_barriers(creator_account_id,scope_kind,scope_key,deletion_revision,"
                   "deleted_at,provenance) VALUES(?,'participant','fixture-reimport',2,?,'test')", (ACCOUNT, x.now.isoformat()))
        assert db.execute("SELECT deletion_revision FROM deletion_barriers WHERE creator_account_id=? "
                          "AND scope_kind='participant' AND scope_key='fixture-reimport'", (ACCOUNT,)).fetchone()[0] == 2
        assert db.execute("SELECT deletion_revision FROM participant_deletion_chat_scopes WHERE creator_account_id=? "
                          "AND participant_scope_key='fixture-reimport' AND chat_id='chat-reimport'", (ACCOUNT,)).fetchone()[0] == 1

    return {**WRITES,
        'terminal reason': (lambda db: db.execute("UPDATE text_analysis_intents SET terminal_reason='unsupported_input' "
            "WHERE job_id=?", (_job(db, 'c4', 'failed'),)), {(M, 'c4')}, False),
        'terminal gap removed': (lambda db: db.execute('DELETE FROM knowledge_jobs WHERE job_id=?',
            (_job(db, 'c4', 'failed'),)), {(M, 'c4')}, False),
        'seal': (lambda db: db.execute('INSERT INTO knowledge_contributions VALUES(?,?,?,?,?,?,?)', seal),
                 {(M, 'a3')}, False),
        'terminal failure': (lambda db: db.execute("UPDATE knowledge_jobs SET state='failed' WHERE job_id=?", (staged,)),
                             {(M, 'c3')}, False),
        'tombstone delete': (lambda db: db.execute("DELETE FROM entity_tombstones WHERE entity_id='a2'"), {(M, 'a2')}, True),
        'tombstone update': (lambda db: db.execute("UPDATE entity_tombstones SET entity_id='a4' WHERE entity_id='a2'"),
                             {(M, 'a2'), (M, 'a4')}, True),
        'message delete without a dependent result': (lambda db: db.execute(
            "DELETE FROM account_messages WHERE message_id='untouched'"), {(M, 'untouched')}, True),
        'participant scope without a chat': (lambda db: db.execute(
            "INSERT INTO participant_deletion_chat_scopes VALUES(?,'fan-7','chat-unseen',90,'2000-01-01')",
            (ACCOUNT,)), {(C, 'chat-unseen')}, True),
        'participant barrier with an old mapping': (participant_barrier_with_old_mapping, {(C, 'chat-reimport')}, True),
        'contribution delete': (lambda db: db.execute('DELETE FROM knowledge_contributions WHERE job_id=?',
            (_job(db, 'b1'),)), {(M, 'b1')}, True),
        'account insert': (lambda db: db.execute("INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES('new-account',1,'2000-01-01')"),
                           {('new-account', A, '*')}, False),
        'account update': (lambda db: db.execute("UPDATE account_heads SET creator_account_id='new-account' "
            "WHERE creator_account_id='other-account'"), {('new-account', A, '*'), ('other-account', A, '*')}, True),
        'account delete': (lambda db: db.execute("DELETE FROM account_heads WHERE creator_account_id='other-account'"),
                           {('other-account', A, '*')}, True),
        'barrier delete': (lambda db: db.execute("DELETE FROM deletion_barriers WHERE scope_key='gone'"), {(M, 'gone')}, True),
        'participant scope update': (lambda db: db.execute("UPDATE participant_deletion_chat_scopes SET deleted_at='2001-01-01' "
            "WHERE chat_id='chat-isolated'"), {(C, 'chat-isolated')}, True),
        'participant scope delete': (lambda db: db.execute("DELETE FROM participant_deletion_chat_scopes WHERE chat_id='chat-isolated'"),
                                     {(C, 'chat-isolated')}, True),
        'overflow': (_many(lambda db: db.execute('UPDATE analytics_change_limits SET max_dirty=1'),
                           _message_update('event_kind_json', json.dumps(synthetic_kind('non_message_event', 'chat-a'))),
                           _message_update('event_kind_json', json.dumps(synthetic_kind('non_message_event', 'chat-b')), 'b1')),
                     {(A, '*')}, True),
    }


def _tracking_differences(x, recursive, drop=None):
    failures = []
    writes = _isolated_writes(x)
    for name, (write, scopes, safety) in writes.items():
        def isolated(db):
            assert not _scopes(db)
            db.execute(f'PRAGMA recursive_triggers={recursive}')
            if drop:
                db.execute(f'DROP TRIGGER {drop}')
            write(db)
            assert db.execute("SELECT count(*) FROM analytics_change_heads h WHERE dirty_count<>("
                "SELECT count(*) FROM analytics_dirty_scopes s WHERE s.creator_account_id=h.creator_account_id "
                "AND s.consumer='findings')").fetchone()[0] == 0
        try:
            seen = observe(x, isolated)
        except AssertionError:
            if drop not in ('analytics_change_scope_added', 'analytics_change_scope_removed'):
                raise
            failures.append((name, 'dirty_scope_count'))
            continue
        except sqlite_api.OperationalError as error:
            if drop != 'analytics_change_record' or 'cannot modify analytics_change_requests' not in str(error):
                raise
            failures.append((name, 'scope_write_unavailable'))
            continue
        wanted = {key if len(key) == 3 else (ACCOUNT, *key) for key in scopes}
        recorded = set(seen['scopes'])
        if (not wanted <= recorded or seen['safety'] != safety or (not wanted and recorded)
                or (safety and not any(flags & 8 for _, flags in seen['scopes'].values()))):
            failures.append((name, sorted(recorded), seen['safety']))
    return failures


@pytest.mark.parametrize('recursive', [0, 1])
def test_each_tracked_write_leaves_a_covering_scope_in_its_transaction(env, recursive):
    assert _tracking_differences(env(), recursive) == []


# The consolidated migration creates the original 32 report input
# triggers, the queue consumer and the conflict and membership guards.
_TRACKING_TRIGGERS = tuple(
    f'analytics_change_{table}_{event}'
    for table in ('heads', 'chats', 'messages', 'barriers', 'tombstones', 'participant_scopes', 'selection')
    for event in ('insert', 'update', 'delete')
) + tuple('analytics_change_' + name for name in (
    'barriers_participant_insert', 'collapse', 'contributions_delete', 'contributions_insert',
    'enrollment_state', 'jobs_delete', 'jobs_failed', 'record', 'scope_added', 'scope_removed', 'terminal_reason',
))


@pytest.mark.parametrize('trigger', _TRACKING_TRIGGERS)
def test_each_tracking_trigger_has_an_isolated_write_control(env, trigger):
    failures = _tracking_differences(env(), 0, drop=trigger)
    if trigger == 'analytics_change_barriers_participant_insert':
        assert {failure[0] for failure in failures} == {'participant barrier with an old mapping'}
    else:
        assert failures, trigger



def test_a_cascade_fires_the_child_trigger(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    seen = observe(x, _many(lambda db: db.execute('DROP TRIGGER analytics_change_jobs_delete'),
                            lambda db: db.execute('DELETE FROM knowledge_jobs WHERE job_id=?', (_job(db, 'b1'),))))
    assert seen['safety'] and seen['scopes'][(ACCOUNT, M, 'b1')][1] == 2 | 8
    with x.repository.database.read() as db:
        assert tracking_digest(db) == TRACKING_SHA256


def test_overflow_collapses_to_one_account_scope_with_constant_work(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    requests = len(x.adapter.requests)
    steps = []
    with x.repository.database.transaction() as db:
        db.execute('UPDATE analytics_change_limits SET max_dirty=3')
        for index in range(40):
            counter = [0]

            def count():
                counter[0] += 1
                return 0
            db.set_progress_handler(count, 1)
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'message',?,1,0)", (ACCOUNT, f'n{index}'))
            db.set_progress_handler(None, 0)
            steps.append(counter[0])
        for index in range(40, 60):
            _insert_message(db, x.now, 100 + index, 'chat-a', f'n{index}', 'fan-1', 'echo', 1, 'inbound', False)
        rows = [tuple(row) for row in db.execute(
            "SELECT scope_kind,scope_key,change_flags FROM analytics_dirty_scopes WHERE creator_account_id=? "
            "AND consumer='findings'", (ACCOUNT,))]
        dirty_count = db.execute('SELECT dirty_count FROM analytics_change_heads WHERE creator_account_id=?',
                                 (ACCOUNT,)).fetchone()[0]
        db.execute('UPDATE analytics_change_limits SET max_dirty=4096')
    assert rows == [('account', '*', 17)] and dirty_count == 1
    # The fourth request collapses. Every later one folds into the account scope at the same cost.
    assert len(set(steps[4:])) == 1
    assert x.maintenance.accounts_with_work() == [ACCOUNT]
    result = x.maintenance.run(ACCOUNT)
    assert result.reconstructed and result.complete
    assert len(x.adapter.requests) == requests
    with x.repository.database.read() as db:
        assert db.execute('SELECT dirty_count FROM analytics_change_heads WHERE creator_account_id=?',
                          (ACCOUNT,)).fetchone()[0] == 0
    assert differences(maintained(x, x.now.timestamp()), oracle(x, x.now.timestamp())) == []


@contextmanager
def traced(database, statements):
    """Record the data statements of every connection opened through a store."""
    originals = {name: getattr(database, name) for name in ('read_snapshot', 'transaction', 'read')
                 if hasattr(database, name)}

    def keep(sql):
        if re.match(r'\s*(SELECT|WITH|INSERT|UPDATE|DELETE)\b', sql, re.I):
            statements.append(sql)

    def wrap(original):
        @contextmanager
        def opened(*args, **kwargs):
            with original(*args, **kwargs) as connection:
                connection.set_trace_callback(keep)
                try:
                    yield connection
                finally:
                    connection.set_trace_callback(None)
        return opened

    for name, original in originals.items():
        setattr(database, name, wrap(original))
    try:
        yield
    finally:
        for name in originals:
            delattr(database, name)


def test_lost_report_store_is_reconstructed_without_inference(env, tmp_path):
    x = env()
    drain(x)
    before = maintained(x, x.now.timestamp())
    requests = len(x.adapter.requests)
    stores = create_analytics_stores('sqlite', projections_path=tmp_path / 'replacement.sqlite3',
        activation=x.f.repositories.projection_activation, canonical_database=x.repository.database,
        canonical_identity_reader=x.f.source.read_identity, retention_clock=lambda: x.f.clock.now)
    try:
        replacement = ReportMaintenance(x.repository.database, Lifecycle(stores.projections), clock=lambda: x.cut)
        assert replacement.accounts_with_work() == [ACCOUNT]
        statements = []
        with traced(x.repository.database, statements):
            result = replacement.run(ACCOUNT)
        assert result.reconstructed and result.complete and result.sources == 15
        with stores.projections.database.read() as db:
            assert read_report(db, ACCOUNT, x.cut) == before
        # A fixed number of statements plus two per page of live messages.
        assert len(statements) <= 20, len(statements)
        assert len(x.adapter.requests) == requests
        assert replacement.run(ACCOUNT).outcome == 'idle'
        # The first store is behind the canonical acknowledgement now and reconstructs on its next run.
        assert x.maintenance.accounts_with_work() == [ACCOUNT]
        assert x.maintenance.run(ACCOUNT).reconstructed
    finally:
        stores.projections.close_retention_scheduler()


def test_rows_of_another_contract_are_rebuilt(env):
    x = env()
    drain(x)
    before = maintained(x, x.now.timestamp())
    with x.f.stores.projections.database.transaction() as db:
        db.execute("UPDATE nlp_report_state SET contract='nlp-report.recurring-mentions.v0'")
    assert not dirty(x) and x.maintenance.accounts_with_work() == [ACCOUNT]
    assert x.maintenance.run(ACCOUNT).reconstructed
    assert read_report_of(x) == before and report_rows(x)[2]['contract'] == CONTRACT


def test_restored_pair_reconstructs_without_a_dirty_scope(env):
    x = env()
    drain(x)
    with x.repository.database.transaction() as db:
        db.execute('INSERT INTO authoritative_pair VALUES(1,?,?,?,?,1)',
                   (uuid4().hex, db.execute('SELECT store_id FROM knowledge_store_identity').fetchone()[0],
                    x.installation, uuid4().hex))
    before = maintained(x, x.now.timestamp())
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'
    # A restore gives the pair a new incarnation and records no scope.
    with x.repository.database.transaction() as db:
        db.execute('UPDATE authoritative_pair SET incarnation=?', (uuid4().hex,))
    assert not dirty(x) and x.maintenance.accounts_with_work() == [ACCOUNT]
    assert x.maintenance.run(ACCOUNT).reconstructed and read_report_of(x) == before
    with x.repository.database.transaction() as db:
        db.execute('UPDATE authoritative_pair SET valid=0')
        db.execute("UPDATE account_messages SET text='invalid echo' WHERE creator_account_id=? AND message_id='c1'",
                   (ACCOUNT,))
    rows, pending = report_rows(x), dirty(x)
    result = x.maintenance.run(ACCOUNT)
    assert (result.outcome, result.reason) == ('refused', 'report_pair_invalid')
    assert report_rows(x) == rows and dirty(x) == pending


@contextmanager
def recorded(database, reads):
    """Record each column a canonical read snapshot reads, per table."""
    original = database.read_snapshot

    @contextmanager
    def snapshot(*args, **kwargs):
        with original(*args, **kwargs) as connection:
            def authorize(action, table, column, schema, source):
                if action == sqlite_api.SQLITE_READ and table and column:
                    reads.setdefault(table, set()).add(column)
                return sqlite_api.SQLITE_OK
            connection.set_authorizer(authorize)
            try:
                yield connection
            finally:
                connection.set_authorizer(None)

    database.read_snapshot = snapshot
    try:
        yield
    finally:
        del database.read_snapshot


def _tracked_columns(db, table):
    """The columns whose update fires a change trigger, from the migrated trigger definitions."""
    columns = [row[1] for row in db.execute(f'PRAGMA table_info({table})')]
    tracked = set()
    for sql, in db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name=? "
                           "AND name LIKE 'analytics\\_change\\_%' ESCAPE '\\'", (table,)):
        if 'INSERT INTO analytics_change_source_requests' not in sql:
            continue
        head = sql.split('BEGIN', 1)[0]
        event = re.search(r'\b(?:AFTER|BEFORE)\s+UPDATE(?:\s+OF\s+([\w,\s]+?))?\s+ON\b', head)
        if event is None:
            continue
        named = {c.strip() for c in event.group(1).split(',')} if event.group(1) else set(columns)
        compared = set(re.findall(r'NEW\.(\w+) IS NOT OLD\.\1', head))
        tracked |= named & compared if compared else named
    return set(columns), tracked


TRACKED = {'account_messages', 'account_chats', 'account_heads', 'entity_tombstones', 'deletion_barriers',
           'participant_deletion_chat_scopes', 'knowledge_contributions', 'knowledge_jobs', 'findings_selections',
           'text_analysis_enrollments', 'text_analysis_intents'}
# Never updated after the row is visible to the report, and never deleted except with a tracked job.
IMMUTABLE = {'knowledge_sources', 'knowledge_members', 'knowledge_contributions', 'text_analysis_enrollment_capsules',
             'knowledge_attempts'}
IDENTITY = {'authoritative_pair', 'knowledge_store_identity', 'sqlite_master', 'sqlite_schema',
            'analytics_change_heads', 'analytics_dirty_scopes', 'analytics_change_limits', 'analytics_change_selection_order'}
NO_INPUT = {
    'account_coverage_heads', 'analytics_insert_notes', 'analytics_projection_activation_intents',
    'analytics_projection_publication_epochs', 'analytics_projection_witness_sequences',
    'analytics_source_tokens', 'archive_membership', 'archive_policies', 'canonical_capacity',
    'capture_daily_counters', 'capture_report_receipts', 'command_result_receipts', 'command_results',
    'command_transitions', 'commands', 'committed_snapshots', 'config_documents',
    'config_installations', 'config_required', 'coverage_generations', 'coverage_members',
    'derived_deletion_acknowledgements', 'derived_deletion_work', 'entity_conflicts',
    'history_settings', 'ingest_checkpoints', 'ingest_streams', 'knowledge_retired_intents',
    'knowledge_retirement_epochs', 'launcher_bootstrap_consumptions', 'launcher_session_handoffs',
    'live_ingest_state', 'managed_deletion_operations', 'message_catchup', 'message_check_chats',
    'knowledge_meter', 'knowledge_result_profiles', 'knowledge_results', 'knowledge_retiring', 'knowledge_seals',
    'message_checks', 'projection_activation_intents', 'projection_work', 'raw_ingest_events',
    'schema_migrations', 'snapshot_chat_records', 'snapshot_chunks', 'snapshot_coverage_records',
    'snapshot_message_records', 'snapshot_uploads', 'sqlite_sequence', 'stream_chat_membership',
    'stream_epochs', 'stream_message_membership', 'text_analysis_account_current',
    'text_analysis_client_intents', 'text_analysis_enrollment_commands',
    'text_analysis_preview_admissions', 'text_analysis_preview_capsules',
    'text_analysis_preview_outputs', 'text_analysis_preview_requests',
}
COVERAGE_TOKENS = {'account_coverage_heads', 'coverage_generations', 'coverage_members'}
# Read columns of tracked tables whose triggers fire on any update or on the row's own state.
COVERED_BY = {
    'knowledge_jobs': {'job_id', 'state', 'committed_at', 'spec', 'spec_sha256', 'profile',
                       'installation_id', 'creator_account_id', 'contribution_id'},
    'text_analysis_intents': {'job_id', 'enrollment_id', 'authority_kind', 'terminal_reason', 'slot_sha256'},
    'text_analysis_enrollments': {'enrollment_id', 'state', 'context', 'meaning'},
    'account_heads': {'creator_account_id', 'canonical_revision'},
}
UNREAD = {
    'account_chats': {'record_kind', 'display_name', 'upstream_updated_at', 'content_hash', 'winning_stream_epoch',
                      'winning_source_seq', 'winning_event_id', 'updated_at', 'lifecycle_origin',
                      'lifecycle_started_at'},
    'account_messages': {'updated_at'},
}


def test_inventory_of_report_inputs_is_closed(env):
    x = env()
    drain(x)
    reads = {}
    fresh = ReportMaintenance(x.repository.database, Lifecycle(x.f.stores.projections), clock=lambda: x.cut)
    with recorded(x.repository.database, reads):
        assert fresh.run(ACCOUNT).reconstructed
        with x.repository.database.transaction() as db:
            db.execute("UPDATE account_messages SET text='edited echo' WHERE creator_account_id=? AND message_id='c1'",
                       (ACCOUNT,))
            db.execute("UPDATE account_chats SET is_deleted=1 WHERE creator_account_id=? AND chat_id='chat-d'", (ACCOUNT,))
        result = fresh.run(ACCOUNT)
        assert result.outcome == 'applied' and not result.reconstructed
        fresh.accounts_with_work()
    with x.repository.database.read() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
        triggers = {row[0]: row[1] for row in db.execute(
            "SELECT name,tbl_name FROM sqlite_master WHERE type='trigger' AND name LIKE 'analytics\\_change\\_%' "
            "ESCAPE '\\'")}
        tokens = {row[0] for row in db.execute("SELECT DISTINCT tbl_name FROM sqlite_master WHERE type='trigger' "
                                               "AND name LIKE 'analytics\\_source\\_token\\_%' ESCAPE '\\'")}
        catalog = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert catalog == TRACKED | IMMUTABLE | (IDENTITY & catalog) | NO_INPUT
        assert len(triggers) == 62 and tracking_digest(db) == TRACKING_SHA256
        assert set(triggers.values()) - {'analytics_change_requests', 'analytics_change_source_requests', 'analytics_dirty_scopes',
                                         'analytics_change_heads'} == TRACKED
        read = {table for table in reads if table in tables or table.startswith('sqlite_')}
        assert read <= TRACKED | IMMUTABLE | IDENTITY, sorted(read - TRACKED - IMMUTABLE - IDENTITY)
        assert TRACKED <= read
        # Every source-token table is tracked, except the coverage tables, which are not read.
        assert tokens - COVERAGE_TOKENS <= TRACKED and not COVERAGE_TOKENS & read
        for table, allowed in COVERED_BY.items():
            assert reads[table] <= allowed, (table, sorted(reads[table] - allowed))
        for table in ('account_messages', 'account_chats', 'entity_tombstones', 'deletion_barriers',
                      'participant_deletion_chat_scopes'):
            columns, compared = _tracked_columns(db, table)
            assert reads[table] <= compared, (table, sorted(reads[table] - compared))
            if table in UNREAD:
                # A new column fails here until it is tracked or shown unread.
                assert columns == compared | UNREAD[table] and not compared & UNREAD[table], (
                    table, sorted(columns - compared - UNREAD[table]))
                assert not reads[table] & UNREAD[table], table


INPUTS = TRACKED | IMMUTABLE
AUDITED = {('0007_creator_vault_and_deletion_barriers.sql', 100), ('0007_creator_vault_and_deletion_barriers.sql', 395),
           ('0007_creator_vault_and_deletion_barriers.sql', 408)}


def test_replace_writes_on_report_inputs_are_only_the_audited_sites():
    replacing = re.compile(r'\b(?:INSERT\s+OR\s+REPLACE\s+INTO|REPLACE\s+INTO|UPDATE\s+OR\s+REPLACE)\s+(\S+)', re.I)
    conflict = re.compile(r'\bON\s+CONFLICT\s+REPLACE\b', re.I)
    found, dynamic = set(), []
    for path in sorted((ROOT / 'app').rglob('*')):
        if path.suffix not in ('.py', '.sql') or not path.is_file():
            continue
        text = path.read_text(encoding='utf-8')
        for match in replacing.finditer(text):
            line = text.count('\n', 0, match.start()) + 1
            table = match.group(1).strip('"[]`(').lower()
            if not re.fullmatch(r'\w+', table):
                dynamic.append((path.name, line))
            elif table in INPUTS:
                found.add((path.name, line))
        for match in conflict.finditer(text):
            created = re.findall(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)', text[:match.start()], re.I)
            if created and created[-1].lower() in INPUTS:
                found.add((path.name, text.count('\n', 0, match.start()) + 1))
    assert dynamic == [] and found == AUDITED


# One row per installation and account.
SMALL = {'findings_selections'}
# Tables with rows per message of the account: a range over the whole account grows with it.
PER_MESSAGE = {'account_messages', 'knowledge_sources', 'knowledge_jobs', 'knowledge_contributions',
               'knowledge_members', 'nlp_report_sources', 'nlp_report_findings'}
# A lone min() or max() over a covering index reads one entry, whatever the account holds.
EXTREME = re.compile(r'SELECT (?:min|max)\(\w+\) FROM \w+ WHERE ', re.I)


def _full_scans(database, statements, *, ranges=False):
    """Plan steps that read a whole table without an index, and with ranges, steps that read every
    per-message row of the account."""
    found = []
    with database.read() as db:
        for sql in dict.fromkeys(statements):
            flat = ' '.join(sql.split())
            shown = re.sub(r"'[^']*'", '?', flat)[:90]
            aliases = {alias: table for table, alias in
                       re.findall(r'\b(?:FROM|JOIN|UPDATE|INTO)\s+(\w+)\s+(?:AS\s+)?(\w+)', sql, re.I)}
            ctes = set(re.findall(r'\b(\w+)\s*\([\w,\s]*\)\s+AS\s*\(', sql))
            for row in db.execute('EXPLAIN QUERY PLAN ' + sql, [None] * sql.count('?')):
                detail = row[-1]
                words = detail.split()
                if len(words) < 2:
                    continue
                name = words[1]
                table = aliases.get(name, name)
                # The admission guard hashes schema rules and reads exactly six counters.
                if (table == 'sqlite_master' and flat.startswith('SELECT group_concat(sql,char(0))')
                        or table == 'analytics_capacity' and
                        flat == 'SELECT name,value,audit_failed FROM analytics_capacity ORDER BY name'):
                    continue
                if detail.startswith('SCAN ') and ' USING ' not in detail:
                    if not (name.isdigit() or name.startswith('(') or name == 'CONSTANT' or table in ctes | SMALL):
                        found.append(detail + ' in ' + shown)
                elif (ranges and table in PER_MESSAGE and ' USING ' in detail
                        and re.search(r'\((account_ref|creator_account_id)=\?\)$', detail)
                        and not (EXTREME.match(flat) and ' COVERING INDEX ' in detail)):
                    found.append(detail + ' in ' + shown)
    return found


def test_capture_and_apply_read_through_indexes(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    canonical, analytics = [], []
    with x.repository.database.transaction() as db:
        # Enough messages on one page that the planner would otherwise start from the account's rows.
        for message in ('a1', 'a2', 'a3', 'a4', 'c1', 'c2', 'c4', 'd1', 'd2', 'e1'):
            db.execute("UPDATE account_messages SET content_hash='plan' WHERE creator_account_id=? AND message_id=?",
                       (ACCOUNT, message))
        _barrier('conversation', 'chat-b')(db)
    x.cut = (x.now + timedelta(days=11)).timestamp()
    with traced(x.repository.database, canonical), traced(x.f.stores.projections.database, analytics):
        result = x.maintenance.run(ACCOUNT)
    # Ten edits, one conversation and four source retirements.
    assert result.outcome == 'applied' and not result.reconstructed and result.scopes == 15
    scans = (_full_scans(x.repository.database, canonical, ranges=True)
             + _full_scans(x.f.stores.projections.database, analytics, ranges=True))
    canonical.clear()
    analytics.clear()
    with x.repository.database.transaction() as db:
        db.execute('UPDATE findings_selections SET selection_version=selection_version+1 WHERE creator_account_id=?',
                   (ACCOUNT,))
    with traced(x.repository.database, canonical), traced(x.f.stores.projections.database, analytics):
        assert x.maintenance.run(ACCOUNT).reconstructed
    scans += _full_scans(x.repository.database, canonical) + _full_scans(x.f.stores.projections.database, analytics)
    assert scans == [], ' | '.join(scans)


def test_a_result_for_an_older_source_is_not_used(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    with x.repository.database.transaction() as db:
        # Without the canonical guard the committed result of c1 stays after its source changes.
        db.execute('DROP TRIGGER knowledge_source_change')
        db.execute("UPDATE account_messages SET content_hash='changed' WHERE creator_account_id=? AND message_id='c1'",
                   (ACCOUNT,))
    report = maintained(x, x.now.timestamp())
    assert {row[1]: row[7] for row in report_rows(x)[0]}['c1'] == 'pending'
    assert report_rows(x)[2]['invalid_count'] == 0
    assert differences(report, oracle(x, x.now.timestamp())) == []


@pytest.mark.parametrize('damage,reason', [
    ('scope', 'knowledge_manifest_corrupt'),
    ('spec', 'knowledge_job_corrupt'),
    ('profile', 'knowledge_profile_corrupt'),
    ('source', 'knowledge_inventory_invalid'),
    ('location', 'knowledge_inventory_invalid'),
    ('member', 'knowledge_member_corrupt'),
    ('producer', 'knowledge_producer_invalid'),
    ('missing', 'knowledge_contribution_unavailable'),
    ('expiry', 'knowledge_manifest_corrupt'),
])
def test_invalid_committed_source_is_contained(env, caplog, damage, reason):
    x = env()
    drain(x)
    before = maintained(x, x.now.timestamp())
    database = x.repository.database
    with closing(database.connect()) as db, _damage_transaction(database, db, damage):
        job_id, contribution_id, raw = db.execute(
            "SELECT k.job_id,k.contribution_id,k.manifest FROM knowledge_contributions k "
            "JOIN knowledge_sources s USING(job_id) WHERE s.message_id='c1'").fetchone()
        if damage in ('scope', 'expiry'):
            db.execute('DROP TRIGGER knowledge_contributions_immutable')
            manifest = ContributionManifest.model_validate_json(raw)
            change = ({'scope_sha256': '0' * 64} if damage == 'scope' else
                      {'source_valid_until': manifest.source_valid_until + 1})
            changed = manifest.model_copy(update=change)
            db.execute('UPDATE knowledge_contributions SET manifest=?,manifest_sha256=?,source_valid_until=? '
                       'WHERE job_id=?', (canonical_bytes(changed), record_digest(changed),
                                          changed.source_valid_until, job_id))
        elif damage == 'spec':
            db.execute('DROP TRIGGER knowledge_job_spec_immutable')
            db.execute('DROP TRIGGER knowledge_job_terminal')
            db.execute("UPDATE knowledge_jobs SET spec_sha256=? WHERE job_id=?", ('0' * 64, job_id))
        elif damage == 'profile':
            db.execute('DROP TRIGGER knowledge_job_spec_immutable')
            db.execute('DROP TRIGGER knowledge_job_terminal')
            db.execute("UPDATE knowledge_jobs SET profile=x'00' WHERE job_id=?", (job_id,))
        elif damage == 'source':
            db.execute('DROP TRIGGER knowledge_sources_immutable')
            db.execute("UPDATE knowledge_sources SET document=x'00' WHERE job_id=?", (job_id,))
        elif damage == 'location':
            db.execute('DROP TRIGGER knowledge_sources_immutable')
            db.execute("UPDATE knowledge_sources SET conversation_id='other' WHERE job_id=?", (job_id,))
        elif damage == 'member':
            db.execute('DROP TRIGGER knowledge_members_immutable')
            db.execute("UPDATE knowledge_members SET document=x'00' WHERE job_id=?", (job_id,))
        elif damage == 'producer':
            db.execute('DELETE FROM knowledge_attempts WHERE job_id=?', (job_id,))
        else:
            db.execute('DELETE FROM knowledge_contributions WHERE job_id=?', (job_id,))
        if damage != 'missing':
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','c1',2,1)", (ACCOUNT,))

    with pytest.raises(ValueError, match=reason):
        x.repository.get_committed(contribution_id, policy=x.policy)
    requests = len(x.adapter.requests)
    report = maintained(x, x.now.timestamp())
    sources, literals, state = report_rows(x)
    assert next(row for row in sources if row[1] == 'c1')[7] == 'invalid'
    assert all(row[1] != 'c1' for row in literals)
    assert state['invalid_count'] == 1
    with x.f.stores.projections.database.read() as db:
        assert tuple(db.execute("SELECT invalid_reason,invalid_scope_revision FROM nlp_report_sources "
                                "WHERE message_id='c1'").fetchone()) == (reason, state['applied_change_revision'])
    assert report['coverage']['eligible_messages'] == before['coverage']['eligible_messages']
    assert report['coverage']['complete_messages'] == before['coverage']['complete_messages'] - 1
    assert report['coverage']['pending_messages'] == before['coverage']['pending_messages'] + 1
    assert report['coverage']['failed_messages'] == before['coverage']['failed_messages']
    assert not dirty(x)
    assert len(x.adapter.requests) == requests
    assert [r.getMessage() for r in caplog.records if r.name.endswith('nlp_report_maintenance')] == [
        f'report_contribution_invalid {reason}']


@contextmanager
def _damage_transaction(database, db, damage):
    if damage == 'producer':
        # Model a missing parent row in a damaged file.
        db.execute('PRAGMA foreign_keys=OFF')
    with database._transaction(db, immediate=True):
        yield


@pytest.mark.parametrize('error', [sqlite_api.OperationalError, QuestionLimitExceeded])
def test_unreadable_capture_leaves_the_report_and_scopes_unchanged(env, monkeypatch, error):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','c1',2,1)", (ACCOUNT,))
    rows, scopes = report_rows(x), dirty(x)

    def unreadable(*args):
        raise error()

    with monkeypatch.context() as patch:
        patch.setattr(ReportMaintenance, '_children', unreadable)
        assert x.maintenance.run(ACCOUNT).outcome == 'refused'
        assert report_rows(x) == rows and dirty(x) == scopes
    assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    assert not dirty(x)


def test_invalid_status_is_reconstructed_and_clears_after_repair(env):
    x = env()
    drain(x)
    request_count = len(x.adapter.requests)
    with x.repository.database.transaction() as db:
        db.execute('DROP TRIGGER knowledge_job_spec_immutable')
        db.execute('DROP TRIGGER knowledge_job_terminal')
        job_id, original = db.execute(
            "SELECT j.job_id,j.spec_sha256 FROM knowledge_jobs j JOIN knowledge_sources s USING(job_id) "
            "WHERE s.message_id='c1'").fetchone()
        db.execute('UPDATE knowledge_jobs SET spec_sha256=? WHERE job_id=?', ('0' * 64, job_id))
    maintained(x, x.now.timestamp())
    rows = report_rows(x)
    assert rows[2]['invalid_count'] == 1
    x.maintenance = ReportMaintenance(x.repository.database, Lifecycle(x.f.stores.projections), clock=lambda: x.cut)
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'
    assert report_rows(x) == rows
    with x.f.stores.projections.database.transaction() as db:
        for table in ('nlp_report_findings', 'nlp_report_sources', 'nlp_report_state'):
            db.execute(f'DELETE FROM {table}')
    assert x.maintenance.run(ACCOUNT).reconstructed
    assert report_rows(x)[2]['invalid_count'] == 1
    with x.repository.database.transaction() as db:
        db.execute('UPDATE knowledge_jobs SET spec_sha256=? WHERE job_id=?', (original, job_id))
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'message','c1',2,0)", (ACCOUNT,))
    assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    assert report_rows(x)[2]['invalid_count'] == 0
    assert len(x.adapter.requests) == request_count


def test_a_head_behind_the_report_rebuilds_without_dirty_work(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    before = report_rows(x)[2]['applied_change_revision']
    with x.repository.database.transaction() as db:
        db.execute('UPDATE analytics_change_heads SET change_revision=? WHERE creator_account_id=?',
                   (before - 1, ACCOUNT))
    assert not dirty(x)
    result = x.maintenance.run(ACCOUNT)
    assert result.reconstructed and result.outcome == 'applied'
    assert report_rows(x)[2]['applied_change_revision'] == before - 1
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'


def test_literal_storage_counts_codepoints_across_nul(env):
    x = env(messages=(
        ('chat-a', 'a', 'fan-1', NUL_LITERAL + ' end', 1, 'inbound', False),
        ('chat-b', 'b', 'fan-2', NUL_LITERAL + ' end', 1, 'inbound', False),
    ))
    drain(x)
    assert [row[1] for row in maintained(x, x.now.timestamp())['rows']] == [
        NUL_LITERAL.rstrip(),
    ]
    with x.f.stores.projections.database.transaction() as db:
        row = list(db.execute('SELECT * FROM nlp_report_findings WHERE literal_key IS NOT NULL LIMIT 1').fetchone())
        db.execute('DELETE FROM nlp_report_findings')
        row[6] = '\0' + 'é' * 256
        with pytest.raises(sqlite_api.IntegrityError, match='CHECK'):
            db.execute('INSERT INTO nlp_report_findings VALUES(?,?,?,?,?,?,?,?,?,?)', row)


@pytest.mark.parametrize('recursive', [0, 1])
def test_collapse_keeps_every_pending_flag(env, recursive):
    x = env()
    maintained(x, x.now.timestamp())
    with x.repository.database.transaction() as db:
        db.execute(f'PRAGMA recursive_triggers={recursive}')
        db.execute('UPDATE analytics_change_limits SET max_dirty=3')
        for key, flags, safety in [('a', 1, 0), ('b', 2, 0), ('c', 4, 0), ('d', 1, 1)]:
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'message',?,?,?)",
                       (ACCOUNT, key, flags, safety))
    scopes = dirty(x)
    assert [(kind, key, flags) for kind, key, _, flags in scopes] == [('account', '*', 31)]
    with x.repository.database.read() as db:
        assert db.execute('SELECT dirty_count FROM analytics_change_heads WHERE creator_account_id=?',
                          (ACCOUNT,)).fetchone()[0] == 1


def test_canonical_seals_and_terminal_outcomes_request_maintenance_after_commit(env):
    x = env()
    observed = []

    def notify(account):
        assert account == ACCOUNT
        with x.repository.database.read() as db:
            observed.append(tuple(db.execute(
                "SELECT state,count(*) FROM knowledge_jobs WHERE state IN ('committed','failed') "
                "GROUP BY state ORDER BY state").fetchall()))

    x.runner.source_committed = notify
    assert x.runner.reconcile(ACCOUNT)
    assert observed == [()]  # The queue scan completed before the first result.
    observed.clear()
    drain(x)
    with x.repository.database.read() as db:
        count = db.execute("SELECT count(*) FROM knowledge_jobs WHERE state IN ('committed','failed')").fetchone()[0]
    assert [sum(row[1] for row in states) for states in observed] == list(range(1, count + 1))
    assert {'committed', 'failed'} == {row[0] for row in observed[-1]}


def test_sealing_a_staged_record_in_preparation_requests_maintenance(env, monkeypatch):
    x = env(messages=(MESSAGES[0],))
    owner = x.runner.canonical_execution

    def stage_without_sealing(work, frame, *, connections=None):
        with owner._fence('commit', connections=connections) as policy, x.repository.database.transaction(connections=connections) as db:
            x.repository.stage_member_in(db, work.attempt, 0, frame, policy=policy)
        raise _Rollback

    notices = []
    x.runner.source_committed = notices.append
    assert x.runner.reconcile(ACCOUNT)
    assert notices == [ACCOUNT]
    notices.clear()
    with monkeypatch.context() as patch:
        patch.setattr(owner, 'seal', stage_without_sealing)
        with pytest.raises(_Rollback):
            x.runner.process_batch(ACCOUNT, maximum=1)
    assert notices == []
    x.f.clock.now += timedelta(seconds=121)
    assert x.runner.process_batch(ACCOUNT, maximum=1)
    assert notices == [ACCOUNT]
    assert len(x.adapter.requests) == 1
    assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    assert report_rows(x)[0][0][7] == 'record'


def test_revision_counter_is_not_an_input(env):
    x = env()
    drain(x)
    before = maintained(x, x.now.timestamp())
    with x.repository.database.transaction() as db:
        advance(db)
    assert not dirty(x)
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'
    assert differences(before, oracle(x, x.now.timestamp())) == []


def test_tracking_change_refuses_and_writes_nothing(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    rows = report_rows(x)
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='other echo' WHERE creator_account_id=? AND message_id='c1'",
                   (ACCOUNT,))
        db.execute('DROP TRIGGER analytics_change_heads_delete')
        db.execute('CREATE TRIGGER analytics_change_heads_delete AFTER DELETE ON account_heads BEGIN SELECT 1; END')
    pending = dirty(x)
    result = x.maintenance.run(ACCOUNT)
    assert (result.outcome, result.reason) == ('refused', 'report_tracking_changed')
    assert report_rows(x) == rows and dirty(x) == pending


def test_crash_points(env, monkeypatch):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='crash echo' WHERE creator_account_id=? AND message_id='c1'",
                   (ACCOUNT,))
    rows, pending = report_rows(x), dirty(x)

    def broken(*args):
        raise RuntimeError('crash')

    # Inside derivation nothing is written.
    with monkeypatch.context() as patch:
        patch.setattr(ReportMaintenance, '_derive', broken)
        with pytest.raises(RuntimeError):
            x.maintenance.run(ACCOUNT)
    assert report_rows(x) == rows and dirty(x) == pending

    # After the report write and before the acknowledgement, the same scopes apply again.
    with monkeypatch.context() as patch:
        patch.setattr(ReportMaintenance, '_acknowledge', broken)
        with pytest.raises(RuntimeError):
            x.maintenance.run(ACCOUNT)
    first = report_rows(x)
    assert dirty(x) == pending and first[2]['publication_revision'] == rows[2]['publication_revision'] + 1
    assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    second = report_rows(x)
    assert second[:2] == first[:2] and second[2]['publication_id'] != first[2]['publication_id']
    assert not dirty(x)

    # A write between the capture and the acknowledgement survives the acknowledgement.
    with x.repository.database.transaction() as db:
        db.execute("UPDATE account_messages SET text='again echo' WHERE creator_account_id=? AND message_id='c1'",
                   (ACCOUNT,))
    original = ReportMaintenance._apply

    def concurrent(self, *args):
        with x.repository.database.transaction() as db:
            for message in ('c1', 'd1'):
                db.execute("UPDATE account_messages SET text='late echo' WHERE creator_account_id=? AND message_id=?",
                           (ACCOUNT, message))
        return original(self, *args)
    with monkeypatch.context() as patch:
        patch.setattr(ReportMaintenance, '_apply', concurrent)
        assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    # The captured scope was written again, so its acknowledgement does not match.
    assert [row[:2] for row in dirty(x)] == [('message', 'c1'), ('message', 'd1')]
    with x.repository.database.read() as db:
        applied, change = db.execute('SELECT findings_applied_revision,change_revision FROM analytics_change_heads '
                                     'WHERE creator_account_id=?', (ACCOUNT,)).fetchone()
    assert applied < change
    assert differences(maintained(x, x.now.timestamp()), oracle(x, x.now.timestamp())) == []


def test_selection_removal_and_return_reconstruct(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    with x.repository.database.transaction() as db:
        db.execute("UPDATE findings_selections SET state='removed',enrollment_id=NULL,profile_sha256=NULL,"
                   "selection_version=selection_version+1 WHERE creator_account_id=?", (ACCOUNT,))
    assert x.maintenance.run(ACCOUNT).reconstructed
    assert read_report_of(x) == {'availability': 'unavailable', 'reason': 'not_prepared'}
    assert oracle(x, x.cut) == read_report_of(x)
    assert not report_rows(x)[0]
    with x.repository.database.transaction() as db:
        db.execute("UPDATE findings_selections SET state='selected',enrollment_id=?,profile_sha256=?,"
                   "selection_version=selection_version+1 WHERE creator_account_id=?",
                   (x.enrollment.enrollment_id, x.profile.identity_digest(), ACCOUNT))
    assert x.maintenance.run(ACCOUNT).reconstructed
    assert differences(read_report_of(x), oracle(x, x.cut)) == []


def test_partial_pages_apply_revisions_only_when_complete(env):
    x = env()
    drain(x)
    maintained(x, x.now.timestamp())
    x.maintenance.page = 2
    with x.repository.database.transaction() as db:
        for message in ('a1', 'b1', 'c1', 'd1', 'b5'):
            db.execute("UPDATE account_messages SET content_hash=? WHERE creator_account_id=? AND message_id=?",
                       ('paged-' + message, ACCOUNT, message))
    outcomes = []
    while True:
        result = x.maintenance.run(ACCOUNT)
        outcomes.append((result.complete, result.scopes))
        state = report_rows(x)[2]
        if not result.more:
            break
        assert state['complete'] == 0
    assert outcomes == [(False, 2), (False, 2), (True, 1)]
    assert state['complete'] == 1 and not dirty(x)
    with x.repository.database.read() as db:
        change, safety = db.execute('SELECT change_revision,safety_revision FROM analytics_change_heads '
                                    'WHERE creator_account_id=?', (ACCOUNT,)).fetchone()
    assert (state['applied_change_revision'], state['applied_safety_revision']) == (change, safety)
    assert differences(read_report_of(x), oracle(x, x.cut)) == []


def test_a_pending_account_scope_is_applied_before_older_pages(env):
    x = env()
    drain(x)
    before = maintained(x, x.now.timestamp())
    x.maintenance.page = 2
    with x.repository.database.transaction() as db:
        for message in ('a1', 'b1', 'c1'):
            db.execute("UPDATE account_messages SET content_hash=? WHERE creator_account_id=? AND message_id=?",
                       ('older-' + message, ACCOUNT, message))
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'account','*',1,0)", (ACCOUNT,))
    assert [row[0] for row in dirty(x)] == ['account', 'message', 'message', 'message']
    result = x.maintenance.run(ACCOUNT)
    assert result.reconstructed and result.complete and not dirty(x)
    report = read_report_of(x)
    assert differences(report, oracle(x, x.cut)) == []
    assert report['coverage']['pending_messages'] == before['coverage']['pending_messages'] + 3


# The scheduler side.

def test_newer_removed_selection_hides_older_selected_enrollment(env):
    x = env()
    drain(x)
    with x.repository.database.transaction() as db:
        assert ReportMaintenance._pair(db)[2] is None
        db.execute("INSERT INTO findings_selections SELECT 'other-installation',?,max(selection_version)+1,"
                   "'removed',NULL,NULL,NULL,NULL FROM findings_selections WHERE creator_account_id=?", (ACCOUNT, ACCOUNT))
    expected = {'availability': 'unavailable', 'reason': 'not_prepared'}
    assert oracle(x, x.cut) == expected
    assert maintained(x, x.cut) == expected


def test_selected_enrollment_without_capsule_records_one_unavailable_apply(env):
    x = env()
    with x.repository.database.transaction() as db:
        version = db.execute('SELECT selection_version FROM findings_selections WHERE creator_account_id=? '
                             'AND installation_id=?', (ACCOUNT, x.installation)).fetchone()[0]
        db.execute('DROP TRIGGER text_analysis_capsule_retained')
        db.execute('DELETE FROM text_analysis_enrollment_capsules')
    result = x.maintenance.run(ACCOUNT)
    assert result.outcome == 'applied'
    state = report_rows(x)[2]
    assert state['selection_state'] == 'selected' and state['selection_version'] == version
    assert state['availability'] == 'unavailable' and state['unavailable_reason'] == 'selection_capsule_missing'
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'


@pytest.mark.parametrize('state', ['paused', 'retired'])
def test_retaining_a_saved_report_is_independent_of_execution(env, state):
    x = env()
    drain(x)
    before = maintained(x, x.cut)
    assert before['availability'] == 'available' and before['rows']
    count = len(x.adapter.requests)
    with x.repository.database.transaction() as db:
        x.jobs.set_enrollment_mode_in(db, x.enrollment.enrollment_id, state, policy=x.policy)
    assert maintained(x, x.cut) == before == oracle(x, x.cut)
    assert len(x.adapter.requests) == count
