import { execFile } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { promisify } from 'node:util';
import { randomBytes, randomUUID } from 'node:crypto';

import { expect } from '@playwright/test';
import { runNativePermissionInteraction } from './native-permission-diagnostics.mjs';
import { isTask, UUID } from '../../../shared/browser-tasks/wire.mts';

const execFileAsync = promisify(execFile);
const syntheticLegalBindings = JSON.parse(await readFile(
  new URL('../../../extension/tests/fixtures/legal-instrument-bindings.synthetic.json', import.meta.url),
  'utf8',
));

export const ONLYFANS_ORIGIN_PATTERN = 'https://onlyfans.com/*';
export const LOCAL_SERVICE_ORIGIN = 'http://bridge.localhost:17871';
export const LOCAL_SERVICE_ORIGIN_PATTERN = `${LOCAL_SERVICE_ORIGIN}/*`;

// A click can focus an existing tab or create one. Match the destination
// in both cases so an unrelated page event cannot satisfy this wait.
async function openExtensionTab(source, button, destination) {
  const base = new URL(destination, source.url()).href;
  const context = source.context();
  await source.bringToFront();
  await source.locator(button).click();
  let tab;
  await expect.poll(() => {
    tab = context.pages().find(page => page.url() === base || page.url().startsWith(base + '#'));
    return Boolean(tab);
  }, { message: 'Waiting for ' + destination + ' after clicking ' + button }).toBe(true);
  await tab.bringToFront();
  return tab;
}

