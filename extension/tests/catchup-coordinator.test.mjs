import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { closedInventory, traversalConfiguration, TRAVERSAL_ACCOUNT } from './signer-traversal-scenario.mjs';
import { cursorAt } from './message-site.mjs';
import { marked } from './unread-marks.mjs';
import { normalizeSignerMessage } from '../transport/read-only-signer-normalization.mts';
import { conversationJob, HistoryAcquisitionCoordinator } from '../transport/read-only-history-coordinator.mts';
import { coordinateAcquisition } from '../transport/catchup-coordinator.mts';
import { ReadOnlyAgentWebSocketClient } from '../transport/read-only-agent-websocket.mts';
import { parseAgentToBrainMessage } from '../protocol/read-only.mts';
import { FakeIndexedDb } from './fake-indexeddb.mjs';
import { createReadOnlyIndexedDbIngestionStorage } from '../transport/read-only-indexeddb-ingestion-storage.mts';
import { ConsentController } from '../runtime/consent-controller.mts';
import { CONNECTION_RECONCILE_ALARM, CONNECTION_RECONCILE_PERIOD_MINUTES } from '../runtime/recovery-backoff.mts';

const START = Date.parse('2026-09-29T12:00:00Z');
const stamp = (offset = 0) => new Date(START + offset).toISOString();
const conversation = (id, head = undefined) => ({ id, platform_user_id: id, display_name: null,
  updated_at: stamp(), ...(head === undefined ? {} : { head_sent_at: head, head_message_id: `m${id}` }) });
const message = (id, chat = '101', offset = -60_000) => ({ id, chat_id: chat,
  sender_platform_user_id: chat, text: 'Synthetic', sent_at: stamp(offset), direction: 'inbound' });
const page = (operation, items, continuation = null) => ({ success: true, operation,
  data: { items, continuation, boundary: continuation === null ? operation === 'conversations' ? 'inventory_end' : 'history_start' : null } });
const observing = () => ({ observing: true, reason: 'ok', runnable: true,
  tabs: { armed: 1, frozen: 0, discarded: 0 }, page_socket_open: true,
  drops: { expired: 0, rejected: 0 } });

async function rig({ list = [conversation('101')], messages = { '101': [message('m101')] },
  kind = 'catch_up', budget = 50, cap = 1000, read, rpc, existing = list, initial = false,
  Outbox = DurableIngestOutbox, storage = new InMemoryIngestionStorage() } = {}) {
  const { CatchupCoordinator } = await import('../transport/catchup-coordinator.mts');
  const outbox = new Outbox({ storage, creatorAccountId: TRAVERSAL_ACCOUNT });
  await outbox.initialize();
  const r = { storage, outbox, clock: START, calls: [], rpcs: [], state: observing(),
    config: traversalConfiguration({ pages_per_wake: budget, page_size: 100 }),
    session: { creator_account_id: TRAVERSAL_ACCOUNT, applied_config_revision: 'synthetic-config-v1',
      config_auth_ticket: 'synthetic', agent_installation_id: crypto.randomUUID() } };
  r.grant = { result: 'granted', check_id: crypto.randomUUID(), kind, gap_epoch: 1,
    owed_chats: [],
    uncertain_since: stamp(), granted_at: stamp(), blind: false, page_budget: 200,
    lease_expires_at: stamp(300_000), resume: false };
  if (!initial) {
    r.inventory = await closedInventory(outbox);
    for (const chat of existing) {
      const job = conversationJob(r.inventory, { chat_id: chat.id, platform_user_id: chat.platform_user_id,
        updated_at: chat.updated_at }, r.inventory.lease_token);
      await outbox.saveHistoryJob({ ...job, phase: 'complete', head_reconciled: true, boundary: 'history_start' });
    }
  }
  r.create = (workerInstanceId = crypto.randomUUID()) => new CatchupCoordinator({ outbox, clock: () => r.clock, dailyCap: cap,
    configuration: () => r.config, session: () => r.session, captureState: async () => r.state,
    workerInstanceId, delay: async () => {},
    signer: { read: marked(async request => {
      r.calls.push({ operation: request.operation, cursor: request.parameters.query.cursor,
        chat: request.parameters.conversationId });
      if (read) return read(request, r);
      return page(request.operation, request.operation === 'conversations' ? list : messages[request.parameters.conversationId]);
    }) },
    rpc: async (operation, request, { signal }) => {
      signal.throwIfAborted();
      r.rpcs.push({ operation, ...structuredClone(request) });
      if (rpc) return rpc(operation, request, r);
      if (operation === 'capture.state.report') return { acknowledged_seq: request.report_seq };
      return { ...r.grant, resume: request.active_check_id !== null,
        lease_expires_at: new Date(r.clock + 300_000).toISOString() };
    },
  });
  r.coordinator = r.create();
  r.job = () => outbox.historyJob('catchup:active');
  r.evidence = async (type) => (await outbox.entries()).filter(e => e.change.evidence?.type === type).map(e => e.change.evidence);
  r.ids = async () => [...storage.stores.get('messages').keys()].sort();
  r.passive = (value) => outbox.enqueue(normalizeSignerMessage(value, {
    observedAt: stamp(), creatorPlatformId: '9001', conversationId: value.chat_id }));
  r.history = (read, options = {}) => new HistoryAcquisitionCoordinator({ outbox, clock: () => r.clock,
    configuration: () => r.config, session: () => r.session, now: () => new Date(r.clock).toISOString(),
    delay: async () => {}, signer: { read: marked(read) }, ...options });
  return r;
}

// The controller that hears the browser's events, with the coordinated history as its runtime's.
function listen(r, options = {}) {
  const history = coordinateAcquisition({ async wake() {} }, r.coordinator);
  const messages = [], alarms = [], event = { addListener() {} };
  const chromeApi = {
    runtime: { id: 'synthetic-extension-id', onMessage: { addListener: fn => messages.push(fn) } },
    storage: { local: { async get() { return {}; }, async set() {} } }, scripting: {},
    permissions: { onAdded: event, onRemoved: event }, alarms: { onAlarm: { addListener: fn => alarms.push(fn) } },
  };
  new ConsentController({
    chromeApi, runtime: { async start() {}, history },
    adapter: { async loadBrainBinding() {}, async clearBrainBinding() {} },
    provisioningIdentityBridge: { register() {} },
    previewMetrics: { async record() {}, async summary() { return {}; }, async clear() {}, async prune() {} },
    clearLocalData: async () => {},
    activeModeAuthorization: {
      async authorizeTransition() { return true; }, async authorizeResume() { return true; },
      async reconcileActiveMode() { return true; },
    },
    ...options,
  }).register();
  return {
    message: messages[0], sender: { id: chromeApi.runtime.id, frameId: 0, url: 'https://onlyfans.com/chats' },
    // The runtime hears the same alarm and wakes the history once its connection is confirmed.
    async alarm(seconds) {
      r.clock = START + seconds * 1_000;
      for (const listener of alarms) listener({ name: CONNECTION_RECONCILE_ALARM });
      await r.coordinator.notificationReporting;
      await history.wake();
    },
  };
}
const reportsOf = r => r.rpcs.filter(value => value.operation === 'capture.state.report');

test('250 chats use the exact initial, quiet, interrupted catch-up and single-arrival budgets', async () => {
  const list = Array.from({ length: 250 }, (_, i) => conversation(String(1000 + i), stamp(-1_800_000)));
  const read = q => {
    if (q.operation === 'identity') return { success: true, operation: q.operation, data: { id: '9001' } };
    if (q.operation === 'message-page') {
      const id = q.parameters.conversationId;
      return page(q.operation, [message(`m${id}`, id)]);
    }
    const offset = Number(q.parameters.query.cursor);
    return page(q.operation, list.slice(offset, offset + 100), offset + 100 < list.length ? String(offset + 100) : null);
  };
  const r = await rig({ initial: true, budget: 2, read });
  const history = () => r.history(q => {
    r.calls.push({ operation: q.operation, chat: q.parameters.conversationId });
    return read(q);
  });
  const assertRequests = (identity, inventory, messages) => {
    const calls = r.calls.splice(0);
    assert.deepEqual(['identity', 'conversations', 'message-page'].map(op => calls.filter(c => c.operation === op).length),
      [identity, inventory, messages]);
    assert.equal(new Set(calls.filter(c => c.chat).map(c => c.chat)).size, messages);
  };
  const acknowledge = () => r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
  const first = history();
  for (let minute = 0; minute < 127; minute++) {
    await first.wake();
    r.clock += 60_000;
    await acknowledge();
  }
  assertRequests(1, 3, 250);
  first.stop();
  await history().wake();
  assertRequests(0, 0, 0);

  for (let hour = 1; hour <= 24; hour++) {
    r.clock += 3_600_000;
    r.grant.check_id = crypto.randomUUID();
    r.grant.kind = hour === 24 ? 'catch_up' : 'canary';
    await r.coordinator.wake();
    if (hour === 24) { r.clock += 60_000; await r.coordinator.wake(); }
    assert.equal((await r.job()).phase, 'completed');
    await acknowledge();
  }
  assertRequests(0, 26, 0);

  for (const chat of list.slice(0, 50)) chat.head_sent_at = stamp();
  r.grant.check_id = crypto.randomUUID();
  for (let minute = 0; minute < 27; minute++) {
    r.clock += 60_000;
    if (minute === 12) {
      r.coordinator.stop();
      r.clock += 3_600_000;
      r.coordinator = r.create();
    }
    await r.coordinator.wake();
    await acknowledge();
  }
  assert.equal((await r.job()).phase, 'completed');
  assert.ok(r.rpcs.some(req => req.trigger === 'renew' && req.active_check_id === r.grant.check_id));
  assertRequests(0, 3, 50);
  r.coordinator.stop();

  const later = history();
  for (const [id, listed, expected] of [['new', true, 1], ['omitted', false, 3]]) {
    await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: id, record_kind: 'placeholder',
      platform_user_id: null, display_name: null, updated_at: null } });
    if (listed) list.unshift(conversation(id));
    for (let i = 0; i < 2; i++) { r.clock += 60_000; await later.wake(); }
    assertRequests(0, expected, 1);
    assert.equal((await r.evidence('conversation.history_started')).at(-1).conversation_id, id);
    assert.equal((await r.evidence('generation.started')).length, 0);
  }
  later.stop();
});

