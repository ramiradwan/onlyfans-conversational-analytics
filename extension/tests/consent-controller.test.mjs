import { OBSERVER_REOPEN_TYPE, UI_TRANSITION_MESSAGE_TYPE, OBSERVER_STATE_TYPE, ONLYFANS_ORIGIN_PATTERN } from '../contracts/browser.mts';
import assert from 'node:assert/strict';
import test from 'node:test';
import { TAB_CLOSED_KEY } from '../runtime/document-observer.mts';
import { createConnectionRecovery, CONNECTION_RECOVERY_KEY } from '../runtime/recovery-backoff.mts';

import { CONSENT_STORAGE_KEY, CAPTURE_RECEIPT_KEY, ConsentController } from '../runtime/consent-controller.mts';

function event() {
  const listeners = [];
  return {
    listeners,
    addListener(listener) { listeners.push(listener); },
    removeListener(listener) {
      const index = listeners.indexOf(listener);
      if (index >= 0) listeners.splice(index, 1);
    },
  };
}

function storageArea(values) {
  return {
    async get(keys) {
      return Object.fromEntries(
        keys.filter((key) => Object.hasOwn(values, key)).map((key) => [key, structuredClone(values[key])]),
      );
    },
    async set(update) { Object.assign(values, structuredClone(update)); },
    async remove(keys) {
      for (const key of keys) delete values[key];
    },
    async clear() {
      for (const key of Object.keys(values)) delete values[key];
    },
  };
}

function harness({ unregisterFails = false, ...options } = {}) {
  const local = {};
  const session = {};
  const registeredScripts = [];
  const onlyFansTabs = [{ id: 7, frozen: false }];
  const removedPermissions = [];
  const permissionState = { onlyFans: false, history: false };
  const counters = {
    starts: 0,
    suspends: 0,
    reloads: 0,
    deletes: 0,
    bindingClears: 0,
  };
  const chromeApi = {
    runtime: {
      id: 'synthetic-extension-id',
      getURL: (path = '') => `chrome-extension://synthetic-extension-id/${path}`,
      onMessage: event(),
    },
    storage: {
      local: storageArea(local),
      session: storageArea(session),
      onChanged: event(),
    },
    scripting: {
      async executeScript({ target }) { return [{ frameId: 0, documentId: `document-${target.tabId}` }]; },
      async getRegisteredContentScripts() { return structuredClone(registeredScripts); },
      async registerContentScripts(scripts) { registeredScripts.push(...structuredClone(scripts)); },
      async unregisterContentScripts({ ids }) {
        if (unregisterFails) throw new Error('scripting teardown failed');
        for (const id of ids) {
          const index = registeredScripts.findIndex((entry) => entry.id === id);
          if (index >= 0) registeredScripts.splice(index, 1);
        }
      },
    },
    permissions: {
      onRemoved: event(),
      onAdded: event(),
      async contains(query) {
        if (query.origins?.includes('https://onlyfans.com/*')) return permissionState.onlyFans;
        if (query.origins?.includes('http://bridge.localhost/*')) return true;
        if (query.permissions) return permissionState.history;
        return false;
      },
      async remove(query) {
        removedPermissions.push(structuredClone(query));
        permissionState.onlyFans = false;
        permissionState.history = false;
        return true;
      },
    },
    alarms: {
      onAlarm: event(),
      async create() {},
    },
    tabs: {
      async query() { return structuredClone(onlyFansTabs); },
      async sendMessage() { return { ok: true }; },
      async reload() { counters.reloads += 1; },
    },
  };
  const preview = {
    async record() {},
    async summary() {
      return {
        retention_days: 7,
        chat_observations: 0,
        message_observations: 0,
        inbound_observations: 0,
        outbound_observations: 0,
        unknown_direction_observations: 0,
        days: [],
      };
    },
    async clear() {},
    async prune() {},
  };
  const bridge = () => ({ register() {}, unregister() {} });
  const activeModeAuthorization = {
    async authorizeTransition() { return true; },
    async authorizeResume() { return true; },
    async reconcileActiveMode() { return true; },
  };
  const controller = new ConsentController({
    chromeApi,
    runtime: {
      async start() { counters.starts += 1; },
      async suspend() { counters.suspends += 1; },
    },
    adapter: {
      async loadBrainBinding() { throw new Error('not bound'); },
      async clearBrainBinding() { counters.bindingClears += 1; },
    },
    provisioningIdentityBridge: bridge(),
    previewMetrics: preview,
    async clearLocalData() {
      counters.deletes += 1;
      await chromeApi.storage.local.clear();
      await chromeApi.storage.session.clear();
    },
    activeModeAuthorization,
    isConnected: () => false,
    now: () => new Date('2030-01-08T12:00:00Z'),
    ...options,
  });
  return {
    chromeApi,
    controller,
    counters,
    local,
    onlyFansTabs,
    permissionState,
    registeredScripts,
    removedPermissions,
    session,
  };
}

test('capture is absent before consent and optional site access', async () => {
  const h = harness();
  await h.controller.initialize();
  assert.equal((await h.controller.status()).phase, 'off');
  assert.deepEqual(h.registeredScripts, []);
  await assert.rejects(h.controller.setMode('preview'), /must be granted/);
  assert.deepEqual(h.registeredScripts, []);
  assert.equal(Object.hasOwn(h.local, CONSENT_STORAGE_KEY), false);
});

