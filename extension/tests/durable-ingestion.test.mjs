import assert from 'node:assert/strict';
import test from 'node:test';

import { AgentWebSocketClient } from '../transport/agent-websocket.mts';
import { DurableIngestOutbox, INGESTION_STORES } from '../transport/durable-outbox.mts';
import { createIndexedDbIngestionStorage } from '../transport/indexeddb-ingestion-storage.mts';
import { FakeIndexedDb } from './fake-indexeddb.mjs';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';

const ACCOUNT = 'creator-account-1';
const INSTALLATION_ID = '20000000-0000-4000-8000-000000000001';
const STREAM_ID = '30000000-0000-4000-8000-000000000001';
const CONNECTION_ID = '10000000-0000-4000-8000-000000000001';
let sequence = 0;
const id = () => `90000000-0000-4000-8000-${String(++sequence).padStart(12, '0')}`;
const chat = (chatId = 'chat-1') => ({
  type: 'chat.upsert',
  chat: {
    chat_id: chatId,
    record_kind: 'full',
    platform_user_id: `fan-${chatId}`,
    display_name: 'Alex',
    updated_at: '2026-07-19T08:00:00Z',
  },
});
const message = {
  type: 'message.upsert',
  message: {
    message_id: 'message-1',
    chat_id: 'chat-1',
    sender_platform_user_id: 'fan-chat-1',
    text: 'Hello',
    sent_at: '2026-07-19T08:01:00Z',
    direction: 'inbound',
  },
};

class MockSocket {
  constructor(log = []) {
    this.log = log;
    this.readyState = 0;
    this.sent = [];
  }
  send(value) { this.log.push('send'); this.sent.push(value); }
  open() { this.readyState = 1; this.onopen?.(); }
  receive(value) { this.onmessage?.({ data: JSON.stringify(value) }); }
  drop() { this.readyState = 3; this.onclose?.(); }
  close() { this.drop(); }
}

function scheduler() {
  const timeouts = [];
  return {
    timeouts,
    setTimeout(handler) {
      const task = { handler, cleared: false };
      timeouts.push(task);
      return task;
    },
    clearTimeout(task) { task.cleared = true; },
    setInterval() { return {}; },
    clearInterval() {},
    runNext() {
      const task = timeouts.find((candidate) => !candidate.cleared);
      task.cleared = true;
      task.handler();
    },
  };
}

function session(overrides = {}) {
  return {
    type: 'agent.session',
    protocol_version: '2',
    message_id: id(),
    payload: {
      connection_id: CONNECTION_ID,
      fencing_token: 'fence-1',
      creator_account_id: ACCOUNT,
      agent_installation_id: INSTALLATION_ID,
      agent_stream_id: STREAM_ID,
      committed_source_seq: 0,
      resume_action: 'resume',
      required_config_revision: 'config-1',
      reconnect_auth_ticket: 'reconnect-ticket-1',
      config_auth_ticket: 'config-ticket-1',
      pending_snapshot_id: null,
      next_expected_chunk_index: 0,
      lease: { heartbeat_interval_seconds: 20, lease_timeout_seconds: 60 },
      ...overrides,
    },
  };
}

function syncRequired(overrides = {}) {
  return {
    type: 'sync.required',
    protocol_version: '2',
    message_id: id(),
    payload: {
      connection_id: CONNECTION_ID,
      creator_account_id: ACCOUNT,
      reason: 'sequence_gap',
      expected_agent_stream_id: STREAM_ID,
      expected_next_source_seq: 1,
      pending_snapshot_id: null,
      next_expected_chunk_index: 0,
      snapshot: {
        include_chats: true,
        include_messages: true,
        include_coverage_evidence: false,
        max_frame_bytes: 524288,
        max_records_per_chunk: 100,
      },
      ...overrides,
    },
  };
}

function ack({ committed = 0, snapshotId = null, progress = null } = {}) {
  return {
    type: 'ingest.ack',
    protocol_version: '2',
    message_id: id(),
    payload: {
      connection_id: CONNECTION_ID,
      creator_account_id: ACCOUNT,
      agent_stream_id: STREAM_ID,
      snapshot_id: snapshotId,
      committed_source_seq: committed,
      snapshot_progress: progress,
    },
  };
}

