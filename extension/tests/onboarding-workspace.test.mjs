import { WORKSPACE_STATE_KEY } from '../contracts/browser.mts';
import test from 'node:test';
import assert from 'node:assert/strict';
import { identityNavigation, tick } from '../test-fixtures/identity-navigation.mjs';
import {
  createOnboardingWorkspace,
  FULL_PRESENTATION_INTENT_KEY,
  WORKSPACE_RECORD_KEY,
  WORKSPACE_IDENTITY_KEY,
} from '../runtime/onboarding-workspace.mts';

const journey = 'b88c2d88-dbbf-4fdb-8743-9f92cbe46fed';
const scope = { scope_id: 'b88c2d88-dbbf-4fdb-8743-9f92cbe46fea', disclosure_bundle_id: 'a'.repeat(64) };
const nextScope = { ...scope, scope_id: 'b88c2d88-dbbf-4fdb-8743-9f92cbe46feb' };
const checked = { terms_checked: true, risk_checked: true, choice: { mode: 'full', stage: 'review' } };
const routes = { extension: 'chrome-extension://synthetic/setup.html' };
function fixture(initialTabs = [], routeOverrides = {}) {
  const values = {}, session = {}, calls = [], tabs = initialTabs.map((tab) => ({ ...tab }));
  const storage = (data) => ({ async get(key) { return structuredClone({ [key]: data[key] }); },
    async set(record) { Object.assign(data, structuredClone(record)); },
    async remove(keys) { for (const key of keys) delete data[key]; } });
  // Only extension documents are discoverable, through their own contexts. No tab query exists.
  const chromeApi = { runtime: { id: 'synthetic', getURL: (path) => `chrome-extension://synthetic/${path}`,
      async getContexts({ documentIds } = {}) {
        return tabs.filter((tab) => typeof tab.url === 'string' && tab.url.startsWith('chrome-extension://synthetic/'))
          .map((tab) => ({ tabId: tab.id, windowId: tab.windowId, frameId: 0, documentUrl: tab.url,
            ...(tab.documentId ? { documentId: tab.documentId } : {}) }))
          .filter((context) => !documentIds || documentIds.includes(context.documentId));
      } },
    storage: { local: storage(values), session: storage(session) },
    tabs: { async query() { throw Error('tabs.query is not used'); },
      async get(id) { const tab = tabs.find((entry) => entry.id === id); if (!tab) throw Error('closed'); return { ...tab }; },
      async create(options) { calls.push(['create', options]); const tab = { id: tabs.length + 10, windowId: 1, ...options }; tabs.push(tab); return { ...tab }; },
      async update(id, options) { calls.push(['update', id, options]); const tab = tabs.find((entry) => entry.id === id); Object.assign(tab, options); return { ...tab }; } },
    windows: { async update(id, options) { calls.push(['window', id, options]); } } };
  const workspace = createOnboardingWorkspace({ chromeApi, routes: { ...routes, ...routeOverrides } });
  const open = () => workspace.open({ journey_id: journey, route: 'extension', explicit: true, draft_scope: scope });
  const sender = () => { const tab = tabs.find((entry) => entry.url.endsWith(journey));
    return { frameId: 0, tab: { ...tab }, url: tab.url,
      ...(tab.url.startsWith('chrome-extension:') ? { id: 'synthetic' } : {}) }; };
  return { chromeApi, workspace, values, session, calls, tabs, sender, open };
}
test('concurrent explicit opens adopt the trusted existing journey and never navigate a user tab', async () => {
  const f = fixture([{ id: 1, windowId: 1, url: 'https://onlyfans.com/my/chats' },
    { id: 2, windowId: 1, url: `${routes.extension}#journey=${journey}` }]);
  const opened = await Promise.all([f.open(), f.open()]);
  assert.deepEqual(opened.map((item) => item.tab_id), [2, 2]);
  assert.equal(f.tabs.length, 2);
  assert.equal(f.calls.some(([type, id, options]) => type === 'update' && (id === 1 || options.url)), false);
  await f.workspace.navigate(f.sender(), { route: 'extension' });
  assert.equal(f.tabs[1].url, `${routes.extension}#journey=${journey}`);
});
test('draft survives worker restart and tab close; has no authority fields or effects', async () => {
  const f = fixture(); await f.open();
  await f.workspace.saveDraft(f.sender(), { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked });
  const previousCalls = f.calls.length;
  const restored = createOnboardingWorkspace({ chromeApi: f.chromeApi, routes });
  assert.deepEqual((await restored.read()).draft, checked);
  assert.equal(f.calls.length, previousCalls, 'read or draft updates cannot steal focus');
  assert.deepEqual(Object.keys(f.values[WORKSPACE_STATE_KEY].record).sort(), ['draft', 'draft_scope', 'journey_id', 'route', 'version']);
  f.tabs.splice(0); Object.keys(f.session).forEach((key) => delete f.session[key]);
  await restored.open({ journey_id: journey, route: 'extension', explicit: true, draft_scope: scope });
  assert.deepEqual((await restored.read()).draft, checked);
  assert.equal(f.tabs.length, 1);
});
test('navigation uses registered route IDs and rejects extra URL/token fields and stale senders', async () => {
  const f = fixture(); await f.open(); const sender = f.sender();
  for (const request of [{ route: 'https://evil.test/' }, { route: 'hosted' }, { route: 'extension', url: 'https://evil.test/' },
    { route: 'extension', token: 'secret' }]) await assert.rejects(f.workspace.navigate(sender, request));
  await assert.rejects(f.workspace.saveDraft(sender, { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: { ...checked, consent_granted: true } }));
  await assert.rejects(f.workspace.navigate({ ...sender, frameId: 1 }, { route: 'extension' }));
  f.tabs[0].url = 'https://onlyfans.com/my/chats';
  await assert.rejects(f.workspace.navigate(sender, { route: 'extension' }), /workspace_sender_stale/);
  await f.open(); assert.equal(f.tabs.length, 2);
  assert.equal(f.tabs[0].url, 'https://onlyfans.com/my/chats');
});
test('draft scope fences stale writes and clears Full choice on creator change, all choices on disclosure change', async () => {
  const f = fixture(); await f.open(); const sender = f.sender();
  await f.workspace.saveDraft(sender, { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked });
  await f.workspace.resetDraftScope(sender, { expected_scope_id: scope.scope_id, draft_scope: nextScope });
  assert.deepEqual((await f.workspace.read()).draft, { ...checked, choice: null });
  await assert.rejects(f.workspace.saveDraft(sender, { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked }), /workspace_draft_stale/);
  await assert.rejects(f.workspace.resetDraftScope(sender, { expected_scope_id: scope.scope_id, draft_scope: nextScope }), /workspace_draft_stale/);
  await f.workspace.resetDraftScope(sender, { expected_scope_id: nextScope.scope_id,
    draft_scope: { ...scope, disclosure_bundle_id: 'b'.repeat(64) } });
  assert.deepEqual((await f.workspace.read()).draft, { terms_checked: false, risk_checked: false, choice: null });
});
test('only the exact registered path and canonical opaque reference can be adopted', async () => {
  const badUrls = [
    `https://onboarding.example.test/public/onboarding/setup#journey=${journey}`,
    `chrome-extension://synthetic/options.html#journey=${journey}`,
    `${routes.extension}?secret=value#journey=${journey}`, `${routes.extension}#journey=${journey}&token=x`,
    `${routes.extension}#journey=${journey.toUpperCase()}`, `https://evil.test/#journey=${journey}`,
  ];
  for (const url of badUrls) { const f = fixture([{ id: 1, windowId: 1, url }]); await f.open(); assert.equal(f.tabs.length, 2); }
  for (const changed of [{ ...routes, hosted: 'https://onboarding.example.test/public/onboarding/setup' },
    { extension: 'chrome-extension://synthetic/options.html' }, { extension: 'https://onboarding.example.test/public/onboarding/setup' }]) {
    assert.throws(() => createOnboardingWorkspace({ chromeApi: fixture().chromeApi, routes: changed }));
  }
});
test('installation resumes only the existing setup document without changing focus', async () => {
  const f = fixture([{ id: 1, windowId: 1, url: 'https://onlyfans.com/my/chats', active: true },
    { id: 2, windowId: 1, url: `${routes.extension}#journey=${journey}`, active: false }]);
  await f.workspace.resumeExisting({ draft_scope: scope, route: 'extension' });
  assert.equal(f.tabs.length, 2);
  assert.equal(f.tabs[1].url, `${routes.extension}#journey=${journey}`);
  assert.equal(f.tabs[1].active, false);
  assert.deepEqual(f.calls, [['update', 2, { url: `${routes.extension}#journey=${journey}` }]]);
});
test('packaged document contexts restore ownership when Chrome withholds tabs.get URL', async () => {
  const f = fixture(); await f.open(); const sender = { ...f.sender(), documentId: 'current-document' };
  const actualGet = f.chromeApi.tabs.get;
  f.chromeApi.tabs.get = async (id) => { const tab = await actualGet(id); delete tab.url; return tab; };
  f.chromeApi.runtime.getContexts = async () => [{ tabId: sender.tab.id, windowId: 1, frameId: 0,
    documentId: 'current-document', documentUrl: sender.url }];
  await f.workspace.saveDraft(sender, { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked });
  await assert.rejects(f.workspace.saveDraft({ ...sender, documentId: 'old-document' },
    { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked }), /workspace_sender_stale/);
  const beforeRepeat = f.calls.length;
  assert.deepEqual(await f.open(), { journey_id: journey, tab_id: sender.tab.id, route: 'extension' });
  assert.equal(f.tabs.length, 1);
  assert.deepEqual(f.calls.slice(beforeRepeat), [['update', sender.tab.id, { active: true }], ['window', 1, { focused: true }]]);
  assert.deepEqual((await f.workspace.read()).draft, checked);
});

