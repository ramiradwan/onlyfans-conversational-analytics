"""What a reader shows before the removal of expired messages is what it shows after it."""

import asyncio
import json
import random
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.datastructures import State

from app import bootstrap, main
from app.api.endpoints import saved_data
from app.persistence import history, retention as module
from app.persistence.archive_export import CreatorVaultExporter
from app.persistence.database import retention_utc_us
from app.persistence.factory import create_canonical_repositories
from app.persistence.history import InboxSearch, ProjectionCursorStale, ProjectionReplayPending
from app.persistence.retention import CreatorVaultRetention, RetentionPolicyError
from app.services import retention_maintenance
from app.services.derived_deletion import DerivedDeletionService
from app.transport.manager import FailedProjection, InMemoryTransportManager
from tests.test_projection_v2 import (
    ACCOUNT, STREAM, chat, commit_message_delta, commit_seed, envelope, identity, raw_message,
)
from tests.kept_connections import connections_kept
from tests.wait_support import TEST_WAIT_SECONDS, wait_for_test_state

pytestmark = pytest.mark.ci_tier("integration")
START = datetime(2026, 8, 1, 12, tzinfo=timezone.utc)
LATER = START + timedelta(days=22)
SECOND, MILLISECOND = timedelta(seconds=1), timedelta(milliseconds=1)
# The archive settings with their day after START, and the days that a message stays under the last one.
ARCHIVES = {
    "none": ([], 30),
    "finite": ([(0, "finite", 40)], 40),
    "shorter than the working time": ([(0, "finite", 7)], 30),
    "until deleted": ([(0, "indefinite_until_delete", None)], None),
    "switched off": ([(0, "finite", 40), (9, "disabled", None)], 30),
    "switched off and on": ([(0, "finite", 60), (4, "disabled", None), (15, "finite", 40)], 40),
}
# These say when a replay ran and which one it was. No page shows them.
REPLAY = {"as_of", "generated_at", "projected_at", "view_revision", "generation_id", "generation", "projection_revision",
          "canonical_revision", "projected_revision", "read_revision", "revision"}


def stamp(rng, moment):
    """Write a time in one of the forms that a capture has."""
    if moment.microsecond or rng.random() < .2:
        return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return moment.isoformat().replace("+00:00", rng.choice(["Z", "+00:00"]))


def shown(value):
    """Leave out what names the replay."""
    if isinstance(value, dict):
        return {key: shown(item) for key, item in value.items() if key not in REPLAY}
    if isinstance(value, (list, tuple)):
        return [shown(item) for item in value]
    return value


def differences(first, second, place=()):
    """Name the places where two answers differ."""
    if isinstance(first, dict) and isinstance(second, dict) and first.keys() == second.keys():
        return [found for key in first for found in differences(first[key], second[key], (*place, key))]
    if isinstance(first, list) and isinstance(second, list) and len(first) == len(second):
        return [found for number, pair in enumerate(zip(first, second)) for found in differences(*pair, (*place, number))]
    return [] if first == second else [(place, first, second)]


