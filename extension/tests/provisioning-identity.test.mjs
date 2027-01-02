import assert from 'node:assert/strict';
import { workerEntries, workerFixture } from './worker-fixture.mjs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { identityNavigation, tick } from '../test-fixtures/identity-navigation.mjs';
import { assertCaptureContext } from '../runtime/capture-context.mts';
import { PAGE_CONTROL_VERSION } from '../capture/envelopes.mts';
import { payload } from '../test-fixtures/browser-task.mjs';

import { build } from 'esbuild';

import { createCompanionClient } from '../runtime/companion-client.mts';
import {
  PROVISIONING_IDENTITY_MESSAGE_TYPE,
  PROVISIONING_IDENTITY_STORAGE_KEY,
  PROVISIONING_IDENTITY_STORAGE_SCHEMA,
  createProvisioningIdentityBridge,
} from '../transport/provisioning-identity.mts';

test('worker composition can construct the identity bridge before the consent owner', () => {
  const chromeApi = {
    runtime: { onMessage: { addListener() {} } },
    storage: { session: {} },
  };
  const bridge = createProvisioningIdentityBridge({
    chromeApi,
    currentConsent: () => assert.fail('consent is unavailable during construction'),
  });
  assert.equal(typeof bridge.register, 'function');
});

const CONSENT = { mode: 'full', consent_epoch: '10000000-0000-4000-8000-000000000008' };
const CONTENT_SENDER = Object.freeze({
  id: 'synthetic-extension-id',
  frameId: 0,
  url: 'https://onlyfans.com/my/chats',
  tab: { id: 17 },
  documentId: 'document-a',
  documentLifecycle: 'active',
});
const PAGE_EPOCH_A = '10000000-0000-4000-8000-000000000001';
const PAGE_EPOCH_B = '10000000-0000-4000-8000-000000000002';
const PAGE_EPOCH_C = '10000000-0000-4000-8000-000000000003';

for (const order of ['reset-first', 'url-first']) {
  test(`same-document pending presentation needs no complete event (${order})`, async () => {
    const h = identityNavigation(); await h.confirm();
    let guard;
    await h.identity.withCaptureContext(h.sender, async (_context, current) => { guard = current; });
    await h.navigate(order);
    assert.equal(h.refreshes.length, 1, 'the fence probes frame zero without complete');
    assert.deepEqual(h.refreshes[0], [17, { type: 'ofca.capture.control', version: PAGE_CONTROL_VERSION, action: 'refresh_identity' }, { frameId: 0 }]);
    assert.equal(await h.identity.presentedAccountId(), 'synthetic-creator');
    assert.deepEqual(await h.identity.presentedProfile(), { creator_account_id: 'synthetic-creator',
      display_name: 'Synthetic Creator', username: 'synthetic_handle' });
    assert.equal(await h.identity.currentAccountId(), null, 'pairing still requires confirmation');
    assert.equal(await h.identity.currentProfile(), null);
    assert.equal((await h.identity.contextFor(h.sender)).observed_platform_id, null);
    assert.throws(guard, { code: 'stale_capture_context' });
    h.identity.unregister();
  });
  for (const clear of ['new-document', 'confirmed-null', 'different-account', 'removed', 'clear', 'consent', 'startup', 'installed']) {
    test(`pending presentation clears for ${clear} (${order})`, async () => {
      const h = identityNavigation(); await h.confirm(); await h.navigate(order);
      assert.equal(await h.identity.presentedAccountId(), 'synthetic-creator');
      if (clear === 'new-document') await h.reset({ ...h.sender, documentId: 'replacement-document' });
      if (clear === 'confirmed-null') await h.confirm(null);
      if (clear === 'different-account') await h.confirm('synthetic-other');
      if (clear === 'removed') h.chromeApi.tabs.onRemoved.emit(17);
      if (clear === 'clear') await h.identity.clearContexts();
      if (clear === 'consent') h.consent.consent_epoch = PAGE_EPOCH_C;
      if (clear === 'startup') h.chromeApi.runtime.onStartup.emit();
      if (clear === 'installed') h.chromeApi.runtime.onInstalled.emit({ reason: 'update' });
      await tick();
      assert.equal(await h.identity.presentedAccountId(), clear === 'different-account' ? 'synthetic-other' : null);
      if (clear !== 'different-account') {
        await h.reset();
        assert.equal(await h.identity.presentedAccountId(), null, 'a later reset cannot revive cleared memory');
      }
      h.identity.unregister();
    });
  }
}

test('presentation waits for post-fence proof and does not inherit an unproven document', async () => {
  const h = identityNavigation(); await h.confirm();
  let refresh;
  h.refresh = () => new Promise(resolve => { refresh = resolve; });
  h.fence(); await tick();
  let settled = false;
  const account = h.identity.presentedAccountId().then(value => { settled = true; return value; });
  await tick(); assert.equal(settled, false);
  await h.reset({ ...h.sender, documentId: 'replacement-document' }); refresh();
  assert.equal(await account, null);
  h.identity.unregister();
});

test('an acknowledged refresh waits for the asynchronous same-document reset', async () => {
  const h = identityNavigation(); await h.confirm();
  h.fence(); await tick();
  let settled = false;
  const account = h.identity.presentedAccountId().then(value => { settled = true; return value; });
  await tick(); assert.equal(settled, false);
  await h.reset();
  assert.equal(await account, 'synthetic-creator');
  h.identity.unregister();
});

test('an unproven fence expires to unknown and never restores cached capture authority', async () => {
  const h = identityNavigation(); await h.confirm(); h.fence();
  assert.equal(await h.identity.presentedAccountId(), null);
  assert.equal(await h.identity.currentAccountId(), null);
  h.identity.unregister();
});

