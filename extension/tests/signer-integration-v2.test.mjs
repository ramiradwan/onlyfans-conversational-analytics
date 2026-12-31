import assert from 'node:assert/strict';
import test from 'node:test';

import {
  buildOperationRequest,
  parseTypedResponse,
} from 'local-authenticated-read-connector/browser-signing';

import {
  DurableIngestOutbox,
  COVERAGE_SOURCE_SEQUENCE_INDEX,
  INGESTION_META_KEY,
  INGESTION_STORES,
  SNAPSHOT_MAX_FRAME_BYTES,
} from '../transport/durable-outbox.mts';
import { HistoryAcquisitionCoordinator } from '../transport/read-only-history-coordinator.mts';
import { createIndexedDbIngestionStorage } from '../transport/indexeddb-ingestion-storage.mts';
import {
  normalizeSignerConversation,
  normalizeSignerMessage,
} from '../transport/read-only-signer-normalization.mts';
import { FakeIndexedDb } from './fake-indexeddb.mjs';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';

const ACCOUNT = 'creator-account-1';
let idSequence = 0;
const id = () => `10000000-0000-4000-8000-${String(++idSequence).padStart(12, '0')}`;
const chat = (overrides = {}) => ({
  type: 'chat.upsert',
  chat: {
    chat_id: 'chat-1',
    record_kind: 'full',
    platform_user_id: 'fan-1',
    display_name: 'Alex',
    updated_at: '2026-07-19T08:00:00Z',
    ...overrides,
  },
});
const message = (overrides = {}) => ({
  type: 'message.upsert',
  message: {
    message_id: 'message-1',
    chat_id: 'chat-1',
    sender_platform_user_id: 'fan-1',
    text: 'Hello',
    sent_at: '2026-07-19T08:01:00Z',
    direction: 'inbound',
    ...overrides,
  },
});

function outbox(storage = new InMemoryIngestionStorage()) {
  return new DurableIngestOutbox({
    storage,
    creatorAccountId: ACCOUNT,
    idFactory: id,
  });
}

test('vendored signer canonical entities are the extension normalization boundary', () => {
  const conversationPage = parseTypedResponse({
    operation: 'conversations',
    status: 200,
    contentType: 'application/json',
    body: {
      list: [{
        id: 'chat-1',
        withUser: { id: 'fan-1', name: 'Alex' },
        updatedAt: '2026-07-19T08:00:00Z',
      }],
      boundary: 'inventory_end',
    },
  });
  assert.equal(conversationPage.summary.semantic_success, true);
  assert.deepEqual(normalizeSignerConversation(conversationPage.data.items[0], {
    observedAt: '2026-07-19T09:00:00Z',
    creatorPlatformId: 'creator-platform-1',
  }), chat({ updated_at: '2026-07-19T08:00:00.000Z' }));

  const messagePage = parseTypedResponse({
    operation: 'message-page',
    status: 200,
    contentType: 'application/json',
    body: {
      messages: [{
        id: 'message-1',
        fromUser: { id: 'fan-1' },
        text: 'Hello',
        createdAt: '2026-07-19T08:01:00Z',
      }],
      boundary: 'history_start',
    },
  });
  assert.equal(messagePage.summary.semantic_success, true);
  assert.deepEqual(normalizeSignerMessage(messagePage.data.items[0], {
    observedAt: '2026-07-19T09:00:00Z',
    creatorPlatformId: 'creator-platform-1',
    conversationId: 'chat-1',
  }), message({ sent_at: '2026-07-19T08:01:00.000Z' }));

  const unknownNestedField = parseTypedResponse({
    operation: 'conversations',
    status: 200,
    contentType: 'application/json',
    body: {
      list: [{
        id: 'chat-1',
        withUser: { id: 'fan-1', name: 'Alex', private: 'reject' },
        updatedAt: '2026-07-19T08:00:00Z',
      }],
      boundary: 'inventory_end',
    },
  });
  assert.equal(unknownNestedField.summary.semantic_success, false);
  assert.equal(unknownNestedField.data, null);
});

test('account partition metadata rejects cross-account reuse and stores no global state', async () => {
  const storage = new InMemoryIngestionStorage();
  const first = outbox(storage);
  await first.initialize();
  const second = new DurableIngestOutbox({
    storage,
    creatorAccountId: 'creator-account-2',
    idFactory: id,
  });
  await assert.rejects(second.initialize(), /account-partitioned Agent state is invalid/);
});

test('deterministic no-ops allocate no sequence and signer/passive order has one material transition', async () => {
  const durable = outbox();
  await durable.initialize();
  const passive = await durable.enqueue(chat(), id(), 'passive');
  const signer = await durable.enqueue(chat(), id(), 'signer');
  assert.equal(passive.source_seq, 1);
  assert.equal(signer, null);
  assert.equal(durable.identityState().last_source_seq, 1);
  assert.equal((await durable.entries()).length, 1);
});

test('commitPage atomically stores normalized material, evidence, cursor, and outbox', async () => {
  const storage = new InMemoryIngestionStorage();
  const durable = outbox(storage);
  const state = await durable.initialize();
  await durable.saveHistoryJob({
    job_id: 'job-1',
    account_epoch: state.account_epoch,
    lease_token: 'lease-1',
    cursor: null,
    committed_pages: 0,
  });
  storage.failNextWriteTransactionAfter(3);
  await assert.rejects(durable.commitPage({
    jobId: 'job-1',
    expectedAccountEpoch: state.account_epoch,
    expectedLeaseToken: 'lease-1',
    changes: [chat()],
    evidence: [{
      type: 'generation.started',
      generation_id: '20000000-0000-4000-8000-000000000001',
      as_of: '2026-07-19T08:00:00Z',
      authorization_revision: 'consent-1',
    }],
    nextCursor: 'opaque-next',
  }), /Injected transaction failure/);
  assert.equal(durable.identityState().last_source_seq, 0);
  assert.deepEqual(await durable.entries(), []);
  assert.equal((await durable.historyJobs())[0].cursor, null);
});

test('a confirmed chat stays in the baseline when a replacement arrives during construction', async () => {
  const durable = outbox();
  await durable.initialize();
  await durable.enqueue(chat(), id(), 'passive');
  await durable.acknowledge(1);
  const manifest = await durable.createSnapshot(id());
  await durable.enqueue(chat({
    display_name: 'New name',
    updated_at: '2026-07-19T09:00:00Z',
  }), id(), 'passive');
  await durable.prepareSnapshot(manifest.snapshot_id);
  const begin = await durable.snapshotBeginFrame();
  const chunk = await durable.snapshotChunkFrame(0);
  assert.equal(begin.through_seq, 1);
  assert.equal(chunk.records[0].chat.display_name, 'Alex');
  assert.equal(durable.identityState().last_source_seq, 2);

  await durable.acknowledge(0, begin.snapshot_id, {
    snapshot_id: begin.snapshot_id,
    next_expected_chunk_index: 1,
    committed: false,
  });
  assert.equal(durable.identityState().acknowledged_source_seq, 1);
  await durable.acknowledge(1, begin.snapshot_id, {
    snapshot_id: begin.snapshot_id,
    next_expected_chunk_index: begin.chunk_count,
    committed: true,
  });
  assert.deepEqual((await durable.entries()).map((entry) => entry.source_seq), [2]);
});