test('an hour offline after 20 minutes preserves all 37 finished conversations', async () => {
  const r = await rig({ initial: true, budget: 2 });
  let minute = 0;
  const reads = { identity: 0, conversations: 0, failed: 0, messages: 0 };
  const complete = new Set();
  const history = r.history(q => {
    if (q.operation === 'identity') {
      reads.identity++;
      return { success: true, operation: q.operation, data: { id: '9001' } };
    }
    if (q.operation === 'conversations') {
      reads.conversations++;
      const offset = Number(q.parameters.query.cursor);
      return page(q.operation, Array.from({ length: Math.min(100, 250 - offset) }, (_, i) =>
        conversation(String(1000 + offset + i))), offset < 200 ? String(offset + 100) : null);
    }
    if (minute >= 20 && minute < 80) {
      reads.failed++;
      return { success: false, response: { failure_code: 'network_error' } };
    }
    complete.add(q.parameters.conversationId);
    reads.messages++;
    return page(q.operation, []);
  });
  r.config.history_acquisition.retry_limit = 3;
  for (; minute < 240; minute++) {
    r.clock = START + minute * 60_000;
    if (minute === 20 || minute === 80) assert.equal(complete.size, 37);
    try { await history.wake(); }
    catch (error) {
      assert.ok(minute >= 20 && minute < 80);
      assert.match(error.message, /history read failed/);
    }
    await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
    if (complete.size === 250) break;
  }
  assert.equal(complete.size, 250);
  // A quick failure ends the wake. A delayed failure leaves room for a
  // second request in 36 of the 60 offline minutes.
  assert.deepEqual(reads, { identity: 1, conversations: 3, failed: 96, messages: 250 });
});

test('a chat known only to the companion is read by ID once, under the same authorization', async () => {
  const r = await rig({ list: [] });
  r.grant.owed_chats = [{ conversation_id: 'room', platform_user_id: 'peer' }];
  await r.coordinator.wake();
  const request = r.rpcs.find(item => item.operation === 'history.check.begin');
  assert.equal(request.include_owed_chats, true);
  assert.equal(request.coverage_generation_id, r.inventory.generation_id);
  assert.deepEqual(r.calls.map(call => call.operation), ['conversations']);
  const calls = [];
  const history = r.history(q => {
    calls.push([q.operation, q.parameters.conversationId, q.counterpartyId]);
    return page(q.operation, [{ ...message('restored', 'room'), sender_platform_user_id: 'peer' }]);
  });
  await history.wake();
  await history.wake();
  assert.deepEqual(calls, [['message-page', 'room', 'peer']]);
  assert.deepEqual(await r.ids(), ['restored']);
  assert.equal((await r.evidence('conversation.history_started')).length, 1);
  assert.equal((await r.evidence('inventory.member')).length, 1);
  assert.equal((await r.evidence('generation.started')).length, 0);
});

for (const [statuses, verdict] of [[[404, 410], 'gone'], [[410, 403], 'refused'], [[503], 'refused']]) {
  test(`one chat with HTTP ${statuses} has four quick attempts, bounded daily retries and recovery`, async () => {
    const r = await rig({ list: [], budget: 2 });
    r.config.history_acquisition.retry_limit = 3;
    await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: 'missing', record_kind: 'full',
      platform_user_id: 'peer', display_name: null, updated_at: stamp() } });
    const attempts = [];
    let restored = false;
    const read = q => {
      attempts.push([q.operation, q.parameters.conversationId, q.parameters.query.cursor]);
      return restored ? page(q.operation, [])
        : { success: false, response: { status: statuses[(attempts.length - 1) % statuses.length] } };
    };
    const job = () => r.outbox.historyJob(`${r.inventory.generation_id}:conversation:missing`);
    const run = async () => {
      const history = r.history(read);
      if (attempts.length < 3) await assert.rejects(history.wake(), /history read failed/);
      else await history.wake();
      history.stop();
    };
    for (let i = 0; i < 4; i++) {
      r.clock = START + i * 60_000;
      await run();
    }
    assert.equal((await r.evidence('conversation.head_reconciled')).at(-1).unread_reason, verdict);
    for (const delay of [4, 8, 16, 32, 64, 128, 256, 512, 1024, 1440]) {
      const before = attempts.length;
      const retryAt = Date.parse((await job()).next_attempt_at);
      assert.equal(retryAt - r.clock, delay * 60_000);
      r.clock = retryAt - 1;
      await run();
      assert.equal(attempts.length, before);
      if (delay === 1024) assert.equal(before, 12, 'first 24 hours');
      if (delay === 1440) { assert.equal(before, 13, 'next 24 hours'); restored = true; }
      r.clock = retryAt;
      await run();
      assert.equal(attempts.length, before + 1);
    }
    assert.equal((await job()).phase, 'complete');
    assert.deepEqual(attempts, Array(14).fill(['message-page', 'missing', cursorAt('missing')]));
    assert.equal((await r.evidence('conversation.head_reconciled')).at(-1).reconciled_through, new Date(r.clock).toISOString());
  });
}

test('a contradiction retries once on a version change and never restarts the inventory', async () => {
  const r = await rig({ list: [] });
  await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: '101', record_kind: 'full',
    platform_user_id: '101', display_name: null, updated_at: stamp() } });
  await r.passive(message('first'));
  const calls = [];
  for (const version of ['1', '1', '2', '2']) {
    const history = r.history(q => {
      calls.push(q.operation);
      return page(q.operation, [{ ...message('first'), sender_platform_user_id: 'other' }]);
    }, { extensionVersion: version });
    await history.wake();
    history.stop();
    r.clock += 86_400_000;
  }
  assert.deepEqual(calls, ['message-page', 'message-page']);
  assert.equal((await r.evidence('conversation.head_reconciled')).at(-1).unread_reason, 'refused');
});

test('a fresh inventory after restore cannot retry a contradiction on the same version', async () => {
  const r = await rig({ list: [] });
  await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: '101', record_kind: 'full',
    platform_user_id: '101', display_name: null, updated_at: stamp() } });
  await r.passive(message('first'));
  const attempts = [];
  const wake = async version => {
    const history = r.history(q => {
      if (q.operation === 'identity') return { success: true, operation: q.operation, data: { id: '9001' } };
      if (q.operation === 'conversations') return page(q.operation, [conversation('101')]);
      attempts.push(version);
      return page(q.operation, [{ ...message('first'), sender_platform_user_id: 'other' }]);
    }, { extensionVersion: version });
    await history.wake();
    history.stop();
    r.clock += 86_400_000;
  };
  await wake('1');
  const confirmed = r.outbox.identityState().last_source_seq;
  await r.outbox.acknowledge(confirmed);
  await r.outbox.reconcileCheckpoint(0);
  const manifest = await r.outbox.prepareSnapshot();
  await r.outbox.acknowledge(confirmed, manifest.snapshot_id, { snapshot_id: manifest.snapshot_id,
    next_expected_chunk_index: manifest.chunk_count, committed: true });
  await wake('1');
  assert.deepEqual(attempts, ['1']);
  await wake('2');
  await wake('2');
  assert.deepEqual(attempts, ['1', '2']);
});

test('a failed check leaves the earliest missing interval to the reading across restarts', async () => {
  const r = await rig({ list: [conversation('101'), conversation('102')], read: q => {
    if (q.operation === 'conversations') return page(q.operation, [conversation('101'), conversation('102')]);
    if (q.parameters.conversationId === '101') return { success: false, response: { status: 403 } };
    return page(q.operation, [message('found', '102')]);
  } });
  await r.coordinator.wake();
  assert.deepEqual(await r.ids(), ['found']);
  const id = `${r.inventory.generation_id}:conversation:101`;
  assert.equal((await r.outbox.historyJob(id)).repair_since, START - 900_000);
  assert.equal((await r.evidence('check.completed')).length, 1);
  await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
  r.coordinator.stop();
  r.coordinator = r.create();
  r.clock += 3_600_000;
  r.grant = { ...r.grant, check_id: crypto.randomUUID(), kind: 'canary', granted_at: stamp(3_600_000) };
  await r.coordinator.wake();
  assert.equal(r.calls.filter(call => call.chat === '101').length, 1, 'canary must leave an owed chat alone');
  r.config.history_acquisition.pages_per_wake = 1;
  const calls = [];
  const read = q => {
    calls.push(q.parameters.query.cursor);
    return q.parameters.query.cursor === cursorAt('101') ? page(q.operation, [message('recent')], cursorAt('101', '20'))
      : page(q.operation, [message('missed'), message('prior', '101', -900_001)], cursorAt('101', '10'));
  };
  for (const phase of ['history', 'complete']) {
    r.clock += 60_000;
    const history = r.history(read);
    await history.wake();
    history.stop();
    assert.equal((await r.outbox.historyJob(id)).phase, phase);
    assert.equal((await r.evidence('conversation.head_reconciled')).length, phase === 'history' ? 0 : 1);
  }
  assert.deepEqual(calls, [cursorAt('101'), cursorAt('101', '20')]);
  assert.deepEqual(await r.ids(), ['found', 'missed', 'prior', 'recent']);
  assert.equal((await r.evidence('conversation.history_started')).length, 0);
  assert.equal((await r.evidence('conversation.head_reconciled'))[0].reconciled_through, new Date(r.clock - 60_000).toISOString());
});