test('a reset queued before the latest fence cannot prove that fence', async () => {
  const h = identityNavigation(); await h.confirm();
  let publish;
  const original = h.chromeApi.storage.session.set;
  h.chromeApi.storage.session.set = (value, callback) => new Promise(resolve => {
    publish = async () => { await original(value, callback); resolve(); };
  });
  const resetting = h.reset();
  while (!publish) await tick();
  h.fence(); h.chromeApi.storage.session.set = original;
  await publish(); await resetting; await tick();
  let settled = false;
  const account = h.identity.presentedAccountId().then(value => { settled = true; return value; });
  await tick(); assert.equal(settled, false);
  await h.reset(); assert.equal(await account, 'synthetic-creator');
  h.identity.unregister();
});

test('a cold bridge remembers its persisted confirmation before a reset and URL fence', async () => {
  const h = identityNavigation(); await h.confirm(); h.identity.unregister();
  const cold = createProvisioningIdentityBridge({ chromeApi: h.chromeApi, currentConsent: () => h.consent });
  cold.register();
  await h.reset();
  h.refresh = () => h.reset(); h.fence(); await tick(); await tick();
  assert.equal(await cold.presentedAccountId(), 'synthetic-creator');
  assert.equal(await cold.currentAccountId(), null);
  cold.unregister();
});

function storageArea(values) {
  return {
    get(keys, callback) {
      callback(Object.fromEntries(
        keys.filter((key) => Object.hasOwn(values, key)).map((key) => [key, values[key]]),
      ));
    },
    set(update, callback) {
      Object.assign(values, JSON.parse(JSON.stringify(update)));
      callback?.();
    },
  };
}

function bridgeHarness({ register = true, ensureReady = async () => {} } = {}) {
  const session = {};
  const local = {};
  const internalListeners = [];
  const externalListeners = [];
  const tabUpdatedListeners = [];
  const tabMessages = [];
  const chromeApi = {
    runtime: {
      id: CONTENT_SENDER.id,
      onMessage: {
        addListener(listener) { internalListeners.push(listener); },
        removeListener(listener) {
          const index = internalListeners.indexOf(listener);
          if (index >= 0) internalListeners.splice(index, 1);
        },
      },
      onMessageExternal: {
        addListener(listener) { externalListeners.push(listener); },
        removeListener(listener) {
          const index = externalListeners.indexOf(listener);
          if (index >= 0) externalListeners.splice(index, 1);
        },
      },
    },
    storage: {
      local: storageArea(local),
      session: storageArea(session),
    },
    tabs: {
      onUpdated: { addListener(listener) { tabUpdatedListeners.push(listener); }, removeListener() {} },
      async sendMessage(...args) { tabMessages.push(args); },
    },
  };
  const bridge = createProvisioningIdentityBridge({ chromeApi, currentConsent: () => CONSENT, ensureReady });
  if (register) bridge.register();
  return { bridge, chromeApi, externalListeners, internalListeners, local, session, tabUpdatedListeners, tabMessages };
}

function dispatch(listener, message, sender) {
  return new Promise((resolve) => {
    const keepAlive = listener(message, sender, resolve);
    if (keepAlive === false) queueMicrotask(() => resolve(undefined));
  });
}

async function bundledSource(relativePath) {
  const result = await build({
    entryPoints: [fileURLToPath(new URL(relativePath, import.meta.url))],
    bundle: true,
    format: 'iife',
    platform: 'browser',
    target: ['chrome138'],
    write: false,
  });
  return result.outputFiles[0].text;
}

function update(accountId, pageEpoch = PAGE_EPOCH_A) {
  return {
    type: PROVISIONING_IDENTITY_MESSAGE_TYPE,
    version: 1,
    page_epoch: pageEpoch,
    authenticated_profile: accountId === null ? null : { creator_account_id: accountId },
  };
}

test('an unknown navigation observation clears current capture authority until fresh platform evidence', async () => {
  const h = bridgeHarness();
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  assert.equal(await h.bridge.currentAccountId(), 'creator-a');
  await dispatch(h.internalListeners[0], {
    type: 'ofca.provisioning.identity.reset', version: 1, page_epoch: PAGE_EPOCH_B,
  }, CONTENT_SENDER);
  assert.equal(await h.bridge.currentAccountId(), null);
  assert.equal((await h.bridge.contextFor(CONTENT_SENDER)).observed_platform_id, null);
  await dispatch(h.internalListeners[0], update('creator-a', PAGE_EPOCH_C), CONTENT_SENDER);
  assert.equal(await h.bridge.currentAccountId(), 'creator-a');
});

const openTab = (h, id, kind = {}) => ({ ...h.sender, tab: { id, ...kind }, documentId: `document-${id}` });
const restarted = h => {
  h.identity.unregister();
  const cold = createProvisioningIdentityBridge({ chromeApi: h.chromeApi, currentConsent: () => h.consent });
  cold.register();
  return cold;
};

test('what a tab says comes from its own page until it loads again', async () => {
  const h = identityNavigation(), at = Date.now() - 1000;
  const says = async () => [...(await h.identity.signedIn()).tabs].map(([id, tab]) => [id, tab.says, tab.endedAt]);
  assert.deepEqual(await h.identity.signedIn(), { accountId: null, tabs: new Map() });
  await h.confirm(null, openTab(h, 1), { answered_at: at });
  await h.reset(openTab(h, 2), { answered_at: at });
  await h.reset(openTab(h, 3), { prior_account_id: 'synthetic-creator' });
  await h.confirm(null, openTab(h, 4, { incognito: true }), { answered_at: at });
  assert.deepEqual(await says(), [[1, 'nobody', at], [2, null, undefined]], 'a page that waits or is private says nothing');
  await h.confirm('synthetic-creator', openTab(h, 5), { answered_at: at + 1 });
  assert.deepEqual((await says()).toSorted(), [[1, null, at], [2, null, undefined], [5, 'account', undefined]]);
  h.chromeApi.tabs.onUpdated.emit(5, { status: 'loading' });
  assert.deepEqual((await says()).toSorted(), [[1, 'nobody', at], [2, null, undefined]]);
  h.identity.unregister();
});

