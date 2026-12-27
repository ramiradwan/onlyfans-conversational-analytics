import test from 'node:test';
import assert from 'node:assert/strict';
import { CAPTURE_PROTOCOL_VERSION, CAPTURE_MESSAGE_TYPE, isCaptureEnvelope } from '../capture/envelopes.mts';
import { rawMessage } from '../protocol/read-only-validation.mts';
import { isAgentToBrainMessage } from '../protocol/read-only.mts';
import { isAgentToBrainMessage as authoringValid } from '../protocol/index.mts';
import { mergeMessage } from '../transport/entity-merge.mts';
import { mapPlatformObservation } from '../transport/read-only-capture-ingestion.mts';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { DurableIngestOutbox as AuthoringOutbox } from '../transport/durable-outbox.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';

const sent = '2026-01-02T03:04:05.000Z';
const message = { message_id: 'source', chat_id: 'thread', sender_platform_user_id: 'peer',
  text: '', direction: 'inbound', sent_at: sent };
const sparse = { v: 1, sources: ['passive-message'], basis: 'flag', media_count: 'absent',
  is_from_queue: 'unavailable', changed_at: 'absent', reply: ['null'] };
const rich = { v: 1, sources: ['authenticated-history'], basis: 'participant', media_count: 0,
  is_from_queue: false, changed_at: sent, reply: ['ref', 'original'] };
const withEvidence = observation => ({ ...message, observation });
const incoming = observation => ({ event_type: 'message.observed', source_path: '/inbox',
  observed_at: sent, creator_platform_user_id: 'owner', context_chat_id: 'thread', record: withEvidence(observation) });
const envelope = observation => ({ type: CAPTURE_MESSAGE_TYPE, protocol_version: CAPTURE_PROTOCOL_VERSION,
  observation: { ...incoming(observation), page_epoch: '10000000-0000-4000-8000-000000000001' } });

test('capture admits a single passive source and cannot assert authenticated provenance', () => {
  assert.equal(isCaptureEnvelope(envelope(sparse)), true);
  assert.equal(isCaptureEnvelope({ ...envelope(sparse), protocol_version: '2' }), false);
  assert.equal(isCaptureEnvelope(envelope(rich)), false);
  assert.deepEqual(mapPlatformObservation(incoming(sparse)).change.message, withEvidence(sparse));
  assert.equal(mapPlatformObservation(incoming(rich)).ok, false);
  assert.equal(mapPlatformObservation(incoming({ ...sparse, sources: ['passive-history', 'passive-message'] })).ok, false);
});

test('the shared message validator enforces bounds and refuses untrusted nested evidence', () => {
  rawMessage(message, '$');
  rawMessage(withEvidence({ ...rich, reply: ['ref', 'x'.repeat(200)] }), '$');
  assert.throws(() => rawMessage(withEvidence(null), '$'));
  for (const change of [{ v: 2 }, { media_count: true }, { is_from_queue: 0 }, { media_count: 2147483648 },
    { reply: ['ref', 'source'] }, { reply: ['ref', 'x'.repeat(201)] }, { reply: ['ref', 'bad id'] },
    { reply: ['ref', { id: 'target' }] }, { reply: ['null', 'target'] }, { extra: 'unexpected' },
    { sources: [] }, { sources: ['passive-message', 'authenticated-history'] }, { sources: ['unknown'] },
    { changed_at: '2026-02-29T00:00:00.000Z' }, { changed_at: '2026-01-01T00:00:00Z' }]) {
    assert.throws(() => rawMessage(withEvidence({ ...rich, ...change }), '$'));
    assert.equal(isCaptureEnvelope(envelope({ ...sparse, ...change })), false);
  }
});

function comparison() {
  const storage = new InMemoryIngestionStorage();
  return (existing, incoming) => storage.runTransaction('readwrite', ['messages'],
    tx => mergeMessage(existing, incoming, tx));
}

