"""Report reconstruction, dependency coverage and comparison with an independent reader."""
import hashlib
import json
import re
import shutil
from collections import Counter
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import current_thread
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.analytics.database import REPORT_WRITE_CACHE_KIB
from app.analytics.factory import create_analytics_stores
from app.analytics.nlp_canonical_execution import CanonicalFindingsExecution
from app.analytics.nlp_contribution_sources import ContributionSourceGuard
from app.analytics.nlp_processing import FindingsRunner
from app.persistence.retention import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.nlp_report_maintenance import (
    CONTRACT, COVERAGE, ReportMaintenance, TRACKING_SHA256, tracking_digest,
)
from app.analytics.opaque_refs import account_ref
from app.analytics.query_execution import QuestionLimitExceeded
from app.models.knowledge_contributions import ContributionManifest, record_digest
from app.models.text_analysis_jobs import EnrollmentIntent, ExecutionParameters
from app.nlp import v2
from app.nlp.profiles import AnalysisProfile, Descriptor, artifact_closure_digest, canonical_bytes, read_profile
from app.persistence import sqlite_api
from app.persistence.committed_results import ResultReader
from app.persistence.contributions import ContributionRepository
from app.persistence.database import CanonicalSQLite
from app.persistence.private_files import apply_private_file_security
from app.persistence.retention import CreatorVaultRetention
from app.persistence.text_analysis_authority import FixtureTextAnalysisLifecycle
from app.persistence.text_analysis_jobs import TextAnalysisJobStore
from app.security.runtime_policy import AuthContext
from app.security.text_analysis_policy import encode_run_context
from tests import report_oracle
from tests.continuous_analytics_fixture import ACCOUNT, content_identity, advance, cleanup, make_fixture
from tests.test_history_kind_adoption import synthetic_kind
from tests.test_knowledge_contributions import data as contribution_data
from tests.test_knowledge_contributions import historical_insert, insert_compact_row, write_legacy_fixture
from tests.test_nlp_processing_publication import ConformanceAdapter, FixtureDependencies, failed_response
from tests.test_text_analysis_execution_authority import basis as authority_basis, make_authority_basis

from tests.wait_support import TEST_WAIT_SECONDS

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


def build(path, basis, messages=MESSAGES, *, profile=None, fixture=None, presentation=None,
          select_queue=True, legacy=False, schema=()):
    # Whole seconds keep window and expiry boundaries exact.
    now = fixture.clock.now if fixture else datetime.now(timezone.utc).replace(microsecond=0)
    f = fixture or make_fixture(path, conversations=0, messages=0, now=now, schema=schema)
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
    if legacy:
        def seed_legacy(db, token, *, policy, return_capture=False):
            return write_legacy_fixture(db, repository, token, policy, return_capture=return_capture)

        repository.commit_in = seed_legacy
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
    runner = FindingsRunner(f.source, f.stores.projections.database, authorize=lambda account: None,
        dependencies=FixtureDependencies(adapter), clock=lambda: f.clock.now,
        lease_clock=lambda: f.clock.now.timestamp(), canonical_execution=owner)
    if legacy:
        def historical_operation(database, *, write=False, immediate=True):
            return database.transaction(immediate=immediate) if write else database.read()

        runner._processing_connections = lambda: nullcontext(
            SimpleNamespace(thread=current_thread(), operation=historical_operation))
    if select_queue:
        runner.findings.select(ACCOUNT, profile)
    else:
        assert json.loads(runner.findings.state(ACCOUNT)['profile_json']) == json.loads(canonical_bytes(profile))
    x = SimpleNamespace(f=f, policy=policy, repository=repository, jobs=jobs, enrollment=enrollment,
                        runner=runner, adapter=adapter, profile=profile, now=now, cut=now.timestamp(),
                        installation=context.installation_id)
    x.maintenance = ReportMaintenance(repository.database, f.stores.projections, clock=lambda: x.cut)
    return x


def _limit_fixture_records(monkeypatch):
    original = v2.encode_record

    def encode(record, **kwargs):
        if any(task.result.text_sha256 == LIMITED for task in record.tasks):
            raise ValueError('limit')
        return original(record, **kwargs)

    monkeypatch.setattr(v2, 'encode_record', encode)


@pytest.fixture
def env(tmp_path, authority_basis, analytics_schema, monkeypatch):
    _limit_fixture_records(monkeypatch)
    made = []

    def make(**kwargs):
        made.append(build(tmp_path / f'env{len(made)}', authority_basis, schema=analytics_schema, **kwargs))
        return made[-1]
    yield make
    for x in made:
        cleanup(x.f)