const against = {
  nobody: (h, at, prior) => h.confirm(null, openTab(h, 18), { answered_at: at, prior_account_id: prior }),
  // With an earlier name and without a time the page would only wait for its account.
  reset: (h, at, prior) => h.reset(openTab(h, 18), { answered_at: at, prior_account_id: at && prior }),
  // Another page says that nobody is signed in and is closed again.
  async ended(h, at, prior) {
    await h.confirm(prior, openTab(h, 18), { answered_at: at && at - 1 });
    await h.confirm(null, openTab(h, 20), { answered_at: at });
    h.chromeApi.tabs.onRemoved.emit(20);
  },
};
for (const kind of Object.keys(against)) for (const restart of [false, true]) {
  test(`only a later name gets past a page that speaks against the account, ${kind}${restart ? ', after a restart' : ''}`, async () => {
    const at = Date.now() - 1000;
    for (const [label, answered, sent, prior, known] of [
      ['later', at, at + 1, 'synthetic-creator', true],
      ['from before, but arriving after it', at, at - 1, 'synthetic-creator', false],
      ['at the moment it arrived', at, at, 'synthetic-creator', true],
      ['later, on a page that named another account', at, at + 1, 'synthetic-other', false],
      ['without a time', at, undefined, 'synthetic-creator', false],
      ['against an answer without a time', undefined, at + 1, 'synthetic-creator', false],
      ['from a time that has not come', at, Date.now() + 60_000, 'synthetic-creator', false],
    ]) {
      const h = identityNavigation();
      await against[kind](h, answered, prior);
      let identity = restart ? restarted(h) : h.identity;
      await h.confirm('synthetic-creator', openTab(h, 19), { answered_at: sent });
      const expected = known ? 'synthetic-creator' : null;
      assert.equal(await identity.currentAccountId(), expected, label);
      assert.equal((await identity.signedIn()).accountId, expected, label);
      identity.unregister();
    }
  });
}

test('a later answer against the account takes it away, and a later name gives it back', async () => {
  const h = identityNavigation(), at = Date.now() - 1000;
  const known = () => h.identity.currentAccountId();
  await h.confirm('synthetic-creator', openTab(h, 18), { answered_at: at });
  await h.reset(openTab(h, 19), { answered_at: at + 1 });
  assert.equal(await known(), null, 'an error on another tab');
  await h.confirm('synthetic-creator', openTab(h, 18), { answered_at: at + 2 });
  assert.equal(await known(), 'synthetic-creator');
  await h.confirm(null, openTab(h, 19), { answered_at: at + 1 });
  assert.equal(await known(), 'synthetic-creator', 'an older sign-out that arrives late');
  await h.confirm(null, openTab(h, 20, { incognito: true }), { answered_at: at + 3 });
  assert.equal(await known(), null, 'a private window has its own sign-in');
  h.chromeApi.tabs.onRemoved.emit(20);
  await h.confirm(null, openTab(h, 19), { answered_at: at + 4 });
  assert.equal(await known(), null);
  await h.confirm('synthetic-other', openTab(h, 20), { answered_at: at + 5 });
  assert.equal(await known(), null, 'two names');
  h.identity.unregister();
});

test('a refusal is announced once it is stored, also without its page', async () => {
  const h = identityNavigation(), at = Date.now() - 1000, seen = [];
  await h.confirm('synthetic-creator', openTab(h, 18), { answered_at: at });
  h.identity.onAccountChange(() => { void h.identity.currentAccountId().then(account => seen.push(account)); });
  const refusal = h.reset(openTab(h, 19), { answered_at: at + 1, signed_out: true });
  h.chromeApi.tabs.onRemoved.emit(19);
  await refusal; await tick();
  assert.equal(seen.at(-1), null);
  h.identity.unregister();
});

test('a sign-out ends the other pages also after the clock was set back', async t => {
  t.mock.timers.enable({ apis: ['Date'], now: 1_000_000 });
  const h = identityNavigation();
  await h.confirm('synthetic-creator', openTab(h, 18), { answered_at: 1_000_000 });
  t.mock.timers.setTime(500_000);
  await h.confirm(null, openTab(h, 19), { answered_at: 500_000 });
  assert.equal(await h.identity.contextFor(openTab(h, 18)), null, 'nothing more is read from it');
  h.identity.unregister();
});

test('a later name counts after the ended page has left its tab', async () => {
  const h = identityNavigation(), at = Date.now() - 1000;
  await h.confirm('synthetic-creator', openTab(h, 18), { answered_at: at });
  await h.confirm(null, openTab(h, 19), { answered_at: at + 1 });
  h.chromeApi.tabs.onUpdated.emit(18, { status: 'loading' });
  await h.confirm('synthetic-creator', openTab(h, 19), { answered_at: at + 2 });
  assert.equal(await h.identity.currentAccountId(), 'synthetic-creator');
  h.identity.unregister();
});

test('an ended page that names the account again can lose it again', async () => {
  const h = identityNavigation(), at = Date.now() - 1000;
  await h.confirm('synthetic-creator', openTab(h, 18), { answered_at: at });
  await h.confirm(null, openTab(h, 19), { answered_at: at + 1 });
  await h.reset(openTab(h, 18), { prior_account_id: 'synthetic-creator' });
  const { contexts } = h.session[PROVISIONING_IDENTITY_STORAGE_KEY];
  assert.equal(contexts.find(context => context.tab_id === 18).identity_conflict, true, 'the page only waits, its end stays on record');
  await h.confirm('synthetic-creator', openTab(h, 18), { answered_at: at + 2 });
  assert.equal(await h.identity.currentAccountId(), 'synthetic-creator');
  await h.reset(openTab(h, 18), { answered_at: at + 3 });
  assert.equal(await h.identity.currentAccountId(), null);
  h.identity.unregister();
});

const shownAgain = (prior = 'synthetic-creator', epoch = PAGE_EPOCH_B) => ({
  type: 'ofca.provisioning.identity.reset', version: 1, page_epoch: epoch, prior_account_id: prior });
