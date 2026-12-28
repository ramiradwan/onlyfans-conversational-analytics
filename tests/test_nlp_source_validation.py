"""Bounded job admission, fair refill and historical lane migration."""

from contextlib import contextmanager
from pathlib import Path

import pytest

from app.persistence.migrations import load_migration_catalog
from app.analytics import nlp_findings_store
from app.analytics.nlp_findings_store import FindingsStore
from app.nlp.profiles import read_profile
from tests.continuous_analytics_fixture import ACCOUNT
from tests.test_nlp_processing_publication import FIXTURES, fixture  # noqa: F401


CURRENT_SCHEMA_VERSION = load_migration_catalog(
    Path(__file__).resolve().parents[1] / 'app/analytics/sql'
)[-1].version

pytestmark = pytest.mark.ci_tier('integration')


def selected(fixture):
    store = FindingsStore(fixture.stores.projections.database)
    store.select(ACCOUNT, read_profile((FIXTURES / 'joint-profile.json').read_bytes()))
    return store


def _append_queue_sources(database, state, start, stop, lane):
    with database.transaction() as db:
        db.executemany(
            'INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,'
            'conversation_id,message_id,seen_epoch,lane) VALUES(?,?,?,?,?,?,?,?)',
            [(state['account_ref'], f'{index:064x}', 'version', 'speaker', 'chat',
              f'message-{index}', state['scan_epoch'], lane)
             for index in range(start, stop)],
        )


@pytest.mark.parametrize('lane', ['live', 'backfill'])
@pytest.mark.parametrize('vacancy', [False, True])
def test_queue_claim_and_refill_work_stays_bounded_as_one_lane_inventory_grows(fixture, monkeypatch, lane, vacancy):
    store = selected(fixture)
    database = fixture.stores.projections.database
    state = store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, lane)
    first = store.claim(ACCOUNT)
    assert first is not None
    store.release(first)
    transaction = database.transaction
    work = []
    for ordinal, (start, stop) in enumerate(((1024, 1024), (1024, 8192))):
        _append_queue_sources(database, state, start, stop, lane)
        if vacancy:
            abandoned = store.claim(ACCOUNT)
            store.abandon(abandoned, 'unsupported_input')
        steps = [0]
        def progress():
            steps[0] += 100
            return int(steps[0] > 100_000)
        @contextmanager
        def measured_transaction(*, connections=None):
            assert connections is None
            with transaction() as db:
                db.set_progress_handler(progress, 100)
                try:
                    yield db
                finally:
                    db.set_progress_handler(None, 0)
        with monkeypatch.context() as patch:
            patch.setattr(database, 'transaction', measured_transaction)
            claim = store.claim(ACCOUNT)
        assert claim is not None and claim.source_ref == f'{ordinal + 1 if vacancy else 0:064x}'
        assert store.valid_claim(claim)
        work.append(steps[0])
        store.release(claim)
        with database.read() as db:
            assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state IN ('pending','running')").fetchone()[0] == 256
    assert work[1] <= work[0] + 5_000, work


@pytest.mark.parametrize('lane', ['live', 'backfill'])
def test_late_opposite_lane_enters_full_queue_and_preserves_claim_fairness(fixture, lane):
    store = selected(fixture)
    database = fixture.stores.projections.database
    state = store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, lane)
    claim = store.claim(ACCOUNT)
    assert claim is not None
    store.release(claim)
    opposite = 'backfill' if lane == 'live' else 'live'
    _append_queue_sources(database, state, 1024, 1026, opposite)
    with database.transaction() as db:
        db.execute('UPDATE nlp_accounts SET live_claims=0 WHERE account_ref=?', (state['account_ref'],))
    lanes = []
    for _ in range(4):
        claimed = store.claim(ACCOUNT)
        assert claimed is not None
        with database.read() as db:
            row = db.execute('SELECT lane,source_version,selection_epoch,admission_epoch FROM nlp_jobs WHERE account_ref=? AND source_ref=?',
                             (state['account_ref'], claimed.source_ref)).fetchone()
        assert row['source_version'] == 'version'
        assert row['selection_epoch'] == state['selection_epoch']
        assert row['admission_epoch'] == state['admission_epoch']
        lanes.append(row['lane'])
        store.release(claimed)
    assert lanes == ['live', 'live', 'live', 'backfill']
    with database.read() as db:
        assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state IN ('pending','running')").fetchone()[0] == 256
        assert db.execute('SELECT lane FROM nlp_jobs WHERE account_ref=? AND source_ref=?',
                          (state['account_ref'], f'{1024:064x}')).fetchone()[0] == opposite