test('idle expiry retires unfinished drafts without recreating tabs', async () => {
  const f = fixture(); await f.open();
  await f.workspace.saveDraft(f.sender(), { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked });
  f.values[WORKSPACE_STATE_KEY].touched_at = Date.now() - 31 * 86400000;
  assert.equal(await f.workspace.read(), null);
  assert.equal(f.tabs.length, 1);
  await assert.rejects(f.workspace.saveDraft(f.sender(), { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked }), /workspace_not_registered/);
});

test('retired hosted and local wizard aliases are never adopted', async () => {
  for (const url of [
    `https://onboarding.example.test/public/onboarding/installation-continuation#journey=${journey}`,
    `https://onboarding.example.test/public/onboarding/installation-continue#journey=${journey}`,
    `http://bridge.localhost:17871/provisioning#journey=${journey}`,
    `http://bridge.localhost:17871/#journey=${journey}`]) {
    const f = fixture([{ id: 2, windowId: 1, url }]);
    assert.notEqual((await f.open()).tab_id, 2);
    assert.equal(f.tabs[0].url, url);
  }
});

const identityA = { account_digest: 'a'.repeat(64) }, identityB = { account_digest: 'b'.repeat(64) };
async function boundFixture() {
  const f = fixture(); await f.open();
  const record = await f.workspace.reconcileIdentity(identityA);
  await f.workspace.saveDraft(f.sender(), { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: record.draft_scope.scope_id, draft: checked });
  return f;
}
test('known creator marker preserves the draft after worker loss, while a newly persisted creator clears Full', async () => {
  const f = await boundFixture(); const previous = await f.workspace.read();
  const restored = createOnboardingWorkspace({ chromeApi: f.chromeApi, routes });
  assert.deepEqual(await restored.reconcileIdentity(identityA), previous);
  const changed = await restored.reconcileIdentity(identityB);
  assert.notEqual(changed.draft_scope.scope_id, previous.draft_scope.scope_id);
  assert.deepEqual(changed.draft, { ...checked, choice: null });
  assert.equal(f.values[WORKSPACE_STATE_KEY].identity.account_digest, identityB.account_digest);
  assert.equal(f.values[WORKSPACE_STATE_KEY].identity.scope_id, changed.draft_scope.scope_id);
});

