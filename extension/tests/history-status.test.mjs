import assert from 'node:assert/strict';
import test from 'node:test';
import { CatchupCoordinator, coordinateAcquisition } from '../transport/catchup-coordinator.mts';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { HistoryAcquisitionCoordinator } from '../transport/read-only-history-coordinator.mts';
import { browserSurface } from '../runtime/browser-surface.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { closedInventory, traversalConfiguration, TRAVERSAL_ACCOUNT, TRAVERSAL_TIME } from './signer-traversal-scenario.mjs';

test('a provider pause during catch-up reaches local status once without a retry or companion failure', async () => {
  const outbox = new DurableIngestOutbox({
    storage: new InMemoryIngestionStorage(), creatorAccountId: TRAVERSAL_ACCOUNT,
  });
  await outbox.initialize();
  await closedInventory(outbox);
  const status = [];
  let reads = 0;
  let coordinated;
  const config = traversalConfiguration();
  const installationId = crypto.randomUUID();
  const shared = {
    outbox, configuration: () => config, clock: () => Date.parse(TRAVERSAL_TIME),
    session: () => ({
      creator_account_id: TRAVERSAL_ACCOUNT, applied_config_revision: config.config_revision,
      config_auth_ticket: 'synthetic', agent_installation_id: installationId,
    }),
    signer: {
      paused: false,
      pause() { this.paused = true; },
      async read() {
        reads++;
        return { success: false, response: { failure_code: 'operator_paused' } };
      },
    },
    onStateChanged() {
      status.push(coordinated.historyErrorCode());
      throw new Error('Simulated status display failure');
    },
  };
  const catchup = new CatchupCoordinator({
    ...shared,
    captureState: async () => ({
      runnable: true, observing: true, reason: 'ok', page_socket_open: true,
      tabs: { armed: 1, frozen: 0, discarded: 0 },
    }),
    rpc: async (operation, request) => operation === 'capture.state.report'
      ? { acknowledged_seq: request.report_seq }
      : {
        result: 'granted', check_id: crypto.randomUUID(), kind: 'catch_up', gap_epoch: 1,
        uncertain_since: null, granted_at: TRAVERSAL_TIME, blind: false, page_budget: 1,
        lease_expires_at: new Date(Date.parse(TRAVERSAL_TIME) + 60_000).toISOString(), resume: false,
      },
  });
  coordinated = coordinateAcquisition(new HistoryAcquisitionCoordinator(shared), catchup);
  try {
    assert.equal(coordinated.historyErrorCode(), null);
    await coordinated.wake('admission');
    await coordinated.wake('alarm');
    assert.deepEqual(status, ['operator_paused']);
    assert.equal(browserSurface({ historyErrorCode: status[0] }).history_error_code, null);
    assert.equal(reads, 1);
    const job = await outbox.historyJob('catchup:active');
    assert.equal(job.retries, 0);
    assert.equal(job.cursor, null);
  } finally {
    coordinated.stop();
  }
});
