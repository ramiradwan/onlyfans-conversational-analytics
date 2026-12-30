import assert from 'node:assert/strict';
import test from 'node:test';
import { PREVIEW_METRICS_STORAGE_KEY, LEGACY_PREVIEW_METRICS_STORAGE_KEY,
  PreviewMetricsStore, PREVIEW_MAX_ENTRIES } from '../runtime/preview-metrics.mts';

import { FakeIndexedDb } from './fake-indexeddb.mjs';

const NOW = '2030-01-08T12:00:00.000Z';
function observation(id = 'message-synthetic', overrides = {}) {
  return { kind: 'message', creator_id: 'creator-synthetic', chat_id: 'chat-synthetic',
    record_id: id, observed_at: NOW, activity_at: '2030-01-07T11:00:00.000Z', direction: 'inbound', ...overrides };
}
function storageArea() {
  const values = {};
  return { values, async get(keys) { return structuredClone(Object.fromEntries(keys
    .filter((key) => Object.hasOwn(values, key)).map((key) => [key, values[key]]))); },
  async remove(keys) { for (const key of keys) delete values[key]; } };
}
function harness() {
  const storage = storageArea(); let clock = new Date(NOW);
  const indexedDb = new FakeIndexedDb();
  const row = () => indexedDb.databaseStates.get('ofca-preview')?.stores.get('activity').records.get('current');
  return { storage, indexedDb, row, setNow: (value) => { clock = new Date(value); },
    reopen: () => new PreviewMetricsStore({ storage, indexedDb, now: () => clock }) };
}

test('reload, pagination overlap, multiple tabs and store restart count each source entity once', async () => {
  const h = harness(); let store = h.reopen();
  await Promise.all([store.record(observation()), store.record(observation()), store.record(observation('second'))]);
  store = h.reopen();
  await store.record(observation());
  await store.record({ kind: 'chat', creator_id: 'creator-synthetic', record_id: 'chat-synthetic',
    observed_at: NOW, activity_at: '2030-01-08T10:00:00Z' });
  const result = await store.summary();
  assert.equal(result.message_observations, 2);
  assert.equal(result.chat_observations, 1);
  assert.equal(result.inbound_observations, 2);
  assert.equal(result.days.find((day) => day.day === '2030-01-07').message_observations, 2);
});

test('activity date, not read date, defines the seven UTC day window', async () => {
  const h = harness(); const store = h.reopen();
  await store.record(observation('expired', { activity_at: '2030-01-01T23:59:59Z' }));
  await store.record(observation('first-day', { activity_at: '2030-01-02T00:00:00Z' }));
  await store.record(observation('future', { activity_at: '2030-01-08T12:01:00Z' }));
  assert.equal((await store.summary()).message_observations, 1);
  h.setNow('2030-01-09T00:00:00Z');
  assert.equal((await store.prune()).message_observations, 0);
  assert.equal(await store.encrypted.read(), undefined);
});

test('persisted state and summary contain no raw IDs, message text, URLs or exact timestamps', async () => {
  const h = harness(); const store = h.reopen(); await store.record(observation());
  const saved = JSON.stringify(await store.encrypted.read());
  for (const value of ['creator-synthetic', 'chat-synthetic', 'message-synthetic', NOW, '11:00:00', 'http']) {
    assert.equal(saved.includes(value), false, value);
  }
  const state = await store.encrypted.read();
  assert.match(state.key, /^[a-f0-9]{64}$/);
  const summary = JSON.stringify(await store.summary());
  assert.equal(summary.includes(state.key), false);
  assert.equal(summary.includes(state.active_account), false);
  await assert.rejects(store.record({ ...observation(), text: 'forbidden-content' }), /Invalid preview/);
});