test('capture notifications require the exact trusted content envelope and are throttled', async () => {
  let time = 0;
  let nextTimer = 0;
  const timers = new Map();
  const scheduler = {
    setTimeout(callback, delay) {
      const id = ++nextTimer;
      timers.set(id, { callback, at: time + delay });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    tick(ms) {
      const end = time + ms;
      while (true) {
        const due = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
        if (!due || due[1].at > end) break;
        time = due[1].at;
        timers.delete(due[0]);
        due[1].callback();
      }
      time = end;
    },
  };
  let reports = 0;
  const h = harness({ scheduler, now: () => new Date(time), runtime: {
    async start() {}, async suspend() {},
    history: { requestCaptureStateReport() { reports++; } },
  } });
  h.controller.register();
  const listener = h.chromeApi.runtime.onMessage.listeners[0];
  const trusted = { id: 'synthetic-extension-id', frameId: 0, url: 'https://onlyfans.com/chats' };
  const stateChanged = { type: 'ofca.capture.state.changed' };
  const queueChanged = { type: 'ofca.capture.queue.changed' };
  listener(stateChanged, { ...trusted, url: 'https://untrusted.example/' }, () => assert.fail('no response'));
  listener({ ...stateChanged, extra: true }, trusted, () => assert.fail('no response'));
  assert.equal(reports, 0);
  listener(stateChanged, trusted, () => assert.fail('no response'));
  assert.equal(reports, 1, 'the leading notification requests a report immediately');
  for (let i = 0; i < 100; i++) {
    listener(i % 2 ? stateChanged : queueChanged, trusted, () => assert.fail('no response'));
    scheduler.tick(100);
  }
  scheduler.tick(5_000);
  assert.ok(reports > 0);
  assert.ok(reports <= 3, `expected at most three reports, got ${reports}`);
});

test('preview can be enabled, paused, resumed, and fully deleted without a local service', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  await h.controller.setMode('preview');
  assert.equal((await h.controller.status()).phase, 'preview');
  assert.deepEqual(
    h.registeredScripts.map((entry) => entry.id).sort(),
    ['ofca-preview-isolated', 'ofca-preview-main'],
  );
  assert.deepEqual(h.registeredScripts[0].matches, [ONLYFANS_ORIGIN_PATTERN]);

  await h.controller.setMode('pause');
  assert.equal((await h.controller.status()).phase, 'paused');
  assert.equal(h.registeredScripts.length, 2, 'paused Preview retains its compatible observer');

  h.permissionState.onlyFans = true;
  await h.controller.setMode('resume');
  assert.equal((await h.controller.status()).phase, 'preview');
  assert.equal(h.registeredScripts.length, 2);

  await h.controller.deleteLocalData();
  const deleted = await h.controller.status();
  assert.equal(deleted.phase, 'off');
  assert.equal(deleted.consent.mode, 'off');
  assert.deepEqual(h.registeredScripts, []);
  assert.deepEqual(h.local, {});
  assert.deepEqual(h.session, {});
  assert.equal(h.permissionState.onlyFans, false);
  assert.equal(await h.chromeApi.permissions.contains({ origins: ['http://bridge.localhost/*'] }), true);
  assert.equal(h.counters.deletes, 1);
  assert.equal(h.counters.bindingClears, 1);
  assert.deepEqual(h.removedPermissions, [{ origins: [ONLYFANS_ORIGIN_PATTERN] }]);
});

test('observer status messages receive a reply without accepting stale or foreign documents', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  await h.controller.setMode('preview');
  h.controller.register();
  const listener = h.chromeApi.runtime.onMessage.listeners[0];
  const sender = { id: h.chromeApi.runtime.id, frameId: 0, tab: { id: 7 },
    url: 'https://onlyfans.com/', documentId: 'document-7' };
  const status = { mode: 'preview', active: true, forwarding: true, ws2_socket_open: true };
  for (const [candidate, ok] of [[sender, true], [{ ...sender, documentId: 'stale' }, false],
    [{ ...sender, id: 'foreign' }, false]]) {
    const replies = [];
    assert.equal(listener({ type: OBSERVER_STATE_TYPE, status }, candidate, (reply) => replies.push(reply)), false);
    assert.deepEqual(replies, [{ ok }]);
  }
});

test('observer readiness follows current consent and host access without granting Full capture', async () => {
  const h = harness();
  const sender = { id: h.chromeApi.runtime.id, frameId: 0, tab: { id: 7 },
    url: ONLYFANS_ORIGIN_PATTERN.replace('*', ''), documentId: 'document-7', documentLifecycle: 'active' };
  const message = { type: OBSERVER_STATE_TYPE,
    status: { mode: 'identity', active: true, forwarding: false, ws2_socket_open: false } };
  const tabWrites = [];
  h.chromeApi.tabs.create = () => { tabWrites.push('create'); throw Error('Unexpected tab creation'); };
  h.chromeApi.tabs.update = () => { tabWrites.push('update'); throw Error('Unexpected tab update'); };
  const acceptsStatus = () => {
    let result;
    h.chromeApi.runtime.onMessage.listeners[0](message, sender, reply => { result = reply; });
    return result?.ok;
  };

  h.permissionState.onlyFans = true;
  await h.controller.initialize();
  assert.equal(acceptsStatus(), false);
  assert.equal(h.controller.allowsFullCapture(), false);

  await h.controller.setMode('full');
  assert.equal(acceptsStatus(), true);
  assert.equal((await h.controller.status()).observer.attachment, 'ready');
  assert.equal(h.controller.allowsFullCapture(), false, 'An active hook cannot prove the binding');

  h.permissionState.onlyFans = false;
  await h.controller.reconcile();
  assert.equal((await h.controller.status()).phase, 'permission_required');
  assert.equal(acceptsStatus(), false);
  assert.equal(h.controller.allowsFullCapture(), false);
  await h.controller.setMode('revoked');
  h.permissionState.onlyFans = true;
  await h.controller.reconcile();
  assert.equal(acceptsStatus(), false);
  assert.equal((await h.controller.status()).observer.attachment, 'blocked');
  assert.equal(h.controller.allowsFullCapture(), false);
  assert.equal(h.counters.reloads, 0);
  assert.deepEqual(tabWrites, []);
});

test('permission-removal reconciliation after deletion cannot recreate tab state', async () => {
  const h = harness(); h.permissionState.onlyFans = true;
  h.onlyFansTabs.length = 0;
  h.chromeApi.tabs.create = async (options) => { const tab = { id: 12, ...options }; h.onlyFansTabs.push(tab); return { ...tab }; };
  h.chromeApi.tabs.update = async (id, values) => Object.assign(h.onlyFansTabs.find((tab) => tab.id === id), values);
  h.chromeApi.tabs.query = async () => h.permissionState.onlyFans ? structuredClone(h.onlyFansTabs) : [];
  await h.controller.setMode('preview');
  assert.equal(h.onlyFansTabs.length, 0);
  const remove = h.chromeApi.permissions.remove;
  h.chromeApi.permissions.remove = async (query) => {
    const result = await remove(query);
    for (const listener of h.chromeApi.permissions.onRemoved.listeners) listener();
    return result;
  };
  await h.controller.deleteLocalData();
  const status = await h.controller.status();
  assert.deepEqual(h.local, {}); assert.deepEqual(h.session, {});
  assert.equal(status.consent.mode, 'off'); assert.equal(status.observer.closed, false);
  assert.equal(h.counters.reloads, 0);
});

test('deletion waits for a pending tab closure write before the final local-data clear', async () => {
  const h = harness(); h.permissionState.onlyFans = true;
  h.chromeApi.tabs.onRemoved = event();
  h.onlyFansTabs[0].pinned = true;
  await h.controller.setMode('preview');
  const set = h.chromeApi.storage.local.set;
  let finishWrite;
  h.chromeApi.storage.local.set = (values) => {
    if (!Object.hasOwn(values, TAB_CLOSED_KEY)) return set(values);
    const captured = structuredClone(values);
    return new Promise((resolve) => { finishWrite = async () => { await set(captured); resolve(); }; });
  };
  h.onlyFansTabs.splice(h.onlyFansTabs.findIndex((tab) => tab.id === 7), 1);
  for (const listener of h.chromeApi.tabs.onRemoved.listeners) listener(7, { isWindowClosing: false });
  while (!finishWrite) await new Promise(setImmediate);
  const deletion = h.controller.deleteLocalData();
  await new Promise(setImmediate);
  assert.equal(h.counters.deletes, 0);
  await finishWrite(); await deletion; await h.controller.reconcile();
  assert.deepEqual(h.local, {}); assert.deepEqual(h.session, {});
  assert.equal(h.controller.observer.snapshot().closed, false);
  assert.equal(h.counters.deletes, 1);
});

