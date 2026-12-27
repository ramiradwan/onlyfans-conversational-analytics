import assert from 'node:assert/strict';
import { test } from 'node:test';
import { previewDays } from '../ui/preview-counts.mts';

test('daily counts fill the last seven UTC dates and retain the worker calendar', () => {
  const current = { day: '2026-10-10', message_observations: 3, inbound_observations: 2, outbound_observations: 1 };
  const result = previewDays({ message_observations: 103, days: [
    { day: '2026-10-09', message_observations: 100 }, current,
  ] }, new Date('2026-10-11T02:50:00+03:00'));
  assert.deepEqual(result.map(day => day.label), ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']);
  assert.deepEqual(result.map(day => day.count), [0, 0, 0, 0, 0, 100, 3]);
  assert.deepEqual(result.filter(day => day.highest).map(day => day.day), ['2026-10-09']);
  assert.deepEqual(result.at(-1), { day: current.day, count: 3, label: 'Sat', share: 0.03, highest: false });
});

test('empty, legacy and mismatched totals never invent a daily breakdown', () => {
  for (const summary of [undefined, { days: [] }, { message_observations: 103 },
    { message_observations: 103, days: [{ day: '2026-10-10', message_observations: 3 }] },
    { message_observations: 3, days: [{ day: '2026-10-03', message_observations: 3 }] }]) {
    assert.deepEqual(previewDays(summary, new Date('2026-10-10')), []);
  }
});

test('ties and partial counts never highlight a peak', () => {
  for (const [limited, count] of [[false, 3], [true, 2]]) {
    const days = previewDays({ message_observations: 3 + count, limited, days: [
      { day: '2026-12-31', message_observations: count }, { day: '2027-01-01', message_observations: 3 },
    ] }, new Date('2027-01-01T00:00:00Z'));
    assert.equal(days.length, 7);
    assert.equal(days.some(day => day.highest), false);
  }
});
