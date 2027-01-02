import assert from 'node:assert/strict';
import test from 'node:test';
import { CatchupCoordinator } from '../transport/catchup-coordinator.mts';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { conversationJob, HistoryAcquisitionCoordinator } from '../transport/read-only-history-coordinator.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { createSignerReleaseFixture } from './signer-release-fixture.mjs';
import { closedInventory, traversalConfiguration, TRAVERSAL_ACCOUNT, TRAVERSAL_CREATOR,
  TRAVERSAL_TIME } from './signer-traversal-scenario.mjs';
import './unread-marks.mjs';

const START = Date.parse(TRAVERSAL_TIME);
const DAY = 86_400_000;
const PAGE_SIZE = 5;
const IDS = ['101', '102', '103', '104', '105', '106', '107'];
const LAST_ON_PAGE = '105';
const stamp = at => new Date(at).toISOString();
// Every chat gets one message a day, an hour before the day's reading.
const headId = (id, day = 0) => `${id}9${day}`;
const headAt = day => stamp(START + day * DAY - 3_600_000);

// The shape of a platform chat list entry. The fan's ID is the only identity it carries.
const entry = (id, day = 0) => ({ withUser: { id, name: `Synthetic ${id}` },
  lastMessage: { id: headId(id, day), createdAt: headAt(day) } });
const named = (id, day, name) => ({ ...entry(id, day), withUser: { id, name } });
const withLast = (id, day, lastMessage) => ({ ...entry(id, day), lastMessage });

const UNKNOWN_NAMES = [
  ['no name', (id, day) => named(id, day, null)],
  ['a name that is not text', (id, day) => named(id, day, 42)],
  ['a name with an unpaired surrogate', (id, day) => named(id, day, 'Synthetic \ud83d')],
];
const UNKNOWN_LAST_MESSAGES = [
  ['no last message', (id, day) => withLast(id, day, null)],
  ['a last message that is not an object', (id, day) => withLast(id, day, 'synthetic')],
  ['a last message without a readable ID or time', (id, day) => withLast(id, day, { id: {}, createdAt: 'not-a-time' })],
];
const UNKNOWN_FIELDS = [
  ...UNKNOWN_NAMES,
  ...UNKNOWN_LAST_MESSAGES,
  ['a last message without a readable ID', (id, day) => withLast(id, day, { ...entry(id, day).lastMessage, id: {} })],
  ['a last message without a readable time', (id, day) => withLast(id, day, { ...entry(id, day).lastMessage, createdAt: 'not-a-time' })],
  ['a last message before the year 1', (id, day) => withLast(id, day, { ...entry(id, day).lastMessage, createdAt: '0000-12-31T00:00:00Z' })],
  ['a last message after the year 9999', (id, day) => withLast(id, day, { ...entry(id, day).lastMessage, createdAt: 253_402_300_800 })],
  ['an update time that is not a time', (id, day) => ({ ...entry(id, day), updatedAt: 'not-a-time' })],
];

/** A synthetic site serving the day's list page by page and every chat's messages. */
async function installed(list) {
  const storage = new InMemoryIngestionStorage();
  const outbox = new DurableIngestOutbox({ storage, creatorAccountId: TRAVERSAL_ACCOUNT });
  await outbox.initialize();
  const fixture = createSignerReleaseFixture();
  const r = { outbox, list, day: 0, read: [], refusals: new Set(),
    configuration: traversalConfiguration({ page_size: PAGE_SIZE, pages_per_wake: 50 }),
    evidence: async type => (await outbox.entries()).map(item => item.change.evidence).filter(item => item?.type === type),
    messages: () => [...storage.stores.get('messages').keys()].sort(),
    name: id => storage.stores.get('chats').get(id).display_name,
    sent: async id => (await outbox.entries()).map(item => item.change.chat).filter(chat => chat?.chat_id === id) };
  fixture.reply = request => {
    if (request.operation === 'identity') return fixture.response({ id: TRAVERSAL_CREATOR });
    const url = new URL(request.url);
    if (request.operation === 'message-page') {
      const id = url.pathname.split('/').at(-2);
      r.read.push(id);
      return fixture.response({ list: Array.from({ length: r.day + 1 }, (_, index) => r.day - index).map(day => ({
        id: headId(id, day), chatUserId: id, fromUser: { id }, text: 'Synthetic', createdAt: headAt(day),
      })), hasMore: false });
    }
    const offset = Number(url.searchParams.get('offset') ?? 0);
    const page = r.list.slice(offset, offset + PAGE_SIZE);
    const nextOffset = offset + page.length;
    return fixture.response({ list: page, hasMore: nextOffset < r.list.length, nextOffset });
  };
  const signer = await fixture.createProvider();
  r.signer = { read: async request => {
    const result = await signer.read(request);
    if (result.success !== true) r.refusals.add(result.response.validation_error);
    return result;
  } };
  return r;
}

