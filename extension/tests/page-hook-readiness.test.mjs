import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { buildOperationRequest, encodeMessageContinuation, parseTypedResponse } from 'local-authenticated-read-connector/browser-signing';
import { CAPTURE_LIMITS } from '../capture/delivery-queue.mts';
import { readBoundedJson } from '../capture/bounded-json.mts';
import { isCaptureObservation, PAGE_CONTROL_VERSION } from '../capture/envelopes.mts';
import { createPageIdentity } from '../capture/page-identity.mts';
import { messagePageCursor } from '../transport/history-page.mts';
import { normalizeSignerMessage } from '../transport/read-only-signer-normalization.mts';
import { mapPlatformObservation } from '../transport/read-only-capture-ingestion.mts';
import { DeliveryCaptureIngestionService } from '../transport/read-only-delivery-capture-ingestion.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { identityNavigation } from '../test-fixtures/identity-navigation.mjs';
import { payload } from '../test-fixtures/browser-task.mjs';
import { assertCaptureContext } from '../runtime/capture-context.mts';
import { DocumentObserverCoordinator } from '../runtime/document-observer.mts';
import { statusLabel } from '../ui/presentation.mts';
import { browserSurface } from '../runtime/browser-surface.mts';

const bundle = (await build({ entryPoints: [fileURLToPath(new URL('../page-hook.mts', import.meta.url))],
  bundle: true, format: 'iife', platform: 'browser', target: ['chrome138'], write: false,
})).outputFiles[0].text;
const flush = () => new Promise((resolve) => setImmediate(resolve));
const chat = { id: 'chat-a', withUser: { id: 'fan-a', name: 'Synthetic' }, updatedAt: '2030-01-01T00:00:00Z' };
const message = { id: 'message-a', text: 'Synthetic', fromUser: { id: 'fan-a' },
  chatUserId: 'fan-a', chat_id: 'chat-a', createdAt: '2030-01-01T00:00:00Z' };
function harness(mode = 'full', confirmed = true, prerendering = false, previous) {
  const posts = [];
  const listeners = new Map();
  let next = () => Promise.resolve(new Response('{}'));
  class Socket {
    constructor() { this.listeners = new Map(); this.readyState = 0; }
    addEventListener(name, listener) { this.listeners.set(name, listener); }
    removeEventListener(name) { this.listeners.delete(name); }
    emit(frame) { this.listeners.get('message')?.({ data: JSON.stringify(frame) }); }
    open() { this.readyState = 1; this.listeners.get('open')?.({}); }
    close() { this.readyState = 3; this.listeners.get('close')?.({}); }
  }
  class Xhr {
    constructor() { this.listeners = new Map(); this.status = 200; }
    open() {}
    send() {}
    addEventListener(name, callback) { this.listeners.set(name, callback); }
    complete(body, status = 200) {
      this.status = status; this.responseText = JSON.stringify(body);
      const callback = this.listeners.get('loadend');
      this.listeners.delete('loadend'); callback?.();
    }
  }
  const documentListeners = new Map();
  const document = { prerendering, addEventListener(name, fn) { documentListeners.set(name, fn); },
    removeEventListener(name) { documentListeners.delete(name); } };
  let requests = 0;
  const window = { document, location: { origin: 'https://onlyfans.com', href: 'https://onlyfans.com/my/chats' },
    WebSocket: Socket, fetch: (...args) => { requests++; return next(...args); },
    postMessage: (value) => posts.push(structuredClone(value)),
    addEventListener(name, listener) { listeners.set(name, listener); },
    removeEventListener(name) { listeners.delete(name); },
    history: Object.fromEntries(['pushState', 'replaceState'].map(name => [name,
      (_state, _title, path) => { window.location.href = new URL(path, window.location.href).href; }])),
  };
  const context = vm.createContext({ window, XMLHttpRequest: Xhr, URL, crypto,
    TextEncoder, TextDecoder, AbortController, setTimeout, clearTimeout, console,
    __OFCA_CAPTURE_MODE__: mode, __OFCA_PAGE_HOOK_CONTROLLER__: previous,
  });
  vm.runInContext(bundle, context);
  posts.length = 0;
  if (confirmed) listeners.get('message')?.({ source: window, origin: window.location.origin,
    data: { type: 'ofca.capture.control', version: PAGE_CONTROL_VERSION, action: 'resume' } });
  async function respond(path, body, status = 200) {
    next = () => Promise.resolve(new Response(JSON.stringify(body), { status }));
    await window.fetch(path); await flush();
  }
  return { window, posts, respond, Xhr, setFetch: (impl) => { next = impl; },
    event(name, value = {}) { listeners.get(name)?.(value); },
    activate() { document.prerendering = false; documentListeners.get('prerenderingchange')?.(); },
    requests: () => requests,
    reinstall(nextMode = mode) { context.__OFCA_CAPTURE_MODE__ = nextMode; vm.runInContext(bundle, context); },
    control(action) { listeners.get('message')?.({ source: window, origin: window.location.origin,
      data: { type: 'ofca.capture.control', version: PAGE_CONTROL_VERSION, action } }); },
    rawControl(data) { listeners.get('message')?.({ source: window, origin: window.location.origin, data }); },
    captures: () => posts.filter((post) => post.observation?.record),
  };
}

test('current identity response carries bounded display labels and never reuses them for another account', async () => {
  const h = harness('identity');
  await h.respond('/api2/v2/users/me', { id: 'creator-one', name: '  Synthetic Creator  ', username: 'synthetic_handle' });
  const latest = () => h.posts.filter(post => post.type === 'ofca.provisioning.identity.update').at(-1).authenticated_profile;
  assert.deepEqual(latest(), { creator_account_id: 'creator-one', display_name: 'Synthetic Creator', username: 'synthetic_handle' });
  h.control('refresh_identity');
  assert.equal(latest().display_name, 'Synthetic Creator');
  await h.respond('/api2/v2/init', { user: { id: 'creator-two', name: 'bad\nlabel', username: 'x'.repeat(129) } });
  assert.deepEqual(latest(), { creator_account_id: 'creator-two' });
  await h.respond('/api2/v2/users/me', { id: 'creator-three', name: '\u202eevil', username: ' next_handle ' });
  assert.deepEqual(latest(), { creator_account_id: 'creator-three', username: 'next_handle' });
});

const accountPath = '/api2/v2/users/me';
const profile = { id: 'creator-a', name: 'Synthetic', username: 'synthetic_a' };
const profiles = h => h.posts.filter(post => post.authenticated_profile).map(post => post.authenticated_profile);

