"""Synthetic canonical conversations for incremental analytics checks."""

from datetime import datetime, timedelta, timezone
from shutil import copyfile
from types import SimpleNamespace

import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.enrichment import EnrichmentStage
from app.analytics.factory import create_analytics_stores
from app.analytics.pipeline import AnalyticsPipeline
from app.analytics.graph_projection import RelationshipGraphProjector
from app.persistence.factory import create_canonical_repositories
from tests.kept_connections import install
from tests.test_enrichment_reuse import counters

NOW = datetime(2026, 9, 18, 12, tzinfo=timezone.utc)
ACCOUNT = 'synthetic-continuous-owner'

install()  # The measuring tools use these conversations outside pytest.


def content_identity(source):
    """Version-one job documents require the digest of the full canonical input."""
    with source.history.database.read_snapshot() as db:
        return source._untracked_identity(db, ACCOUNT)


def legacy_model(source):
    """The original canonical JSON omitted senders and the missing-participant flag."""
    model = source.account_read_model(ACCOUNT)
    model.source_token = model.source_digest = None
    for chat in model.conversations.values():
        chat.pop("participant_missing", None)
        for message in chat["messages"]:
            del message["sender_platform_user_id"]
    return model


def match_fixture_token(original, replica, account):
    """Match random source tokens only for identical synthetic histories."""
    with original.history.database.read_snapshot() as db:
        expected = original._untracked_identity(db, account)
        token = original._tokens.token(db, account)
    with replica.history.database.transaction() as db:
        assert replica._untracked_identity(db, account) == expected
        assert db.execute("UPDATE analytics_source_tokens SET token=? WHERE creator_account_id=?",
                          (token.value, account)).rowcount == 1


class RecordingSource(HistoryAnalyticsSource):
    def __init__(self, history):
        super().__init__(history)
        self.loaded = []
        self.full_reads = 0

    def conversation_read_model(self, account_id, conversation_id, **kwargs):
        self.loaded.append(conversation_id)
        return super().conversation_read_model(account_id, conversation_id, **kwargs)

    def account_read_model(self, account_id):
        self.full_reads += 1
        return super().account_read_model(account_id)


class OwnedGraphProjector(RelationshipGraphProjector):
    """Use the caller-supplied graph route in storage tests."""


def make_fixture(tmp_path, backend='sqlite', *, conversations=3, messages=3, now=NOW, owned=False,
                 initial_revision=1, schema=()):
    if schema:
        tmp_path.mkdir(parents=True, exist_ok=True)
        for path in schema:
            copyfile(path, tmp_path / path.name)
    repositories = create_canonical_repositories('sqlite', canonical_path=tmp_path/'canonical.sqlite3')
    with repositories.database.transaction() as db:
        db.execute('INSERT INTO account_heads(creator_account_id,canonical_revision,updated_at) VALUES (?,?,?)',
                   (ACCOUNT, initial_revision, now.isoformat()))
        for chat in range(conversations):
            db.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,
                platform_user_id,display_name,content_hash,winning_stream_epoch,winning_source_seq,
                is_deleted,updated_at) VALUES (?,?,'full','synthetic-fan',NULL,'chat-hash',1,1,0,?)""",
                (ACCOUNT, f'chat-{chat}', now.isoformat()))
            for message in range(messages):
                insert_message(db, f'chat-{chat}', f'm-{chat}-{message}',
                    now-timedelta(days=8)+timedelta(hours=chat, minutes=message), message, updated_at=now)
    source = RecordingSource(repositories.history)
    clock = SimpleNamespace(now=now)
    stores = create_analytics_stores(backend, projections_path=tmp_path/'analytics.sqlite3',
        activation=repositories.projection_activation, canonical_identity_reader=source.read_identity,
        retention_clock=lambda: clock.now)
    analyzers = counters()
    stage = EnrichmentStage(sentiment=analyzers[0], topics_entities=analyzers[1], engagement=analyzers[2])
    pipeline = AnalyticsPipeline(source, projections=stores.projections, enrichment=stage,
        graph_projector=OwnedGraphProjector() if owned else None, clock=lambda: clock.now)
    return SimpleNamespace(repositories=repositories, source=source, clock=clock, stores=stores,
        pipeline=pipeline, analyzers=analyzers)


def insert_message(db, chat, message_id, sent_at, sequence=0, *, text='Thanks pricing', updated_at=NOW):
    db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,
        sender_platform_user_id,text,sent_at,direction,content_hash,winning_stream_epoch,
        winning_source_seq,is_deleted,updated_at) VALUES (?,?,?,'synthetic-fan',?,?,?,'message-hash',1,?,0,?)""",
        (ACCOUNT, message_id, chat, text, sent_at.isoformat(),
         'inbound' if sequence % 2 == 0 else 'outbound', sequence, updated_at.isoformat()))


def advance(db):
    db.execute('UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?', (ACCOUNT,))


def cleanup(fixture):
    closer = getattr(fixture.stores.projections, 'close_retention_scheduler', None)
    if closer:
        closer()


def cold_equal(fixture, artifact):
    cold = AnalyticsPipeline(fixture.source, clock=lambda: fixture.clock.now)
    raw = HistoryAnalyticsSource(fixture.repositories.history).account_read_model(ACCOUNT)
    expected = cold._build(ACCOUNT, raw, projection_generation=artifact.projection.projection_generation)
    assert artifact == expected


@pytest.fixture
def graph_fixture(tmp_path):
    value = make_fixture(tmp_path, conversations=3, messages=30)
    yield value
    cleanup(value)