async function firstImport(r) {
  let clock = START;
  const coordinator = new HistoryAcquisitionCoordinator({ outbox: r.outbox, signer: r.signer,
    configuration: () => r.configuration, now: () => stamp(clock), clock: () => clock,
    session: () => ({ creator_account_id: TRAVERSAL_ACCOUNT, applied_config_revision: 'synthetic-config-v1' }) });
  let inventory;
  for (let wake = 0; wake < 20 && inventory?.phase !== 'closed'; wake += 1) {
    await coordinator.wake().catch(error => { if (error.code !== 'invalid_response') throw error; });
    inventory = (await r.outbox.historyJobs()).find(job => job.kind === 'inventory');
    clock += 60_000;
  }
  coordinator.stop();
  return { finished: inventory.boundary === 'inventory_end', refusals: [...r.refusals], read: r.read.toSorted() };
}

/** Runs a check over chats a finished first import has already read. */
async function check(kind, r) {
  if (!(await r.outbox.historyJobs()).some(job => job.kind === 'inventory')) {
    const inventory = await closedInventory(r.outbox);
    for (const id of IDS) {
      await r.outbox.saveHistoryJob({ ...conversationJob(inventory, { chat_id: id, platform_user_id: id,
        updated_at: headAt(0) }, inventory.lease_token), phase: 'complete', head_reconciled: true, boundary: 'history_start' });
    }
  }
  await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
  r.read.length = 0;
  let clock = START + r.day * DAY;
  const session = { creator_account_id: TRAVERSAL_ACCOUNT, applied_config_revision: 'synthetic-config-v1',
    config_auth_ticket: 'synthetic', agent_installation_id: crypto.randomUUID() };
  const grant = { result: 'granted', check_id: crypto.randomUUID(), kind, gap_epoch: 1, owed_chats: [],
    uncertain_since: stamp(clock - 7_200_000), granted_at: stamp(clock), blind: false, page_budget: 200, resume: false };
  const coordinator = new CatchupCoordinator({ outbox: r.outbox, signer: r.signer, clock: () => clock,
    configuration: () => r.configuration, session: () => session, delay: async () => {},
    captureState: async () => ({ observing: true, reason: 'ok', runnable: true,
      tabs: { armed: 1, frozen: 0, discarded: 0 }, page_socket_open: true, drops: { expired: 0, rejected: 0 } }),
    rpc: async (operation, request) => operation === 'capture.state.report' ? { acknowledged_seq: request.report_seq }
      : { ...grant, resume: request.active_check_id !== null, lease_expires_at: stamp(clock + 300_000) } });
  let job;
  for (let wake = 0; wake < 20 && !['completed', 'abandoned'].includes(job?.phase); wake += 1) {
    await coordinator.wake('alarm');
    job = await r.outbox.historyJob('catchup:active');
    assert.equal(job.check_id, grant.check_id);
    clock += 60_000;
  }
  coordinator.stop();
  const completed = (await r.evidence('check.completed')).find(item => item.generation_id === grant.check_id);
  return { finished: job.phase === 'completed', refusals: [...r.refusals], read: r.read.toSorted(),
    ...(kind === 'canary' ? { confirmed: completed?.heads.map(head => head.chat_id).sort() ?? [] } : {}) };
}

const catchUp = r => check('catch_up', r);
const hourlyCheck = r => check('canary', r);
const RUNS = [['first import', firstImport], ['catch-up', catchUp], ['hourly check', hourlyCheck]];
const DONE = { finished: true, refusals: [] };

test('a list of readable entries is read to its end', async () => {
  const list = IDS.map(id => entry(id));
  assert.deepEqual(await firstImport(await installed(list)), { ...DONE, read: IDS });
  assert.deepEqual(await catchUp(await installed(list)), { ...DONE, read: IDS });
  assert.deepEqual(await hourlyCheck(await installed(list)), { ...DONE, read: [], confirmed: IDS.slice(0, PAGE_SIZE) });
});

for (const [fault, odd] of UNKNOWN_FIELDS) {
  test(`one entry with ${fault} does not stop the chats around it`, async () => {
    const list = IDS.map(id => id === LAST_ON_PAGE ? odd(id) : entry(id));
    for (const read of [firstImport, catchUp]) {
      const r = await installed(list);
      assert.deepEqual(await read(r), { ...DONE, read: IDS });
      assert.deepEqual(r.messages(), IDS.map(id => headId(id)));
    }
    const { read, ...outcome } = await hourlyCheck(await installed(list));
    assert.deepEqual(outcome, { ...DONE, confirmed: IDS.slice(0, PAGE_SIZE) });
    assert.ok(read.every(id => id === LAST_ON_PAGE) && read.length <= 1, 'only the odd entry may cost a read');
  });
}