async function harness(storage = new InMemoryIngestionStorage(), log = []) {
  let first = true;
  const outbox = new DurableIngestOutbox({
    storage,
    creatorAccountId: ACCOUNT,
    idFactory: () => first ? STREAM_ID : id(),
  });
  const persisted = await outbox.initialize();
  first = false;
  const sockets = [];
  const clock = scheduler();
  const errors = [];
  const client = new AgentWebSocketClient({
    onValidationError: error => errors.push(error),
    extensionVersion: '2.0.1',
    creatorAccountId: ACCOUNT,
    authTicket: 'ticket-1',
    identity: {
      agentInstallationId: INSTALLATION_ID,
      agentStreamId: persisted.agent_stream_id,
      lastAcknowledgedSourceSeq: persisted.acknowledged_source_seq,
      appliedConfigRevision: 'config-1',
      accountEpoch: persisted.account_epoch,
    },
    outbox,
    scheduler: clock,
    idFactory: id,
    webSocketFactory: () => {
      const socket = new MockSocket(log);
      sockets.push(socket);
      return socket;
    },
  });
  return { client, outbox, sockets, clock, errors };
}

async function connect(h, document = session()) {
  h.client.identity.lastAcknowledgedSourceSeq = h.outbox.identityState().acknowledged_source_seq;
  h.client.start();
  h.sockets[0].open();
  h.sockets[0].receive(document);
  await h.client.delivery;
}

test('capture persists before send and restart reconstructs the durable account outbox', async () => {
  const log = [];
  const storage = new InMemoryIngestionStorage(log);
  const h = await harness(storage, log);
  await connect(h);
  log.length = 0;
  const captured = await h.client.captureDelta(chat());
  assert.equal(captured.source_seq, 1);
  assert.deepEqual(log.slice(0, 2), ['persist', 'send']);

  const restarted = new DurableIngestOutbox({
    storage,
    creatorAccountId: ACCOUNT,
    idFactory: id,
  });
  await restarted.initialize();
  assert.deepEqual(await restarted.entries(), [captured]);
});

test('message upserts cannot bypass dependency-closed capture', async () => {
  const h = await harness();
  await assert.rejects(h.client.captureDelta(message), /captureMessageWithParent/);
  assert.deepEqual(await h.outbox.entries(), []);
});

test('reconnect replays retained deltas in sequence with the renewed fence', async () => {
  const h = await harness();
  await h.outbox.enqueue(chat(), id(), 'passive');
  await h.outbox.enqueue(message, id(), 'signer');
  await connect(h);
  h.sockets[0].drop();
  h.clock.runNext();
  h.sockets[1].open();
  h.sockets[1].receive(session({
    connection_id: '10000000-0000-4000-8000-000000000099',
    fencing_token: 'fence-99',
  }));
  await new Promise((resolve) => setImmediate(resolve));
  const deltas = h.sockets[1].sent.map(JSON.parse).filter((frame) => frame.type === 'ingest.delta');
  assert.deepEqual(deltas.map((frame) => frame.payload.source_seq), [1, 2]);
  assert.ok(deltas.every((frame) => frame.payload.fencing_token === 'fence-99'));
  assert.deepEqual(deltas.map((frame) => frame.payload.acquisition_origin), ['passive', 'signer']);
});

const changed = { ...message, message: { ...message.message, text: 'Changed' } };
const coverage = () => ({ type: 'coverage.observed', evidence: {
  type: 'generation.started', generation_id: id(), as_of: '2026-07-19T08:00:00Z', authorization_revision: 'consent-1',
} });
const snapshotSession = options => session({ resume_action: 'snapshot_required', ...options });
const sent = h => h.sockets[0].sent.map(JSON.parse).slice(1).map(frame => frame.payload);

async function progress(h, snapshotId, next, committed = false, checkpoint = 0) {
  h.sockets[0].receive(ack({
    committed: checkpoint,
    snapshotId,
    progress: { snapshot_id: snapshotId, next_expected_chunk_index: next, committed },
  }));
  await h.client.delivery;
  assert.deepEqual(h.errors, []);
}