for (const broken of ['missing', 'invalid', 'record-only', 'marker-only', 'other-journey']) {
  test(`creator presentation binding fails closed for ${broken} without erasing general choices`, async () => {
    const f = await boundFixture(); const original = await f.workspace.read();
    if (broken === 'missing') delete f.values[WORKSPACE_STATE_KEY].identity;
    if (broken === 'invalid') f.values[WORKSPACE_STATE_KEY].identity.extra = true;
    if (broken === 'record-only') f.values[WORKSPACE_STATE_KEY].record.draft_scope.scope_id = crypto.randomUUID();
    if (broken === 'marker-only') f.values[WORKSPACE_STATE_KEY].identity.scope_id = crypto.randomUUID();
    if (broken === 'other-journey') f.values[WORKSPACE_STATE_KEY].identity.journey_id = crypto.randomUUID();
    await assert.rejects(f.workspace.reconcileIdentity(identityA), /workspace_storage_invalid/);
  });
}

test('confirmed sign-out rotates and clears Full', async () => {
  const f = await boundFixture(), original = await f.workspace.read();
  const recovered = await f.workspace.reconcileIdentity({ account_digest: null });
  assert.notEqual(recovered.draft_scope.scope_id, original.draft_scope.scope_id);
  assert.deepEqual(recovered.draft, { ...checked, choice: null });
});