const shownTab = h => ({ ...h.sender, tab: { id: 18 }, documentId: 'shown-document' });

test('a page shown again leaves the account another page named and confirms nothing itself', async () => {
  const h = identityNavigation(), shown = shownTab(h);
  await h.confirm(); await h.confirm('synthetic-creator', shown);
  assert.deepEqual(await h.dispatch(shownAgain(), shown), { ok: true });
  assert.equal(await h.identity.currentAccountId(), 'synthetic-creator');
  assert.deepEqual([...(await h.identity.signedIn()).tabs.keys()], [17], 'the page shown again has not answered');
  const context = await h.identity.contextFor(shown);
  assert.equal(context.observed_platform_id, null);
  assert.throws(() => assertCaptureContext({ sender: shown, extensionId: h.chromeApi.runtime.id, context,
    configuration: { creator_account_id: 'synthetic-account', history_acquisition: {
      authorized_platform_creator_id: 'synthetic-creator' } }, boundCreatorAccountId: 'synthetic-account',
    observation: { creator_platform_user_id: 'synthetic-creator', page_epoch: PAGE_EPOCH_B },
    consent: h.consent, delivery: { consent_epoch: h.consent.consent_epoch } }), { code: 'account_mismatch' });
  h.identity.unregister();
  const cold = createProvisioningIdentityBridge({ chromeApi: h.chromeApi, currentConsent: () => h.consent });
  cold.register();
  assert.equal(await cold.currentAccountId(), 'synthetic-creator', 'the stored context keeps the difference');
  h.chromeApi.tabs.onRemoved.emit(17); await tick();
  assert.equal(await cold.currentAccountId(), null, 'an earlier account is never confirmed by the page itself');
  assert.deepEqual(await cold.signedIn(), { accountId: null, tabs: new Map() });
  await h.confirm('synthetic-creator', shown);
  assert.equal(await cold.currentAccountId(), 'synthetic-creator');
  cold.unregister();
});

for (const kind of ['reset', 'signed out', 'another account before', 'another account now', 'damaged record']) {
  test('a page that gives any other answer still blocks the account, ' + kind, async () => {
    const h = identityNavigation(), shown = shownTab(h);
    await h.confirm(); await h.dispatch(shownAgain(), shown);
    assert.equal(await h.identity.currentAccountId(), 'synthetic-creator');
    if (kind === 'reset') await h.reset(shown);
    if (kind === 'signed out') await h.confirm(null, shown);
    if (kind === 'another account before') await h.dispatch(shownAgain('synthetic-other', PAGE_EPOCH_C), shown);
    if (kind === 'another account now') await h.confirm('synthetic-other', shown);
    if (kind === 'damaged record') {
      assert.equal(await h.dispatch(shownAgain('', PAGE_EPOCH_C), shown), undefined);
      const { contexts } = h.session[PROVISIONING_IDENTITY_STORAGE_KEY];
      contexts[0].prior_account_id = 'synthetic-creator';
    }
    assert.equal(await h.identity.currentAccountId(), null);
    h.identity.unregister();
  });
}

test('profile labels share document and consent fences and never establish identity', async () => {
  const h = bridgeHarness();
  const observed = update('creator-a');
  observed.authenticated_profile.display_name = 'Synthetic Creator';
  observed.authenticated_profile.username = 'synthetic_handle';
  await dispatch(h.internalListeners[0], observed, CONTENT_SENDER);
  assert.deepEqual(await h.bridge.currentProfile(), observed.authenticated_profile);
  h.tabUpdatedListeners[0](17, { status: 'loading' });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(await h.bridge.currentProfile(), null);
  await dispatch(h.internalListeners[0], update('creator-b', PAGE_EPOCH_B), CONTENT_SENDER);
  assert.deepEqual(await h.bridge.currentProfile(), { creator_account_id: 'creator-b' });
  for (const invalid of ['x'.repeat(81), 'a\nb', '\u202eevil', ' padded ']) {
    const bad = update('creator-c', PAGE_EPOCH_C); bad.authenticated_profile.display_name = invalid;
    assert.equal(await dispatch(h.internalListeners[0], bad, CONTENT_SENDER), undefined);
    assert.equal(await h.bridge.currentAccountId(), 'creator-b');
  }
});

