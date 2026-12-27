import { DESKTOP_HANDOFF_WINDOW_KEY, UI_OPEN_SURFACE_MESSAGE_TYPE } from '../contracts/browser.mts';
import test from 'node:test';
import assert from 'node:assert/strict';
import { uiSurface, allowsUiMessage, registerSurfaceNavigation, openSurfacePage, DESKTOP_HANDOFF_STORAGE_KEY } from '../runtime/ui-surfaces.mts';

const runtime = { id: 'synthetic', getURL: (path) => `chrome-extension://synthetic/${path}` };
const sender = (page, extra = {}) => ({ id: runtime.id, url: runtime.getURL(page), frameId: 0, ...extra });
test('only explicit packaged top-level UI documents are admitted', () => {
  for (const page of ['setup', 'options']) {
    assert.equal(uiSurface(sender(`${page}.html`), { runtime }), page);
    assert.equal(uiSurface(sender(`${page}.html#connection`), { runtime }), page);
  }
  for (const value of [sender('popup.html'), sender('content.js'), sender('setup.html?proxy=yes'), sender('setup.html.evil'),
    sender('setup.html', { id: 'foreign' }), sender('setup.html', { frameId: 2 }),
    sender('', { url: 'https://onlyfans.com/' }), {}, null]) assert.equal(uiSurface(value, { runtime }), null);
});
test('page command ownership leaves legal review in setup and data management in Options', () => {
  const permitted = (page, type, mode) => allowsUiMessage(sender(`${page}.html`), { type, mode }, { runtime });
  for (const page of ['setup', 'options']) {
    assert.equal(permitted(page, 'ofca.ui.status'), true);
    assert.equal(permitted(page, 'ofca.legal-activation.status'), true);
    assert.equal(permitted(page, 'ofca.legal-activation.accept-terms'), page === 'setup');
    assert.equal(permitted(page, 'ofca.ui.delete-local-data'), page === 'options');
    assert.equal(permitted(page, 'ofca.ui.clear-preview'), page === 'options');
    assert.equal(permitted(page, 'ofca.ui.transition', 'revoked'), page === 'options');
  }
  assert.equal(permitted('popup', 'ofca.ui.transition', 'full'), false);
  assert.equal(permitted('popup', 'ofca.ui.transition', 'pause'), false);
  assert.equal(permitted('popup', 'ofca.ui.transition', 'paused'), false);
  assert.equal(permitted('popup', 'ofca.ui.transition', 'resume'), false);
  for (const mode of ['pause', 'resume']) {
    assert.equal(permitted('setup', 'ofca.ui.transition', mode), true);
    assert.equal(permitted('options', 'ofca.ui.transition', mode), false);
  }
  assert.doesNotThrow(() => permitted('setup', {}));
});
test('concurrent opens reuse the setup tab and explicit section navigation stays same-document', async () => {
  let listener; const contexts = [], updates = [], focused = [];
  const api = { runtime: { ...runtime, onMessage: { addListener(fn) { listener = fn; } }, getContexts: async () => contexts },
    tabs: { async create({ url }) { contexts.push({ documentUrl: url, tabId: 8, windowId: 3 }); },
      async update(id, options) { updates.push({ id, ...options }); } },
    windows: { async update(id, options) { focused.push({ id, ...options }); } } };
  registerSurfaceNavigation(api);
  const open = (surface, section = '') => new Promise((resolve) => {
    assert.equal(listener({ type: UI_OPEN_SURFACE_MESSAGE_TYPE, surface, section }, sender('options.html'), resolve), true);
  });
  assert.deepEqual(await Promise.all([open('setup'), open('setup')]), [{ ok: true }, { ok: true }]);
  assert.equal(contexts.length, 1); assert.deepEqual(updates, [{ id: 8, active: true }]);
  assert.deepEqual(focused, [{ id: 3, focused: true }]);
  await open('setup', 'full');
  assert.equal(updates.at(-1).url, runtime.getURL('setup.html#full'));
  assert.equal(listener({ type: UI_OPEN_SURFACE_MESSAGE_TYPE, surface: 'setup', section: 'https://other.test' }, sender('options.html'), () => {}), false);
  assert.equal(listener({ type: UI_OPEN_SURFACE_MESSAGE_TYPE, surface: 'setup', section: '' }, sender('content.js'), () => {}), false);
});