test('changing capture mode keeps the account number and requires a fresh profile for labels', async () => {
  for (const [before, after] of [['preview', 'identity'], ['preview', 'full'], ['identity', 'full']]) {
    const h = harness(before);
    await h.respond(accountPath, profile);
    h.posts.length = 0;
    h.reinstall(after);
    h.control('resume');
    h.control('refresh_identity');
    assert.deepEqual(profiles(h), [{ creator_account_id: profile.id }]);
    await h.respond('/api2/v2/init', { user: profile });
    assert.deepEqual(profiles(h).at(-1), {
      creator_account_id: profile.id, display_name: profile.name, username: profile.username,
    });
    assert.equal(h.requests(), 2);
  }
});

test('a pause clears labels even if a profile request crosses pause or starts while paused', async () => {
  for (const start of ['before', 'during']) {
    const h = harness();
    await h.respond(accountPath, profile);
    h.posts.length = 0;
    if (start === 'during') h.control('pause');
    let release;
    h.setFetch(() => new Promise(resolve => { release = resolve; }));
    const pending = h.window.fetch(accountPath);
    if (start === 'before') h.control('pause');
    h.control('resume');
    h.control('refresh_identity');
    release(new Response(JSON.stringify({ ...profile, id: 'creator-b' })));
    await pending;
    await flush();
    assert.deepEqual(profiles(h), [{ creator_account_id: profile.id }, { creator_account_id: 'creator-b' }]);
    h.control('reset_identity');
    h.control('resume');
    h.control('refresh_identity');
    assert.equal(profiles(h).length, 2);
  }
});

test('skip superseded account responses before copying fetch or reading XHR', async () => {
  const h = harness();
  let clones = 0, reads = 0, release;
  const response = new Response('{}');
  response.clone = () => { clones++; return new Response('{}'); };
  h.setFetch(() => new Promise(resolve => { release = resolve; }));
  const pending = h.window.fetch(accountPath);
  const xhr = new h.Xhr();
  Object.defineProperty(xhr, 'responseText', { get() { reads++; return '{}'; }, set() {} });
  xhr.open('GET', '/api2/v2/init');
  xhr.send();
  await h.respond(accountPath, profile);
  release(response);
  xhr.complete({});
  assert.equal(await pending, response);
  await flush();
  assert.deepEqual({ clones, reads }, { clones: 0, reads: 0 });
  assert.equal(profiles(h).at(-1).display_name, profile.name);
});

const ownEcho = Object.freeze({
  id: 'message-own-1', text: 'Synthetic own reply', createdAt: '2030-01-01T00:00:30Z',
  toUser: { id: 'fan-a' }, responseType: 'message',
  giphyId: null, lockedText: false, isFree: true, price: 0, isMediaReady: true,
  mediaCount: 0, media: [], previews: [], isTip: false, isReportedByMe: false,
  isCouplePeopleMedia: false, queueId: null,
});

test('senderless own socket echo becomes one outbound canonical record', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  socket.emit({ api2_chat_message: ownEcho });
  assert.equal(h.captures().length, 1);
  assert.deepEqual(h.captures()[0].observation.record, {
    message_id: 'message-own-1', chat_id: 'fan-a', sender_platform_user_id: 'creator-a',
    text: 'Synthetic own reply', sent_at: '2030-01-01T00:00:30.000Z', direction: 'outbound',
  });
});

test('own echo requires a distinct recipient and verified socket creator', async () => {
  const h = harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  socket.emit({ api2_chat_message: ownEcho });
  assert.equal(h.captures().length, 0);
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  socket.emit({ api2_chat_message: { ...ownEcho, toUser: undefined } });
  socket.emit({ api2_chat_message: { ...ownEcho, toUser: { id: 'creator-a' } } });
  socket.emit({ api2_chat_message: { ...ownEcho, fromUser: null } });
  socket.emit({ api2_chat_message: { ...ownEcho, author: { id: 'creator-a' } } });
  assert.equal(h.captures().length, 0);
  const preview = harness('preview');
  await preview.respond('/api2/v2/users/me', { id: 'creator-a' });
  new preview.window.WebSocket('wss://ws2.onlyfans.com/ws').emit({ api2_chat_message: ownEcho });
  assert.equal(preview.captures().length, 0);
});

test('own echo, page HTTP, and history yield identical canonical message fields', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  new h.window.WebSocket('wss://ws2.onlyfans.com/ws').emit({ api2_chat_message: ownEcho });
  const echo = h.captures()[0].observation.record;
  const httpRaw = { ...ownEcho,
    fromUser: { id: 'creator-a' }, chatUserId: 'fan-a',
  };
  await h.respond('/api2/v2/chats/fan-a/messages', { list: [httpRaw] });
  const { observation: evidence, ...http } = h.captures()[1].observation.record;
  assert.deepEqual(evidence, { v: 1, sources: ['passive-message'], basis: 'participant',
    media_count: 0, is_from_queue: 'absent', changed_at: 'absent', reply: ['absent'] });
  const page = parseTypedResponse({ operation: 'message-page',
    parameters: { conversationId: 'fan-a' }, status: 200, contentType: 'application/json',
    body: { list: [httpRaw], hasMore: false },
  });
  assert.equal(page.summary.semantic_success, true);
  const history = normalizeSignerMessage(page.data.items[0], {
    creatorPlatformId: 'creator-a', conversationId: 'fan-a', observedAt: '2030-01-01T00:01:00Z',
  }).message;
  assert.deepEqual(echo, http);
  assert.deepEqual(echo, history);
  const { page_epoch: _epoch, ...observation } = h.captures()[0].observation;
  assert.deepEqual(mapPlatformObservation(observation).change.message, history);
});

test('a partial or cursor page cannot select the first of two conflicting targets', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const row = { ...message, replyToMessage: { id: 'original' }, isFromQueue: false };
  const other = { ...row, replyToMessage: { id: 'other' }, isFromQueue: true };
  h.setFetch(async () => Response.json({ list: [row], messages: [other], hasMore: true }));
  await h.window.fetch('/api2/v2/chats/chat-a/messages?id=oldest&order=desc&limit=2');
  await flush();
  assert.equal(h.captures().length, 1);
  const { observation } = h.captures()[0].observation.record;
  assert.deepEqual(observation.reply, ['conflict']);
  assert.equal(observation.is_from_queue, 'conflict');
  await h.respond('/api2/v2/chats/chat-a/messages', { list: [row], messages: [{ ...other, id: 'mismatch' }] });
  assert.equal(h.captures().length, 1);
});

