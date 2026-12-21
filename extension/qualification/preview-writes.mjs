// Measure browser storage traffic independently of wall-clock speed.
import assert from 'node:assert/strict';
import {
  PREVIEW_MAX_ENTRIES, PREVIEW_METRICS_STORAGE_KEY, PreviewMetricsStore,
} from '../runtime/preview-metrics.mts';

const now = () => new Date('2030-01-08T12:00:00Z');
const observation = {
  kind: 'message', creator_id: 'synthetic', chat_id: 'chat', record_id: 'message',
  activity_at: '2030-01-07T11:00:00Z', observed_at: now().toISOString(), direction: 'inbound',
};
let writes = 0;
let bytes = 0;
const values = {};
const storage = {
  async get() { return structuredClone(values); },
  async set(update) {
    Object.assign(values, structuredClone(update));
    writes++;
    bytes += Buffer.byteLength(JSON.stringify(update));
  },
  async remove(keys) { for (const key of keys) delete values[key]; },
};
await new PreviewMetricsStore({ storage, now }).record(observation);
const state = values[PREVIEW_METRICS_STORAGE_KEY];
const account = state.accounts[state.active_account];
for (let index = 0; index < PREVIEW_MAX_ENTRIES - 2; index++) {
  account.entries[index.toString(16).padStart(64, '0')] = { day: '2030-01-07', direction: 'inbound' };
}
const store = new PreviewMetricsStore({ storage, now });
const before = await store.summary();
assert.equal(before.message_observations, PREVIEW_MAX_ENTRIES - 1);
writes = 0;
bytes = 0;
for (let i = 0; i < 5; i++) await store.record(observation);
assert.deepEqual(await store.summary(), before);
assert.equal(writes, 0);
console.log(JSON.stringify({ entries: PREVIEW_MAX_ENTRIES, duplicates: 5, writes, bytes }));
