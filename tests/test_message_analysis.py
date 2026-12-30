"""The analysis rows equal a new analysis of the messages, whatever happened to the messages or to either file."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta, timezone
from math import inf
from pathlib import Path
import re
from shutil import copyfile
import sqlite3
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import app.main as main
from app.analytics import runtime as analytics_runtime
from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.database import ProjectionsDatabase
from app.analytics.message_analysis import check, follow, thread as thread_module
from app.analytics.message_analysis.read import MessageAnalysisUnavailable, message_analysis_follows
from app.persistence.deletion_scope import microseconds
from app.analytics.message_analysis.thread import MessageAnalysisFollower
from app.analytics.opaque_refs import account_ref
from app.core.config import settings
from app.persistence import database as database_module, retention
from app.persistence.backup import backup_canonical_database, backup_projections_database
from app.persistence.deletion_operations import ManagedDeletionOperations
from app.persistence.migrations import load_migration_catalog
from app.persistence.retention_restore import restore_backup_pair_with_deletion_barriers
from app.security import analysis_authorization
from app.services.derived_deletion import DerivedDeletionService
from app.services.retention_maintenance import FirstSweep
from tests.message_analysis_fixture import (
    Analyzer, Changes, World, check_equal, check_nothing_removed_is_shown, digest, keep, stored_rows, stored_sums,
)

pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]

CRASH_WORKER = Path(__file__).with_name("message_analysis_crash_worker.py")
# One of the endings that the fixture gives to its messages.
UNLUCKY = " #weekend"


@pytest.mark.parametrize("days", [30, 90, 365, None], ids=["off", "quarter", "year", "unlimited"])
def test_follow_matches_fresh_archive_rebuild(tmp_path, monkeypatch, days):
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    world = World(tmp_path, working_days=30 if days == 30 else 90)
    account, = world.accounts
    if days != 30:
        world.retention.set_policy(account.name, "indefinite_until_delete" if days is None else "finite",
                                   finite_horizon_days=days, creator_action_ref="archive")
    chat = world.add_chat(account)
    for age in (2, 1, 21, 4, 89, 190, 1096):
        if days is not None and age >= days:
            continue
        world.add_message(account, chat, world.now - timedelta(days=age))
        world.follow()
    incremental = stored_rows(world), stored_sums(world)
    assert len(incremental[0]) == (4 if days == 30 else 5)
    fresh = tmp_path / "rebuild"
    fresh.mkdir()
    keep(world.messages, fresh / world.messages.path.name)
    world.open(fresh)
    world.follow()
    assert (stored_rows(world), stored_sums(world)) == incremental


def test_new_account_can_compare_two_complete_months_without_archive(tmp_path):
    world = World(tmp_path)
    world.now = world.now.replace(month=3, day=1, hour=0)
    account, = world.accounts
    assert not world.retention.policy(account.name).enabled
    chat = world.add_chat(account)
    current = {world.add_message(account, chat, world.now.replace(month=month, day=day))
               for month, day in ((1, 1), (1, 31), (2, 1), (2, 28))}
    boundary = world.add_message(account, chat, world.now - timedelta(days=90))
    world.follow()
    assert {row.message_id for row in stored_rows(world, account).values()} == current
    assert world.retention.enforce(account.name) == [boundary]
    world.follow()
    assert {row.message_id for row in stored_rows(world, account).values()} == current


def test_daily_check_skips_expired_text_and_repairs_current_score_before_cleanup(tmp_path):
    world = World(tmp_path, working_days=30)
    world.now = world.now.replace(hour=0, minute=0, second=0, microsecond=0)
    world.now -= timedelta(microseconds=1)
    account, = world.accounts
    chat = world.add_chat(account)
    old = world.add_message(account, chat, world.now - timedelta(days=30) + timedelta(microseconds=1))
    current = world.add_message(account, chat, world.now)
    world.follow()
    assert len(stored_rows(world)) == 2
    assert change_rows(world, "UPDATE message_analysis SET score=score+1 WHERE message_id=?", (current,)) == 1

    world.now += timedelta(microseconds=1)
    assert reason(world, account) == "expired"
    with patch.object(Analyzer, "__call__", wraps=world.analyzer.__call__) as analyze:
        world.follow()
    assert [call.args[1]["message_id"] for call in analyze.call_args_list] == [current]
    assert value(world, "SELECT count(*) FROM message_analysis WHERE message_id=?", old) == 0
    assert value(world, "SELECT repairs FROM message_analysis_accounts") == 1
    with world.read(account) as state:
        assert state.creator_metrics.message_count == 1


def test_worker_rechecks_the_deadline_after_analysis_before_saving(tmp_path):
    world = World(tmp_path, working_days=30)
    account, = world.accounts
    chat = world.add_chat(account)
    old = world.add_message(account, chat, world.now - timedelta(days=30) + timedelta(seconds=1))
    current = world.add_message(account, chat, world.now)
    write = world.worker._write

    def cross_deadline(group):
        if any(getattr(row, "message_id", None) == old for _, row in group.outcomes):
            world.now += timedelta(seconds=1)
            write(group)
            assert not stored_rows(world)
            world.worker._write = write
        else:
            write(group)

    world.worker._write = cross_deadline
    world.follow()
    assert world.worker._write == write
    assert value(world, "SELECT message_id FROM message_analysis") == current


def test_gate_rollback_does_not_stall_a_second_account(tmp_path, monkeypatch):
    world = World(tmp_path, ("first", "second"))
    first, second = world.accounts
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
    from app.persistence.retention import RetentionPolicyError, account_kept_days
    from app.services.retention_maintenance import RetentionMaintenance

    world.retention.set_policy(first.name, "indefinite_until_delete", creator_action_ref="archive")
    world.follow()
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "closed")
    sweep = RetentionMaintenance(world.messages, clock=lambda: world.now).run_once()
    assert not sweep.failed_account_count
    with world.messages.read_snapshot() as db, pytest.raises(RetentionPolicyError, match="gate is closed"):
        account_kept_days(db, first.name)
    chat = world.add_chat(second)
    world.add_message(second, chat, world.now)
    world.follow()
    assert len(stored_rows(world, second)) == 1


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """Two accounts of 60 messages, a while after their filling."""
    folder = tmp_path_factory.mktemp("template")
    world = World(folder, ("first", "second"), archive=True)
    for account in world.accounts:
        world.fill(account, 60, 6)
    world.follow()
    return world


@pytest.fixture
def world(template, tmp_path):
    return template.copy(tmp_path / "world")


def place_of(world, account, message_id):
    with world.messages.read() as db:
        return db.execute("SELECT rowid FROM account_messages WHERE creator_account_id=? AND message_id=?",
                          (account.name, message_id)).fetchone()[0]


def reason(world, account) -> str | None:
    """Why the reader refuses, if it does."""
    try:
        with world.read(account) as values:
            values.require_filled(None)
    except MessageAnalysisUnavailable as error:
        return error.reason


def change_rows(world, query, values=()):
    with world.rows.transaction() as db:
        return db.execute(query, values).rowcount


def value(world, query, *values):
    with world.rows.read() as db:
        return db.execute(query, values).fetchone()[0]


def put_back(database, path):
    """Put another copy in the place of a file, as a restored backup does."""
    with database.exclusive_lifecycle(database.path):
        for ending in ("-wal", "-shm"):
            Path(f"{database.path}{ending}").unlink(missing_ok=True)
        copyfile(path, database.path)


@pytest.fixture
def small_groups(monkeypatch):
    for name, count in dict(CHANGES=4, ANALYZED=9, COMPARED=16).items():
        monkeypatch.setattr(follow, name, count)
    monkeypatch.setattr(check, "MESSAGES", 13)
    monkeypatch.setattr(retention, "EXPIRY_GROUP_SIZE", 2)


@pytest.mark.parametrize(("archive", "seed"), [(False, 4), (True, 8)], ids=["thirty_days", "archive"])
def test_random_changes_leave_the_rows_equal_to_a_new_analysis(template, tmp_path, monkeypatch, small_groups, archive, seed):
    """Some messages can't be analyzed, and at times there is no licence. Both count as eligible until the analysis works again."""
    if archive:
        world = template.copy(tmp_path / "world")
        world.random.seed(seed)
        world.analyzer.unlucky = UNLUCKY
        world.rows.path.unlink()
        world.open(world.folder)
    else:
        world = World(tmp_path, ("first", "second"), seed=seed, unlucky=UNLUCKY, working_days=30)
        for account in world.accounts:
            world.fill(account, 40, 6)
    world.follow()
    changes, shown = Changes(world), 0
    for seconds in (0.1, 0):
        monkeypatch.setattr(follow, "WRITE_SECONDS", seconds)
        with world.opened():
            for step in range(24):
                world.admitted = step % 5 != 4
                changes.step()
                if world.random.random() < 0.6:
                    world.follow(world.random.randrange(1, 4))
                shown += check_nothing_removed_is_shown(world)
        world.admitted = True
        world.follow()
        check_equal(world)
        assert value(world, "SELECT count(*) FROM message_analysis_missing WHERE failed") > 0
    world.analyzer.unlucky = None
    world.now += timedelta(days=1)
    world.follow()
    check_equal(world)
    assert value(world, "SELECT count(*) FROM message_analysis_missing") == 0
    assert shown > 5 and (archive or changes.made["unfinished_sweep"] > 2)
    assert all(changes.made[name] for name in changes.WEIGHTS if archive or name != "bring_back"), changes.made
    assert value(world, "SELECT max(repairs) FROM message_analysis_accounts") == 0