test('bounded GET and socket capture preserve the same reference without quoting the target', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const row = { ...message, responseType: 'message', isFromQueue: false, mediaCount: 0,
    changedAt: '2029-12-31T19:00:00-05:00',
    replyToMessage: { id: 'parent', text: 'synthetic-omitted', isCanceled: true } };
  h.setFetch(async () => Response.json({ list: [row], hasMore: false }));
  await h.window.fetch('/api2/v2/chats/chat-a/messages?order=desc&limit=2');
  await flush();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  socket.emit({ type: 'new_message', data: row });
  const xhr = new h.Xhr();
  xhr.getResponseHeader = () => 'application/json';
  xhr.open('get', '/api2/v2/chats/chat-a/messages?limit=2&order=desc');
  xhr.send();
  xhr.complete({ list: [row], hasMore: false });
  assert.equal(h.requests(), 2);
  assert.equal(h.captures().length, 3);
  for (const [index, capture] of h.captures().entries()) {
    const source = index === 1 ? 'passive-message' : 'passive-history';
    const { observation } = capture;
    assert.ok(isCaptureObservation(observation));
    assert.equal(observation.source_path, index === 1 ? '/ws' : '/api2/v2/chats/chat-a/messages');
    assert.equal(Object.hasOwn(observation.record, 'event_kind'), false);
    assert.deepEqual(observation.record.observation, { v: 1, sources: [source], basis: 'participant',
      is_from_queue: false, media_count: 0, changed_at: '2030-01-01T00:00:00.000Z', reply: ['ref', 'parent'] });
    assert.equal(JSON.stringify(capture).includes('synthetic-omitted'), false);
    const { page_epoch, ...input } = observation;
    assert.deepEqual(mapPlatformObservation(input).change.message, observation.record);
  }
});

test('a rejected GET page cannot be salvaged as individual messages or attributed to a different peer', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const other = { ...message, fromUser: { id: 'other' } };
  const path = '/api2/v2/chats/chat-a/messages?order=desc';
  h.setFetch(async () => Response.json({ list: [message, other], hasMore: false }));
  await h.window.fetch(path);
  await flush();
  new h.window.WebSocket('wss://ws2.onlyfans.com/ws').emit({ type: 'new_message', data: other });
  assert.equal(h.captures().length, 0);
  assert.equal(h.requests(), 2);
});

test('a page below one message is accepted or refused as a whole when the connector asked for it', async () => {
  const row = { ...message, id: '899' }, unreadable = { ...message, id: '' };
  // The addresses come from the connector, so a new cursor form shows here.
  const own = stored => buildOperationRequest('message-page',
    { conversationId: 'chat-a', query: { limit: 2, cursor: messagePageCursor('chat-a', stored) } }).url.href;
  const first = own(null), later = own(encodeMessageContinuation('chat-a', '900'));
  assert.match(first, /id=9007199254740991&/u);
  assert.match(later, /id=900&/u);
  const site = '/api2/v2/chats/chat-a/messages?limit=2&order=desc&skip_users=all';
  for (const [address, source, kept] of [
    [first, 'passive-history', 0], [later, 'passive-history', 0],
    [`${site}&id=900`, 'passive-message', 1], [site, 'passive-message', 1],
    ['/api2/v2/chats/chat-a/messages?id=oldest&order=desc&limit=2', 'passive-message', 1],
  ]) {
    const h = harness();
    await h.respond('/api2/v2/users/me', { id: 'creator-a' });
    const capture = async list => {
      h.posts.length = 0;
      h.setFetch(async () => Response.json({ list, hasMore: false }));
      await h.window.fetch(address);
      await flush();
      return h.captures().map(({ observation: { record } }) => [record.message_id, ...record.observation.sources]);
    };
    assert.deepEqual({ readable: await capture([row, { ...row, id: '898' }]), refused: await capture([row, unreadable]) },
      { readable: [['899', source], ['898', source]], refused: [['899', source]].slice(0, kept) }, address);
  }
});

test('own socket echo crosses worker ingestion into the durable outbound outbox', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  new h.window.WebSocket('wss://ws2.onlyfans.com/ws').emit({ api2_chat_message: ownEcho });
  assert.equal(h.captures().length, 1);
  const { page_epoch: _epoch, ...observation } = h.captures()[0].observation;
  for (const prefix of ['', 'read-only-']) {
    const { DurableIngestOutbox } = await import(`../transport/${prefix}durable-outbox.mts`);
    const outbox = new DurableIngestOutbox({ storage: new InMemoryIngestionStorage(),
      creatorAccountId: 'synthetic-account' });
    await outbox.initialize();
    const transport = { outbox, async flushOutbox() { throw new Error('offline'); } };
    const ingestion = new DeliveryCaptureIngestionService({
      diagnostics: { record() {} },
      runtime: {
        configuration: { activeDocument: { capture_policy: { rules: [{ enabled: true,
          resource: 'messages', url_pattern: '/ws',
        }] } } },
        async wake() { return transport; },
      },
    });
    const delivery = { delivery_id: crypto.randomUUID(), created_at_ms: Date.now() };
    const accepted = await ingestion.ingest(observation, { delivery });
    assert.equal(accepted.ok, true);
    const entries = await outbox.entries();
    assert.equal(entries.at(-1).change.message.direction, 'outbound');
  }
});

test('soft pause drops delayed HTTP responses and paused socket frames across resume', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  let release;
  h.setFetch(() => new Promise((resolve) => { release = resolve; }));
  const pending = h.window.fetch('/api2/v2/chats');
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  h.control('pause');
  const count = h.posts.length;
  const xhr = new h.Xhr(); xhr.open('GET', '/api2/v2/chats'); xhr.send();
  socket.emit({ type: 'new_message', data: message });
  await h.respond('/api2/v2/chats', { list: [chat] });
  assert.equal(h.posts.length, count);
  h.control('resume');
  release(new Response(JSON.stringify({ list: [chat] })));
  xhr.complete({ list: [chat] });
  await pending; await flush();
  assert.equal(h.captures().length, 0);
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures().length, 1);
});

