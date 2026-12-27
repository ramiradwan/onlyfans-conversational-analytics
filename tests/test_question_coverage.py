"""Bound acquisition coverage by cutoff without inventing source message semantics."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.analytics.canonical_source import HistoryAnalyticsSource
from app.analytics.errors import CanonicalRevisionChanged, ProjectionUnavailable
from app.analytics.identity import canonical_identity
from app.analytics.opaque_refs import conversation_ref
from app.analytics.query_canonical import CanonicalQuestionScope
from app.analytics.query_contracts import QuestionPlan
from app.analytics.query_execution import QuestionBudget, QuestionLimits, QuestionLimitExceeded
from app.analytics.query_handlers import no_later_creator_reply, participant_activity_decline
from app.analytics.source_coverage import AcquisitionCoverage, question_coverage
from app.persistence.database import finish_canonical_change_record
from tests.analytics_coverage_fixture import seed_coverage
from tests.test_analytics_evidence import stored, ACCOUNT, OTHER, NOW
from tests.test_analytics_query_endpoints import ready


pytestmark = [pytest.mark.ci_tier("integration"), pytest.mark.windows_compat]
CHATS = ("synthetic-chat-a", "synthetic-chat-b")


def question(*, cutoff=NOW, clipped=False, kind="no_later_creator_reply.v1"):
    return SimpleNamespace(plan=QuestionPlan(question=kind, timezone="UTC",
        start=NOW-timedelta(days=1), end=NOW, cutoff=cutoff), cutoff=cutoff,
        retention_cutoff_exclusive=NOW-timedelta(days=90), selection_clipped_by_retention=clipped)


def facts(stored, requested=None):
    budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
    with stored.database.read() as db:
        scope = CanonicalQuestionScope(db, ACCOUNT, budget)
        return list(scope.conversations(requested or question(), budget))


@pytest.fixture
def covered(stored):
    with stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, CHATS, NOW)
    return stored


@pytest.mark.parametrize("change,cutoff,clipped,expected", [
    ({}, NOW, False, "complete"),
    ({}, NOW-timedelta(microseconds=1), False, "complete"),
    ({}, NOW+timedelta(microseconds=1), False, "partial"),
    ({}, NOW, True, "partial"),
    ({"state": "backfilling"}, NOW, False, "complete"),
    ({"state": "partial"}, NOW, False, "complete"),
    ({"state": "superseded"}, NOW, False, "complete"),
    ({"inventory_ended_at": None}, NOW, False, "partial"),
    ({"closed_at": None}, NOW, False, "partial"),
    ({"history_started_at": None}, NOW, False, "partial"),
    ({"head_reconciled_through": None}, NOW, False, "partial"),
    ({"head_reconciled_through": (NOW-timedelta(microseconds=1)).isoformat()}, NOW, False, "partial"),
    ({"head_reconciled_through": (NOW+timedelta(days=1)).isoformat()}, NOW+timedelta(seconds=1), False, "partial"),
    ({"as_of": NOW.astimezone(timezone(timedelta(hours=3))).isoformat()}, NOW, False, "complete"),
])
def test_cutoff_uses_generation_as_of(change, cutoff, clipped, expected):
    evidence = dict(generation_id="synthetic", state="complete", as_of=NOW.isoformat(),
        inventory_ended_at=NOW.isoformat(), closed_at=NOW.isoformat(),
        history_started_at=NOW.isoformat(), head_reconciled_through=NOW.isoformat())
    evidence.update(change)
    assert question_coverage(evidence, SimpleNamespace(
        cutoff=cutoff, selection_clipped_by_retention=clipped)) == expected
    assert question_coverage(None, question()) == "unknown"


@pytest.mark.parametrize("kind", ["no_later_creator_reply.v1", "pricing_discussions.v1"])
def test_both_canonical_readers_use_coverage_without_promoting_kinds(covered, kind):
    values = facts(covered, question(kind=kind))
    assert len(values) == 2 and {item.coverage for item in values} == {"complete"}
    assert all(message.kind == "unknown" and message.ordering == "inferred" and message.order is None
               for item in values for message in item.messages)
    assert {item.coverage for item in facts(covered, question(
        kind=kind, cutoff=NOW+timedelta(seconds=1)))} == {"partial"}


def test_generation_absence_and_missing_member_are_distinct(stored):
    source = HistoryAnalyticsSource(stored.history)
    before = source.analytics_snapshot(ACCOUNT)
    assert {item.coverage for item in facts(stored)} == {"unknown"}
    with stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, CHATS[:1], NOW)
    assert sorted(item.coverage for item in facts(stored)) == ["complete", "partial"]
    assert source.analytics_snapshot(ACCOUNT).identity != before.identity
    assert source.verify_identity_proof(ACCOUNT, before.identity, before.identity_proof) is False


def test_activity_withholds_only_conversations_an_erased_message_could_belong_to(covered):
    requested = question()
    requested.plan = QuestionPlan(question="participant_activity_decline.v1", timezone="UTC",
        start=NOW - timedelta(days=14), end=NOW, cutoff=NOW)

    def coverage():
        return {row.conversation_ref: row.coverage for row in facts(covered, requested)}

    a, b = (conversation_ref(ACCOUNT, chat) for chat in CHATS)
    tombstone = """INSERT INTO entity_tombstones(creator_account_id,entity_kind,entity_id,chat_id,
        stream_epoch,source_seq,deleted_at) VALUES (?,'message',?,?,1,1,?)"""
    barrier = """INSERT INTO deletion_barriers(creator_account_id,scope_kind,scope_key,
        deletion_revision,deleted_at,provenance) VALUES (?,'message',?,1,?,'synthetic')"""
    with covered.database.transaction() as db:
        db.execute(tombstone, (OTHER, "gone", CHATS[0], NOW.isoformat()))
        db.execute(barrier, (ACCOUNT, "old", (requested.plan.start - timedelta(seconds=1)).isoformat()))
    assert coverage() == {a: "complete", b: "complete"}
    with covered.database.transaction() as db:
        db.execute(tombstone, (ACCOUNT, "gone", CHATS[0], NOW.isoformat()))
        db.execute(barrier, (ACCOUNT, "gone", NOW.isoformat()))
    assert coverage() == {a: "partial", b: "complete"}
    with covered.database.transaction() as db:
        db.execute(barrier, (ACCOUNT, "no-retained-chat", NOW.isoformat()))
    assert coverage() == {a: "partial", b: "partial"}


def test_final_message_erasure_preserves_activity_coverage_and_paging(ready):
    from app.analytics.evidence import EvidenceUnavailable
    from app.analytics.query_cursor import StaleQuestionCursor
    from tests.activity_question_fixture import seed_activity_inbox
    from tests.test_analytics_evidence import policy
    from tests.test_analytics_query_endpoints import SOURCE_NOW

    account = "activity-coverage"
    through = SOURCE_NOW - timedelta(days=1)
    plan = QuestionPlan(question="participant_activity_decline.v1", timezone="UTC",
        start=through-timedelta(days=14), end=through, cutoff=through, page_size=1)
    with ready.stored.database.transaction() as db:
        seed_activity_inbox(db, account, through)
    ready.resources.source = HistoryAnalyticsSource(ready.stored.history)

    def erase(condition):
        with ready.stored.database.transaction() as db:
            db.execute("UPDATE account_messages SET is_deleted=1 WHERE creator_account_id=? " + condition, (account,))
            db.execute("UPDATE account_heads SET canonical_revision=canonical_revision+1 WHERE creator_account_id=?", (account,))
        ready.pipeline.project_account(account)
        ready.resources.source.prepare_question_identity(account)

    def answer(**changes):
        return ready.resources.execute(policy(account), QuestionPlan.model_validate(
            {**plan.model_dump(), **changes}))

    for selection in ("AND chat_id='meadow' AND message_id!='meadow-0'", "AND chat_id='meadow'"):
        erase(selection)
        first = answer()
        second = answer(cursor=first.next_cursor)
        assert first.next_cursor and second.next_cursor is None
        for page, chat in ((first.page, "orchard"), (second.page, "harbor")):
            assert (page.evaluated_conversation_count, page.undetermined_conversation_count,
                    page.total_matching_conversations, page.coverage.history) == (4, 2, 2, "partial")
            row, = page.rows
            assert row.conversation_ref == conversation_ref(account, chat)
            assert all(e.conversation_ref == row.conversation_ref for e in row.evidence)
        filtered = answer(filters={"conversation_ref": conversation_ref(account, "meadow")}).page
        assert not filtered.rows and filtered.undetermined_conversation_count == 1
        assert answer(filters={"conversation_ref": conversation_ref(OTHER, "meadow")}).page.evaluated_conversation_count == 0

    erase("")
    with pytest.raises(EvidenceUnavailable):
        ready.resources.resolve(policy(account), first.page.rows[0].evidence[0])
    with pytest.raises(StaleQuestionCursor):
        answer(cursor=first.next_cursor)
    empty = answer()
    assert empty.question.snapshot.source_message_count == 0
    assert (empty.page.evaluated_conversation_count, empty.page.undetermined_conversation_count,
            empty.page.coverage.history) == (4, 4, "partial")
    assert not empty.page.rows and not empty.next_cursor and empty.page.total_matching_conversations == 0


def test_activity_gaps_use_retained_location_and_possible_send_time(covered):
    requested = question()
    start = NOW - timedelta(days=14)
    requested.plan = QuestionPlan(question="participant_activity_decline.v1", timezone="UTC",
                                  start=start, end=NOW, cutoff=NOW)
    with covered.database.transaction() as db:
        db.execute("DELETE FROM account_messages WHERE creator_account_id=? AND chat_id=?", (ACCOUNT, CHATS[0]))
        db.execute("""INSERT INTO deletion_barriers(creator_account_id,scope_kind,scope_key,deletion_revision,
            deleted_at,provenance) VALUES (?,'message','unknown-chat',1,?,'synthetic')""", (ACCOUNT, NOW.isoformat()))

    def inspect():
        budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
        with covered.database.read() as db:
            scope = CanonicalQuestionScope(db, ACCOUNT, budget)
            result = participant_activity_decline(scope, requested, None, budget)
            assert not result.rows
            return result.evaluated_conversation_count, result.undetermined_conversation_count

    tombstone = """INSERT INTO entity_tombstones(creator_account_id,entity_kind,entity_id,chat_id,
        stream_epoch,source_seq,deleted_at) VALUES (?,'message',?,?,1,1,?)"""
    with covered.database.transaction() as db:
        db.execute(tombstone, (OTHER, "erased", CHATS[0], NOW.isoformat()))
        db.execute(tombstone, (ACCOUNT, "no-live-chat", "missing-chat", NOW.isoformat()))
        db.execute(tombstone, (ACCOUNT, "before", CHATS[0], (start-timedelta(microseconds=1)).isoformat()))
    assert inspect() == (1, 1)
    with covered.database.transaction() as db:
        # The source row is gone. Only the chat and the later deletion time survive.
        db.execute(tombstone, (ACCOUNT, "erased", CHATS[0], (NOW+timedelta(days=1)).isoformat()))
    assert inspect() == (2, 2)
    requested.retention_cutoff_exclusive = NOW
    assert inspect() == (0, 0)


def test_located_erasure_uses_the_send_time_and_exclusive_retention_boundary(covered):
    requested = question()
    start = NOW - timedelta(days=14)
    tick = timedelta(microseconds=1)
    requested.plan = QuestionPlan(question="participant_activity_decline.v1", timezone="UTC",
        start=start, end=NOW, cutoff=NOW, filters={"conversation_ref": conversation_ref(ACCOUNT, CHATS[0])})
    for sent, retained_after, expected in (
        (start-tick, start-tick*2, 0), (start, start-tick, 1),
        (start, start, 0), (start+tick, start, 1), (NOW, start, 1), (NOW+tick, start, 0),
    ):
        requested.retention_cutoff_exclusive = retained_after
        with covered.database.transaction() as db:
            db.execute("""UPDATE account_messages SET is_deleted=1, sent_at=?, updated_at=?
                WHERE creator_account_id=? AND chat_id=?""",
                (sent.isoformat(), (NOW+timedelta(days=1)).isoformat(), ACCOUNT, CHATS[0]))
        budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
        with covered.database.read() as db:
            scope = CanonicalQuestionScope(db, ACCOUNT, budget)
            page = participant_activity_decline(scope, requested, None, budget)
            assert page.evaluated_conversation_count == page.undetermined_conversation_count == expected
            assert not page.rows and not scope.locations


@pytest.mark.parametrize("hide_chat", [
    "UPDATE account_chats SET is_deleted=1 WHERE creator_account_id=:account AND chat_id=:chat",
    """INSERT INTO entity_tombstones(creator_account_id,entity_kind,entity_id,stream_epoch,source_seq,deleted_at)
       VALUES (:account,'chat',:chat,1,1,:at)""",
    "INSERT INTO deletion_barriers VALUES (:account,'conversation',:chat,1,:at,'synthetic')",
    "INSERT INTO deletion_barriers VALUES (:account,'participant','synthetic-participant',1,:at,'synthetic')",
    """INSERT INTO participant_deletion_chat_scopes(creator_account_id,participant_scope_key,chat_id,
           deletion_revision,deleted_at) VALUES (:account,'former-participant',:chat,1,:at)""",
    "INSERT INTO deletion_barriers VALUES (:account,'account','*',1,:at,'synthetic')",
], ids=["deleted-chat", "chat-tombstone", "conversation-barrier", "participant-barrier",
        "former-participant-scope", "account-barrier"])
def test_erased_message_does_not_reintroduce_an_ineligible_chat(covered, hide_chat):
    requested = question()
    requested.plan = QuestionPlan(question="participant_activity_decline.v1", timezone="UTC",
        start=NOW-timedelta(days=14), end=NOW, cutoff=NOW,
        filters={"conversation_ref": conversation_ref(ACCOUNT, CHATS[0])})
    with covered.database.transaction() as db:
        db.execute("UPDATE account_messages SET is_deleted=1 WHERE creator_account_id=? AND chat_id=?", (ACCOUNT, CHATS[0]))
        db.execute(hide_chat, {"account": ACCOUNT, "chat": CHATS[0], "at": NOW.isoformat()})
    assert not facts(covered, requested)


def test_current_generation_never_borrows_an_old_member_or_stream_order(covered):
    with covered.database.transaction() as db:
        seed_coverage(db, ACCOUNT, (), NOW, generation="new-generation", state="partial")
        db.execute("UPDATE account_coverage_heads SET last_complete_generation_id='synthetic-coverage'")
        db.execute("UPDATE account_messages SET winning_stream_epoch=99,winning_source_seq=100")
    assert {item.coverage for item in facts(covered)} == {"partial"}


def test_empty_chats_do_not_create_evaluated_conversations(covered):
    with covered.database.transaction() as db:
        db.execute("DELETE FROM account_messages WHERE creator_account_id=?", (ACCOUNT,))
    budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
    with covered.database.read() as db:
        scope = CanonicalQuestionScope(db, ACCOUNT, budget)
        page = no_later_creator_reply(scope, question(), None, budget)
    assert not page.rows and page.evaluated_conversation_count == 0
    assert page.coverage.history == "unknown"


def test_coverage_lookup_uses_the_question_budget(covered):
    budget = QuestionBudget(QuestionLimits(max_records=1, wall_clock_ms=30_000))
    with covered.database.read() as db:
        reader = AcquisitionCoverage(db, ACCOUNT, consume=budget.consume)
        with pytest.raises(QuestionLimitExceeded):
            reader.conversation(CHATS[0])


@pytest.mark.parametrize("sql", [
    "UPDATE coverage_members SET history_started_at=NULL WHERE creator_account_id=?",
    "UPDATE coverage_members SET head_reconciled_through=NULL WHERE creator_account_id=?",
    "DELETE FROM coverage_members WHERE creator_account_id=?",
    "UPDATE coverage_generations SET as_of='2026-09-17T12:00:00+00:00' WHERE creator_account_id=?",
    "UPDATE coverage_generations SET state='partial' WHERE creator_account_id=?",
    "UPDATE coverage_generations SET inventory_ended_at=NULL WHERE creator_account_id=?",
    "UPDATE coverage_generations SET closed_at=NULL WHERE creator_account_id=?",
    "DELETE FROM coverage_generations WHERE creator_account_id=?",
    "UPDATE account_coverage_heads SET active_generation_id=NULL WHERE creator_account_id=?",
    "DELETE FROM account_coverage_heads WHERE creator_account_id=?",
])
def test_coverage_changes_invalidate_catalog_and_proof_without_revision_change(covered, sql):
    source = HistoryAnalyticsSource(covered.history)
    before = source.analytics_snapshot(ACCOUNT)
    other = source.analytics_snapshot(OTHER)
    # Simulate restore publication at the same revision without changing the source token separately.
    with covered.database.transaction() as db:
        db.execute(sql, (ACCOUNT,))
        finish_canonical_change_record(db, restored=True)
    after = source.analytics_snapshot(ACCOUNT)
    assert before.identity.revision == after.identity.revision
    assert before.identity != after.identity
    assert source.verify_identity_proof(ACCOUNT, before.identity, before.identity_proof) is False
    assert after.identity == canonical_identity(source.account_read_model(ACCOUNT))
    assert after.conversation(CHATS[0]) == source.account_read_model(ACCOUNT).conversations[CHATS[0]]
    with pytest.raises(CanonicalRevisionChanged):
        before.conversation(CHATS[0])
    assert source.analytics_snapshot(OTHER).identity == other.identity


def test_coverage_rollback_preserves_a_verified_catalog(covered):
    source = HistoryAnalyticsSource(covered.history)
    before = source.analytics_snapshot(ACCOUNT)
    with covered.database.read() as db:
        db.execute("BEGIN")
        db.execute("UPDATE coverage_members SET history_started_at=NULL")
        supplied = HistoryAnalyticsSource(covered.history, connection=db)
        assert supplied.analytics_snapshot(ACCOUNT).identity != before.identity
        db.rollback()
    assert source.analytics_snapshot(ACCOUNT).identity == before.identity
    assert source.verify_identity_proof(ACCOUNT, before.identity, before.identity_proof) is True


def test_concurrent_coverage_change_refuses_the_pinned_scope(covered):
    budget = QuestionBudget(QuestionLimits(wall_clock_ms=30_000))
    with covered.database.read() as db:
        scope = CanonicalQuestionScope(db, ACCOUNT, budget)
        with covered.database.transaction() as changed:
            changed.execute("UPDATE coverage_members SET history_started_at=NULL")
        with pytest.raises(ProjectionUnavailable):
            list(scope.conversations(question(), budget))


def test_catchup_current_does_not_extend_historical_completeness(covered):
    source = HistoryAnalyticsSource(covered.history)
    before = source.analytics_snapshot(ACCOUNT)
    with covered.database.transaction() as db:
        db.execute("""INSERT INTO message_catchup(creator_account_id,gap_open,observing,last_closed_at)
            VALUES (?,0,1,?) ON CONFLICT(creator_account_id) DO UPDATE SET
            gap_open=0,observing=1,last_closed_at=excluded.last_closed_at""", (ACCOUNT, NOW.isoformat()))
    assert source.analytics_snapshot(ACCOUNT).identity == before.identity
    assert {item.coverage for item in facts(covered, question(cutoff=NOW+timedelta(seconds=1)))} == {"partial"}


def test_pre_upgrade_catalog_keeps_its_original_cutoff(tmp_path):
    from app.analytics.query_publication import reading
    from tests.test_canonical_migration_lineages import ACCOUNT as account, _historical_database

    database, _ = _historical_database(tmp_path, "main")
    with database.transaction() as db:
        seed_coverage(db, account, ["chat"], NOW)
        progress = reading(db, account)
        assert not progress.complete and progress.confirmed_through is None
        evidence = AcquisitionCoverage(db, account).conversation("chat")
        assert question_coverage(evidence, question(), progress.confirmed_through) == "complete"
        assert question_coverage(evidence, question(cutoff=NOW + timedelta(seconds=1)),
                                 progress.confirmed_through) == "partial"


def test_only_completed_catchup_with_omission_evidence_extends_question_cutoff(tmp_path, monkeypatch):
    from tests.test_catchup_ledger import ACCOUNT_ID, _make_rig, advance, canary, finish, grant

    r = _make_rig(tmp_path, monkeypatch, NOW)
    with r.h.database.transaction() as db:
        db.execute("UPDATE coverage_generations SET as_of=?", ((NOW - timedelta(hours=2)).isoformat(),))
        db.execute("UPDATE account_messages SET sent_at=?", ((NOW - timedelta(hours=1)).isoformat(),))
    revision = r.h.account_revision(ACCOUNT_ID)

    def answer(cutoff=NOW):
        budget = QuestionBudget(QuestionLimits())
        with r.h.database.read() as db:
            scope = CanonicalQuestionScope(db, ACCOUNT_ID, budget)
            return no_later_creator_reply(scope, question(cutoff=cutoff), None, budget).coverage.history

    check = canary(r)  # closes the first gap without evidence about omitted chats
    assert answer() == "partial"
    finish(r, check, heads=[{"chat_id": "chat-1", "head_message_id": "missing"}])
    assert answer() == "partial"
    advance(r, 601)
    check = grant(r, include_owed_chats=True)
    assert check["kind"] == "catch_up" and answer() == "partial"
    finish(r, check, omitted_chat_count=0)
    through = r.clock.now - timedelta(minutes=2)
    assert answer(through) == "complete"
    assert answer(through + timedelta(microseconds=1)) == "partial"
    assert r.h.account_revision(ACCOUNT_ID) == revision


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.parametrize("ready", ["indexed"], indirect=True)
def test_activity_cursor_rejects_lost_proof_on_the_same_publication(ready):
    from app.analytics.query_cursor import StaleQuestionCursor
    from tests.activity_question_fixture import seed_activity_inbox
    from tests.test_analytics_evidence import policy
    from tests.test_analytics_query_endpoints import SOURCE_NOW

    account = "activity-coverage"
    through = SOURCE_NOW - timedelta(days=1)
    plan = QuestionPlan(question="participant_activity_decline.v1", timezone="UTC",
        start=through-timedelta(days=14), end=through, cutoff=through, page_size=1)
    with ready.stored.database.transaction() as db:
        seed_activity_inbox(db, account, through)
        db.execute("UPDATE coverage_generations SET as_of=? WHERE creator_account_id=?",
                   ((through-timedelta(hours=1)).isoformat(), account))
    ready.pipeline.project_account(account)
    with ready.stored.database.transaction() as db:
        db.execute("INSERT INTO message_catchup(creator_account_id,confirmed_through) VALUES (?,?)",
                   (account, through.isoformat()))
    first = ready.resources.execute(policy(account), plan)
    assert first.next_cursor and first.page.total_matching_conversations == 2
    continuation = plan.model_copy(update={"cursor": first.next_cursor})
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE message_catchup SET confirmed_through=? WHERE creator_account_id=?",
                   (SOURCE_NOW.isoformat(), account))
    second = ready.resources.execute(policy(account), continuation)
    assert second.question.snapshot == first.question.snapshot
    assert (len(second.page.rows), second.page.total_matching_conversations) == (1, 2)
    with ready.stored.database.transaction() as db:
        db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,
            text,sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,updated_at)
            VALUES (?,'late-note','meadow','meadow','Fictional',?,'inbound','synthetic',1,21,?)""",
            (account, SOURCE_NOW.isoformat(), SOURCE_NOW.isoformat()))
    with pytest.raises(StaleQuestionCursor):
        ready.resources.execute(policy(account), continuation)
    refreshed = ready.resources.execute(policy(account), plan)
    assert refreshed.question.snapshot == first.question.snapshot
    assert refreshed.page.total_matching_conversations == 0


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.parametrize("ready", ["indexed"], indirect=True)
def test_published_proof_follows_only_an_unchanged_source(ready):
    from tests.test_analytics_evidence import policy
    from tests.test_analytics_query_endpoints import SOURCE_NOW, _append_reply, plan

    earlier = SOURCE_NOW - timedelta(hours=2)
    recorded = SOURCE_NOW - timedelta(minutes=30)
    with ready.stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, CHATS, earlier, state="partial")
        db.execute("INSERT INTO message_catchup(creator_account_id,confirmed_through) VALUES (?,?)",
                   (ACCOUNT, recorded.isoformat()))
    ready.pipeline.project_account(ACCOUNT)

    def answer(through, **filters):
        return ready.resources.execute(policy(), plan(
            end=through.isoformat(), cutoff=through.isoformat(), filters=filters))

    first = answer(SOURCE_NOW)
    assert first.page.coverage.history == "partial"
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE message_catchup SET confirmed_through=? WHERE creator_account_id=?",
                   (SOURCE_NOW.astimezone(timezone(timedelta(hours=-3))).isoformat(), ACCOUNT))
    assert not ready.pipeline.project_account(ACCOUNT).changed
    current = answer(SOURCE_NOW)
    assert current.question.snapshot == first.question.snapshot
    assert current.page.coverage.history == "complete"
    assert [row.coverage for row in current.page.rows] == ["complete", "complete"]
    with ready.stored.database.transaction() as db:
        _append_reply(db)
    for filters in ({}, {"conversation_ref": conversation_ref(ACCOUNT, CHATS[0])}):
        behind = answer(SOURCE_NOW, **filters)
        assert behind.question.snapshot.source_revision == first.question.snapshot.source_revision
        assert behind.page.coverage.history == "partial"
        assert {row.coverage for row in behind.page.rows} == {"partial"}
        assert answer(recorded, **filters).page.coverage.history == "complete"


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.parametrize("ready", ["indexed", "scan"], indirect=True)
def test_unread_chat_outside_window_affects_account_but_not_other_chats(ready):
    from tests.test_analytics_evidence import policy
    from tests.test_analytics_query_endpoints import SOURCE_NOW, plan

    def answer(**filters):
        return ready.resources.execute(policy(), plan(cutoff=SOURCE_NOW.isoformat(), filters=filters)).page

    def publish():
        ready.pipeline.project_account(ACCOUNT)
        with ready.stores.database.read() as db:
            return dict(db.execute("SELECT chat_key,row_id FROM analysis_metrics WHERE valid_to IS NULL"))

    with ready.stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, CHATS, SOURCE_NOW)
    original = publish()
    assert answer().coverage.history == "complete"
    with ready.stored.database.transaction() as db:
        db.execute("""INSERT INTO account_chats(creator_account_id,chat_id,record_kind,platform_user_id,
            content_hash,winning_stream_epoch,winning_source_seq,is_deleted,updated_at)
            VALUES (?,'late','full','other','synthetic',1,1,0,?)""", (ACCOUNT, SOURCE_NOW.isoformat()))
        db.execute("""INSERT INTO account_messages(creator_account_id,message_id,chat_id,sender_platform_user_id,
            text,sent_at,direction,content_hash,winning_stream_epoch,winning_source_seq,updated_at)
            VALUES (?,'late-note','late','other','Earlier note',?,'inbound','synthetic',1,2,?)""",
            (ACCOUNT, (SOURCE_NOW-timedelta(days=2)).isoformat(), SOURCE_NOW.isoformat()))
        db.execute("""INSERT INTO coverage_members(creator_account_id,generation_id,conversation_id,unread_reason)
            VALUES (?,'synthetic-coverage','late','refused')""", (ACCOUNT,))
    extended = publish()
    assert extended.keys() - original.keys() == {"late"}
    assert original.items() <= extended.items()
    page = answer()
    assert page.coverage.history == "partial"
    assert [row.coverage for row in page.rows] == ["complete", "complete"]
    assert answer(conversation_ref=conversation_ref(ACCOUNT, CHATS[0])).coverage.history == "complete"
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE coverage_members SET unread_reason='gone' WHERE conversation_id='late'")
    assert publish() == extended
    assert answer().coverage.history == "complete"
    gone = ready.resources.execute(policy(), plan(start=(SOURCE_NOW-timedelta(days=3)).isoformat(),
        cutoff=SOURCE_NOW.isoformat(), filters={"conversation_ref": conversation_ref(ACCOUNT, "late")}))
    assert gone.page.coverage.history == "partial"