def test_averages_are_rounded_once_from_exact_sums(tmp_path):
    """0.333333 and 1 have a tie as their average, which a sum of floats rounds the other way."""
    world = World(tmp_path)
    account = world.accounts[0]
    chat = world.add_chat(account)
    for text in ("great, thanks, sorry", "great"):
        world.add_message(account, chat, world.now, text=text)
    world.follow()
    check_equal(world)


def test_changes_are_applied_after_their_locations_have_aged_out(world, tmp_path):
    """Some changes have only a chat stamp and others still have a location."""
    first = world.accounts[0]
    with world.messages.read() as db:
        early, late = zip(*db.execute("""SELECT min(message_id),max(message_id) FROM account_messages
            WHERE creator_account_id='first' AND is_deleted=0 GROUP BY chat_id HAVING count(*)>1 LIMIT 3"""))
    for message_id in early:
        world.retention.delete_message("first", message_id)
    changes = Changes(world)
    changes.random.seed(2)
    changes.edit_kind(first)
    changes.rename(first)
    world.age_changes(first)
    world.add_message(first, world.pick(first)["chat_id"], world.now)
    for message_id in late:
        with world.messages.transaction() as db:
            db.execute("""UPDATE account_chats SET platform_user_id='person-late' WHERE creator_account_id='first'
                AND chat_id=(SELECT chat_id FROM account_messages WHERE creator_account_id='first' AND message_id=?)""", (message_id,))
        world.retention.delete_message("first", message_id)
    with world.messages.read() as db:
        assert db.execute("""SELECT count(*) FROM canonical_change_record WHERE creator_account_id='first' AND locator<>''
            AND revision>(SELECT min(revision) FROM canonical_revision_marks WHERE creator_account_id='first')""").fetchone()[0] == 4
    for groups in range(4):
        ended = world.copy(tmp_path / str(groups))
        ended.follow(groups)
        ended.worker = ended.new_worker()
        ended.follow()
        check_equal(ended)


def test_a_row_number_used_again_belongs_to_the_new_message(world):
    """The number of the newest message is free after its removal, also for another account."""
    first, second = world.accounts
    chats = [world.pick(account, "account_chats")["chat_id"] for account in world.accounts]
    gone = world.add_message(second, chats[1], world.now, message_id="gone")
    place = place_of(world, second, gone)
    world.follow()
    world.retention.delete_message("second", gone)
    world.add_message(first, chats[0], world.now, message_id="next")
    assert place_of(world, first, "next") == place
    world.worker.step()
    assert stored_rows(world)[place][1].message_id == "next"
    world.follow()
    check_equal(world)

    world.retention.delete_message("first", "next")
    world.add_message(first, chats[0], world.now, message_id="after")
    assert place_of(world, first, "after") == place
    world.follow()
    assert stored_rows(world, first)[place].message_id == "after"
    check_equal(world)


@pytest.mark.parametrize("history", ["retained", "pruned", "restarted"])
def test_a_partial_revision_checks_the_history_before_the_saved_mark(world, monkeypatch, history):
    """A later mark proves the snapshot, not that its unfinished group can still be replayed."""
    first = world.accounts[0]
    monkeypatch.setattr(follow, "CHANGES", 2)
    with world.messages.transaction() as db:
        db.execute("""DELETE FROM account_messages WHERE rowid IN (
            SELECT rowid FROM account_messages WHERE creator_account_id='first' ORDER BY rowid LIMIT 8)""")
        # A writer can skip revision numbers. The previous integer need not be a mark.
        db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+11 WHERE creator_account_id='first'")
    with world.messages.transaction() as db:
        db.execute("UPDATE account_chats SET platform_user_id='reassigned' WHERE creator_account_id='first'")
    assert world.follow(1)
    with world.rows.read() as db:
        revision, mark, applied = db.execute(
            "SELECT revision,mark,applied FROM message_analysis_accounts WHERE account_no=1").fetchone()
    assert revision == applied + 2
    if history != "retained":
        world.age_changes(first, keep=1)
    with world.messages.read() as db:
        marks = dict(db.execute("SELECT revision,mark FROM canonical_revision_marks WHERE creator_account_id='first'"))
        assert marks[revision] == mark and applied not in marks
        if history != "retained":
            assert min(marks) == revision
            assert not db.execute("""SELECT 1 FROM canonical_change_record WHERE creator_account_id='first'
                AND locator!='' AND revision=?""", (applied + 1,)).fetchone()
    if history == "restarted":
        world.worker = world.new_worker()
    assert world.follow(1)
    assert value(world, "SELECT compared FROM message_analysis_accounts WHERE account_no=1") == (
        None if history == "retained" else 0)
    assert reason(world, first) == ("behind" if history == "retained" else "comparing")
    with world.opened():
        while world.follow(1):
            check_nothing_removed_is_shown(world)
    check_equal(world)
    assert value(world, "SELECT max(repairs) FROM message_analysis_accounts") == 0


@pytest.mark.parametrize("admitted", [True, False], ids=["on", "off"])
def test_a_fork_with_identical_coordinates_cannot_keep_the_previous_analysis(tmp_path, admitted):
    world = World(tmp_path)
    account = world.accounts[0]
    chat = world.add_chat(account)
    world.follow()
    fork = world.copy(tmp_path / "fork")
    for copy, text in ((world, "great"), (fork, "sorry")):
        copy.add_message(copy.accounts[0], chat, world.now, text=text, message_id="same")
        copy.follow()
    place = place_of(world, account, "same")
    assert place == place_of(fork, account, "same")
    previous, expected = (stored_rows(copy, account)[place] for copy in (world, fork))
    assert previous[:7] == expected[:7] and previous.sentiment != expected.sentiment
    with world.read(account) as state:
        old_marker = state.heads["metrics"]
    replacement = tmp_path / "other-messages"
    keep(fork.messages, replacement)
    put_back(world.messages, replacement)
    world.admitted = admitted
    assert reason(world, account) == "behind"
    while world.follow(1):
        if reason(world, account) is None:
            # Check the first readable result, before any subsequent daily repair.
            assert admitted, "the previous result was readable without permission to analyze the new file"
            assert stored_rows(world, account)[place] == expected
            break
    if not admitted:
        assert reason(world, account) == "refused" and not stored_rows(world, account)
        world.admitted = True
        world.follow()
    with world.read(account) as state:
        state.require_filled(None)
        assert state.heads["metrics"] != old_marker
    assert stored_rows(world, account)[place] == expected
    check_equal(world)


