// Every message request names a position, so reading leaves the unread marks of the synthetic site alone.
import assert from 'node:assert/strict';
import test from 'node:test';
import { CatchupCoordinator } from '../transport/catchup-coordinator.mts';
import { messagePageCursor } from '../transport/history-page.mts';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { conversationJob, HistoryAcquisitionCoordinator } from '../transport/read-only-history-coordinator.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { cursorAt, NEWEST_ID } from './message-site.mjs';
import { createSignerReleaseFixture, EXPECTED_ID, TIMESTAMP } from './signer-release-fixture.mjs';
import { closedInventory, traversalConfiguration, TRAVERSAL_ACCOUNT } from './signer-traversal-scenario.mjs';
import './unread-marks.mjs';

const iso = time => new Date(time).toISOString();
const range = (first, last) => Array.from({ length: last - first + 1 }, (_, index) => String(first + index));
const UNSAFE = ['50', '', 'msg1.101.', 'msg1.101.0', 'msg1.101.050', 'msg1.101.50.49', 'msg1.102.50', 'MSG1.101.50'];

/** Unread chats with their message IDs, read through the installed connector. Every wake is a new worker. */
async function site(chats, { sizes = null, named = true, ...policy } = {}) {
  const f = createSignerReleaseFixture();
  const storage = new InMemoryIngestionStorage();
  const configuration = traversalConfiguration({ page_size: 2, retry_limit: 3, ...policy });
  const r = { clock: TIMESTAMP, unread: new Set(Object.keys(chats)), asked: [], requests: [],
    listed() {}, refuses: () => false };
  f.reply = request => {
    const url = new URL(request.url);
    if (request.operation === 'identity') return f.response({ id: EXPECTED_ID });
    if (request.operation === 'conversations') {
      const list = Object.entries(chats).map(([id, messages]) => ({ id, withUser: { id, name: 'Synthetic' },
        lastMessage: named && messages.length
          ? { id: messages.at(-1), createdAt: iso(TIMESTAMP - 60_000), fromUser: { id } } : null }));
      r.listed();
      const from = Number(url.searchParams.get('offset')), next = from + Number(url.searchParams.get('limit'));
      return f.response({ list: list.slice(from, next), hasMore: next < list.length, nextOffset: next });
    }
    const chat = url.pathname.split('/').at(-2), below = url.searchParams.get('id');
    r.asked.push([chat, below]);
    if (below === null) r.unread.delete(chat);
    if (r.refuses(chat, below)) return f.response({}, 503);
    const older = chats[chat].filter(id => below === null || BigInt(id) < BigInt(below)).reverse();
    const page = older.slice(0, sizes ? sizes.shift() : Number(url.searchParams.get('limit')));
    return f.response({ hasMore: sizes ? sizes.length > 0 : older.length > page.length,
      list: page.map(id => ({ id, fromUser: { id: chat }, text: 'Synthetic', createdAt: iso(TIMESTAMP - 60_000) })) });
  };
  const provider = await f.createProvider();
  const signer = { read(request) { r.requests.push(request); return provider.read(request); } };
  const session = { creator_account_id: TRAVERSAL_ACCOUNT, applied_config_revision: 'synthetic-config-v1',
    config_auth_ticket: 'synthetic', agent_installation_id: crypto.randomUUID() };
  const shared = async () => {
    r.clock += 60_000;
    r.outbox = new DurableIngestOutbox({ storage, creatorAccountId: TRAVERSAL_ACCOUNT });
    await r.outbox.initialize();
    return { outbox: r.outbox, signer, clock: () => r.clock, configuration: () => configuration,
      session: () => session, delay: async () => {} };
  };
  r.read = async () => {
    const history = new HistoryAcquisitionCoordinator({ ...await shared(), now: () => iso(r.clock) });
    try { await history.wake(); return null; } catch (error) { return error.code; } finally { history.stop(); }
  };
  r.check = async (kind = 'catch_up') => {
    const common = await shared();
    r.grant ??= { result: 'granted', check_id: crypto.randomUUID(), kind, gap_epoch: 1, owed_chats: [],
      uncertain_since: iso(TIMESTAMP), granted_at: iso(r.clock), blind: false, page_budget: 200 };
    const check = new CatchupCoordinator({ ...common, dailyCap: 1000, workerInstanceId: crypto.randomUUID(),
      captureState: async () => ({ observing: true, reason: 'ok', runnable: true, page_socket_open: true,
        tabs: { armed: 1, frozen: 0, discarded: 0 }, drops: { expired: 0, rejected: 0 } }),
      rpc: async (operation, request) => operation === 'capture.state.report'
        ? { acknowledged_seq: request.report_seq }
        : { ...r.grant, lease_expires_at: iso(r.clock + 300_000), resume: request.active_check_id !== null } });
    try { await check.wake(); } finally { check.stop(); }
    return r.outbox.historyJob('catchup:active');
  };
  // A finished reading, with an unfinished job where a position or a phase is given.
  r.known = async (unfinished = {}) => {
    const { outbox } = await shared();
    const inventory = await closedInventory(outbox);
    for (const id of Object.keys(chats)) {
      const job = conversationJob(inventory, { chat_id: id, platform_user_id: id, updated_at: null }, inventory.lease_token);
      await outbox.saveHistoryJob({ ...job, ...(Object.hasOwn(unfinished, id) ? { cursor: unfinished[id] }
        : { phase: 'complete', head_reconciled: true, boundary: 'history_start' }) });
    }
  };
  r.job = id => r.outbox.historyJobs().then(jobs => jobs.find(job => job.kind === 'conversation' && job.conversation_id === id));
  r.evidence = async type => (await r.outbox.entries()).filter(entry => entry.change.evidence?.type === type).map(entry => entry.change.evidence);
  r.stored = () => [...storage.stores.get('messages').values()].filter(row => !row.tombstone).map(row => row.message_id)
    .sort((a, b) => (BigInt(a) < BigInt(b) ? -1 : 1));
  r.positions = chat => r.asked.filter(([id]) => id === chat).map(([, below]) => below);
  r.end = () => {
    assert.ok(r.asked.length);
    assert.deepEqual(r.asked.filter(([, below]) => below === null), [], 'requests without a position');
    assert.deepEqual([...r.unread], Object.keys(chats), 'unread marks');
    for (const request of r.requests.filter(value => value.operation === 'message-page')) {
      assert.equal(request.historyEvidence, 'connector-history/v1');
      assert.equal(Object.hasOwn(request, 'mediaAddresses'), false);
    }
  };
  return r;
}

