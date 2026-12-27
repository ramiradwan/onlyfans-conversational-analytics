import assert from 'node:assert/strict';
import test from 'node:test';

import { DurableIngestOutbox } from '../transport/durable-outbox.mts';
import { DurableIngestOutbox as ReadOnlyOutbox } from '../transport/read-only-durable-outbox.mts';
import * as authoring from '../transport/indexeddb-ingestion-storage.mts';
import * as readOnly from '../transport/read-only-indexeddb-ingestion-storage.mts';
import { isAgentToBrainMessage } from '../protocol/index.mts';
import { clearExtensionLocalData } from '../runtime/local-data.mts';
import { FakeIndexedDb } from './fake-indexeddb.mjs';

const ACCOUNT_A = 'creator-account-a';
const ACCOUNT_B = 'creator-account-b';
const STORAGE_KEY = 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=';
let sequence = 0;
const id = () => `50000000-0000-4000-8000-${String(++sequence).padStart(12, '0')}`;
const chat = {
  type: 'chat.upsert',
  chat: {
    chat_id: 'chat-1',
    record_kind: 'full',
    platform_user_id: 'fan-1',
    display_name: 'Alex',
    updated_at: '2026-07-19T08:00:00Z',
  },
};

function storage(indexedDb, creatorAccountId) {
  return authoring.createIndexedDbIngestionStorage(indexedDb, {
    creatorAccountId,
    installationId: 'brain-installation',
    encryptionKey: STORAGE_KEY,
  });
}

// Pinned to the v5 database from before the two implementations were combined.
const PARTITION_HASH = '185a8532f9060018bbd29fc0752441d6dcd0c18dac2a4115e5c6c878a70fc561';
const V7 = {
  __ofca_encryption_key_check: [null, {}],
  __ofca_expired_pending: [null, {}],
  meta: [null, {}],
  outbox: ['source_seq', {}],
  pending_bodies: ['source_seq', { expires_at: ['expires_at', false], chat_id: ['chat_id', false], message_id: ['message_id', false] }],
  chats: ['chat_id', {}],
  messages: ['message_id', { chat_id: ['chat_id', false] }],
  coverage_evidence: ['evidence_key', { last_source_seq: ['last_source_seq', true] }],
  history_jobs: ['job_id', {}],
  delivery_receipts: ['delivery_id', { expires_at: ['expires_at', false] }],
  config: ['key', {}],
  snapshot_manifests: ['snapshot_id', {}],
  snapshot_chunks: ['key', {}],
  confirmed_chats: ['chat_id', {}],
  recovery_gaps: ['chat_id', {}],
  credentials: ['key', {}],
};

function schema(database) {
  return Object.fromEntries([...database.stores].map(([name, store]) => [
    name,
    [store.keyPath, Object.fromEntries([...store.indexes].map(([index, keyPath]) => [
      index, [keyPath, store.indexUnique.get(index)],
    ]))],
  ]));
}

async function seedOldDatabase(indexedDb, databaseName, version) {
  const stores = ['messages', 'outbox', 'snapshot_manifests', 'snapshot_chunks', 'snapshot_overrides'];
  await new Promise((resolve, reject) => {
    const request = indexedDb.open(databaseName, version);
    request.onupgradeneeded = () => {
      for (const name of stores) request.result.createObjectStore(name);
    };
    request.onerror = () => reject(request.error);
    request.onsuccess = () => {
      request.result.close();
      resolve();
    };
  });
  for (const name of stores) {
    indexedDb.databaseStates.get(databaseName).stores.get(name).records.set('old', { text: 'synthetic marker' });
  }
}

