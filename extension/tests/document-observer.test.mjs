import { OBSERVER_STATE_TYPE } from '../contracts/browser.mts';
import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import { CAPTURE_CONTROLLER_VERSION, PAGE_CONTROL_VERSION } from '../capture/envelopes.mts';
import { DocumentObserverCoordinator } from '../runtime/document-observer.mts';
const TAB_CLOSED_KEY = 'onlyfans_tab_closed';
const OWN_PIN_KEY = 'onlyfans_own_pin';
// The 20-second wait for an answer must not keep this process alive.
const scheduler = { setTimeout: (...args) => setTimeout(...args).unref(), clearTimeout };
// What the pages say: an account (true), nobody (false), an error, or the time at which the page lost its account.
const signedIn = answers => {
  const values = [...answers.values()];
  return { accountId: values.includes(true) && values.every(value => value === true || typeof value === 'number') ? 'creator' : null,
    tabs: new Map([...answers].map(([id, value]) => [id, { endedAt: typeof value === 'number' ? value : undefined,
      says: value === true ? 'account' : value === false ? 'nobody' : null }])) };
};
const event = () => { const listeners = []; return { addListener(fn) { listeners.push(fn); }, emit(...args) { for (const fn of listeners) fn(...args); } }; };
function fixture({ silent = false, tabs = [{ id: 7, url: 'https://onlyfans.com/my/chats', frozen: false }] } = {}) {
  const stored = {}, session = {}, calls = [], documents = new Map(), answers = new Map(); let scans = 0;
  const browserTabs = new Map(tabs.map((value) => [value.id, { ...value }]));
  const api = { runtime: { id: 'fixture', onStartup: event(), onInstalled: event() }, permissions: { contains: async () => true }, windows: { onRemoved:event(), async update(id, values) { calls.push(['window', id, values]); }, getAll:async () => [{ id:1 }], getLastFocused: async () => ({ id: 2, type: 'normal' }) }, storage: { local: {
    async get(keys) { return Object.fromEntries(keys.map((key) => [key, structuredClone(stored[key])])); },
    async set(values) { Object.assign(stored, structuredClone(values)); },
  }, session: { async get(keys) { return Object.fromEntries(keys.map((key) => [key, structuredClone(session[key])])); },
    async set(values) { Object.assign(session, structuredClone(values)); } } }, tabs: { onCreated: event(), async remove(id) { calls.push(['remove', id]); closeTab({api,browserTabs}, id); },
    async get(id) { if (!browserTabs.has(id)) throw new Error('No tab'); return { ...browserTabs.get(id) }; }, onUpdated: event(), onRemoved: event(), onReplaced: event(), onActivated: event(),
    async query() { scans++; return [...browserTabs.values()].map((value) => ({ ...value })); },
    async sendMessage(id, value) { calls.push(['message', id, value.action]);
      if (value.action !== 'status') return { ok: true };
      return silent ? null : { mode: documents.get(id)?.mode ?? 'full', active: true, forwarding: true, ws2_socket_open: true }; },
    async create(options) {
      calls.push(['create', options]);
      const tab = { id: 12, ...options };
      add({ api, browserTabs }, tab);
      change({ api, browserTabs }, tab.id, { status: 'complete' });
      return tab;
    },
    async update(id, values) { calls.push(['update', id, values]); Object.assign(browserTabs.get(id), values); api.tabs.onUpdated.emit(id, values, browserTabs.get(id));
      if (values.active) api.tabs.onActivated.emit({ tabId: id }); return { ...browserTabs.get(id) }; },
    async reload(id) { calls.push(['reload', id]); },
  }, scripting: { async executeScript(request) {
    calls.push(['inject', request.target.tabId, request.world]);
    if (request.world === 'MAIN') documents.set(request.target.tabId, { mode: request.files[0].match(/mode-(\w+)/u)[1] });
    return [{ frameId: 0, documentId: `document-${request.target.tabId}` }];
  } } };
  const observer = new DocumentObserverCoordinator({ chromeApi: api, scheduler, signedIn: async () => signedIn(answers) });
  return { api, observer, calls, stored, session, answers, scans: () => scans, browserTabs };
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

test('socket-close pushes never create another tab or navigate the existing document', async () => {
  const f = fixture(); await f.observer.configure('preview');
  const message = { type: OBSERVER_STATE_TYPE, status: { mode: 'preview', active: true, forwarding: true, ws2_socket_open: false } };
  const sender = { id: 'fixture', frameId: 0, tab: { id: 7 }, url: 'https://onlyfans.com/my/chats', documentId: 'document-7' };
  f.observer.observe(message, sender); f.observer.observe(message, sender); await f.observer.drain();
  assert.equal(f.calls.filter(([type]) => type === 'create').length, 0);
  assert.equal(f.scans(), 1);
  assert.equal(f.browserTabs.get(7).url, 'https://onlyfans.com/my/chats');
});

test('replacement is discovered without stop intent, new navigation or stale readiness', async () => {
  const f = fixture({ silent: true, tabs: [] }); await f.observer.configure('preview');
  f.browserTabs.delete(12); f.browserTabs.set(33, { id: 33, url: 'https://onlyfans.com/' });
  f.api.tabs.onReplaced.emit(33, 12); await f.observer.drain();
  assert.equal(f.observer.snapshot().closed, false);
  assert.ok(f.calls.some(([kind, id]) => kind === 'inject' && id === 33));
  const status = { mode: 'preview', active: true, forwarding: true, ws2_socket_open: false };
  const sender = { id: 'fixture', tab: { id: 33 }, frameId: 0, url: 'https://onlyfans.com/', documentLifecycle: 'active' };
  assert.equal(f.observer.observe({ type: OBSERVER_STATE_TYPE, status }, { ...sender, documentId: 'document-12' }), false);
  assert.equal(f.observer.snapshot().attached, false);
  assert.equal(f.observer.observe({ type: OBSERVER_STATE_TYPE, status }, { ...sender, documentId: 'document-33' }), true);
  assert.equal(f.calls.filter(([kind]) => kind === 'create').length, 0);
  assert.equal(f.calls.some(([kind, id]) => kind === 'update' && id === 33), false);
});

const pin = { id: 7, active: false, pinned: true, url: 'https://onlyfans.com/', frozen: false, status: 'complete', windowId: 2 };
const ordinary = { ...pin, id: 8, pinned: false };
const effects = f => f.calls.filter(([kind]) => ['create', 'reload', 'remove', 'update'].includes(kind));
const tick = (worker, ready = true) => worker.reconcileTabs(async () => ready);
function closeTab(f, id = 7, window = false) {
  if (f.browserTabs.get(id)?.pinned) change(f, id, { pinned: false });
  f.browserTabs.delete(id);
  f.api.tabs.onRemoved.emit(id, { isWindowClosing: window });
}
function add(f, tab) {
  f.browserTabs.set(tab.id, { ...tab });
  f.api.tabs.onCreated.emit(tab);
}
function change(f, id, fields) {
  f.api.tabs.onUpdated.emit(id, fields, Object.assign(f.browserTabs.get(id), fields));
}
function worker(f, restart = false, options = {}) {
  for (const name of ['onCreated','onUpdated','onActivated','onRemoved','onReplaced']) f.api.tabs[name] = event();
  f.api.windows.onRemoved = event();
  if (restart) for (const key of Object.keys(f.session)) delete f.session[key];
  const next = new DocumentObserverCoordinator({ chromeApi: f.api, scheduler, signedIn: async () => signedIn(f.answers), ...options });
  next.start();
  return next;
}
function start(tabs = []) {
  const f = fixture({ tabs });
  f.stored.ofca_consent_v1 = { mode: 'full' };
  f.stored[TAB_CLOSED_KEY] = false;
  return f;
}
test('agreement pins once beside a user tab, without focus or changing discard policy', async () => {
  const f = fixture();
  await f.observer.configure('full');
  await Promise.all([f.observer.openPin(), f.observer.openPin()]);
  assert.deepEqual(effects(f), [['create', { url: pin.url, pinned: true, active: false, windowId: 2 }]]);
  assert.equal(f.stored[TAB_CLOSED_KEY], false);
});
const opened = ['create', { url: pin.url, pinned: true, active: false, windowId: 2 }];
const loaded = ['update', 7, { url: pin.url }];
const front = id => ['update', id, { active: true }];
for (const answer of [undefined, true, false]) test('agreement beside a user pin that reported ' + answer, async () => {
  const f = fixture({ tabs: [pin, ordinary] });
  if (answer !== undefined) f.answers.set(7, answer);
  await f.observer.configure('full');
  await f.observer.openPin(); await f.observer.openPin();
  assert.deepEqual(effects(f), answer === undefined ? [opened] : []);
  assert.equal(f.observer.awaitsAnswer, answer === undefined);
});
for (const kind of ['silent','signed out','answered','loading','offline','used','user pin']) {
  test('an update loads the recorded pin once for each script, ' + kind, async t => {
    const f = start([pin, ordinary]);
    if (kind !== 'user pin') f.stored[OWN_PIN_KEY] = { id: 7, script: 'older' };
    await f.observer.configure('full', true);
    if (kind === 'used') {
      const before = worker(f);
      f.api.tabs.onActivated.emit({ tabId: 7 });
      await before.drain();
    }
    if (kind === 'answered') f.answers.set(7, true);
    if (kind === 'loading') f.browserTabs.get(7).status = 'loading';
    if (kind === 'offline') Object.defineProperty(navigator, 'onLine', { configurable:true, value:false });
    t.after(() => { delete navigator.onLine; });
    const load = async () => {
      // An update and a browser start both clear the session.
      const next = worker(f, true);
      await next.configure('full'); await tick(next, false); await tick(next);
      if (kind === 'signed out') { f.answers.set(7, false); next.identityChanged(); await next.drain(); await tick(next); }
    };
    await load(); await load();
    const loads = ['silent','signed out'].includes(kind) ? [loaded] : [];
    assert.deepEqual(effects(f), loads);
    if (!loads.length) return;
    f.answers.clear();
    f.stored[OWN_PIN_KEY].script = 'another';
    await load(); await load();
    assert.deepEqual(effects(f), [loaded, loaded]);
  });
}
for (const kind of ['restored','two pins','other page']) test('a browser start keeps the record of its own pin only, ' + kind, async () => {
  const restored = { ...pin, id: 9, url: kind === 'other page' ? pin.url + 'my/chats/' : pin.url };
  const f = start(kind === 'two pins' ? [restored, pin] : [restored]);
  f.stored[OWN_PIN_KEY] = { id: 5, script: 'older' };
  const next = worker(f, true);
  await next.configure('full'); await tick(next);
  assert.deepEqual(effects(f), kind === 'restored' ? [['update', 9, { url: pin.url }]] : []);
  assert.equal(f.stored[OWN_PIN_KEY]?.id, kind === 'restored' ? 9 : undefined);
});
test('closing the browser keeps the record, closing or unpinning the pin ends it', async () => {
  for (const kind of ['browser','pin','unpin']) {
    const f = start([pin]);
    f.stored[OWN_PIN_KEY] = { id: 7, script: CAPTURE_CONTROLLER_VERSION };
    const next = worker(f);
    await next.configure('full');
    if (kind === 'unpin') change(f, 7, { pinned: false }); else closeTab(f, 7, kind === 'browser');
    await next.drain();
    assert.equal(f.stored[OWN_PIN_KEY]?.id, kind === 'browser' ? 7 : undefined);
  }
});
test('its own pin loads once after each loss of its account, when another tab names one, within the recovery limit', async t => {
  t.mock.timers.enable({ apis:['Date'], now:1000000 });
  const f = start([pin, ordinary]);
  f.stored[OWN_PIN_KEY] = { id: 7, script: CAPTURE_CONTROLLER_VERSION };
  let next = worker(f);
  await next.configure('full');
  const report = async answers => {
    for (const [id, value] of Object.entries(answers)) f.answers.set(Number(id), value);
    next.identityChanged(); await next.drain(); await tick(next);
  };
  await report({ 7: false, 8: false });
  await report({ 7: 'error', 8: true });
  assert.deepEqual(effects(f), [], 'an answer after the sign-in leaves nothing to load');
  Object.defineProperty(navigator, 'onLine', { configurable: true, value: false });
  t.after(() => { delete navigator.onLine; });
  await report({ 7: 90000 });
  assert.deepEqual(effects(f), [], 'a load without a network would be lost');
  delete navigator.onLine;
  await report({});
  assert.deepEqual(effects(f), [loaded]);
  // The page still fails, or repeats what it knew before the load.
  for (const answer of ['error', 90000]) { t.mock.timers.tick(900000); await report({ 7: answer }); }
  next = worker(f);
  await next.configure('full'); await report({});
  assert.deepEqual(effects(f), [loaded], 'also after the worker has restarted');
  await report({ 7: Date.now(), 8: false });
  assert.equal(effects(f).length, 1, 'no tab names an account');
  next = worker(f);
  await next.configure('full'); await report({ 8: true });
  assert.deepEqual(effects(f), [loaded, loaded]);
  t.mock.timers.tick(1); await report({ 7: Date.now() });
  assert.equal(effects(f).length, 2, 'another loss within the limit waits');
  t.mock.timers.tick(900000); await report({});
  assert.equal(effects(f).length, 3);
});
test('a press loads its own pin when that pin named no account, never one the user has used', async () => {
  for (const kind of ['silent','signed out','error','known','used']) {
    const f = start([pin]);
    f.stored[OWN_PIN_KEY] = { id: 7, script: CAPTURE_CONTROLLER_VERSION };
    if (['signed out','error','known'].includes(kind)) f.answers.set(7, kind === 'error' ? kind : kind === 'known');
    const next = worker(f);
    await next.configure('full');
    if (kind === 'used') f.api.tabs.onActivated.emit({ tabId: 7 });
    await Promise.all([next.openPin(), next.openPin()]);
    assert.deepEqual(effects(f), kind === 'known' ? [] : kind === 'used' ? [opened] : [loaded]);
  }
});
const acts = {
  clicked: f => f.api.tabs.onActivated.emit({ tabId: 7 }),
  'in front': f => { f.browserTabs.get(7).active = true; },
  unpinned: f => change(f, 7, { pinned: false }),
  gone: f => change(f, 7, { url: 'https://example.org/' }),
  paused: (f, next) => next.invalidate(),
};
for (const [cause, kind, answers, run] of [
  ['a press', 'update', {}, next => next.openPin(true)],
  ['an update', 'update', {}, next => next.configure('full')],
  ['a later sign-in', 'update', { 7: 1, 8: true }, next => tick(next)],
  ['another pin that names the account', 'remove', { 8: true }, next => tick(next)],
]) for (const act of Object.keys(acts)) test(`nothing loads or removes our pin after the user has acted, ${cause}, ${act}`, async () => {
  // The user acts right after the first, the second, … record is written. Zero is the run without an act.
  for (let write = 0, writes = 1; write <= writes; write++) {
    const f = start([pin, { ...ordinary, pinned: kind === 'remove' }]);
    f.stored[OWN_PIN_KEY] = { id: 7, script: cause === 'an update' ? 'older' : CAPTURE_CONTROLLER_VERSION };
    const next = worker(f);
    await next.configure('full', cause === 'an update');
    for (const [id, value] of Object.entries(answers)) f.answers.set(Number(id), value);
    f.calls.length = 0;
    let count = 0, acted = write ? Infinity : 0;
    for (const area of [f.api.storage.local, f.api.storage.session]) {
      const set = area.set;
      area.set = async values => {
        await set(values);
        if (++count === write && f.browserTabs.has(7)) { acts[act](f, next); acted = f.calls.length; }
      };
    }
    await run(next)?.catch(() => undefined); await next.drain();
    if (!write) writes = count;
    const ours = f.calls.slice(acted).filter(([call, id]) => ['update', 'remove'].includes(call) && id === 7);
    assert.deepEqual(ours.map(([call]) => call), write ? [] : [kind], `write ${write}`);
  }
});
test('the script version is on record before its load starts', async () => {
  const f = start([pin]), recorded = [];
  f.stored[OWN_PIN_KEY] = { id: 7, script: 'older' };
  const update = f.api.tabs.update;
  f.api.tabs.update = (...args) => { recorded.push(f.stored[OWN_PIN_KEY].script); return update(...args); };
  await worker(f, true).configure('full');
  assert.deepEqual(recorded, [CAPTURE_CONTROLLER_VERSION]);
});
const answerTimers = () => {
  const due = new Set();
  return { due, scheduler: { setTimeout(fn, ms) { if (ms === 20000) due.add(fn); return fn; }, clearTimeout(fn) { due.delete(fn); } },
    async fire(next) { for (const fn of [...due]) fn(); for (let i = 0; i < 5; i++) await next.drain(); } };
};
for (const [kind, tabs, known, answer, shown] of [
  ['no tab, named', [], {}, true, null],
  ['no tab, signed out', [], {}, false, 12],
  ['no tab, silent', [], {}, undefined, 12],
  ['unread tab, named', [ordinary], {}, true, null],
  ['unread tab, signed out', [ordinary], {}, false, 12],
  ['unread tab, silent', [ordinary], {}, undefined, 12],
  ['unread pin and tab, named', [pin, { ...ordinary, active: true }], {}, true, null],
]) test('a press opens its pin behind the page and brings it forward only when the user has to look, ' + kind, async () => {
  const f = fixture({ tabs }), timers = answerTimers();
  for (const [id, value] of Object.entries(known)) f.answers.set(Number(id), value);
  const next = worker(f, false, { scheduler: timers.scheduler });
  await next.configure('full');
  await Promise.all([next.openPin(true), next.openPin(true)]);
  assert.deepEqual(effects(f), [opened]);
  assert.equal(next.awaitsAnswer, true);
  if (answer === undefined) await timers.fire(next);
  else { f.answers.set(12, answer); next.identityChanged(); await next.drain(); await next.drain(); }
  assert.deepEqual(effects(f), shown ? [opened, front(shown)] : [opened]);
  assert.deepEqual(f.calls.filter(([call]) => call === 'window'), shown ? [['window', 2, { focused: true }]] : []);
  assert.equal(next.awaitsAnswer, false);
});
test('a press that loads our pin again brings it forward only when the user has to look', async () => {
  for (const answer of [true, false, 'error', undefined]) {
    const f = start([pin]), timers = answerTimers();
    f.stored[OWN_PIN_KEY] = { id: 7, script: CAPTURE_CONTROLLER_VERSION };
    const next = worker(f, false, { scheduler: timers.scheduler });
    await next.configure('full');
    await next.openPin(true);
    change(f, 7, { status: 'loading' });
    if (answer !== undefined) f.answers.set(7, answer);
    next.identityChanged(); await next.drain(); await next.drain();
    // Only "nobody" is an answer to act on. An error can still give way to one.
    assert.deepEqual(effects(f), answer === false ? [loaded, front(7)] : [loaded]);
    assert.equal(next.awaitsAnswer, ['error', undefined].includes(answer));
    await timers.fire(next);
    assert.deepEqual(effects(f), answer === true ? [loaded] : [loaded, front(7)]);
  }
});
test('the answer of another tab leaves our pin waiting for its own', async () => {
  const f = fixture({ tabs: [ordinary] }), timers = answerTimers();
  const next = worker(f, false, { scheduler: timers.scheduler });
  await next.configure('full');
  await next.openPin(true);
  f.answers.set(8, false); next.identityChanged(); await next.drain(); await next.drain();
  assert.equal(next.awaitsAnswer, true);
  assert.deepEqual(effects(f), [opened]);
});
test('a press brings a tab of hers forward only after that tab has answered', async () => {
  for (const [tabs, answers, shown] of [
    [[ordinary], [[8, false]], 8],
    [[pin, ordinary], [[7, false], [8, false]], 8],
    [[pin, { ...ordinary, id: 9 }, ordinary], [[8, false]], 8],
    [[pin], [[7, false]], 7],
    [[pin, ordinary], [[7, true], [8, true]], 8],
    [[pin, ordinary], [[7, true], [8, false]], 8],
    [[pin, ordinary], [[7, 1], [8, true]], 8],
    [[pin, { ...ordinary, id: 9 }, ordinary], [[9, 'error'], [8, false]], 8],
  ]) {
    const f = fixture({ tabs });
    for (const [id, value] of answers) f.answers.set(id, value);
    const next = worker(f);
    await next.configure('full');
    await next.openPin(true);
    assert.deepEqual(effects(f), [front(shown)]);
    assert.equal(next.awaitsAnswer, false);
  }
});
test('a tab that names an account the others contradict does not come forward', async () => {
  const f = fixture({ tabs: [ordinary, { ...ordinary, id: 9 }] });
  f.answers.set(8, true); f.answers.set(9, 'error');
  const next = worker(f);
  await next.configure('full');
  await next.openPin(true);
  assert.deepEqual(effects(f), [opened]);
});
for (const kind of ['agreement','update','alarm','startup']) test('a pin that opened without a press stays behind, ' + kind, async () => {
  for (const silent of [true, false]) {
    const f = start(['update','alarm'].includes(kind) ? [pin] : []), timers = answerTimers();
    if (kind !== 'agreement') f.stored[OWN_PIN_KEY] = { id: 7, script: kind === 'update' ? 'older' : CAPTURE_CONTROLLER_VERSION };
    const next = worker(f, kind !== 'agreement', { scheduler: timers.scheduler });
    await next.configure('full');
    if (kind === 'agreement') await next.openPin();
    if (kind === 'alarm') { add(f, ordinary); f.answers.set(8, true); f.answers.set(7, 1); next.identityChanged(); await next.drain(); f.answers.delete(8); }
    if (kind === 'startup') await tick(next);
    const before = effects(f);
    assert.equal(before.length, 1);
    if (silent) await timers.fire(next);
    else { const id = kind === 'agreement' || kind === 'startup' ? 12 : 7;
      change(f, id, { status: 'loading' }); f.answers.set(id, false); next.identityChanged(); await next.drain(); await next.drain(); }
    assert.equal(next.awaitsAnswer, false);
    assert.deepEqual(effects(f), before);
  }
});
test('a press during the load of our pin counts for that load', async () => {
  const f = fixture({ tabs: [] }), timers = answerTimers();
  const next = worker(f, false, { scheduler: timers.scheduler });
  await next.configure('full');
  await next.openPin();
  await next.openPin(true);
  f.answers.set(12, false); next.identityChanged(); await next.drain(); await next.drain();
  assert.deepEqual(effects(f), [opened, front(12)]);
});
test('a pin the user closes, opens or replaces with a known account never comes forward', async () => {
  for (const kind of ['closed','used','unpinned','known','paused']) {
    const f = fixture({ tabs: [ordinary] }), timers = answerTimers();
    const next = worker(f, false, { scheduler: timers.scheduler });
    await next.configure('full');
    await next.openPin(true);
    if (kind === 'closed') {
      closeTab(f, 12); await next.drain();
      assert.equal(next.awaitsAnswer, false, 'a closed tab is not loading');
    }
    if (kind === 'used') f.api.tabs.onActivated.emit({ tabId: 12 });
    if (kind === 'unpinned') change(f, 12, { pinned: false });
    if (kind === 'known') f.answers.set(8, true);
    if (kind === 'paused') await next.configure('full', true);
    await timers.fire(next);
    assert.deepEqual(effects(f), [opened]);
  }
});
test('waiting ends with the answer of the loaded page or after twenty seconds', async () => {
  for (const kind of ['answer','silence']) {
    const f = fixture({ tabs: [] }), { due: timers, scheduler: timed } = answerTimers(); let changes = 0;
    const next = worker(f, false, { changed: () => { changes++; }, scheduler: timed });
    await next.configure('full');
    await next.openPin();
    assert.equal(next.awaitsAnswer, true);
    next.identityChanged(); await next.drain();
    assert.equal(next.awaitsAnswer, true, 'a page that is still loading has not answered');
    const before = changes;
    if (kind === 'answer') { f.answers.set(12, false); next.identityChanged(); await next.drain(); }
    else for (const fire of timers) fire();
    assert.equal(next.awaitsAnswer, false);
    assert.equal(changes, before + 1);
    if (kind === 'answer') assert.equal(timers.size, 0);
  }
});
test('after an update from a version without a recorded choice only a press opens a pin', async () => {
  const f = fixture({ tabs: [{ ...pin, pinned: false }] });
  f.stored.ofca_consent_v1 = { mode: 'full' };
  const next = worker(f, true);
  await next.configure('full'); await tick(next); await tick(next);
  assert.deepEqual(effects(f), []);
  await next.openPin();
  assert.deepEqual(effects(f), [opened]);
});
test('legacy Full needs a first pin, ordinary tabs hide the closed label even when silent', async () => {
  const f = fixture({ tabs: [], silent: true });
  f.stored.ofca_consent_v1 = { mode: 'full' };
  await f.observer.configure('identity');
  await tick(f.observer);
  assert.deepEqual(effects(f), []);
  assert.equal(f.observer.snapshot().closed, true);
  add(f, ordinary);
  await tick(f.observer);
  assert.equal(f.observer.snapshot().closed, false);
  assert.notEqual(f.stored[TAB_CLOSED_KEY], false);
  change(f, 8, { pinned: true });
  await f.observer.drain();
  assert.equal(f.stored[TAB_CLOSED_KEY], false);
});
test('ordinary close never suppresses a missing pin, even beside another ordinary tab', async () => {
  const f = start([ordinary, { ...ordinary, id: 9 }]);
  await f.observer.configure('identity');
  closeTab(f, 9);
  await tick(f.observer);
  assert.equal(f.browserTabs.get(12)?.pinned, true);
  closeTab(f, 8);
  await f.observer.drain();
  assert.equal(f.stored[TAB_CLOSED_KEY], false);
});
for (const paused of [true,false]) test('closing the pin survives ordinary visits and restart, Pause first ' + paused, async () => {
  const f = start([pin, ordinary]);
  await f.observer.configure('full', paused);
  const next = worker(f);
  closeTab(f);
  await next.configure('full', true);
  assert.equal(f.stored[TAB_CLOSED_KEY], true);
  assert.equal(next.snapshot().closed, false);
  closeTab(f, 8);
  add(f, ordinary); closeTab(f, 8);
  await next.drain();
  const restart = worker(f,true);
  await restart.configure('identity'); await tick(restart);
  assert.deepEqual(effects(f), []);
  assert.equal(restart.snapshot().closed, true);
  await restart.openPin();
  assert.equal(f.stored[TAB_CLOSED_KEY], false);
  await restart.configure('full', true);
  assert.equal(restart.snapshot().attached, false);
});
test('window close never stops the pin, only zero remaining windows renews startup', async () => {
  const f = start([pin]);
  await f.observer.configure('identity');
  closeTab(f, 7, true);
  f.api.windows.onRemoved.emit(2);
  await tick(f.observer);
  assert.deepEqual(effects(f), []);
  assert.equal(f.stored[TAB_CLOSED_KEY], false);
  f.api.windows.getAll = async () => [];
  f.api.windows.onRemoved.emit(1);
  await f.observer.drain();
  const next = worker(f);
  await next.configure('identity');
  await tick(next);
  assert.equal(effects(f).length, 1);
});
test('unpin and navigation off site do not count as a close', async () => {
  for (const fields of [{ pinned:false }, { url:'https://example.org/' }]) {
    const f = start([pin]);
    await f.observer.configure('full');
    change(f, 7, fields);
    await f.observer.drain();
    closeTab(f); await f.observer.drain();
    assert.equal(f.stored[TAB_CLOSED_KEY], false);
  }
});
test('Preview, ordinary worker load and Pause create nothing', async () => {
  const f = fixture({ tabs: [] });
  f.stored[TAB_CLOSED_KEY] = false;
  for (const mode of ['preview', 'identity', 'full', null]) {
    await f.observer.configure(mode);
    await tick(f.observer);
  }
  assert.deepEqual(effects(f), []);
});
test('a session started during Pause can open after Resume and an update', async () => {
  const f = start();
  f.stored.ofca_consent_v1 = { mode:'paused', resume_mode:'full' };
  f.observer.start();
  f.api.runtime.onInstalled.emit({ reason:'update' });
  await f.observer.configure('full',true); await tick(f.observer);
  assert.deepEqual(effects(f), []);
  await f.observer.configure('identity'); await tick(f.observer);
  assert.equal(effects(f).length, 1);
});
for (const reason of ['app','permission','pause','create','incognito','window','offline','other pin']) {
  test('startup waits for a successful creation, interrupted by ' + reason, async t => {
    const f = start();
    await f.observer.configure('identity');
    const create = f.api.tabs.create, window = f.api.windows.getLastFocused;
    if (reason === 'incognito') f.api.windows.getLastFocused = async () => ({ ...await window(), incognito:true });
    if (reason === 'window') f.api.windows.getLastFocused = async () => ({ type:'popup', id: 1 });
    if (reason === 'offline') Object.defineProperty(navigator, 'onLine', { configurable:true, value:false });
    if (reason === 'create') f.api.tabs.create = async () => { throw new Error('refused'); };
    t.after(() => { if (reason === 'offline') delete navigator.onLine; });
    let calls = 0;
    await f.observer.reconcileTabs(async () => {
      if (++calls === 2) {
        if (reason === 'permission') f.api.permissions.contains = async () => false;
        if (reason === 'pause') f.observer.invalidate();
        if (reason === 'other pin') add(f, pin);
        if (reason === 'app') return false;
      }
      return true;
    }).catch(error => assert.equal(error.message, 'refused'));
    await f.observer.drain();
    assert.deepEqual(effects(f), []);
    if (reason === 'other pin') return;
    if (reason === 'offline') delete navigator.onLine;
    f.api.windows.getLastFocused = window;
    f.api.permissions.contains = async () => true;
    f.api.tabs.create = create;
    const next = worker(f);
    await next.configure('identity');
    await tick(next, false);
    assert.deepEqual(effects(f), []);
    await Promise.all([tick(next), tick(next)]);
    assert.equal(effects(f).length, 1);
  });
}
for (const kind of ['ordinary','unloaded','frozen','loading','pending','error','used','unpin','redirect','restored','unanswered','signed out']) test('late Restore ' + kind, async () => {
  const f = start();
  await f.observer.configure('identity');
  await tick(f.observer);
  if (kind === 'used') f.api.tabs.onActivated.emit({ tabId:12 });
  if (kind === 'unpin') change(f,12,{pinned:false});
  if (kind === 'redirect') change(f,12,{url:pin.url+'my/chats'});
  await f.observer.drain();
  const next = worker(f);
  if (kind === 'error') f.api.scripting.executeScript = async ({ target }) => {
    if (target.tabId === pin.id) throw new Error('Frame with ID 0 is showing error page');
    return [];
  };
  add(f, kind === 'ordinary' ? ordinary : { ...pin, discarded:kind === 'unloaded', frozen:kind === 'frozen',
    status:kind === 'loading' ? 'loading' : 'complete', pendingUrl:kind === 'pending' ? pin.url : undefined });
  if (kind !== 'unanswered') f.answers.set(pin.id, kind !== 'signed out');
  await next.configure('full'); await tick(next); await next.drain();
  assert.equal(f.browserTabs.has(12), !['redirect','restored'].includes(kind));
  assert.equal(f.stored[TAB_CLOSED_KEY], false);
});
for (const kind of ['running', 'home', 'other']) test('choose at most one sleeping pin, ' + kind, async () => {
  const away = { ...pin, url:pin.url + 'my/vault/', discarded:true };
  const second = { ...pin, id:8, discarded:kind !== 'running', url:kind === 'other' ? pin.url + 'my/chats/' : pin.url };
  const f = start([away, second]);
  await f.observer.configure('identity');
  await tick(f.observer);
  assert.deepEqual(effects(f), kind === 'running' ? [] : [['update', kind === 'home' ? 8 : 7, { url:pin.url }]]);
});
for (const kind of ['discard','crash','frozen','frozen chat','used frozen','ordinary','used error','error','unavailable','active']) {
  test('recover only eligible pins at the start page, ' + kind, async () => {
    const tab = { ...pin, url: ['discard','crash','frozen chat'].includes(kind) ? pin.url+'my/chats/chat/123/' : pin.url,
      pinned:kind !== 'ordinary', active:kind === 'active', discarded:['ordinary','discard','active'].includes(kind),
      frozen:kind.includes('frozen'), status:kind === 'crash' ? 'unloaded' : 'complete' };
    const f = fixture({ tabs: [tab] });
    f.stored[TAB_CLOSED_KEY] = false;
    if (kind.includes('error') || kind === 'unavailable') f.api.scripting.executeScript = async () => {
      throw new Error(kind === 'unavailable' ? 'No host permission' : 'Frame with ID 0 is showing error page');
    };
    await f.observer.configure('full');
    if (kind.startsWith('used')) f.api.tabs.onActivated.emit({ tabId:7 });
    await tick(f.observer,false);
    assert.deepEqual(effects(f), []);
    await tick(f.observer);
    const allowed = ['discard','crash','frozen','error'].includes(kind);
    assert.deepEqual(effects(f), allowed ? [['update',7,{url:pin.url}]] : []);
  });
}
for (const reason of ['activation','unpin','pause','navigation','pending']) {
  test('a change during recovery cancels navigation, ' + reason, async () => {
    const f = start([{ ...pin, discarded:true }]);
    await f.observer.configure('identity');
    f.api.tabs.get = async () => {
      if (reason === 'pause') f.observer.invalidate();
      return { ...pin, discarded:true, active:reason === 'activation', pinned:reason !== 'unpin',
        url:reason === 'navigation' ? 'https://example.org/' : pin.url, pendingUrl:reason === 'pending' ? pin.url : undefined };
    };
    await tick(f.observer);
    assert.deepEqual(effects(f), []);
  });
}
test('unsuccessful recovery can retry after fifteen minutes across a worker restart', async t => {
  t.mock.timers.enable({ apis:['Date'], now:100000 });
  const f = start([{ ...pin, discarded:true }]);
  await f.observer.configure('full');
  f.api.tabs.update = async () => { f.calls.push(['update']); throw new Error('refused'); };
  await tick(f.observer).catch(() => {});
  const next = worker(f); await next.configure('full');
  t.mock.timers.tick(899999); await tick(next);
  assert.equal(effects(f).length, 1);
  t.mock.timers.tick(1);
  await tick(next).catch(() => {});
  assert.equal(effects(f).length, 2);
});
test('replacement during first discovery attaches the new document without creating a tab', async () => {
  const f = fixture({ tabs: [pin] });
  const query = f.api.tabs.query;
  f.api.tabs.query = async () => {
    f.api.tabs.query = query;
    const stale = await query();
    f.browserTabs.delete(pin.id);
    f.browserTabs.set(8, { ...pin, id: 8 });
    f.api.tabs.onReplaced.emit(8, pin.id);
    return stale;
  };
  await f.observer.configure('full');
  await f.observer.drain();
  assert.ok(f.calls.some(([kind, id]) => kind === 'inject' && id === 8));
  assert.deepEqual(effects(f), []);
});

for (const reason of ['activation','unpin','navigation','pending','discard','pause','permission']) {
  test('quiet reload rechecks the pin after reserving, ' + reason, async () => {
    const f = start([pin]);
    await f.observer.configure('identity');
    await assert.rejects(f.observer.reloadQuietly(7, new AbortController().signal, async () => {
      if (reason === 'pause') f.observer.invalidate();
      if (reason === 'permission') f.api.permissions.contains = async () => false;
      Object.assign(f.browserTabs.get(7), { active:reason === 'activation', pinned:reason !== 'unpin',
        url:reason === 'navigation' ? 'https://example.org/' : pin.url, pendingUrl:reason === 'pending' ? pin.url : undefined,
        discarded:reason === 'discard' });
    }), { code:'refresh_unsafe' });
    assert.deepEqual(effects(f), []);
  });
}
test('a second quiet load is refused even after the account budget has cooled', async () => {
  const f = fixture({ tabs: [pin] });
  await f.observer.configure('identity');
  let reservations = 0;
  const reload = worker => worker.reloadQuietly(pin.id, new AbortController().signal, async () => { reservations++; });
  await reload(f.observer);
  const next = worker(f);
  await next.configure('full');
  await assert.rejects(reload(next), { code: 'refresh_unsafe' });
  assert.equal(reservations, 1);
  assert.deepEqual(effects(f), [['update', 7, { url:pin.url }]]);
});