for (const mode of ['preview', 'full']) {
  test(`${mode} skips responses requested while paused but follows an account switch`, async () => {
    const h = harness(mode);
    await h.respond('/api2/v2/users/me', { id: 'creator-a' });
    h.control('pause');
    let clones = 0, reads = 0, release;
    const response = new Response(JSON.stringify({ list: [chat] }));
    const clone = response.clone.bind(response);
    response.clone = () => { clones++; return clone(); };
    h.setFetch(() => new Promise(resolve => { release = resolve; }));
    const pending = h.window.fetch('/api2/v2/chats');
    const xhr = new h.Xhr();
    Object.defineProperty(xhr, 'responseText', { get() { reads++; return '{}'; }, set() {} });
    xhr.open('GET', '/api2/v2/chats/chat-a/messages');
    xhr.send();
    h.control('resume');
    release(response);
    xhr.complete({});
    assert.deepEqual(await (await pending).json(), { list: [chat] });
    await flush();
    assert.deepEqual({ clones, reads }, { clones: 0, reads: 0 });

    h.control('pause');
    await h.respond('/api2/v2/users/me', { id: 'creator-b' });
    h.control('resume');
    await h.respond('/api2/v2/chats', { list: [chat] });
    assert.equal(h.posts.findLast(p => p.observation?.kind === 'chat').observation.creator_id, 'creator-b');
  });

  test(`${mode} cancels the extension copy when pause interrupts a body read`, async () => {
    const h = harness(mode);
    await h.respond('/api2/v2/users/me', { id: 'creator-a' });
    let stream, cancelled = false;
    const copy = new Response(new ReadableStream({
      start(controller) { stream = controller; },
      cancel() { cancelled = true; },
    }));
    const original = new Response('{}');
    original.clone = () => copy;
    h.setFetch(() => original);
    assert.equal(await h.window.fetch('/api2/v2/chats'), original);
    assert.equal(copy.body.locked, true);
    h.control('pause');
    h.control('resume');
    stream.enqueue(new TextEncoder().encode('{}'));
    await flush();
    assert.equal(cancelled, true);
    assert.equal(copy.body.locked, false);
    assert.deepEqual(await original.json(), {});
  });
}

test('a delayed stop from the previous bridge cannot retire the new page hook', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  h.rawControl({ type: 'ofca.capture.control', version: 1, action: 'stop' });
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures().length, 1);
  h.control('stop');
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures().length, 1);
});

test('a hook with obsolete controls or an obsolete response reader is retired', () => {
  for (const version of ['3', '3:3', '3:3:2', '3:3:3']) {
    let stopped = 0;
    harness('full', false, false, { version, stop() { stopped++; }, configure() {} });
    assert.equal(stopped, 1);
  }
});

test('a delayed resume from a version 2 bridge cannot undo pause', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  h.control('pause');
  h.rawControl({ type: 'ofca.capture.control', version: 2, action: 'resume' });
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures().length, 0);
  h.control('resume');
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures().length, 1);
});

test('new Full documents stay closed until confirmation and controls retain exact keys', async () => {
  const h = harness('full', false);
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  socket.readyState = 1;
  h.rawControl({ type: 'ofca.capture.control', version: PAGE_CONTROL_VERSION, action: 'resume', extra: true });
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.posts.length, 0);
  h.control('status');
  assert.deepEqual(h.posts.at(-1).status, { mode: 'full', active: true, forwarding: false, ws2_socket_open: true });
  h.control('resume');
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures().length, 1);
});

test('identity refresh reports only the current document observation and stops with the hook', async () => {
  const h = harness('identity');
  h.control('refresh_identity');
  assert.equal(h.posts.length, 0, 'Unknown identity must not manufacture a sign-out observation');
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const observed = h.posts.at(-1);
  h.control('refresh_identity');
  assert.deepEqual(h.posts.at(-1), observed);
  h.window.history.pushState(null, '', '/my/chats/chat/chat-b');
  const afterNavigation = h.posts.length;
  h.control('refresh_identity');
  assert.deepEqual(h.posts.at(-1), observed);
  assert.equal(h.posts.length, afterNavigation + 1);
  assert.equal(h.posts.at(-1).page_epoch, observed.page_epoch);
  h.control('pause');
  h.control('refresh_identity');
  assert.equal(h.posts.length, afterNavigation + 1);
  h.control('stop');
  const count = h.posts.length;
  h.control('refresh_identity');
  assert.equal(h.posts.length, count);
});

test('navigation and transient identity failures fence capture without closing the companion', async () => {
  const worker = identityNavigation(), answers = [];
  worker.identity.onAnswer(account => answers.push(account));
  const h = harness();
  let delivered = 0;
  const relay = async () => { while (delivered < h.posts.length) await worker.dispatch(h.posts[delivered++]); };
  await h.respond('/api2/v2/users/me', { id: 'creator-a' }); await relay();
  for (let index = 0; index < 10; index += 1) {
    h.window.history.pushState(null, '', `/my/chats/chat/${index}`);
    h.control('refresh_identity');
    await h.respond('/api2/v2/users/me', {}, 503);
    await h.respond('/api2/v2/chats', { list: [chat] });
    await relay();
    assert.equal(h.captures().length, 0);
    await h.respond('/api2/v2/users/me', { id: 'creator-a' }); await relay();
  }
  assert.deepEqual([...new Set(answers)], ['creator-a']);
  await h.respond('/api2/v2/users/me', {}, 401); await relay();
  assert.equal(answers.at(-1), null, 'an observed authentication refusal still closes the channel');
  await h.respond('/api2/v2/users/me', { id: 'creator-b' }); await relay();
  assert.equal(answers.at(-1), 'creator-b', 'an actual account switch still closes the channel');
  worker.identity.unregister();
});

test('a response begun under account A cannot become a capture under account B', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  let release;
  h.setFetch(() => new Promise((resolve) => { release = resolve; }));
  const delayed = h.window.fetch('/api2/v2/chats');
  await h.respond('/api2/v2/users/me', { id: 'creator-b' });
  release(new Response(JSON.stringify({ list: [chat] })));
  await delayed; await flush();
  assert.equal(h.captures().length, 0);
  await h.respond('/api2/v2/chats', { list: [chat] });
  assert.equal(h.captures()[0].observation.creator_platform_user_id, 'creator-b');
});

test('failed identity responses clear ownership but same-document navigation retains confirmation', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  await h.respond('/api2/v2/users/me', { id: 'creator-a' }, 401);
  await h.respond('/api2/v2/chats', { list: [chat] });
  assert.equal(h.captures().length, 0);
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  h.window.history.pushState(null, '', '/my/profile');
  await h.respond('/api2/v2/chats', { list: [chat] });
  assert.equal(h.captures().length, 1);
});

test('a rejected request form alone keeps the account, epoch and outstanding captures', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a', name: 'Synthetic' });
  const original = h.posts.at(-1);
  const xhr = new h.Xhr(); xhr.open('GET', '/api2/v2/chats'); xhr.send();
  const before = h.posts.length;
  await h.respond('/api2/v2/users/me', {}, 400);
  assert.equal(h.posts.length, before);
  h.control('refresh_identity');
  assert.deepEqual(h.posts.at(-1), original);
  xhr.complete({ list: [chat] });
  assert.equal(h.captures()[0].observation.page_epoch, original.page_epoch);
  assert.equal(h.requests(), 2);
});

