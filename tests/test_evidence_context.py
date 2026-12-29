"""Bounded exact-source neighborhoods and report admission."""
from contextlib import contextmanager
from datetime import datetime, timedelta
from shutil import copyfile
from types import SimpleNamespace
from uuid import uuid4
import json

import pytest
from pydantic import ValidationError

from app.analytics.evidence import EvidenceUnavailable
from app.analytics.evidence_contracts import EvidenceContextRequest, ResolvedEvidenceContext
from app.analytics.errors import ProjectionUnavailable
from app.analytics.historical_derivation import PARTICIPANT_ANALYTICS_MAX_DAYS
from app.analytics.query_contracts import SourceSpan
from app.analytics.query_execution import QuestionBudget, QuestionCancelled, QuestionLimitExceeded, QuestionLimits
from tests.evidence_cards import post_card
from tests.test_analytics_evidence import (ACCOUNT, LOCATION, NOW, TEXT, policy, prepared, registered_card, stored)  # noqa: F401
from tests.test_history_kind_adoption import synthetic_kind
from app.analytics import evidence_context
from app.models.question_evidence import ReportEvidenceReference
from tests.test_recurring_report_route import (
    CONVERSATION_SUBJECTS, EVIDENCE, REPORT, SUBJECTS_REQUEST, _pin, report_client,
)
from tests.test_report_maintenance import _measured_sqlite, authority_basis, drain, env, maintained  # noqa: F401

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
    anchor = response.anchor
    assert anchor.reference.model_dump(exclude={'report_publication'}) == ref.model_dump() and anchor.text == TEXT
    assert anchor.browser_span == SourceSpan(start=1, end=3)
    assert all(item.reference.span is None and item.browser_span is None
               for i, item in enumerate(response.items) if i != response.anchor_index)
    assert dict(resolver._entries) == entries
    assert all(resolver._entries[key] is value for key, value in entries.items())
    assert response.location == LOCATION and response.conversation_title == "Fan synthetic-participant"
    assert all("location" not in item.model_dump() for item in response.items)
    point = resolve(stored, resolver, ref, source, before=0, after=0)
    assert len(point.items) == 1 and point.anchor_index == 0
    assert point.has_earlier_stored_items and point.has_later_stored_items


def test_card_reads_the_current_inbox_title_for_only_its_account(stored):
    resolver, ref, source = prepared(stored)
    plan = context_plan(ref)
    budget = QuestionBudget(QuestionLimits(max_records=128, wall_clock_ms=5000))
    with stored.database.read_snapshot() as db:
        page = evidence_context.neighbors(db, source, ACCOUNT, LOCATION, plan, NOW, budget)
    with stored.database.transaction() as db:
        db.execute("UPDATE account_chats SET display_name='Other'")
        db.execute("UPDATE account_chats SET display_name=? WHERE creator_account_id=? AND chat_id=?",
                   ("  New 🌙 name\u00a0", ACCOUNT, LOCATION.conversation_id))
    with stored.database.read_snapshot() as db:
        context = evidence_context.verify_neighbors(db, ACCOUNT, plan, page, NOW, budget)
    assert context.conversation_title == "New 🌙 name"
    assert context.location == LOCATION and "New 🌙 name" not in repr(context)


def save_reference(db, reply, *, owner=ACCOUNT, message_id=LOCATION.message_id):
    observation = dict(v=1, sources=['authenticated-history'], basis='participant',
                       media_count=0, is_from_queue=False, changed_at='absent', reply=reply)
    db.execute('INSERT OR REPLACE INTO message_observations VALUES (?,?,?,?)',
               (owner, message_id, json.dumps(observation), NOW.isoformat()))