def test_backfill_refills_after_terminal_work_with_a_sustained_live_backlog(fixture):
    store = selected(fixture)
    database = fixture.stores.projections.database
    state = store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'live')
    initial = store.claim(ACCOUNT)
    store.release(initial)
    _append_queue_sources(database, state, 1024, 1026, 'backfill')
    with database.transaction() as db:
        db.execute('UPDATE nlp_accounts SET live_claims=3 WHERE account_ref=?', (state['account_ref'],))
    first_backfill = store.claim(ACCOUNT)
    assert first_backfill.source_ref == f'{1024:064x}'
    store.abandon(first_backfill, 'unsupported_input')
    lanes = []
    for _ in range(4):
        claim = store.claim(ACCOUNT)
        assert claim is not None
        with database.read() as db:
            lane = db.execute('SELECT lane FROM nlp_jobs WHERE account_ref=? AND source_ref=?',
                              (state['account_ref'], claim.source_ref)).fetchone()[0]
            assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state IN ('pending','running')").fetchone()[0] == 256
        lanes.append(lane)
        store.abandon(claim, 'unsupported_input')
    assert lanes == ['live', 'live', 'live', 'backfill']
    assert claim.source_ref == f'{1025:064x}'
    after = store.state(ACCOUNT)
    for field in ('selection_epoch', 'admission_epoch', 'scan_epoch', 'scan_complete'):
        assert after[field] == state[field]


def _add_fan_messages(database, state, fan, messages, *, coverage='pending', lane='backfill'):
    """Add messages of one fan to the queue inventory and to the report that lists what is unread."""
    with database.transaction() as db:
        db.executemany(
            'INSERT INTO nlp_sources(account_ref,source_ref,source_version,speaker_ref,'
            'conversation_id,message_id,seen_epoch,lane) VALUES(?,?,?,?,?,?,?,?)',
            [(state['account_ref'], source, 'version', fan, f'chat-{fan}', f'{fan}-{sent_at}', state['scan_epoch'], lane)
             for source, sent_at in messages])
        db.executemany(
            "INSERT INTO nlp_report_sources VALUES(?,?,?,?,'version',?,?,'pending',?,0,NULL,NULL,10000000,'inbound',"
            "'conversation',1,NULL,0,NULL,NULL)",
            [(state['account_ref'], f'{fan}-{sent_at}', f'chat-{fan}', source, fan, float(sent_at), coverage)
             for source, sent_at in messages])


def _claims(store, count, *open_conversations):
    claimed = []
    for _ in range(count):
        claim = store.claim(ACCOUNT, open_conversations=open_conversations)
        claimed.append((claim.conversation_id, claim.message_id))
        store.abandon(claim, 'unsupported_input')
    return claimed


def _references(first, count):
    # A source reference carries no order in time.
    return [(f'{first + (index * 37) % count:064x}', index) for index in range(count)]


def test_an_open_fan_is_read_newest_first_from_behind_a_full_queue(fixture, monkeypatch):
    monkeypatch.setattr(nlp_findings_store, 'OPEN_CONVERSATION_PAGE', 8)
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'backfill')
    _add_fan_messages(database, state, 'fan', _references(2000, 20))
    claimed = _claims(store, 40, 'chat-fan')
    of_fan = [message for chat, message in claimed if chat == 'chat-fan']
    assert of_fan == [f'fan-{index}' for index in reversed(range(20))]
    # The others keep every second claim, and the queue stays within its limit.
    assert [chat for chat, _ in claimed[:6]] == ['chat-fan', 'chat'] * 3
    with database.read() as db:
        assert db.execute("SELECT count(*) FROM nlp_jobs WHERE state IN ('pending','running')").fetchone()[0] <= 256


def test_a_closed_chat_ends_the_priority_and_another_chat_takes_it(fixture):
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'live')
    _add_fan_messages(database, state, 'first', _references(2000, 40), lane='live')
    _add_fan_messages(database, state, 'second', _references(3000, 40), lane='live')
    assert 'chat-first' in dict(_claims(store, 2, 'chat-first'))
    assert 'chat-first' not in dict(_claims(store, 8))
    assert _claims(store, 2, 'chat-second')[0] == ('chat-second', 'second-39')
    # A chat without a fan in the report changes nothing.
    assert dict(_claims(store, 4, 'chat-unknown')).keys() == {'chat'}


