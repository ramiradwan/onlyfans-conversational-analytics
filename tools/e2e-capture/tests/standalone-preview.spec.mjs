import { DESKTOP_LINK_STORAGE_KEY, ONLYFANS_ORIGIN_PATTERN } from '../../../extension/contracts/browser.mts';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import net from 'node:net';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test } from '@playwright/test';

import { LEGAL_ACTIVATION_FLOW_STORAGE_KEY } from '../../../extension/runtime/legal-activation-controller.mts';
import {
  PROVISIONING_IDENTITY_STORAGE_KEY,
  PROVISIONING_IDENTITY_STORAGE_SCHEMA,
} from '../../../extension/transport/provisioning-identity.mts';
import { SyntheticPlatform, SYNTHETIC } from '../fixtures/synthetic-platform.mjs';
import {
  LOCAL_SERVICE_ORIGIN,
  LOCAL_SERVICE_ORIGIN_PATTERN,
  completePreModeLegalActions,
  configureSyntheticLegalBindings,
  enablePreviewAnalytics,
  openManageExtension,
  openOptions,
  openSetup,
  openSetupFromOptions,
} from '../lib/consent-ui.mjs';
import {
  extensionId,
  extensionState,
  extensionWorker,
  launchExtensionBrowser,
  observeProductTabReloads,
} from '../lib/extension-browser.mjs';
import { EXTENSION_DIST, assertBuiltExtension } from '../lib/paths.mjs';

const IDENTITY_PATH = '/api2/v2/users/me';
const CHATS_PATH = '/api2/v2/chats';
const MESSAGES_PATH = `/api2/v2/chats/${SYNTHETIC.chatId}/messages`;
const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/u;

function localServiceAcceptsConnections() {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: '127.0.0.1', port: 17871 });
    let settled = false;
    const finish = (result) => {
      if (settled) return;
      settled = true;
      socket.destroy();
      resolve(result);
    };
    socket.once('connect', () => finish(true));
    socket.once('error', () => finish(false));
    socket.setTimeout(500, () => finish(false));
  });
}

function observeLocalServiceRequests(context) {
  const requests = [];
  const listener = (request) => {
    if (request.url().startsWith(`${LOCAL_SERVICE_ORIGIN}/`)) {
      requests.push({ method: request.method(), url: request.url() });
    }
  };
  context.on('request', listener);
  return {
    requests,
    stop() { context.off('request', listener); },
  };
}

async function blockLocalService(context) {
  await context.route(`${LOCAL_SERVICE_ORIGIN}/**`, (route) => route.abort('blockedbyclient'));
}

async function allowExtensionResources(context, targetExtensionId) {
  await context.route(
    `chrome-extension://${targetExtensionId}/**`,
    (route) => route.continue(),
  );
}

async function extensionSnapshot(worker) {
  return worker.evaluate(async () => {
    const [state, permissions, scripts, local, session, databases] = await Promise.all([
      globalThis.__OFCA_AGENT_DIAGNOSTIC_SNAPSHOT__(),
      chrome.permissions.getAll(),
      chrome.scripting.getRegisteredContentScripts(),
      chrome.storage.local.get(null),
      chrome.storage.session.get(null),
      indexedDB.databases(),
    ]);
    return {
      state,
      permissions,
      scriptIds: scripts.map((entry) => entry.id).sort(),
      local,
      session,
      databaseNames: databases
        .map((entry) => entry.name)
        .filter((name) => typeof name === 'string')
        .sort(),
    };
  });
}

async function createClosedExtensionDatabases(worker, names) {
  await worker.evaluate(async (databaseNames) => {
    for (const databaseName of databaseNames) {
      await new Promise((resolve, reject) => {
        const request = indexedDB.open(databaseName, 1);
        request.onupgradeneeded = () => {
          request.result.createObjectStore('synthetic');
        };
        request.onsuccess = () => {
          request.result.close();
          resolve();
        };
        request.onerror = () => reject(request.error ?? new Error('Synthetic database failed'));
      });
    }
  }, names);
}