for (const variant of [
  {
    name: 'store', Outbox: ReadOnlyOutbox, adapter: readOnly, create: readOnly.createReadOnlyIndexedDbIngestionStorage,
    prefix: 'conversation-analytics-read-only-encrypted-account-v1',
    legacy: 'conversation-analytics-read-only-account-v1',
    stores: V7,
  },
  {
    name: 'authoring', Outbox: DurableIngestOutbox, adapter: authoring, create: authoring.createIndexedDbIngestionStorage,
    prefix: 'onlyfans-agent-encrypted-account-v1',
    legacy: 'onlyfans-agent-account-v2',
    stores: { ...V7, command_results: ['key', {}] },
  },
]) {
  const { name, adapter, create, Outbox } = variant;
  const databaseName = `${variant.prefix}-${PARTITION_HASH}`;
  function worker(indexedDb) {
    return new Outbox({
      storage: create(indexedDb, {
        creatorAccountId: ACCOUNT_A, installationId: 'brain-installation', encryptionKey: STORAGE_KEY,
      }),
      creatorAccountId: ACCOUNT_A,
      idFactory: id,
    });
  }

  test(`${name} keeps the v5 database name and partition boundaries`, async () => {
    assert.equal(adapter.INGESTION_DATABASE_VERSION, 7);
    assert.equal(adapter.LEGACY_INGESTION_DATABASE_NAME_PREFIX, variant.legacy);
    assert.equal(adapter.INGESTION_DATABASE_NAME_PREFIX, variant.prefix);
    assert.equal(await adapter.accountDatabaseName(ACCOUNT_A, 'brain-installation'), databaseName);
    assert.notEqual(await adapter.accountDatabaseName(ACCOUNT_B, 'brain-installation'), databaseName);
    assert.notEqual(await adapter.accountDatabaseName(ACCOUNT_A, 'other-installation'), databaseName);
  });

  for (const [source, priorVersion] of [
    [databaseName, 2], [databaseName, 5], [databaseName, 6], [`${variant.legacy}-old-installation`, 1],
    [`${variant.prefix}-different-account`, 5],
  ]) {
    test(`${name} refuses v${priorVersion} in ${source} unchanged until a deliberate full reset`, async () => {
      const indexedDb = new FakeIndexedDb();
      await seedOldDatabase(indexedDb, source, priorVersion);
      const before = structuredClone(indexedDb.databaseStates);
      assert.deepEqual(await adapter.expirePendingBodies(indexedDb), { removed: 0, nextExpiry: null });
      assert.deepEqual(indexedDb.databaseStates, before);
      for (let attempt = 0; attempt < 2; attempt++) {
        await assert.rejects(worker(indexedDb).initialize(), { code: 'incompatible_ingestion_storage' });
        assert.deepEqual(indexedDb.databaseStates, before);
      }
      const result = await clearExtensionLocalData({
        indexedDb,
        chromeApi: { storage: {
          local: { async get() { return {}; }, async remove() {} },
          session: { async clear() {}, async get() { return {}; } },
        } },
      });
      assert.deepEqual(result, { deleted_databases: 1 });
      assert.equal(indexedDb.databaseStates.size, 0);
      assert.equal((await worker(indexedDb).initialize()).last_source_seq, 0);
      const fresh = indexedDb.databaseStates.get(databaseName);
      assert.equal(fresh.version, 7);
      assert.deepEqual(schema(fresh), variant.stores);
      for (const store of fresh.stores.values()) assert.equal(store.records.has('old'), false);
      await assert.rejects(seedOldDatabase(indexedDb, databaseName, priorVersion), /newer than requested/);
    });
  }

  test(`${name} cleanup does not recreate a partition cleared after enumeration`, async () => {
    const indexedDb = new FakeIndexedDb();
    await worker(indexedDb).initialize();
    const listed = await indexedDb.databases();
    assert.equal(listed.length, 1);
    const result = await adapter.expirePendingBodies({
      databases: async () => {
        await new Promise(resolve => { indexedDb.deleteDatabase(databaseName).onsuccess = resolve; });
        return listed;
      },
      open: indexedDb.open.bind(indexedDb),
    });
    assert.deepEqual(result, { removed: 0, nextExpiry: null });
    assert.deepEqual(await indexedDb.databases(), []);
  });

  test(`${name} builds the exact v7 stores and indexes and reopens without upgrading`, async () => {
    const indexedDb = new FakeIndexedDb();
    const first = worker(indexedDb);
    const identity = await first.initialize();
    const database = indexedDb.databaseStates.get(databaseName);
    assert.equal(database.version, 7);
    assert.deepEqual(schema(database), variant.stores);
    const item = await first.enqueue(chat, id(), 'passive');
    assert.equal(item.source_seq, 1);
    const config = { config_revision: 'config-2', creator_account_id: ACCOUNT_A };
    await first.saveAppliedConfig(config);
    const commands = { version: 1, records: {}, pending_command_ids: [] };
    if (name === 'authoring') await first.saveCommandState(commands);
    else {
      assert.equal('loadCommandState' in first, false);
      assert.equal('saveCommandState' in first, false);
    }
    const restarted = worker(indexedDb);
    const state = await restarted.initialize();
    assert.equal(state.agent_stream_id, identity.agent_stream_id);
    assert.equal(state.last_source_seq, 1);
    assert.equal(state.applied_config_revision, config.config_revision);
    assert.deepEqual(await restarted.loadAppliedConfig(), config);
    if (name === 'authoring') assert.deepEqual(await restarted.loadCommandState(), commands);
    assert.deepEqual(await restarted.entries(), [item]);
    assert.deepEqual(await restarted.chatIds(), [chat.chat.chat_id]);
    await restarted.acknowledge(1);
    const recovered = worker(indexedDb);
    assert.equal((await recovered.initialize()).acknowledged_source_seq, 1);
    assert.deepEqual(await recovered.entries(), []);
    assert.deepEqual(schema(database), variant.stores);
    assert.equal(indexedDb.databaseStates.size, 1);
  });

  test(`${name} advances the persisted epoch and rejects stale worker mutations`, async () => {
    const indexedDb = new FakeIndexedDb();
    const durable = worker(indexedDb);
    const before = await durable.initialize();
    await durable.invalidateAccountEpoch();
    const restarted = worker(indexedDb);
    assert.equal(durable.identityState().account_epoch, before.account_epoch + 1);
    assert.equal((await restarted.initialize()).account_epoch, before.account_epoch + 1);
    await assert.rejects(durable.enqueue(chat), /invalidated/);
    await assert.rejects(restarted.saveHistoryJob({ job_id: 'stale', account_epoch: before.account_epoch }), /stale/);
  });
}

