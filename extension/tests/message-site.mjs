// The rule of the synthetic sites for message requests, shared by Node tests and browser fixtures.
// A request without `id` opens the chat and clears its unread mark. With `id`, the page holds
// the newest messages below that ID and the mark stays.
export const NEWEST_ID = '9007199254740991';
export const cursorAt = (chat, id = NEWEST_ID) => `msg1.${chat}.${id}`;

/** The chats whose unread mark a request cleared. */
export const clearedMarks = [];

export function receiveRequest(url) {
  const chat = /^\/api2\/v2\/chats\/([^/]+)\/messages$/u.exec(url.pathname)?.[1];
  if (chat !== undefined && !url.searchParams.has('id')) clearedMarks.push(chat);
}