def test_saved_quote_and_context_use_live_notices_without_changing_the_reference(stored):
    with stored.database.transaction() as db:
        insert(db, 'original', (NOW - timedelta(hours=2)).isoformat())
        insert(db, 'neighbor', (NOW - timedelta(minutes=45)).isoformat())
        save_reference(db, ['ref', 'original'])
    resolver, ref, source = prepared(stored, span=SourceSpan(start=1, end=2))
    plan = context_plan(ref, before=0, include_reply=True)
    budget = QuestionBudget(QuestionLimits(max_records=128, wall_clock_ms=5000))
    assert 'stored_version_kept' not in registered_card(resolver, policy(), ref).anchor.model_dump()
    with stored.database.read_snapshot() as db:
        page = evidence_context.neighbors(db, source, ACCOUNT, LOCATION, plan, NOW, budget)
    with stored.database.transaction() as db:
        db.executemany("""INSERT INTO entity_conflicts(creator_account_id,entity_kind,entity_id,reason,
            existing_hash,incoming_hash,stream_epoch,source_seq,observed_at) VALUES (?,?,?,?,'first','other',1,2,?)""",
            [(account, kind, message, reason, NOW.isoformat()) for account, kind, message, reason in (
                (ACCOUNT, 'message', LOCATION.message_id, 'stored_version_kept'),
                (ACCOUNT, 'message', 'original', 'stored_version_kept'),
                ('other', 'message', 'neighbor', 'stored_version_kept'),
                (ACCOUNT, 'chat', 'neighbor', 'stored_version_kept'),
                (ACCOUNT, 'message', 'neighbor', 'other'))])
    with stored.database.read_snapshot() as db:
        result = evidence_context.verify_neighbors(db, ACCOUNT, plan, page, NOW, budget)
    assert [item.stored_version_kept for item in result.items] == [True, False]
    assert result.reply_to.stored_version_kept
    context = registered_card(resolver, policy(), ref)
    quote = context.anchor
    assert quote.reference == ref and quote.text == TEXT and quote.browser_span == SourceSpan(start=1, end=3)
    assert quote.model_dump()['stored_version_kept'] is True
    assert source.read_evidence_message(ACCOUNT, LOCATION, budget, now=NOW, incoming_participant=True).stored_version_kept


def test_context_links_only_an_independently_stored_original_and_reuses_visible_rows(stored):
    with stored.database.transaction() as db:
        insert(db, 'original', (NOW - timedelta(hours=2)).isoformat())
        save_reference(db, ['ref', 'original'])
    resolver, ref, source = prepared(stored)
    assert resolve(stored, resolver, ref, source).reply_to is None
    response = resolve(stored, resolver, ref, source, include_reply=True)
    assert response.anchor_index == 1 and response.reply_to == 0
    outside = resolve(stored, resolver, ref, source, before=0, after=0, include_reply=True)
    assert len(outside.items) == 1 and outside.reply_to is not None
    assert outside.expires_at == response.expires_at == (
        outside.reply_to.reference.sent_at + timedelta(days=PARTICIPANT_ANALYTICS_MAX_DAYS))
    assert outside.reply_to.reference.message_ref == response.items[0].reference.message_ref
    assert outside.reply_to.reference.source_version_digest == response.items[0].reference.source_version_digest
    assert outside.reply_to.reference.report_publication == outside.reference.report_publication
    assert 'message_id' not in outside.reply_to.model_dump_json()
    for bad in (True, 1, 2, response.items[0]):
        with pytest.raises(ValidationError):
            ResolvedEvidenceContext.model_validate({**response.model_dump(), 'reply_to': bad})


@pytest.mark.parametrize('fault', ['deleted', 'conflicting', 'retargeted'])
def test_context_rechecks_original_at_delivery(stored, fault):
    with stored.database.transaction() as db:
        insert(db, 'original', (NOW - timedelta(hours=2)).isoformat())
        insert(db, 'other', (NOW - timedelta(hours=3)).isoformat())
        save_reference(db, ['ref', 'original'])
    resolver, ref, source = prepared(stored)
    plan = context_plan(ref, before=0, after=0, include_reply=True)
    budget = QuestionBudget(QuestionLimits(max_records=128, wall_clock_ms=5000))
    with stored.database.read_snapshot() as db:
        page = evidence_context.neighbors(db, source, ACCOUNT, LOCATION, plan, resolver._clock(), budget)
        assert page[-1] is not None
    with stored.database.transaction() as db:
        if fault == 'deleted':
            db.execute("UPDATE account_messages SET is_deleted=1 WHERE message_id='original'")
        else:
            save_reference(db, ['conflict'] if fault == 'conflicting' else ['ref', 'other'])
    with stored.database.read_snapshot() as db:
        result = evidence_context.verify_neighbors(db, ACCOUNT, plan, page, resolver._clock(), budget)
        assert result.reply_to is None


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
    ('expected_generation', '1'), ('expected_projection_digest', 'bad'), ('visible_through', NOW.isoformat()),
    ('extra', 1)])
