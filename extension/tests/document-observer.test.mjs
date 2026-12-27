import { OBSERVER_STATE_TYPE } from '../contracts/browser.mts';
import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { CAPTURE_CONTROLLER_VERSION, PAGE_CONTROL_VERSION } from '../capture/envelopes.mts';
import { DocumentObserverCoordinator, OBSERVER_HELPER_KEY } from '../runtime/document-observer.mts';
const event = () => { const listeners = []; return { addListener(fn) { listeners.push(fn); }, emit(...args) { for (const fn of listeners) fn(...args); } }; };
function fixture({ silent = false, tabs = [{ id: 7, url: 'https://onlyfans.com/my/chats', frozen: false }] } = {}) {
  const stored = {}, session = {}, calls = [], documents = new Map(); let scans = 0;
  const browserTabs = new Map(tabs.map((value) => [value.id, { ...value }]));
  const api = { runtime: { id: 'fixture' }, storage: { local: {
    async get(keys) { return Object.fromEntries(keys.map((key) => [key, structuredClone(stored[key])])); },
    async set(values) { Object.assign(stored, structuredClone(values)); },
  }, session: { async get(keys) { return Object.fromEntries(keys.map((key) => [key, session[key]])); },
    async set(values) { Object.assign(session, values); } } }, tabs: { onUpdated: event(), onRemoved: event(), onReplaced: event(), onActivated: event(),
    async query() { scans++; return [...browserTabs.values()].map((value) => ({ ...value })); },
    async sendMessage(id, value) { calls.push(['message', id, value.action]);
      if (value.action !== 'status') return { ok: true };
      return silent ? null : { mode: documents.get(id)?.mode ?? 'full', active: true, forwarding: true, ws2_socket_open: true }; },
    async create(options) { calls.push(['create', options]); const tab = { id: 12, ...options }; browserTabs.set(12, tab); return { ...tab }; },
    async update(id, values) { calls.push(['update', id, values]); Object.assign(browserTabs.get(id), values); },
    async reload() { assert.fail('product reload'); },
  }, scripting: { async executeScript(request) {
    calls.push(['inject', request.target.tabId, request.world]);
    if (request.world === 'MAIN') documents.set(request.target.tabId, { mode: request.files[0].match(/mode-(\w+)/u)[1] });
    return [{ frameId: 0, documentId: `document-${request.target.tabId}` }];
  } } };
  const observer = new DocumentObserverCoordinator({ chromeApi: api });
  return { api, observer, calls, stored, session, scans: () => scans, browserTabs };
}
test('attaches to an existing user document without navigation; reads cached status', async () => {
  const f = fixture(); await f.observer.configure('preview');
  assert.equal(f.observer.snapshot().attached, true);
  for (let i = 0; i < 30; i++) f.observer.snapshot();
  assert.equal(f.scans(), 1);
  assert.equal(f.calls.some(([type]) => ['create', 'update'].includes(type)), false);
  await f.observer.configure('full');
  assert.equal(f.observer.snapshot().tabs[0].status.mode, 'full');
  assert.equal(f.calls.some(([type]) => type === 'update'), false);
});
test('Preview attachment excludes a frozen or discarded tab even with a cached active report', async () => {
  const f = fixture();
  await f.observer.configure('preview');
  const tab = f.browserTabs.get(7);
  const update = change => f.api.tabs.onUpdated.emit(7, change, Object.assign(tab, change));
  assert.equal(f.observer.snapshot().attached, true);
  const calls = f.calls.length;
  update({ frozen: true });
  const frozen = f.observer.snapshot();
  assert.equal(frozen.tabs[0].status.active, true);
  assert.equal(frozen.attached, false);
  assert.equal(f.calls.length, calls);
  update({ frozen: false });
  await f.observer.drain();
  assert.equal(f.observer.snapshot().attached, true);
  update({ discarded: true });
  const discarded = f.observer.snapshot();
  assert.equal(discarded.tabs[0].status.active, true);
  assert.equal(discarded.attached, false);
  assert.equal(f.scans(), 1);
});