class Creator:
    """The stores of one account with a clock, and every way to read its messages."""

    def __init__(self, folder, monkeypatch):
        self.now, self.unread, self.sequence = START, (), 0
        monkeypatch.setattr(history, "utc_now", lambda: self.now)
        monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "open")
        self.stores = create_canonical_repositories(
            "sqlite", canonical_path=folder / "canonical.sqlite3", projection_path=folder / "projections.sqlite3")
        self.owner = self.stores.projection
        self.retention = CreatorVaultRetention(self.stores.database, clock=lambda: self.now)
        monkeypatch.setattr(saved_data, "_opened", lambda *_: nullcontext((SimpleNamespace(creator_account_id=ACCOUNT), None)))
        monkeypatch.setattr(saved_data.creator_vault, "_retention", lambda: self.retention)
        self.texts, self.searches = {}, {}

    def seed(self, chats, messages):
        from tests.test_creator_vault_retention import legacy_account

        self.key = commit_seed(self.stores, chats=chats, messages=messages)
        legacy_account(self.stores.database, ACCOUNT)
        self.texts.update((message["message_id"], message) for message in messages)

    def capture(self, message):
        self.sequence += 1
        commit_message_delta(self.stores, self.key, sequence=self.sequence, origin="passive", message=message)
        self.texts[message["message_id"]] = message

    def delete_on_the_platform(self, message):
        self.sequence += 1
        change = {"type": "message.delete", "chat_id": message["chat_id"], "message_id": message["message_id"]}
        assert self.stores.history.commit_delta(self.key, envelope("ingest.delta", dict(
            identity(STREAM), event_id=str(uuid4()), source_seq=self.sequence, acquisition_origin="passive", change=change,
        ))).status == "accepted"

    def replay(self):
        self.owner.catch_up(ACCOUNT)
        self.mark_unread()

    def mark_unread(self):
        # No capture carries this number yet.
        with self.stores.projection_database.transaction() as db:
            db.execute("""UPDATE conversation_summaries SET document_json=json_set(document_json,'$.unread_count',1)
                          WHERE conversation_id IN (SELECT value FROM json_each(?))""", (json.dumps(self.unread),))

    def sweep(self, *, replay=lambda: True):
        """Remove what is due, one group in each transaction, and yield after each step."""
        finished = False
        while not finished:
            _, finished = self.retention.enforce_within(ACCOUNT, 0)
            self.mark_unread()
            yield
            if replay():
                self.replay()
                yield
        self.replay()
        yield

    def left(self):
        with self.stores.database.read() as db:
            return {row[0] for row in db.execute("SELECT message_id FROM account_messages WHERE is_deleted=0")}

    def windows(self, *, unread):
        found, after = [], None
        while True:
            page = self.owner.inbox_window(ACCOUNT, limit=2, unread=unread, after=after)
            found.append(dict(page, next=page["next"] and page["next"][2].hex()))
            after = page["next"]
            if after is None:
                return found

    def pages(self, chat_id, **options):
        found, before = [], None
        while True:
            items, more, _, coverage, state = self.owner.message_page(
                ACCOUNT, chat_id, limit=2, cursor=lambda: (before, None, None), **options)
            found.append((items, more, coverage, state))
            if options or not more:
                return found
            before = items[0]["sent_at"], items[0]["message_id"]

    def search(self, name, query, unread):
        session = self.searches.setdefault((name, query), InboxSearch(self.owner, ACCOUNT))
        return session.page(query, unread, None, lambda: True)

    def saved(self):
        found, after = [], ""
        while after is not None:
            page = saved_data.view(None, after, None)
            found.append(page["messages"])
            after = page["next"]
        return found

    def exported(self):
        document = CreatorVaultExporter(self.stores.database, clock=lambda: self.now).build(ACCOUNT).document()
        return {part: rows for part, rows in document.items() if part != "manifest"}

    def answers(self, chats):
        with connections_kept():
            return shown(self.read(chats))

    def read(self, chats):
        window = self.owner.window_snapshot(ACCOUNT)
        # A page shows no number that has another revision than its list.
        assert {number["projection_revision"] for number in window["analytics"].values()} == {
            window["projection"]["projected_revision"]}
        starts = [page["rank"] for page in self.windows(unread=False)]
        for session in [key for key in self.searches if key[0] == "new"]:
            self.searches.pop(session).close()
        return {
            "window": window,
            "selected": [self.owner.window_snapshot(ACCOUNT, selected=item)["window"] for item in chats],
            "list": self.windows(unread=False),
            "unread list": self.windows(unread=True),
            "list from a place": [dict(self.owner.inbox_window(ACCOUNT, limit=2, start=start), next=None) for start in starts],
            "chats": {item: self.pages(item) for item in chats},
            "chat rows": {item: self.owner.message_rows(ACCOUNT, item, before=None, limit=3) for item in chats},
            "around": {key: self.pages(message["chat_id"], around=key) for key, message in self.texts.items()},
            "search": [self.search(session, query, unread)
                       for session in ("new", "open") for query in ("t", "é", "old", "fan-") for unread in (False, True)],
            "saved": self.saved(),
            "export": self.exported(),
        }

    def close(self):
        for session in self.searches.values():
            session.close()