for (const refusalFirst of [true, false]) {
  for (const signOut of [false, true]) {
    test(`an overlapping 400 preserves the page account read (400 first=${refusalFirst}, sign-out=${signOut})`, async () => {
      const h = harness();
      const me = '/api2/v2/users/me';
      await h.respond(me, { id: 'creator-a' });
      const epoch = h.posts.at(-1).page_epoch;
      const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
      const stale = new h.Xhr(); stale.open('GET', '/api2/v2/chats'); stale.send();
      if (signOut) await h.respond(me, {}, 401);
      const previous = h.posts.at(-1);
      const page = new h.Xhr(); page.open('GET', me); page.send();
      let rejectForm;
      h.setFetch(() => new Promise(resolve => { rejectForm = () => resolve(new Response('{}', { status: 400 })); }));
      const check = h.window.fetch(me);
      if (refusalFirst) { rejectForm(); await check; }
      else page.complete({ id: 'creator-b' });
      await flush();
      assert.deepEqual(h.posts.at(-1), previous);
      if (!refusalFirst || signOut) {
        const uncertain = new h.Xhr(); uncertain.open('GET', '/api2/v2/chats'); uncertain.send();
        uncertain.complete({ list: [chat] });
        socket.emit({ type: 'new_message', data: message });
        assert.equal(h.captures().length, 0);
      }
      if (refusalFirst) page.complete({ id: 'creator-b' });
      else { rejectForm(); await check; }
      await flush();
      const current = h.posts.at(-1);
      assert.equal(current.authenticated_profile?.creator_account_id, 'creator-b');
      assert.notEqual(current.page_epoch, epoch);
      stale.complete({ list: [chat] });
      socket.emit({ type: 'new_message', data: message });
      assert.equal(h.captures().length, 0);
      await h.respond('/api2/v2/chats', { list: [chat] });
      assert.deepEqual(h.captures().map(({ observation: o }) => [o.creator_platform_user_id, o.page_epoch]),
        [['creator-b', current.page_epoch]]);
    });
  }
}

test('a later 400 cannot revive a superseded result after sign-out or withdrawal', async () => {
  for (const status of [401, 403, 503, 'withdraw']) {
    const h = harness();
    const me = '/api2/v2/users/me';
    await h.respond(me, { id: 'creator-a' });
    const issue = () => { const xhr = new h.Xhr(); xhr.open('GET', me); xhr.send(); return xhr; };
    const older = issue(), newer = issue(), check = issue();
    older.complete({ id: 'creator-b' });
    if (status === 'withdraw') { h.control('withdraw_identity'); newer.complete({}, 400); }
    else newer.complete({}, status);
    check.complete({}, 400);
    const last = h.posts.at(-1);
    if (status === 401 || status === 403) assert.equal(last.authenticated_profile, null);
    else assert.equal(last.type, 'ofca.provisioning.identity.reset');
    await h.respond('/api2/v2/chats', { list: [chat] });
    assert.equal(h.captures().length, 0);
  }
});

test('XHR send and socket creation retain their original ownership across account switches', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const xhr = new h.Xhr(); xhr.open('GET', '/api2/v2/chats'); xhr.send();
  const oldSocket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  await h.respond('/api2/v2/users/me', { id: 'creator-b' });
  xhr.complete({ list: [chat] }); oldSocket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures().length, 0);
  const newSocket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  newSocket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures()[0].observation.creator_platform_user_id, 'creator-b');
});

test('the original socket continues across navigation under the same confirmed creator', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  socket.emit({ type: 'new_message', data: message });
  const firstEpoch = h.captures()[0].observation.page_epoch;
  h.window.history.pushState(null, '', '/my/chats/chat/chat-b');
  socket.emit({ type: 'new_message', data: { ...message, id: 'unknown-owner' } });
  assert.equal(h.captures().length, 2, 'same-document navigation retains confirmed ownership');
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  socket.emit({ type: 'new_message', data: { ...message, id: 'after-navigation' } });
  assert.equal(h.captures().length, 3);
  assert.equal(h.captures()[1].observation.page_epoch, firstEpoch);
  assert.equal(h.captures()[1].observation.creator_platform_user_id, 'creator-a');
  await h.respond('/api2/v2/users/me', {}, 401);
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  socket.emit({ type: 'new_message', data: { ...message, id: 'retired-session' } });
  assert.equal(h.captures().length, 3, 'sign-out permanently retires the old socket authority');
});

test('repeated same-mode injection preserves the original socket and creates no duplicate observers', async () => {
  const h = harness();
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  const fetch = h.window.fetch;
  const socketConstructor = h.window.WebSocket;
  for (let index = 0; index < 5; index += 1) h.reinstall();
  assert.equal(h.window.fetch, fetch);
  assert.equal(h.window.WebSocket, socketConstructor);
  socket.emit({ type: 'new_message', data: message });
  await h.respond('/api2/v2/chats', { list: [chat] });
  assert.equal(h.captures().length, 2);
  h.control('stop');
  socket.emit({ type: 'new_message', data: message });
  await h.respond('/api2/v2/chats', { list: [chat] });
  assert.equal(h.captures().length, 2, 'stopped observers never deliver');
});

test('a socket opened before the initial identity binds once and never follows an account switch', async () => {
  const h = harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures().length, 0);
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.captures().length, 1);
  await h.respond('/api2/v2/users/me', { id: 'creator-b' });
  socket.emit({ type: 'new_message', data: { ...message, id: 'wrong-account' } });
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  socket.emit({ type: 'new_message', data: { ...message, id: 'retired-account' } });
  assert.equal(h.captures().length, 1);
});

test('unknown Full identity produces no content and Preview emits only deduplication metadata', async () => {
  const full = harness(); await full.respond('/api2/v2/chats', { list: [chat] });
  assert.equal(full.captures().length, 0);
  const preview = harness('preview');
  await preview.respond('/api2/v2/users/me', { id: 'creator-a' });
  await preview.respond('/api2/v2/chats', { list: [chat] });
  await preview.respond('/api2/v2/chats/chat-a/messages', { list: [message] });
  assert.equal(preview.posts.length, 2);
  assert.deepEqual(preview.posts.map(({ observation }) => [observation.kind, observation.record_id,
    observation.activity_at, observation.creator_id]), [
    ['chat', 'chat-a', '2030-01-01T00:00:00.000Z', 'creator-a'],
    ['message', 'message-a', '2030-01-01T00:00:00.000Z', 'creator-a'],
  ]);
  assert.deepEqual(Object.keys(preview.posts[1].observation).sort(),
    ['activity_at', 'chat_id', 'creator_id', 'direction', 'kind', 'observed_at', 'record_id']);
  assert.deepEqual(Object.keys(preview.posts[0].observation).sort(), ['activity_at', 'creator_id', 'kind', 'observed_at', 'record_id']);
});

