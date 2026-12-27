import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { CaptureDeliveryQueue } from '../capture/delivery-queue.mts';
import { PAGE_CONTROL_VERSION } from '../capture/envelopes.mts';
import { CONSENT_STORAGE_KEY, ConsentController } from '../runtime/consent-controller.mts';
import { createAccountBoundCaptureMessageBridge } from '../transport/account-bound-capture-bridge.mts';

const bundles = await Promise.all(['page-hook', 'content'].map(async (name) => (
  await build({ entryPoints: [fileURLToPath(new URL(`../${name}.mts`, import.meta.url))],
    bundle: true, write: false, format: 'iife', platform: 'browser', target: ['chrome132'],
  })).outputFiles[0].text));
const flush = async () => { for (let i = 0; i < 12; i += 1) await new Promise(setImmediate); };
const event = () => ({ listeners: [], addListener(fn) { this.listeners.push(fn); } });
const control = (action) => ({ type: 'ofca.capture.control', version: PAGE_CONTROL_VERSION, action });
const frame = (id) => ({ type: 'new_message', data: {
  id, text: 'Synthetic', chat_id: 'chat-a', chatUserId: 'peer-a', fromUser: { id: 'peer-a' },
  createdAt: '2030-01-01T00:00:00Z',
} });

async function workerCapture(h) {
  let contextCalls = 0;
  let ingested = 0;
  const pageEpoch = crypto.randomUUID();
  const bridge = createAccountBoundCaptureMessageBridge({
    ingestion: {
      rejectBridgeMessage() { return { ok: false, code: 'invalid_bridge_message', retryable: false }; },
      async ingest() { ingested += 1; return { ok: true }; },
    },
    runtime: {
      configuration: { activeDocument: { creator_account_id: 'account-a',
        history_acquisition: { authorized_platform_creator_id: 'creator-a' } } },
      async wake() { return { creatorAccountId: 'account-a' }; },
    },
    provisioningIdentityBridge: { async withCaptureContext(_sender, work) {
      contextCalls += 1;
      return work({ consent_epoch: h.controller.state.consent_epoch,
        sender_key: '1:document-a', page_epoch: pageEpoch, observed_platform_id: 'creator-a' });
    } },
    allowsCapture: () => h.controller.allowsFullCapture(),
    currentConsent: () => h.controller.state,
    diagnostics: { record() {} },
    chromeApi: { runtime: { id: 'synthetic', onMessage: { addListener() {} } } },
  });
  const delivery = {
    type: 'ofca.capture.delivery', version: 1, delivery_id: crypto.randomUUID(),
    created_at_ms: Date.now(), consent_epoch: h.controller.state.consent_epoch,
    observation: {
      event_type: 'chat.observed', observed_at: '2030-01-01T00:00:00Z',
      source_path: '/api2/v2/chats', creator_platform_user_id: 'creator-a',
      context_chat_id: null, page_epoch: pageEpoch,
      record: { chat_id: 'chat-a', platform_user_id: 'peer-a', display_name: 'Peer',
        updated_at: '2030-01-01T00:00:00Z' },
    },
  };
  const sender = { id: 'synthetic', frameId: 0, tab: { id: 1 },
    url: 'https://onlyfans.com/my/chats', documentId: 'document-a', documentLifecycle: 'active' };
  const response = await new Promise((resolve) => {
    assert.equal(bridge.listener(delivery, sender, resolve), true);
  });
  return { response, contextCalls, ingested };
}

function silenceControl(h, action) {
  const tabs = h.controller.chromeApi.tabs;
  const send = tabs.sendMessage;
  tabs.sendMessage = (id, message) => message.action === action
    ? new Promise(() => {}) : send(id, message);
}

