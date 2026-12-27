import { test, expect, chromium } from '@playwright/test';
import { readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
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
    await expect(page.locator('#enable-preview')).toBeEnabled();
  } finally {
    await cdp.detach();
  }
}

test('extracted release starts disabled, records UI choices and deletes without a companion', async () => {
  if (!process.env.EXTENSION_ARTIFACT_DIR) throw new Error('EXTENSION_ARTIFACT_DIR is required');
  const directory = path.resolve(process.env.EXTENSION_ARTIFACT_DIR);
  const manifest = JSON.parse(await readFile(path.join(directory, 'manifest.json'), 'utf8'));
  const context = await chromium.launchPersistentContext('', {
    ...(process.env.OFCA_CHROMIUM ? { executablePath: process.env.OFCA_CHROMIUM } : { channel: 'chromium' }),
    headless: process.env.OFCA_HEADLESS === '1' || process.env.OFCA_BROWSER_LABEL === 'edge',
    args: [`--disable-extensions-except=${directory}`, `--load-extension=${directory}`],
  });
  try {
    const worker = context.serviceWorkers()[0] ?? await context.waitForEvent('serviceworker');
    const expectOnlyBridgeAccess = async () => {
      const { origins = [], permissions = [] } = await worker.evaluate(() => chrome.permissions.getAll());
      expect(origins).toEqual(['http://bridge.localhost/*']);
      expect(permissions).not.toContain('webRequest');
    };
    const extensionId = new URL(worker.url()).hostname;
    const session = await context.newCDPSession(context.pages()[0]);
    const version = await session.send('Browser.getVersion');
    const label = process.env.OFCA_BROWSER_LABEL ?? 'current';
    const edge = /Edg\/([\d.]+)/.exec(version.userAgent);
    expect(Boolean(edge)).toBe(label === 'edge');
    const major = edge ? Number(edge[1].split('.')[0]) : Number(/(?:Chrome|Chromium)\/(\d+)/.exec(version.product)?.[1]);
    if (process.env.OFCA_BROWSER_LABEL === 'minimum') expect(major).toBe(132);
    else expect(major).toBeGreaterThan(132);
    const requests = [];
    context.on('request', (request) => {
      if (/^(https?:|wss?:)/.test(request.url())) requests.push(new URL(request.url()).origin);
    });
    // Chromium 132 predates the CDP action command. Check listener registration
    // and use the packaged Options entry there and in the isolated Edge smoke.
    await expect.poll(() => worker.evaluate(() => chrome.action?.onClicked.hasListeners())).toBe(true);
    const scenarios = ['toolbar_listener_registered'];
    const toolbar = label === 'current';
    const setup = await (toolbar ? exerciseToolbar : exerciseOptions)(context, extensionId);
    scenarios.push(toolbar ? 'toolbar_opens_setup' : 'options_opens_setup');
    const initial = await disabledReview(setup);
    await expectOnlyBridgeAccess();
    await setup.locator('#start-preview').click();
    await expect(setup.locator('#pre-mode')).toBeVisible();
    await setup.locator('#not-now-preview').click();
    await expect(setup.locator('#start-choice')).toBeVisible();
    expect(await disabledReview(setup)).toEqual(initial);
    const first = await recordReview(setup, initial, true);
    await expect(setup.locator('#mode-permission-note')).toBeVisible();
    await expectOnlyBridgeAccess();
    const openedOptions = context.waitForEvent('page');
    await setup.locator('#open-options').click();
    const options = await openedOptions;
    await options.waitForURL(`chrome-extension://${extensionId}/options.html`);
    await options.locator('#delete-local-data').click();
    await options.getByRole('dialog').getByRole('button', { name: 'Delete extension data', exact: true }).click();
    await expect(options.locator('#feedback')).toHaveText('Extension data deleted.');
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
    await expectOnlyBridgeAccess();
    if (label === 'edge') {
      await reconstructWorker(context, setup, worker);
      expect(await disabledReview(setup)).toEqual(saved);
      scenarios.push('worker_restart_preserves_draft');
    }
    expect(requests).toEqual([]);
    const report = {
      label, artifact_sha256: process.env.OFCA_ARTIFACT_SHA256,
      product: version.product,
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
