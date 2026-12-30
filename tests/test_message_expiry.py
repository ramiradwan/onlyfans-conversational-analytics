"""Messages that expire together, compared with the same messages expiring one at a time."""

import json
import random
import shutil
from collections import Counter
from contextlib import closing, nullcontext
from datetime import timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from app.persistence import retention as module
from app.persistence.factory import create_canonical_repositories
from app.persistence.retention import CreatorVaultRetention, _iso
from app.services.retention_maintenance import SWEEP_TRANSACTION_SECONDS, RetentionMaintenance
from tests import test_creator_vault_retention as vault
from tests.continuous_analytics_fixture import ACCOUNT, advance, reopen_fixture
from tests.test_findings_erasure import finish, resources
from tests.test_report_maintenance import _insert_chat, _insert_message, authority_basis, drain, env, maintained

pytestmark = pytest.mark.ci_tier("integration")
CHATS = ("kept", "lost", "mixed", "shared")
ARCHIVES = {"none": ("disabled", None), "finite": ("finite", 40), "unlimited": ("indefinite_until_delete", None)}
LATER = timedelta(days=22)
# Values drawn at random, read from the wall clock or counted per replay row.
CHANCE = {
    "account_heads": {"updated_at"},
    "canonical_revision_marks": {"mark"},
    "message_analysis_accounts": {"mark"},
    "analytics_source_tokens": {"token"},
    "analytics_change_heads": {"safety_identity"},
    # All of these changes belong to one commit. Only their order within it differs.
    "analytics_dirty_scopes": {"last_change_revision"},
    "projection_activation_intents": {"requested_at", "projection_committed_at", "activated_at", "generation_id"},
    "projection_accounts": {"generation_id", "generated_at"},
    "projection_change_log": {"generation_id", "committed_at"},
    "nlp_report_state": {"publication_id"},
}
QUEUES = {"projection_work", "projection_work_applied", "sqlite_sequence"}
# Counters of publications. A sweep in several transactions publishes and replays more than once.
SEVERAL = {
    "account_heads": {"view_revision"},
    "canonical_change_record": {"revision"},
    "projection_accounts": {"read_revision"},
    "nlp_accounts": {"admission_epoch", "queue_epoch"},
    "nlp_report_state": {"publication_revision"},
}