def test_a_replaced_file_returning_during_cleanup_cannot_cancel_the_reset(tmp_path, monkeypatch):
    world = World(tmp_path)
    account = world.accounts[0]
    chat = world.add_chat(account)
    world.follow()
    fork = world.copy(tmp_path / "fork")
    world.analyzer.unlucky = "unlucky"
    for text in ("great", "thanks", "unlucky"):
        world.add_message(account, chat, world.now, text=text)
    world.follow()
    world.admitted = False
    world.add_message(account, chat, world.now, text="later")
    world.follow()
    assert value(world, "SELECT count(DISTINCT failed) FROM message_analysis_missing") == 2
    change_rows(world, "UPDATE message_analysis_accounts SET check_stage=0,checked=1")
    original, alternate = tmp_path / "original", tmp_path / "alternate"
    keep(world.messages, original)
    keep(fork.messages, alternate)
    put_back(world.messages, alternate)
    monkeypatch.setattr(follow, "COMPARED", 1)
    for remaining in (3, 2, 1, 0):
        assert world.follow(1)
        if remaining == 3:
            put_back(world.messages, original)
            world.worker = world.new_worker()
        assert reason(world, account) == "comparing"
        assert not message_analysis_follows(world.rows, world.messages, account.name, inf)
        assert value(world, """SELECT (SELECT count(*) FROM message_analysis)
            + (SELECT count(*) FROM message_analysis_missing)""") == remaining
    world.follow()
    assert reason(world, account) == "refused"
    assert value(world, "SELECT check_stage IS NULL AND checked IS NULL FROM message_analysis_accounts")
    world.admitted = True
    world.follow()
    check_equal(world)


@pytest.mark.parametrize("exchanged", ["messages", "messages_moved_on", "rows", "both", "empty_rows"])
def test_an_older_copy_of_a_file_is_noticed(world, exchanged):
    first = world.accounts[0]
    world.analyzer.unlucky = "unlucky"
    chat = world.pick(first, "account_chats")["chat_id"]
    kept = {database: world.folder / f"kept-{database.path.name}" for database in (world.messages, world.rows)}
    for database, path in kept.items():
        keep(database, path)
    sequences = [account.sequence for account in world.accounts]
    world.retention.delete_message("first", world.pick(first)["message_id"])
    for text in (None, "unlucky", None):
        world.add_message(first, chat, world.now, text=text)
    world.follow()
    if exchanged.startswith("messages") or exchanged == "both":
        put_back(world.messages, kept[world.messages])
        for account, sequence in zip(world.accounts, sequences):
            account.sequence = sequence
    if exchanged in ("rows", "both"):
        put_back(world.rows, kept[world.rows])
    if exchanged == "empty_rows":
        world.rows.path.unlink()
        world.open(world.folder)
    if exchanged == "messages_moved_on":
        # The other history arrives at the same revision number.
        for _ in range(4):
            world.add_message(first, chat, world.now)
    if exchanged == "both":
        assert message_analysis_follows(world.rows, world.messages, "first", inf)
    else:
        assert reason(world, first) == "behind"
        assert message_analysis_follows(world.rows, world.messages, "first", inf) is (exchanged == "empty_rows")
    with world.opened():
        while world.follow(1):
            check_nothing_removed_is_shown(world)
    check_equal(world)
    assert message_analysis_follows(world.rows, world.messages, "first", inf)


def test_an_import_in_another_copy_is_analyzed_again(world):
    """Imports have no place in a stream that tells one from another with the same id."""
    first, kept = world.accounts[0], world.folder / "kept"
    chat = world.pick(first, "account_chats")
    keep(world.messages, kept)
    for text in ("the photo from yesterday looked great", "sorry, it did not open and that is bad"):
        world.retention.import_message(
            "first", action_ref="creator-import", conversation=dict(chat_id=chat["chat_id"], platform_user_id=chat["platform_user_id"]),
            message=dict(message_id="imported", chat_id=chat["chat_id"], sender_platform_user_id="person", text=text,
                         sent_at=world.now.isoformat(), direction="inbound"))
        world.follow()
        check_equal(world)
        assert place_of(world, first, "imported") in stored_rows(world, first)
        if kept.exists():
            put_back(world.messages, kept)
            kept.unlink()
    assert value(world, "SELECT max(repairs) FROM message_analysis_accounts") == 0


def test_an_import_with_another_offset_is_found_by_the_filler(world):
    """The filler goes by the text of the time, which is stored in UTC."""
    first = world.accounts[0]
    chat = world.pick(first, "account_chats")
    sent = (world.now - timedelta(days=90) + timedelta(hours=3)).astimezone(timezone(timedelta(hours=-11)))
    world.retention.import_message(
        "first", action_ref="creator-import", conversation=dict(chat_id=chat["chat_id"], platform_user_id=chat["platform_user_id"]),
        message=dict(message_id="imported", chat_id=chat["chat_id"], sender_platform_user_id="person", text="a tip is on the way",
                     sent_at=sent.isoformat(), direction="inbound"))
    world.rows.path.unlink()
    world.open(world.folder)
    world.follow()
    assert reason(world, first) is None
    assert place_of(world, first, "imported") in stored_rows(world, first)
    check_equal(world)


def test_a_restored_backup_pair_shows_nothing_that_was_deleted_after_it(world, tmp_path):
    backups = [tmp_path / f"{database.path.name}.backup" for database in (world.messages, world.rows)]
    backup_canonical_database(world.messages, backups[0])
    backup_projections_database(world.rows, backups[1])
    removed = [world.pick(account) for account in world.accounts]
    for row in removed:
        world.retention.delete_message(row["creator_account_id"], row["message_id"])
    restore_backup_pair_with_deletion_barriers(
        backups[0], world.messages.path, projections_backup=backups[1], projections_destination=world.rows.path, now=world.now)
    world.open(world.folder)
    assert [reason(world, account) for account in world.accounts] == ["behind"] * 2
    with world.opened():
        while world.follow(1):
            check_nothing_removed_is_shown(world)
    check_equal(world)
    shown = {row.message_id for _, row in stored_rows(world).values()}
    assert shown and not shown & {row["message_id"] for row in removed}


def test_a_process_can_end_at_any_commit(template, tmp_path):
    """Each case ends a process at one commit of one file. The next one goes on from there."""
    cases = [("rows", number, moment) for number, moment in (
        (2, "after"), (3, "before"), (6, "before"), (9, "after"))]
    cases += [("messages", 1, "before"), ("messages", 1, "after")]
    worlds = []
    for number, (file, commit, moment) in enumerate(cases):
        copied = template.copy(tmp_path / str(number))
        copied.random.seed(number)
        changes = Changes(copied)
        if file == "rows":
            for _ in range(14):
                changes.step()
            if commit > 5:
                copied.rows.path.unlink()
        message = copied.pick(copied.accounts[0])["message_id"]
        worlds.append((copied, message, subprocess.Popen(
            [sys.executable, str(CRASH_WORKER), str(copied.folder), copied.now.isoformat(), file, str(commit), moment, message],
            cwd=CRASH_WORKER.parents[1], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)))
    for (copied, message, process), (file, _, moment) in zip(worlds, cases):
        errors = process.communicate()[1]
        assert process.returncode == 91, errors.decode(errors="replace")[-2000:]
        if file == "messages":
            with copied.messages.read() as db:
                present = db.execute("SELECT 1 FROM account_messages WHERE message_id=?", (message,)).fetchone()
            assert (present is None) is (moment == "after")
        check_nothing_removed_is_shown(copied)
        copied.worker = copied.new_worker()
        copied.follow()
        check_equal(copied)


def test_a_group_is_dropped_when_the_rows_have_moved_on(world):
    first, late, write = world.accounts[0], world.new_worker(), world.worker._write
    late.step()
    removed = world.pick(first)
    world.add_message(first, removed["chat_id"], world.now)

    def overtaken(group):
        world.retention.delete_message("first", removed["message_id"])
        while late.step():
            pass
        write(group)
        world.worker._write = write

    world.worker._write = overtaken
    world.worker.step()
    check_equal(world)