test('first baseline at zero coalesces session and sync and replays every pending wording once', async () => {
  const h = await harness();
  await h.outbox.enqueueMessageWithParent(message, chat());
  const second = await h.outbox.enqueue(changed);
  assert.equal(await h.outbox.enqueue(changed), null);
  h.client.start();
  h.sockets[0].open();
  h.sockets[0].receive(snapshotSession());
  h.sockets[0].receive(syncRequired({ reason: 'missing_checkpoint' }));
  await h.client.delivery;
  const [begin] = sent(h);
  assert.deepEqual(sent(h).map(frame => frame.frame_kind), ['begin']);
  assert.equal(begin.through_seq, 0);
  assert.equal(begin.chunk_count, 0);
  await h.client.captureDelta(chat('chat-2'));
  assert.equal(sent(h).length, 1);

  await assert.rejects(h.outbox.acknowledge(5), /exceeds/);
  await assert.rejects(h.outbox.acknowledge(5, begin.snapshot_id, {
    snapshot_id: begin.snapshot_id, next_expected_chunk_index: 0, committed: false,
  }), /exceeds/);
  await progress(h, begin.snapshot_id, 0, false, 3);
  assert.equal(h.client.identity.lastAcknowledgedSourceSeq, 0);
  assert.equal((await h.outbox.entries()).length, 4);
  await progress(h, begin.snapshot_id, 0);
  assert.deepEqual(sent(h).map(frame => frame.frame_kind), ['begin', 'commit']);
  await progress(h, begin.snapshot_id, 0, true);
  assert.deepEqual(sent(h).slice(2).map(frame => frame.source_seq), [1, 2, 3, 4]);
  assert.deepEqual(sent(h).slice(2).map(frame => frame.change), [chat(), message, changed, chat('chat-2')]);
  assert.equal(sent(h)[4].event_id, second.event_id);
});

test('a session checkpoint trims lost acknowledgements without a local manifest, but never beyond local capture', async () => {
  const storage = new InMemoryIngestionStorage();
  const h = await harness(storage);
  await h.outbox.enqueueMessageWithParent(message, chat());
  await h.outbox.enqueue(changed);
  const ahead = await harness(storage);
  await connect(ahead, session({ committed_source_seq: 4 }));
  assert.match(ahead.errors[0].message, /exceeds/);
  assert.equal(ahead.client.session, null);
  assert.equal((await ahead.outbox.entries()).length, 3);

  await connect(h, session({ committed_source_seq: 2 }));
  assert.equal(h.client.identity.lastAcknowledgedSourceSeq, 2);
  assert.deepEqual(sent(h).map(frame => frame.source_seq), [3]);
  assert.deepEqual((await h.outbox.entries()).map(item => item.change), [changed]);
  assert.equal(await h.outbox.currentSnapshotManifest(), null);
});

test('both before and after a failed commit the encrypted stores contain only still-pending bodies', async () => {
  const storage = createIndexedDbIngestionStorage(new FakeIndexedDb(), {
    creatorAccountId: ACCOUNT, databaseName: 'fictional-recovery', encryptionKey: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
  });
  const h = await harness(storage);
  const stores = Object.values(INGESTION_STORES);
  async function locations(needle) {
    return storage.runTransaction('readonly', stores, async tx => {
      const hits = [];
      for (const store of stores) if (JSON.stringify(await tx.getAll(store)).includes(needle)) hits.push(store);
      return hits;
    });
  }
  await h.outbox.enqueueMessageWithParent(message, chat());
  await h.outbox.enqueue(changed);
  await h.outbox.acknowledge(1);
  const manifest = await h.outbox.createSnapshot();
  assert.deepEqual(await locations('Hello'), ['pending_bodies']);
  assert.deepEqual(await locations('Changed'), ['pending_bodies']);
  await h.outbox.enqueue({ type: 'message.delete', chat_id: 'chat-1', message_id: 'message-1' });
  await h.outbox.prepareSnapshot();
  assert.deepEqual(await locations('Hello'), []);
  assert.deepEqual(await locations('Changed'), []);
  assert.deepEqual((await h.outbox.entries()).map(item => item.change.type), Array(3).fill('message.delete'));
  await assert.rejects(h.outbox.acknowledge(2, manifest.snapshot_id, {
    snapshot_id: manifest.snapshot_id, next_expected_chunk_index: 1, committed: true,
  }), /does not cover/);
  assert.deepEqual(await locations('Hello'), []);
  await h.outbox.reconcileCheckpoint(2);
  assert.deepEqual(await locations('Hello'), []);
  assert.deepEqual(await locations('Changed'), []);
  const restarted = await harness(storage);
  await restarted.outbox.acknowledge(4);
  const baseline = await restarted.outbox.prepareSnapshot();
  assert.deepEqual(baseline.record_counts, { chats: 1, messages: 1, coverage_evidence: 0 });
  assert.deepEqual((await restarted.outbox.snapshotChunkFrame(1)).records, [
    { tombstone: true, message_id: 'message-1', chat_id: 'chat-1' },
  ]);
  assert.deepEqual(await locations('Hello'), []);
  assert.deepEqual(await locations('Changed'), []);
});

