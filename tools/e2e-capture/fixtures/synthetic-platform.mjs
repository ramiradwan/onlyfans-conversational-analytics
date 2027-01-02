import { cursorAt } from '../../../extension/tests/message-site.mjs';

const PLATFORM_ORIGIN = 'https://onlyfans.com';
const PLATFORM_SOCKET = 'wss://ws2.onlyfans.com/ws3/17';
const BRAIN_ORIGIN = 'http://bridge.localhost:17871';

export const SYNTHETIC = Object.freeze({
  creatorId: 'dev-creator-account',
  chatId: 'fixture-peer-primary',
  displayName: 'Synthetic Primary Fan',
  historyMessageIds: Object.freeze([
    'fixture-message-history-1',
    'fixture-message-history-2',
    'fixture-message-history-3',
  ]),
  historyTexts: Object.freeze([
    'Synthetic history message one',
    'Synthetic history message two',
    'Synthetic history message three',
  ]),
  messageOnlyPeerId: 'fixture-peer-message-only',
  messageOnlyMessageId: 'fixture-message-peer-only',
  messageOnlyText: 'Synthetic message-only peer observation',
  offlinePeerId: 'fixture-peer-offline',
  offlineMessageId: 'fixture-message-offline',
  offlineText: 'Synthetic offline peer observation',
  ownEchoMessageId: 'fixture-own-echo',
  ownEchoText: 'Synthetic own reply',
});

const SYNTHETIC_PAGE = `<!doctype html>
<html lang="en">
  <head><meta charset="utf-8"><title>OFCA synthetic platform</title></head>
  <body>
    <main><h1>OFCA synthetic platform</h1></main>
    <script>
      (() => {
        globalThis.fixtureDocumentToken = crypto.randomUUID();
        globalThis.fixtureSocketFrames = 0;
        const allowedReads = new Set([
          '/api2/v2/users/me',
          '/api2/v2/chats',
          '/api2/v2/chats/${SYNTHETIC.chatId}/messages',
        ]);
        globalThis.fixtureRead = async (path) => {
          if (!allowedReads.has(path)) throw new Error('Fixture read is not allow-listed');
          const response = await fetch(path, {
            method: 'GET',
            credentials: 'include',
            cache: 'no-store',
          });
          if (!response.ok) throw new Error('Synthetic read failed');
          await response.arrayBuffer();
          return response.status;
        };
        globalThis.fixtureOpenSocket = () => new Promise((resolve, reject) => {
          if (globalThis.fixtureSocket?.readyState === WebSocket.OPEN) {
            resolve(true);
            return;
          }
          const socket = new WebSocket('${PLATFORM_SOCKET}');
          globalThis.fixtureSocket = socket;
          socket.addEventListener('message', () => { globalThis.fixtureSocketFrames += 1; });
          socket.addEventListener('open', () => resolve(true), { once: true });
          socket.addEventListener('error', () => reject(new Error('Synthetic socket failed')), {
            once: true,
          });
        });
      })();
    </script>
  </body>
</html>`;

function jsonResponse(route, document) {
  return route.fulfill({
    status: 200,
    contentType: 'application/json; charset=utf-8',
    headers: { 'cache-control': 'no-store' },
    body: JSON.stringify(document),
  });
}

function safeRequestShape(request) {
  const url = new URL(request.url());
  return { method: request.method(), origin: url.origin, pathname: url.pathname };
}

export class SyntheticPlatform {
  constructor({ activityDay = new Date(Date.now() - 86_400_000).toISOString().slice(0, 10) } = {}) {
    this.activityDay = activityDay;
    this.httpReads = [];
    this.mutationAttempts = [];
    this.unexpectedRequests = [];
    this.openSockets = new Set();
    this.websocketFramesSent = 0;
    this.requestCounts = { history_list: 0, history_messages: 0, catchup_list: 0,
      catchup_messages: 0, canary_list: 0, identity: 0 };
    this.catchupChats = new Map();
    // A message request without a position clears the unread mark of its chat.
    this.clearedMarks = [];
  }