def test_no_group_looks_at_every_message(world, monkeypatch):
    """Statements find messages and rows by number, chat, time or change, so their work doesn't grow with the account."""
    statements = {}

    class Recorded(database_module._TrackedConnection):
        def execute(self, sql, parameters=(), /):
            statements[sql] = parameters
            return super().execute(sql, parameters)

    first = world.accounts[0]
    changes = Changes(world)
    for change in (changes.arrive, changes.delete_message, changes.rename, changes.age_changes, changes.arrive, changes.delete_conversation):
        change(first)
    world.now += timedelta(days=30)
    change_rows(world, "UPDATE message_analysis_accounts SET mark=zeroblob(16) WHERE account_no=2")
    change_rows(world, """INSERT INTO message_analysis_missing SELECT max(place),account_no,conversation_ref,at,1
        FROM message_analysis JOIN message_analysis_chats USING (account_no,chat_no) GROUP BY account_no""")
    with monkeypatch.context() as patched:
        patched.setattr(database_module, "_TrackedConnection", Recorded)
        world.follow()
    check_equal(world)
    found = []
    for sql, parameters in statements.items():
        if sql.startswith(("SELECT", "UPDATE", "DELETE")) and not sql.startswith("SELECT ifnull(used,0)"):
            with (world.rows if "message_analysis" in sql else world.messages).read() as db:
                plan = [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}", parameters)]
            found += [(sql, line) for line in plan if re.match(
                r"SCAN (m|x|message_analysis|message_analysis_mentions|account_messages|canonical_change_record)\b"
                r"|SEARCH (m|x|message_analysis|account_messages|canonical_change_record) .*\((account_no|creator_account_id)=\?\)", line)]
    assert len(statements) > 20 and not found, found


def test_a_failed_message_lowers_the_coverage_until_it_leaves_and_is_tried_again_the_next_day(world, monkeypatch):
    monkeypatch.setattr(follow, "WRITE_SECONDS", inf)
    first, analyzer = world.accounts[0], world.analyzer
    analyzer.unlucky = "unlucky"
    before = len(stored_rows(world, first))
    chat = world.pick(first, "account_chats")["chat_id"]
    old, new = (world.add_message(first, chat, sent, text="unlucky")
                for sent in (world.now - timedelta(days=90) + timedelta(minutes=30), world.now))
    world.add_message(first, chat, world.now)
    # Only failed messages need a missing entry. Each fails on arrival and again in the first retry.
    with patch.object(follow, "Missing", wraps=follow.Missing) as missing:
        world.follow()
    assert Counter(analyzer.tried) == {old: 2, new: 2}
    assert missing.call_count == len(analyzer.tried)
    failed = "SELECT count(*) FROM message_analysis_missing WHERE failed"
    assert value(world, failed) == 2
    with world.read(first) as values:
        assert samples(values) == (before + 1, before + 3)
    assert not {place_of(world, first, message) for message in (old, new)} & stored_rows(world, first).keys()
    check_equal(world)

    # Past its time a failed message leaves like any other, on the same day. Until it has left, nothing is shown.
    world.now += timedelta(minutes=40)
    assert value(world, "SELECT min(at) FROM message_analysis") > microseconds(world.now - timedelta(days=90))
    assert reason(world, first) == "expired"
    world.follow()
    assert value(world, failed) == 1
    check_equal(world)
    assert len(analyzer.tried) == 4
    world.now += timedelta(days=1)
    world.follow()
    assert set(analyzer.tried[4:]) == {new}
    analyzer.unlucky = None
    world.now += timedelta(days=1)
    world.follow()
    assert place_of(world, first, new) in stored_rows(world, first)
    check_equal(world)


def test_a_failed_message_that_turns_out_to_be_a_system_entry_is_forgotten(world):
    """Also when the changed message is outside the retained history."""
    first, world.analyzer.unlucky = world.accounts[0], "unlucky"
    chat = world.pick(first, "account_chats")["chat_id"]
    message = world.add_message(first, chat, world.now, text="unlucky")
    world.follow()
    assert value(world, "SELECT count(*) FROM message_analysis_missing WHERE failed") == 1
    world.add_message(first, chat, world.now, text="unlucky", message_id=message, kind="non_message_event")
    for _ in range(3):
        world.add_message(first, chat, world.now)
    world.age_changes(first)
    world.follow()
    assert value(world, "SELECT count(*) FROM message_analysis_missing") == 0
    check_equal(world)


def samples(values) -> tuple[int, int]:
    """How many messages are counted, and how many should be."""
    return values.analyzers[0].analyzed_sample_count, values.analyzers[0].eligible_sample_count


def test_without_a_licence_rows_are_only_removed(world):
    """A message that isn't analyzed lowers the coverage. An account of which some part was never counted is refused."""
    first = world.accounts[0]
    removed = world.pick(first)
    entries = [world.add_message(first, removed["chat_id"], world.now, text="Sample") for _ in range(2)]
    world.follow()
    world.admitted = False
    place = place_of(world, first, removed["message_id"])
    new = world.add_message(first, removed["chat_id"], world.now)
    world.retention.delete_message("first", removed["message_id"])
    before = len(stored_rows(world, first))
    world.follow()
    assert message_analysis_follows(world.rows, world.messages, "first", inf)
    rows = stored_rows(world, first)
    assert place not in rows and len(rows) == before - 1
    with world.read(first) as values:
        assert values.counted_from == 0 and samples(values) == (before - 1, before)
    # System entries don't count, whether they had a row or not, even at the edge of retained history.
    entries += [world.add_message(first, removed["chat_id"], world.now, text="Sample") for _ in range(2)]
    world.follow()
    for index, counted in enumerate(((before - 2, before), (before - 3, before - 2))):
        for entry in entries[index::2]:
            world.add_message(first, removed["chat_id"], world.now, text="Sample", message_id=entry, kind="non_message_event")
        if index:
            world.age_changes(first, keep=3)
        world.follow()
        with world.read(first) as values:
            assert samples(values) == counted
    world.rows.path.unlink()
    world.open(world.folder)
    world.follow()
    assert reason(world, first) == "refused"
    world.admitted = True
    world.follow()
    assert place_of(world, first, new) in stored_rows(world, first)
    check_equal(world)


@pytest.mark.parametrize("waiting,older", [(False, True), (True, True), (True, False)],
                         ids=["analyzed", "mixed", "waiting_only"])
def test_restoration_after_one_removal_recounts_from_the_newest_message(tmp_path, monkeypatch, waiting, older):
    """The account returns at its previous revision, without a change record to restore the lost row."""
    world = World(tmp_path)
    account = world.accounts[0]
    monkeypatch.setattr(follow, "COMPARED", 1)
    with world.opened():
        chat = world.add_chat(account)
        if older:
            world.add_message(account, chat, world.now - timedelta(days=2))
        world.follow()
        if older:
            assert value(world, "SELECT fill_sent_at FROM message_analysis_accounts") is not None
        world.admitted = not waiting
        world.add_message(account, chat, world.now - timedelta(days=1))
        latest = world.add_message(account, chat, world.now)
        world.follow()
        assert value(world, "SELECT count(*) FROM message_analysis_missing") == (2 if waiting else 0)
        if not older:
            assert not stored_rows(world, account)
        with monkeypatch.context() as missing:
            missing.setattr(follow, "read_heads", lambda source: {})
            assert world.new_worker().step().outcomes == [(place_of(world, account, latest), None)]
        assert message_analysis_follows(world.rows, world.messages, account.name, inf)

        world.admitted = True
        world.worker = world.new_worker()
        with world.read(account) as values, pytest.raises(MessageAnalysisUnavailable, match="filling"):
            values.require_filled(microseconds(world.now))
        if waiting:
            world.worker.step()  # Retry can only see the older waiting message.
            assert value(world, "SELECT count(*) FROM message_analysis_missing") == 0
            assert reason(world, account) == "filling"
        world.follow()
        check_equal(world)


