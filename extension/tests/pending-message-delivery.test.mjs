import assert from 'node:assert/strict';
import test from 'node:test';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import {
  createReadOnlyIndexedDbIngestionStorage, expirePendingBodies,
} from '../transport/read-only-indexeddb-ingestion-storage.mts';
import { FakeIndexedDb } from './fake-indexeddb.mjs';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';

const FRIDAY = Date.parse('2026-07-17T14:00:00Z');
const DAY = 86_400_000;
const DEADLINE = FRIDAY + 7 * DAY;
const chat = (chat_id = 'one') => ({
  type: 'chat.upsert', chat: { chat_id, record_kind: 'placeholder', platform_user_id: null, display_name: null, updated_at: null },
});
const event = (message_id = 'first', chat_id = 'one', text = 'fictional marker') => ({
  type: 'message.upsert', message: { message_id, chat_id, text, sender_platform_user_id: 'author',
    direction: 'inbound', sent_at: '2026-07-16T13:00:00Z' },
});
const start = (conversation_id = 'one') => ({
  type: 'coverage.observed', evidence: { type: 'conversation.history_started',
    generation_id: crypto.randomUUID(), conversation_id, earliest_observed_at: null,
    observed_at: '2026-07-18T10:00:00Z' },
});
const rows = (box, store) => box.storage.runTransaction('readonly', [store], tx => tx.getAll(store));

function fixture(encrypted = false) {
  const db = new FakeIndexedDb();
  const memory = new InMemoryIngestionStorage();
  let time = FRIDAY;
  const open = async () => {
    const storage = encrypted ? createReadOnlyIndexedDbIngestionStorage(db, {
      creatorAccountId: 'owner', installationId: 'desktop',
      encryptionKey: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
    }) : memory;
    const box = new DurableIngestOutbox({ storage, creatorAccountId: 'owner', now: () => time });
    await box.initialize();
    return box;
  };
  return { open, at(value) { time = value; }, sweep: () => expirePendingBodies(db, time) };
}

test('a weekend offline preserves the event until confirmation, including after a worker restart', async () => {
  const f = fixture(true);
  const first = await f.open();
  await first.enqueueMessageWithParent(event(), chat());
  assert.equal(first.meta.pending_expires_at, DEADLINE);
  assert.equal(first.meta.pending_message_count, 1);
  assert.ok(!JSON.stringify(await rows(first, 'outbox')).includes('fictional marker'));
  f.at(FRIDAY + 3 * DAY);
  const monday = await f.open();
  assert.deepEqual((await monday.entries()).map(item => item.change), [chat(), event()]);
  await monday.acknowledge(2);
  assert.deepEqual(await rows(monday, 'pending_bodies'), []);
  assert.equal(monday.meta.pending_message_count, 0);
  assert.equal(monday.meta.pending_expires_at, null);
});

test('enrichment, replacement, restart and retries keep the first deadline and never relabel pending proof', async () => {
  const f = fixture(true);
  const original = await f.open();
  await original.enqueueMessageWithParent(event(), chat());
  await original.acknowledge(1);
  f.at(DEADLINE - 1);
  const before = await f.open();
  const enriched = event();
  enriched.message.event_kind = { context: { account_id: 'owner', conversation_id: 'one' } };
  const replacement = event('first', 'one', 'different marker');
  assert.equal(await before.enqueue(event()), null);
  await before.enqueue(enriched);
  await before.enqueue(replacement);
  await before.enqueue(start(), crypto.randomUUID(), 'signer');
  const ready = await before.entriesPage();
  assert.deepEqual(ready.slice(0, 3).map(row => row.expires_at), Array(3).fill(DEADLINE));
  assert.deepEqual(ready.map(row => row.source_seq), [2, 3, 4, 5]);
  f.at(DEADLINE);
  assert.equal(await before.enqueue(event()), null);
  await before.enqueue(event('next'));
  const after = await f.open();
  const entries = await after.entriesPage();
  assert.deepEqual(entries.slice(0, 3).map(row => row.event_id), ready.slice(0, 3).map(row => row.event_id));
  for (const row of entries.slice(0, 3)) {
    assert.deepEqual(row.change, { type: 'delivery.gap', reason: 'expired', discard_coverage_through_seq: 6 });
    assert.equal(Object.hasOwn(row, 'check_id'), false);
  }
  assert.equal(entries[3].change.type, 'coverage.observed');
  assert.deepEqual(entries[4].change, event('next'));
  assert.equal(after.meta.account_epoch, 2);
  assert.equal(after.meta.pending_message_count, 1);
  assert.equal(after.meta.pending_expires_at, DEADLINE + 7 * DAY);
  assert.equal(after.meta.missing_message_count, 1);
  assert.deepEqual(await rows(after, 'coverage_evidence'), []);
  assert.deepEqual(await rows(after, 'recovery_gaps'), [{ chat_id: 'one', missing_count: 1 }]);
  assert.equal(await after.enqueue(start()), null);
  assert.equal(await after.enqueue(replacement), null);
  assert.ok(await after.enqueue(start('two')));
  const resumed = await f.open();
  assert.deepEqual((await resumed.entriesPage()).slice(0, 3), entries.slice(0, 3));
  await resumed.acknowledge(7);
  assert.equal(await resumed.enqueue(start()), null);
  assert.equal(resumed.meta.missing_message_count, 1);
  assert.ok(await resumed.enqueue(replacement, crypto.randomUUID(), 'signer'));
  assert.equal(resumed.meta.missing_message_count, 0);
  assert.ok(await resumed.enqueue(start()));
});