test('worker death during snapshot chunk construction rolls back scan and resumes exactly', async (t) => {
  for (const failedWrite of [1, 2, 3]) {
    await t.test(`transaction write ${failedWrite}`, async () => {
      const storage = new InMemoryIngestionStorage();
      const firstWorker = outbox(storage);
      await firstWorker.initialize();
      await firstWorker.enqueue(chat(), id(), 'signer');
      await firstWorker.enqueue(message(), id(), 'signer');
      await firstWorker.acknowledge(2);
      const snapshotId = id();
      await firstWorker.createSnapshot(snapshotId);
      storage.failNextWriteTransactionAfter(failedWrite);

      await assert.rejects(
        firstWorker.buildNextSnapshotChunk(),
        /Injected transaction failure/,
      );
      const failedManifest = await firstWorker.currentSnapshotManifest();
      assert.equal(failedManifest.state, 'building');
      assert.equal(failedManifest.scan_kind_index, 0);
      assert.equal(failedManifest.scan_after_key, null);
      assert.equal(failedManifest.next_chunk_index, 0);

      const restartedWorker = outbox(storage);
      await restartedWorker.initialize();
      const manifest = await restartedWorker.prepareSnapshot(snapshotId);
      const records = [];
      for (let index = 0; index < manifest.chunk_count; index += 1) {
        records.push(...(await restartedWorker.snapshotChunkFrame(index)).records);
      }
      assert.deepEqual(records, [
        { tombstone: false, chat: chat().chat },
      ]);
    });
  }
});

test('a head replacement during baseline construction stays in the ordered delta stream', async () => {
  const storage = new InMemoryIngestionStorage();
  const worker = outbox(storage);
  await worker.initialize();
  const generation = id();
  const heads = Array.from({ length: 101 }, (_, index) => ({
    type: 'conversation.head_reconciled', generation_id: generation, conversation_id: String(index),
    reconciled_through: '2026-07-19T08:00:00Z',
  }));
  const save = evidence => worker.enqueue({ type: 'coverage.observed', evidence }, id(), 'signer');
  for (const head of heads) await save(head);
  await worker.acknowledge(101);
  const snapshot = await worker.createSnapshot(id());
  await worker.buildNextSnapshotChunk();
  for (const index of [0, 100]) {
    const withdrawn = { ...heads[index], reconciled_through: null, unread_reason: 'refused' };
    assert.ok((await save(withdrawn)).source_seq > snapshot.through_seq);
    assert.equal(await save(withdrawn), null);
  }
  const later = outbox(storage);
  await later.initialize();
  const manifest = await later.prepareSnapshot(snapshot.snapshot_id);
  assert.equal(manifest.record_counts.coverage_evidence, 0);
  assert.equal(manifest.chunk_count, 0);
  assert.deepEqual((await later.entries()).map(item => item.source_seq), [102, 103]);
  const current = await later.coverageEvidenceForGeneration(generation);
  assert.equal(current.length, 101);
  assert.equal(current.filter(head => head.unread_reason === 'refused').length, 2);
});

test('pending coverage uses source chronology across reversed generations and worker restart', async () => {
  const indexedDb = new FakeIndexedDb();
  const databaseName = 'coverage-source-order-restart';
  const storage = createIndexedDbIngestionStorage(indexedDb, {
    creatorAccountId: ACCOUNT,
    databaseName,
    encryptionKey: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
  });
  const firstWorker = outbox(storage);
  await firstWorker.initialize();
  const generations = [
    'ffffffff-ffff-4fff-8fff-ffffffffffff',
    '00000000-0000-4000-8000-000000000001',
  ];
  const expected = [];
  for (const generationId of generations) {
    const evidence = [{
      type: 'generation.started',
      generation_id: generationId,
      as_of: '2026-07-19T08:00:00Z',
      authorization_revision: 'consent-1',
    }];
    for (let index = 0; index < 60; index += 1) evidence.push({
      type: 'inventory.member',
      generation_id: generationId,
      conversation_id: `${generationId.slice(0, 4)}-chat-${String(index).padStart(2, '0')}`,
    });
    evidence.push({
      type: 'inventory.ended',
      generation_id: generationId,
      observed_at: '2026-07-19T08:01:00Z',
    });
    for (const item of evidence) {
      expected.push(item);
      await firstWorker.enqueue({ type: 'coverage.observed', evidence: item }, id(), 'signer');
    }
  }
  const snapshotId = id();
  await firstWorker.createSnapshot(snapshotId);
  await firstWorker.buildNextSnapshotChunk(); // empty chats

  const restartedWorker = outbox(storage);
  await restartedWorker.initialize();
  const manifest = await restartedWorker.prepareSnapshot(snapshotId);
  assert.equal(manifest.chunk_count, 0);
  const actual = (await restartedWorker.entries()).map(item => item.change.evidence);
  assert.deepEqual(actual, expected);
  assert.deepEqual(
    actual.map((item) => item.generation_id),
    expected.map((item) => item.generation_id),
  );
  assert.equal(
    indexedDb.databaseStates
      .get(databaseName)
      .stores
      .get(INGESTION_STORES.coverageEvidence)
      .indexes
      .get(COVERAGE_SOURCE_SEQUENCE_INDEX),
    'last_source_seq',
  );
});

test('10,000-message deletion repair fixture stays within 100 records and 512 KiB per frame', async () => {
  const storage = new InMemoryIngestionStorage();
  const durable = outbox(storage);
  await durable.initialize();
  await storage.runTransaction(
    'readwrite',
    [INGESTION_STORES.meta, INGESTION_STORES.confirmedChats, INGESTION_STORES.messages],
    async (tx) => {
      const meta = await tx.get(INGESTION_STORES.meta, INGESTION_META_KEY);
      await tx.put(INGESTION_STORES.confirmedChats, chat().chat);
      for (let index = 0; index < 10_000; index += 1) {
        const messageId = `message-${String(index).padStart(5, '0')}`;
        await tx.put(INGESTION_STORES.messages, {
          message_id: messageId, chat_id: 'chat-1', tombstone: true,
          last_source_seq: 1,
          last_origin: 'signer',
        });
      }
      meta.acknowledged_source_seq = meta.last_source_seq = 1;
      meta.entity_counts = { chats: 1, messages: 10_000, coverage_evidence: 0 };
      await tx.put(INGESTION_STORES.meta, meta, INGESTION_META_KEY);
    },
  );
  const manifest = await durable.prepareSnapshot(id());
  assert.equal(manifest.record_counts.messages, 10_000);
  assert.ok(manifest.chunk_count >= 101);
  for (let index = 0; index < manifest.chunk_count; index += 1) {
    const frame = await durable.snapshotChunkFrame(index);
    assert.ok(frame.records.length <= 100);
    const envelope = {
      type: 'ingest.snapshot',
      protocol_version: '2',
      message_id: id(),
      payload: {
        connection_id: id(),
        fencing_token: 'fence',
        creator_account_id: ACCOUNT,
        agent_installation_id: id(),
        agent_stream_id: durable.identityState().agent_stream_id,
        ...frame,
      },
    };
    assert.ok(new TextEncoder().encode(JSON.stringify(envelope)).byteLength < SNAPSHOT_MAX_FRAME_BYTES);
  }
});

test('snapshot builder splits near-target records and rejects one normalized record over 384 KiB', async () => {
  const bounded = outbox();
  await bounded.initialize();
  for (let index = 0; index < 5; index += 1) {
    await bounded.enqueue(chat({
      chat_id: `large-${index}`,
      display_name: `${index}${'x'.repeat(159_999)}`,
    }), id(), 'signer');
  }
  await bounded.acknowledge(5);
  const boundedManifest = await bounded.prepareSnapshot(id());
  assert.ok(boundedManifest.chunk_count >= 3);
  for (let index = 0; index < boundedManifest.chunk_count; index += 1) {
    const frame = await bounded.snapshotChunkFrame(index);
    const encoded = new TextEncoder().encode(JSON.stringify({
      type: 'ingest.snapshot',
      protocol_version: '2',
      message_id: id(),
      payload: {
        connection_id: id(),
        fencing_token: 'fence',
        creator_account_id: ACCOUNT,
        agent_installation_id: id(),
        agent_stream_id: bounded.identityState().agent_stream_id,
        ...frame,
      },
    })).byteLength;
    assert.ok(encoded < SNAPSHOT_MAX_FRAME_BYTES);
  }

  const oversized = outbox();
  await oversized.enqueue(chat({ display_name: 'y'.repeat(393_216) }));
  await oversized.acknowledge(1);
  await assert.rejects(
    oversized.prepareSnapshot(id()),
    (error) => error?.code === 'snapshot_record_oversize',
  );
});

