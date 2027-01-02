import assert from 'node:assert/strict';
import test from 'node:test';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { HistoryAcquisitionCoordinator } from '../transport/read-only-history-coordinator.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { traversalConfiguration, TRAVERSAL_ACCOUNT } from './signer-traversal-scenario.mjs';
import { marked } from './unread-marks.mjs';
import { emptyCounters } from '../transport/acquisition-allowance.mts';

test('a restored checkpoint cannot grant history access or reset automatic request limits', async () => {
  const storage = new InMemoryIngestionStorage();
  const open = async () => {
    const outbox = new DurableIngestOutbox({ storage, creatorAccountId: TRAVERSAL_ACCOUNT });
    await outbox.initialize();
    return outbox;
  };
  const outbox = await open();
  await outbox.enqueue({ type: 'chat.upsert', chat: { chat_id: '123', record_kind: 'placeholder',
    platform_user_id: null, display_name: null, updated_at: null } });
  await outbox.acknowledge(1);
  let now = Date.parse('2026-09-29T23:59:00Z');
  await outbox.updateAcquisitionState(state => {
    state.days = { '2026-09-29': { automatic: 1000, requests: emptyCounters() } };
    state.rpc_not_before = now + 30_000;
    state.begin_request_id = 'stale-grant';
  });
  await outbox.reconcileCheckpoint(0, { snapshotRequired: true });
  const saved = await outbox.historyJob('catchup:control');
  assert.equal(saved.recovering, true);
  assert.equal(saved.rpc_not_before, now + 30_000);
  assert.equal(saved.begin_request_id, null);
  const manifest = await outbox.prepareSnapshot();
  await outbox.acknowledge(1, manifest.snapshot_id, { snapshot_id: manifest.snapshot_id,
    next_expected_chunk_index: manifest.chunk_count, committed: true });

  const calls = [];
  let enabled = false;
  const wake = async () => {
    const coordinator = new HistoryAcquisitionCoordinator({ outbox: await open(), clock: () => now,
      now: () => new Date(now).toISOString(), delay: async () => {},
      configuration: () => traversalConfiguration({ enabled, pages_per_wake: 1 }),
      session: () => ({ creator_account_id: TRAVERSAL_ACCOUNT, applied_config_revision: 'synthetic-config-v1' }),
      signer: { read: marked(async ({ operation }) => {
        calls.push(operation);
        if (operation === 'identity') return { success: true, operation, data: { id: '9001' } };
        const list = operation === 'conversations';
        return { success: true, operation, data: {
          items: list ? [{ id: '123', platform_user_id: '123', display_name: null, updated_at: null }] : [],
          continuation: null, boundary: list ? 'inventory_end' : 'history_start',
        } };
      }) },
    });
    try { return await coordinator.wake(); } finally { coordinator.stop(); }
  };
  assert.equal((await wake()).status, 'disabled');
  enabled = true;
  assert.equal((await wake()).status, 'deferred');
  assert.deepEqual(calls, []);
  now += 60_000;
  await wake();
  await wake();
  assert.deepEqual(calls, ['identity', 'conversations']);
  now += 60_000;
  await wake();
  assert.deepEqual(calls, ['identity', 'conversations', 'message-page']);
  await wake();
  const closed = await outbox.historyJob('catchup:control');
  assert.equal(closed.days['2026-09-30'].automatic, 3);
  assert.equal(closed.recovering, undefined);
});

test('initial history repeated wakes share a persisted minute allowance', async () => {
  const storage = new InMemoryIngestionStorage();
  let clock = Date.parse('2026-09-29T12:00:00Z');
  let pages = 0;
  const create = async () => {
    const outbox = new DurableIngestOutbox({ storage, creatorAccountId: TRAVERSAL_ACCOUNT });
    await outbox.initialize();
    return new HistoryAcquisitionCoordinator({ outbox, clock: () => clock,
      now: () => new Date(clock).toISOString(), delay: async () => {},
      configuration: () => traversalConfiguration({ pages_per_wake: 2 }),
      session: () => ({ creator_account_id: TRAVERSAL_ACCOUNT, applied_config_revision: 'synthetic-config-v1' }),
      signer: { async read({ operation }) {
        if (operation === 'identity') return { success: true, operation, data: { id: '9001' } };
        pages++;
        return { success: true, operation, data: { items: [{ id: String(100 + pages),
          platform_user_id: String(100 + pages), display_name: null, updated_at: null }],
          continuation: `cursor-${pages}`, boundary: null } };
      } },
    });
  };
  const first = await create();
  for (let wake = 0; wake < 5; wake++) await first.wake();
  assert.equal(pages, 2);
  first.stop();
  const restarted = await create();
  await restarted.wake();
  assert.equal(pages, 2);
  clock += 60_000;
  await restarted.wake();
  assert.equal(pages, 4);
});