test('saved preview consent enters permission-required state and can be re-granted', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  await h.controller.setMode('preview');
  h.permissionState.onlyFans = false;
  await h.controller.reconcile();
  let status = await h.controller.status();
  assert.equal(status.consent.mode, 'preview');
  assert.equal(status.phase, 'permission_required');
  assert.deepEqual(h.registeredScripts, []);

  h.permissionState.onlyFans = true;
  await h.controller.setMode('preview');
  status = await h.controller.status();
  assert.equal(status.phase, 'preview');
  assert.equal(h.registeredScripts.length, 2);
});

test('Full status reports when every OnlyFans tab is sleeping', async () => {
  const h = harness();
  h.controller.adapter.loadBrainBinding = async () => {};
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  h.onlyFansTabs[0].frozen = true;
  h.controller.observer.tabs.get(7).frozen = true;
  assert.equal((await h.controller.status()).delivery.browser_tab_sleeping, true);
  h.onlyFansTabs.push({ id: 8, frozen: false });
  h.controller.observer.tabs.set(8, { id: 8, frozen: false });
  assert.equal((await h.controller.status()).delivery.browser_tab_sleeping, false);
});

test('required bridge access does not replace authenticated pairing for Full', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  assert.equal(await h.chromeApi.permissions.contains({ origins: ['http://bridge.localhost/*'] }), true);
  assert.equal((await h.controller.status()).phase, 'identity');
});

for (const action of ['revoke', 'delete']) for (const remaining of ['onlyFans', 'history']) {
  test(`${action} verifies ${remaining} access independently and retries only remaining permissions`, async () => {
    const h = harness();
    h.permissionState.onlyFans = true;
    h.permissionState.history = true;
    await h.controller.setMode('preview');
    const remove = h.chromeApi.permissions.remove;
    h.chromeApi.permissions.remove = async query => {
      await remove(query);
      h.permissionState[remaining] = true;
      return true;
    };
    if (action === 'delete') await assert.rejects(h.controller.deleteLocalData(), { code: 'delete_incomplete' });
    else await assert.rejects(h.controller.setMode('revoked'), /permission_remove_failed/);
    assert.equal(h.controller.captureScope.isOpen, false);
    h.chromeApi.permissions.remove = remove;
    const status = await (action === 'delete' ? h.controller.deleteLocalData(true) : h.controller.setMode('revoked'));
    assert.equal(status.onlyfans_permission, false);
    assert.equal(status.history_permission, false);
    assert.deepEqual(h.removedPermissions, [
      { permissions: ['webRequest'], origins: [ONLYFANS_ORIGIN_PATTERN] },
      remaining === 'onlyFans' ? { origins: [ONLYFANS_ORIGIN_PATTERN] } : { permissions: ['webRequest'] },
    ]);
  });
}

test('pause and revoke fail closed when content-script teardown fails', async () => {
  const paused = harness({ unregisterFails: true });
  paused.permissionState.onlyFans = true;
  await paused.controller.setMode('preview');
  await paused.controller.setMode('pause');
  assert.equal((await paused.controller.status()).phase, 'paused');
  assert.equal(paused.controller.captureScope.isOpen, false);

  const revoked = harness({ unregisterFails: true });
  revoked.permissionState.onlyFans = true;
  await revoked.controller.setMode('preview');
  await assert.rejects(revoked.controller.setMode('revoked'), /scripting teardown failed/);
  assert.equal((await revoked.controller.status()).phase, 'unavailable');
  assert.equal(revoked.removedPermissions.length, 1);
});

test('delete attempts permission and storage cleanup after content-script teardown failure', async () => {
  const h = harness({ unregisterFails: true });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('preview');
  await assert.rejects(h.controller.deleteLocalData(), { code: 'delete_incomplete' });
  assert.equal((await h.controller.status()).phase, 'unavailable');
  assert.equal(h.removedPermissions.length, 1);
  assert.equal(h.counters.bindingClears, 1);
  assert.equal(h.counters.deletes, 1);
  assert.equal(h.local.ofca_delete_intent_v1.schema, 'ofca-delete-intent/v1');
  assert.deepEqual(h.session, {});
});

function manualScheduler() {
  const timers = new Set();
  return {
    timers,
    setTimeout(callback, delay) {
      const timer = { callback, delay };
      timers.add(timer);
      return timer;
    },
    clearTimeout(timer) { timers.delete(timer); },
    async fire() {
      const timer = timers.values().next().value;
      assert.ok(timer, 'expected a pending binding retry');
      timers.delete(timer);
      await timer.callback();
      return timer.delay;
    },
  };
}

test('a new pairing starts Full on its existing connection and a later consent change invalidates it', async () => {
  const h = harness({ scheduler: manualScheduler() });
  let connected = false;
  h.controller.adapter.invalidate = () => { connected = false; };
  h.controller.adapter.loadBrainBinding = async () => { if (!connected) throw Error('no live pairing'); };
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  assert.equal(h.controller.phase, 'identity');
  connected = true;
  await h.controller.pairingCompleted();
  assert.equal(h.controller.phase, 'full');
  assert.equal(h.counters.starts, 1);
  await h.controller.setMode('pause');
  assert.equal(connected, false);
  assert.equal(h.controller.allowsFullCapture(), false);
});

test('focus can advance a pending identity timer, wake Full and only restore controls while paused', async () => {
  const scheduler = manualScheduler();
  const h = harness({ scheduler, hasSavedPairing: async () => true });
  const events = [];
  const alarms = [];
  h.chromeApi.alarms.get = async () => ({ periodInMinutes: 1 });
  h.chromeApi.alarms.create = async name => alarms.push(name);
  await h.controller.initialize();
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  assert.equal(h.controller.phase, 'identity');
  assert.equal(alarms.includes('ofca-agent-reconcile'), false);
  const pending = [...scheduler.timers].find(timer => timer.delay === 1000);
  h.controller.adapter.retryOnFocus = async () => { events.push('eligible'); return true; };
  h.controller.adapter.loadBrainBinding = async () => {};
  h.controller.adapter.ensureControl = async focused => events.push(focused ? 'focused-control' : 'control');
  h.controller.runtime.wake = async () => events.push('full');
  const { runtime } = h.chromeApi;
  const [listener] = runtime.onMessage.listeners;
  const hint = { type: 'ofca.browser.focus' };
  const site = { id: runtime.id, frameId: 0, url: 'https://onlyfans.com/' };
  const reject = () => assert.fail('invalid focus sender');
  listener(hint, { ...site, frameId: 1 }, reject);
  listener(hint, { ...site, url: 'https://example.com/' }, reject);
  listener({ ...hint, extra: true }, site, reject);
  assert.deepEqual(events, []);
  const focus = async (sender = site) => {
    listener(hint, sender, () => {});
    listener(hint, sender, () => {});
    await new Promise(resolve => setImmediate(resolve));
  };
  await focus();
  assert.equal(h.controller.phase, 'full');
  assert.ok(pending && !scheduler.timers.has(pending));
  assert.deepEqual(events, ['eligible']);
  await focus({ id: runtime.id, url: runtime.getURL('options.html') });
  assert.deepEqual(events.splice(0), ['eligible', 'eligible', 'full']);
  await h.controller.setMode('pause');
  await focus();
  for (const listener of h.chromeApi.alarms.onAlarm.listeners) listener({ name: 'ofca-agent-reconcile' });
  assert.deepEqual(events.splice(0), ['eligible', 'focused-control', 'control']);
  assert.equal(h.controller.allowsFullCapture(), false);
  await h.controller.setMode('revoked');
  await focus();
  assert.deepEqual(events, []);
});

