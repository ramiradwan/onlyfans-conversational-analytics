"""Synthetic canonical conversations for incremental analytics checks."""

from datetime import datetime, timedelta, timezone
from shutil import copyfile
from types import SimpleNamespace

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.factory import create_analytics_stores
from app.analytics.message_analysis.thread import MessageAnalysisFollower
from app.persistence.factory import create_canonical_repositories
from tests.message_analysis_fixture import settle_rows
from tests.wait_support import TEST_WAIT_SECONDS

NOW = datetime(2026, 9, 18, 12, tzinfo=timezone.utc)
ACCOUNT = 'synthetic-continuous-owner'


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


def make_fixture(tmp_path, backend='sqlite', *, conversations=3, messages=3, now=NOW,
                 initial_revision=1, schema=()):
    if schema:
        tmp_path.mkdir(parents=True, exist_ok=True)
        for path in schema:
            copyfile(path, tmp_path / path.name)
    paths = {"canonical_path": tmp_path / "canonical.sqlite3"} if backend == "sqlite" else {}
    repositories = create_canonical_repositories(backend, **paths)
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
    return _open_analysis(tmp_path, repositories, now)


def reopen_fixture(directory, now):
    repositories = create_canonical_repositories("sqlite", canonical_path=directory / "canonical.sqlite3")
    return _open_analysis(directory, repositories, now)


def _open_analysis(tmp_path, repositories, now):
    source = HistoryAnalyticsSource(repositories.history)
    clock = SimpleNamespace(now=now)

    def time():
        return clock.now

    stores = create_analytics_stores(projections_path=tmp_path / "analytics.sqlite3",
                                     canonical_database=repositories.database, retention_clock=time)
    rows = MessageAnalysisFollower(repositories.database, stores.projections, lambda _: True, time)

    def follow():
        settle_rows(repositories.database, stores.projections.database, time)

    return SimpleNamespace(repositories=repositories, source=source, clock=clock, stores=stores,
                           rows=rows, follow=follow)


def dominant_fixture(path, schema=(), *, size=1024):
    f = make_fixture(path, conversations=3, messages=0, initial_revision=0, schema=schema)
    with f.repositories.database.transaction() as db:
        for i in range(size):
            insert_message(db, 'chat-0', f'dominant-{i}', NOW - timedelta(hours=2) + timedelta(seconds=i), i)
        for chat in (1, 2):
            insert_message(db, f'chat-{chat}', f'small-{chat}', NOW - timedelta(hours=3), 0)
    return f


def insert_message(db, chat, message_id, sent_at, sequence=0, *, text='Thanks pricing', updated_at=NOW):
    db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,
        sender_platform_user_id,text,sent_at,direction,content_hash,winning_stream_epoch,
        winning_source_seq,is_deleted,updated_at) VALUES (?,?,?,'synthetic-fan',?,?,?,'message-hash',1,?,0,?)""",
        (ACCOUNT, message_id, chat, text, sent_at.isoformat(),
         'inbound' if sequence % 2 == 0 else 'outbound', sequence, updated_at.isoformat()))


def advance(db):
    db.execute('UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?', (ACCOUNT,))


def cleanup(fixture):
    assert fixture.rows.close(TEST_WAIT_SECONDS)
    fixture.stores.projections.close()
    if fixture.repositories.temporary_directory is not None:
        fixture.repositories.temporary_directory.cleanup()


def stored_ids(fixture):
    """The message ordering keys still present in the analysis file."""
    with fixture.stores.projections.database.read_snapshot() as db:
        return {row[0] for row in db.execute("SELECT message_id FROM message_analysis")}


def check_summary(fixture, *windows):
    """Compare settled rows and their rendered periods with a fresh whole-account calculation."""
    from app.analytics.graph_export import export_account
    from tests.message_analysis_fixture import _with_failed, differences, expected_summary, summary

    fixture.follow()
    model = fixture.source.account_read_model(ACCOUNT)
    artifact = export_account(ACCOUNT, model, cutoff=fixture.clock.now - timedelta(days=90))
    # The live reader rounds once per account. The export averages rounded chat values.
    expected = _with_failed(artifact.projection, [])
    with fixture.rows.snapshot(ACCOUNT) as (state, _):
        for start, end in ((None, None), *windows):
            wrong = list(differences(summary(state, start, end), expected_summary(expected, [], start, end)))
            assert not wrong, wrong[:3]
        assert {m.conversation_ref: m for m in state.conversation_metrics} == {
            m.conversation_ref: m for m in expected.conversation_metrics
        }
    return artifact
