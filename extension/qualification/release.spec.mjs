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
    await expect(page.locator('#mode-label')).toHaveText('Analytics off');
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
    await expect(setup.locator('#mode-label')).toHaveText('Analytics off');
    await expectOnlyBridgeAccess();
    await setup.locator('#start-preview').click();
    await expect(setup.locator('#pre-mode')).toBeVisible();
    await setup.locator('#not-now-preview').click();
    await expect(setup.locator('#start-choice')).toBeVisible();
    await setup.locator('#start-preview').click();
    await setup.locator('#terms-accepted').check();
    await setup.locator('#risk-acknowledged').check();
    await expect(setup.locator('#enable-preview')).toBeEnabled();
    await expect(setup.locator('#mode-permission-note')).toBeVisible();
    await expect(setup.locator('#mode-label')).toHaveText('Analytics off');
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
    await setup.locator('#start-preview').click();
    await expect(setup.locator('#pre-mode')).toBeVisible();
    await expect(setup.locator('#terms-accepted')).not.toBeChecked();
    await expect(setup.locator('#risk-acknowledged')).not.toBeChecked();
    await setup.locator('#terms-accepted').check();
    await setup.locator('#risk-acknowledged').check();
    await expect(setup.locator('#enable-preview')).toBeEnabled();
    await setup.reload();
    await expect(setup.locator('#enable-preview')).toBeEnabled();
    await expect(setup.locator('#terms-recorded')).toHaveText('Recorded');
    await expect(setup.locator('#risk-recorded')).toHaveText('Recorded');
    await expect(setup.locator('#mode-label')).toHaveText('Analytics off');
    if (label === 'edge') {
      await reconstructWorker(context, setup, worker);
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
