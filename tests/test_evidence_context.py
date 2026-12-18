"""Bounded exact-source neighborhoods and report admission."""
from uuid import uuid4
from datetime import timedelta
import json

import pytest
from pydantic import ValidationError

from app.analytics.evidence import EvidenceUnavailable
from app.analytics.evidence_contracts import EvidenceContextRequest, ResolvedEvidenceContext
from app.analytics.errors import ProjectionUnavailable
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.query_contracts import SourceSpan
from app.analytics.query_execution import QuestionBudget, QuestionCancelled, QuestionLimitExceeded, QuestionLimits
from tests.test_analytics_evidence import (ACCOUNT, LOCATION, NOW, TEXT, policy, prepared, stored)  # noqa: F401
from tests.test_history_kind_adoption import synthetic_kind
from app.analytics import evidence_context
from app.models.question_evidence import ReportEvidenceReference
from tests.test_recurring_report_route import EVIDENCE, REPORT, _pin, report_client
from tests.test_report_maintenance import authority_basis, drain, env, maintained  # noqa: F401

pytestmark = pytest.mark.ci_tier('integration')


def insert(db, name, at, text='Nearby text', *, epoch=1, sequence=1):
    db.execute("""INSERT INTO account_messages(
        creator_account_id,message_id,chat_id,sender_platform_user_id,text,sent_at,direction,
        content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
        VALUES (?,?,?,'synthetic-participant',?,?,'inbound','synthetic-hash',?,?,0,?)""",
        (ACCOUNT, name, LOCATION.conversation_id, text, at, epoch, sequence, NOW.isoformat()))


def context_plan(reference, **changes):
    ref = ReportEvidenceReference(**(reference if isinstance(reference, dict) else reference.model_dump()),
                                  report_publication=uuid4().hex)
    return EvidenceContextRequest(reference=ref, request_version='analytics-findings-request.v1',
                                  expected_publication_id=ref.report_publication, **changes)


def resolve(stored, resolver, reference, source, **changes):
    from app.analytics.evidence import _safe_errors
    budget = QuestionBudget(QuestionLimits(max_records=128, wall_clock_ms=5000))
    plan = context_plan(reference, **changes)
    with _safe_errors():
        with stored.database.read_snapshot() as db:
            page = evidence_context.neighbors(db, source, ACCOUNT, LOCATION, plan, resolver._clock(), budget)
        with stored.database.read_snapshot() as db:
            return evidence_context.verify_neighbors(db, ACCOUNT, plan, page, resolver._clock(), budget)


def test_exact_unicode_anchor_bounded_neighbors_and_unchanged_registration(stored):
    with stored.database.transaction() as db:
        for number in range(-6, 7):
            if number:
                insert(db, f'neighbor-{number:+03}', (NOW - timedelta(hours=1) + timedelta(minutes=number)).isoformat())
    resolver, ref, source = prepared(stored, span=SourceSpan(start=1, end=2))
    entries = dict(resolver._entries)
    response = resolve(stored, resolver, ref, source)
    assert len(response.items) == 11 and response.anchor_index == 5
    assert response.has_earlier_stored_items and response.has_later_stored_items
    anchor = response.items[response.anchor_index]
    assert anchor.reference.model_dump(exclude={'report_publication'}) == ref.model_dump() and anchor.text == TEXT
    assert anchor.browser_span == SourceSpan(start=1, end=3)
    assert all(item.reference.span is None and item.browser_span is None
               for i, item in enumerate(response.items) if i != response.anchor_index)
    assert dict(resolver._entries) == entries
    assert all(resolver._entries[key] is value for key, value in entries.items())
    assert 'location' not in response.model_dump_json() and 'conversation_id' not in response.model_dump_json()
    point = resolve(stored, resolver, ref, source, before=0, after=0)
    assert len(point.items) == 1 and point.anchor_index == 0
    assert point.has_earlier_stored_items and point.has_later_stored_items