async function harness({ initialMode = 'full', document = true, bridgeFirst = false } = {}) {
  const local = { [CONSENT_STORAGE_KEY]: {
    schema: 'ofca-consent/v2', mode: initialMode, resume_mode: initialMode === 'paused' ? 'full' : null,
    policy_revision: '1', updated_at: null, authorization_event_id: crypto.randomUUID(),
    consent_epoch: crypto.randomUUID(),
  } };
  const scripts = [];
  const messages = [];
  const delivered = [];
  const listeners = new Map();
  const bridgeMessages = event();
  let controller;
  let authorized = true;
  let hookContext;
  let bridgeContext;
  let hookStatusEnabled = true;
  let tabPresent = false;
  const posts = [];
  class Socket {
    constructor() { this.readyState = 1; this.listeners = new Map(); }
    addEventListener(name, fn) { this.listeners.set(name, fn); }
    removeEventListener(name) { this.listeners.delete(name); }
    emit(id) { this.listeners.get('message')?.({ data: JSON.stringify(frame(id)) }); }
  }
  class Xhr { open() {} send() {} addEventListener() {} }
  const window = {
    location: { origin: 'https://onlyfans.com', href: 'https://onlyfans.com/my/chats' },
    WebSocket: Socket, history: {},
    fetch: async () => new Response(JSON.stringify({ id: 'creator-a' })),
    addEventListener(name, fn) {
      if (!listeners.has(name)) listeners.set(name, new Set());
      listeners.get(name).add(fn);
    },
    removeEventListener(name, fn) { listeners.get(name)?.delete(fn); },
    postMessage(data) {
      posts.push(structuredClone(data));
      if (!hookStatusEnabled && data.action === 'status') return;
      queueMicrotask(() => {
        for (const fn of [...(listeners.get('message') ?? [])]) {
          fn({ data: structuredClone(data), source: window, origin: window.location.origin });
        }
      });
    },
  };
  let permission = true;
  const chromeApi = {
    runtime: { id: 'synthetic', onMessage: event() },
    storage: { local: {
      async get(keys) { return Object.fromEntries(keys.filter((key) => key in local).map((key) => [key, structuredClone(local[key])])); },
      async set(update) { Object.assign(local, structuredClone(update)); },
      async remove(keys) { for (const key of keys) delete local[key]; },
    }, onChanged: event() },
    permissions: { onAdded: event(), onRemoved: event(), async contains() { return permission; },
      async remove() { permission = false; return true; } },
    scripting: {
      async executeScript({ world, files, func, args }) {
        if (!hookContext || !bridgeContext) return [];
        if (func) {
          assert.equal(world, 'ISOLATED');
          bridgeContext.args = args;
          vm.runInContext(`(${func})(...args)`, bridgeContext);
        } else if (world === 'MAIN') {
          hookContext.__OFCA_CAPTURE_MODE__ = files[0].match(/mode-(\w+)/u)[1]; vm.runInContext(bundles[0], hookContext);
        } else vm.runInContext(bundles[1], bridgeContext);
        await flush();
        return [{ frameId: 0, documentId: 'document-a' }];
      },
      async getRegisteredContentScripts() { return structuredClone(scripts); },
      async registerContentScripts(next) { scripts.push(...structuredClone(next)); },
      async unregisterContentScripts() { scripts.length = 0; },
    },
    tabs: {
      async query() { return tabPresent ? [{ id: 1 }] : []; },
      async sendMessage(_id, message) {
        messages.push(structuredClone(message));
        return new Promise((resolve) => {
          let handled = false;
          for (const fn of bridgeMessages.listeners) handled = fn(message, {}, resolve) === true || handled;
          if (!handled) queueMicrotask(() => resolve(undefined));
        });
      },
      async reload() { assert.fail('unexpected reload'); },
    },
  };
  const options = {
    chromeApi, runtime: { async start() {}, async suspend() {} },
    adapter: { async loadBrainBinding() {}, async clearBrainBinding() {} },
    provisioningIdentityBridge: { register() {}, async clearContexts() {} },
    previewMetrics: { async record() {}, async summary() { return {}; }, async clear() {}, async prune() {} },
    clearLocalData: async () => {}, isConnected: () => true,
    activeModeAuthorization: { async authorizeTransition() { return true; }, async authorizeResume() { return true; },
      async reconcileActiveMode() { return authorized; } },
  };
  async function restart() {
    chromeApi.runtime.onMessage.listeners.length = 0;
    controller = new ConsentController(options);
    await controller.initialize();
    await flush();
    return controller;
  }
  const sender = { id: 'synthetic', frameId: 0, tab: { id: 1 }, url: window.location.href };
  const common = { window, URL, TextEncoder, TextDecoder, crypto, structuredClone,
    AbortController, DOMException, setTimeout, clearTimeout, console };
  async function install() {
    tabPresent = true;
    hookContext = vm.createContext({ ...common, location: window.location, XMLHttpRequest: Xhr,
      __OFCA_CAPTURE_MODE__: initialMode === 'preview' ? 'preview' : 'full' });
    if (!bridgeFirst) vm.runInContext(bundles[0], hookContext);
    await installBridge();
    if (bridgeFirst) { vm.runInContext(bundles[0], hookContext); await flush(); }
    await window.fetch('/api2/v2/users/me');
    await flush();
  }
  async function installBridge() {
    bridgeContext = vm.createContext({ ...common, chrome: { runtime: {
      id: 'synthetic', onMessage: bridgeMessages, lastError: null,
      sendMessage(message, callback) {
        if (message.type === 'ofca.capture.context.query') {
          callback({ ok: true, consent_epoch: controller.state.consent_epoch });
          return;
        }
        if (message.type === 'ofca.capture.delivery' || message.type === 'ofca.preview.observation'
          || message.type.startsWith('ofca.provisioning.identity.')) {
          delivered.push(structuredClone(message)); callback({ ok: true }); return;
        }
        let handled = false;
        for (const fn of chromeApi.runtime.onMessage.listeners) handled = fn(message, sender, callback) === true || handled;
        if (!handled) callback({ ok: false });
      },
    } } });
    vm.runInContext(bundles[1], bridgeContext);
    await flush();
  }
  await restart();
  if (document) await install();
  return { get controller() { return controller; }, window, delivered, posts, messages, scripts, local, restart, install,
    restorePermission() { permission = true; },
    installBridge,
    invalidateBridge(keepId = false) {
      // The old isolated world still sees window messages after losing its runtime.
      bridgeMessages.listeners.length = 0;
      if (!keepId) bridgeContext.chrome.runtime.id = undefined;
      bridgeContext.chrome.runtime.sendMessage = () => { throw Error('Extension context invalidated'); };
      return bridgeContext.__OFCA_CAPTURE_BRIDGE_CONTROLLER__;
    },
    authorize(value) { authorized = value; },
    oldHook() { hookStatusEnabled = false; },
    get hook() { return hookContext.__OFCA_PAGE_HOOK_CONTROLLER__; },
    captureIds: () => delivered.filter((m) => m.type === 'ofca.capture.delivery').map((m) => m.observation.record?.message_id),
    relay(data) { window.postMessage(data); },
  };
}

