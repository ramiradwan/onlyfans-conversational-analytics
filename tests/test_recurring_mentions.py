"""Recurrence is a count of verified incoming senders over one saved publication."""
from dataclasses import replace
from uuid import uuid4
from datetime import datetime, timedelta, timezone

import pytest

from app.analytics.errors import ProjectionUnavailable
from app.analytics.evidence import EvidenceUnavailable
from app.models.recurring_mentions import RecurringMentionsRequest
from tests.evidence_cards import read_card
from tests.continuous_analytics_fixture import ACCOUNT, advance
from tests.test_nlp_read_projection import api, make_ready  # noqa: F401

pytestmark = pytest.mark.ci_tier("integration")


@pytest.fixture
def ready(tmp_path, request):
    # A report's window ends when its publication starts on the wall clock, so the sources are dated from it too.
    yield from make_ready(tmp_path, request, datetime.now(timezone.utc))


def _request(publication, **params):
    return RecurringMentionsRequest(request_version='analytics-findings-request.v1',
        expected_publication_id=publication.publication_id, **params)


def _refresh(ready):
    from tests.test_report_maintenance import drain, maintained
    drain(ready.report)
    maintained(ready.report, ready.fixture.clock.now.timestamp())
    result = ready.resources.findings(ready.policy, None).publication
    assert result != ready.publication
    ready.publication = result
    return result


def _add_second_sender(ready):
    with ready.fixture.repositories.database.transaction() as db:
        db.execute("UPDATE account_chats SET display_name='Shared name' WHERE creator_account_id=?", (ACCOUNT,))
        db.execute("UPDATE account_chats SET platform_user_id='counterpart-two' "
                   "WHERE creator_account_id=? AND chat_id='chat-1'", (ACCOUNT,))
        db.execute("UPDATE account_messages SET sender_platform_user_id='counterpart-two', text=?, "
                   "content_hash='new-hash', winning_source_seq=9 WHERE creator_account_id=? AND message_id='m-1-0'",
                   ("😀 echo echo case0", ACCOUNT))
        advance(db)
    return _refresh(ready)


@pytest.mark.parametrize("surface", ["a" + " " * 254 + "b", " " * 32_000 + "🌙 ping" + " " * 32_000],
                         ids=["internal", "external"])
def test_long_passages_preserve_the_normalized_match_with_internal_or_external_spaces(surface):
    from app.analytics.recurring_mentions import _passage
    from app.models.question_evidence import SourceSpan
    from app.nlp.normalization import normalize_literal_key

    text = "😀" * 640 + surface + "!" * 640
    span = SourceSpan(start=640, end=640 + len(surface))
    visible = _passage(text, span)
    assert 0 < visible['passage_start'] and len(visible['text']) <= 514
    assert visible['text'].startswith('…') and visible['text'].endswith('…')
    mark = visible['browser_span']
    exact = visible['text'].encode('utf-16-le')[2 * mark.start:2 * mark.end].decode('utf-16-le')
    assert exact == surface.strip()
    assert normalize_literal_key(exact) == normalize_literal_key(surface)