def drain(x):
    while x.runner.process_batch(ACCOUNT):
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
    state = connection.execute('SELECT availability,unavailable_reason,complete FROM nlp_report_state '
                               'WHERE account_ref=?', (ref,)).fetchone()
    if state is None or state[0] != 'available':
        return {'availability': 'unavailable', 'reason': None if state is None else state[1]}
    counts, eligible, low, high = dict.fromkeys(COVERAGE, 0), 0, None, None
    unrepresentable = 0
    for coverage, count, first, last, skipped in connection.execute(
            'SELECT coverage,count(*),min(sent_at),max(sent_at),sum(unrepresentable) FROM nlp_report_sources '
            'WHERE account_ref=? AND participant=1 AND coverage IS NOT NULL GROUP BY coverage', (ref,)):
        counts[coverage] = count
        eligible += count
        low = first if low is None else min(low, first)
        high = last if high is None else max(high, last)
        unrepresentable += skipped
    events = {}
    for key, source, start, end, assessment, exact, speaker in connection.execute(
            'SELECT u.key,s.source_ref,f.span_start,f.span_end,s.coverage,f.literal_key,f.speaker_ref '
            'FROM nlp_report_findings f JOIN nlp_report_sources s USING(account_ref,message_id) '
            'JOIN nlp_subjects u ON u.id=f.subject_id '
            'WHERE f.account_ref=? AND f.participant=1 ORDER BY f.sent_at DESC,f.message_id,f.span_start,f.span_end',
            (ref,)):
        events.setdefault(key, {}).setdefault((source, start, end), (assessment, exact, speaker))
    rows, evidence = [], []
    for key, group in events.items():
        senders = len({entry[2] for entry in group.values()})
        if senders >= 2:
            rows.append((key, next(iter(group.values()))[1], senders, len({event[0] for event in group}), len(group)))
    rows.sort(key=lambda row: (-row[2], -row[3], row[0]))
    for key, *_ in rows:
        evidence.extend((key, entry[0], *event) for event, entry in events[key].items())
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
            'SELECT message_id,payload FROM knowledge_results')}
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
        with x.f.stores.projections.database.read() as db:
            assert {row[0]: tuple(row)[1:] for row in db.execute(
                'SELECT message_id,direction,participant,coverage,topic_coverage FROM nlp_report_sources')} == states
            actual = [tuple(row) for row in db.execute(
                'SELECT message_id,task,category_id,span_start,span_end,literal_key,reason,subject_id IS NOT NULL AND participant=1 '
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
        records = [v2.read_record(row[0], profile=x.profile) for row in db.execute('SELECT payload FROM knowledge_results')]
    budget = QuestionBudget(QuestionLimits())
    pins = dict(request_version='analytics-findings-request.v1', expected_publication_id=uuid4().hex)
    with x.f.stores.projections.database.read_snapshot() as db:
        state = db.execute('SELECT * FROM nlp_report_state').fetchone()
        subjects = dict(db.execute('SELECT key,id FROM nlp_subjects WHERE account_ref=?', (ref,)))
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
                    subject = subjects[normalization.subject_key(key)]
                    expected.append((source, subject, category, start, end))
        expected.sort()
        assert skipped and expected and topics
        for category in (None, dict(task='message_topics', category_id='topic.synthetic')):
            request = LiteralFindingsRequest(**pins, category_filter=category, row_limit=100, evidence_limit=100)
            result = literals.aggregate_literals(db, state, x.profile, labels, request, budget)
            wanted = [r for r in expected if not category or r[0] in topic_sources]
            assert [(r['source_ref'], r['subject_id'], r['category_id'], r['span_start'], r['span_end'])
                    for r in result['evidence']] == wanted
            assert result['evidence_total'] == len(wanted)
            assert result['normalization_coverage']['mapped_occurrences'] == len(expected)
            assert result['normalization_coverage']['unrepresentable_occurrences'] == len(skipped)
            for row in result['row_page']['items']:
                selected = [r for r in wanted if (r[1], r[2]) == (row['subject_id'], row['category_id'])]
                assert row['occurrences'] == len(selected)
                assert row['supporting_messages'] == len({r[0] for r in selected})
            assert result['row_page']['total'] == len({(r[1], r[2]) for r in wanted})

        ordered = sorted(result['row_page']['items'], key=lambda row: (
            -row['supporting_conversations'], -row['supporting_messages'], -row['occurrences'], row['subject_id'], row['category_id']))
        assert ordered == result['row_page']['items']
        subject = ordered[0]['subject_id']
        label = ordered[0]['category_id']
        request = LiteralFindingsRequest(**pins, row_limit=1, row_offset=1, evidence_limit=1, subject_id=subject, category_id=label,
                                         expected_normalization_sha256='sha256:' + nlp_literals.POLICY.sha256)
        page = literals.aggregate_literals(db, state, x.profile, labels, request, budget)
        assert page['row_page']['total'] == len({(r[1], r[2]) for r in expected})
        assert page['evidence_total'] == sum((r[1], r[2]) == (subject, label) for r in expected)
        assert len(page['evidence']) == 1 and page['evidence'][0]['subject_id'] == subject
        from app.analytics.errors import InvalidAnalyticsRequest
        for changes in (dict(subject_id=999_999), dict(evidence_offset=1000), dict(row_offset=1000)):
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
        for subject, label in {(r[1], r[2]) for r in expected}:
            result = observe(dict(kind='literal', subject_id=subject, category_id=label))
            selected = [r for r in expected if (r[1], r[2]) == (subject, label)]
            assert [(r['source_ref'], r['subject_id'], r['category_id'], r['span_start'], r['span_end'])
                    for r in result['evidence']] == selected
            assert result['support']['occurrences'] == len(selected)
            assert result['focus_coverage']['mapped_occurrences'] == sum(r[2] == selected[0][2] for r in expected)
        assert literals.literal_unavailable(db, ref) is None


def test_subject_groups_are_shared_across_categories_and_ids_are_not_reused(env):
    x = env()
    drain(x)
    assert x.maintenance.run(ACCOUNT).complete

    def keys():
        with x.f.stores.projections.database.read() as db:
            return dict(db.execute('SELECT key,id FROM nlp_subjects'))

    before = keys()
    assert before
    with x.f.stores.projections.database.read() as db:
        assert db.execute("SELECT count(DISTINCT subject_id) FROM nlp_report_findings "
                          "WHERE literal_key='echo'").fetchone()[0] == 1
    with x.repository.database.transaction() as db:
        db.execute("INSERT INTO analytics_change_requests VALUES(?,'account','*',1,0)", (ACCOUNT,))
    assert x.maintenance.run(ACCOUNT).reconstructed
    rebuilt = keys()
    assert rebuilt.keys() == before.keys()
    assert min(rebuilt.values()) > max(before.values())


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
        records = {key: v2.read_record(raw, profile=x.profile) for key, raw in db.execute(
            'SELECT message_id,payload FROM knowledge_results')}
        for chat, key, _, _, _, direction, system in MESSAGES:
            if system:
                continue
            message = read_transaction_evidence(db, ACCOUNT, dict(conversation_id=chat, message_id=key), budget, now=x.now)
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
    with x.f.stores.projections.database.read_snapshot() as db:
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


def test_ranked_pages_match_independent_population_and_spans(env):
    from app.analytics import nlp_report_read as read
    from app.analytics.errors import InvalidAnalyticsRequest

    x = env()
    drain(x)
    cut = x.now.timestamp()
    maintained(x, cut)
    expected = oracle(x, cut)
    ref = account_ref(ACCOUNT)
    with x.f.stores.projections.database.read_snapshot() as db:
        state = db.execute('SELECT * FROM nlp_report_state WHERE account_ref=?', (ref,)).fetchone()
        coverage, effective = read._coverage(db, ref, state)
        assert coverage == expected['coverage']
        assert (effective.start.timestamp(), effective.end.timestamp()) == expected['effective']
        keys = dict(db.execute('SELECT id,key FROM nlp_subjects'))
        for subject in (None, *(i for i, key in keys.items() if any(r[0] == key for r in expected['rows']))):
            request = _subject_page_request(subject_id=subject, row_limit=1, evidence_limit=1)
            rows, hits = [], []
            wanted = [r for r in expected['evidence'] if subject is None or r[0] == keys[subject]]
            rank_done = evidence_done = False
            while not (rank_done and evidence_done):
                ranking, evidence = read._read_pages(db, ref, request)
                assert ranking['total'] == len(expected['rows']) and evidence['total'] == len(wanted)
                if not rank_done:
                    rows.extend(ranking['items'])
                    rank_done = not ranking['has_more']
                if not evidence_done:
                    hits.extend(evidence['items'])
                    evidence_done = not evidence['has_more']
                request.row_cursor, request.evidence_cursor = ranking['next_cursor'], evidence['next_cursor']
            assert [(keys[r['subject_id']], r['literal_key'], r['supporting_senders'],
                     r['supporting_messages'], r['occurrences']) for r in rows] == expected['rows']
            assert [(keys[r['subject_id']], r['assessment'], r['source_ref'], r['span_start'], r['span_end'])
                    for r in hits] == wanted
        with pytest.raises(InvalidAnalyticsRequest):
            read._read_pages(db, ref, _subject_page_request(subject_id=999_999))


def test_report_store_wait_is_bounded_and_cannot_start_recovery(env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from app.analytics.errors import ProjectionStorageUnavailable
    from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore

    x = env()
    owner = LazySQLiteAnalyticsProjectionStore(x.f.stores.projections.path, contributions=x.f.stores.contributions)
    monkeypatch.setattr(owner, '_open_checked_store', lambda: pytest.fail('read opened an unprepared store'))

    def borrow():
        with owner.report_read_snapshot():
            pytest.fail('borrowed unprepared store')

    with pytest.raises(ProjectionStorageUnavailable):
        borrow()
    # Report reads do not wait for a maintenance lease, even during startup.
    with ThreadPoolExecutor(max_workers=1) as pool, owner._lock:
        with pytest.raises(ProjectionStorageUnavailable):
            pool.submit(borrow).result(timeout=TEST_WAIT_SECONDS)
    assert not owner.recovery_count
    owner.close()


def test_read_before_startup_preserves_store_and_findings_publication(env, monkeypatch):
    from app.analytics.errors import ProjectionStorageUnavailable
    from app.analytics.message_analysis.read import MessageAnalysisUnavailable
    from app.persistence.private_files import private_file_identity

    x = env()
    drain(x)
    maintained(x, x.cut)
    _, findings, state = report_rows(x)
    assert findings and state['publication_id']
    x.f.follow()
    original = x.f.rows.read(ACCOUNT, lambda state: state.creator_metrics)
    path = x.f.stores.projections.path
    x.f.stores.projections.close()
    identity = private_file_identity(path, repair_permissions=False)
    x.f.stores = create_analytics_stores(projections_path=path, canonical_database=x.repository.database,
                                         lazy=True, retention_clock=lambda: x.f.clock.now)
    store = x.f.rows.projections = x.f.stores.projections
    with pytest.raises(MessageAnalysisUnavailable, match="opening"):
        x.f.rows.read(ACCOUNT, lambda state: state.creator_metrics)
    with pytest.raises(ProjectionStorageUnavailable), store.report_read_snapshot():
        pytest.fail("unvalidated report")
    assert not store.recovery_count
    store.ensure_ready()
    assert x.f.rows.read(ACCOUNT, lambda state: state.creator_metrics) == original
    x.maintenance = ReportMaintenance(x.repository.database, store, clock=lambda: x.cut)
    maintained(x, x.cut)
    _, current_findings, current_state = report_rows(x)
    assert not list(path.parent.glob(f'.{path.name}.*.quarantine'))
    assert private_file_identity(path, repair_permissions=False) == identity
    assert current_state['publication_id'] == state['publication_id']
    assert current_findings == findings
    assert store.recovery_count == 1


def _reader(x, tmp_path, monkeypatch, *, authentication=None):
    from app.analytics import runtime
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
    monkeypatch.setattr(runtime, '_auth_store', lambda _: identity.auth)
    resources = SimpleNamespace(source=x.f.source, rows=x.f.rows, report_clock=lambda: x.f.clock.now)

    def publication(interrupt=lambda: None, *, policy=identity.policy):
        def query(db, state, selected):
            assert db.in_transaction and state['account_ref'] == account_ref(ACCOUNT)
            assert selected.profile == x.profile
            interrupt()
            assert db.execute('SELECT publication_id FROM nlp_report_state WHERE account_ref=?',
                              (account_ref(ACCOUNT),)).fetchone()[0] == state['publication_id']
            return state['publication_id']
        return read(resources, policy, QuestionBudget(QuestionLimits(wall_clock_ms=10000)), query)

    return publication, identity


def test_report_reads_committed_cut_while_maintenance_owns_store(env, tmp_path, monkeypatch):
    from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore

    x = env()
    maintained(x, x.cut)
    owner = LazySQLiteAnalyticsProjectionStore(
        x.f.stores.projections.path, contributions=x.f.stores.contributions,
    )
    owner.ensure_ready()
    monkeypatch.setattr(x.f.rows, 'projections', owner)
    publication, _ = _reader(x, tmp_path, monkeypatch)
    first = publication()

    class HeldLock:
        def acquire(self, **kwargs):
            pytest.fail('published report read tried to acquire the lifecycle lock')

    try:
        with owner.lifecycle_store() as store, store.transaction() as writer:
            writer.execute('UPDATE nlp_report_state SET complete=0 WHERE account_ref=?', (account_ref(ACCOUNT),))
            with monkeypatch.context() as held:
                held.setattr(owner, '_lock', HeldLock())
                assert publication() == first
            writer.rollback()
        assert publication() == first
    finally:
        owner.close()


def test_report_reads_one_cut_during_publication(env, tmp_path, monkeypatch):
    from app.analytics import nlp_report_read as read
    from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore

    x = env()
    maintained(x, x.cut)
    owner = LazySQLiteAnalyticsProjectionStore(
        x.f.stores.projections.path, contributions=x.f.stores.contributions,
    )
    owner.ensure_ready()
    monkeypatch.setattr(x.f.rows, 'projections', owner)
    publication, _ = _reader(x, tmp_path, monkeypatch)
    database = owner.database
    previous = publication()
    next_id = uuid4().hex
    report_state = read._report_state

    def publish(db, ref, canonical, now, **scope):
        result = report_state(db, ref, canonical, now, **scope)
        with database.transaction() as writer:
            writer.execute('UPDATE nlp_report_state SET publication_id=? WHERE account_ref=?', (next_id, ref))
        return result

    try:
        with monkeypatch.context() as concurrent:
            concurrent.setattr(read, '_report_state', publish)
            with pytest.raises(read.ReportReadUnavailable):
                publication()
        assert publication() == next_id != previous
    finally:
        owner.close()


@pytest.mark.parametrize('field', ['store_id', 'user_version'])
def test_report_refuses_live_identity_change_after_snapshot(env, tmp_path, monkeypatch, field):
    from app.analytics.nlp_report_read import ReportReadUnavailable
    from app.analytics.resilient_projection_store import LazySQLiteAnalyticsProjectionStore

    x = env()
    maintained(x, x.cut)
    owner = LazySQLiteAnalyticsProjectionStore(
        x.f.stores.projections.path, contributions=x.f.stores.contributions,
    )
    owner.ensure_ready()
    monkeypatch.setattr(x.f.rows, 'projections', owner)
    publication, _ = _reader(x, tmp_path, monkeypatch)
    database = owner.database

    def change_identity():
        with database.transaction() as writer:
            if field == 'store_id':
                writer.execute('UPDATE projection_store_identity SET store_id=?', (uuid4().hex,))
            else:
                version = writer.execute('PRAGMA user_version').fetchone()[0]
                writer.execute(f'PRAGMA user_version={version + 1}')

    try:
        assert publication()
        with pytest.raises(ReportReadUnavailable):
            publication(change_identity)
    finally:
        owner.close()


def test_deletion_during_report_read_refuses_prior_cut(env, tmp_path, monkeypatch):
    from app.analytics.nlp_report_read import ReportReadUnavailable
    from app.persistence.retention import CreatorVaultRetention

    x = env()
    drain(x)
    maintained(x, x.cut)
    publication, _ = _reader(x, tmp_path, monkeypatch)
    assert publication()
    message_id = MESSAGES[0][1]
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)

    with pytest.raises(ReportReadUnavailable) as error:
        publication(lambda: retention.delete_message(ACCOUNT, message_id))
    assert error.value.code == 'report_canonical_changed'
    with pytest.raises(ReportReadUnavailable):
        publication()


@contextmanager
def report_session(fixture, adapter, tmp_path, monkeypatch, *, presentation=None):
    """Use a real enrollment, selected profile and independent authenticated read session."""
    from app.analytics.query_runtime import QuestionResources

    x = build(tmp_path, make_authority_basis(tmp_path), fixture=fixture, profile=adapter.profile,
              presentation=presentation)
    x.runner.dependencies.adapter = x.adapter = adapter
    _, identity = _reader(x, tmp_path, monkeypatch)
    x.read_identity = identity
    x.read_policy = identity.policy
    x.resources = QuestionResources(fixture.source, fixture.rows, clock=lambda: fixture.clock.now)
    try:
        yield x
    finally:
        x.resources.close()
        assert x.resources.wait_closed()


@pytest.mark.parametrize("event", ["delete", "expire"])
def test_pinned_findings_recheck_original_cut(env, tmp_path, monkeypatch, event):
    from app.analytics.nlp_report_read import ReportReadUnavailable
    from app.persistence.retention import CreatorVaultRetention

    x = env()
    drain(x)
    maintained(x, x.cut)
    publication, _ = _reader(x, tmp_path, monkeypatch)
    first = publication()

    def replace():
        with x.f.stores.projections.database.transaction() as writer:
            writer.execute("UPDATE nlp_report_state SET publication_id=?,earliest_expiry=NULL",
                           (uuid4().hex,))
        if event == "delete":
            retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
            retention.delete_message(ACCOUNT, MESSAGES[0][1])
        else:
            x.f.clock.now += timedelta(seconds=2)

    with x.f.stores.projections.database.transaction() as writer:
        writer.execute("UPDATE nlp_report_state SET earliest_expiry=? WHERE publication_id=?",
                       (x.f.clock.now.timestamp() + 1, first))
    with pytest.raises(ReportReadUnavailable) as caught:
        publication(replace)
    assert caught.value.code == ("report_expired" if event == "expire" else "report_canonical_changed")


def test_serving_overlaps_ordinary_arrival_and_edit_but_refuses_reselection(env, tmp_path, monkeypatch):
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
    assert publication(edit) == publication() == first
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
        with x.f.stores.projections.database.transaction() as db:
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
    with x.f.stores.projections.database.transaction() as db:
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


def test_archive_decision_repairs_a_previously_idle_publication(env, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention

    monkeypatch.setenv('OFCA_CREATOR_VAULT_INDEFINITE_GATE', 'closed')
    x = env(messages=(('chat-a', 'recent', 'fan-1', 'echo', 1, 'inbound', False),))
    archive = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    archive.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='one-year')
    drain(x)
    assert x.maintenance.run(ACCOUNT).sources == 1
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'
    archive.set_policy(ACCOUNT, 'finite', finite_horizon_days=366, creator_action_ref='extra-day')
    from app.analytics.source_tokens import check_published_cut
    for legacy in (False, True):
        if legacy:
            with x.f.stores.projections.database.transaction() as db:
                db.execute("UPDATE nlp_report_state SET source_cut=json_set(source_cut,'$[0]','legacy')")
        assert x.maintenance.run(ACCOUNT).outcome in ('applied', 'idle')
        assert x.maintenance.run(ACCOUNT).outcome == 'idle'
        state = report_rows(x)[2]
        with x.repository.database.read() as db:
            check_published_cut(db, ACCOUNT, state['source_revision'], json.loads(state['source_cut']))
        assert len(report_rows(x)[0]) == 1


def test_gate_rollback_repairs_other_chats_even_with_pending_messages(env, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention

    monkeypatch.setenv('OFCA_CREATOR_VAULT_INDEFINITE_GATE', 'open')
    x = env(messages=())
    archive = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    archive.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='year')
    with x.repository.database.transaction() as db:
        _insert_message(db, x.now, 0, 'chat-a', 'older', 'fan-1', 'echo', 120, 'inbound', False)
        advance(db)
    drain(x)
    assert x.maintenance.run(ACCOUNT).sources == 1
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'

    monkeypatch.setenv('OFCA_CREATOR_VAULT_INDEFINITE_GATE', 'closed')
    with x.repository.database.transaction() as db:
        _insert_message(db, x.now, 1, 'chat-b', 'recent', 'fan-2', 'echo', 2, 'inbound', False)
        advance(db)
    drain(x)
    assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    assert x.maintenance.run(ACCOUNT).outcome == 'idle'
    assert {row[1] for row in report_rows(x)[0]} == {'recent'}


def test_shortening_during_reconstruction_rolls_back_the_previous_policy(env, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention

    monkeypatch.setenv('OFCA_CREATOR_VAULT_INDEFINITE_GATE', 'open')
    x = env(messages=())
    archive = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now)
    archive.set_policy(ACCOUNT, 'finite', finite_horizon_days=365, creator_action_ref='one-year')
    with x.repository.database.transaction() as db:
        _insert_message(db, x.now, 0, 'chat-a', 'soon-gone', 'fan-1', 'echo', 120, 'inbound', False)
        _insert_message(db, x.now, 1, 'chat-b', 'kept', 'fan-2', 'echo', 8, 'inbound', False)
        advance(db)
    drain(x)
    derive = x.maintenance._derive_rows

    def shorten(*args, **kwargs):
        sources, findings = derive(*args, **kwargs)
        assert len(sources) == 2 and all(row[7] == 'record' for row in sources)
        archive.set_policy(ACCOUNT, 'finite', finite_horizon_days=90, creator_action_ref='shorten')
        return sources, findings

    with monkeypatch.context() as patch:
        patch.setattr(x.maintenance, '_derive_rows', shorten)
        assert x.maintenance.run(ACCOUNT).reason == 'report_state_changed'
    with x.f.stores.projections.database.read() as db:
        assert not db.execute('SELECT 1 FROM nlp_report_sources').fetchone()
    assert x.maintenance.run(ACCOUNT).sources == 1
    assert [row[1] for row in report_rows(x)[0]] == ['kept']
    archive.exclude_analysis(ACCOUNT, 'kept')
    drain(x)
    assert x.maintenance.run(ACCOUNT).sources == 0
    assert not report_rows(x)[0]
    with x.repository.database.read() as db:
        assert db.execute("SELECT 1 FROM account_messages WHERE message_id='kept' AND is_deleted=0").fetchone()
        assert not db.execute('SELECT 1 FROM knowledge_results').fetchone()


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
        expiry = db.execute("SELECT k.source_valid_until FROM knowledge_seals AS k JOIN knowledge_results AS r "
                            "USING(job_id) WHERE r.message_id='a3'").fetchone()[0]
    assert report_rows(x)[2]['earliest_expiry'] == expiry


def test_new_import_after_a_barrier_leaves_the_deleted_message_out(env):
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
    retention.import_message(ACCOUNT, action_ref='import',
        conversation={'chat_id': 'chat-a', 'platform_user_id': 'fan-1'},
        message={'message_id': 'new', 'chat_id': 'chat-a', 'sender_platform_user_id': 'fan-1',
                 'text': MESSAGES[0][3], 'sent_at': sent_at(x, 'a1').isoformat(), 'direction': 'inbound'})
    assert ('message', 'new') in {row[:2] for row in dirty(x)}
    cut = x.f.clock.now.timestamp()
    report = maintained(x, cut)
    states = {row[1]: row[7] for row in report_rows(x)[0]}
    assert 'a1' not in states and states['new'] == 'pending'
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
        _barrier('conversation', 'chat-b', x.now.isoformat())(db)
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
        _barrier('account', '*', x.now.isoformat())(db)
    report = maintained(x, x.now.timestamp())
    assert report_rows(x)[:2] == ([], [])
    assert differences(report, oracle(x, x.now.timestamp())) == []


def test_report_keeps_later_ordinary_results_across_historical_deletions(env):
    x = env(messages=())
    cutoff = x.now - timedelta(days=1)
    expected = set()
    with x.repository.database.transaction() as db:
        for chat in ('chat-a', 'chat-b', 'chat-d'):
            for delay in (0, 1):
                message = f'{chat}-{delay}'
                expected.add(message)
                _insert_message(db, cutoff + timedelta(microseconds=delay), 0, chat, message,
                                CHATS[chat], 'echo', 0, 'inbound', False)
        advance(db)
    drain(x)

    def check():
        report = maintained(x, x.now.timestamp())
        assert {row[1]: row[7:9] for row in report_rows(x)[0]} == dict.fromkeys(expected, ('record', 'complete'))
        assert differences(report, oracle(x, x.now.timestamp())) == []

    check()
    decision = cutoff.astimezone(timezone(timedelta(hours=2))).isoformat()
    for kind, key, erased in (
        ('conversation', 'chat-b', 'chat-b-0'),
        ('participant', 'fan-1', 'chat-a-0'),
        ('account', '*', 'chat-d-0'),
        # A single-message deletion permanently excludes that ordinary identifier.
        ('message', 'chat-d-1', 'chat-d-1'),
    ):
        with x.repository.database.transaction() as db:
            _barrier(kind, key, decision)(db)
        expected.remove(erased)
        check()


# Tracked writes. Each is observed in a transaction that is rolled back.

class _Rollback(Exception):
    pass


def _scopes(db):
    return {(row[0], row[1], row[2]): (row[3], row[4]) for row in db.execute(
        "SELECT creator_account_id,scope_kind,scope_key,last_change_revision,change_flags "
        "FROM analytics_dirty_scopes WHERE consumer='findings'")}


def _safety(db):
    return {row[0]: row[1] for row in db.execute('SELECT creator_account_id,safety_revision FROM analytics_change_heads')}


def observe(transaction, write):
    seen = {}
    try:
        with transaction() as db:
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


def _barrier(kind, key, deleted_at):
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
        _barrier('participant', 'fan-9', x.now.isoformat())(db)
        _barrier('message', 'gone', '2000-01-01T00:00:00+00:00')(db)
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
    now = x.now.isoformat()

    def participant_barrier_with_old_mapping(db):
        db.execute("INSERT OR IGNORE INTO deletion_barriers(creator_account_id,scope_kind,scope_key,deletion_revision,"
                   "deleted_at,provenance) VALUES(?,'participant','fixture-reimport',2,?,'test')", (ACCOUNT, now))
        assert db.execute("SELECT deletion_revision FROM deletion_barriers WHERE creator_account_id=? "
                          "AND scope_kind='participant' AND scope_key='fixture-reimport'", (ACCOUNT,)).fetchone()[0] == 2
        assert db.execute("SELECT deletion_revision FROM participant_deletion_chat_scopes WHERE creator_account_id=? "
                          "AND participant_scope_key='fixture-reimport' AND chat_id='chat-reimport'", (ACCOUNT,)).fetchone()[0] == 1

    def insert_legacy(db):
        with historical_insert(db):
            db.execute('INSERT INTO knowledge_contributions VALUES(?,?,?,?,?,?,?)', seal)

    return {**WRITES,
        'message barrier': (_barrier('message', 'a1', now), {(M, 'a1')}, True),
        'conversation barrier': (_barrier('conversation', 'chat-b', now), {(C, 'chat-b')}, True),
        'participant barrier': (_barrier('participant', 'fan-1', now), {(C, 'chat-a'), (C, 'chat-c')}, True),
        'account barrier': (_barrier('account', '*', now), {(A, '*')}, True),
        'receipt state': (lambda db: db.execute("UPDATE text_analysis_intents SET state='running' WHERE job_id=?",
            (_job(db, 'a1'),)), {(M, 'a1')}, True),
        'terminal reason': (lambda db: db.execute("UPDATE text_analysis_intents SET terminal_reason='unsupported_input' "
            "WHERE job_id=?", (_job(db, 'c4', 'failed'),)), {(M, 'c4')}, False),
        'terminal gap removed': (lambda db: db.execute('DELETE FROM knowledge_jobs WHERE job_id=?',
            (_job(db, 'c4', 'failed'),)), {(M, 'c4')}, False),
        'seal': (insert_legacy,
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


@pytest.fixture(scope='module')
def tracking_seed(tmp_path_factory):
    root = tmp_path_factory.mktemp('report-tracking')
    with pytest.MonkeyPatch.context() as monkeypatch:
        _limit_fixture_records(monkeypatch)
        x = build(root / 'report', make_authority_basis(root), legacy=True)
        try:
            writes = _isolated_writes(x)
        finally:
            cleanup(x.f)
    path = x.repository.database.path
    assert x.repository.database.open_connection_count(path) == 0
    assert not path.with_name(path.name + '-wal').exists()
    return path, writes


@pytest.fixture
def tracking_case(tracking_seed, tmp_path):
    seed, writes = tracking_seed
    path = tmp_path / seed.name
    apply_private_file_security(shutil.copyfile(seed, path))
    return CanonicalSQLite(path), writes


def _tracking_differences(tracking_case, recursive, drop=None):
    database, writes = tracking_case
    with database.read() as connection:
        # Each control rolls back on the same connection in its own transaction.
        def transaction():
            return database._transaction(connection, immediate=True)

        return _compare_tracking_writes(transaction, writes, recursive, drop)


def _compare_tracking_writes(transaction, writes, recursive, drop):
    failures = []
    isolate_job = drop in ('analytics_change_jobs_delete', 'analytics_change_jobs_failed')
    for name, (write, scopes, safety) in writes.items():
        if isolate_job and name == 'receipt state':
            continue

        def isolated(db):
            assert not _scopes(db)
            db.execute(f'PRAGMA recursive_triggers={recursive}')
            if drop:
                db.execute(f'DROP TRIGGER {drop}')
                if isolate_job:
                    # Isolate the job trigger from the receipt update it normally causes.
                    db.execute('DROP TRIGGER analytics_change_receipt_state')
            write(db)
            assert db.execute("SELECT count(*) FROM analytics_change_heads h WHERE dirty_count<>("
                "SELECT count(*) FROM analytics_dirty_scopes s WHERE s.creator_account_id=h.creator_account_id "
                "AND s.consumer='findings')").fetchone()[0] == 0
        try:
            seen = observe(transaction, isolated)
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
def test_each_tracked_write_leaves_a_covering_scope_in_its_transaction(tracking_case, recursive):
    assert _tracking_differences(tracking_case, recursive) == []


# The consolidated migration creates the original 32 report input
# triggers, the queue consumer and the conflict and membership guards.
_TRACKING_TRIGGERS = tuple(
    f'analytics_change_{table}_{event}'
    for table in ('heads', 'chats', 'messages', 'barriers', 'tombstones', 'participant_scopes', 'selection')
    for event in ('insert', 'update', 'delete')
) + tuple('analytics_change_' + name for name in (
    'barriers_participant_insert', 'collapse', 'contributions_delete', 'contributions_insert',
    'enrollment_state', 'jobs_delete', 'jobs_failed', 'receipt_state', 'record', 'scope_added', 'scope_removed', 'terminal_reason',
))


@pytest.mark.parametrize('trigger', _TRACKING_TRIGGERS)
def test_each_tracking_trigger_has_an_isolated_write_control(tracking_case, trigger):
    failures = _tracking_differences(tracking_case, 0, drop=trigger)
    if trigger == 'analytics_change_barriers_participant_insert':
        assert {failure[0] for failure in failures} == {'participant barrier with an old mapping'}
    else:
        assert failures, trigger



def test_a_cascade_fires_the_child_trigger(env):
    x = env(legacy=True)
    drain(x)
    maintained(x, x.now.timestamp())
    seen = observe(x.repository.database.transaction, _many(lambda db: db.execute('DROP TRIGGER analytics_change_jobs_delete'),
                            lambda db: db.execute('DROP TRIGGER analytics_change_receipt_state'),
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


@pytest.mark.parametrize('representation', ('compact', 'legacy'))
def test_lost_report_store_is_reconstructed_without_inference(env, tmp_path, representation):
    x = env(legacy=representation == 'legacy')
    drain(x)
    before = maintained(x, x.now.timestamp())
    requests = len(x.adapter.requests)
    with x.repository.database.read() as db:
        compact_origins = db.execute('SELECT count(*) FROM knowledge_seals').fetchone()[0]
    assert bool(compact_origins) == (representation == 'compact')
    stores = create_analytics_stores(projections_path=tmp_path / 'replacement.sqlite3',
        canonical_database=x.repository.database,
        retention_clock=lambda: x.f.clock.now)
    try:
        replacement = ReportMaintenance(x.repository.database, stores.projections, clock=lambda: x.cut)
        assert replacement.accounts_with_work() == [ACCOUNT]
        statements = []
        with traced(x.repository.database, statements):
            result = replacement.run(ACCOUNT)
        assert result.reconstructed and result.complete and result.sources == 15
        with stores.projections.database.read() as db:
            assert read_report(db, ACCOUNT, x.cut) == before
        # Compact proof adds three catalog reads and up to seven indexed reads per origin.
        proof_reads = 3 + 7 * compact_origins if compact_origins else 0
        assert len(statements) <= 20 + proof_reads, len(statements)
        assert len(x.adapter.requests) == requests
        assert replacement.run(ACCOUNT).outcome == 'idle'
        # The first store is behind the canonical acknowledgement now and reconstructs on its next run.
        assert x.maintenance.accounts_with_work() == [ACCOUNT]
        assert x.maintenance.run(ACCOUNT).reconstructed
    finally:
        stores.projections.close()


def test_rows_of_another_contract_are_rebuilt(env):
    x = env()
    drain(x)
    before = maintained(x, x.now.timestamp())
    with x.f.stores.projections.database.transaction() as db:
        db.execute("UPDATE nlp_report_state SET contract='nlp-report.recurring-mentions.v0'")
    assert not dirty(x) and x.maintenance.accounts_with_work() == [ACCOUNT]
    assert x.maintenance.run(ACCOUNT).reconstructed
    assert read_report_of(x) == before and report_rows(x)[2]['contract'] == CONTRACT


@pytest.mark.parametrize("at_expiry", [False, True])
def test_paired_restore_keeps_saved_findings_until_expiry(env, tmp_path, at_expiry):
    from app.analytics.database import ProjectionsDatabase
    from app.persistence.backup import backup_canonical_database, backup_projections_database
    from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers

    x = env(messages=(MESSAGES[0], MESSAGES[4]))
    while x.runner.process_batch(ACCOUNT, maximum=1):
        pass
    before = maintained(x, x.cut)
    _, findings, state = report_rows(x)
    assert findings
    expiry = datetime.fromtimestamp(state['earliest_expiry'], timezone.utc)
    now = expiry if at_expiry else expiry - timedelta(seconds=1)

    def kept(db):
        return [tuple(row) for row in db.execute(
            "SELECT r.message_id,r.payload FROM knowledge_results r JOIN knowledge_seals s USING(job_id) "
            "LEFT JOIN knowledge_retiring t USING(job_id) WHERE t.job_id IS NULL AND s.source_valid_until>? "
            "ORDER BY r.message_id", (now.timestamp(),))]

    with x.repository.database.read() as db:
        selection = tuple(db.execute("SELECT * FROM findings_selections").fetchone())
        records = kept(db)
        assert len(records) == (1 if at_expiry else 2)
    x.f.follow()
    canonical, analysis = tmp_path / 'canonical.backup', tmp_path / 'analysis.backup'
    backup_canonical_database(x.repository.database, canonical)
    publication = backup_projections_database(x.f.stores.projections.database, analysis)
    assert publication.high_water['positions'] and publication.high_water['reports']
    target = tmp_path / 'restored' / 'analytics.sqlite3'
    history = target.with_name('canonical.sqlite3')
    _, restored = restore_backup_pair_with_deletion_barriers(
        canonical, history, projections_backup=analysis, projections_destination=target, now=now,
    )
    with CanonicalSQLite(history).read() as db:
        assert tuple(db.execute("SELECT * FROM findings_selections").fetchone()) == selection
        assert kept(db) == records
    if at_expiry:
        assert restored is None and not target.exists()
        return
    assert restored == publication
    with ProjectionsDatabase(target).read() as db:
        assert read_report(db, ACCOUNT, x.cut) == before
        assert not db.execute("SELECT 1 FROM message_analysis").fetchone()
        assert not db.execute("SELECT 1 FROM message_analysis_sums").fetchone()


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
                if action == sqlite_api.SQLITE_READ and table:
                    columns = reads.setdefault(table, set())
                    if column:
                        columns.add(column)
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


def _tracked_columns(db, table, request='analytics_change_source_requests'):
    """The columns whose update fires a change trigger, from the migrated trigger definitions."""
    columns = [row[1] for row in db.execute(f'PRAGMA table_info({table})')]
    tracked = set()
    for sql, in db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name=? "
                           "AND name LIKE 'analytics\\_change\\_%' ESCAPE '\\'", (table,)):
        if f'INSERT INTO {request}' not in sql:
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
             'knowledge_attempts', 'knowledge_result_profiles', 'knowledge_results', 'knowledge_seals'}
IDENTITY = {'authoritative_pair', 'knowledge_store_identity', 'sqlite_master', 'sqlite_schema',
            'analytics_change_heads', 'analytics_dirty_scopes', 'analytics_change_limits', 'analytics_change_selection_order'}
# The archive decision and exclusions are fenced by the independently checked publication cut.
READ_GUARDS = {'knowledge_meter', 'knowledge_retiring', 'canonical_change_epochs', 'archive_policies',
               'analysis_exclusions'}
NO_INPUT = {
    'canonical_change_record', 'canonical_change_unpublished', 'canonical_revision_marks',
    'account_coverage_heads', 'analytics_insert_notes',
    'analytics_source_tokens', 'archive_membership', 'canonical_capacity',
    'capture_daily_counters', 'capture_report_receipts', 'command_result_receipts', 'command_results',
    'command_transitions', 'commands', 'committed_snapshots', 'config_documents',
    'config_installations', 'config_required', 'coverage_generations', 'coverage_members',
    'derived_deletion_acknowledgements', 'derived_deletion_work', 'entity_conflicts',
    'history_settings', 'inbox_coverage_counts', 'ingest_checkpoints', 'ingest_recovery', 'ingest_streams', 'knowledge_retired_intents',
    'knowledge_retirement_epochs', 'launcher_bootstrap_consumptions', 'launcher_session_handoffs',
    'live_ingest_state', 'managed_deletion_operations', 'message_catchup', 'message_check_chats',
    'message_observations',
    'message_checks', 'projection_activation_intents', 'projection_work', 'raw_ingest_events', 'raw_event_references',
    'schema_migrations', 'snapshot_chat_records', 'snapshot_chunks', 'snapshot_coverage_records',
    'snapshot_message_records', 'snapshot_uploads', 'sqlite_sequence',
    'stream_epochs', 'text_analysis_account_current',
    'text_analysis_client_intents', 'text_analysis_enrollment_commands',
    'text_analysis_preview_admissions', 'text_analysis_preview_capsules',
    'text_analysis_preview_outputs', 'text_analysis_preview_requests',
}
COVERAGE_TOKENS = {'account_coverage_heads', 'coverage_generations', 'coverage_members'}
# Read columns of tracked tables whose triggers fire on any update or on the row's own state.
COVERED_BY = {
    'knowledge_jobs': {'job_id', 'state', 'committed_at', 'spec', 'spec_sha256', 'profile',
                       'installation_id', 'creator_account_id', 'contribution_id', 'created_at'},
    'text_analysis_intents': {'job_id', 'enrollment_id', 'authority_kind', 'terminal_reason', 'slot_sha256',
                              'contribution_id', 'state', 'installation_id', 'creator_account_id', 'spec_sha256'},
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
    fresh = ReportMaintenance(x.repository.database, x.f.stores.projections, clock=lambda: x.cut)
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
        assert catalog == TRACKED | IMMUTABLE | (IDENTITY & catalog) | READ_GUARDS | NO_INPUT
        assert len(triggers) == 63 and tracking_digest(db) == TRACKING_SHA256
        _, receipt_columns = _tracked_columns(db, 'text_analysis_intents', 'analytics_change_requests')
        assert {'state', 'terminal_reason'} <= receipt_columns
        assert set(triggers.values()) - {'analytics_change_requests', 'analytics_change_source_requests', 'analytics_dirty_scopes',
                                         'analytics_change_heads'} == TRACKED
        read = {table for table in reads if table in tables or table.startswith('sqlite_')}
        assert read <= TRACKED | IMMUTABLE | IDENTITY | READ_GUARDS, sorted(read - TRACKED - IMMUTABLE - IDENTITY - READ_GUARDS)
        assert TRACKED <= read
        # Every source-token table is tracked, except the coverage tables, which are not read.
        assert tokens - COVERAGE_TOKENS <= TRACKED and not COVERAGE_TOKENS & read
        for table, allowed in COVERED_BY.items():
            assert reads[table] <= allowed, (table, sorted(reads[table] - allowed))
        for table in ('account_messages', 'account_chats', 'entity_tombstones', 'deletion_barriers',
                      'participant_deletion_chat_scopes'):
            columns, compared = _tracked_columns(db, table)
            # The independent removal sequence is compared again at read time.
            guards = {'deletion_revision'} if table == 'deletion_barriers' else set()
            assert reads[table] <= compared | guards, (table, sorted(reads[table] - compared - guards))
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
        _barrier('conversation', 'chat-b', x.now.isoformat())(db)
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
    x = env(legacy=True)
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
    x = env(legacy=True)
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
    x.maintenance = ReportMaintenance(x.repository.database, x.f.stores.projections, clock=lambda: x.cut)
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
        row[4] += '.malformed'
        row[6] = '\0' + 'é' * 256
        with pytest.raises(sqlite_api.IntegrityError, match='CHECK'):
            db.execute('INSERT INTO nlp_report_findings VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', row)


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
                "SELECT state,count(*) FROM text_analysis_intents WHERE state IN ('committed','failed') "
                "GROUP BY state ORDER BY state").fetchall()))

    x.runner.source_committed = notify
    assert x.runner.reconcile(ACCOUNT)
    assert observed == [()]  # The queue scan completed before the first result.
    observed.clear()
    drain(x)
    with x.repository.database.read() as db:
        count = db.execute("SELECT count(*) FROM text_analysis_intents WHERE state IN ('committed','failed')").fetchone()[0]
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


def _subject_counts_from_findings(db):
    from collections import Counter, defaultdict

    mentions = Counter()
    senders = defaultdict(lambda: defaultdict(set))
    for subject_id, speaker, message, start, end, sent in db.execute(
        'SELECT f.subject_id,s.speaker_ref,s.message_id,f.span_start,f.span_end,s.sent_at '
        'FROM nlp_report_findings f JOIN nlp_report_sources s USING(account_ref,message_id) '
        'WHERE f.subject_id IS NOT NULL AND s.participant=1'
    ):
        senders[subject_id][speaker].add((message, start, end, sent))
    for (subject_id,) in db.execute('SELECT subject_id FROM nlp_report_findings WHERE subject_id IS NOT NULL'):
        mentions[subject_id] += 1
    expected = []
    rollups = []
    for subject_id, count in sorted(mentions.items()):
        spans = set().union(*senders[subject_id].values())
        expected.append((subject_id, count, len(senders[subject_id]), len({s[0] for s in spans}), len(spans)))
        for speaker, occurrences in senders[subject_id].items():
            rollups.append((subject_id, speaker, len({s[0] for s in occurrences}), len(occurrences),
                            max(s[3] for s in occurrences)))
    return expected, sorted(rollups)


def _assert_subject_counts(x):
    with x.f.stores.projections.database.read_snapshot() as db:
        expected, rollups = _subject_counts_from_findings(db)
        assert [tuple(row) for row in db.execute(
            'SELECT id,mentions,senders,messages,occurrences FROM nlp_subjects ORDER BY id'
        )] == expected
        assert [tuple(row) for row in db.execute(
            'SELECT subject_id,speaker_ref,messages,occurrences,last_seen FROM nlp_subject_senders '
            'ORDER BY subject_id,speaker_ref'
        )] == rollups
        total = db.execute('SELECT recurring,occurrences FROM nlp_subject_totals WHERE account_ref=?',
                           (account_ref(ACCOUNT),)).fetchone()
        recurring = [row for row in expected if row[2] >= 2]
        assert (tuple(total) if total else (0, 0)) == (len(recurring), sum(row[4] for row in recurring))
        expected_coverage = db.execute(
            'SELECT coverage,count(*),sum(unrepresentable) FROM nlp_report_sources '
            'WHERE participant=1 AND coverage IS NOT NULL GROUP BY coverage ORDER BY coverage')
        assert [tuple(row) for row in db.execute(
            'SELECT coverage,messages,unrepresentable FROM nlp_report_fan_coverage ORDER BY coverage'
        )] == [tuple(row) for row in expected_coverage]
        assert x.f.stores.projections.database.scan_capacity(db)['literal_bytes'] == db.execute(
            "SELECT value FROM analytics_capacity WHERE name='literal_bytes'").fetchone()[0]


def test_subject_counts_follow_seeded_maintenance_batches(env):
    import random

    rng = random.Random(389)
    x = env()
    drain(x)
    assert x.maintenance.run(ACCOUNT).outcome in ('applied', 'idle')
    _assert_subject_counts(x)
    for batch in range(5):
        with x.repository.database.transaction() as db:
            for index in range(4):
                chat = rng.choice(tuple(CHATS)[:4])
                direction = rng.choice(('inbound', 'outbound'))
                sender = CHATS[chat] if direction == 'inbound' else 'creator'
                _insert_message(db, x.now, index, chat, f'batch-{batch}-{index}', sender,
                                rng.choice(('echo echo', 'echo wave', 'Café echo')), rng.choice((3, 10, 89)),
                                direction, False)
            advance(db)
        drain(x)
        x.cut += 86400
        assert x.maintenance.run(ACCOUNT).outcome == 'applied'
        _assert_subject_counts(x)
    from app.persistence.retention import CreatorVaultRetention

    CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now).delete_conversation(ACCOUNT, 'chat-c')
    assert x.maintenance.run(ACCOUNT).outcome in ('applied', 'idle')
    _assert_subject_counts(x)
    with x.f.stores.projections.database.transaction() as db:
        db.execute("UPDATE nlp_report_state SET contract='needs-reconstruction'")
    assert x.maintenance.run(ACCOUNT).reconstructed
    _assert_subject_counts(x)


def test_subject_key_leaves_with_last_mention_and_account_erasure(env):
    from app.persistence.retention import CreatorVaultRetention

    x = env(messages=(('chat-a', 'first', 'fan-1', 'wave', 89, 'inbound', False),
                      ('chat-b', 'second', 'fan-2', 'echo', 1, 'inbound', False)))
    drain(x)
    assert x.maintenance.run(ACCOUNT).outcome in ('applied', 'idle')
    with x.f.stores.projections.database.read() as db:
        assert db.execute("SELECT id FROM nlp_subjects WHERE key='wave'").fetchone()
    x.cut += 2 * 86400
    assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    with x.f.stores.projections.database.read() as db:
        assert db.execute("SELECT id FROM nlp_subjects WHERE key='wave'").fetchone() is None
        assert db.execute("SELECT id FROM nlp_subjects WHERE key='echo'").fetchone()
    CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now).delete_all(ACCOUNT)
    assert x.maintenance.run(ACCOUNT).outcome in ('applied', 'idle')
    with x.f.stores.projections.database.read() as db:
        for table in ('nlp_subjects', 'nlp_subject_senders', 'nlp_report_findings'):
            assert not db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone()


