import assert from 'node:assert/strict';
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
async function surface(t, entry, mode = 'off', { unavailable = false, pairing = 'unavailable' } = {}) {
  const bundle = await build({
    entryPoints: [fileURLToPath(new URL(`../${entry}.mts`, import.meta.url))],
    bundle: true, write: false, format: 'iife',
  });
  class HTMLElement {}
  class HTMLInputElement extends HTMLElement {}
  class HTMLButtonElement extends HTMLElement {}
  class HTMLDialogElement { close() { this.open = false; } }
  const nodes = new Map();
  const node = (id) => {
    if (!nodes.has(id)) {
      const listeners = new Map();
      const control = id === 'mode-details' ? new HTMLDialogElement()
        : ['terms-accepted', 'risk-acknowledged'].includes(id) ? new HTMLInputElement() : new HTMLButtonElement();
      nodes.set(id, Object.assign(control, { dataset: {}, disabled: false, checked: false, textContent: '',
        classList: { toggle(name, value) { if (name === 'hidden') nodes.get(id).hidden = value; } },
        attributes: {}, setAttribute(name, value) { this.attributes[name] = value; },
        removeAttribute(name) { delete this.attributes[name]; },
        getClientRects: () => [], scrollIntoView() {}, querySelector: () => null, closest: node,
        getAttribute(name) { return this.attributes[name]; },
        addEventListener: (type, fn) => listeners.set(type, fn), dispatch: (type) => listeners.get(type)?.() }));
    }
    return nodes.get(id);
  };
  const model = { status: { consent: { mode, resume_mode: mode === 'paused' ? 'full' : null }, phase: mode,
    capture_control_owner: 'unknown', delivery: { transport_state: 'disconnected' }, brain_reachable: false },
    legal: { configured: true, flow: { stage: 'pre_mode', transaction_id: 'fixture-review', terms_event_id: null, risk_event_id: null } } };
  let action = null;
  const pagehide = event(), storageChanged = event();
  const port = { onMessage: event(), onDisconnect: event(), disconnect() {}, postMessage(message) {
    if (message.type === 'status') queueMicrotask(() => port.onMessage.emit({ state: pairing, desktop_control: model.status.capture_control_owner === 'desktop' }));
  } };
  const sandbox = {
    chrome: { runtime: { getURL: () => 'fixture', getManifest: () => ({ version: '1' }), connect() {
      if (unavailable) throw new Error('worker_unavailable');
      return port;
    }, async sendMessage(message) {
      if (unavailable) throw new Error('worker_unavailable');
      if (message.type === 'ofca.ui.snapshot') return { ok: true, result: structuredClone(model) };
      if (action) return action(message);
      throw new Error('unexpected_command');
    } }, storage: { onChanged: storageChanged, session: { async get() { return {}; } } } },
    URL, TextEncoder, AbortController, setTimeout, clearTimeout, requestAnimationFrame: setImmediate, HTMLElement, HTMLDialogElement, HTMLButtonElement, HTMLInputElement,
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
      model.status.capture_control_owner = value;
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
  await tick();
  assert.equal(h.node('main').attributes['aria-busy'], 'false');
  assert.equal(h.node(id).checked, true);
  assert.equal(messages.length, 1);
  assert.equal(messages[0].type, `ofca.legal-activation.${command}`);
  assert.equal(messages[0].transactionId, 'fixture-review');
  assert.equal(h.node('enable-preview').disabled, true);
});