test('hooked identity responses bind the observed account to the current document', async () => {
  const h = bridgeHarness();
  const pageListeners = [];
  const posts = [];
  const dispatchPageMessage = (message) => {
    const event = {
      source: pageWindow,
      origin: 'https://onlyfans.com',
      data: message,
    };
    for (const listener of [...pageListeners]) listener(event);
  };
  let identityBody = { id: 'creator-from-platform' };
  const uuids = [PAGE_EPOCH_A, PAGE_EPOCH_B, PAGE_EPOCH_C];
  class FakeWebSocket {
    addEventListener() {}
  }
  class FakeXmlHttpRequest {
    open() {}
    send() {}
    addEventListener() {}
  }
  const pageWindow = {
    location: {
      origin: 'https://onlyfans.com',
      href: 'https://onlyfans.com/my/chats',
    },
    WebSocket: FakeWebSocket,
    async fetch() {
      return new Response(JSON.stringify(identityBody));
    },
    postMessage(message, targetOrigin) {
      if (message.type === 'ofca.capture.control') return;
      posts.push({ message: structuredClone(message), targetOrigin });
    },
    addEventListener(type, listener) {
      if (type === 'message') pageListeners.push(listener);
    },
  };
  const pageContext = vm.createContext({
    __OFCA_CAPTURE_MODE__: 'identity',
    console, TextEncoder, TextDecoder, AbortController, setTimeout, clearTimeout, structuredClone,
    crypto: { randomUUID: () => uuids.shift() },
    Date,
    JSON,
    Proxy,
    Reflect,
    URL,
    WeakMap,
    XMLHttpRequest: FakeXmlHttpRequest,
    window: pageWindow,
  });
  const contentContext = vm.createContext({
    console, TextEncoder, TextDecoder, AbortController, setTimeout, clearTimeout, structuredClone,
    chrome: {
      runtime: {
        id: 'synthetic',
        lastError: null,
        onMessage: { addListener() {} },
        sendMessage(message, callback) {
          if (message.type === 'ofca.capture.state.query') {
            callback({ ok: true, mode: 'full', consent_epoch: CONSENT.consent_epoch });
            return;
          }
          if (message.type === 'ofca.observer.state') { callback({ ok: true }); return; }
          const listener = h.internalListeners[0];
          assert.equal(listener(message, CONTENT_SENDER, callback), true);
        },
      },
    },
    window: pageWindow,
  });
  await Promise.all([
    bundledSource('../page-hook.mts').then((source) => vm.runInContext(source, pageContext)),
    bundledSource('../content.mts').then((source) => vm.runInContext(source, contentContext)),
  ]);

  dispatchPageMessage({ type: 'ofca.capture.control', version: PAGE_CONTROL_VERSION, action: 'resume' });
  await pageWindow.fetch('/api2/v2/users/me');
  await new Promise((resolve) => setImmediate(resolve));
  const observedPosts = posts.filter(({ message }) => message.type === PROVISIONING_IDENTITY_MESSAGE_TYPE);
  assert.equal(observedPosts.length > 0, true);
  assert.equal(observedPosts[0].message.page_epoch, PAGE_EPOCH_B);
  assert.deepEqual(observedPosts[0].message.authenticated_profile, {
    creator_account_id: 'creator-from-platform',
  });
  dispatchPageMessage(observedPosts[0].message);
  await new Promise((resolve) => setImmediate(resolve));

  const signedIn = await h.bridge.currentAccountId();
  assert.deepEqual(signedIn, 'creator-from-platform');
  assert.deepEqual(await h.bridge.contextFor(CONTENT_SENDER), {
    sender_key: '17:document-a',
    tab_id: 17,
    document_id: 'document-a',
    page_epoch: PAGE_EPOCH_B,
    observed_platform_id: 'creator-from-platform',
    consent_epoch: CONSENT.consent_epoch,
    answered_at: observedPosts[0].message.answered_at,
  });
  assert.ok(observedPosts[0].message.answered_at <= Date.now());

  identityBody = { user: null };
  await pageWindow.fetch('/api2/v2/init');
  await new Promise((resolve) => setImmediate(resolve));
  const signedOutPost = posts.filter(({ message }) => message.type === 'ofca.provisioning.identity.reset').at(-1);
  assert.equal(signedOutPost.message.page_epoch, PAGE_EPOCH_C);
  dispatchPageMessage(signedOutPost.message);
  await new Promise((resolve) => setImmediate(resolve));

  const signedOut = await h.bridge.currentAccountId();
  assert.deepEqual(signedOut, null);
  assert.equal(
    h.session[PROVISIONING_IDENTITY_STORAGE_KEY].schema,
    PROVISIONING_IDENTITY_STORAGE_SCHEMA,
  );
  assert.equal(h.session[PROVISIONING_IDENTITY_STORAGE_KEY].contexts.length, 1);
  assert.equal(
    h.session[PROVISIONING_IDENTITY_STORAGE_KEY].contexts[0].observed_platform_id,
    null,
  );
  assert.deepEqual(h.local, {});
});

test('identity reads fail closed for malformed or ambiguous document state', async () => {
  const h = bridgeHarness();
  const absent = await h.bridge.currentAccountId();
  assert.deepEqual(absent, null);

  h.session[PROVISIONING_IDENTITY_STORAGE_KEY] = { creator_account_id: 7 };
  const malformed = await h.bridge.currentAccountId();
  assert.deepEqual(malformed, null);

  h.session[PROVISIONING_IDENTITY_STORAGE_KEY] = {
    schema: PROVISIONING_IDENTITY_STORAGE_SCHEMA,
    contexts: [
      {
        sender_key: '17:document-a',
        tab_id: 17,
        document_id: 'document-a',
        page_epoch: PAGE_EPOCH_A,
        observed_platform_id: 'creator-a',
    consent_epoch: CONSENT.consent_epoch,
      },
      {
        sender_key: '18:document-b',
        tab_id: 18,
        document_id: 'document-b',
        page_epoch: PAGE_EPOCH_B,
        observed_platform_id: 'creator-b',
    consent_epoch: CONSENT.consent_epoch,
      },
    ],
  };
  const ambiguous = await h.bridge.currentAccountId();
  assert.deepEqual(ambiguous, null);

  assert.equal(h.externalListeners.length, 0, 'only scoped browser tasks expose identity');

});

test('identity updates are document-bound and replace stale context for the same tab', async () => {
  const h = bridgeHarness();
  assert.equal(
    h.internalListeners[0](update('forged'), { ...CONTENT_SENDER, url: 'https://example.test/' }, () => {}),
    false,
  );
  assert.equal(
    h.internalListeners[0]({ ...update('creator-a'), extra: true }, CONTENT_SENDER, () => {}),
    false,
  );
  assert.deepEqual(h.session, {});

  assert.deepEqual(await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER), { ok: true });
  const nextDocument = {
    ...CONTENT_SENDER,
    documentId: 'document-b',
    url: 'https://onlyfans.com/my/chats?switched=1',
  };
  assert.deepEqual(
    await dispatch(h.internalListeners[0], update('creator-b', PAGE_EPOCH_B), nextDocument),
    { ok: true },
  );
  assert.equal(await h.bridge.contextFor(CONTENT_SENDER), null);
  assert.deepEqual(await h.bridge.contextFor(nextDocument), {
    sender_key: '17:document-b',
    tab_id: 17,
    document_id: 'document-b',
    page_epoch: PAGE_EPOCH_B,
    observed_platform_id: 'creator-b',
    consent_epoch: CONSENT.consent_epoch,
  });
  const repeated = await h.bridge.currentAccountId();
  assert.deepEqual(repeated, 'creator-b');
});

