import { WORKSPACE_MESSAGE_TYPE, WORKSPACE_STATE_KEY } from '../contracts/browser.mts';
import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { runInNewContext } from 'node:vm';
import { readFileSync } from 'node:fs';
import { build } from 'esbuild';
import { payload } from '../test-fixtures/browser-task.mjs';
import { connectionLabel, helperClosed, hasModeAccess, manualPairingAction } from '../ui/presentation.mts';
import { fullReviewIntent, FULL_REVIEW_INTENT_KEY } from '../runtime/onboarding-full-intent.mts';

const record = { version: 1, route: 'extension', journey_id: '11111111-1111-4111-8111-111111111111',
  draft_scope: { scope_id: '22222222-2222-4222-8222-222222222222', disclosure_bundle_id: 'a'.repeat(64) },
  draft: { terms_checked: true, risk_checked: true, choice: null } };
const model = { status: { consent: { mode: 'preview' }, phase: 'preview' },
  legal: { configured: true, flow: { stage: 'mode_selection', terms_event_id: 'terms', risk_event_id: 'risk' } },
  pairing: { state: 'unpaired' }, config: {}, desktopLinked: false };
const initiallyHidden = new Set([...readFileSync(new URL('../setup.html', import.meta.url), 'utf8').matchAll(/<[^>]+>/gu)]
  .filter(([tag]) => /\bclass="[^"]*\bhidden\b[^"]*"/u.test(tag))
  .map(([tag]) => /\bid="([^"]+)"/u.exec(tag)?.[1]).filter(Boolean));

// Execute the production entry point, including its ordering of initialization,
// workspace read, storage notifications and rendering. Only platform/UI ports
// are replaced; Full-review state and intent code stay in the production bundle.
const stubs = {
  'surface-client.mts': `export function createSurfaceClient(render) { return { model: fixture.model, async start() { render(this.model); } }; }
    export const send=fixture.send, openSurface=fixture.openSurface, secureExternalUrl=()=>null;
    export class NoticeError extends Error {}`,
  'presentation.mts': `export const customerJourney=()=>fixture.journey,
    desktopOwnsCapture=(model)=>(model.status?.consent.mode==='full'
      || (model.status?.consent.mode==='paused' && model.status?.consent.resume_mode==='full'))
      && model.pairing?.desktop_control===true,
    hasModeAccess=fixture.hasModeAccess, manualPairingAction=fixture.manualPairingAction,
    connectionLabel=fixture.connectionLabel,helperClosed=fixture.helperClosed,canControlCapture=()=>true,
    isPreview=model=>model?.consent.mode==='preview',
    needsAgreement=()=>false, modeChoiceAvailable=()=>false;`,
  'dom.mts': `export const element=fixture.element, input=element, dialog=element, show=fixture.show, text=(id,value)=>{element(id).textContent=value};
    export const renderLoading=()=>{},renderLegalLinks=()=>{};
    export const createPageActions=()=>({busy:false,lock(){},feedback(){},bind(id,fn){fixture.actions[id]=fn}});`,
  'actions.mts': 'export const requestAnalyticsAccess=async()=>{},transition=()=>{},restoreAccess=()=>{};',
  'creator-navigation.mts': 'export const openCreatorAccount=()=>{};',
  'handoff.mts': 'export const createHandoffFinisher=()=>()=>{},returnToDesktop=()=>{};',
};
const bundle = await build({ entryPoints: [fileURLToPath(new URL('../setup.mts', import.meta.url))],
  bundle: true, write: false, format: 'iife', plugins: [{ name: 'setup-platform-ports', setup(bundler) {
    bundler.onResolve({ filter: /\.mts$/ }, ({ path }) => {
      const name = path.split('/').at(-1);
      return stubs[name] ? { path: name, namespace: 'fixture' } : undefined;
    });
    bundler.onLoad({ filter: /.*/, namespace: 'fixture' }, ({ path }) => ({ contents: stubs[path], loader: 'js' }));
  } }] });
const settle = () => new Promise((resolve) => setImmediate(resolve));

function storage() {
  const values = new Map();
  return { getItem: (key) => values.get(key) ?? null, setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key) };
}
async function initialize(saved, admitted = record, intent = null, options = {}) {
  const nodes = new Map(), actions = {}, visibility = [], calls = [];
  const element = (id) => {
    if (!nodes.has(id)) nodes.set(id, { hidden: initiallyHidden.has(id), dataset: {}, classList: { toggle() {} },
      setAttribute() {}, removeAttribute() {}, close() {}, addEventListener() {}, insertBefore() {}, querySelector: () => null });
    return nodes.get(id);
  };
  let admit;
  const admittedRead = new Promise((resolve) => { admit = resolve; });
  const listeners = [];
  const state = { intent, generation: 1, record: structuredClone(admitted), task: options.task ?? null };
  function snapshot() {
    return structuredClone({ generation: state.generation, record: state.record, browser_task: state.task,
      desktop_adopted: options.adopted === true, full_review_intent: state.intent });
  }
  const fixture = { model: structuredClone(options.model ?? model), element, actions, hasModeAccess, manualPairingAction,
    connectionLabel, helperClosed,
    journey: options.journey ?? { id: 'preview_available', title: 'Preview' },
    show(id, visible) { element(id).hidden = !visible; visibility.push([id, visible]); },
    openSurface(surface) { calls.push({ action: 'open', surface }); },
    async send(message) {
      calls.push(message);
      if (message.type !== WORKSPACE_MESSAGE_TYPE) return null;
      await admittedRead;
      if (message.action === 'snapshot') return snapshot();
      if (message.action === 'dismiss_browser_task') { state.task = null; return {}; }
      if (message.action === 'save_draft') {
        assert.equal(message.generation, state.generation);
        assert.equal(message.scope_id, state.record.draft_scope.scope_id);
        state.record.draft = structuredClone(message.draft);
        state.generation++;
        return snapshot();
      }
      throw Error('unexpected command');
    } };
  runInNewContext(bundle.outputFiles[0].text, { fixture, sessionStorage: saved,
    location: { hash: `#journey=${admitted.journey_id}` },
    document: { querySelector: element, querySelectorAll: () => [] }, window: { addEventListener() {} },
    chrome: { storage: { onChanged: { addListener: (listener) => listeners.push(listener) },
      session: { get: async () => ({ [FULL_REVIEW_INTENT_KEY]: state.intent }) } } },
    setTimeout: (callback, ms) => { const timer = setTimeout(callback, ms); timer.unref(); return timer; }, clearTimeout, console });
  await settle();
  assert.notEqual(element('main').dataset.presentationReady, 'true', 'the task remains unrevealed before worker admission');
  assert.equal(element('full-disclosure').hidden, true, 'nothing is restored before worker admission');
  admit(structuredClone(admitted));
  await settle(); await settle();
  return { fixture, calls, element, visibility, state, async removeWorkspace() {
    state.record = null;
    for (const listener of listeners) listener({ [WORKSPACE_STATE_KEY]: { oldValue: admitted } }, 'local');
    await settle();
  }, async review(value) {
    state.intent = value;
    for (const listener of listeners) listener({ [FULL_REVIEW_INTENT_KEY]: { newValue: value } }, 'session');
    await settle(); await settle();
  } };
}