@pytest.mark.parametrize("leave", [False, True], ids=["chat", "account"])
def test_removing_a_whole_chat_works_backwards_in_bounded_groups(tmp_path, monkeypatch, leave):
    """Removing the last row doesn't rewrite a successor that is about to leave as well."""
    world = World(tmp_path)
    account = world.accounts[0]
    monkeypatch.setattr(follow, "COMPARED", 3)
    with world.opened():
        chat = world.add_chat(account)
        for seconds in (2, 1, 4 if leave else 1, 3, 5):
            world.add_message(account, chat, world.now - timedelta(seconds=seconds))
        if not leave:
            retained = world.add_chat(account)
            world.add_message(account, retained, world.now - timedelta(days=1))
        world.follow()
        world.admitted = False
        for _ in range(7):
            world.add_message(account, chat, world.now)
        world.follow()
        with world.rows.read() as db:
            expected = [r[0] for r in db.execute("SELECT place FROM message_analysis ORDER BY at DESC,source_seq DESC LIMIT 5")]
            missing = {r[0] for r in db.execute("SELECT place FROM message_analysis_missing")}
            assert len(missing) == 7
        if leave:
            with world.messages.transaction() as db:
                db.execute("DELETE FROM account_heads WHERE creator_account_id=?", (account.name,))
        else:
            world.retention.delete_conversation(account.name, chat)
        monkeypatch.setattr(follow, "WRITE_SECONDS", 0)
        for _ in range(12):
            # Start over after each commit, including in the middle of a group.
            worker = world.new_worker()
            group = worker.step()
            assert 0 < len(group.outcomes) <= 3
            if group.outcomes[0][0] not in missing:
                assert group.outcomes[0] == (expected.pop(0), None)
        assert not expected
        assert value(world, "SELECT count(*) FROM message_analysis_missing") == 0
        assert value(world, "SELECT count(*) FROM message_analysis") == (0 if leave else 1)
        if leave:
            assert world.worker.step() is not None
            assert world.worker.step() is None
        else:
            world.admitted = True
            world.follow()
            check_equal(world)
            world.retention.delete_conversation(account.name, retained)
            world.follow()
            with world.read(account) as values:
                assert values.creator_metrics.message_count == 0
                assert not values.conversation_metrics
                assert values.graph.node_counts_by_kind == {"participant": 1}
                assert values.graph.node_count == 1 and values.graph.edge_count == 0
        for suffix in ("", "_chats", "_mentions", "_subjects", "_sums", "_label_sums", "_missing"):
            assert value(world, f"SELECT count(*) FROM message_analysis{suffix}") == 0


def test_shared_subjects_keep_all_occurrences_but_count_each_message_once(tmp_path, monkeypatch):
    analyze = Analyzer.__call__

    def scored(*args):
        row = analyze(*args)
        return row._replace(mentions=tuple(item._replace(confidence=score)
                                           for score, item in enumerate(row.mentions, 700_000)))

    monkeypatch.setattr(Analyzer, "__call__", scored)
    world = World(tmp_path)
    account = world.accounts[0]
    with world.opened():
        chat = world.add_chat(account)
        messages = [world.add_message(account, chat, world.now, text="#one @two #ONE") for _ in range(2)]
        world.follow()
        for row in stored_rows(world, account).values():
            first, _, last = row.mentions
            assert first.subject_ref == last.subject_ref
            assert [(item.category, item.confidence) for item in row.mentions] == [
                ("hashtag", 700_000), ("mention", 700_001), ("hashtag", 700_002)]
        for remaining, message in zip((2, 1), messages):
            assert value(world, "SELECT count(*) FROM message_analysis_subjects WHERE messages=?", remaining) == 2
            world.retention.delete_message(account.name, message)
            world.follow()
        assert value(world, "SELECT count(*) FROM message_analysis_subjects") == 0
        assert value(world, "SELECT count(*) FROM message_analysis_mentions") == 0


def test_first_count_adapts_to_the_number_of_rows_a_writer_can_commit(tmp_path, monkeypatch):
    """Stop repeatedly analyzing a whole group for a slow writer. Fill full groups once it recovers."""
    monkeypatch.setattr(follow, "ANALYZED", 20)
    clock, cost, write = 0, 0.026, follow.put

    def timed_write(*args):
        nonlocal clock
        write(*args)
        clock += cost

    monkeypatch.setattr(follow, "perf_counter", lambda: clock)
    monkeypatch.setattr(follow, "put", timed_write)
    world = World(tmp_path)
    world.fill(world.accounts[0], 60, 6, days=8)
    with world.opened():
        first = world.worker.step()
        assert len(first.outcomes) == 20 and len(stored_rows(world)) == 4
        second = world.worker.step()
        assert 4 <= len(second.outcomes) <= 6 and len(stored_rows(world)) == 8
        cost = 0.007
        transaction = world.rows.transaction

        @contextmanager
        def delayed_commit():
            nonlocal clock
            with transaction() as db:
                yield db
            clock += 0.12

        # Slow commits leave only part of the transaction budget for writing rows.
        with monkeypatch.context() as patched:
            patched.setattr(world.rows, "transaction", delayed_commit)
            for _ in range(4):
                world.worker.step()
            assert 4 <= len(world.worker.step().outcomes) <= 6
            # Cheap rows can fill a whole group even while commits are slow.
            cost = 0.0004
            world.worker.step()
        assert len(world.worker.step().outcomes) == 20
        world.follow()
        check_equal(world)


def test_a_new_analyzer_version_replaces_the_rows_from_the_newest_on(world, monkeypatch):
    """A period is refused until all of its rows are of the new version."""
    monkeypatch.setattr(follow, "ANALYZED", 20)
    first = world.accounts[0]
    total = len(stored_rows(world, first))
    world.analyzer = Analyzer()
    world.analyzer.config_digest = "sha256:" + "1" * 64
    world.worker = world.new_worker()
    seen = []
    with world.opened():
        while world.follow(1):
            rows = rows_of(world, "first", "m.analyzer_no,at")
            fresh = [row[0] for row in rows]
            assert fresh == sorted(fresh, reverse=True)
            seen.append(fresh.count(2))
            with world.read(first) as values:
                counted = values.counted_from
                assert (values.creator_metrics is None) is (values.graph is None) is (counted > 0)
                assert all(row["at"] < counted for row in rows[seen[-1]:])
                if counted:
                    values.require_filled(counted)
                    with pytest.raises(MessageAnalysisUnavailable, match="filling"):
                        values.require_filled(counted - 1)
            if seen[-1] == 40:
                # The next process goes on where this one stopped.
                world.worker = world.new_worker()
    assert 20 in seen and 40 in seen and seen[-1] == total and not counted
    assert set(row[0] for row in rows_of(world, "first", "m.analyzer_no")) == {2}
    check_equal(world)


def rows_of(world, account, columns):
    with world.rows.read() as db:
        return db.execute(f"""SELECT {columns} FROM message_analysis m JOIN message_analysis_accounts USING (account_no)
            WHERE account_ref=? ORDER BY at DESC,place DESC""", (digest(account_ref(account)),)).fetchall()


@pytest.mark.parametrize("failed", [None, 120, 150], ids=["rows", "older_missing", "newer_missing"])
def test_expiry_removes_the_overdue_message_before_the_one_in_the_margin(tmp_path, monkeypatch, failed):
    """A message past the deadline blocks the Summary. One in the early removal margin doesn't."""
    world = World(tmp_path, archive=True, unlucky="unlucky")
    account = world.accounts[0]
    with world.opened():
        chat = world.add_chat(account)
        for seconds in (120, 150):
            sent = world.now - timedelta(days=90) + timedelta(seconds=seconds)
            world.add_message(account, chat, sent, text="unlucky" if seconds == failed else "hello")
        world.follow()
        with world.read(account) as values:
            assert samples(values) == (2 if failed is None else 1, 2)

        world.now += timedelta(seconds=121)
        assert reason(world, account) == "expired"
        monkeypatch.setattr(follow, "COMPARED", 1)
        world.worker.step()
        with world.read(account) as values:
            values.require_filled(None)
            assert samples(values) == (0 if failed == 150 else 1, 1)