export async function openSetupFromOptions(options) {
  const setup = await openExtensionTab(options, '#open-setup', 'setup.html');
  await expect(setup).toHaveURL(/\/setup\.html#journey=[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/u);
  await expect(setup.locator('main')).toHaveAttribute('data-ready', 'true');
  return setup;
}

export async function openOptions(context, extensionId, pageErrors) {
  const page = await context.newPage();
  page.on('pageerror', error => pageErrors.push(error.message));
  await page.goto(`chrome-extension://${extensionId}/options.html`, { waitUntil: 'domcontentloaded' });
  await expect(page.locator('main')).toHaveAttribute('data-ready', 'true');
  return page;
}

// Use the packaged Options action so the worker registers the workspace.
export async function openSetup(context, extensionId, pageErrors) {
  const options = await openOptions(context, extensionId, pageErrors);
  try {
    const setup = await openSetupFromOptions(options);
    setup.on('pageerror', error => pageErrors.push(error.message));
    return setup;
  } finally { await options.close(); }
}

export async function openManageExtension(setup) {
  const options = await openExtensionTab(setup, '#open-options', 'options.html');
  await expect(options.locator('#data')).toBeVisible();
  return options;
}

export async function browserProcessId(context) {
  const cdp = await context.browser().newBrowserCDPSession();
  try {
    const { processInfo } = await cdp.send('SystemInfo.getProcessInfo');
    const browser = processInfo.find((candidate) => candidate.type === 'browser');
    if (!Number.isSafeInteger(browser?.id) || browser.id <= 0) {
      throw new Error('Chrome browser process ID is unavailable');
    }
    return browser.id;
  } finally {
    await cdp.detach();
  }
}

export async function acceptNativeHostPermissionPrompt(context, { readPermission, requestKind } = {}) {
  if (process.platform !== 'win32') {
    throw new Error('Native optional-permission automation is not configured for this platform');
  }
  const targetProcessId = await browserProcessId(context);
  const script = String.raw`
$diagnostic = [ordered]@{schema='native-permission-diagnostic/v1';stage='started';window_found=$false;prompt_found=$false;invoke_attempted=$false;allow_invoked=$false;prompt_dismissed=$false}
function Write-NativePermissionStage([string]$Stage) {
  $diagnostic.stage = $Stage
  [Console]::Out.WriteLine(($diagnostic | ConvertTo-Json -Compress))
  [Console]::Out.Flush()
}
Write-NativePermissionStage 'started'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$deadline = (Get-Date).AddSeconds(10)
$targetProcessId = ${targetProcessId}
do {
  # Scope UIAutomation to the browser we launched. Searching every descendant
  # of the desktop can block on unrelated applications before reaching Chrome.
  $windowHandle = (Get-Process -Id $targetProcessId).MainWindowHandle
  if ($windowHandle -eq [IntPtr]::Zero) { Start-Sleep -Milliseconds 100; continue }
  if (-not $diagnostic.window_found) { $diagnostic.window_found = $true; Write-NativePermissionStage 'window_found' }
  $root = [System.Windows.Automation.AutomationElement]::FromHandle($windowHandle)
  $promptNameCondition = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::NameProperty,
    '"Conversation Analytics" has requested additional permissions.'
  )
  $promptProcessCondition = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ProcessIdProperty,
    $targetProcessId
  )
  $promptCondition = New-Object System.Windows.Automation.AndCondition(
    $promptNameCondition,
    $promptProcessCondition
  )
  $prompt = $root.FindFirst(
    [System.Windows.Automation.TreeScope]::Descendants,
    $promptCondition
  )
  if ($null -ne $prompt) {
    if (-not $diagnostic.prompt_found) { $diagnostic.prompt_found = $true; Write-NativePermissionStage 'prompt_found' }
    $nameCondition = New-Object System.Windows.Automation.PropertyCondition(
      [System.Windows.Automation.AutomationElement]::NameProperty,
      'Allow'
    )
    $typeCondition = New-Object System.Windows.Automation.PropertyCondition(
      [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
      [System.Windows.Automation.ControlType]::Button
    )
    $buttonCondition = New-Object System.Windows.Automation.AndCondition(
      $nameCondition,
      $typeCondition
    )
    $button = $prompt.FindFirst(
      [System.Windows.Automation.TreeScope]::Descendants,
      $buttonCondition
    )
    if ($null -ne $button -and $button.Current.IsEnabled) {
      try {
        if (-not $diagnostic.invoke_attempted) { $diagnostic.invoke_attempted = $true; Write-NativePermissionStage 'invoke_attempted' }
        $invoke = $button.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
        $invoke.Invoke()
        if (-not $diagnostic.allow_invoked) { $diagnostic.allow_invoked = $true; Write-NativePermissionStage 'allow_returned' }
      } catch {
        Start-Sleep -Milliseconds 100
        continue
      }
      $dismissDeadline = (Get-Date).AddSeconds(5)
      do {
        Start-Sleep -Milliseconds 100
        $remaining = $root.FindFirst(
          [System.Windows.Automation.TreeScope]::Descendants,
          $promptCondition
        )
        if ($null -eq $remaining) { $diagnostic.prompt_dismissed = $true; Write-NativePermissionStage 'prompt_dismissed'; exit 0 }
      } while ((Get-Date) -lt $dismissDeadline)
      throw 'Chrome optional host permission prompt did not close after Allow'
    }
  }
  Start-Sleep -Milliseconds 100
} while ((Get-Date) -lt $deadline)
throw 'Chrome optional host permission prompt was not found'
`;
  await runNativePermissionInteraction({
    requestKind, readPermission, startupAllowanceMs: 15_000,
    run: (signal) => execFileAsync('powershell.exe', [
      '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', script,
    ], { signal, windowsHide: true, maxBuffer: 16 * 1024 }),
  });
}

export async function configureSyntheticLegalBindings(worker, setup) {
  await worker.evaluate((bindings) => {
    globalThis.__OFCA_TEST_LEGAL_RELEASE_BINDINGS__ = bindings;
  }, syntheticLegalBindings);
  await setup.reload({ waitUntil: 'domcontentloaded' });
  await expect(setup.locator('#legal-unavailable')).toBeHidden();
}

async function reviewEvidence(setup) {
  return setup.evaluate(async () => {
    const snapshot = await chrome.runtime.sendMessage({ type: 'ofca.ui.snapshot' });
    if (!snapshot?.ok) throw Error('Review unavailable');
    const { transaction_id, terms_event_id, risk_event_id, completed_event_id, mode_review_transaction_id } = snapshot.result.legal.flow;
    // Export opens the evidence database. Let the first gesture create it.
    const audit = terms_event_id || risk_event_id
      ? await chrome.runtime.sendMessage({ type: 'ofca.legal-activation.audit-export' }) : null;
    if (audit && !audit.ok) throw Error('Review evidence unavailable');
    return { transaction_id, terms_event_id, risk_event_id, completed_event_id, mode_review_transaction_id,
      stage: snapshot.result.legal.flow.stage, mode: snapshot.result.status.consent.mode,
      authorization: snapshot.result.status.consent.authorization_event_id,
      events: audit?.result.map(({ event_id, transaction_id, legal_meaning, occurred_at }) =>
        ({ event_id, transaction_id, legal_meaning, occurred_at })) };
  });
}

async function recordChoice(setup, choice, before) {
  const field = `${choice}_event_id`;
  const meaning = choice === 'terms' ? 'terms' : 'risk_disclosure';
  const start = await setup.evaluate(() => Date.now());
  await setup.locator(choice === 'terms' ? '#terms-accepted' : '#risk-acknowledged').check();
  await expect(setup.locator(`#${choice}-recorded`)).toHaveText('Recorded');
  const saved = await reviewEvidence(setup);
  expect(saved.transaction_id).toBe(before.transaction_id);
  expect(saved[field]).toMatch(UUID);
  expect(saved.events).toHaveLength((before.events?.length ?? 0) + 1);
  if (before.events) expect(saved.events).toEqual(expect.arrayContaining(before.events));
  const event = saved.events.find(record => record.event_id === saved[field]);
  expect(event).toMatchObject({ transaction_id: before.transaction_id, legal_meaning: meaning });
  expect(Date.parse(event.occurred_at)).toBeGreaterThanOrEqual(start);
  expect(Date.parse(event.occurred_at)).toBeLessThanOrEqual(await setup.evaluate(() => Date.now()));
  return saved;
}

export async function completePreModeLegalActions(setup, mode = 'preview', proofSteps) {
  await expect(setup.locator('#start-choice')).toBeVisible();
  const start = setup.locator(mode === 'full' ? '#start-full' : '#start-preview');
  proofSteps?.push(await start.innerText());
  await start.click();
  if (mode === 'full') {
    await expect(setup.locator('#desktop-entry')).toBeVisible();
    await admitSyntheticBrowserAccess(setup);
  }
  await expect(setup.locator('#pre-mode')).toBeVisible();
  if (mode === 'full') await assertFullProminentDisclosure(setup, { initial: true });
  else {
    const preview = setup.locator('#preview-disclosure');
    await expect(preview).toContainText('without saving names or message text');
    await expect(preview).toContainText('briefly read messages in the background');
    await expect(preview).toContainText('restrict your account or withhold earnings');
    await checkDetails(setup, 'preview');
  }
  const initial = await reviewEvidence(setup);
  expect(initial.transaction_id).toMatch(UUID);
  expect(initial).toMatchObject({ stage: 'pre_mode', mode: 'off', terms_event_id: null, risk_event_id: null,
    completed_event_id: null, authorization: null });
  const terms = await recordChoice(setup, 'terms', initial);
  proofSteps?.push('Terms acceptance');
  await expect(setup.locator('#risk-acknowledged')).toBeEnabled();
  const risk = await recordChoice(setup, 'risk', terms);
  proofSteps?.push('Risk acknowledgment');
  expect(risk.terms_event_id).toBe(terms.terms_event_id);
  expect(risk.risk_event_id).not.toBe(terms.terms_event_id);
  await expect(setup.locator(`#enable-${mode}`)).toBeEnabled();
  await expect(setup.locator('#terms-recorded')).toHaveText('Recorded');
  await expect(setup.locator('#risk-recorded')).toHaveText('Recorded');
  expect(await reviewEvidence(setup)).toEqual({ ...risk, stage: 'mode_selection', mode: 'off', authorization: null });
  proofSteps?.push('Extension automatically validated both choices');
  return setup;
}

/** Extension-consent precondition only, not proof of native/task admission.
 * The installed and desktop-owner suites qualify that separate boundary. The
 * real workspace, disclosure, user gestures and audit transactions remain in use.
 */
export async function admitSyntheticBrowserAccess(setup) {
  const record = await setup.evaluate(async () => {
    const result = await chrome.runtime.sendMessage({ type: 'ofca.workspace.v1', action: 'snapshot' });
    if (result?.ok !== true) throw Error('fixture_workspace_unavailable');
    return result.result.record;
  });
  const task = { task_id: randomUUID(), journey_id: record.journey_id, operation_id: randomUUID(),
    purpose: 'browser.access', scope_digest: randomBytes(32).toString('hex'), source_revision: 0,
    admission_generation: randomUUID(), state: 'accepted', expires_at: Date.now() / 1000 + 300 };
  if (!isTask(task)) throw Error('fixture_browser_task_invalid');
  await setup.evaluate(entry => chrome.storage.session.set({ browser_task_entry_v1: entry }),
    { task, draft_scope: record.draft_scope });
}

/** What the page says next depends on what the OnlyFans pages have answered by then. */
async function expectAgreementFinished(setup) {
  await expect(setup.locator('#mode-choice')).toBeHidden();
  await expect(setup.locator('#journey-card, #desktop-entry').filter({ visible: true })).toHaveCount(1);
}

async function finishSyntheticBrowserAccess(setup) {
  const dismissed = await setup.evaluate(async () => {
    const result = await chrome.runtime.sendMessage({ type: 'ofca.workspace.v1', action: 'dismiss_browser_task' });
    return result?.ok === true && result.result?.dismissed === true;
  });
  expect(dismissed).toBe(true);
}

async function hasOrigins(worker, origins) {
  return worker.evaluate(async (patterns) => {
    const results = await Promise.all(
      patterns.map((origin) => chrome.permissions.contains({ origins: [origin] })),
    );
    return results.every(Boolean);
  }, origins);
}

async function acceptPermissionFor(context, setup, worker, buttonName, origins, requestKind = 'full') {
  const alreadyGranted = await hasOrigins(worker, origins);
  await setup.getByRole('button', { name: buttonName }).click();
  if (!alreadyGranted) await acceptNativeHostPermissionPrompt(context, {
    requestKind,
    readPermission: () => hasOrigins(worker, origins),
  });
  for (const origin of origins) {
    await expect.poll(
      () => worker.evaluate(
        (pattern) => chrome.permissions.contains({ origins: [pattern] }),
        origin,
      ),
      { message: `The Setup transition did not grant ${origin}.` },
    ).toBe(true);
  }
}

export async function enablePreviewAnalytics(context, setup, worker) {
  await expect(setup.locator('#enable-preview')).toBeEnabled();
  await acceptPermissionFor(
    context,
    setup,
    worker,
    'Enable Preview',
    [ONLYFANS_ORIGIN_PATTERN],
    'preview',
  );
  await expect(setup.locator('#preview-metrics')).toBeVisible();
  await setup.bringToFront();
}

async function checkDetails(setup, mode) {
  const button = setup.locator('#review-details');
  await expect(button).toBeVisible();
  const summary = setup.locator(`#${mode}-disclosure`);
  await expect.poll(async () => {
    const boxes = await Promise.all([summary, button, setup.locator('#pre-mode'),
      setup.locator(`#enable-${mode}`)].map(locator => locator.boundingBox()));
    return boxes.every((box, i) => box && (!i || boxes[i - 1].y + boxes[i - 1].height <= box.y));
  }, { message: 'Summary and details access must precede both acknowledgments and the mode action' }).toBe(true);
  await button.click();
  const dialog = setup.getByRole('dialog', { name: 'Data, storage and risks' });
  const selected = dialog.locator(`#${mode}-details`);
  await expect(selected).toBeVisible();
  await expect(dialog.locator(mode === 'full' ? '#preview-details' : '#full-details')).toBeHidden();
  if (mode === 'full') {
    await expect(selected).toContainText('sends us your creator account number');
    await expect(selected).toContainText('text expires seven days after the browser first saved it');
    await expect(selected).toContainText('With Archive off, the desktop app keeps messages for up to 90 days.');
    await expect(selected).toContainText('If your account already has a 30-day limit, it still applies.');
    await expect(selected).toContainText('Results expire within 90 days, even with Archive on');
    await expect(selected).toContainText('Desktop records and exports remain');
  } else {
    await expect(selected).toContainText('saves no text, names or original OnlyFans codes');
  }
  await expect(dialog).toContainText('The extension creates codes');
  await expect(dialog).toContainText('the codes, their key');
  await expect(dialog).toContainText('today and the previous six days');
  await expect(dialog).toContainText('may still briefly read open pages');
  await expect(dialog).toContainText('You can’t consent for anyone else');
  await expect(dialog).toContainText('History access is separate');
  for (const id of ['terms', 'risk', 'privacy']) {
    const direct = setup.locator(`#${id}-link`);
    const link = dialog.getByRole('link', { name: await direct.innerText(), exact: true });
    await expect(link).toBeVisible();
    await expect(direct).toHaveAttribute('href', /^https:\/\//);
    await expect(link).toHaveAttribute('href', await direct.getAttribute('href'));
  }
  await dialog.getByRole('button', { name: 'Back' }).click();
  await expect(button).toBeFocused();
}

export async function assertFullProminentDisclosure(setup, { initial = false } = {}) {
  const full = setup.locator('#full-disclosure');
  await expect(full).toBeVisible();
  if (initial) await expect(setup.locator('#activation-title')).toHaveText('Before you enable Full analytics');
  await expect(full).toContainText('direct messages, display names and chat details');
  await expect(full).toContainText('desktop app on this computer');
  await expect(full).toContainText('keeps messages and results for up to 90 days after each message was sent');
  await expect(full).toContainText('Existing 30-day message limits still apply.');
  await expect(full).toContainText('restrict your account, pause payments or withhold earnings');
  await checkDetails(setup, 'full');
  await expect(setup.getByRole('button', { name: 'Enable Full analytics' })).toBeVisible();
}

export async function upgradePreviewToFull(context, setup, worker, proofSteps) {
  const preview = await reviewEvidence(setup);
  expect(preview.completed_event_id).toMatch(UUID);
  expect(preview.authorization).toBe(preview.completed_event_id);
  const review = setup.locator('#journey-primary');
  await expect(review).toHaveText('Set up Full analytics for Windows');
  proofSteps?.push(await review.innerText());
  await review.click();
  await expect(setup.locator('#desktop-entry')).toBeVisible();
  await admitSyntheticBrowserAccess(setup);
  proofSteps?.push('Test fixture supplied an accepted browser access task');
  await assertFullProminentDisclosure(setup);
  proofSteps?.push('Test verified the Full disclosure');
  expect(await reviewEvidence(setup)).toEqual(preview);
  await acceptPermissionFor(context, setup, worker, 'Enable Full analytics', [ONLYFANS_ORIGIN_PATTERN]);
  await expectAgreementFinished(setup);
  const full = await reviewEvidence(setup);
  expect(full.mode_review_transaction_id).toBe(preview.transaction_id);
  expect(full.transaction_id).not.toBe(preview.transaction_id);
  expect(full.authorization).toMatch(UUID);
  expect(full.authorization).toBe(full.completed_event_id);
  expect(full.events).toEqual(expect.arrayContaining(preview.events));
  await finishSyntheticBrowserAccess(setup);
  await setup.bringToFront();
}

export async function connectFullAnalytics(context, setup, worker) {
  await configureSyntheticLegalBindings(worker, setup);
  await completePreModeLegalActions(setup, 'full');
  await acceptPermissionFor(context, setup, worker, 'Enable Full analytics', [ONLYFANS_ORIGIN_PATTERN]);
  await expectAgreementFinished(setup);
  await finishSyntheticBrowserAccess(setup);
  await setup.bringToFront();
}