test('a second active Preview tab keeps attachment available while the first is frozen', async () => {
  const f = fixture();
  f.browserTabs.set(8, { ...f.browserTabs.get(7), id: 8 });
  await f.observer.configure('preview');
  for (const [id, attached] of [[7, true], [8, false]]) {
    const tab = f.browserTabs.get(id);
    tab.frozen = true;
    f.api.tabs.onUpdated.emit(id, { frozen: true }, tab);
    assert.equal(f.observer.snapshot().attached, attached);
  }
});

test('same-document status proof repairs navigation without complete and rejects another sender', async () => {
  const f = fixture(); f.observer.start(); await f.observer.configure('full');
  const sender = { id: 'fixture', frameId: 0, tab: { id: 7 }, url: 'https://onlyfans.com/my/profile',
    documentId: 'document-7', documentLifecycle: 'active' };
  f.api.tabs.onUpdated.emit(7, { url: sender.url }, { ...f.browserTabs.get(7), url: sender.url });
  assert.equal(f.observer.snapshot().attached, false);
  const status = { type: OBSERVER_STATE_TYPE,
    status: { mode: 'full', active: true, forwarding: true, ws2_socket_open: true } };
  for (const source of [{ ...sender, documentId: 'synthetic-other' }, { ...sender, frameId: 1 },
    { ...sender, documentLifecycle: 'prerender' }]) assert.equal(f.observer.observe(status, source), false);
  assert.equal(f.observer.observe(status, sender), true);
  assert.equal(f.observer.snapshot().attached, true);
  assert.equal(f.observer.observe(status, { ...sender, documentLifecycle: 'prerender' }), false);
  assert.ok(f.calls.some(([kind, id, action]) => kind === 'message' && id === 7 && action === 'status'));
  assert.equal(f.calls.some(([kind]) => ['create', 'update'].includes(kind)), false);
});
test('silent existing documents do not create a competing platform tab', async () => {
  const f = fixture({ silent: true });
  await Promise.all([f.observer.configure('full'), f.observer.configure('full')]);
  await f.observer.configure('full');
  assert.equal(f.calls.filter(([type]) => type === 'create').length, 0);
  assert.deepEqual(f.calls.filter(([type]) => type === 'update'), []);
  assert.equal(f.browserTabs.get(7).url, 'https://onlyfans.com/my/chats');
});

test('a silent restored document becomes ready without opening or reloading another tab', async () => {
  const f = fixture({ silent: true });
  await f.observer.configure('full');
  assert.equal(f.observer.snapshot().attached, false);
  const sender = { id: 'fixture', frameId: 0, tab: { id: 7 }, url: 'https://onlyfans.com/my/chats', documentId: 'document-7' };
  assert.equal(f.observer.observe({ type: OBSERVER_STATE_TYPE,
    status: { mode: 'full', active: true, forwarding: true, ws2_socket_open: true } }, sender), true);
  assert.equal(f.observer.snapshot().attached, true);
  f.api.tabs.onUpdated.emit(7, { status: 'complete' }, f.browserTabs.get(7));
  await f.observer.drain();
  assert.equal(f.calls.filter(([kind]) => kind === 'inject').length, 4, 'completion still reattaches the existing document');
  assert.equal(f.calls.some(([kind]) => ['create', 'update'].includes(kind)), false);
});
test('helper closure survives worker restart and only an explicit request reopens it', async () => {
  const f = fixture({ silent: true, tabs: [] }); await f.observer.configure('preview');
  f.browserTabs.delete(12); f.api.tabs.onRemoved.emit(12); await Promise.resolve();
  assert.equal(f.stored[OBSERVER_HELPER_KEY].closed, true);
  const next = new DocumentObserverCoordinator({ chromeApi: f.api }); await next.configure('preview');
  assert.equal(next.snapshot().helper, 'closed');
  assert.equal(f.calls.filter(([type]) => type === 'create').length, 1);
  await next.reopen();
  assert.equal(f.calls.filter(([type]) => type === 'create').length, 2);
});
test('stale document and foreign state pushes cannot claim observer readiness', async () => {
  const f = fixture(); await f.observer.configure('full');
  const sender = { id: 'fixture', frameId: 0, url: 'https://onlyfans.com/my/chats', tab: { id: 7 }, documentId: 'document-7' };
  const message = { type: OBSERVER_STATE_TYPE, status: { mode: 'full', active: true, forwarding: true, ws2_socket_open: false } };
  assert.equal(f.observer.observe(message, { ...sender, documentId: 'old-document' }), false);
  assert.equal(f.observer.observe(message, { ...sender, id: 'foreign' }), false);
  assert.equal(f.observer.observe(message, sender), true);
  f.api.tabs.onUpdated.emit(7, { status: 'loading' }, { id: 7, url: sender.url });
  assert.equal(f.observer.observe(message, sender), false);
  assert.equal(f.observer.snapshot().attached, false);
});
test('pause never opens a helper, and unconfirmed pause tears down its old bridge', async () => {
  const f = fixture(); await f.observer.configure('preview');
  f.api.tabs.sendMessage = async (id, value) => { f.calls.push(['message', id, value.action]); return null; };
  await f.observer.configure('preview', true);
  assert.ok(f.calls.some(([type, , action]) => type === 'message' && action === 'stop'));
  assert.equal(f.calls.some(([type]) => type === 'create'), false);
});