test('oversized bodies are cancelled and oversized normalized fields are reported', async () => {
  let cancelled = false;
  const stream = new ReadableStream({ start(controller) {
    controller.enqueue(new Uint8Array(CAPTURE_LIMITS.responseBytes + 1));
  }, cancel() { cancelled = true; } });
  await assert.rejects(readBoundedJson(new Response(stream), CAPTURE_LIMITS.responseBytes), /too_large/);
  assert.equal(cancelled, true);
  const h = harness(); await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  await h.respond('/api2/v2/chats', { list: [{ ...chat, withUser: { id: 'fan-a', name: 'x'.repeat(1025) } }] });
  assert.equal(h.captures().length, 0);
  assert.equal(h.posts.at(-1).observation.code, 'capture_too_large');
});

test('a stalled response body releases its reader at the capture deadline', async () => {
  let cancelled = false;
  const stream = new ReadableStream({ cancel() { cancelled = true; } });
  await assert.rejects(readBoundedJson(new Response(stream), 1024, { timeoutMs: 5 }), /timeout/);
  assert.equal(cancelled, true);
});

test('Preview waits for identity, keeps it across SPA navigation, and rejects stale account responses', async () => {
  const h = harness('preview');
  await h.respond('/api2/v2/chats', { list: [chat] });
  assert.equal(h.posts.length, 0);
  await h.respond('/api2/v2/users/me', { id: 'creator-a' });
  assert.equal(h.posts.at(-1).observation.creator_id, 'creator-a');
  h.window.history.pushState(null, '', '/my/chats/chat/chat-a');
  await h.respond('/api2/v2/chats/chat-a/messages', { list: [message] });
  assert.equal(h.posts.at(-1).observation.creator_id, 'creator-a');
  let release;
  h.setFetch(() => new Promise((resolve) => { release = resolve; }));
  const pending = h.window.fetch('/api2/v2/chats/chat-a/messages');
  await h.respond('/api2/v2/users/me', { id: 'creator-b' });
  const count = h.posts.length;
  release(new Response(JSON.stringify({ list: [message] })));
  await pending; await flush();
  assert.equal(h.posts.length, count);
});

test('Preview keeps the first counts while two account reads overlap', async () => {
  const h = harness('preview');
  const [first, second] = ['/api2/v2/init', '/api2/v2/users/me'].map(path => {
    const read = new h.Xhr(); read.open('GET', path); read.send();
    return read;
  });
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  first.complete({ user: { id: 'creator-a' } });
  await h.respond('/api2/v2/chats', { list: [chat] });
  socket.emit({ type: 'new_message', data: message });
  assert.equal(h.posts.length, 0);
  second.complete({ id: 'creator-a' });
  await flush();
  assert.deepEqual(h.posts.map(post => [post.observation.kind, post.observation.creator_id]),
    [['chat', 'creator-a'], ['message', 'creator-a']]);
});

test('Full page socket lifecycle publishes readiness changes', () => {
  const h = harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  h.posts.length = 0;
  socket.open();
  assert.equal(h.posts.at(-1).status.ws2_socket_open, true);
  socket.close();
  assert.equal(h.posts.at(-1).status.ws2_socket_open, false);
});

for (const navigation of ['pushState', 'replaceState', 'hashchange', 'popstate']) {
  test(`I1 I4 I6: ${navigation} retains labels, epoch, HTTP ownership and socket authority passively`, async () => {
    const h = harness();
    await h.respond('/api2/v2/users/me', { id: 'synthetic-creator', name: 'Synthetic', username: 'synthetic' });
    const identity = h.posts.at(-1);
    const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
    let release;
    h.setFetch(() => new Promise(resolve => { release = resolve; }));
    const pending = h.window.fetch('/api2/v2/chats');
    const xhr = new h.Xhr(); xhr.open('GET', '/api2/v2/chats'); xhr.send();
    const requests = h.requests();
    if (navigation.endsWith('State')) h.window.history[navigation](null, '', '/my/profile');
    else h.event(navigation);
    h.control('refresh_identity');
    assert.deepEqual(h.posts.at(-1), identity);
    h.control('status');
    assert.equal(h.posts.at(-1).status.forwarding, true);
    assert.equal(h.requests(), requests, 'navigation and refresh start no request');
    release(new Response(JSON.stringify({ list: [chat] })));
    xhr.complete({ list: [chat] });
    await pending; await flush();
    socket.emit({ type: 'new_message', data: message });
    assert.equal(h.captures().length, 3);
    assert.ok(h.captures().every(post => post.observation.creator_platform_user_id === 'synthetic-creator'
      && post.observation.page_epoch === identity.page_epoch));
  });
}

