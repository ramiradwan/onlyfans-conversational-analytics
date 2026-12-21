import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createLatestRefresh } from '../runtime/latest-refresh.mts';

test('changes during a refresh publish only the newest result, with one follow-up read', async () => {
  const calls = [], values = [];
  const reader = createLatestRefresh({
    read: () => {
      const request = Promise.withResolvers();
      calls.push(request);
      return request.promise;
    },
    publish: value => values.push(value),
  });
  const first = reader.refresh();
  await Promise.resolve();
  assert.equal(first, reader.refresh());
  assert.equal(first, reader.refresh());
  assert.equal(calls.length, 1);
  calls[0].resolve('stale');
  await Promise.resolve();
  assert.equal(calls.length, 2);
  calls[1].resolve('current');
  await first;
  assert.deepEqual(values, ['current']);
});

test('invalidation cancels queued reads and silences stale failures without hiding current ones', async () => {
  const calls = [], errors = [];
  const reader = createLatestRefresh({
    read: () => { calls.push(1); return Promise.reject(new Error('offline')); },
    publish: assert.fail,
    onError: error => errors.push(error.message),
  });
  const pending = reader.refresh();
  await Promise.resolve();
  reader.refresh();
  reader.invalidate();
  await pending;
  assert.equal(calls.length, 1);
  assert.deepEqual(errors, []);
  await reader.refresh();
  assert.deepEqual(errors, ['offline']);
});