@pytest.fixture
def creator(tmp_path, monkeypatch):
    value = Creator(tmp_path, monkeypatch)
    yield value
    value.close()


def random_history(creator, rng, archive):
    """Fill the inbox at START and later. Return the chats."""
    settings, days = ARCHIVES[archive]
    # The newest time that is due at LATER.
    edge = LATER - timedelta(days=30 if days is None else days)
    chats = [dict(chat(name), display_name=rng.choice(["Ann", " ann ", "Zoë", "é", "", "Bea"]))
             for name in ("chat-1", *rng.sample([f"room-{n}" for n in range(20)] + ["Room-é", "room-東"], rng.randrange(9, 13)))]
    numbers = iter(range(10 ** 6))

    def message(item, moment):
        number = next(numbers)
        return dict(raw_message(f"message-{rng.randrange(10)}-{number}", item["chat_id"]), sent_at=stamp(rng, moment),
                    text=f"{rng.choice(['tea', 'café', 'old'])} {number}.", direction=rng.choice(["inbound", "outbound"]))

    messages = []
    for item in chats[1:]:
        kind = rng.choice(["empty", "due", "kept", "mixed", "edge", "edge"])
        if kind == "edge":
            # The inbox orders the messages of a chat by the text of their times, so no chat gets a time with
            # and one without a fraction in the same second.
            offsets = [-SECOND, -MILLISECOND, rng.choice([0 * SECOND, MILLISECOND]), SECOND]
            messages += [message(item, edge + offset) for offset in rng.sample(offsets, rng.randrange(1, 4))]
        elif kind != "empty":
            ages = {"due": (12, 28), "kept": (0, 7), "mixed": (0, 28)}[kind]
            messages += [message(item, START - timedelta(days=rng.randrange(*ages), seconds=rng.randrange(90)))
                         for _ in range(rng.randrange(1, 6))]
    # These five have one time each, so that ties are decided by the names.
    messages += [message(item, START - timedelta(days=age)) for item in rng.sample(chats[1:], 5) for age in (3, 20)]
    creator.unread = [item["chat_id"] for item in chats if rng.random() < .5]
    creator.seed(chats, messages)
    creator.replay()
    for day in range(1, 22):
        creator.now = START + timedelta(days=day - 1)
        for _, policy, horizon in (setting for setting in settings if setting[0] == day - 1):
            creator.retention.set_policy(ACCOUNT, policy, finite_horizon_days=horizon, creator_action_ref="test")
            creator.replay()
        archived = creator.retention.policy(ACCOUNT).enabled
        if archived and rng.random() < .3:
            imported = message(rng.choice(chats), edge + timedelta(days=rng.randrange(-3, 4), hours=1))
            creator.retention.import_message(
                ACCOUNT, action_ref="test", conversation={"chat_id": imported["chat_id"], "platform_user_id": "fan"},
                message=imported)
            creator.texts[imported["message_id"]] = imported
        if rng.random() < .3:
            creator.capture(message(rng.choice(chats), creator.now - timedelta(hours=rng.randrange(90))))
        if rng.random() < .1:
            creator.retention.delete_message(ACCOUNT, rng.choice(sorted(creator.left())))
        if rng.random() < .1:
            creator.delete_on_the_platform(creator.texts[rng.choice(sorted(creator.left()))])
        if rng.random() < .2:
            creator.retention.enforce(ACCOUNT)
        if rng.random() < .5:
            creator.replay()
    # Whatever was removed until now, one message is due at LATER.
    creator.capture(message(chats[0], edge - timedelta(hours=1)))
    creator.replay()
    return [item["chat_id"] for item in chats]