test('a failed prefix commit cannot separate confirmed parents from the queue', async () => {
  for (const boundary of [1, 2, 3, 4]) {
    const storage = new InMemoryIngestionStorage();
    const h = await harness(storage);
    await h.outbox.enqueueMessageWithParent(message, chat());
    storage.failNextWriteTransactionAfter(boundary);
    await assert.rejects(h.outbox.acknowledge(2), /Injected/);
    const restarted = await harness(storage);
    assert.deepEqual((await restarted.outbox.entries()).map(item => item.change), [chat(), message]);
    assert.equal(restarted.outbox.identityState().acknowledged_source_seq, 0);
    assert.equal(storage.stores.get('confirmed_chats').size, 0);
    await restarted.outbox.acknowledge(2);
    assert.equal(storage.stores.get('outbox').size, 0);
    assert.equal(storage.stores.get('confirmed_chats').size, 1);
  }
});

test('a matching interrupted stage resumes at the requested chunk, while a stale stage is replaced by name', async () => {
  const storage = new InMemoryIngestionStorage();
  const h = await harness(storage);
  await h.outbox.enqueue(chat());
  await h.outbox.acknowledge(1);
  const pending = await h.outbox.createSnapshot();
  await h.outbox.enqueue(message);
  const newer = chat();
  newer.chat.updated_at = '2026-07-20T08:00:00Z';
  await h.outbox.enqueue(newer);
  const stale = id();
  await connect(h, snapshotSession({ committed_source_seq: 1, pending_snapshot_id: stale }));
  assert.equal(sent(h)[0].replaces_snapshot_id, stale);
  assert.equal(sent(h)[0].snapshot_id, pending.snapshot_id);
  await progress(h, pending.snapshot_id, 0, false, 1);
  assert.deepEqual(sent(h)[1].records, [{ tombstone: false, chat: chat().chat }]);
  h.sockets[0].drop();
  const restart = await harness(storage);
  await connect(restart, snapshotSession({
    committed_source_seq: 1, pending_snapshot_id: pending.snapshot_id, next_expected_chunk_index: 1,
  }));
  assert.deepEqual(sent(restart).map(frame => frame.frame_kind), ['commit']);
  await progress(restart, pending.snapshot_id, 1, true, 1);
  assert.deepEqual(sent(restart).slice(1).map(frame => frame.change), [message, newer]);
});

test('restore from 100 to 70 freezes obsolete evidence and keeps pending 101, request limits and removals', async () => {
  const storage = new InMemoryIngestionStorage();
  const before = await harness(storage);
  const box = before.outbox;
  await box.enqueueMessageWithParent(message, chat());
  const removed = { type: 'message.delete', chat_id: 'chat-1', message_id: 'removed' };
  await box.enqueue(removed);
  for (let n = 4; n < 100; n++) await box.enqueue(chat(`chat-${n}`));
  await box.enqueue(coverage(), id(), 'signer');
  await box.acknowledge(100);
  await box.updateAcquisitionState(state => { state.used = 5; state.rpc_not_before = 12345; });
  const staleJob = { job_id: 'stale', account_epoch: 1, kind: 'conversation' };
  await box.saveHistoryJob(staleJob);
  const later = { ...message, message: { ...message.message, message_id: 'later', text: 'Pending' } };
  const pending = await box.enqueue(later);
  assert.equal(pending.source_seq, 101);
  const h = await harness(storage);
  await connect(h, snapshotSession({ committed_source_seq: 70 }));
  const [begin] = sent(h);
  assert.equal(begin.through_seq, 100);
  assert.equal(begin.discard_coverage_through_seq, 101);
  assert.deepEqual(begin.record_counts, { chats: 97, messages: 1, coverage_evidence: 0 });
  assert.equal(h.outbox.identityState().entity_counts.coverage_evidence, 0);
  assert.equal(h.outbox.identityState().account_epoch, 2);
  assert.equal(h.client.identity.accountEpoch, 2);
  const jobs = await h.outbox.historyJobs();
  assert.equal(jobs.length, 1);
  assert.equal(jobs[0].kind, 'catchup_control');
  assert.equal(jobs[0].recovering, true);
  assert.equal(jobs[0].used, 5);
  assert.equal(jobs[0].rpc_not_before, 12345);
  await assert.rejects(h.outbox.saveHistoryJob(staleJob), /epoch/);
  await assert.rejects(h.outbox.enqueue({ ...message, message: { ...message.message, message_id: 'removed' } }),
    error => error.code === 'tombstone_revive');
  assert.equal(await h.outbox.enqueue(later), null);
  await h.outbox.saveHistoryJob({ job_id: 'fresh', kind: 'conversation', conversation_id: 'chat-1',
    account_epoch: 2, lease_token: 'fresh', required_heads: ['message-1'] });
  const page = { jobId: 'fresh', expectedAccountEpoch: 2, expectedLeaseToken: 'fresh', jobPatch: { phase: 'complete' } };
  await assert.rejects(h.outbox.commitPage(page), error => error.code === 'missing_head');
  const reread = await h.outbox.commitPage({ ...page, changes: [message] });
  assert.equal(reread.items[0].source_seq, 102);
  await progress(h, begin.snapshot_id, 0, false, 70);
  await progress(h, begin.snapshot_id, 1, false, 70);
  assert.deepEqual(sent(h)[2].records, [{ tombstone: true, message_id: 'removed', chat_id: 'chat-1' }]);
  h.sockets[0].drop();

  const restart = await harness(storage);
  await connect(restart, snapshotSession({
    committed_source_seq: 70, pending_snapshot_id: begin.snapshot_id, next_expected_chunk_index: 2,
  }));
  assert.equal(restart.outbox.identityState().account_epoch, 2);
  assert.equal((await restart.outbox.currentSnapshotManifest()).discard_coverage_through_seq, 101);
  assert.deepEqual(sent(restart).map(frame => frame.frame_kind), ['commit']);
  await progress(restart, begin.snapshot_id, 2, true, 100);
  assert.deepEqual(sent(restart).slice(1).map(frame => frame.change), [later, message]);
  assert.equal(sent(restart)[1].event_id, pending.event_id);
  assert.equal(restart.outbox.identityState().acknowledged_source_seq, 100);
});