test('a bridge confirmed before the Full hook installs still arms the new document', async () => {
  const h = await harness({ bridgeFirst: true });
  new h.window.WebSocket('wss://ws2.onlyfans.com/ws').emit('late-hook');
  await flush();
  assert.deepEqual(h.captureIds(), ['late-hook']);
  assert.equal((await h.controller.status()).reload_required, false);
});

for (const keepId of [true, false]) test(`a replaced bridge cannot resume a paused hook with runtime ID ${keepId ? 'retained' : 'lost'}`, async t => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  const old = h.invalidateBridge(keepId);
  t.after(() => old.stop());
  await h.installBridge();
  socket.emit('current'); await flush();
  assert.deepEqual(h.captureIds(), ['current']);
  await h.controller.setMode('pause'); await flush();
  h.posts.length = 0;
  h.relay(control('status')); await flush();
  socket.emit('paused'); await flush();
  assert.deepEqual(h.captureIds(), ['current']);
  assert.equal(h.posts.some(m => m.status?.forwarding === false), true);
  assert.equal(h.posts.some(m => m.type === 'ofca.capture.observation'), false);
  assert.equal(h.posts.some(m => m.action === 'resume'), false);
});

test('pause after an update without a bridge silences the existing hook and keeps its socket', async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  h.invalidateBridge();
  await h.controller.setMode('pause'); await flush();
  socket.emit('paused'); await flush();
  assert.equal(h.posts.some(m => m.type === 'ofca.capture.observation'), false);
  await h.installBridge();
  await h.controller.setMode('resume'); await flush();
  socket.emit('resumed'); await flush();
  assert.deepEqual(h.captureIds(), ['resumed']);
});