  seedCatchup(chatId, messageId, sentAt) {
    const items = this.catchupChats.get(chatId) ?? [];
    items.unshift({ id: messageId, chat_id: chatId, sender_platform_user_id: chatId,
      text: 'Synthetic catch-up message', sent_at: sentAt, direction: 'inbound' });
    this.catchupChats.set(chatId, items);
  }

  readCatchupPage(request, category) {
    if (!Object.hasOwn(this.requestCounts, category)) throw new Error('Unknown synthetic request class');
    this.requestCounts[category]++;
    if (request.operation === 'identity') return { success: true, operation: 'identity', data: { id: SYNTHETIC.creatorId } };
    const inventory = request.operation === 'conversations';
    if (!inventory && request.operation !== 'message-page') throw new Error('Unexpected synthetic operation');
    const chat = request.parameters?.conversationId;
    const items = inventory ? [...this.catchupChats].map(([id, messages]) => ({ id, platform_user_id: id,
      display_name: null, updated_at: messages[0].sent_at })) : this.catchupChats.get(chat);
    const cursor = request.parameters?.query?.cursor ?? null;
    if (!inventory && cursor === null) this.clearedMarks.push(chat);
    if (!items || cursor !== (inventory ? null : cursorAt(chat))) throw new Error('Unexpected synthetic continuation');
    return { success: true, operation: request.operation, data: { items: structuredClone(items),
      continuation: null, boundary: inventory ? 'inventory_end' : 'history_start' } };
  }

