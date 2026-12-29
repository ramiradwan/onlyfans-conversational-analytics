import assert from 'node:assert/strict';
import test from 'node:test';

import { fullStatus, offStatus, surfaceHarness } from './surface-client-fixture.mjs';
import { READINESS_REQUEST, READINESS_RESPONSE } from '../runtime/surface-readiness.mts';
import { createSurfaceClient, send } from '../ui/surface-client.mts';
import { UI_SNAPSHOT_MESSAGE_TYPE, UI_DELETE_LOCAL_DATA_MESSAGE_TYPE, UI_CLEAR_PREVIEW_MESSAGE_TYPE,
  UI_TRANSITION_MESSAGE_TYPE } from '../contracts/browser.mts';

const status = { consent: { mode: 'full', resume_mode: null, consent_epoch: 1 },
  delivery: { transport_state: 'disconnected' }, phase: 'identity', brain_reachable: false };

test('returning from a covering desktop can deliver focus before visibility', async t => {
  const { client, chromeApi } = surfaceHarness(t);
  const events = {};
  window.addEventListener = document.addEventListener = (name, listener) => { events[name] = listener; };
  const hints = [];
  const original = chromeApi.runtime.sendMessage;
  chromeApi.runtime.sendMessage = async message => {
    if (message.type === 'ofca.browser.focus') return hints.push(message);
    return original(message);
  };
  await client.start();
  document.hasFocus = () => true;
  document.visibilityState = 'hidden';
  events.focus({ type: 'focus', isTrusted: true });
  assert.equal(hints.length, 0);
  document.visibilityState = 'visible';
  events.visibilitychange({ type: 'visibilitychange', isTrusted: true });
  events.focus({ type: 'focus', isTrusted: false });
  document.hasFocus = () => false;
  events.visibilitychange({ type: 'visibilitychange', isTrusted: true });
  assert.deepEqual(hints, [{ type: 'ofca.browser.focus' }]);
  await client.refresh();
});

test('only a companion reply can confirm the browser is unpaired', async t => {
  const h = surfaceHarness(t);
  assert.equal(h.client.model.pairing.state, 'unavailable');
  await h.client.start();
  assert.equal(h.client.model.pairing.state, 'unavailable');
  h.fromWorker.deliver({ state: 'unpaired' });
  assert.equal(h.client.model.pairing.state, 'unpaired');
});

test('a stale snapshot cannot restore access after incomplete deletion, and only a fresh read recovers it', async t => {
  const h = surfaceHarness(t);
  const { client, chromeApi } = h;
  await client.start();
  const held = Promise.withResolvers();
  h.holdStatus(held.promise);
  const reading = client.refresh();
  await new Promise(setImmediate);
  const pending = { ok: false, code: 'delete_incomplete' };
  chromeApi.runtime.sendMessage = async message => {
    assert.deepEqual(message, { type: UI_DELETE_LOCAL_DATA_MESSAGE_TYPE });
    return pending;
  };
  await assert.rejects(client.deleteLocalData(), /delete_incomplete/);
  chromeApi.runtime.sendMessage = async message => {
    assert.deepEqual(message, { type: UI_SNAPSHOT_MESSAGE_TYPE });
    return pending;
  };
  const refreshed = client.sync();
  held.resolve(fullStatus);
  await Promise.all([reading, refreshed]);
  assert.deepEqual(h.published, [fullStatus, null]);
  assert.equal(client.model.status, null);
  assert.equal(client.model.legal, null);
  assert.equal(client.model.deletionIncomplete, true);
  assert.equal(client.model.desktopRuntimeReachable, false);
  const cleared = { consent: { mode: 'off' }, phase: 'off', onlyfans_permission: false, history_permission: false,
    delivery: { transport_state: 'disconnected' } };
  chromeApi.runtime.sendMessage = async message => {
    assert.deepEqual(message, { type: UI_DELETE_LOCAL_DATA_MESSAGE_TYPE, retry: true });
    return { ok: true, status: cleared };
  };
  await client.deleteLocalData(true);
  assert.equal(client.model.status, null);
  chromeApi.runtime.sendMessage = async () => ({ ok: true, result: { status: cleared, legal: { configured: false } } });
  await client.sync();
  assert.equal(client.model.deletionIncomplete, false);
  assert.equal(client.model.status, cleared);
});

test('generic failures and missing confirmations never prove deletion, revocation or a Preview clear', async t => {
  const { client, chromeApi } = surfaceHarness(t);
  chromeApi.runtime.sendMessage = async () => { throw Error('delete_incomplete'); };
  await client.start();
  assert.equal(client.model.deletionIncomplete, false);
  chromeApi.runtime.sendMessage = async () => ({ ok: true });
  await assert.rejects(client.deleteLocalData(), /removal_unconfirmed/);
  await assert.rejects(send({ type: UI_CLEAR_PREVIEW_MESSAGE_TYPE }), /clear_unconfirmed/);
  const revoke = { type: UI_TRANSITION_MESSAGE_TYPE, mode: 'revoked' };
  await assert.rejects(send(revoke), /removal_unconfirmed/);
  for (const permission of ['onlyfans_permission', 'history_permission']) {
    chromeApi.runtime.sendMessage = async ({ mode = 'off' }) => ({ ok: true, status: {
      phase: mode, consent: { mode }, onlyfans_permission: false, history_permission: false, [permission]: true,
    } });
    await assert.rejects(client.deleteLocalData(), /removal_unconfirmed/);
    await assert.rejects(send(revoke), /removal_unconfirmed/);
  }
});