test('RC5 soft pause keeps the original socket armed and forwards a later frame', async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  const constructor = h.window.WebSocket;
  socket.emit('before'); await flush();
  assert.deepEqual(h.captureIds(), ['before']);
  await h.controller.setMode('pause'); await flush();
  assert.equal(h.controller.allowsFullCapture(), false);
  await assert.rejects(h.controller.captureScope.run(() => assert.fail('paused scope admitted capture')));
  assert.equal(h.window.WebSocket, constructor);
  assert.equal(h.scripts.length, 2);
  assert.equal((await h.controller.status()).reload_required, false);
  await h.controller.setMode('resume'); await flush();
  socket.emit('after'); await flush();
  assert.deepEqual(h.captureIds(), ['before', 'after']);
  assert.equal((await h.controller.status()).reload_required, false);
});

test('privacy drops paused bridge posts without buffering or flushing on resume', async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  socket.emit('sample'); await flush();
  const observation = h.posts.find((m) => m.type === 'ofca.capture.observation');
  assert.ok(observation);
  await h.controller.setMode('pause'); await flush();
  const count = h.delivered.length;
  socket.emit('paused-socket');
  h.relay({ ...observation, observation: { ...observation.observation,
    record: { ...observation.observation.record, message_id: 'paused-bridge' } } });
  await flush();
  assert.equal(h.delivered.length, count, 'zero bridge posts during pause');
  await h.controller.setMode('resume'); await flush();
  socket.emit('resumed'); await flush();
  assert.deepEqual(h.captureIds(), ['sample', 'resumed'], 'paused content never flushes');
});

test('forged page resume cannot deliver captures through a paused bridge or flush them later', async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  await h.controller.setMode('pause'); await flush();
  const postsBefore = h.posts.length;
  h.relay(control('resume')); await flush();
  socket.emit('forged-resume'); await flush();
  assert.equal(h.posts.slice(postsBefore).some((m) => m.type === 'ofca.capture.observation'
    && m.observation.record?.message_id === 'forged-resume'), true,
    'the forged control rearms the page hook');
  assert.deepEqual(h.captureIds(), [], 'the paused bridge sends no capture delivery');
  await h.controller.setMode('resume'); await flush();
  socket.emit('legitimate-resume'); await flush();
  assert.deepEqual(h.captureIds(), ['legitimate-resume'], 'the paused frame never flushes');
});

test('silent pause permanently rejects Full delivery and never requests reload', async () => {
  const h = await harness();
  silenceControl(h, 'pause');
  await h.controller.setMode('pause'); await flush();
  assert.deepEqual(await workerCapture(h), {
    response: { ok: false, code: 'capture_disabled', retryable: false },
    contextCalls: 0, ingested: 0,
  });
  assert.equal(h.controller.allowsFullCapture(), false);
  assert.equal((await h.controller.status()).reload_required, false);
  let attempts = 0;
  const queue = new CaptureDeliveryQueue({ send: async () => {
    attempts += 1;
    return (await workerCapture(h)).response;
  } });
  await assert.rejects(queue.enqueue({ created_at_ms: Date.now(), type: 'ofca.capture.delivery' }),
    { code: 'capture_disabled' });
  await h.controller.setMode('resume'); await flush();
  assert.equal(attempts, 1, 'the rejected delivery never retries after resume');
});

test('silent Full to Preview stop rejects Full delivery and never requests reload', async () => {
  const h = await harness();
  silenceControl(h, 'stop');
  await h.controller.setMode('preview'); await flush();
  assert.deepEqual(await workerCapture(h), {
    response: { ok: false, code: 'capture_disabled', retryable: false },
    contextCalls: 0, ingested: 0,
  });
  assert.equal(h.controller.allowsFullCapture(), false);
  assert.equal((await h.controller.status()).reload_required, false);
});

test('worker restart reconciles stopped and live documents without reload', async () => {
  const h = await harness();
  assert.equal((await h.controller.status()).reload_required, false);
  await h.controller.setMode('pause'); await flush();
  await h.restart();
  assert.equal((await h.controller.status()).reload_required, false);
  h.relay(control('stop')); await flush();
  await h.restart();
  assert.equal((await h.controller.status()).reload_required, false);
});