@pytest.mark.parametrize('column,value', [('sent_at', 0), ('speaker_ref', 'different'), ('participant', 0)])
def test_subject_finding_copies_are_checked(env, column, value):
    x = env()
    drain(x)
    assert x.maintenance.run(ACCOUNT).outcome in ('applied', 'idle')
    with x.f.stores.projections.database.transaction() as db:
        first = dict(db.execute('SELECT * FROM nlp_report_findings WHERE participant=1 LIMIT 1').fetchone())
        first[column] = value
        first['category_id'] += '.copy'
        with pytest.raises(sqlite_api.IntegrityError, match='report_finding_source_mismatch'):
            db.execute(f"INSERT INTO nlp_report_findings({','.join(first)}) VALUES({','.join('?' for _ in first)})",
                       tuple(first.values()))



def _measured_sqlite(db, call):
    steps = 0

    def tick():
        nonlocal steps
        steps += 1
        return 0

    db.set_progress_handler(tick, 1)
    try:
        result = call()
    finally:
        db.set_progress_handler(None, 0)
    return result, steps


def test_last_reference_delete_does_not_scan_other_findings(tmp_path):
    from app.analytics.database import ProjectionsDatabase

    measured = []
    for size in (1_000, 5_000):
        with ProjectionsDatabase(tmp_path / f'delete-{size}.sqlite3').transaction() as db:
            ref = _synthetic_subjects(db, size)
            message = f'm-{size - 1:06d}'
            target = db.execute('SELECT subject_id FROM nlp_report_findings WHERE account_ref=? AND message_id=?',
                                (ref, message)).fetchone()[0]
            db.execute('DELETE FROM nlp_report_sources WHERE account_ref=? AND message_id<>? '
                       'AND message_id IN (SELECT message_id FROM nlp_report_findings WHERE subject_id=?)',
                       (ref, message, target))
            _, steps = _measured_sqlite(db, lambda: db.execute(
                'DELETE FROM nlp_report_sources WHERE account_ref=? AND message_id=?', (ref, message)))
            assert db.execute('SELECT 1 FROM nlp_subjects WHERE id=?', (target,)).fetchone() is None
            measured.append(steps)
    assert max(measured) <= 1.25 * min(measured), measured