test('a first reading keeps every mark over pages, failures and a new worker at every page', async () => {
  const r = await site({ 101: range(1, 5), 102: range(11, 11), 103: range(21, 24) });
  const failing = new Set([NEWEST_ID, '4']);
  r.refuses = (chat, below) => chat === '101' && failing.delete(below);
  const failures = [];
  for (let wake = 0; wake < 30; wake += 1) failures.push(await r.read());
  assert.deepEqual(failures.filter(Boolean), ['upstream_unavailable', 'upstream_unavailable']);
  assert.deepEqual(r.positions('101'), [NEWEST_ID, NEWEST_ID, '4', '4', '2']);
  assert.deepEqual(r.positions('102'), [NEWEST_ID]);
  assert.deepEqual(r.positions('103'), [NEWEST_ID, '23']);
  assert.deepEqual(r.stored(), [...range(1, 5), '11', ...range(21, 24)]);
  assert.equal((await r.evidence('conversation.history_started')).length, 3);
  r.end();
});

test('pages of 5, 3, 10, 5 and 0 messages give 23 different messages', async () => {
  const r = await site({ 101: range(1, 23) }, { sizes: [5, 3, 10, 5, 0], page_size: 10, pages_per_wake: 10 });
  assert.equal(await r.read(), null);
  assert.deepEqual(r.positions('101'), [NEWEST_ID, '19', '16', '6', '1']);
  assert.deepEqual(r.stored(), range(1, 23));
  assert.equal((await r.job('101')).phase, 'complete');
  r.end();
});

test('a message that arrives between the list and the read is in the first page', async () => {
  const chats = { 101: range(1, 3) };
  const first = await site(chats, { pages_per_wake: 10 });
  first.listed = () => chats[101].push('4');
  assert.equal(await first.read(), null);
  assert.deepEqual(first.stored(), range(1, 4));
  first.end();
  const daily = await site(chats, { pages_per_wake: 10 });
  await daily.known();
  daily.listed = () => chats[101].push('5');
  assert.equal((await daily.check()).phase, 'completed');
  assert.deepEqual(daily.stored(), range(1, 5));
  daily.end();
});

test('positions above 2^53 keep every digit', async () => {
  const ids = ['90071992547409930', '90071992547409951', '90071992547409952', '90071992547409953'];
  const r = await site({ 101: ids }, { pages_per_wake: 10 });
  await r.known({ 101: cursorAt('101', ids[3]) });
  assert.equal(await r.read(), null);
  assert.deepEqual(r.positions('101'), [ids[3], ids[1]]);
  assert.deepEqual(r.stored(), ids.slice(0, 3));
  r.end();
});

