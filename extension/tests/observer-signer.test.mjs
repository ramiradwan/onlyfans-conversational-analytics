import assert from 'node:assert/strict';
import test from 'node:test';
import { createObserverSigningProvider } from '../runtime/observer-signer.mts';
import { DocumentObserverCoordinator } from '../runtime/document-observer.mts';
import { createLazyAccountSigner } from '../transport/agent-runtime-core.mts';
import { SIGNER_REFRESH_BUDGET_KEY } from '../transport/signer-refresh-budget.mts';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { createSignerReleaseFixture, EXPECTED_ID } from './signer-release-fixture.mjs';

async function harness({ observeExisting = false } = {}) {
  const fixture = createSignerReleaseFixture({ ownedHelpers: true, observeExisting });
  fixture.tab.url = 'https://onlyfans.com/my/chats/chat/123/';
  fixture.chromeApi.tabs.update = async (id, values) => {
    assert.equal(id, fixture.tab.id);
    assert.deepEqual(values, { url:'https://onlyfans.com/' });
    fixture.calls.navigations.push({ id, ...values });
    Object.assign(fixture.tab, values);
    fixture.navigate();
    await fixture.observeIdentity(id);
    return { ...fixture.tab };
  };
  fixture.tab.active = false; fixture.tab.pinned = true;
  const local = {}, session = {};
  const area = values => ({
    async get(keys) { return Object.fromEntries(keys.map(key => [key, structuredClone(values[key])])); },
    async set(update) { Object.assign(values, structuredClone(update)); },
  });
  const storageApi = { local: area(local), session: area(session) };
  let permission = true;
  const chromeApi = new Proxy(fixture.chromeApi, {
    get(target, property, receiver) {
      if (property === 'storage') return storageApi;
      if (property === 'permissions') return { contains: async () => permission };
      return Reflect.get(target, property, receiver);
    },
  });
  const observer = new DocumentObserverCoordinator({ chromeApi });
  observer.mode = 'full'; observer.start();
  await observer.discover();
  const storage = new InMemoryIngestionStorage();
  const lifetime = new AbortController();
  let constructions = 0;
  const restart = (owner = observer) => createLazyAccountSigner({
    creatorAccountId: 'application-account', storage, chromeApi,
    expectedIdentity: () => EXPECTED_ID, signal: lifetime.signal,
    factory: options => createObserverSigningProvider(options, {
      observer: owner,
      createProvider: values => { constructions++; return fixture.createProvider(values); },
      observationWindowMs: 20,
    }),
  });
  return { fixture, observer, local, session, storage, lifetime, chromeApi, restart,
    signer: restart(), constructions: () => constructions, denyPermission() { permission = false; } };
}
const request = signal => ({ operation: 'identity', parameters: {}, refreshMode: 'allow', signal });
const tick = () => new Promise(resolve => setImmediate(resolve));

test('the installed provider cannot release work queued before an immediate resume', async () => {
  const h = await harness({ observeExisting: true });
  assert.equal((await h.signer.read(request())).success, true);
  const before = h.fixture.calls.reads.length;
  const queued = Array.from({ length: 3 }, () => assert.rejects(h.signer.read(request()), { code: 'operator_paused' }));
  h.signer.pause();
  assert.equal(h.signer.paused, true);
  h.signer.resume();
  await Promise.all(queued);
  assert.equal(h.fixture.calls.reads.length, before);
  assert.equal((await h.signer.read(request())).success, true);
  assert.equal(h.fixture.calls.reads.length, before + 1);
  assert.equal(h.constructions(), 1);
});

test('a native observation in the existing tab needs no reload or recovery reservation', async () => {
  const h = await harness({ observeExisting: true });
  assert.equal((await h.signer.read(request())).success, true);
  assert.equal(h.fixture.calls.created.length, 0);
  assert.equal(await h.storage.runTransaction('readonly', ['credentials'], tx => tx.get('credentials', SIGNER_REFRESH_BUDGET_KEY)), undefined);
});

