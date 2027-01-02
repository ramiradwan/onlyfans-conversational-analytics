import test from 'node:test';
import { identityNavigation } from '../test-fixtures/identity-navigation.mjs';
import assert from 'node:assert/strict';
import { createCompanionClient, CONNECTION_BLOCKS, PAIRING_PORT_NAME } from '../runtime/companion-client.mts';
import { affectsSurface, createConnectionRecovery, CONNECTION_COOLDOWN_MS, CONNECTION_RECOVERY_KEY } from '../runtime/recovery-backoff.mts';
import { fixturePrivateJwk, vector } from '../test-fixtures/pairing/vendored-vector.mjs';
import { DESKTOP_NOISE_KEY, PlainNoise, desktopWire } from '../test-fixtures/pairing/channel-desktop.mjs';
import { COMPANION_CLOSE_REASONS, CompanionChannelError, CompanionOfflineError } from '../transport/companion-channel.mts';
import { PROVISIONING_IDENTITY_STORAGE_KEY } from '../transport/provisioning-contexts.mts';
import { ReadOnlyAgentWebSocketClient } from '../transport/read-only-agent-websocket.mts';
import { lp, unb64u } from '../transport/pairing-contract.mts';

const tick = () => new Promise((resolve) => setImmediate(resolve));
// Key digests finish off the event loop, so wait for the state and not a number of turns.
async function until(predicate) {
  const deadline = performance.now() + 5000;
  while (!await predicate() && performance.now() < deadline) await tick();
  assert.ok(await predicate(), 'controlled phase reached');
}
const deferred = () => { let resolve; const promise = new Promise((done) => { resolve = done; }); return { promise, resolve }; };
const key = await crypto.subtle.importKey('jwk', fixturePrivateJwk(vector.fixture_labels.agent_identity_key, vector.request.agent_identity_jwk), { name: 'ECDSA', namedCurve: 'P-256' }, false, ['sign']);
const publicKey = await crypto.subtle.importKey('jwk', vector.request.agent_identity_jwk, { name: 'ECDSA', namedCurve: 'P-256' }, false, ['verify']);
const ACCOUNT = vector.detected_account_id;
const STORAGE_KEY = Buffer.alloc(32, 7).toString('base64');

async function capacityHarness() {
  const waits = new Map();
  let timerId = 0, busy = true, attempts = 0;
  const scheduler = { setTimeout(callback, delay) { const id = ++timerId; waits.set(id, { callback, delay }); return id; },
    clearTimeout(id) { waits.delete(id); } };
  const h = harness({ scheduler });
  await h.client.adapter.loadBrainBinding();
  const channel = h.channels[0], rpc = channel.rpc.bind(channel);
  const capacity = Object.assign(new Error('companion_session_refused'), { code: 'companion_session_refused',
    diagnostic: { cause: 'rpc_capacity', pendingRpcs: 8, abandonedRpcs: 0, queuedSends: 0 } });
  channel.rpc = async (...args) => {
    attempts++;
    if (busy) throw capacity;
    return rpc(...args);
  };
  return { ...h, channel, capacity, waits, get attempts() { return attempts; }, release() { busy = false; },
    rotate(controls = {}) { return h.client.adapter.saveReconnectAuthTicket({ creatorAccountId: ACCOUNT,
      authTicket: 'reconnect-fixture', configAuthTicket: 'config-fixture' }, controls); },
    retry() {
      const entry = [...waits].find(([, value]) => value.delay === 25);
      assert.ok(entry, 'capacity wait is scheduled');
      waits.delete(entry[0]); entry[1].callback();
    } };
}

for (const invalidation of ['abort', 'binding', 'channel', 'generation']) {
  test('credential capacity wait rejects stale work after ' + invalidation, async () => {
    const h = await capacityHarness(), controller = new AbortController();
    let current = true;
    try {
      let settled = false;
      const rotation = h.rotate({ signal: controller.signal, assertCurrent() { assert.ok(current); } });
      void rotation.then(() => { settled = true; }, () => { settled = true; });
      await tick();
      assert.equal(settled, false, 'local capacity must not fail credential persistence immediately');
      if (invalidation === 'abort') controller.abort();
      if (invalidation === 'binding') h.client.invalidate();
      if (invalidation === 'channel') h.channel.close();
      if (invalidation === 'generation') current = false;
      h.release(); h.retry();
      await assert.rejects(rotation);
      assert.equal(h.attempts, 1);
      assert.equal(h.client.credentialRotation.completed, 0);
    } finally { h.client.invalidate(); }
  });
}

test('credential capacity wait expires without admitting another RPC', async (t) => {
  let time = 0;
  t.mock.method(performance, 'now', () => time);
  const h = await capacityHarness();
  try {
    let settled = false;
    const rotation = h.rotate();
    void rotation.then(() => { settled = true; }, () => { settled = true; });
    await tick();
    assert.equal(settled, false);
    time = 10_000;
    h.release(); h.retry();
    await assert.rejects(rotation, error => error === h.capacity);
    assert.equal(h.attempts, 1);
  } finally { h.client.invalidate(); }
});

test('credential rotation never retries a dispatched refusal or ambiguous failure', async () => {
  for (const diagnostic of [undefined, { cause: 'rpc_timeout' }, { cause: 'rpc_backlog' }, { cause: 'send_failed' }]) {
    const h = harness();
    try {
      await h.client.adapter.loadBrainBinding();
      let calls = 0;
      const error = Object.assign(new Error('session_request_refused'), { diagnostic });
      h.channels[0].rpc = async () => { calls++; throw error; };
      await assert.rejects(h.client.adapter.saveReconnectAuthTicket({ creatorAccountId: ACCOUNT }), value => value === error);
      assert.equal(calls, 1);
    } finally { h.client.invalidate(); }
  }
});

test('facade diagnostics retain closed local causes without arbitrary text', async () => {
  for (const [input, expected] of [
    ['Session establishment timed out', 'session_timeout'],
    ['Agent reconnect credential could not be stored', 'credential_store_failed'],
    ['Session identity conflict', 'identity_conflict'],
    ['unauthorized', 'unauthorized'],
    ['private-message-token', 'other'],
  ]) {
    const h = harness();
    await h.client.adapter.loadBrainBinding();
    const socket = h.client.webSocketFactory();
    for (let i = 0; i < 20 && socket.readyState !== 1; i++) await tick();
    socket.close(4008, input);
    const closed = h.client.diagnosticEvents.find((entry) => entry.event === 'facade-close');
    h.client.invalidate();
    assert.equal(closed.reason, expected);
    assert.equal(closed.code, 4008);
    assert.doesNotMatch(JSON.stringify(h.client.diagnosticEvents), /private-message-token/);
  }
});

test('a clock correction caps the saved connection wait once across polls and restarts', async () => {
  for (const pollFirst of [true, false]) {
    let time = 1_800_000_000_000;
    const storage = area();
    const restart = () => createConnectionRecovery({ storage, now: () => time, random: () => 0.5 });
    await restart().reserve();
    time -= 30 * 86_400_000;
    if (pollFirst) assert.equal(await restart().retryAfterMs(), CONNECTION_COOLDOWN_MS);
    else await assert.rejects(restart().reserve(), { code: 'companion_recovery_backoff', retryAfterMs: CONNECTION_COOLDOWN_MS });
    time += CONNECTION_COOLDOWN_MS - 1;
    assert.equal(await restart().retryAfterMs(), 1);
    await assert.rejects(restart().reserve(), { code: 'companion_recovery_backoff', retryAfterMs: 1 });
    time++;
    await restart().reserve();
    assert.equal(storage.values[CONNECTION_RECOVERY_KEY].attempts, 2);
  }
});

test('offline retry steps survive worker loss and only focus can advance a long wait', async () => {
  let time = 10_000;
  let chromeApi;
  for (const delay of [1000, 2000, 4000, 8000, 16000, 45000, 45000]) {
    const h = harness({ offline: true, chromeApi, now: () => time });
    chromeApi = h.chrome;
    await assert.rejects(h.client.adapter.loadBrainBinding(), CompanionOfflineError);
    const saved = h.chrome.storage.local.values[CONNECTION_RECOVERY_KEY];
    assert.equal(saved.attempts, 0);
    assert.equal(saved.next_attempt_at, time + delay);
    await assert.rejects(h.client.adapter.loadBrainBinding(), { code: 'companion_recovery_backoff' });
    assert.equal(h.stats.networks, 1);
    time += delay;
  }
  time -= 45000;
  const h = harness({ chromeApi, now: () => time });
  time += 4999;
  assert.equal(await h.client.adapter.retryOnFocus(), false);
  time++;
  assert.equal(await h.client.adapter.retryOnFocus(), true);
  await Promise.all([h.client.adapter.loadBrainBinding(), h.client.adapter.loadBrainBinding()]);
  assert.equal(h.stats.networks, 1);
  assert.equal(await h.client.adapter.retryOnFocus(), false);
  h.client.invalidate();
});

