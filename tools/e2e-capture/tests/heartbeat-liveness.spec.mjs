import { execFileSync } from 'node:child_process';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test } from '@playwright/test';

import { BRAIN_ORIGIN, BrainProcess, fetchBridgeRoute } from '../lib/brain.mjs';
import {
  establishBrowserWebAuthnSession,
  readBrainSummary,
  pairCompanionForCapture,
} from '../lib/brain-probe.mjs';
import { connectFullAnalytics, openOptions, openSetup } from '../lib/consent-ui.mjs';
import {
  extensionId,
  extensionState,
  extensionWorker,
  extensionWorkerTargetCount,
  launchExtensionBrowser,
} from '../lib/extension-browser.mjs';
import { assertBuiltExtension, assertBuiltSpa, E2E_ROOT, pythonExecutable } from '../lib/paths.mjs';

const sleep = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

async function waitForConnectedBrain(context) {
  let latest = null;
  await expect.poll(async () => {
    latest = await readBrainSummary(context);
    return latest.agentStatus === 'connected'
      && latest.connectionToken !== null
      && latest.appliedConfigRevision === latest.requiredConfigRevision;
  }, {
    message: 'Agent did not reach a connected/configured Brain lease.',
    timeout: 25_000,
  }).toBe(true);
  return latest;
}

