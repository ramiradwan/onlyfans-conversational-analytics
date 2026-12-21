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

test('the task owner routes a creator click without changing settings', async () => {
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
    assert.equal(calls[0][0], existing ? 'focus' : 'create');
    assert.equal(calls.length, existing ? 2 : 1);
  }
});