test('a saved pairing starts no connection or timer until an account is known', async () => {
  const scheduler = manualScheduler();
  let recognized = false, change, attempts = 0;
  const h = harness({ scheduler, hasSavedPairing: async () => true, adapter: {
    onAccountChange(listener) { change = listener; },
    async bindingRetryAfterMs() { return recognized ? 0 : null; },
    async loadBrainBinding() {
      attempts++;
      if (!recognized) throw Error('missing account');
    },
    async clearBrainBinding() {},
  } });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  assert.equal(h.controller.phase, 'identity');
  assert.equal(scheduler.timers.size, 0);
  for (let minute = 0; minute < 60; minute++) await reconcileAlarm(h);
  assert.equal(attempts, 0);
  assert.equal(scheduler.timers.size, 0);
  recognized = true;
  change();
  await h.controller.controlQueue.drain();
  assert.equal(h.controller.phase, 'full');
  assert.equal(h.counters.starts, 1);
  assert.equal(scheduler.timers.size, 0);
});

for (const unavailable of ['pairing', 'permission']) {
  test(`an unavailable ${unavailable} at the account event recovers on the next alarm`, async () => {
    const scheduler = manualScheduler();
    let recognized = false, change, failures = 0;
    const read = async (name, value) => {
      if (name === unavailable && failures > 0) { failures--; throw Error('unavailable'); }
      return value();
    };
    const h = harness({ scheduler, hasSavedPairing: () => read('pairing', async () => true), adapter: {
      onAccountChange(listener) { change = listener; },
      async bindingRetryAfterMs() { return recognized ? 0 : null; },
      async loadBrainBinding() { if (!recognized) throw Error('missing account'); },
      async clearBrainBinding() {},
    } });
    const contains = h.chromeApi.permissions.contains;
    h.chromeApi.permissions.contains = query => read('permission', () => contains(query));
    h.permissionState.onlyFans = true;
    await h.controller.setMode('full');
    recognized = true;
    failures = 1;
    change();
    await h.controller.controlQueue.drain();
    assert.equal(failures, 0);
    assert.equal(h.controller.phase, 'identity');
    await reconcileAlarm(h);
    assert.equal(h.controller.phase, 'full');
    assert.equal(h.counters.starts, 1);
  });
}

test('an alarm asks open pages again for an account that was not stored', async () => {
  const scheduler = manualScheduler();
  let recognized = false, change, asked = 0, lost = Infinity;
  const h = harness({ scheduler, hasSavedPairing: async () => true, adapter: {
    onAccountChange(listener) { change = listener; },
    async bindingRetryAfterMs() { return recognized ? 0 : null; },
    async loadBrainBinding() { if (!recognized) throw Error('missing account'); },
    async clearBrainBinding() {},
  } });
  h.chromeApi.tabs.sendMessage = async (_id, value) => {
    if (value.action !== 'refresh_identity') return { ok: true };
    if (++asked > lost) { recognized = true; change(); }
    return { ok: true };
  };
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  await h.controller.controlQueue.drain();
  assert.equal(h.controller.phase, 'identity');
  lost = asked;
  await reconcileAlarm(h);
  await h.controller.controlQueue.drain();
  assert.equal(asked, lost + 1);
  assert.equal(h.controller.phase, 'full');
  assert.equal(h.counters.starts, 1);
});

test('permission and consent resume binding on the grant event alone', async () => {
  const scheduler = manualScheduler();
  const h = harness({ scheduler, hasSavedPairing: async () => true });
  let attempts = 0;
  h.controller.adapter.loadBrainBinding = async () => { attempts++; };
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  await h.controller.setMode('pause');
  attempts = 0;
  await reconcileAlarm(h);
  assert.equal(attempts, 0);
  await h.controller.setMode('resume');
  assert.equal(attempts, 1);
  h.permissionState.onlyFans = false;
  for (const listener of h.chromeApi.permissions.onRemoved.listeners) listener();
  await h.controller.controlQueue.drain();
  await reconcileAlarm(h);
  assert.equal(h.controller.phase, 'permission_required');
  assert.equal(attempts, 1);
  h.permissionState.onlyFans = true;
  for (const listener of h.chromeApi.permissions.onAdded.listeners) listener();
  await h.controller.controlQueue.drain();
  assert.equal(h.controller.phase, 'full');
  assert.equal(attempts, 2);
  assert.equal(scheduler.timers.size, 0);
});

test('saved pairing uses the companion delay without leaving identity, then starts full', async () => {
  const scheduler = manualScheduler();
  const h = harness({ scheduler, hasSavedPairing: async () => true });
  let bound = false;
  const probePhases = [];
  const delays = [1000, 2000, 4000, 8000, 16000, 45000, 45000, 45000, 45000];
  h.controller.adapter.bindingRetryAfterMs = async failed => failed ? delays[probePhases.length - 1] : 0;
  h.controller.adapter.loadBrainBinding = async () => {
    probePhases.push(h.controller.phase);
    if (!bound) throw new Error('offline');
  };
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  for (const delay of delays.slice(0, -1)) {
    assert.equal(await scheduler.fire(), delay);
    assert.equal(h.controller.phase, 'identity');
    assert.equal(h.counters.starts, 0);
    assert.equal(probePhases.at(-1), 'identity');
  }
  bound = true;
  await scheduler.fire();
  assert.equal(h.controller.phase, 'full');
  assert.equal(h.counters.starts, 1);
  assert.equal(scheduler.timers.size, 0);
  assert.equal((await h.controller.status()).reload_required, false);
});

test('missing or unreadable saved pairing does not schedule binding probes', async () => {
  for (const hasSavedPairing of [undefined, async () => false, async () => { throw new Error('unavailable'); }]) {
    const scheduler = manualScheduler();
    const h = harness({ scheduler, ...(hasSavedPairing ? { hasSavedPairing } : {}) });
    h.permissionState.onlyFans = true;
    await h.controller.setMode('full');
    assert.equal(h.controller.phase, 'identity');
    assert.equal(scheduler.timers.size, 0);
  }
});