def test_full_report_uses_maintained_assessment_counts(tmp_path):
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.nlp_read_projection import report_coverage
    from datetime import datetime, timezone

    measured = []
    for size in (1_000, 5_000):
        with ProjectionsDatabase(tmp_path / f'coverage-{size}.sqlite3').transaction() as db:
            ref = _synthetic_subjects(db, size)
            db.execute("DELETE FROM nlp_report_sources WHERE account_ref=? AND message_id='m-000000'", (ref,))
            window = ('s.account_ref=:account', {'account': ref})
            (counts, span), steps = _measured_sqlite(db, lambda: report_coverage(db, window, _profile(), True))
            assert {task: count['complete_messages'] for task, count in counts.items()} == {
                'concept_mentions': size - 1, 'message_topics': size - 1,
            }
            assert span.start == datetime.fromtimestamp(1, timezone.utc)
            assert span.end == datetime.fromtimestamp(size - 1, timezone.utc)
            measured.append(steps)
    assert max(measured) <= 1.25 * min(measured), measured


def test_readiness_uses_maintained_task_coverage(tmp_path):
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.nlp_report_read import readiness

    measured = []
    for size in (1_000, 5_000):
        with ProjectionsDatabase(tmp_path / f'ready-{size}.sqlite3').transaction() as db:
            ref = _synthetic_subjects(db, size)
            selected = SimpleNamespace(profile=_profile(), mode='paused')
            state = dict(account_ref=ref, publication_id=uuid4().hex, publication_revision=1,
                         source_revision=1, cut_at=12_000, profile_sha256=selected.profile.identity_digest(),
                         availability='available', scan_complete=1)
            for source in ('m-000000', 'm-000001'):
                db.execute('DELETE FROM nlp_report_sources WHERE account_ref=? AND message_id=?', (ref, source))
            value, steps = _measured_sqlite(db, lambda: readiness(db, state, selected))
            assert {item.task: item.complete_messages for item in value.coverage} == {
                'concept_mentions': size - 2, 'message_topics': size - 2,
            }
            measured.append(steps)
    assert max(measured) <= 1.25 * min(measured), measured


@pytest.mark.parametrize('selected', [None, 1])
def test_evidence_cursor_identifies_an_eligible_subject_span(tmp_path, selected):
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.errors import InvalidAnalyticsRequest
    from app.analytics.nlp_report_read import _cursor, _read_pages

    with ProjectionsDatabase(tmp_path / 'cursor.sqlite3').transaction() as db:
        ref = _synthetic_subjects(db, 600)
        _, evidence = _read_pages(db, ref, _subject_page_request(subject_id=selected))
        assert len(evidence['items']) == 5
        _, next_evidence = _read_pages(db, ref, _subject_page_request(
            subject_id=selected, evidence_cursor=evidence['next_cursor']))
        assert len(next_evidence['items']) == 5
        for token in (_cursor([1, 'source-599', 0, 1]), _cursor([1, 'source-20', 1, 2])):
            with pytest.raises(InvalidAnalyticsRequest):
                _read_pages(db, ref, _subject_page_request(subject_id=selected, evidence_cursor=token))


def test_subject_deduplication_uses_only_the_ordered_evidence_index(tmp_path):
    from app.analytics.database import ProjectionsDatabase

    with ProjectionsDatabase(tmp_path / 'evidence-index.sqlite3').transaction() as db:
        ref = _synthetic_subjects(db, 600)
        indexes = {row[1] for row in db.execute('PRAGMA index_list(nlp_report_findings)')}
        assert 'nlp_report_subject_message' not in indexes
        for name in ('nlp_subject_count_insert', 'nlp_subject_count_delete'):
            sql = db.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()[0]
            assert 'INDEXED BY nlp_report_subject_evidence' in sql
        plan = list(db.execute('EXPLAIN QUERY PLAN SELECT 1 FROM nlp_report_findings '
            'INDEXED BY nlp_report_subject_evidence WHERE account_ref=? AND subject_id=? AND sent_at=? '
            'AND message_id=? AND span_start=? AND span_end=? AND participant=1 AND subject_id IS NOT NULL',
            (ref, 1, 25.0, 'm-000025', 0, 1)))
        assert 'SEARCH' in plan[0][-1] and 'TEMP B-TREE' not in plan[0][-1]


def test_sender_rollup_rejects_replacement_and_identity_changes(tmp_path):
    from app.analytics.database import ProjectionsDatabase

    with ProjectionsDatabase(tmp_path / 'rollup.sqlite3').transaction() as db:
        _synthetic_subjects(db, 300)
        db.execute('PRAGMA recursive_triggers=0')
        with pytest.raises(sqlite_api.IntegrityError, match='capacity_contributor_conflict'):
            db.execute('INSERT OR REPLACE INTO nlp_subject_senders SELECT * FROM nlp_subject_senders LIMIT 1')
        for column in ('subject_id', 'speaker_ref', 'account_ref'):
            with pytest.raises(sqlite_api.IntegrityError, match='capacity_contributor_immutable'):
                db.execute(f'UPDATE nlp_subject_senders SET {column}={column}')


