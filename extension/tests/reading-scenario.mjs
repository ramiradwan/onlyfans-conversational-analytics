// Readings and message checks of a synthetic account with three chats, over the extension's own store.
import assert from 'node:assert/strict';
import { buildOperationRequest } from 'local-authenticated-read-connector/browser-signing';
import { CatchupCoordinator } from '../transport/catchup-coordinator.mts';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { HistoryAcquisitionCoordinator } from '../transport/read-only-history-coordinator.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { clearedMarks, receiveRequest } from './message-site.mjs';
import { traversalConfiguration, TRAVERSAL_ACCOUNT, TRAVERSAL_CREATOR } from './signer-traversal-scenario.mjs';

export const DAY = 86_400_000;
export const START = Date.parse('2026-09-29T12:00:00Z');
export const CHATS = ['101', '102', '103'];
// One reading needs about 40. A time limit never fires while the fake storage is busy.
const TRANSACTIONS = 200;

const conversation = (chat, clock) => ({ id: chat, platform_user_id: chat, display_name: `Fan ${chat}`,
  updated_at: new Date(clock).toISOString() });
export const messagesOf = (chat, round) => [{ id: `m${chat}`, chat_id: chat, sender_platform_user_id: chat,
  text: `Synthetic ${round}`, sent_at: new Date(START - DAY).toISOString(), direction: 'inbound' }];

export async function readingRig() {
  const storage = new InMemoryIngestionStorage();
  const run = storage.runTransaction.bind(storage);
  let allowed = Infinity;
  storage.runTransaction = (mode, stores, work) => storage.transactions.length < allowed ? run(mode, stores, work)
    : Promise.reject(new Error(`This reading has no end at ${stores.join()}`));
  const outbox = new DurableIngestOutbox({ storage, creatorAccountId: TRAVERSAL_ACCOUNT });
  await outbox.initialize();
  const r = { storage, outbox, messages: messagesOf, clock: START, round: 0, consent: 1, version: '1', listFails: false, chatsRead: [] };
  r.grant = () => ({ result: 'granted', check_id: crypto.randomUUID(), kind: 'catch_up', gap_epoch: 1, owed_chats: [],
    uncertain_since: new Date(r.clock).toISOString(), granted_at: new Date(r.clock).toISOString(), blind: false,
    page_budget: 200, lease_expires_at: new Date(r.clock + 300_000).toISOString(), resume: false });
  const signer = { async read({ operation, parameters }) {
    const ok = data => ({ operation, success: true, data });
    if (operation === 'identity') return ok({ id: TRAVERSAL_CREATOR });
    if (operation === 'message-page') {
      receiveRequest(buildOperationRequest(operation, parameters).url);
      r.chatsRead.push(parameters.conversationId);
      return ok({ items: r.messages(parameters.conversationId, r.round), continuation: null, boundary: 'history_start' });
    }
    const offset = Number(parameters.query.cursor);
    if (offset > 0 && r.listFails) {
      return { operation, success: false, data: null, response: { status: 503, failure_code: 'upstream_unavailable' } };
    }
    const more = offset + 2 < CHATS.length;
    return ok({ items: CHATS.slice(offset, offset + 2).map(chat => conversation(chat, r.clock)),
      continuation: more ? String(offset + 2) : null, boundary: more ? null : 'inventory_end' });
  } };
  const shared = {
    outbox, signer, clock: () => r.clock, delay: async () => {},
    configuration: () => traversalConfiguration({ pages_per_wake: 50, page_size: 100, retry_limit: 0,
      consent_revision: `synthetic-consent-v${r.consent}` }),
    session: () => ({ creator_account_id: TRAVERSAL_ACCOUNT, applied_config_revision: 'synthetic-config-v1',
      config_auth_ticket: 'synthetic', agent_installation_id: 'synthetic-installation' }),
  };
  r.reading = async () => {
    const coordinator = new HistoryAcquisitionCoordinator({ ...shared, extensionVersion: r.version,
      now: () => new Date(r.clock).toISOString() });
    allowed = storage.transactions.length + TRANSACTIONS;
    await coordinator.wake().catch(error => { if (!r.listFails) throw error; }).finally(() => { allowed = Infinity; });
    coordinator.stop();
    assert.deepEqual(clearedMarks, []);
  };
  r.check = async () => {
    const coordinator = new CatchupCoordinator({ ...shared, dailyCap: 1000,
      captureState: async () => ({ observing: true, reason: 'ok', runnable: true, page_socket_open: true,
        tabs: { armed: 1, frozen: 0, discarded: 0 }, drops: { expired: 0, rejected: 0 } }),
      rpc: async (operation, request) => operation === 'capture.state.report'
        ? { acknowledged_seq: request.report_seq } : r.grant() });
    await coordinator.wake();
    coordinator.stop();
    assert.equal((await outbox.historyJob('catchup:active')).phase, 'completed');
    assert.deepEqual(clearedMarks, []);
  };
  r.acknowledge = () => outbox.acknowledge(outbox.identityState().last_source_seq);
  return r;
}