test('refused coverage repair consumes exactly the first queued event and replays later changes', async () => {
  const h = await harness();
  await h.outbox.enqueue(chat());
  await h.outbox.acknowledge(1);
  await h.outbox.enqueue(coverage(), id(), 'signer');
  await h.outbox.enqueue(message);
  await h.outbox.enqueue(changed);
  await h.outbox.enqueue(coverage(), id(), 'signer');
  await connect(h, session({ committed_source_seq: 1 }));
  const sync = syncRequired({ reason: 'invariant_failed', expected_next_source_seq: 2 });
  h.sockets[0].receive(sync);
  h.sockets[0].receive(sync);
  await h.client.delivery;
  const begin = sent(h).at(-1);
  assert.equal(begin.through_seq, 2);
  assert.equal(begin.discard_coverage_through_seq, 5);
  assert.equal(sent(h).filter(frame => frame.frame_kind === 'begin').length, 1);
  await progress(h, begin.snapshot_id, 0, false, 1);
  await progress(h, begin.snapshot_id, 1, false, 1);
  assert.equal((await h.outbox.entries()).length, 4);
  await progress(h, begin.snapshot_id, 1, true, 2);
  assert.deepEqual(sent(h).slice(-3).map(frame => frame.source_seq), [3, 4, 5]);
  assert.deepEqual((await h.outbox.entries()).map(entry => entry.source_seq), [3, 4, 5]);
  await assert.rejects(h.outbox.reconcileCheckpoint(2, { refusedCoverage: true }), /refused coverage/);
});

test('a refusal interrupted before begin is proved again unless superseded by a rollback', async () => {
  const storage = new InMemoryIngestionStorage();
  const h = await harness(storage);
  await h.outbox.enqueue(chat());
  await h.outbox.acknowledge(1);
  const refused = await h.outbox.enqueue(coverage(), id(), 'signer');
  const state = await h.outbox.reconcileCheckpoint(1, { refusedCoverage: true });
  const restart = await harness(storage);
  assert.equal(restart.outbox.identityState().entity_counts.coverage_evidence, 0);
  assert.equal((await restart.outbox.historyJob('catchup:control')).recovering, true);
  await connect(restart, session({ committed_source_seq: 1 }));
  assert.equal(sent(restart)[0].event_id, refused.event_id);
  assert.equal(await restart.outbox.currentSnapshotManifest(), null);
  const next = await restart.outbox.reconcileCheckpoint(1, { refusedCoverage: true });
  assert.notEqual(state.pending_snapshot.snapshot_id, next.pending_snapshot.snapshot_id);
  const rollback = await harness(storage);
  await connect(rollback, snapshotSession({ pending_snapshot_id: next.pending_snapshot.snapshot_id }));
  const begin = sent(rollback)[0];
  assert.equal(begin.through_seq, 1);
  assert.equal(begin.replaces_snapshot_id, next.pending_snapshot.snapshot_id);
  assert.equal(begin.discard_coverage_through_seq, 2);
  assert.deepEqual(await rollback.outbox.entries(), [refused]);
});