for (const transport of ['fetch', 'xhr']) {
  for (const outcome of ['same', 'different', 'invalid', '401', '403', '503', 'malformed', 'network']) {
    test(`I2: ${transport} identity ${outcome} spanning navigation applies immediately`, async () => {
      const h = harness(); await h.respond('/api2/v2/users/me', { id: 'synthetic-first' });
      const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
      let release, reject, pending, xhr;
      if (transport === 'fetch') {
        h.setFetch(() => new Promise((done, fail) => { release = done; reject = fail; }));
        pending = h.window.fetch('/api2/v2/init');
      } else { xhr = new h.Xhr(); xhr.open('GET', '/api2/v2/init'); xhr.send(); }
      h.window.history.pushState(null, '', '/my/profile');
      const body = outcome === 'invalid' ? {} : { user: { id: outcome === 'same' ? 'synthetic-first' : 'synthetic-next' } };
      const status = /^\d+$/.test(outcome) ? Number(outcome) : 200;
      if (transport === 'fetch') {
        if (outcome === 'network') reject(new Error('synthetic failure'));
        else release(new Response(outcome === 'malformed' ? '{' : JSON.stringify(body), { status }));
        if (outcome === 'network') await assert.rejects(pending);
        else await pending;
        await flush();
      } else if (outcome === 'malformed') {
        xhr.status = 200; xhr.responseText = '{'; xhr.listeners.get('loadend')();
      } else xhr.complete(body, outcome === 'network' ? 0 : status);
      const latest = h.posts.filter(post => post.type.startsWith('ofca.provisioning.identity.')).at(-1);
      if (['same', 'different'].includes(outcome)) {
        assert.equal(latest.authenticated_profile.creator_account_id, body.user.id);
      } else if (['401', '403'].includes(outcome)) assert.equal(latest.authenticated_profile, null);
      else assert.equal(latest.type, 'ofca.provisioning.identity.reset');
      await h.respond('/api2/v2/chats', { list: [chat] });
      socket.emit({ type: 'new_message', data: message });
      assert.equal(h.captures().length, outcome === 'same' ? 2 : outcome === 'different' ? 1 : 0);
    });
  }
  test(`I1 I2: latest-issued ${transport} identity wins across navigation in both completion orders`, async () => {
    for (const newestFirst of [true, false]) for (const staleRefusal of [true, false]) {
      const h = harness(); await h.respond('/api2/v2/users/me', { id: 'synthetic-initial' });
      const pending = [];
      const issue = () => {
        if (transport === 'xhr') {
          const xhr = new h.Xhr(); xhr.open('GET', '/api2/v2/users/me'); xhr.send();
          return body => xhr.complete(body, body ? 200 : 401);
        }
        let release; h.setFetch(() => new Promise(resolve => { release = resolve; }));
        pending.push(h.window.fetch('/api2/v2/users/me'));
        return body => release(new Response(JSON.stringify(body), { status: body ? 200 : 401 }));
      };
      const older = issue(); h.event('popstate'); const newer = issue(); h.event('hashchange');
      if (newestFirst) { newer({ id: 'synthetic-latest' }); await flush(); older(staleRefusal ? null : { id: 'synthetic-stale' }); }
      else {
        older(staleRefusal ? null : { id: 'synthetic-stale' }); await flush(); h.control('refresh_identity');
        assert.equal(h.posts.at(-1).authenticated_profile.creator_account_id, 'synthetic-initial');
        newer({ id: 'synthetic-latest' });
      }
      await Promise.all(pending); await flush(); h.control('refresh_identity');
      assert.equal(h.posts.at(-1).authenticated_profile.creator_account_id, 'synthetic-latest');
    }
  });
  for (const mode of ['identity', 'full', 'preview']) {
    test(`I2: passive ${transport} API refusal fences ${mode} without treating ordinary 403 as sign-out`, async () => {
      const h = harness(mode); await h.respond('/api2/v2/users/me', { id: 'synthetic-creator' });
      const response = async (path, status) => {
        if (transport === 'fetch') await h.respond(path, {}, status);
        else { const xhr = new h.Xhr(); xhr.open('GET', path); xhr.send(); xhr.complete({}, status); }
      };
      for (const path of ['/api2/v2/chats', '/api2/v2/chats/synthetic/messages', '/api2/v2/subscriptions']) {
        await response(path, 403);
        h.control('refresh_identity');
        if (mode !== 'preview') assert.equal(h.posts.at(-1).authenticated_profile.creator_account_id, 'synthetic-creator');
        const before = h.posts.length;
        await response(path, 401);
        if (mode !== 'preview') assert.equal(h.posts.filter(post => post.type.startsWith('ofca.provisioning.identity.')).at(-1).type, 'ofca.provisioning.identity.reset');
        await h.respond('/api2/v2/chats', { list: [chat] });
        assert.equal(h.captures().length, 0);
        await h.respond('/api2/v2/users/me', { id: 'synthetic-creator' });
        assert.ok(h.posts.length >= before);
      }
      await response('https://example.test/api2/v2/chats', 401);
      await response('/static/resource', 401);
      h.control('refresh_identity');
      if (mode !== 'preview') assert.equal(h.posts.at(-1).authenticated_profile.creator_account_id, 'synthetic-creator');
    });
  }
}

for (const lifecycle of ['new-document', 'bfcache', 'prerender', 'withdraw_identity', 'reset_identity']) {
  test(`I3 I5 I7: ${lifecycle} starts unconfirmed and cannot reuse earlier responses or sockets`, async () => {
    let h = harness('full', true, lifecycle === 'prerender');
    await h.respond('/api2/v2/users/me', { id: 'synthetic-creator' });
    const oldSocket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
    let release; h.setFetch(() => new Promise(resolve => { release = resolve; }));
    const pending = h.window.fetch('/api2/v2/users/me');
    if (lifecycle === 'new-document') { h.control('stop'); h = harness(); }
    else if (lifecycle === 'bfcache') h.event('pageshow', { persisted: true });
    else if (lifecycle === 'prerender') h.activate();
    else { h.control(lifecycle); h.control('resume'); }
    release(new Response(JSON.stringify({ id: 'synthetic-creator' })));
    await pending; await flush();
    await h.respond('/api2/v2/chats', { list: [chat] });
    oldSocket.emit({ type: 'new_message', data: message });
    // The site answers a preloaded page's open question only now, so that answer is current.
    const answered = lifecycle === 'prerender' ? 1 : 0;
    assert.equal(h.captures().length, answered);
    await h.respond('/api2/v2/users/me', { id: 'synthetic-creator' });
    oldSocket.emit({ type: 'new_message', data: message });
    assert.equal(h.captures().length, answered, 'a retired socket never regains authority');
    new h.window.WebSocket('wss://ws2.onlyfans.com/ws').emit({ type: 'new_message', data: message });
    assert.equal(h.captures().length, answered + 1);
  });
}

for (const lifecycle of ['bfcache', 'prerender']) {
  test(`${lifecycle} says that the page only waits for its account, until it hears anything`, async () => {
    const said = ({ type, prior_account_id: prior, answered_at: at }) => [type.split('.').at(-1), prior, at !== undefined];
    for (const [type, path, body, status] of [['reset', null], ['reset', '/api2/v2/users/me', {}, 500],
      ['update', '/api2/v2/users/me', {}, 401], ['reset', '/api2/v2/chats', {}, 401]]) {
      const h = harness('full', true, lifecycle === 'prerender');
      const show = () => { if (lifecycle === 'prerender') h.activate(); else h.event('pageshow', { persisted: true }); };
      show();
      assert.equal(h.posts.some(post => post.type.startsWith('ofca.provisioning.identity.')), false, 'the page has heard nothing');
      await h.respond('/api2/v2/users/me', { id: 'synthetic-creator' });
      show();
      assert.deepEqual(said(h.posts.at(-1)), ['reset', 'synthetic-creator', false]);
      h.control('refresh_identity');
      assert.deepEqual(said(h.posts.at(-1)), ['reset', 'synthetic-creator', false]);
      if (path) await h.respond(path, body, status); else h.control('withdraw_identity');
      assert.deepEqual(said(h.posts.at(-1)), [type, 'synthetic-creator', path !== null], 'any later answer has a time');
      h.control('refresh_identity');
      assert.deepEqual(h.posts.at(-1), h.posts.at(-2));
    }
  });
  test(`${lifecycle} repeats a sign-out with the time it was heard`, async () => {
    const h = harness('full', true, lifecycle === 'prerender');
    await h.respond('/api2/v2/users/me', {}, 401);
    const { page_epoch: earlier, ...heard } = h.posts.at(-1);
    await new Promise(resolve => setTimeout(resolve, 5));
    if (lifecycle === 'prerender') h.activate(); else h.event('pageshow', { persisted: true });
    const { page_epoch: current, ...repeated } = h.posts.at(-1);
    assert.deepEqual(repeated, heard);
    assert.equal(heard.authenticated_profile, null);
    assert.notEqual(current, earlier);
  });
}