@pytest.mark.parametrize('waiting', [0, 1])
def test_a_new_message_in_another_chat_keeps_its_place_while_a_fan_is_open(fixture, waiting):
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'backfill')
    _add_fan_messages(database, state, 'fan', _references(2000, 100))
    _claims(store, 6 + waiting, 'chat-fan')
    _add_fan_messages(database, state, 'other', [(f'{4000:064x}', 0)], lane='live')
    # The queue is full, so the message enters it when the next claim has made room.
    assert ('chat-other', 'other-0') in _claims(store, 4, 'chat-fan')


@pytest.mark.parametrize('lane', ['live', 'backfill'])
def test_the_only_backfill_message_of_another_chat_keeps_its_turn_while_a_fan_is_open(fixture, lane):
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'live')
    _add_fan_messages(database, state, 'other', [(f'{2000:064x}', 0)])
    _add_fan_messages(database, state, 'fan', _references(3000, 100), lane=lane)
    # Every fourth claim is for the backfill, and the open fan takes one claim between each of them.
    claimed = _claims(store, 8, 'chat-fan')
    assert [chat for chat, _ in claimed] == ['chat-fan', 'chat', 'chat-fan', 'chat', 'chat-fan', 'chat', 'chat-fan', 'chat-other']


def test_two_open_fans_take_turns(fixture):
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'live')
    _add_fan_messages(database, state, 'first', _references(2000, 10), lane='live')
    _add_fan_messages(database, state, 'second', _references(3000, 2), lane='live')
    claimed = _claims(store, 10, 'chat-first', 'chat-second')
    assert claimed[::2] == [('chat-first', 'first-9'), ('chat-second', 'second-1'), ('chat-first', 'first-8'),
                            ('chat-second', 'second-0'), ('chat-first', 'first-7')]


def _add_report_rows(database, state, fan, times, *, coverage):
    """Messages that the report knows and the queue has no work for."""
    record = (1, "'result'", "'digest'") if coverage == 'complete' else (0, 'NULL', 'NULL')
    status = 'record' if coverage == 'complete' else 'pending'
    with database.transaction() as db:
        db.executemany(
            f"INSERT INTO nlp_report_sources VALUES(?,?,?,?,'version',?,?,'{status}','{coverage}',0,{record[1]},{record[2]},"
            f"10000000,'inbound','conversation',1,NULL,{record[0]},NULL,NULL)",
            [(state['account_ref'], f'{fan}-read-{sent_at}', f'chat-{fan}', f'read-{fan}-{sent_at}', fan, float(sent_at))
             for sent_at in times])


def test_a_message_that_arrives_goes_before_the_older_ones_that_are_still_being_looked_for(fixture, monkeypatch):
    monkeypatch.setattr(nlp_findings_store, 'OPEN_CONVERSATION_PAGE', 8)
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'live')
    _add_report_rows(database, state, 'fan', range(100, 130), coverage='complete')
    _add_fan_messages(database, state, 'fan', _references(2000, 5), lane='live')
    # Each claim looks through eight messages, so the unread ones after thirty read ones come with the fourth.
    assert _claims(store, 5, 'chat-fan')[2:] == [('chat', 'message-2'), ('chat-fan', 'fan-4'), ('chat', 'message-3')]
    _add_fan_messages(database, state, 'fan', [(f'{3000:064x}', 200)], lane='live')
    assert _claims(store, 3, 'chat-fan')[::2] == [('chat-fan', 'fan-200'), ('chat-fan', 'fan-3')]


def test_older_unread_messages_get_their_turn_while_others_keep_arriving(fixture, monkeypatch):
    monkeypatch.setattr(nlp_findings_store, 'OPEN_CONVERSATION_PAGE', 8)
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'live')
    _add_report_rows(database, state, 'fan', range(100, 130), coverage='complete')
    _add_fan_messages(database, state, 'fan', _references(2000, 5), lane='live')
    claimed = []
    for index in range(8):
        _add_report_rows(database, state, 'fan', [1000 + index], coverage='complete')
        claimed += _claims(store, 1, 'chat-fan')
    # They come with the fourth look, as in a chat where nothing arrives.
    assert claimed[3] == ('chat-fan', 'fan-4') and claimed[5] == ('chat-fan', 'fan-3'), claimed


