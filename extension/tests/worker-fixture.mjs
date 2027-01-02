import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { runInNewContext } from 'node:vm';
import { build } from 'esbuild';

export const workerEntries = ['background.mts', 'background-read-only.mts'];

const bundles = new Map();
const ports = new Set([
  'companion-client', 'browser-auth', 'browser-task-owner',
  'legal-activation-controller', 'legal-consent-authorization', 'provisioning-identity', 'account-bound-capture-bridge',
]);

// Bundle the actual entry and the shared worker. Isolate only their external ports.
// The consent controller, control queue, storage writes and timing callbacks run unchanged.
async function bundle(entry) {
  if (!bundles.has(entry)) bundles.set(entry, build({
    absWorkingDir: fileURLToPath(new URL('../', import.meta.url)),
    entryPoints: [entry], bundle: true, write: false, format: 'cjs',
    platform: 'browser', target: 'chrome138', logLevel: 'silent',
    plugins: [{
      name: 'worker-ports',
      setup(bundler) {
        bundler.onResolve({ filter: /\.m[jt]s$/ }, args => {
          const importer = path.basename(args.importer);
          if (importer !== 'worker.mts' && importer !== entry) return;
          const name = path.parse(args.path).name;
          if (ports.has(name)) return { path: name, external: true };
        });
      },
    }],
  }));
  return (await bundles.get(entry)).outputFiles[0].text;
}

function storage(values = {}) {
  return {
    async get(keys) {
      if (keys === null) return structuredClone(values);
      return Object.fromEntries([keys].flat().filter(key => Object.hasOwn(values, key))
        .map(key => [key, structuredClone(values[key])]));
    },
    async set(update) { Object.assign(values, structuredClone(update)); },
    async remove(keys) { for (const key of [keys].flat()) delete values[key]; },
    async clear() { for (const key of Object.keys(values)) delete values[key]; },
  };
}

function event() {
  const handlers = new Set();
  return {
    addListener: fn => handlers.add(fn),
    removeListener: fn => handlers.delete(fn),
    emit(...args) { for (const fn of handlers) fn(...args); },
  };
}

export async function workerFixture(entry, { local = {}, session = {} } = {}) {
  const tabs = new Map();
  const removed = new Set();
  const accountChange = event(), answer = event();
  const chrome = {
    runtime: {
      id: 'synthetic-extension-id', getManifest: () => ({ version: '2.0.4' }),
      getURL: page => 'chrome-extension://synthetic-extension-id/' + page,
      onConnectExternal: event(), onMessage: event(), onInstalled: event(), onStartup: event(),
      onUpdateAvailable: { addListener() { throw new Error('Leave updates to the browser'); } },
    },
    storage: { local: storage(local), session: storage(session), onChanged: event() },
    permissions: {
      async contains({ origins = [], permissions = [] }) {
        return [...origins, ...permissions].every(value => !removed.has(value));
      },
      async remove({ origins = [], permissions = [] }) {
        for (const value of [...origins, ...permissions]) removed.add(value);
        return true;
      },
      onAdded: event(), onRemoved: event(),
    },
    alarms: { onAlarm: event(), async create() {}, async get() {} },
    tabs: {
      async query() { return [...tabs.values()].map(tab => ({ ...tab })); },
      onCreated: event(), onUpdated: event(), onRemoved: event(), onActivated: event(),
      async create(options) {
        const tab = { ...options, id: tabs.size + 1, windowId: 1 };
        tabs.set(tab.id, tab);
        chrome.tabs.onCreated.emit({ ...tab });
        return { ...tab };
      },
      async get(id) {
        if (!tabs.has(id)) throw new Error('No tab');
        return { ...tabs.get(id) };
      },
      async update(id, options) {
        const tab = Object.assign(tabs.get(id), options);
        chrome.tabs.onUpdated.emit(id, options, { ...tab });
        if (options.active) chrome.tabs.onActivated.emit({ tabId: id });
        return { ...tab };
      },
      async remove(id) {
        if (tabs.get(id)?.pinned) await chrome.tabs.update(id, { pinned: false });
        tabs.delete(id);
        chrome.tabs.onRemoved.emit(id, { isWindowClosing: false, windowId: 1 });
      },
    },
    windows: { async getLastFocused() { return { type: 'normal', id: 1 }; }, async update() {} },
    scripting: {
      async getRegisteredContentScripts() { return []; },
      async registerContentScripts() {},
      async unregisterContentScripts() {},
    },
  };
  const observations = { invalidations: 0, notifications: 0, kept: [], sockets: [] };
  const companion = {
    adapter: {
      onWake() { return () => {}; },
      async clearBrainBinding() {},
      async loadBrainBinding() { throw new Error('Unpaired'); },
    },
    captureControlOwner: () => 'offline', registerPopup() {}, onRevoked() {}, async ensureControl() {}, reportSurface() {},
    async hasSavedPairing() { return false; },
    invalidate() { observations.invalidations += 1; },
    keepFor(accountId) { observations.kept.push(accountId); },
    notifySurfaces() { observations.notifications += 1; },
  };
  const dependencies = {
    'companion-client': { createCompanionClient(options) {
      observations.companion = options;
      return companion;
    } },
    'browser-auth': { createBrowserAuth: options => options },
    'browser-task-owner': { createBrowserTaskOwner: options => options },
    'legal-activation-controller': { LegalActivationController: class {
      register() {}
      async status() { return { configured: true, requires_reauthorization: false }; }
    } },
    'legal-consent-authorization': { LegalConsentAuthorization: class {
      async authorizeTransition() { return true; }
      async authorizeResume() { return true; }
      async reconcileActiveMode() { return true; }
    } },
    'provisioning-identity': { createProvisioningIdentityBridge: () => ({
      register() {},
      async currentAccountId() { return null; },
      onAccountChange: accountChange.addListener,
      onAnswer: answer.addListener,
    }) },
    'account-bound-capture-bridge': { createAccountBoundCaptureMessageBridge: options => ({
      ...options, register() {},
    }) },
  };
  const module = { exports: {} };
  runInNewContext(await bundle(entry), {
    module, exports: module.exports, require: name => dependencies[name], chrome,
    indexedDB: { async databases() { return []; } },
    console, crypto, URL, AbortController, AbortSignal, TextEncoder, TextDecoder, btoa, atob,
    performance, queueMicrotask, structuredClone, clearTimeout,
    setTimeout(callback, ms) { const timer = setTimeout(callback, ms); timer.unref(); return timer; },
    WebSocket: class {
      constructor(url) { this.url = url; observations.sockets.push(this); }
      send(value) { this.message = JSON.parse(value); this.close(); }
      close() { this.onclose?.(); }
    },
  }, { filename: entry });
  const worker = module.exports;
  await worker.consentController.initialize();
  return { worker, observations, accountChange, answer, chrome };
}