test('connection recovery exhausts safely and resumes from explicit retry or page wake', async () => {
  const original = {
    chrome: globalThis.chrome, document: globalThis.document,
    window: globalThis.window, fetch: globalThis.fetch,
  };
  const events = {};
  const portMessages = [], disconnectListeners = [];
  let connections = 0, allowed = false, stateChanges = 0;
  const port = {
    onMessage: { addListener(listener) { portMessages.push(listener); } },
    onDisconnect: { addListener(listener) { disconnectListeners.push(listener); } },
    postMessage() {}, disconnect() {},
  };
  globalThis.chrome = {
    runtime: {
      async sendMessage() {
        return { ok: true, result: { status, legal: { configured: false } } };
      },
      getURL() { return 'chrome-extension://test/config.json'; },
      connect() {
        connections++;
        if (!allowed) throw new Error('no extension port');
        return port;
      },
    },
    storage: {
      session: { async get() { return {}; } },
      onChanged: { addListener() {}, removeListener() {} },
    },
  };
  globalThis.fetch = async () => { throw new Error('fixture config unavailable'); };
  globalThis.document = { visibilityState: 'visible',
    addEventListener() {}, removeEventListener() {} };
  globalThis.window = { addEventListener(name, listener) { events[name] = listener; },
    removeEventListener() {} };
  const observed = [];
  const client = createSurfaceClient(model => {
    stateChanges++; observed.push(model.connectionRecovery);
  }, () => {});
  try {
    await client.start();
    assert.equal(client.model.connectionRecovery, 'retrying');
    await new Promise(resolve => setTimeout(resolve, 1950));
    assert.equal(connections, 4, 'one initial attempt plus three bounded retries');
    assert.equal(client.model.connectionRecovery, 'exhausted');
    const fixed = stateChanges;
    await new Promise(resolve => setTimeout(resolve, 350));
    assert.equal(connections, 4, 'exhausted state cannot silently poll forever');
    assert.equal(stateChanges, fixed);
    allowed = true;
    await client.sync();
    assert.equal(connections, 5, 'Try again starts another attempt after exhaustion');
    assert.equal(client.model.connectionRecovery, 'retrying');
    portMessages[0]({ state: 'unpaired' });
    assert.equal(client.model.connectionRecovery, 'idle');
    allowed = false;
    disconnectListeners[0]();
    await new Promise(resolve => setTimeout(resolve, 1950));
    assert.equal(client.model.connectionRecovery, 'exhausted');
    allowed = true;
    events.focus();
    assert.equal(client.model.connectionRecovery, 'retrying');
    assert.equal(connections, 9, 'wake restarts bounded connection recovery');
    portMessages[1]({ state: 'unpaired' });
    assert.equal(client.model.connectionRecovery, 'idle');
    assert.equal(client.model.desktopRuntimeReachable, false);
    assert.ok(observed.includes('retrying') && observed.includes('exhausted'));
  } finally {
    client.stop();
    for (const [key, value] of Object.entries(original)) {
      if (value === undefined) delete globalThis[key];
      else globalThis[key] = value;
    }
  }
});

test('closing a page during the initial status read disconnects its port and retires the result', async t => {
  const fixture = surfaceHarness(t);
  const status = Promise.withResolvers();
  let disconnected = 0;
  fixture.chromeApi.runtime.onConnect.addListener(port => {
    port.onDisconnect.addListener(() => { disconnected++; });
  });
  fixture.holdStatus(status.promise);
  const starting = fixture.client.start();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(fixture.readCount(), 1);
  window.dispatchEvent(new Event('pagehide'));
  status.resolve(fullStatus);
  await starting;
  assert.equal(disconnected, 1);
  assert.deepEqual(fixture.published, []);
  assert.deepEqual(fixture.errors, []);
  assert.deepEqual(fixture.posts, []);
});

function checkLostInvalidation(channel, notify) {
  test('F07 ' + channel + ' invalidation during a held read results in one follow-up read', async t => {
    const fixture = surfaceHarness(t);
    await fixture.client.start();
    const initialRequestCount = fixture.readCount();
    const oldRead = Promise.withResolvers();
    fixture.holdStatus(oldRead.promise);
    const published = fixture.published.length;
    const refresh = fixture.client.refresh();
    await new Promise(setImmediate);
    assert.equal(fixture.readCount(), initialRequestCount + 1);
    fixture.setStatus(offStatus);
    notify(fixture);
    notify(fixture);
    oldRead.resolve(fullStatus);
    await refresh;
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(fixture.published.slice(published), [offStatus], 'superseded results must never be shown');
    assert.deepEqual({ mode: fixture.client.model.status?.consent.mode, requests: fixture.readCount() },
      { mode: 'revoked', requests: initialRequestCount + 2 });
  });
}
checkLostInvalidation('port', fixture => fixture.fromWorker.deliver({ type: 'surface_changed' }));
checkLostInvalidation('storage', fixture => fixture.chromeApi.storage.onChanged.deliver({}, 'local'));