test('an update retires only an obsolete hook when a paused document has no bridge', async () => {
  const f = fixture();
  f.browserTabs.set(8, { id: 8, frozen: true });
  f.browserTabs.set(9, { id: 9, discarded: true });
  f.api.tabs.sendMessage = async () => { throw Error('No receiver'); };
  const requests = [];
  f.api.scripting.executeScript = async request => { requests.push(request); return []; };
  await f.observer.configure('full', true);
  assert.equal(requests.length, 1);
  const [{ world, target, func, args = [] }] = requests;
  assert.equal(world, 'ISOLATED');
  assert.deepEqual(target, { tabId: 7, frameIds: [0] });
  function controls(replaced, origin = 'https://onlyfans.com') {
    const sent = [];
    vm.runInNewContext(`(${func})(...args)`, {
      args, chrome: { runtime: { id: 'fixture' } },
      window: { location: { origin }, postMessage: (message, destination) => {
        assert.equal(destination, origin);
        sent.push([message.type, message.version, message.action]);
      } },
      __OFCA_CAPTURE_BRIDGE_CONTROLLER__: replaced ? { version: CAPTURE_CONTROLLER_VERSION } : undefined,
    });
    return sent;
  }
  assert.deepEqual(controls(false), [
    ['ofca.capture.control', 2, 'stop'], ['ofca.capture.control', PAGE_CONTROL_VERSION, 'pause'],
  ]);
  assert.deepEqual(controls(true), [], 'late cleanup must leave a replacement bridge in control');
  assert.deepEqual(controls(false, 'https://other.invalid'), []);
});

test('a tab update during a missed pause still reaches the same document', async () => {
  for (const change of [{ title: 'Updated' }, { status: 'complete' }, { url: 'https://onlyfans.com/my/profile' }]) {
    const f = fixture();
    await f.observer.configure('full');
    const targets = [];
    f.api.scripting.executeScript = async ({ target }) => { targets.push(target); return []; };
    f.api.tabs.sendMessage = async (id, message) => {
      if (message.action === 'pause') f.api.tabs.onUpdated.emit(id, change, { ...f.browserTabs.get(id), ...change });
      return null;
    };
    await f.observer.configure('full', true);
    assert.deepEqual(targets, [{ tabId: 7, documentIds: ['document-7'] }]);
  }
});

test('a missing stop acknowledgment targets only the previously attached document', async () => {
  const f = fixture();
  await f.observer.configure('full');
  const targets = [];
  f.api.scripting.executeScript = async ({ target }) => { targets.push(target); return []; };
  f.api.tabs.sendMessage = async () => null;
  await f.observer.configure(null);
  assert.deepEqual(targets, [{ tabId: 7, documentIds: ['document-7'] }]);
});

for (const paused of [true, false]) {
  test(`thaw after an update ${paused ? 'silences an orphaned hook' : 'attaches without a reload'}`, async () => {
    const f = fixture();
    const tab = f.browserTabs.get(7);
    tab.frozen = true;
    if (paused) f.api.tabs.sendMessage = async () => null;
    await f.observer.configure('full', paused);
    const requests = [];
    const execute = f.api.scripting.executeScript;
    f.api.scripting.executeScript = async request => {
      requests.push(request);
      return request.func ? [] : execute(request);
    };
    assert.equal(requests.length, 0);
    tab.frozen = false;
    f.api.tabs.onUpdated.emit(7, { frozen: false }, tab);
    await f.observer.drain();
    assert.deepEqual(requests.map(r => r.files ?? typeof r.func), paused ? ['function']
      : [['page-hook-mode-full.js', 'page-hook.js'], ['content.js']]);
    assert.equal(f.observer.snapshot().attached, !paused);
  });
}