def test_rows_leave_after_ninety_days_and_a_clock_set_back_brings_them_again(world):
    first = world.accounts[0]
    before = len(stored_rows(world, first))
    world.now += timedelta(days=60)
    with pytest.raises(MessageAnalysisUnavailable, match="expired"), world.read(first):
        pass
    world.follow()
    assert 0 < len(stored_rows(world, first)) < before
    check_equal(world)
    world.now -= timedelta(days=60)
    world.follow(1)
    assert reason(world, first) == "filling"
    world.follow()
    assert len(stored_rows(world, first)) == before
    check_equal(world)


@pytest.mark.parametrize("how", ["everything_deleted", "file_without_it"])
def test_one_account_is_removed_while_another_is_filled(world, small_groups, how):
    world.rows.path.unlink()
    world.open(world.folder)
    world.follow(6)
    assert 0 < len(stored_rows(world, world.accounts[0])) < 60
    if how == "everything_deleted":
        world.retention.delete_all("first")
    else:
        with world.messages.transaction() as db:
            for table in ("account_messages", "account_chats", "account_heads"):
                db.execute(f"DELETE FROM {table} WHERE creator_account_id='first'")
    assert not message_analysis_follows(world.rows, world.messages, "first", inf)
    world.worker.step()
    assert reason(world, world.accounts[0]) == ("behind" if how == "everything_deleted" else "absent")
    world.follow()
    assert message_analysis_follows(world.rows, world.messages, "first", inf)
    assert not stored_rows(world, world.accounts[0])
    world.accounts = world.accounts[1:]
    check_equal(world)
    assert value(world, "SELECT count(*) FROM message_analysis_mentions WHERE place NOT IN (SELECT place FROM message_analysis)") == 0
    for table in ("chats", "subjects", "sums", "label_sums") + ("accounts",) * (how == "file_without_it"):
        assert value(world, f"SELECT count(DISTINCT account_no) FROM message_analysis_{table}") == 1


def test_a_change_is_followed_before_the_rows_of_an_absent_account_are_removed(world, small_groups):
    with world.messages.transaction() as db:
        for table in ("account_messages", "account_chats", "account_heads"):
            db.execute(f"DELETE FROM {table} WHERE creator_account_id='first'")
    world.retention.delete_message("second", world.pick(world.accounts[1])["message_id"])
    world.worker.step()
    assert message_analysis_follows(world.rows, world.messages, "second", inf)
    assert len(stored_rows(world, world.accounts[0])) > 16
    world.follow()
    assert not stored_rows(world, world.accounts[0])


def test_an_account_without_rows_costs_one_look(world, monkeypatch):
    world.rows.path.unlink()
    world.open(world.folder)
    looks = []

    def watched(database):
        snapshot = database.read_snapshot
        return lambda **options: looks.append(database) or snapshot(**options)

    for database in (world.messages, world.rows):
        monkeypatch.setattr(database, "read_snapshot", watched(database))
    assert message_analysis_follows(world.rows, world.messages, "first", inf) and looks == [world.rows]


def test_daily_check_does_not_read_past_a_full_page_but_reaches_orphan_rows(tmp_path, monkeypatch):
    world = World(tmp_path)
    account = world.accounts[0]
    monkeypatch.setattr(check, "MESSAGES", 2)
    with world.opened():
        chat = world.add_chat(account)
        for _ in range(2):
            world.add_message(account, chat, world.now, kind="non_message_event")
        world.add_message(account, chat, world.now)
        world.follow()
        before = stored_rows(world, account)
        (last, row), = before.items()
        with world.rows.transaction() as db:
            owner, version = db.execute("SELECT account_no,analyzer_no FROM message_analysis").fetchone()
            follow.put(db, owner, version, last + 1, row)

        seen, select = [], check.places_of

        def read(*args):
            page = select(*args)
            seen.extend(page)
            return page

        world.now += timedelta(days=1)
        monkeypatch.setattr(check, "places_of", read)
        world.follow()
        # The last message occurs once in each file. The orphan occurs only in the analysis file.
        assert seen.count(last) == 2 and seen.count(last + 1) == 1
        assert stored_rows(world, account) == before
        assert value(world, "SELECT repairs FROM message_analysis_accounts") == 1
        check_equal(world)


@pytest.mark.parametrize("change", [
    "UPDATE message_analysis SET score=score+1 WHERE place=:place",
    "UPDATE message_analysis SET message_id='other' WHERE place=:place",
    "DELETE FROM message_analysis WHERE place=:place",
    "UPDATE message_analysis_mentions SET confidence=confidence-1 WHERE place=(SELECT min(place) FROM message_analysis_mentions)",
    "DELETE FROM message_analysis_mentions WHERE place=(SELECT min(place) FROM message_analysis_mentions)",
    "UPDATE message_analysis SET since_previous_us=since_previous_us+1 WHERE place=(SELECT max(place) FROM message_analysis WHERE previous_inbound)",
    "UPDATE message_analysis_sums SET crossing_us=crossing_us+1 WHERE (scope,key)=(SELECT 1,min(key) FROM message_analysis_sums WHERE scope=1)",
    "UPDATE message_analysis_sums SET messages=messages+1 WHERE (scope,key)=(SELECT 2,min(key) FROM message_analysis_sums WHERE scope=2)",
    "UPDATE message_analysis_sums SET score=score-1 WHERE scope=0 AND account_no=1",
    "UPDATE message_analysis_label_sums SET mentions=mentions+1 WHERE (scope,key)=(SELECT 2,min(key) FROM message_analysis_label_sums WHERE scope=2)",
    "DELETE FROM message_analysis_label_sums",
    "DELETE FROM message_analysis_sums",
    "UPDATE message_analysis_subjects SET messages=messages+1 WHERE subject_no=1",
    "INSERT INTO message_analysis_chats(account_no,conversation_ref,participant_ref) VALUES (1,zeroblob(32),zeroblob(32))",
])
def test_the_background_check_repairs_a_difference(checked, change):
    world, before = checked
    assert change_rows(world, change, dict(place=place_of(world, world.accounts[0], world.pick(world.accounts[0])["message_id"]))) > 0
    change_rows(world, "UPDATE message_analysis_accounts SET check_day=NULL,repairs=0")
    world.follow()
    assert value(world, "SELECT sum(repairs) FROM message_analysis_accounts") > 0
    assert (stored_rows(world), stored_sums(world)) == before


@pytest.fixture(scope="module")
def checked(template, tmp_path_factory):
    world = template.copy(tmp_path_factory.mktemp("checked") / "world")
    return world, (stored_rows(world), stored_sums(world))


def follower(world, projections=None):
    if projections is None:
        projections = SimpleNamespace(database=world.rows)
    projections.ensure_ready = lambda: None
    projections.initial_validation_failed = False
    return MessageAnalysisFollower(world.messages, projections, lambda account: world.admitted, lambda: world.now)


def wait_until(condition) -> None:
    """Wait for an event. The limit only ends a test that would hang."""
    until = monotonic() + 120
    while not condition():
        assert monotonic() < until
        sleep(0.02)


def filled(world) -> bool:
    return not any(reason(world, account) for account in world.accounts)


def test_the_thread_follows_each_commit_fills_a_replaced_file_and_ends(world):
    first = world.accounts[0]
    projections = SimpleNamespace(database=world.rows)
    thread = follower(world, projections)
    thread.start()
    try:
        for _ in range(3):
            message = world.pick(first)
            world.retention.delete_message("first", message["message_id"])
            world.add_message(first, message["chat_id"], world.now)
            wait_until(lambda: message_analysis_follows(world.rows, world.messages, "first", inf))
            check_nothing_removed_is_shown(world)
        wait_until(lambda: filled(world))
        check_equal(world)

        projections.database = None
        world.add_message(first, message["chat_id"], world.now)
        world.rows = projections.database = ProjectionsDatabase(world.folder / "replaced.sqlite3")
        wait_until(lambda: filled(world))
        check_equal(world)
    finally:
        assert thread.close(20)