for (const entry of workerEntries) {
  test(`${entry} binds capture and consent to the same provisioning identity`, async () => {
    const { worker } = await workerFixture(entry);
    const { captureMessageBridge, consentController, provisioningIdentityBridge } = worker;
    assert.ok(provisioningIdentityBridge);
    assert.equal(captureMessageBridge.provisioningIdentityBridge, provisioningIdentityBridge);
    assert.equal(consentController.provisioningIdentityBridge, provisioningIdentityBridge);
    assert.equal(captureMessageBridge.ingestion, worker.captureIngestion);
    assert.equal(captureMessageBridge.allowsCapture(), false);
    assert.equal(captureMessageBridge.currentConsent(), consentController.state);
  });
}

test('identity changes fence admitted writes immediately and permit the new document context', async () => {
  const h = bridgeHarness();
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  let release;
  let started;
  const admitted = new Promise((resolve) => { started = resolve; });
  const work = h.bridge.withCaptureContext(CONTENT_SENDER, async (_context, assertCurrent) => {
    started();
    await new Promise((resolve) => { release = resolve; });
    assertCurrent();
  });
  await admitted;
  await dispatch(h.internalListeners[0], update('creator-b', PAGE_EPOCH_B), CONTENT_SENDER);
  release();
  await assert.rejects(work, { code: 'stale_capture_context' });
  assert.equal((await h.bridge.contextFor(CONTENT_SENDER)).observed_platform_id, 'creator-b');
  assert.equal(await h.bridge.currentAccountId(), 'creator-b');
});

test('clearing consent contexts fences admitted captures before session persistence settles', async () => {
  const h = bridgeHarness();
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  let guard;
  await h.bridge.withCaptureContext(CONTENT_SENDER, async (_context, assertCurrent) => { guard = assertCurrent; });
  const clearing = h.bridge.clearContexts();
  assert.throws(guard, { code: 'stale_capture_context' });
  await clearing;
  assert.equal(await h.bridge.contextFor(CONTENT_SENDER), null);
});

test('account or document changes invalidate companion sessions before storage settles', async () => {
  const h = bridgeHarness();
  let invalidations = 0;
  h.bridge.onAccountChange(() => { invalidations++; });
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  assert.equal(invalidations, 2, 'early invalidation and committed publication');
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  assert.equal(invalidations, 2, 'an identical observation does not republish');
  const changing = dispatch(h.internalListeners[0], update('creator-b', PAGE_EPOCH_B), CONTENT_SENDER);
  assert.equal(invalidations, 3, 'invalidation precedes storage completion');
  await changing;
  assert.equal(invalidations, 4);
  assert.equal(await h.bridge.currentAccountId(), 'creator-b');
});

test('subscribers observe a committed identity without requiring another tab event', async () => {
  const h = bridgeHarness();
  const observed = []; const reads = [];
  h.bridge.onAccountChange(() => { reads.push(h.bridge.currentAccountId().then((value) => observed.push(value))); });
  const originalSet = h.chromeApi.storage.session.set;
  let publish;
  h.chromeApi.storage.session.set = (value, callback) => { publish = () => originalSet(value, callback); };
  const pending = dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  while (!publish) await new Promise((resolve) => setImmediate(resolve));
  await Promise.all(reads);
  assert.deepEqual(observed, [null], 'early notification cannot claim an uncommitted account');
  publish(); assert.deepEqual(await pending, { ok: true });
  await Promise.all(reads);
  assert.deepEqual(observed, [null, 'creator-a']);
});

test('an identical observation from either of two documents does not republish or invalidate', async () => {
  const h = bridgeHarness();
  const second = { ...CONTENT_SENDER, tab: { id: 18 }, documentId: 'document-b' };
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  await dispatch(h.internalListeners[0], update('creator-a', PAGE_EPOCH_B), second);
  let notifications = 0; h.bridge.onAccountChange(() => { notifications++; });
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  await dispatch(h.internalListeners[0], update('creator-a', PAGE_EPOCH_B), second);
  assert.equal(notifications, 0);
  assert.equal(await h.bridge.currentAccountId(), 'creator-a');
  assert.equal(h.session[PROVISIONING_IDENTITY_STORAGE_KEY].contexts.length, 2);
});

test('a failed write does not publish success and the same observation can publish after recovery', async () => {
  const h = bridgeHarness(); const reads = []; const observed = [];
  h.bridge.onAccountChange(() => { reads.push(h.bridge.currentAccountId().then((value) => observed.push(value))); });
  const originalSet = h.chromeApi.storage.session.set;
  h.chromeApi.storage.session.set = (_value, callback) => {
    h.chromeApi.runtime.lastError = { message: 'fixture write failure' }; callback(); delete h.chromeApi.runtime.lastError;
  };
  assert.deepEqual(await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER), { ok: false });
  await Promise.all(reads); assert.deepEqual(observed, [null]);
  h.chromeApi.storage.session.set = originalSet;
  assert.deepEqual(await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER), { ok: true });
  await Promise.all(reads); assert.deepEqual(observed, [null, 'creator-a']);
});

for (const operation of ['clear', 'remove']) test(`committed ${operation} publishes an empty current identity`, async () => {
  const h = bridgeHarness();
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  const observed = []; const reads = [];
  h.bridge.onAccountChange(() => { reads.push(h.bridge.currentAccountId().then((value) => observed.push(value))); });
  if (operation === 'clear') await h.bridge.clearContexts();
  else h.tabUpdatedListeners[0](CONTENT_SENDER.tab.id, { status: 'loading' });
  await new Promise((resolve) => setImmediate(resolve));
  await Promise.all(reads);
  if (operation === 'clear') assert.deepEqual(observed, ['creator-a', null]);
  else assert.ok(observed.length >= 2 && observed.every(value => value === null), 'fenced reads wait for document proof');
});

