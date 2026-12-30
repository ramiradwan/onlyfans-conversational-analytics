import { test, expect, chromium } from '@playwright/test';
import { readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { SyntheticPlatform, SYNTHETIC } from '../../tools/e2e-capture/fixtures/synthetic-platform.mjs';
import { browserIdentity, checkSmokeBrowser } from './browser-smoke.mjs';
import { UUID } from '../../shared/browser-tasks/wire.mts';

async function expectSetup(page, extensionId) {
  const setupPage = `chrome-extension://${extensionId}/setup.html`;
  await page.waitForURL(url => {
    const journeyId = url.hash.slice('#journey='.length);
    return UUID.test(journeyId) && url.href === `${setupPage}#journey=${journeyId}`;
  });
  await expect(page.locator('#legal-unavailable')).toBeHidden();
  await expect(page.locator('#start-choice')).toBeVisible();
}

// Read the packaged worker's persisted choices without contacting a legal site
// or adding instrument data or event identifiers to the release report.
async function disabledReview(page) {
  const saved = await page.evaluate(async () => {
    const snapshot = await chrome.runtime.sendMessage({ type: 'ofca.ui.snapshot' });
    if (!snapshot?.ok) throw Error('Review unavailable');
    const { status, legal: { flow } } = snapshot.result;
    // Export opens the evidence database. Let the first gesture create it.
    const audit = flow.terms_event_id || flow.risk_event_id
      ? await chrome.runtime.sendMessage({ type: 'ofca.legal-activation.audit-export' }) : null;
    if (audit && !audit.ok) throw Error('Review evidence unavailable');
    return { mode: status.consent.mode, phase: status.phase, authorization: status.consent.authorization_event_id,
      transaction: flow.transaction_id, terms: flow.terms_event_id, risk: flow.risk_event_id, stage: flow.stage,
      events: audit?.result.map(({ event_id, transaction_id, legal_meaning, occurred_at }) =>
        ({ event_id, transaction_id, legal_meaning, occurred_at })) };
  });
  expect(saved).toMatchObject({ mode: 'off', phase: 'off', authorization: null, transaction: expect.stringMatching(UUID) });
  return saved;
}

async function recordReview(page, initial, checkBack = false) {
  expect(initial).toMatchObject({ terms: null, risk: null, stage: 'pre_mode' });
  await page.locator('#start-preview').click();
  await expect(page.locator('#pre-mode')).toBeVisible();
  await expect(page.locator('#terms-accepted')).not.toBeChecked();
  await expect(page.locator('#risk-acknowledged')).not.toBeChecked();
  for (const id of ['terms-link', 'risk-link', 'privacy-link']) {
    const link = page.locator(`#${id}`);
    await expect(link).toBeVisible();
    await expect(link).toHaveAttribute('href', /^https:\/\//);
    await expect(link).toHaveAttribute('target', '_blank');
    await expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  }
  const start = await page.evaluate(() => Date.now());
  await page.locator('#terms-accepted').check();
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  const terms = await disabledReview(page);
  expect(terms.transaction).toBe(initial.transaction);
  expect(terms.terms).toMatch(UUID);
  expect(terms.risk).toBeNull();
  expect(terms.events).toMatchObject([{ event_id: terms.terms, transaction_id: initial.transaction, legal_meaning: 'terms' }]);
  expect(Date.parse(terms.events[0].occurred_at)).toBeGreaterThanOrEqual(start);
  expect(Date.parse(terms.events[0].occurred_at)).toBeLessThanOrEqual(await page.evaluate(() => Date.now()));
  if (checkBack) {
    await page.locator('#review-full').click();
    await expect(page.locator('#desktop-entry')).toBeVisible();
    await page.locator('#desktop-back').click();
    await expect(page.locator('#start-choice')).toBeVisible();
    await page.locator('#start-preview').click();
    await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
    await expect(page.locator('#risk-acknowledged')).not.toBeChecked();
    await expect(page.locator('#enable-preview')).toBeDisabled();
    expect(await disabledReview(page)).toEqual(terms);
  }
  const riskStart = await page.evaluate(() => Date.now());
  await page.locator('#risk-acknowledged').check();
  await expect(page.locator('#enable-preview')).toBeEnabled();
  const saved = await disabledReview(page);
  expect(saved).toMatchObject({ transaction: initial.transaction, terms: terms.terms, stage: 'mode_selection' });
  expect(saved.risk).toMatch(UUID);
  expect(saved.risk).not.toBe(saved.terms);
  expect(saved.events).toMatchObject([terms.events[0],
    { event_id: saved.risk, transaction_id: initial.transaction, legal_meaning: 'risk_disclosure' }]);
  expect(Date.parse(saved.events[1].occurred_at)).toBeGreaterThanOrEqual(riskStart);
  expect(Date.parse(saved.events[1].occurred_at)).toBeLessThanOrEqual(await page.evaluate(() => Date.now()));
  return saved;
}

async function exerciseToolbar(context, extensionId) {
  // The browser dispatches the action against the initial blank tab. The
  // extracted worker and manifest are unchanged throughout this test.
  const browser = await context.browser().newBrowserCDPSession();
  try {
    const { targetInfos } = await browser.send('Target.getTargets', { filter: [{ type: 'tab' }] });
    expect(targetInfos).toHaveLength(1);
    const targetId = targetInfos[0].targetId;
    const [setup] = await Promise.all([
      context.waitForEvent('page'),
      browser.send('Extensions.triggerAction', { id: extensionId, targetId }),
    ]);
    await expectSetup(setup, extensionId);
    return setup;
  } finally {
    await browser.detach();
  }
}

async function exerciseOptions(context, extensionId) {
  const options = await context.newPage();
  await options.goto(`chrome-extension://${extensionId}/options.html`);
  const [setup] = await Promise.all([context.waitForEvent('page'), options.locator('#open-setup').click()]);
  await expectSetup(setup, extensionId);
  await options.close();
  return setup;
}

async function reconstructWorker(context, page, worker) {
  const cdp = await context.newCDPSession(page);
  let current;
  const stopped = new Set();
  cdp.on('ServiceWorker.workerVersionUpdated', ({ versions }) => {
    for (const version of versions) {
      if (version.scriptURL !== worker.url()) continue;
      current = version;
      if (version.runningStatus === 'stopped') stopped.add(version.versionId);
    }
  });
  try {
    await cdp.send('ServiceWorker.enable');
    await expect.poll(() => current?.runningStatus).toBe('running');
    const versionId = current.versionId;
    await cdp.send('ServiceWorker.stopWorker', { versionId });
    await expect.poll(() => stopped.has(versionId)).toBe(true);
    await page.reload();
    await expect.poll(() => current.runningStatus).toBe('running');
  } finally {
    await cdp.detach();
  }
}

async function deleteExtensionData(options) {
  await options.bringToFront();
  await options.locator('#delete-local-data').click();
  await options.getByRole('dialog').getByRole('button', { name: 'Delete extension data', exact: true }).click();
  await expect(options.locator('#feedback')).toHaveText('Extension data deleted.');
}

async function expectOnlyBridgeAccess(page) {
  const { origins, permissions } = await page.evaluate(() => chrome.permissions.getAll());
  expect(origins).toEqual(['http://bridge.localhost/*']);
  expect(permissions).not.toContain('webRequest');
}

async function expectPreviewStorage(page, present) {
  const stored = await page.evaluate(async () => {
    const old = await chrome.storage.local.get(['ofca_preview_metrics_v1', 'ofca_preview_metrics_v2']);
    const exists = (await indexedDB.databases()).some(db => db.name === 'ofca-preview');
    if (!exists) return { legacy: Object.keys(old).length, encrypted: false };
    const db = await new Promise((resolve, reject) => {
      const open = indexedDB.open('ofca-preview');
      open.onsuccess = () => resolve(open.result);
      open.onerror = () => reject(open.error);
    });
    try {
      const row = await new Promise((resolve, reject) => {
        const get = db.transaction('activity').objectStore('activity').get('current');
        get.onsuccess = () => resolve(get.result);
        get.onerror = () => reject(get.error);
      });
      return { legacy: Object.keys(old).length, encrypted: true, fields: Object.keys(row).sort(),
        algorithm: row.key.algorithm.name, extractable: row.key.extractable, bytes: row.ciphertext.byteLength };
    } finally { db.close(); }
  });
  expect(stored).toEqual(present
    ? { legacy: 0, encrypted: true, fields: ['ciphertext', 'iv', 'key'], algorithm: 'AES-GCM',
      extractable: false, bytes: expect.any(Number) }
    : { legacy: 0, encrypted: false });
  if (present) expect(stored.bytes).toBeGreaterThan(16);
}

async function previewStatus(page) {
  return page.evaluate(async () => {
    const { status } = await chrome.runtime.sendMessage({ type: 'ofca.ui.status' });
    return { mode: status.consent.mode, phase: status.phase, authorization: status.consent.authorization_event_id,
      messages: status.preview.message_observations, chats: status.preview.chat_observations };
  });
}

// Pre-grant only the declared optional origin in this disposable profile.
// The real Setup click still requests access. Native prompts are tested separately.
async function enablePreview(context, setup, extensionId, saved) {
  const manager = await context.newPage();
  await manager.goto('chrome://extensions/');
  await manager.evaluate(id => chrome.developerPrivate.addHostPermission(id, 'https://onlyfans.com/*'), extensionId);
  await manager.close();
  await setup.bringToFront();
  await setup.locator('#enable-preview').click();
  await expect(setup.locator('#preview-metrics')).toBeVisible();
  const active = await previewStatus(setup);
  expect(active).toMatchObject({ mode: 'preview', phase: 'preview', authorization: expect.stringMatching(UUID), messages: 0 });
  const activation = await setup.evaluate(async () => {
    const audit = await chrome.runtime.sendMessage({ type: 'ofca.legal-activation.audit-export' });
    const mode = audit.result.find(record => record.record_type === 'mode_envelope');
    return { count: audit.result.length, transaction: mode.transaction_id, event: mode.event_id,
      terms: mode.terms_event_id, risk: mode.risk_event_id, choice: mode.envelope.selected_mode };
  });
  expect(activation).toEqual({ count: 3, transaction: saved.transaction, terms: saved.terms, risk: saved.risk,
    event: active.authorization, choice: 'preview' });
  return active.authorization;
}

async function countFictionalMessages(tab, setup) {
  await expect.poll(() => tab.evaluate(() => globalThis.__OFCA_PAGE_HOOK_CONTROLLER__?.mode)).toBe('preview');
  await tab.evaluate(async paths => {
    for (const resource of paths) await globalThis.fixtureRead(resource);
  }, ['/api2/v2/users/me', '/api2/v2/chats', `/api2/v2/chats/${SYNTHETIC.chatId}/messages`]);
  await expect.poll(() => previewStatus(setup)).toMatchObject({ messages: 3, chats: 1 });
}

test('extracted release starts disabled, records UI choices and deletes without a companion', async () => {
  if (!process.env.EXTENSION_ARTIFACT_DIR) throw new Error('EXTENSION_ARTIFACT_DIR is required');
  const directory = path.resolve(process.env.EXTENSION_ARTIFACT_DIR);
  const manifest = JSON.parse(await readFile(path.join(directory, 'manifest.json'), 'utf8'));
  const context = await chromium.launchPersistentContext('', {
    ...(process.env.OFCA_CHROMIUM ? { executablePath: process.env.OFCA_CHROMIUM } : { channel: 'chromium' }),
    headless: process.env.OFCA_HEADLESS === '1' || process.env.OFCA_BROWSER_LABEL === 'edge',
    // Block external resolution at browser launch, before page routes exist.
    offline: true,
    args: [`--disable-extensions-except=${directory}`, `--load-extension=${directory}`,
      '--host-resolver-rules=MAP * ~NOTFOUND', '--no-proxy-server'],
  });
  try {
    await context.route(/^https?:/, route => route.abort());
    await context.routeWebSocket(/^wss?:/, socket => socket.close());
    const worker = context.serviceWorkers()[0] ?? await context.waitForEvent('serviceworker');
    const extensionId = new URL(worker.url()).hostname;
    const session = await context.newCDPSession(context.pages()[0]);
    const version = await session.send('Browser.getVersion');
    const label = process.env.OFCA_BROWSER_LABEL ?? 'current';
    const identity = browserIdentity(version);
    checkSmokeBrowser(label, identity);
    const requests = [];
    context.on('request', (request) => {
      if (/^(https?:|wss?:)/.test(request.url())) requests.push(new URL(request.url()).origin);
    });
    // Check listener registration everywhere. Use Options on the minimum version and Edge.
    await expect.poll(() => worker.evaluate(() => chrome.action?.onClicked.hasListeners())).toBe(true);
    const scenarios = ['toolbar_listener_registered'];
    const toolbar = label === 'current';
    const setup = await (toolbar ? exerciseToolbar : exerciseOptions)(context, extensionId);
    scenarios.push(toolbar ? 'toolbar_opens_setup' : 'options_opens_setup');
    const initial = await disabledReview(setup);
    await expectOnlyBridgeAccess(setup);
    await setup.locator('#start-preview').click();
    await expect(setup.locator('#pre-mode')).toBeVisible();
    await setup.locator('#not-now-preview').click();
    await expect(setup.locator('#start-choice')).toBeVisible();
    expect(await disabledReview(setup)).toEqual(initial);
    scenarios.push('decline_preview');
    const first = await recordReview(setup, initial, true);
    await expect(setup.locator('#mode-permission-note')).toBeVisible();
    await expectOnlyBridgeAccess(setup);
    const openedOptions = context.waitForEvent('page');
    await setup.locator('#open-options').click();
    const options = await openedOptions;
    await options.waitForURL(`chrome-extension://${extensionId}/options.html`);
    await deleteExtensionData(options);
    await setup.bringToFront();
    // Deletion retires this draft. An explicit action must start the next review.
    await expect(setup.locator('#runtime-retry')).toBeVisible();
    await setup.locator('#runtime-retry').click();
    await expect(setup.locator('#start-choice')).toBeVisible();
    // Reaccept through the setup page after the worker has closed its database.
    const fresh = await disabledReview(setup);
    expect(fresh.transaction).not.toBe(first.transaction);
    const saved = await recordReview(setup, fresh);
    expect(saved.terms).not.toBe(first.terms);
    expect(saved.risk).not.toBe(first.risk);
    await setup.reload();
    await expect(setup.locator('#enable-preview')).toBeEnabled();
    await expect(setup.locator('#terms-recorded')).toHaveText('Recorded');
    await expect(setup.locator('#risk-recorded')).toHaveText('Recorded');
    expect(await disabledReview(setup)).toEqual(saved);
    await expectOnlyBridgeAccess(setup);
    if (label === 'edge') {
      await reconstructWorker(context, setup, worker);
      await expect(setup.locator('#enable-preview')).toBeEnabled();
      expect(await disabledReview(setup)).toEqual(saved);
      scenarios.push('worker_restart_preserves_draft');
    }
    expect(requests).toEqual([]);
    // Activation can open its own background tab. Intercept every request
    // before enabling Preview and keep the fictional page through deletion.
    const platform = new SyntheticPlatform();
    await platform.install(context);
    const local = url => url.port === '17871';
    await context.route(local, route => route.abort());
    await context.routeWebSocket(local, socket => socket.close());
    const tab = await context.newPage();
    await tab.goto('https://onlyfans.com/my/chats');
    const authorization = await enablePreview(context, setup, extensionId, saved);
    scenarios.push('enable_preview');
    await countFictionalMessages(tab, setup);
    scenarios.push('synthetic_message');
    await reconstructWorker(context, setup, worker);
    await expect(setup.locator('#messages-count')).toHaveText('3');
    expect(await previewStatus(setup)).toEqual({ mode: 'preview', phase: 'preview', authorization, messages: 3, chats: 1 });
    await expectPreviewStorage(setup, true);
    scenarios.push('worker_restart_preserves_preview');
    await options.reload();
    await expect(options.locator('#site-access')).toHaveText('Allowed');
    await expect(options.locator('#delivery-status')).toHaveText('Not needed for Preview');
    await expect(options.locator('#feedback')).toBeEmpty();
    await deleteExtensionData(options);
    await expect(options.locator('#site-access')).toHaveText('Not allowed');
    await expectOnlyBridgeAccess(options);
    expect(await previewStatus(options)).toEqual({ mode: 'off', phase: 'off', authorization: null, messages: 0, chats: 0 });
    expect(platform.mutationAttempts).toEqual([]);
    expect(platform.unexpectedRequests).toEqual([]);
    await expectPreviewStorage(options, false);
    scenarios.push('delete_preview');
    const report = {
      label, artifact_sha256: process.env.OFCA_ARTIFACT_SHA256,
      source_revision: process.env.OFCA_SOURCE_REVISION,
      ...identity, installation: 'unpacked', permission_prompt: 'synthetic',
      revision: version.revision,
      extension_id: extensionId,
      minimum_chrome_version: manifest.minimum_chrome_version,
      result: 'passed',
      scenarios: [...scenarios, 'fresh_install_off', 'legal_ui_choices',
        'no_http_during_setup_actions', 'delete_reaccept_same_worker'],
    };
    if (process.env.OFCA_BROWSER_REPORT) {
      await writeFile(process.env.OFCA_BROWSER_REPORT, `${JSON.stringify(report, null, 2)}\n`);
    }
  } finally {
    await context.close();
  }
});
