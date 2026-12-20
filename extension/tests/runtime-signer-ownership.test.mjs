import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { createChromeBrowserSigningProvider } from 'local-authenticated-read-connector/browser-signing';

import { createLazyAccountSigner } from '../transport/agent-runtime-core.mjs';
import { createAgentRuntime } from '../transport/agent-runtime.mjs';
import { createReadOnlyAgentRuntime } from '../transport/read-only-agent-runtime.mjs';
import { InMemoryIngestionStorage } from './in-memory-ingestion-storage.mjs';
import { createSignerReleaseFixture, EXPECTED_ID } from './signer-release-fixture.mjs';

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}
const tick = () => new Promise((resolve) => setImmediate(resolve));
const outcome = (promise) => promise.then((value) => ({ value }), (error) => ({ error }));

function harness({ factory, storage = new InMemoryIngestionStorage(), expectedIdentity = () => '42' } = {}) {
  const lifetime = new AbortController();
  const chromeApi = {
    tabs: { async query() { return [{ id: 7, active: true, frozen: false }]; }, async get() { return { id: 7, frozen: false }; } },
    scripting: { async executeScript() { return []; } },
  };
  return {
    lifetime,
    signer: createLazyAccountSigner({
      creatorAccountId: 'application-account', chromeApi, storage, factory, expectedIdentity,
      signal: lifetime.signal,
    }),
  };
}
const packagedRule = JSON.parse(await readFile(new URL('./fixtures/packaged-signing-rule.json', import.meta.url), 'utf8'));
const request = (signal) => ({ operation: 'identity', parameters: {}, refreshMode: 'allow', signal });

test('pause fences admitted work, aborts construction waiters and leaves unrelated accounts running', async () => {
  const started = deferred(), released = deferred();
  let created = 0, paused = 0, resumed = 0, reads = 0, identity = '42';
  const { signer, lifetime } = harness({ expectedIdentity: () => identity, async factory() {
    created++;
    if (created === 1) { started.resolve(); await released.promise; }
    return {
      pause() { paused++; },
      resume() { resumed++; },
      async read() { return ++reads; },
    };
  } });
  const other = harness({ factory: async () => ({ read: async () => 'independent' }) });
  const stale = [outcome(signer.read(request())), outcome(signer.read(request()))];
  await started.promise;
  signer.pause();
  assert.equal(await signer.blockedReason(), 'operator_paused');
  await assert.rejects(signer.prepare(), { code: 'operator_paused' });
  await assert.rejects(signer.read(request()), { code: 'operator_paused' });
  assert.equal(await other.signer.read(request()), 'independent');
  signer.resume();
  const fresh = signer.read(request());
  released.resolve();
  for (const result of await Promise.all(stale)) assert.equal(result.error.code, 'operator_paused');
  assert.equal(await fresh, 1);
  assert.deepEqual({ created, paused, resumed }, { created: 2, paused: 1, resumed: 0 });
  signer.pause(); signer.resume();
  assert.equal(await signer.read(request()), 2);
  signer.pause(); identity = '43'; signer.resume();
  assert.equal(await signer.read(request()), 3);
  assert.deepEqual({ created, paused, resumed }, { created: 3, paused: 3, resumed: 1 });
  signer.pause(); lifetime.abort();
  assert.throws(() => signer.resume(), { name: 'AbortError' });
});

test('blocked status is provider-local, bounded and never authorizes a read', async () => {
  let status = { schema: 'browser-signing-status/v1', readiness: { operator_paused: true } };
  const { signer } = harness({ factory: () => ({ read: async () => true, status: async () => status }) });
  assert.equal(await signer.blockedReason(), null);
  await signer.read(request());
  assert.equal(await signer.blockedReason(), 'operator_paused');
  status = { schema: 'browser-signing-status/v2', parameters: { state: 'unsupported_engine' },
    readiness: { supported_rule: true } };
  assert.equal(await signer.blockedReason(), 'software_update_required');
  status.readiness.operator_paused = true;
  assert.equal(await signer.blockedReason(), 'operator_paused');
  status = { schema: 'browser-signing-status/v2', parameters: { state: 'unavailable' },
    readiness: { supported_rule: false } };
  assert.equal(await signer.blockedReason(), null);
});

