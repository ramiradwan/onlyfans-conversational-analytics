import assert from 'node:assert/strict';
import test from 'node:test';

import { parseTypedResponse } from 'local-authenticated-read-connector/browser-signing';

import { isCaptureObservation } from '../capture/envelopes.mts';
import { normalizeChatRecord } from '../capture/normalization.mts';
import { mapPlatformObservation } from '../transport/read-only-capture-ingestion.mts';
import { mergeChat } from '../transport/entity-merge.mts';
import { normalizeSignerConversation } from '../transport/read-only-signer-normalization.mts';

const CREATOR = '100200300';
const OBSERVED_AT = '2026-09-20T06:00:00.000Z';

// Full upstream conversation object. The development simulator emits `name`
// only, so every fixture-based suite agrees by construction; real records carry
// `displayName`, `name` and `username` together and they routinely disagree.
const upstreamConversation = () => ({
  id: '77001',
  withUser: {
    id: '77001',
    name: 'Fan Account',
    displayName: 'fan.account',
    username: 'fanaccount',
  },
  lastMessage: { createdAt: '2026-09-19T21:14:00Z' },
});

function passiveChat(record) {
  // page-hook.js reduces the record at the page boundary, content.js checks it, then the worker maps it.
  const reduced = normalizeChatRecord(record);
  assert.notEqual(reduced, null);
  const observation = {
    event_type: 'chat.observed',
    observed_at: OBSERVED_AT,
    source_path: '/api2/v2/chats',
    creator_platform_user_id: CREATOR,
    context_chat_id: null,
    record: reduced,
  };
  assert.equal(isCaptureObservation({ ...observation, page_epoch: '10000000-0000-4000-8000-000000000001' }), true);
  const mapped = mapPlatformObservation(observation);
  assert.equal(mapped.ok, true);
  return mapped.change.chat;
}

function signerChat(record) {
  const page = parseTypedResponse({
    operation: 'conversations',
    status: 200,
    contentType: 'application/json',
    body: { list: [record], hasMore: false },
  });
  assert.equal(page.summary.semantic_success, true);
  return normalizeSignerConversation(page.data.items[0], {
    observedAt: OBSERVED_AT,
    creatorPlatformId: CREATOR,
  }).chat;
}

test('passive and signer capture agree on the conversation display name', () => {
  const record = upstreamConversation();
  const passive = passiveChat(record);
  const signer = signerChat(record);
  assert.equal(
    passive.display_name,
    signer.display_name,
    'passive and signer paths must resolve the same upstream display-name alias',
  );
});

test('the same conversation seen twice does not raise material_conflict', () => {
  const record = upstreamConversation();
  const passive = passiveChat(record);
  const signer = signerChat(record);
  assert.equal(passive.updated_at, signer.updated_at);
  // Signer inventory reading a chat the page hook already captured is the
  // exact real-account sequence that closed 22 inventory jobs.
  assert.deepEqual(mergeChat(passive, signer), { action: 'noop', value: passive });
  assert.deepEqual(mergeChat(signer, passive), { action: 'noop', value: signer });
});

test('a conversation without a last message has no activity time in either path', () => {
  const record = { ...upstreamConversation(), lastMessage: null };
  const unknown = { chat_id: '77001', record_kind: 'placeholder', platform_user_id: '77001',
    display_name: 'fan.account', updated_at: null };
  assert.deepEqual(passiveChat(record), unknown);
  assert.deepEqual(signerChat(record), unknown);
});

test('every nested user alias the connector accepts resolves identically', () => {
  const aliases = [
    { displayName: 'a', name: 'b', username: 'c' },
    { name: 'b', username: 'c' },
    { displayName: 'a', username: 'c' },
    { username: 'c' },
    { displayName: 'a' },
    { name: 'b' },
  ];
  for (const user of aliases) {
    const record = { id: '77002', withUser: { id: '77002', ...user }, lastMessage: { createdAt: '2026-09-19T21:14:00Z' } };
    assert.equal(
      passiveChat(record).display_name,
      signerChat(record).display_name,
      `alias precedence diverges for ${JSON.stringify(user)}`,
    );
  }
});

test('an explicit display_name alias still wins over nested user fields', () => {
  const record = {
    id: '77003',
    display_name: 'Explicit',
    withUser: { id: '77003', name: 'Fan Account', displayName: 'fan.account' },
    lastMessage: { createdAt: '2026-09-19T21:14:00Z' },
  };
  assert.equal(passiveChat(record).display_name, 'Explicit');
  assert.equal(signerChat(record).display_name, 'Explicit');
});