def test_context_request_is_closed_and_strict(field, value):
    reference = {'account_ref': 'a1:'+'a'*64, 'conversation_ref': 'c1:'+'b'*64,
        'message_ref': 'm1:'+'c'*64, 'source_revision': 1, 'source_version_digest': 'sha256:'+'d'*64,
        'sent_at': NOW.isoformat(), 'span': None}
    document = context_plan(reference).model_dump(mode='json')
    document[field] = value
    with pytest.raises(ValidationError):
        EvidenceContextRequest.model_validate(document)


@pytest.mark.parametrize('text', ['\0' * 65537, '\U0001f600' * 65536], ids=['message-bound', 'response-bound'])
def test_context_keeps_anchor_when_neighbors_exceed_text_or_response_limit(stored, text):
    with stored.database.transaction() as db:
        for number in range(1, 7):
            insert(db, f'large-{number}', (NOW - timedelta(hours=1, minutes=number)).isoformat(), text)
        insert(db, 'original', (NOW - timedelta(hours=2)).isoformat(), 'A separate source')
        save_reference(db, ['ref', 'original'])
    resolver, ref, source = prepared(stored, span=SourceSpan(start=1, end=2))
    response = resolve(stored, resolver, ref, source, include_reply=True)
    assert response.anchor_index == 0 and [item.text for item in response.items] == [TEXT]
    assert response.items[0].browser_span == SourceSpan(start=1, end=3)
    assert response.reply_to.text == 'A separate source'
    assert len(response.model_dump_json().encode()) <= 1_048_576


def test_dense_time_bucket_keeps_anchor_within_record_budget(stored):
    with stored.database.transaction() as db:
        for number in range(100):
            insert(db, f'dense-{number:03}', (NOW - timedelta(hours=1)).isoformat())
    resolver, ref, source = prepared(stored)
    assert [item.text for item in resolve(stored, resolver, ref, source).items] == [TEXT]
    assert stored.database.open_connection_count(stored.database.path) == 0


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
    monkeypatch.setattr(source, 'account_read_model', lambda *a, **k: pytest.fail('whole account read'))
    response = resolve(stored, resolver, ref, source)
    assert len(response.items) == 2 and response.anchor_index == 0
    assert not response.has_earlier_stored_items


@pytest.mark.parametrize('fault', ['edit', 'delete', 'unreadable', 'expiry'])
def test_neighbor_change_keeps_the_anchor_only_if_it_is_still_valid(stored, monkeypatch, fault):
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
                column, value = {'edit': ('text', 'Changed'), 'unreadable': ('content_hash', 'x' * 129),
                                 'delete': ('is_deleted', 1)}[fault]
                db.execute(f'UPDATE account_messages SET {column}=? WHERE creator_account_id=? AND message_id=?',
                           (value, ACCOUNT, 'neighbor'))
        return result
    monkeypatch.setattr(source, 'evidence_context_locations', select)
    if fault == 'expiry':
        with pytest.raises((EvidenceUnavailable, ProjectionUnavailable)):
            resolve(stored, resolver, ref, source)
    else:
        result = resolve(stored, resolver, ref, source)
        assert [item.text for item in result.items] == [TEXT]