test('creator, chat and record kind namespace deduplication; direction correction does not add a message', async () => {
  const h = harness(); const store = h.reopen();
  await store.record(observation('shared', { direction: 'unknown' }));
  await store.record(observation('shared', { direction: 'outbound' }));
  await store.record(observation('shared', { direction: 'unknown' }));
  assert.equal((await store.summary()).outbound_observations, 1);
  await store.record(observation('shared', { chat_id: 'another-chat' }));
  assert.equal((await store.summary()).message_observations, 2);
  await store.record(observation('shared', { creator_id: 'another-creator' }));
  assert.equal((await store.summary()).message_observations, 1);
  await store.record(observation('shared'));
  assert.equal((await store.summary()).message_observations, 2);
});

test('clear removes counts and tokens and rotates the secret on the next observation', async () => {
  const h = harness(); const store = h.reopen(); await store.record(observation());
  await store.record(observation('other', { creator_id: 'second' }));
  assert.equal(Object.keys((await store.encrypted.read()).accounts).length, 2);
  const key = (await store.encrypted.read()).key;
  await store.clear(); assert.deepEqual(h.storage.values, {});
  assert.equal(h.row(), undefined);
  await store.record(observation());
  assert.notEqual((await store.encrypted.read()).key, key);
  assert.equal((await store.summary()).message_observations, 1);
});

test('legacy additive counts are discarded rather than relabeled as unique counts', async () => {
  const h = harness(); h.storage.values[LEGACY_PREVIEW_METRICS_STORAGE_KEY] = { days: [{ message_observations: 200 }] };
  assert.equal((await h.reopen().prune()).message_observations, 0);
  assert.deepEqual(h.storage.values, {});
  assert.equal(h.row(), undefined);
});

test('failed commits and cancelled admission do not poison retry deduplication', async () => {
  const h = harness(); const store = h.reopen(); const set = store.encrypted.write;
  store.encrypted.write = async () => { throw new Error('storage unavailable'); };
  await assert.rejects(store.record(observation()), /storage unavailable/);
  store.encrypted.write = set;
  await assert.rejects(store.record(observation(), { assertCurrent() { throw new Error('stale'); } }), /stale/);
  await store.record(observation()); await store.record(observation());
  assert.equal((await store.summary()).message_observations, 1);
});

async function fillPreview(h, day = '2030-01-07') {
  const store = h.reopen();
  await store.record(observation('message-synthetic', { activity_at: day + 'T11:00:00Z' }));
  const state = await store.encrypted.read();
  const account = state.accounts[state.active_account];
  for (let index = 0; index < PREVIEW_MAX_ENTRIES - 2; index += 1) {
    account.entries[index.toString(16).padStart(64, '0')] = { day, direction: 'inbound' };
  }
  await store.encrypted.write(state);
  return state.active_account;
}

test('bounded storage never evicts tokens and silently recounts; saturation is disclosed', async () => {
  const h = harness(), store = h.reopen();
  const first = await fillPreview(h);
  await store.record(observation('new-after-limit'));
  assert.equal((await store.summary()).limited, true);
  assert.equal(Object.keys((await store.encrypted.read()).accounts[first].entries).length, PREVIEW_MAX_ENTRIES);
});

test('a second account keeps its warning when the shared limit leaves it with no entries', async () => {
  const h = harness(), store = h.reopen();
  const first = await fillPreview(h);
  const second = observation('other', { creator_id: 'second', activity_at: NOW });
  const older = observation('older', { creator_id: 'second' });
  await store.record(older);
  const result = await store.record(second);
  assert.equal(result.message_observations, 0);
  assert.equal(result.limited, true);
  assert.deepEqual(await h.reopen().summary(), result);
  const before = h.row();
  assert.deepEqual(await store.prune(), result);
  await store.record(second);
  await store.record(older);
  const saved = await store.encrypted.read();
  assert.ok(h.row() === before, 'a clean prune or repeated or older omission should not write');
  assert.equal(Object.keys(saved.accounts[first].entries).length, PREVIEW_MAX_ENTRIES);
  assert.equal(saved.accounts[first].limited, false);
  assert.deepEqual(saved.accounts[saved.active_account], { entries: {}, limited: true, limited_day: '2030-01-08' });
  h.setNow('2030-01-14T00:00:00Z');
  assert.deepEqual(await store.prune(), result);
  assert.deepEqual(await h.reopen().summary(), result);
  h.setNow('2030-01-15T00:00:00Z');
  assert.equal((await store.prune()).limited, false);
  assert.deepEqual(h.storage.values, {});
  assert.equal(h.row(), undefined);
});