def history(x, rng, archive):
    """One chat loses every message, one none and two some, each with saved results. Return what is due LATER."""
    vault.legacy_account(x.repository.database, ACCOUNT)
    chosen, horizon = ARCHIVES[archive]
    with x.repository.database.transaction() as db:
        for chat in CHATS:
            _insert_chat(db, x.now, chat, f"fan-{chat}")
        ages = {"lost": (19, 30), "kept": (0, 8)}
        rows = [(chat, f"{chat}-{n}", rng.choice([f"fan-{chat}", "guest"] if chat == "shared" else [f"fan-{chat}"]),
                 rng.choice(["echo wave", "café echo", "ping"]), rng.randrange(*ages.get(chat, (0, 30))),
                 rng.choice(["inbound", "outbound"]), False)
                for chat in CHATS for n in range(rng.randrange(5, 9))]
        rows += [(chat, f"{chat}-aged-{age}", f"fan-{chat}", "echo", age, "inbound", False)
                 for chat in ("mixed", "shared") for age in (1, 29)]
        rng.shuffle(rows)
        for index, row in enumerate(rows):
            _insert_message(db, x.now, index, *row)
        db.execute("INSERT INTO ingest_streams VALUES (?,'installation','stream',?)", (ACCOUNT, x.now.isoformat()))
        db.executemany("INSERT INTO raw_ingest_events VALUES (?,'installation','stream',?,?,'passive',?,?,?,?)", [
            (ACCOUNT, f"event-{index}", index, x.now.isoformat(), f"print-{index}",
             json.dumps({"change": {"message": {"message_id": row[1], "chat_id": row[0], "text": row[3]}}}),
             _iso(x.now - timedelta(days=row[4])))
            for index, row in enumerate(rows, 1)])
        # Unfinished snapshot uploads with one message each. Some are too old later whatever they hold.
        for index, row in enumerate(rows[::3]):
            upload = (ACCOUNT, "installation", "stream", f"upload-{index}")
            created = _iso(x.now - timedelta(days=rng.choice([0, 9])))
            db.execute("""INSERT INTO snapshot_uploads(
                              creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,through_seq,chunk_count,
                              expected_chats,expected_messages,expected_coverage_evidence,begin_fingerprint,state,created_at)
                          VALUES (?,?,?,?,0,2,0,2,0,'print','staging',?)""", (*upload, created))
            db.execute("INSERT INTO snapshot_chunks VALUES (?,?,?,?,0,'message',1,'print',?)", (*upload, created))
            db.execute("""INSERT INTO snapshot_message_records(
                              creator_account_id,agent_installation_id,agent_stream_id,snapshot_id,message_id,chat_id,
                              chunk_index,record_json,is_tombstone,sender_platform_user_id,text,sent_at,direction,content_hash)
                          VALUES (?,?,?,?,?,?,0,'{}',0,?,?,?,?,'hash')""",
                       (*upload, row[1], row[0], row[2], row[3], _iso(x.now - timedelta(days=row[4])), row[5]))
        advance(db)
    retention = CreatorVaultRetention(x.repository.database, clock=lambda: x.f.clock.now, indefinite_gate=lambda: True)
    if horizon or chosen != "disabled":
        retention.set_policy(ACCOUNT, chosen, finite_horizon_days=horizon, creator_action_ref="test")
    # Some messages of an archive keep only the working purpose.
    unarchived = {row[1] for row in rows if archive == "none" or rng.random() < 0.5}
    with x.repository.database.transaction() as db:
        db.executemany("UPDATE archive_membership SET vault_purpose=0,vault_policy_revision=NULL WHERE message_id=?",
                       [(message,) for message in unarchived])
        CreatorVaultRetention._queue_reseed(db, ACCOUNT, _iso(x.now))
    x.f.repositories.projection.catch_up(ACCOUNT)
    drain(x)
    maintained(x, x.cut)
    x.f.follow()
    return {row[1]: row[0] for row in rows
            if row[4] + LATER.days >= (30 if row[1] in unarchived else horizon or 10 ** 6)}


def opened(folder, clock):
    """Open the stores as a new process does."""
    f = reopen_fixture(folder, clock.now)
    f.retention = CreatorVaultRetention(f.repositories.database, clock=lambda: f.clock.now, indefinite_gate=lambda: True)
    return f


def contents(f, *, several=False):
    """Every table of the three stores, without the columns of CHANCE."""
    result = {}
    for database in (f.repositories.database, f.repositories.projection_database, f.stores.projections.database):
        with database.read() as db:
            for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                if table in QUEUES or several and table in ("projection_change_log", "projection_activation_intents"):
                    continue
                left_out = CHANCE.get(table, set()) | (SEVERAL.get(table, set()) if several else set())
                rows = [{name: row[name] for name in row.keys() if name not in left_out}
                        for row in db.execute(f'SELECT * FROM "{table}"')]
                if table == "projection_analytics":
                    for row in rows:
                        row["document_json"] = {name: {key: value for key, value in metric.items() if key != "as_of"}
                                                for name, metric in json.loads(row["document_json"]).items()}
                result[Path(database.path).name, table] = sorted(rows, key=repr)
    return result


def replay(f):
    f.repositories.projection.catch_up(ACCOUNT)
    f.follow()
    finish(resources(f)[2])
    # Its random mark is omitted from contents. Verify the match in each copy.
    assert f.rows.read(ACCOUNT, lambda rows: rows.creator_metrics is not None, timeout=0)


def replay_rows(f):
    with f.repositories.database.read() as db:
        return [(row[0], json.loads(row[1]), row[2]) for row in db.execute(
            "SELECT conversation_id,message_ids,erase FROM projection_work WHERE completed_at IS NULL ORDER BY work_id")]