test('history coordinator permits signer-owned safe bootstrap/renewal and emits typed evidence', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  const calls = [];
  const signer = {
    async read(request) {
      const canonicalRequest = buildOperationRequest(request.operation, request.parameters);
      calls.push(request);
      if (request.operation === 'identity') {
        assert.equal(canonicalRequest.url.pathname, '/api2/v2/users/me');
        return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
      }
      if (request.operation === 'conversations') {
        assert.equal(canonicalRequest.url.pathname, '/api2/v2/chats');
        assert.equal(canonicalRequest.url.search, request.operation === 'message-page' ? '?limit=50&order=desc' : '?limit=50');
        return {
          operation: 'conversations',
          success: true,
          data: {
            items: [{
              id: 'chat-1',
              platform_user_id: 'fan-1',
              display_name: 'Alex',
              updated_at: '2026-07-19T08:00:00.000Z',
            }],
            continuation: null,
            boundary: 'inventory_end',
          },
        };
      }
      assert.equal(canonicalRequest.url.pathname, '/api2/v2/chats/chat-1/messages');
      assert.equal(canonicalRequest.url.search, request.operation === 'message-page' ? '?limit=50&order=desc' : '?limit=50');
      return {
        operation: 'message-page',
        success: true,
        data: {
          items: [{
            id: 'message-1',
            chat_id: 'chat-1',
            sender_platform_user_id: 'fan-1',
            text: 'Hello',
            sent_at: '2026-07-19T08:01:00.000Z',
            direction: 'inbound',
          }],
          continuation: null,
          boundary: 'history_start',
        },
      };
    },
  };
  let tick = 0;
  const coordinator = new HistoryAcquisitionCoordinator({
    outbox: durable,
    signer,
    idFactory: id,
    now: () => `2026-07-19T08:${String(tick++).padStart(2, '0')}:00Z`,
    delay: async () => {},
    configuration: () => ({
      creator_account_id: ACCOUNT,
      config_revision: 'config-1',
      history_acquisition: {
        enabled: true,
        consent_revision: 'consent-1',
        authorized_platform_creator_id: 'creator-platform-1',
        recent_window_days: 30,
        page_size: 50,
        pages_per_wake: 10,
        request_interval_ms: 0,
        retry_limit: 2,
      },
    }),
    session: () => ({
      creator_account_id: ACCOUNT,
      applied_config_revision: 'config-1',
      account_epoch: state.account_epoch,
    }),
  });
  const result = await coordinator.wake();
  assert.equal(result.status, 'progressed');
  assert.deepEqual(calls.map((call) => call.operation), [
    'identity',
    'conversations',
    'message-page',
  ]);
  assert.deepEqual(calls.map((call) => call.parameters), [
    {},
    { query: { limit: 50, cursor: null } },
    { conversationId: 'chat-1', query: { limit: 50, cursor: null } },
  ]);
  assert.ok(calls.every((call) => call.refreshMode === 'allow'));
  const changes = (await durable.entries()).map((entry) => entry.change);
  const evidence = changes
    .filter((change) => change.type === 'coverage.observed')
    .map((change) => change.evidence);
  assert.deepEqual(evidence.map((item) => item.type), [
    'generation.started',
    'inventory.member',
    'inventory.ended',
    'conversation.head_reconciled',
    'conversation.history_started',
    'generation.closed',
  ]);
  assert.ok(evidence.every((item) => !Object.hasOwn(item, 'complete')));
  assert.ok(changes.findIndex((change) => change.type === 'chat.upsert')
    < changes.findIndex((change) => change.evidence?.type === 'inventory.member'));
  assert.ok(changes.findIndex((change) => change.type === 'message.upsert')
    < changes.findIndex((change) => change.evidence?.type === 'conversation.history_started'));
});

test('history scheduling finds pending work and closes a generation beyond 10,000 jobs', async () => {
  const storage = new InMemoryIngestionStorage();
  const durable = outbox(storage);
  const state = await durable.initialize();
  const generationId = '70000000-0000-4000-8000-000000000001';
  const finalConversationId = 'chat-10000';
  await storage.runTransaction(
    'readwrite',
    [INGESTION_STORES.historyJobs],
    async (tx) => {
      for (let index = 0; index <= 10_000; index += 1) {
        const conversationId = `chat-${String(index).padStart(5, '0')}`;
        await tx.put(INGESTION_STORES.historyJobs, {
          job_id: `${generationId}:conversation:${conversationId}`,
          generation_id: generationId,
          kind: 'conversation',
          conversation_id: conversationId,
          phase: conversationId === finalConversationId ? 'history' : 'complete',
          as_of: '2026-07-19T09:00:00Z',
          cursor: null,
          boundary: conversationId === finalConversationId ? null : 'history_start',
          committed_pages: conversationId === finalConversationId ? 0 : 1,
          retry_count: 0,
          earliest_observed_at: null,
          head_reconciled: conversationId !== finalConversationId,
          account_epoch: state.account_epoch,
          lease_token: 'prior-worker-lease',
          creator_account_id: ACCOUNT,
          authorization_revision: 'consent-1',
          authorized_platform_creator_id: 'creator-platform-1',
          last_activity_at: '2026-07-18T00:00:00Z',
          recent_priority: false,
        });
      }
      await tx.put(INGESTION_STORES.historyJobs, {
        job_id: `${generationId}:inventory`,
        generation_id: generationId,
        kind: 'inventory',
        phase: 'conversations',
        as_of: '2026-07-19T09:00:00Z',
        cursor: null,
        boundary: 'inventory_end',
        committed_pages: 101,
        retry_count: 0,
        account_epoch: state.account_epoch,
        lease_token: 'prior-worker-lease',
        creator_account_id: ACCOUNT,
        authorization_revision: 'consent-1',
        authorized_platform_creator_id: 'creator-platform-1',
        recent_window_days: 30,
      });
    },
  );

  const genericPageLimits = [];
  const conversationPageLimits = [];
  const readHistoryJobsPage = durable.historyJobsPage.bind(durable);
  const readConversationJobsPage = durable.historyConversationJobsPage.bind(durable);
  durable.historyJobs = async () => {
    throw new Error('Coordinator must not use the capped historyJobs scan');
  };
  durable.historyJobsPage = async (afterJobId, limit) => {
    genericPageLimits.push(limit);
    return readHistoryJobsPage(afterJobId, limit);
  };
  durable.historyConversationJobsPage = async (requestedGenerationId, options) => {
    conversationPageLimits.push(options.limit);
    return readConversationJobsPage(requestedGenerationId, options);
  };

  const messageReads = [];
  const signer = {
    async read(request) {
      assert.equal(request.operation, 'message-page');
      messageReads.push(request.parameters.conversationId);
      return {
        operation: 'message-page',
        success: true,
        data: { items: [], continuation: null, boundary: 'history_start' },
      };
    },
  };
  const coordinator = new HistoryAcquisitionCoordinator({
    outbox: durable,
    signer,
    idFactory: id,
    now: () => '2026-07-19T09:01:00Z',
    delay: async () => {},
    configuration: () => authorizedConfiguration(true, { pages_per_wake: 2 }),
    session: () => ({
      creator_account_id: ACCOUNT,
      applied_config_revision: 'config-1',
      account_epoch: state.account_epoch,
    }),
  });

  assert.deepEqual(await coordinator.wake(), { status: 'progressed', pages: 1 });
  assert.deepEqual(messageReads, [finalConversationId]);
  assert.equal((await durable.historyJob(`${generationId}:inventory`)).phase, 'closed');
  assert.equal(
    (await durable.historyJob(`${generationId}:conversation:${finalConversationId}`)).phase,
    'complete',
  );
  assert.deepEqual(
    (await durable.entries()).map((entry) => entry.change.evidence?.type),
    [
      'conversation.head_reconciled',
      'conversation.history_started',
      'generation.closed',
    ],
  );
  assert.ok(genericPageLimits.length > 20);
  assert.ok(conversationPageLimits.length > 40);
  assert.ok([...genericPageLimits, ...conversationPageLimits]
    .every((limit) => limit === 500));
});