test('Preview shows saved counts separately from the current tab and never treats attachment as counting', async t => {
  const h = await surface(t, 'setup', 'preview');
  const refresh = async (observer, preview) => {
    Object.assign(h.model.status, { observer, preview });
    h.port.onMessage.emit({ type: 'surface_changed' });
    await tick();
  };
  const empty = { message_observations: 0, chat_observations: 0, days: [] };
  const attached = { attachment: 'ready', helper: 'open' };
  await refresh(attached, empty);
  assert.equal(h.node('preview-summary').hidden, true);
  assert.equal(h.node('preview-chart').hidden, true);
  assert.equal(h.node('pause').hidden, false);
  assert.equal(h.node('open-creator').hidden, false);
  assert.equal(h.node('journey-title').textContent, 'Preview');
  assert.equal(h.node('journey-badge').textContent, '');
  await refresh({ attachment: 'checking', helper: 'none' }, { ...empty, limited: true });
  assert.equal(h.node('journey-badge').textContent, 'Not counting');
  assert.equal(h.node('preview-limit').hidden, false);
  assert.equal(h.node('preview-summary').hidden, true);
  assert.equal(h.node('reopen-background-tab').hidden, true);
  const saved = { message_observations: 10, chat_observations: 3, inbound_observations: 8,
    outbound_observations: 1, unknown_direction_observations: 1 };
  await refresh({ attachment: 'checking', helper: 'closed' }, saved);
  assert.equal(h.node('journey-badge').textContent, 'OnlyFans tab closed');
  assert.equal(h.node('reopen-background-tab').hidden, false);
  assert.equal(h.node('open-creator').hidden, true);
  assert.equal(h.node('preview-summary').hidden, false);
  assert.equal(h.node('messages-count').textContent, '10');
  assert.equal(h.node('unknown-direction').textContent, 'Unknown sender for 1 message.');
  assert.equal(h.node('preview-chart').hidden, true);
  await refresh({ attachment: 'ready', helper: 'closed' }, saved);
  assert.equal(h.node('journey-badge').textContent, 'Preview');
  assert.equal(h.node('reopen-background-tab').hidden, true);
  h.model.status.consent = { mode: 'paused', resume_mode: 'preview' };
  await refresh(attached, saved);
  assert.equal(h.node('journey-badge').textContent, 'Paused');
  assert.equal(h.node('preview-summary').hidden, false);
  assert.equal(h.node('pause').hidden, true);
  assert.equal(h.node('journey-primary').dataset.action, 'resume');
});

for (const mode of ['paused', 'full']) {
  test(mode + ' Full controls follow confirmed ownership across reconnection', async t => {
    const h = await surface(t, 'setup', mode);
    const action = mode === 'paused' ? 'resume-full' : 'pause-full';
    assert.equal(h.node(action).hidden, true);
    await h.setControl('desktop');
    const connection = () => h.node(mode === 'paused' ? 'desktop-status' : 'desktop-entry-title').textContent;
    assert.equal(connection(), 'Can’t check the connection right now.');
    assert.equal(h.node('desktop-control-note').hidden, false);
    assert.equal(h.node(action).hidden, true);
    await h.setControl('offline');
    assert.equal(connection(), 'Can’t check the connection right now.');
    assert.equal(h.node('desktop-control-note').hidden, true);
    assert.equal(h.node(action).hidden, false);
    await h.setControl('unknown');
    assert.equal(h.node(action).hidden, true);
    await h.setControl('offline');
    h.port.onDisconnect.emit();
    assert.equal(h.node(action).hidden, true, 'a dropped port invalidates the last offline state');
  });
}

test('setup reconnecting hides desktop actions and the setup-code hint', async (t) => {
  const h = await surface(t, 'setup', 'full');
  h.port.onDisconnect.emit();
  assert.equal(h.node('desktop-entry-title').textContent, 'Reconnecting to the extension');
  assert.equal(h.node('desktop-icon-mark').dataset.icon, 'pending');
  for (const id of ['open-desktop', 'download-desktop', 'desktop-setup-code']) {
    assert.equal(h.node(id).hidden, true, id);
  }
});

test('Settings asks for the update when the desktop app refused to pair because it is older', async t => {
  for (const [pairing, guidance, connection] of [
    ['desktop_update_needed', 'Update the desktop app on this computer.', 'Not connected'],
    ['pairing_failed', 'Open the desktop app on this computer.', 'Connection not confirmed'],
  ]) {
    const h = await surface(t, 'options', 'full', { pairing });
    assert.equal(h.node('brain-status').textContent, guidance);
    assert.equal(h.node('delivery-status').textContent, connection);
  }
});

test('Setup and Options recover passively when the worker returns', async t => {
  for (const page of ['setup', 'options']) {
    const h = await surface(t, page, 'off', { unavailable: true });
    assert.equal(h.node('runtime-unavailable').hidden, false);
    if (page === 'setup') {
      assert.equal(h.node('runtime-body').textContent, 'Connection interrupted. Reconnecting…');
      assert.equal(h.node('runtime-retry').hidden, true);
    } else assert.equal(h.node('runtime-title').textContent, 'The extension is reconnecting');
    await h.recover();
    assert.equal(h.node('runtime-unavailable').hidden, true);
    assert.equal(h.node('main').dataset.ready, 'true');
  }
});