test('saved pairing recovers on the next periodic wake after bounded retries are exhausted', async () => {
  const scheduler = manualScheduler();
  const h = harness({ scheduler, hasSavedPairing: async () => true });
  const alarms = [];
  h.chromeApi.alarms.create = async (name, options) => { alarms.push({ name, options }); };
  let bound = false;
  h.controller.adapter.loadBrainBinding = async () => {
    if (!bound) throw new Error('connection unavailable during recovery cooldown');
  };
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  for (let attempt = 0; attempt < 9; attempt += 1) await scheduler.fire();
  assert.equal(h.controller.phase, 'identity');
  assert.equal(scheduler.timers.size, 0);
  assert.ok(alarms.some(({ name, options }) => name === 'ofca-agent-reconcile'
    && options.delayInMinutes === 1 && options.periodInMinutes === 1));

  bound = true;
  for (const listener of h.chromeApi.alarms.onAlarm.listeners) {
    listener({ name: 'ofca-agent-reconcile' });
  }
  await h.controller.controlQueue.run(async () => {});
  assert.equal(h.controller.phase, 'full');
  assert.equal(h.counters.starts, 1);
  assert.equal(h.counters.reloads, 0);
  assert.equal(scheduler.timers.size, 0);
  h.controller.adapter.loadBrainBinding = async () => assert.fail('Full runtime owns later wakeups');
  await reconcileAlarm(h);
  assert.equal(h.counters.starts, 1);
});

async function reconcileAlarm(h) {
  for (const listener of h.chromeApi.alarms.onAlarm.listeners) listener({ name: 'ofca-agent-reconcile' });
  await h.controller.controlQueue.run(async () => {});
}

test('the periodic alarm respects the persisted cooldown until the scheduled retry', async () => {
  const scheduler = manualScheduler();
  const h = harness({ scheduler, hasSavedPairing: async () => true });
  let time = 0, available = false, connected = false;
  const recovery = createConnectionRecovery({ storage: h.chromeApi.storage.local,
    now: () => time, random: () => 0.5 });
  h.controller.adapter.bindingRetryAfterMs = async failed => {
    if (connected) return 0;
    return failed ? recovery.afterFailure() : recovery.retryAfterMs();
  };
  h.controller.adapter.loadBrainBinding = async () => {
    if (connected) return;
    await recovery.reserve();
    if (!available) throw new Error('local service offline');
    connected = true;
  };
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  for (let attempt = 0; attempt < 5; attempt++) {
    time += scheduler.timers.values().next().value.delay;
    await scheduler.fire();
  }
  const exhausted = structuredClone(h.local[CONNECTION_RECOVERY_KEY]);
  assert.equal(exhausted.attempts, 6);
  assert.ok(time < exhausted.next_attempt_at);
  available = true;
  await reconcileAlarm(h);
  assert.deepEqual(h.local[CONNECTION_RECOVERY_KEY], exhausted);
  assert.equal(h.controller.phase, 'identity');
  assert.equal(h.counters.starts, 0);
  time = exhausted.next_attempt_at;
  await scheduler.fire();
  assert.equal(h.controller.phase, 'full');
  assert.equal(h.counters.starts, 1);
  assert.equal(h.local[CONNECTION_RECOVERY_KEY].attempts, 1);
});

test('binding alarm does not duplicate a startup timer or an in-flight probe', async () => {
  const scheduler = manualScheduler();
  const h = harness({ scheduler, hasSavedPairing: async () => true });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  let probes = 0;
  h.controller.adapter.loadBrainBinding = async () => { probes++; throw new Error('offline'); };
  await reconcileAlarm(h);
  assert.equal(probes, 0);
  for (let attempt = 0; attempt < 9; attempt++) await scheduler.fire();
  probes = 0;
  let release, entered;
  const pending = new Promise(resolve => { release = resolve; });
  const started = new Promise(resolve => { entered = resolve; });
  h.controller.adapter.loadBrainBinding = async () => {
    probes++;
    entered();
    await pending;
    throw new Error('offline');
  };
  const first = reconcileAlarm(h);
  await started;
  const duplicates = Array.from({ length: 20 }, () => reconcileAlarm(h));
  release();
  await Promise.all([first, ...duplicates]);
  assert.equal(probes, 1);
  assert.equal(scheduler.timers.size, 0);
  await reconcileAlarm(h);
  assert.equal(probes, 2, 'a later alarm may retry');
});

test('periodic recovery requires saved pairing, site access and active Full consent', async () => {
  for (const blockedBy of ['pairing absent', 'pairing unreadable', 'site access', 'pause', 'revoke', 'delete']) {
    const scheduler = manualScheduler();
    let paired = async () => true;
    const h = harness({ scheduler, hasSavedPairing: () => paired() });
    h.permissionState.onlyFans = true;
    await h.controller.setMode('full');
    for (let attempt = 0; attempt < 9; attempt++) await scheduler.fire();
    if (blockedBy === 'pairing absent') paired = async () => false;
    if (blockedBy === 'pairing unreadable') paired = async () => { throw new Error('unavailable'); };
    if (blockedBy === 'site access') h.permissionState.onlyFans = false;
    if (blockedBy === 'pause' || blockedBy === 'revoke') await h.controller.setMode(blockedBy === 'revoke' ? 'revoked' : 'pause');
    if (blockedBy === 'delete') await h.controller.deleteLocalData();
    h.controller.adapter.loadBrainBinding = async () => assert.fail(`probe blocked by ${blockedBy}`);
    await reconcileAlarm(h);
    assert.equal(h.counters.starts, 0);
    assert.equal(scheduler.timers.size, 0);
  }
});

test('a consent transition fences an in-flight periodic pairing read', async () => {
  const scheduler = manualScheduler();
  let paired = async () => true;
  const h = harness({ scheduler, hasSavedPairing: () => paired() });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  for (let attempt = 0; attempt < 9; attempt++) await scheduler.fire();
  let release, entered;
  const pending = new Promise(resolve => { release = resolve; });
  const started = new Promise(resolve => { entered = resolve; });
  paired = async () => { entered(); await pending; return true; };
  h.controller.adapter.loadBrainBinding = async () => assert.fail('stale retry cannot connect');
  const retry = reconcileAlarm(h);
  await started;
  const paused = h.controller.setMode('pause');
  release();
  await Promise.all([retry, paused]);
  assert.equal(h.controller.phase, 'paused');
  assert.equal(h.counters.starts, 0);
});

test('consent transition cancels binding retry and stale callback cannot probe', async () => {
  const scheduler = manualScheduler();
  const h = harness({ scheduler, hasSavedPairing: async () => true });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  const stale = scheduler.timers.values().next().value;
  await h.controller.setMode('pause');
  let probes = 0;
  h.controller.adapter.loadBrainBinding = async () => { probes += 1; };
  await stale.callback();
  assert.equal(probes, 0);
  assert.equal(scheduler.timers.size, 0);
  assert.equal(h.controller.phase, 'paused');
});

test('partition event during successful retry lets queued reconcile finish recovery', async () => {
  const scheduler = manualScheduler();
  const h = harness({ scheduler, hasSavedPairing: async () => true });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  let first = true;
  h.controller.adapter.loadBrainBinding = async () => {
    if (first) {
      first = false;
      for (const listener of h.chromeApi.storage.onChanged.listeners) {
        listener({ active_account_partition_v5: {} }, 'session');
      }
    }
  };
  await scheduler.fire();
  assert.equal((await h.controller.status()).phase, 'full');
  assert.equal(scheduler.timers.size, 0);
});

