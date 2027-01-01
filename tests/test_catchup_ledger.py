"""Gap proofs, source fences and channel continuity use a simulated clock."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytestmark = [pytest.mark.ci_tier('integration')]

from app.persistence.catchup import CatchupLedger
from app.persistence.factory import create_canonical_repositories
from app.persistence.history import InvariantViolation
from app.protocol import AGENT_TO_BRAIN_ADAPTER
from app.transport.manager import bridge_freshness
from test_history_v2 import (
    ACCOUNT_ID, INSTALLATION_ID, STREAM_ID, authorize_history, begin, chat, chunk,
    commit, commit_base_snapshot, delta, identity, message, raw_message,
)
from tests.kept_connections import connections_kept


START = datetime(2026, 9, 29, tzinfo=timezone.utc)
WORKER = str(uuid4())


def report(at, seq=1, **changes):
    value = dict(
        worker_instance_id=WORKER, report_seq=seq, observing=True, reason="ok",
        tabs=dict(armed=1, frozen=0, discarded=0), page_socket_open=True,
        drops_since_last=dict(expired=0, rejected=0),
        requests_since_last=dict(canary_list=0, catchup_list=0, catchup_messages=0,
                                 history_list=0, history_messages=0, identity=0, retries=0),
        utc_day=at.date().isoformat(), automatic_pages_today=0,
    )
    value.update(changes)
    return value


def request(**changes):
    value = dict(request_id=str(uuid4()), worker_instance_id=WORKER, trigger="alarm",
                 config_revision="config-history-1", head_evidence="full", active_check_id=None)
    value.update(changes)
    return value


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return _make_rig(tmp_path, monkeypatch, START)


def _make_rig(tmp_path, monkeypatch, start):
    repos = create_canonical_repositories(
        "sqlite", canonical_path=tmp_path / "canonical.db", projection_path=tmp_path / "projection.db",
    )
    h = repos.history
    clock = SimpleNamespace(now=start)
    monkeypatch.setattr("app.persistence.history.utc_now", lambda: clock.now)
    monkeypatch.setattr("app.transport.manager.utc_now", lambda: clock.now)
    key, _ = commit_base_snapshot(h)
    authorize_history(h)
    generation = str(uuid4())
    with h.database.transaction() as c:
        c.execute("INSERT INTO coverage_generations VALUES (?,?,?,?,'complete',?,?,NULL)",
                  (ACCOUNT_ID, generation, "consent-1", start.isoformat(), start.isoformat(), start.isoformat()))
        c.execute("UPDATE account_coverage_heads SET active_generation_id=?,last_complete_generation_id=? WHERE creator_account_id=?",
                  (generation, generation, ACCOUNT_ID))
        c.execute("""INSERT INTO coverage_members(creator_account_id,generation_id,conversation_id,
                     history_started_at,head_reconciled_through) VALUES (?,?,'chat-1',?,?)""",
                  (ACCOUNT_ID, generation, start.isoformat(), start.isoformat()))
    ledger = h.catchup
    ledger.admit(ACCOUNT_ID, installation=str(INSTALLATION_ID), stream=str(STREAM_ID),
                 supported=True, now=clock.now)
    ledger.report(ACCOUNT_ID, report(clock.now), now=clock.now)
    return SimpleNamespace(h=h, l=ledger, key=key, clock=clock, repos=repos)


@pytest.fixture
def install_diagnostics(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools" / "e2e-capture" / "helpers"))
    from catchup_diagnostics import install_catchup_diagnostics
    return install_catchup_diagnostics


@pytest.fixture
def observed(monkeypatch, install_diagnostics):
    """The lines the browser harness prints about checks and gaps."""
    for name in ("_trigger", "begin", "apply_evidence"):
        monkeypatch.setattr(CatchupLedger, name, getattr(CatchupLedger, name))
    lines = []
    install_diagnostics(CatchupLedger, emit=lines.append)
    return lambda: [json.loads(line.removeprefix("e2e-catchup: ")) for line in lines]


def state(r):
    return r.l.state(ACCOUNT_ID, now=r.clock.now)


def test_no_agent_admission_does_not_claim_extension_version_is_outdated(rig):
    with rig.h.database.transaction() as connection:
        connection.execute("DELETE FROM message_catchup WHERE creator_account_id=?", (ACCOUNT_ID,))
    assert state(rig)["reason"] == "extension_offline"


@pytest.mark.parametrize("desired", [None, "not_started", "revoked"])
def test_history_off_does_not_request_a_terms_review_or_allow_a_check(rig, desired):
    with rig.h.database.transaction() as c:
        if desired is None:
            c.execute("DELETE FROM history_settings WHERE creator_account_id=?", (ACCOUNT_ID,))
        else:
            c.execute("UPDATE history_settings SET desired_state=?,consent_revision=NULL WHERE creator_account_id=?",
                      (desired, ACCOUNT_ID))
    value = state(rig)
    assert (value["status"], value["reason"]) == ("paused", "history_off")
    result = rig.l.begin(ACCOUNT_ID, request(), now=START)
    assert (result["result"], result["reason"]) == ("deferred", "not_runnable")
    assert bridge_freshness(value, SimpleNamespace(capabilities={"state.catchup_freshness.v2"})) == value
    legacy = bridge_freshness(value, SimpleNamespace(capabilities=set()))
    assert (legacy["status"], legacy["reason"]) == ("behind", "check_incomplete")


def test_expired_capture_reason_does_not_override_current_settings(rig):
    rig.l.report(ACCOUNT_ID, report(START, seq=2, observing=False, reason="consent_needed"), now=START)
    assert state(rig)["reason"] == "consent_needed"
    rig.clock.now += timedelta(seconds=91)
    rig.l.heartbeat(ACCOUNT_ID, now=rig.clock.now)
    assert state(rig)["reason"] == "not_observing"


def row(r, observer=None):
    with r.h.database.read() if observer is None else nullcontext(observer) as c:
        return dict(c.execute("SELECT * FROM message_catchup WHERE creator_account_id=?", (ACCOUNT_ID,)).fetchone())


def grant(r, **changes):
    result = r.l.begin(ACCOUNT_ID, request(**changes), now=r.clock.now)
    assert result["result"] == "granted"
    return result


def evidence(r, check, evidence_type, **fields):
    seq = r.h.checkpoint(r.key) + 1
    payload = delta(seq, {"type": "coverage.observed", "evidence": {
        "type": evidence_type, "generation_id": check["check_id"], **fields,
    }})
    return r.h.commit_delta(r.key, payload)


def finish(r, check, *, heads=None, final=None, scanned=1, **inventory):
    if check["kind"] == "catch_up":
        evidence(r, check, "check.inventory_closed", strategy="timestamp", scanned=scanned, changed=0, movers=0, **inventory)
    fields = dict(kind=check["kind"], final_source_seq=r.h.checkpoint(r.key) if final is None else final,
                  pages_read=1, counts=dict(list=1, messages=0, probes=0))
    if heads is not None:
        fields["heads"] = heads
    return evidence(r, check, "check.completed", **fields)


def current(r):
    check = grant(r)
    finish(r, check)
    assert state(r)["status"] == "current"
    return check


def advance(r, seconds, seq=2):
    r.clock.now += timedelta(seconds=seconds)
    r.l.heartbeat(ACCOUNT_ID, now=r.clock.now)
    r.l.report(ACCOUNT_ID, report(r.clock.now, seq), now=r.clock.now)


def canary(r):
    current(r)
    with r.h.database.transaction() as c:
        c.execute("UPDATE message_catchup SET next_canary_at=?", (r.clock.now.isoformat(),))
    check = grant(r)
    assert check["kind"] == "canary"
    return check


def test_admission_never_closes_seeded_gap(rig):
    r = rig
    assert row(r)["uncertain_since"] == START.isoformat()
    assert state(r)["status"] == "behind"
    r.l.admit(ACCOUNT_ID, installation=str(INSTALLATION_ID), stream=str(STREAM_ID), supported=True, now=START)
    assert state(r)["status"] == "behind"
    current(r)


def head_evidence(r, through, **fields):
    generation = r.h.coverage(ACCOUNT_ID)["generation_id"]
    return evidence(r, {"check_id": generation}, "conversation.head_reconciled",
                    conversation_id="chat-1", reconciled_through=through, **fields)


def test_withdrawal_survives_restart_and_a_completed_check_only_proves_the_other_chats(rig):
    r = rig
    current(r)
    head_evidence(r, None)
    assert (state(r)["status"], state(r)["reason"]) == ("behind", "check_incomplete")
    assert r.h.coverage(ACCOUNT_ID, status_only=True)["status"] == "partial"
    r.l.restart(now=START)
    r.clock.now = START + timedelta(hours=1)
    r.l.admit(ACCOUNT_ID, installation=str(INSTALLATION_ID), stream=str(STREAM_ID), supported=True, now=r.clock.now)
    r.l.report(ACCOUNT_ID, report(r.clock.now, 2), now=r.clock.now)
    assert r.l.begin(ACCOUNT_ID, request(include_owed_chats=True, coverage_generation_id=str(uuid4())),
                     now=r.clock.now)["reason"] == "history_incomplete"
    check = grant(r, include_owed_chats=True, coverage_generation_id=r.h.coverage(ACCOUNT_ID)["generation_id"])
    assert check["owed_chats"] == [{"conversation_id": "chat-1", "platform_user_id": "fan-chat-1"}]
    revision = r.h.account_revision(ACCOUNT_ID)
    finish(r, check, scanned=0, omitted_chat_count=0)
    assert r.h.account_revision(ACCOUNT_ID) == revision
    assert state(r)["proven_until"] == (r.clock.now - timedelta(minutes=2)).isoformat()
    assert state(r)["reason"] == "check_incomplete"
    head_evidence(r, None, unread_reason="refused")
    refused = state(r)
    assert (refused["status"], refused["reason"], refused["unreadable_chats"]) == ("current", "chats_unreadable", 1)
    assert r.h.coverage(ACCOUNT_ID)["phase"] == "complete" and r.h.coverage(ACCOUNT_ID)["status"] == "partial"
    head_evidence(r, None, unread_reason="gone")
    assert state(r)["reason"] is None and state(r)["unreadable_chats"] == 0
    assert r.h.coverage(ACCOUNT_ID)["status"] == "complete" and r.h.coverage(ACCOUNT_ID)["discovered_conversations"] == 0
    assert r.h.conversation_coverage(ACCOUNT_ID, "chat-1")["status"] == "partial"
    head_evidence(r, r.clock.now.isoformat())
    assert r.h.coverage(ACCOUNT_ID)["complete_conversations"] == 1
    assert r.h.conversation_coverage(ACCOUNT_ID, "chat-1")["status"] == "complete"
    assert state(r)["status"] == "current" and state(r)["reason"] is None


@pytest.mark.parametrize("legacy,blind", [(False, False), (False, True), (True, False)])
def test_catchup_proof_is_bounded_by_the_grant_and_requires_omission_evidence(rig, legacy, blind):
    r = rig
    earlier = START - timedelta(hours=2)
    with r.h.database.transaction() as c:
        c.execute("UPDATE coverage_generations SET as_of=?", (earlier.isoformat(),))
    if blind:
        r.l.report(ACCOUNT_ID, report(START, 2, observing=False, reason="hook_not_armed"), now=START)
    check = grant(r, include_owed_chats=not legacy)
    assert ("owed_chats" in check) is not legacy
    assert check["uncertain_since"] == earlier.isoformat()
    assert state(r)["proven_until"] == earlier.isoformat()
    r.clock.now += timedelta(seconds=40)
    finish(r, check, **({} if legacy else {"omitted_chat_count": 0}))
    expected = earlier if legacy else START - timedelta(minutes=2)
    assert state(r)["proven_until"] == expected.isoformat()
    assert bool(row(r)["gap_open"]) is blind
    advance(r, 601, seq=3)
    assert grant(r, include_owed_chats=True)["uncertain_since"] == expected.isoformat()
    evidence(r, {"check_id": str(uuid4())}, "generation.started", as_of=START.isoformat(),
             authorization_revision="consent-1")
    assert row(r)["active_check_id"] is None and row(r)["confirmed_through"] is None
    assert state(r)["proven_until"] is None


def test_omitted_chat_must_have_its_own_reconciled_source_fence(rig):
    r = rig
    advance(r, 601)
    check = grant(r, include_owed_chats=True)
    with pytest.raises(InvariantViolation, match="lacks reconciled inventory"):
        finish(r, check, scanned=0, omitted_chat_count=1)
    assert state(r)["proven_until"] == START.isoformat()
    evidence(r, check, "check.chat_reconciled", chat_id="chat-1", target_head={}, reached="boundary",
             final_source_seq=r.h.checkpoint(r.key))
    finish(r, check, scanned=0, omitted_chat_count=1)
    assert state(r)["proven_until"] == (r.clock.now - timedelta(minutes=2)).isoformat()


def test_omitted_chat_repaired_during_a_check_still_counts_in_the_inventory(rig):
    r = rig
    advance(r, 3600)
    check = grant(r, include_owed_chats=True)
    head_evidence(r, None)
    head_evidence(r, r.clock.now.isoformat())
    finish(r, check, scanned=0, omitted_chat_count=1, omitted_deferred_count=1)
    assert state(r)["status"] == "current"
    assert state(r)["proven_until"] == (r.clock.now - timedelta(minutes=2)).isoformat()


@pytest.mark.parametrize("target", ["stored", "missing", "expired", "tombstone", "deleted"])
def test_named_target_must_be_accounted_for_before_advancing_proof(rig, target):
    from app.persistence.retention import CreatorVaultRetention

    r = rig
    advance(r, 3600)
    check = grant(r, include_owed_chats=True)
    sent = START - timedelta(days=91) if target == "expired" else START
    if target in {"stored", "deleted"}:
        r.h.commit_delta(r.key, delta(1, {"type": "message.upsert",
                                         "message": raw_message("target", sent_at=sent.isoformat())}))
    if target == "deleted":
        CreatorVaultRetention(r.h.database, clock=lambda: r.clock.now).delete_message(ACCOUNT_ID, "target")
    if target == "tombstone":
        r.h.commit_delta(r.key, delta(1, {"type": "message.delete", "message_id": "target", "chat_id": "chat-1"}))
    evidence(r, check, "check.chat_reconciled", chat_id="chat-1",
             target_head={"message_id": "target", "sent_at": sent.isoformat()},
             reached="history_start", final_source_seq=r.h.checkpoint(r.key))
    evidence(r, check, "check.inventory_closed", strategy="timestamp", scanned=1, changed=1,
             movers=0, omitted_chat_count=0)
    completed = evidence(r, check, "check.completed", kind="catch_up", pages_read=2,
                         counts=dict(list=1, messages=1, probes=0), final_source_seq=r.h.checkpoint(r.key))
    assert completed.status == "accepted"
    if target == "missing":
        assert state(r)["proven_until"] == START.isoformat()
        assert state(r)["status"] == "behind" and state(r)["check_id"] is None
        assert r.l.begin(ACCOUNT_ID, request(), now=r.clock.now)["reason"] == "grant_interval"
        for seq in range(3, 13):
            advance(r, 60, seq)
        retry = grant(r, include_owed_chats=True)
        assert retry["kind"] == "catch_up" and retry["uncertain_since"] == START.isoformat()
        r.h.commit_delta(r.key, delta(r.h.checkpoint(r.key) + 1, {
            "type": "message.upsert", "message": raw_message("target", sent_at=sent.isoformat())}))
        finish(r, retry, omitted_chat_count=0)
    assert state(r)["status"] == "current"
    assert state(r)["proven_until"] == (r.clock.now - timedelta(minutes=2)).isoformat()


@pytest.mark.parametrize("scanned", [0, 1])
def test_a_chat_read_after_the_grant_does_not_change_its_expected_inventory(rig, scanned):
    r = rig
    advance(r, 601)
    check = grant(r, include_owed_chats=True)
    generation = {"check_id": r.h.coverage(ACCOUNT_ID)["generation_id"]}
    assert r.h.commit_delta(r.key, delta(1, {"type": "chat.upsert", "chat": chat("later")})).status == "accepted"
    evidence(r, generation, "conversation.history_started", conversation_id="later",
             observed_at=r.clock.now.isoformat(), earliest_observed_at=None)
    evidence(r, generation, "conversation.head_reconciled", conversation_id="later", reconciled_through=r.clock.now.isoformat())
    assert r.h.coverage(ACCOUNT_ID)["complete_conversations"] == 2
    finish(r, check, scanned=scanned, omitted_chat_count=0)
    expected = r.clock.now - timedelta(minutes=2) if scanned else START
    assert state(r)["proven_until"] == expected.isoformat()


def test_unusable_list_with_no_gap_stays_behind_until_a_completed_check(rig):
    r = rig
    check = canary(r)
    evidence(r, check, "check.abandoned", reason="cursor_invalid")
    assert state(r)["reason"] == "check_incomplete"
    assert r.l.begin(ACCOUNT_ID, request(), now=START)["result"] == "not_needed"


def test_a_refused_record_ends_up_to_date_at_once_without_another_reading(rig):
    r = rig
    current(r)
    before = row(r)
    r.l.record_refused(ACCOUNT_ID, now=r.clock.now)
    value = state(r)
    assert (value["status"], value["reason"]) == ("behind", "check_incomplete")
    assert {name: value for name, value in row(r).items() if before[name] != value} == {"incomplete": 1}
    assert r.l.begin(ACCOUNT_ID, request(), now=r.clock.now)["result"] == "not_needed"
    advance(r, 3600)
    current(r)


@pytest.mark.parametrize("hours,opted_in,kind", [(23, True, "canary"), (24, True, "catch_up"), (24, False, "canary")])
def test_due_hourly_check_becomes_a_daily_catchup_for_capable_agents(rig, hours, opted_in, kind):
    r = rig
    current(r)
    with r.h.database.transaction() as c:
        c.execute("UPDATE message_catchup SET last_closed_at=?,next_canary_at=?",
                  ((START - timedelta(hours=hours)).isoformat(), START.isoformat()))
    check = grant(r, include_owed_chats=opted_in)
    assert check["kind"] == kind and state(r)["status"] == "current"
    finish(r, check, omitted_chat_count=0)
    assert state(r)["status"] == "current"
    assert (row(r)["confirmed_through"] is not None) == (kind == "catch_up")


@pytest.mark.parametrize("trigger,cause", [
    ("worker", "worker_replaced"), ("not_observing", "not_observing"), ("drops", "capture_dropped"),
    ("restart", "program_restarted"), ("account", "authorization_changed"), ("authorization", "authorization_changed"),
    ("consent", "authorization_changed"), ("stale", "heartbeat_lost"), ("lost", "heartbeat_lost"), ("unreported", "report_expired"),
])
def test_every_trigger_preserves_boundary(rig, observed, trigger, cause):
    r = rig
    current(r)
    r.clock.now += timedelta(seconds=20)
    expected = START
    if trigger == "worker":
        r.l.report(ACCOUNT_ID, report(r.clock.now, worker_instance_id=str(uuid4())), now=r.clock.now)
    elif trigger == "not_observing":
        r.l.report(ACCOUNT_ID, report(r.clock.now, 2, observing=False, reason="hook_not_armed"), now=r.clock.now)
    elif trigger == "drops":
        r.l.report(ACCOUNT_ID, report(r.clock.now, 2, drops_since_last=dict(expired=1, rejected=0)), now=r.clock.now)
    elif trigger == "restart":
        r.l.restart(now=r.clock.now)
    elif trigger in {"account", "authorization", "consent"}:
        expected = r.clock.now
        r.l.epoch_changed(ACCOUNT_ID, now=r.clock.now)
    elif trigger == "unreported":
        for seconds in (50, 91):
            r.clock.now = START + timedelta(seconds=seconds)
            r.l.heartbeat(ACCOUNT_ID, now=r.clock.now)
    else:
        if trigger == "lost":
            r.l.disconnect(ACCOUNT_ID, now=START)
        r.clock.now = START + timedelta(seconds=61)
        r.l.expire(now=r.clock.now)
    assert row(r)["gap_open"] == 1
    assert row(r)["uncertain_since"] == expected.isoformat()
    assert [(event["causes"], event["since"]) for event in observed() if event["event"] == "gap"] == [([cause], expected.isoformat())]


def test_a_replaced_worker_that_reports_drops_names_both_causes(rig, observed):
    r = rig
    current(r)
    r.clock.now += timedelta(seconds=20)
    r.l.report(ACCOUNT_ID, report(r.clock.now, worker_instance_id=str(uuid4()), drops_since_last=dict(expired=1, rejected=0)),
               now=r.clock.now)
    assert row(r)["gap_open"] == 1
    assert [event["causes"] for event in observed() if event["event"] == "gap"] == [["worker_replaced", "capture_dropped"]] * 2


@pytest.mark.parametrize("call", [
    lambda ledger: ledger._trigger(None, {}, None), lambda ledger: ledger.begin(None, None, now=None),
    lambda ledger: ledger.apply_evidence(None, None, None, None),
], ids=["trigger", "begin", "evidence"])
def test_a_failing_observation_changes_nothing_in_the_ledger(install_diagnostics, call):
    class Ledger:
        def _trigger(self, c, r, boundary):
            return "kept"

        def begin(self, account, value, *, now):
            return "kept"

        def apply_evidence(self, c, account, evidence, now):
            return "kept"

    lines = []
    install_diagnostics(Ledger, emit=lines.append)
    assert call(Ledger()) == "kept"
    assert lines == []


def test_heartbeat_lost_during_a_check_is_named_before_the_second_check(rig, observed):
    r = rig
    epoch = row(r)["gap_epoch"]
    first = grant(r)
    advance(r, r.l.policy.agent_lease_timeout_seconds + 1)
    finish(r, first)
    for seq in range(3, 13):
        advance(r, 60, seq)
    finish(r, grant(r))
    assert state(r)["status"] == "current"
    steps = [(event["event"], event["check"], event["epoch"], event.get("causes", event.get("gapOpen"))) for event in observed()]
    assert steps == [
        ("granted", 1, epoch, None), ("gap", 1, epoch + 1, ["heartbeat_lost"]), ("completed", 1, epoch + 1, True),
        ("granted", 2, epoch + 1, None), ("completed", 2, epoch + 1, False),
    ]


def test_epoch_during_check_stays_open_at_pending_boundary(rig):
    r = rig
    check = grant(r)
    r.clock.now += timedelta(seconds=10)
    r.l.epoch_changed(ACCOUNT_ID, now=r.clock.now)
    boundary = r.clock.now.isoformat()
    assert row(r)["gap_epoch"] == check["gap_epoch"] + 1
    finish(r, check)
    assert state(r)["status"] == "behind"
    assert row(r)["uncertain_since"] == boundary
    assert row(r)["last_closed_at"] == START.isoformat()


@pytest.mark.parametrize("reason", ["page_socket_closed", "hook_not_armed"])
def test_worker_handoff_uses_one_inventory_when_observation_resumes(rig, reason):
    r = rig
    current(r)
    advance(r, r.l.policy.catchup_grant_min_interval_minutes * 60 + 1)
    worker = str(uuid4())
    r.l.report(ACCOUNT_ID, report(r.clock.now, worker_instance_id=worker, observing=False,
                                  page_socket_open=False, reason=reason), now=r.clock.now)
    checks = []
    first = r.l.begin(ACCOUNT_ID, request(worker_instance_id=worker), now=r.clock.now)
    if first["result"] == "granted":
        checks.append(first)
        finish(r, first)
    assert state(r)["status"] == "behind"
    r.clock.now += timedelta(seconds=1)
    r.l.report(ACCOUNT_ID, report(r.clock.now, 2, worker_instance_id=worker), now=r.clock.now)
    if checks:
        r.clock.now += timedelta(minutes=r.l.policy.catchup_grant_min_interval_minutes)
        r.l.heartbeat(ACCOUNT_ID, now=r.clock.now)
        r.l.report(ACCOUNT_ID, report(r.clock.now, 3, worker_instance_id=worker), now=r.clock.now)
    checks.append(grant(r, worker_instance_id=worker))
    finish(r, checks[-1])
    assert state(r)["status"] == "current"
    assert [check["blind"] for check in checks] == [False]


def test_worker_handoff_still_allows_blind_recovery_after_observation_expires(rig):
    current(rig)
    advance(rig, rig.l.policy.catchup_grant_min_interval_minutes * 60 + 1)
    rig.clock.now += timedelta(seconds=rig.l.policy.capture_report_max_age_seconds + 1)
    rig.l.heartbeat(ACCOUNT_ID, now=rig.clock.now)
    rig.l.report(ACCOUNT_ID, report(rig.clock.now, 3, observing=False, reason="page_socket_closed"), now=rig.clock.now)
    check = grant(rig)
    assert check["blind"]
    finish(rig, check)
    assert state(rig)["status"] == "behind"


def test_blind_completion_never_closes_or_moves_boundary(rig):
    r = rig
    r.l.report(ACCOUNT_ID, report(START, 2, observing=False, reason="hook_not_armed"), now=START)
    before = row(r)["uncertain_since"]
    check = grant(r)
    assert check["blind"]
    finish(r, check)
    assert row(r)["gap_open"] == 1
    assert row(r)["uncertain_since"] == before
    assert row(r)["blind_catchup_done"] == 1
    assert r.l.begin(ACCOUNT_ID, request(), now=START)["result"] != "granted"
    r.l.report(ACCOUNT_ID, report(START, 3), now=START)
    assert row(r)["blind_catchup_done"] == 0


@pytest.mark.parametrize("reason", ["capture_off", "consent_needed", "paused", "account_mismatch", "storage_locked", "no_onlyfans_tab", "tab_frozen", "tab_discarded"])
def test_grant_requires_runnable_chain(rig, reason):
    rig.l.report(ACCOUNT_ID, report(START, 2, observing=False, reason=reason), now=START)
    result = rig.l.begin(ACCOUNT_ID, request(), now=START)
    assert result["result"] == "deferred" and result["reason"] == "not_runnable"
    assert state(rig)["status"] == "paused"


@pytest.mark.parametrize("condition,reason", [("offline", "not_runnable"), ("history", "history_incomplete"), ("config", "not_runnable"), ("active", "check_active"), ("cap", "daily_cap")])
def test_grant_preconditions(rig, condition, reason):
    r = rig
    req = request()
    if condition == "offline":
        r.clock.now += timedelta(seconds=61)
    elif condition == "history":
        with r.h.database.transaction() as c:
            c.execute("UPDATE account_coverage_heads SET last_complete_generation_id=NULL")
            c.execute("UPDATE coverage_generations SET state='partial',inventory_ended_at=NULL")
    elif condition == "config":
        req["config_revision"] = "not-applied"
    elif condition == "active":
        grant(r)
    else:
        r.l.report(ACCOUNT_ID, report(START, 2, automatic_pages_today=1000), now=START)
    result = r.l.begin(ACCOUNT_ID, req, now=r.clock.now)
    assert result["result"] == "deferred" and result["reason"] == reason


def test_ten_minute_rule_applies_only_to_new_grants(rig):
    r = rig
    check = grant(r)
    r.clock.now += timedelta(seconds=1)
    renewed = grant(r, trigger="renew", active_check_id=check["check_id"])
    assert renewed["check_id"] == check["check_id"] and renewed["resume"]
    assert renewed["lease_expires_at"] > check["lease_expires_at"]
    finish(r, check)
    r.l.epoch_changed(ACCOUNT_ID, now=r.clock.now)
    result = r.l.begin(ACCOUNT_ID, request(), now=r.clock.now)
    assert result["reason"] == "grant_interval"
    for seq in range(2, 12):
        advance(r, 60, seq)
    assert grant(r)["check_id"] != check["check_id"]


def test_late_renewal_retains_its_boundary_and_reconciled_chats_after_restart(rig):
    r = rig
    check = grant(r, include_owed_chats=True)
    evidence(r, check, "check.chat_reconciled", chat_id="chat-1", target_head={}, reached="boundary",
             final_source_seq=r.h.checkpoint(r.key))
    r.l.restart(now=START)
    r.clock.now += timedelta(hours=1)
    worker = str(uuid4())
    r.l.admit(ACCOUNT_ID, installation=str(INSTALLATION_ID), stream=str(STREAM_ID), supported=True, now=r.clock.now)
    r.l.report(ACCOUNT_ID, report(r.clock.now, worker_instance_id=worker), now=r.clock.now)
    assert state(r)["status"] == "behind"
    resumed = grant(r, include_owed_chats=True, active_check_id=check["check_id"], worker_instance_id=worker)
    assert resumed["resume"] and resumed["check_id"] == check["check_id"]
    assert resumed["granted_at"] == check["granted_at"] and resumed["uncertain_since"] == check["uncertain_since"]
    finish(r, resumed, scanned=0, omitted_chat_count=1)
    assert state(r)["status"] == "behind"
    assert row(r)["gap_open"] == 1


def test_cap_suspends_lease_and_resumes_next_day(rig):
    r = rig
    check = grant(r)
    r.l.report(ACCOUNT_ID, report(START, 2, automatic_pages_today=1000), now=START)
    result = r.l.begin(ACCOUNT_ID, request(trigger="renew", active_check_id=check["check_id"]), now=START)
    assert result["reason"] == "daily_cap"
    r.clock.now += timedelta(seconds=301)
    r.l.expire(now=r.clock.now)
    assert row(r)["active_check_id"] == check["check_id"]
    r.clock.now = START + timedelta(days=1, hours=3)
    r.l.heartbeat(ACCOUNT_ID, now=r.clock.now)
    r.l.report(ACCOUNT_ID, report(r.clock.now, 3), now=r.clock.now)
    renewed = grant(r, trigger="renew", active_check_id=check["check_id"])
    assert renewed["check_id"] == check["check_id"]
    assert renewed["page_budget"] == 200


def test_lease_expiry_keeps_progress_until_replaced(rig):
    r = rig
    check = grant(r)
    r.clock.now += timedelta(seconds=301)
    r.l.expire(now=r.clock.now)
    assert row(r)["active_check_id"] == check["check_id"] and row(r)["gap_open"]
    advance(r, 300)
    replacing = grant(r)["check_id"]
    assert replacing != check["check_id"]
    with r.h.database.read() as c:
        assert [row[0] for row in c.execute("SELECT check_id FROM message_checks")] == [replacing]


def test_report_retries_do_not_double_count_or_refresh_observation(rig):
    r = rig
    value = report(START, 2, automatic_pages_today=3)
    value["requests_since_last"]["catchup_list"] = 3
    assert r.l.report(ACCOUNT_ID, value, now=START) == {"acknowledged_seq": 2}
    r.clock.now += timedelta(seconds=20)
    r.l.report(ACCOUNT_ID, value, now=r.clock.now)
    assert row(r)["last_report_at"] == START.isoformat()
    counters = r.l.counters(now=START)
    assert counters["catchup_list"] == 3 and counters["automatic_pages"] == 3
    assert ACCOUNT_ID not in json.dumps(counters)


def test_a_report_repeated_after_one_of_another_browser_counts_once(rig):
    r, receipts = rig, []
    for day in range(3):
        r.clock.now = START + timedelta(days=day)
        browsers = [report(r.clock.now, worker_instance_id=str(uuid4()), automatic_pages_today=pages) for pages in (10, 1)]
        for value, pages in zip(browsers, (10, 1)):
            value["requests_since_last"]["catchup_list"] = pages
        for value in (*browsers, *browsers):
            r.l.report(ACCOUNT_ID, value, now=r.clock.now)
        if day:
            r.l.report(ACCOUNT_ID, late, now=r.clock.now)
        assert r.l.counters(now=r.clock.now)["automatic_pages"] == 11
        late = browsers[0]
        with r.h.database.read() as c:
            receipts.append((c.execute("SELECT COUNT(*) FROM capture_report_receipts").fetchone()[0],
                             c.execute("SELECT COUNT(*) FROM capture_daily_counters").fetchone()[0]))
    assert receipts == [(3, 1), (3, 2), (3, 2)], "the first report of a day clears the days before it"


def test_stale_report_opens_gap_at_last_observing_report(rig):
    r = rig
    current(r)
    r.clock.now += timedelta(seconds=91)
    r.l.heartbeat(ACCOUNT_ID, now=START + timedelta(seconds=50))
    r.l.heartbeat(ACCOUNT_ID, now=r.clock.now)
    assert row(r)["gap_open"]
    assert row(r)["uncertain_since"] == START.isoformat()


@pytest.mark.parametrize("head, mismatch", [
    ({"chat_id": "chat-1", "head_message_id": "message-1"}, False),
    ({"chat_id": "chat-1", "head_message_id": "missing"}, True),
    ({"chat_id": "chat-1", "head_sent_at": "2026-09-28T12:00:00Z"}, True),
    ({"chat_id": "chat-1", "head_message_id": "expired", "head_sent_at": "2026-06-28T12:00:00Z"}, False),
    ({"chat_id": "chat-1", "head_message_id": "missing", "head_sent_at": "2026-09-29T00:00:00Z"}, False),
])
def test_canary_head_evaluation(rig, head, mismatch):
    check = canary(rig)
    finish(rig, check, heads=[head])
    assert bool(row(rig)["gap_open"]) is mismatch
    assert row(rig)["next_canary_at"] == (START + timedelta(hours=1)).isoformat()


def insert(r, check_id=None, *, sent_at="2026-09-28T00:00:00Z"):
    seq = r.h.checkpoint(r.key) + 1
    fields = dict(identity(), event_id=str(uuid4()), source_seq=seq, acquisition_origin="signer",
                  change={"type": "message.upsert", "message": raw_message(str(uuid4()), sent_at=sent_at)})
    if check_id is not None:
        fields["check_id"] = check_id
    payload = message("ingest.delta", fields).payload
    return r.h.commit_delta(r.key, payload)


def test_canary_mismatch_by_insert(rig):
    check = canary(rig)
    assert insert(rig, check["check_id"]).status == "accepted"
    finish(rig, check, heads=[])
    assert state(rig)["status"] == "behind"


@pytest.mark.parametrize("attribution", ["absent", "unknown", "finished", "foreign", "newer"])
def test_concurrent_history_is_not_attributed(rig, attribution):
    r = rig
    prior = current(r)
    with r.h.database.transaction() as c:
        c.execute("UPDATE message_catchup SET next_canary_at=?", (START.isoformat(),))
    check = grant(r)
    identifier = {"absent": None, "unknown": str(uuid4()), "finished": prior["check_id"],
                  "foreign": str(uuid4()), "newer": check["check_id"]}[attribution]
    if attribution == "foreign":
        with r.h.database.transaction() as c:
            c.execute("INSERT INTO message_checks(check_id,creator_account_id,kind,epoch,granted_at,blind,lease_expires_at,state) VALUES (?,'other','canary',1,?,0,?,'active')",
                      (identifier, START.isoformat(), (START + timedelta(minutes=5)).isoformat()))
    sent = START.isoformat() if attribution == "newer" else "2026-09-28T00:00:00Z"
    assert insert(r, identifier, sent_at=sent).status == "accepted"
    finish(r, check, heads=[])
    assert state(r)["status"] == "current"


def test_completion_waits_for_final_source_sequence(rig):
    check = grant(rig)
    with pytest.raises(InvariantViolation):
        finish(rig, check, final=rig.h.checkpoint(rig.key) + 5)
    assert row(rig)["active_check_id"] == check["check_id"]
    assert state(rig)["status"] == "checking"


def test_completion_requires_inventory_and_reconciled_count(rig):
    r = rig
    check = grant(r)
    evidence(r, check, "check.inventory_closed", strategy="mixed", scanned=1, changed=1, movers=0)
    with pytest.raises(InvariantViolation):
        evidence(r, check, "check.completed", kind="catch_up", final_source_seq=r.h.checkpoint(r.key), pages_read=2, counts=dict(list=1, messages=1, probes=0))
    evidence(r, check, "check.chat_reconciled", chat_id="chat-1", target_head={}, reached="boundary", final_source_seq=r.h.checkpoint(r.key))
    evidence(r, check, "check.completed", kind="catch_up", final_source_seq=r.h.checkpoint(r.key), pages_read=2, counts=dict(list=1, messages=1, probes=0))
    assert state(r)["status"] == "current"


def test_snapshot_replay_cannot_move_completion_or_gap(rig):
    r = rig
    check = current(r)
    with r.h.database.read() as c:
        completed = c.execute("SELECT completed_at FROM message_checks WHERE check_id=?", (check["check_id"],)).fetchone()[0]
    r.clock.now += timedelta(seconds=10)
    r.l.epoch_changed(ACCOUNT_ID, now=r.clock.now)
    saved = row(r)
    snapshot = uuid4()
    payload = begin(snapshot, chunks=1, chats=0, messages=0, coverage=1)
    payload.through_seq = r.h.checkpoint(r.key)
    r.h.begin_snapshot(r.key, payload)
    r.h.add_snapshot_chunk(r.key, chunk(snapshot, 0, "coverage_evidence", [{
        "type": "check.completed", "generation_id": check["check_id"], "kind": "catch_up",
        "final_source_seq": payload.through_seq, "pages_read": 1,
        "counts": {"list": 1, "messages": 0, "probes": 0},
    }]))
    assert r.h.commit_snapshot(r.key, commit(snapshot, 1)).status == "accepted"
    assert row(r) == saved
    with r.h.database.read() as c:
        assert c.execute("SELECT completed_at FROM message_checks WHERE check_id=?", (check["check_id"],)).fetchone()[0] == completed


def test_stable_state_and_not_needed_use_read_only_snapshot(rig, monkeypatch):
    r = rig
    current(r)
    saved = row(r)
    database = r.h.database
    original_connect = database.connect
    opened = []

    def counted():
        connection = original_connect()
        opened.append(connection)
        return connection

    def unexpected_writer(*args, **kwargs):
        pytest.fail("unchanged catchup state must not enter a durable write transaction")

    monkeypatch.setattr(database, "connect", counted)
    monkeypatch.setattr(database, "_transaction", unexpected_writer)
    assert state(r)["status"] == "current"
    assert r.l.begin(ACCOUNT_ID, request(), now=r.clock.now) == {"result": "not_needed"}
    assert len(opened) == 2
    assert row(r) == saved


def test_due_canary_reuses_connection_but_rechecks_under_writer(rig, monkeypatch):
    r = rig
    current(r)
    database = r.h.database
    with database.transaction() as connection:
        connection.execute("UPDATE message_catchup SET next_canary_at=? WHERE creator_account_id=?",
                           (r.clock.now.isoformat(), ACCOUNT_ID))
    original_connect = database.connect
    opened = []

    def counted():
        connection = original_connect()
        opened.append(connection)
        return connection

    monkeypatch.setattr(database, "connect", counted)
    check = grant(r)
    assert check["kind"] == "canary"
    assert len(opened) == 1
    assert row(r)["active_check_id"] == check["check_id"]


def test_grant_rechecks_after_competing_admission(rig, monkeypatch):
    from contextlib import contextmanager

    r = rig
    current(r)
    database = r.h.database
    with database.transaction() as connection:
        connection.execute("UPDATE message_catchup SET next_canary_at=? WHERE creator_account_id=?",
                           (r.clock.now.isoformat(), ACCOUNT_ID))
    original = database._transaction
    competing = []

    @contextmanager
    def interleave(connection, *, immediate):
        # The original caller has dropped its read snapshot, but has not
        # acquired the write transaction yet. Another request wins the grant.
        monkeypatch.setattr(database, "_transaction", original)
        competing.append(grant(r))
        with original(connection, immediate=immediate):
            yield connection

    monkeypatch.setattr(database, "_transaction", interleave)
    result = r.l.begin(ACCOUNT_ID, request(), now=r.clock.now)
    assert result["result"] == "deferred" and result["reason"] == "check_active"
    assert competing[0]["kind"] == "canary"
    assert row(r)["active_check_id"] == competing[0]["check_id"]


def test_read_or_transaction_enforces_snapshot_and_reloads_after_concurrent_write(rig):
    from app.persistence import sqlite_api

    database = rig.h.database
    with database.transaction() as connection:
        connection.execute("CREATE TABLE catchup_snapshot_probe(value INTEGER)")
        connection.execute("INSERT INTO catchup_snapshot_probe VALUES (1)")
    read_connection = []

    def read(connection):
        read_connection.append(connection)
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        assert connection.execute("SELECT value FROM catchup_snapshot_probe").fetchone()[0] == 1
        with pytest.raises(sqlite_api.OperationalError):
            connection.execute("UPDATE catchup_snapshot_probe SET value=99")
        with database.transaction() as other:
            other.execute("UPDATE catchup_snapshot_probe SET value=2")
        assert connection.execute("SELECT value FROM catchup_snapshot_probe").fetchone()[0] == 1
        return None

    def write(connection):
        assert connection is read_connection[0]
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 0
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert connection.execute("SELECT value FROM catchup_snapshot_probe").fetchone()[0] == 2
        connection.execute("UPDATE catchup_snapshot_probe SET value=3")
        return "committed"

    assert database.read_or_transaction(read, write) == "committed"
    with database.read() as connection:
        assert connection.execute("SELECT value FROM catchup_snapshot_probe").fetchone()[0] == 3


@pytest.mark.parametrize("supported", [False, True])
def test_live_freshness_reuses_the_supported_and_ingest_reads(rig, monkeypatch, supported):
    r = rig
    current(r)
    r.l.admit(ACCOUNT_ID, installation=str(INSTALLATION_ID), stream=str(STREAM_ID),
              supported=supported, now=r.clock.now)
    database = r.h.database
    original_connect = database.connect
    opened = []

    def counted():
        connection = original_connect()
        opened.append(connection)
        return connection

    monkeypatch.setattr(database, "connect", counted)
    value = r.h.live_freshness(ACCOUNT_ID, now=r.clock.now)
    if supported:
        assert value["status"] == "current"
    else:
        assert value["status"] in ("unknown", "current", "delayed")
    assert len(opened) == 1


def test_a_sweep_writes_only_a_due_transition(rig):
    r = rig
    current(r)
    wakes = []
    with r.h.database.observe_commits(lambda: wakes.append(1)):
        r.l.expire(now=r.clock.now)
        assert not wakes
        r.clock.now += timedelta(seconds=61)
        r.l.expire(now=r.clock.now)
        assert len(wakes) == 1 and row(r)["gap_open"] == 1
        r.l.expire(now=r.clock.now)
        assert len(wakes) == 1


@pytest.mark.asyncio
async def test_a_repeated_heartbeat_and_an_idle_sweep_write_only_the_lease(rig, monkeypatch):
    from app.services.agent_configuration import BOOTSTRAP_CONFIG_REVISION, AgentConfigurationAuthority
    from app.transport.manager import InMemoryTransportManager

    r = rig
    current(r)
    manager = InMemoryTransportManager(r.repos)
    manager.config_authority = AgentConfigurationAuthority(r.repos.configuration)
    lease = await manager.bind_agent(
        SimpleNamespace(), principal_id="test", creator_account_id=ACCOUNT_ID,
        agent_installation_id=INSTALLATION_ID, agent_stream_id=STREAM_ID,
        applied_config_revision=BOOTSTRAP_CONFIG_REVISION, capabilities=["history.catchup.v1"], now=r.clock.now)
    await manager.heartbeat(lease, BOOTSTRAP_CONFIG_REVISION, now=r.clock.now)
    database, opened, wakes = r.h.database, [], []
    connect = database.connect
    monkeypatch.setattr(database, "connect", lambda: opened.append(1) or connect())
    with database.observe_commits(lambda: wakes.append(1)):
        await manager.heartbeat(lease, BOOTSTRAP_CONFIG_REVISION, now=r.clock.now)
        assert (len(opened), len(wakes)) == (2, 1)
        await manager.expire(r.clock.now)
        assert (len(opened), len(wakes)) == (3, 1)


def test_old_delta_shape_stays_valid_and_check_id_is_accepted():
    old = delta(1, {"type": "message.upsert", "message": raw_message("sample")}).model_dump(mode="json", exclude_unset=True)
    assert "check_id" not in old
    old["check_id"] = str(uuid4())
    assert message("ingest.delta", old).payload.check_id is not None


@pytest.mark.serial
@pytest.mark.asyncio
async def test_channel_rotation_and_late_replacement(tmp_path, monkeypatch):
    start = START + timedelta(hours=23)
    await _check_channel_rotation(_make_rig(tmp_path, monkeypatch, start), hours=2)


@pytest.mark.ci_tier('scale')
@pytest.mark.slow
@pytest.mark.serial
@pytest.mark.asyncio
async def test_channel_rotation_24_hours_and_late_replacement(rig):
    with rig.h.database.read() as observer:
        await _check_channel_rotation(rig, hours=24, observer=observer)


async def _check_channel_rotation(r, *, hours, observer=None):
    from app.transport.manager import InMemoryTransportManager
    start = r.clock.now
    manager = InMemoryTransportManager(r.repos)
    manager.config_authority.bind_installation = lambda *args: SimpleNamespace(required_config_revision="config-history-1", applied_config_revision="config-history-1")
    manager.broadcast_agent_state = _noop
    socket = SimpleNamespace()
    async def admit():
        return await manager.bind_agent(socket, principal_id="test", creator_account_id=ACCOUNT_ID,
            agent_installation_id=INSTALLATION_ID, agent_stream_id=STREAM_ID,
            applied_config_revision="config-history-1", capabilities=["history.catchup.v1"], now=r.clock.now)
    lease = await admit()
    current(r)
    checks = []
    for minute in range(1, hours * 60 + 1):
        r.clock.now = start + timedelta(minutes=minute)
        r.l.heartbeat(ACCOUNT_ID, now=r.clock.now)
        lease.last_heartbeat_at = r.clock.now
        r.l.report(ACCOUNT_ID, report(r.clock.now, minute + 1), now=r.clock.now)
        if minute % 15 == 0:
            await manager.disconnect_agent(lease.connection_id)
            assert row(r, observer)["observing"] == 1
            assert state(r)["status"] == "current"
            lease = await admit()
        result = r.l.begin(ACCOUNT_ID, request(include_owed_chats=True), now=r.clock.now)
        if result["result"] == "granted":
            assert state(r)["status"] == "current"
            checks.append(result["kind"])
            finish(r, result, omitted_chat_count=0)
        observed = row(r, observer)
        assert observed["observing"] == 1 and not observed["gap_open"]
        assert state(r)["status"] == "current"
    assert checks == ["canary"] * min(hours, 23) + (["catch_up"] if hours == 24 else [])
    await manager.disconnect_agent(lease.connection_id)
    last_heartbeat = r.clock.now
    r.clock.now += timedelta(seconds=61)
    lease = await admit()
    replaced = row(r, observer)
    assert replaced["gap_open"] == 1
    assert replaced["uncertain_since"] == last_heartbeat.isoformat()


async def _noop(*args, **kwargs):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("projected", [False, True])
async def test_freshness_delta_reads_only_active_revision_and_live_state(rig, monkeypatch, projected):
    from unittest.mock import AsyncMock, Mock
    from app.transport.manager import InMemoryTransportManager

    manager = InMemoryTransportManager(rig.repos)
    if projected:
        manager.projection.catch_up(ACCOUNT_ID)
    expected = manager.projection.window_snapshot(ACCOUNT_ID)
    await manager.bind_bridge(SimpleNamespace(send_text=AsyncMock()), principal_id="reader",
        creator_account_id=ACCOUNT_ID, bridge_session_id=uuid4(), capabilities=["state.catchup_freshness"])
    live = Mock(wraps=manager.history.live_freshness)
    monkeypatch.setattr(manager.history, "live_freshness", live)
    broadcast = AsyncMock()
    monkeypatch.setattr(manager, "_broadcast_bridge", broadcast)
    monkeypatch.setattr(manager.projection, "window_snapshot", lambda *_a, **_kw: pytest.fail("unneeded window"))
    await manager.broadcast_catchup(ACCOUNT_ID)
    live.assert_called_once()
    account, kind, delta = broadcast.await_args_list[0].args
    assert (account, kind) == (ACCOUNT_ID, "state.delta")
    assert delta["view_revision"] == max(1, expected["view_revision"])
    assert delta["changes"][0]["live_freshness"] == expected["live_freshness"]
    assert delta["changes"][1]["catchup_freshness"] == state(rig)


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["none", "fence", "authority"])
async def test_catchup_tick_never_decodes_summaries_or_crosses_a_fence(rig, monkeypatch, race):
    from app.transport.manager import InMemoryTransportManager
    manager = InMemoryTransportManager(rig.repos)
    manager.projection.catch_up(ACCOUNT_ID)
    with manager.projection.database.transaction() as connection:
        slot, doc = connection.execute("SELECT projection_slot,document_json FROM conversation_summaries LIMIT 1").fetchone()
        connection.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?)", (
            (ACCOUNT_ID, slot, str(n), doc) for n in range(10000, 11000)))
    frames = []
    async def send_text(raw):
        frames.append(json.loads(raw))
    binding = await manager.bind_bridge(SimpleNamespace(send_text=send_text), principal_id="reader",
        creator_account_id=ACCOUNT_ID, bridge_session_id=uuid4(), capabilities=["state.catchup_freshness"])
    decoded = []
    loads = json.loads
    def count(raw, *args, **kwargs):
        if raw == doc:
            decoded.append(1)
        return loads(raw, *args, **kwargs)
    monkeypatch.setattr(json, "loads", count)
    authority = manager.projection._projection_authority
    checks = []
    def read(account, **options):
        checks.append(1)
        if race == "authority" and len(checks) > 1:
            return 999, None
        return authority(account, **options)
    monkeypatch.setattr(manager.projection, "_projection_authority", read)
    monkeypatch.setattr(manager.canonical_database, "projection_deletion_fenced", lambda _: race == "fence")
    await manager.broadcast_catchup(ACCOUNT_ID)
    assert len(decoded) == 0
    if race != "none":
        assert not frames and binding.view_revision is None
        return
    assert len(checks) >= 2
    assert frames[0]["type"] == "state.delta"
    previous = binding.view_revision
    current(rig)
    await manager.broadcast_catchup(ACCOUNT_ID)
    assert binding.view_revision == previous + 1
    assert len(decoded) == 0
    assert frames[-2]["payload"]["changes"][-1]["catchup_freshness"]["status"] == "current"


@pytest.mark.asyncio
@pytest.mark.parametrize("negotiated,progress", [(False, False), (True, False), (True, True)])
async def test_window_snapshot_and_negotiated_freshness(rig, negotiated, progress):
    from app.transport.manager import InMemoryTransportManager
    r = rig
    manager = InMemoryTransportManager(r.repos)
    documents = []
    async def send_text(raw):
        documents.append(json.loads(raw))
    socket = SimpleNamespace(send_text=send_text)
    capabilities = ["state.catchup_freshness"] if negotiated else []
    if progress:
        capabilities.append("state.catchup_freshness.v2")
    await manager.bind_bridge(socket, principal_id="test", creator_account_id=ACCOUNT_ID,
        bridge_session_id=uuid4(), capabilities=capabilities)
    await manager.send_bridge(socket, "state.snapshot", manager.projection.window_snapshot(ACCOUNT_ID))
    assert "correlation_id" in documents[-1] and documents[-1]["correlation_id"] is None
    payload = documents[-1]["payload"]
    fields = {"window", "creator_account_id", "view_revision", "generated_at", "conversations", "analytics", "coverage", "projection", "live_freshness"}
    assert set(payload) == fields | ({"catchup_freshness"} if negotiated else set())
    assert ("proven_until" in payload.get("catchup_freshness", {})) is progress
    assert payload["live_freshness"]["status"] != "current"
    await manager.send_bridge(socket, "state.delta", {
        "creator_account_id": ACCOUNT_ID, "view_revision": 1, "committed_at": START.isoformat(),
        "changes": [{"type": "live_freshness.replace", "live_freshness": r.h.live_freshness(ACCOUNT_ID)},
                    {"type": "catchup_freshness.replace", "catchup_freshness": state(r)}],
    })
    assert any(c["type"] == "catchup_freshness.replace" for c in documents[-1]["payload"]["changes"]) is negotiated
    if negotiated:
        value = documents[-1]["payload"]["changes"][-1]["catchup_freshness"]
        assert ("unreadable_chats" in value) is progress
        assert ("proven_until" in value) is progress


@pytest.mark.parametrize("supported", [True, False])
def test_legacy_freshness_mapping(rig, monkeypatch, supported):
    from app.transport.manager import InMemoryTransportManager
    r = rig
    r.l.admit(ACCOUNT_ID, installation=str(INSTALLATION_ID), stream=str(STREAM_ID), supported=supported, now=START)
    r.h.commit_delta(r.key, delta(1, {"type": "message.upsert", "message": raw_message("passive")}, origin="passive"))
    assert (r.h.live_freshness(ACCOUNT_ID, now=START)["status"] == "current") is (not supported)
    if not supported:
        assert state(r)["reason"] == "extension_outdated"
    manager = InMemoryTransportManager(r.repos)
    monkeypatch.setattr(manager.history, "coverage", lambda account, **kwargs: {"status": "complete"})
    monkeypatch.setattr(manager.projection, "state", lambda account: {
        "status": "current", "projected_revision": 1, "canonical_revision": 1,
    })
    assert (manager.system_state_payload(ACCOUNT_ID)["readiness"] == "ready") is (not supported)


@pytest.mark.parametrize("applied,requested,expected", [
    ("config-current", "config-current", "granted"),
    ("config-history-1", "config-history-1", "deferred"),
    ("config-current", "config-history-1", "deferred"),
])
def test_grant_requires_current_applied_configuration(rig, monkeypatch, applied, requested, expected):
    from app.protocol.config import HistoryCheckBeginRequest
    from app.transport.manager import InMemoryTransportManager
    r = rig
    manager = InMemoryTransportManager(r.repos)
    lease = SimpleNamespace(websocket=SimpleNamespace(), creator_account_id=ACCOUNT_ID,
                            applied_config_revision=applied)
    monkeypatch.setattr(manager, "_catchup_rpc_lease", lambda request: lease)
    monkeypatch.setattr(manager, "required_config_document",
                        lambda account: SimpleNamespace(config_revision="config-current"))
    body = dict(operation="history.check.begin", protocol_version="2", auth_ticket="fixture-ticket",
                agent_installation_id=str(INSTALLATION_ID), creator_account_id=ACCOUNT_ID,
                **request(config_revision=requested))
    result = manager.history_check_begin(HistoryCheckBeginRequest.model_validate_json(json.dumps(body)))
    assert result["result"] == expected
    if expected == "deferred":
        assert result["reason"] == "not_runnable"


@pytest.mark.parametrize("mutation,opens_gap", [("revoke", True), ("channel_close", False)])
def test_authorization_mutation_hook_excludes_channel_bookkeeping(rig, tmp_path, monkeypatch, mutation, opens_gap):
    from app.persistence.auth import SQLiteAuthenticationStore, RevocationKey, RevocationScopeType
    from app.transport.manager import InMemoryTransportManager, settings
    r = rig
    current(r)
    path = tmp_path / "authority.db"
    store = SQLiteAuthenticationStore(path, clock=lambda: r.clock.now)
    monkeypatch.setattr(settings, "auth_database_path", path)
    manager = InMemoryTransportManager(r.repos)
    r.clock.now += timedelta(seconds=5)
    if mutation == "revoke":
        store.revoke(RevocationKey(RevocationScopeType.PRINCIPAL, "fixture-principal"))
    else:
        store.close_companion_session("fixture-session")
    assert bool(row(r)["gap_open"]) is opens_gap
    if opens_gap:
        assert row(r)["uncertain_since"] == r.clock.now.isoformat()
    assert manager.history is r.h


def test_late_replacement_uses_heartbeat_not_older_observation(rig):
    r = rig
    current(r)
    r.l.heartbeat(ACCOUNT_ID, now=START + timedelta(seconds=20))
    r.l.disconnect(ACCOUNT_ID, now=START + timedelta(seconds=20))
    r.clock.now = START + timedelta(seconds=81)
    r.l.admit(ACCOUNT_ID, installation=str(INSTALLATION_ID), stream=str(STREAM_ID), supported=True, now=r.clock.now)
    assert row(r)["uncertain_since"] == (START + timedelta(seconds=20)).isoformat()


def test_no_completed_generation_remains_never_checked(rig):
    r = rig
    with r.h.database.transaction() as c:
        c.execute("DELETE FROM message_catchup")
        c.execute("DELETE FROM coverage_generations")
        c.execute("UPDATE account_coverage_heads SET active_generation_id=NULL,last_complete_generation_id=NULL")
    r.l.admit(ACCOUNT_ID, installation=str(INSTALLATION_ID), stream=str(STREAM_ID), supported=True, now=START)
    r.l.report(ACCOUNT_ID, report(START, 2), now=START)
    assert state(r)["status"] == "never_checked"


def test_an_unfinished_history_is_read_without_a_write(rig):
    r = rig
    with r.h.database.transaction() as c:
        c.execute("UPDATE message_catchup SET last_closed_at=NULL")
        c.execute("UPDATE account_coverage_heads SET last_complete_generation_id=NULL")
        c.execute("UPDATE coverage_generations SET state='partial',inventory_ended_at=NULL")
    wakes = []
    with r.h.database.observe_commits(lambda: wakes.append(1)):
        assert state(r)["status"] == "never_checked"
        assert r.l.begin(ACCOUNT_ID, request(), now=START)["reason"] == "history_incomplete"
        r.l.expire(now=START)
        assert not wakes
    with r.h.database.transaction() as c:
        c.execute("UPDATE coverage_generations SET inventory_ended_at=?", (START.isoformat(),))
    assert state(r)["status"] == "behind"
    r.l.expire(now=START)
    assert row(r)["last_closed_at"] == START.isoformat()


@pytest.mark.parametrize("due", ["heartbeat_lost", "report_old", "check_expired", "next_day", "first_row"])
def test_the_state_shows_what_is_due_and_leaves_it_to_a_writer(rig, due):
    r = rig
    if due == "first_row":
        with r.h.database.transaction() as c:
            c.execute("DELETE FROM message_catchup")
    elif due in {"check_expired", "next_day"}:
        check = canary(r)
        r.clock.now += timedelta(seconds=301)
        if due == "next_day":
            r.l.report(ACCOUNT_ID, report(START, 2, automatic_pages_today=1000), now=START)
            r.l.begin(ACCOUNT_ID, request(trigger="renew", active_check_id=check["check_id"]), now=START)
            r.clock.now = START + timedelta(days=1)
    else:
        current(r)
        r.clock.now += timedelta(seconds=91)
        if due == "report_old":
            with r.h.database.transaction() as c:
                c.execute("UPDATE message_catchup SET last_heartbeat_at=?", (r.clock.now.isoformat(),))
    wakes = []
    with r.h.database.observe_commits(lambda: wakes.append(1)):
        shown = state(r)
        assert not wakes
        if due == "first_row":
            with r.h.database.transaction() as c:
                r.l._save(c, r.l._load(c, ACCOUNT_ID))
        else:
            r.l.expire(now=r.clock.now)
        assert len(wakes) == 1
    assert state(r) == shown


@pytest.mark.windows_compat
def test_migration_seeds_latest_completed_generation(tmp_path):
    from pathlib import Path
    from app.persistence.database import CanonicalSQLite
    from app.persistence.history import HistoryRepository
    from app.persistence.migrations import MigrationRunner
    catalog = Path(__file__).parents[1] / "app/persistence/sql"
    previous = tmp_path / "previous"
    previous.mkdir()
    for source in sorted(catalog.glob("*.sql"))[:8]:
        (previous / source.name).write_bytes(source.read_bytes())
    db = CanonicalSQLite(tmp_path / "migration.db")
    MigrationRunner(db, migrations_dir=previous).run()
    with db.transaction() as c:
        for account in ("seeded", "empty"):
            HistoryRepository._ensure_account(c, account, START.isoformat())
        for days, status in ((3, "complete"), (2, "complete"), (1, "partial")):
            at = (START - timedelta(days=days)).isoformat()
            c.execute("INSERT INTO coverage_generations VALUES ('seeded',?,?,?, ?,?,?,NULL)",
                      (str(uuid4()), "consent", at, status, at, at))
    MigrationRunner(db).run()
    with db.read() as c:
        rows = c.execute("SELECT creator_account_id,gap_open,uncertain_since,last_closed_at FROM message_catchup ORDER BY creator_account_id").fetchall()
    assert tuple(rows[0]) == ("empty", 1, None, None)
    assert tuple(rows[1]) == ("seeded", 1, (START - timedelta(days=2)).isoformat(), (START - timedelta(days=2)).isoformat())

@pytest.mark.asyncio
async def test_live_check_wire_reaches_selector_and_expires(rig):
    import subprocess
    from app.transport.manager import InMemoryTransportManager
    r = rig
    change = dict(identity(), event_id=str(uuid4()), source_seq=r.h.checkpoint(r.key)+1, acquisition_origin="passive",
                  change={"type": "message.upsert", "message": raw_message(str(uuid4()), sent_at="2026-09-28T00:00:00Z")})
    assert r.h.commit_delta(r.key, message("ingest.delta", change).payload).status == "accepted"
    manager = InMemoryTransportManager(r.repos)
    manager.projection.catch_up(ACCOUNT_ID)
    frames = []
    async def send_text(raw):
        frames.append(json.loads(raw))
    await manager.bind_bridge(SimpleNamespace(send_text=send_text), principal_id="reader",
        creator_account_id=ACCOUNT_ID, bridge_session_id=uuid4(), capabilities=["state.catchup_freshness"])
    current(r)
    await manager.broadcast_catchup(ACCOUNT_ID)
    changes = frames[0]["payload"]["changes"]
    subprocess.run(["node", "--input-type=module", "-e", """
            import {stripTypeScriptTypes} from 'node:module';
            import {readFileSync} from 'node:fs';
            const code=readFileSync('frontend/src/utils/dataReadiness.ts','utf8');
            const source=stripTypeScriptTypes(code.slice(code.indexOf('export interface DataReadiness'),code.indexOf('export function isFullyCurrent')));
            const {messagesCurrent}=await import('data:text/javascript,'+encodeURIComponent(source));
            const [{live_freshness:liveFreshness},{catchup_freshness:catchupFreshness}]=JSON.parse(readFileSync(0,'utf8'));
            const state={creatorAccountId:'a',connection:'connected',readModelState:'realtime',viewRevision:1,
              agent:{connection_id:'b',status:'connected',creator_account_id:'a',required_config_revision:'r',applied_config_revision:'r',
                applied_history_settings_revision:1,required_history_settings_revision:1,browser:{capture:'active',site_access:'granted',legal_review_required:false}},
              projection:{status:'current',canonical_revision:1,projected_revision:1},catchupFreshness,liveFreshness};
            const start = Date.parse(liveFreshness.last_observed_at);
            Date.now = () => start;
            if (!messagesCurrent(state)) throw Error('closed check never current');
            Date.now = () => Date.parse(liveFreshness.expires_at);
            if (messagesCurrent(state)) throw Error('expired observation still current');
        """], input=json.dumps(changes), text=True, check=True)
    assert datetime.fromisoformat(changes[0]["live_freshness"]["expires_at"]) == START + timedelta(seconds=120)

@pytest.mark.asyncio
async def test_check_publishes_live_only_changes(rig):
    from app.transport.manager import InMemoryTransportManager
    manager = InMemoryTransportManager(rig.repos)
    frames = []
    async def send_text(raw):
        frames.append(json.loads(raw))
    await manager.bind_bridge(SimpleNamespace(send_text=send_text), principal_id="reader",
        creator_account_id=ACCOUNT_ID, bridge_session_id=uuid4(), capabilities=["state.catchup_freshness"])
    rig.h.commit_delta(rig.key, delta(1, {"type": "message.upsert", "message": raw_message("passive")}, origin="passive"))
    current(rig)
    await manager.broadcast_catchup(ACCOUNT_ID)
    frames.clear()
    with rig.h.database.transaction() as db:
        db.execute("UPDATE live_ingest_state SET pending_event_count=1 WHERE creator_account_id=?", (ACCOUNT_ID,))
    await manager.broadcast_catchup(ACCOUNT_ID)
    assert frames and frames[0]["payload"]["changes"][0]["live_freshness"]["pending_count"] == 1


def test_checkpoint_uses_generation_without_scanning_coverage(rig, monkeypatch):
    from app.persistence.database import _TrackedConnection
    from app.transport.manager import InMemoryTransportManager
    manager = InMemoryTransportManager(rig.repos)
    manager.projection.catch_up(ACCOUNT_ID)
    execute = _TrackedConnection.execute
    def trace(db, sql, *params):
        assert "FROM coverage_members" not in sql
        return execute(db, sql, *params)
    monkeypatch.setattr(_TrackedConnection, "execute", trace)
    assert manager._side_frames(ACCOUNT_ID)

@pytest.mark.asyncio
@pytest.mark.parametrize("watching", [False, True])
async def test_replay_opens_only_the_stores_needed_for_delivery(rig, monkeypatch, watching):
    from unittest.mock import AsyncMock, Mock
    from app.transport.manager import InMemoryTransportManager
    manager = InMemoryTransportManager(rig.repos)
    rig.h.commit_delta(rig.key, delta(1, {"type": "message.upsert", "message": raw_message("passive")}, origin="passive"))
    manager.projection.catch_up(ACCOUNT_ID)
    socket = SimpleNamespace(send_text=AsyncMock())
    if watching:
        await manager.bind_bridge(socket, principal_id="reader", creator_account_id=ACCOUNT_ID,
                                  bridge_session_id=uuid4(), capabilities=["state.catchup_freshness"])
    database = manager.canonical_database
    canonical = Mock(wraps=database.connect)
    projection = Mock(wraps=manager.projection.database.connect)
    monkeypatch.setattr(database, 'connect', canonical)
    monkeypatch.setattr(manager.projection.database, 'connect', projection)
    with connections_kept():
        for count in range(3):
            with database.transaction() as db:
                db.execute("UPDATE live_ingest_state SET pending_event_count=? WHERE creator_account_id=?", (count, ACCOUNT_ID))
            await manager.broadcast_catchup(ACCOUNT_ID)
            await manager.broadcast_system_state(ACCOUNT_ID)
    assert socket.send_text.await_count == (9 if watching else 0)
    # The first write opens the message store.
    assert (canonical.call_count, projection.call_count) == (1, int(watching))

@pytest.mark.asyncio
async def test_ingest_freshness_uses_one_canonical_connection(rig, monkeypatch):
    from unittest.mock import AsyncMock
    from app.transport.manager import InMemoryTransportManager

    manager = InMemoryTransportManager(rig.repos)
    await manager.bind_bridge(SimpleNamespace(send_text=AsyncMock()), principal_id="reader",
        creator_account_id=ACCOUNT_ID, bridge_session_id=uuid4(), capabilities=["state.catchup_freshness"])
    opens = []
    connect = manager.canonical_database.connect

    def counted(*args, **kwargs):
        opens.append(True)
        return connect(*args, **kwargs)

    monkeypatch.setattr(manager.canonical_database, "connect", counted)
    monkeypatch.setattr(manager, "broadcast_system_state", AsyncMock())
    with connections_kept():
        await manager.broadcast_catchup(ACCOUNT_ID)
        await manager.broadcast_catchup(ACCOUNT_ID)
    assert len(opens) == 1


@pytest.mark.parametrize("scope", ["account", "expiry"])
def test_removed_head_does_not_reopen_the_gap_on_each_canary(rig, scope):
    from app.persistence.retention import CreatorVaultRetention

    check = canary(rig)
    retention = CreatorVaultRetention(rig.h.database, clock=lambda: rig.clock.now)
    if scope == "expiry":
        from tests.test_creator_vault_retention import legacy_account

        legacy_account(rig.h.database, ACCOUNT_ID)
        assert retention.enforce(ACCOUNT_ID) == ["message-1"]
    else:
        retention.delete_all(ACCOUNT_ID)
    finish(rig, check, heads=[dict(chat_id="chat-1", head_message_id="message-1",
                                  head_sent_at="2026-07-19T10:00:00Z")])
    assert not row(rig)["gap_open"]