def _synthetic_subjects(db, size):
    account = account_ref(ACCOUNT)
    db.executemany('INSERT INTO nlp_subjects(account_ref,key) VALUES(?,?)',
                   ((account, f'key-{index:06d}') for index in range(1, 2 + (size - 300 + 2) // 3)))
    db.executemany(
        "INSERT INTO nlp_report_sources VALUES(?,?,'chat',?,'version',?,?,'record','complete',0,'result','digest',"
        "'inbound','conversation',1,'complete',1,NULL,NULL,10000000)",
        ((account, f'm-{index:06d}', f'source-{index}', f'fan-{index % 2}', float(index)) for index in range(size)),
    )
    db.execute(
        'INSERT INTO nlp_report_findings(account_ref,message_id,span_start,span_end,category_id,task,literal_key,'
        'reason,subject_id,sent_at,speaker_ref,participant) '
        "SELECT account_ref,message_id,0,1,'concept.synthetic','concept_mentions',"
        "printf('key-%06d', CASE WHEN substr(message_id,3)+0 < 300 THEN 1 ELSE 2+(substr(message_id,3)+0-300) / 3 END),"
        'NULL,CASE WHEN substr(message_id,3)+0 < 300 THEN 1 ELSE 2+(substr(message_id,3)+0-300) / 3 END,'
        'sent_at,speaker_ref,participant FROM nlp_report_sources WHERE account_ref=?', (account,)
    )
    return account


def _subject_page_request(**changes):
    return SimpleNamespace(**(dict(subject_id=1, row_limit=5, row_cursor=None, evidence_limit=5,
                                   evidence_cursor=None) | changes))


def test_subject_keyset_pages_have_bounded_steps(tmp_path):
    _check_subject_keyset_steps(tmp_path, (1_000, 2_000))


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
def test_subject_keyset_pages_have_bounded_steps_at_scale(tmp_path):
    _check_subject_keyset_steps(tmp_path, (1_000, 100_000))


def _check_subject_keyset_steps(tmp_path, sizes):
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.nlp_report_read import _ranked_subject, _read_pages
    from app.analytics.recurring_mentions import _fan_page

    grouped = {}
    steps = {}
    for size in sizes:
        database = ProjectionsDatabase(tmp_path / f'subjects-{size}.sqlite3')
        with database.transaction() as db:
            account = _synthetic_subjects(db, size)
            class MeasuredRows(list):
                def fetchone(self):
                    return self[0] if self else None

            class MeasuredRead:
                def __init__(self):
                    self.steps = dict(ranking=0, evidence=0, other=0)

                def execute(self, sql, params):
                    kind = ('ranking' if 'nlp_subject_ranking' in sql or sql.startswith('SELECT literal_key')
                            else 'evidence' if 'recurring_subject' in sql or 'nlp_report_source_ref' in sql else 'other')
                    plans = [row[-1] for row in db.execute('EXPLAIN QUERY PLAN ' + sql, params)]
                    assert all('SCAN ' not in plan and 'TEMP B-TREE' not in plan for plan in plans), plans

                    def tick():
                        self.steps[kind] += 1
                        return 0

                    db.set_progress_handler(tick, 1)
                    try:
                        return MeasuredRows(db.execute(sql, params))
                    finally:
                        db.set_progress_handler(None, 0)

            subject = _ranked_subject(db, account, 1)
            reader = MeasuredRead()
            first = _fan_page(reader, account, subject, _subject_page_request(speaker_ref=None, evidence_limit=1))
            next_page = _fan_page(reader, account, subject, _subject_page_request(
                speaker_ref=None, evidence_limit=1, evidence_cursor=first['next_cursor']))
            assert first['total'] == 2 and next_page['items'][0]['speaker_ref'] != first['items'][0]['speaker_ref']
            older = _fan_page(reader, account, subject, _subject_page_request(speaker_ref='fan-0'))
            after = _fan_page(reader, account, subject, _subject_page_request(
                speaker_ref='fan-0', evidence_cursor=older['next_cursor']))
            assert older['total'] == 149 and len(after['items']) == 5
            assert older['items'][-1]['sent_at'] > after['items'][0]['sent_at']
            grouped[size] = sum(reader.steps.values())
            print(f'Grouped selection size={size}: {grouped[size]} VM steps for two fans and two earlier pages')

            request = _subject_page_request()
            for page in range(1, 41):
                reader = MeasuredRead()
                ranking, evidence = _read_pages(reader, account, request)
                assert len(ranking['items']) == len(evidence['items']) == 5
                steps[size, page] = reader.steps
                request = _subject_page_request(row_cursor=ranking['next_cursor'],
                                                evidence_cursor=evidence['next_cursor'])
    assert max(grouped.values()) <= 1.25 * min(grouped.values())
    for size in sizes:
        for kind in ('ranking', 'evidence'):
            first, last = (steps[size, page][kind] for page in (1, 40))
            assert max(first, last) <= 1.25 * min(first, last), (size, kind, first, last)
    for page in (1, 40):
        for kind in ('ranking', 'evidence', 'other'):
            small, large = (steps[size, page][kind] for size in sizes)
            assert max(small, large) <= 1.25 * min(small, large), (page, kind, small, large)


def test_subject_reads_have_no_store_count_refusal(tmp_path, env, monkeypatch):
    _check_subject_reads(tmp_path, env, monkeypatch, size=16)


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
def test_subject_reads_have_no_store_count_refusal_at_scale(tmp_path, env, monkeypatch):
    _check_subject_reads(tmp_path, env, monkeypatch, size=34_000)


def _check_subject_reads(tmp_path, env, monkeypatch, *, size):
    from app.analytics.nlp_literal_read import aggregate_literals, literal_unavailable
    from app.analytics.query_execution import QuestionBudget, QuestionLimits
    from app.analytics.query_runtime import QuestionResources
    from app.models.nlp_literals import LiteralFindingsRequest
    from app.models.recurring_mentions import RecurringMentionsRequest
    from app.nlp.presentation import frozen_labels

    x = env(messages=(('chat-a', 'first', 'fan-1', 'echo', 2, 'inbound', False),
                      ('chat-b', 'second', 'fan-2', 'echo', 1, 'inbound', False)))
    drain(x)
    maintained(x, x.cut)
    labels = {(r['task_contract'], r['category_id']): r for r in frozen_labels(x.profile)}
    account = account_ref(ACCOUNT)
    with x.f.stores.projections.database.transaction() as db:
        count_findings = "SELECT count(*) FROM nlp_report_findings WHERE task='concept_mentions'"
        existing_findings = db.execute(count_findings).fetchone()[0]
        db.executemany('INSERT INTO nlp_subjects(account_ref,key) VALUES(?,?)',
                       ((account, f'key-{index:06d}') for index in range(size)))
        db.executemany(
            "INSERT INTO nlp_report_sources VALUES(?,?,'filler',?,'version','fan-filler',?,'record','complete',0,"
            "'result','digest','inbound','conversation',1,'complete',1,NULL,NULL,?)",
            ((account, key, key, x.cut - 10, x.cut + 86400) for index in range(size) for key in (f'key-{index:06d}',)))
        db.execute(
            'INSERT INTO nlp_report_findings SELECT s.account_ref,s.message_id,span.n,span.n+1,'
            "'concept.synthetic','concept_mentions',t.key,NULL,t.id,s.sent_at,s.speaker_ref,s.participant "
            'FROM nlp_report_sources s JOIN nlp_subjects t ON t.account_ref=s.account_ref AND t.key=s.message_id '
            'CROSS JOIN (SELECT 0 n UNION ALL SELECT 1 UNION ALL SELECT 2) span WHERE s.account_ref=?', (account,))
        assert db.execute('SELECT count(*) FROM nlp_subjects WHERE mentions>0').fetchone()[0] == size + 1
        assert db.execute(count_findings).fetchone()[0] == existing_findings + 3 * size
        assert db.execute('SELECT count(*) FROM nlp_report_sources').fetchone()[0] == size + 2
        reads = []
        db.set_trace_callback(reads.append)
        try:
            assert literal_unavailable(db, account) is None
        finally:
            db.set_trace_callback(None)
        assert all(not re.search(r'\bcount\s*\(', sql, re.I) for sql in reads), reads
        budget = QuestionBudget(QuestionLimits(), monotonic=lambda: 0)
        publication_id = db.execute('SELECT publication_id FROM nlp_report_state WHERE account_ref=?', (account,)).fetchone()[0]
        literal = aggregate_literals(db, dict(account_ref=account, scan_complete=True), x.profile, labels,
            LiteralFindingsRequest(request_version='analytics-findings-request.v1', expected_publication_id=publication_id), budget)
        assert literal['unavailable_reason'] is None and literal['row_page']['items']
    _, identity = _reader(x, tmp_path, monkeypatch)
    resources = QuestionResources(x.f.source, x.f.rows, clock=lambda: x.f.clock.now)
    try:
        report = resources.findings(identity.policy, RecurringMentionsRequest(
            request_version='analytics-findings-request.v1', expected_publication_id=publication_id))
        assert report.availability == 'available'
        assert report.row_page.items[0].literal_key == 'echo'
        assert report.evidence_page.total == 2
    finally:
        resources.close()
        assert resources.wait_closed()


def test_subject_case_variants_share_ranking_and_preserve_evidence(env, monkeypatch):
    from app.analytics.nlp_report_read import _read_pages

    monkeypatch.setattr(__import__(__name__, fromlist=['WORDS']), 'WORDS',
                        ('Custom video', 'custom video', 'CUSTOM VIDEO'))
    x = env(messages=(('chat-a', 'earliest', 'fan-1', 'Custom video', 5, 'inbound', False),
                      ('chat-a', 'newest', 'fan-1', 'custom video', 1, 'inbound', False),
                      ('chat-b', 'middle', 'fan-2', 'CUSTOM VIDEO', 3, 'inbound', False)))
    drain(x)
    assert x.maintenance.run(ACCOUNT).outcome in ('applied', 'idle')
    with x.f.stores.projections.database.read_snapshot() as db:
        ref = account_ref(ACCOUNT)
        ranking, evidence = _read_pages(db, ref, _subject_page_request(subject_id=None))
        row, = ranking['items']
        assert (row['literal_key'], row['supporting_senders'], row['supporting_messages'], row['occurrences']) == (
            'custom video', 2, 3, 3)
        assert [h['literal_key'] for h in evidence['items']] == ['custom video', 'CUSTOM VIDEO', 'Custom video']


def test_subject_contract_rebuilds_an_invalidated_publication(env, tmp_path):
    import shutil

    from app.analytics.database import ProjectionsDatabase
    from app.analytics.nlp_report_read import ReportReadUnavailable, _canonical, _read_pages, _report_state

    x = env(messages=(('chat-a', 'earliest', 'fan-1', 'café', 5, 'inbound', False),
                      ('chat-a', 'newest', 'fan-1', 'Café', 1, 'inbound', False),
                      ('chat-b', 'middle', 'fan-2', 'café', 3, 'inbound', False)))
    drain(x)
    assert x.maintenance.run(ACCOUNT).complete
    requests = len(x.adapter.requests)
    sources, findings, state = report_rows(x)
    ref = account_ref(ACCOUNT)
    catalog = tmp_path / 'legacy-catalog'
    catalog.mkdir()
    for migration in (ROOT / 'app/analytics/sql').glob('*.sql'):
        if int(migration.name[:4]) <= 38:
            shutil.copyfile(migration, catalog / migration.name)
    path = tmp_path / 'legacy.sqlite3'
    legacy = ProjectionsDatabase(path, migrations_dir=catalog)
    with legacy.transaction() as db:
        store = db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()[0]
        state.pop('source_cut')
        state.update(contract='nlp-report.findings.v1', literal_namespace='a' * 32)
        db.execute(f"INSERT INTO nlp_report_state({','.join(state)}) VALUES({','.join('?' for _ in state)})",
                   tuple(state.values()))
        # Schema 38 stores the expiry immediately before direction.
        db.executemany('INSERT INTO nlp_report_sources VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       ((*row[:12], row[-1], *row[12:-1]) for row in sources))
        db.executemany('INSERT INTO nlp_report_findings VALUES(?,?,?,?,?,?,?,?,?,?)',
                       ((*row[:8], 'sha256:' + 'b' * 64 if row[6] and row[-1] else None,
                         'a' * 64 if row[6] else None) for row in findings))
    with x.repository.database.transaction() as canonical:
        canonical.execute('UPDATE analytics_change_heads SET findings_store_id=? WHERE creator_account_id=?',
                          (store, ACCOUNT))
        fence = _canonical(canonical, ACCOUNT, {})
    projections = create_analytics_stores(projections_path=path, canonical_database=x.repository.database,
                                          retention_clock=lambda: x.now).projections
    upgraded = projections.database
    with upgraded.read_snapshot() as db:
        assert not db.execute('SELECT 1 FROM nlp_report_findings').fetchone()
        with pytest.raises(ReportReadUnavailable) as failure:
            _report_state(db, ref, fence, x.now)
        assert failure.value.maintain
    maintenance = ReportMaintenance(x.repository.database, projections, clock=lambda: x.cut)
    assert maintenance.run(ACCOUNT).reconstructed
    assert len(x.adapter.requests) == requests
    with upgraded.read_snapshot() as db:
        ranking, evidence = _read_pages(db, ref, _subject_page_request(subject_id=None))
        row, = ranking['items']
        assert (row['literal_key'], row['supporting_senders'], row['supporting_messages'], row['occurrences']) == (
            'Café', 2, 3, 3)
        assert [hit['literal_key'] for hit in evidence['items']] == ['Café', 'café', 'café']
    projections.close()


def test_subject_after_cut_stays_in_the_saved_publication(env, tmp_path, monkeypatch):
    from tests.test_recurring_report_route import _pin, report_client

    x = env(messages=(('chat-a', 'first', 'fan-1', 'echo', 1, 'inbound', False),
                      ('chat-b', 'future', 'fan-2', 'echo', -1, 'inbound', False)))
    drain(x)
    assert x.maintenance.run(ACCOUNT).outcome in ('applied', 'idle')
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, _):
        params = _pin(client)
        response = client.get('/api/v1/insights/findings/recurring-mentions', params=params)
        assert response.status_code == 200
        report = response.json()
        row, = report['row_page']['items']
        assert row['supporting_senders'] == 2
        oldest, newest = sorted(report['evidence_page']['items'], key=lambda hit: hit['reference']['sent_at'])
        end = datetime.fromisoformat(report['requested_window']['end'])
        assert end == datetime.fromisoformat(newest['reference']['sent_at'])
        assert end.timestamp() > x.cut > datetime.fromisoformat(oldest['reference']['sent_at']).timestamp()
        x.cut = end.timestamp()
        assert x.maintenance.run(ACCOUNT).outcome == 'idle'
        assert client.get('/api/v1/insights/findings/recurring-mentions', params=params).json() == report


@pytest.fixture
def profile_checks(monkeypatch):
    """Count the profile validations and the descriptor digests."""
    counts = Counter()
    validate, digest = AnalysisProfile.model_validate_json.__func__, Descriptor.identity_digest

    def validated(cls, *args, **kwargs):
        counts['validated'] += 1
        return validate(cls, *args, **kwargs)

    def digested(self):
        counts['digested'] += 1
        return digest(self)

    monkeypatch.setattr(AnalysisProfile, 'model_validate_json', classmethod(validated))
    monkeypatch.setattr(Descriptor, 'identity_digest', digested)
    return counts


# The selection and the saved results each name one profile document. A result document also names its component.
@pytest.mark.parametrize('size', [2, 66])
def test_a_rebuild_checks_each_profile_document_once(env, profile_checks, size):
    x = env(messages=[('chat-a', f'm{index}', 'fan-1', 'echo', 1, 'inbound', False) for index in range(size)])
    drain(x)
    profile_checks.clear()
    result = x.maintenance.run(ACCOUNT)
    assert (result.outcome, result.reconstructed, result.sources) == ('applied', True, size)
    assert profile_checks == {'validated': 2, 'digested': 3}


@pytest.mark.parametrize('size', [2, 66])
def test_a_saved_view_checks_its_profile_document_once(contribution_data, profile_checks, size):
    from app.analytics import nlp_literals
    from app.analytics.nlp_recovery import _binding
    from app.persistence.findings_selection import select_in
    from tests.test_recurring_mentions_preview import mentions_only

    f, repository, template, _, joint, _, policy = contribution_data
    profile = mentions_only(joint)
    template = template.model_copy(update={'algorithm_profile_sha256': profile.identity_digest()})
    sources = [(f'm{index}', 'chat-a') for index in range(size)]
    with repository.database.transaction() as db:
        db.execute('DELETE FROM account_messages WHERE creator_account_id=?', (ACCOUNT,))
        _insert_chat(db, f.clock.now, 'chat-a', 'fan-1')
        for index, (message, chat) in enumerate(sources):
            _insert_message(db, f.clock.now, index, chat, message, 'fan-1', 'echo', 1, 'inbound', False)
        advance(db)
    refs, _ = _scale_seal(repository, template, profile, policy, f.source, sources, members_per_seal=22)
    assert len(refs) == (1 if size == 2 else 3)
    with repository.database.transaction() as db:
        select_in(db, template.installation_id, ACCOUNT, profile.identity_digest(), intent=str(uuid4()),
                  binding=_binding(refs, None, nlp_literals._POLICY_BYTES, template.organization_id))
    maintenance = ReportMaintenance(repository.database, f.stores.projections,
                                    clock=lambda: f.clock.now.timestamp())
    profile_checks.clear()
    result = maintenance.run(ACCOUNT)
    assert (result.outcome, result.reconstructed, result.findings) == ('applied', True, size)
    assert profile_checks == {'validated': 1, 'digested': 2}


def test_a_changed_profile_document_is_checked_again(env):
    x = env(messages=MESSAGES[:2])
    drain(x)
    with x.repository.database.transaction() as db:
        first, second = (row[0] for row in db.execute('SELECT contribution_id FROM knowledge_seals'))
        reader = ResultReader(db)
        checked = reader.locate(first).proof.checked
        assert reader.locate(second).proof.checked is checked
        db.execute("CREATE TEMP VIEW knowledge_result_profiles AS SELECT digest,CAST(document||' ' AS BLOB) AS document "
                   'FROM main.knowledge_result_profiles')
        assert (reader.locate(second).error, reader.locate(second).proof) == ('knowledge_profile_corrupt', None)
        db.execute('DROP VIEW temp.knowledge_result_profiles')
        assert reader.locate(second).proof.checked is checked


@pytest.mark.parametrize('fails', [False, True])
def test_report_write_returns_its_cache(env, monkeypatch, fails):
    x = env()
    drain(x)
    database, sizes = x.f.stores.projections.database, []
    transaction, insert = database.transaction, ReportMaintenance._insert

    def cache_size(db):
        sizes.append(db.execute('PRAGMA cache_size').fetchone()[0])

    @contextmanager
    def observed(*args, **kwargs):
        with transaction(*args, **kwargs) as db:
            cache_size(db)
            try:
                yield db
            finally:
                cache_size(db)

    def inserted(db, *args):
        cache_size(db)
        insert(db, *args)
        if fails:
            raise RuntimeError('failed write')

    monkeypatch.setattr(database, 'transaction', observed)
    monkeypatch.setattr(ReportMaintenance, '_insert', staticmethod(inserted))
    with pytest.raises(RuntimeError, match='failed write') if fails else nullcontext():
        assert x.maintenance.run(ACCOUNT).outcome == 'applied'
    before, during, after = sizes
    assert during == -REPORT_WRITE_CACHE_KIB
    assert before == after != during


def test_reconstruction_source_chunks_do_not_eagerly_read_the_snapshot():
    from app.analytics.nlp_report_maintenance import _chunks

    consumed = []

    def sources():
        for value in range(1000):
            consumed.append(value)
            yield value

    chunks = _chunks(sources(), size=64)
    assert next(chunks) == list(range(64))
    assert len(consumed) == 64
    assert next(chunks) == list(range(64, 128))
    assert len(consumed) == 128


def test_report_reconstruction_budget_covers_each_bounded_batch():
    from app.analytics import nlp_findings_store as limits
    from app.analytics.nlp_report_maintenance import INCREMENTAL_RECORD_LIMIT, ReconstructionBudget, reconstruction_record_limit

    assert limits.MAX_COMMITTED_CHILDREN_PER_MESSAGE == 1
    assert reconstruction_record_limit() == 300_000
    budget = ReconstructionBudget(lambda: None)
    budget.consume(2 * INCREMENTAL_RECORD_LIMIT)
    budget.consume(INCREMENTAL_RECORD_LIMIT * limits.MAX_COMMITTED_CHILDREN_PER_MESSAGE)
    with pytest.raises(QuestionLimitExceeded):
        budget.consume()
    assert INCREMENTAL_RECORD_LIMIT * v2.MAX_RECORD_BYTES > limits.MAX_RECORD_STORAGE
    assert limits.MAX_RECORD_STORAGE // v2.MAX_RECORD_BYTES == 4_096


def test_report_adr_amendment_uses_plain_sentences():
    document = (ROOT / 'docs/adr/0057-optional-local-nlp-contracts.md').read_text(encoding='utf-8')
    assert 'Account subjects and cursor-based recurring mentions reads' in document
    assert ';' not in document


def test_report_admission_rejects_an_extra_locator(tmp_path, monkeypatch):
    from app.analytics import nlp_findings_store as storage
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.nlp_report_maintenance import ReportMaintenanceRefused

    ref = account_ref(ACCOUNT)
    first = (ref, 'one', 'chat', 'source', 'version', 'fan', 1.0, 'pending', 'pending',
             0, None, None, 2.0, 'inbound', 'conversation', 1, None, 0, None, None)
    monkeypatch.setattr(storage, 'MAX_LOCATOR_BYTES', sum(len(key.encode()) for key in first[:4]))
    with ProjectionsDatabase(tmp_path / 'locator.sqlite3').transaction() as db:
        ReportMaintenance._insert(db, [first], [])
        with pytest.raises(ReportMaintenanceRefused, match='report_locator_storage_limit'):
            ReportMaintenance._insert(db, [(ref, 'two', *first[2:])], [])
        assert db.execute('SELECT count(*) FROM nlp_report_sources').fetchone()[0] == 1


def test_report_admission_rejects_an_extra_committed_child_or_record_byte(tmp_path):
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.nlp_report_maintenance import ReportMaintenanceRefused

    ref = account_ref(ACCOUNT)
    source_row = (ref, 'message', 'chat', 'source', 'version', 'fan', 1.0, 'record', 'complete',
                  0, 'result', 'digest', 2.0, 'inbound', 'conversation', 1, None, v2.MAX_RECORD_BYTES, None, None)
    database = ProjectionsDatabase(tmp_path / 'bound.sqlite3')
    with database.transaction() as db:
        with pytest.raises(ReportMaintenanceRefused, match='report_committed_child_limit'):
            ReportMaintenance._insert(db, [source_row, source_row], [])
        with pytest.raises(sqlite_api.IntegrityError, match='record_bytes'):
            ReportMaintenance._insert(db, [(*source_row[:17], v2.MAX_RECORD_BYTES + 1, None, None)], [])
        ReportMaintenance._insert(db, [source_row], [])
        assert db.execute('SELECT value FROM analytics_capacity WHERE name=?', ('record_bytes',)).fetchone()[0] == v2.MAX_RECORD_BYTES


def _scale_seal(repository, template, profile, policy, source, sources, *, mentions_per_result=1, members_per_seal=2_000):
    """Write sealed rows directly. The report rebuild under test validates every one of them."""
    import zlib

    from app.analytics.nlp_findings_store import source_binding
    from app.models.knowledge_contributions import SourceMemberSpec, inventory_digest, members_digest
    from app.persistence.seal_integrity import SealDigestInput, SealMember, seal_digest

    refs, frames = [], {}
    component = profile.components[0]
    profile_bytes = canonical_bytes(profile)
    profile_digest, component_digest = profile.identity_digest(), component.identity_digest()
    identity = content_identity(source)
    columns = ('job_id', *SealMember.model_fields, 'payload')
    insert_results = f'INSERT INTO knowledge_results ({",".join(columns)}) VALUES ({",".join("?" for _ in columns)})'
    with repository.database.transaction() as db:
        # These guards compare each row with staged job rows. The fixture has none.
        guards = [db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()[0]
                  for name in ('knowledge_seal_proof', 'knowledge_result_proof')]
        db.execute('DROP TRIGGER knowledge_seal_proof')
        db.execute('DROP TRIGGER knowledge_result_proof')
        insert_compact_row(db, 'knowledge_result_profiles', dict(digest=profile_digest, document=profile_bytes))
    for chunk in range(0, len(sources), members_per_seal):
        with repository.database.transaction() as db:
            messages = []
            for page in range(chunk, min(chunk + members_per_seal, len(sources)), 64):
                locations = sources[page:min(page + 64, chunk + members_per_seal)]
                live, _ = ReportMaintenance._live_sources(db, ACCOUNT, locations, _scale_seed_budget())
                messages.extend(live[message] for message, _ in locations)
            members = [SourceMemberSpec(ordinal=i, location=message.location.model_dump(), source=source_binding(message),
                        source_revision=message.source_revision, text_sha256=_sha(message.text.encode()))
                       for i, message in enumerate(messages)]
            job, created_at = str(uuid4()), repository.clock()
            spec = template.model_copy(update={'request_id': job, 'job_id': job, 'contribution_id': str(uuid4()),
                'input': template.input.model_copy(update={'canonical_revision': identity.revision,
                    'canonical_content_sha256': identity.content_digest.removeprefix('sha256:'),
                    'inventory_sha256': inventory_digest(members), 'source_count': len(members)})})
            fence, attempt = 1, str(uuid4())
            results, sealed = [], []
            for member, message in zip(members, messages, strict=True):
                spans = [(0, len(message.text))] if mentions_per_result == 1 else [
                    match.span() for match in re.finditer(r'\S+', message.text)
                ]
                assert len(spans) == mentions_per_result
                mentions = tuple(dict(concept_id='concept.synthetic', span=dict(start=low, end=high))
                                 for low, high in spans)
                tasks = tuple(dict(source=member.source, profile_sha256=profile_digest,
                    result=dict(component_id=component.component_id, component_sha256=component_digest,
                        text_sha256=member.text_sha256, payload=dict(task=binding.task,
                            outcome='assessed_no_match' if binding.task == 'message_topics' else 'assessed_findings',
                            coverage=dict(source_codepoints=len(message.text), examined=(dict(start=0,end=len(message.text)),), excluded=(), limits_reached=()),
                            reason='none', findings=() if binding.task == 'message_topics' else mentions)))
                         for binding in profile.bindings)
                frame = canonical_bytes(v2.ReferencedEnrichmentRecord(schema_version='nlp-result.v4', source=member.source,
                    profile_sha256=profile_digest, analyzed_at=message.sent_at.strftime('%Y-%m-%dT%H:%M:%SZ'), tasks=tasks))
                saved = SealMember(ordinal=member.ordinal, source_member_sha256=record_digest(member),
                    record_sha256=_sha(frame), producing_attempt_fence=fence, producing_job_attempt_id=attempt,
                    creator_account_id=spec.creator_account_id,
                    conversation_id=member.location.conversation_id, message_id=member.location.message_id,
                    participant_id=message.sender_id, source_ref=member.source.source_ref,
                    source_version=member.source.source_version, source_revision=member.source_revision,
                    text_sha256=member.text_sha256)
                results.append((job, *(getattr(saved, name) for name in SealMember.model_fields), frame))
                sealed.append(saved)
                frames[saved.message_id] = (member.source, spec.contribution_id, saved.record_sha256, len(frame))
            manifest = ContributionManifest(contribution_id=spec.contribution_id, job_id=job,
                attempt_fence=fence, job_attempt_id=attempt, scope_sha256=record_digest(spec),
                member_count=len(sealed), ordered_members_sha256=members_digest(sealed), profile_sha256=profile_digest,
                authorization_epoch=policy.authorization_epoch.value,
                source_valid_until=min(message.sent_at.timestamp() for message in messages) + PARTICIPANT_ANALYTICS_MAX_DAYS * 86400)
            seal = SealDigestInput(job_id=job, contribution_id=spec.contribution_id, installation_id=spec.installation_id,
                organization_id=spec.organization_id, creator_account_id=spec.creator_account_id,
                account_ref=account_ref(spec.creator_account_id), spec_sha256=manifest.scope_sha256,
                profile_sha256=profile_digest, authorization_epoch=manifest.authorization_epoch,
                sealing_attempt_fence=fence, sealing_job_attempt_id=attempt,
                member_count=len(sealed), manifest_sha256=record_digest(manifest),
                source_valid_until=manifest.source_valid_until, created_at=created_at,
                sealed_at=repository.clock(), members=tuple(sealed))
            insert_compact_row(db, 'knowledge_seals', dict(seal.model_dump(exclude={'members'}),
                spec_z=zlib.compress(canonical_bytes(spec)), seal_sha256=seal_digest(seal)))
            db.executemany(insert_results, results)
        refs.append((manifest.contribution_id, record_digest(manifest)))
        if (chunk + len(members)) % 10_000 == 0:
            print(f'sealed_members={chunk + len(members)}', flush=True)
    with repository.database.transaction() as db:
        for guard in guards:
            db.execute(guard)
    return tuple(refs), frames


def _scale_seed_budget():
    from app.analytics.query_execution import QuestionBudget, QuestionLimits

    return QuestionBudget(QuestionLimits())


def _scale_peak_memory(*, current=False):
    import sys

    if current and sys.platform == 'linux':
        import os

        return int(Path('/proc/self/statm').read_text(encoding='ascii').split()[1]) * os.sysconf('SC_PAGE_SIZE')
    if sys.platform != 'win32':
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
    import ctypes
    from ctypes import wintypes

    class ProcessMemory(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('faults', wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ('peak', 'working', 'quota_peak_paged', 'quota_paged',
                'quota_peak_nonpaged', 'quota_nonpaged', 'pagefile', 'peak_pagefile')]

    counters = ProcessMemory()
    counters.size = ctypes.sizeof(counters)
    if not ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), ctypes.byref(counters), counters.size):
        raise ctypes.WinError()
    return counters.working if current else counters.peak


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
def test_report_upgrade_rebuilds_at_the_locator_ceiling(contribution_data, tmp_path):
    import shutil
    import time

    from app.analytics import nlp_findings_store as storage, nlp_literals
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.nlp_recovery import _binding
    from app.analytics.nlp_report_maintenance import effective_selection
    from app.analytics.nlp_report_read import ReportReadUnavailable, _canonical, _report_state
    from app.analytics.opaque_refs import conversation_ref, message_ref, participant_ref
    from app.persistence.findings_selection import select_in
    from tests.test_recurring_mentions_preview import mentions_only

    f, repository, template, _, joint, _, policy = contribution_data
    profile = mentions_only(joint)
    template = template.model_copy(update={'algorithm_profile_sha256': profile.identity_digest()})
    now = f.clock.now
    count = 100_000
    records = 40_000
    chats = ('a' * 64, 'b' * 64)
    messages = [f'm{index:076d}' for index in range(count)]
    phrases = [f'phrase-{index:0249d}' for index in range(records)]
    with repository.database.transaction() as db:
        db.execute('DELETE FROM account_messages WHERE creator_account_id=?', (ACCOUNT,))
        for chat, sender in zip(chats, ('fan-a', 'fan-b'), strict=True):
            _insert_chat(db, now, chat, sender)
        for i in range(records):
            _insert_message(db, now, 0, chats[i % 2], messages[i], ('fan-a', 'fan-b')[i % 2], phrases[i], 1, 'inbound', False)
        advance(db)
    refs, frames = _scale_seal(repository, template, profile, policy, f.source,
                              [(message, chats[i % 2]) for i, message in enumerate(messages[:records])])
    assert len(frames) == records
    with repository.database.transaction() as db:
        for i in range(records, count):
            _insert_message(db, now, 0, chats[i % 2], messages[i], ('fan-a', 'fan-b')[i % 2], 'pending', 1, 'inbound', False)
        select_in(db, template.installation_id, ACCOUNT, profile.identity_digest(), intent=str(uuid4()),
                  binding=_binding(refs, None, nlp_literals._POLICY_BYTES, template.organization_id))
        advance(db)
        fence = _canonical(db, ACCOUNT, {})
        pair = ReportMaintenance._pair(db)
        selection, _ = effective_selection(db, ACCOUNT, pair.installation)
        contribution_revision = db.execute('SELECT contribution_revision FROM analytics_change_heads WHERE creator_account_id=?',
                                           (ACCOUNT,)).fetchone()[0]
        source_revision = db.execute('SELECT canonical_revision FROM account_heads WHERE creator_account_id=?',
                                     (ACCOUNT,)).fetchone()[0]
    catalog = tmp_path / 'legacy-catalog'
    catalog.mkdir()
    for migration in (ROOT / 'app/analytics/sql').glob('*.sql'):
        if int(migration.name[:4]) <= 38:
            shutil.copyfile(migration, catalog / migration.name)
    path = tmp_path / 'envelope.sqlite3'
    legacy = ProjectionsDatabase(path, migrations_dir=catalog)
    ref, sent, cut = account_ref(ACCOUNT), (now - timedelta(days=1)).timestamp(), now.timestamp()
    expiry = sent + PARTICIPANT_ANALYTICS_MAX_DAYS * 86400
    with legacy.transaction() as db:
        store = db.execute('SELECT store_id FROM projection_store_identity WHERE singleton=1').fetchone()[0]
        state = dict(account_ref=ref, publication_id=uuid4().hex, publication_revision=1,
            canonical_store_id=pair.store_id, pair_incarnation=pair.incarnation, selection_version=selection[0],
            selection_state='selected', profile_sha256=profile.identity_digest(), cut_at=cut,
            applied_change_revision=fence.change, applied_safety_revision=fence.safety,
            applied_contribution_revision=contribution_revision, contract='nlp-report.findings.v1', availability='available',
            complete=1, earliest_expiry=expiry, invalid_count=0, selection_installation_id=template.installation_id,
            source_revision=source_revision, scan_complete=1, literal_namespace='a' * 32)
        db.execute(f"INSERT INTO nlp_report_state({','.join(state)}) VALUES({','.join('?' for _ in state)})", tuple(state.values()))
        for i, message in enumerate(messages):
            chat, speaker = chats[i % 2], ('fan-a', 'fan-b')[i % 2]
            binding, contribution, digest, used = frames.get(message, (None, None, None, 0))
            status, assessment = ('record','complete') if used else ('pending','pending')
            db.execute('INSERT INTO nlp_report_sources VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (ref, message, chat, message_ref(ACCOUNT, chat, message), binding.source_version if binding else '0' * 64,
                 participant_ref(ACCOUNT, speaker), sent, status, assessment, 0, contribution, digest, expiry,
                 'inbound', conversation_ref(ACCOUNT, chat), 1, None, used, None, None))
            if used:
                phrase = phrases[i]
                db.execute('INSERT INTO nlp_report_findings VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (ref, message, 0, len(phrase), 'concept.synthetic', 'concept_mentions', phrase, None,
                     'sha256:' + _sha(phrase.encode()) if i < 30_000 else None, _sha(phrase.encode())))
        snapshot = db.execute("SELECT value FROM analytics_capacity WHERE name='snapshot_bytes'").fetchone()[0]
        assert 60 * 1024**2 <= snapshot <= 64 * 1024**2, snapshot
    with repository.database.transaction() as db:
        db.execute('UPDATE analytics_change_heads SET findings_store_id=? WHERE creator_account_id=?', (store, ACCOUNT))

    started = time.monotonic()
    with _sample_scale_phase('locator_schema_upgrade', path):
        projections = create_analytics_stores(projections_path=path, canonical_database=repository.database,
                                              retention_clock=lambda: now).projections
        upgraded = projections.database
    # Keep the WAL observable across the measured phases, including between transactions.
    with closing(projections), closing(upgraded.connect()):
        with upgraded.read_snapshot() as db:
            with pytest.raises(ReportReadUnavailable) as failure:
                _report_state(db, ref, fence, now)
            assert failure.value.maintain
        maintenance = ReportMaintenance(repository.database, projections, clock=lambda: cut)
        for phase in ('upgrade', 'reconstruction'):
            with _sample_scale_phase(f'locator_{phase}', path):
                result = maintenance.run(ACCOUNT)
            assert result.outcome == 'applied' and result.reconstructed and (result.sources, result.findings) == (count, records), result
            with upgraded.read_snapshot() as db:
                for table in ('nlp_subjects', 'nlp_subject_senders'):
                    assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == records
                assert db.execute('SELECT count(*) FROM nlp_subjects WHERE mentions=1 AND senders=1').fetchone()[0] == records
            print(f'{phase} wall_s={time.monotonic()-started:.3f} database_bytes={path.stat().st_size} '
                  f'wal_bytes={path.with_name(path.name+"-wal").stat().st_size} peak_process_bytes={_scale_peak_memory()}')
            started = time.monotonic()
            if phase == 'upgrade':
                with upgraded.transaction() as db:
                    db.execute("UPDATE nlp_report_state SET contract='needs-reconstruction'")


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
def test_oversized_conversation_scope_rebuilds_and_publishes_atomically(env, tmp_path, monkeypatch):
    from tests.test_recurring_report_route import PUBLICATION, report_client

    x = env(messages=())
    size = 100_001
    with x.repository.database.transaction() as db:
        for index in range(size):
            _insert_message(db, x.now, 0, 'chat-a', f'm-{index:06d}', 'fan-1', 'echo', 1, 'inbound', False)
        advance(db)
    initial = x.maintenance.run(ACCOUNT)
    assert (initial.outcome, initial.sources) == ('applied', size)
    with report_client(x, tmp_path / 'large-read', monkeypatch) as (client, _, __):
        def current():
            result = client.get(PUBLICATION)
            assert result.status_code == 200
            return result.json()['publication']['publication_id']

        prior = current()
        with x.repository.database.transaction() as db:
            db.execute("INSERT INTO analytics_change_requests VALUES(?,'conversation','chat-a',2,0)", (ACCOUNT,))
        assert current() == prior
        apply = x.maintenance._apply

        def publish(*args):
            assert current() == prior
            return apply(*args)

        with monkeypatch.context() as patch:
            patch.setattr(x.maintenance, '_apply', publish)
            replacement = x.maintenance.run(ACCOUNT)
        assert (replacement.outcome, replacement.reconstructed, replacement.sources) == ('applied', True, size)
        assert current() != prior
        with x.repository.database.transaction() as db:
            db.execute("UPDATE account_chats SET platform_user_id='replacement' WHERE creator_account_id=? AND chat_id='chat-a'", (ACCOUNT,))
        assert client.get(PUBLICATION).status_code == 503
        replacement = x.maintenance.run(ACCOUNT)
        assert (replacement.outcome, replacement.reconstructed, replacement.sources) == ('applied', True, size)
        assert current()
        with x.f.stores.projections.database.read() as db:
            assert tuple(db.execute('SELECT count(*),sum(participant) FROM nlp_report_sources').fetchone()) == (size, 0)