test('offline failures preserve charged attempts and stale completions cannot relax a cooldown', async () => {
  let time = 10_000;
  const storage = area();
  const r = createConnectionRecovery({ storage, now: () => time, random: () => 0.5 });
  const charge = async () => {
    time += await r.retryAfterMs();
    return r.reserve();
  };
  for (let i = 0; i < 3; i++) await charge();
  const offline = await charge();
  await offline(() => true);
  assert.equal(storage.values[CONNECTION_RECOVERY_KEY].attempts, 3);
  const stale = await charge();
  assert.equal(storage.values[CONNECTION_RECOVERY_KEY].attempts, 4);
  await charge();
  const final = await charge();
  await stale(() => true);
  await final(() => false);
  assert.equal(await r.onFocus(() => true), false);
  assert.equal(await r.retryAfterMs(), CONNECTION_COOLDOWN_MS);
  const later = await charge();
  await later(() => true);
  assert.equal(storage.values[CONNECTION_RECOVERY_KEY].attempts, 0);
  time -= 50_000;
  assert.equal(await r.retryAfterMs(), 1000);
  time += 1000;
  const superseded = await r.reserve();
  await r.stable();
  await superseded(() => true);
  assert.equal(await r.retryAfterMs(), 0);
});

test('recovery bookkeeping alone does not refresh surfaces', () => {
  const internal = { [CONNECTION_RECOVERY_KEY]: {} };
  assert.equal(affectsSurface(internal, 'local'), false);
  assert.equal(affectsSurface({ ...internal, consent: {} }, 'local'), true);
  assert.equal(affectsSurface({ consent: {} }, 'session'), false);
});

test('an unreadable connection record starts a fresh retry sequence', async () => {
  const storage = area();
  storage.values[CONNECTION_RECOVERY_KEY] = { schema: 'unknown', attempts: 4, next_attempt_at: 'bad' };
  const recovery = createConnectionRecovery({ storage, now: () => 100, random: () => 0.5 });
  assert.equal(await recovery.retryAfterMs(), 0);
  await recovery.reserve();
  assert.equal(storage.values[CONNECTION_RECOVERY_KEY].attempts, 1);
  assert.equal(await recovery.retryAfterMs(), 1_000);
});

test('three Full worker starts and surface signals reserve only one attempt each', async () => {
  let time = 1_800_000_000_000, chromeApi;
  const scheduler = { setTimeout() { return 1; }, clearTimeout() {} };
  for (let worker = 1; worker <= 3; worker++) {
    const h = harness({ chromeApi, now: () => time, scheduler });
    chromeApi = h.chrome;
    await Promise.all([h.client.adapter.loadBrainBinding(), h.client.adapter.loadBrainBinding(), h.client.ensureControl()]);
    h.client.reportSurface({ schema: 'ofca-browser-surface/v2', capture: 'active' });
    await h.client.ensureControl();
    assert.equal(h.stats.networks, 1);
    assert.equal(h.chrome.storage.local.values.companion_recovery_v1.attempts, worker);
    h.client.invalidate();
    time += 5_000;
  }
});

test('reading settings after a disconnect does not wake the connection again', async () => {
  const h = harness({ offline: true, now: () => 1_000 });
  await assert.rejects(h.client.adapter.loadBrainBinding(), CompanionOfflineError);
  let attempts = 0;
  const remove = h.client.adapter.onWake(() => {
    attempts++;
    void h.client.adapter.loadBrainBinding().catch(() => undefined);
  });
  const read = () => h.chrome.runtime.onMessage.listeners[0]({ type: 'ofca.ui.snapshot' });
  let changes = 0;
  const unsubscribe = h.client.subscribe(() => {
    if (++changes < 5) read();
  });
  read();
  await tick();
  unsubscribe();
  remove();
  assert.equal(changes, 0);
  assert.equal(attempts, 0);
  assert.equal(h.client.captureControlOwner(), 'offline');
});

test('worker wake subscriptions retain message and tab wakes plus the minute alarm', () => {
  const h = harness();
  let wakes = 0;
  const alarms = [];
  h.chrome.alarms.create = (name, options) => alarms.push({ name, options });
  const remove = h.client.adapter.onWake(() => { wakes++; });
  const events = [h.chrome.runtime.onStartup, h.chrome.runtime.onInstalled,
    h.chrome.runtime.onMessage, h.chrome.tabs.onUpdated];
  const receive = h.chrome.runtime.onMessage.listeners[0];
  assert.equal(receive({ type: 'ofca.browser.focus' }), undefined);
  assert.equal(receive({ type: 'ofca.ui.status' }), undefined);
  assert.equal(receive({ type: 'ofca.ui.snapshot' }), undefined);
  assert.equal(wakes, 0);
  for (const source of events) source.listeners[0]({ type: 'activity' });
  assert.equal(wakes, 4);
  assert.deepEqual(alarms, [], 'registering a warm runtime must not reset the existing minute alarm');
  h.chrome.alarms.onAlarm.listeners[0]({ name: 'unrelated' });
  assert.equal(wakes, 4);
  h.chrome.alarms.onAlarm.listeners[0]({ name: 'ofca-agent-reconcile' });
  assert.equal(wakes, 5);
  remove();
  assert.ok([...events, h.chrome.alarms.onAlarm].every((source) => source.listeners.length === 0));
});
function event() { const listeners = []; return { listeners, addListener(fn) { listeners.push(fn); }, removeListener(fn) { const i = listeners.indexOf(fn); if (i >= 0) listeners.splice(i, 1); } }; }
function area() { const values = {}; return { values, async get(keys) { return Object.fromEntries(keys.filter((key) => Object.hasOwn(values, key)).map((key) => [key, values[key]])); }, async set(update) { Object.assign(values, structuredClone(update)); }, async remove(keys) { for (const key of keys) delete values[key]; } }; }