test('switches in a full batch preserve warnings until the missed activity expires', async () => {
  const h = harness(), store = h.reopen();
  await fillPreview(h, '2030-01-02');
  const results = await Promise.all(['second', 'third'].map(creator_id => store.record(observation('new', { creator_id }))));
  assert.deepEqual(results.map(summary => summary.limited), [true, true]);
  await store.record(observation('message-synthetic', { activity_at: '2030-01-02T11:00:00Z' }));
  const older = observation('old', { creator_id: 'second', activity_at: '2030-01-01T11:00:00Z' });
  assert.equal((await h.reopen().record(older)).limited, true);
  h.setNow('2030-01-09T12:00:00Z');
  const current = await h.reopen().record(observation('today', { creator_id: 'third', activity_at: '2030-01-09T11:00:00Z' }));
  assert.equal(current.limited, true);
  assert.equal(current.message_observations, 1);
  h.setNow('2030-01-14T00:00:00Z');
  const pruned = await store.prune();
  assert.equal(pruned.limited, false);
  assert.equal(pruned.message_observations, 1);
  const saved = await store.encrypted.read();
  assert.equal(Object.keys(saved.accounts).length, 1);
  assert.equal(Object.hasOwn(saved.accounts[saved.active_account], 'limited_day'), false);
});

test('empty warnings are bounded without losing the active account or evicting live tokens', async () => {
  const h = harness(), store = h.reopen();
  const first = await fillPreview(h);
  const state = await store.encrypted.read();
  const accounts = state.accounts;
  for (let index = 0; index < 128; index++) {
    accounts[index.toString(16).padStart(64, '0')] = { entries: {}, limited: true, limited_day: '2030-01-07' };
  }
  const oldest = '1'.padStart(64, '0');
  accounts[oldest].limited_day = '2030-01-03';
  await store.encrypted.write(state);
  await store.record(observation('old', { creator_id: 'second', activity_at: '2030-01-02T11:00:00Z' }));
  assert.equal((await h.reopen().summary()).limited, true);
  const saved = await store.encrypted.read();
  assert.equal(Object.keys(saved.accounts).length, 129);
  assert.equal(saved.accounts[oldest], undefined);
  assert.equal(Object.keys(saved.accounts[first].entries).length, PREVIEW_MAX_ENTRIES);
  assert.equal(saved.accounts[saved.active_account].limited_day, '2030-01-02');
  await store.clear();
  assert.deepEqual(h.storage.values, {});
  assert.equal(h.row(), undefined);
});

test('undated warnings stay with their existing live entries without inventing a day', async () => {
  const h = harness(), store = h.reopen();
  await store.record(observation());
  const saved = await store.encrypted.read();
  saved.accounts[saved.active_account].limited = true;
  await store.encrypted.write(saved);
  const before = h.row();
  assert.equal((await h.reopen().prune()).limited, true);
  assert.equal(h.row(), before);
  h.setNow('2030-01-14T00:00:00Z');
  assert.equal((await store.prune()).limited, false);
  assert.deepEqual(h.storage.values, {});
  assert.equal(h.row(), undefined);
});