test('paired Agent heartbeat advances without capture traffic', async () => {
  test.slow();
  assertBuiltSpa();
  assertBuiltExtension();

  const temporaryRoot = await mkdtemp(path.join(tmpdir(), 'ofca-e2e-heartbeat-'));
  const browserProfile = path.join(temporaryRoot, 'chromium-profile');
  const canonicalDatabasePath = path.join(temporaryRoot, 'canonical.sqlite3');
  const authDatabasePath = path.join(temporaryRoot, 'auth.sqlite3');
  const projectionDatabasePath = path.join(temporaryRoot, 'projections.sqlite3');

  let brain = null;
  let context = null;
  let worker = null;
  try {
    context = await launchExtensionBrowser(browserProfile);
    worker = await extensionWorker(context);
    const actualExtensionId = extensionId(worker);
    brain = new BrainProcess({
      authDatabasePath,
      canonicalDatabasePath,
      projectionDatabasePath,
      extensionId: actualExtensionId,
      environmentOverrides: { E2E_HOLD_PROGRESS: '1' },
    });
    await brain.start();

    const pageErrors = [];
    const setup = await openSetup(context, actualExtensionId, pageErrors);
    await connectFullAnalytics(context, setup, worker);
    await expect.poll(async () => (await extensionState(worker)).capturePhase, {
      message: 'Granting both origins did not move capture into the identity phase.',
    }).toBe('identity');
    await setup.close();

    const bindingPage = context.pages()[0] ?? await context.newPage();
    await establishBrowserWebAuthnSession(bindingPage, authDatabasePath, { observeUnlock: true });
    const progress = action => execFileSync(pythonExecutable(), [
      path.join(E2E_ROOT, 'helpers', 'pairing_progress.py'), action, authDatabasePath,
    ], { windowsHide: true, env: { ...process.env, ENVIRONMENT: 'test', AUTH_DATABASE_PATH: authDatabasePath,
      LOCAL_SESSION_BOOTSTRAP_TOKEN: brain.localSessionBootstrapToken, LOCAL_PRINCIPAL_ID: brain.localPrincipalId } });
    progress('seed');
    const observer = await context.newPage();
    let release, blocked = false, lost = 0, drop = false;
    const hold = new Promise(done => { release = done; });
    let admitted = false;
    await observer.routeWebSocket('**/ws/bridge', socket => {
      const server = socket.connectToServer();
      socket.onMessage(raw => {
        const frame = JSON.parse(raw);
        if (!admitted && frame.type === 'bridge.hello') {
          frame.payload.capabilities = frame.payload.capabilities.filter(value => value !== 'companion.checkpoint');
        }
        server.send(JSON.stringify(frame));
      });
    });
    const recovering = await context.newPage();
    let connections = 0, checkpoints = 0, deliveredRevision;
    await recovering.routeWebSocket('**/ws/bridge', socket => {
      connections++;
      const server = socket.connectToServer();
      server.onMessage(raw => {
        const { type, payload } = JSON.parse(raw);
        if (type === 'companion.state') {
          if (drop) { lost++; return; }
          deliveredRevision = payload.revision;
          if (payload.view_revision !== undefined) checkpoints++;
        }
        socket.send(raw);
      });
    });
    const options = page => page.getByRole('button', { name: 'Browser extension options' });
    const pinCount = () => observer.evaluate(async () => {
      const response = await fetch('/api/v1/companion/pins', { cache: 'no-store' });
      if (!response.ok) throw Error('Pin inventory unavailable');
      return (await response.json()).pins.length;
    });
    let vaultReads = 0;
    await observer.route('**/api/v1/settings/creator-vault', route => ++vaultReads === 1 ? route.abort() : route.continue());
    await observer.goto(BRAIN_ORIGIN + '/settings');
    await recovering.goto(BRAIN_ORIGIN + '/settings');
    await expect(recovering.getByRole('button', { name: 'Connection options' })).toBeVisible();
    await expect(observer.getByRole('button', { name: 'Connection options' })).toBeVisible();
    const archive = page => page.getByRole('switch', { name: 'Archive', exact: true });
    await expect(archive(observer)).toBeEnabled({ timeout: 15000 });
    expect(vaultReads).toBeGreaterThan(1);
    await expect(archive(recovering)).toBeEnabled();
    await archive(recovering).click();
    await recovering.getByRole('button', { name: 'Turn on archive', exact: true }).click();
    await expect(archive(observer)).toBeChecked();
    expect(await pinCount()).toBe(0);
    await observer.route('**/api/v1/companion/pins', async route => {
      if (blocked) return route.continue();
      const response = await fetchBridgeRoute(route);
      expect((await response.json()).pins.length).toBe(0);
      blocked = true;
      await hold;
      await route.fulfill({ response });
    });
    // Start the loss after a live checkpoint so it tests repair on the same connection.
    const previousCheckpoint = checkpoints;
    await expect.poll(() => checkpoints, { timeout: 8000, intervals: [50] }).toBeGreaterThan(previousCheckpoint);
    // Drop from comparison so an earlier read cannot observe the confirmed pin.
    const recoveringConnection = connections;
    const revisionBeforeLoss = deliveredRevision;
    let navigations = 0;
    recovering.on('framenavigated', frame => {
      if (frame === recovering.mainFrame()) navigations++;
    });
    drop = true;
    const verifyImmediateUpdate = async () => {
      release();
      await expect(options(observer)).toBeVisible({ timeout: 4000 });
      admitted = true;
      expect(await pinCount()).toBe(1);
    };
    const verifyRepair = async () => {
      await expect(options(recovering)).toBeHidden();
      await expect.poll(() => lost).toBeGreaterThan(0);
      const reads = new Map(), repairs = [];
      recovering.on('request', request => {
        if (new URL(request.url()).pathname === '/api/v1/companion/pins') {
          reads.set(request, deliveredRevision);
        }
      });
      recovering.on('response', response => {
        if (reads.has(response.request()) && response.ok()) repairs.push(reads.get(response.request()));
      });
      drop = false;
      await expect(options(recovering)).toBeVisible({ timeout: 8000 });
      expect(repairs.length).toBeGreaterThan(0);
      const repairedRevision = repairs.at(-1);
      expect(repairedRevision).toBeGreaterThan(revisionBeforeLoss);
      await writeFile(path.join(temporaryRoot, '.release-configuration-echo'), '');
      await expect.poll(() => repairs.some(revision => revision > repairedRevision), { timeout: 8000 }).toBe(true);
      const afterEcho = checkpoints;
      await expect.poll(() => checkpoints, { timeout: 8000, intervals: [50] }).toBeGreaterThan(afterEcho);
      const readRevisions = [...reads.values()];
      expect(readRevisions.every(revision => revision > revisionBeforeLoss)).toBe(true);
      expect(new Set(readRevisions).size).toBe(readRevisions.length);
      expect(connections).toBe(recoveringConnection);
      expect(navigations).toBe(0);
    };
    await pairCompanionForCapture(context, {
      beforeConfirm: async () => {
        await expect.poll(() => blocked).toBe(true);
        lost = 0;
      },
      onAdmitted: () => Promise.all([verifyImmediateUpdate(), verifyRepair()]),
    });
    await recovering.close();
    await expect.poll(async () => (await extensionState(worker)).capturePhase, {
      message: 'Pairing did not reconcile the capture phase to full.',
    }).toBe('full');

    // The external E2E binding helper is intentionally not itself an internal
    // Agent wake event. Opening Options sends a status request. It can
    // exercise chrome.runtime.onMessage and the production wake path
    // without creating capture traffic or a test-only transport hook.
    const wakeOptions = await openOptions(context, actualExtensionId, pageErrors);
    await wakeOptions.close();

    const view = await context.newPage();
    let link, held = false;
    const queued = [];
    await view.routeWebSocket('**/ws/bridge', socket => {
      const server = socket.connectToServer();
      link = socket;
      server.onMessage(frame => {
        readyFrame ??= JSON.parse(frame).payload.startup;
        if (held) queued.push([socket, frame]);
        else socket.send(frame);
      });
    });
    // Keep the controlled delay independent of how long the proxy takes to fetch the response.
    const readiness = await observer.evaluate(async () => {
      const response = await fetch('/api/v1/startup/readiness', { cache: 'no-store' });
      if (!response.ok || !response.headers.get('X-Bridge-Binding')) throw Error('Readiness unavailable');
      return { json: await response.json(), headers: {
        'X-Bridge-Binding': response.headers.get('X-Bridge-Binding'), 'Cache-Control': 'no-store',
      } };
    });
    expect(readiness.json.inbox).toBe('ready');
    let discoveries = 0, readyFrame;
    await view.route('**/api/v1/startup/readiness*', async route => {
      if (route.request().method() !== 'GET' || ++discoveries > 2) return route.continue();
      if (discoveries === 1) return route.fulfill({ status: 503 });
      await sleep(1200);
      await route.fulfill(readiness);
    });
    await view.goto(BRAIN_ORIGIN + '/');
    await expect(view.getByRole('heading', { name: 'Dashboard', level: 1 })).toBeVisible();
    await expect(view.locator('[data-reserved-region="dashboard-overview"] [data-region-content]').first()).toBeVisible();
    await expect.poll(() => readyFrame?.inbox).toBe('ready');
    expect(readyFrame.binding).toBe(await view.evaluate(() => JSON.parse(document.getElementById('fastapi-config').textContent).BRIDGE_BINDING));
    expect(discoveries).toBe(2);
    const freshness = view.locator('[data-reserved-region="freshness-status"]:visible');
    await expect(freshness).toBeVisible();
    await expect(freshness).not.toHaveText(/Reconnecting|Catching up/);
    const settled = await freshness.innerText();
    const band = view.getByText('Connection interrupted', { exact: true });
    for (const [seconds, name] of [[2, 'Inbox'], [4, 'Settings']]) {
      held = true;
      const previous = link;
      await previous.close();
      await view.getByRole('link', { name, exact: true }).click();
      await sleep(2000);
      await expect(band).toBeHidden();
      await expect(view.getByText('Up to date', { exact: true }).first()).toBeHidden();
      if (seconds === 4) {
        await sleep(2000);
        await expect(band).toBeVisible();
        await expect(view.getByRole('status').filter({ hasText: 'Connection interrupted' })).toHaveCount(1);
      }
      await expect.poll(() => queued.filter(([socket]) => socket !== previous && socket === link)
        .map(([, frame]) => JSON.parse(frame).type), { message: 'Reconnect before releasing ' + name }).toContain('agent.state');
      held = false;
      for (const [socket, frame] of queued.splice(0)) if (socket === link) socket.send(frame);
      await expect(freshness).toBeVisible();
      await expect(freshness).toHaveText(settled);
      await expect(band).toBeHidden();
    }
    const binding = () => view.evaluate(() => JSON.parse(document.getElementById('fastapi-config').textContent).BRIDGE_BINDING);
    const workspaces = [view];
    let publicationStreams = 0;
    const countStreams = request => {
      if (new URL(request.url()).pathname === '/api/v1/insights/events') publicationStreams++;
    };
    context.on('request', countStreams);
    try {
      for (let n = 1; n < 6; n++) {
        const tab = await context.newPage();
        workspaces.push(tab);
        await tab.goto(BRAIN_ORIGIN + '/');
        await expect(tab.getByRole('heading', { name: 'Dashboard', level: 1 })).toBeVisible();
      }
      expect(publicationStreams).toBe(0);
      const watch = tab => tab.evaluate(async () => {
        const request = new AbortController();
        const response = await fetch('/api/v1/webauthn/session-state/events', {
          headers: { Accept: 'text/event-stream' }, signal: request.signal, cache: 'no-store',
        });
        if (response.ok) {
          window.stopAccessWatch = () => request.abort();
          await response.body.getReader().read();
        }
        return response.status;
      });
      for (const tab of workspaces.slice(1, 4)) expect(await watch(tab)).toBe(200);
      expect(await watch(workspaces[4])).toBe(429);
      expect(await workspaces[5].evaluate(async () =>
        (await fetch('/api/v1/webauthn/session-state', { cache: 'no-store' })).ok)).toBe(true);
      await workspaces[1].evaluate(() => window.stopAccessWatch());
      await expect.poll(() => watch(workspaces[4])).toBe(200);
      expect(publicationStreams).toBe(0);
    } finally {
      context.off('request', countStreams);
      await Promise.all(workspaces.slice(1).map(tab => tab.close()));
    }
    const original = await binding();
    expect(original).toBeTruthy();
    await view.evaluate(() => {
      window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
      window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
    });
    await expect(view.getByRole('heading', { name: 'Settings', level: 1 })).toBeVisible();
    await expect.poll(binding).toBe(original);
    await view.close();
    const first = await waitForConnectedBrain(context);
    progress('check');
    const before = await extensionState(worker);
    await sleep(2_200);

    try {
      let second = null;
      await expect.poll(async () => {
        second = await readBrainSummary(context);
        return second.agentStatus === 'connected'
          && second.connectionToken === first.connectionToken
          && Date.parse(second.lastHeartbeatAt) > Date.parse(first.lastHeartbeatAt);
      }, {
        message: 'Agent heartbeat did not advance on the original connection.',
        timeout: 10_000,
      }).toBe(true);
    } catch (error) {
      let after = null;
      let stateError = null;
      try {
        after = await extensionState(worker);
      } catch (diagnosticError) {
        stateError = diagnosticError instanceof Error ? diagnosticError.message : String(diagnosticError);
      }
      const workerTargets = await extensionWorkerTargetCount(context).catch(() => -1);
      throw new Error(
        `${error instanceof Error ? error.message : String(error)}\n`
        + `Bridge origin: ${BRAIN_ORIGIN}\n`
        + `Initial Brain: ${JSON.stringify(first)}\n`
        + `Extension before wait: ${JSON.stringify(before)}\n`
        + (stateError === null
          ? `Extension after failure: ${JSON.stringify(after)}\n`
          : `Extension after failure unavailable: ${stateError}\n`)
        + `Extension worker target count: ${workerTargets}\n`
        + `Brain output: ${brain.recentOutput()}`,
        { cause: error },
      );
    }
    const revoker = await context.newPage();
    await revoker.goto(BRAIN_ORIGIN + '/settings');
    await options(revoker).click();
    await revoker.getByRole('menuitem', { name: 'Disconnect browser extension' }).click();
    const revoked = revoker.waitForResponse(response => response.request().method() === 'POST'
      && new URL(response.url()).pathname.endsWith('/revoke'));
    await revoker.getByRole('dialog').getByRole('button', { name: 'Disconnect', exact: true }).click();
    expect((await revoked).ok()).toBe(true);
    await expect(options(observer)).toBeHidden({ timeout: 4000 });
    expect(await pinCount()).toBe(0);
    const observerBinding = () => observer.evaluate(() => JSON.parse(document.getElementById('fastapi-config').textContent).BRIDGE_BINDING);
    const beforeRestart = await observerBinding();
    expect(beforeRestart).toBeTruthy();
    await brain.stop();
    progress('drain');
    await brain.start();
    await expect.poll(async () => {
      const current = await observerBinding().catch(() => null);
      return Boolean(current && current !== beforeRestart);
    }, { timeout: 20000 }).toBe(true);
    await expect(observer.getByRole('button', { name: 'Connection options' })).toBeVisible();
  } finally {
    await context?.close().catch(() => undefined);
    await brain?.stop().catch(() => undefined);
    await rm(temporaryRoot, { recursive: true, force: true });
  }
});