test('a timed-out conversation yields to the next conversation after the quick attempts', async () => {
  const r = await rig({ list: [] });
  r.config.history_acquisition.retry_limit = 3;
  for (const id of ['101', '102']) await r.outbox.enqueue({ type: 'chat.upsert', chat: {
    chat_id: id, record_kind: 'full', updated_at: stamp(), display_name: null, platform_user_id: id,
  } });
  let deadline;
  const calls = [];
  const history = r.history(q => {
    calls.push(q.parameters.conversationId);
    if (q.parameters.conversationId === '101') {
      deadline();
      return new Promise(() => {});
    }
    return page(q.operation, []);
  }, { setTimeoutImpl: callback => { deadline = callback; return 1; }, clearTimeoutImpl() {} });
  for (let i = 0; i < 4; i++) {
    await assert.rejects(history.wake(), { code: 'history_run_deadline' });
    r.clock += 60_000;
  }
  await history.wake();
  assert.deepEqual(calls, ['101', '101', '101', '101', '102']);
  assert.equal((await r.evidence('conversation.history_started'))[0].conversation_id, '102');
  assert.equal((await r.evidence('conversation.head_reconciled'))[0].unread_reason, 'refused');
});

test('a chat arriving before the reading closes joins that same inventory', async () => {
  const r = await rig({ initial: true, budget: 1 });
  const calls = [];
  const history = r.history(q => {
    calls.push(q.parameters.conversationId ?? q.operation);
    if (q.operation === 'identity') return { success: true, operation: q.operation, data: { id: '9001' } };
    return page(q.operation, q.operation === 'conversations' ? [conversation('101')] : []);
  });
  await history.wake();
  await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: '102', record_kind: 'full',
    platform_user_id: '102', display_name: null, updated_at: stamp() } });
  for (let minute = 1; minute <= 3; minute++) { r.clock += 60_000; await history.wake(); }
  assert.deepEqual(calls, ['identity', 'conversations', '101', '102']);
  const [closed] = await r.evidence('generation.closed');
  assert.deepEqual((await r.evidence('inventory.member')).map(e => e.generation_id), [closed.generation_id, closed.generation_id]);
  assert.equal((await r.evidence('conversation.history_started')).length, 2);
});

test('a previous worker’s failed job starts at the head without repeating completed chats', async () => {
  const r = await rig({ list: [conversation('101'), conversation('102')] });
  const saved = await r.outbox.historyJob(`${r.inventory.generation_id}:conversation:101`);
  await r.outbox.saveHistoryJob({ ...saved, phase: 'failed', cursor: 'obsolete', boundary: null, retry_count: 4 });
  const calls = [];
  const history = r.history(q => {
    calls.push([q.parameters.conversationId, q.parameters.query.cursor]);
    return page(q.operation, []);
  });
  await history.wake();
  assert.deepEqual(calls, [['101', cursorAt('101')]]);
  assert.equal((await r.outbox.historyJob(saved.job_id)).phase, 'complete');
  assert.equal((await r.evidence('conversation.history_started')).length, 1);
});

test('a missing list entry falls back to its own ID after malformed lookup responses', async () => {
  const r = await rig({ list: [] });
  await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: '102', record_kind: 'placeholder',
    platform_user_id: null, display_name: null, updated_at: null } });
  const calls = [];
  const history = r.history(q => {
    calls.push(q.parameters.conversationId ?? q.operation);
    return page(q.operation, q.operation === 'conversations' ? [null] : []);
  });
  await assert.rejects(history.wake());
  r.clock += 60_000;
  await history.wake();
  assert.deepEqual(calls, ['conversations', 'conversations', '102']);
  assert.equal((await r.evidence('conversation.history_started'))[0].conversation_id, '102');
  assert.equal((await r.evidence('inventory.ended')).length, 0);
});

for (const reason of ['no_onlyfans_tab', 'tab_frozen', 'paused']) {
  test(`${reason} waits across a lease expiry and continues from the next chat`, async () => {
    const r = await rig({ budget: 2, list: [conversation('101'), conversation('102')],
      messages: { '101': [message('first')], '102': [message('second', '102')] } });
    await r.coordinator.wake();
    r.state = { ...r.state, reason, observing: false, runnable: false };
    r.clock += 3_600_000;
    await r.coordinator.wake();
    assert.equal((await r.job()).phase, 'messages');
    r.state = observing();
    await r.coordinator.wake();
    assert.deepEqual(r.calls.map(call => call.chat), [undefined, '101', '102']);
    assert.equal((await r.evidence('check.completed'))[0].generation_id, r.grant.check_id);
    assert.equal((await r.evidence('check.abandoned')).length, 0);
  });
}

test('a rate limit waits without handing off or exhausting the chat', async () => {
  const r = await rig({ read: (q, r) => {
    if (q.operation === 'conversations') return page(q.operation, [conversation('101')]);
    if (r.calls.length < 4) return { success: false, response: { status: 429, retry_after_ms: 120_000 } };
    return page(q.operation, []);
  } });
  for (let i = 0; i <= 4; i++) { await r.coordinator.wake(); r.clock += 60_000; }
  assert.equal(r.calls.length, 4);
  assert.equal((await r.evidence('conversation.head_reconciled')).length, 0);
  assert.equal((await r.evidence('check.completed')).length, 1);
});

test('half-lease renewal waits for the older history page before handing the chat back', async t => {
  const timer = globalThis.setTimeout;
  let renew;
  t.mock.method(globalThis, 'setTimeout', (callback, delay, ...args) => {
    if (delay === 150_000) renew = callback;
    return timer(callback, delay, ...args);
  });
  let attempts = 0;
  const r = await rig({ existing: [], budget: 1, read: q => {
    if (q.operation === 'conversations') return page(q.operation, [conversation('101')]);
    return { success: false, response: { status: ++attempts === 1 ? 429 : 503, retry_after_ms: 150_000 } };
  } });
  await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: '101', record_kind: 'full',
    platform_user_id: '101', display_name: null, updated_at: stamp() } });
  const history = r.history(async q => {
    if (q.parameters.query.cursor === cursorAt('101')) return page(q.operation, [message('recent')], cursorAt('101', '20'));
    r.clock += 1000;
    renew();
    await r.coordinator.running;
    assert.equal(attempts, 1, 'renewal cannot run during the older page');
    return page(q.operation, [message('older', '101', -400_000)]);
  });
  r.clock -= 60_000;
  await history.wake();
  r.clock += 60_000;
  r.config.history_acquisition.pages_per_wake = 2;
  await r.coordinator.wake();
  assert.equal((await r.job()).retry_at, START + 150_000);
  const prior = await r.outbox.historyJob(`${r.inventory.generation_id}:conversation:101`);
  r.clock += 149_000;
  const both = coordinateAcquisition(history, r.coordinator);
  await both.wake();
  assert.deepEqual(await r.ids(), ['older', 'recent']);
  assert.equal(attempts, 2);
  assert.equal((await r.job()).phase, 'completed');
  const job = await r.outbox.historyJob(`${r.inventory.generation_id}:conversation:101`);
  assert.equal(job.phase, 'history');
  assert.equal(job.cursor, null);
  assert.equal(job.head_reconciled, false);
  assert.equal((await r.evidence('conversation.head_reconciled')).at(-1).reconciled_through, null);
  await assert.rejects(r.outbox.commitPage({
    jobId: job.job_id, expectedAccountEpoch: job.account_epoch, expectedLeaseToken: prior.lease_token,
    jobPatch: { phase: 'complete', head_reconciled: true },
  }), /lease is stale/);
  both.stop();
});

test('a provider pause stops catch-up without a retry or cursor commit', async () => {
  const r = await rig({ read: async () => ({ success: false, response: { failure_code: 'operator_paused' } }) });
  r.coordinator.signer.pause = function pause() { this.paused = true; };
  try {
    await r.coordinator.wake('admission');
    assert.equal(r.coordinator.signer.paused, true);
    const before = await r.job();
    assert.equal(before.retries, 0);
    assert.equal(before.cursor, null);
    await r.coordinator.wake('alarm');
    await r.coordinator.wake('observing');
    await listen(r).alarm(60);
    assert.equal(r.calls.length, 1);
    assert.deepEqual(await r.job(), before);
    assert.equal((await r.outbox.updateAcquisitionState(() => {})).rpc_failures, 0);
  } finally { r.coordinator.stop(); }
});

test('disabled history keeps catch-up dormant until configuration enables it', async () => {
  const r = await rig();
  r.config = traversalConfiguration({ enabled: false });
  await r.coordinator.wake('admission');
  await r.coordinator.reportCaptureState();
  await r.coordinator.requestCaptureStateReport();
  await r.coordinator.onIngestAcknowledged({ committed_source_seq: 0 });
  assert.equal(r.rpcs.length, 0);
  assert.equal(r.calls.length, 0);

  r.config = traversalConfiguration({ enabled: true });
  await r.coordinator.wake('observing');
  assert.ok(r.rpcs.some(value => value.operation === 'capture.state.report'));
  assert.ok(r.rpcs.some(value => value.operation === 'history.check.begin'));
});