def test_neighbor_retention_is_rechecked_while_anchor_lease_is_still_valid(stored, monkeypatch):
    from app.analytics.historical_derivation import historical_retention_cutoff

    with stored.database.transaction() as db:
        insert(db, 'expiring-neighbor', (historical_retention_cutoff(NOW) + timedelta(seconds=1)).isoformat())
    clock = [NOW]
    resolver, ref, _ = prepared(stored, clock=lambda: clock[0])
    entry = next(iter(resolver._entries.values()))
    first = registered_card(resolver, policy(), ref)
    assert first.expires_at == NOW + timedelta(seconds=1) and len(first.items) == 2
    select = evidence_context.neighbors

    def expire(*args, **kwargs):
        page = select(*args, **kwargs)
        assert len(page[0]) == 2
        clock[0] += timedelta(seconds=2)
        return page

    with monkeypatch.context() as patch:
        patch.setattr(evidence_context, 'neighbors', expire)
        card = registered_card(resolver, policy(), ref)
    assert card.items == (first.anchor,) and card.anchor_index == 0
    assert card.expires_at == entry.expires_at > clock[0]
    assert next(iter(resolver._entries.values())) is entry
    assert registered_card(resolver, policy(), ref).items == card.items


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
        assert result.schema_version == 'analytics-evidence-context.v3'
        assert result.reference.model_dump(mode='json') == request['reference']
        assert result.anchor.reference == result.reference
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
        assert post_card(client, neighbor.reference.model_dump(mode='json')).status_code == 404
        assert not scheduled


def test_published_context_resolves_one_original_without_granting_independent_access(env, tmp_path, monkeypatch):
    from app.analytics.opaque_refs import message_ref
    from tests.test_report_maintenance import ACCOUNT as owner

    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, scheduled, _):
        request = registered(client)
        page = client.post(CONTEXT, json=request).json()
        location = page['location']
        chat = location['conversation_id']
        neighbor = next(item for item in page['items'] if item['reference'] != request['reference'])
        with x.repository.database.transaction() as db:
            ids = db.execute('SELECT message_id FROM account_messages WHERE creator_account_id=? AND chat_id=?',
                             (owner, chat))
            target = next(row[0] for row in ids
                          if message_ref(owner, chat, row[0]) == neighbor['reference']['message_ref'])
            save_reference(db, ['ref', target], owner=owner, message_id=location['message_id'])
        assert 'reply_to' not in client.post(CONTEXT, json=request).json()
        plan = dict(request, before=0, after=0, include_reply=True)
        result = client.post(CONTEXT, json=plan)
        assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
        assert result.json()['reply_to'] == neighbor
        assert post_card(client, neighbor['reference']).status_code == 404
        with x.repository.database.transaction() as db:
            save_reference(db, ['conflict'], owner=owner, message_id=location['message_id'])
        assert 'reply_to' not in client.post(CONTEXT, json=plan).json()
        assert not scheduled