@pytest.mark.parametrize("stored", ["sqlite"], indirect=True)
@pytest.mark.parametrize("ready", ["indexed"], indirect=True)
def test_upgrade_verifies_the_old_partial_index_then_repairs_only_one_chat(ready, monkeypatch):
    from app.analytics.sqlite_projection_store import recompute_generation
    from tests.test_analytics_evidence import policy
    from tests.test_analytics_query_endpoints import SOURCE_NOW, plan

    def answer():
        return ready.resources.execute(policy(), plan(cutoff=SOURCE_NOW.isoformat()))

    def verify(result):
        generation = result.question.snapshot.generation_id
        with ready.stores.database.read() as db:
            recompute_generation(db, generation)
            recompute_generation(db, generation, materialize_projection=False)
            return dict(db.execute("SELECT chat_key,row_id FROM analysis_metrics WHERE valid_to IS NULL"))

    with ready.stored.database.transaction() as db:
        seed_coverage(db, ACCOUNT, CHATS, SOURCE_NOW, state="partial")
        db.execute("UPDATE coverage_members SET head_reconciled_through=NULL WHERE conversation_id=?", (CHATS[1],))
    stage = ready.pipeline.projections.stage_built_artifact

    def previous_version(artifact, **kwargs):
        kwargs.pop("reading")
        return stage(artifact, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ready.pipeline.projections, "stage_built_artifact", previous_version)
        ready.pipeline.publish_candidate(ready.pipeline.build_candidate(ACCOUNT, full_rebuild=True))
    before = answer()
    assert before.page.coverage.history == "partial"
    original = verify(before)
    with ready.stored.database.transaction() as db:
        db.execute("UPDATE coverage_members SET head_reconciled_through=? WHERE conversation_id=?",
                   (SOURCE_NOW.isoformat(), CHATS[1]))
    assert answer().page.coverage.history == "partial"
    ready.pipeline.project_account(ACCOUNT)
    after = answer()
    assert after.page.coverage.history == "complete"
    repaired = verify(after)
    assert {key for key in original if repaired[key] != original[key]} == {CHATS[1]}