test('ties, missing heads and new chats have exact budgets and frozen heads', async () => {
  const r = await rig({ list: [conversation('101', stamp(-900_000)), conversation('102', stamp(-900_000)),
    conversation('103'), conversation('104', stamp(-900_001))],
    messages: { '101': [message('m101')], '102': [message('m102', '102')], '103': [message('m103', '103')] } });
  await r.coordinator.wake('admission');
  assert.deepEqual(await r.ids(), ['m101', 'm102', 'm103']);
  assert.equal(r.calls.length, 4);
  const [end] = await r.evidence('check.completed');
  assert.deepEqual(end.counts, { list: 1, messages: 2, probes: 1 });
  assert.equal(end.pages_read, 4);
  assert.equal((await r.evidence('check.chat_reconciled'))[0].target_head.sent_at, stamp(-900_000));
});

test('catch-up binds observations to the inventory peer independently of the conversation ID', async () => {
  const r = await rig({ existing: [{ ...conversation('room'), platform_user_id: 'peer' }], read: async (request) => {
    if (request.operation === 'conversations') {
      assert.equal(Object.hasOwn(request, 'historyEvidence'), false);
      return page(request.operation, [{ ...conversation('room'), platform_user_id: 'peer' }]);
    }
    assert.equal(request.historyEvidence, 'connector-history/v1');
    assert.equal(request.counterpartyId, 'peer');
    assert.deepEqual(request.parameters, { conversationId: 'room', query: { limit: 100, cursor: cursorAt('room') } });
    return page(request.operation, [{ ...message('older', 'room'), sender_platform_user_id: 'peer' }]);
  } });
  await r.coordinator.wake('admission');
  assert.deepEqual(await r.ids(), ['older']);
  assert.equal(r.calls.length, 2);
  assert.equal((await r.evidence('check.chat_reconciled'))[0].reached, 'history_start');
});

test('internal gap below a stored newest message is read to boundary', async () => {
  const r = await rig({ read: async (q) => q.operation === 'conversations'
    ? page(q.operation, [{ ...conversation('101', stamp(-60_000)), head_message_id: 'top' }])
    : q.parameters.query.cursor === cursorAt('101') ? page(q.operation, [message('top')], cursorAt('101', '20'))
      : page(q.operation, [message('gap', '101', -300_000), message('old', '101', -900_001)]) });
  await r.passive(message('top'));
  await r.coordinator.wake();
  assert.deepEqual(await r.ids(), ['gap', 'old', 'top']);
  assert.equal(r.calls.length, 3);
  assert.equal((await r.evidence('check.chat_reconciled'))[0].reached, 'boundary');
});

test('a listed head missing from a terminal page stays owed across handoff and retries', async () => {
  const r = await rig({ list: [conversation('101', stamp(-300_000))],
    messages: { '101': [message('old', '101', -4_500_000)] } });
  r.grant.uncertain_since = stamp(-3_600_000);
  await r.coordinator.wake();
  assert.equal((await r.evidence('check.chat_reconciled')).length, 0);
  assert.equal((await r.evidence('check.inventory_closed'))[0].changed, 0);
  assert.equal((await r.evidence('conversation.head_reconciled'))[0].reconciled_through, null);
  let restored = false;
  const read = q => page(q.operation, [message(restored ? 'm101' : 'old')]);
  await assert.rejects(r.history(read).wake(), { code: 'missing_head' });
  r.clock += 60_000;
  await r.history(read).wake();
  assert.equal((await r.evidence('conversation.head_reconciled')).at(-1).unread_reason, 'refused');
  restored = true;
  r.clock += 240_000;
  await r.history(read).wake();
  assert.deepEqual(await r.ids(), ['m101']);
  assert.ok((await r.evidence('conversation.head_reconciled')).at(-1).reconciled_through);
});

test('a failed chat owes the heads from later catch-ups, without accumulating hourly probes', async () => {
  const list = [conversation('101', stamp(-300_000))];
  const r = await rig({ list, messages: { '101': [message('old', '101', -4_500_000)] } });
  r.grant.uncertain_since = stamp(-3_600_000);
  const id = `${r.inventory.generation_id}:conversation:101`;
  await r.coordinator.wake();
  const read = q => page(q.operation, [message('old')]);
  await assert.rejects(r.history(read).wake(), { code: 'missing_head' });
  r.clock += 60_000;
  await r.history(read).wake();
  const failed = await r.outbox.historyJob(id);
  assert.equal(failed.phase, 'failed');
  assert.deepEqual(failed.required_heads, ['m101']);
  const check = async (kind, head) => {
    await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
    r.coordinator.stop();
    r.coordinator = r.create();
    list[0] = { ...conversation('101', stamp(120_000)), head_message_id: head };
    r.grant = { ...r.grant, kind, check_id: crypto.randomUUID(), uncertain_since: stamp(-120_000),
      granted_at: new Date(r.clock).toISOString() };
    await r.coordinator.wake();
    assert.equal((await r.job()).phase, 'completed');
  };
  r.clock += 590_000;
  await check('catch_up', 'new101');
  const waiting = { ...failed, required_heads: ['m101', 'new101'] };
  assert.deepEqual(await r.outbox.historyJob(id), waiting);
  await r.history(q => page(q.operation, [message('m101')])).wake();
  const retry = await r.outbox.historyJob(id);
  assert.equal(retry.phase, 'failed');
  assert.deepEqual(retry.required_heads, waiting.required_heads);
  for (const head of ['hour1', 'hour2']) {
    r.clock += 3_600_000;
    await check('canary', head);
    assert.deepEqual(await r.outbox.historyJob(id), retry);
  }
  assert.equal(r.calls.filter(call => call.chat === '101').length, 1);
  await r.history(q => page(q.operation, [message('new101', '101', 120_000), message('m101')])).wake();
  assert.equal((await r.outbox.historyJob(id)).phase, 'complete');
  assert.deepEqual(await r.ids(), ['m101', 'new101']);
  assert.ok((await r.evidence('conversation.head_reconciled')).at(-1).reconciled_through);
});

test('the listed head may already be stored, but only in the same conversation', async () => {
  for (const chat of ['101', '102']) {
    const r = await rig({ list: [conversation('101', stamp(-300_000))], messages: { '101': [message('other')] } });
    await r.passive(message('m101', chat));
    await r.coordinator.wake();
    assert.equal((await r.evidence('check.chat_reconciled')).length, chat === '101' ? 1 : 0);
    assert.equal(r.calls.length, 2);
  }
});

test('a new listed chat goes to the reading and the other two stay in the check', async () => {
  const list = ['101', '102', '103'].map(id => conversation(id, stamp(-300_000)));
  const r = await rig({ list, existing: list.slice(0, 2),
    messages: { '101': [message('m101')], '102': [message('m102', '102')] } });
  const historyCalls = [];
  const history = r.history(q => {
    historyCalls.push(q.parameters.conversationId);
    return page(q.operation, [message('m103', '103')]);
  });
  await coordinateAcquisition(history, r.coordinator).wake();
  assert.deepEqual(r.calls.map(call => call.chat), [undefined, '101', '102']);
  assert.deepEqual(historyCalls, ['103']);
  assert.equal((await r.evidence('conversation.history_started'))[0].generation_id, r.inventory.generation_id);
  assert.deepEqual(await r.ids(), ['m101', 'm102', 'm103']);
});

test('a queued check cannot erase a later refusal or spend a second request on it', async () => {
  const existing = Array.from({ length: 12 }, (_, i) => conversation(String(200 + i)));
  const list = [...existing, conversation('101')];
  const read = q => {
    if (q.operation === 'conversations') return page(q.operation, list);
    if (q.parameters.conversationId !== '101') return page(q.operation, []);
    return q.parameters.query.cursor === cursorAt('101') ? page(q.operation, [message('recent')], cursorAt('101', '20'))
      : page(q.operation, [{ ...message('first'), sender_platform_user_id: 'other' }]);
  };
  const r = await rig({ budget: 1, existing, list, read });
  await r.passive(message('first'));
  await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: '101', record_kind: 'full',
    platform_user_id: '101', display_name: null, updated_at: stamp() } });
  const history = r.history(read, { extensionVersion: '1' });
  await history.wake();
  r.config.history_acquisition.pages_per_wake = 2;
  const both = coordinateAcquisition(history, r.coordinator);
  for (let i = 0; i < 10; i++) { r.clock += 60_000; await both.wake(); }
  assert.equal((await r.job()).phase, 'completed');
  assert.equal(r.calls.some(call => call.chat === '101'), false);
  const job = await r.outbox.historyJob(`${r.inventory.generation_id}:conversation:101`);
  assert.equal(job.phase, 'failed');
  assert.equal(job.refused_version, '1');
  assert.equal((await r.evidence('conversation.head_reconciled')).at(-1).unread_reason, 'refused');
});

test('an omitted chat repaired before closing remains in the total and the deferred count', async () => {
  const existing = Array.from({ length: 15 }, (_, i) => conversation(String(200 + i)));
  const r = await rig({ budget: 2, existing, list: [], read: q => q.parameters.conversationId === '200'
    ? { success: false, response: { status: 503 } } : page(q.operation, []) });
  for (const item of existing) await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: item.id,
    record_kind: 'full', platform_user_id: item.id, display_name: null, updated_at: stamp() } });
  const both = coordinateAcquisition(r.history(q => page(q.operation, [])), r.coordinator);
  for (let i = 0; i < 11; i++) { r.clock += 60_000; await both.wake(); }
  const [inventory] = await r.evidence('check.inventory_closed');
  assert.equal(inventory.omitted_chat_count, 15);
  assert.equal(inventory.omitted_deferred_count, 1);
  assert.equal((await r.evidence('check.chat_reconciled')).length, 14);
  assert.ok((await r.evidence('conversation.head_reconciled')).at(-1).reconciled_through);
});