def test_reviewed_findings_and_preview_copy_uses_plain_sentences():
    components = ROOT / 'frontend/src/components/analytics'
    literal = (components / 'LiteralFindings.tsx').read_text(encoding='utf-8')
    preview = (components / 'TextAnalysisPreviews.tsx').read_text(encoding='utf-8')
    assert "row.label_status === 'id_only' ? 'Unknown type' : row.display_label" in literal
    assert 'Showing the category ID.' not in literal
    assert 'Ranked across the whole sample.' not in preview
    for sentence in (
        'Display label unavailable. Showing the original category ID.',
        'Not all messages were fully read.',
        'Finish setup to start a new preview.',
        'The original request is pending or running. Check its status before trying again.',
        'The completed assessment found nothing to show. The preview is still available.',
        'The assessment was incomplete and found nothing to show. The preview is still available.',
        'The selected output exceeded its limit. The app discarded the output. The preview is still available.',
    ):
        assert sentence in preview


@contextmanager
def _sample_scale_phase(phase, path):
    from threading import Event, Thread
    import time

    wal = path.with_name(path.name + '-wal')
    start_bytes = _scale_peak_memory(current=True)
    peak_memory, peak_wal = start_bytes, 0
    stop = Event()

    def sample():
        nonlocal peak_memory, peak_wal
        peak_memory = max(peak_memory, _scale_peak_memory(current=True))
        try:
            peak_wal = max(peak_wal, wal.stat().st_size)
        except FileNotFoundError:
            pass

    def watch():
        while not stop.wait(.01):
            sample()

    sample()
    worker = Thread(target=watch)
    started = time.monotonic()
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()
        sample()
        print(f'{phase} wall_s={time.monotonic()-started:.3f} start_resident_bytes={start_bytes} '
              f'peak_resident_bytes={peak_memory} peak_wal_bytes={peak_wal}')


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
def test_many_subjects_per_saved_result_and_ordered_rollup_pages(contribution_data, monkeypatch):
    from app.analytics import nlp_literals
    from app.analytics.nlp_recovery import _binding
    from app.analytics.nlp_report_read import _seek
    from app.analytics.opaque_refs import participant_ref
    from app.persistence.findings_selection import select_in
    from tests.test_recurring_mentions_preview import mentions_only

    f, repository, template, _, joint, _, policy = contribution_data
    profile = mentions_only(joint)
    template = template.model_copy(update={'algorithm_profile_sha256': profile.identity_digest()})
    account, fan, chat = account_ref(ACCOUNT), 'scale-correspondent', 'scale-conversation'
    now = f.clock.now
    records, per_result = 64, 512
    sources = [(f'wide-{position:03d}', chat) for position in range(records)]
    with _sample_scale_phase('seed_sources', repository.database.path), repository.database.transaction() as db:
        db.execute('DELETE FROM account_messages WHERE creator_account_id=?', (ACCOUNT,))
        _insert_chat(db, now, chat, fan)
        for index, (message, _) in enumerate(sources):
            text = ' '.join(f'w{index:02x}{slot:03x}' for slot in range(per_result))
            _insert_message(db, now, index, chat, message, fan, text, 1, 'inbound', False)
        advance(db)
    with _sample_scale_phase('seal_records', repository.database.path):
        refs, _ = _scale_seal(repository, template, profile, policy, f.source, sources,
                              mentions_per_result=per_result)
    with repository.database.transaction() as db:
        select_in(db, template.installation_id, ACCOUNT, profile.identity_digest(), intent=str(uuid4()),
                  binding=_binding(refs, None, nlp_literals._POLICY_BYTES, template.organization_id))
    maintenance = ReportMaintenance(repository.database, f.stores.projections, clock=lambda: now.timestamp())
    for method, phase, path in (('_rebuild_rows', 'derive_publication', repository.database.path),
                                ('_apply', 'write_publication', f.stores.projections.database.path)):
        original = getattr(maintenance, method)

        def measured(*args, original=original, phase=phase, path=path):
            with _sample_scale_phase(phase, path):
                return original(*args)

        def measured_pages(*args, original=original, phase=phase, path=path):
            with _sample_scale_phase(phase, path):
                yield from original(*args)

        monkeypatch.setattr(maintenance, method, measured_pages if method == '_rebuild_rows' else measured)
    with closing(f.stores.projections.database.connect()):
        result = maintenance.run(ACCOUNT)
    assert (result.outcome, result.sources, result.findings) == ('applied', records, records * per_result)
    with f.stores.projections.database.read_snapshot() as db:
        assert db.execute('SELECT count(*) FROM nlp_subjects WHERE mentions=1 AND senders=1').fetchone()[0] == records * per_result
        exact = db.execute('SELECT message_id,count(DISTINCT subject_id) FROM nlp_report_findings GROUP BY message_id')
        assert dict(exact) == {message: per_result for message, _ in sources}
        bound = (account, participant_ref(ACCOUNT, fan))
        query = ('SELECT last_seen,subject_id FROM nlp_subject_senders INDEXED BY nlp_subjects_by_sender '
                 'WHERE account_ref=? AND speaker_ref=?')
        fields = (('last_seen', True), ('subject_id', False))

        class OrderedRead:
            def execute(self, sql, params):
                plans = [row[-1] for row in db.execute('EXPLAIN QUERY PLAN ' + sql, params)]
                assert plans and all('SEARCH' in plan and 'nlp_subjects_by_sender' in plan
                                     and 'TEMP B-TREE' not in plan for plan in plans), plans
                return db.execute(sql, params)

        limit = 5
        tail = list(db.execute(query + ' ORDER BY last_seen ASC,subject_id DESC LIMIT ?', (*bound, limit+1)))
        first = list(_seek(OrderedRead(), query, bound, fields, None, limit))
        last = list(_seek(OrderedRead(), query, bound, fields, tuple(tail[-1]), limit))
        assert len(first) == len(last) == limit
        assert [tuple(entry) for entry in last] == [tuple(entry) for entry in reversed(tail[:-1])]
        assert first[-1]['last_seen'] > last[0]['last_seen']


