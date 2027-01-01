// Doing the same work again leaves every store as large as it was.
import assert from 'node:assert/strict';
import test from 'node:test';
import { INGESTION_STORES } from '../transport/read-only-durable-outbox.mts';
import { DAY, messagesOf, readingRig, START } from './reading-scenario.mjs';

const FEW = 3;
const MANY = 12;

const NOT_WRITTEN = { [INGESTION_STORES.credentials]: 'two rows with fixed keys, written by the signer' };

const message = (r, chat = '101') => ({ type: 'message.upsert', message: { message_id: `m${chat}`, chat_id: chat,
  sender_platform_user_id: chat, text: `Changed ${r.round}`, sent_at: new Date(START - DAY).toISOString(), direction: 'inbound' } });
const refuse = (...chats) => chat => messagesOf(chat, 0)
  .map(row => chats.includes(chat) ? { ...row, sender_platform_user_id: 'other' } : row);
const refusing = refuse('102');
const inventories = async r => (await r.outbox.historyJobs()).filter(job => job.kind === 'inventory');

/** The app lost every message that it had confirmed. */
async function restoreAppStore(r) {
  await r.acknowledge();
  await r.outbox.reconcileCheckpoint(0);
  const { snapshot_id: id, chunk_count: next_expected_chunk_index, through_seq: through } = await r.outbox.prepareSnapshot();
  await r.outbox.acknowledge(through, id, { snapshot_id: id, next_expected_chunk_index, committed: true });
}

const ACTIVITIES = {
  async 'a chat list that never ends'(r) {
    r.listFails = true;
    await r.reading();
    assert.ok((await inventories(r)).some(job => job.phase === 'closed' && job.boundary === null));
  },
  async 'a complete reading after another consent'(r) {
    r.consent += 1;
    await r.reading();
    assert.ok((await inventories(r)).some(job => job.phase === 'closed' && job.boundary === 'inventory_end'
      && job.authorization_revision === `synthetic-consent-v${r.consent}`));
  },
  async 'a reading that is refused a chat'(r) {
    if (r.round === 1) await r.reading();
    r.messages = refusing;
    r.consent += 1;
    await r.reading();
    assert.equal(r.chatsRead.filter(chat => chat === '102').length, 2, 'once before the refusal and once for it');
    assert.equal(stored(r, INGESTION_STORES.coverageEvidence).filter(row => row.evidence.unread_reason === 'refused').length, 1);
  },
  async 'a message check'(r) {
    if (r.round === 1) await r.reading();
    await r.check();
  },
  async 'a changed message on an open page'(r) {
    await r.outbox.enqueueDelivery({ change: message(r), payloadDigest: `digest-${r.round}`,
      delivery: { delivery_id: crypto.randomUUID(), created_at_ms: r.clock },
      parentChange: { type: 'chat.upsert', chat: { chat_id: '101', record_kind: 'placeholder',
        platform_user_id: null, display_name: null, updated_at: null } }, now: () => r.clock });
  },
  async 'a snapshot'(r) {
    await r.outbox.enqueue(message(r));
    await r.acknowledge();
    const { snapshot_id: id, chunk_count: next_expected_chunk_index } = await r.outbox.prepareSnapshot();
    await r.outbox.acknowledge(r.outbox.identityState().last_source_seq, id,
      { snapshot_id: id, next_expected_chunk_index, committed: true });
  },
  async 'an app store restored from an earlier copy'(r) {
    await r.outbox.enqueue(message(r));
    await restoreAppStore(r);
  },
  async 'a saved configuration'(r) {
    await r.outbox.saveAppliedConfig({ config_revision: `synthetic-config-v${r.round}` });
  },
};

async function repeat(activity, rounds) {
  const r = await readingRig();
  while (r.round < rounds) {
    r.round += 1;
    await activity(r);
    await r.acknowledge();
    r.clock += 2 * DAY;
  }
  return r;
}
const rows = r => Object.fromEntries([...r.storage.stores].map(([name, values]) => [name, values.size]));
const stored = (r, store) => [...r.storage.stores.get(store).values()];
const countedEvidence = r => stored(r, INGESTION_STORES.meta)[0].entity_counts.coverage_evidence;

const written = new Set();
for (const [name, activity] of Object.entries(ACTIVITIES)) {
  test(`${name} leaves no more rows after ${MANY} times than after ${FEW}`, async () => {
    const [few, many] = [await repeat(activity, FEW), await repeat(activity, MANY)];
    for (const { writes } of many.storage.transactions) for (const { store } of writes) written.add(store);
    const before = rows(few);
    const grown = Object.entries(rows(many)).filter(([store, count]) => count > before[store])
      .map(([store, count]) => `${store}: ${before[store]} to ${count}`);
    assert.deepEqual(grown, []);
    assert.equal(countedEvidence(many), stored(many, INGESTION_STORES.coverageEvidence).length);
  });
}

const OLD_CHATS = Array.from({ length: 150 }, (_, index) => String(1000 + index));
const member = (generation_id, conversation_id) => ({ type: 'coverage.observed',
  evidence: { type: 'inventory.member', generation_id, conversation_id } });