test('the installed package distinguishes malformed static input from a future schema', async () => {
  const fixture = createSignerReleaseFixture({ observeExisting: true });
  await assert.rejects(fixture.createProvider({ packagedRule: {} }), { code: 'packaged_rule_invalid' });
  await assert.rejects(fixture.createProvider({ packagedRule: { ...packagedRule, schema: 'local-packaged-signing-rule/v2' } }),
    { code: 'parameter_engine_unsupported' });
  assert.equal(fixture.calls.reads.length, 0);
  assert.equal(fixture.calls.captures.length, 0);
});

test('runtime supplies the exact bounded decimal platform identity and never gates reads on status metadata', async () => {
  for (const expected of ['42', '9'.repeat(256)]) {
    let observed;
    let reads = 0;
    const h = harness({
      expectedIdentity: () => expected,
      async factory(options) {
        observed = options;
        return {
          status() { throw new Error('Metadata must not gate authorization'); },
          async read() { reads += 1; return { success: true }; },
        };
      },
    });
    await h.signer.read(request());
    assert.equal(observed.expectedIdentity, expected);
    assert.equal(observed.captureMode, 'observe-only');
    assert.notEqual(observed.expectedIdentity, 'application-account');
    assert.ok(observed.signal instanceof AbortSignal);
    assert.equal(Object.hasOwn(observed, 'captureTimeoutMs'), false);
    assert.equal(Object.hasOwn(observed, 'transportTimeoutMs'), false);
    assert.equal(reads, 1);
  }
  for (const expected of [null, undefined, 42, '0', '01', '-1', '1.0', 'application-account', '9'.repeat(257)]) {
    let constructions = 0;
    const h = harness({ expectedIdentity: () => expected, factory() { constructions += 1; } });
    await assert.rejects(h.signer.read(request()), { code: 'identity_required' });
    assert.equal(constructions, 0);
  }
});

test('concurrent first reads share one initialized provider and one account persistence writer', async () => {
  const start = deferred();
  const finish = deferred();
  let factories = 0;
  let reads = 0;
  const h = harness({ async factory() {
    factories += 1;
    start.resolve();
    await finish.promise;
    return { async read() { reads += 1; return {}; } };
  } });
  const first = h.signer.read(request());
  const second = h.signer.read(request());
  await start.promise;
  assert.equal(factories, 1);
  finish.resolve();
  await Promise.all([first, second]);
  assert.equal(factories, 1);
  assert.equal(reads, 2);
});

test('installed cached provider survives cancellation of its completed initialization read', async () => {
  const fixture = createSignerReleaseFixture({ observeExisting: true });
  const lifetime = new AbortController();
  let constructions = 0;
  let initializationSignal;
  const signer = createLazyAccountSigner({
    creatorAccountId: 'application-account',
    storage: new InMemoryIngestionStorage(),
    chromeApi: fixture.chromeApi,
    expectedIdentity: () => EXPECTED_ID,
    signal: lifetime.signal,
    async factory(options) {
      constructions += 1;
      initializationSignal = options.signal;
      return fixture.createProvider(options);
    },
  });
  const first = new AbortController();
  assert.equal((await signer.read(request(first.signal))).success, true);
  first.abort('previous_wake_finished');
  assert.equal(initializationSignal.aborted, true);
  assert.equal((await signer.read(request())).success, true);
  assert.equal(constructions, 1);
  assert.equal(fixture.calls.reloads, 0);
  assert.equal(fixture.calls.reads.length, 4);
});

test('installed signer cancellation and reconstruction never reload the existing document', async () => {
  const fixture = createSignerReleaseFixture();
  const storage = new InMemoryIngestionStorage();
  const lifetime = new AbortController();
  const cancelled = new AbortController();
  const restart = () => createLazyAccountSigner({
    creatorAccountId: 'application-account', storage, chromeApi: fixture.chromeApi,
    expectedIdentity: () => EXPECTED_ID, signal: lifetime.signal,
    factory: (options) => fixture.createProvider(options),
  });
  const first = outcome(restart().read(request(cancelled.signal)));
  await fixture.captureReady.promise;
  cancelled.abort('Agent session ended during observation');
  assert.equal((await first).error, 'Agent session ended during observation');
  assert.equal(fixture.calls.reloads, 0);
  const initialDocument = fixture.currentDocument();
  fixture.captureReady = deferred();
  const recovered = restart().read(request());
  await fixture.captureReady.promise;
  await fixture.observeIdentity();
  assert.equal((await recovered).success, true);
  for (let wake = 0; wake < 10; wake += 1) {
    const result = await outcome(restart().read(request()));
    assert.equal(result.value?.success, true);
    assert.equal(fixture.calls.reloads, 0);
    assert.equal(fixture.currentDocument(), initialDocument);
  }
});