test('recovery carries active retry deadlines across job pages and preserves the longest pause on another reset', async () => {
  const storage = new InMemoryIngestionStorage();
  const { outbox } = await harness(storage);
  await outbox.enqueue(chat());
  await outbox.acknowledge(1);
  const deadline = Date.parse('2027-01-19T08:01:00Z');
  await storage.runTransaction('readwrite', ['history_jobs'], async tx => {
    for (let i = 0; i < 100; i++) {
      await tx.put('history_jobs', { job_id: `job-${i}`, account_epoch: 1, kind: 'conversation', phase: 'complete',
        next_attempt_at: new Date(deadline + 1).toISOString() });
    }
    await tx.put('history_jobs', { job_id: 'catchup:active', account_epoch: 1, kind: 'catchup',
      phase: 'messages', retry_at: deadline - 2 });
    await tx.put('history_jobs', { job_id: 'signer', account_epoch: 1, kind: 'signing_dependency',
      parameter_wait: { next_attempt_at: deadline - 1 } });
    await tx.put('history_jobs', { job_id: 'waiting', account_epoch: 1, kind: 'conversation',
      phase: 'history', next_attempt_at: new Date(deadline - 3).toISOString() });
    await tx.put('history_jobs', { job_id: 'lookup', account_epoch: 1, kind: 'inventory',
      phase: 'closed', boundary: 'inventory_end', next_attempt_at: new Date(deadline).toISOString() });
  });
  await outbox.reconcileCheckpoint(0);
  assert.equal((await outbox.historyJob('catchup:control')).recovery_not_before, deadline);
  await outbox.reconcileCheckpoint(1);
  await outbox.reconcileCheckpoint(0);
  assert.equal((await outbox.historyJob('catchup:control')).recovery_not_before, deadline);
});

test('a pending same-wording enrichment proves the head but cannot suppress lost evidence after restore', async () => {
  const storage = createIndexedDbIngestionStorage(new FakeIndexedDb(), {
    creatorAccountId: ACCOUNT, databaseName: 'fictional-evidence', encryptionKey: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
  });
  const { outbox } = await harness(storage);
  const sparse = { v: 1, sources: ['passive-message'], basis: 'flag', media_count: 'absent',
    is_from_queue: 'unavailable', changed_at: 'absent', reply: ['null'] };
  const signed = { ...message, message: { ...message.message,
    observation: { ...sparse, sources: ['authenticated-history'], basis: 'participant' },
    event_kind: { context: { account_id: ACCOUNT, conversation_id: 'chat-1' } } } };
  const passive = { ...message, message: { ...message.message, observation: sparse } };
  await outbox.saveHistoryJob({ job_id: 'old:inventory', kind: 'inventory', account_epoch: 1, lease_token: 'lease' });
  await outbox.commitPage({ jobId: 'old:inventory', expectedAccountEpoch: 1, expectedLeaseToken: 'lease',
    changes: Array.from({ length: 98 }, (_, index) => chat(`chat-${index + 1}`)) });
  assert.equal((await outbox.enqueue(signed, id(), 'signer')).source_seq, 99);
  await outbox.enqueue(chat('last'));
  await outbox.acknowledge(100);
  assert.equal((await outbox.enqueue(passive)).source_seq, 101);
  assert.equal(await outbox.enqueue(signed, id(), 'signer'), null);
  const receipt = () => storage.runTransaction('readonly', ['messages'], tx => tx.get('messages', 'message-1'));
  assert.equal((await receipt()).evidence_since_seq, 99);

  const restarted = (await harness(storage)).outbox;
  await restarted.reconcileCheckpoint(70);
  await restarted.prepareSnapshot();
  await restarted.saveHistoryJob({ job_id: 'new:conversation:chat-1', kind: 'conversation', conversation_id: 'chat-1',
    account_epoch: 2, lease_token: 'lease', required_heads: ['message-1'] });
  await restarted.commitPage({ jobId: 'new:conversation:chat-1', expectedAccountEpoch: 2, expectedLeaseToken: 'lease',
    jobPatch: { phase: 'complete' } });
  await assert.rejects(restarted.enqueue({ ...message, message: { ...message.message, chat_id: 'different' } }),
    error => error.code === 'material_conflict');
  assert.equal((await restarted.enqueue(signed, id(), 'signer')).source_seq, 102);
  assert.equal(await restarted.enqueue(signed, id(), 'signer'), null);
  assert.deepEqual((await restarted.entries()).map(item => item.change), [passive, signed]);
  const fresh = await receipt();
  assert.equal(fresh.evidence_since_seq, undefined);
  assert.deepEqual(fresh.observation.sources, ['authenticated-history']);
  assert.equal((await restarted.enqueue(passive)).source_seq, 103);
  assert.equal((await receipt()).evidence_since_seq, 102);
  assert.equal((await restarted.enqueue(changed)).source_seq, 104);
  assert.equal((await receipt()).evidence_since_seq, undefined);
});