test('an invalidated attachment cannot make its newer generation ready', async () => {
  const f = fixture(); let finish;
  f.api.scripting.executeScript = () => new Promise((resolve) => { finish = resolve; });
  const pending = f.observer.configure('full');
  while (!finish) await new Promise(setImmediate);
  f.observer.invalidate(); finish([{ frameId: 0, documentId: 'stale-document' }]);
  await pending;
  assert.equal(f.observer.snapshot().attached, false);
  assert.equal(f.calls.some(([type]) => type === 'create'), false);
});

test('explicit helper reopen fails when there is no closed active helper', async () => {
  const f = fixture(); await assert.rejects(f.observer.reopen(), /helper_not_ready/);
  await f.observer.configure('preview'); await assert.rejects(f.observer.reopen(), /helper_not_ready/);
  assert.equal(f.calls.some(([type]) => type === 'create'), false);
});

test('socket-close pushes never create another tab or navigate the existing document', async () => {
  const f = fixture(); await f.observer.configure('preview');
  const message = { type: OBSERVER_STATE_TYPE, status: { mode: 'preview', active: true, forwarding: true, ws2_socket_open: false } };
  const sender = { id: 'fixture', frameId: 0, tab: { id: 7 }, url: 'https://onlyfans.com/my/chats', documentId: 'document-7' };
  f.observer.observe(message, sender); f.observer.observe(message, sender); await f.observer.drain();
  assert.equal(f.calls.filter(([type]) => type === 'create').length, 0);
  assert.equal(f.scans(), 1);
  assert.equal(f.browserTabs.get(7).url, 'https://onlyfans.com/my/chats');
});

test('window shutdown suspends helper creation but permits recovery on browser restart', async () => {
  const f = fixture({ silent: true, tabs: [] }); await f.observer.configure('preview');
  f.browserTabs.delete(12); f.api.tabs.onRemoved.emit(12, { isWindowClosing: true });
  assert.equal(f.observer.snapshot().helper, 'none');
  await f.observer.openHelper(f.observer.generation);
  assert.equal(f.calls.filter(([kind]) => kind === 'create').length, 1);
  for (const key of Object.keys(f.session)) delete f.session[key];
  const restarted = new DocumentObserverCoordinator({ chromeApi: f.api });
  await restarted.configure('preview');
  assert.equal(f.calls.filter(([kind]) => kind === 'create').length, 2);
  assert.equal(f.stored[OBSERVER_HELPER_KEY].closed, false);
});
test('old helper storage is ignored without importing its ownership or closure', async () => {
  for (const closed of [false, true]) {
    const f = fixture({ silent: true, tabs: [] });
    f.stored.onboarding_observer_helper_v1 = { version: 1, tab_id: closed ? null : 90,
      initial_url: 'https://onlyfans.com/', closed, touched: false };
    await f.observer.configure('preview');
    assert.equal(f.calls.filter(([kind]) => kind === 'create').length, 1);
    assert.equal(f.stored[OBSERVER_HELPER_KEY].version, 2);
    assert.equal(f.observer.snapshot().helper, 'open');
    assert.equal(f.stored.onboarding_observer_helper_v1.closed, closed);
  }
});
test('a restored usable user tab is attached, never reclaimed as a helper by URL or reused ID', async () => {
  const f = fixture({ tabs: [{ id: 12, url: 'https://onlyfans.com/' }] });
  f.stored[OBSERVER_HELPER_KEY] = { version: 2, tab_id: 12, owner_session: 'previous-browser',
    initial_url: 'https://onlyfans.com/', closed: false, touched: false, closure: 'none' };
  await f.observer.configure('preview');
  assert.equal(f.observer.snapshot().attached, true);
  assert.equal(f.observer.snapshot().helper, 'none');
  f.api.tabs.onRemoved.emit(12, { isWindowClosing: false });
  assert.equal(f.stored[OBSERVER_HELPER_KEY].closed, false);
  assert.equal(f.calls.some(([kind]) => ['create', 'update'].includes(kind)), false);
});
test('worker restart in the same browser keeps ownership and creates no duplicate helper', async () => {
  const f = fixture({ silent: true, tabs: [] }); await f.observer.configure('preview');
  await new DocumentObserverCoordinator({ chromeApi: f.api }).configure('preview');
  assert.equal(f.calls.filter(([kind]) => kind === 'create').length, 1);
});
test('replacement is discovered without stop intent, new navigation or stale readiness', async () => {
  const f = fixture({ silent: true, tabs: [] }); await f.observer.configure('preview');
  f.browserTabs.delete(12); f.browserTabs.set(33, { id: 33, url: 'https://onlyfans.com/' });
  f.api.tabs.onReplaced.emit(33, 12); await f.observer.drain();
  assert.equal(f.stored[OBSERVER_HELPER_KEY].closed, false);
  assert.equal(f.observer.snapshot().helper, 'none');
  assert.ok(f.calls.some(([kind, id]) => kind === 'inject' && id === 33));
  const status = { mode: 'preview', active: true, forwarding: true, ws2_socket_open: false };
  const sender = { id: 'fixture', tab: { id: 33 }, frameId: 0, url: 'https://onlyfans.com/', documentLifecycle: 'active' };
  assert.equal(f.observer.observe({ type: OBSERVER_STATE_TYPE, status }, { ...sender, documentId: 'document-12' }), false);
  assert.equal(f.observer.snapshot().attached, false);
  assert.equal(f.observer.observe({ type: OBSERVER_STATE_TYPE, status }, { ...sender, documentId: 'document-33' }), true);
  assert.equal(f.calls.filter(([kind]) => kind === 'create').length, 1);
  assert.equal(f.calls.some(([kind, id]) => kind === 'update' && id === 33), false);
});