function authorizedConfiguration(enabled = true, overrides = {}) {
  return {
    creator_account_id: ACCOUNT,
    config_revision: 'config-1',
    history_acquisition: {
      enabled,
      consent_revision: 'consent-1',
      authorized_platform_creator_id: 'creator-platform-1',
      recent_window_days: 30,
      page_size: 50,
      pages_per_wake: 10,
      request_interval_ms: 0,
      retry_limit: 2,
      ...overrides,
    },
  };
}

test('history bootstrap failure stays visible through retry and clears only after recovery', async (t) => {
  for (const [failure, expected] of [
    ['browser_unavailable', 'history_unavailable'],
    ['account_mismatch', 'identity_required'],
    ['packaged_rule_invalid', 'software_update_required'],
    ['parameter_engine_unsupported', 'software_update_required'],
    ['parameter_publication_expired', 'history_dependency_wait'],
    ['private-error-marker', 'history_unavailable'],
  ]) await t.test(failure, async () => {
    const durable = outbox();
    const state = await durable.initialize();
    let clock = 0, attempt = 0, releaseIdentity;
    let config = authorizedConfiguration();
    const coordinator = new HistoryAcquisitionCoordinator({
      outbox: durable, idFactory: id, clock: () => clock,
      configuration: () => config,
      session: () => ({ creator_account_id: ACCOUNT, applied_config_revision: 'config-1', account_epoch: state.account_epoch }),
      signer: { async read(request) {
        if (request.operation === 'identity') {
          if (attempt++ === 0) throw Object.assign(new Error('private-message-marker'), { code: failure });
          await new Promise((resolve) => { releaseIdentity = resolve; });
          return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
        }
        return { operation: 'conversations', success: true,
          data: { items: [], continuation: null, boundary: 'inventory_end' } };
      } },
    });
    await assert.rejects(coordinator.wake());
    assert.deepEqual((await durable.historyJobs()).filter((job) => job.kind === 'inventory'), []);
    assert.equal(coordinator.historyErrorCode(), expected);
    assert.deepEqual(await coordinator.wake(), { status: 'deferred', pages: 0 });
    assert.equal(coordinator.historyErrorCode(), expected);
    config = authorizedConfiguration(true, { consent_revision: 'different-consent' });
    assert.equal(coordinator.historyErrorCode(), null, 'failure belongs to its original authorization');
    config = authorizedConfiguration();
    clock = 3_000;
    const retry = coordinator.wake();
    while (releaseIdentity === undefined) await new Promise((resolve) => setImmediate(resolve));
    assert.equal(coordinator.historyErrorCode(), expected, 'starting a retry is not recovery');
    releaseIdentity();
    await retry;
    assert.equal(coordinator.historyErrorCode(), null);
    assert.doesNotMatch(JSON.stringify(await durable.historyJobs()), /private-.*-marker/);
  });
});

test('history bootstrap health distinguishes deadlines from cancelled or stale work', async (t) => {
  for (const action of ['deadline', 'cancel', 'stop', 'consent-change', 'session-loss']) {
    await t.test(action, async () => {
      const durable = outbox();
      const state = await durable.initialize();
      let config = authorizedConfiguration();
      let session = { creator_account_id: ACCOUNT, applied_config_revision: 'config-1', account_epoch: state.account_epoch };
      let resolveIdentity, rejectIdentity, expire;
      const coordinator = new HistoryAcquisitionCoordinator({
        outbox: durable, idFactory: id,
        configuration: () => config, session: () => session,
        setTimeoutImpl(handler) { expire = handler; return 1; },
        clearTimeoutImpl() {},
        signer: { read() {
          return new Promise((resolve, reject) => { resolveIdentity = resolve; rejectIdentity = reject; });
        } },
      });
      const running = coordinator.wake();
      while (resolveIdentity === undefined) await new Promise((resolve) => setImmediate(resolve));
      assert.equal(coordinator.historyErrorCode(), null);
      if (action === 'deadline') expire();
      else if (action === 'cancel') coordinator.cancelCurrent();
      else if (action === 'stop') coordinator.stop();
      else {
        if (action === 'consent-change') config = authorizedConfiguration(true, { consent_revision: 'changed-consent' });
        else session = null;
        rejectIdentity(Object.assign(new Error('private-message-marker'), { code: 'browser_unavailable' }));
      }
      await assert.rejects(running);
      assert.equal(coordinator.historyErrorCode(), action === 'deadline' ? 'history_unavailable' : null);
      resolveIdentity({ operation: 'identity', success: true, data: { id: 'creator-platform-1' } });
      await new Promise((resolve) => setImmediate(resolve));
      config = authorizedConfiguration();
      session = { creator_account_id: ACCOUNT, applied_config_revision: 'config-1', account_epoch: state.account_epoch };
      assert.equal(coordinator.historyErrorCode(), action === 'deadline' ? 'history_unavailable' : null);
      assert.deepEqual((await durable.historyJobs()).filter((job) => job.kind === 'inventory'), []);
      assert.deepEqual(await durable.entries(), []);
    });
  }
});

test('raw signer body, signing material, and upstream cursor never enter ingestion frames', async () => {
  const cursor = 'opaque-upstream-cursor-marker';
  const rawBody = 'raw-response-body-marker';
  const signingHeader = 'private-signing-header-marker';
  const durable = outbox();
  const state = await durable.initialize();
  const signer = {
    async read(request) {
      if (request.operation === 'identity') {
        return {
          operation: 'identity',
          success: true,
          data: { id: 'creator-platform-1' },
          signing_headers: signingHeader,
        };
      }
      return {
        operation: 'conversations',
        success: true,
        data: { items: [], continuation: cursor, boundary: null },
        raw_body: rawBody,
        signing_headers: signingHeader,
      };
    },
  };
  const coordinator = new HistoryAcquisitionCoordinator({
    outbox: durable,
    signer,
    idFactory: id,
    now: () => '2026-07-19T09:00:00Z',
    delay: async () => {},
    configuration: () => authorizedConfiguration(true, { pages_per_wake: 1 }),
    session: () => ({
      creator_account_id: ACCOUNT,
      applied_config_revision: 'config-1',
      account_epoch: state.account_epoch,
    }),
  });
  await coordinator.wake();

  const jobs = JSON.stringify(await durable.historyJobs());
  assert.match(jobs, new RegExp(cursor));
  assert.doesNotMatch(jobs, new RegExp(`${rawBody}|${signingHeader}`));
  const ingestionMaterial = JSON.stringify(await durable.entries());
  assert.doesNotMatch(
    ingestionMaterial,
    new RegExp(`${cursor}|${rawBody}|${signingHeader}`),
  );
  const manifest = await durable.prepareSnapshot(id());
  const frames = [];
  for (let index = 0; index < manifest.chunk_count; index += 1) {
    frames.push(await durable.snapshotChunkFrame(index));
  }
  assert.doesNotMatch(
    JSON.stringify(frames),
    new RegExp(`${cursor}|${rawBody}|${signingHeader}`),
  );
});