test('a silent document fails without a legacy-mode retry or reload', async () => {
  const fixture = createSignerReleaseFixture();
  const modes = [];
  const signer = createLazyAccountSigner({
    creatorAccountId: 'application-account', storage: new InMemoryIngestionStorage(),
    chromeApi: fixture.chromeApi, expectedIdentity: () => EXPECTED_ID,
    signal: new AbortController().signal,
    factory(options) {
      modes.push(options.captureMode);
      return fixture.createProvider({ ...options, captureTimeoutMs: 20 });
    },
  });
  for (let attempt = 0; attempt < 3; attempt += 1) {
    await assert.rejects(signer.read(request()));
    assert.equal(fixture.calls.reloads, 0);
    assert.equal(fixture.calls.reads.length, 0);
    assert.equal(fixture.currentDocument(), 'synthetic-document-0');
  }
  assert(modes.length > 0);
  assert(modes.every((mode) => mode === 'observe-only'));
});

for (const [mode, createRuntime] of [['full', createAgentRuntime], ['read-only', createReadOnlyAgentRuntime]]) {
  test(`${mode} runtime replaces its storage owner when the same creator moves to another installation`, async () => {
    let installationId = 'brain-one';
    const partitions = [], transports = [];
    const runtime = createRuntime({
      extensionVersion: '2.0.3', chromeApi: {},
      chromeAdapter: { onWake: () => () => {}, loadAgentInstallationId: async () => 'agent-one',
        loadBrainBinding: async () => ({ creatorAccountId: 'creator-one', installationId, authTicket: 'fixture-ticket' }) },
      ingestionStorageFactory(options) { partitions.push(options); return new InMemoryIngestionStorage(); },
      outboxFactory: () => ({ initialize: async () => ({ agent_stream_id: 'fixture-stream',
        acknowledged_source_seq: 0, applied_config_revision: null, account_epoch: 1 }) }),
      configHttpFactory: () => ({}), configActivatorFactory: () => ({}),
      configClientFactory: () => ({ initialize: async () => {}, activeDocument: null }),
      transportFactory() { const transport = { stopped: false, start() {}, ensureConnected() {},
        stop() { this.stopped = true; } }; transports.push(transport); return transport; },
    });
    try {
      await runtime.start();
      await runtime.wake();
      assert.equal(partitions.length, 1);
      installationId = 'brain-two';
      await runtime.wake();
      assert.equal(partitions.length, 2);
      assert.equal(transports[0].stopped, true);
      assert.deepEqual(partitions.map(value => value.installationId), ['brain-one', 'brain-two']);
      assert.ok(partitions.every(value => value.creatorAccountId === 'creator-one'));
    } finally { await runtime.suspend(); }
  });

  test(`${mode} runtime explicitly observes the existing document without reloading`, async () => {
    const fixture = createSignerReleaseFixture({ observeExisting: true });
    const modes = [];
    let signer;
    const runtime = createRuntime({
      extensionVersion: '2.0.3', creatorAccountId: 'application-account', authTicket: 'fixture-ticket',
      chromeApi: fixture.chromeApi,
      chromeAdapter: { onWake: () => () => {}, loadAgentInstallationId: async () => 'fixture-installation' },
      ingestionStorageFactory: () => new InMemoryIngestionStorage(),
      outboxFactory: () => ({ initialize: async () => ({ agent_stream_id: 'fixture-stream',
        acknowledged_source_seq: 0, applied_config_revision: null, account_epoch: 1 }) }),
      configHttpFactory: () => ({}), configActivatorFactory: () => ({}),
      configClientFactory: () => ({ initialize: async () => {}, configAuthTicket: 'fixture-config-ticket', activeDocument: {
        history_acquisition: { authorized_platform_creator_id: EXPECTED_ID },
      } }),
      signerFactory(options) { modes.push(options.captureMode); return fixture.createProvider(options); },
      historyCoordinatorFactory(options) { signer = options.signer; return { wake: async () => {}, stop() {} }; },
      transportFactory: () => ({ start() {}, stop() {}, session: {
        creator_account_id: 'application-account', agent_installation_id: 'fixture-installation',
      } }),
    });
    try {
      await runtime.start();
      assert.equal((await signer.read(request())).success, true);
      assert.deepEqual(modes, ['observe-only']);
      assert.equal(fixture.calls.reloads, 0);
      assert.equal(fixture.currentDocument(), 'synthetic-document-0');
    } finally { await runtime.suspend(); }
  });
}