  async install(context) {
    const extensionHosts = new Set(context.serviceWorkers().map((worker) => new URL(worker.url()))
      .filter((url) => url.protocol === 'chrome-extension:').map((url) => url.hostname));
    await context.routeWebSocket(`${PLATFORM_SOCKET}**`, (socket) => {
      this.openSockets.add(socket);
      socket.onClose(() => this.openSockets.delete(socket));
      socket.onMessage(() => {
        // Client-to-platform messages are intentionally ignored. The fixture never mutates state.
      });
    });

    await context.route('**/*', async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.origin === BRAIN_ORIGIN
        || (url.protocol === 'chrome-extension:' && extensionHosts.has(url.hostname))) {
        await route.continue();
        return;
      }
      if (url.origin !== PLATFORM_ORIGIN) {
        this.unexpectedRequests.push(safeRequestShape(request));
        await route.abort('blockedbyclient');
        return;
      }
      if (request.method() !== 'GET') {
        this.mutationAttempts.push(safeRequestShape(request));
        await route.abort('blockedbyclient');
        return;
      }

      this.httpReads.push(url.pathname);
      if (url.pathname === '/' || url.pathname === '/my/chats') {
        await route.fulfill({
          status: 200,
          contentType: 'text/html; charset=utf-8',
          headers: { 'cache-control': 'no-store' },
          body: SYNTHETIC_PAGE,
        });
        return;
      }
      if (url.pathname === '/favicon.ico') {
        await route.fulfill({ status: 204, body: '' });
        return;
      }
      if (url.pathname === '/api2/v2/users/me') {
        await jsonResponse(route, { id: SYNTHETIC.creatorId });
        return;
      }
      if (url.pathname === '/api2/v2/chats') {
        await jsonResponse(route, {
          list: [
            {
              withUser: { id: SYNTHETIC.chatId, name: SYNTHETIC.displayName },
              lastMessage: { createdAt: `${this.activityDay}T08:02:00Z` },
            },
          ],
        });
        return;
      }
      if (url.pathname === `/api2/v2/chats/${SYNTHETIC.chatId}/messages`) {
        await jsonResponse(route, {
          response: {
            result: {
              items: [
                {
                  id: SYNTHETIC.historyMessageIds[0],
                  text: SYNTHETIC.historyTexts[0],
                  createdAt: `${this.activityDay}T08:00:00Z`,
                  fromUser: { id: SYNTHETIC.chatId, isMe: false },
                  chatUserId: SYNTHETIC.chatId,
                },
                {
                  messageId: SYNTHETIC.historyMessageIds[1],
                  body: SYNTHETIC.historyTexts[1],
                  postedAt: `${this.activityDay}T08:01:00Z`,
                  senderId: SYNTHETIC.creatorId,
                  isOutgoing: true,
                  chatUserId: SYNTHETIC.chatId,
                },
                {
                  message_id: SYNTHETIC.historyMessageIds[2],
                  text: SYNTHETIC.historyTexts[2],
                  sent_at: `${this.activityDay}T08:02:00Z`,
                  sender: { id: SYNTHETIC.chatId },
                  direction: 'inbound',
                  chatUserId: SYNTHETIC.chatId,
                },
              ],
            },
          },
        });
        return;
      }

      this.unexpectedRequests.push(safeRequestShape(request));
      await route.abort('blockedbyclient');
    });
  }

  sendInitialMessageOnlyPeer() {
    this.#sendFrame({
      api2_chat_message: {
        id: SYNTHETIC.messageOnlyMessageId,
        text: SYNTHETIC.messageOnlyText,
        createdAt: `${this.activityDay}T08:03:00Z`,
        fromUser: { id: SYNTHETIC.messageOnlyPeerId, isMe: false },
        chatUserId: SYNTHETIC.messageOnlyPeerId,
      },
    });
  }

  sendOwnMessageEcho() {
    this.#sendFrame({
      api2_chat_message: {
        id: SYNTHETIC.ownEchoMessageId,
        text: SYNTHETIC.ownEchoText,
        createdAt: `${this.activityDay}T08:07:00Z`,
        toUser: { id: SYNTHETIC.chatId },
        responseType: 'message',
        giphyId: null, lockedText: false, isFree: true, price: 0, isMediaReady: true,
        mediaCount: 0, media: [], previews: [], isTip: false, isReportedByMe: false,
        isCouplePeopleMedia: false, queueId: null,
      },
    });
  }

  sendPauseProbe(id) {
    this.#sendFrame({ new_message: {
      id, text: 'Synthetic pause probe', createdAt: `${this.activityDay}T08:06:00Z`,
      fromUser: { id: SYNTHETIC.chatId }, chatUserId: SYNTHETIC.chatId,
    } });
  }

  sendOfflineMessageOnlyPeer() {
    this.#sendFrame({
      new_message: {
        id: SYNTHETIC.offlineMessageId,
        text: SYNTHETIC.offlineText,
        createdAt: `${this.activityDay}T08:04:00Z`,
        fromUser: { id: SYNTHETIC.offlinePeerId, isMe: false },
        chatUserId: SYNTHETIC.offlinePeerId,
      },
    });
  }

  sendSearchRows() {
    for (let index = 0; index < 60; index++) {
      const id = String(73000 + index);
      this.#sendFrame({ new_message: {
        id: 'fixture-search-' + index, text: index === 59 ? '<b>Café</b> 東京' : 'Nearby',
        createdAt: this.activityDay + (index === 59 ? 'T07:01:00Z' : 'T08:07:00Z'),
        fromUser: { id, isMe: false }, chatUserId: id,
      } });
    }
  }

  sendReplayBurst(count = 20) {
    for (let index = 0; index < count; index += 1) {
      this.#sendFrame({
        new_message: {
          id: `fixture-replay-burst-${index}`,
          text: `Synthetic backlog message ${index}`,
          createdAt: `${this.activityDay}T08:05:00Z`,
          fromUser: { id: SYNTHETIC.offlinePeerId, isMe: false },
          chatUserId: SYNTHETIC.offlinePeerId,
        },
      });
    }
  }

  #sendFrame(document) {
    if (this.openSockets.size === 0) {
      throw new Error('Synthetic platform WebSocket is not open.');
    }
    const frame = JSON.stringify(document);
    for (const socket of this.openSockets) socket.send(frame);
    this.websocketFramesSent += 1;
  }

  assertFailClosed() {
    if (this.clearedMarks.length > 0) {
      throw new Error(`Message requests cleared unread marks: ${JSON.stringify(this.clearedMarks)}`);
    }
    if (this.mutationAttempts.length > 0) {
      throw new Error(`Synthetic platform observed mutation attempts: ${JSON.stringify(this.mutationAttempts)}`);
    }
    if (this.unexpectedRequests.length > 0) {
      throw new Error(`Browser attempted non-fixture network access: ${JSON.stringify(this.unexpectedRequests)}`);
    }
  }
}