for (const [fault, odd] of UNKNOWN_LAST_MESSAGES) {
  test(`a list where every entry has ${fault} is slower and still finishes`, async () => {
    const list = IDS.map(id => odd(id));
    assert.deepEqual(await firstImport(await installed(list)), { ...DONE, read: IDS });
    assert.deepEqual(await catchUp(await installed(list)), { ...DONE, read: IDS });
    assert.deepEqual(await hourlyCheck(await installed(list)), { ...DONE, read: IDS.slice(0, 3), confirmed: IDS.slice(0, 3) });
  });
}

const chat = (id, fields) => ({ chat_id: id, record_kind: 'placeholder', platform_user_id: id,
  display_name: `Synthetic ${id}`, updated_at: null, ...fields });
const unnamed = id => chat(id, { platform_user_id: null, display_name: null });
const known = id => chat(id, { record_kind: 'full', updated_at: stamp(START - DAY) });
const deliver = async (r, chats) => {
  for (const value of chats) await r.outbox.enqueue({ type: 'chat.upsert', chat: value });
  await r.outbox.acknowledge(r.outbox.identityState().last_source_seq);
};
const arrive = (r, id) => r.outbox.enqueueMessageWithParent({ type: 'message.upsert', message: {
  message_id: `${id}99`, chat_id: id, sender_platform_user_id: id, text: 'Synthetic', sent_at: headAt(0), direction: 'inbound',
} }, { type: 'chat.upsert', chat: unnamed(id) });

for (const [fault, odd] of UNKNOWN_LAST_MESSAGES) {
  for (const [run, read] of RUNS) {
    test(`${run}: an entry with ${fault} gives a chat its name and never an activity time`, async () => {
      const [fresh, started, stored] = IDS;
      const r = await installed(IDS.map(id => [fresh, started, stored].includes(id) ? odd(id) : entry(id)));
      await deliver(r, [unnamed(started), known(stored)]);
      assert.equal((await read(r)).finished, true);
      assert.deepEqual(await r.sent(fresh), [chat(fresh)]);
      assert.deepEqual(await r.sent(started), [chat(started)], 'a chat known from a message gets its name');
      assert.deepEqual(await r.sent(stored), [], 'a chat with a known time stays as it is');
      assert.equal(r.name(stored), `Synthetic ${stored}`);

      await deliver(r, []);
      for (const id of [fresh, started, stored]) assert.equal((await arrive(r, id)).items.length, 1, 'only the message is sent');
      Object.assign(r, { list: r.list.map(({ withUser: { id }, ...item }) => id === fresh ? named(id, 0, null)
        : { ...item, withUser: { id, name: null } }) });
      assert.equal((await catchUp(r)).finished, true);
      assert.deepEqual(await r.sent(fresh), [chat(fresh, { record_kind: 'full', updated_at: headAt(0) })],
        'a known time without a name keeps the stored name');
      for (const id of [started, stored]) {
        assert.deepEqual(await r.sent(id), []);
        assert.equal(r.name(id), `Synthetic ${id}`);
      }
    });
  }
}

for (const [fault, odd] of UNKNOWN_NAMES) {
  test(`a chat first seen with ${fault} is named once it is active again, and keeps that name`, async () => {
    const id = IDS[0];
    const r = await installed([odd(id, 0), entry(IDS[1], 0)]);
    await firstImport(r);
    assert.equal(r.name(id), null);
    for (const [day, item] of [[1, entry(id, 1)], [2, odd(id, 2)]]) {
      Object.assign(r, { day, list: [item, entry(IDS[1], day)] });
      assert.equal((await catchUp(r)).finished, true);
      assert.equal(r.name(id), `Synthetic ${id}`);
    }
  });
}

for (const [run, read] of RUNS) {
  test(`${run}: a page with an entry without a person is refused`, async () => {
    const r = await installed(IDS.map(id => ({ ...entry(id), ...(id === LAST_ON_PAGE ? { withUser: null } : {}) })));
    const { confirmed = [], ...outcome } = await read(r);
    assert.deepEqual(outcome, { finished: false, refusals: ['invalid_conversation_user'], read: [] });
    assert.deepEqual(confirmed, []);
    assert.deepEqual(r.messages(), []);
  });
}