def expire_one_by_one(f, order):
    """Remove the messages in one transaction, each with a barrier, a removal and a replay of its own."""
    def one_by_one(db, account, due, now, deadline):
        assert {message for _, message in due} == set(order)
        for message in order:
            f.retention._record_barrier(db, account, "message", message, "retention_expiry", f.clock.now)
            f.retention._purge_scope(db, account, "message", message)
        return order, True

    f.retention._expire_messages = one_by_one
    assert f.retention.enforce(ACCOUNT) == order


@pytest.mark.parametrize("seed,archive", [(1, "none"), (2, "finite"), (3, "unlimited")])
def test_messages_expiring_together_leave_what_one_at_a_time_leaves(env, tmp_path, monkeypatch, seed, archive):
    rng = random.Random(seed)
    x = env(messages=())
    due = history(x, rng, archive)
    clock, folder = x.f.clock, Path(x.repository.database.path).parent
    assert not list(folder.glob("*-wal"))
    places = {name: shutil.copytree(folder, tmp_path / name) for name in ("together", "one-by-one", "passes")}
    clock.now += LATER
    monkeypatch.setattr(module, "EXPIRY_GROUP_SIZE", rng.randrange(2, 6))

    f = opened(places["together"], clock)
    before = contents(f)
    saved = {row["message_id"] for row in before["analytics.sqlite3", "nlp_report_sources"]}
    assert saved >= set(due) and before["analytics.sqlite3", "nlp_report_findings"]
    assert {row["message_id"] for row in before["analytics.sqlite3", "message_analysis"]} == saved
    for slot in (0, 1):
        assert {row["message_id"] for row in before["projections.sqlite3", "projection_messages"]
                if row["projection_slot"] == slot} == saved, "the replay changes two filled inbox slots"
    order = f.retention.enforce(ACCOUNT)
    assert set(order) == set(due) and len(order) == len(due) > 2
    rows = replay_rows(f)
    assert sorted(row[0] for row in rows) == sorted(set(due.values())), "each chat has one replay"
    assert all(erase == 0 and set(ids) == {m for m in due if due[m] == chat} for chat, ids, erase in rows)
    # The process ends here. The stores alone carry the rest.
    f = opened(places["together"], clock)
    replay(f)

    single = opened(places["one-by-one"], clock)
    expire_one_by_one(single, order)
    assert len(replay_rows(single)) == len(order)
    replay(single)
    assert contents(f) == contents(single)
    for (_, table), records in contents(f).items():
        if table in ("account_messages", "projection_messages", "message_analysis", "nlp_sources", "nlp_report_sources", "nlp_report_findings"):
            assert not {row["message_id"] for row in records} & set(due), table

    removed, finished = [], False
    while not finished:
        # Every pass starts from the stores of a process that ended after any earlier pass.
        f = opened(places["passes"], clock)
        expired, finished = f.retention.enforce_within(ACCOUNT, 0)
        assert len(expired) <= module.EXPIRY_GROUP_SIZE
        removed += expired
        if rng.random() < 0.4:
            replay(opened(places["passes"], clock))
    assert removed == order
    replay(f)
    assert contents(f, several=True) == contents(single, several=True)


@pytest.fixture
def due_messages(tmp_path, monkeypatch):
    """Seven messages that are due in two chats, and one that is not."""
    db = vault.database(tmp_path / "canonical.sqlite3")
    vault.legacy_account(db)
    for n in range(8):
        vault.seed_message(db, message_id=f"message-{n}", chat_id=f"chat-{n % 2}", sender_id=f"fan-{n % 2}",
                           sent_at=vault.NOW - timedelta(days=0 if n == 7 else 40 - n))
    monkeypatch.setattr(module, "EXPIRY_GROUP_SIZE", 2)

    def left():
        with db.read() as connection:
            return connection.execute("SELECT count(*) FROM account_messages").fetchone()[0]
    return SimpleNamespace(db=db, left=left, retention=CreatorVaultRetention(db, clock=lambda: vault.NOW))


