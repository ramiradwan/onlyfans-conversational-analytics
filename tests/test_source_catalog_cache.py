"""Lazy catalog reads must follow the captured token."""

import json
from unittest.mock import Mock
import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.identity import canonical_identity
from app.analytics.source_snapshot import _encoded_message, encoded, instant
from tests.continuous_analytics_fixture import ACCOUNT, make_fixture, cleanup
from tests.test_history_kind_adoption import synthetic_kind

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.mark.parametrize("message", [
    {"message_id": "plain", "text": "hello", "sent_at": "2026-09-18T12:00:00+00:00", "direction": "inbound", "event_kind_json": None},
    {"message_id": 'quote\\"slash\\\\', "text": "line\\ncontrol\\t\\u0001", "sent_at": "2026-09-18T12:00:00Z", "direction": "outbound", "event_kind_json": None},
    {"message_id": "emoji-😀", "text": "café 日本語 😀 \\u2028 \\u2029", "sent_at": "2026-09-18T15:30:00+03:30", "direction": "inbound", "event_kind_json": None},
    {"message_id": "supported-kind", "text": "hello", "sent_at": "2026-09-18T12:00:00+00:00",
     "direction": "inbound", "event_kind_json": json.dumps(synthetic_kind())},
])
@pytest.mark.parametrize("sender", [None, "other"])
def test_fast_message_encoding_matches_existing_canonical_json(message, sender):
    message = dict(message, sender_platform_user_id=sender)
    expected = encoded({
        "sender_platform_user_id": sender,
        "message_id": str(message["message_id"]),
        "source_ordinal": 17,
        "text": str(message["text"]),
        "sent_at": instant(str(message["sent_at"])),
        "direction": str(message["direction"]),
        "sentiment": None,
        **({"event_kind": json.loads(message["event_kind_json"])}
           if message["event_kind_json"] is not None else {}),
    })

    assert _encoded_message(message, 17) == expected


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    import app.analytics.source_snapshot as module
    value = make_fixture(tmp_path)
    value.scan = Mock(wraps=module.scan_identity)
    monkeypatch.setattr(module, 'scan_identity', value.scan)
    yield value
    cleanup(value)


@pytest.mark.parametrize('sql', [
    "UPDATE account_messages SET text='Changed' WHERE message_id='m-1-1'",
    "DELETE FROM account_messages WHERE message_id='m-1-1'",
    "UPDATE account_chats SET platform_user_id='different' WHERE chat_id='chat-1'",
    "UPDATE account_heads SET canonical_revision=canonical_revision+1",
])
def test_canonical_mutations_invalidate_lazy_catalog(fixture, sql):
    from app.analytics.errors import CanonicalRevisionChanged
    saved = fixture.source.analytics_snapshot(ACCOUNT)
    with fixture.repositories.database.transaction() as db:
        db.execute(sql)
    with pytest.raises(CanonicalRevisionChanged):
        saved.chat_ids()
    with pytest.raises(CanonicalRevisionChanged):
        saved.conversation("chat-1")
    current = fixture.source.analytics_snapshot(ACCOUNT)
    assert fixture.scan.call_count == 0
    assert current.identity == canonical_identity(fixture.source.account_read_model(ACCOUNT))


def test_supplied_transactions_never_reuse_a_committed_catalog(fixture):
    fixture.source.analytics_snapshot(ACCOUNT)
    with fixture.repositories.database.read() as db:
        db.execute('BEGIN')
        db.execute("UPDATE account_messages SET text='Uncommitted'")
        source = HistoryAnalyticsSource(fixture.repositories.history, connection=db)
        current = source.analytics_snapshot(ACCOUNT)
        assert current.identity != fixture.source.read_identity(ACCOUNT)
        assert db.in_transaction
        db.rollback()
    assert fixture.scan.call_count == 0


@pytest.mark.parametrize("pinned", [False, True])
def test_catalog_requires_tracking_even_in_supplied_transaction(fixture, pinned):
    from contextlib import nullcontext
    from app.analytics.errors import ProjectionUnavailable

    with fixture.repositories.database.transaction() as db:
        db.execute("DROP TRIGGER analytics_source_token_account_messages_update")
        source = HistoryAnalyticsSource(fixture.repositories.history, connection=db)
        with source.build_snapshot() if pinned else nullcontext():
            with pytest.raises(ProjectionUnavailable):
                catalog = source.analytics_snapshot(ACCOUNT)
                db.execute("UPDATE account_messages SET text=text||'x'")
                catalog.conversation("chat-0")
        assert db.in_transaction
    fixture.scan.assert_not_called()
