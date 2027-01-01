"""The status of an account while the extension refuses one chat, with the extension's own updates."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
from uuid import uuid4

import pytest

from app.persistence.factory import create_canonical_repositories
from tests import test_history_v2 as frames
from tests.kept_connections import connections_kept

pytestmark = [pytest.mark.ci_tier("integration")]
ACCOUNT, REFUSED = frames.ACCOUNT_ID, "102"

# One command per line. Each one first confirms what the app has saved.
EXTENSION = """
import { createInterface } from 'node:readline';
import { messagesOf, readingRig } from './extension/tests/reading-scenario.mjs';

const r = await readingRig();
// The first version misreads the sender of one chat.
r.messages = (chat, round) => messagesOf(chat, round).map(message => r.version === '1' && chat === 'REFUSED'
  ? { ...message, sender_platform_user_id: 'another-person' } : message);
const observe = async () => {
  for (const { id, chat_id, ...message } of messagesOf('REFUSED', 0)) {
    await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id, record_kind: 'full', platform_user_id: chat_id,
      display_name: 'Synthetic', updated_at: message.sent_at } });
    await r.outbox.enqueue({ type: 'message.upsert', message: { ...message, chat_id, message_id: id } });
  }
};
const snapshot = async () => {
  const { chunk_count: count } = await r.outbox.prepareSnapshot();
  const all = [await r.outbox.snapshotBeginFrame()];
  for (let index = 0; index < count; index += 1) all.push(await r.outbox.snapshotChunkFrame(index));
  return [...all, await r.outbox.snapshotCommitFrame()];
};
const commands = { observe, reading: r.reading, check: r.check,
  repair: saved => r.outbox.reconcileCheckpoint(saved, { refusedCoverage: true }) };
for await (const line of createInterface({ input: process.stdin })) {
  const { command, saved, clock, grant, ...state } = JSON.parse(line);
  const sent = await r.outbox.currentSnapshotManifest();
  if (sent) await r.outbox.acknowledge(sent.through_seq, sent.snapshot_id, { snapshot_id: sent.snapshot_id,
    next_expected_chunk_index: sent.chunk_count, committed: true });
  await r.outbox.acknowledge(saved);
  Object.assign(r, state, { clock: Date.parse(clock), grant: () => grant, chatsRead: [] });
  await commands[command]?.(saved);
  console.log(JSON.stringify({ chats_read: r.chatsRead,
    snapshot: ['connect', 'repair'].includes(command) ? await snapshot() : [], events: await r.outbox.entries() }));
}
""".replace("REFUSED", REFUSED)


class Connected:
    """The app's store and one running extension."""

    def __init__(self, history, process):
        self.history, self.process = history, process
        self.key = frames.StreamKey(ACCOUNT, frames.INSTALLATION_ID, frames.STREAM_ID)
        self.now, self.worker = datetime(2026, 9, 29, 12, tzinfo=timezone.utc), str(uuid4())
        self.state, self.reports = dict(version="1", consent=0), 0

    def ask(self, command, **values):
        request = dict(command=command, saved=self.history.checkpoint(self.key) or 0, clock=self.now.isoformat(),
                       **self.state | values)
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        assert line, self.process.stderr.read()
        return json.loads(line)

    def save(self, answer):
        for frame in answer["snapshot"]:
            message = frames.message("ingest.snapshot", frames.identity() | frame).payload
            write = dict(begin=self.history.begin_snapshot, chunk=self.history.add_snapshot_chunk,
                         commit=self.history.commit_snapshot)[frame["frame_kind"]]
            assert write(self.key, message, agent_baseline=True).status == "accepted"
        saved = self.history.checkpoint(self.key) or 0
        # A snapshot already contained the events up to there.
        for event in (event for event in answer["events"] if event["source_seq"] > saved):
            message = frames.message("ingest.delta", frames.identity() | {
                name: value for name, value in event.items() if name != "expires_at"}).payload
            assert self.history.commit_delta(self.key, message).status == "accepted"
        return answer

    def turn_history_off_and_on(self):
        self.state["consent"] += 1
        consent = dict(consent_revision=f"synthetic-consent-v{self.state['consent']}", authorized_platform_creator_id="9001")
        for state, chosen in ("revoked", dict.fromkeys(consent)), ("running", consent):
            settings = self.history.update_history_settings(
                ACCOUNT, expected_revision=self.history.history_settings(ACCOUNT)["settings_revision"], values=dict(
                    consent_policy_version="history-consent-v1", desired_state=state, recent_window_days=30, page_size=100,
                    pages_per_wake=50, request_interval_ms=500, retry_limit=3, **chosen))
        self.history.bind_history_config(ACCOUNT, settings_revision=settings["settings_revision"], config_revision="synthetic-config-v1")
        self.history.mark_history_config_applied(ACCOUNT, "synthetic-config-v1")

    def read_and_check(self):
        """One reading of all chats with the message check after it: the chats it asked for and what the person sees."""
        self.now += timedelta(hours=1)
        read = self.save(self.ask("reading"))["chats_read"]
        ledger, now, self.reports = self.history.catchup, self.now, self.reports + 1
        ledger.admit(ACCOUNT, installation=str(frames.INSTALLATION_ID), stream=str(frames.STREAM_ID), supported=True, now=now)
        requests = "canary_list", "catchup_list", "catchup_messages", "history_list", "history_messages", "identity", "retries"
        ledger.report(ACCOUNT, dict(
            worker_instance_id=self.worker, report_seq=self.reports, observing=True, reason="ok",
            tabs=dict(armed=1, frozen=0, discarded=0), page_socket_open=True, drops_since_last=dict(expired=0, rejected=0),
            requests_since_last=dict.fromkeys(requests, 0), utc_day=now.date().isoformat(), automatic_pages_today=0), now=now)
        grant = ledger.begin(ACCOUNT, dict(
            request_id=str(uuid4()), worker_instance_id=self.worker, trigger="alarm", config_revision="synthetic-config-v1",
            head_evidence="full", active_check_id=None, include_owed_chats=True), now=now)
        self.save(self.ask("check", grant=grant))
        state = ledger.state(ACCOUNT, now=now)
        coverage = {chat: self.history.conversation_coverage(ACCOUNT, chat)["reason_code"] for chat in ("101", "102", "103")}
        return sorted(read), (state["status"], state["reason"], state["unreadable_chats"]), coverage