def sweep(due_messages, **options):
    return RetentionMaintenance(due_messages.db, clock=lambda: vault.NOW, **options).run_once().expired_message_count


@pytest.mark.parametrize("budget", [0, SWEEP_TRANSACTION_SECONDS])
def test_periodic_sweep_frees_the_write_lock_between_short_transactions(due_messages, monkeypatch, budget):
    # Each group uses one budget on the test clock.
    ticks = iter(range(100))
    monkeypatch.setattr(module, "monotonic", lambda: next(ticks) * budget)
    left, notified = [], []

    def rest(seconds):
        assert seconds > .1, "a waiting writer tries again every tenth of a second"
        # Another connection gets the write lock here.
        with due_messages.db.transaction() as connection:
            connection.execute("UPDATE account_heads SET updated_at=updated_at")
        left.append(due_messages.left())
        return False

    assert sweep(due_messages, on_source_change=notified.append, transaction_seconds=budget,
                 stopping=SimpleNamespace(wait=rest)) == 7
    assert left == [6, 4, 2] and due_messages.left() == 1
    assert notified == [vault.ACCOUNT]


def test_an_import_during_a_sweep_is_older_than_the_barrier_that_removes_it(due_messages):
    clock = SimpleNamespace(now=vault.NOW)
    retention = CreatorVaultRetention(due_messages.db, clock=lambda: clock.now)
    retention.set_policy(vault.ACCOUNT, "finite", finite_horizon_days=30, creator_action_ref="enable")
    # The new policy has removed what was due.
    for n in range(3):
        vault.seed_message(due_messages.db, message_id=f"late-{n}", chat_id="chat-0", sent_at=vault.NOW - timedelta(days=50))

    def rest(seconds):
        clock.now += timedelta(seconds=1)
        if clock.now == vault.NOW + timedelta(seconds=1):
            retention.import_message(
                vault.ACCOUNT, action_ref="import",
                conversation={"chat_id": "chat-1", "platform_user_id": "fan-1"},
                message={"message_id": "imported", "chat_id": "chat-1", "sender_platform_user_id": "fan-1",
                         "text": "imported", "sent_at": _iso(clock.now - timedelta(days=30) + timedelta(microseconds=1)), "direction": "inbound"})
        return False

    RetentionMaintenance(due_messages.db, clock=lambda: clock.now, transaction_seconds=0,
                         stopping=SimpleNamespace(wait=rest)).run_once()
    # The import was still eligible when saved. The next sweep sees its deadline.
    clock.now += timedelta(seconds=1)
    RetentionMaintenance(due_messages.db, clock=lambda: clock.now).run_once()
    barriers = {row["scope_key"]: row["deleted_at"] for row in retention.barriers(vault.ACCOUNT)}
    assert barriers["imported"] > _iso(vault.NOW + timedelta(seconds=1))


def test_stopping_ends_the_sweep_after_a_transaction_and_the_next_one_goes_on(due_messages):
    stopping, notified = Event(), []
    stopping.set()
    assert sweep(due_messages, on_source_change=notified.append, transaction_seconds=0, stopping=stopping) == 2
    assert due_messages.left() == 6 and notified == [vault.ACCOUNT]
    assert sweep(due_messages) == 5 and due_messages.left() == 1