const observed = messageId => ({ ...message, message: { ...message.message, message_id: messageId } });
const historyStart = (generationId, conversationId = 'chat-1') => ({
  type: 'conversation.history_started', conversation_id: conversationId, generation_id: generationId,
  earliest_observed_at: null, observed_at: '2026-07-20T08:01:00Z',
});
const gap = (storage, chatId = 'chat-1') =>
  storage.runTransaction('readonly', ['recovery_gaps'], tx => tx.get('recovery_gaps', chatId));

test('a missing middle message withholds the start for its chat across scan failure, restart and overlapping restores', async () => {
  const storage = new InMemoryIngestionStorage();
  const { outbox } = await harness(storage);
  await outbox.enqueue(chat());
  await outbox.enqueue(chat('unaffected'));
  for (let n = 3; n <= 100; n++) {
    await outbox.enqueue([69, 71, 72, 100].includes(n) ? observed(`m-${n}`) : chat(`chat-${n}`));
  }
  await outbox.acknowledge(100);
  const original = await outbox.reconcileCheckpoint(70);
  const initial = await outbox.buildNextSnapshotChunk();
  assert.equal(initial.chunk.entity_kind, 'chat');
  const job = { job_id: 'fresh:conversation:chat-1', kind: 'conversation', conversation_id: 'chat-1',
    account_epoch: 2, lease_token: 'fresh', cursor: 'page' };
  await outbox.saveHistoryJob(job);
  const page = { jobId: job.job_id, expectedAccountEpoch: 2, expectedLeaseToken: job.lease_token,
    boundary: 'history_start', jobPatch: { phase: 'complete' }, evidence: [historyStart(id())] };
  await assert.rejects(outbox.commitPage({ ...page, changes: [observed('m-100')] }),
    error => error.code === 'recovery_in_progress');
  assert.equal((await outbox.historyJob(job.job_id)).cursor, 'page');
  assert.equal((await outbox.entries()).length, 0);
  assert.equal((await outbox.enqueue(observed('m-100'))).source_seq, 101);
  storage.failNextWriteTransactionAfter(3);
  await assert.rejects(outbox.buildNextSnapshotChunk(), /Injected/);
  assert.equal(await gap(storage), undefined);
  const resumed = (await harness(storage)).outbox;
  const manifest = await resumed.prepareSnapshot();
  assert.equal(manifest.snapshot_id, original.pending_snapshot.snapshot_id);
  assert.deepEqual(await gap(storage), { chat_id: 'chat-1', missing_count: 2 });

  // Restoring an even older checkpoint must rescan receipts already passed by
  // the previous cursor. The same two gaps must not be counted twice.
  await resumed.reconcileCheckpoint(68, { stagedId: manifest.snapshot_id });
  const older = await resumed.prepareSnapshot();
  assert.notEqual(older.snapshot_id, manifest.snapshot_id);
  assert.equal(older.rollback_checkpoint, 68);
  assert.equal((await gap(storage)).missing_count, 3);
  await resumed.acknowledge(100, older.snapshot_id, {
    snapshot_id: older.snapshot_id, next_expected_chunk_index: older.chunk_count, committed: true,
  });
  const generation = id();
  const start = historyStart(generation);
  const head = { type: 'conversation.head_reconciled', generation_id: generation, conversation_id: 'chat-1',
    reconciled_through: '2026-07-20T08:01:00Z' };
  await resumed.saveHistoryJob({ ...job, account_epoch: 3 });
  const completed = await resumed.commitPage({ ...page, expectedAccountEpoch: 3,
    changes: [observed('m-69'), observed('m-100')], evidence: [head, start] });
  assert.equal(completed.job.phase, 'complete');
  assert.deepEqual(completed.items.map(item => item.change.type), ['message.upsert', 'coverage.observed']);
  assert.deepEqual(await resumed.coverageEvidenceForGeneration(generation), [head]);
  const unavailable = await resumed.enqueue({ type: 'coverage.observed', evidence: {
    ...head, generation_id: id(), reconciled_through: null, unread_reason: 'gone',
  } });
  assert.equal(unavailable.change.evidence.unread_reason, 'refused', 'a missing chat cannot leave the coverage count');
  assert.equal((await gap(storage)).missing_count, 2);
  assert.ok(await resumed.enqueue({ type: 'coverage.observed', evidence: historyStart(generation, 'unaffected') }));
  await resumed.enqueue({ type: 'message.delete', message_id: 'm-71', chat_id: 'chat-1' });
  assert.equal(await resumed.enqueue({ type: 'message.delete', message_id: 'm-71', chat_id: 'chat-1' }), null);
  assert.equal((await gap(storage)).missing_count, 1);
  assert.equal(await resumed.enqueue({ type: 'coverage.observed', evidence: start }), null);
  await resumed.enqueue(observed('m-72'));
  assert.equal(await gap(storage), undefined);
  assert.equal(await resumed.enqueue(observed('m-72')), null);
  assert.equal((await resumed.coverageEvidenceForGeneration(generation)).some(
    item => item.type === start.type && item.conversation_id === start.conversation_id), false);
  assert.ok(await resumed.enqueue({ type: 'coverage.observed', evidence: historyStart(id()) }));
});