def test_published_reimport(env, tmp_path, monkeypatch):
    from app.persistence.retention import CreatorVaultRetention, RetentionPolicyError
    from tests.test_report_maintenance import ACCOUNT as owner, CHATS

    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session1', monkeypatch) as (client, _, _):
        first = registered(client)
        loc = post_card(client, first['reference']).json()['location']
        chat, anchor = loc['conversation_id'], loc['message_id']
        with x.repository.database.transaction() as db:
            target = db.execute("""SELECT message_id FROM account_messages WHERE creator_account_id=? AND chat_id=?
                AND message_id<>? AND event_kind_json IS NULL ORDER BY sent_at LIMIT 1""", (owner, chat, anchor)).fetchone()[0]
            save_reference(db, ['ref', target], owner=owner, message_id=anchor)
        plan = dict(first, before=0, after=0, include_reply=True)
        assert 'reply_to' in client.post(CONTEXT, json=plan).json()
    now = x.now - timedelta(seconds=2)
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: now)
    retention.set_policy(owner, 'finite', finite_horizon_days=365, creator_action_ref='enable')
    retention.delete_message(owner, target)
    now += timedelta(seconds=1)
    with pytest.raises(RetentionPolicyError, match='message was deleted'):
        retention.import_message(owner, action_ref='replacement',
            message=dict(message_id=target, chat_id=chat, sender_platform_user_id=CHATS[chat],
                         text='different synthetic text', sent_at=(x.now-timedelta(days=12)).isoformat(), direction='inbound'),
            conversation=dict(chat_id=chat, platform_user_id=CHATS[chat]))
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session2', monkeypatch) as (client, _, _):
        second = registered(client)
        assert first['expected_publication_id'] != second['expected_publication_id']
        assert second['reference']['message_ref'] == first['reference']['message_ref']
        assert client.post(CONTEXT, json=plan).status_code != 200
        result = client.post(CONTEXT, json=dict(second, before=0, after=0, include_reply=True))
        assert result.status_code == 200
        assert 'reply_to' not in result.json()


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
            selected.append(db)
            if fault == 'cancel':
                raise QuestionCancelled()
            if fault == 'deadline':
                budget._deadline = budget._clock()
            elif fault == 'expiry':
                x.f.clock.now += timedelta(days=31)
            elif fault == 'publication':
                with x.f.stores.projections.database.transaction() as writer:
                    writer.execute('UPDATE nlp_report_state SET publication_id=?,cut_at=cut_at-1', (uuid4().hex,))
            else:
                neighbor = next(item for item in page[0] if item.location != location)
                with x.repository.database.transaction() as writer:
                    column, value = ('text', 'changed') if fault == 'edit' else ('is_deleted', 1)
                    writer.execute(f'UPDATE account_messages SET {column}=? WHERE message_id=?',
                                   (value, neighbor.location.message_id))
            return page

        monkeypatch.setattr(evidence_context, 'neighbors', race)
        result = client.post(CONTEXT, json=request)
        if fault in ('edit', 'delete'):
            assert result.status_code == 200 and len(result.json()['items']) == 1
            assert result.json()['items'][0]['reference'] == request['reference']
        else:
            assert result.status_code in (404, 503)
        assert len(selected) == 1
        assert not x.repository.database.owns_connection(selected[0])
        if fault in ('edit', 'delete'):
            monkeypatch.setattr(evidence_context, 'neighbors', original)
            reopened = client.post(CONTEXT, json=request)
            assert reopened.status_code == 200 and reopened.json()['reference'] == request['reference']
            assert 'changed' not in [item['text'] for item in reopened.json()['items']]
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


def test_creator_message_search_reads_only_the_given_locations(stored):
    from app.analytics.canonical_source import first_creator_evidence_location
    from app.analytics.evidence_contracts import EvidenceLocation

    locations = [EvidenceLocation(conversation_id=LOCATION.conversation_id, message_id=f'next-{index}')
                 for index in range(20)]
    steps = []
    for added in (range(20), range(20, 1_000)):
        with stored.database.transaction() as db:
            for index in added:
                insert(db, f'next-{index}', NOW.isoformat())
            db.execute("UPDATE account_messages SET direction='outbound',sender_platform_user_id=? "
                       "WHERE creator_account_id=? AND message_id LIKE 'next-%'", (ACCOUNT, ACCOUNT))
        budget = QuestionBudget(QuestionLimits(max_records=100, wall_clock_ms=5_000))
        with stored.database.read_snapshot() as db:
            found, count = _measured_sqlite(
                db, lambda: first_creator_evidence_location(db, ACCOUNT, locations, budget))
        assert found == locations[0]
        steps.append(count)
    assert steps[1] <= 1.25 * steps[0]


@pytest.mark.parametrize('replace', [True, False])
def test_pinned_context_backfill_and_replacement(env, tmp_path, monkeypatch, replace):
    from tests.test_report_maintenance import CHATS, ACCOUNT as owner

    x = env()
    drain(x)
    maintained(x, x.cut)
    with report_client(x, tmp_path / 'session', monkeypatch) as (client, _, __):
        request = dict(registered(client), before=1, after=1)
        before = client.post(CONTEXT, json=request).json()
        chat = before['location']['conversation_id']
        anchor = datetime.fromisoformat(request['reference']['sent_at'])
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


def subject_pair(env, *, incoming=-15, oldest=False):
    from tests.continuous_analytics_fixture import ACCOUNT as owner

    messages = [
        ('chat-a', 'phrase', 'fan-1', '🌙 ping', 0, 'inbound', False),
        ('chat-a', 'reply', owner, 'Synthetic reply', 0, 'outbound', False),
    ]
    offsets = {'phrase': incoming, 'reply': 2}
    if oldest:
        messages.append(('chat-a', 'oldest', 'fan-1', 'Earlier', 0, 'inbound', False))
        offsets['oldest'] = 1 - PARTICIPANT_ANALYTICS_MAX_DAYS * 86400
    x = env(messages=messages)
    with x.repository.database.transaction() as db:
        for name, seconds in offsets.items():
            db.execute('UPDATE account_messages SET sent_at=? WHERE message_id=?',
                       ((x.now + timedelta(seconds=seconds)).isoformat(), name))
    drain(x)
    maintained(x, x.cut)
    return x