def test_offset_precision_and_canonical_ties_have_one_instant_order(stored):
    with stored.database.transaction() as db:
        db.execute('UPDATE account_messages SET sent_at=? WHERE creator_account_id=? AND message_id=?',
            ('2026-09-18T11:00:00.000200+00:00', ACCOUNT, LOCATION.message_id))
        insert(db, 'earlier', '2026-09-18T13:00:00.000100+02:00')
        insert(db, 'same-before', '2026-09-18T11:00:00.000200Z', sequence=0)
        insert(db, 'same-after', '2026-09-18T07:00:00.000200-04:00', epoch=2)
        insert(db, 'later', '2026-09-18T11:00:00.0003000Z', 'Platform notice')
        db.execute('UPDATE account_messages SET event_kind_json=? WHERE creator_account_id=? AND message_id=?',
                   (json.dumps(synthetic_kind('non_message_event', LOCATION.conversation_id)), ACCOUNT, 'later'))
    resolver, ref, source = prepared(stored)
    response = resolve(stored, resolver, ref, source)
    assert [item.text for item in response.items] == ['Nearby text', 'Nearby text', TEXT, 'Nearby text', 'Platform notice']
    assert response.anchor_index == 2
    assert [item.reference.sent_at for item in response.items] == sorted(item.reference.sent_at for item in response.items)
    assert not response.has_earlier_stored_items and not response.has_later_stored_items


@pytest.mark.parametrize('field,value', [('before', True), ('after', '1'), ('before', -1), ('after', 6),
    ('expected_publication_id', True), ('request_version', 'unknown'), ('expected_generation', 2**53),
    ('expected_generation', '1'), ('expected_projection_digest', 'bad'), ('extra', 1)])
def test_context_request_is_closed_and_strict(field, value):
    reference = {'account_ref': 'a1:'+'a'*64, 'conversation_ref': 'c1:'+'b'*64,
        'message_ref': 'm1:'+'c'*64, 'source_revision': 1, 'source_version_digest': 'sha256:'+'d'*64,
        'sent_at': NOW.isoformat(), 'span': None}
    document = context_plan(reference).model_dump(mode='json')
    document[field] = value
    with pytest.raises(ValidationError):
        EvidenceContextRequest.model_validate(document)


@pytest.mark.parametrize('text', ['\0' * 65537, '\U0001f600' * 65536], ids=['message-bound', 'response-bound'])
def test_context_refuses_full_message_and_encoded_response_overflow(stored, text):
    with stored.database.transaction() as db:
        for number in range(1, 7):
            insert(db, f'large-{number}', (NOW - timedelta(hours=1, minutes=number)).isoformat(), text)
    resolver, ref, source = prepared(stored)
    with pytest.raises(EvidenceUnavailable):
        resolve(stored, resolver, ref, source)


def test_dense_time_bucket_refuses_within_record_budget(stored):
    with stored.database.transaction() as db:
        for number in range(100):
            insert(db, f'dense-{number:03}', (NOW - timedelta(hours=1)).isoformat())
    resolver, ref, source = prepared(stored)
    with pytest.raises(QuestionLimitExceeded):
        resolve(stored, resolver, ref, source)
    assert not hasattr(source._question_scope_local, 'connection')


def test_old_tail_is_skipped_by_utc_index_and_selection_never_materializes_thread(stored, monkeypatch):
    with stored.database.transaction() as db:
        for number in range(2000):
            insert(db, f'old-{number:04}', (NOW - timedelta(days=100, seconds=number)).isoformat())
        insert(db, 'recent', (NOW - timedelta(minutes=30)).isoformat())
        plan = db.execute("""EXPLAIN QUERY PLAN SELECT julianday(sent_at) FROM account_messages
            INDEXED BY account_messages_context WHERE creator_account_id=? AND chat_id=? AND is_deleted=0
            AND julianday(sent_at)>?
            ORDER BY julianday(sent_at) ASC LIMIT 1""", (ACCOUNT, LOCATION.conversation_id, 0)).fetchall()
        description = ' '.join(str(row[-1]) for row in plan)
        assert 'SEARCH' in description and 'account_messages_context' in description and 'TEMP B-TREE' not in description
    resolver, ref, source = prepared(stored)
    monkeypatch.setattr(source, 'conversation_read_model', lambda *a, **k: pytest.fail('whole conversation read'))
    response = resolve(stored, resolver, ref, source)
    assert len(response.items) == 2 and response.anchor_index == 0
    assert not response.has_earlier_stored_items