def test_expiry_ties_cross_query_and_transaction_boundaries(tmp_path, monkeypatch):
    # Three rows per query, two per group. All seven share the same source instant.
    db = vault.database(tmp_path / "ties.sqlite3")
    for index in reversed(range(7)):
        vault.seed_message(db, message_id=f"message-{index}", chat_id=f"chat-{index % 2}",
                           sender_id=f"fan-{index % 2}", sent_at=vault.NOW - timedelta(days=90))
    monkeypatch.setattr(module, "EXPIRY_GROUP_SIZE", 2)
    retention = CreatorVaultRetention(db, clock=lambda: vault.NOW)
    first, finished = retention.enforce_within(vault.ACCOUNT, 0)
    assert first == ["message-0", "message-1"] and not finished
    # Restart without carrying over the original cursor, then cross a query boundary.
    resumed = CreatorVaultRetention(db, clock=lambda: vault.NOW)
    rest = resumed.enforce(vault.ACCOUNT)
    assert first + rest == [f"message-{i}" for i in range(7)]
    assert [row["scope_key"] for row in resumed.barriers(vault.ACCOUNT)] == first + rest
    with db.read() as connection:
        queued = connection.execute(
            "SELECT conversation_id, message_ids FROM projection_work WHERE work_kind='entity' ORDER BY work_id"
        ).fetchall()
    assert [(chat, json.loads(ids)) for chat, ids in queued] == [
        ("chat-0", ["message-0"]), ("chat-1", ["message-1"]),
        ("chat-0", ["message-2", "message-4", "message-6"]), ("chat-1", ["message-3", "message-5"]),
    ]


def test_short_expiry_transactions_do_not_rescan_the_backlog(due_messages, monkeypatch):
    db = due_messages.db

    def work():
        with db.transaction() as connection:
            ticks = 0

            def tick():
                nonlocal ticks
                ticks += 1
                return 0

            connection.execute("SAVEPOINT partial")
            connection.set_progress_handler(tick, 100)
            try:
                expired, finished = due_messages.retention._enforce_in_transaction(
                    connection, vault.ACCOUNT, vault.NOW, 0)
                assert len(expired) == module.EXPIRY_GROUP_SIZE and not finished
            finally:
                connection.set_progress_handler(None, 0)
            connection.execute("ROLLBACK TO partial")
            connection.execute("RELEASE partial")
        return ticks

    small = work()
    with db.transaction() as connection, monkeypatch.context() as setup:
        setup.setattr(db, "transaction", lambda: nullcontext(connection))
        for index in range(256):
            vault.seed_message(db, message_id=f"extra-{index}", chat_id=f"chat-{index % 2}",
                               sender_id=f"fan-{index % 2}", sent_at=vault.NOW - timedelta(days=31))
    large = work()
    assert 0 < small and 0 < large <= small + 3, (small, large)


def test_a_transaction_ends_with_the_group_that_reaches_the_time_limit(due_messages, monkeypatch):
    # The clock moves by one second at each reading: at the start and after each group.
    monkeypatch.setattr(module, "monotonic", iter(range(100)).__next__)
    results = [due_messages.retention.enforce_within(vault.ACCOUNT, seconds) for seconds in (2, 0, 9)]
    assert [(len(expired), finished) for expired, finished in results] == [(4, False), (2, False), (1, True)]


@pytest.mark.parametrize("state,left", [("missing", 1), ("first two stay", 3), ("all stay", 8)])
def test_a_removal_ends_when_a_due_message_is_missing_or_stays(due_messages, state, left):
    with closing(due_messages.db.connect()) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        if state == "missing":
            connection.execute("DELETE FROM account_messages WHERE message_id='message-2'")
        else:
            connection.execute(f"""CREATE TRIGGER removal_does_nothing BEFORE DELETE ON account_messages
                                   WHEN {state == "all stay":d} OR OLD.message_id IN ('message-0','message-2')
                                   BEGIN SELECT RAISE(IGNORE); END""")
        old = _iso(vault.NOW - timedelta(days=31))
        connection.execute("""INSERT INTO raw_ingest_events
                              VALUES (?,'installation','stream','event',1,'passive',?,'print','{}',?)""", (vault.ACCOUNT, old, old))
        assert connection.execute("SELECT count(*) FROM archive_membership").fetchone()[0] == 8
        connection.commit()
    # A third rest fails. Six messages in groups of two take at most three transactions.
    rests = iter([False, False])
    sweep(due_messages, transaction_seconds=0, stopping=SimpleNamespace(wait=lambda seconds: next(rests)))
    sweep(due_messages)
    assert due_messages.left() == left
    with due_messages.db.read() as connection:
        assert connection.execute("SELECT count(*) FROM raw_ingest_events").fetchone()[0] == 0