test('invalidation during saved-pairing check skips scheduling without rejecting transition', async () => {
  const scheduler = manualScheduler();
  let paused;
  const h = harness({ scheduler, hasSavedPairing: async () => {
    paused = h.controller.setMode('pause');
    return true;
  } });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  await paused;
  assert.equal(h.controller.phase, 'paused');
  assert.equal(scheduler.timers.size, 0);
});

for (const change of ['removed', 'created', 'updated', 'replaced']) {
  test(`tab ${change} reports observation changes without a runtime wake`, async () => {
    const h = harness();
    for (const name of ['onRemoved', 'onCreated', 'onUpdated', 'onReplaced']) h.chromeApi.tabs[name] = event();
    h.permissionState.onlyFans = true;
    h.controller.adapter.loadBrainBinding = async () => {};
    h.chromeApi.tabs.sendMessage = async (_id, value) => value.action === 'status'
      ? { mode: 'full', active: true, forwarding: true, ws2_socket_open: true }
      : { document: 'fixture-document', expired: 0, rejected: 0 };
    const reports = [];
    h.controller.runtime.configuration = { activeDocument: { history_acquisition: { enabled: true } } };
    h.controller.runtime.history = { async requestCaptureStateReport() {
      reports.push(await h.controller.captureState());
    } };
    await h.controller.setMode('full');
    const starts = h.counters.starts;
    assert.equal((await h.controller.captureState()).observing, true);
    h.controller.register();
    if (change === 'removed') h.onlyFansTabs.length = 0;
    else if (change === 'updated') h.onlyFansTabs[0].frozen = true;
    else if (change === 'created') h.onlyFansTabs.push({ id: 8, discarded: true });
    else h.chromeApi.tabs.sendMessage = async () => ({ mode: 'full', active: true, forwarding: true, ws2_socket_open: false });
    const source = h.chromeApi.tabs[`on${change[0].toUpperCase()}${change.slice(1)}`];
    for (const listener of source.listeners) {
      if (change === 'created') listener({ id: 8, url: 'https://onlyfans.com/', discarded: true });
      else if (change === 'replaced') listener(9, 7);
      else listener(7, { frozen: true }, { id: 7, frozen: true, url: 'https://onlyfans.com/' });
    }
    for (let i = 0; i < 10; i++) await new Promise(resolve => setImmediate(resolve));
    assert.equal(reports.length, 1);
    assert.equal(h.counters.starts, starts);
    if (change === 'created') assert.equal(reports[0].tabs.discarded, 1);
    else assert.equal(reports[0].observing, false);
    if (change === 'removed') assert.equal(reports[0].reason, 'no_onlyfans_tab');
    if (change === 'replaced') assert.equal(reports[0].page_socket_open, false);
  });
}

test('scoped capture receipt survives restart and admits only the exact consent epoch and owner', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  h.onlyFansTabs.length = 0;
  await h.controller.setMode('full');
  const identity = { creator_account_id: 'creator', pairing_id: 'pin' };
  const initial = await h.controller.captureControlStatus(identity);
  const command = { operation_id: crypto.randomUUID(), action: 'pause', owner_scope: initial.owner_scope,
    consent_epoch: initial.consent_epoch, policy_revision: initial.policy_revision };
  await h.controller.applyCaptureControl(command, { ...identity, pairing_id: 'other' }, () => {});
  assert.deepEqual(await h.controller.captureControlStatus(identity), initial);
  await h.controller.applyCaptureControl(command, identity, () => {});
  const paused = await h.controller.captureControlStatus(identity);
  assert.equal(paused.capture, 'paused');
  assert.deepEqual(paused.receipt, { operation_id: command.operation_id, action: 'pause',
    previous_consent_epoch: initial.consent_epoch, outcome: 'applied' });
  assert.equal((await h.controller.captureControlStatus({ ...identity, pairing_id: 'other' })).receipt, null);
  await h.controller.applyCaptureControl(command, identity, () => {});
  assert.equal((await h.controller.captureControlStatus(identity)).consent_epoch, paused.consent_epoch);
  const restarted = harness();
  Object.assign(restarted.local, structuredClone(h.local));
  restarted.permissionState.onlyFans = true;
  await restarted.controller.initialize();
  assert.deepEqual(await restarted.controller.captureControlStatus(identity), paused);
  await restarted.controller.applyCaptureControl({ ...command, action: 'resume', operation_id: crypto.randomUUID(),
    consent_epoch: paused.consent_epoch }, identity, () => {});
  assert.equal((await restarted.controller.captureControlStatus(identity)).capture, 'active');
  assert.equal(restarted.counters.reloads, 0);
});

test('a capture receipt candidate is not proof if the consent write did not commit', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  const identity = { creator_account_id: 'creator', pairing_id: 'pin' };
  const initial = await h.controller.captureControlStatus(identity);
  const store = h.chromeApi.storage.local;
  const set = store.set.bind(store);
  store.set = async update => {
    if (Object.hasOwn(update, CONSENT_STORAGE_KEY)) throw new Error('write failed');
    return set(update);
  };
  await assert.rejects(h.controller.applyCaptureControl({ operation_id: crypto.randomUUID(), action: 'pause', owner_scope: initial.owner_scope,
    consent_epoch: initial.consent_epoch, policy_revision: initial.policy_revision }, identity, () => {}));
  assert.equal(h.local[CAPTURE_RECEIPT_KEY].outcome, 'applied');
  assert.equal(await h.controller.captureControlStatus(identity), null);
  const restarted = harness();
  Object.assign(restarted.local, structuredClone(h.local));
  restarted.permissionState.onlyFans = true;
  await restarted.controller.initialize();
  assert.deepEqual(await restarted.controller.captureControlStatus(identity), initial);
});

test('a scoped resume denied by Legal records refusal without changing consent', async () => {
  const h = harness({ activeModeAuthorization: {
    async authorizeTransition() { return true; }, async authorizeResume() { return false; },
    async reconcileActiveMode() { return true; },
  } });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  await h.controller.setMode('pause');
  const identity = { creator_account_id: 'creator', pairing_id: 'pin' };
  const paused = await h.controller.captureControlStatus(identity);
  const command = { operation_id: crypto.randomUUID(), action: 'resume', owner_scope: paused.owner_scope,
    consent_epoch: paused.consent_epoch, policy_revision: paused.policy_revision };
  await assert.rejects(h.controller.applyCaptureControl(command, identity, () => {}));
  const refused = await h.controller.captureControlStatus(identity);
  assert.equal(refused.capture, 'paused');
  assert.equal(refused.consent_epoch, paused.consent_epoch);
  assert.equal(refused.receipt.outcome, 'refused');
  assert.equal(refused.receipt.operation_id, command.operation_id);
});