for (const order of ['reset-first', 'url-first']) {
  for (const next of ['synthetic-creator', 'synthetic-other', null]) {
    test(`pending keeps scope and Full then reconciles ${next ?? 'sign-out'} (${order})`, async () => {
      const h = identityNavigation(); await h.confirm(); await h.onboarding.open();
      const before = await h.onboarding.workspace.read(), tab = h.tabs[0];
      const sender = { id: h.chromeApi.runtime.id, frameId: 0, tab, url: tab.url, documentId: tab.documentId };
      const { generation } = await h.onboarding.workspace.admit(sender);
      await h.onboarding.workspace.saveDraft(sender, { generation, scope_id: before.draft_scope.scope_id, draft: checked });
      const expected = await h.onboarding.workspace.read();
      await h.navigate(order);
      await h.onboarding.browserTaskContext(expected.journey_id);
      assert.deepEqual(await h.onboarding.workspace.read(), expected);
      await h.confirm(next); await tick();
      await h.onboarding.browserTaskContext(expected.journey_id);
      const after = await h.onboarding.workspace.read();
      if (next === 'synthetic-creator') assert.deepEqual(after, expected);
      else {
        assert.notEqual(after.draft_scope.scope_id, expected.draft_scope.scope_id);
        assert.deepEqual(after.draft, { ...checked, choice: null });
      }
      h.identity.unregister();
    });
  }
}

test('creator reconciliation serializes with draft saves and disclosure refresh', async () => {
  const f = await boundFixture(); const previous = await f.workspace.read();
  const changed = f.workspace.reconcileIdentity(identityB);
  await assert.rejects(f.workspace.saveDraft(f.sender(), { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: previous.draft_scope.scope_id, draft: checked }), /workspace_draft_stale/);
  await changed;
  await f.workspace.refreshScope({ scope_id: crypto.randomUUID(), disclosure_bundle_id: 'd'.repeat(64) });
  const refreshed = await f.workspace.reconcileIdentity(identityB);
  assert.deepEqual(refreshed.draft, { terms_checked: false, risk_checked: false, choice: null });
  assert.equal(f.values[WORKSPACE_STATE_KEY].identity.disclosure_bundle_id, 'd'.repeat(64));
  assert.equal(f.values[WORKSPACE_STATE_KEY].identity.scope_id, refreshed.draft_scope.scope_id);
});

