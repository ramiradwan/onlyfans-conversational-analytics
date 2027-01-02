// What the extension sends for one synthetic chat list, read by the signer or observed on an open page.
import assert from 'node:assert/strict';
import { isCaptureEnvelope } from '../capture/envelopes.mts';
import { createPageIdentity } from '../capture/page-identity.mts';
import { createPageObservations } from '../capture/page-observations.mts';
import { mapPlatformObservation } from '../transport/read-only-capture-ingestion.mts';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { HistoryAcquisitionCoordinator } from '../transport/read-only-history-coordinator.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { clearedMarks } from './message-site.mjs';
import { createSignerReleaseFixture } from './signer-release-fixture.mjs';
import { traversalConfiguration, TRAVERSAL_ACCOUNT, TRAVERSAL_CREATOR, TRAVERSAL_TIME } from './signer-traversal-scenario.mjs';

const lastMessages = list => list.filter(item => item.lastMessage?.id).map(({ withUser: { id }, lastMessage }) => ({
  id: lastMessage.id, chatUserId: id, fromUser: { id }, text: 'Synthetic', createdAt: TRAVERSAL_TIME }));

export async function readBySigner(outbox, list, messages = lastMessages(list)) {
  const fixture = createSignerReleaseFixture();
  fixture.reply = request => {
    if (request.operation === 'identity') return fixture.response({ id: TRAVERSAL_CREATOR });
    if (request.operation !== 'message-page') return fixture.response({ list, hasMore: false });
    const id = new URL(request.url).pathname.split('/').at(-2);
    return fixture.response({ list: messages.filter(message => message.chatUserId === id), hasMore: false });
  };
  const configuration = traversalConfiguration({ page_size: list.length, pages_per_wake: 50 });
  const coordinator = new HistoryAcquisitionCoordinator({ outbox, signer: await fixture.createProvider(),
    configuration: () => configuration, now: () => TRAVERSAL_TIME, clock: () => Date.parse(TRAVERSAL_TIME),
    session: () => ({ creator_account_id: TRAVERSAL_ACCOUNT, applied_config_revision: 'synthetic-config-v1' }) });
  await coordinator.wake();
  assert.equal(coordinator.historyErrorCode(), null);
  assert.deepEqual(clearedMarks, []);
  coordinator.stop();
}

export async function observeOnPage(outbox, list, messages = []) {
  const posts = [];
  const identity = createPageIdentity('full', message => posts.push(message));
  const page = createPageObservations(identity);
  const respond = (path, body) => page.response(
    page.begin(new URL(path, 'https://onlyfans.com'), 'GET'), body, 200, 'application/json');
  identity.resume();
  respond('/api2/v2/users/me', { id: TRAVERSAL_CREATOR });
  respond('/api2/v2/chats', { list });
  for (const message of messages) respond(`/api2/v2/chats/${message.chatUserId}/messages`, { list: [message], hasMore: false });
  for (const { observation } of posts.filter(isCaptureEnvelope)) {
    delete observation.page_epoch;
    await outbox.enqueue(mapPlatformObservation(observation).change);
  }
}

/** The chat updates sent for a list, and the chats of the snapshot that follows them. */
export async function chatUpdates(source, list, stored = []) {
  const outbox = new DurableIngestOutbox({ storage: new InMemoryIngestionStorage(), creatorAccountId: TRAVERSAL_ACCOUNT });
  await outbox.initialize();
  for (const chat of stored) await outbox.enqueue({ type: 'chat.upsert', chat });
  await outbox.acknowledge(outbox.identityState().last_source_seq);
  await { signer: readBySigner, passive: observeOnPage }[source](outbox, list);
  const sent = (await outbox.entries()).map(item => item.change.chat).filter(Boolean);
  await outbox.acknowledge(outbox.identityState().last_source_seq);
  const { chunk_count: chunks } = await outbox.prepareSnapshot();
  const snapshot = [];
  for (let index = 0; index < chunks; index += 1) {
    snapshot.push(...(await outbox.snapshotChunkFrame(index)).records.map(record => record.chat).filter(Boolean));
  }
  return { sent, snapshot };
}