test('a burst commits once before acknowledgement and a repeat or clean prune does not write', async () => {
  const h = harness(), store = h.reopen(), original = store.encrypted.write.bind(store.encrypted);
  const started = Promise.withResolvers(), release = Promise.withResolvers();
  let writes = 0, acknowledged = false;
  store.encrypted.write = async (...args) => {
    writes++;
    started.resolve();
    await release.promise;
    return original(...args);
  };
  const observations = [observation(), observation('second'), observation('third', { creator_id: 'other' })];
  const pending = Promise.all(observations.map(value => store.record(value))).then(results => {
    acknowledged = true;
    return results;
  });
  await started.promise;
  assert.equal(acknowledged, false);
  release.resolve();
  const results = await pending;
  assert.deepEqual(results.map(value => value.message_observations), [2, 2, 1]);
  await store.record(observations[2]);
  await store.prune();
  assert.equal(writes, 1);
  assert.equal((await h.reopen().summary()).message_observations, 1);
});

test('one withdrawn admission cannot add data to another record or block its commit', async () => {
  const h = harness(), store = h.reopen();
  let checks = 0;
  const stale = store.record(observation(), { assertCurrent() { if (++checks > 1) throw Error('stale'); } });
  await Promise.all([assert.rejects(stale, /stale/), store.record(observation('second'))]);
  assert.equal((await h.reopen().summary()).message_observations, 1);
});

for (const retained of [PREVIEW_METRICS_STORAGE_KEY, LEGACY_PREVIEW_METRICS_STORAGE_KEY]) {
  test(`clear rejects a silent failure to remove ${retained} across accounts`, async () => {
    const h = harness(), store = h.reopen();
    await store.record(observation());
    await store.record(observation('other', { creator_id: 'second' }));
    h.storage.values[PREVIEW_METRICS_STORAGE_KEY] = await store.encrypted.read();
    h.storage.values[LEGACY_PREVIEW_METRICS_STORAGE_KEY] = { obsolete: true };
    const remove = h.storage.remove;
    h.storage.remove = keys => remove(keys.filter(key => key !== retained));
    await assert.rejects(store.clear(), /preview_clear_failed/);
    assert.deepEqual(Object.keys(h.storage.values), [retained]);
    h.storage.remove = remove;
    await store.clear();
    assert.deepEqual(h.storage.values, {});
    assert.equal(h.row(), undefined);
  });
}

test('batch failures reject every acknowledgement and a clear separates queued batches', async () => {
  const h = harness(), store = h.reopen(), original = store.encrypted.write;
  store.encrypted.write = async () => { throw Error('offline'); };
  await Promise.all(['one', 'two'].map(id => assert.rejects(store.record(observation(id)), /offline/)));
  assert.deepEqual(h.storage.values, {});
  assert.equal(h.row(), undefined);
  store.encrypted.write = original;
  const before = store.record(observation('one'));
  const clear = store.clear();
  const after = store.record(observation('two'));
  await Promise.all([before, clear, after, store.drain()]);
  assert.equal((await h.reopen().summary()).message_observations, 1);
});

test('a repeated observation still persists expiry cleanup and direction corrections', async () => {
  const h = harness(), store = h.reopen();
  await store.record(observation('old', { activity_at: '2030-01-02T00:00:00Z' }));
  await store.record(observation('new', { direction: 'unknown' }));
  await store.record(observation('new'));
  h.setNow('2030-01-09T00:00:00Z');
  await store.record(observation('new', { direction: 'unknown' }));
  const state = await store.encrypted.read();
  assert.equal(Object.keys(state.accounts[state.active_account].entries).length, 2);
  assert.equal((await h.reopen().summary()).inbound_observations, 1);
});