test('workspace expiry removes its presentation identity digest as well as its drafts', async () => {
  const f = await boundFixture();
  f.values[WORKSPACE_STATE_KEY].touched_at = Date.now() - 31 * 86400000;
  assert.equal(await f.workspace.read(), null);
  assert.equal(f.values[WORKSPACE_STATE_KEY].record, null); assert.equal(f.values[WORKSPACE_STATE_KEY].identity, null); assert.equal(f.values[WORKSPACE_STATE_KEY].touched_at, null);
});

test('same-URL reload retires the older document even while the tab URL remains visible', async () => {
  const f = fixture(); await f.open(); const sender = { ...f.sender(), documentId: 'retired-document' };
  f.chromeApi.runtime.getContexts = async () => [{ tabId: sender.tab.id, windowId: 1, frameId: 0,
    documentId: 'current-document', documentUrl: sender.url }];
  await assert.rejects(f.workspace.saveDraft(sender, { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked }), /workspace_sender_stale/);
  await f.workspace.saveDraft({ ...sender, documentId: 'current-document' }, { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked });
});

test('only the current extension document can prepare an exact app link', async () => {
  const f = fixture(); await f.open();
  const source = f.sender();
  f.chromeApi.runtime.getContexts = async () => [{tabId:source.tab.id,windowId:1,frameId:0,documentId:'current',documentUrl:source.url}];
  assert.deepEqual(await f.workspace.prepareNativeLaunch({...source,documentId:'current'}),
    {journey_id:journey,app_link:`ofca://onboarding/?journey=${journey}`});
  await assert.rejects(f.workspace.prepareNativeLaunch({...source,documentId:'old'}), /workspace_sender_stale/);
});

test('absent current envelope never imports legacy draft keys', async () => {
  const f = fixture(); await f.open();
  const prior = f.values[WORKSPACE_STATE_KEY];
  f.values[WORKSPACE_RECORD_KEY] = prior.record;
  f.values[WORKSPACE_IDENTITY_KEY] = prior.identity;
  f.values.onboarding_workspace_state_v2 = { ...prior, version: 2, transition: null };
  delete f.values[WORKSPACE_STATE_KEY];
  assert.equal(await f.workspace.read(), null);
  await f.open();
  assert.equal(f.values[WORKSPACE_STATE_KEY].version, 3);
  assert.equal(f.values.onboarding_workspace_state_v2.version, 2);
});

test('explicit Full presentation intent is not a draft or a grant and binds once to the paired account', async () => {
  const f = fixture(); await f.open();
  await f.workspace.saveDraft(f.sender(), { generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked });
  assert.equal(await f.workspace.fullPresentationIntent('creator-a'), null);
  await f.workspace.saveDraft(f.sender(), {
    generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked, requested: true,
  });
  const report = await f.workspace.fullPresentationIntent('creator-a');
  assert.match(report.request_id, /^[0-9a-f-]{36}$/u);
  assert.deepEqual(report, { request_id: report.request_id, journey_id: journey, disclosure_bundle_id: scope.disclosure_bundle_id });
  assert.equal(await f.workspace.fullPresentationIntent('creator-b'), null);
  assert.deepEqual((await f.workspace.read()).draft, checked);
  const restored = createOnboardingWorkspace({ chromeApi: f.chromeApi, routes });
  assert.deepEqual(await restored.fullPresentationIntent('creator-a'), report);
  await restored.saveDraft(f.sender(), {
    generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id,
    draft: { ...checked, choice: null }, requested: false,
  });
  assert.equal(await restored.fullPresentationIntent('creator-a'), null);
  assert.equal(f.calls.filter(call => call[0] === 'create').length, 1);
});