test('history coordinator rejects signer complete and page_digest claims', async (t) => {
  for (const [field, value] of [['complete', true], ['page_digest', 'content-fingerprint']]) {
    await t.test(field, async () => {
      const durable = outbox();
      const state = await durable.initialize();
      const signer = {
        async read(request) {
          if (request.operation === 'identity') {
            return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
          }
          return {
            operation: 'conversations',
            success: true,
            data: {
              items: [],
              continuation: null,
              boundary: 'inventory_end',
              [field]: value,
            },
          };
        },
      };
      const coordinator = new HistoryAcquisitionCoordinator({
        outbox: durable,
        signer,
        idFactory: id,
        now: () => '2026-07-19T09:00:00Z',
        configuration: () => authorizedConfiguration(),
        session: () => ({
          creator_account_id: ACCOUNT,
          applied_config_revision: 'config-1',
          account_epoch: state.account_epoch,
        }),
      });

      await assert.rejects(
        coordinator.wake(),
        { code: 'invalid_signer_page' },
      );
      const changes = (await durable.entries()).map((entry) => entry.change);
      assert.equal(
        changes.some((change) => change.evidence?.type === 'inventory.ended'),
        false,
      );
      const inventory = (await durable.historyJobs()).find((job) => job.kind === 'inventory');
      assert.equal(inventory.retry_count, 1);
      assert.equal(inventory.cursor, null);
    });
  }
});

test('history commit rechecks consent and account epoch after the signed page returns', async (t) => {
  for (const invalidation of ['consent', 'epoch']) {
    await t.test(invalidation, async () => {
      const durable = outbox();
      const state = await durable.initialize();
      let enabled = true;
      const signer = {
        async read(request) {
          if (request.operation === 'identity') {
            return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
          }
          if (invalidation === 'consent') enabled = false;
          else await durable.invalidateAccountEpoch();
          return {
            operation: 'conversations',
            success: true,
            data: {
              items: [{
                id: 'stale-chat',
                platform_user_id: 'stale-fan',
                display_name: 'Must not commit',
                updated_at: '2026-07-19T08:00:00.000Z',
              }],
              continuation: null,
              boundary: 'inventory_end',
            },
          };
        },
      };
      const coordinator = new HistoryAcquisitionCoordinator({
        outbox: durable,
        signer,
        idFactory: id,
        now: () => '2026-07-19T09:00:00Z',
        configuration: () => authorizedConfiguration(enabled),
        session: () => ({
          creator_account_id: ACCOUNT,
          applied_config_revision: 'config-1',
          account_epoch: state.account_epoch,
        }),
      });

      await assert.rejects(coordinator.wake(), /authorization changed|account epoch|invalidated/i);
      const changes = (await durable.entries()).map((entry) => entry.change);
      assert.equal(changes.some((change) => change.chat?.chat_id === 'stale-chat'), false);
      assert.equal(
        changes.some((change) => change.evidence?.type === 'inventory.member'),
        false,
      );
    });
  }
});

test('paused policy survives reconstruction and an immediate resume fences stale delivery', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  let enabled = false, finish;
  const calls = [];
  const build = () => new HistoryAcquisitionCoordinator({
    outbox: durable, idFactory: id,
    configuration: () => authorizedConfiguration(enabled),
    session: () => ({ creator_account_id: ACCOUNT, applied_config_revision: 'config-1', account_epoch: state.account_epoch }),
    signer: {
      pause() { this.paused = true; calls.push('pause'); },
      resume() { this.paused = false; calls.push('resume'); },
      async read({ operation }) {
        assert.equal(this.paused, false);
        calls.push(operation);
        if (operation === 'identity') return { success: true, operation, data: { id: 'creator-platform-1' } };
        if (!finish) await new Promise(resolve => { finish = resolve; });
        return { success: true, operation, data: { items: [], continuation: null, boundary: 'inventory_end' } };
      },
    },
  });
  const old = build();
  await old.wake();
  old.stop();
  const coordinator = build();
  await coordinator.wake();
  await coordinator.wake();
  assert.deepEqual(calls, ['pause', 'pause', 'pause']);
  enabled = true;
  const stale = assert.rejects(coordinator.wake(), { code: 'operator_paused' });
  while (!finish) await new Promise(resolve => setImmediate(resolve));
  enabled = false;
  coordinator.syncHistoryPolicy();
  enabled = true;
  const fresh = coordinator.wake();
  finish();
  await stale;
  assert.equal((await fresh).pages, 1);
  assert.deepEqual(calls.slice(3), ['resume', 'identity', 'conversations', 'pause', 'resume', 'conversations']);
  const ended = (await durable.entries()).filter(entry => entry.change.evidence?.type === 'inventory.ended');
  assert.equal(ended.length, 1);
  assert.equal(coordinator.failureStreak, 0);
  coordinator.stop();
});

test('pause aborts the in-flight signer and a late page cannot commit or consume retry budget', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  let enabled = true;
  let pageSignal = null;
  let resolvePage;
  const signer = {
    async read(request) {
      if (request.operation === 'identity') {
        return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
      }
      pageSignal = request.signal;
      return new Promise((resolve) => { resolvePage = resolve; });
    },
  };
  const coordinator = new HistoryAcquisitionCoordinator({
    outbox: durable,
    signer,
    idFactory: id,
    now: () => '2026-07-19T09:00:00Z',
    configuration: () => authorizedConfiguration(enabled),
    session: () => ({
      creator_account_id: ACCOUNT,
      applied_config_revision: 'config-1',
      account_epoch: state.account_epoch,
    }),
  });
  const running = coordinator.wake();
  while (pageSignal === null) await new Promise((resolve) => setImmediate(resolve));
  enabled = false;
  const paused = coordinator.wake();
  assert.equal(pageSignal.aborted, true);
  resolvePage({
    operation: 'conversations',
    success: true,
    data: {
      items: [{
        id: 'late-chat',
        platform_user_id: 'late-fan',
        display_name: 'Must not commit',
        updated_at: '2026-07-19T08:00:00.000Z',
      }],
      continuation: null,
      boundary: 'inventory_end',
    },
  });

  await assert.rejects(running, (error) => error?.name === 'AbortError');
  assert.deepEqual(await paused, { status: 'disabled', pages: 0 });
  const changes = (await durable.entries()).map((entry) => entry.change);
  assert.equal(changes.some((change) => change.chat?.chat_id === 'late-chat'), false);
  const inventory = (await durable.historyJobs()).find((job) => job.kind === 'inventory');
  assert.equal(inventory.retry_count, 0);
  assert.equal(inventory.cursor, null);
});