@pytest.mark.parametrize('fault', ['missing-receipt', 'receipt-digest', 'job-contribution'])
def test_legacy_origin_requires_matching_receipt_and_job(env, fault):
    from app.persistence.committed_results import ResultReader

    x = env(messages=(MESSAGES[0],), legacy=True)
    drain(x)
    with x.repository.database.transaction() as db:
        job, contribution = db.execute('SELECT job_id,contribution_id FROM knowledge_contributions').fetchone()
        table = 'knowledge_jobs' if fault == 'job-contribution' else 'text_analysis_intents'
        changed = {'receipt-digest': ('spec_sha256', 'f' * 64), 'job-contribution': ('contribution_id', str(uuid4()))}
        replacement = changed.get(fault)
        columns = ','.join(f"'{replacement[1]}' AS {row['name']}" if replacement and row['name'] == replacement[0]
                           else row['name'] for row in db.execute(f'PRAGMA main.table_info({table})'))
        where = ' WHERE 0' if fault == 'missing-receipt' else ''
        db.execute(f'CREATE TEMP VIEW {table} AS SELECT {columns} FROM main.{table}{where}')
        origin = ResultReader(db).locate(contribution)
        reason = 'knowledge_job_corrupt' if fault == 'job-contribution' else 'knowledge_receipt_invalid'
        assert origin.error == reason
        db.execute(f'DROP VIEW temp.{table}')


def test_cleaned_compact_child_with_invalid_receipt_is_reported(env):
    x = env(messages=(MESSAGES[0],))
    drain(x)
    with x.repository.database.transaction() as db:
        job_id = db.execute('SELECT job_id FROM knowledge_seals').fetchone()[0]
        assert db.execute('SELECT 1 FROM knowledge_jobs WHERE job_id=?', (job_id,)).fetchone() is None
        db.execute("UPDATE text_analysis_intents SET state='running' WHERE job_id=?", (job_id,))
    result = x.maintenance.run(ACCOUNT)
    assert result.outcome == 'applied'
    with x.f.stores.projections.database.read() as db:
        assert tuple(db.execute('SELECT status,invalid_reason FROM nlp_report_sources').fetchone()) == (
            'invalid', 'knowledge_receipt_invalid')