@pytest.fixture
def subject_case(env, tmp_path, tmp_path_factory, monkeypatch):
    from tests.continuous_analytics_fixture import cleanup, reopen_fixture
    from tests.test_analytics_evidence import _assert_no_journal

    # Expiry applies to the whole publication, so each timeline needs its own cut.
    reports = {}
    for variant, options in [('fan-behind', {}), ('both-ahead', {'incoming': 1}), ('expiry', {'oldest': True})]:
        x = subject_pair(env, **options)
        with report_client(x, tmp_path / variant, monkeypatch) as (client, _, identity):
            pin = _pin(client)
        paths = (x.repository.database.path, x.f.repositories.projection_database.path,
                 x.f.stores.projections.database.path, identity.auth.database.path)
        for path in paths:
            _assert_no_journal(path)
        reports[variant] = x.now, identity.session, pin, paths

    @contextmanager
    def open_case(variant='fan-behind', *, advance=0):
        now, session, pin, paths = reports[variant]
        directory = tmp_path_factory.mktemp('subject')
        for path in paths:
            copyfile(path, directory / path.name)
        f = reopen_fixture(directory, now)
        try:
            f.clock.now += timedelta(seconds=advance)
            case = SimpleNamespace(f=f, now=now, repository=f.repositories)
            with monkeypatch.context() as patch:
                with report_client(case, directory / variant, patch, session=session) as http:
                    case.client, case.scheduled, case.identity = http
                    case.requests = subject_requests(case.client, pin)
                    case.patch = patch
                    yield case
        finally:
            cleanup(f)

    return open_case


def subject_requests(client, pin):
    response = client.get(CONVERSATION_SUBJECTS, params=dict(SUBJECTS_REQUEST, conversation_id='chat-a'))
    assert response.status_code == 200
    mention = response.json()['row_page']['items'][0]['mentions'][0]
    return [dict(pin, reference=reference, before=5, after=5)
            for reference in (mention['reference'], mention['next']['reference'])]


def test_conversation_subjects_context(subject_case, subtests):
    # Keep the templates on one worker and isolate each case before registering its anchors.
    for anchor, label in enumerate(('phrase', 'next')):
        with subtests.test(f'clock-ahead-{label}-fan-behind'), subject_case() as case:
            _clock_ahead(case, -15, anchor)
        with subtests.test(f'clock-ahead-{label}-both-ahead'), subject_case('both-ahead') as case:
            _clock_ahead(case, 1, anchor)
        with subtests.test(f'retention-{label}'), subject_case('expiry') as case:
            _retention(case, anchor)
        for fault in ('publication', 'edit', 'delete', 'access', 'lease'):
            with subtests.test(f'{fault}-{label}'), subject_case() as case:
                _check_after_selection(case, anchor, fault)
    with subtests.test('arrivals'), subject_case() as case:
        _pinned_arrivals(case)
    with subtests.test('later-clock'), subject_case(advance=3) as case:
        _later_clock(case)


def _clock_ahead(x, incoming, anchor):
    from app.services import insights_service

    assert [datetime.fromisoformat(req['reference']['sent_at']) for req in x.requests] == [
        x.now + timedelta(seconds=seconds) for seconds in (incoming, 2)]
    entries = insights_service.analytics_runtime().questions.evidence._entries
    registered_before = dict(entries)
    response = x.client.post(CONTEXT, json=x.requests[anchor])
    assert response.status_code == 200
    result = response.json()
    assert len(result['items']) == 2
    assert result['anchor_index'] == anchor
    assert result['reference'] == x.requests[anchor]['reference']
    assert datetime.fromisoformat(result['checked_at']) == x.now
    assert [item['text'] for item in result['items']] == ['🌙 ping', 'Synthetic reply']
    assert [item['browser_span'] for item in result['items']] == [
        {'start': 3, 'end': 7} if anchor == 0 else None, None]
    assert [item['reference']['span'] for item in result['items']] == [
        {'start': 2, 'end': 6} if anchor == 0 else None, None]
    assert dict(entries) == registered_before and not x.scheduled