test('identity capture exposes no unscoped external query listener', async () => {
  const h = bridgeHarness();
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  assert.equal(await h.bridge.currentAccountId(), 'creator-a');
  assert.equal(h.externalListeners.length, 0);
});

test('a completed loading cycle requests current-document identity without reviving the old context', async () => {
  const h = bridgeHarness();
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  h.tabUpdatedListeners[0](CONTENT_SENDER.tab.id, { status: 'loading' });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(await h.bridge.currentAccountId(), null);

  h.tabUpdatedListeners[0](CONTENT_SENDER.tab.id, { status: 'complete' });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(h.tabMessages, Array.from({ length: 2 }, () => [CONTENT_SENDER.tab.id, {
    type: 'ofca.capture.control', version: PAGE_CONTROL_VERSION, action: 'refresh_identity',
  }, { frameId: 0 }]));
  assert.equal(await h.bridge.currentAccountId(), null);
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  assert.equal(await h.bridge.currentAccountId(), 'creator-a');
});

test('companion status reads the identity owner without reentering its queue', { timeout: 1000 }, async () => {
  let companion;
  let paired = false;
  const h = bridgeHarness();
  companion = createCompanionClient({
    chromeApi: h.chromeApi,
    allowsFull: () => true,
    detectedAccountId: () => h.bridge.currentAccountId(),
    storeFactory: async () => ({ async status() { return { paired }; } }),
  });
  await dispatch(h.internalListeners[0], update('creator-a'), CONTENT_SENDER);
  const identity = await h.bridge.currentAccountId();
  assert.equal(identity, 'creator-a');
  assert.equal((await companion.status()).state, 'unpaired');

  paired = true;
  assert.equal(h.externalListeners.length, 0);
  assert.equal(await h.bridge.currentAccountId(), 'creator-a');
  assert.equal((await companion.status()).state, 'paired');
});

for (const order of ['hook-first', 'url-first']) {
  test(`I1 I6: live-document proof restores confirmed readers and capture admission without complete (${order})`, async () => {
    const h = identityNavigation(); await h.confirm();
    let guard; await h.identity.withCaptureContext(h.sender, (_context, current) => { guard = current; });
    h.refresh = () => h.confirm();
    if (order === 'hook-first') await h.confirm();
    h.fence();
    const reading = h.identity.currentAccountId();
    assert.equal(await reading, 'synthetic-creator');
    assert.throws(guard, { code: 'stale_capture_context' });
    const context = await h.identity.contextFor(h.sender);
    assert.equal(assertCaptureContext({ sender: h.sender, extensionId: h.chromeApi.runtime.id, context,
      configuration: { creator_account_id: 'synthetic-account', history_acquisition: {
        authorized_platform_creator_id: 'synthetic-creator' } }, boundCreatorAccountId: 'synthetic-account',
      observation: { creator_platform_user_id: 'synthetic-creator', page_epoch: context.page_epoch },
      consent: h.consent, delivery: { consent_epoch: h.consent.consent_epoch } }), 'synthetic-creator');
    assert.equal((await h.identity.currentProfile()).display_name, 'Synthetic Creator');
    assert.equal((await h.owner.read(await h.owner.attach(payload()))).state, 'ready');
    h.identity.unregister();
  });
}

for (const signal of ['switch', 'sign-out']) {
  test(`I2 I5: same-session ${signal} withdraws other tabs before persistence and targets their document`, async () => {
    const h = bridgeHarness();
    const second = { ...CONTENT_SENDER, tab: { id: 18, incognito: false }, documentId: 'synthetic-second' };
    const privateTab = { ...CONTENT_SENDER, tab: { id: 19, incognito: true }, documentId: 'synthetic-private' };
    await dispatch(h.internalListeners[0], update('synthetic-first'), CONTENT_SENDER);
    await dispatch(h.internalListeners[0], update('synthetic-first', PAGE_EPOCH_B), second);
    await dispatch(h.internalListeners[0], update('synthetic-private', PAGE_EPOCH_C), privateTab);
    let guard, privateGuard;
    await h.bridge.withCaptureContext(CONTENT_SENDER, (_context, current) => { guard = current; });
    await h.bridge.withCaptureContext(privateTab, (_context, current) => { privateGuard = current; });
    const original = h.chromeApi.storage.session.set;
    let publish; h.chromeApi.storage.session.set = (value, callback) => { publish = () => original(value, callback); };
    const changing = dispatch(h.internalListeners[0], update(signal === 'switch' ? 'synthetic-next' : null, PAGE_EPOCH_C), second);
    assert.throws(guard, { code: 'stale_capture_context' });
    assert.doesNotThrow(privateGuard);
    while (!publish) await tick(); publish(); await changing; h.chromeApi.storage.session.set = original;
    assert.equal(await h.bridge.contextFor(CONTENT_SENDER), null);
    assert.equal((await h.bridge.contextFor(privateTab)).observed_platform_id, 'synthetic-private');
    assert.ok(h.tabMessages.some(args => args[0] === 17 && args[1].action === 'withdraw_identity'
      && args[2].documentId === CONTENT_SENDER.documentId));
    assert.equal(h.tabMessages.some(args => args[0] === 19), false);
    let secondGuard;
    await h.bridge.withCaptureContext(second, (_context, current) => { secondGuard = current; });
    await dispatch(h.internalListeners[0], update('synthetic-first'), CONTENT_SENDER);
    assert.equal(await h.bridge.contextFor(CONTENT_SENDER), null, 'a delayed old-epoch refresh cannot revive withdrawn authority');
    assert.doesNotThrow(secondGuard, 'a withdrawn refresh cannot withdraw the source confirmation');
    await dispatch(h.internalListeners[0], update('synthetic-next', PAGE_EPOCH_B), CONTENT_SENDER);
    assert.equal((await h.bridge.contextFor(CONTENT_SENDER)).observed_platform_id, 'synthetic-next');
  });
}

