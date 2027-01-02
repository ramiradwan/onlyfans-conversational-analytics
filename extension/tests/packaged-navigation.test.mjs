import assert from 'node:assert/strict';
import test from 'node:test';
import { workerEntries, workerFixture } from './worker-fixture.mjs';
import { createBrowserTaskOwner } from '../runtime/browser-task-owner.mts';
import { payload, id } from '../test-fixtures/browser-task.mjs';
import { openCreatorAccount } from '../runtime/creator-navigation.mts';

for (const entry of workerEntries) {
  test(`${entry} shares one authentication instance with the browser task owner`, async () => {
    const { worker } = await workerFixture(entry);
    assert.ok(worker.browserAuth);
    assert.equal(worker.browserTaskOwner.authentication, worker.browserAuth);
  });
}

test('the task owner focuses or opens a tab even offline', async t => {
  Object.defineProperty(navigator, 'onLine', { configurable:true, value:false });
  t.after(() => { delete navigator.onLine; });
  for (const existing of [true, false]) {
    const calls = [];
    const chromeApi = { tabs: {
      query: async () => existing ? [{ id: 7, windowId: 2 }] : [],
      update: async (id, options) => calls.push(['focus', id, options]),
      create: async (options) => calls.push(['create', options]),
    }, windows: { update: async (id, options) => calls.push(['window', id, options]) } };
    const storage = {};
    const scope = { scope_id: id(7), disclosure_bundle_id: 'b'.repeat(64) };
    const owner = createBrowserTaskOwner({ chromeApi: { ...chromeApi, runtime: { id: 'a'.repeat(32) }, storage: { local: {
      async get(key) { return { [key]: storage[key] }; }, async set(value) { Object.assign(storage, value); } } } },
      onboarding: { async browserTaskContext() { return { record: null, draft_scope: scope }; },
        async openBrowserTask() { calls.push(['surface', { section: 'access' }]); } },
      async authorizationSnapshot() { return { consent: { consent: { mode: 'full', consent_epoch: 'epoch' }, onlyfans_permission: true }, legal: { configured: true, requires_reauthorization: false } }; },
      identityBridge: { async currentAccountId() { return null; } }, openCreatorAccount: () => openCreatorAccount(chromeApi) });
    const context = await owner.attach(payload());
    assert.deepEqual(calls, []);
    await owner.open(context, async () => {});
    assert.deepEqual(calls, existing ? [['focus',7,{active:true}], ['window',2,{focused:true}]] : [['create', { url: 'https://onlyfans.com/', pinned: true, active: false }]]);
  }
});

for (const entry of workerEntries) {
  test(entry + ' opens its recorded pin for every request in Full only', async () => {
    const local = {};
    const { worker, observations, chrome } = await workerFixture(entry, { local });
    const open = { task: () => worker.browserTaskOwner.openCreatorAccount(),
      desktop: () => observations.companion.onControl('browser.open.creator') };
    for (const mode of ['off', 'full']) {
      if (mode === 'full') await worker.consentController.setMode('full');
      for (const request of Object.keys(open)) {
        await open[request]();
        const pins = (await chrome.tabs.query()).filter(tab => tab.pinned);
        assert.equal(pins.length, 1, `${mode}, ${request}`);
        assert.equal(local.onlyfans_own_pin?.id, mode === 'full' ? pins[0].id : undefined, `${mode}, ${request}`);
        await chrome.tabs.remove(pins[0].id);
        await worker.consentController.observer.drain();
      }
    }
  });
  test(entry + ' allows the control session while Full awaits an account only', async () => {
    const { worker, observations } = await workerFixture(entry);
    const allowed = observations.companion.allowsControl;
    assert.equal(allowed(), false);
    await worker.consentController.setMode('full');
    assert.equal(allowed(), true);
    await worker.consentController.setMode('pause');
    assert.equal(allowed(), true);
    await worker.consentController.setMode('revoked');
    assert.equal(allowed(), false);
  });
}