test('the history deadline fences a late page and defers the next attempt', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  const timers = [];
  let clock = 0;
  let resolveLatePage;
  let conversationReads = 0;
  const signer = {
    async read(request) {
      if (request.operation === 'identity') {
        return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
      }
      conversationReads += 1;
      if (conversationReads === 1) {
        return new Promise((resolve) => { resolveLatePage = resolve; });
      }
      return {
        operation: 'conversations',
        success: true,
        data: { items: [], continuation: null, boundary: 'inventory_end' },
      };
    },
  };
  const coordinator = new HistoryAcquisitionCoordinator({
    outbox: durable,
    signer,
    idFactory: id,
    now: () => '2026-07-19T09:00:00Z',
    configuration: () => authorizedConfiguration(true),
    session: () => ({
      creator_account_id: ACCOUNT,
      applied_config_revision: 'config-1',
      account_epoch: state.account_epoch,
    }),
    setTimeoutImpl(handler, delay) {
      const timer = { handler, delay, cleared: false };
      timers.push(timer);
      return timer;
    },
    clearTimeoutImpl(timer) { timer.cleared = true; },
    clock: () => clock,
  });

  const abandoned = coordinator.wake();
  while (resolveLatePage === undefined) await new Promise((resolve) => setImmediate(resolve));
  assert.equal(timers[0].delay, 20_000, 'deadline must arm at the signer bound');
  timers[0].handler();
  const settlement = await Promise.race([
    abandoned.then(() => 'resolved', () => 'rejected'),
    new Promise((resolve) => setImmediate(() => resolve('pending'))),
  ]);
  assert.equal(settlement, 'rejected', 'deadline abort must settle a pending signer read');
  await assert.rejects(abandoned, (error) => error?.name === 'AbortError');
  const entriesBeforeLateCompletion = (await durable.entries()).length;

  resolveLatePage({
    operation: 'conversations',
    success: true,
    data: { items: [{ id: 'late-chat' }], continuation: null, boundary: 'inventory_end' },
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(
    (await durable.entries()).length,
    entriesBeforeLateCompletion,
    'late signer result must not re-enter the abandoned run',
  );

  assert.deepEqual(
    await coordinator.wake(),
    { status: 'deferred', pages: 0 },
    'deadline failure must back off the next wake',
  );
  clock = 3_000;
  assert.deepEqual(
    await coordinator.wake(),
    { status: 'progressed', pages: 1 },
    'deadline backoff must release at three seconds',
  );
  assert.equal(conversationReads, 2, 'released wake must make one replacement signer read');
});

test('session loss during cold history bootstrap backs off despite disabled wakes and fresh sessions', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  let time = 0, reads = 0, session = true;
  const coordinator = new HistoryAcquisitionCoordinator({ outbox: durable, idFactory: id,
    configuration: () => authorizedConfiguration(true),
    session: () => session ? { creator_account_id: ACCOUNT, applied_config_revision: 'config-1', account_epoch: state.account_epoch } : null,
    clock: () => time,
    signer: { read() { reads += 1; return new Promise(() => {}); } },
  });
  for (const delay of [3_000, 6_000, 12_000, 24_000, 48_000, 60_000]) {
    const expected = reads + 1;
    const running = coordinator.wake();
    while (reads !== expected) await new Promise((resolve) => setImmediate(resolve));
    coordinator.cancelCurrent('Agent session ended');
    await assert.rejects(running);
    session = false;
    assert.deepEqual(await coordinator.wake(), { status: 'disabled', pages: 0 });
    session = true;
    for (let wake = 0; wake < 20; wake += 1) {
      assert.deepEqual(await coordinator.wake(), { status: 'deferred', pages: 0 });
    }
    time += delay - 1;
    assert.deepEqual(await coordinator.wake(), { status: 'deferred', pages: 0 });
    assert.equal(reads, expected);
    time += 1;
  }
  coordinator.stop();
  assert.equal((await durable.entries()).length, 0);
});

test('the run deadline reaches the global timer without a coordinator receiver', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  const signer = {
    async read(request) {
      if (request.operation === 'identity') {
        return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
      }
      return {
        operation: 'conversations',
        success: true,
        data: { items: [], continuation: null, boundary: 'inventory_end' },
      };
    },
  };
  const globalTimer = globalThis.setTimeout;
  const receivers = [];
  let coordinator = null;
  globalThis.setTimeout = function recordingSetTimeout(handler, delay) {
    receivers.push(this);
    return globalTimer(handler, delay);
  };
  try {
    coordinator = new HistoryAcquisitionCoordinator({
      outbox: durable,
      signer,
      idFactory: id,
      now: () => '2026-07-19T09:00:00Z',
      delay: async () => {},
      configuration: () => authorizedConfiguration(true, { pages_per_wake: 1 }),
      session: () => ({
        creator_account_id: ACCOUNT,
        applied_config_revision: 'config-1',
        account_epoch: state.account_epoch,
      }),
    });
    await coordinator.wake();
  } finally {
    globalThis.setTimeout = globalTimer;
  }

  assert.equal(receivers.length > 0, true, 'a run must arm its deadline through the timer');
  // A browser rejects its own timer function invoked with any other receiver,
  // so a wake that arms its deadline as a coordinator method throws there and
  // never throws under this runtime.
  for (const receiver of receivers) {
    assert.notEqual(receiver, coordinator, 'the timer must not carry the coordinator');
  }
});

test('lease loss and shutdown abort signer work without recording a failed page', async (t) => {
  for (const action of ['lease-loss', 'shutdown']) {
    await t.test(action, async () => {
      const durable = outbox();
      const state = await durable.initialize();
      let pageSignal = null;
      const signer = {
        async read(request) {
          if (request.operation === 'identity') {
            return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
          }
          pageSignal = request.signal;
          return new Promise((_, reject) => {
            request.signal.addEventListener('abort', () => reject(request.signal.reason), {
              once: true,
            });
          });
        },
      };
      const coordinator = new HistoryAcquisitionCoordinator({
        outbox: durable,
        signer,
        idFactory: id,
        now: () => '2026-07-19T09:00:00Z',
        configuration: () => authorizedConfiguration(),
        session: () => ({
          creator_account_id: ACCOUNT,
          applied_config_revision: 'config-1',
          account_epoch: state.account_epoch,
        }),
      });
      const running = coordinator.wake();
      while (pageSignal === null) await new Promise((resolve) => setImmediate(resolve));
      if (action === 'shutdown') coordinator.stop();
      else coordinator.cancelCurrent('Agent lease ended');
      assert.equal(pageSignal.aborted, true);
      await assert.rejects(running, (error) => action === 'shutdown'
        ? error?.name === 'AbortError' : error === 'Agent lease ended');
      const inventory = (await durable.historyJobs()).find((job) => job.kind === 'inventory');
      assert.equal(inventory.retry_count, 0);
      assert.equal(inventory.committed_pages, 1);
    });
  }
});

test('429 retry timing is durable, bounded, body-free, and stops at retry_limit', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  let clock = Date.parse('2026-07-19T09:00:00Z');
  let pageReads = 0;
  const signer = {
    async read(request) {
      if (request.operation === 'identity') {
        return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
      }
      pageReads += 1;
      return {
        operation: 'conversations',
        success: false,
        response: { status: 429, retry_after_ms: 99_000_000 },
        raw_body: 'must-not-persist',
        data: null,
      };
    },
  };
  const coordinator = new HistoryAcquisitionCoordinator({
    outbox: durable,
    signer,
    idFactory: id,
    now: () => new Date(clock).toISOString(),
    clock: () => clock,
    delay: async () => {},
    configuration: () => authorizedConfiguration(true, { retry_limit: 1 }),
    session: () => ({
      creator_account_id: ACCOUNT,
      applied_config_revision: 'config-1',
      account_epoch: state.account_epoch,
    }),
  });

  await coordinator.wake();
  let inventory = (await durable.historyJobs()).find((job) => job.kind === 'inventory');
  assert.equal(pageReads, 1);
  assert.equal(inventory.retry_count, 1);
  assert.equal(Date.parse(inventory.next_attempt_at) - clock, 3_600_000);
  assert.doesNotMatch(JSON.stringify(inventory), /must-not-persist/);
  await coordinator.wake();
  assert.equal(pageReads, 1);

  clock += 3_600_000;
  await coordinator.wake();
  inventory = (await durable.historyJobs()).find((job) => job.kind === 'inventory');
  assert.equal(pageReads, 2);
  assert.equal(inventory.retry_count, 2);
  assert.equal(inventory.phase, 'closed');
  // The generation never froze its inventory, so it closes as blocked coverage
  // and keeps the wait the last answer asked for, which is longer than the
  // rediscovery delay. Waking inside that wait performs no signer read at all,
  // including the identity read a new generation needs.
  assert.equal(Date.parse(inventory.next_attempt_at) - clock, 3_600_000);
  assert.equal(coordinator.historyErrorCode(), 'history_unavailable');
  await coordinator.wake();
  assert.equal(pageReads, 2);
  assert.equal(
    (await durable.historyJobs()).filter((job) => job.kind === 'inventory').length,
    1,
  );
});