function expectNoOptionalAccess(snapshot) {
  expect(snapshot.permissions.origins ?? []).not.toContain(ONLYFANS_ORIGIN_PATTERN);
  expect(snapshot.permissions.origins ?? []).not.toContain(LOCAL_SERVICE_ORIGIN_PATTERN);
  expect(snapshot.permissions.permissions ?? []).not.toContain('webRequest');
}

function expectEmptyProvisioningIdentitySession(snapshot) {
  // A browser-session helper ownership nonce is not an identity or an
  // analytics grant. Preserve the exact empty authority assertion.
  const { onboarding_observer_session_v2: helperSession, ...authoritySession } = snapshot.session;
  expect(helperSession).toMatch(UUID_V4);
  expect(authoritySession).toEqual({
    [DESKTOP_LINK_STORAGE_KEY]: 0,
    [PROVISIONING_IDENTITY_STORAGE_KEY]: {
      schema: PROVISIONING_IDENTITY_STORAGE_SCHEMA,
      contexts: [],
    },
  });
}

function expectFreshLegalActivationFlow(snapshot, previousTransactionId) {
  expect(Object.keys(snapshot.local)).toEqual([LEGAL_ACTIVATION_FLOW_STORAGE_KEY]);
  const flow = snapshot.local[LEGAL_ACTIVATION_FLOW_STORAGE_KEY];
  expect(flow.schema).toBe('ofca-legal-activation-flow/v1');
  expect(typeof flow.binding_scope).toBe('string');
  expect(flow.binding_scope.length).toBeGreaterThan(0);
  expect(flow.terms_reacceptance_required).toBe(false);
  expect(flow.transaction_id).toMatch(UUID_V4);
  expect(flow.transaction_id).not.toBe(previousTransactionId);
  expect(flow.terms_event_id).toBeNull();
  expect(flow.risk_event_id).toBeNull();
  expect(flow.stage).toBe('pre_mode');
  expect(flow.pending_mode).toBeNull();
  expect(flow.pending_event_type).toBeNull();
  expect(flow.completed_mode).toBeNull();
  expect(flow.completed_event_id).toBeNull();
}


