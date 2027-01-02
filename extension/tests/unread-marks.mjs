// Importing this file ends a suite with every unread mark as it was.
import assert from 'node:assert/strict';
import { after } from 'node:test';
import { buildOperationRequest } from 'local-authenticated-read-connector/browser-signing';
import { clearedMarks, receiveRequest } from './message-site.mjs';

after(() => assert.deepEqual(clearedMarks, [], 'message requests without `id` cleared the marks of these chats'));

/** A synthetic signer read whose requests reach the site at the address the connector builds. */
export const marked = read => request => {
  if (request.operation === 'message-page') receiveRequest(buildOperationRequest('message-page', request.parameters).url);
  return read(request);
};