// Two pages of evidence and two of chats, and a stop before each of them commits.
for (const stop of [1, 2, 3, 4]) {
  test(`the next wake goes on when one stops at page ${stop} of the rows that a reading left`, async () => {
    const r = await readingRig();
    await r.reading();
    const ofOneReading = stored(r, INGESTION_STORES.coverageEvidence).length;
    const old = (await r.outbox.historyJobs()).find(job => job.conversation_id === '102');
    for (const chat of OLD_CHATS) {
      await r.outbox.enqueue(member(old.generation_id, chat));
      await r.outbox.saveHistoryJob({ ...old, job_id: `${old.generation_id}:conversation:${chat}`, conversation_id: chat });
    }
    const ofOld = () => [...stored(r, INGESTION_STORES.coverageEvidence).map(row => row.evidence), ...stored(r, INGESTION_STORES.historyJobs)]
      .filter(row => row.generation_id === old.generation_id).length;
    const before = ofOld();
    r.consent += 1;
    const run = r.storage.runTransaction;
    let pages = 0;
    r.storage.runTransaction = (mode, stores, work) => {
      const removes = mode === 'readwrite' && [`${INGESTION_STORES.meta},${INGESTION_STORES.coverageEvidence}`,
        INGESTION_STORES.historyJobs].includes(stores.join());
      if (removes && (pages += 1) === stop) return Promise.reject(new Error('The worker stopped'));
      return run(mode, stores, work);
    };

    await assert.rejects(r.reading(), /The worker stopped/);
    assert.equal(ofOld() < before, stop > 1);
    assert.equal(countedEvidence(r), stored(r, INGESTION_STORES.coverageEvidence).length);
    assert.equal((await inventories(r)).length, 1, 'the list is the last to go');

    await r.reading();
    assert.equal(ofOld(), 0);
    assert.equal(stored(r, INGESTION_STORES.coverageEvidence).length, ofOneReading);
    assert.equal(countedEvidence(r), ofOneReading);
  });
}

test('the current reading keeps its evidence when it goes on beside what an earlier version left', async () => {
  const r = await readingRig();
  for (const chat of OLD_CHATS) await r.outbox.enqueue(member('an-old-reading', chat));
  await r.reading();
  await r.outbox.enqueue(member('an-old-reading', 'a-later-chat'));
  const [current] = await inventories(r);
  const ofCurrent = () => stored(r, INGESTION_STORES.coverageEvidence).filter(row => row.evidence.generation_id === current.generation_id);
  const own = ofCurrent();
  await r.outbox.saveHistoryJob({ ...current, job_id: 'an-old-reading:inventory', generation_id: 'an-old-reading',
    as_of: new Date(START - DAY).toISOString() });

  await r.reading();
  assert.ok(own.length);
  assert.deepEqual(ofCurrent(), own);
  assert.equal(stored(r, INGESTION_STORES.coverageEvidence).length, own.length);
  assert.equal(countedEvidence(r), own.length);
  assert.deepEqual(await inventories(r), [current]);
});

const gapsAfterReading = async (r, version, messages) => {
  Object.assign(r, { version, messages, consent: r.consent + 1 });
  await r.reading();
  return stored(r, INGESTION_STORES.recoveryGaps);
};

test('the record of a refusal stays until another version has read the chat', async () => {
  const r = await readingRig();
  await r.reading();
  const refusal = [{ chat_id: '102', missing_count: 0, refused_version: '1' }];
  assert.deepEqual(await gapsAfterReading(r, '1', refusing), refusal);
  assert.deepEqual(await gapsAfterReading(r, '1', messagesOf), refusal);
  assert.deepEqual(await gapsAfterReading(r, '2', () => { throw new Error('offline'); }), refusal);
  assert.deepEqual(await gapsAfterReading(r, '2', messagesOf), []);
});

test('a refusal and the count of lost messages leave each other as they are', async () => {
  const r = await readingRig();
  await r.reading();
  await restoreAppStore(r);
  const others = chat => messagesOf(chat, 0).map(row => ({ ...row, id: `another-${chat}` }));
  const lost = { chat_id: '102', missing_count: 1 };
  assert.deepEqual(await gapsAfterReading(r, '1', refusing), [{ ...lost, refused_version: '1' }]);
  assert.deepEqual(await gapsAfterReading(r, '2', others), [lost]);
  assert.deepEqual(await gapsAfterReading(r, '2', refusing), [{ ...lost, refused_version: '2' }]);
  await r.outbox.enqueue(message(r, '102'));
  assert.deepEqual(stored(r, INGESTION_STORES.recoveryGaps), [{ chat_id: '102', missing_count: 0, refused_version: '2' }]);
});

test('another worker goes on with a reading that stopped after the first of two refusals', async () => {
  const r = await readingRig();
  await r.reading();
  const refused = await gapsAfterReading(r, '1', refuse('101', '102'));
  assert.deepEqual(refused.map(row => row.chat_id), ['101', '102']);
  r.consent += 1;
  r.chatsRead.length = 0;
  const commit = r.outbox.commitPage.bind(r.outbox);
  r.outbox.commitPage = async page => {
    const result = await commit(page);
    if (page.jobPatch.refused_version) throw new Error('The worker stopped');
    return result;
  };
  await assert.rejects(r.reading(), /The worker stopped/);
  assert.deepEqual(r.chatsRead, []);

  r.outbox.commitPage = commit;
  await r.reading();
  assert.deepEqual(r.chatsRead, ['103']);
  assert.deepEqual((await inventories(r)).map(job => [job.phase, job.boundary]), [['closed', 'inventory_end']]);
  assert.deepEqual(stored(r, INGESTION_STORES.coverageEvidence).filter(row => row.evidence.unread_reason === 'refused')
    .map(row => row.evidence.conversation_id).sort(), ['101', '102']);
});

test('every store is written by one of these activities or named as an exception', () => {
  const missed = Object.values(INGESTION_STORES).filter(store => !written.has(store));
  assert.deepEqual(missed.sort(), Object.keys(NOT_WRITTEN).sort());
});
