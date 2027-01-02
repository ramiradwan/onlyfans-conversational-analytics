import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { gunzipSync, gzipSync } from 'fflate';
import { SIGNER_RELEASE, auditSignerArchive } from '../qualification/signer-release.mjs';
import { normalizeSignerMessage, normalizeSignerConversation } from '../transport/read-only-signer-normalization.mts';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { HistoryAcquisitionCoordinator } from '../transport/read-only-history-coordinator.mts';
import { createSignerReleaseFixture, EXPECTED_ID } from './signer-release-fixture.mjs';
import { cursorAt } from './message-site.mjs';
import { marked } from './unread-marks.mjs';

// Synthetic records and bounded observations.
const context = { observedAt: '2026-10-01T00:00:00Z', creatorPlatformId: 'synthetic-account', conversationId: 'synthetic-chat' };
const record = { id: 'synthetic-record', chat_id: context.conversationId,
  sender_platform_user_id: 'synthetic-participant', text: '', sent_at: context.observedAt, direction: 'inbound' };
const metadata = { schema: 'connector-history-kind/v1', mapping_version: 'onlyfans-event-kind/0.2.0',
  evidence_standard: 'client-parity', client_pin_set_version: 'onlyfans-client-parity-pins/2026-10-04.1',
  kind: 'human_message', rule_id: 'CP-H1', evidence_state: 'supported',
  context: { account_id: context.creatorPlatformId, conversation_id: context.conversationId,
    generation_id: 'synthetic-generation', method: 'GET', endpoint: '/api2/v2/chats/{id}/messages', surface: 'native-rest-message-page' },
  source_kind_evidence: { availability: 'available', representations: [{ root: 'list', fields: {
    responseType: { present: true, value_type: 'string', value_token: 'literal-message' },
    systemType: { present: false, value_type: null, value_token: null } } }],
    alias_comparisons: { responseType: 'not-applicable', systemType: 'not-applicable' } } };

test('optional conversation head fields retain the canonical boundary', () => {
  const conversation = { id: context.conversationId, platform_user_id: record.sender_platform_user_id,
    display_name: null, updated_at: context.observedAt, head_message_id: record.id, head_sent_at: context.observedAt };
  const normalized = normalizeSignerConversation(conversation, context);
  assert.equal(normalized.chat.chat_id, conversation.id);
  assert.deepEqual(normalizeSignerConversation({ ...conversation, head_sender_platform_user_id: 'synthetic-sender' }, context), normalized);
  for (const sender of [1, null, '', ' synthetic-sender']) {
    assert.throws(() => normalizeSignerConversation({ ...conversation, head_sender_platform_user_id: sender }, context));
  }
  assert.throws(() => normalizeSignerConversation({ ...conversation, head_message_id: 1 }, context));
  assert.throws(() => normalizeSignerConversation({ ...conversation, head_sent_at: 'synthetic-invalid' }, context));
});

test('reviewed prerelease pin binds all release coordinates', () => {
  assert.equal(SIGNER_RELEASE.version, '0.7.0-rc.1');
  assert.equal(SIGNER_RELEASE.tag, 'v0.7.0-rc.1');
  assert.equal(SIGNER_RELEASE.release_id, 506993543);
  assert.equal(SIGNER_RELEASE.asset_id, 986328847);
  assert.equal(SIGNER_RELEASE.archive, 'local-authenticated-read-connector-0.7.0-rc.1.tgz');
  assert.equal(SIGNER_RELEASE.sha256, '04ba3bb0a3d3b7d2324f625004a903c1c3afb7cc096acbc6fb3b3aa712b11f51');
  assert.equal(SIGNER_RELEASE.source_revision, '34e7a5c379038066d26ba7ea9109f2e91076483e');
  assert.equal(SIGNER_RELEASE.source_tree, '608486258a2bba00bdf3ec67f13c2cfb9e537902');
});

test('archive tampering retains version but never acquires byte authorization', async () => {
  const original = await readFile(new URL(`../vendor/${SIGNER_RELEASE.archive}`, import.meta.url));
  const tar = gunzipSync(original);
  let changed = false;
  for (let offset = 0; offset + 512 <= tar.length;) {
    const name = Buffer.from(tar.subarray(offset, offset + 100)).toString().split('\0')[0];
    const size = Number.parseInt(Buffer.from(tar.subarray(offset + 124, offset + 136)).toString().trim(), 8);
    if (name === 'package/LICENSE') { tar[offset + 512] ^= 1; changed = true; break; }
    offset += 512 + Math.ceil(size / 512) * 512;
  }
  assert.equal(changed, true);
  assert.ok(Buffer.from(tar).includes(Buffer.from(`"version": "${SIGNER_RELEASE.version}"`)));
  const tampered = gzipSync(tar);
  assert.throws(() => auditSignerArchive(tampered), /reviewed release/);
});