test('omitted chats awaiting a first page count as deferred without an extra check request', async () => {
  const r = await rig({ list: [] });
  r.grant.owed_chats = [{ conversation_id: '102', platform_user_id: '102' }];
  await r.coordinator.wake();
  const [inventory] = await r.evidence('check.inventory_closed');
  assert.equal(inventory.omitted_chat_count, 1);
  assert.equal(inventory.omitted_deferred_count, 1);
  assert.equal((await r.evidence('check.chat_reconciled')).length, 0);
  assert.deepEqual(r.calls.map(call => call.operation), ['conversations']);
});

test('the first reading cannot certify a listed message that no page contained', async () => {
  const r = await rig({ initial: true });
  const history = r.history(q => {
    if (q.operation === 'identity') return { success: true, operation: 'identity', data: { id: '9001' } };
    if (q.operation === 'conversations') return page(q.operation, [conversation('101', stamp())]);
    return q.parameters.query.cursor === cursorAt('101') ? page(q.operation, [message('recent')], cursorAt('101', '20'))
      : page(q.operation, [message('older')]);
  });
  await assert.rejects(history.wake(), { code: 'missing_head' });
  assert.equal((await r.evidence('conversation.head_reconciled')).length, 0);
  r.clock += 60_000;
  await history.wake();
  assert.equal((await r.evidence('conversation.history_started')).length, 0);
  assert.equal((await r.evidence('conversation.head_reconciled'))[0].unread_reason, 'refused');
});

test('a stored chat omitted from the list is read by ID with its verified peer', async () => {
  const r = await rig({ existing: [conversation('102')], read: async q => {
    if (q.operation === 'conversations') return page(q.operation, [conversation('101', stamp(-900_001))]);
    assert.equal(q.historyEvidence, 'connector-history/v1');
    assert.equal(q.counterpartyId, '102');
    return page(q.operation, [message('missed', '102')]);
  } });
  await r.outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: '102', record_kind: 'full',
    platform_user_id: '102', display_name: null, updated_at: stamp() } });
  await r.coordinator.wake();
  assert.deepEqual(await r.ids(), ['missed']);
  assert.equal(r.calls.length, 2);
  const [inventory] = await r.evidence('check.inventory_closed');
  assert.equal(inventory.omitted_chat_count, 1);
  assert.equal(inventory.changed + inventory.movers + inventory.omitted_chat_count,
    (await r.evidence('check.chat_reconciled')).length);
});

test('a chat arriving at completion belongs to the reading', async () => {
  const r = await rig({ list: [conversation('101', stamp(-900_001))],
    messages: { '102': [message('live', '102', 1), message('missed', '102')] } });
  const commit = r.outbox.commitPage.bind(r.outbox);
  let injected = false;
  r.outbox.commitPage = async args => {
    if (!injected && args.jobPatch.phase === 'completed') {
      injected = true;
      await r.passive(message('live', '102', 1));
    }
    return commit(args);
  };
  await r.coordinator.wake();
  assert.equal(r.calls.length, 1);
  assert.deepEqual(await r.ids(), ['live']);
  assert.equal((await r.evidence('check.inventory_closed'))[0].omitted_chat_count, 0);
  assert.equal((await r.evidence('check.completed')).length, 1);
});

for (const scenario of ['repeated', 'non-adjacent', 'empty']) {
  test(`${scenario} cursor ends incomplete within the exact budget`, async () => {
    const r = await rig({ read: async (q, r) => {
      const offset = Number(q.parameters.query.cursor ?? 0);
      const next = scenario === 'repeated' ? '100'
        : r.calls.length === 3 ? '100' : String(offset + 100);
      return page(q.operation, scenario === 'empty' ? []
        : Array.from({ length: 100 }, (_, i) => conversation(String(1000 + offset + i))), next);
    } });
    await r.coordinator.wake();
    assert.equal(r.calls.length, scenario === 'empty' ? 1 : scenario === 'repeated' ? 2 : 3);
    assert.equal((await r.evidence('check.abandoned'))[0].reason, 'cursor_invalid');
    assert.equal((await r.evidence('check.completed')).length, 0);
  });
}

test('new arrivals cannot prolong the closing pass', async () => {
  const r = await rig({ read: async (q, r) => {
    const next = String(100 + r.calls.length);
    await r.passive(message(`live${next}`, next, 1));
    return page(q.operation, q.operation === 'conversations' ? [] : [message(`old${q.parameters.conversationId}`, q.parameters.conversationId)]);
  } });
  await r.coordinator.wake();
  assert.equal(r.calls.length, 1);
  assert.equal((await r.evidence('check.completed')).length, 1);
  assert.equal((await r.evidence('check.abandoned')).length, 0);
});

test('daily cap suspends and resumes with the same grant next UTC day', async () => {
  const r = await rig({ cap: 1 });
  await r.coordinator.wake();
  assert.equal(r.calls.length, 1);
  assert.equal((await r.evidence('check.completed')).length, 0);
  r.coordinator = r.create();
  await r.coordinator.wake();
  assert.equal(r.calls.length, 1);
  r.clock += 86_400_000;
  await r.coordinator.wake();
  assert.equal(r.calls.length, 2);
  assert.equal((await r.evidence('check.completed')).length, 1);
  assert.ok(r.rpcs.some(v => v.trigger === 'renew' && v.active_check_id === r.grant.check_id));
});

test('catchup and canary wakes do not multiply the persisted allowance', async () => {
  const r = await rig({ budget: 1 });
  for (let i = 0; i < 6; i++) { await r.coordinator.wake(); r.coordinator = r.create(); }
  assert.equal(r.calls.length, 1);
  r.clock += 60_000;
  await r.coordinator.wake();
  assert.equal(r.calls.length, 2);
});

test('a wake between two alarms does not let the last report expire in the program', async () => {
  const settings = await readFile(new URL('../../app/core/config.py', import.meta.url), 'utf8');
  const maximumAge = Number(/^ {4}capture_report_max_age_seconds: int = Field\(default=(\d+),/mu.exec(settings)[1]);
  const period = CONNECTION_RECONCILE_PERIOD_MINUTES * 60, received = [];
  const r = await rig({ rpc: async (operation, request, r) => {
    if (operation !== 'capture.state.report') return { result: 'not_needed' };
    received.push((r.clock - START) / 1_000);
    // The first answer comes at once, the later ones after two seconds.
    if (received.length > 1) r.clock += 2_000;
    return { acknowledged_seq: request.report_seq };
  } });
  const { alarm } = listen(r);
  await r.coordinator.wake('admission');
  r.clock = START + 31_000;
  await r.coordinator.wake();
  for (const count of [1, 2, 3]) await alarm(2 + count * period);
  const ages = received.slice(1).map((at, index) => at - received[index]);
  assert.ok(Math.max(...ages) <= maximumAge, `reports ${ages.join(', ')} s apart expire after ${maximumAge} s`);
  assert.deepEqual(received, [0, 2 + period, 2 + 2 * period, 2 + 3 * period]);
});

test('a wake that finds nothing new sends no report', async () => {
  const r = await rig({ rpc: async (operation, request) => operation === 'capture.state.report'
    ? { acknowledged_seq: request.report_seq } : { result: 'not_needed' } });
  await r.coordinator.wake('admission');
  for (const seconds of [31, 61, 121]) {
    r.clock = START + seconds * 1_000;
    await r.coordinator.wake();
  }
  assert.equal(reportsOf(r).length, 1);
  r.state = { ...r.state, observing: false, reason: 'page_socket_closed', page_socket_open: false };
  await r.coordinator.wake();
  assert.deepEqual(reportsOf(r).map(value => value.reason), ['ok', 'page_socket_closed']);
});

test('an alarm during a check sends its report when the check ends', async () => {
  let release, entered;
  const waiting = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { release = resolve; });
  const r = await rig({ list: [], read: async q => { entered(); await gate; return page(q.operation, []); } });
  const { alarm } = listen(r);
  const check = r.coordinator.wake('admission');
  await waiting;
  const rung = alarm(60);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reportsOf(r).length, 1);
  release();
  await Promise.all([check, rung]);
  assert.equal(reportsOf(r).length, 2);
});

test('an alarm sends its report after a check that was stopped', async () => {
  const r = await rig({ rpc: async (operation, request) => operation === 'capture.state.report'
    ? { acknowledged_seq: request.report_seq } : { result: 'not_needed' } });
  const { alarm } = listen(r);
  await r.coordinator.wake('admission');
  r.coordinator.cancelCurrent();
  await alarm(60);
  assert.equal(reportsOf(r).length, 2);
});

test('an alarm during a history pause leaves its report to the first wake after it', async () => {
  const r = await rig({ rpc: async (operation, request) => operation === 'capture.state.report'
    ? { acknowledged_seq: request.report_seq } : { result: 'not_needed' } });
  const { alarm } = listen(r);
  await r.coordinator.wake('admission');
  r.coordinator.signer.paused = true;
  await r.coordinator.reportCaptureState();
  r.state = { ...r.state, observing: false, reason: 'page_socket_closed', page_socket_open: false };
  await r.coordinator.requestCaptureStateReport();
  assert.deepEqual(reportsOf(r).map(value => value.reason), ['ok', 'page_socket_closed']);
  for (const seconds of [60, 120]) await alarm(seconds);
  assert.equal(reportsOf(r).length, 2);
  assert.equal((await r.outbox.updateAcquisitionState(() => {})).rpc_failures, 0);
  r.coordinator.signer.paused = false;
  await r.coordinator.wake();
  assert.equal(reportsOf(r).length, 3);
});