test('standalone preview survives pause, deletion, and restart without a local service', async () => {
  test.slow();
  assertBuiltExtension();
  expect(await localServiceAcceptsConnections()).toBe(false);

  const buildMeta = JSON.parse(await readFile(path.join(EXTENSION_DIST, 'build-meta.json'), 'utf8'));
  const temporaryRoot = await mkdtemp(path.join(tmpdir(), 'ofca-standalone-preview-'));
  const browserProfile = path.join(temporaryRoot, 'browser-profile');
  const pageErrors = [];
  let context = null;
  let localServiceTraffic = null;
  let deletedLegalTransactionId = null;
  let freshLegalTransactionId = null;

  try {
    context = await launchExtensionBrowser(browserProfile);
    localServiceTraffic = observeLocalServiceRequests(context);
    const platform = new SyntheticPlatform({ activityDay: new Date(Date.now() - 86_400_000).toISOString().slice(0, 10) });
    await platform.install(context);
    await blockLocalService(context);

    let worker = await extensionWorker(context);
    let productReloads = await observeProductTabReloads(worker);
    const targetExtensionId = extensionId(worker);
    expect(targetExtensionId).toBe(buildMeta.extension_id);
    await allowExtensionResources(context, targetExtensionId);

    const initialOptions = await openOptions(context, targetExtensionId, pageErrors);
    let setup;
    let platformPage = await context.newPage();
    platformPage.on('pageerror', (error) => pageErrors.push(error.message));
    await platformPage.goto('https://onlyfans.com/', { waitUntil: 'domcontentloaded' });
    expect(await context.cookies('https://onlyfans.com/')).toEqual([]);

    await test.step('a clean profile starts off with no optional access or capture scripts', async () => {
      await expect(initialOptions.locator('#mode-label')).toHaveText('Analytics off');
      await expect(initialOptions.locator('#open-setup')).toHaveText('Setup');
      const snapshot = await extensionSnapshot(worker);
      expect(snapshot.state.consentMode).toBe('off');
      expect(snapshot.state.preview.message_observations).toBe(0);
      expect(snapshot.state.preview.chat_observations).toBe(0);
      expect(snapshot.state.capturePhase).toBe('off');
      expect(snapshot.state.runtimeReady).toBe(false);
      expect(snapshot.scriptIds).toEqual([]);
      expectFreshLegalActivationFlow(snapshot, null);
      expectEmptyProvisioningIdentitySession(snapshot);
      expect(snapshot.databaseNames).toEqual([]);
      expectNoOptionalAccess(snapshot);
    });

    await test.step('the Legal activation flow grants only site access and enables preview capture', async () => {
      const documentToken = await platformPage.evaluate(() => globalThis.fixtureDocumentToken);
      setup = await openSetupFromOptions(initialOptions);
      setup.on('pageerror', error => pageErrors.push(error.message));
      await initialOptions.close();
      await configureSyntheticLegalBindings(worker, setup);
      await completePreModeLegalActions(setup);
      await enablePreviewAnalytics(context, setup, worker);
      await expect(setup.locator('#journey-title')).toHaveText('Preview');
      await expect(setup.locator('#pause')).toBeVisible();
      await expect.poll(async () => (await extensionState(worker)).capturePhase).toBe('preview');
      const snapshot = await extensionSnapshot(worker);
      expect(snapshot.permissions.origins ?? []).toContain(ONLYFANS_ORIGIN_PATTERN);
      expect(snapshot.permissions.origins ?? []).not.toContain(LOCAL_SERVICE_ORIGIN_PATTERN);
      expect(snapshot.permissions.permissions ?? []).not.toContain('webRequest');
      expect(snapshot.scriptIds).toEqual(['ofca-preview-isolated', 'ofca-preview-main']);
      expect(snapshot.state.runtimeReady).toBe(false);
      const reload = setup.getByRole('button', { name: 'Reload OnlyFans tabs', exact: true });
      await expect(reload).toBeHidden();
      await expect.poll(() => platformPage.evaluate(
        () => globalThis.__OFCA_PAGE_HOOK_CONTROLLER__?.mode ?? null,
      )).toBe('preview');
      expect(await platformPage.evaluate(() => globalThis.fixtureDocumentToken)).toBe(documentToken);
      expect(await productReloads()).toEqual([]);
    });

    await test.step('read responses count unique activity by its source date', async () => {
      await platformPage.evaluate(async (paths) => {
        for (const pathValue of paths) await globalThis.fixtureRead(pathValue);
      }, [IDENTITY_PATH, CHATS_PATH, MESSAGES_PATH]);

      await expect.poll(async () => (await extensionState(worker)).preview.message_observations)
        .toBe(3);
      await expect.poll(async () => (await extensionState(worker)).preview.chat_observations)
        .toBe(1);
      await setup.reload({ waitUntil: 'domcontentloaded' });
      await expect(setup.locator('#journey-title')).toHaveText('Last 7 days');
      await expect(setup.locator('#messages-count')).toHaveText('3');
      await expect(setup.locator('#preview-chart')).toBeVisible();
      const days = setup.locator('#preview-days li');
      await expect(days).toHaveCount(7);
      await expect(days.last().locator('b')).toHaveText('0');
      await expect(days.filter({ has: setup.locator(`time[datetime="${platform.activityDay}"]`) }).locator('b')).toHaveText('3');
      await expect(setup.locator('#chats-count')).toHaveText('1');
      await expect(setup.locator('#inbound-count')).toHaveText('2');
      await expect(setup.locator('#outbound-count')).toHaveText('1');

      const snapshot = await extensionSnapshot(worker);
      expect(snapshot.state.preview.retention_days).toBe(7);
      expect(snapshot.state.preview.days).toHaveLength(1);
      const stored = JSON.stringify(snapshot.local);
      for (const forbiddenValue of [
        ...SYNTHETIC.historyTexts,
        ...SYNTHETIC.historyMessageIds,
        SYNTHETIC.creatorId,
        SYNTHETIC.chatId,
      ]) expect(stored).not.toContain(forbiddenValue);
      expect(snapshot.state.runtimeReady).toBe(false);
    });

    await test.step('rereading and reloading existing activity does not inflate Preview', async () => {
      const before = (await extensionState(worker)).preview;
      for (let iteration = 0; iteration < 2; iteration += 1) {
        await platformPage.reload();
        await platformPage.evaluate(async (paths) => {
          for (const pathValue of paths) await globalThis.fixtureRead(pathValue);
        }, [IDENTITY_PATH, CHATS_PATH, MESSAGES_PATH, CHATS_PATH, MESSAGES_PATH]);
        await expect.poll(async () => (await extensionState(worker)).preview).toEqual(before);
      }
    });

    await test.step('a browser restart preserves tokens and does not recount the same source activity', async () => {
      const before = (await extensionState(worker)).preview;
      localServiceTraffic.stop();
      expect(localServiceTraffic.requests).toEqual([]);
      expect(await productReloads()).toEqual([]);
      // Disconnect the workspace port before shutting down the persistent profile.
      await setup.close();
      await context.close();
      context = await launchExtensionBrowser(browserProfile);
      localServiceTraffic = observeLocalServiceRequests(context);
      await platform.install(context);
      await blockLocalService(context);
      worker = await extensionWorker(context);
      productReloads = await observeProductTabReloads(worker);
      await allowExtensionResources(context, targetExtensionId);
      setup = await openSetup(context, targetExtensionId, pageErrors);
      await expect(setup.locator('#preview-summary')).toBeVisible();
      await expect(setup.locator('#pause')).toBeVisible();
      expect((await extensionState(worker)).capturePhase).toBe('preview');
      expect((await extensionState(worker)).preview).toEqual(before);
      platformPage = await context.newPage();
      await platformPage.goto('https://onlyfans.com/');
      await platformPage.evaluate(async (paths) => {
        for (const pathValue of paths) await globalThis.fixtureRead(pathValue);
      }, [IDENTITY_PATH, CHATS_PATH, MESSAGES_PATH]);
      await expect.poll(async () => (await extensionState(worker)).preview).toEqual(before);
    });

    let pausedMetrics = null;
    await test.step('pause stops forwarding in the same document and subsequent reads do not increase metrics', async () => {
      const documentToken = await platformPage.evaluate(() => globalThis.fixtureDocumentToken);
      await setup.bringToFront();
      await setup.locator('#journey-card').getByRole('button', { name: 'Pause', exact: true }).click();
      await expect(setup.locator('#journey-badge')).toHaveText('Paused');
      await expect.poll(async () => (await extensionState(worker)).capturePhase).toBe('paused');
      const paused = await extensionSnapshot(worker);
      pausedMetrics = paused.state.preview;
      expect(paused.scriptIds).toEqual(['ofca-preview-isolated', 'ofca-preview-main']);
      await expect.poll(() => platformPage.evaluate(
        () => globalThis.__OFCA_PAGE_HOOK_CONTROLLER__?.mode ?? null,
      )).toBe('preview');
      expect(await platformPage.evaluate(() => globalThis.fixtureDocumentToken)).toBe(documentToken);

      await platformPage.evaluate(async (paths) => {
        for (const pathValue of paths) await globalThis.fixtureRead(pathValue);
      }, [CHATS_PATH, MESSAGES_PATH]);
      await new Promise((resolve) => setTimeout(resolve, 500));
      expect((await extensionSnapshot(worker)).state.preview).toEqual(pausedMetrics);
    });

    await test.step('Setup resumes and pauses through the real consent controller and Options has no second Pause', async () => {
      await setup.locator('#journey-card').getByRole('button', { name: 'Resume', exact: true }).click();
      await expect.poll(async () => (await extensionState(worker)).capturePhase).toBe('preview');
      await expect.poll(async () => (await extensionSnapshot(worker)).scriptIds)
        .toEqual(['ofca-preview-isolated', 'ofca-preview-main']);
      const options = await openManageExtension(setup);
      await expect(options.locator('#pause')).toHaveCount(0);
      await options.close();
      await setup.bringToFront();
      await setup.locator('#journey-card').getByRole('button', { name: 'Pause', exact: true }).click();
      await expect(setup.locator('#journey-badge')).toHaveText('Paused');
      await expect.poll(async () => (await extensionState(worker)).capturePhase).toBe('paused');
      expect((await extensionSnapshot(worker)).scriptIds).toEqual(['ofca-preview-isolated', 'ofca-preview-main']);
    });

    await test.step('delete all clears storage, every IndexedDB database, and optional access', async () => {
      await createClosedExtensionDatabases(worker, ['standalone-e2e-a', 'standalone-e2e-b']);
      await worker.evaluate(async () => {
        await chrome.storage.local.set({ standalone_e2e_local: true });
        await chrome.storage.session.set({ standalone_e2e_session: true });
      });
      const beforeDelete = await extensionSnapshot(worker);
      expect(beforeDelete.local).not.toHaveProperty('ofca_preview_metrics_v2');
      expect(beforeDelete.databaseNames).toEqual([
        'ofca-preview',
        'ofca_legal_evidence_v1',
        'standalone-e2e-a',
        'standalone-e2e-b',
      ]);
      const previousFlow = beforeDelete.local[LEGAL_ACTIVATION_FLOW_STORAGE_KEY];
      expect(typeof previousFlow?.terms_event_id).toBe('string');
      expect(typeof previousFlow?.risk_event_id).toBe('string');
      expect(typeof previousFlow?.completed_event_id).toBe('string');
      deletedLegalTransactionId = previousFlow.transaction_id;

      const options = await openManageExtension(setup);
      await options.locator('#delete-local-data').click();
      await options.getByRole('dialog').getByRole('button', { name: 'Delete extension data', exact: true }).click();
      await expect(options.locator('#feedback')).toHaveText('Extension data deleted.');
      await expect(options.locator('#mode-label')).toHaveText('Analytics off');
      const deleted = await extensionSnapshot(worker);
      expect(deleted.state.consentMode).toBe('off');
      expect(deleted.state.capturePhase).toBe('off');
      expect(deleted.state.preview.message_observations).toBe(0);
      expect(deleted.state.preview.chat_observations).toBe(0);
      expect(deleted.scriptIds).toEqual([]);
      expectFreshLegalActivationFlow(deleted, deletedLegalTransactionId);
      freshLegalTransactionId = deleted.local[LEGAL_ACTIVATION_FLOW_STORAGE_KEY].transaction_id;
      expect(deleted.session).toEqual({});
      expect(deleted.databaseNames).toEqual([]);
      expectNoOptionalAccess(deleted);
      await options.close();
      await setup.close();
    });

    await test.step('a browser restart remains cleared and off', async () => {
      localServiceTraffic.stop();
      expect(localServiceTraffic.requests).toEqual([]);
      expect(await productReloads()).toEqual([]);
      await context.close();
      context = await launchExtensionBrowser(browserProfile);
      localServiceTraffic = observeLocalServiceRequests(context);
      await blockLocalService(context);
      worker = await extensionWorker(context);
      productReloads = await observeProductTabReloads(worker);
      expect(extensionId(worker)).toBe(targetExtensionId);
      const options = await openOptions(context, targetExtensionId, pageErrors);
      await expect(options.locator('#mode-label')).toHaveText('Analytics off');
      const restarted = await extensionSnapshot(worker);
      expect(restarted.state.consentMode).toBe('off');
      expect(restarted.state.preview.message_observations).toBe(0);
      expect(restarted.state.preview.chat_observations).toBe(0);
      expect(restarted.state.capturePhase).toBe('off');
      expect(restarted.state.runtimeReady).toBe(false);
      expect(restarted.scriptIds).toEqual([]);
      expectFreshLegalActivationFlow(restarted, deletedLegalTransactionId);
      expect(restarted.local[LEGAL_ACTIVATION_FLOW_STORAGE_KEY].transaction_id)
        .toBe(freshLegalTransactionId);
      expectEmptyProvisioningIdentitySession(restarted);
      expect(restarted.databaseNames).toEqual([]);
      expectNoOptionalAccess(restarted);
      await options.close();
    });

    expect(await localServiceAcceptsConnections()).toBe(false);
    expect(localServiceTraffic.requests).toEqual([]);
    expect(await context.cookies('https://onlyfans.com/')).toEqual([]);
    expect(await productReloads()).toEqual([]);
    expect(pageErrors).toEqual([]);
    platform.assertFailClosed();
  } finally {
    localServiceTraffic?.stop();
    await context?.close().catch(() => undefined);
    await rm(temporaryRoot, { recursive: true, force: true });
  }
});
