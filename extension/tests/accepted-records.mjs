// The one list of site records at the edges of what the extension accepts. What it accepts, the app stores:
// accepted-records.test.mjs shows that the records pass here, tests/test_accepted_records.py stores them there.
import { CAPTURE_LIMITS } from '../capture/limits.mts';
import { fragmentMessage } from '../transport/companion-fragments.mts';
import { DurableIngestOutbox } from '../transport/read-only-durable-outbox.mts';
import { observeOnPage, readBySigner } from './chat-list-scenario.mjs';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { TRAVERSAL_ACCOUNT, TRAVERSAL_CREATOR, TRAVERSAL_TIME } from './signer-traversal-scenario.mjs';

const [HALF, OTHER_HALF] = '\u{1f600}'.split('');
const OLDEST = '0001-01-01T00:00:00Z', YEAR_ZERO = '0001-01-01T00:00:00+02:00', NEWEST = '9999-12-31T23:59:59.999Z';

// What each record changes in an ordinary chat and its one message. `only` names a way that alone accepts it.
const RECORDS = {
  'an ordinary message': {},
  'an own message': { message: { fromUser: { id: TRAVERSAL_CREATOR } } },
  'an empty text': { message: { text: '' } },
  'the longest text on a page': { message: { text: 'x'.repeat(CAPTURE_LIMITS.textBytes) } },
  'the longest text in a reading': { only: 'signer', message: { text: 'x'.repeat(350_000) } },
  'a text that ends in half an emoji': { message: { text: `a${HALF}` } },
  'a text that starts with half an emoji': { message: { text: `${OTHER_HALF}a` } },
  'a text with a zero character': { message: { text: '\0' } },
  'the oldest message': { message: { createdAt: OLDEST } },
  'a message before 1970': { message: { createdAt: '1969-12-31T23:59:59Z' } },
  'the newest message': { message: { createdAt: NEWEST } },
  'the oldest change': { message: { changedAt: OLDEST } },
  'a change in the year 0': { message: { changedAt: YEAR_ZERO } },
  'the newest change': { message: { changedAt: NEWEST } },
  'the most media': { message: { mediaCount: 2_147_483_647 } },
  'a price': { message: { price: 9.99, isFree: false } },
  'the longest message ID': { message: { id: '8'.repeat(200) } },
  'a reply to the longest message ID': { message: { replyToMessage: { id: '9'.repeat(200) } } },
  'the longest chat ID': { only: 'page', id: '0'.repeat(197), message: null },
  'a chat ID that ends in half an emoji': { only: 'page', id: HALF, message: null },
  'a chat ID that ends in a zero character': { only: 'page', id: '\0', message: null },
  'no name': { person: { name: undefined } },
  'an empty name': { person: { name: '' } },
  'a name that is a number': { person: { name: 5 } },
  'a name that ends in half an emoji': { person: { name: `a${HALF}` } },
  'a name with a zero character': { person: { name: '\0' } },
  'the longest name': { person: { name: 'x'.repeat(CAPTURE_LIMITS.displayNameBytes) } },
  'no last message': { last: null },
  'a last message without a time': { last: { createdAt: undefined } },
  'the oldest last message': { last: { createdAt: OLDEST } },
  'a last message in the year 0': { last: { createdAt: YEAR_ZERO } },
  'the newest last message': { last: { createdAt: NEWEST } },
};

const SITE = Object.entries(RECORDS).map(([name, { only, id: end = '', message, person, last }], index) => {
  const id = `${101 + index}${end}`;
  const sent = { id: `${id}1`, chatUserId: id, fromUser: { id }, text: 'Synthetic', createdAt: TRAVERSAL_TIME, ...message };
  return { name, only, id, message: message === null ? null : sent, chat: { withUser: { id, name: 'Synthetic', ...person },
    lastMessage: last === null ? null : { id: sent.id, createdAt: TRAVERSAL_TIME, ...last } } };
});
export const acceptedBy = way => SITE.filter(({ only }) => only === undefined || only === way);

/** What the extension sends for the whole list, read by the signer or observed on an open page. */
export async function sendRecords(way) {
  const outbox = new DurableIngestOutbox({ storage: new InMemoryIngestionStorage(), creatorAccountId: TRAVERSAL_ACCOUNT });
  const frames = [];
  const sendSnapshot = async () => {
    const { chunk_count: chunks } = await outbox.prepareSnapshot();
    frames.push(['ingest.snapshot', await outbox.snapshotBeginFrame()]);
    for (let index = 0; index < chunks; index += 1) frames.push(['ingest.snapshot', await outbox.snapshotChunkFrame(index)]);
    frames.push(['ingest.snapshot', await outbox.snapshotCommitFrame()]);
    const { through_seq: through, snapshot_id: id } = await outbox.currentSnapshotManifest();
    await outbox.acknowledge(through, id, { snapshot_id: id, next_expected_chunk_index: chunks, committed: true });
  };
  await outbox.initialize();
  await sendSnapshot();
  const records = acceptedBy(way);
  await { page: observeOnPage, signer: readBySigner }[way](outbox, records.map(({ chat }) => chat),
    records.map(({ message }) => message).filter(Boolean));
  const events = (await outbox.entries()).map(({ expires_at: _, ...event }) => event);
  frames.push(...events.map(event => ['ingest.delta', event]));
  await outbox.acknowledge(outbox.identityState().last_source_seq);
  // A repair sends the saved chats once more.
  await sendSnapshot();
  return { frames, changes: events.map(({ change }) => change) };
}

/** The records of the encrypted channel that carry one frame. */
export const channelRecords = ([type, payload], identity) => fragmentMessage({ type, protocol_version: '2',
  message_id: crypto.randomUUID(), payload: { ...identity, ...payload } }).map(record => new TextDecoder().decode(record));