@pytest.mark.parametrize("archive", ARCHIVES)
@pytest.mark.parametrize("seed", [1])
def test_every_reader_answers_the_same_before_and_after_the_removal(creator, monkeypatch, seed, archive):
    rng = random.Random(f"{seed} {archive}")
    monkeypatch.setattr(module, "EXPIRY_GROUP_SIZE", rng.randrange(1, 5))
    chats = random_history(creator, rng, archive)
    creator.answers(chats)
    creator.now = LATER
    held, before = creator.left(), creator.answers(chats)
    activate = creator.owner._activate_committed_projection

    def with_readers_before(*args, **options):
        # The replay has changed the inbox and its new revision does not count yet.
        creator.mark_unread()
        assert not differences(before, creator.answers(chats))
        activate(*args, **options)

    monkeypatch.setattr(creator.owner, "_activate_committed_projection", with_readers_before)
    days = ARCHIVES[archive][1]
    due = set() if days is None else {
        key for key in held
        if retention_utc_us(creator.texts[key]["sent_at"]) <= retention_utc_us((LATER - timedelta(days=days)).isoformat())}
    assert bool(due) == (days is not None)
    for _ in creator.sweep(replay=lambda: rng.random() < .4):
        assert not differences(before, creator.answers(chats))
    assert creator.left() == held - due
    # Both copies of the inbox lose the removed messages, not only the one that is shown.
    with creator.stores.projection_database.read() as db:
        assert {row[0] for row in db.execute("SELECT message_id FROM projection_messages")} == held - due
    told = json.dumps(before, ensure_ascii=False)
    assert not [key for key in due if creator.texts[key]["text"] in told]
    assert all(creator.texts[key]["text"] in told for key in held - due)


@pytest.fixture
def three(creator):
    """Three chats with a message each: one that is due LATER, one that is not, and one to delete."""
    creator.stores.database.track_deletion_fences(frozenset())
    creator.seed([chat(name) for name in ("due", "kept", "other")], [
        dict(raw_message(name, name), sent_at=(START - timedelta(days=age)).isoformat())
        for name, age in (("due", 20), ("kept", 1), ("other", 2))])
    creator.replay()
    creator.now = LATER
    return creator


def test_a_clock_set_back_before_the_replay_does_not_show_removed_messages_again(creator, monkeypatch):
    monkeypatch.setattr(module, "EXPIRY_GROUP_SIZE", 1)
    hours = {"first": 4, "second": 3, "third": 1, "kept": -48}
    creator.seed([chat(name) for name in hours], [
        dict(raw_message(name, name), sent_at=(LATER - timedelta(days=30, hours=age)).isoformat())
        for name, age in hours.items()])
    creator.replay()

    def inbox():
        # Saved data and the export read the canonical store, which has lost the messages.
        return {part: answer for part, answer in creator.answers(hours).items() if part not in ("saved", "export")}

    # The first two messages are removed in two transactions of one sweep, the third one in a later sweep.
    for before_later, name in ((2, "first"), (2, "second"), (0, "third")):
        creator.now = LATER - timedelta(hours=before_later)
        shown_then = inbox()
        assert creator.retention.enforce_within(ACCOUNT, 0)[0] == [name]
        creator.now = LATER - timedelta(hours=5)
        assert not differences(shown_then, inbox())
    assert creator.owner.window_snapshot(ACCOUNT)["analytics"]["total_messages"]["value"] == 1
    creator.replay()
    assert not differences(shown_then, inbox())