def test_repeated_spans_and_separate_chats_require_distinct_incoming_senders(ready):
    request = _request(ready.publication)
    empty = ready.resources.findings(ready.policy, request)
    assert empty.availability == "available"
    assert empty.coverage.eligible_messages == 4
    assert empty.row_page.total == empty.evidence_page.total == 0

    publication = _add_second_sender(ready)
    result = ready.resources.findings(ready.policy, _request(publication))
    assert result.schema_version == "analytics-recurring-mentions.v4"
    assert result.requested_window.end - result.requested_window.start == timedelta(days=90)
    assert result.coverage.eligible_messages == 3  # The other incoming sender in chat-1 is unknown.
    assert result.coverage.partial_messages == 1
    row, = result.row_page.items
    assert (row.literal_key, row.supporting_senders, row.supporting_messages, row.occurrences) == ("echo", 2, 3, 5)
    assert {entry.subject_id for entry in result.evidence_page.items} == {row.subject_id}
    assert result.subject_id == row.subject_id and result.speaker_ref is None
    assert result.evidence_page.total == row.supporting_senders
    assert result.expires_at is not None
    latest = result.evidence_page.items
    assert len(latest) == len({item.speaker_ref for item in latest}) == 2
    assert sorted(item.additional_messages for item in latest) == [0, 1]
    assert row.preview in latest
    for entry in latest:
        exact = read_card(ready.resources, ready.policy, entry.reference)
        assert exact.conversation_title == entry.conversation_title == 'Shared name'
        assert exact.anchor.text == entry.text
        assert exact.anchor.browser_span == entry.browser_span
        span = entry.reference.span
        assert entry.text[span.start:span.end] == row.literal_key

    selected = _request(publication, subject_id=row.subject_id, expected_normalization_sha256=result.normalization_sha256,
                        evidence_limit=1)
    first = ready.resources.findings(ready.policy, selected)
    assert first.evidence_page.has_more and first.evidence_page.items == latest[:1]
    page = ready.resources.findings(ready.policy, selected.model_copy(
        update={'evidence_cursor': first.evidence_page.next_cursor}))
    assert page.row_page == result.row_page and page.evidence_page.items == latest[1:]
    assert not page.evidence_page.has_more
    repeated = next(entry for entry in latest if entry.additional_messages)
    earlier = ready.resources.findings(ready.policy, selected.model_copy(update={'speaker_ref': repeated.speaker_ref}))
    previous, = earlier.evidence_page.items
    assert earlier.evidence_page.total == 1 and not earlier.evidence_page.has_more
    assert previous.speaker_ref == repeated.speaker_ref == earlier.speaker_ref
    assert previous.reference.sent_at <= repeated.reference.sent_at
    assert len({entry.reference.message_ref for entry in (*latest, previous)}) == 3
    assert read_card(ready.resources, ready.policy, previous.reference).anchor.text == previous.text

    export = ready.resources.findings(ready.policy, _request(publication, view='export'))
    assert export.evidence_page.total == len(export.evidence_page.items) == row.occurrences
    assert len({entry.reference.message_ref for entry in export.evidence_page.items}) == row.supporting_messages
    assert 'Shared name' not in export.model_dump_json()
    assert 'preview' not in export.row_page.items[0].model_dump()
    assert all(set(entry.model_dump()) == {'subject_id', 'literal_key', 'assessment', 'reference'}
               for entry in export.evidence_page.items)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.findings(ready.policy, request)


def test_report_http_entry_rejects_extra_scope_and_reopens_without_inference(api, ready, monkeypatch):
    client, scheduler = api
    def unexpected_inference(*args, **kwargs):
        pytest.fail("A saved report read attempted inference.")
    monkeypatch.setattr(ready.runner, 'process_batch', unexpected_inference)
    query = _request(ready.publication).model_dump(mode="json", exclude_none=True)
    route = "/api/v1/insights/findings/recurring-mentions"
    first = client.get(route, params=query)
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    assert client.get(route, params=query).json() == first.json()
    for invalid in ({"direction": "outbound"}, {"phrase_id": "sha256:" + "0" * 64}, {"row_offset": -1}):
        refused = client.get(route, params={**query, **invalid})
        assert refused.status_code == 422
        assert refused.headers["cache-control"] == "no-store"
    assert client.get(route, params={**query, "expected_publication_id": uuid4().hex}).status_code == 503
    assert not scheduler


@pytest.mark.parametrize("change", ["edit", "erase"])
def test_edit_or_erasure_retires_the_old_evidence_and_the_recurrence(ready, change):
    from app.persistence.retention import CreatorVaultRetention

    publication = _add_second_sender(ready)
    request = _request(publication)
    report = ready.resources.findings(ready.policy, request)
    quotes = [read_card(ready.resources, ready.policy, hit.reference) for hit in report.evidence_page.items]
    removed = next(quote.reference for quote in quotes if quote.location.conversation_id == "chat-1")
    other_account = replace(ready.policy, identity=replace(ready.policy.identity, creator_account_id="other-account"))
    with pytest.raises(EvidenceUnavailable):
        read_card(ready.resources, other_account, removed)

    database = ready.fixture.repositories.database
    if change == "edit":
        with database.transaction() as db:
            cursor = db.execute("UPDATE account_messages SET text=?, content_hash='edited-hash', winning_source_seq=10 "
                                "WHERE creator_account_id=? AND chat_id='chat-1' AND message_id='m-1-0'",
                                ("😀 wave wave case0", ACCOUNT))
            assert cursor.rowcount == 1
            advance(db)
    else:
        retention = CreatorVaultRetention(database, clock=lambda: ready.fixture.clock.now)
        assert retention.delete_participant(ACCOUNT, "counterpart-two") > 0
    with pytest.raises(EvidenceUnavailable):
        read_card(ready.resources, ready.policy, removed)
    with pytest.raises(ProjectionUnavailable):
        ready.resources.findings(ready.policy, request)

    after = ready.resources.findings(ready.policy, _request(_refresh(ready)))
    assert after.availability == "available" and after.row_page.total == after.evidence_page.total == 0