def test_receipt_state_alone_invalidates_published_report(env):
    from app.analytics.nlp_report_read import ReportReadUnavailable, _canonical, _report_state

    x = env(messages=(MESSAGES[0],))
    drain(x)
    maintained(x, x.cut)
    assert not dirty(x)
    with x.repository.database.transaction() as db:
        receipt = db.execute("SELECT job_id,state,terminal_reason FROM text_analysis_intents WHERE state='committed'").fetchone()
        before = _safety(db)
        db.execute("UPDATE text_analysis_intents SET state='running' WHERE job_id=?", (receipt['job_id'],))
        assert db.execute('SELECT terminal_reason FROM text_analysis_intents WHERE job_id=?',
                          (receipt['job_id'],)).fetchone()[0] == receipt['terminal_reason']
        assert _safety(db)[ACCOUNT] == before[ACCOUNT] + 1
    assert [(kind, key) for kind, key, *_ in dirty(x)] == [('message', MESSAGES[0][1])]
    with x.repository.database.read_snapshot() as db:
        canonical = _canonical(db, ACCOUNT, {})
    with x.f.stores.projections.database.read_snapshot() as db:
        with pytest.raises(ReportReadUnavailable) as unavailable:
            _report_state(db, account_ref(ACCOUNT), canonical, x.now)
        assert unavailable.value.code == 'report_waiting_for_capture'


def test_conversation_subjects_scale_and_as_of(tmp_path, env, monkeypatch):
    # Keep the same mix of hits on the last subject at both sizes.
    _check_conversation_subjects(tmp_path, env, monkeypatch, (1_000, 1_600))


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
def test_conversation_subjects_and_as_of_at_scale(tmp_path, env, monkeypatch):
    _check_conversation_subjects(tmp_path, env, monkeypatch, (1_000, 100_000))


def _check_conversation_subjects(tmp_path, env, monkeypatch, sizes):
    from app.analytics import nlp_report_read, recurring_mentions
    from app.analytics.canonical_source import EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.opaque_refs import participant_ref
    from tests.test_recurring_report_route import CONVERSATION_SUBJECTS, REPORT, SUBJECTS_REQUEST, _pin, report_client

    assert EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT == 128
    messages = [
        ('chat-b', 'second', 'fan-2', 'ping', 63, 'inbound', False),
        ('chat-a', 'target', 'fan-1', 'ping ping', 60, 'inbound', False),
        ('chat-a', 'target-2', 'fan-1', 'ping', 60.3, 'inbound', False),
        ('chat-a', 'target-3', 'fan-1', 'ping', 60.6, 'inbound', False),
        ('chat-a', 'prior', 'fan-1', 'synthetic', 61, 'inbound', False),
    ]
    messages.extend(('chat-a', f'next-{i}', ACCOUNT if i == 21 else 'fan-1', 'synthetic', 60 - i,
                     'outbound' if i == 21 else 'inbound', False) for i in range(1, 23))
    x = env(messages=messages)
    drain(x)
    maintained(x, x.cut)
    fan = participant_ref(ACCOUNT, 'fan-1')
    report_account = account_ref(ACCOUNT)
    projection = x.f.stores.projections.database
    with projection.transaction() as db:
        filler_subject = db.execute("INSERT INTO nlp_subjects(account_ref,key) VALUES(?,'synthetic')",
                                    (report_account,)).lastrowid

    full_reads = []
    timestamp_work = []
    read = recurring_mentions.read_transaction_evidence
    context = x.f.source.evidence_context_locations

    def counted_read(*args, **kwargs):
        full_reads.append(args[2])
        return read(*args, **kwargs)

    def counted_context(db, account, location, before, after, budget, **kwargs):
        start = budget.records_examined
        result = context(db, account, location, before, after, budget, **kwargs)
        timestamp_work.append(budget.records_examined - start)
        return result

    monkeypatch.setattr(recurring_mentions, 'read_transaction_evidence', counted_read)
    monkeypatch.setattr(x.f.source, 'evidence_context_locations', counted_context)

    bounds = nlp_report_read.bounded_sql
    vm_steps = []

    @contextmanager
    def measured_bounds(connection, budget):
        count = 0

        def tick():
            nonlocal count
            count += 1
            if count % 100 == 0:
                budget.check()
            return 0

        with bounds(connection, budget):
            connection.set_progress_handler(tick, 1)
            yield
        vm_steps.append(count)

    steps = {}
    page_steps = {}
    grouped_steps = {}
    earlier_steps = {}
    continuation_steps = {}
    previous = len(messages)
    for size in sizes:
        older = (x.now - timedelta(days=62)).isoformat()
        with x.repository.database.transaction() as db:
            db.execute("""
                WITH RECURSIVE filler(n) AS (SELECT ? UNION ALL SELECT n+1 FROM filler WHERE n+1<?)
                INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,
                    text,sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
                SELECT ?,printf('filler-%06d',n),'chat-a','fan-1','synthetic',?,'inbound','fixture',1,n,0,?
                FROM filler
                """, (previous, size, ACCOUNT, older, x.now.isoformat()))
        with projection.transaction() as db:
            db.execute("""
                WITH RECURSIVE filler(n) AS (SELECT ? UNION ALL SELECT n+1 FROM filler WHERE n+1<?)
                INSERT INTO nlp_report_sources
                SELECT ?,printf('filler-%06d',n),'chat-a',printf('fixture-%06d',n),'version',?,?,
                       'record','complete',0,'result','digest','inbound','conversation',1,'complete',1,NULL,NULL,?
                FROM filler
                """, (previous, size, report_account, fan, datetime.fromisoformat(older).timestamp(), (x.now + timedelta(days=28)).timestamp()))
            db.execute("""
                INSERT INTO nlp_report_findings
                SELECT account_ref,message_id,0,9,'concept.synthetic','concept_mentions','synthetic',NULL,?,
                       sent_at,speaker_ref,participant FROM nlp_report_sources
                WHERE account_ref=? AND message_id BETWEEN ? AND ?
                """, (filler_subject, report_account, f'filler-{previous:06d}', f'filler-{size - 1:06d}'))
        previous = size
        full_reads.clear()
        timestamp_work.clear()
        with report_client(x, tmp_path / f'session-{size}', monkeypatch) as (client, _, __):
            pin = _pin(client)
            batches = []
            read_batch = nlp_report_read.read_report_evidence

            def counted_batch(db, owner, locations, budget, **options):
                batches.append(len(locations))
                return read_batch(db, owner, locations, budget, **options)

            with monkeypatch.context() as patch:
                vm_steps.clear()
                patch.setattr(nlp_report_read, 'bounded_sql', measured_bounds)
                patch.setattr(nlp_report_read, 'read_report_evidence', counted_batch)
                response = client.get(REPORT, params=dict(pin, row_limit=1, evidence_limit=2))
            assert response.status_code == 200
            grouped = response.json()
            assert len(vm_steps) == 6 and batches == [3]
            grouped_steps[size] = sum(vm_steps)
            print(f'Grouped messages size={size}: {sum(vm_steps)} VM steps, {len(batches)} canonical batch')
            latest = grouped['evidence_page']['items']
            assert len(latest) == 2 and grouped['row_page']['items'][0]['preview'] in latest
            newer = next(item for item in latest if item['speaker_ref'] == fan)
            assert newer['additional_messages'] == 2
            earlier = dict(pin, subject_id=grouped['subject_id'], expected_normalization_sha256=grouped['normalization_sha256'],
                           speaker_ref=fan, evidence_limit=1)
            first = client.get(REPORT, params=earlier).json()['evidence_page']
            assert first['total'] == 2 and first['has_more']
            continuation = dict(earlier, evidence_cursor=first['next_cursor'])
            last = client.get(REPORT, params=continuation).json()['evidence_page']
            assert not last['has_more']
            assert newer['reference']['sent_at'] > first['items'][0]['reference']['sent_at'] > last['items'][0]['reference']['sent_at']
            other = next(item for item in latest if item['speaker_ref'] != fan)
            assert client.get(REPORT, params=dict(continuation, speaker_ref=other['speaker_ref'])).status_code == 422

            params = dict(SUBJECTS_REQUEST, conversation_id='chat-a', row_limit=1)
            with monkeypatch.context() as patch:
                vm_steps.clear()
                patch.setattr(nlp_report_read, 'bounded_sql', measured_bounds)
                response = client.get(CONVERSATION_SUBJECTS, params=params)
            assert response.status_code == 200
            report = response.json()
            row, = report['row_page']['items']
            mentions = row['mentions']
            assert report['row_page']['has_more'] and row['earlier'] is None
            assert report['reading'] == {'complete': True, 'unread': 0, 'messages': None, 'paused': False}
            assert len(vm_steps) == 6
            page_steps[size] = sum(vm_steps)
            assert len(full_reads) == 3
            assert len(timestamp_work) == 3 and max(timestamp_work) <= 128
        assert len(mentions) == 3 and all(mention['next']['state'] == 'not_within' for mention in mentions)
        with projection.read() as db:
            # The other subject is in every added message of this fan.
            subject = report_account, fan, filler_subject
            newest = next(recurring_mentions._mentions(db, *subject))
            (earlier, first), earlier_steps[size] = _measured_sqlite(db, lambda: (
                list(recurring_mentions._mentions(db, *subject, (newest['sent_at'], newest['message_id']))),
                recurring_mentions._first_seen(db, *subject)))
            assert len(earlier) == 3 and first == newest['sent_at']
        print(f'Complete page size={size}: {page_steps[size]} VM steps across six snapshots, '
              f'{earlier_steps[size]} for three earlier messages')

        database = ProjectionsDatabase(tmp_path / f'fan-subjects-{size}.sqlite3')
        with database.transaction() as db:
            account = _synthetic_subjects(db, size)
            class RollupRows(list):
                def fetchone(self):
                    return self[0] if self else None

            class CountRollups:
                rows = 0

                def execute(self, sql, params):
                    result = RollupRows(db.execute(sql, params))
                    if 'FROM nlp_subject_senders' in sql or sql.startswith('SELECT subject_id,last_seen,occurrences,messages '):
                        self.rows += len(result)
                    return result

            for limit in (1, 20):
                first = CountRollups()
                (rows, cursor), steps[size, limit] = _measured_sqlite(
                    db, lambda: recurring_mentions._read_subjects(first, account, 'fan-0', None, limit))
                assert first.rows == limit + 1
                assert len(rows) == limit and cursor
                assert all(1 <= len(hits) <= 3 for _, hits in rows)
                counted = CountRollups()
                (after, _), continuation_steps[size, limit] = _measured_sqlite(
                    db, lambda: recurring_mentions._read_subjects(counted, account, 'fan-0', cursor, limit))
                assert counted.rows == limit + 1
                assert {row['subject_id'] for row, _ in rows}.isdisjoint(row['subject_id'] for row, _ in after)
                assert cursor == (rows[-1][0]['last_seen'], rows[-1][0]['subject_id'])
                if limit == 1:
                    pinned_cursor = cursor
                    pinned_subject = after[0][0]['subject_id']

            def as_of():
                return list(map(tuple, db.execute(
                    'SELECT subject_id,message_id,sent_at,span_start,span_end,literal_key '
                    'FROM nlp_report_findings INDEXED BY nlp_report_subject_fan '
                    'WHERE account_ref=? AND speaker_ref=? AND participant=1 AND subject_id IS NOT NULL AND sent_at<=? '
                    'ORDER BY subject_id,sent_at DESC,message_id,span_start,span_end', (account, 'fan-0', size - 1))))

            before = as_of()
            new_subject = db.execute("INSERT INTO nlp_subjects(account_ref,key) VALUES(?,'key-new')", (account,)).lastrowid
            for index, subject_id in enumerate((pinned_cursor[1], new_subject)):
                message_id = f'later-{index}'
                db.execute("INSERT INTO nlp_report_sources SELECT account_ref,?,conversation_id,?,source_version,"
                           "speaker_ref,?,status,coverage,unrepresentable,contribution_id,record_sha256,"
                           "direction,conversation_ref,participant,topic_coverage,record_bytes,invalid_reason,invalid_scope_revision,valid_until "
                           "FROM nlp_report_sources WHERE account_ref=? AND message_id='m-000000'",
                           (message_id, message_id, float(size), account))
                db.execute("INSERT INTO nlp_report_findings SELECT account_ref,?,span_start,span_end,category_id,task,"
                           "(SELECT key FROM nlp_subjects WHERE id=?),reason,?,?,speaker_ref,participant "
                           "FROM nlp_report_findings WHERE account_ref=? AND message_id='m-000000'",
                           (message_id, subject_id, subject_id, float(size), account))
            assert before and as_of() == before
            after_insert, _ = recurring_mentions._read_subjects(db, account, 'fan-0', pinned_cursor, 1)
            assert [row['subject_id'] for row, _ in after_insert] == [pinned_subject]
            tied, tied_cursor = recurring_mentions._read_subjects(db, account, 'fan-0', None, 1)
            assert tied[0][0]['last_seen'] == float(size)
            resumed, _ = recurring_mentions._read_subjects(db, account, 'fan-0', tied_cursor, 1)
            assert resumed[0][0]['subject_id'] == new_subject and resumed[0][0]['last_seen'] == float(size)

    assert max(grouped_steps.values()) <= 1.25 * min(grouped_steps.values())
    assert max(page_steps.values()) <= 1.25 * min(page_steps.values())
    assert max(earlier_steps.values()) <= 1.25 * min(earlier_steps.values())
    for label, measured in (('first', steps), ('continuation', continuation_steps)):
        for limit in (1, 20):
            small, large = (measured[size, limit] for size in sizes)
            print(f'Fan subjects {label} limit={limit}: {small} vs {large} VM steps')
            assert max(small, large) <= 1.25 * min(small, large)

def test_publication_heads_follow_alternate_report_writes_and_rollback(env):
    from app.analytics.publication_events import publication_heads
    x = env()
    db = x.f.stores.projections.database
    before = publication_heads(db, ACCOUNT, now=x.cut)
    calls = []
    with db.observe_commits(lambda: calls.append(publication_heads(db, ACCOUNT, now=x.cut))):
        maintained(x, x.cut)
        current = publication_heads(db, ACCOUNT, now=x.cut)
        assert current["findings"] != before["findings"]
        assert current.keys() == before.keys() == {"findings"}
        assert current in calls
        calls.clear()
        with pytest.raises(RuntimeError):
            with db.transaction() as writer:
                writer.execute('DELETE FROM nlp_report_state WHERE account_ref=?', (account_ref(ACCOUNT),))
                raise RuntimeError()
        assert not calls and publication_heads(db, ACCOUNT, now=x.cut) == current
        with db.transaction() as writer:
            writer.execute('UPDATE nlp_report_state SET complete=0 WHERE account_ref=?', (account_ref(ACCOUNT),))
        assert calls[-1]["findings"] != current["findings"]
        assert calls[-1].keys() == current.keys()
        with db.transaction() as writer:
            writer.execute('DELETE FROM nlp_report_state WHERE account_ref=?', (account_ref(ACCOUNT),))
        assert calls[-1] == before

def test_publication_heads_expire_a_finding_without_another_write(env):
    from app.analytics.publication_events import publication_heads

    x = env()
    maintained(x, x.cut)
    db = x.f.stores.projections.database
    with db.transaction() as writer:
        writer.execute("UPDATE nlp_report_state SET earliest_expiry=?", (x.cut,))
    dues = []
    before = publication_heads(db, ACCOUNT, now=x.cut - 1, schedule=dues.append)
    after = publication_heads(db, ACCOUNT, now=x.cut, schedule=dues.append)
    assert dues == [1]
    assert before.keys() == after.keys() == {"findings"}
    assert before["findings"] != after["findings"]