@pytest.mark.parametrize("change", ["clock", "legacy", "shared"])
def test_an_open_search_follows_current_eligibility_without_reviving_expired_messages(creator, monkeypatch, change):
    if change == "legacy":
        monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "closed")
    monkeypatch.setattr(module, "EXPIRY_GROUP_SIZE", 1)
    hours = {"a-gone": -4, "b-back": -1, "c-new": 30}
    creator.seed([chat(name) for name in hours], [
        dict(raw_message(name, name), sent_at=(LATER - timedelta(days=30, hours=-hour)).isoformat())
        for name, hour in hours.items()])
    creator.replay()

    def found(session):
        return {item["conversation_id"] for item in creator.search(session, "text", False)["items"]}

    creator.now = LATER
    if change == "clock":
        assert creator.retention.enforce_within(ACCOUNT, 0) == (["a-gone"], False)
        creator.now = LATER - timedelta(hours=3)
    assert found("open") == {"c-new"}
    if change != "clock":
        creator.retention.set_policy(ACCOUNT, "finite", finite_horizon_days=40, creator_action_ref="test")
        creator.capture(dict(raw_message("later", "c-new"), sent_at=LATER.isoformat()))
    creator.replay()
    kept = {"b-back", "c-new"} if change == "clock" else {"c-new"}
    assert found("another") == found("open") == kept


def test_an_account_without_a_policy_keeps_its_messages_for_the_working_time(three):
    with three.stores.database.transaction() as db:
        assert db.execute("DELETE FROM archive_policies WHERE creator_account_id=?", (ACCOUNT,)).rowcount == 1
    before = three.answers(["due", "kept", "other"])
    assert three.left() == {"due", "kept", "other"}
    assert [len(three.pages(name)[0][0]) for name in ("due", "kept", "other")] == [0, 1, 1]
    for _ in three.sweep():
        assert not differences(before, three.answers(["due", "kept", "other"]))
    assert three.left() == {"kept", "other"}


def test_the_exact_limit_decides_which_messages_and_which_summary_are_shown(creator):
    edge = LATER - timedelta(days=30)
    parts = range(-3, 4)
    moments = {f"{chat_id}-{part}": edge + timedelta(**{unit: part})
               for chat_id, unit in (("exact", "microseconds"), ("whole", "seconds")) for part in parts}
    creator.seed([chat("exact"), chat("whole")], [
        dict(raw_message(key, key.split("-")[0]), sent_at=moment.isoformat()) for key, moment in moments.items()])
    creator.replay()

    def rows():
        return [item["message_id"] for chat_id in ("exact", "whole")
                for item in creator.owner.message_rows(ACCOUNT, chat_id, before=None, limit=20)[0]]

    for later in (timedelta(0), timedelta(microseconds=1), timedelta(seconds=1), timedelta(seconds=3)):
        creator.now = LATER + later
        expected = [key for key, moment in moments.items() if moment > edge + later]
        summaries = {item["conversation_id"]: item for item in creator.owner.window_snapshot(ACCOUNT)["conversations"]}
        assert rows() == expected
        for name, item in summaries.items():
            last = [key for key in expected if key.startswith(name)][-1:]
            assert (item["latest_message"] or {}).get("message_id") == (last[0] if last else None)
        list(creator.sweep())
        assert rows() == expected and creator.left() == set(expected)


def test_an_expiry_keeps_the_inbox_open_and_a_deletion_beside_it_closes_it(three):
    owner, database = three.owner, three.stores.database
    answers = [lambda: owner.window_snapshot(ACCOUNT), lambda: three.windows(unread=False), lambda: three.pages("kept"),
               lambda: owner.message_rows(ACCOUNT, "kept", before=None, limit=3), lambda: three.search("new", "text", False)]
    mark = database.projection_deletion_mark(ACCOUNT)
    before = owner.window_snapshot(ACCOUNT)
    count = database.deletion_count(ACCOUNT)
    assert three.retention.enforce(ACCOUNT) == ["due"]
    assert before["projection"]["status"] == "current" and owner.window_snapshot(ACCOUNT) == before
    assert database.projection_deletion_mark(ACCOUNT) == mark
    # The findings still learn of it, with the chat that lost a message.
    assert database.deletion_count(ACCOUNT) == count + 1
    assert database.named_removals(ACCOUNT)["removed"] == {"due": count + 1}
    three.retention.delete_message(ACCOUNT, "other")
    assert database.projection_deletion_mark(ACCOUNT) is None
    for answer in answers:
        with pytest.raises(ProjectionReplayPending):
            answer()
    three.replay()
    assert database.projection_deletion_mark(ACCOUNT) == mark + 1
    assert [answer() for answer in answers]
    assert "other" not in json.dumps(shown(three.pages("other")))


