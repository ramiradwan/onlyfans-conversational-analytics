import assert from 'node:assert/strict';
import test from 'node:test';
import { reserveSignerRecovery, SIGNER_REFRESH_BUDGET_KEY } from '../transport/signer-refresh-budget.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';

function harness(storage = new InMemoryIngestionStorage()) {
  let time = 1_800_000_000_000, admissions = 0;

  return { storage, count: () => admissions, advance: (ms) => { time += ms; },
    restart: (signal) => async () => { await reserveSignerRecovery({ storage, creatorAccountId: 'test-account', now: () => time, signal }); admissions += 1; } };
}

test('refresh reservation is durable, concurrent-safe and capped at one per 15 minutes and three per hour', async () => {
  const h = harness();
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const results = await Promise.allSettled(Array.from({ length: 20 }, () => h.restart()()));
    assert.equal(results.filter((r) => r.status === 'fulfilled').length, 1);
    assert.equal(h.count(), attempt + 1);
    await assert.rejects(h.restart()(), { code: 'history_refresh_backoff' });
    h.advance(15 * 60_000);
  }
  await assert.rejects(h.restart()(), { code: 'history_refresh_backoff' });
  h.advance(15 * 60_000 - 1);
  await assert.rejects(h.restart()(), { code: 'history_refresh_backoff' });
  h.advance(1);
  await h.restart()();
  assert.equal(h.count(), 4);
});

test('failed persistence cannot admit recovery and cancellation after commit does not refund an attempt', async () => {
  const h = harness();
  h.storage.failNextWriteTransactionAfter(1);
  await assert.rejects(h.restart()());
  assert.equal(h.count(), 0);
  const controller = new AbortController();
  const underlying = h.storage.runTransaction.bind(h.storage);
  h.storage.runTransaction = async (...args) => {
    const result = await underlying(...args);
    controller.abort('lost-session-after-reservation');
    return result;
  };
  await assert.rejects(h.restart(controller.signal)());
  assert.equal(h.count(), 0);
  h.storage.runTransaction = underlying;
  await assert.rejects(h.restart()(), { code: 'history_refresh_backoff' });
});

test('a clock correction preserves the refresh interval and rolling limit across restarts', async () => {
  const h = harness();
  await h.restart()();
  h.advance(15 * 60_000);
  await h.restart()();
  h.advance(-30 * 86_400_000);
  await assert.rejects(h.restart()(), { code: 'history_refresh_backoff', retryAfterMs: 15 * 60_000 });
  h.advance(15 * 60_000);
  await h.restart()();
  await assert.rejects(h.restart()(), { code: 'history_refresh_backoff', retryAfterMs: 30 * 60_000 });
  h.advance(30 * 60_000);
  await h.restart()();
  assert.equal(h.count(), 4);
});

test('an unreadable refresh budget starts a new bounded series', async () => {
  const future = 1_900_000_000_000;
  for (const [creator, attempts] of [
    ['test-account', ['bad']],
    ['test-account', [future, future, future]],
    ['test-account', [future, future - 900_000]],
    ['', []],
  ]) {
    const h = harness();
    await h.storage.runTransaction('readwrite', ['credentials'], (tx) => tx.put('credentials', {
      key: SIGNER_REFRESH_BUDGET_KEY, creator_account_id: creator, attempts,
    }));
    await h.restart()();
    await assert.rejects(h.restart()(), { code: 'history_refresh_backoff', retryAfterMs: 15 * 60_000 });
    assert.equal(h.count(), 1);
  }
});

test('foreign refresh state fails closed without overwriting evidence', async () => {
  const h = harness();
  const invalid = { key: SIGNER_REFRESH_BUDGET_KEY, creator_account_id: 'other-account', attempts: [] };
  await h.storage.runTransaction('readwrite', ['credentials'], (tx) => tx.put('credentials', invalid));
  await assert.rejects(h.restart()());
  assert.equal(h.count(), 0);
  assert.deepEqual(await h.storage.runTransaction('readonly', ['credentials'], (tx) => tx.get('credentials', SIGNER_REFRESH_BUDGET_KEY)), invalid);
});

test('only a new browser session admits the first load before the prior cooldown ends', async () => {
  const storage = new InMemoryIngestionStorage();
  const reserve = browserSession => reserveSignerRecovery({ storage, creatorAccountId: 'test-account', browserSession });
  await reserve('first');
  await assert.rejects(reserve('first'), { code: 'history_refresh_backoff' });
  await reserve('second');
  await assert.rejects(reserve('second'), { code: 'history_refresh_backoff' });
});