test('history choice follows the authenticated account and the current applied desktop configuration', async () => {
  const { controller } = harness();
  await controller.initialize();
  controller.state.mode = 'full';
  const document = { creator_account_id: 'account-A', config_revision: 'revision-1',
    history_acquisition: { enabled: true, consent_revision: 'choice-A', authorized_platform_creator_id: 'creator-A' } };
  const configuration = { creatorAccountId: 'account-A', configAuthTicket: 'fixture',
    activeDocument: document, required: { revision: 'revision-1' }, identity: { appliedConfigRevision: 'revision-1' } };
  const session = { creator_account_id: 'account-A' };
  controller.runtime.configuration = configuration;
  controller.runtime.transport = { session: null };
  const choice = async () => (await controller.status()).history_choice_revision;
  assert.equal(await choice(), null);
  assert.equal((await controller.status()).history_disabled, false);
  controller.runtime.transport.session = session;
  assert.equal(await choice(), 'choice-A');
  session.creator_account_id = 'account-B';
  assert.equal(await choice(), null);
  session.creator_account_id = 'account-A';
  configuration.required.revision = 'revision-2';
  assert.equal(await choice(), null);
  configuration.identity.appliedConfigRevision = document.config_revision = 'revision-2';
  document.history_acquisition.enabled = false;
  assert.equal(await choice(), null);
  assert.equal((await controller.status()).history_disabled, true);
  session.creator_account_id = 'account-B';
  assert.equal((await controller.status()).history_disabled, false);
  session.creator_account_id = 'account-A';
  document.history_acquisition.enabled = true;
  configuration.configAuthTicket = null;
  assert.equal(await choice(), null);
});

test('delivery projects known history failures and rejects unrecognized diagnostics', async () => {
  const summary = { history_error_code: 'unsupported_revision' };
  const { controller } = harness({ runtimeSummary: () => summary });
  await controller.initialize();
  for (const code of ['unsupported_revision', 'operator_paused', 'history_dependency_wait']) {
    summary.history_error_code = code;
    assert.equal((await controller.status()).delivery.history_error_code, code);
  }
  Object.assign(summary, {
    history_error_code: 'unsupported_browser',
    startup_error_code: 'unknown',
    transport_state: 'unknown',
  });
  const { delivery } = await controller.status();
  assert.equal(delivery.history_error_code, null);
  assert.equal(delivery.startup_error_code, null);
  assert.equal(delivery.transport_state, 'disconnected');
});

test('status samples the current observer and live connection after pending Preview reads', async () => {
  let connected = false;
  let checks = 0;
  const h = harness({ isConnected: () => { checks++; return connected; } });
  h.permissionState.onlyFans = true;
  h.controller.adapter.loadBrainBinding = async () => {};
  await h.controller.setMode('full');
  assert.equal((await h.controller.status()).brain_reachable, false);
  const started = Promise.withResolvers();
  const finish = Promise.withResolvers();
  const summary = h.controller.previewMetrics.summary;
  h.controller.previewMetrics.summary = async () => {
    started.resolve();
    await finish.promise;
    return summary();
  };
  checks = 0;
  const reading = h.controller.status();
  await started.promise;
  assert.equal(checks, 0);
  connected = true;
  const accepted = h.controller.observer.observe({
    type: OBSERVER_STATE_TYPE,
    status: { mode: 'full', active: true, forwarding: true, ws2_socket_open: true },
  }, { id: h.chromeApi.runtime.id, tab: { id: 7 }, frameId: 0, url: 'https://onlyfans.com/', documentId: 'document-7' });
  assert.equal(accepted, true);
  finish.resolve();
  const status = await reading;
  assert.equal(status.brain_reachable, true);
  assert.equal(status.observer.attachment, 'ready');
  assert.equal(checks, 1);
});

test('a changed capture control guard stops the command before mutation or receipt', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  const identity = { creator_account_id: 'creator', pairing_id: 'pair' };
  const initial = await h.controller.captureControlStatus(identity);
  const command = {
    operation_id: crypto.randomUUID(), action: 'pause', owner_scope: initial.owner_scope,
    consent_epoch: initial.consent_epoch, policy_revision: initial.policy_revision,
  };
  let checks = 0;
  await assert.rejects(h.controller.applyCaptureControl(command, identity, () => {
    if (++checks > 1) throw Error('control changed');
  }), /control changed/);
  assert.equal(checks, 2);
  assert.equal(CAPTURE_RECEIPT_KEY in h.local, false);
  assert.deepEqual(await h.controller.captureControlStatus(identity), initial);
});

function requestTransition(h, mode) {
  const { runtime } = h.chromeApi;
  const sender = { id: runtime.id, frameId: 0, url: runtime.getURL('setup.html') };
  return new Promise(resolve => {
    const admitted = runtime.onMessage.listeners[0]({ type: UI_TRANSITION_MESSAGE_TYPE, mode }, sender, resolve);
    assert.equal(admitted, true);
  });
}

test('Full page controls require confirmed offline ownership, including when paused', async () => {
  let owner = 'desktop';
  const h = harness({ captureControlOwner: () => owner });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  for (const action of ['pause', 'resume']) {
    const before = await h.controller.status();
    const suspensions = h.counters.suspends;
    let invalidations = 0;
    h.controller.adapter.invalidate = () => { invalidations++; };
    for (owner of ['desktop', 'unknown']) {
      assert.equal((await h.controller.status()).capture_control_owner, owner);
      assert.deepEqual(await requestTransition(h, action), { ok: false, code: 'transition_rejected' });
      assert.deepEqual((await h.controller.status()).consent, before.consent);
      assert.equal(h.counters.suspends, suspensions);
      assert.equal(invalidations, 0);
    }
    owner = 'offline';
    assert.equal((await requestTransition(h, action)).ok, true);
    assert.equal(h.controller.state.mode, action === 'pause' ? 'paused' : 'full');
    assert.equal(invalidations, 1);
  }
});

test('a stale Full page action cannot take control after reconnection during suspension', async () => {
  let owner = 'offline';
  const h = harness({ captureControlOwner: () => owner });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  const before = await h.controller.status();
  h.controller.adapter.invalidate = () => assert.fail('the current channel must remain open');
  h.controller.runtime.suspend = async () => { owner = 'desktop'; };
  assert.deepEqual(await requestTransition(h, 'pause'), { ok: false, code: 'transition_rejected' });
  assert.deepEqual((await h.controller.status()).consent, before.consent);
});

test('Full resume checks legal approval, site access and current ownership before committing', async () => {
  let owner = 'offline', authorized = false, changeOwner = false;
  const h = harness({ captureControlOwner: () => owner, activeModeAuthorization: {
    async authorizeTransition() { return true; },
    async reconcileActiveMode() { return true; },
    async authorizeResume() {
      if (changeOwner) owner = 'unknown';
      return authorized;
    },
  } });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  await h.controller.setMode('pause');
  const before = await h.controller.status();
  assert.equal((await requestTransition(h, 'resume')).ok, false);
  authorized = true;
  h.permissionState.onlyFans = false;
  assert.equal((await requestTransition(h, 'resume')).ok, false);
  h.permissionState.onlyFans = true;
  changeOwner = true;
  assert.equal((await requestTransition(h, 'resume')).ok, false);
  assert.deepEqual((await h.controller.status()).consent, before.consent);
  assert.equal((await requestTransition(h, 'full')).ok, false, 'restoring access cannot bypass resume');
});