@pytest.mark.parametrize('again', ['retry', 'expiry'])
def test_a_message_that_is_unread_again_is_read_first_in_an_open_chat(fixture, again):
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 1024, 'live')
    _add_fan_messages(database, state, 'fan', [(f'{2000:064x}', 5)], lane='live')
    if again == 'retry':
        # The first claim reads it, and the others find nothing unread in the open chat.
        assert [chat for chat, _ in _claims(store, 4, 'chat-fan')] == ['chat-fan', 'chat', 'chat', 'chat']
        assert store.retry(ACCOUNT, f'{2000:064x}')
    else:
        claim = store.claim(ACCOUNT, open_conversations=('chat-fan',))
        store.clock = lambda: claim.expires_at
    assert ('chat-fan', 'fan-5') in _claims(store, 2, 'chat-fan')


@pytest.mark.parametrize('changed', ['queue', 'report'])
def test_an_open_chat_with_nothing_to_read_is_looked_through_again_after_a_change(fixture, monkeypatch, changed):
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    ref = state['account_ref']
    _append_queue_sources(database, state, 0, 1024, 'live')
    _add_report_rows(database, state, 'fan', range(100, 130), coverage='complete')
    with database.transaction() as db:
        db.execute("INSERT INTO nlp_queue_positions VALUES(?,'pair','selection','store',1,1,'token-1',1,0,'null','[]')", (ref,))
        db.execute("INSERT INTO nlp_report_state VALUES(?,'first',1,'store','pair',1,'selected',NULL,NULL,0,0,0,0,'contract',"
                   "'available',NULL,1,NULL,0,NULL,0,1,NULL,NULL)", (ref,))
    assert dict(_claims(store, 2, 'chat-fan')).keys() == {'chat'}
    next_unread, looks = store._next_unread, []
    monkeypatch.setattr(store, '_next_unread', lambda *args: looks.append(next_unread(*args)) or looks[-1])
    _add_fan_messages(database, state, 'fan', [(f'{2000:064x}', 5)], lane='live')
    assert dict(_claims(store, 2, 'chat-fan')).keys() == {'chat'} and looks == [None, None]
    with database.transaction() as db:
        if changed == 'queue':
            db.execute("UPDATE nlp_queue_positions SET source_token='token-2'")
        else:
            db.execute("UPDATE nlp_report_state SET publication_id='second'")
    assert _claims(store, 1, 'chat-fan') == [('chat-fan', 'fan-5')]