test('unknown message deletes retain their parent through restart and snapshot repair', async () => {
  const indexedDb = new FakeIndexedDb();
  const first = new DurableIngestOutbox({
    storage: storage(indexedDb, ACCOUNT_A),
    creatorAccountId: ACCOUNT_A,
    idFactory: id,
  });
  await first.initialize();
  const deletion = {
    type: 'message.delete',
    message_id: 'message-unknown',
    chat_id: 'chat-parent',
  };
  const item = await first.enqueue(deletion, id(), 'passive');

  const restarted = new DurableIngestOutbox({
    storage: storage(indexedDb, ACCOUNT_A),
    creatorAccountId: ACCOUNT_A,
    idFactory: id,
  });
  await restarted.initialize();
  await assert.rejects(
    restarted.enqueue({ ...deletion, chat_id: 'chat-conflict' }, id(), 'signer'),
    (error) => error?.code === 'identity_conflict',
  );
  assert.equal(restarted.identityState().last_source_seq, 1);
  assert.deepEqual(await restarted.entries(), [item]);

  await restarted.acknowledge(1);
  const manifest = await restarted.prepareSnapshot(id());
  assert.equal(manifest.record_counts.messages, 1);
  const frame = await restarted.snapshotChunkFrame(0);
  assert.equal(frame.entity_kind, 'message');
  assert.deepEqual(frame.records, [{
    tombstone: true,
    message_id: deletion.message_id,
    chat_id: deletion.chat_id,
  }]);
  assert.equal(isAgentToBrainMessage({
    type: 'ingest.snapshot',
    protocol_version: '2',
    message_id: id(),
    payload: {
      connection_id: id(),
      fencing_token: 'fence-1',
      creator_account_id: ACCOUNT_A,
      agent_installation_id: id(),
      agent_stream_id: restarted.identityState().agent_stream_id,
      ...frame,
    },
  }), true);
});

test('overlapping platform IDs remain isolated in separate account databases', async () => {
  const indexedDb = new FakeIndexedDb();
  const a = new DurableIngestOutbox({
    storage: storage(indexedDb, ACCOUNT_A),
    creatorAccountId: ACCOUNT_A,
    idFactory: id,
  });
  const b = new DurableIngestOutbox({
    storage: storage(indexedDb, ACCOUNT_B),
    creatorAccountId: ACCOUNT_B,
    idFactory: id,
  });
  await Promise.all([a.initialize(), b.initialize()]);
  await a.enqueue(chat, id(), 'passive');
  await b.enqueue({
    ...chat,
    chat: { ...chat.chat, display_name: 'Different account' },
  }, id(), 'signer');
  assert.equal((await a.entries())[0].change.chat.display_name, 'Alex');
  assert.equal((await b.entries())[0].change.chat.display_name, 'Different account');
  assert.equal(indexedDb.databaseStates.size, 2);
});