test('return after an offline sweep distinguishes a missing acknowledgement from a missing message', async () => {
  const f = fixture(true);
  const box = await f.open();
  await box.enqueueMessageWithParent(event(), chat());
  await box.enqueue(event('second'));
  f.at(DEADLINE + DAY);
  assert.deepEqual(await f.sweep(), { removed: 2, nextExpiry: null });
  const next = await f.open();
  await next.reconcileCheckpoint(2);
  assert.equal(next.meta.missing_message_count, 0);
  const pending = await next.entriesPage();
  assert.equal(pending.length, 1);
  assert.equal(pending[0].source_seq, 3);
  assert.equal(pending[0].change.reason, 'expired');
  assert.equal(next.meta.missing_message_count, 1);
  await next.acknowledge(3);
  await next.reconcileCheckpoint(1);
  await next.prepareSnapshot();
  assert.equal(next.meta.missing_message_count, 2);
});

test('an absent body before the deadline fails closed and never advances the checkpoint', async () => {
  const box = await fixture().open();
  await box.enqueue(event());
  await box.storage.runTransaction('readwrite', ['pending_bodies'], tx => tx.delete('pending_bodies', 1));
  await assert.rejects(box.entriesPage(), /Missing or inconsistent pending message/);
  assert.equal(box.meta.acknowledged_source_seq, 0);
  assert.equal(box.meta.missing_message_count, 0);
});

test('a clock correction after offline cleanup cannot strand the next delivery or restart the old deadline', async () => {
  const f = fixture(true);
  const box = await f.open();
  await box.enqueueMessageWithParent(event(), chat());
  const confirmed = await box.enqueue(event('confirmed'));
  f.at(FRIDAY + 3 * DAY);
  const later = await box.enqueue(event('later'));
  f.at(DEADLINE);
  assert.equal((await f.sweep()).removed, 2);
  f.at(FRIDAY + DAY);
  const resumed = await f.open();
  assert.equal(await resumed.enqueue(event('confirmed', 'one', 'enriched')), null);
  await resumed.reconcileCheckpoint(2);
  const swept = seq => resumed.storage.runTransaction('readonly', ['pending_bodies'], tx => tx.wasSwept(seq, DEADLINE));
  assert.equal(await swept(2), false);
  assert.equal(await swept(3), true);
  const [expired, next] = await resumed.entries();
  assert.equal(expired.event_id, confirmed.event_id);
  assert.equal(expired.change.reason, 'expired');
  assert.deepEqual(next, later);
  assert.equal(await swept(3), false);
  await resumed.acknowledge(4);
  assert.equal(resumed.meta.missing_message_count, 1);
});

test('a failed replacement is atomic and an in-flight confirmation can still win', async () => {
  const f = fixture();
  const box = await f.open();
  await box.enqueue(event());
  const [delivery] = await box.entriesPage();
  await assert.rejects(box.replaceWithGap(delivery, 'expired'), /has not expired/);
  f.at(DEADLINE);
  box.storage.failNextWriteTransactionAfter(3);
  await assert.rejects(box.replaceWithGap(delivery, 'expired'), /Injected/);
  assert.equal((await rows(box, 'pending_bodies')).length, 1);
  assert.deepEqual(await rows(box, 'recovery_gaps'), []);
  const restarted = await f.open();
  await restarted.reconcileCheckpoint(1);
  assert.equal(await restarted.replaceWithGap(delivery, 'expired'), null);
  assert.equal(restarted.meta.missing_message_count, 0);
  assert.deepEqual(await restarted.entries(), []);
});