test('status uses cached document facts without a slow status probe', async () => {
  const h = await harness(); h.oldHook();
  const start = performance.now();
  assert.equal((await h.controller.status()).reload_required, false);
  assert.ok(performance.now() - start < 1500);
});

for (const refusal of ['undefined', 'null', 'rejected']) test(`a legacy bridge with ${refusal} pause acknowledgement is stopped for privacy`, async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  const tabs = h.controller.chromeApi.tabs;
  const send = tabs.sendMessage;
  tabs.sendMessage = (id, message) => {
    if (message.action !== 'pause') return send(id, message);
    if (refusal === 'rejected') return Promise.reject(new Error('no_response'));
    return Promise.resolve(refusal === 'null' ? null : undefined);
  };
  await h.controller.setMode('pause'); await flush();
  const count = h.delivered.length;
  socket.emit('legacy-pause'); await flush();
  assert.equal(h.delivered.length, count);
  assert.equal((await h.controller.status()).reload_required, false);
});

test('capture suspension closes history before reporting and a paused restart starts no signer', async () => {
  const h = await harness();
  const order = [];
  const runtime = h.controller.runtime;
  runtime.history = {
    pause() { order.push('pause'); },
    async reportCaptureState() { order.push('report'); },
  };
  runtime.start = async () => { order.push('start'); };
  runtime.suspend = async () => { runtime.history = null; order.push('suspend'); };
  const pausing = h.controller.setMode('pause');
  assert.deepEqual(order.slice(0, 2), ['pause', 'report']);
  await pausing;
  await h.restart();
  assert.equal(h.controller.state.mode, 'paused');
  assert.equal(order.includes('start'), false);
  await h.controller.setMode('resume');
  assert.equal(order.filter(event => event === 'start').length, 1);
});

test('automatic Full pause and a new paused document keep forwarding closed', async () => {
  const h = await harness(); h.authorize(false);
  await h.controller.reconcile(); await flush();
  assert.equal(h.scripts.length, 2);
  assert.equal(h.controller.allowsFullCapture(), false);
  const fresh = await harness({ initialMode: 'paused' });
  new fresh.window.WebSocket('wss://ws2.onlyfans.com/ws').emit('paused-new-document');
  await flush();
  assert.deepEqual(fresh.delivered, []);
  assert.equal((await fresh.controller.status()).reload_required, false);
});

test('policy revision validation soft pauses an installed Full hook across restart', async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  h.local[CONSENT_STORAGE_KEY].policy_revision = 'older';
  await h.restart();
  assert.equal(h.controller.state.mode, 'paused');
  assert.equal(h.scripts.length, 2);
  assert.equal((await h.controller.status()).reload_required, false);
  socket.emit('paused-policy'); await flush();
  assert.deepEqual(h.captureIds(), []);
  await h.controller.setMode('resume'); await flush();
  socket.emit('resumed-policy'); await flush();
  assert.deepEqual(h.captureIds(), ['resumed-policy']);
});

test('status never turns a silent document into a reload request', async () => {
  const h = await harness();
  const tabs = h.controller.chromeApi.tabs;
  const send = tabs.sendMessage;
  tabs.query = async () => [{ id: 1 }, { id: 2 }];
  tabs.sendMessage = (id, message) => id === 2 ? Promise.resolve(null) : send(id, message);
  assert.equal((await h.controller.status()).reload_required, false);
});

test('Full epoch replacement refreshes identity without stopping the socket', async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  const before = h.controller.state.consent_epoch;
  h.messages.length = 0;
  await h.controller.setMode('full', { evidenceEventId: crypto.randomUUID() }); await flush();
  assert.notEqual(h.controller.state.consent_epoch, before);
  assert.ok(h.messages.some((m) => m.action === 'refresh_identity'));
  assert.ok(!h.messages.some((m) => m.action === 'stop'));
  socket.emit('new-epoch'); await flush();
  assert.deepEqual(h.captureIds(), ['new-epoch']);
  assert.equal(h.delivered.find((m) => m.type === 'ofca.capture.delivery').consent_epoch, h.controller.state.consent_epoch);
});