class HeldPage:
    """A connection that takes no frame before `release` is set."""

    def __init__(self):
        self.frames, self.entered, self.release = [], asyncio.Event(), asyncio.Event()

    async def send_text(self, raw):
        self.entered.set()
        await self.release.wait()
        self.frames.append(json.loads(raw))

    async def close(self, code, reason):
        self.release.set()

    def told(self):
        return [frame for frame in self.frames if frame["type"] != "system.state"]


@pytest.mark.asyncio
async def test_an_expiry_withholds_the_list_and_the_answer_that_wait_for_a_page(three):
    manager, database, page = InMemoryTransportManager(three.stores), three.stores.database, HeldPage()
    binding = await manager.bind_bridge(page, principal_id="reader", creator_account_id=ACCOUNT,
                                        bridge_session_id=uuid4(), capabilities=["bridge.lifetime"])
    three.now = START
    try:
        async with asyncio.timeout(TEST_WAIT_SECONDS):
            await manager.broadcast_agent_state(ACCOUNT)
            await page.entered.wait()
            answer = three.search("new", "text due", False)
            assert answer["total"] == 1
            await manager.send_bridge(page, "inbox.result", answer, correlation_id=uuid4())
            await manager.send_snapshot(binding)
            assert binding.listed == database.deletion_count(ACCOUNT)
            three.now = LATER
            assert three.retention.enforce(ACCOUNT) == ["due"]
            page.release.set()
            await wait_for_test_state(lambda: page.told() and page.told()[-1]["type"] == "state.snapshot")
        # The connection stays, and brings a list from after the expiry in place of what waited.
        assert [frame["type"] for frame in page.told()] == ["agent.state", "state.snapshot"]
        assert page.told()[-1]["payload"]["removals"] == database.deletion_count(ACCOUNT)
        assert "Text due" not in json.dumps(page.frames) and binding.connection_id in manager.bridges
    finally:
        await manager.disconnect_bridge(binding.connection_id)


@pytest.mark.asyncio
async def test_lists_go_out_while_an_expiry_runs_during_each_of_their_reads(creator, monkeypatch):
    """Such a list tells the count from before its read, and the page hides what was removed since."""
    monkeypatch.setattr(module, "EXPIRY_GROUP_SIZE", 1)
    database, page = creator.stores.database, HeldPage()
    database.track_deletion_fences(frozenset())
    names = ["first", "second", "third"]
    creator.seed([chat(name) for name in names], [
        dict(raw_message(name, name), sent_at=(START - timedelta(days=20, seconds=-place)).isoformat())
        for place, name in enumerate(names)])
    creator.replay()
    creator.now = LATER
    manager = InMemoryTransportManager(creator.stores)
    read, removed = manager.projection.window_snapshot, []

    def overtaken(*args, **options):
        payload = read(*args, **options)
        removed.extend(creator.retention.enforce_within(ACCOUNT, 0)[0])
        return payload

    monkeypatch.setattr(manager.projection, "window_snapshot", overtaken)
    page.release.set()
    binding = await manager.bind_bridge(page, principal_id="reader", creator_account_id=ACCOUNT,
                                        bridge_session_id=uuid4(), capabilities=["bridge.lifetime"])
    try:
        before = database.deletion_count(ACCOUNT)
        for number in range(1, len(names) + 1):
            await manager.send_snapshot(binding)
            await wait_for_test_state(lambda: len(page.frames) == number)
        assert removed == names
        assert [frame["payload"]["removals"] - before for frame in page.frames] == [0, 1, 2]
    finally:
        await manager.disconnect_bridge(binding.connection_id)