test('cross-tab withdrawal covers a navigation fence and a cold worker persisted context', async () => {
  for (const cold of [false, true]) {
    const h = identityNavigation(); await h.confirm();
    let bridge = h.identity;
    if (cold) { bridge.unregister(); bridge = createProvisioningIdentityBridge({ chromeApi: h.chromeApi,
      currentConsent: () => h.consent }); bridge.register(); }
    else { h.fence(); await tick(); }
    const other = { ...h.sender, tab: { id: 18 }, documentId: 'synthetic-other' };
    await h.confirm('synthetic-next', other); await tick();
    assert.equal(await bridge.contextFor(h.sender), null);
    assert.ok(h.refreshes.some(args => args[0] === 17 && args[1].action === 'withdraw_identity'));
    assert.equal(await bridge.presentedAccountId(), null, 'withdrawn tabs remain unconfirmed');
    bridge.unregister();
  }
});

test('I5 I6: different frame, document or consent cannot restore a fenced confirmation', async () => {
  for (const boundary of ['frame', 'document', 'consent']) {
    const h = identityNavigation(); await h.confirm();
    h.refresh = async () => {
      if (boundary === 'frame') return h.confirm('synthetic-creator', { ...h.sender, frameId: 1 });
      if (boundary === 'document') return h.reset({ ...h.sender, documentId: 'synthetic-new-document' });
      h.consent.consent_epoch = PAGE_EPOCH_C;
    };
    h.fence();
    assert.equal(await h.identity.currentAccountId(), null);
    assert.equal((await h.identity.contextFor(h.sender))?.observed_platform_id ?? null, null);
    h.identity.unregister();
  }
});

for (const entry of workerEntries) {
  test(`${entry} signals account changes without closing the channel on every document fence`, async () => {
    const { observations, accountChange, answer } = await workerFixture(entry);
    const before = observations.notifications;
    accountChange.emit();
    assert.ok(observations.notifications > before);
    assert.deepEqual(observations.kept, []);
    for (const account of ['creator-a', null]) answer.emit(account);
    assert.deepEqual(observations.kept, ['creator-a', null], 'the connection follows the answers of the pages');
    assert.equal(observations.invalidations, 0);
  });
}

test('withdrawal survives a worker restart and an unconfirmed hook acknowledgement', async () => {
  const h = identityNavigation(); await h.confirm();
  const original = structuredClone(h.session[PROVISIONING_IDENTITY_STORAGE_KEY].contexts[0]);
  const other = { ...h.sender, tab: { id: 18 }, documentId: 'synthetic-other' };
  await h.confirm('synthetic-next', other); await h.reset(); h.identity.unregister();
  const cold = createProvisioningIdentityBridge({ chromeApi: h.chromeApi, currentConsent: () => h.consent }); cold.register();
  assert.deepEqual(await h.dispatch(update('synthetic-creator', original.page_epoch)), { ok: false });
  assert.equal((await cold.contextFor(other)).observed_platform_id, 'synthetic-next');
  assert.equal(await cold.contextFor(h.sender), null);
  await h.confirm('synthetic-next');
  assert.equal((await cold.contextFor(h.sender)).observed_platform_id, 'synthetic-next');
  cold.unregister();
});

test('I5: a consent epoch change invalidates an already admitted capture immediately', async () => {
  const h = identityNavigation(); await h.confirm();
  let guard; await h.identity.withCaptureContext(h.sender, (_context, current) => { guard = current; });
  h.consent.consent_epoch = PAGE_EPOCH_C;
  assert.throws(guard, { code: 'stale_capture_context' });
  assert.equal(await h.identity.currentAccountId(), null); h.identity.unregister();
});

test('I6: a navigation proof timeout cannot expose stored authority while readiness is blocked', async () => {
  let ready = Promise.resolve(), release;
  const h = bridgeHarness({ ensureReady: () => ready });
  await dispatch(h.internalListeners[0], update('synthetic-creator'), CONTENT_SENDER);
  ready = new Promise(resolve => { release = resolve; });
  h.tabUpdatedListeners[0](17, { url: 'https://onlyfans.com/my/profile' });
  assert.equal(await h.bridge.currentAccountId(), null);
  assert.equal(await h.bridge.contextFor(CONTENT_SENDER), null);
  release(); await tick(); h.bridge.unregister();
});

test('removed withdrawn tabs cannot return as fences on a later confirmation', async () => {
  const h = identityNavigation(); await h.confirm();
  const other = { ...h.sender, tab: { id: 18 }, documentId: 'synthetic-other' };
  await h.confirm('synthetic-next', other);
  h.chromeApi.tabs.onRemoved.emit(17); await tick();
  await h.confirm('synthetic-next', other);
  assert.equal(await h.identity.currentAccountId(), 'synthetic-next'); h.identity.unregister();
});

test('an unconfirmed reset withdraws no peer confirmation', async () => {
  const h = identityNavigation(); await h.confirm();
  const other = { ...h.sender, tab: { id: 18 }, documentId: 'synthetic-other' };
  await h.confirm('synthetic-creator', other); await h.reset(other);
  assert.equal((await h.identity.contextFor(h.sender)).observed_platform_id, 'synthetic-creator');
  assert.equal(h.refreshes.some(args => args[1].action === 'withdraw_identity'), false);
  h.identity.unregister();
});

test('I1 I2: a new capture cannot borrow the old persisted context after a replacement signal', async () => {
  let ready = Promise.resolve(), release;
  const h = bridgeHarness({ ensureReady: () => ready });
  await dispatch(h.internalListeners[0], update('synthetic-first'), CONTENT_SENDER);
  ready = new Promise(resolve => { release = resolve; });
  const changing = dispatch(h.internalListeners[0], update('synthetic-next', PAGE_EPOCH_B), CONTENT_SENDER);
  await h.bridge.withCaptureContext(CONTENT_SENDER, context => { assert.equal(context, null); });
  release(); await changing;
});