@pytest.mark.parametrize('fault', ['edit', 'delete', 'expiry'])
def test_neighbor_change_or_retention_during_selection_refuses(stored, monkeypatch, fault):
    with stored.database.transaction() as db:
        insert(db, 'neighbor', (NOW - timedelta(minutes=50)).isoformat())
    resolver, ref, source = prepared(stored)
    original = source.evidence_context_locations
    def select(*args, **kwargs):
        result = original(*args, **kwargs)
        if fault == 'expiry':
            resolver._clock = lambda: NOW + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS)
        else:
            with stored.database.transaction() as db:
                db.execute('UPDATE account_messages SET '+('text=?' if fault == 'edit' else 'is_deleted=?')+
                           ' WHERE creator_account_id=? AND message_id=?',
                           ('Changed' if fault == 'edit' else 1, ACCOUNT, 'neighbor'))
        return result
    monkeypatch.setattr(source, 'evidence_context_locations', select)
    with pytest.raises((EvidenceUnavailable, ProjectionUnavailable)):
        resolve(stored, resolver, ref, source)


def test_neighbor_retention_is_rechecked_while_anchor_lease_is_still_valid(stored):
    from app.analytics.historical_derivation import historical_retention_cutoff

    with stored.database.transaction() as db:
        insert(db, 'expiring-neighbor', (historical_retention_cutoff(NOW) + timedelta(seconds=1)).isoformat())
    clock = [NOW]
    resolver, ref, source = prepared(stored, clock=lambda: clock[0])
    budget = QuestionBudget(QuestionLimits(max_records=128, wall_clock_ms=5000))
    request = context_plan(ref)
    with stored.database.read_snapshot() as db:
        page = evidence_context.neighbors(db, source, ACCOUNT, LOCATION, request, NOW, budget)
    assert len(page[0]) == 2
    clock[0] += timedelta(seconds=2)
    assert next(iter(resolver._entries.values())).expires_at > clock[0]
    with stored.database.read_snapshot() as db, pytest.raises(EvidenceUnavailable):
        evidence_context.verify_neighbors(db, ACCOUNT, request, page, clock[0], budget)


CONTEXT = EVIDENCE + '/context'


def registered(client):
    params = _pin(client)
    report = client.get(REPORT, params=params).json()
    return dict(params, reference=report['evidence_page']['items'][0]['reference'])


def test_authenticated_context_reuses_the_anchor_without_registering_neighbors(env, tmp_path, monkeypatch):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, scheduled, _):
        request = registered(client)
        response = client.post(CONTEXT, json=request)
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        result = ResolvedEvidenceContext.model_validate(response.json())
        assert result.schema_version == 'analytics-evidence-context.v2'
        assert result.reference.model_dump(mode='json') == request['reference']
        assert result.items[result.anchor_index].reference == result.reference
        assert 'location' not in response.json()['items'][0]
        for changes in ({'before': True}, {'after': '1'}, {'expected_generation': 2**53},
                        {'expected_generation': '1'}, {'location': {}}, {'before': 6}):
            refused = client.post(CONTEXT, json=request | changes)
            assert refused.status_code == 422 and refused.headers['cache-control'] == 'no-store'
        assert client.post(CONTEXT + '?extra=1', json=request).status_code == 422
        assert client.post(CONTEXT, content='{"before":0,"before":1}',
                           headers={'Content-Type': 'application/json'}).status_code == 422
        assert client.post(CONTEXT, json=request, headers={'x-csrf-token': 'wrong'}).status_code == 403
        with monkeypatch.context() as patch:
            patch.setattr('app.api.security._development_context_allowed', lambda: False)
            assert client.post(CONTEXT, json=request, headers={'Origin': 'https://example.invalid'}).status_code == 403
        neighbor = next(item for item in result.items if item.reference != result.reference)
        assert client.post(EVIDENCE, json=neighbor.reference.model_dump(mode='json')).status_code == 404
        assert not scheduled


@pytest.mark.parametrize('fault', ['publication', 'source', 'account', 'lease'])
def test_forged_context_refuses_before_neighbor_selection(env, tmp_path, monkeypatch, fault):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        request = registered(client)
        if fault == 'publication':
            request['expected_publication_id'] = uuid4().hex
        elif fault == 'source':
            request['reference']['source_version_digest'] = 'sha256:' + 'f' * 64
        elif fault == 'account':
            request['reference']['account_ref'] = 'a1:' + 'f' * 64
        else:
            assert client.delete(EVIDENCE).status_code == 204
        monkeypatch.setattr(evidence_context, 'neighbors', lambda *a: pytest.fail('unauthorized selection'))
        assert client.post(CONTEXT, json=request).status_code in (404, 422, 503)