@pytest.mark.parametrize("policy,days", [("finite", 90), ("indefinite_until_delete", None)])
def test_a_longer_archive_does_not_show_removed_messages_again(three, policy, days):
    three.retention.enforce(ACCOUNT)
    three.retention.set_policy(ACCOUNT, policy, finite_horizon_days=days, creator_action_ref="test")
    with pytest.raises(ProjectionReplayPending):
        three.owner.window_snapshot(ACCOUNT)
    three.replay()
    assert three.pages("due")[0][0] == [] and three.pages("kept")[0][0]


def told(creator):
    """What an open page is told about the inbox."""
    state = creator.owner.state(ACCOUNT)
    return state["status"], state["reason"], InMemoryTransportManager(creator.stores).system_state_payload(ACCOUNT)["readiness"]


def test_an_account_without_records_has_a_current_inbox(creator):
    assert told(creator) == ("current", None, "degraded")
    assert creator.owner.window_snapshot(ACCOUNT)["conversations"] == []


def test_first_records_wait_for_their_replay(creator):
    creator.seed([chat("first")], [raw_message("first", "first")])
    assert told(creator) == ("pending", "projection_missing", "degraded")
    creator.replay()
    assert told(creator) == ("current", None, "degraded")


def test_a_removal_waits_for_its_replay(three):
    three.retention.delete_message(ACCOUNT, "other")
    assert told(three) == ("pending", "projection_activation_pending", "degraded")
    three.replay()
    assert told(three) == ("current", None, "degraded")


def test_a_refused_archive_policy_closes_the_inbox(three, monkeypatch):
    # Enable the archive while every message is still eligible.
    three.now = START
    three.retention.set_policy(ACCOUNT, "indefinite_until_delete", creator_action_ref="test")
    three.now = LATER
    three.replay()
    assert three.pages("due")[0][0]
    monkeypatch.setenv("OFCA_CREATOR_VAULT_INDEFINITE_GATE", "closed")
    status, _, readiness = told(three)
    assert (status, readiness) == ("unavailable", "unavailable")
    # Work that fails at the same time does not turn the refusal into something that passes.
    manager = InMemoryTransportManager(three.stores)
    manager._projection_failures[ACCOUNT] = FailedProjection(since=time.monotonic() - 60, delay=30)
    assert manager.system_state_payload(ACCOUNT)["processing_mode"] == "realtime"
    for read in (three.owner.window_snapshot, three.owner.inbox_window):
        with pytest.raises(ProjectionReplayPending):
            read(ACCOUNT)
    with pytest.raises(HTTPException):
        three.saved()


def test_a_refused_account_does_not_stop_the_sweep_of_the_others(three, monkeypatch, caplog):
    refused = "a-first-account"
    assert refused < ACCOUNT
    three.retention.set_policy(refused, "indefinite_until_delete", creator_action_ref="test")
    enforce = CreatorVaultRetention.enforce_within

    def refuse_one(self, creator_account_id, *args, **kwargs):
        if creator_account_id == refused:
            raise RetentionPolicyError("account refused")
        return enforce(self, creator_account_id, *args, **kwargs)

    monkeypatch.setattr(CreatorVaultRetention, "enforce_within", refuse_one)
    result = retention_maintenance.RetentionMaintenance(three.stores.database, clock=lambda: three.now).run_once()
    assert (result.failed_account_count, result.expired_message_count) == (1, 1)
    assert three.left() == {"kept", "other"}
    assert "reason_code=account_enforcement_failed error_type=RetentionPolicyError" in caplog.text
    assert refused not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("replay_waits", [False, True])