test('installed provider delivers native synthetic per-record kinds in both read envelopes', async () => {
  const fixture = createSignerReleaseFixture();
  const provider = await fixture.createProvider();
  await provider.read({ operation: 'identity', refreshMode: 'allow' });
  fixture.reply = () => fixture.response({ hasMore: false, list: [
    { id: '7003', fromUser: { id: '9002' }, chatUserId: '9002', text: '', postedAt: context.observedAt, responseType: 'message', media: [] },
    { id: '7002', fromUser: { id: '9002' }, chatUserId: '9002', text: '', postedAt: context.observedAt, responseType: 'message', systemType: 'call_ended' },
    { id: '7001', fromUser: { id: '9002' }, chatUserId: '9002', text: '', postedAt: context.observedAt, responseType: 'message', systemType: null },
  ] });
  const request = { parameters: { conversationId: '7000', query: { cursor: cursorAt('7000') } }, refreshMode: 'never' };
  const read = await provider.read({ ...request, operation: 'message-page' });
  assert.equal(read.success, true);
  const changes = read.data.items.map(item => normalizeSignerMessage(item, { ...context,
    creatorPlatformId: EXPECTED_ID, conversationId: '7000' }));
  assert.deepEqual(changes.map(change => change.message.event_kind.kind), ['human_message', 'non_message_event', 'unknown']);
  for (const item of read.data.items) {
    assert.equal(item.event_kind.schema, 'connector-history-kind/v1');
    assert.equal(item.event_kind.mapping_version, 'onlyfans-event-kind/0.2.0');
    assert.equal(item.event_kind.evidence_standard, 'client-parity');
  }
  const wrapped = await provider.readHistoryWithEvidence(request);
  assert.deepEqual(wrapped.read.data.items.map(item => item.event_kind.kind), ['human_message', 'non_message_event', 'unknown']);
  assert.ok(wrapped.evidence.items.every(item => item.interpretation.kind === 'unknown'));
});

test('signer normalization carries per-record metadata for media-only history', () => {
  const value = normalizeSignerMessage({ ...record, event_kind: structuredClone(metadata) }, context);
  assert.deepEqual(value.message.event_kind, metadata);
  assert.equal(value.message.text.length, 0);
});
test('signer normalization rejects a detached account or conversation binding', () => {
  for (const key of ['account_id', 'conversation_id']) {
    const detached = structuredClone(metadata);
    detached.context[key] = 'synthetic-foreign';
    assert.throws(() => normalizeSignerMessage({ ...record, event_kind: detached }, context));
  }
});

test('kind-only changes stay ordered in the queue and passive replay keeps the last comparison', async () => {
  const outbox = new DurableIngestOutbox({ storage: new InMemoryIngestionStorage(), creatorAccountId: 'synthetic-partition' });
  await outbox.initialize();
  await outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: context.conversationId, record_kind: 'placeholder',
    platform_user_id: null, display_name: null, updated_at: null } });
  const first = normalizeSignerMessage({ ...record, event_kind: structuredClone(metadata) }, context);
  await outbox.enqueue(first);
  const changed = structuredClone(first);
  changed.message.event_kind.evidence_state = 'unsupported';
  changed.message.event_kind.kind = 'unknown';
  await outbox.enqueue(changed);
  await outbox.enqueue(normalizeSignerMessage(record, context));
  const entries = await outbox.entries();
  assert.deepEqual(entries.filter(e => e.change.type === 'message.upsert').map(e => e.change.message.event_kind),
    [first.message.event_kind, changed.message.event_kind]);
  const manifest = await outbox.prepareSnapshot();
  const records = [];
  for (let i = 0; i < manifest.chunk_count; i++) records.push(...(await outbox.snapshotChunkFrame(i)).records);
  assert.equal(records.some(r => r.message), false);
  assert.deepEqual(await outbox.entries(), entries);
  assert.equal(await outbox.enqueue(changed), null);
});

test('shipped coordinator commits every synthetic kind through its durable page path', async () => {
  const outbox = new DurableIngestOutbox({ storage: new InMemoryIngestionStorage(), creatorAccountId: 'synthetic-partition' });
  const state = await outbox.initialize();
  const signer = { read: marked(async ({ operation }) => {
    if (operation === 'identity') return { operation, success: true, data: { id: context.creatorPlatformId } };
    const items = operation === 'conversations'
      ? [{ id: context.conversationId, platform_user_id: record.sender_platform_user_id,
        display_name: null, updated_at: context.observedAt }]
      : ['human_message', 'non_message_event', 'unknown'].map((kind, index) => ({ ...record,
        id: `synthetic-record-${index}`, event_kind: { ...structuredClone(metadata), kind } }));
    return { operation, success: true, data: { items, continuation: null,
      boundary: operation === 'conversations' ? 'inventory_end' : 'history_start' } };
  }) };
  const coordinator = new HistoryAcquisitionCoordinator({ outbox, signer, now: () => context.observedAt,
    delay: async () => {}, configuration: () => ({ creator_account_id: 'synthetic-partition', config_revision: 'synthetic-config',
      history_acquisition: { enabled: true, consent_revision: 'synthetic-consent',
        authorized_platform_creator_id: context.creatorPlatformId, recent_window_days: 30,
        page_size: 50, pages_per_wake: 10, request_interval_ms: 0, retry_limit: 2 } }),
    session: () => ({ creator_account_id: 'synthetic-partition', applied_config_revision: 'synthetic-config', account_epoch: state.account_epoch }) });
  assert.equal((await coordinator.wake()).status, 'progressed');
  const entries = (await outbox.entries()).filter(e => e.change.type === 'message.upsert');
  assert.deepEqual(entries.map(e => e.change.message.event_kind.kind), ['human_message', 'non_message_event', 'unknown']);
});
