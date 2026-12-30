import { ONLYFANS_ORIGIN_PATTERN } from '../../../extension/contracts/browser.mts';
import { cp, mkdtemp, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { expect, test } from '@playwright/test';
import { SyntheticPlatform, SYNTHETIC } from '../fixtures/synthetic-platform.mjs';
import { BRAIN_ORIGIN, BrainProcess, fetchBridgeRoute } from '../lib/brain.mjs';
import { establishBrowserWebAuthnSession, readBrainSummary, pairCompanionForCapture } from '../lib/brain-probe.mjs';
import {
  acceptNativeHostPermissionPrompt,
  connectFullAnalytics,
  openManageExtension,
  openSetup,
} from '../lib/consent-ui.mjs';
import { extensionId, extensionWorker, launchExtensionBrowser,
  terminateExtensionWorker } from '../lib/extension-browser.mjs';
import { EXTENSION_DIST, assertBuiltExtension, assertBuiltSpa } from '../lib/paths.mjs';
import { installCatchupShim, readCatchupMessageIds, withCatchupDiagnostics } from '../lib/catchup-diagnostics.mjs';

async function syntheticExtension(directory) {
  await cp(EXTENSION_DIST, directory, { recursive: true });
  const trust = JSON.parse(await readFile(
    new URL('../../../contracts/companion-pairing-v1/trust-set.json', import.meta.url),
    'utf8',
  ));
  if (trust.production_usable !== false || !Array.isArray(trust.keys)
    || trust.keys.length === 0 || !trust.keys.every(entry => entry?.fixture_only === true)) {
    throw new Error('The pinned E2E pairing trust fixture is not explicitly test-only.');
  }
  await writeFile(path.join(directory, 'companion-grant-trust.json'),
    `${JSON.stringify({ ...trust, production_usable: true }, null, 2)}\n`);
  const original = await readFile(path.join(directory, 'background.js'), 'utf8');
  await writeFile(path.join(directory, 'production-background.mjs'), original);
  await writeFile(path.join(directory, 'background.js'), `
import { agentRuntime, consentController } from './production-background.mjs';
(${installCatchupShim.toString()})(agentRuntime, chrome, globalThis, () => consentController.status());
`);
}

async function grantHistoryPermission(context, setup, worker) {
  const granted = await worker.evaluate(async (origin) => chrome.permissions.contains({
    permissions: ['webRequest'],
    origins: [origin],
  }), ONLYFANS_ORIGIN_PATTERN);
  if (granted) return;

  const options = await openManageExtension(setup);
  await expect(options.getByRole('button', { name: 'Allow browser access' })).toBeVisible();
  await options.getByRole('button', { name: 'Allow browser access' }).click();
  const hasPermission = () => worker.evaluate(async (origin) => chrome.permissions.contains({
    permissions: ['webRequest'],
    origins: [origin],
  }), ONLYFANS_ORIGIN_PATTERN);
  // Existing site access can make the permission grant immediate.
  // Handle a native prompt only while the permission is still pending.
  let grantedWithoutPrompt = false;
  try {
    await expect.poll(hasPermission, { timeout: 1_500 }).toBe(true);
    grantedWithoutPrompt = true;
  } catch {}
  if (!grantedWithoutPrompt) await acceptNativeHostPermissionPrompt(context, {
    requestKind: 'history', readPermission: hasPermission,
  });
  await expect.poll(hasPermission, {
    timeout: 12_000,
    message: 'History permission was not granted through the extension UI.',
  }).toBe(true);
  await options.close().catch(() => undefined);
}

async function enableHistory(page) {
  return page.evaluate(async () => {
    const html = await (await fetch('/')).text();
    const document = new DOMParser().parseFromString(html, 'text/html');
    const token = document.querySelector('meta[name="csrf-token"]').content;
    const current = await fetch('/api/v1/settings/history');
    const response = await fetch('/api/v1/settings/history', { method: 'PUT',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': token, 'If-Match': current.headers.get('etag') },
      body: JSON.stringify({ desired_state: 'running', consent_policy_version: 'history-consent-v1',
        accept_consent: true, recent_window_days: 30, page_size: 100, pages_per_wake: 20,
        request_interval_ms: 500, retry_limit: 3 }) });
    return response.status;
  });
}

function observeBridge(page) {
  const states = [], windows = [], live = {};
  page.on('websocket', socket => {
    if (socket.url() !== BRAIN_ORIGIN.replace('http:', 'ws:') + '/ws/bridge') return;
    socket.on('framereceived', ({ payload }) => {
      const value = JSON.parse(String(payload));
      if (value.type === 'state.snapshot') {
        windows.push({ total: value.payload.window?.total, rows: value.payload.conversations.length });
        live.conversationCount = value.payload.window.total;
        live.messageCount = value.payload.analytics.total_messages.value;
        live.coverage = value.payload.coverage;
        live.projection = value.payload.projection;
      } else if (value.type === 'agent.state') {
        live.agentStatus = value.payload.status;
        live.connectionToken = value.payload.connection_id;
      }
      const freshness = value.payload?.catchup_freshness
        ?? value.payload?.changes?.find(change => change.type === 'catchup_freshness.replace')?.catchup_freshness;
      if (freshness) {
        states.push(freshness.status);
        live.catchupFreshness = freshness;
      }
    });
  });
  return { states, windows, live };
}

test.describe.configure({ retries: 0 });

for (const enabled of [true, false]) {
  test(`unopened chats recover after downtime with catchup_enabled=${enabled}`, async () => {
    test.setTimeout(600_000);
    assertBuiltExtension(); assertBuiltSpa();
    const root = await mkdtemp(path.join(tmpdir(), 'catchup-'));
    let context, brain;
    try {
      const directory = path.join(root, 'extension');
      await syntheticExtension(directory);
      context = await launchExtensionBrowser(path.join(root, 'profile'), directory);
      const worker = await extensionWorker(context);
      const id = extensionId(worker);
      // Full can open its inactive helper immediately. Every platform document
      // must already have the synthetic network and signer binding available.
      // Discover the worker first so the fixture permits this extension's assets.
      const platform = new SyntheticPlatform();
      const old = new Date(Date.now() - 3_600_000).toISOString();
      platform.seedCatchup('101', 'initial101', old);
      platform.seedCatchup('102', 'initial102', old);
      await platform.install(context);
      let hold;
      await context.exposeBinding('syntheticCatchupRead', async (source, request, category) => {
        // Keep the freshness transition separate from any new conversation or message.
        if (category !== 'identity') await hold;
        return platform.readCatchupPage(request, category);
      });
      const auth = path.join(root, 'auth.sqlite3');
      brain = new BrainProcess({ authDatabasePath: auth, canonicalDatabasePath: path.join(root, 'canonical.sqlite3'),
        projectionDatabasePath: path.join(root, 'projections.sqlite3'), extensionId: id,
        environmentOverrides: { CATCHUP_ENABLED: String(enabled), CATCHUP_GRANT_MIN_INTERVAL_MINUTES: '1' } });
      await brain.start();
      const setup = await openSetup(context, id, []);
      await connectFullAnalytics(context, setup, worker);
      for (const page of context.pages()) if (page.url().startsWith('chrome-extension://')) await page.close();
      const bridge = context.pages()[0] ?? await context.newPage();
      await establishBrowserWebAuthnSession(bridge, auth);
      await pairCompanionForCapture(context);
      const summary = () => readBrainSummary(context, { catchup: true });
      const poll = (read, expected, timeout = 180_000) => withCatchupDiagnostics(
        () => expect.poll(read, { timeout }).toBe(expected),
        { summary, platform, context, brain },
      );
      // Wait on updates the app receives. Confirm each result with one
      // independent snapshot instead of opening a new socket on every poll.
      const waitForSummary = (live, read, expected, timeout = 180_000, checkpoint = null) => {
        let snapshot;
        return withCatchupDiagnostics(async () => {
          await expect.poll(() => read(live), { timeout }).toBe(expected);
          snapshot = await summary();
          expect(read(snapshot)).toBe(expected);
          return snapshot;
        }, { summary: () => snapshot ?? summary(), platform, context, brain, checkpoint });
      };
      const reopen = async () => {
        const page = await context.newPage();
        await page.goto('https://onlyfans.com/');
        await poll(() => page.evaluate(() => globalThis.__OFCA_PAGE_HOOK_CONTROLLER__?.mode), 'full', 30_000);
        await page.evaluate(() => globalThis.fixtureRead('/api2/v2/users/me'));
        await page.evaluate(() => globalThis.fixtureOpenSocket());
        return page;
      };
      let page = await reopen();
      const historyView = await context.newPage();
      const historyUpdates = observeBridge(historyView);
      await withCatchupDiagnostics(async () => {
        await historyView.goto(BRAIN_ORIGIN + '/settings');
        const history = historyView.getByRole('switch', { name: 'Add older messages' });
        await expect(history).toBeVisible();
        await expect(history).not.toBeChecked();
        expect(await enableHistory(bridge)).toBe(200);
        const running = historyView.getByRole('switch', { name: 'Add older messages', checked: true });
        const permission = historyView.getByRole('button', { name: 'Allow browser access', exact: true });
        await expect(running.or(permission)).toBeVisible();
        const historySetup = await openSetup(context, id, []);
        await grantHistoryPermission(context, historySetup, worker);
        await expect(history).toBeChecked();
        await historySetup.close();
      }, { summary, platform, context, brain, failureContext: 'capture' });
      await waitForSummary(historyUpdates.live, s => s.coverage?.status, 'complete', 60_000, 'initial_history');
      if (enabled) await waitForSummary(historyUpdates.live, s => s.catchupFreshness?.status, 'current');
      await historyView.close();
      const paging = await context.newPage();
      const { states, windows, live } = observeBridge(paging);
      let reads = 0;
      if (enabled) {
        await paging.route('**/api/v1/conversations/*/messages?*', async route => {
          reads++;
          if (reads === 1) {
            const response = await fetchBridgeRoute(route);
            await new Promise(resolve => setTimeout(resolve, 12500));
            return route.fulfill({ response }).catch(() => {});
          }
          if (reads <= 3) return route.fulfill({ status: 409 });
          return route.continue();
        });
      }
      await paging.goto(BRAIN_ORIGIN + '/inbox');
      await poll(() => states.length > 0, true, 12_000);
      if (enabled) {
        await expect(paging.getByRole('article').first()).toBeVisible({ timeout: 25000 });
        // A stale page may need another replacement before the first article appears.
        expect(reads).toBeGreaterThan(3);
      }
      const grants = () => brain.catchupEvents().filter(({ event }) => event === 'granted').length;
      const initial = await summary();
      const before = { ...structuredClone(platform.requestCounts), grants: grants(),
        connectionToken: initial.connectionToken, generation: initial.coverage.generation_id };
      expect(before.generation).toBeTruthy();
      const beforeDowntime = states.length;
      await page.close();
      await terminateExtensionWorker(context, worker);
      const now = new Date().toISOString();
      platform.seedCatchup('101', 'missing101', now);
      platform.seedCatchup('102', 'missing102', now);
      platform.seedCatchup('103', 'missing103', now);
      const readsBeforeHold = reads;
      let release;
      if (enabled) hold = new Promise(resolve => { release = resolve; });
      page = await reopen();
      if (enabled) {
        const view = await context.newPage();
        try {
          const checking = await waitForSummary(live, s => s.catchupFreshness?.status, 'checking');
          expect(checking.catchupFreshness.last_closed_at).toBeTruthy();
          await expect(paging.locator('[data-reserved-region="freshness-status"]:visible')).toHaveText('Checking messages');
          expect(reads).toBe(readsBeforeHold);
          await view.goto(BRAIN_ORIGIN + '/');
          const status = view.locator('[data-reserved-region="freshness-status"]:visible');
          await expect(status).toHaveText('Checking messages');
          for (const name of ['Inbox', 'Dashboard', 'Settings']) {
            await view.getByRole('link', { name, exact: true }).click();
            await expect(view.getByRole('heading', { name, level: 1 })).toBeVisible();
            await expect(status).toHaveText('Checking messages');
            await expect(view.getByText('No messages to show yet')).toHaveCount(0);
            await expect(view.locator('[data-reserved-region="chat-count"], [data-reserved-region^="metric-"]').filter({ hasText: /^0$/ })).toHaveCount(0);
          }
          expect(reads).toBe(readsBeforeHold);
        } finally { release(); await view.close(); }
        await waitForSummary(live, s => s.messageCount, 5, 240_000);
        await poll(() => {
          const behind = states.indexOf('behind', beforeDowntime);
          const checking = states.indexOf('checking', behind + 1);
          return behind >= 0 && checking > behind && states.indexOf('current', checking + 1) > checking;
        }, true);
        await withCatchupDiagnostics(() => {
          expect(grants() - before.grants).toBe(1);
          expect(platform.requestCounts.catchup_list - before.catchup_list).toBe(Math.max(1, Math.ceil((3 - 1) / 99)));
          // Catch-up reads the two known chats. The reader adds only the new one.
          expect(platform.requestCounts.catchup_messages - before.catchup_messages).toBe(2);
          expect(platform.requestCounts.history_messages - before.history_messages).toBe(1);
          expect(platform.requestCounts.history_list - before.history_list).toBe(0);
        }, { summary, platform, context, brain });
        const final = await waitForSummary(live, state =>
          state.coverage?.status === 'complete' && state.projection?.status === 'current'
            && state.conversationCount === 3 && state.messageCount === 5, true, 60_000);
        expect(final.coverage.generation_id).toBe(before.generation);
        expect(windows.length).toBeGreaterThan(1);
        for (const sample of windows) expect(sample.rows).toBe(Math.min(50, sample.total));
        await expect(paging.getByRole('article').first()).toBeVisible();
        for (const chat of ['101', '102', '103']) {
          const ids = await bridge.evaluate(readCatchupMessageIds, chat);
          expect(ids).toContain('missing' + chat);
        }
      } else {
        const reconnected = ({ agentStatus, connectionToken }) =>
          agentStatus === 'connected' && connectionToken != null && connectionToken !== before.connectionToken;
        await waitForSummary(live, reconnected, true, 90_000);
        await page.waitForTimeout(70_000);
        await withCatchupDiagnostics(async () => {
          const final = await summary();
          expect(final.messageCount).toBe(2);
          expect(final.catchupFreshness.status).not.toBe('current');
          expect(grants() - before.grants).toBe(0);
          expect(platform.requestCounts.catchup_list - before.catchup_list).toBe(0);
          expect(platform.requestCounts.catchup_messages - before.catchup_messages).toBe(0);
        }, { summary, platform, context, brain });
      }
      await paging.close();
      expect(page.url()).toBe('https://onlyfans.com/');
      platform.assertFailClosed();
    } finally {
      await context?.close().catch(() => {});
      await brain?.stop().catch(() => {});
      await rm(root, { recursive: true, force: true });
    }
  });
}