test('observer lifecycle leaves automatic discard at the Chrome default', async () => {
  const f = fixture({ tabs: [] });
  await f.observer.configure('preview');
  f.api.tabs.onActivated.emit({ tabId: 12, windowId: 1 });
  await f.observer.helperWriteTail;
  assert.equal(f.stored[OBSERVER_HELPER_KEY].touched, true);
  f.browserTabs.set(7, { id: 7, url: 'https://onlyfans.com/my/chats', active: true });
  f.browserTabs.set(8, { id: 8, url: 'https://onlyfans.com/', discarded: true });
  const restored = new DocumentObserverCoordinator({ chromeApi: f.api });
  await restored.configure('preview');
  await restored.configure(null);
  f.stored[OBSERVER_HELPER_KEY].owner_session = 'prior-session';
  await new DocumentObserverCoordinator({ chromeApi: f.api }).configure('preview');
  const writes = f.calls.flatMap(([kind, id, update]) => kind === 'create' ? [id] : kind === 'update' ? [update] : []);
  assert(writes.length > 0);
  assert(writes.every(write => !Object.hasOwn(write, 'autoDiscardable')));
  assert.equal(f.calls.filter(([kind]) => kind === 'create').length, 1);
  assert.equal(f.calls.filter(([kind]) => kind === 'update').length, 1);
});
test('lifecycle recovery never creates a helper while paused or without an observation phase', async () => {
  for (const [mode, paused] of [[null, false], ['preview', true]]) {
    const f = fixture({ silent: true, tabs: [] });
    f.stored[OBSERVER_HELPER_KEY] = { version: 2, tab_id: 90, owner_session: 'old',
      initial_url: 'https://onlyfans.com/', closed: false };
    await f.observer.configure(mode, paused);
    assert.equal(f.calls.some(([kind]) => kind === 'create'), false);
  }
});

