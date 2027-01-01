// The extension lets every record of the shared list through. The app's test stores what it sends.
import assert from 'node:assert/strict';
import test from 'node:test';
import { acceptedBy, sendRecords } from './accepted-records.mjs';

for (const way of ['page', 'signer']) test(`the ${way} sends every record at the edges of what the extension accepts`, async () => {
  const { changes } = await sendRecords(way);
  for (const { name, id, message } of acceptedBy(way)) {
    assert.ok(changes.some(({ chat }) => chat?.chat_id === id), `${name}: the chat is missing`);
    if (message) assert.equal(changes.find(change => change.message?.chat_id === id)?.message.text, message.text, name);
  }
});