for (const [name, stop] of [
  ['without a session', r => { r.session = null; }],
  ['with history switched off', r => { r.config = traversalConfiguration({ enabled: false }); }],
]) {
  test(`an alarm ${name} leaves its report to the next admission`, async () => {
    const r = await rig({ rpc: async (operation, request) => operation === 'capture.state.report'
      ? { acknowledged_seq: request.report_seq } : { result: 'not_needed' } });
    const { alarm } = listen(r), { session, config } = r;
    await r.coordinator.wake('admission');
    stop(r);
    await alarm(60);
    assert.equal(reportsOf(r).length, 1);
    Object.assign(r, { session, config });
    await r.coordinator.wake('admission');
    await r.coordinator.wake();
    assert.equal(reportsOf(r).length, 2);
  });
}

test('a new coordinator in the same worker reports its state once', async () => {
  const r = await rig({ rpc: async (operation, request) => operation === 'capture.state.report'
    ? { acknowledged_seq: request.report_seq } : { result: 'not_needed' } });
  await r.coordinator.wake('admission');
  r.coordinator = r.create(r.coordinator.workerInstanceId);
  await r.coordinator.wake('admission');
  await r.coordinator.wake();
  assert.equal(reportsOf(r).length, 2);
});

test('reported document drops are not recounted after a worker restart or freeze', async () => {
  const r = await rig({ list: [] });
  r.state = { ...r.state, drops: { expired: 2, rejected: 1 }, drop_tabs: [7],
    drop_sources: { 7: { document: 'fixture-page', expired: 2, rejected: 1 } } };
  await r.coordinator.wake();
  r.coordinator.stop();
  r.coordinator = r.create();
  r.clock += 60_000;
  r.state.drop_sources = {};
  r.state.drops = { expired: 0, rejected: 0 };
  await r.coordinator.wake();
  r.clock += 60_000;
  r.state.drop_sources = { 7: { document: 'fixture-page', expired: 3, rejected: 1 } };
  r.state.drops = { expired: 3, rejected: 1 };
  await r.coordinator.wake();
  const reports = r.rpcs.filter(value => value.operation === 'capture.state.report');
  assert.deepEqual(reports.map(value => value.drops_since_last), [
    { expired: 2, rejected: 1 }, { expired: 0, rejected: 0 }, { expired: 1, rejected: 0 },
  ]);
  assert.equal(r.calls.length, 1);
});

test('canary ignores recent heads and attributes all probe pages only to its check', async () => {
  const r = await rig({ kind: 'canary', list: [conversation('101', stamp(-119_999)),
    conversation('102', stamp(-120_000)), conversation('103')], messages: { '103': [message('old', '103', -180_000)] } });
  await r.passive(message('unrelated'));
  await r.coordinator.wake();
  const [end] = await r.evidence('check.completed');
  assert.deepEqual(end.heads.map(h => h.chat_id), ['102', '103']);
  assert.deepEqual(end.counts, { list: 1, messages: 0, probes: 1 });
  assert.equal(r.calls.length, 2);
  for (const frame of await r.outbox.entries()) {
    assert.equal(frame.check_id, frame.acquisition_origin === 'passive' ? undefined : r.grant.check_id);
  }
  const client = Object.create(ReadOnlyAgentWebSocketClient.prototype);
  const sent = [];
  Object.assign(client, { outbox: r.outbox, syncRequired: false,
    session: { creator_account_id: TRAVERSAL_ACCOUNT, connection_id: crypto.randomUUID(), fencing_token: 'fixture' },
    socket: { readyState: 1, send(frame) { sent.push(parseAgentToBrainMessage(JSON.parse(frame)).payload); } },
    idFactory: () => crypto.randomUUID(),
    flushPromise: null, identity: { agentInstallationId: crypto.randomUUID(), agentStreamId: crypto.randomUUID(), lastAcknowledgedSourceSeq: 0 },
    sentSourceSeqs: new Set(), connectionContext: () => ({ assertCurrent() {} }),
  });
  while (client.identity.lastAcknowledgedSourceSeq < r.outbox.identityState().last_source_seq) {
    await client.flushOutbox();
    client.identity.lastAcknowledgedSourceSeq = sent.at(-1).source_seq;
    client.sentSourceSeqs.clear();
  }
  for (const frame of sent) assert.equal(frame.check_id, frame.acquisition_origin === 'passive' ? undefined : r.grant.check_id);
});

for (const stage of ['before-commit', 'after-commit', 'before-ack', 'after-ack']) {
  test(`restart ${stage} renews and resumes atomic page state`, async () => {
    const r = await rig({ budget: 1 });
    if (stage === 'before-commit' || stage === 'after-commit') {
      const original = r.outbox.commitPage.bind(r.outbox);
      let failed = false;
      r.outbox.commitPage = async args => {
        if (!failed && args.changes.length) {
          failed = true;
          if (stage === 'before-commit') r.storage.failNextWriteTransactionAfter(2);
          const committed = await original(args);
          if (stage === 'after-commit') throw new Error('Synthetic interruption');
          return committed;
        }
        return original(args);
      };
    }
    await r.coordinator.wake();
    if (stage === 'after-ack') await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
    r.clock += 60_000;
    r.coordinator = r.create();
    await r.coordinator.wake('admission');
    r.clock += 60_000;
    await r.coordinator.wake();
    assert.equal((await r.job()).phase, 'completed');
    assert.deepEqual(await r.ids(), ['m101']);
    assert.equal(r.calls.length, stage === 'before-commit' ? 3 : 2);
    assert.ok(r.rpcs.some(v => v.trigger === 'renew' && v.active_check_id === r.grant.check_id));
  });
}

for (const reason of ['paused', 'consent_needed', 'account_mismatch', 'tab_frozen']) {
  test(`${reason} mid-read fences material and completion`, async () => {
    const r = await rig({ read: async (q, r) => {
      r.state = { ...r.state, observing: false, runnable: false, reason };
      return page(q.operation, [conversation('101')]);
    } });
    await r.coordinator.wake();
    assert.equal(r.calls.length, 1);
    assert.equal(r.storage.stores.get('chats').size, 0);
    assert.equal((await r.evidence('check.completed')).length, 0);
  });
}

test('a changed head allows the rest of the page through on the initial reading and catch-up', async () => {
  const head = message('m101');
  const list = [conversation('101', head.sent_at)];
  const initial = [{ ...head, text: 'Second' }, message('one'), message('two')];
  const later = [{ ...head, text: 'Third' }, message('three'), message('four')];
  const r = await rig({ initial: true, list, messages: { '101': later } });
  await r.passive(head);
  const history = r.history(({ operation }) => {
    if (operation === 'identity') return { success: true, operation, data: { id: '9001' } };
    return page(operation, operation === 'conversations' ? list : initial);
  });
  await history.wake();
  assert.equal((await r.evidence('generation.closed')).length, 1);
  assert.equal((await r.evidence('conversation.head_reconciled'))[0].reconciled_through, stamp());
  const sent = async () => (await r.outbox.entries()).filter(e => e.change.message)
    .map(({ change: { message: m } }) => [m.message_id, m.text]);
  const expected = items => items.map(m => [m.id, m.text]);
  assert.deepEqual(await sent(), expected([head, ...initial]));
  await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);

  for (const changes of [later, []]) {
    r.grant.check_id = crypto.randomUUID();
    await r.coordinator.wake();
    assert.equal((await r.job()).phase, 'completed');
    assert.equal((await r.evidence('check.chat_reconciled')).length, 1);
    assert.deepEqual(await sent(), expected(changes));
    await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
    r.clock += 60_000;
  }
  const { chunk_count: count } = await r.outbox.prepareSnapshot();
  const records = [];
  for (let i = 0; i < count; i++) records.push(...(await r.outbox.snapshotChunkFrame(i)).records);
  assert.equal(records.some(row => row.message), false);
  assert.deepEqual(await r.ids(), ['four', 'm101', 'one', 'three', 'two']);
  assert.equal(Object.hasOwn(r.storage.stores.get('messages').get('m101'), 'text'), false);
});

test('a failed chat loses head proof once and the check finishes for the others', async () => {
  const r = await rig({ list: [conversation('101'), conversation('102')], messages: {
    '101': [{ ...message('conflict'), sender_platform_user_id: 'other' }], '102': [message('missed', '102')],
  } });
  await r.passive(message('conflict'));
  const original = r.storage.stores.get('messages').get('conflict');
  await r.coordinator.wake();
  assert.deepEqual(r.calls.map(call => call.chat), [undefined, '101', '102']);
  assert.deepEqual(await r.ids(), ['conflict', 'missed']);
  assert.deepEqual(r.storage.stores.get('messages').get('conflict'), original);
  assert.equal((await r.evidence('check.abandoned')).length, 0);
  assert.equal((await r.evidence('check.completed')).length, 1);
  assert.equal((await r.evidence('check.inventory_closed'))[0].changed, 1);
  assert.equal((await r.evidence('check.chat_reconciled'))[0].chat_id, '102');
  assert.deepEqual(await r.evidence('conversation.head_reconciled'), [{
    type: 'conversation.head_reconciled', generation_id: r.inventory.generation_id,
    conversation_id: '101', reconciled_through: null,
  }]);
  await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
  r.grant.check_id = crypto.randomUUID();
  await r.coordinator.wake();
  assert.deepEqual(r.calls.slice(3).map(call => call.chat), [undefined, '102']);
});