def test_analysis_begins_at_once_when_it_is_allowed(world, monkeypatch):
    first, pauses = world.accounts[0], []
    new = world.add_message(first, world.pick(first)["chat_id"], world.now)
    monkeypatch.setattr(thread_module, "UNADMITTED_SECONDS", 3600)
    thread = follower(world)
    pause = thread._pause
    thread._pause = lambda seconds: pauses.append(seconds) or pause(seconds)
    thread.start(analyze=False)
    try:
        wait_until(lambda: 3600 in pauses)
        assert thread.follows("first", 1, 0) and place_of(world, first, new) not in stored_rows(world)
        thread.start()
        wait_until(lambda: place_of(world, first, new) in stored_rows(world))
    finally:
        assert thread.close(20)


@pytest.mark.parametrize("pending", ["one_large_revision", "a_cleaned_record", "a_new_file"])
def test_the_thread_goes_on_where_it_was_when_another_writer_held_the_file(world, tmp_path, monkeypatch, small_groups, pending):
    """The position is stored only at the end of a revision. Until then the thread knows it."""
    monkeypatch.setattr(follow, "WRITE_SECONDS", inf)
    monkeypatch.setattr(thread_module, "BUSY_MILLISECONDS", 10)
    if pending == "one_large_revision":
        with world.messages.transaction() as db:
            db.execute("UPDATE account_messages SET text=text||' and the video' WHERE creator_account_id='first'")
    elif pending == "a_cleaned_record":
        for account in world.accounts:
            with world.messages.read() as db:
                messages = [row[0] for row in db.execute(
                    "SELECT min(message_id) FROM account_messages WHERE creator_account_id=? AND is_deleted=0 GROUP BY chat_id", (account.name,))]
            for message_id in messages:
                world.retention.delete_message(account.name, message_id)
            for _ in range(3):
                world.age_changes(account)
    else:
        world.rows.path.unlink()
        world.open(world.folder)
    undisturbed = world.copy(tmp_path / "undisturbed")
    # Include account registration, also after losing a position during cleanup.
    with patch.object(ProjectionsDatabase, "transaction", wraps=undisturbed.rows.transaction) as reference:
        undisturbed.follow()
        needed = reference.call_count
    begin, other = ProjectionsDatabase.transaction, ProjectionsDatabase(world.rows.path)
    writes, refused, waits = 0, 0, set()

    @contextmanager
    def transaction(database, **options):
        nonlocal writes, refused
        writes += 1
        # The first ones register the analyzers and the accounts.
        if writes in (1, 3) or writes % 4 == 0:
            refused += 1
            with begin(other), begin(database, **options) as db:
                yield db
        else:
            with begin(database, **options) as db:
                waits.add(db.execute("PRAGMA busy_timeout").fetchone()[0])
                yield db

    monkeypatch.setattr(ProjectionsDatabase, "transaction", transaction)
    thread = follower(world)
    # Count the same work as the undisturbed worker above, through its last write.
    idle, pause = Event(), thread._pause

    def observe(seconds):
        if seconds == thread_module.IDLE_SECONDS:
            idle.set()
        pause(seconds)

    thread._pause = observe
    thread.start()
    try:
        wait_until(lambda: writes > 300 or idle.is_set())
    finally:
        assert thread.close(20)
    assert idle.is_set() and filled(world), (needed, writes, refused)
    # Each group was written once. A new connection waits as short as the first one.
    assert writes - refused == needed and refused > 3
    assert waits == {10}
    check_equal(world)


def test_closing_does_not_wait_for_another_writer(world, monkeypatch):
    world.retention.delete_message("first", world.pick(world.accounts[0])["message_id"])
    begin, tried, other = ProjectionsDatabase.transaction, Event(), ProjectionsDatabase(world.rows.path)
    monkeypatch.setattr(ProjectionsDatabase, "transaction",
                        lambda database, **options: tried.set() or begin(database, **options))
    with begin(other):
        thread = follower(world)
        thread.start()
        assert tried.wait(120)
        assert thread.close(20)
    assert not message_analysis_follows(world.rows, world.messages, "first", inf)
    world.follow()
    check_equal(world)


def test_closing_does_not_wait_for_the_check_of_a_removal(world, monkeypatch):
    """The thread makes it with the waiting time and the end of its other work."""
    thread, ended = follower(world), []
    thread._goals["first"] = thread_module.Goal(1, 0)
    numbers = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<400000) SELECT count(*) FROM n"

    def check(rows, messages, *_):
        thread._stopped.set()
        for store in (rows, messages):
            with pytest.raises(database_module.sqlite3.OperationalError, match="interrupted"), store.read() as db:
                waits = db.execute("PRAGMA busy_timeout").fetchone()[0]
                db.execute(numbers)
            ended.append(waits)
        return False

    monkeypatch.setattr(thread_module, "message_analysis_follows", check)
    assert not thread._work(world.rows)
    assert ended == [thread_module.BUSY_MILLISECONDS, world.messages.busy_timeout_ms]


def test_a_wait_for_the_rows_ends_while_saves_keep_the_head_ahead_of_them(world, monkeypatch):
    """Also after several waits that ended without it. The erasure worker is told once for each removal."""
    first, told = world.accounts[0], []
    chat, thread = world.pick(first)["chat_id"], follower(world)

    def save():
        world.add_message(first, chat, world.now)

    def follow_and_save(seconds=None):
        world.follow()
        save()

    monkeypatch.setattr(thread_module, "erasure_due", SimpleNamespace(tell=lambda: told.append(True)))
    monkeypatch.setattr(thread._stopped, "wait", follow_and_save)
    save()
    assert thread.follows("first", 1, 10) and len(told) == 1
    for _ in range(3):
        save()
        assert not thread.follows("first", 2, 0)
    follow_and_save()
    for _ in range(2):
        assert thread.follows("first", 2, 0) and len(told) == 2
        save()


def test_a_wait_for_the_rows_does_not_end_within_the_changes(world, monkeypatch):
    """The number of the removed message is used again, so its row stays until the last change."""
    first, thread = world.accounts[0], follower(world)
    chat = world.pick(first)["chat_id"]
    place = place_of(world, first, world.add_message(first, chat, world.now, message_id="gone"))
    world.follow()
    world.retention.delete_message("first", "gone")
    assert not thread.follows("first", 1, 0)
    goal = thread._goals["first"].revision
    with world.messages.transaction() as db:
        db.execute("UPDATE account_messages SET text=text||' and the video' WHERE creator_account_id='first'")
    assert place_of(world, first, world.add_message(first, chat, world.now, message_id="next")) == place
    monkeypatch.setattr(follow, "CHANGES", 4)
    world.worker.step()
    assert value(world, "SELECT applied FROM message_analysis_accounts WHERE account_no=1") == goal
    assert stored_rows(world, first)[place].message_id == "gone" and not thread.follows("first", 1, 0)
    world.follow()
    assert stored_rows(world, first)[place].message_id == "next" and thread.follows("first", 1, 0)


def test_the_pause_after_a_failure_starts_again_after_a_success(world, monkeypatch):
    """A commit can end the second part of the pause, but nothing of the pause after a full disk."""
    script, pauses = iter(["fail"] * 3 + ["work"] + ["fail"] * 2 + ["full"] * 2 + ["fail"]), []

    def step(worker):
        outcome = next(script, "end")
        if outcome == "end":
            thread._stopped.set()
        if outcome != "work":
            error = ValueError("no answer")
            error.sqlite_errorcode = sqlite3.SQLITE_FULL if outcome == "full" else None
            raise error

    monkeypatch.setattr(follow.MessageAnalysisWorker, "step", step)
    thread = follower(world)
    monkeypatch.setattr(thread._stopped, "wait", lambda seconds: pauses.append(("whole", seconds)))
    thread._pause = lambda seconds: pauses.append(("until a commit", seconds))
    thread.start()
    thread._thread.join(120)

    def failed(*seconds):
        return [pause for each in seconds for pause in (("whole", 1), ("until a commit", each - 1))]

    assert pauses == failed(1, 2, 4) + [("until a commit", 30)] + failed(1, 2) + [("whole", 5)] * 2 + failed(4)