def test_missing_coverage_tracking_refuses_prepared_questions(covered):
    source = HistoryAnalyticsSource(covered.history)
    source.prepare_question_identity(ACCOUNT)
    with covered.database.transaction() as db:
        db.execute("DROP TRIGGER analytics_source_token_coverage_members_update")
    with pytest.raises(ProjectionUnavailable):
        source.prepare_question_identity(ACCOUNT)


@pytest.mark.asyncio
async def test_accepted_acquisition_reaches_scheduled_production_questions(tmp_path):
    from uuid import uuid4
    from app.analytics.factory import create_analytics_stores
    from app.analytics.pipeline import AnalyticsPipeline
    from app.analytics.query_runtime import QuestionResources
    from app.analytics.scheduling import InProcessProjectionScheduler
    from app.persistence.factory import create_canonical_repositories
    from tests.test_analytics_evidence import policy
    from tests.test_history_v2 import (
        ACCOUNT_ID, authorize_history, commit_base_snapshot, delta, raw_message,
    )

    at = datetime.now(timezone.utc) + timedelta(days=1)
    stored = create_canonical_repositories("sqlite", canonical_path=tmp_path/"canonical.sqlite3")
    key, _ = commit_base_snapshot(stored.history,
        messages=[raw_message("acquired", sent_at=(at-timedelta(hours=1)).isoformat())])
    authorize_history(stored.history)
    generation = str(uuid4())
    events = [
        dict(type="generation.started", as_of=at.isoformat(), authorization_revision="consent-1"),
        dict(type="inventory.member", conversation_id="chat-1"),
        dict(type="inventory.ended", observed_at=at.isoformat()),
        dict(type="conversation.history_started", conversation_id="chat-1",
             earliest_observed_at=(at-timedelta(hours=1)).isoformat(), observed_at=at.isoformat()),
        dict(type="conversation.head_reconciled", conversation_id="chat-1", reconciled_through=at.isoformat()),
        dict(type="generation.closed", closed_at=at.isoformat()),
    ]
    for index, event in enumerate(events, 1):
        result = stored.history.commit_delta(key, delta(index,
            dict(type="coverage.observed", evidence={**event, "generation_id": generation})))
        assert result.status == "accepted"
    source = HistoryAnalyticsSource(stored.history)
    stores = create_analytics_stores("sqlite", projections_path=tmp_path/"analytics.sqlite3",
        activation=stored.projection_activation, canonical_identity_reader=source.read_identity,
        retention_clock=lambda: at)
    pipeline = AnalyticsPipeline(source, projections=stores.projections, clock=lambda: at)
    scheduler = InProcessProjectionScheduler(pipeline)
    resources = QuestionResources(source, pipeline, clock=lambda: at)
    try:
        await scheduler.schedule(ACCOUNT_ID, stored.history.account_revision(ACCOUNT_ID)[0])
        assert (await scheduler.wait(ACCOUNT_ID)).availability.value == "available"
        source.prepare_question_identity(ACCOUNT_ID)
        result = resources.execute(policy(ACCOUNT_ID), QuestionPlan(question="no_later_creator_reply.v1",
            timezone="UTC", start=at-timedelta(days=1), end=at, cutoff=at))
        assert result.page.coverage.history == "complete"
        assert result.page.undetermined_conversation_count == 1 and not result.page.rows
    finally:
        resources.close()
        await scheduler.close()
        stores.projections.close_retention_scheduler()