test('the same oversized observation cannot start another retry loop after confirmation', async () => {
  const f = fixture(true);
  const box = await f.open();
  await box.enqueue(event(), crypto.randomUUID(), 'signer');
  await box.enqueue(event('next'));
  const [first] = await box.entriesPage();
  const gap = await box.replaceWithGap(first, 'too_large');
  assert.equal(gap.event_id, first.event_id);
  assert.equal(gap.acquisition_origin, 'signer');
  assert.equal(gap.change.reason, 'too_large');
  const restarted = await f.open();
  assert.deepEqual((await restarted.entriesPage())[0], gap);
  await restarted.acknowledge(2);
  assert.equal(await restarted.enqueue(event()), null);
  assert.equal(await restarted.enqueue(start()), null);
  await restarted.enqueue({ type: 'message.delete', message_id: 'first', chat_id: 'one' });
  assert.equal(restarted.meta.missing_message_count, 0);
  await assert.rejects(restarted.enqueue(event()), error => error.code === 'tombstone_revive');
});

test('an oversized signed observation can recover through a shorter passive frame with the same wording', async () => {
  const f = fixture(true);
  const box = await f.open();
  const job = { job_id: 'batch:conversation:one', kind: 'conversation', conversation_id: 'one', account_epoch: 1, lease_token: 'lease' };
  await box.saveHistoryJob(job);
  const change = event();
  await box.commitPage({
    jobId: job.job_id, expectedAccountEpoch: 1, expectedLeaseToken: job.lease_token,
    changes: [chat(), change], checkId: crypto.randomUUID(),
  });
  const [, original] = await box.entriesPage();
  const gap = await box.replaceWithGap(original, 'too_large');
  assert.equal(Object.hasOwn(gap, 'check_id'), false);
  await box.acknowledge(2);
  const resumed = await f.open();
  assert.deepEqual((await resumed.enqueue(change)).change, change);
  assert.equal(resumed.meta.missing_message_count, 0);
});

for (const acknowledged of [false, true]) {
  test(`deleting a swept chat clears only its gap and survives rollback (acknowledged=${acknowledged})`, async () => {
    const f = fixture(true);
    const box = await f.open();
    await box.enqueueMessageWithParent(event(), chat());
    await box.enqueueMessageWithParent(event('other', 'two'), chat('two'));
    f.at(DEADLINE);
    await f.sweep();
    if (acknowledged) {
      await box.entriesPage();
      await box.acknowledge(4);
      assert.equal(box.meta.missing_message_count, 2);
    }
    await box.enqueue({ type: 'chat.delete', chat_id: 'one' });
    const deliveries = await box.entries();
    if (!acknowledged) assert.equal(deliveries[1].change.type, 'message.delete');
    assert.equal(box.meta.missing_message_count, 1);
    assert.deepEqual(await rows(box, 'recovery_gaps'), [{ chat_id: 'two', missing_count: 1 }]);
    await box.acknowledge(5);
    await box.reconcileCheckpoint(0);
    await box.prepareSnapshot();
    assert.equal(box.meta.missing_message_count, 1);
    await assert.rejects(box.enqueue(event()), error => error.code === 'tombstone_revive');
    await box.enqueue({ type: 'message.delete', chat_id: 'one', message_id: 'first' });
    assert.equal(box.meta.missing_message_count, 1);
    assert.deepEqual(await rows(box, 'recovery_gaps'), [{ chat_id: 'two', missing_count: 1 }]);
  });
}

test('chat deletion removes only affected pending bodies in bounded batches', async () => {
  const f = fixture(true);
  const box = await f.open();
  const job = { job_id: 'batch:conversation:one', kind: 'conversation', conversation_id: 'one', account_epoch: 1, lease_token: 'lease' };
  await box.saveHistoryJob(job);
  await box.commitPage({
    jobId: job.job_id, expectedAccountEpoch: 1, expectedLeaseToken: job.lease_token,
    changes: [chat(), ...Array.from({ length: 101 }, (_, n) => event(String(n)))],
  });
  await box.enqueueMessageWithParent(event('other', 'two'), chat('two'));
  const revision = box.deletionRevision;
  await box.enqueue({ type: 'chat.delete', chat_id: 'one' });
  assert.ok(box.deletionRevision > revision);
  assert.equal(box.meta.pending_message_count, 1);
  const deliveries = await box.entries();
  assert.equal(deliveries.filter(item => item.change.type === 'message.delete').length, 101);
  assert.deepEqual((await rows(box, 'pending_bodies')).map(row => row.message_id), ['other']);
});