def test_a_commit_ends_the_pause_after_a_failure(world, monkeypatch, caplog):
    first = world.accounts[0]
    monkeypatch.setattr(thread_module, "FAILED_SECONDS", 0.01)
    step, failures = follow.MessageAnalysisWorker.step, [ValueError("no answer")]

    def fail_once(worker):
        if failures:
            raise failures.pop()
        return step(worker)

    monkeypatch.setattr(follow.MessageAnalysisWorker, "step", fail_once)
    thread = follower(world)
    thread._delay = 3600
    thread.start()
    try:
        wait_until(lambda: "message_analysis_interrupted" in caplog.text)
        new = world.add_message(first, world.pick(first)["chat_id"], world.now)
        wait_until(lambda: place_of(world, first, new) in stored_rows(world))
    finally:
        assert thread.close(20)


def test_a_damaged_analytics_file_stops_only_the_analysis(world, caplog):
    first = world.accounts[0]
    projections = SimpleNamespace(database=world.rows)
    thread = follower(world, projections)
    thread.start()
    try:
        wait_until(lambda: filled(world))
        size = world.rows.path.stat().st_size
        with world.rows.path.open("r+b") as file:
            file.seek(4096)
            file.write(b"\xa5" * (size - 4096))
        for _ in range(3):
            message = world.pick(first)
            world.retention.delete_message("first", message["message_id"])
            world.add_message(first, message["chat_id"], world.now)
        wait_until(lambda: "message_analysis_interrupted" in caplog.text)
        assert thread._thread.is_alive()
        world.rows = projections.database = ProjectionsDatabase(world.folder / "replaced.sqlite3")
        wait_until(lambda: filled(world))
        check_equal(world)
    finally:
        assert thread.close(20)
    logged = {record.getMessage() for record in caplog.records if "message_analysis" in record.getMessage()}
    assert logged == {"message_analysis_interrupted error=DatabaseError"}


@pytest.fixture
def runtime(world, monkeypatch):
    """The app's own composition over these two files."""
    def configure():
        return analytics_runtime.configure_default_analytics_runtime(
            source, backend="sqlite", projections_path=world.rows.path)

    monkeypatch.setattr(analytics_runtime, "_utc_now", lambda: world.now)
    source, previous = HistoryAnalyticsSource(world.history), analytics_runtime._DEFAULT_CONFIGURATION
    yield configure
    analytics_runtime.reset_analytics_runtimes()
    analytics_runtime._DEFAULT_CONFIGURATION = previous


def test_the_app_acknowledges_a_deletion_once_its_rows_are_gone(world, runtime):
    message = world.pick(world.accounts[0])
    place = place_of(world, world.accounts[0], message["message_id"])
    world.retention.delete_message("first", message["message_id"])
    runtime().rows.projections.ensure_ready()
    operations = ManagedDeletionOperations(world.messages)
    deletions = DerivedDeletionService(operations, project_committed=None, budget_seconds=0.1,
                                       reconcile_findings=analytics_runtime.reconcile_findings_erasure)
    assert not deletions.reconcile("first")
    deletions.budget_seconds = 2.0
    assert "first" in operations.fenced_accounts() and place in stored_rows(world)

    async def run():
        await analytics_runtime.start_default_analytics_runtime()
        try:
            await asyncio.to_thread(wait_until, lambda: deletions.reconcile("first"))
        finally:
            assert await analytics_runtime.shutdown_default_analytics_runtime()

    asyncio.run(run())
    assert "first" not in operations.fenced_accounts() and place not in stored_rows(world)


def test_a_deletion_is_acknowledged_before_the_first_sweep_and_nothing_is_analyzed(world, runtime, monkeypatch):
    first = world.accounts[0]
    message = world.pick(first)
    place = place_of(world, first, message["message_id"])
    world.retention.delete_message("first", message["message_id"])
    new = world.add_message(first, message["chat_id"], world.now)
    configured, first_sweep, cancel = runtime(), FirstSweep(), Event()
    operations = ManagedDeletionOperations(world.messages)
    deletions = DerivedDeletionService(operations, project_committed=None,
                                       reconcile_findings=analytics_runtime.reconcile_findings_erasure)
    monkeypatch.setattr(main.app, "state", SimpleNamespace())
    for name, value_of_name in dict(value=None, failed=False, storage_state=None, needs_restart=None).items():
        monkeypatch.setattr(main.analytics_source, name, value_of_name)
    monkeypatch.setattr(main.canonical_store, "value", world.history)
    monkeypatch.setattr(main, "configure_analytics_runtime", lambda: configured)
    monkeypatch.setattr(main, "prepare_optional_analytics", lambda: None)
    for name in ("_check_retained_store", "start_optional_dependencies"):
        monkeypatch.setattr(main, name, AsyncMock())

    async def run():
        # One account that can't be swept keeps this state.
        first_sweep.state = "unavailable"
        storage_ready = asyncio.Event()
        starting = asyncio.create_task(main._start_durable_analytics(cancel, storage_ready, first_sweep))
        try:
            # Deletion can run as soon as the store is open, before analysis starts.
            await asyncio.wait_for(storage_ready.wait(), timeout=120)
            await asyncio.to_thread(wait_until, lambda: deletions.reconcile("first"))
            rows = stored_rows(world)
            assert place not in rows and place_of(world, first, new) not in rows and not starting.done()
            first_sweep.state = "ready"
            await starting
            await asyncio.to_thread(wait_until, lambda: place_of(world, first, new) in stored_rows(world))
        finally:
            cancel.set()
            await starting
            assert await analytics_runtime.shutdown_default_analytics_runtime()

    asyncio.run(run())


def test_a_reset_of_the_app_ends_the_thread(world, runtime):
    configured = runtime()
    configured.rows.projections.ensure_ready()
    configured.rows.start()
    analytics_runtime.reset_analytics_runtimes()
    # A runtime is kept while its thread is still closing the files. The next reset drops it.
    wait_until(lambda: not configured.rows._thread.is_alive())
    analytics_runtime.reset_analytics_runtimes()
    assert analytics_runtime._RUNTIME is None


def test_the_app_analyzes_only_with_an_admitted_policy(world, runtime, monkeypatch):
    """When the licence check cannot answer, rows are still removed."""
    answers = [ValueError("no answer")]

    def require(store, account):
        if account == "first" and answers:
            raise answers[0]

    monkeypatch.setattr(analysis_authorization, "require_stored_analysis_run", require)
    monkeypatch.setattr(analytics_runtime, "_auth_store", lambda path: None)
    monkeypatch.setattr(settings, "identity_binding_source", "verified_grants")
    first, second = world.accounts
    message = world.pick(first)
    place = place_of(world, first, message["message_id"])
    world.retention.delete_message("first", message["message_id"])
    new = [world.add_message(account, world.pick(account)["chat_id"], world.now) for account in (first, second)]
    configured = runtime()
    configured.rows.projections.ensure_ready()
    thread = configured.rows
    monkeypatch.setattr(thread_module, "UNADMITTED_SECONDS", 0.05)
    thread.start()
    try:
        wait_until(lambda: thread.follows("first", 1, 0) and thread.follows("second", 1, 0))
        rows = stored_rows(world)
        assert place not in rows and place_of(world, first, new[0]) not in rows and place_of(world, second, new[1]) in rows
        answers.clear()
        wait_until(lambda: place_of(world, first, new[0]) in stored_rows(world))
    finally:
        assert thread.close(5)


def test_no_update_gives_the_messages_new_row_numbers():
    """VACUUM may do that. Only the two files that once held a graph are rebuilt with it."""
    app = Path(follow.__file__).parents[2]
    found = [path.name for path in app.rglob("*") if path.suffix in (".py", ".sql")
             and re.search(r"\bvacuum\b", path.read_text(encoding="utf-8"), re.IGNORECASE)]
    assert found == ["migrations.py"]
    names = {migration.name for migration in load_migration_catalog(app / "persistence" / "sql")}
    assert len(names) >= 40 and not names & {"retire_built_in_graph", "retire_inbox_graph"}
