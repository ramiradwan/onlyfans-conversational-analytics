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


def test_repeated_spans_and_separate_chats_require_distinct_incoming_senders(ready):
    request = _request(ready.publication)
    empty = ready.resources.findings(ready.policy, request)
    assert empty.availability == "available"
    assert empty.coverage.eligible_messages == 4
    assert empty.row_page.total == empty.evidence_page.total == 0

    publication = _add_second_sender(ready)
    result = ready.resources.findings(ready.policy, _request(publication))
    assert result.schema_version == "analytics-recurring-mentions.v3"
    assert result.requested_window.end - result.requested_window.start == timedelta(days=90)
    assert result.coverage.eligible_messages == 3  # The other incoming sender in chat-1 is unknown.
    assert result.coverage.partial_messages == 1
    row, = result.row_page.items
    assert (row.literal_key, row.supporting_senders, row.supporting_messages, row.occurrences) == ("echo", 2, 3, 5)
    assert {entry.subject_id for entry in result.evidence_page.items} == {row.subject_id}
    assert len({entry.reference.message_ref for entry in result.evidence_page.items}) == 3
    for entry in result.evidence_page.items:
        exact = read_card(ready.resources, ready.policy, entry.reference)
        span = entry.reference.span
        assert exact.anchor.text[span.start:span.end] == row.literal_key

    selected = _request(publication, subject_id=row.subject_id, expected_normalization_sha256=result.normalization_sha256,
                        evidence_limit=2)
    first_quotes = ready.resources.findings(ready.policy, selected)
    selected = selected.model_copy(update={'evidence_cursor': first_quotes.evidence_page.next_cursor})
    page = ready.resources.findings(ready.policy, selected)
    assert page.row_page == result.row_page and page.evidence_page.items == result.evidence_page.items[2:4]
    assert page.evidence_page.has_more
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
