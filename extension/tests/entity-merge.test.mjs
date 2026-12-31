import assert from 'node:assert/strict';
import test from 'node:test';

import {
  InvariantViolation,
  mergeChat,
  mergeMessage,
} from '../transport/entity-merge.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';

const fullChat = (overrides = {}) => ({
  chat_id: 'chat-1',
  record_kind: 'full',
  platform_user_id: 'fan-1',
  display_name: 'Alex',
  updated_at: '2026-07-18T10:00:00Z',
  ...overrides,
});
const placeholder = (overrides = {}) => ({
  chat_id: 'chat-1',
  record_kind: 'placeholder',
  platform_user_id: null,
  display_name: null,
  updated_at: null,
  ...overrides,
});
const message = (overrides = {}) => ({
  message_id: 'message-1',
  chat_id: 'chat-1',
  sender_platform_user_id: 'fan-1',
  text: 'Hello',
  sent_at: '2026-07-18T10:01:00Z',
  direction: 'inbound',
  ...overrides,
});

test('chat merge is deterministic across older/newer observations and capture origins', () => {
  const older = fullChat({ updated_at: '2026-07-18T09:00:00Z', display_name: 'Old' });
  const newer = fullChat({ updated_at: '2026-07-18T11:00:00Z', display_name: 'New' });
  const firstOrder = mergeChat(mergeChat(null, older).value, newer).value;
  const secondOrder = mergeChat(mergeChat(null, newer).value, {
    ...older,
    origin: 'signer',
  }).value;
  assert.deepEqual(firstOrder, newer);
  assert.deepEqual(secondOrder, newer);
  assert.equal(mergeChat(newer, { ...newer, origin: 'passive' }).action, 'noop');
});

test('full chats upgrade placeholders and placeholders never downgrade full records', () => {
  assert.deepEqual(mergeChat(placeholder(), fullChat()), {
    action: 'replace',
    value: fullChat(),
  });
  assert.equal(mergeChat(fullChat(), placeholder()).action, 'noop');
});

test('a placeholder only fills in what is unknown', () => {
  const named = placeholder({ platform_user_id: 'fan-1', display_name: 'Alex' });
  assert.deepEqual(mergeChat(placeholder(), named), { action: 'replace', value: named });
  for (const incoming of [named, placeholder(), { ...named, display_name: null }, { ...named, display_name: 'Different' }]) {
    assert.deepEqual(mergeChat(named, incoming), { action: 'noop', value: named });
  }
  const timed = { ...named, updated_at: '2026-07-18T10:00:00Z' };
  assert.deepEqual(mergeChat(named, timed), { action: 'replace', value: timed });
  assert.deepEqual(mergeChat(timed, { ...named, updated_at: '2026-07-18T11:00:00Z' }), { action: 'noop', value: timed });
});

test('two different persons conflict for every record kind', () => {
  const other = { platform_user_id: 'fan-2', updated_at: '2026-07-18T11:00:00Z' };
  for (const existing of [fullChat(), placeholder({ platform_user_id: 'fan-1' })]) {
    for (const incoming of [fullChat(other), placeholder(other)]) {
      assert.throws(() => mergeChat(existing, incoming),
        (error) => error instanceof InvariantViolation && error.code === 'identity_conflict');
    }
  }
});

test('equal-version chat conflict fails explicitly', () => {
  assert.throws(
    () => mergeChat(fullChat(), fullChat({ display_name: 'Different' })),
    (error) => error instanceof InvariantViolation && error.code === 'material_conflict',
  );
});

function mergeTest(name, body) {
  test(name, () => new InMemoryIngestionStorage().runTransaction('readwrite', ['messages'],
    tx => body((existing, incoming, reset) => mergeMessage(existing, incoming, tx, reset))));
}