test('an inventory that never freezes closes as blocked coverage and rediscovers on a bounded delay', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  let clock = Date.parse('2026-07-19T09:00:00Z');
  const signer = {
    async read(request) {
      if (request.operation === 'identity') {
        return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
      }
      // The conversation the page hook already captured, at the same upstream
      // updated_at, carrying a conflicting platform identity. Every inventory page is
      // refused by the account merge, so no member is ever frozen.
      return {
        operation: 'conversations',
        success: true,
        data: {
          items: [{
            id: 'chat-1',
            platform_user_id: 'different-fan',
            display_name: 'Alexandra',
            updated_at: '2026-07-19T08:00:00Z',
          }],
          continuation: null,
          boundary: 'inventory_end',
        },
      };
    },
  };
  const coordinator = new HistoryAcquisitionCoordinator({
    outbox: durable,
    signer,
    idFactory: id,
    now: () => new Date(clock).toISOString(),
    clock: () => clock,
    delay: async () => {},
    configuration: () => authorizedConfiguration(true, { retry_limit: 1 }),
    session: () => ({
      creator_account_id: ACCOUNT,
      applied_config_revision: 'config-1',
      account_epoch: state.account_epoch,
    }),
  });
  await durable.enqueue(chat());
  const inventoryJobs = async () => (await durable.historyJobs())
    .filter((job) => job.kind === 'inventory');

  await assert.rejects(coordinator.wake(), (error) => error.code === 'identity_conflict');
  clock += 3_000;
  await coordinator.wake();

  let jobs = await inventoryJobs();
  assert.equal(jobs.length, 1);
  assert.equal(jobs[0].phase, 'closed');
  assert.equal(jobs[0].last_error_code, 'identity_conflict');
  assert.equal(jobs[0].boundary, null);
  assert.equal(Date.parse(jobs[0].next_attempt_at) - clock, 2_000);
  assert.equal(coordinator.historyErrorCode(), 'history_unavailable');

  // Before the fix a chat outside the generation restarted discovery on this
  // wake, replacing blocked coverage with a fresh discovering generation.
  await coordinator.wake();
  assert.equal((await inventoryJobs()).length, 1);
  assert.equal(coordinator.historyErrorCode(), 'history_unavailable');

  clock += 2_000;
  await assert.rejects(coordinator.wake(), (error) => error.code === 'identity_conflict');
  jobs = await inventoryJobs();
  assert.equal(jobs.length, 2, 'rediscovery resumes once the bounded delay elapses');
});

test('a list that fails on a later page closes before any chat is read and starts again after the delay', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  let clock = Date.parse('2026-07-19T09:00:00Z');
  let pageFails = true;
  const calls = [];
  const entries = [1, 2, 3].map((number) => ({
    id: `chat-${number}`, platform_user_id: `fan-${number}`, display_name: `Fan ${number}`,
    updated_at: '2026-07-19T08:00:00Z',
  }));
  const signer = {
    async read(request) {
      const ok = (data) => ({ operation: request.operation, success: true, data });
      if (request.operation === 'identity') return ok({ id: 'creator-platform-1' });
      if (request.operation === 'message-page') {
        const chatId = request.parameters.conversationId;
        calls.push(chatId);
        return ok({ items: [{ id: `message-${chatId}`, chat_id: chatId, direction: 'inbound', text: 'Hello',
          sender_platform_user_id: chatId.replace('chat', 'fan'), sent_at: '2026-07-19T08:00:00Z' }],
        continuation: null, boundary: 'history_start' });
      }
      const { cursor } = request.parameters.query;
      calls.push(cursor ?? 'first');
      if (cursor === null) return ok({ items: entries.slice(0, 2), continuation: 'second', boundary: null });
      return pageFails ? { operation: 'conversations', success: false, data: null,
        response: { status: 503, failure_code: 'upstream_unavailable' } }
        : ok({ items: entries.slice(2), continuation: null, boundary: 'inventory_end' });
    },
  };
  const coordinator = new HistoryAcquisitionCoordinator({
    outbox: durable, signer, idFactory: id, now: () => new Date(clock).toISOString(), clock: () => clock,
    delay: async () => {},
    configuration: () => authorizedConfiguration(true, { retry_limit: 3 }),
    session: () => ({ creator_account_id: ACCOUNT, applied_config_revision: 'config-1', account_epoch: state.account_epoch }),
  });
  const inventories = async () => (await durable.historyJobs()).filter((job) => job.kind === 'inventory');
  const evidence = async (generation) => (await durable.entries())
    .map((entry) => entry.change.evidence)
    .filter((item) => item?.generation_id === generation);

  for (let attempt = 1; attempt < 4; attempt += 1) {
    await assert.rejects(coordinator.wake(), { code: 'upstream_unavailable' });
    clock += 60_000;
  }
  await coordinator.wake();
  const [failed] = await inventories();
  assert.deepEqual(calls, ['first', 'second', 'second', 'second', 'second'], 'no chat is read');
  assert.equal(failed.phase, 'closed');
  assert.equal(failed.boundary, null);
  assert.equal(failed.last_error_code, 'upstream_unavailable');
  assert.deepEqual((await evidence(failed.generation_id)).map((item) => item.type),
    ['generation.started', 'inventory.member', 'inventory.member', 'generation.closed']);
  assert.equal((await durable.historyJobs()).some((job) => job.kind === 'conversation'), false,
    'the closed reading leaves no conversation job behind');

  assert.equal(Date.parse(failed.next_attempt_at) - clock, 8_000);
  clock += 7_999;
  await coordinator.wake();
  assert.equal((await inventories()).length, 1);
  pageFails = false;
  clock += 1;
  for (let wake = 0; wake < 3; wake += 1) {
    await coordinator.wake();
    clock += 60_000;
  }
  const next = (await inventories()).find((job) => job.generation_id !== failed.generation_id);
  assert.equal(next.phase, 'closed');
  assert.equal(next.boundary, 'inventory_end');
  assert.deepEqual(calls.slice(5, 7), ['first', 'second']);
  assert.deepEqual(calls.slice(7).sort(), ['chat-1', 'chat-2', 'chat-3']);
  const sent = (await evidence(next.generation_id)).map((item) => item.type);
  assert.deepEqual(sent.slice(0, 5),
    ['generation.started', 'inventory.member', 'inventory.member', 'inventory.member', 'inventory.ended']);
  assert.equal(sent.at(-1), 'generation.closed');
  assert.equal(coordinator.historyErrorCode(), null);
  coordinator.stop();
});

