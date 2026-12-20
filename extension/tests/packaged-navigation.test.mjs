import assert from 'node:assert/strict';
import test from 'node:test';
import ts from 'typescript';
import { compileBrowserBundles } from '../build.mjs';
import { createBrowserTaskOwner } from '../runtime/browser-task-owner.mjs';
import { payload, id } from '../test-fixtures/browser-task.mjs';
import { openCreatorAccount } from '../ui/actions.mjs';

test('the compiled Store worker gives the task owner the same authentication instance', async () => {
  const worker = (await compileBrowserBundles()).get('background.js');
  const tree = ts.createSourceFile('background.js', new TextDecoder().decode(worker.bytes), ts.ScriptTarget.Latest);
  const declarations = tree.statements.filter(ts.isVariableStatement)
    .flatMap(statement => [...statement.declarationList.declarations]);
  function initializedBy(factory) {
    const matches = declarations.filter(({ initializer }) =>
      initializer && ts.isCallExpression(initializer) && initializer.expression.text === factory);
    assert.equal(matches.length, 1, factory);
    return matches[0];
  }
  const auth = initializedBy('createBrowserAuth');
  const options = initializedBy('createBrowserTaskOwner').initializer.arguments[0];
  const binding = options.properties.find(property => property.name?.text === 'authentication');
  assert.equal(binding?.initializer?.text, auth.name.text);
});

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
      consentController: { async status() { return { consent: { mode: 'full', consent_epoch: 'epoch' }, onlyfans_permission: true }; } },
      legalActivationController: { async status() { return { configured: true, requires_reauthorization: false }; } },
      identityBridge: { async currentAccountId() { return null; } }, openCreatorAccount: () => openCreatorAccount(chromeApi) });
    const context = await owner.attach(payload());
    assert.deepEqual(calls, []);
    await owner.open(context, async () => {});
    assert.equal(calls[0][0], existing ? 'focus' : 'create');
    assert.equal(calls.length, existing ? 2 : 1);
  }
});