test('deletion drains a delayed helper close and off reconciliation cannot restore its ownership', async () => {
  const f = fixture({ silent: true, tabs: [] }); await f.observer.configure('preview');
  const oldOwner = f.stored[OBSERVER_HELPER_KEY].owner_session;
  let finishWrite;
  f.api.storage.local.set = (values) => new Promise((resolve) => {
    const captured = structuredClone(values);
    finishWrite = () => { Object.assign(f.stored, captured); resolve(); };
  });
  f.browserTabs.delete(12); f.api.tabs.onRemoved.emit(12, { isWindowClosing: false });
  let resetDone = false;
  const reset = f.observer.resetForDeletion().then(() => { resetDone = true; });
  await Promise.resolve(); await Promise.resolve();
  assert.equal(resetDone, false, 'deletion must wait for the old storage write');
  f.api.tabs.onActivated.emit({ tabId: 12 });
  finishWrite(); await reset;
  for (const key of Object.keys(f.stored)) delete f.stored[key];
  for (const key of Object.keys(f.session)) delete f.session[key];
  await f.observer.configure(null);
  assert.deepEqual(f.stored, {}); assert.deepEqual(f.session, {});
  assert.equal(f.observer.snapshot().helper, 'none');
  assert.equal(f.observer.ownerSession, null);
  f.api.storage.local.set = async (values) => { Object.assign(f.stored, structuredClone(values)); };
  await f.observer.configure('preview');
  assert.notEqual(f.stored[OBSERVER_HELPER_KEY].owner_session, oldOwner);
  assert.equal(f.stored[OBSERVER_HELPER_KEY].closed, false);
  assert.equal(f.calls.filter(([kind]) => kind === 'create').length, 2);
});

test('deletion rejects an obsolete saved-helper read before it can restore local or session ownership', async () => {
  const f = fixture({ silent: true });
  f.stored[OBSERVER_HELPER_KEY] = { version: 2, tab_id: null, initial_url: 'https://onlyfans.com/',
    closed: true, owner_session: 'old-browser', touched: false, closure: 'explicit' };
  let finishRead;
  const get = f.api.storage.local.get;
  f.api.storage.local.get = (keys) => new Promise((resolve) => {
    const captured = structuredClone(f.stored);
    finishRead = () => resolve(Object.fromEntries(keys.map((key) => [key, captured[key]])));
  });
  const discovery = f.observer.configure('preview');
  while (!finishRead) await new Promise(setImmediate);
  const reset = f.observer.resetForDeletion();
  finishRead(); await discovery; await reset;
  for (const key of Object.keys(f.stored)) delete f.stored[key];
  for (const key of Object.keys(f.session)) delete f.session[key];
  f.api.storage.local.get = get;
  await f.observer.configure(null);
  assert.deepEqual(f.stored, {}); assert.deepEqual(f.session, {});
  assert.equal(f.observer.snapshot().helper, 'none');
  assert.equal(f.calls.some(([kind]) => kind === 'create'), false);
});

test('deletion drains a delayed session ownership write before session storage is cleared', async () => {
  const f = fixture({ silent: true }); let finishWrite;
  f.api.storage.session.set = (values) => new Promise((resolve) => {
    const captured = structuredClone(values);
    finishWrite = () => { Object.assign(f.session, captured); resolve(); };
  });
  const discovery = f.observer.configure('preview');
  while (!finishWrite) await new Promise(setImmediate);
  let resetDone = false;
  const reset = f.observer.resetForDeletion().then(() => { resetDone = true; });
  await Promise.resolve(); await Promise.resolve();
  assert.equal(resetDone, false);
  finishWrite(); await discovery; await reset;
  for (const key of Object.keys(f.session)) delete f.session[key];
  await f.observer.configure(null);
  assert.deepEqual(f.session, {}); assert.deepEqual(f.stored, {});
  assert.equal(f.observer.ownerSession, null);
  assert.equal(f.calls.some(([kind]) => kind === 'create'), false);
});

test('deletion fences a pending helper tab creation before persistence or site navigation', async () => {
  const f = fixture({ silent: true, tabs: [] }); let finishCreate;
  const create = f.api.tabs.create;
  f.api.tabs.create = (options) => new Promise((resolve) => {
    finishCreate = async () => resolve(await create(options));
  });
  const setup = f.observer.configure('preview');
  while (!finishCreate) await new Promise(setImmediate);
  const reset = f.observer.resetForDeletion();
  await finishCreate(); await setup; await reset;
  for (const key of Object.keys(f.session)) delete f.session[key];
  await f.observer.configure(null);
  assert.deepEqual(f.stored, {}); assert.deepEqual(f.session, {});
  assert.equal(f.observer.snapshot().helper, 'none');
  assert.equal(f.calls.some(([kind]) => kind === 'update'), false);
  assert.equal(f.browserTabs.get(12).url, 'about:blank');
});