test('only an encrypted snapshot and a non-exportable key persist across restarts', async () => {
  const h = harness(), store = h.reopen();
  await store.record(observation());
  const first = h.row();
  assert.deepEqual(Object.keys(first).sort(), ['ciphertext', 'iv', 'key']);
  assert.deepEqual(first.key.algorithm, { name: 'AES-GCM', length: 256 });
  assert.equal(first.key.extractable, false);
  await assert.rejects(crypto.subtle.exportKey('raw', first.key));
  assert.equal(first.iv.byteLength, 12);
  const state = await store.encrypted.read();
  const raw = Buffer.from(first.ciphertext);
  for (const value of [state.key, state.active_account, ...Object.keys(state.accounts[state.active_account].entries),
    '2030-01-07', 'inbound']) assert.equal(raw.includes(value), false);
  assert.deepEqual(h.storage.values, {});
  await h.reopen().record(observation('second'));
  assert.notDeepEqual(h.row().iv, first.iv);
  assert.equal((await store.encrypted.read()).key, state.key);
});

test('upgrade commits before removing plaintext and resumes cleanup without restoring stale counts', async () => {
  const h = harness(), store = h.reopen();
  await store.record(observation());
  const previous = await store.encrypted.read();
  await store.clear();
  h.storage.values[PREVIEW_METRICS_STORAGE_KEY] = previous;
  store.encrypted.write = async () => { throw Error('interrupted'); };
  await assert.rejects(store.prune(), /interrupted/);
  assert.equal(h.row(), undefined);
  assert.deepEqual(h.storage.values[PREVIEW_METRICS_STORAGE_KEY], previous);
  const remove = h.storage.remove;
  h.storage.remove = async () => {};
  await assert.rejects(h.reopen().prune(), /preview_clear_failed/);
  assert.deepEqual(await store.encrypted.read(), previous);
  h.storage.remove = remove;
  previous.accounts = {};
  const restarted = h.reopen();
  assert.equal((await restarted.record(observation())).message_observations, 1);
  assert.equal((await restarted.encrypted.read()).key, previous.key);
  assert.deepEqual(h.storage.values, {});
});

test('unreadable ciphertext cannot fall back to plaintext or overwrite counts and can still be deleted', async () => {
  const h = harness(), store = h.reopen();
  await store.record(observation());
  h.storage.values[PREVIEW_METRICS_STORAGE_KEY] = await store.encrypted.read();
  const row = h.row();
  new Uint8Array(row.ciphertext)[0] ^= 1;
  await assert.rejects(h.reopen().record(observation('new')), { name: 'OperationError' });
  assert.equal(h.row(), row);
  await store.clear();
  assert.deepEqual(h.storage.values, {});
  assert.deepEqual(await h.indexedDb.databases(), []);
});

test('withdrawal during encryption excludes only the revoked observation', async () => {
  const h = harness(), store = h.reopen();
  let checks = 0;
  const stale = store.record(observation(), { assertCurrent() { if (++checks === 3) throw Error('revoked'); } });
  await Promise.all([assert.rejects(stale, /revoked/), store.record(observation('second'))]);
  assert.equal((await h.reopen().summary()).message_observations, 1);
});

test('expiry removes both keys even if a stale observation arrives before the alarm', async () => {
  const h = harness(), store = h.reopen();
  await store.record(observation());
  const old = await store.encrypted.read();
  h.setNow('2030-01-14T00:00:00Z');
  await store.record(observation());
  assert.deepEqual(await h.indexedDb.databases(), []);
  await store.record(observation('current', { activity_at: '2030-01-14T00:00:00Z' }));
  assert.notEqual((await store.encrypted.read()).key, old.key);
});

test('expiry removes the active account code even while a different account still has entries', async () => {
  const h = harness(), store = h.reopen();
  await store.record(observation('new', { creator_id: 'other', activity_at: NOW }));
  await store.record(observation());
  const previous = await store.encrypted.read();
  h.setNow('2030-01-14T00:00:00Z');
  assert.equal((await store.prune()).message_observations, 0);
  const state = await store.encrypted.read();
  assert.equal(state.active_account, null);
  assert.equal(state.accounts[previous.active_account], undefined);
  assert.equal(Object.keys(state.accounts).length, 1);
});