async def test_a_start_opens_the_inbox_first_and_analytics_after_a_complete_sweep(three, tmp_path, monkeypatch, replay_waits):
    if replay_waits:
        assert three.retention.enforce(ACCOUNT) == ["due"]
    for name in ("canonical", "projection", "analytics_projection"):
        file = "projections" if name == "projection" else name
        monkeypatch.setattr(main.settings, f"{name}_database_path", tmp_path / f"{file}.sqlite3")
    monkeypatch.setattr(main.app, "state", State())
    monkeypatch.setattr(bootstrap, "transport_manager", bootstrap._TransportReference())
    for gate in (main.canonical_store, main.bridge_store, main.analytics_source):
        for name, value in dict(value=None, failed=False, storage_state=None, needs_restart=None, account_fenced=None).items():
            monkeypatch.setattr(gate, name, value)
    projections = SimpleNamespace(ensure_ready=lambda: None, startup_readiness=lambda: "ready",
                                  initial_validation_failed=False)
    rows = SimpleNamespace(projections=projections, start=Mock())
    runtime = SimpleNamespace(scheduler=None, rows=rows, questions=SimpleNamespace(report_clock=lambda: three.now),
                              dependencies=None, findings=None)
    owner = SimpleNamespace(start_default_analytics_runtime=AsyncMock(), startup_services_bound=lambda runtime: True)
    monkeypatch.setattr(main, "_analytics_runtime", lambda: owner)
    monkeypatch.setattr(main, "configure_analytics_runtime", lambda: runtime)
    monkeypatch.setattr(main, "prepare_optional_analytics", lambda: None)
    monkeypatch.setattr(main, "start_optional_dependencies", AsyncMock())
    monkeypatch.setattr(DerivedDeletionService, "run_pending", AsyncMock())
    monkeypatch.setattr(retention_maintenance, "utc_now", lambda: three.now)
    replay = AsyncMock()
    monkeypatch.setattr(InMemoryTransportManager, "project_committed_state", replay)
    run_once, sweeps, told, rests = retention_maintenance.RetentionMaintenance.run_once, [], [], []

    async def rest(seconds):
        if seconds >= 1:
            rests.append(seconds)
        await asyncio.sleep(0 if seconds == 5 else seconds)

    monkeypatch.setattr(retention_maintenance, "asyncio", SimpleNamespace(**vars(asyncio) | {"sleep": rest}))
    monkeypatch.setattr(retention_maintenance, "look_again", lambda: told.append(main.analytics_source.readiness()))

    def sweep(maintenance):
        if main.bridge_store.value is None:
            sweeps.append("before the inbox")
            return run_once(maintenance)
        # The first pass can be earlier than the state of Analytics.
        limit = time.monotonic() + TEST_WAIT_SECONDS
        while main.analytics_source.storage_state is None and time.monotonic() < limit:
            time.sleep(.01)
        inbox = main.bridge_store.require(ACCOUNT).projection
        while True:
            try:
                shown = ([item["message_id"] for chat_id in ("due", "kept", "other")
                          for item in inbox.message_rows(ACCOUNT, chat_id, before=None, limit=3)[0]],
                         inbox.window_snapshot(ACCOUNT)["projection"]["status"])
                break
            except ProjectionCursorStale:
                # As on a page, a read that the replay overtakes is taken again.
                assert time.monotonic() < limit
        sweeps.append((*shown, main.analytics_source.readiness(), owner.start_default_analytics_runtime.await_count))
        if len(sweeps) == 1:
            raise OSError("synthetic")
        if len(sweeps) < 4:
            # One account is refused.
            return SimpleNamespace(expired_message_count=0, failed_account_count=1)
        return run_once(maintenance)

    monkeypatch.setattr(retention_maintenance.RetentionMaintenance, "run_once", sweep)
    try:
        await main._start_durable_history(threading.Event())
        rows.start.assert_called_once_with(analyze=False)
        shown_then = ["kept", "other"], "current"
        assert sweeps == [(*shown_then, "starting", 0)] + [(*shown_then, "unavailable", 0)] * 3
        assert told == ["unavailable"] * 3 + ["starting"] and rests == [5, 5, 5, 60]
        assert owner.start_default_analytics_runtime.await_count == 1 and three.left() == {"kept", "other"}
        assert main.analytics_source.readiness() == "ready"
        replay.assert_not_awaited()
    finally:
        assert await retention_maintenance.shutdown_default_retention_maintenance()
        if main.bridge_store.value is not None:
            await main.bridge_store.value.stop()