for (const mutation of ['revoke', 'account-switch', 'epoch-switch']) {
  test(`${mutation} during a page keeps the old partition fenced`, async () => {
    const r = await rig({ read: async (q, r) => {
      if (mutation === 'revoke') r.config.history_acquisition.enabled = false;
      if (mutation === 'account-switch') r.session.creator_account_id = 'other-synthetic';
      if (mutation === 'epoch-switch') await r.outbox.invalidateAccountEpoch();
      return page(q.operation, [conversation('101')]);
    } });
    await r.coordinator.wake();
    assert.equal(r.calls.length, 1);
    assert.equal(r.storage.stores.get('chats').size, 0);
    assert.equal((await r.evidence('check.completed')).length, 0);
  });
}

test('report counters stay fixed until ACK then include intervening requests', async () => {
  let loseAck = true;
  const r = await rig({ rpc: async (op, req, r) => {
    if (op === 'history.check.begin') return r.grant;
    if (loseAck) { loseAck = false; throw new Error('Lost ACK'); }
    return { acknowledged_seq: req.report_seq };
  } });
  await r.coordinator.wake();
  r.clock += 60_000;
  await r.coordinator.wake();
  const reports = r.rpcs.filter(v => v.operation === 'capture.state.report');
  assert.deepEqual(reports[0], reports[1]);
  r.clock += 60_000;
  await r.coordinator.wake();
  const last = r.rpcs.filter(v => v.operation === 'capture.state.report').at(-1);
  assert.equal(last.requests_since_last.catchup_list, 1);
  assert.equal(last.requests_since_last.catchup_messages, 1);
});

test('stopping capture cancels history synchronously and retains its report while disconnected', async () => {
  const r = await rig({ list: [] });
  const session = r.session;
  r.session = null;
  r.state = { ...r.state, observing: false, runnable: false, reason: 'paused' };
  let canceled = false;
  const history = coordinateAcquisition({ cancelCurrent() { canceled = true; } }, r.coordinator);
  const stopping = history.reportCaptureState();
  assert.equal(canceled, true);
  await stopping;
  const control = await r.outbox.updateAcquisitionState(() => {});
  assert.equal(control.pending_report.reason, 'paused');
  assert.equal(r.rpcs.length, 0);
  r.session = session;
  r.state = observing();
  await r.coordinator.wake();
  assert.deepEqual(r.rpcs.filter(value => value.operation === 'capture.state.report').map(value => value.reason), ['paused', 'ok']);
  assert.equal(r.calls.length, 1);
});

test('concurrent stop reports and wakes share one pending acknowledgement', async () => {
  let release;
  let entered;
  const waiting = new Promise(resolve => { entered = resolve; });
  const response = new Promise(resolve => { release = resolve; });
  const r = await rig({ rpc: async (operation, request) => {
    entered();
    await response;
    return { acknowledged_seq: request.report_seq };
  } });
  const first = r.coordinator.reportCaptureState();
  await waiting;
  const second = r.coordinator.reportCaptureState();
  const wake = r.coordinator.wake();
  const result = Promise.allSettled([first, second, wake]);
  release();
  assert.deepEqual((await result).map(value => value.status), ['fulfilled', 'fulfilled', 'fulfilled']);
  assert.equal(r.rpcs.length, 1);
  assert.equal(r.calls.length, 0);
});

test('notification reports carry socket and drop changes without an acquisition run', async () => {
  const r = await rig({ list: [] });
  r.state = { ...observing(), page_socket_open: false,
    drops: { expired: 0, rejected: 0 }, drop_tabs: [7],
    drop_sources: { 7: { document: 'status-page', expired: 0, rejected: 0 } } };
  await r.coordinator.requestCaptureStateReport();
  r.state = { ...r.state, page_socket_open: true };
  await r.coordinator.requestCaptureStateReport();
  r.state = { ...r.state, drops: { expired: 1, rejected: 2 },
    drop_sources: { 7: { document: 'status-page', expired: 1, rejected: 2 } } };
  await r.coordinator.requestCaptureStateReport();

  const reports = r.rpcs.filter(value => value.operation === 'capture.state.report');
  assert.deepEqual(reports.map(value => value.page_socket_open), [false, true, true]);
  assert.deepEqual(reports.map(value => value.drops_since_last), [
    { expired: 0, rejected: 0 }, { expired: 0, rejected: 0 }, { expired: 1, rejected: 2 },
  ]);
  assert.equal(r.calls.length, 0);
});

test('trusted page socket open and close notifications report each current state', async () => {
  let time = START;
  let nextTimer = 0;
  const timers = new Map();
  const scheduler = {
    setTimeout(callback, delay) {
      const id = ++nextTimer;
      timers.set(id, { callback, at: time + delay });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    tick(ms) {
      const end = time + ms;
      while (true) {
        const due = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
        if (!due || due[1].at > end) break;
        time = due[1].at;
        timers.delete(due[0]);
        due[1].callback();
      }
      time = end;
    },
  };
  const r = await rig({ list: [] });
  const { message: listener, sender } = listen(r, { scheduler, now: () => new Date(time) });
  const notify = () => listener({ type: 'ofca.capture.state.changed' }, sender, () => assert.fail('no response'));
  const waitForReports = async expected => {
    for (let count = 0; count < 50; count++) {
      if (r.rpcs.filter(value => value.operation === 'capture.state.report').length >= expected) return;
      await new Promise(resolve => setImmediate(resolve));
    }
    assert.fail(`report ${expected} was not sent`);
  };

  r.state = { ...observing(), page_socket_open: false };
  notify();
  await waitForReports(1);
  scheduler.tick(5_000);
  r.clock += 5_000;
  r.state = { ...r.state, page_socket_open: true };
  notify();
  await waitForReports(2);
  scheduler.tick(5_000);
  r.clock += 5_000;
  r.state = { ...r.state, page_socket_open: false };
  notify();
  await waitForReports(3);

  const reports = r.rpcs.filter(value => value.operation === 'capture.state.report');
  assert.deepEqual(reports.map(value => value.page_socket_open), [false, true, false]);
  assert.equal(r.calls.length, 0);
});

test('notification report waits for a catch-up run without aborting it', async () => {
  let release;
  let entered;
  let finished = false;
  const waiting = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { release = resolve; });
  const r = await rig({ list: [], read: async q => {
    if (q.operation === 'conversations') { entered(); await gate; }
    return page(q.operation, []);
  } });
  r.grant.blind = true;
  let historyCanceled = false;
  const coordinated = coordinateAcquisition({ cancelCurrent() { historyCanceled = true; } }, r.coordinator);
  const run = r.coordinator.wake('admission').then(() => { finished = true; });
  await waiting;
  r.state = { ...observing(), page_socket_open: false, drops: { expired: 1, rejected: 0 },
    drop_tabs: [7], drop_sources: { 7: { document: 'status-page', expired: 1, rejected: 0 } } };
  const report = coordinated.requestCaptureStateReport();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(finished, false, 'notification must not abort the running catch-up');
  assert.equal(historyCanceled, false, 'notification must not cancel history');
  assert.ok(r.rpcs.filter(value => value.operation === 'capture.state.report')
    .every(value => value.page_socket_open === true), 'the changed snapshot waits for catch-up to finish');
  release();
  await Promise.all([run, report]);

  assert.equal((await r.job()).phase, 'completed');
  const sent = r.rpcs.find(value => value.operation === 'capture.state.report' && !value.page_socket_open);
  assert.equal(sent.page_socket_open, false);
  assert.deepEqual(sent.drops_since_last, { expired: 1, rejected: 0 });
});

test('notifications arriving during an unacknowledged report retain the latest state serially', async () => {
  let release;
  let entered;
  let active = 0;
  let maximumActive = 0;
  const waiting = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { release = resolve; });
  const r = await rig({ list: [], rpc: async (operation, request) => {
    if (operation !== 'capture.state.report') return { ...r.grant, resume: false,
      lease_expires_at: new Date(r.clock + 300_000).toISOString() };
    active++;
    maximumActive = Math.max(maximumActive, active);
    if (active === 1) { entered(); await gate; }
    active--;
    return { acknowledged_seq: request.report_seq };
  } });
  const first = r.coordinator.requestCaptureStateReport();
  await waiting;
  r.state = { ...r.state, page_socket_open: false };
  const second = r.coordinator.requestCaptureStateReport();
  release();
  await Promise.all([first, second]);
  const reports = r.rpcs.filter(value => value.operation === 'capture.state.report');
  assert.deepEqual(reports.map(value => value.page_socket_open), [true, false]);
  assert.equal(maximumActive, 1);
});

test('refusing Brain backoff survives 24 hours of worker restarts', async () => {
  let closes = 0;
  let reconnects = 0;
  const r = await rig({ initial: true, rpc: async (operation, request, r) => {
    closes++;
    r.session = null;
    r.coordinator.cancelCurrent();
    throw Object.assign(new Error('Refused'), { code: closes % 2 ? 'session_request_refused' : 'channel_closed' });
  } });
  const binding = { ...r.session };
  let historyPages = 0;
  const history = new HistoryAcquisitionCoordinator({ outbox: r.outbox,
    configuration: () => r.config, session: () => r.session, clock: () => r.clock,
    signer: { async read({ operation }) {
      if (operation === 'identity') return { operation, success: true, data: { id: '9001' } };
      historyPages++;
      return page(operation, [conversation(String(historyPages + 1000))], `next${historyPages}`);
    } }, delay: async () => {},
  });
  r.config.history_acquisition.pages_per_wake = 1;
  for (let minute = 0; minute < 1440; minute++) {
    r.clock = START + minute * 60_000;
    if (minute % 10 === 0) { r.coordinator.stop(); r.coordinator = r.create(); }
    await r.coordinator.wake('admission');
    const reconnect = r.session === null;
    if (reconnect) { reconnects++; r.session = { ...binding, connection_id: crypto.randomUUID() }; }
    if (reconnect || minute % 10 === 0) {
      await r.passive(message(`delivered${minute}`));
      await history.wake();
    }
  }
  assert.equal(r.rpcs.length, 29);
  assert.equal(closes, 29);
  assert.equal(reconnects, 29);
  assert.equal((await r.ids()).length, 172);
  assert.equal(r.calls.length, 0);
  assert.equal(historyPages, 172);
  assert.ok((await r.outbox.entries()).filter(e => e.acquisition_origin === 'signer').every(e => !('check_id' in e)));
});

