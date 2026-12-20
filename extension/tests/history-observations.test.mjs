import assert from 'node:assert/strict';
import test from 'node:test';
import { normalizeMessagePage, normalizeMessageRecord } from '../capture/normalization.mjs';
import { normalizeSignerMessagePage as authoring } from '../transport/signer-normalization.mjs';
import { normalizeSignerMessagePage as shipped } from '../transport/read-only-signer-normalization.mjs';
import { createSignerReleaseFixture, EXPECTED_ID } from './signer-release-fixture.mjs';

const now = '2026-03-01T10:00:00.000Z';
const context = { observedAt: now, creatorPlatformId: EXPECTED_ID, conversationId: 'room', counterpartyId: 'peer' };
const native = (id, patch = {}) => ({ id, chatUserId: 'peer', fromUser: { id: EXPECTED_ID },
  createdAt: now, responseType: 'message', text: '', ...patch });
const page = (...list) => ({ list, hasMore: false });
const single = record => normalizeMessageRecord(record, { creatorId: EXPECTED_ID, contextChatId: 'room' });
const passive = body => normalizeMessagePage({
  accountId: EXPECTED_ID, conversationId: 'room', method: 'GET', status: 200, contentType: 'application/json',
  url: new URL('https://onlyfans.com/api2/v2/chats/room/messages?order=desc'), body,
});
async function authenticated(body) {
  const fixture = createSignerReleaseFixture();
  const provider = await fixture.createProvider();
  await provider.read({ operation: 'identity', refreshMode: 'allow' });
  const before = fixture.calls.reads.length;
  fixture.reply = () => fixture.response(body);
  const read = await provider.read({ operation: 'message-page', parameters: { conversationId: 'room' },
    historyEvidence: 'connector-history/v1', counterpartyId: 'peer', refreshMode: 'never' });
  assert.equal(read.success, true);
  assert.equal(fixture.calls.reads.length, before + 1);
  return read;
}

test('one-sided and mixed pages agree with individual observations without carrying quoted content', async () => {
  const outgoing = native('3', { mediaCount: 2, isFromQueue: false, changedAt: '2026-03-01T12:00:00+02:00',
    replyToMessage: { id: '1', text: 'synthetic-omitted', isCanceled: true, isFromQueue: true } });
  const incoming = native('2', { fromUser: { id: 'peer' }, systemType: 'call_ended', replyToMessage: null });
  for (const body of [page(outgoing), page(outgoing, incoming)]) {
    const read = await authenticated(body);
    const changes = shipped(read, context);
    assert.deepEqual(changes, authoring(read, context));
    assert.equal(changes.length, body.list.length);
    const { message } = changes[0];
    assert.equal(message.message_id, '3');
    assert.equal(message.direction, 'outbound');
    assert.equal(message.event_kind.kind, 'human_message');
    assert.equal(message.event_kind.context.generation_id, read.generation_id);
    assert.deepEqual(message.observation, { v: 1, sources: ['authenticated-history'], basis: 'participant',
      media_count: 2, is_from_queue: false, changed_at: now, reply: ['ref', '1'] });
    const { event_kind, ...canonical } = message;
    for (const [source, row] of [['passive-message', single(outgoing)], ['passive-history', passive(body)[0]]]) {
      assert.deepEqual(row, { ...canonical, observation: { ...message.observation, sources: [source] } });
    }
    if (changes.length === 2) {
      assert.equal(changes[1].message.event_kind.kind, 'non_message_event');
      assert.deepEqual(changes[1].message.observation.reply, ['null']);
      assert.equal(changes[1].message.direction, 'inbound');
    }
    assert.equal(JSON.stringify(changes).includes('synthetic-omitted'), false);
  }
});

test('optional history cannot be rebound, leaked through a template or applied to a different source row', async () => {
  const read = await authenticated(page(native('3'), native('2')));
  for (const change of [
    result => { result.history = null; },
    result => { result.history.schema = 'unknown'; },
    result => { result.history.source = 'passive-history'; },
    ...['account_id', 'conversation_id', 'generation_id', 'method', 'endpoint', 'surface'].map(
      key => result => { result.history.context[key] = 'detached'; }),
    result => { result.history.items.reverse(); },
    result => { result.history.items.pop(); },
    result => { result.history.items[0].kind = 0.1; },
    result => { result.history.items[1].kind = 10; },
    result => { result.history.items[1].reply = ['ref', '1', 'nested']; },
    result => { result.history.items[1].isFromQueue = 0; },
    result => { result.history.items[1].mediaCount = -1; },
    result => { result.history.items[1].changedAt = 'invalid-time'; },
    result => { result.history.kinds[0].source_kind_evidence.representations[0].fields.responseType.extra = 'nested'; },
    result => { result.history.kinds[0].context = {}; },
  ]) {
    const malformed = structuredClone(read);
    change(malformed);
    for (const normalize of [shipped, authoring]) {
      const messages = normalize(malformed, context).map(item => item.message);
      assert.deepEqual(messages.map(message => message.message_id), ['3', '2']);
      assert.ok(messages.every(message => !Object.hasOwn(message, 'observation') && !Object.hasOwn(message, 'event_kind')));
    }
  }
});

test('unknown envelopes and contradictory senders fail before commit', async () => {
  const read = await authenticated(page(native('3')));
  const other = native('2', { fromUser: { id: 'unrelated' } });
  const conflict = await authenticated(page(other));
  assert.equal(single(other), null);
  assert.deepEqual(passive(page(other)), [null]);
  for (const normalize of [shipped, authoring]) {
    assert.throws(() => normalize({ ...read, schema: 'unknown' }, context));
    assert.throws(() => normalize({ ...read, generation_id: '' }, context));
    assert.throws(() => normalize(conflict, context));
    assert.throws(() => normalize({ ...conflict, history: null }, context));
    assert.throws(() => normalize(read, { ...context, conversationId: 'another' }));
  }
});

test('receiving ID bounds reject oversized sources and mark oversized targets unsupported', async () => {
  const target = 'a'.repeat(200);
  const source = native('3', { replyToMessage: { id: target } });
  const long = native('2', { replyToMessage: { id: target + 'x' } });
  assert.deepEqual(single(source).observation.reply, ['ref', target]);
  assert.deepEqual(single(long).observation.reply, ['unsupported']);
  assert.equal(single(native(target + 'x')), null);
  const read = await authenticated(page(source, long));
  for (const normalize of [shipped, authoring]) {
    const messages = normalize(read, context).map(item => item.message);
    assert.deepEqual(messages.map(item => item.observation.reply), [['ref', target], ['unsupported']]);
    const oversized = structuredClone(read);
    oversized.data.items[0].id = target + 'x';
    assert.throws(() => normalize(oversized, context));
  }
});
