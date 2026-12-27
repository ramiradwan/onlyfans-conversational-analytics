import assert from 'node:assert/strict';
import test from 'node:test';
import { watchPendingExpiry } from '../runtime/pending-expiry.mts';

function harness(sweep) {
  const scheduled = [];
  let wake;
  let notifications = 0;
  const update = watchPendingExpiry({
    onAlarm: { addListener(callback) { wake = callback; } },
    async create(name, { when }) { scheduled.push({ name, when }); },
  }, sweep, () => { notifications++; }, () => 10_000);
  return { scheduled, update, wake, notifications: () => notifications };
}

test('worker restart sweeps without a desktop and new messages can only advance the alarm', async () => {
  const h = harness(async () => ({ removed: 1, nextExpiry: 90_000 }));
  await Promise.all([h.update(120_000), h.update(60_000), h.update(80_000)]);
  assert.deepEqual(h.scheduled.map(a => a.when), [90_000, 60_000]);
  assert.equal(h.notifications(), 1);
  h.wake({ name: 'another-alarm' });
  await h.update(70_000);
  assert.equal(h.notifications(), 1);
  assert.equal(h.scheduled.length, 2);
});

test('a failed sweep retries, drains an overdue batch and re-arms for later data', async () => {
  let runs = 0;
  const h = harness(async () => {
    if (!runs++) throw new Error('interrupted');
    return { removed: 1, nextExpiry: runs === 2 ? 9_000 : 100_000 };
  });
  await h.update(200_000);
  assert.equal(h.scheduled[0].when, 70_000);
  for (const expected of [10_000, 100_000]) {
    h.wake(h.scheduled.at(-1));
    await h.update(200_000);
    assert.equal(h.scheduled.at(-1).when, expected);
  }
  assert.equal(h.notifications(), 2);
});