test('enrichment is order independent, conflicts persist and opaque IDs cannot collide with state words', async () => {
  const merge = comparison();
  const first = withEvidence({ ...sparse, reply: ['ref', 'null'] });
  const second = withEvidence({ ...rich, reply: ['absent'] });
  const joined = (await merge((await merge(null, first)).value, second)).value;
  assert.deepEqual(joined, (await merge((await merge(null, second)).value, first)).value);
  assert.deepEqual(joined.observation.reply, first.observation.reply);
  const conflict = (await merge(joined, withEvidence({ ...rich, is_from_queue: true }))).value;
  assert.deepEqual(conflict.observation.reply, ['conflict']);
  assert.equal(conflict.observation.is_from_queue, 'conflict');
  assert.equal((await merge(conflict, first)).action, 'noop');
  const different = { ...second, text: 'different' };
  assert.deepEqual(await merge(joined, different), { action: 'replace', value: (await merge(null, different)).value });
  const removed = (await merge(joined, { message_id: 'source', tombstone: true })).value;
  assert.equal(Object.hasOwn(removed, 'observation'), false);
  await assert.rejects(merge(removed, second), /resurrected/);
});

test('a change timestamp alone enriches the observation once and never selects a wording', async () => {
  const merge = comparison();
  const { value: first } = await merge(null, withEvidence(rich));
  const second = withEvidence({ ...rich, changed_at: '2026-01-02T03:04:06.000Z' });
  const result = await merge(first, second);
  assert.equal(result.action, 'replace');
  assert.deepEqual(result.value, { ...first, observation: { ...rich, changed_at: 'conflict' } });
  assert.equal((await merge(result.value, second)).action, 'noop');
});

for (const [label, Outbox] of [['packaged', DurableIngestOutbox], ['authoring', AuthoringOutbox]]) {
  test(`${label} outbox reconciles observations locally and excludes them from repair`, async () => {
    const storage = new InMemoryIngestionStorage();
    const box = new Outbox({ storage, creatorAccountId: 'owner' });
    await box.initialize();
    await box.enqueue({ type: 'chat.upsert', chat: { chat_id: 'thread', record_kind: 'placeholder',
      platform_user_id: null, display_name: null, updated_at: null } });
    for (const observation of [sparse, rich, sparse, rich]) {
      await box.enqueue({ type: 'message.upsert', message: withEvidence(observation) }, crypto.randomUUID(),
        observation === rich ? 'signer' : 'passive');
    }
    const entries = (await box.entries()).filter(e => e.change.type === 'message.upsert');
    assert.equal(entries.length, 2);
    for (const entry of entries) {
      const payload = { ...entry, connection_id: crypto.randomUUID(), fencing_token: 'fence',
        creator_account_id: 'owner', agent_installation_id: crypto.randomUUID(), agent_stream_id: crypto.randomUUID() };
      const frame = { type: 'ingest.delta', message_id: crypto.randomUUID(), protocol_version: '2', payload };
      for (const valid of [isAgentToBrainMessage, authoringValid]) {
        assert.equal(valid(frame), true);
        assert.equal(valid({ ...frame, payload: { ...payload,
          acquisition_origin: entry.acquisition_origin === 'signer' ? 'passive' : 'signer' } }), false);
      }
    }
    const { message: record } = entries[1].change;
    const bytes = Buffer.byteLength(JSON.stringify(record)) - Buffer.byteLength(JSON.stringify(message));
    assert.ok(bytes > 0 && bytes <= 512);
    await box.acknowledge(box.identityState().last_source_seq);
    const { chunk_count: count } = await box.prepareSnapshot();
    const records = [];
    for (let i = 0; i < count; i++) records.push(...(await box.snapshotChunkFrame(i)).records);
    assert.equal(records.some(row => row.message), false);
    assert.deepEqual(storage.stores.get('messages').get('source').observation,
      { ...rich, basis: 'flag', sources: ['authenticated-history', 'passive-message'] });
  });
}