for (const id of ['pairing_required', 'activation_required', 'full_ready', 'desktop_app_needed']) {
  test(`Full ${id} has one desktop handoff instead of a competing setup workflow`, async () => {
    const full = structuredClone(model); full.status.consent.mode = 'full';
    const run = await initialize(storage(), record, null, { model: full, journey: { id, title: id, body: 'State-specific description', primaryLabel: 'Open analysis', tone: id === 'full_ready' ? 'success' : 'warning' } });
    assert.equal(run.element('desktop-entry').hidden, false);
    assert.equal(run.element('desktop-entry-title').textContent, id);
    assert.equal(run.element('desktop-entry').dataset.tone, id === 'full_ready' ? 'success' : 'warning');
    if (id === 'full_ready') assert.equal(run.element('desktop-setup-code').hidden, true);
    for (const section of ['mode-choice', 'access-card', 'journey-card']) assert.equal(run.element(section).hidden, true);
    assert.ok(run.calls.every(call => ['snapshot'].includes(call.action)));
  });
}

test('a deleted setup is registered again only on an explicit retry', async () => {
  const run = await initialize(storage());
  await run.removeWorkspace();
  assert.equal(run.element('runtime-retry').hidden, false);
  assert.deepEqual(run.calls.map(call => call.action), ['snapshot', 'snapshot']);
  await run.fixture.actions['runtime-retry']();
  assert.deepEqual(run.calls.at(-1), { action: 'open', surface: 'setup' });
});

test('Preview-to-Full intent survives reload and keeps Preview running until an admitted task requests consent', async () => {
  const saved = storage();
  const intent = fullReviewIntent(record.journey_id, record.draft_scope);
  const first = await initialize(saved, record, intent);
  assert.equal(first.element('desktop-entry').hidden, false);
  assert.equal(first.element('full-disclosure').hidden, true);
  assert.equal(first.fixture.model.status.consent.mode, 'preview');
  const second = await initialize(saved, first.state.record, intent);
  assert.equal(second.element('desktop-entry').hidden, false);
  await second.fixture.actions['desktop-back']();
  const third = await initialize(saved, second.state.record, intent);
  assert.equal(third.element('desktop-entry').hidden, true);
  assert.equal(third.element('preview-metrics').hidden, false);
});

test('a saved workspace Full choice survives loss of tab storage after browser restart', async () => {
  const resumed = structuredClone(record); resumed.draft.choice = { mode: 'full', stage: 'review' };
  const run = await initialize(storage(), resumed);
  assert.equal(run.element('desktop-entry').hidden, false);
  assert.equal(run.fixture.model.status.consent.mode, 'preview');
});

test('only the admitted task opens Full consent; declining it preserves Preview', async () => {
  const task = { task: { ...payload().task, journey_id: record.journey_id }, draft_scope: record.draft_scope };
  const run = await initialize(storage(), record, null, { task });
  assert.equal(run.element('desktop-entry').hidden, true);
  assert.equal(run.element('full-disclosure').hidden, false);
  assert.equal(run.fixture.model.status.consent.mode, 'preview');
  await run.fixture.actions['full-secondary']();
  assert.ok(run.calls.some(call => call.action === 'dismiss_browser_task'));
  assert.equal(run.element('mode-choice').hidden, true);
  assert.equal(run.element('preview-metrics').hidden, false);
});

for (const mismatch of ['journey', 'creator', 'disclosure']) {
  test(`a different ${mismatch} cannot restore Full intent`, async () => {
    const saved = storage(), prior = structuredClone(record);
    if (mismatch === 'journey') prior.journey_id = crypto.randomUUID();
    if (mismatch === 'creator') prior.draft_scope.scope_id = crypto.randomUUID();
    if (mismatch === 'disclosure') prior.draft_scope.disclosure_bundle_id = 'b'.repeat(64);
    const previous = await initialize(saved, prior, fullReviewIntent(prior.journey_id, prior.draft_scope));
    assert.equal(previous.element('desktop-entry').hidden, false);
    const run = await initialize(saved, record);
    assert.equal(run.element('desktop-entry').hidden, true);
    assert.equal(run.element('preview-metrics').hidden, false);
    assert.ok(!run.visibility.some(([id, visible]) => id === 'full-disclosure' && visible));
  });
}