test('Preview page controls stay independent of the desktop', async () => {
  const h = harness({ captureControlOwner: () => 'unknown' });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('preview');
  assert.equal((await requestTransition(h, 'pause')).ok, true);
  assert.equal((await requestTransition(h, 'resume')).ok, true);
  assert.equal(h.controller.state.mode, 'preview');
});

test('only an explicit Full agreement requests a pin, never Preview or Resume', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  const presses = [];
  h.controller.observer.openPin = async () => { presses.push(h.controller.state.mode); };
  await h.controller.setMode('preview', { evidenceEventId: 'preview' });
  await h.controller.setMode('full', { evidenceEventId: 'agreement' });
  await h.controller.setMode('pause');
  await h.controller.setMode('resume');
  assert.deepEqual(presses, ['full']);
});
test('a cold alarm checks again after the app acknowledges capture, even with history off', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  h.local[CONSENT_STORAGE_KEY] = { ...h.controller.state, mode: 'full' };
  const opening = Promise.withResolvers(), steps = [];
  let ready = false;
  h.controller.runtime.configuration = { activeDocument: { history_acquisition: { enabled: false } } };
  h.controller.adapter.ensureControl = async () => {
    steps.push('control');
    await opening.promise;
    ready = true;
  };
  h.controller.adapter.readingConfirmed = async () => { steps.push(ready); return ready; };
  h.controller.observer.reconcileTabs = async confirmed => { if (await confirmed()) steps.push('pin'); };
  const boot = h.controller.initialize();
  await reconcileAlarm(h);
  await boot;
  await new Promise(setImmediate);
  assert.deepEqual(steps, [false, 'control']);
  opening.resolve();
  await new Promise(setImmediate);
  assert.deepEqual(steps, [false, 'control', true, 'pin']);
  assert.equal(h.counters.starts, 0);
});

const identityBridge = (answers, listeners = []) => ({ register() {}, clearContexts: async () => {},
  async signedIn() {
    const tabs = new Map([...answers].map(([id, says]) => [id, { says, endedAt: undefined }]));
    const says = [...tabs.values()].map(tab => tab.says);
    return { accountId: says.length && says.every(value => value === 'account') ? 'synthetic-creator' : null, tabs };
  }, onAccountChange(listener) { listeners.push(listener); } });
// The timers are never due, and real ones would keep this process alive.
const idleScheduler = { setTimeout: () => 0, clearTimeout() {} };

test('the status tells a page without an account from a page that has not answered', async () => {
  const answers = new Map(), listeners = [];
  const h = harness({ scheduler: idleScheduler, provisioningIdentityBridge: identityBridge(answers, listeners) });
  h.permissionState.onlyFans = true;
  h.chromeApi.windows = { getLastFocused: async () => ({ id: 1, type: 'normal', incognito: false }) };
  h.chromeApi.tabs.create = async () => {
    const pin = { id: 8, url: 'https://onlyfans.com/', pinned: true, active: false, status: 'loading' };
    h.onlyFansTabs.push(pin); return pin;
  };
  h.controller.register();
  const account = async () => (await h.controller.authorizationStatus()).observer.account;
  assert.equal(await account(), 'unread', 'an open page that has said nothing is not signed out');
  h.onlyFansTabs[0].status = 'loading';
  await h.controller.observer.configure(null);
  assert.equal(await account(), 'missing');
  delete h.onlyFansTabs[0].status;
  await h.controller.setMode('full', { evidenceEventId: 'agreement' });
  assert.equal(h.onlyFansTabs.length, 2);
  assert.equal(await account(), 'waiting');
  const answer = async (id, says) => {
    answers.set(id, says);
    for (const listener of listeners) listener();
    await h.controller.observer.drain();
  };
  await answer(8, null);
  assert.equal(await account(), 'waiting', 'an error is not an answer about the account');
  await answer(8, 'nobody');
  assert.equal(await account(), 'missing');
  await answer(8, 'account');
  assert.equal(await account(), 'known');
  await answer(7, null);
  assert.equal(await account(), 'missing', 'the words follow the account the app gets');
  answers.clear();
  assert.equal(await account(), 'silent', 'our own tab is open and has said nothing');
  h.onlyFansTabs.pop();
  await h.controller.observer.configure('full');
  assert.equal(await account(), 'unread');
  h.onlyFansTabs.length = 0;
  await h.controller.observer.configure('full');
  assert.equal(await account(), 'missing', 'without a tab there is none to read');
});

test('the tabs are checked also while the app is closed', async () => {
  const h = harness();
  h.permissionState.onlyFans = true;
  h.local[CONSENT_STORAGE_KEY] = { ...h.controller.state, mode: 'full' };
  await h.controller.initialize();
  h.controller.adapter.ensureControl = async () => { throw new Error('brain_unreachable'); };
  let checks = 0;
  h.controller.observer.reconcileTabs = async () => { checks++; };
  await reconcileAlarm(h);
  assert.equal(h.controller.phase, 'identity');
  assert.equal(checks, 1);
});

for (const reason of ['offline','refused','vanished','existing','unanswered']) test('Reopen reports the resulting pin, ' + reason, async t => {
  const h = harness({ scheduler: idleScheduler, provisioningIdentityBridge: identityBridge(reason === 'existing' ? [[9, 'account']] : []) });
  h.permissionState.onlyFans = true;
  await h.controller.setMode('full');
  const { runtime, tabs } = h.chromeApi;
  const pin = { id: 8, url: 'https://onlyfans.com/', pinned: true, active: false };
  h.chromeApi.windows = { getLastFocused: async () => ({ id: 1, type: 'normal', incognito: reason === 'refused' }) };
  if (reason === 'offline') {
    Object.defineProperty(navigator, 'onLine', { configurable:true, value:false });
    t.after(() => { delete navigator.onLine; });
  }
  const earlier = { ...pin, id: 9 };
  if (['existing','unanswered'].includes(reason)) h.onlyFansTabs.push(earlier);
  tabs.create = async () => {
    if (reason !== 'vanished') h.onlyFansTabs.push(pin);
    return pin;
  };
  const sender = { id: runtime.id, frameId: 0, url: runtime.getURL('setup.html') };
  const reply = await new Promise(resolve => runtime.onMessage.listeners[0]({ type: OBSERVER_REOPEN_TYPE }, sender, resolve));
  const pins = { offline: [pin], existing: [earlier], unanswered: [earlier, pin] }[reason] ?? [];
  const success = pins.length > 0;
  assert.deepEqual(h.onlyFansTabs.filter(t => t.pinned), pins);
  assert.equal(reply.ok, success);
  if (!success) assert.equal(reply.code, 'attachment_unavailable');
});