@pytest.fixture
def connected(tmp_path, monkeypatch):
    history = create_canonical_repositories("sqlite", canonical_path=tmp_path / "canonical.db").history
    process = subprocess.Popen(["node", "--input-type=module", "-e", EXTENSION], text=True, encoding="utf-8",
                               cwd=Path(__file__).resolve().parents[1],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    value = Connected(history, process)
    monkeypatch.setattr("app.persistence.history.utc_now", lambda: value.now)
    try:
        with connections_kept():
            value.save(value.ask("connect"))
            value.save(value.ask("observe"))
            value.turn_history_off_and_on()
            yield value
    finally:
        process.kill()
        process.communicate()


OTHERS, ALL = ["101", "103"], ["101", "102", "103"]
ONE_UNREADABLE = ("current", "chats_unreadable", 1), {"101": None, REFUSED: "chat_unreadable", "103": None}
ALL_READ = ("current", None, 0), dict.fromkeys(ALL)


def test_every_reading_reports_a_refused_chat_without_asking_for_it_again(connected):
    assert connected.read_and_check() == (ALL, *ONE_UNREADABLE)
    for _ in range(2):
        connected.turn_history_off_and_on()
        assert connected.read_and_check() == (OTHERS, *ONE_UNREADABLE)

    connected.turn_history_off_and_on()
    connected.now += timedelta(hours=1)
    refused = connected.ask("reading")["events"][0]
    assert refused["change"]["type"] == "coverage.observed"
    assert connected.history.require_recovery(connected.key, refused["source_seq"], "refused_coverage")
    connected.save(connected.ask("repair"))
    for _ in range(2):
        assert connected.read_and_check() == (OTHERS, *ONE_UNREADABLE)
        connected.turn_history_off_and_on()

    connected.state["version"] = "2"
    for _ in range(2):
        assert connected.read_and_check() == (ALL, *ALL_READ)
        connected.turn_history_off_and_on()