@pytest.fixture
def inbox(due_messages):
    """The stores of the due messages after a first replay, and what its two slots show."""
    repositories = create_canonical_repositories("sqlite", canonical_path=due_messages.db.path)
    with due_messages.db.transaction() as connection:
        connection.execute("UPDATE account_heads SET canonical_revision=1")
        CreatorVaultRetention._queue_reseed(connection, vault.ACCOUNT, _iso(vault.NOW - timedelta(days=1)))
    repositories.projection.catch_up(vault.ACCOUNT)

    def shown():
        with repositories.projection_database.read() as connection:
            return {tuple(row) for row in connection.execute("SELECT projection_slot,message_id FROM projection_messages")}

    def withheld():
        with repositories.database.read() as connection:
            return repositories.database.projection_deletion_pending_in(connection, vault.ACCOUNT)

    assert len(shown()) == 16 and not withheld()
    return SimpleNamespace(repositories=repositories, shown=shown, withheld=withheld)


def test_the_inbox_stays_open_while_a_sweep_removes_and_replays(due_messages, inbox):
    seen = []

    def rest(seconds):
        for replay in (lambda account: None, inbox.repositories.projection.catch_up):
            replay(vault.ACCOUNT)
            seen.append((inbox.withheld(), len(inbox.shown())))
        return False

    sweep(due_messages, transaction_seconds=0, stopping=SimpleNamespace(wait=rest))
    assert seen == [(False, shown) for shown in (16, 12, 12, 8, 8, 4)] and not inbox.withheld()


@pytest.mark.parametrize("change,kept", [
    ("INSERT ON projection_work WHEN NEW.work_kind='reseed' BEGIN DELETE FROM projection_work WHERE work_id=NEW.work_id", 0),
    ("""INSERT ON projection_work WHEN NEW.canonical_revision IN (3,5,7)
        BEGIN DELETE FROM projection_work WHERE work_id=NEW.work_id AND work_kind='reseed'""", 4),
    ("""DELETE ON account_messages WHEN OLD.message_id='message-5' BEGIN
        UPDATE account_heads SET canonical_revision=canonical_revision+1;
        INSERT INTO projection_work(creator_account_id,canonical_revision,work_kind,created_at)
        SELECT creator_account_id,canonical_revision,'reseed',updated_at FROM account_heads""", 8),
], ids=["none", "fewer", "more"])
def test_full_replays_stay_when_their_number_differs_from_the_removed_messages(due_messages, inbox, change, kept):
    with due_messages.db.transaction() as connection:
        connection.execute(f"CREATE TRIGGER other_queue AFTER {change}; END")
    assert sweep(due_messages) == 7
    with due_messages.db.read() as connection:
        queued = Counter(row[0] for row in connection.execute(
            "SELECT work_kind FROM projection_work WHERE completed_at IS NULL"))
    assert queued == Counter({"entity": 2, **({"reseed": kept} if kept else {})}) and inbox.withheld() == bool(kept)
    inbox.repositories.projection.catch_up(vault.ACCOUNT)
    assert inbox.shown() == {(0, "message-7"), (1, "message-7")} and not inbox.withheld()


def test_a_removal_in_one_transaction_is_undone_by_an_error(due_messages):
    with due_messages.db.transaction() as connection:
        connection.execute("""CREATE TRIGGER failing_removal BEFORE DELETE ON account_messages WHEN OLD.message_id='message-5'
                              BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
    assert sweep(due_messages) == 0 and due_messages.left() == 8
    with due_messages.db.transaction() as connection:
        connection.execute("DROP TRIGGER failing_removal")
    assert sweep(due_messages) == 7 and due_messages.left() == 1