@pytest.mark.parametrize('claimable', [True, False])
def test_finding_the_next_message_of_an_open_fan_costs_the_same_with_very_many_unread_ones(fixture, monkeypatch, claimable):
    monkeypatch.setattr(nlp_findings_store, 'OPEN_CONVERSATION_PAGE', 400)
    store = selected(fixture)
    database, state = fixture.stores.projections.database, store.state(ACCOUNT)
    transaction, steps, work, settled = database.transaction, [0], [], []
    _append_queue_sources(database, state, 0, 1024, 'live')
    store.release(store.claim(ACCOUNT))

    def progress():
        steps[0] += 100
        return 0

    @contextmanager
    def measured_transaction(*, connections=None):
        with transaction() as db:
            db.set_progress_handler(progress, 100)
            try:
                yield db
            finally:
                db.set_progress_handler(None, 0)

    for start, stop in ((0, 400), (400, 2_000)):
        times = range(-stop, -start)
        if claimable:
            _add_fan_messages(database, state, 'fan', [(f'{5000 - time:064x}', time) for time in times], lane='live')
        else:
            # The report still lists these as unread, and the queue has no work for them.
            _add_report_rows(database, state, 'fan', times, coverage='pending')
        with monkeypatch.context() as patch:
            patch.setattr(database, 'transaction', measured_transaction)
            measured = []
            for _ in range(2 + stop // nlp_findings_store.OPEN_CONVERSATION_PAGE):
                steps[0] = 0
                claim = store.claim(ACCOUNT, open_conversations=('chat-fan',))
                measured.append(steps[0])
                store.release(claim)
        work.append(max(measured))
        settled.append(measured[-1])
        store = FindingsStore(database)
    assert work[1] <= work[0] + 1_000, work
    if not claimable:
        # Once nothing is unread, a claim no longer looks.
        assert settled[1] <= settled[0] + 1_000 < work[0] - 1_000, (settled, work)


def test_source_lane_migration_preserves_populated_inventory_and_claims(fixture, tmp_path, monkeypatch):
    import shutil
    from pathlib import Path
    from app.analytics.database import ProjectionsDatabase
    from app.analytics.database import checked_store_id

    profile = read_profile((FIXTURES / 'joint-profile.json').read_bytes())
    catalog = Path(__file__).parents[1] / 'app/analytics/sql'
    previous = tmp_path / 'previous-catalog'
    previous.mkdir()
    for source in catalog.glob('*.sql'):
        if int(source.name[:4]) <= 30:
            shutil.copy2(source, previous / source.name)
    path = tmp_path / 'upgrade.sqlite3'
    database = ProjectionsDatabase(path, migrations_dir=previous)
    store = FindingsStore(database)
    with database.transaction() as db:
        from app.analytics.opaque_refs import account_ref
        db.execute("INSERT INTO nlp_accounts(account_ref,profile_json,selection_epoch,mode) VALUES(?,?,1,'enabled')",
                   (account_ref(ACCOUNT), profile.model_dump_json()))
    state = store.state(ACCOUNT)
    _append_queue_sources(database, state, 0, 512, 'backfill')
    # Recreate an active v30 claim before the indexed queue existed.
    with database.transaction() as db:
        expires = store.clock() + 120
        claim = nlp_findings_store.Claim(state['account_ref'], '0' * 64, 'version', state['selection_epoch'],
            state['admission_epoch'], 'a' * 32, 'chat', 'message-0', expires)
        db.execute("INSERT INTO nlp_jobs(account_ref,source_ref,source_version,selection_epoch,admission_epoch,"
                   "state,lane,owner,expires_at) VALUES (?,?,?,?,?,'running','backfill',?,?)",
                   (claim.account_ref, claim.source_ref, claim.source_version, claim.selection_epoch,
                    claim.admission_epoch, claim.owner, expires))
    assert store.valid_claim(claim)
    def content(database):
        with database.read() as db:
            values = {table: [tuple(row[k] for k in row.keys() if k not in ('read_metadata', 'record_digest'))
                              for row in db.execute(f'SELECT * FROM {table} ORDER BY 1,2')]
                      for table in ('nlp_sources', 'nlp_jobs')}
            removed = {'inventory_digest', 'scan_cursor', 'scan_identity', 'acknowledged_revision',
                       'availability_revision', 'completion_revision'}
            values['nlp_accounts'] = [
                {('queue_epoch' if k == 'notification_revision' else k): row[k] for k in row.keys() if k not in removed}
                for row in db.execute('SELECT * FROM nlp_accounts ORDER BY account_ref')
            ]
            return values
    before = content(database)
    with database.read() as db:
        before_identity = tuple(db.execute('SELECT store_id,schema_identity FROM projection_store_identity').fetchone())
    upgraded = ProjectionsDatabase(path)
    jobs = {row[:2] for row in before['nlp_jobs']}
    progress = dict(progress_epoch=0, progress_total=0, progress_assessed=0,
                    progress_partial=0, progress_unreadable=0, progress_unknown=0)
    assert content(upgraded) == {
        'nlp_accounts': [{**row, **progress} for row in before['nlp_accounts']],
        'nlp_sources': [(*row, int(row[:2] in jobs), None, None) for row in before['nlp_sources']],
        'nlp_jobs': [(*row, None, None) for row in before['nlp_jobs']],
    }
    with upgraded.read() as db:
        names = {row[1] for row in db.execute('PRAGMA table_info(nlp_accounts)')}
        assert names == set(before['nlp_accounts'][0]) | progress.keys()
        assert checked_store_id(db) == before_identity[0]
        assert tuple(db.execute('SELECT store_id,schema_identity FROM projection_store_identity').fetchone()) == before_identity
    with upgraded.read() as db:
        upgraded.verify_capacity_in(db)
        assert upgraded.scan_capacity(db)['source_rows'] == 512
    restarted = FindingsStore(upgraded)
    assert restarted.valid_claim(claim)
    restarted.release(claim)
    assert restarted.claim(ACCOUNT).source_ref == claim.source_ref
    assert upgraded.migration_runner.run() == []
    with upgraded.read() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == CURRENT_SCHEMA_VERSION