test('history receives one reserved page within five minutes of catchup pressure', async () => {
  const r = await rig({ budget: 2, read: async q => {
    const offset = Number(q.parameters.query.cursor ?? 0);
    return page(q.operation, Array.from({ length: 100 }, (_, i) => conversation(String(1000 + offset + i))), String(offset + 100));
  } });
  await r.coordinator.allowance.historyPending(true);
  await r.coordinator.wake();
  assert.equal(r.calls.length, 1);
  assert.equal(await r.coordinator.allowance.reserve('history_list', 2), true);
  r.clock += 60_000;
  await r.coordinator.wake();
  assert.equal(r.calls.length, 3);
  r.clock += 240_000;
  await r.coordinator.wake();
  assert.equal(r.calls.length, 4);
  assert.equal(await r.coordinator.allowance.reserve('history_messages', 2), true);
});

test('half lease renews even when the minute allowance is exhausted', async () => {
  const r = await rig({ budget: 1 });
  await r.coordinator.wake();
  r.clock += 150_000;
  await r.coordinator.wake();
  assert.ok(r.rpcs.some(q => q.trigger === 'renew' && q.active_check_id === r.grant.check_id));
});

test('reaching local cap reports usage and requests suspension immediately', async () => {
  let automatic = 0;
  const r = await rig({ cap: 1, rpc: async (op, req, r) => {
    if (op === 'capture.state.report') { automatic = req.automatic_pages_today; return { acknowledged_seq: req.report_seq }; }
    if (automatic === 1) return { result: 'deferred', reason: 'daily_cap', retry_after_seconds: 43_200 };
    return r.grant;
  } });
  await r.coordinator.wake();
  assert.equal(automatic, 1);
  assert.ok(r.rpcs.some(q => q.trigger === 'renew'));
  assert.equal((await r.job()).phase, 'messages');
});

test('encrypted catchup jobs retain the cursor and allowance through reconstruction', async () => {
  const database = new FakeIndexedDb();
  const storage = createReadOnlyIndexedDbIngestionStorage(database, {
    databaseName: 'catchup-fixture', encryptionKey: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=' });
  const r = await rig({ storage, budget: 1 });
  await r.coordinator.wake();
  assert.equal((await r.job()).phase, 'messages');
  r.coordinator.stop();
  r.coordinator = r.create();
  await r.coordinator.wake('admission');
  assert.equal(r.calls.length, 1);
  r.clock += 60_000;
  await r.coordinator.wake();
  assert.equal((await r.job()).phase, 'completed');
  assert.equal(r.calls.length, 2);
});

test('lost grant response reuses the durable begin request after restart', async () => {
  let lost = false;
  const r = await rig({ rpc: async (op, request, r) => {
    if (op === 'capture.state.report') return { acknowledged_seq: request.report_seq };
    if (!lost) { lost = true; throw new Error('Lost grant response'); }
    return r.grant;
  } });
  await r.coordinator.wake('admission');
  r.coordinator.stop();
  r.coordinator = r.create();
  r.clock += 60_000;
  await r.coordinator.wake('admission');
  const begins = r.rpcs.filter(q => q.operation === 'history.check.begin');
  assert.equal(begins.length, 2);
  assert.equal(begins[1].request_id, begins[0].request_id);
  assert.equal((await r.job()).phase, 'completed');
});


test('a capture-state trigger arriving during a check is processed after that check', async () => {
  let release;
  let entered;
  const waiting = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { release = resolve; });
  const r = await rig({ list: [], read: async q => {
    if (q.operation === 'conversations') {
      entered();
      await gate;
    }
    return page(q.operation, []);
  } });
  r.grant.blind = true;
  r.state = { ...observing(), observing: false, reason: 'page_socket_closed' };

  const first = r.coordinator.wake('admission');
  await waiting;
  r.state = observing();
  const second = r.coordinator.wake('observing');
  release();
  await Promise.all([first, second]);

  const reports = r.rpcs.filter(value => value.operation === 'capture.state.report');
  assert.ok(reports.some(value => value.observing === true));
  assert.equal(r.rpcs.filter(value => value.operation === 'history.check.begin'
    && value.trigger === 'observing').length, 0);

  await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
  await r.coordinator.onIngestAcknowledged();

  assert.ok(r.rpcs.some(value => value.operation === 'history.check.begin'
    && value.trigger === 'observing'));
});

test('a pending check resumed by an acknowledgement waits for the current history page', async () => {
  const r = await rig({ list: [] });
  let release, entered;
  const waiting = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { release = resolve; });
  let historyWakes = 0;
  const both = coordinateAcquisition({ async wake() {
    if (++historyWakes === 2) { entered(); await gate; }
  } }, r.coordinator);
  await both.wake('admission');
  const second = both.wake('observing');
  await waiting;
  await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
  r.grant.check_id = crypto.randomUUID();
  const acknowledged = both.onIngestAcknowledged();
  assert.equal(r.calls.length, 1);
  release();
  await Promise.all([second, acknowledged]);
  assert.equal(r.calls.length, 2);
  assert.equal(historyWakes, 2);
  assert.equal((await r.job()).check_id, r.grant.check_id);
});

test('coordinated acquisition preserves a trigger that arrives while acquisition is running', async () => {
  let release;
  let entered;
  const waiting = new Promise(resolve => { entered = resolve; });
  const gate = new Promise(resolve => { release = resolve; });
  const triggers = [];
  let historyWakes = 0;
  const catchup = {
    async wake(trigger) {
      triggers.push(trigger);
      if (triggers.length === 1) {
        entered();
        await gate;
      }
    },
    reportCaptureState: async () => {},
    cancelCurrent() {},
    stop() {},
  };
  const history = {
    async wake() { historyWakes++; },
    cancelCurrent() {},
    stop() {},
    historyErrorCode() { return null; },
  };
  const coordinated = coordinateAcquisition(history, catchup);

  const first = coordinated.wake('admission');
  await waiting;
  const second = coordinated.wake('observing');
  release();
  await Promise.all([first, second]);

  assert.deepEqual(triggers, ['admission', 'observing']);
  assert.equal(historyWakes, 2);
});

for (const twin of ['read-only-durable-outbox', 'durable-outbox']) {
  test(`a passive arrival outside the reading waits for its own job in ${twin}`, async () => {
    const { DurableIngestOutbox: Outbox } = await import(`../transport/${twin}.mts`);
    const r = await rig({ Outbox, list: [conversation('101', stamp(-900_001))],
      messages: { '102': [message('live', '102', 1), message('missed', '102')] } });
    const save = r.outbox.saveHistoryJob.bind(r.outbox);
    let injected = false;
    r.outbox.saveHistoryJob = async (...args) => {
      if (!injected && args[0].counts.list === 1) {
        injected = true;
        await r.passive(message('live', '102', 1));
      }
      return save(...args);
    };
    await r.coordinator.wake();
    assert.deepEqual(await r.ids(), ['live']);
    assert.equal((await r.evidence('check.inventory_closed'))[0].omitted_chat_count, 0);
    assert.equal((await r.evidence('check.completed')).length, 1);
    r.coordinator.stop();
  });
}

for (const shift of ['delete', 'insert', 'anchor-delete']) {
  test(`offset ${shift} abandons without completing an incomplete inventory`, async () => {
    let list = Array.from({ length: 101 }, (_, i) => conversation(String(1000 + i), stamp(-900_001)));
    const r = await rig({ read: async q => {
      assert.equal(q.operation, 'conversations');
      const offset = Number(q.parameters.query.cursor ?? 0);
      if (offset > 0) {
        if (shift === 'delete') list.shift();
        else if (shift === 'anchor-delete') list.splice(99, 1);
        else list.unshift(conversation('999', stamp(-900_001)));
      }
      const items = list.slice(offset, offset + 100);
      return page(q.operation, items, offset + 100 < list.length ? String(offset + 100) : null);
    } });
    await r.coordinator.wake();
    assert.equal((await r.evidence('check.completed')).length, 0);
    assert.equal((await r.evidence('check.abandoned'))[0].reason, 'cursor_invalid');
    assert.equal(r.calls.length, 2);
    r.coordinator.stop();
  });
}

for (const size of [0, 100, 101, 199, 200, 1000]) {
  test(`overlapping inventory has an exact list budget for ${size} chats`, async () => {
    const list = Array.from({ length: size }, (_, i) => conversation(String(1000 + i), stamp(-900_001)));
    const r = await rig({ read: async q => {
      const offset = Number(q.parameters.query.cursor ?? 0);
      return page(q.operation, list.slice(offset, offset + 100), offset + 100 < size ? String(offset + 100) : null);
    } });
    await r.coordinator.wake();
    const expected = Math.max(1, Math.ceil((size - 1) / 99));
    const [end] = await r.evidence('check.completed');
    assert.deepEqual(end.counts, { list: expected, messages: 0, probes: 0 });
    assert.equal(end.pages_read, expected);
    assert.deepEqual(r.calls.map(q => q.cursor), Array.from({ length: expected }, (_, i) => i ? String(i * 99) : null));
    assert.equal((await r.evidence('check.inventory_closed'))[0].scanned, size);
    r.coordinator.stop();
  });
}