test('resume reopens identity observation while the binding is being recovered', async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  await h.controller.setMode('pause');
  h.controller.adapter.loadBrainBinding = async () => { throw new Error('binding_pending'); };
  const status = await h.controller.setMode('resume'); await flush();
  assert.equal(status.reload_required, false);
  assert.equal(h.controller.phase, 'identity');
  assert.equal(h.controller.allowsFullCapture(), false);
  assert.equal(h.scripts[0].id, 'ofca-identity-main');
  assert.ok(h.delivered.some((m) => m.type === 'ofca.provisioning.identity.update'));
  h.controller.adapter.loadBrainBinding = async () => {};
  await h.controller.reconcile(); await flush();
  socket.emit('recovered'); await flush();
  assert.deepEqual(h.captureIds(), ['recovered']);
});

for (const transition of ['revoked', 'off']) {
  test(`hard transition ${transition} stops the hook and permits a fresh attachment`, async () => {
    const h = await harness({ initialMode: transition === 'full' ? 'preview' : 'full' });
    const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
    if (transition === 'off') await h.controller.deleteLocalData();
    else if (transition === 'account') {
      h.controller.storageListener({ active_account_partition_v5: { oldValue: 'partition-a', newValue: 'partition-b' } }, 'session');
      await h.controller.status();
    } else await h.controller.setMode(transition);
    await flush(); socket.emit('stopped'); await flush();
    assert.equal(h.hook, undefined);
    assert.deepEqual(h.captureIds(), []);
    h.restorePermission();
    if (['off', 'revoked'].includes(transition)) await h.controller.setMode('full');
    assert.equal((await h.controller.status()).reload_required, false);
  });
}

test('a queued account switch stays hard when followed by a Full epoch replacement', async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  h.controller.storageListener({ active_account_partition_v5: {
    oldValue: 'partition-a', newValue: 'partition-b',
  } }, 'session');
  await h.controller.setMode('full', { evidenceEventId: crypto.randomUUID() });
  await flush(); socket.emit('retired-account'); await flush();
  assert.deepEqual(h.captureIds(), []);
  assert.equal((await h.controller.status()).reload_required, false);
});

test(`first partition keeps observed identity and socket; replacement still fences the old account`, async () => {
  const h = await harness();
  const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  const hook = h.hook;
  h.messages.length = 0;
  h.controller.storageListener({ active_account_partition_v5: { newValue: 'partition-a' } }, 'session');
  await flush();
  h.controller.storageListener({ active_account_partition_v5: { oldValue: 'partition-a', newValue: 'partition-a' } }, 'session');
  await flush();
  socket.emit('first-bound-observation'); await flush();
  assert.equal(h.hook, hook);
  assert.equal(h.messages.some((message) => message.action === 'reset_identity'), false);
  assert.deepEqual(h.captureIds(), ['first-bound-observation']);
  h.controller.storageListener({ active_account_partition_v5: { oldValue: 'partition-a', newValue: 'partition-b' } }, 'session');
  await h.controller.status(); await flush();
  socket.emit('retired-account-observation'); await flush();
  assert.equal(h.messages.some((message) => message.action === 'reset_identity'), true);
  assert.deepEqual(h.captureIds(), ['first-bound-observation']);
  assert.equal((await h.controller.status()).reload_required, false);
});

test('Full to Preview and back reuses the same socket while each mode keeps its delivery boundary', async () => {
  const h = await harness(); const socket = new h.window.WebSocket('wss://ws2.onlyfans.com/ws');
  const constructor = h.window.WebSocket; const hook = h.hook;
  await h.controller.setMode('preview'); await flush(); socket.emit('preview-only'); await flush();
  assert.equal(h.hook, hook); assert.equal(h.window.WebSocket, constructor); assert.equal(h.hook.mode, 'preview');
  assert.deepEqual(h.captureIds(), []);
  await h.controller.setMode('full'); await flush(); socket.emit('full-current'); await flush();
  assert.equal(h.hook, hook); assert.equal(h.window.WebSocket, constructor); assert.equal(h.hook.mode, 'full');
  assert.deepEqual(h.captureIds(), ['full-current']);
});