test('a name has the time of its request, any other answer the time it arrived', async t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1000 });
  const posts = [], identity = createPageIdentity('full', post => posts.push(post));
  identity.resume();
  const read = (sequence, body) => identity.updateCreatorIdentity('/api2/v2/users/me', body, sequence, identity.requestOwnership());
  const last = () => { identity.refreshIdentity(); assert.deepEqual(posts.at(-1), posts.at(-2), 'a repeated answer keeps its time'); return posts.at(-1).answered_at; };
  const first = identity.startIdentityRead();
  t.mock.timers.setTime(2000); read(first, { id: 'creator-a' });
  assert.equal(last(), 1000);
  for (const [time, status] of [[3000, 500], [4000, 401]]) {
    const sequence = identity.startIdentityRead();
    t.mock.timers.setTime(time); identity.failIdentity(sequence, status);
    assert.equal(last(), time);
  }
  t.mock.timers.setTime(5000); identity.withdrawIdentity();
  assert.equal(last(), 5000);
  const older = identity.startIdentityRead();
  t.mock.timers.setTime(6000);
  const newer = identity.startIdentityRead();
  t.mock.timers.setTime(7000); read(older, { id: 'creator-a' }); identity.failIdentity(newer, 400);
  assert.equal(last(), 5000, 'the name from the older request');
});

test('ordinary pageshow preserves live confirmation and passive resets cancel pending identity reads', async () => {
  const h = harness(); await h.respond('/api2/v2/users/me', { id: 'synthetic-creator' });
  const identity = h.posts.at(-1); h.event('pageshow', { persisted: false }); h.control('refresh_identity');
  assert.deepEqual(h.posts.at(-1), identity);
  let release; h.setFetch(() => new Promise(resolve => { release = resolve; }));
  const pending = h.window.fetch('/api2/v2/users/me');
  await h.respond('/api2/v2/subscriptions', {}, 401);
  release(new Response(JSON.stringify({ id: 'synthetic-creator' })));
  await pending; await flush(); h.control('refresh_identity');
  assert.equal(h.posts.at(-1).type, 'ofca.provisioning.identity.reset');
});

for (const order of ['hook-first', 'url-first']) {
  test(`measured profile to feed to Messages continues capture, observer, popup and access projections (${order})`, async () => {
    const page = harness(), nav = identityNavigation();
    const observer = new DocumentObserverCoordinator({ chromeApi: nav.chromeApi });
    observer.start(); observer.mode = 'full';
    observer.tabs.set(17, { id: 17, document_id: nav.sender.documentId, url: nav.sender.url });
    let delivered = 0;
    const relay = async () => {
      while (delivered < page.posts.length) {
        const post = page.posts[delivered++];
        if (post.type.startsWith('ofca.provisioning.identity.')) await nav.dispatch(post);
        if (post.type === 'ofca.capture.control.status') observer.observe({ type: 'ofca.observer.state', status: post.status }, nav.sender);
      }
    };
    nav.refresh = async () => {
      const action = nav.refreshes.at(-1)[1].action;
      await flush(); page.control(action); await relay();
    };
    await page.respond('/api2/v2/users/me', { id: 'synthetic-creator' }); await relay();
    const owner = await nav.owner.attach(payload());
    const first = await nav.owner.read(owner);
    const socket = new page.window.WebSocket('wss://ws2.onlyfans.com/ws'); socket.open(); await relay();
    const requests = page.requests();
    for (const path of ['/my/profile', '/', '/my/chats']) {
      if (order === 'hook-first') { page.window.history.pushState(null, '', path); await relay(); }
      nav.chromeApi.tabs.onUpdated.emit(17, { url: new URL(path, page.window.location.origin).href }, {
        id: 17, url: new URL(path, page.window.location.origin).href,
      });
      if (order === 'url-first') page.window.history.pushState(null, '', path);
      const current = await nav.owner.read(owner);
      assert.equal(current.state, 'ready'); assert.equal(current.creator_account_id, first.creator_account_id);
      await flush(); await relay();
      assert.equal(observer.snapshot().attached, true);
      const before = page.captures().length;
      await page.respond('/api2/v2/chats', { list: [chat] }); socket.emit({ type: 'new_message', data: message });
      assert.equal(page.captures().length, before + 2);
      for (const post of page.captures().slice(before)) {
        await nav.identity.withCaptureContext(nav.sender, (context, assertCurrent) => {
          assertCurrent();
          assert.equal(assertCaptureContext({ sender: nav.sender, extensionId: nav.chromeApi.runtime.id, context,
            configuration: { creator_account_id: 'synthetic-account', history_acquisition: {
              authorized_platform_creator_id: 'synthetic-creator' } }, boundCreatorAccountId: 'synthetic-account',
            observation: post.observation, consent: nav.consent, delivery: { consent_epoch: nav.consent.consent_epoch } }), 'synthetic-creator');
        });
      }
      const status = { consent: nav.consent, phase: 'full', onlyfans_permission: true,
        observer: { attachment: observer.snapshot().attached ? 'ready' : 'hook_not_armed' },
        delivery: { transport_state: 'authenticated' } };
      assert.equal(statusLabel({ status, pairing: { state: 'paired' }, desktopRuntimeReachable: true,
        analysisReadiness: { commercial_authority: 'active', analysis_admission: 'admitted' } }), 'Ready');
      assert.equal(browserSurface({ consent: status, legal: {} }).capture, 'active');
    }
    assert.equal(page.requests(), requests + 3, 'only the page test sends the three capture requests');
    nav.identity.unregister();
  });
}