test('wrong account during a quiet reload never activates a generation', async () => {
  const h = await harness();
  h.fixture.accountId = '9002';
  await assert.rejects(h.signer.read(request()), error => ['account_mismatch', 'activation_proof_failed'].includes(error.code));
  const record = await h.storage.runTransaction('readonly', ['credentials'], tx => tx.get('credentials', 'signer-state'));
  assert.equal(record?.state.active ?? null, null);
  assert.equal(h.fixture.calls.created.length, 0);
});

test('cancelling observation does not create a pin or reserve recovery', async () => {
  const h = await harness();
  const cancelled = new AbortController();
  const pending = h.signer.read(request(cancelled.signal));
  const rejected = assert.rejects(pending, error => error === 'cancelled');
  await h.fixture.captureReady.promise;
  cancelled.abort('cancelled');
  await rejected;
  await tick();
  assert.equal(h.fixture.calls.created.length, 0);
  assert.equal(await h.storage.runTransaction('readonly', ['credentials'], tx => tx.get('credentials', SIGNER_REFRESH_BUDGET_KEY)), undefined);
});

test('only an inactive pin can supply one safe reload across worker sleep, fresh after browser start', async () => {
  const h = await harness();
  assert.equal((await h.signer.read(request())).success, true);
  assert.equal(h.fixture.calls.reloads, 0);
  assert.equal(h.fixture.calls.navigations.length, 1);
  assert.equal(h.fixture.calls.created.length, 0);
  assert.equal((await h.restart().read(request())).success, true);
  h.fixture.navigate();
  const worker = async () => {
    const next = new DocumentObserverCoordinator({ chromeApi: h.chromeApi });
    next.mode = 'full'; next.start(); await next.discover();
    return h.restart(next);
  };
  await assert.rejects((await worker()).read(request()));
  assert.equal(h.fixture.calls.navigations.length, 1);
  for (const key of Object.keys(h.session)) delete h.session[key];
  assert.equal((await (await worker()).read(request())).success, true);
  assert.equal(h.fixture.calls.navigations.length, 2);
});
for (const reason of ['paused','permission','visible','draft','unpin','activated','cancel']) {
  test(reason + ' blocks quiet reload at the last boundary', async () => {
    const h = await harness();
    if (reason === 'visible' || reason === 'draft') h.fixture.safeRefresh = { safe: false, reason };
    if (reason === 'paused') h.observer.paused = true;
    if (reason === 'permission') h.denyPermission();
    const set = h.chromeApi.storage.session.set;
    h.chromeApi.storage.session.set = async values => {
      h.chromeApi.storage.session.set = set;
      await set(values);
      if (reason === 'activated') h.chromeApi.tabs.onActivated.emit({ tabId: h.fixture.tab.id });
      if (reason === 'unpin') h.fixture.tab.pinned = false;
      if (reason === 'cancel') h.observer.invalidate();
    };
    await assert.rejects(h.signer.read(request()));
    assert.equal(h.fixture.calls.reloads + h.fixture.calls.navigations.length, 0);
    assert.equal(h.fixture.calls.created.length, 0);
  });
}
test('a silent first tab cannot hide a native observation in another runnable document', async () => {
  const h = await harness();
  h.fixture.tab.pinned = false;
  h.fixture.tab.active = true;
  const second = await h.chromeApi.tabs.create({ active:false, url:'https://onlyfans.com/' });
  const listener = h.fixture.webRequest.onErrorOccurred;
  const add = listener.addListener;
  let attempt = 0;
  listener.addListener = (...args) => {
    add.apply(listener, args);
    if (++attempt === 2) queueMicrotask(() => h.fixture.observeIdentity(second.id));
  };
  assert.equal((await h.signer.read(request())).success, true);
  assert.equal(attempt, 2);
  assert.equal(h.fixture.calls.reloads + h.fixture.calls.navigations.length, 0);
});
test('the signer never offers an unpinned tab for a safe reload', async () => {
  const h = await harness();
  h.fixture.tab.pinned = false;
  let offers = 0;
  h.observer.reloadQuietly = async () => { offers++; throw new Error('ordinary tab'); };
  await assert.rejects(h.signer.read(request()));
  assert.equal(offers, 0);
  assert.equal(h.fixture.calls.reloads + h.fixture.calls.navigations.length, 0);
});