test('lists that fail in a row double the wait up to its maximum, across a restart, until one ends', async () => {
  const storage = new InMemoryIngestionStorage();
  let clock = Date.parse('2026-07-19T09:00:00Z');
  let consent = 'consent-1';
  let fails = true;
  let reads = 0;
  const signer = { async read({ operation }) {
    reads += 1;
    if (operation === 'identity') return { operation, success: true, data: { id: 'creator-platform-1' } };
    return fails ? { operation, success: false, data: null, response: { status: 503, failure_code: 'upstream_unavailable' } }
      : { operation, success: true, data: { items: [], continuation: null, boundary: 'inventory_end' } };
  } };
  const start = async () => {
    const durable = outbox(storage);
    const { account_epoch } = await durable.initialize();
    const coordinator = new HistoryAcquisitionCoordinator({
      outbox: durable, signer, idFactory: id, now: () => new Date(clock).toISOString(), clock: () => clock,
      delay: async () => {},
      configuration: () => authorizedConfiguration(true, { retry_limit: 0, consent_revision: consent }),
      session: () => ({ creator_account_id: ACCOUNT, applied_config_revision: 'config-1', account_epoch }),
    });
    return { durable, coordinator };
  };
  let running = await start();
  const lists = async () => (await running.durable.historyJobs()).filter((job) => job.kind === 'inventory');
  // One wake reads the identity and one refused page, then closes the list.
  const failingList = async () => {
    const known = new Set((await lists()).map((job) => job.job_id));
    const before = reads;
    await running.coordinator.wake();
    const [list, ...others] = (await lists()).filter((job) => !known.has(job.job_id));
    assert.deepEqual([list.phase, others.length, reads], ['closed', 0, before + 2]);
    const wait = Date.parse(list.next_attempt_at) - clock;
    clock += wait - 1;
    await running.coordinator.wake();
    assert.equal(reads, before + 2, 'nothing is read inside the wait');
    clock += 1;
    return wait / 1_000;
  };

  const waits = [];
  while (waits.length < 6) waits.push(await failingList());
  running.coordinator.stop();
  running = await start();
  while (waits.length < 14) waits.push(await failingList());
  assert.deepEqual(waits, [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1_024, 2_048, 3_600, 3_600]);

  fails = false;
  await running.coordinator.wake();
  assert.equal((await lists()).filter((job) => job.boundary === 'inventory_end').length, 1);
  assert.equal(running.coordinator.historyErrorCode(), null);
  clock += 86_400_000;
  const settled = reads;
  await running.coordinator.wake();
  assert.equal(reads, settled, 'a list that ended is not read again');

  // Another consent reads a new list, which starts a new row.
  fails = true;
  consent = 'consent-2';
  assert.deepEqual([await failingList(), await failingList()], [1, 2]);
  running.coordinator.stop();
});

test('closing a reading before its end removes only its own chat jobs and keeps a refused version', async () => {
  const storage = new InMemoryIngestionStorage();
  const durable = outbox(storage);
  const { account_epoch } = await durable.initialize();
  const save = (generation, kind, extra) => durable.saveHistoryJob({
    job_id: kind === 'inventory' ? `${generation}:inventory` : `${generation}:conversation:${extra.conversation_id}`,
    generation_id: generation, kind, phase: 'queued', account_epoch, lease_token: 'lease', cursor: null,
    boundary: null, committed_pages: 0, ...extra,
  });
  const [failed, other] = [id(), id()];
  await save(failed, 'inventory', { phase: 'failed' });
  for (let number = 0; number < 150; number += 1) {
    await save(failed, 'conversation', { conversation_id: `chat-${number}`,
      ...(number === 120 ? { phase: 'failed', refused_version: '1' } : {}) });
  }
  await save(other, 'conversation', { conversation_id: 'chat-0' });

  await durable.commitPage({ jobId: `${failed}:inventory`, expectedAccountEpoch: account_epoch,
    expectedLeaseToken: 'lease', evidence: [{ type: 'generation.closed', generation_id: failed }],
    boundary: null, jobPatch: { phase: 'closed' } });

  assert.deepEqual((await durable.historyJobs()).map((job) => job.job_id).sort(),
    [`${failed}:inventory`, `${other}:conversation:chat-0`].sort());
  assert.deepEqual([...storage.stores.get(INGESTION_STORES.recoveryGaps).values()],
    [{ chat_id: 'chat-120', missing_count: 0, refused_version: '1' }]);
});

test('recent_window_days prioritizes recent conversations and named arrivals join the same generation', async () => {
  const durable = outbox();
  const state = await durable.initialize();
  let inventoryReads = 0;
  const messageOrder = [];
  const conversation = (chatId, updatedAt) => ({
    id: chatId,
    platform_user_id: `fan-${chatId}`,
    display_name: chatId,
    updated_at: updatedAt,
  });
  const signer = {
    async read(request) {
      if (request.operation === 'identity') {
        return { operation: 'identity', success: true, data: { id: 'creator-platform-1' } };
      }
      if (request.operation === 'conversations') {
        inventoryReads += 1;
        return {
          operation: 'conversations',
          success: true,
          data: {
            items: [
              conversation('a-old', '2026-05-01T00:00:00Z'),
              conversation('z-recent', '2026-07-18T00:00:00Z'),
              ...(inventoryReads > 1
                ? [conversation('new-chat', '2026-07-19T00:00:00Z')]
                : []),
            ],
            continuation: null,
            boundary: 'inventory_end',
          },
        };
      }
      messageOrder.push(request.parameters.conversationId);
      return {
        operation: 'message-page',
        success: true,
        data: { items: [], continuation: null, boundary: 'history_start' },
      };
    },
  };
  const coordinator = new HistoryAcquisitionCoordinator({
    outbox: durable,
    signer,
    idFactory: id,
    now: () => '2026-07-19T09:00:00Z',
    delay: async () => {},
    configuration: () => authorizedConfiguration(),
    session: () => ({
      creator_account_id: ACCOUNT,
      applied_config_revision: 'config-1',
      account_epoch: state.account_epoch,
    }),
  });

  await coordinator.wake();
  assert.deepEqual(messageOrder.slice(0, 2), ['z-recent', 'a-old']);
  await durable.enqueue(chat({
    chat_id: 'new-chat',
    platform_user_id: 'fan-new-chat',
    display_name: 'new-chat',
    updated_at: '2026-07-19T00:00:00.000Z',
  }), id(), 'passive');
  await durable.enqueue(chat({
    chat_id: 'no-time',
    record_kind: 'placeholder',
    platform_user_id: 'fan-no-time',
    display_name: 'no-time',
    updated_at: null,
  }), id(), 'passive');
  await coordinator.wake();
  const starts = (await durable.entries())
    .filter((entry) => entry.change.evidence?.type === 'generation.started');
  assert.equal(starts.length, 1);
  assert.equal(inventoryReads, 1);
  assert.deepEqual(messageOrder, ['z-recent', 'a-old', 'new-chat', 'no-time']);
});

test('nullable conversation timestamps and message directions preserve the canonical contract', () => {
  // The platform omits the last message on some conversations, leaving no
  // conversation-scoped timestamp, and a page whose messages all come from the
  // creator carries no counterparty to derive direction from. Both arrive as
  // null. The extension derives the direction, and the timestamp stays unknown.
  const conversationPage = parseTypedResponse({
    operation: 'conversations',
    status: 200,
    contentType: 'application/json',
    body: {
      list: [{ id: 'chat-1', withUser: { id: 'fan-1', name: 'Alex' } }],
      boundary: 'inventory_end',
    },
  });
  assert.equal(conversationPage.summary.semantic_success, true);
  assert.equal(conversationPage.data.items[0].updated_at, null);

  const conversationContext = {
    observedAt: '2026-07-19T09:00:00Z',
    creatorPlatformId: 'creator-platform-1',
  };
  const observedChat = chat({ record_kind: 'placeholder', updated_at: null });
  assert.deepEqual(
    normalizeSignerConversation(conversationPage.data.items[0], conversationContext),
    observedChat,
  );

  const messagePage = parseTypedResponse({
    operation: 'message-page',
    parameters: { conversationId: 'chat-1' },
    status: 200,
    contentType: 'application/json',
    body: {
      hasMore: false,
      list: [{
        id: 'message-1',
        chatUserId: 'fan-1',
        fromUser: { id: 'creator-platform-1' },
        text: 'Hello',
        createdAt: '2026-07-19T08:01:00Z',
      }],
    },
  });
  assert.equal(messagePage.summary.semantic_success, true);
  assert.equal(messagePage.data.items[0].direction, null);
  assert.equal(messagePage.data.items[0].chat_id, 'chat-1');

  const messageContext = { ...conversationContext, conversationId: 'chat-1' };
  const observedMessage = message({
    sender_platform_user_id: 'creator-platform-1',
    sent_at: '2026-07-19T08:01:00.000Z',
    direction: 'outbound',
  });
  assert.deepEqual(
    normalizeSignerMessage(messagePage.data.items[0], messageContext),
    observedMessage,
  );
});
