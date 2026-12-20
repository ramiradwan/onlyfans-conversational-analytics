import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { runInNewContext } from 'node:vm';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { build } from 'esbuild';

const tick = () => new Promise(setImmediate);
function event() {
  const listeners = new Set();
  return { addListener: (fn) => listeners.add(fn), removeListener: (fn) => listeners.delete(fn),
    emit: (...args) => { for (const fn of listeners) fn(...args); } };
}
async function surface(t, entry, mode = 'off', { unavailable = false } = {}) {
  const bundle = await build({
    entryPoints: [fileURLToPath(new URL(`../${entry}.js`, import.meta.url))],
    bundle: true, write: false, format: 'iife',
  });
  const nodes = new Map();
  const node = (id) => {
    if (!nodes.has(id)) {
      const listeners = new Map();
      nodes.set(id, { dataset: {}, disabled: false, checked: false, textContent: '',
        classList: { toggle(name, value) { if (name === 'hidden') nodes.get(id).hidden = value; } },
        attributes: {}, setAttribute(name, value) { this.attributes[name] = value; },
        removeAttribute(name) { delete this.attributes[name]; },
        getClientRects: () => [], scrollIntoView() {}, querySelector: () => null,
        addEventListener: (type, fn) => listeners.set(type, fn), dispatch: (type) => listeners.get(type)?.() });
    }
    return nodes.get(id);
  };
  const model = { status: { consent: { mode, resume_mode: mode === 'paused' ? 'full' : null }, phase: mode },
    legal: { configured: true, flow: { stage: 'pre_mode', transaction_id: 'fixture-review', terms_event_id: null, risk_event_id: null } } };
  let action = null, desktopControl = false;
  const pagehide = event(), storageChanged = event();
  const port = { onMessage: event(), onDisconnect: event(), disconnect() {}, postMessage(message) {
    if (message.type === 'status') queueMicrotask(() => port.onMessage.emit({ state: 'unavailable', desktop_control: desktopControl }));
  } };
  const sandbox = {
    chrome: { runtime: { getURL: () => 'fixture', connect() {
      if (unavailable) throw new Error('worker_unavailable');
      return port;
    }, async sendMessage(message) {
      if (unavailable) throw new Error('worker_unavailable');
      if (message.type === 'ofca.ui.status') return { ok: true, status: structuredClone(model.status) };
      if (message.type === 'ofca.legal-activation.status') return { ok: true, result: structuredClone(model.legal) };
      if (action) return action(message);
      throw new Error('unexpected_command');
    } }, storage: { onChanged: storageChanged, session: { async get() { return {}; } } } },
    URL, TextEncoder, AbortController, setTimeout, clearTimeout, requestAnimationFrame: setImmediate, HTMLElement: class {},
    location: { hash: '' }, sessionStorage: { getItem() { return null; } },
    window: { addEventListener(name, fn) { if (name === 'pagehide') pagehide.addListener(fn); }, removeEventListener() {} },
    document: { visibilityState: 'visible', getElementById: node, querySelector: node, activeElement: null, body: null,
      querySelectorAll: (selector) => selector === 'button, input' ? [...nodes.values()] : [],
      addEventListener() {}, removeEventListener() {} },
    fetch: async () => ({ json: async () => ({}) }),
  };
  runInNewContext(bundle.outputFiles[0].text, sandbox);
  t.after(() => pagehide.emit());
  await tick();
  assert.equal(node('main').dataset[unavailable ? 'initialized' : 'ready'], 'true');
  return {
    node, model, port, queried: id => nodes.has(id),
    setAction(fn) { action = fn; },
    async setControl(value) {
      desktopControl = value;
      port.onMessage.emit({ type: 'surface_changed' });
      await tick();
    },
    async recover() {
      unavailable = false;
      storageChanged.emit({ recovery: { newValue: true } }, 'local');
      await tick();
    },
  };
}

for (const [id, command, field] of [
  ['terms-accepted', 'accept-terms', 'terms_event_id'],
  ['risk-acknowledged', 'acknowledge-risk', 'risk_event_id'],
]) test(`${id} writes only its own action and recovers a lost response`, async (t) => {
  const h = await surface(t, 'setup'); const messages = [];
  await h.node('start-preview').dispatch('click');
  await tick();
  h.setAction((message) => {
    messages.push(message);
    h.model.legal.flow[field] = 'fixture-receipt';
    throw Error('fixture_lost_response');
  });
  h.node(id).checked = true;
  await h.node(id).dispatch('change');
  assert.equal(h.node('main').attributes['aria-busy'], 'false');
  assert.equal(h.node(id).checked, true);
  assert.equal(messages.length, 1);
  assert.equal(messages[0].type, `ofca.legal-activation.${command}`);
  assert.equal(messages[0].transactionId, 'fixture-review');
  assert.equal(h.node('enable-preview').disabled, true);
});

test('paused Full remains a desktop handoff as control sessions change', async (t) => {
  const h = await surface(t, 'popup', 'paused');
  assert.equal(h.node('journey-primary').textContent, 'Continue in the desktop app');
  await h.setControl(true);
  assert.equal(h.node('desktop-status').textContent, 'Connected');
  assert.equal(h.node('journey-primary').textContent, 'Continue in the desktop app');
  await h.setControl(false);
  assert.equal(h.node('desktop-status').textContent, 'Not connected');
  assert.equal(h.node('journey-primary').textContent, 'Continue in the desktop app');
});

test('setup reconnecting hides desktop actions and the setup-code hint', async (t) => {
  const h = await surface(t, 'setup', 'full');
  h.port.onDisconnect.emit();
  assert.equal(h.node('desktop-entry-title').textContent, 'Reconnecting to the extension');
  assert.equal(h.node('desktop-icon-mark').dataset.icon, 'pending');
  for (const id of ['open-desktop', 'download-desktop', 'desktop-setup-code']) {
    assert.equal(h.node(id).hidden, true, id);
  }
});

test('setup and popup omit #retry-runtime and recover passively through surface-client', async (t) => {
  for (const page of ['setup', 'popup']) {
    const markup = await readFile(new URL(`../${page}.html`, import.meta.url), 'utf8');
    assert.doesNotMatch(markup, /id="retry-runtime"/);
    const section = markup.match(/<section id="runtime-unavailable"[\s\S]*?<\/section>/)?.[0] ?? '';
    assert.ok(section.includes('id="runtime-body"'), `${page}.html must include #runtime-body`);
    assert.doesNotMatch(section, /Try again/i);
    assert.ok(section.includes(page === 'setup' ? 'The app can’t connect right now.' : "The app can't connect right now."));

    const h = await surface(t, page, 'off', { unavailable: true });
    assert.equal(h.queried('retry-runtime'), false, `${page}.js must not bind #retry-runtime`);
    assert.equal(h.node('runtime-unavailable').hidden, false);
    assert.equal(h.node('runtime-body').textContent, 'Connection interrupted. Reconnecting…');
    await h.recover();
    assert.equal(h.node('runtime-unavailable').hidden, true);
    assert.equal(h.node('main').dataset.ready, 'true');
  }
});