def _retention(x, anchor):
    request = x.requests[anchor]
    result = x.client.post(CONTEXT, json=request)
    assert result.status_code == 200
    assert len(result.json()['items']) == 3 and result.json()['anchor_index'] == anchor + 1
    assert datetime.fromisoformat(result.json()['expires_at']) == x.now + timedelta(seconds=1)
    select = evidence_context.neighbors
    verify = evidence_context.verify_neighbors
    refused = []

    def expire(*args, **kwargs):
        page = select(*args, **kwargs)
        x.f.clock.now += timedelta(seconds=1)
        return page

    def check_expiry(*args):
        try:
            return verify(*args)
        except EvidenceUnavailable:
            refused.append(True)
            raise

    x.patch.setattr(evidence_context, 'neighbors', expire)
    x.patch.setattr(evidence_context, 'verify_neighbors', check_expiry)
    assert x.client.post(CONTEXT, json=request).status_code == 404
    assert refused == [True]


def _pinned_arrivals(x):
    from tests.continuous_analytics_fixture import ACCOUNT as owner

    before = [x.client.post(CONTEXT, json=request).json() for request in x.requests]
    with x.repository.database.transaction() as db:
        for index, seconds in enumerate((-16, 1, 2, 3)):
            item = dict(message_id=f'arrival-{index}', chat_id='chat-a', sender_platform_user_id='fan-1',
                        direction='inbound', sent_at=(x.now + timedelta(seconds=seconds)).isoformat(),
                        text='Synthetic arrival')
            assert x.f.repositories.history._merge_message(db, owner, item, 1, 1002+index, None, x.now.isoformat())
    for index, request in enumerate(x.requests):
        response = x.client.post(CONTEXT, json=request)
        assert response.status_code == 200 and len(response.json()['items']) == 2
        assert response.json() == before[index]


def _check_after_selection(x, anchor, fault):
    request = x.requests[anchor]
    original = evidence_context.neighbors
    selected = []

    def change(*args, **kwargs):
        page = original(*args, **kwargs)
        selected.append(len(page[0]))
        if fault == 'publication':
            with x.f.stores.projections.database.transaction() as db:
                db.execute('UPDATE nlp_report_state SET publication_id=?,cut_at=cut_at-1', (uuid4().hex,))
        elif fault == 'access':
            with x.identity.auth.database.transaction() as db:
                db.execute('DELETE FROM nlp_dependency_authority')
        elif fault == 'lease':
            x.f.clock.now += timedelta(minutes=15)
        else:
            with x.repository.database.transaction() as db:
                column, value = ('text', 'Changed') if fault == 'edit' else ('is_deleted', 1)
                db.execute(f'UPDATE account_messages SET {column}=? WHERE message_id=?',
                           (value, page[0][1-anchor].location.message_id))
        return page

    x.patch.setattr(evidence_context, 'neighbors', change)
    result = x.client.post(CONTEXT, json=request)
    assert selected == [2]
    if fault in ('edit', 'delete'):
        assert result.status_code == 200 and len(result.json()['items']) == 1
        assert result.json()['items'][0]['reference'] == request['reference']
    else:
        assert result.status_code == 404 and 'items' not in result.json()


def _later_clock(x):
    seen = []
    request = x.requests[0]
    locate = x.f.source.evidence_context_locations

    def watch(*args, **kwargs):
        seen.append(kwargs['now'])
        page = locate(*args, **kwargs)
        x.f.clock.now += timedelta(seconds=1)
        return page

    x.patch.setattr(x.f.source, 'evidence_context_locations', watch)
    response = x.client.post(CONTEXT, json=request)
    assert response.status_code == 200
    assert seen == [x.now + timedelta(seconds=3)]
    assert datetime.fromisoformat(response.json()['checked_at']) == x.now + timedelta(seconds=4)