for (const onlineOutcome of ['reply', 'failure']) {
  test('F08 a held status ' + onlineOutcome + ' does not overwrite a companion disconnect', async t => {
    const fixture = surfaceHarness(t);
    await fixture.client.start();
    fixture.fromWorker.deliver({ state: 'paired' });
    assert.equal(fixture.client.model.desktopRuntimeReachable, true);
    const oldRead = Promise.withResolvers();
    fixture.holdStatus(oldRead.promise);
    const pending = fixture.client.refresh();
    await new Promise(setImmediate);
    fixture.closePort();
    if (onlineOutcome === 'reply') oldRead.resolve(fullStatus);
    else oldRead.reject(new Error('obsolete status failure'));
    await pending;
    assert.equal(fixture.errors.length, 0);
    assert.deepEqual({ reachable: fixture.client.model.desktopRuntimeReachable, pairing: fixture.client.model.pairing.state,
      recovery: fixture.client.model.connectionRecovery }, { reachable: false, pairing: 'unavailable', recovery: 'retrying' });
  });
}

function deliverReadiness(channel, request, authority) {
  channel.deliver({ type: READINESS_RESPONSE, request_id: request.request_id,
    commercial_authority: authority, analysis_admission: authority === 'active' ? 'admitted' : 'blocked' });
}

for (const seed of [7, 17, 37, 71, 109, 181]) {
  test('F09 matches the current readiness reply in generated delivery order ' + seed, async t => {
    const fixture = surfaceHarness(t);
    await fixture.client.start();
    fixture.fromWorker.deliver({ state: 'paired' });
    const requests = () => fixture.posts.filter(value => value.type === READINESS_REQUEST);
    const old = requests().at(-1);
    fixture.setStatus({ ...fullStatus, consent: { ...fullStatus.consent, consent_epoch: crypto.randomUUID() } });
    await fixture.client.refresh();
    const current = requests().at(-1);
    assert.notEqual(old.request_id, current.request_id);
    const replies = [
      { request: old, authority: 'unavailable' },
      { request: old, authority: 'required' },
      { request: current, authority: 'active' },
    ];
    let order = seed;
    for (let index = replies.length - 1; index > 0; index--) {
      order = (Math.imul(order, 1664525) + 1013904223) >>> 0;
      const replacement = order % (index + 1);
      [replies[replacement], replies[index]] = [replies[index], replies[replacement]];
    }
    let expected = 'unknown';
    for (const reply of replies) {
      if (reply.request === current) expected = 'active';
      deliverReadiness(fixture.fromWorker, reply.request, reply.authority);
      assert.equal(fixture.client.model.analysisReadiness.commercial_authority, expected);
    }
  });
}

test('F09 cannot settle a replacement port from an old paired channel', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const fixture = surfaceHarness(t);
  await fixture.client.start();
  const original = fixture.fromWorker;
  original.deliver({ state: 'paired' });
  const requests = () => fixture.posts.filter(value => value.type === READINESS_REQUEST);
  const old = requests().at(-1);
  fixture.closePort();
  t.mock.timers.tick(200);
  await new Promise(resolve => setImmediate(resolve));
  assert.notEqual(fixture.fromWorker, original);
  fixture.fromWorker.deliver({ state: 'paired' });
  const current = requests().at(-1);
  assert.notEqual(current.request_id, old.request_id);
  deliverReadiness(original, old, 'active');
  assert.equal(fixture.client.model.analysisReadiness.commercial_authority, 'unknown');
  deliverReadiness(fixture.fromWorker, current, 'required');
  assert.equal(fixture.client.model.analysisReadiness.commercial_authority, 'required');
});

test('a replacement port cannot restore stale offline ownership before the new snapshot', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const fixture = surfaceHarness(t);
  fixture.setStatus({ ...fullStatus, capture_control_owner: 'offline' });
  await fixture.client.start();
  assert.equal(fixture.client.model.status.capture_control_owner, 'offline');
  fixture.closePort();
  const next = Promise.withResolvers();
  fixture.holdStatus(next.promise);
  t.mock.timers.tick(200);
  await new Promise(setImmediate);
  fixture.fromWorker.deliver({ state: 'paired' });
  assert.equal(fixture.client.model.connectionRecovery, 'idle');
  assert.equal(fixture.client.model.status.capture_control_owner, 'unknown');
  next.resolve(fullStatus);
  await new Promise(setImmediate);
  assert.equal(fixture.client.model.status.capture_control_owner, 'desktop');
});