mergeTest('message receipts compare the latest wording without relaxing identity or tombstones', async merge => {
  const { value: existing } = await merge(null, message());
  assert.equal((await merge(existing, message({ origin: 'signer' }))).action, 'noop');
  const changed = message({ text: '' });
  const replacement = await merge(existing, changed);
  assert.equal(replacement.action, 'replace');
  assert.notEqual(replacement.value.wording_mac, existing.wording_mac);
  assert.equal((await merge(replacement.value, changed)).action, 'noop');
  assert.deepEqual(await merge(replacement.value, message()), { action: 'replace', value: existing });
  await assert.rejects(merge(existing, { ...changed, message_id: 'other' }), { code: 'identity_conflict' });
  for (const mismatch of [{ chat_id: 'other' }, { sender_platform_user_id: 'other' },
    { direction: 'outbound' }, { sent_at: '2026-07-18T10:01:01Z' }]) {
    await assert.rejects(merge(existing, { ...changed, ...mismatch }), { code: 'material_conflict' });
  }
  const deleted = (await merge(existing, { message_id: 'message-1', tombstone: true })).value;
  assert.deepEqual(deleted, { message_id: 'message-1', chat_id: 'chat-1', tombstone: true });
  await assert.rejects(
    merge(deleted, message()),
    (error) => error instanceof InvariantViolation && error.code === 'tombstone_revive',
  );
});

mergeTest('unknown deletes create complete tombstones and matching repeated deletes are no-ops', async merge => {
  const chatDelete = { chat_id: 'chat-1', tombstone: true };
  const messageDelete = { message_id: 'message-1', chat_id: 'chat-1', tombstone: true };
  assert.equal(mergeChat(null, chatDelete).value.tombstone, true);
  assert.equal(mergeChat(chatDelete, chatDelete).action, 'noop');
  assert.deepEqual(await merge(null, messageDelete), {
    action: 'insert',
    value: messageDelete,
  });
  assert.equal((await merge(messageDelete, messageDelete)).action, 'noop');
});

mergeTest('message tombstones reject conflicting parent chat identities', async merge => {
  const firstDelete = { message_id: 'message-1', chat_id: 'chat-1', tombstone: true };
  const conflictingDelete = { message_id: 'message-1', chat_id: 'chat-2', tombstone: true };
  await assert.rejects(
    merge(firstDelete, conflictingDelete),
    (error) => error instanceof InvariantViolation && error.code === 'identity_conflict',
  );
  await assert.rejects(
    merge((await merge(null, message())).value, conflictingDelete),
    (error) => error instanceof InvariantViolation && error.code === 'identity_conflict',
  );
});

mergeTest('comparison uses exact wording and normalized kind without retaining input objects', async merge => {
  const marker = 'nested free text';
  const kind = { context: { account_id: 'a', conversation_id: 'chat-1' }, data: { marker, origin: 'signer' } };
  const first = message({ text: 'é', event_kind: kind, arbitrary: marker });
  const { value } = await merge(null, first);
  assert.deepEqual(Object.keys(value).sort(), ['chat_id', 'event_kind_mac', 'immutable_mac', 'message_id', 'wording_mac']);
  assert.equal(JSON.stringify(value).includes(marker), false);
  const equivalent = { data: { observed_at: 'later', marker }, context: kind.context };
  assert.equal((await merge(value, { ...first, event_kind: equivalent })).action, 'noop');
  assert.equal((await merge(value, { ...first, event_kind: null })).action, 'noop');
  const replay = await merge(value, { ...first, event_kind: null }, true);
  assert.equal(replay.action, 'replace');
  assert.equal(replay.value.event_kind_mac, null);
  await assert.rejects(merge(value, { ...first, chat_id: 'changed' }, true), { code: 'material_conflict' });
  const update = await merge(value, { ...first, event_kind: { ...kind, extra: true } });
  assert.equal(update.action, 'replace');
  assert.notEqual(update.value.event_kind_mac, value.event_kind_mac);
  const wording = await merge(value, { ...first, text: 'e\u0301', event_kind: null });
  assert.equal(wording.action, 'replace');
  assert.equal(wording.value.event_kind_mac, null);
  await assert.rejects(merge(value, { ...first, observation: { marker } }), { code: 'invalid_entity' });
});