test('identity reconciliation cannot restore an envelope removed after its initial read', async () => {
  const f = fixture();
  await f.open();
  await f.workspace.saveDraft(f.sender(), {
    generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked, requested: true,
  });
  const { local } = f.chromeApi.storage;
  const get = local.get;
  local.get = async key => {
    const result = await get(key);
    if (key === FULL_PRESENTATION_INTENT_KEY) {
      local.get = get;
      await local.remove([WORKSPACE_STATE_KEY, FULL_PRESENTATION_INTENT_KEY]);
    }
    return result;
  };
  await assert.rejects(f.workspace.reconcileIdentity(identityA), /workspace_draft_stale/);
  assert.deepEqual(f.values, {});
});

test('deletion waits for a pending storage write and rejects the next stale draft', async () => {
  const f = fixture();
  await f.open();
  const { local } = f.chromeApi.storage;
  const set = local.set;
  const writing = Promise.withResolvers(), release = Promise.withResolvers();
  const order = [];
  local.set = async update => {
    writing.resolve();
    await release.promise;
    await set(update);
    order.push('save');
  };
  const change = { generation: f.values[WORKSPACE_STATE_KEY].generation,
    scope_id: scope.scope_id, draft: checked, requested: true };
  const saving = f.workspace.saveDraft(f.sender(), change);
  await writing.promise;
  const deleting = f.workspace.clearLocalData(async (...args) => {
    assert.deepEqual(args, [], 'storage cleanup receives no previous workspace result');
    order.push('delete');
    await local.remove(Object.keys(f.values));
  });
  const rejected = assert.rejects(f.workspace.saveDraft(f.sender(), change), /workspace_not_registered/);
  release.resolve();
  await Promise.all([saving, deleting, rejected]);
  assert.deepEqual(order, ['save', 'delete']);
  assert.deepEqual(f.values, {});
  assert.equal(await f.workspace.fullPresentationIntent('creator-a'), null);
});

test('Full presentation intent survives absent page identity but not replacement or disclosure change', async () => {
  const f = fixture(); await f.open();
  const digest = async account => [...new Uint8Array(await crypto.subtle.digest('SHA-256',
    new TextEncoder().encode(JSON.stringify(['onboarding-draft-account.v1', account]))))]
    .map(value => value.toString(16).padStart(2, '0')).join('');
  await f.workspace.saveDraft(f.sender(), {
    generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: scope.scope_id, draft: checked, requested: true,
  });
  const original = await f.workspace.fullPresentationIntent('creator-a');
  await f.workspace.reconcileIdentity({ account_digest: await digest('creator-a') });
  await f.workspace.reconcileIdentity({ account_digest: null });
  assert.deepEqual(await f.workspace.fullPresentationIntent('creator-a'), original);
  await f.workspace.reconcileIdentity({ account_digest: await digest('creator-b') });
  assert.equal(await f.workspace.fullPresentationIntent('creator-a'), null);
  assert.equal(await f.workspace.fullPresentationIntent('creator-b'), null);
  const current = await f.workspace.read();
  await f.workspace.saveDraft(f.sender(), {
    generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: current.draft_scope.scope_id,
    draft: checked, requested: true,
  });
  await f.workspace.refreshScope({ ...scope, disclosure_bundle_id: 'b'.repeat(64) });
  assert.equal(await f.workspace.fullPresentationIntent('creator-b'), null);
  await assert.rejects(f.workspace.saveDraft(f.sender(), {
    generation: f.values[WORKSPACE_STATE_KEY].generation, scope_id: current.draft_scope.scope_id,
    draft: checked, requested: true,
  }));
});