test('a deadline during construction cannot cache a late provider or start a competing constructor', async () => {
  const start = deferred();
  const finish = deferred();
  let factories = 0;
  let firstSignal;
  const h = harness({ async factory(options) {
    factories += 1;
    if (factories === 1) {
      firstSignal = options.signal;
      start.resolve();
      await finish.promise; // Model a storage host that finishes after cancellation.
      return { read() { throw new Error('The abandoned provider must never read'); } };
    }
    return { async read() { return 'replacement'; } };
  } });
  const controller = new AbortController();
  const first = outcome(h.signer.read(request(controller.signal)));
  await start.promise;
  controller.abort('consumer_deadline');
  assert.equal((await first).error, 'consumer_deadline');
  assert.equal(firstSignal.aborted, true);
  const second = h.signer.read(request());
  await tick();
  assert.equal(factories, 1);
  finish.resolve();
  assert.equal(await second, 'replacement');
  assert.equal(factories, 2);
});

test('replacement waits for an entered signing save acknowledgement and retains the committed document', async () => {
  const memory = new InMemoryIngestionStorage();
  const saveEntered = deferred();
  const saveFinished = deferred();
  const storage = {
    async runTransaction(mode, stores, work) {
      const result = await memory.runTransaction(mode, stores, work);
      if (mode === 'readwrite') { saveEntered.resolve(); await saveFinished.promise; }
      return result;
    },
  };
  let expected = '42';
  let factories = 0;
  let loaded;
  const saved = { schema: 'browser-signing-state/v1', state_revision: 1, active: null, previous: null };
  const h = harness({ storage, expectedIdentity: () => expected, async factory(options) {
    factories += 1;
    if (factories === 1) return { read({ signal }) {
      void options.persistence.save(saved);
      return new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(signal.reason), { once: true }));
    } };
    loaded = await options.persistence.load();
    return { async read() { return 'new-owner'; } };
  } });
  const controller = new AbortController();
  const first = outcome(h.signer.read(request(controller.signal)));
  await saveEntered.promise;
  controller.abort(false);
  assert.equal((await first).error, false);
  expected = '43';
  const second = h.signer.read(request());
  await tick();
  assert.equal(factories, 1, 'new store must not read before prior save acknowledgement');
  saveFinished.resolve();
  assert.equal(await second, 'new-owner');
  assert.equal(factories, 2);
  assert.deepEqual(loaded, saved);
});

test('factory and established read preserve arbitrary cancellation reasons', async () => {
  for (const reason of [null, false, 0, 'cancelled', { cause: 'test' }]) {
    const entered = deferred();
    const h = harness({ async factory() { return { read({ signal }) {
      entered.resolve();
      return new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(signal.reason), { once: true }));
    } }; } });
    const controller = new AbortController();
    const result = outcome(h.signer.read(request(controller.signal)));
    await entered.promise;
    controller.abort(reason);
    assert.strictEqual((await result).error, reason);
  }
});

for (const [code, state] of [
  ['storage_schema_unsupported', { schema: 'unsupported-signing-state', payload: 'retained' }],
  ['storage_corrupt', { schema: 'browser-signing-state/v1', state_revision: -1, active: null, previous: null }],
]) test(`installed signer preserves ${code} across runtime retries without resetting state`, async () => {
  const memory = new InMemoryIngestionStorage();
  await memory.runTransaction('readwrite', ['credentials'], (tx) => tx.put('credentials', {
    key: 'signer-state', creator_account_id: 'application-account', state,
  }));
  let constructions = 0;
  const h = harness({ storage: memory, async factory({ persistence }) {
    constructions += 1;
    assert.deepEqual(await persistence.load(), state);
    return createChromeBrowserSigningProvider({ persistence, packagedRule });
  } });
  await assert.rejects(h.signer.read(request()), { code });
  await assert.rejects(h.signer.read(request()), { code });
  assert.equal(constructions, 2);
  const record = await memory.runTransaction('readonly', ['credentials'], (tx) => tx.get('credentials', 'signer-state'));
  assert.deepEqual(record.state, state);
});