for (const older of [[], ['5']]) {
  test(`a listed message above the first position leaves the chat unfinished with ${older.length} older messages`, async () => {
    const r = await site({ 101: [...older, '9007199254740995'] }, { pages_per_wake: 10 });
    assert.equal(await r.read(), 'missing_head');
    const job = await r.job('101');
    assert.notEqual(job.phase, 'complete');
    assert.equal(job.last_error_code, 'missing_head');
    r.end();
  });
}

test('the daily check keeps every mark over pages and new workers, and so does the repair of a gap', async () => {
  const r = await site({ 101: range(1, 5), 102: range(11, 13) });
  await r.known();
  r.refuses = (chat) => chat === '102';
  let job;
  for (let wake = 0; wake < 8 && job?.phase !== 'completed'; wake += 1) job = await r.check();
  assert.equal(job.phase, 'completed');
  assert.deepEqual(r.positions('101'), [NEWEST_ID, '4', '2']);
  assert.deepEqual(r.positions('102'), [NEWEST_ID]);
  assert.deepEqual((await r.evidence('check.chat_reconciled')).map(item => item.chat_id), ['101']);
  r.refuses = () => false;
  for (let wake = 0; wake < 3; wake += 1) assert.equal(await r.read(), null);
  assert.deepEqual(r.positions('102'), [NEWEST_ID, NEWEST_ID, '12']);
  assert.ok((await r.evidence('conversation.head_reconciled')).at(-1).reconciled_through);
  assert.deepEqual(r.stored(), [...range(1, 5), ...range(11, 13)]);
  r.end();
});

test('the hourly check keeps the marks of the chats it opens', async () => {
  const r = await site({ 101: range(1, 5), 102: range(11, 13) }, { named: false, pages_per_wake: 10 });
  await r.known();
  assert.equal((await r.check('canary')).phase, 'completed');
  assert.deepEqual(r.asked, [['101', NEWEST_ID], ['102', NEWEST_ID]]);
  r.end();
});

test('a stored position goes out as it is and anything else is refused', () => {
  assert.equal(messagePageCursor('101', null), cursorAt('101'));
  for (const id of ['1', '50', '9007199254740993', '9'.repeat(200)]) {
    assert.equal(messagePageCursor('101', cursorAt('101', id)), cursorAt('101', id));
  }
  for (const stored of [...UNSAFE, undefined]) {
    assert.throws(() => messagePageCursor('101', stored), { code: 'invalid_request' }, String(stored));
  }
  assert.throws(() => messagePageCursor('1.2', null), { code: 'invalid_request' });
});

for (const stored of UNSAFE) {
  test(`the stored position ${JSON.stringify(stored)} is refused before a request leaves`, async () => {
    const r = await site({ 101: range(1, 3) });
    await r.known({ 101: stored });
    assert.equal(await r.read(), 'invalid_request');
    const job = await r.job('101');
    assert.deepEqual([job.phase, job.cursor, job.last_error_code], ['history', stored, 'invalid_request']);
    assert.deepEqual(r.requests, []);

    const daily = await site({ 101: range(1, 3) });
    await daily.known();
    const check = await daily.check();
    assert.equal(check.phase, 'messages');
    check.frozen['101'].cursor = stored;
    await daily.outbox.saveHistoryJob(check);
    await daily.check();
    assert.deepEqual(daily.asked, []);
    assert.deepEqual((await daily.evidence('check.chat_reconciled')), []);
    assert.notEqual((await daily.job('101')).phase, 'complete', 'the reading takes the chat over');
    assert.equal(await daily.read(), null);
    daily.end();
  });
}

test('an empty first page is no beginning of a chat with a listed message, even when that message is stored', async () => {
  const stored = { type: 'message.upsert', message: { message_id: '3', chat_id: '101', sender_platform_user_id: '101',
    text: 'Synthetic', sent_at: iso(TIMESTAMP - 60_000), direction: 'inbound' } };
  const removed = { type: 'message.delete', message_id: '3', chat_id: '101' };
  for (const change of [stored, removed]) {
    const first = await site({ 101: range(1, 3) }, { sizes: [0], pages_per_wake: 10 });
    await first.known({ 101: null });
    await first.outbox.saveHistoryJob({ ...await first.job('101'), required_heads: ['3'] });
    const daily = await site({ 101: range(1, 3) }, { sizes: [0], pages_per_wake: 10 });
    await daily.known();
    for (const r of [first, daily]) await r.outbox.enqueue(change);
    const failed = change === stored;
    assert.equal(await first.read(), failed ? 'missing_head' : null);
    assert.equal((await first.evidence('conversation.history_started')).length, failed ? 0 : 1);
    assert.equal((await daily.check()).phase, 'completed');
    assert.equal((await daily.evidence('check.chat_reconciled')).length, failed ? 0 : 1);
    assert.equal((await daily.job('101')).phase === 'complete', !failed);
    for (const r of [first, daily]) r.end();
  }
});