function harness({ offline = false, detectedAccountId = null, full = true, hasPermission, rejectChannel, accountGate = null, channelGate = null, unsealGate = null, wrongPin = false, malformed = false, chromeApi = null, refusal = null, now = Date.now, scheduler = null, enforcePairing = false, channelCloseReason = null, surfaceFailures = 0, readFullPresentationIntent = null, intentUnsupported = false, readCaptureControlStatus = null, onCaptureControl = null } = {}) {
  const stats = { stores: 0, snow: 0, networks: 0, cancel: 0, forget: 0, proofValid: false, closedStores: 0 }, channels = [];
  const chrome = chromeApi ?? { runtime: { id: 'a'.repeat(32), getURL: (path) => `chrome-extension://${'a'.repeat(32)}/${path}`, onConnect: event(), onStartup: event(), onInstalled: event(), onMessage: event() }, storage: { local: area(), session: area() }, tabs: { onUpdated: event(), onCreated: event(), onRemoved: event() }, alarms: { onAlarm: event(), async create() {} } };
  let enabled = full, account = ACCOUNT, paired = true, pairingWait, remainingSurfaceFailures = surfaceFailures, accountReads = 0;
  const pairingStore = {
    async identity() { return { privateKey: key }; }, async status() { return { paired }; },
    async savedPairing() { return paired ? 'fixture-pin' : null; },
    async begin() { return { requestId: 'request-one', deadline: Math.floor(Date.now() / 1000) + 300, request: vector.request }; },
    async channelKey() { return new Uint8Array(32); },
    async acceptOffer(_requestId, _frame, { channelPeerKey }) {
      assert.deepEqual(channelPeerKey, DESKTOP_NOISE_KEY);
      return { confirm: vector.confirm, comparisonCode: vector.expected.comparison_code };
    },
    async cancel() { stats.cancel++; }, async forget({ expectedToken, signal, assertCurrent } = {}) {
      signal?.throwIfAborted(); assertCurrent?.();
      if (expectedToken !== undefined && (expectedToken !== 'fixture-pin' || !paired)) throw Error('pairing_changed');
      paired = false; stats.forget++;
    }, close() { stats.closedStores++; },
  };
  const client = createCompanionClient({ chromeApi: chrome, allowsFull: () => enabled, detectedAccountId: async () => {
    if (accountGate && ++accountReads === 1) await accountGate.promise;
    return detectedAccountId ? detectedAccountId() : account;
  },
    now, scheduler, hasPermission, random: () => 0.5, readFullPresentationIntent, readCaptureControlStatus, onCaptureControl,
    accountDatabaseName: async (id) => `encrypted-account-${id}`, storeFactory: async () => { stats.stores++; return pairingStore; },
    loadSnow: async () => { stats.snow++; return { SnowSession: PlainNoise, generateStaticKeypair() { return new Uint8Array(64); } }; },
    loadTrust: async () => ({}),
    wireFactory: async (url, { signal }) => {
      assert.equal(url, 'ws://127.0.0.1:17871/ws/agent/pairing');
      if (refusal === 'unreachable') throw new Error('companion_session_refused');
      return desktopWire({ signal, answer: (message) => {
        if (message.type === 'pair.request') return vector.offer;
        if (refusal) return vector.result;
        pairingWait = deferred();
        return pairingWait.promise;
      }, frame: (number, bytes, wire) => {
        if (number === refusal?.frame) wire.close(refusal.reason);
        return bytes;
      } });
    },
    channelFactory: async (options) => {
      stats.networks++; assert.equal(options.url, 'ws://127.0.0.1:17871/ws/agent');
      if (rejectChannel) throw rejectChannel();
      if (offline) throw new CompanionOfflineError();
      if (enforcePairing && !paired && options.requestId === undefined) {
        throw new Error('pairing_state_refused');
      }
      if (enforcePairing && options.requestId !== undefined) paired = true;
      const index = stats.networks, closeListeners = [], rpcCalls = [], documents = [];
      const challenge = { challenge_id: crypto.randomUUID(), challenge: Buffer.alloc(32, 9).toString('base64url'), session_id: crypto.randomUUID(), expires_at: '2026-09-12T12:00:00Z' };
      const channel = { identity: { ...vector.expected.identity, pairing_id: vector.offer.pairing_id, ...(wrongPin ? { creator_account_id: 'other' } : {}) }, closed: false, rpcCalls, documents,
        closeReason: channelCloseReason,
        close() { if (this.closed) return; this.closed = true; for (const fn of closeListeners) fn(); },
        onClose(fn) { closeListeners.push(fn); }, onControl(fn) { this.control = fn; }, onMessage(fn) { this.message = fn; return () => { this.message = null; }; },
        async send(document) { documents.push(document); },
        async rpc(method, params) {
          rpcCalls.push({ method, params });
          if (method === 'agent.challenge') return challenge;
          if (method === 'agent.authenticate') {
            const id = chrome.storage.local.values.agent_installation_id;
            stats.proofValid = await crypto.subtle.verify({ name: 'ECDSA', hash: 'SHA-256' }, publicKey, unb64u(params.signature), lp('OFCA-AGENT-REQUEST-V1', [challenge.session_id, challenge.challenge, 'POST', '/agent/session-ticket', 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855', 'agent-websocket', id, ACCOUNT, vector.offer.pairing_id, vector.expected.identity.installation_id]));
            return { creator_account_id: ACCOUNT, auth_ticket: `fresh-ticket-${index}`, storage_bootstrap: 'sealed-bootstrap' };
          }
          if (method === 'agent.storage.unseal') {
            if (unsealGate) await unsealGate.promise;
            return { schema: 'ofca-extension-storage-unlock/v1', creator_account_id: ACCOUNT, credential_kind: 'pairing', auth_ticket: `fresh-ticket-${index}`, storage_key_base64: STORAGE_KEY, ...(malformed ? { extra: true } : {}) };
          }
          if (method === 'agent.storage.rotate') return { schema: 'ofca-extension-storage-rotation/v1', storage_bootstrap: 'replacement-bootstrap' };
          if (method === 'agent.config.get') return { status: 304, etag: 'config-1', document: null };
          if (method === 'agent.surface.report') {
            if (remainingSurfaceFailures > 0) { remainingSurfaceFailures -= 1; throw new Error('surface_refused'); }
            return {};
          }
          if (method === 'agent.capture-control.status') return {};
          if (method === 'agent.presentation.intent') {
            if (intentUnsupported) throw Object.assign(new Error('unknown_method'), { code: 'unknown_method' });
            return {};
          }
          throw new Error('test_method_missing');
        },
      };
      channels.push(channel); options.signal.addEventListener('abort', () => channel.close(), { once: true });
      if (channelGate) await channelGate.promise;
      return channel;
    },
  });
  return { client, stats, channels, chrome, setFull(value) { enabled = value; }, setAccount(value) { account = value; client.invalidate(); },
    unpair() { paired = false; }, pairingResult() { pairingWait.resolve(JSON.stringify(vector.result)); } };
}

function recoveryHour(t, options) {
  let time = 0;
  const timers = new Set(), opens = [];
  const scheduler = {
    setTimeout(callback, delay) {
      const task = { callback, due: time + delay, delay };
      timers.add(task);
      return task;
    },
    clearTimeout(task) { timers.delete(task); },
  };
  const h = harness({ scheduler, now: () => time, ...options });
  const factory = new Proxy(h.client.webSocketFactory, {
    apply(target, receiver, args) {
      opens.push(time);
      return Reflect.apply(target, receiver, args);
    },
  });
  const transport = new ReadOnlyAgentWebSocketClient({
    extensionVersion: '1.0', creatorAccountId: ACCOUNT, authTicket: 'fixture-ticket',
    identity: { agentInstallationId: 'fixture', agentStreamId: crypto.randomUUID(), lastAcknowledgedSourceSeq: 0 },
    scheduler, monotonicNow: () => time, webSocketFactory: factory,
  });
  t.after(() => { transport.stop(); h.client.invalidate(); });
  async function hour() {
    const end = time + 3_600_000;
    await tick();
    for (;;) {
      const next = [...timers].sort((a, b) => a.due - b.due)[0];
      if (!next || next.due >= end) break;
      assert.ok(next.delay > 0, 'zero-delay retry');
      assert.ok(opens.length < 3601, 'socket storm');
      timers.delete(next);
      time = next.due;
      next.callback();
      await tick();
    }
    time = end;
  }
  return { ...h, transport, opens, timers, hour };
}

const blocked = {
  consent: () => ({ full: false }),
  permission: ready => ({ hasPermission: async () => ready() }),
  account: ready => ({ detectedAccountId: () => ready() ? ACCOUNT : null }),
  account_changed: ready => ({ detectedAccountId: () => ready() ? ACCOUNT : 'other' }),
};

test('every local connection refusal has an hour scenario', () => {
  assert.deepEqual(Object.keys(blocked).sort(), [...CONNECTION_BLOCKS].sort());
});

for (const [reason, setup] of Object.entries(blocked)) {
  test(`one hour blocked by ${reason} creates no sockets until the event`, async t => {
    let ready = false;
    const h = recoveryHour(t, setup(() => ready));
    const changes = h.chrome.storage.onChanged = event();
    const remove = h.client.adapter.onWake(() => h.transport.reconcileConnection());
    t.after(remove);
    h.transport.start();
    await h.hour();
    assert.deepEqual(h.opens, []);
    assert.equal(h.timers.size, 0);
    assert.equal(h.stats.networks, 0);
    if (reason !== 'account_changed') assert.equal(await h.client.adapter.bindingRetryAfterMs(false), null);
    ready = true;
    h.setFull(true);
    if (reason.startsWith('account')) {
      const update = { [PROVISIONING_IDENTITY_STORAGE_KEY]: {} };
      h.chrome.runtime.onMessage.listeners[0]({ type: 'ofca.provisioning.identity.update' });
      changes.listeners[0](update, 'local');
      changes.listeners[0]({}, 'session');
      await tick();
      assert.deepEqual(h.opens, []);
      changes.listeners[0](update, 'session');
    } else h.transport.reconcileConnection();
    await until(() => h.stats.networks === 1);
    assert.deepEqual(h.opens, [3_600_000]);
  });
}

test('an outstanding retry checks the account again before creating a socket', async t => {
  let account = ACCOUNT;
  const h = recoveryHour(t, { detectedAccountId: () => account, offline: true });
  h.transport.start();
  await tick();
  account = null;
  await h.hour();
  assert.deepEqual(h.opens, [0]);
  assert.equal(h.timers.size, 0);
  account = ACCOUNT;
  h.transport.reconcileConnection();
  await tick();
  assert.deepEqual(h.opens, [0, 3_600_000]);
});

test('one hour for every channel refusal uses the persisted pause', async t => {
  for (const reason of [...COMPANION_CLOSE_REASONS, 'future_unknown_reason']) {
    const h = recoveryHour(t, { rejectChannel: () => new CompanionChannelError(reason) });
    h.transport.start();
    await h.hour();
    assert.equal(h.opens.length, 66, reason);
    assert.equal(h.stats.networks, h.opens.length, reason);
    assert.deepEqual(h.opens.slice(0, 7), [0, 1000, 3000, 7000, 15000, 31000, 331000], reason);
  }
});

test('one hour with an unavailable app follows the offline schedule', async t => {
  const h = recoveryHour(t, { offline: true });
  h.transport.start();
  await h.hour();
  assert.deepEqual(h.opens.slice(0, 7), [0, 1000, 3000, 7000, 15000, 31000, 76000]);
  assert.equal(h.opens.length, 85);
});

test('one hour of failed reservation writes still gives every failure a pause', async t => {
  const h = recoveryHour(t, {});
  h.chrome.storage.local.set = async () => { throw Error('unavailable'); };
  h.transport.start();
  await h.hour();
  assert.equal(h.opens.length, 60);
  assert.equal(h.stats.networks, 0);
});

test('a late handshake failure keeps a positive pause across wakes', async () => {
  let time = 10_000;
  const recovery = createConnectionRecovery({ storage: area(), now: () => time, random: () => 0.5 });
  await recovery.reserve();
  time += 2000;
  assert.equal(await recovery.afterFailure(), 1000);
  await assert.rejects(recovery.reserve(), { code: 'companion_recovery_backoff', retryAfterMs: 1000 });
  time += 1000;
  assert.equal(await recovery.retryAfterMs(), 0);
  await recovery.reserve();
  assert.equal(await recovery.afterFailure(), 2000);
});

test('a clock correction caps an unreserved pause once', async () => {
  let time = 1_800_000_000_000;
  const recovery = createConnectionRecovery({ storage: area(), now: () => time });
  assert.equal(await recovery.afterFailure(), 1000);
  time -= 86_400_000;
  assert.equal(await recovery.retryAfterMs(), 1000);
  time += 1000;
  assert.equal(await recovery.retryAfterMs(), 0);
});

test('an account lost while opening suppresses retries until it returns', async t => {
  const channelGate = deferred();
  let account = ACCOUNT;
  const h = recoveryHour(t, { channelGate, detectedAccountId: () => account });
  h.transport.start();
  await until(() => h.stats.networks === 1);
  account = null;
  channelGate.resolve();
  await tick();
  assert.equal(h.timers.size, 0);
  await h.hour();
  assert.deepEqual(h.opens, [0]);
  account = ACCOUNT;
  h.transport.reconcileConnection();
  await until(() => h.stats.networks === 2);
  assert.deepEqual(h.opens, [0, 3_600_000]);
});

test('a different account between the socket check and handshake cannot take over the transport', async t => {
  let first = true;
  const h = recoveryHour(t, { detectedAccountId() {
    if (!first) return 'other';
    first = false;
    return ACCOUNT;
  } });
  h.transport.start();
  await h.hour();
  assert.deepEqual(h.opens, [0]);
  assert.equal(h.stats.networks, 0);
  assert.equal(h.timers.size, 0);
});

test('an invalidated account check cannot start a handshake', async () => {
  const accountGate = deferred(), h = harness({ accountGate });
  const pending = h.client.adapter.loadBrainBinding();
  h.client.invalidate();
  accountGate.resolve();
  await assert.rejects(pending);
  assert.equal(h.stats.networks, 0);
});

test('losing consent during admission stops the pending socket', async t => {
  const accountGate = deferred(), h = recoveryHour(t, { accountGate });
  h.transport.start();
  await tick();
  h.setFull(false);
  accountGate.resolve();
  await h.hour();
  assert.deepEqual(h.opens, []);
  assert.equal(h.timers.size, 0);
});

test('one hour with unavailable recovery storage stays on a positive pause', async t => {
  const h = recoveryHour(t, {});
  let reads = 0;
  h.chrome.storage.local.get = async () => { reads++; throw Error('unavailable'); };
  h.transport.start();
  await h.hour();
  assert.equal(h.opens.length, 0);
  assert.equal(reads, 60);
});

const parameterRequest = { schema: 'signing-parameter-request/v1', engine: 'onlyfans-sha1-checksum/v1',
  parameter_schema: 'local-packaged-signing-rule/v1', source_revision: 'frontend-A',
  catalog_sequence: 0, keyset_sequence: 0, object_sha256: null };

/** The connection next to the tabs that say who is signed in. */
function withTabs(options = {}) {
  let nav;
  const h = harness({ enforcePairing: true, detectedAccountId: () => nav.identity.currentAccountId(), ...options });
  nav = identityNavigation(h.chrome);
  h.chrome.storage.local.values = nav.local;
  h.chrome.storage.session.values = nav.session;
  nav.identity.onAnswer(account => h.client.keepFor(account));
  const tab = (id, kind = {}) => ({ ...nav.sender, tab: { id, ...kind }, documentId: `document-${id}` });
  return { h, nav, tab, end() { h.client.invalidate(); nav.identity.unregister(); } };
}
const OTHER_ACCOUNT = 'synthetic-other';

test('the connection outlasts other pages of its account and ends with a sign-out or another account', async () => {
  for (const ending of [null, OTHER_ACCOUNT]) {
    const { h, nav, tab, end } = withTabs();
    await nav.confirm(ACCOUNT, tab(1));
    await h.client.adapter.loadBrainBinding();
    await nav.confirm(ACCOUNT, tab(2));
    await nav.confirm(ACCOUNT, { ...tab(1), documentId: 'next-document' });
    await nav.reset(tab(2));
    nav.chromeApi.tabs.onRemoved.emit(2); await tick();
    assert.equal(h.client.connected, true);
    await nav.confirm(ending, tab(2));
    assert.equal(h.client.connected, false);
    end();
  }
});

test('a connection or a pairing that is under way ends when a page names another account', async () => {
  const gate = deferred();
  const first = withTabs({ channelGate: gate });
  await first.nav.confirm(ACCOUNT, first.tab(1));
  let ended = 0;
  first.h.client.adapter.loadBrainBinding().catch(() => { ended += 1; });
  await until(() => first.h.stats.networks === 1);
  await first.nav.confirm(OTHER_ACCOUNT, first.tab(2)); await tick();
  assert.equal(ended, 1);
  gate.resolve(); await tick();
  assert.equal(first.h.client.connected, false);
  first.end();

  const second = withTabs();
  second.h.unpair();
  await second.nav.confirm(ACCOUNT, second.tab(1));
  second.h.client.pair().catch(() => { ended += 1; });
  await until(async () => (await second.h.client.status()).state === 'compare');
  await second.nav.confirm(ACCOUNT, second.tab(2));
  assert.equal((await second.h.client.status()).state, 'compare');
  await second.nav.confirm(OTHER_ACCOUNT, second.tab(2)); await tick();
  assert.equal(ended, 2);
  second.end();
});

test('a sign-out ends the connection unless its account was asked for later in the same windows', async () => {
  const at = Date.now() - 1000, other = { incognito: true };
  for (const [named, signedOut, kind, kept] of [
    [at, at - 1, {}, true],
    [at, at, {}, true],
    [at, at + 1, {}, false],
    [at, undefined, {}, false],
    [undefined, at - 1, {}, false],
    [Date.now() + 60_000, at, {}, false],
    [at, at - 1, other, false],
  ]) {
    const { h, nav, tab, end } = withTabs();
    await nav.confirm(ACCOUNT, tab(1), { answered_at: named });
    await h.client.adapter.loadBrainBinding();
    await nav.confirm(null, tab(2, kind), { answered_at: signedOut });
    assert.equal(h.client.connected, kept, `named ${named}, signed out ${signedOut}`);
    end();
  }
});

test('the connection ends with the account when a page reports an earlier sign-out', async () => {
  for (const prior of [undefined, OTHER_ACCOUNT]) {
    const { h, nav, tab, end } = withTabs(), at = Date.now() - 1000;
    await nav.confirm(ACCOUNT, tab(1), { answered_at: at });
    await h.client.adapter.loadBrainBinding();
    if (prior === undefined) { nav.chromeApi.tabs.onRemoved.emit(1); await tick(); }
    assert.equal(h.client.connected, true);
    // The page heard this before it was shown.
    await nav.confirm(null, tab(2), { answered_at: at - 100, prior_account_id: prior });
    assert.equal(await nav.identity.currentAccountId(), null);
    assert.equal(h.client.connected, false);
    end();
  }
});

test('the connection stays while the account does, whatever order old answers come in', async () => {
  for (const restart of [false, true]) {
    let site = withTabs();
    const at = Date.now() - 1000;
    await site.nav.confirm(ACCOUNT, site.tab(1), { answered_at: at });
    await site.nav.confirm(ACCOUNT, site.tab(2), { answered_at: at - 150 });
    if (restart) {
      const { session } = site.nav;
      site.end(); site = withTabs();
      Object.assign(site.nav.session, session);
    }
    await site.h.client.adapter.loadBrainBinding();
    await site.nav.confirm(null, site.tab(3), { answered_at: at - 100 });
    assert.equal(await site.nav.identity.currentAccountId(), ACCOUNT);
    assert.equal(site.h.client.connected, true);
    site.end();
  }
});

test('an answer that is not from a page of the site never ends the connection', async () => {
  const { h, nav, tab, end } = withTabs();
  await nav.confirm(ACCOUNT, tab(1));
  await h.client.adapter.loadBrainBinding();
  await nav.confirm(OTHER_ACCOUNT, { ...tab(2), url: 'https://example.test/' });
  await nav.confirm(OTHER_ACCOUNT, tab(2), { extra: true });
  assert.equal(h.client.connected, true);
  end();
});

for (const order of ['hook-first', 'url-first']) {
  test(`same-document navigation preserves pairing admission, continuation and runtime subscription (${order})`, async () => {
    const { h, nav } = withTabs();
    await nav.confirm(ACCOUNT);
    nav.refresh = () => nav.confirm(ACCOUNT);
    const navigate = async () => {
      if (order === 'hook-first') await nav.confirm(ACCOUNT);
      nav.fence();
      assert.equal(await nav.identity.currentAccountId(), ACCOUNT);
    };
    await navigate(); h.unpair();
    const pairing = h.client.pair();
    while ((await h.client.status()).state !== 'compare') await tick();
    await navigate();
    h.pairingResult();
    assert.equal((await pairing).state, 'paired');
    const binding = await h.client.adapter.loadBrainBinding();
    await navigate();
    assert.equal(h.channels[0].closed, false);
    assert.equal((await h.client.adapter.loadBrainBinding()).creatorAccountId, binding.creatorAccountId);
    assert.equal(h.stats.networks, 1);
    assert.equal(h.client.diagnosticEvents.some(event => event.event === 'invalidate'), false);
    await nav.confirm(null);
    assert.equal(h.channels[0].closed, true, 'confirmed sign-out still closes the account-scoped runtime');
    h.client.invalidate(); nav.identity.unregister();
  });
}
const parameterContext = h => ({ creatorAccountId: ACCOUNT, installationId: vector.expected.identity.installation_id,
  agentInstallationId: h.chrome.storage.local.values.agent_installation_id,
  configAuthTicket: () => 'config-fixture', assertCurrent() {} });

test('old Brain parameter refusal keeps the admitted channel and ordinary config healthy', async () => {
  const h = harness();
  try {
    await h.client.adapter.loadBrainBinding();
    const channel = h.channels[0], rpc = channel.rpc.bind(channel);
    channel.rpc = (method, ...args) => method === 'agent.signing-rule.resolve'
      ? Promise.reject(Object.assign(new Error('Feature unavailable'), { code: 'unknown_method' })) : rpc(method, ...args);
    const result = await h.client.configAdapter.resolveSigningParameters(parameterRequest, { context: parameterContext(h) });
    assert.equal(result.status, 'unavailable');
    assert.equal(result.retry_after_ms, 300000);
    assert.equal(channel.closed, false);
    assert.equal((await h.client.configAdapter.fetchConfig({ creatorAccountId: ACCOUNT, authTicket: 'config-fixture',
      agentInstallationId: h.chrome.storage.local.values.agent_installation_id,
      currentEtag: null, currentConfigRevision: null, supportedSchemaVersions: ['2'] })).status, 304);
    assert.equal(h.stats.networks, 1);
  } finally { h.client.invalidate(); }
});

test('parameter resolver refuses pause before RPC and discards a result after channel replacement', async () => {
  const h = harness();
  try {
    await h.client.adapter.loadBrainBinding();
    const context = parameterContext(h), channel = h.channels[0];
    let calls = 0;
    const gate = deferred();
    channel.rpc = () => { calls++; return gate.promise; };
    h.setFull(false);
    await assert.rejects(h.client.configAdapter.resolveSigningParameters(parameterRequest, { context }));
    assert.equal(calls, 0);
    h.setFull(true);
    const pending = h.client.configAdapter.resolveSigningParameters(parameterRequest, { context });
    assert.equal(calls, 1);
    h.client.invalidate();
    gate.resolve({ schema: 'signing-parameter-resolution/v1', status: 'unavailable', reason: 'network',
      keyset: null, catalog: null, retry_after_ms: 1000 });
    await assert.rejects(pending);
    assert.equal(h.stats.networks, 1);
  } finally { h.client.invalidate(); }
});

test('tab creation and removal do not create companion runtime wake storms', () => {
  const h = harness({ full: false });
  let wakes = 0;
  const stop = h.client.adapter.onWake(() => { wakes += 1; });
  assert.equal(h.chrome.tabs.onUpdated.listeners.length, 1);
  assert.equal(h.chrome.tabs.onCreated.listeners.length, 0);
  assert.equal(h.chrome.tabs.onRemoved.listeners.length, 0);
  h.chrome.tabs.onCreated.listeners.forEach((listener) => listener({ id: 1 }));
  h.chrome.tabs.onRemoved.listeners.forEach((listener) => listener(1));
  assert.equal(wakes, 0);
  h.chrome.tabs.onUpdated.listeners[0](1, { status: 'complete' });
  assert.equal(wakes, 1);
  stop();
});

test('six admitted 15-second sessions durably reset the circuit before worker loss', async () => {
  let time = 1_800_000_000_000;
  const timers = new Set();
  const scheduler = {
    setTimeout(handler, delay) { const timer = { handler, due: time + delay }; timers.add(timer); return timer; },
    clearTimeout(timer) { timers.delete(timer); },
    advance(delay) {
      time += delay;
      for (const timer of [...timers]) if (timer.due <= time) { timers.delete(timer); timer.handler(); }
    },
  };
  let h = harness({ now: () => time, scheduler });
  for (let session = 0; session < 6; session += 1) {
    await h.client.adapter.loadBrainBinding();
    scheduler.advance(15_000);
    await tick();
    assert.equal(h.chrome.storage.local.values.companion_recovery_v1.attempts, 0);
    const previous = h;
    h = harness({ chromeApi: previous.chrome, now: () => time, scheduler });
  }
  await h.client.adapter.loadBrainBinding();
  assert.equal(h.chrome.storage.local.values.companion_recovery_v1.attempts, 1);
  h.client.invalidate();
});

test('protocol facade reports the persisted retry time after a short session closes', async () => {
  let time = 1_800_000_000_000;
  const h = harness({ now: () => time });
  await h.client.adapter.loadBrainBinding();
  assert.equal(await h.client.webSocketFactory.retryAfterMs(), 0);
  const socket = h.client.webSocketFactory();
  for (let poll = 0; poll < 20 && socket.readyState !== 1; poll += 1) await tick();
  assert.equal(socket.readyState, 1);
  h.channels[0].close();
  for (let poll = 0; poll < 20 && socket.readyState !== 3; poll += 1) await tick();
  assert.equal(socket.readyState, 3);
  await tick();
  assert.equal(socket.retryAfterMs, 1_000);
  assert.equal(await h.client.webSocketFactory.retryAfterMs(), 1_000);
  h.client.invalidate();
});

test('a facade closing after the reservation expires reports a positive delay to all callers', async () => {
  let time = 10_000;
  const h = harness({ now: () => time });
  const socket = h.client.webSocketFactory();
  await until(() => socket.readyState === 1);
  time += 2000;
  const closed = new Promise(resolve => { socket.onclose = resolve; });
  h.channels[0].close();
  await closed;
  assert.equal(socket.retryAfterMs, 1000);
  assert.equal(await h.client.webSocketFactory.retryAfterMs(), 1000);
  h.client.invalidate();
});

test('a stable channel close permits an immediate reconnect when the service is ready', async () => {
  let time = 1_800_000_000_000;
  const timers = new Set();
  const scheduler = {
    setTimeout(handler, delay) { const timer = { handler, due: time + delay }; timers.add(timer); return timer; },
    clearTimeout(timer) { timers.delete(timer); },
  };
  const h = harness({ now: () => time, scheduler });
  await h.client.adapter.loadBrainBinding();
  time += 10_000;
  for (const timer of [...timers]) if (timer.due <= time) { timers.delete(timer); timer.handler(); }
  await tick();
  assert.equal(h.chrome.storage.local.values.companion_recovery_v1.attempts, 0);
  h.channels[0].close();
  await tick();
  assert.equal(await h.client.webSocketFactory.retryAfterMs(), 0);
  const next = await h.client.adapter.loadBrainBinding();
  assert.ok(next);
  assert.equal(h.channels.length, 2);
  assert.equal(h.chrome.storage.local.values.companion_recovery_v1.attempts, 1);
  h.client.invalidate();
});

test('diagnostics retain the stable reset and channel close sequence', async () => {
  let time = 1_800_000_000_000;
  const timers = new Set();
  const scheduler = {
    setTimeout(handler, delay) { const timer = { handler, due: time + delay }; timers.add(timer); return timer; },
    clearTimeout(timer) { timers.delete(timer); },
  };
  const h = harness({ now: () => time, scheduler });
  await h.client.adapter.loadBrainBinding();
  time += 10_000;
  for (const timer of [...timers]) if (timer.due <= time) { timers.delete(timer); timer.handler(); }
  await tick();
  h.channels[0].close();
  assert.deepEqual(h.client.diagnosticEvents.map((entry) => entry.event),
    ['connect-start', 'connect-admitted', 'circuit-reset', 'channel-close']);
  assert.equal(h.client.diagnosticEvents.at(-1).at, time);
  h.client.invalidate();
});

test('channel diagnostics never record unknown peer close text', async () => {
  const h = harness({ channelCloseReason: 'private_note' });
  await h.client.adapter.loadBrainBinding();
  h.channels[0].close();
  assert.equal(h.client.diagnosticEvents.at(-1).reason, 'other');
  assert.equal(JSON.stringify(h.client.diagnosticEvents).includes('private_note'), false);
  h.client.invalidate();
});

test('Preview and unavailable modes never initialize companion storage, crypto or networking', async () => {
  const h = harness({ full: false });
  assert.deepEqual(await h.client.status(), { state: 'unavailable', comparison_code: null });
  await assert.rejects(h.client.adapter.loadBrainBinding()); await assert.rejects(h.client.pair());
  assert.equal(h.stats.stores + h.stats.snow + h.stats.networks, 0);
});

test('current Agent proof, storage unseal, configuration and rotation use only the encrypted channel', async () => {
  const h = harness();
  try {
    const binding = await h.client.adapter.loadBrainBinding();
    assert.equal(binding.creatorAccountId, ACCOUNT); assert.equal(binding.storageKey, STORAGE_KEY); assert.equal(h.stats.proofValid, true);
    assert.deepEqual(Object.keys(h.chrome.storage.local.values), ['companion_recovery_v1', 'agent_installation_id']);
    assert.deepEqual(Object.keys(h.chrome.storage.session.values), ['active_account_partition_v5']);
    const id = await h.client.adapter.loadAgentInstallationId();
    const context = { authTicket: 'config-ticket', creatorAccountId: ACCOUNT, agentInstallationId: id, currentEtag: null, currentConfigRevision: null, supportedSchemaVersions: ['2'] };
    assert.equal((await h.client.configAdapter.fetchConfig(context)).status, 304);
    await h.client.adapter.saveReconnectAuthTicket({ creatorAccountId: ACCOUNT, agentInstallationId: id, authTicket: 'reconnect-ticket', configAuthTicket: 'config-ticket' });
    assert.equal(await h.client.adapter.loadReconnectAuthTicket(), null);
    assert.deepEqual(h.channels[0].rpcCalls.map((call) => call.method), ['agent.challenge', 'agent.authenticate', 'agent.storage.unseal', 'agent.config.get', 'agent.storage.rotate']);
    assert.equal(JSON.stringify([h.chrome.storage.local.values, h.chrome.storage.session.values]).includes('ticket'), false);
    assert.equal(JSON.stringify(await h.client.status()).includes('bootstrap'), false);
  } finally { h.client.invalidate(); }
});

test('an active Full session reports pending browser state on its authenticated channel', async () => {
  const h = harness();
  const surface = {
    schema: 'ofca-browser-surface/v2',
    capture: 'active',
    site_access: 'granted',
    history_permission: 'granted',
    legal_review_required: false, history_error_code: null,
  };
  h.client.reportSurface(surface);
  await h.client.adapter.loadBrainBinding();
  await tick();
  assert.deepEqual(
    h.channels[0].rpcCalls.map((call) => call.method),
    ['agent.challenge', 'agent.authenticate', 'agent.storage.unseal', 'agent.surface.report'],
  );
  assert.deepEqual(h.channels[0].rpcCalls.at(-1).params, surface);
  h.client.invalidate();
});

test('an unchanged browser surface retries after a refused report', async () => {
  const h = harness({ surfaceFailures: 1 });
  const surface = {
    schema: 'ofca-browser-surface/v2', capture: 'active', site_access: 'granted',
    history_permission: 'granted', legal_review_required: false, history_error_code: null,
  };
  h.client.reportSurface(surface);
  await h.client.adapter.loadBrainBinding();
  await tick();
  assert.equal(h.channels[0].rpcCalls.filter((call) => call.method === 'agent.surface.report').length, 1);
  h.client.reportSurface({ ...surface });
  await tick();
  assert.equal(h.channels[0].rpcCalls.filter((call) => call.method === 'agent.surface.report').length, 2);
  h.client.invalidate();
});

test('explicit confirmed pairing is not blocked by automatic reconnect cooldown', async () => {
  let time = 1_800_000_000_000;
  const h = harness({ enforcePairing: true, now: () => time });
  h.unpair();

  await assert.rejects(h.client.adapter.loadBrainBinding());
  assert.equal(h.stats.networks, 1);
  assert.equal(h.chrome.storage.local.values.companion_recovery_v1.attempts, 1);

  const pairing = h.client.pair();
  await until(async () => (await h.client.status()).state === 'compare');
  assert.equal((await h.client.status()).state, 'compare');
  h.pairingResult();

  await pairing;
  assert.equal((await h.client.status()).state, 'paired');
  assert.equal(h.client.connected, true);
  assert.equal(h.stats.networks, 2);
  h.client.invalidate();
});

test('desktop replacement closes the saved channel and completes a fresh confirmed pairing', async () => {
  const h = harness({ enforcePairing: true });
  let authorized = 0, completed = 0;
  await h.client.adapter.loadBrainBinding();
  const owner = { desktop: true }, replacement = await h.client.savedPairing();
  const pairing = h.client.pairFor(owner, { replacement,
    authorize: async () => { authorized++; }, onPaired: async () => { completed++; } });
  await until(async () => (await h.client.status()).state === 'compare');
  assert.equal((await h.client.status()).state, 'compare');
  assert.equal(h.channels[0].closed, true);
  assert.equal(h.stats.forget, 1);
  assert.equal(authorized, 2);
  h.pairingResult();
  assert.equal(await pairing, true);
  assert.equal(completed, 1);
  assert.equal(h.stats.networks, 2);
  assert.equal(h.client.connected, true);
  h.client.invalidate();
});

test('desktop pairing cannot replace a pin without its scoped replacement authorization', async () => {
  const h = harness(), owner = { desktop: true };
  await h.client.adapter.loadBrainBinding();
  await assert.rejects(h.client.pairFor(owner));
  await assert.rejects(h.client.pairFor(owner, { replacement: 'changed-pin' }));
  await assert.rejects(h.client.pairFor(owner, { replacement: 'fixture-pin',
    authorize: async () => { throw Error('task_expired'); } }));
  await assert.rejects(h.client.pairFor(owner, { replacement: 'fixture-pin',
    assertCurrent: () => { throw Error('task_expired_during_transaction'); } }));
  assert.equal(h.stats.forget, 0);
  assert.equal(h.channels[0].closed, false);
  assert.equal(h.client.connected, true);
  h.client.invalidate();
});
test('each reconnect reconstructs authority with a new proof instead of durable credentials', async () => {
  let time = Date.now();
  const h = harness({ now: () => time });
  try {
    const first = await h.client.adapter.loadBrainBinding();
    h.channels[0].close();
    await assert.rejects(h.client.adapter.loadBrainBinding(), { code: 'companion_recovery_backoff' });
    time += 1_000;
    const second = await h.client.adapter.loadBrainBinding();
    assert.notEqual(first.authTicket, second.authTicket); assert.equal(h.stats.networks, 2);
    assert.equal(h.channels[1].rpcCalls[0].method, 'agent.challenge');
    time += 2_000;
    const restarted = harness({ chromeApi: h.chrome, now: () => time });
    try { await restarted.client.adapter.loadBrainBinding(); assert.equal(restarted.stats.proofValid, true); }
    finally { restarted.client.invalidate(); }
  } finally { h.client.invalidate(); }
});

test('repeated protected connection loss backs off across UI polling and worker reconstruction', async () => {
  let time = Date.now();
  let h = harness({ now: () => time });
  for (const delay of [1_000, 2_000, 4_000, 8_000, 16_000, 300_000]) {
    await h.client.adapter.loadBrainBinding();
    h.channels[0].close();
    for (let poll = 0; poll < 20; poll += 1) {
      await assert.rejects(h.client.adapter.loadBrainBinding(), { code: 'companion_recovery_backoff' });
    }
    assert.equal(h.stats.networks, 1);
    const restarted = harness({ chromeApi: h.chrome, now: () => time });
    await assert.rejects(restarted.client.adapter.loadBrainBinding(), { code: 'companion_recovery_backoff' });
    time += delay - 1;
    await assert.rejects(restarted.client.adapter.loadBrainBinding(), { code: 'companion_recovery_backoff' });
    time += 1;
    h = restarted;
  }
  await h.client.adapter.loadBrainBinding();
  time += 60_000;
  await h.client.adapter.loadBrainBinding();
  h.channels[0].close();
  await h.client.adapter.loadBrainBinding();
  assert.equal(h.stats.networks, 2, 'a stable minute restores the initial retry budget');
  h.client.invalidate();
});

test('account mismatch and unexpected unseal fields never publish a Full binding', async () => {
  for (const options of [{ wrongPin: true }, { malformed: true }]) {
    const h = harness(options);
    await assert.rejects(h.client.adapter.loadBrainBinding(), { message: 'companion_session_refused' });
    assert.equal(h.client.connected, false); assert.equal(h.channels[0].closed, true);
    assert.deepEqual(h.chrome.storage.session.values, {});
    if (options.wrongPin) assert.equal(h.channels[0].rpcCalls.length, 0);
  }
});

test('invalidation fences a late channel and a late storage-key response', async () => {
  for (const phase of ['channelGate', 'unsealGate']) {
    const gate = deferred(), h = harness({ [phase]: gate });
    const operation = h.client.adapter.loadBrainBinding();
    const rejected = assert.rejects(operation);
    for (let i = 0; i < 10 && (!h.channels.length || (phase === 'unsealGate' && h.channels[0].rpcCalls.length < 3)); i++) await tick();
    h.setAccount('another-account');
    await rejected; gate.resolve(); await tick();
    assert.equal(h.channels[0].closed, true); assert.equal(h.client.connected, false);
    assert.deepEqual(h.chrome.storage.session.values, {});
  }
});

test('closing a connecting protocol facade aborts its pending protected connection', async () => {
  const gate = deferred(), h = harness({ channelGate: gate });
  const socket = h.client.webSocketFactory(); await tick(); socket.close(); gate.resolve(); await tick();
  assert.equal(h.client.connected, false); assert.equal(socket.readyState, 3);
  assert.equal(h.channels[0].closed, true);
});

for (const phase of ['admitted', 'connecting']) {
  test(`closing an unbound protocol facade preserves another caller's ${phase} connection`, async () => {
    const accountGate = deferred(), channelGate = phase === 'connecting' ? deferred() : null;
    const h = harness({ accountGate, channelGate });
    try {
      const socket = h.client.webSocketFactory();
      await tick();
      assert.equal(h.stats.networks, 0);
      const binding = h.client.adapter.loadBrainBinding().then(value => ({ value }), error => ({ error }));
      if (phase === 'admitted') assert.ok((await binding).value);
      else {
        for (let i = 0; i < 20 && !h.channels.length; i++) await tick();
        assert.equal(h.channels.length, 1);
      }
      socket.close();
      channelGate?.resolve();
      const outcome = await binding;
      assert.equal(outcome.error, undefined, 'The unrelated connection owner must not be cancelled');
      assert.equal(h.channels[0].closed, false);
      assert.equal(h.client.connected, true);
      accountGate.resolve();
      await tick();
      assert.equal(h.channels[0].closed, false, 'Late completion of the closed facade must stay fenced');
      assert.equal(h.stats.networks, 1);
    } finally {
      accountGate.resolve(); channelGate?.resolve(); h.client.invalidate();
    }
  });
}

test('protocol facade publishes only the fresh authenticated ticket and encrypted documents', async () => {
  const h = harness(), socket = h.client.webSocketFactory();
  try {
    await new Promise((resolve) => { socket.onopen = resolve; });
    assert.equal(socket.authTicket, 'fresh-ticket-1');
    const document = { protocol_version: '2', type: 'agent.heartbeat' };
    socket.send(JSON.stringify(document)); await tick(); assert.deepEqual(h.channels[0].documents, [document]);
    const received = new Promise((resolve) => { socket.onmessage = resolve; });
    h.channels[0].message(document); assert.deepEqual(JSON.parse((await received).data), document);
  } finally { socket.close(); }
});

test('setup pairing is restricted to its packaged page and disconnect cancels comparison', async () => {
  const h = harness(); h.unpair(); h.client.registerPopup();
  const listener = h.chrome.runtime.onConnect.listeners[0];
  const foreign = { name: PAIRING_PORT_NAME, sender: { id: h.chrome.runtime.id, url: 'https://onlyfans.com/' } };
  listener(foreign); assert.equal(h.stats.stores, 0);
  const states = [], port = { name: PAIRING_PORT_NAME, sender: { id: h.chrome.runtime.id, url: h.chrome.runtime.getURL('setup.html') }, onMessage: event(), onDisconnect: event(), postMessage(state) { states.push(state); } };
  listener(port); await tick(); port.onMessage.listeners[0]({ type: 'pair' });
  await until(() => states.some((state) => state.state === 'compare'));
  assert.equal(states.find((state) => state.state === 'compare').comparison_code, vector.expected.comparison_code);
  port.onDisconnect.listeners[0](); await tick(); assert.equal(h.stats.cancel, 1); assert.equal(h.stats.networks, 0);
  for (const state of states) {
    if (state.type === 'surface_changed') assert.deepEqual(state, { type: 'surface_changed' });
    else assert.equal(Object.keys(state).sort().join(), 'comparison_code,desktop_attempt,desktop_control,owns_attempt,state');
  }
});

test('Options can inspect status but cannot start a comparison', async () => {
  const h = harness(); h.unpair(); h.client.registerPopup();
  const port = { name: PAIRING_PORT_NAME, sender: { id: h.chrome.runtime.id, url: h.chrome.runtime.getURL('options.html') }, onMessage: event(), onDisconnect: event(), postMessage() {} };
  h.chrome.runtime.onConnect.listeners[0](port); await tick();
  port.onMessage.listeners[0]({ type: 'pair' }); await tick();
  assert.equal(h.stats.snow, 0); assert.equal(h.stats.networks, 0);
});

async function refusedPairing(refusal) {
  const h = harness({ refusal }); h.unpair();
  await assert.rejects(h.client.pair(), { message: 'companion_session_refused' });
  assert.equal(h.stats.cancel, 1); assert.equal(h.stats.networks, 0);
  assert.equal((await h.client.status()).comparison_code, null);
  return (await h.client.status()).state;
}

test('a refusal before the desktop key reports that the desktop app is not ready for pairing', async () => {
  assert.equal(await refusedPairing({ frame: 2, reason: 'pairing_state_refused' }), 'desktop_not_ready');
});

test('a desktop that refuses the channel key reports that it needs its update', async () => {
  assert.equal(await refusedPairing({ frame: 2, reason: 'pairing_message_invalid' }), 'desktop_update_needed');
});

test('any other refusal reports a failed pairing', async () => {
  for (const refusal of ['unreachable', { frame: 2, reason: null }, { frame: 2, reason: 'pairing_key_refused' },
    ...[4, 6, 8].flatMap((frame) => ['pairing_state_refused', 'pairing_message_invalid'].map((reason) => ({ frame, reason })))]) {
    assert.equal(await refusedPairing(refusal), 'pairing_failed', JSON.stringify(refusal));
  }
});

test('cancelling a comparison returns to unpaired and expiry reports a failure', async (t) => {
  const cancelled = harness(); cancelled.unpair();
  const controller = new AbortController(), operation = cancelled.client.pair({ signal: controller.signal });
  const rejected = assert.rejects(operation);
  await until(async () => (await cancelled.client.status()).state === 'compare');
  controller.abort(); await rejected;
  assert.deepEqual(await cancelled.client.status(), { state: 'unpaired', comparison_code: null });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const expiring = harness(); expiring.unpair();
  const expiry = assert.rejects(expiring.client.pair());
  await until(async () => (await expiring.client.status()).state === 'compare');
  t.mock.timers.tick(300_000); await expiry;
  assert.deepEqual(await expiring.client.status(), { state: 'pairing_failed', comparison_code: null });
});

test('forget closes the current session before deleting its pin', async () => {
  const h = harness(); await h.client.adapter.loadBrainBinding(); await h.client.forget();
  assert.equal(h.channels[0].closed, true); assert.equal(h.stats.forget, 1);
  assert.deepEqual(await h.client.status(), { state: 'unpaired', comparison_code: null });
  assert.equal(h.chrome.storage.local.values.agent_installation_id.length, 36);
});

test('startup has a ten-second total deadline even when crypto loading never returns', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = harness({ channelGate: deferred() });
  const operation = h.client.adapter.loadBrainBinding(); const rejected = assert.rejects(operation);
  await tick(); t.mock.timers.tick(10000); await rejected;
  assert.equal(h.channels[0].closed, true); assert.equal(h.client.connected, false);
});

function uiPort(h, page) {
  const values = [];
  const port = { name: PAIRING_PORT_NAME, sender: { id: h.chrome.runtime.id, url: h.chrome.runtime.getURL(page) },
    onMessage: event(), onDisconnect: event(), postMessage(value) { values.push(value); } };
  h.chrome.runtime.onConnect.listeners[0](port);
  return { values, send(type) { port.onMessage.listeners[0]({ type }); }, close() { port.onDisconnect.listeners[0](); } };
}
test('only the owning setup page can cancel a comparison and observers receive no code', async () => {
  const h = harness(); h.unpair(); h.client.registerPopup();
  const owner = uiPort(h, 'setup.html'), observer = uiPort(h, 'options.html'), second = uiPort(h, 'setup.html#full');
  await tick(); owner.send('pair');
  await until(() => owner.values.some((value) => value.state === 'compare'));
  assert.equal(owner.values.at(-1).owns_attempt, true);
  assert.equal(observer.values.at(-1).comparison_code, null);
  assert.equal(observer.values.at(-1).owns_attempt, false);
  assert.equal(second.values.at(-1).owns_attempt, false);
  second.send('cancel'); observer.send('cancel'); second.send('pair');
  observer.close(); second.close(); await tick();
  assert.equal(h.stats.cancel, 0);
  assert.equal((await h.client.status()).state, 'compare');
  owner.close(); await tick(); assert.equal(h.stats.cancel, 1);
  assert.equal((await h.client.status()).state, 'unpaired');
});
test('forget is an Options-only action and acknowledgement follows reconciliation', async () => {
  const h = harness({ offline: true }), gate = deferred();
  await assert.rejects(h.client.adapter.loadBrainBinding(), CompanionOfflineError);
  h.client.registerPopup({ onForget: () => gate.promise });
  const setup = uiPort(h, 'setup.html'), options = uiPort(h, 'options.html');
  await tick(); setup.send('forget'); await tick();
  assert.equal(h.stats.forget, 0);
  options.send('forget'); await tick();
  assert.equal(h.stats.forget, 1);
  assert.equal(options.values.some((value) => value.type === 'pairing_command_result'), false);
  gate.resolve(); await tick();
  assert.deepEqual(options.values.find((value) => value.type === 'pairing_command_result'),
    { type: 'pairing_command_result', command: 'forget', ok: true });
});


for (const [mode, phase, cause] of [
  ['unbound', 'binding', 'binding_unavailable'],
  ['refused', 'rpc', 'session_request_refused'],
  ['malformed', 'response', 'rotation_response_invalid'],
  ['changed', 'commit', 'binding_changed'],
]) {
  test('credential rotation diagnostics preserve the ' + mode + ' failure without material', async () => {
    const h = harness();
    const failure = Object.assign(new Error('private_message private_token'), { code: 'session_request_refused' });
    try {
      if (mode !== 'unbound') await h.client.adapter.loadBrainBinding();
      if (h.channels[0]) h.channels[0].rpc = async () => {
        if (mode === 'refused') throw failure;
        if (mode === 'malformed') return { token: 'private_token' };
        if (mode === 'changed') h.client.invalidate();
        return { schema: 'ofca-extension-storage-rotation/v1', storage_bootstrap: 'private_bootstrap' };
      };
      await assert.rejects(h.client.adapter.saveReconnectAuthTicket({ creatorAccountId: ACCOUNT,
        agentInstallationId: 'private_installation', authTicket: 'private_ticket', configAuthTicket: 'private_config' }),
      error => mode !== 'refused' || error === failure);
      const report = h.client.credentialRotation;
      assert.equal(report.failure.phase, phase);
      assert.equal(report.failure.cause, cause);
      assert.equal(report.attempts, 1);
      assert.doesNotMatch(JSON.stringify(report), /private_|sealed|ticket|bootstrap/);
      report.failure.phase = 'private_mutation';
      assert.equal(h.client.credentialRotation.failure.phase, phase);
    } finally { h.client.invalidate(); }
  });
}

test('credential rotation diagnostics retain a failure across later success and event churn', async () => {
  const h = harness();
  try {
    await h.client.adapter.loadBrainBinding();
    const rpc = h.channels[0].rpc;
    h.channels[0].rpc = async () => { throw Object.assign(new Error('private_failure'), { name: 'private_name', code: 'private_code' }); };
    const credential = { creatorAccountId: ACCOUNT, authTicket: 'private_ticket', configAuthTicket: 'private_config' };
    await assert.rejects(h.client.adapter.saveReconnectAuthTicket(credential));
    h.channels[0].rpc = rpc;
    await h.client.adapter.saveReconnectAuthTicket(credential);
    for (let i = 0; i < 40; i++) h.client.invalidate();
    assert.equal(h.client.credentialRotation.attempts, 2);
    assert.equal(h.client.credentialRotation.completed, 1);
    assert.equal(h.client.credentialRotation.failure.phase, 'rpc');
    assert.equal(h.client.credentialRotation.failure.cause, 'other');
    assert.equal(h.client.credentialRotation.failure.errorName, 'other');
    assert.doesNotMatch(JSON.stringify(h.client.credentialRotation), /private_/);
  } finally { h.client.invalidate(); }
});

test('Full intent travels separately on the current authenticated channel and clears on dismissal', async () => {
  let current = { journey_id: crypto.randomUUID(), request_id: crypto.randomUUID(), disclosure_bundle_id: 'a'.repeat(64) };
  const h = harness({ readFullPresentationIntent: async account => { assert.equal(account, ACCOUNT); return current; } });
  const surface = { schema: 'ofca-browser-surface/v2', capture: 'active', site_access: 'granted',
    history_permission: 'missing', legal_review_required: false, history_error_code: null };
  try {
    h.client.reportSurface(surface);
    await h.client.adapter.loadBrainBinding();
    await tick();
    const calls = h.channels[0].rpcCalls;
    assert.deepEqual(calls.filter(call => call.method === 'agent.surface.report').map(call => call.params), [surface]);
    assert.deepEqual(calls.filter(call => call.method === 'agent.presentation.intent').map(call => call.params), [{ full_intent: current }]);
    h.client.reportSurface({ ...surface }); await tick();
    assert.equal(calls.filter(call => call.method === 'agent.presentation.intent').length, 1);
    current = null; h.client.reportSurface({ ...surface }); await tick();
    assert.deepEqual(calls.at(-1), { method: 'agent.presentation.intent', params: { full_intent: null } });
  } finally { h.client.invalidate(); }
});

test('an older local runtime can decline presentation intent without disabling existing controls', async () => {
  const h = harness({ readFullPresentationIntent: async () => ({ journey_id: crypto.randomUUID(),
    request_id: crypto.randomUUID(), disclosure_bundle_id: 'a'.repeat(64) }), intentUnsupported: true });
  const surface = { schema: 'ofca-browser-surface/v2', capture: 'active', site_access: 'granted',
    history_permission: 'missing', legal_review_required: false, history_error_code: null };
  try {
    h.client.reportSurface(surface); await h.client.adapter.loadBrainBinding(); await tick();
    assert.equal(h.client.controlReady(), true);
    h.client.reportSurface({ ...surface }); await tick();
    assert.equal(h.channels[0].rpcCalls.filter(call => call.method === 'agent.presentation.intent').length, 1);
  } finally { h.client.invalidate(); }
});

test('capture status is reported on the authenticated channel and commands are guarded by its lifetime', async () => {
  let current = { owner_scope: 'a'.repeat(64), consent_epoch: crypto.randomUUID(),
    policy_revision: '1', capture: 'active', receipt: null };
  const handled = [];
  const h = harness({ readCaptureControlStatus: async identity => {
    assert.equal(identity.creator_account_id, ACCOUNT); return current;
  }, onCaptureControl: async (command, identity, guard) => {
    guard(); assert.equal(identity.creator_account_id, ACCOUNT); handled.push(command);
  } });
  const surface = { schema: 'ofca-browser-surface/v2', capture: 'active', site_access: 'granted',
    history_permission: 'missing', legal_review_required: false, history_error_code: null };
  try {
    h.client.reportSurface(surface);
    await h.client.adapter.loadBrainBinding(); await tick();
    const channel = h.channels[0], calls = channel.rpcCalls;
    assert.deepEqual(calls.filter(call => call.method === 'agent.capture-control.status').map(call => call.params), [{ surface, status: current }]);
    const payload = { action: 'pause', operation_id: crypto.randomUUID(), owner_scope: current.owner_scope,
      consent_epoch: current.consent_epoch, policy_revision: current.policy_revision };
    channel.control({ id: crypto.randomUUID(), action: 'capture.control', payload }); await tick();
    assert.deepEqual(handled, [payload]);
    h.client.reportSurface(surface); await tick();
    assert.equal(calls.filter(call => call.method === 'agent.capture-control.status').length, 1);
    h.client.invalidate();
    channel.control({ id: crypto.randomUUID(), action: 'capture.control', payload }); await tick();
    assert.deepEqual(handled, [payload]);
  } finally { h.client.invalidate(); }
});

test('Options cannot forget a paired companion until offline is confirmed', async () => {
  const h = harness();
  h.client.registerPopup();
  const options = uiPort(h, 'options.html');
  await tick();
  options.send('forget'); await tick();
  assert.equal(h.stats.forget, 0);
  assert.deepEqual(options.values.find(value => value.type === 'pairing_command_result'),
    { type: 'pairing_command_result', command: 'forget', ok: false });
});