test('missing counts survive encrypted chat updates and clear on a final reread in the boundary transaction', async () => {
  const storage = createIndexedDbIngestionStorage(new FakeIndexedDb(), {
    creatorAccountId: ACCOUNT, databaseName: 'fictional-gaps', encryptionKey: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
  });
  const { outbox } = await harness(storage);
  await outbox.enqueueMessageWithParent(message, chat());
  await outbox.acknowledge(2);
  await outbox.reconcileCheckpoint(1);
  const manifest = await outbox.prepareSnapshot();
  await outbox.acknowledge(2, manifest.snapshot_id, {
    snapshot_id: manifest.snapshot_id, next_expected_chunk_index: manifest.chunk_count, committed: true,
  });
  const newer = chat();
  newer.chat.updated_at = '2026-07-20T08:00:00Z';
  await outbox.enqueue(newer);
  await outbox.acknowledge(3);
  const fresh = (await harness(storage)).outbox;
  assert.equal((await gap(storage)).missing_count, 1);
  assert.equal(await fresh.enqueue({ type: 'coverage.observed', evidence: historyStart(id()) }), null);
  const jobId = 'next:conversation:chat-1';
  await fresh.saveHistoryJob({ job_id: jobId, kind: 'conversation', account_epoch: 2,
    conversation_id: 'chat-1', lease_token: 'lease' });
  const result = await fresh.commitPage({ jobId, expectedAccountEpoch: 2, expectedLeaseToken: 'lease',
    changes: [message], evidence: [historyStart(id())], boundary: 'history_start', jobPatch: { phase: 'complete' } });
  assert.deepEqual(result.items.map(item => item.change.type), ['message.upsert', 'coverage.observed']);
  assert.equal(await gap(storage), undefined);
});

test('an acknowledgement committed while the socket closes forces a fresh hello before rollback', async () => {
  const storage = new InMemoryIngestionStorage();
  const h = await harness(storage);
  for (let n = 1; n <= 100; n++) await h.outbox.enqueue(chat(`chat-${n}`));
  await h.outbox.acknowledge(99);
  await connect(h, session({ committed_source_seq: 99 }));
  const committed = Promise.withResolvers(), release = Promise.withResolvers();
  const run = storage.runTransaction.bind(storage);
  storage.runTransaction = async (mode, stores, ...rest) => {
    const result = await run(mode, stores, ...rest);
    if (mode === 'readwrite' && stores.includes('outbox')) {
      storage.runTransaction = run;
      committed.resolve();
      await release.promise;
    }
    return result;
  };
  h.sockets[0].receive(ack({ committed: 100 }));
  await committed.promise;
  h.sockets[0].drop();
  h.clock.runNext();
  h.sockets[1].open();
  assert.equal(JSON.parse(h.sockets[1].sent[0]).payload.last_acknowledged_source_seq, 99);
  h.sockets[1].receive(snapshotSession({ committed_source_seq: 70 }));
  release.resolve();
  await h.client.delivery;
  assert.equal(h.sockets[1].sent.length, 1);
  assert.equal(h.sockets[1].readyState, 3);
  assert.equal(await h.outbox.currentSnapshotManifest(), null);
  h.clock.runNext();
  h.sockets[2].open();
  assert.equal(JSON.parse(h.sockets[2].sent[0]).payload.last_acknowledged_source_seq, 100);
  h.sockets[2].receive(snapshotSession({ committed_source_seq: 70 }));
  await h.client.delivery;
  assert.deepEqual(h.errors, []);
  assert.equal(JSON.parse(h.sockets[2].sent[1]).payload.through_seq, 100);
});