@pytest.mark.parametrize('fault', ['publication', 'cancel', 'deadline', 'edit', 'delete', 'expiry'])
def test_context_final_checks_after_selection(env, tmp_path, monkeypatch, fault):
    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        request = registered(client)
        original = evidence_context.neighbors
        selected = []

        def race(db, source, account, location, plan, now, budget, **kwargs):
            page = original(db, source, account, location, plan, now, budget, **kwargs)
            selected.append(True)
            if fault == 'cancel':
                raise QuestionCancelled()
            if fault == 'deadline':
                budget._deadline = budget._clock()
            elif fault == 'expiry':
                x.f.clock.now += timedelta(days=31)
            elif fault == 'publication':
                with x.f.stores.database.transaction() as writer:
                    writer.execute('UPDATE nlp_report_state SET publication_id=?', (uuid4().hex,))
            else:
                neighbor = next(item for item in page[0] if item.location != location)
                with x.repository.database.transaction() as writer:
                    column, value = ('text', 'changed') if fault == 'edit' else ('is_deleted', 1)
                    writer.execute(f'UPDATE account_messages SET {column}=? WHERE message_id=?',
                                   (value, neighbor.location.message_id))
            return page

        monkeypatch.setattr(evidence_context, 'neighbors', race)
        status = client.post(CONTEXT, json=request).status_code
        assert status in (404, 503)
        assert selected == [True]
        assert not hasattr(x.f.source._question_scope_local, 'connection')
        assert not hasattr(x.f.source._question_scope_local, 'lease')
        from app.services.insights_service import analytics_runtime
        resources = analytics_runtime().questions
        assert resources._slots.acquire(blocking=False) and resources._slots.acquire(blocking=False)
        resources._slots.release()
        resources._slots.release()



def test_context_timestamp_budget_caps_dense_buckets(stored):
    from app.analytics.canonical_source import EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT

    _, _, source = prepared(stored)
    with stored.database.transaction() as db:
        for index in range(2 * EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT):
            insert(db, f'dense-{index:04}', (NOW - timedelta(minutes=10)).isoformat())

    budget = QuestionBudget(QuestionLimits(max_records=70_000, wall_clock_ms=5_000))
    with stored.database.read_snapshot() as db, pytest.raises(QuestionLimitExceeded):
        source.evidence_context_locations(
            db, ACCOUNT, LOCATION, 0, 20, budget, cutoff=NOW - timedelta(days=90), now=NOW)
    assert budget.records_examined <= EVIDENCE_CONTEXT_TIMESTAMP_ROW_LIMIT


@pytest.mark.parametrize('replace', [True, False])
def test_pinned_context_backfill_and_replacement(env, tmp_path, monkeypatch, replace):
    from datetime import datetime
    from tests.test_report_maintenance import CHATS, ACCOUNT as owner

    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        request = dict(registered(client), before=1, after=1)
        chat = client.post(EVIDENCE, json=request['reference']).json()['location']['conversation_id']
        anchor = datetime.fromisoformat(request['reference']['sent_at'])
        before = client.post(CONTEXT, json=request).json()
        assert len(before['items']) > 1

        def append():
            with x.repository.database.transaction() as db:
                for offset in (-1, 1):
                    item = dict(message_id=f'arrival-{offset}', chat_id=chat, sender_platform_user_id=CHATS[chat],
                                direction='inbound', sent_at=(anchor + timedelta(seconds=offset)).isoformat(),
                                text='synthetic')
                    assert x.f.repositories.history._merge_message(db, owner, item, 1, 1002+offset, None, x.now.isoformat())

        if replace:
            original = evidence_context.neighbors

            def change(*args, **kwargs):
                page = original(*args, **kwargs)
                append()
                maintained(x, x.cut)
                return page

            monkeypatch.setattr(evidence_context, 'neighbors', change)
            result = client.post(CONTEXT, json=request)
            assert _pin(client)['expected_publication_id'] != request['expected_publication_id']
            assert result.status_code == 404
        else:
            append()
            result = client.post(CONTEXT, json=request)
            assert result.status_code == 200
            for field in ('items', 'anchor_index', 'has_earlier_stored_items', 'has_later_stored_items'):
                assert result.json()[field] == before[field]