test('the desktop handoff opens a compact window centred on the desktop tab and records it', async () => {
  const created = [], stored = {};
  const api = { runtime: { ...runtime, getContexts: async () => [] },
    storage: { session: { async set(value) { Object.assign(stored, value); } } },
    tabs: { async create() { throw new Error('a tab is not the handoff presentation'); } },
    windows: { async get(id) { assert.equal(id, 4); return { left: 100, top: 50, width: 1480, height: 960 }; },
      async create(options) { created.push(options); } } };
  await openSurfacePage(api, { surface: 'setup', section: 'desktop', presentation: 'window', anchorTab: { id: 12, windowId: 4 } });
  assert.deepEqual(created, [{ url: runtime.getURL('setup.html#desktop'), type: 'popup', focused: true,
    width: 480, height: 760, left: 600, top: 150 }]);
  assert.deepEqual(stored[DESKTOP_HANDOFF_STORAGE_KEY], { tab_id: 12, window_id: 4 });
  await assert.rejects(openSurfacePage(api, { surface: 'setup', section: 'https://other.test', presentation: 'window' }));
  await assert.rejects(openSurfacePage(api, { surface: 'popup', section: '' }));
});

test('the desktop handoff focuses an existing setup page instead of opening another', async () => {
  const updates = [], focused = [];
  const api = { runtime: { ...runtime, getContexts: async () => [{ tabId: 8, windowId: 3, documentUrl: runtime.getURL('setup.html') }] },
    storage: { session: { async set() {} } },
    tabs: { async update(id, options) { updates.push({ id, ...options }); } },
    windows: { async update(id, options) { focused.push({ id, ...options }); }, async create() { throw new Error('duplicate'); } } };
  await openSurfacePage(api, { surface: 'setup', section: 'desktop', presentation: 'window', anchorTab: { id: 12, windowId: 4 } });
  assert.deepEqual(updates, [{ id: 8, active: true, url: runtime.getURL('setup.html#desktop') }]);
  assert.deepEqual(focused, [{ id: 3, focused: true }]);
});

test('opening Settings from setup exits the history task even if the owner kept that tab open', async () => {
  const updates = [];
  const api = {
    runtime: { ...runtime, getContexts: async () => [{ tabId: 8, windowId: 3, documentUrl: runtime.getURL('options.html#history') }] },
    tabs: { async update(id, options) { updates.push({ id, ...options }); } },
    windows: { async update() {} },
  };
  await openSurfacePage(api, { surface: 'options' });
  assert.deepEqual(updates, [{ id: 8, active: true, url: runtime.getURL('options.html') }]);
});

test('history handoff updates its owned popup scope without claiming a customer tab', async () => {
  for (const owned of [true, false]) {
    const priorUrl = runtime.getURL('options.html#connection');
    const saved = { [DESKTOP_HANDOFF_WINDOW_KEY]: { window_id: owned ? 3 : 99, url: priorUrl } };
    const updates = [];
    const api = { runtime: { ...runtime, getContexts: async () => [{ tabId: 8, windowId: 3, documentUrl: priorUrl }] },
      storage: { session: { async get() { return saved; }, async set(value) { Object.assign(saved, value); } } },
      tabs: { async update(id, options) { updates.push({ id, ...options }); } },
      windows: { async update() {}, async create() { assert.fail('duplicate window'); } } };
    await openSurfacePage(api, { surface: 'options', section: 'history', presentation: 'window' });
    assert.equal(updates[0].url, runtime.getURL('options.html#history'));
    assert.equal(saved[DESKTOP_HANDOFF_WINDOW_KEY].url, owned ? runtime.getURL('options.html#history') : priorUrl);
  }
});

test('navigation cannot create a Full presentation choice, including from the retired popup', async () => {
  let listener;
  const calls = [];
  const api = { runtime: { ...runtime, onMessage: { addListener(fn) { listener = fn; } } } };
  registerSurfaceNavigation(api, async request => { calls.push(request); });
  const message = { type: UI_OPEN_SURFACE_MESSAGE_TYPE, surface: 'setup', section: 'full', requestedFull: true };
  assert.equal(listener(message, sender('setup.html'), () => {}), false);
  assert.equal(listener(message, sender('options.html'), () => {}), false);
  assert.equal(listener(message, sender('popup.html'), () => {}), false);
  assert.deepEqual(calls, []);
  const open = { type: message.type, surface: 'setup', section: 'full' };
  assert.equal(listener(open, sender('popup.html'), () => {}), false);
  await new Promise(resolve => assert.equal(listener(open, sender('options.html'), resolve), true));
  assert.deepEqual(calls, [{ surface: 'setup', section: 'full' }]);
});
