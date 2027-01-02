import { test, expect } from '@playwright/test';
import { SURFACE_STATES, renderSurfaceState } from './surface-fixtures.mjs';
import { readFileSync } from 'node:fs';
const calls = (page) => page.evaluate(() => window.__surfaceFixture.calls.filter(call => !(call.type === 'ofca.workspace.v1' && ['snapshot', 'save_draft', 'dismiss_browser_task'].includes(call.action)) && !(call.type === 'ofca.setup-transfer.v1' && call.action === 'context')));

test('replacing an admitted setup fixture clears the previous browser task', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.mode_choice_full);
  await expect(page.locator('#enable-full')).toBeVisible();
  await expect(page.locator('#full-tab-notice')).toBeVisible();
  await page.evaluate(state => window.__surfaceFixture.change(state, true), SURFACE_STATES.start_choice);
  await expect(page.locator('main')).toHaveAttribute('data-task', 'start');
  await expect(page.locator('#start-preview')).toBeVisible();
  await expect(page.locator('#enable-full')).toBeHidden();
  await expect(page.locator('#full-tab-notice')).toBeHidden();
  expect(await reviewActions(page)).toEqual([]);
});

test('the reauthorization fixture returns to review for the paused mode', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.reauthorization);
  await expect(page.locator('main')).toHaveAttribute('data-requirement', 'consent:reauthorization:preview');
  await expect(page.locator('#review-notice')).toBeVisible();
  await expect(page.locator('#enable-preview')).toBeVisible();
  await expect(page.locator('#enable-preview')).toBeDisabled();
});

for (const width of [320, 390, 1440]) {
  test(`Preview keeps Pause and Full setup in place as results arrive at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    const counts = n => ({ message_observations: n, chat_observations: n, inbound_observations: n, outbound_observations: 0 });
    await renderSurfaceState(page, { ...SURFACE_STATES.preview, preview: counts(0) });
    const actions = () => page.locator('#pause, #journey-primary').evaluateAll(nodes => nodes.map(node => {
      const { x, y, width, height } = node.getBoundingClientRect();
      return { x, y, width, height };
    }));
    await expect(page.locator('#open-creator')).toBeVisible();
    await expect(page.locator('main')).toHaveAttribute('data-requirement', 'preview-start');
    const before = await actions();
    for (const n of [1, 99999, Number.MAX_SAFE_INTEGER]) {
      await page.evaluate(preview => window.__surfaceFixture.change({ preview }), counts(n));
      await expect(page.locator('#messages-count')).toHaveText(n === Number.MAX_SAFE_INTEGER ? '10M+' : n.toLocaleString('en-US'));
      await expect(page.locator('main')).toHaveAttribute('data-requirement', 'preview-results');
      await expect(page.locator('#open-creator')).toBeHidden();
      expect(await actions()).toEqual(before);
    }
  });
}

test('Preview keeps its status and Full review action visible in the reserved frames', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.preview);
  await expect(page.locator('#journey-title')).toBeVisible();
  await expect(page.locator('#journey-title')).toHaveText('Last 7 days');
  await expect(page.locator('#journey-badge')).toHaveText('Preview');
  await expect(page.locator('#journey-primary')).toHaveAccessibleName('Set up Full analytics for Windows');
  await expect(page.locator('#journey-primary')).toBeVisible();
  await page.locator('#journey-primary').click();
  await expect(page.locator('#desktop-entry')).toBeVisible();
  const writes = await page.evaluate(() => window.__surfaceFixture.calls.filter(call => call.action === 'save_draft'));
  expect(writes).toMatchObject([{ requested: true, draft: { choice: { mode: 'full', stage: 'review' } } }]);
  expect((await calls(page)).filter(call => call.type === 'ofca.ui.open-surface')).toEqual([]);
});

test('Preview separates daily counts from seven-day totals and opens Settings without clearing data', async ({ page }) => {
  const day = '2026-03-10';
  await page.clock.setFixedTime(new Date(day + 'T00:01:00Z'));
  const preview = {
    message_observations: 128, inbound_observations: 80, outbound_observations: 47, chat_observations: 24,
    unknown_direction_observations: 1, limited: true, days: [
      { day: '2026-03-04', message_observations: 123, inbound_observations: 77, outbound_observations: 45, unknown_direction_observations: 1 },
      { day, message_observations: 5, inbound_observations: 3, outbound_observations: 2 },
    ],
  };
  await renderSurfaceState(page, { ...SURFACE_STATES.preview, preview });
  await expect(page.locator('#journey-title')).toHaveText('Last 7 days');
  await expect(page.locator('#journey-body')).toContainText('most recent creator account. Each day starts at midnight UTC.');
  await expect(page.locator('#preview-summary dt')).toHaveText(['messages', 'received', 'sent', 'active chats']);
  await expect(page.locator('#preview-summary dd')).toHaveText(['128', '80', '47', '24']);
  await expect(page.locator('#unknown-direction')).toHaveText('Unknown sender for 1 message.');
  const chart = page.getByRole('list', { name: 'Messages per day' });
  await expect(chart).toBeVisible();
  await expect(chart.locator('time')).toHaveText(['Wed', 'Thu', 'Fri', 'Sat', 'Sun', 'Mon', 'Tue']);
  await expect(chart.locator('time').first()).toHaveAttribute('datetime', '2026-03-04');
  await expect(chart.locator('time').last()).toHaveAttribute('datetime', day);
  await expect(chart.locator('b')).toHaveText(['123', '0', '0', '0', '0', '0', '5']);
  const warning = page.locator('#preview-limit');
  await expect(warning).toBeVisible();
  await expect(warning).toHaveText('Partial count. Preview reached its limit, so some activity wasn’t counted.');
  await expect(chart.locator('[data-highest=true]')).toHaveCount(0);
  await page.evaluate(summary => window.__surfaceFixture.change({ preview: summary }), { ...preview, limited: false });
  await expect(warning).toBeHidden();
  await expect(chart.locator('[data-highest=true] time')).toHaveAttribute('datetime', '2026-03-04');
  await expect(page.locator('#clear-preview')).toHaveCount(0);
  await page.getByRole('button', { name: 'Settings', exact: true }).click();
  expect((await calls(page)).filter(call => call.type !== 'ofca.ui.snapshot')).toEqual([
    { type: 'ofca.ui.open-surface', surface: 'options', section: '' },
  ]);
  await expect(page.locator('#messages-count')).toHaveText('128');
});

test('Preview shows no invented daily history for legacy or incomplete replies', async ({ page }) => {
  await page.clock.setFixedTime(new Date('2026-03-10T00:01:00Z'));
  await renderSurfaceState(page, SURFACE_STATES.preview);
  await expect(page.locator('#preview-chart')).toBeHidden();
  await expect(page.locator('#messages-count')).toHaveText('128');
  await page.evaluate(() => window.__surfaceFixture.change({ preview: {
    message_observations: 128, inbound_observations: 80, outbound_observations: 48, chat_observations: 24,
    limited: true, days: [{ day: '2026-03-10', message_observations: 5, inbound_observations: 3, outbound_observations: 2 }],
  } }));
  await expect(page.locator('#preview-limit')).toBeVisible();
  await expect(page.locator('#preview-chart')).toBeHidden();
  await expect(page.locator('#preview-summary dd')).toHaveText(['128', '80', '48', '24']);
  await page.evaluate(() => window.__surfaceFixture.change({ preview: { limited: true } }));
  await expect(page.locator('#preview-summary')).toBeHidden();
  await expect(page.locator('#preview-limit')).toBeVisible();
  await expect(page.locator('#open-creator')).toBeHidden();
  await page.evaluate(() => window.__surfaceFixture.change({ preview: {} }));
  await expect(page.locator('#preview-limit')).toBeHidden();
  await expect(page.locator('#open-creator')).toBeVisible();
  await expect(page.locator('#preview-summary')).toBeHidden();
  await expect(page.locator('#preview-chart')).toBeHidden();
  expect(await reviewActions(page)).toEqual([]);
});

test('an unconfirmed workspace choice waits for explicit retry and never records approvals', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.start_choice);
  await page.evaluate(() => {
    const send = chrome.runtime.sendMessage;
    window.__saveAttempts = 0;
    chrome.runtime.sendMessage = async (message) => {
      if (message.action === 'save_draft' && ++window.__saveAttempts === 1) {
        return { ok: false, code: 'workspace_write_unconfirmed' };
      }
      return send(message);
    };
  });
  await page.locator('#start-preview').click();
  await expect(page.locator('#feedback')).toHaveText('We couldn’t confirm whether your choice was saved.');
  await expect(page.locator('#mode-choice')).toBeHidden();
  await expect(page.locator('#start-choice')).toBeVisible();
  expect(await page.evaluate(() => window.__saveAttempts)).toBe(1);
  await page.locator('#retry-draft').click();
  await expect(page.locator('#mode-choice')).toBeVisible();
  await expect(page.locator('#retry-draft')).toBeHidden();
  await expect(page.locator('#feedback')).toBeEmpty();
  expect(await page.evaluate(() => window.__saveAttempts)).toBe(2);
  expect((await calls(page)).every(call => call.type === 'ofca.ui.snapshot')).toBe(true);
});

test('Preview keeps supported counts exact and exposes large totals without shifting controls', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 900 });
  await renderSurfaceState(page, SURFACE_STATES.preview);
  await page.evaluate(() => document.fonts.ready);
  const baseline = await page.locator('#pause').boundingBox();
  const total = page.locator('#preview-summary dl > div').first();
  const totalBox = await total.boundingBox();
  const count = page.locator('#messages-count');
  for (const [value, display] of [[20_000, '20,000'], [Number.MAX_SAFE_INTEGER, '10M+'], [3, '3']]) {
    await page.evaluate(messages => window.__surfaceFixture.change({ preview: {
      message_observations: messages, inbound_observations: messages, outbound_observations: 0, chat_observations: 1,
    } }), value);
    await expect(count).toHaveText(display);
    await expect(page.locator('#preview-summary dd')).toHaveText([display, display, '0', '1']);
    expect(await total.boundingBox()).toEqual(totalBox);
    const accessible = value === Number.MAX_SAFE_INTEGER ? new Intl.NumberFormat('en-US').format(value) : null;
    expect(await count.getAttribute('aria-label')).toBe(accessible);
    expect(await count.getAttribute('title')).toBe(accessible);
    expect(await page.locator('#pause').boundingBox()).toEqual(baseline);
  }
});

test('loading setup never records approvals or requests browser access', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.software_activation, permissionGranted: false });
  await expect(page.locator('#start-choice')).toBeVisible();
  expect(await page.evaluate(() => window.__surfaceFixture.calls.some(call => call.type === 'ofca.workspace.v1' && call.action === 'save_draft'))).toBe(false);
  await page.locator('#start-preview').click();
  await expect(page.locator('#terms-accepted')).not.toBeChecked();
  await expect(page.locator('#risk-acknowledged')).not.toBeChecked();
  await expect(page.locator('#enable-preview')).toBeDisabled();
  expect((await calls(page)).every((call) => call.type === 'ofca.ui.snapshot')).toBe(true);
  expect(await page.evaluate(() => window.__surfaceFixture.calls.filter(call => call.type === 'ofca.workspace.v1' && call.action === 'save_draft').every(call => call.requested === false))).toBe(true);
  await page.locator('#terms-accepted').check();
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  await expect(page.locator('#risk-acknowledged')).toBeEnabled();
  await expect(page.locator('#enable-preview')).toBeDisabled();
  await page.locator('#risk-acknowledged').check();
  await expect(page.locator('#enable-preview')).toBeEnabled();
  await expect(page.locator('#mode-permission-note')).toBeVisible();
  expect((await calls(page)).filter((call) => call.type !== 'ofca.ui.snapshot').map((call) => call.type))
    .toEqual(['ofca.legal-activation.accept-terms', 'ofca.legal-activation.acknowledge-risk', 'ofca.legal-activation.activate-software']);
  expect((await calls(page)).some((call) => call.type === 'permission')).toBe(false);
});

test('consent decisions stay on one page and use three distinct gestures', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.software_activation);
  await page.locator('#start-preview').click();
  const enable = page.locator('#enable-preview');
  await expect(enable).toBeVisible();
  await expect(enable).toBeDisabled();
  await page.locator('#risk-acknowledged').check();
  await expect.poll(async () => (await calls(page)).filter((call) => call.type.endsWith('acknowledge-risk')).length).toBe(1);
  await expect(page.locator('#terms-accepted')).not.toBeChecked();
  await expect(enable).toBeDisabled();
  await page.locator('#terms-accepted').check();
  await expect(enable).toBeEnabled();
  const decisions = async () => (await calls(page)).filter((call) => call.type !== 'ofca.ui.snapshot').map((call) => call.type);
  expect(await decisions()).toEqual(['ofca.legal-activation.acknowledge-risk', 'ofca.legal-activation.accept-terms',
    'ofca.legal-activation.activate-software']);
  await enable.click();
  await expect(page.locator('#preview-metrics')).toBeVisible();
  expect((await decisions()).at(-1)).toBe('ofca.legal-activation.choose-mode');
  expect((await decisions()).includes('permission')).toBe(false);
});

test('a recorded choice never moves the next choice or the button', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.software_activation);
  await page.locator('#start-preview').click();
  const places = () => page.locator('#terms-accepted, #risk-acknowledged, #enable-preview')
    .evaluateAll(controls => controls.map(control => control.getBoundingClientRect().top + window.scrollY));
  await expect(page.locator('#enable-preview')).toBeVisible();
  const before = await places();
  expect(before).toHaveLength(3);
  for (const [box, line] of [['#terms-accepted', '#terms-recorded'], ['#risk-acknowledged', '#risk-recorded']]) {
    await expect(page.locator(line)).toBeEmpty();
    await page.locator(box).check();
    await expect(page.locator(line)).toHaveText('Recorded');
    expect(await places()).toEqual(before);
  }
  const textStarts = () => page.locator('#pre-mode > .check-row > span, #pre-mode > .choice-recorded').evaluateAll(lines => lines.map(line => {
    const range = document.createRange();
    range.selectNodeContents(line);
    return range.getClientRects()[0].left;
  }));
  const gaps = () => page.locator('#pre-mode > *').evaluateAll(rows => {
    const lines = rows.map(row => {
      const range = document.createRange();
      range.selectNodeContents(row.querySelector('span') ?? row);
      return range.getBoundingClientRect();
    });
    return lines.slice(1).map((line, index) => line.top - lines[index].bottom);
  });
  for (const colorScheme of ['light', 'dark']) for (const width of [1280, 320]) {
    await page.emulateMedia({ colorScheme });
    await page.setViewportSize({ width, height: 800 });
    const starts = await textStarts();
    expect(starts).toEqual(Array(4).fill(starts[0]));
    const [own, next] = await gaps();
    expect(own, 'Recorded belongs to the box above it').toBeLessThan(next / 2);
  }
});

const reviewSnapshot = (page) => page.evaluate(async () => {
  const { result: { record: workspace, generation } } = await chrome.runtime.sendMessage({ type: 'ofca.workspace.v1', action: 'snapshot' });
  const { result: { status, legal } } = await chrome.runtime.sendMessage({ type: 'ofca.ui.snapshot' });
  return { workspace, generation, consent: status.consent, flow: legal.flow, choice: workspace.draft.choice };
});

const reviewActions = (page) => page.evaluate(() => window.__surfaceFixture.calls.filter((call) =>
  call.type !== 'ofca.ui.snapshot' && !(call.type === 'ofca.workspace.v1'
    && call.action === 'snapshot')));

for (const ready of [true, false]) test(`Preview review link switches to Full with ${ready ? 'validated' : 'outstanding'} prerequisites`, async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.software_activation, persistReview: true, permissionGranted: false });
  await page.getByRole('button', { name: 'Start with Preview' }).click();
  await page.locator('#terms-accepted').check();
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  if (ready) {
    await page.locator('#risk-acknowledged').check();
    await expect(page.locator('#enable-preview')).toBeEnabled();
  } else await expect(page.locator('#enable-preview')).toBeDisabled();
  const before = await reviewSnapshot(page);
  expect(before.choice.mode).toBe('preview');
  const previousActionCount = (await reviewActions(page)).length;
  const { journey_id, draft_scope } = before.workspace;

  await page.getByRole('button', { name: 'Review Full analytics', exact: true }).click();
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await expect(page.locator('#desktop-entry-title')).toBeFocused();
  await expect(page.locator('#mode-choice')).toBeHidden();
  const after = await reviewSnapshot(page);
  expect(after.workspace).toMatchObject({ journey_id, draft_scope, draft: { choice: { mode: 'full' } } });
  expect(after.choice).toEqual({ ...before.choice, mode: 'full' });
  expect(after.consent).toEqual(before.consent);
  expect(after.flow).toEqual(before.flow);
  expect((await reviewActions(page)).slice(previousActionCount)).toEqual([
    { type: 'ofca.workspace.v1', action: 'save_draft', scope_id: draft_scope.scope_id, requested: true,
      generation: before.generation, draft: after.workspace.draft },
  ]);

  await page.reload();
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await page.evaluate(() => window.__surfaceFixture.change({ browserTask: true }));
  await expect(page.locator('#full-disclosure')).toBeVisible();
  await expect(page.locator('#preview-disclosure')).toBeHidden();
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  if (ready) await expect(page.locator('#enable-full')).toBeEnabled();
  else {
    await expect(page.locator('#risk-acknowledged')).not.toBeChecked();
    await expect(page.locator('#enable-full')).toBeDisabled();
  }
  const admitted = await reviewSnapshot(page);
  expect(admitted.consent).toEqual(before.consent);
  expect(admitted.flow).toEqual(before.flow);
  expect(await reviewActions(page)).toEqual([]);

  const replacement = { ...draft_scope, scope_id: '22222222-2222-4222-8222-222222222223' };
  await page.evaluate((draftScope) => window.__surfaceFixture.change({ draftScope, browserTask: false }), replacement);
  await expect(page.locator(ready ? '#preview-disclosure' : '#start-choice')).toBeVisible();
  await expect(page.locator('#desktop-entry')).toBeHidden();
  const replaced = await reviewSnapshot(page);
  expect(replaced.workspace).toMatchObject({ draft_scope: replacement, draft: { choice: null } });
  expect(replaced.choice).toBeNull();
  expect(replaced.consent).toEqual(before.consent);
  expect(replaced.flow).toEqual(before.flow);
  expect(await reviewActions(page)).toEqual([]);
});

test('review navigation and Keep Preview preserve an existing Preview authorization', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.preview_complete, authorizationEventId: 'fixture-preview-receipt' });
  const before = await reviewSnapshot(page);
  await page.getByRole('button', { name: 'Set up Full analytics for Windows', exact: true }).click();
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await page.evaluate(() => window.__surfaceFixture.change({ browserTask: true }));
  await expect(page.locator('#full-disclosure')).toBeVisible();
  expect((await reviewSnapshot(page)).consent).toEqual(before.consent);
  await page.getByRole('button', { name: 'Keep Preview', exact: true }).click();
  await expect(page.locator('#preview-metrics')).toBeVisible();
  const after = await reviewSnapshot(page);
  expect(after.consent).toEqual(before.consent);
  expect(after.flow).toEqual(before.flow);
  const scope_id = before.workspace.draft_scope.scope_id;
  expect(await reviewActions(page)).toEqual([
    { type: 'ofca.workspace.v1', action: 'save_draft', scope_id, requested: true, generation: before.generation,
      draft: { ...before.workspace.draft, choice: { mode: 'full', stage: 'review' } } },
    { type: 'ofca.workspace.v1', action: 'save_draft', scope_id, requested: false,
      generation: before.generation + 1, draft: before.workspace.draft },
    { type: 'ofca.workspace.v1', action: 'dismiss_browser_task' },
  ]);
  await page.reload();
  await expect(page.locator('#preview-metrics')).toBeVisible();
  expect((await reviewSnapshot(page)).consent).toEqual(before.consent);
  expect(await reviewActions(page)).toEqual([]);
});

test('setup validation must succeed before the consent mode action becomes available', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.software_activation, validationRejected: true });
  await page.locator('#start-preview').click();
  const feedback = page.locator('#feedback');
  await expect(feedback).toHaveRole('status');
  await expect(feedback).toHaveAttribute('aria-live', 'polite');
  await expect(feedback).toHaveCSS('display', 'block');
  await expect(feedback).toHaveCSS('visibility', 'visible');
  await page.locator('#terms-accepted').check();
  await page.locator('#risk-acknowledged').check();
  const retry = page.locator('#retry-validation');
  await expect(retry).toBeVisible();
  await expect(feedback).toHaveText('The setup check didn’t finish.');
  await expect(page.locator('#enable-preview')).toBeDisabled();
  const before = (await reviewSnapshot(page)).flow;
  expect(acknowledgmentCount(before)).toBe(2);
  expect(before.stage).toBe('pre_mode');
  expect((await calls(page)).filter(call => call.type.endsWith('activate-software')).length).toBe(1);
  await page.evaluate(() => window.__surfaceFixture.change({ validationRejected: false }));
  await retry.click();
  await expect(page.locator('#enable-preview')).toBeEnabled();
  await expect(feedback).toBeEmpty();
  expect((await reviewSnapshot(page)).flow).toEqual({ ...before, stage: 'mode_selection' });
  expect((await calls(page)).filter(call => /accept-terms$|acknowledge-risk$/.test(call.type))).toHaveLength(2);
  expect((await calls(page)).filter(call => call.type.endsWith('activate-software')).length).toBe(2);
  expect((await calls(page)).some(call => call.type.endsWith('choose-mode') || call.type === 'permission')).toBe(false);
});

const acknowledgmentCount = (flow) => [flow.terms_event_id, flow.risk_event_id].filter(Boolean).length;

test('a lost validation reply announces no failure when the saved review is ready', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.software_activation,
    lostResponse: 'ofca.legal-activation.activate-software' });
  await page.locator('#start-preview').click();
  await page.locator('#terms-accepted').check();
  await page.locator('#risk-acknowledged').check();
  await expect(page.locator('#enable-preview')).toBeEnabled();
  await expect(page.locator('#feedback')).toBeEmpty();
  await expect(page.locator('#retry-validation')).toBeHidden();
  const saved = await reviewSnapshot(page);
  expect(acknowledgmentCount(saved.flow)).toBe(2);
  expect(saved.flow.stage).toBe('mode_selection');
  expect(saved.consent.mode).toBe('off');
  expect((await calls(page)).filter(call => call.type !== 'ofca.ui.snapshot').map(call => call.type)).toEqual([
    'ofca.legal-activation.accept-terms', 'ofca.legal-activation.acknowledge-risk', 'ofca.legal-activation.activate-software',
  ]);
});

for (const mode of ['revoked', 'paused']) test(`Not now leaves a Preview re-entry action during ${mode} agreement`, async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.software_activation, mode,
    resume: mode === 'paused' ? 'preview' : null, reauthorization: mode === 'paused', permissionGranted: false });
  const navigations = [];
  page.on('framenavigated', frame => { if (frame === page.mainFrame()) navigations.push(frame.url()); });
  if (mode === 'revoked') await page.locator('#start-preview').click();
  await expect(page.locator('#preview-disclosure')).toBeVisible();
  await page.locator('#terms-accepted').check();
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  const before = await reviewSnapshot(page);
  expect(acknowledgmentCount(before.flow)).toBe(1);
  await page.locator('#not-now-preview').click();
  await expect(page.locator('#mode-choice')).toBeHidden();
  const reentry = page.locator('#journey-primary');
  await expect(reentry).toHaveText(mode === 'revoked' ? 'Choose how to start' : 'Review changes');
  await expect(reentry).toBeEnabled();
  expect((await reviewSnapshot(page)).consent).toEqual(before.consent);
  await reentry.click();
  if (mode === 'revoked') await page.locator('#start-preview').click();
  await expect(page.locator('#preview-disclosure')).toBeVisible();
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  await expect(page.locator('#risk-acknowledged')).not.toBeChecked();
  await expect(page.locator('#enable-preview')).toBeDisabled();
  const reopened = await reviewSnapshot(page);
  expect(reopened.flow).toEqual(before.flow);
  expect(reopened.consent).toEqual(before.consent);
  expect((await calls(page)).filter(call => call.type !== 'ofca.ui.snapshot').map(call => call.type)).toEqual([
    'ofca.legal-activation.accept-terms',
  ]);
  await page.locator('#risk-acknowledged').check();
  await expect(page.locator('#enable-preview')).toBeEnabled();
  const ready = await reviewSnapshot(page);
  expect(acknowledgmentCount(ready.flow)).toBe(2);
  expect(ready.flow.terms_event_id).toBe(before.flow.terms_event_id);
  expect(ready.consent).toEqual(before.consent);
  expect((await calls(page)).filter(call => call.type !== 'ofca.ui.snapshot').map(call => call.type)).toEqual([
    'ofca.legal-activation.accept-terms', 'ofca.legal-activation.acknowledge-risk', 'ofca.legal-activation.activate-software',
  ]);
  expect(navigations).toHaveLength(0);
});

test('acknowledgment gestures remain unchecked while a workspace refresh is pending', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.software_activation);
  await page.locator('#start-preview').click();
  const terms = page.locator('#terms-accepted'), risk = page.locator('#risk-acknowledged');
  await expect(terms).toBeEnabled();
  await page.evaluate(async () => {
    window.__surfaceFixture.state.holdWorkspaceRead = true;
    await chrome.storage.session.set({ browser_task_entry_v1: null });
  });
  await page.waitForFunction(() => typeof window.__releaseWorkspaceRead === 'function');
  await terms.press('Space');
  await expect(terms).not.toBeChecked();
  await risk.scrollIntoViewIfNeeded();
  const riskBox = await risk.boundingBox();
  await page.mouse.click(riskBox.x + riskBox.width / 2, riskBox.y + riskBox.height / 2);
  await expect(risk).not.toBeChecked();
  await expect(terms).toHaveAttribute('aria-disabled', 'true');
  await expect(risk).toHaveAttribute('aria-disabled', 'true');
  const pending = await page.evaluate(async () => (await chrome.runtime.sendMessage({ type: 'ofca.ui.snapshot' })).result.legal.flow);
  expect(acknowledgmentCount(pending)).toBe(0);
  expect((await calls(page)).every(call => call.type === 'ofca.ui.snapshot')).toBe(true);
  await page.evaluate(() => window.__releaseWorkspaceRead());
  await expect(terms).toBeEnabled();
  await expect(risk).toBeEnabled();
  await terms.check();
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  await risk.check();
  await expect(page.locator('#enable-preview')).toBeEnabled();
  const saved = await reviewSnapshot(page);
  expect(acknowledgmentCount(saved.flow)).toBe(2);
  expect(saved.consent.mode).toBe('off');
  expect((await calls(page)).filter(call => call.type !== 'ofca.ui.snapshot').map(call => call.type)).toEqual([
    'ofca.legal-activation.accept-terms', 'ofca.legal-activation.acknowledge-risk', 'ofca.legal-activation.activate-software',
  ]);
});

test('permission refusal stays off and never submits a mode choice', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.mode_choice, permissionGranted: false });
  await page.locator('#enable-preview').click();
  await expect(page.locator('#feedback')).toContainText('Site access was not allowed');
  const messages = await calls(page);
  expect(messages.find((call) => call.type === 'permission').userGesture).toBe(true);
  expect(messages.some((call) => call.type === 'ofca.legal-activation.choose-mode')).toBe(false);
  expect(await page.evaluate(() => window.__surfaceFixture.state.mode)).toBe('off');
});

for (const { width, height, theme, mode } of [
  { width: 1440, height: 900, theme: 'light', mode: 'preview' },
  { width: 390, height: 844, theme: 'dark', mode: 'full' },
]) test(`consent keyboard order and re-entry at ${width} ${theme}`, async ({ page }, info) => {
  await page.setViewportSize({ width, height });
  await page.emulateMedia({ colorScheme: theme, reducedMotion: 'reduce' });
  const termsTime = '2026-03-10T09:00:00.000Z', riskTime = '2026-03-10T09:00:15.000Z', choiceTime = '2026-03-10T09:00:30.000Z';
  await page.clock.setFixedTime(new Date(termsTime));
  await renderSurfaceState(page, { ...SURFACE_STATES.software_activation, browserTask: mode === 'full',
    persistReview: true, lostResponse: 'ofca.legal-activation.accept-terms', permissionGranted: false,
    permissionOutcome: 'granted', holdPermission: true });
  if (mode === 'preview') await page.locator('#start-preview').click();
  const enable = page.locator(`#enable-${mode}`);
  await expect(enable).toBeDisabled();
  const disclosure = page.locator(`#${mode}-disclosure`);
  await expect(disclosure).toBeVisible();
  const { transaction_id: transactionId } = (await reviewSnapshot(page)).flow;
  await expect(disclosure.getByRole('heading')).toHaveText(mode === 'full'
    ? ['What is collected?', 'Where is it stored?', 'What are the risks?']
    : ['What does Preview count?', 'How does it read messages?', 'What are the risks?']);
  await expect(disclosure.locator('.onboarding-icon')).toHaveCount(3);
  const open = page.locator('#review-details');
  const dialog = page.getByRole('dialog', { name: 'Data, storage and risks' });
  await expect(page.locator('#activation-title')).toHaveText(mode === 'full'
    ? 'Before you enable Full analytics' : 'Before you enable Preview');
  await open.focus();
  await page.keyboard.press('Enter');
  const back = dialog.getByRole('button', { name: 'Back' });
  await expect(back).toBeFocused();
  await expect(dialog.locator(`#${mode}-details`)).toBeVisible();
  await expect(dialog.locator(mode === 'full' ? '#preview-details' : '#full-details')).toBeHidden();
  await expect(dialog.getByRole('heading', { name: 'In both modes' })).toBeVisible();
  await expect(dialog.getByRole('heading', { name: 'Separate choices' })).toBeVisible();
  for (const [link, route] of [
    [dialog.getByRole('link', { name: 'Extension Privacy Notice' }), 'privacy'],
    [dialog.getByRole('link', { name: 'Creator Platform & Data Risk Disclosure' }), 'risk'],
    [dialog.getByRole('link', { name: 'Software Terms' }), 'terms'],
    [page.locator('#terms-link'), 'terms'], [page.locator('#risk-link'), 'risk'], [page.locator('#privacy-link'), 'privacy'],
  ]) {
    await expect(link).toHaveAttribute('href', `https://legal.example.test/${route}`);
    await expect(link).toHaveAttribute('target', '_blank');
    await expect(link).toHaveAttribute('rel', 'noopener noreferrer');
  }
  await page.screenshot({ path: info.outputPath(`${width}-${theme}-${mode}-details.png`) });
  await back.click();
  await expect(open).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(page.locator('#terms-accepted')).toBeFocused();
  await page.keyboard.press('Space');
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  const first = await reviewSnapshot(page);
  expect(first.flow).toMatchObject({ transaction_id: transactionId, terms_event_id: 'fixture-terms', risk_event_id: null });
  expect((await calls(page)).filter(call => call.type !== 'ofca.ui.snapshot')).toEqual([
    { type: 'ofca.legal-activation.accept-terms', transactionId, occurredAt: termsTime },
  ]);
  await page.reload();
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  expect(await reviewSnapshot(page)).toEqual(first);
  await open.click();
  await page.keyboard.press('Escape');
  await expect(open).toBeFocused();
  expect(await reviewSnapshot(page)).toEqual(first);
  await expect(page.locator('#terms-accepted')).toBeChecked();
  await expect(page.locator('#risk-acknowledged')).not.toBeChecked();
  await expect(enable).toBeDisabled();
  await page.locator('#terms-accepted').focus();
  for (const id of ['terms-link', 'risk-acknowledged']) {
    await page.keyboard.press('Tab');
    await expect(page.locator(`#${id}`)).toBeFocused();
  }
  await page.clock.setFixedTime(new Date(riskTime));
  await page.keyboard.press('Space');
  await expect(page.locator('#risk-recorded')).toHaveText('Recorded');
  await expect(enable).toBeEnabled();
  const validated = await reviewSnapshot(page);
  expect(validated.flow).toEqual({ ...first.flow, risk_event_id: 'fixture-risk', stage: 'mode_selection' });
  expect(validated.consent).toEqual(first.consent);
  expect((await calls(page)).filter(call => call.type !== 'ofca.ui.snapshot')).toEqual([
    { type: 'ofca.legal-activation.acknowledge-risk', transactionId, occurredAt: riskTime },
    { type: 'ofca.legal-activation.activate-software', transactionId },
  ]);
  for (const id of ['risk-link', `enable-${mode}`]) {
    await page.keyboard.press('Tab');
    await expect(page.locator(`#${id}`)).toBeFocused();
  }
  const boxes = await Promise.all([disclosure, open,
    page.locator('#pre-mode'), page.locator('#mode-permission-note'), enable].map((locator) => locator.boundingBox()));
  expect(boxes.every((box, index) => box.width > 0 && box.height > 0
    && (index === 0 || boxes[index - 1].y + boxes[index - 1].height <= box.y))).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath(`${width}-${theme}-${mode}.png`), fullPage: true });
  await page.clock.setFixedTime(new Date(choiceTime));
  await page.keyboard.press('Enter');
  await page.waitForFunction(() => typeof window.__releasePermission === 'function');
  expect((await calls(page)).some(call => call.type.endsWith('choose-mode'))).toBe(false);
  await page.clock.setFixedTime(new Date('2026-03-10T09:00:45.000Z'));
  await page.evaluate(() => window.__releasePermission());
  await expect(page.locator('#journey-title')).toBeVisible();
  const messages = await calls(page);
  expect(messages.filter((call) => call.type === 'permission' || call.type.endsWith('choose-mode'))
    .map((call) => call.type)).toEqual(['permission', 'ofca.legal-activation.choose-mode']);
  expect(messages.filter((call) => call.type === 'permission').map((call) => call.userGesture)).toEqual([true]);
  expect(messages.filter((call) => call.type.endsWith('choose-mode'))).toEqual([
    { type: 'ofca.legal-activation.choose-mode', mode, transactionId, occurredAt: choiceTime, consentEpoch: first.consent.consent_epoch },
  ]);
  const completed = await reviewSnapshot(page);
  expect(completed.consent).toMatchObject({ mode, authorization_event_id: `fixture-${mode}-receipt` });
  expect(completed.flow).toEqual({ ...validated.flow, completed_event_id: completed.consent.authorization_event_id });
  expect(messages.some((call) => call.type.endsWith('accept-terms'))).toBe(false);
});

for (const receipt of ['current', 'missing', 'mismatched', 'previous', 'needs-review']) {
  test(`lost Full response recovers only with a current matching receipt: ${receipt}`, async ({ page }) => {
    await renderSurfaceState(page, { ...SURFACE_STATES.full_review, authorizationEventId: 'fixture-preview-receipt',
      lostResponse: 'ofca.legal-activation.choose-mode', modeReceipt: receipt });
    const enable = page.locator('#enable-full');
    await expect(enable).toBeEnabled();
    await enable.click();
    const feedback = page.locator('#feedback');
    if (receipt === 'current') {
      await expect(page.locator('main')).toHaveAttribute('data-task', 'browser-access-ready');
      await expect(feedback).toBeEmpty();
      const { consent, flow } = await reviewSnapshot(page);
      expect(consent.authorization_event_id).toBe('fixture-full-receipt');
      expect(flow.completed_event_id).toBe(consent.authorization_event_id);
    } else {
      await expect(feedback).toHaveText('That did not complete.');
    }
    expect((await calls(page)).filter((call) => call.type.endsWith('choose-mode')).map((call) => call.mode)).toEqual(['full']);
  });
}

for (const permissionOutcome of ['denied', 'dismissed']) test(`Full consent keeps Preview on simulated ${permissionOutcome} access`, async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.full_review, permissionGranted: false, permissionOutcome });
  await expect(page.locator('#full-secondary')).toHaveText('Keep Preview');
  await page.locator('#enable-full').click();
  await expect(page.locator('#feedback')).toContainText('Site access was not allowed');
  await expect(page.locator('#terms-recorded')).toHaveText('Recorded');
  await expect(page.locator('#risk-recorded')).toHaveText('Recorded');
  expect((await calls(page)).some((call) => call.type.endsWith('choose-mode'))).toBe(false);
  expect(await page.evaluate(() => window.__surfaceFixture.state.mode)).toBe('preview');
  await page.locator('#full-secondary').click();
  await expect(page.locator('#preview-metrics')).toBeVisible();
});

test('a permission response cannot complete a replaced consent review', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.mode_choice, permissionGranted: false, permissionOutcome: 'granted', holdPermission: true });
  await page.locator('#enable-preview').click();
  await page.waitForFunction(() => typeof window.__releasePermission === 'function');
  const snapshots = async () => (await calls(page)).filter(call => call.type === 'ofca.ui.snapshot').length;
  const before = await snapshots();
  await page.evaluate(() => window.__surfaceFixture.change({ transactionId: '66666666-6666-4666-8666-666666666666' }));
  await expect.poll(snapshots).toBeGreaterThan(before);
  await page.evaluate(() => window.__releasePermission());
  await expect(page.locator('#feedback')).toHaveText('Your setup changed. Check your choices before you continue.');
  expect((await calls(page)).some((call) => call.type.endsWith('choose-mode'))).toBe(false);
});

test('Preview finishes setup without pairing or desktop requests', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.mode_choice);
  await page.locator('#enable-preview').click();
  await expect(page.locator('#journey-title')).toHaveText('Last 7 days');
  await expect(page.locator('#journey-badge')).toHaveText('Preview');
  await expect(page.locator('[data-step="connect"]')).toBeHidden();
  await expect(page.locator('#companion-pairing')).toBeHidden();
  expect((await calls(page)).some((call) => ['pair', 'tab'].includes(call.type))).toBe(false);
});

test('Preview counts return after required review or site access without changing consent', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.preview_complete);
  const counts = page.locator('#preview-metrics');
  await expect(counts).toBeVisible();
  await expect(page.locator('#messages-count')).toHaveText('128');
  await page.locator('#journey-primary').click();
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await expect(counts).toBeHidden();
  await page.locator('#desktop-back').click();
  await expect(counts).toBeVisible();
  await expect(page.locator('#messages-count')).toHaveText('128');
  await page.evaluate(() => window.__surfaceFixture.change({ phase: 'permission_required' }));
  await expect(page.locator('#access-card')).toBeVisible();
  await expect(counts).toBeHidden();
  await page.evaluate(() => window.__surfaceFixture.change({ phase: 'preview' }));
  await expect(counts).toBeVisible();
  await expect(page.locator('#messages-count')).toHaveText('128');
  expect(await page.evaluate(() => window.__surfaceFixture.state.mode)).toBe('preview');
  expect((await calls(page)).every((call) => call.type === 'ofca.ui.snapshot')).toBe(true);
});

test('deletion is scoped and cancellation makes no deletion request', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.delete_confirmation);
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('Messages the desktop app hasn’t saved may be lost.');
  await expect(dialog).toContainText('Messages already saved in the app stay there.');
  await expect(dialog.getByRole('button', { name: 'Cancel', exact: true })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  expect((await calls(page)).some((call) => call.type === 'ofca.ui.delete-local-data')).toBe(false);
  await page.locator('#delete-local-data').click();
  await dialog.getByRole('button', { name: 'Delete extension data', exact: true }).click();
  await expect.poll(async () => (await calls(page)).filter((call) => call.type === 'ofca.ui.delete-local-data').length).toBe(1);
});

test('a missing workspace reply offers an explicit retry and leaves consent alone', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.preview);
  const before = await reviewSnapshot(page);
  await page.evaluate(() => {
    const send = chrome.runtime.sendMessage;
    window.__workspaceReads = 0;
    chrome.runtime.sendMessage = message => {
      if (message.type === 'ofca.workspace.v1' && message.action === 'snapshot' && ++window.__workspaceReads === 1) {
        return Promise.resolve(undefined);
      }
      return send(message);
    };
    window.__surfaceFixture.change({ browserTask: false });
  });
  await expect(page.locator('#runtime-body')).toHaveText('Your setup couldn’t be loaded.');
  await expect(page.locator('#preview-metrics')).toBeHidden();
  await expect(page.locator('#runtime-retry')).toBeEnabled();
  expect(await page.evaluate(() => window.__workspaceReads)).toBe(1);
  await page.locator('#runtime-retry').click();
  await expect(page.locator('#preview-metrics')).toBeVisible();
  await expect(page.locator('#runtime-unavailable')).toBeHidden();
  await expect(page.locator('#runtime-retry')).toBeHidden();
  expect(await page.evaluate(() => window.__workspaceReads)).toBe(2);
  expect(await reviewSnapshot(page)).toEqual(before);
  expect(await reviewActions(page)).toEqual([]);
});

test('losing runtime access hides the desktop handoff and offers recovery', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.pairing_compare);
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await page.evaluate(() => { window.__surfaceFixture.change({ runtimeUnavailable: true }); window.dispatchEvent(new Event('focus')); });
  await expect(page.locator('#runtime-unavailable')).toBeVisible();
  await expect(page.locator('#runtime-title')).toHaveText('The extension isn’t responding');
  await expect(page.locator('#runtime-body')).toHaveText('Open this page again from the browser toolbar.');
  await expect(page.locator('#desktop-entry')).toBeHidden();
  await expect(page.locator('#runtime-retry')).toBeHidden();
  await page.evaluate(() => window.__surfaceFixture.change({ runtimeUnavailable: false }));
  await expect(page.locator('#runtime-unavailable')).toBeHidden();
});

test('a sleeping browser tab pauses updates without claiming the tab was closed', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.full_tab_sleeping, surface: 'setup' });
  await expect(page.locator('#desktop-entry-title')).toHaveText('Updates paused');
  await expect(page.locator('#step-summary')).toHaveText('Updates paused');
  await expect(page.locator('#desktop-entry')).toHaveAttribute('data-journey-state', 'full_unavailable');
  await expect(page.locator('#open-desktop')).toHaveAttribute('data-action', 'open_creator_account');
  await expect(page.locator('#full-tab')).toBeHidden();
  await expect(page.locator('#reopen-full-tab')).toBeHidden();
  await expect(page.locator('#desktop-entry')).toBeVisible();
});

test('only a confirmed closed Full tab offers to reopen it', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.full_ready, observer: { attachment: 'checking', closed: false } });
  const reopen = page.locator('#reopen-full-tab');
  await expect(reopen).toBeHidden();
  await page.evaluate(() => window.__surfaceFixture.change({ observer: { attachment: 'checking', closed: true } }));
  await expect(page.locator('#full-status-body')).toHaveText('OnlyFans tab closed');
  await expect(reopen).toBeVisible();
  expect(await reviewActions(page)).toEqual([]);
  await reopen.click();
  await page.evaluate(() => window.__surfaceFixture.change({ observer: { attachment: 'ready', closed: true } }));
  await expect(reopen).toBeHidden();
  await expect(page.locator('#full-status-body')).toBeHidden();
  expect(await reviewActions(page)).toEqual([{ type: 'ofca.ui.reopen-background-tab' }]);
});

test('a press brings the sleeping tab forward', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.full_tab_sleeping);
  await expect(page.locator('#desktop-entry-title')).toHaveText('Updates paused');
  await expect(page.locator('#desktop-entry-body')).toHaveText('Your browser paused the OnlyFans tab. Open it to continue.');
  expect(await reviewActions(page)).toEqual([]);
  await page.getByRole('button', { name: 'Open the OnlyFans tab', exact: true }).click();
  await expect.poll(() => reviewActions(page)).toEqual([{ type: 'ofca.ui.reopen-background-tab' }]);
});

const observing = (account, closed = false) => ({ observer: { attachment: 'ready', closed, account } });
const withoutAccount = { ...SURFACE_STATES.desktop_app_unavailable, phase: 'identity', ...observing('missing') };
const accountWords = [
  ['waiting', 'Opening OnlyFans…', '', null],
  ['missing', 'The app doesn’t see your OnlyFans account', 'Check that you’re signed in to OnlyFans.', 'Open the OnlyFans tab'],
  ['silent', 'The extension can’t read the OnlyFans tab', '', 'Open the OnlyFans tab'],
  ['waiting', 'Opening OnlyFans…', '', null],
  ['unread', 'The extension can’t read your open OnlyFans tab', '', 'Open a new OnlyFans tab'],
];

for (const width of [1100, 390, 320]) test(`the first setup names what is missing until the account is known, ${width}`, async ({ page }) => {
  await page.setViewportSize({ width, height: 900 });
  await renderSurfaceState(page, { ...SURFACE_STATES.browser_access_ready, phase: 'identity', ...observing('waiting') });
  const button = page.locator('#journey-primary');
  const places = () => page.locator('main, #journey-card, #journey-icon, #journey-title, #journey-body, #journey-card .journey-actions, footer')
    .evaluateAll(nodes => nodes.filter(node => node.getClientRects().length).map(node => node.getBoundingClientRect())
      .map(({ left, top, width: across, height }) => [left, top + window.scrollY, across, height]));
  await expect(page.locator('#journey-title')).toHaveText('Opening OnlyFans…');
  const start = await places();
  for (const [account, title, body, label] of accountWords) {
    await page.evaluate(value => window.__surfaceFixture.change(value), observing(account));
    await expect(page.locator('#journey-title')).toHaveText(title);
    await expect(page.locator('#journey-body')).toHaveText(body);
    await expect(page.locator('main')).toHaveAttribute('data-requirement', 'creator-account');
    await expect(page.locator('#journey-card button:visible')).toHaveCount(label ? 1 : 0);
    expect.soft(await places(), account).toEqual(start);
    if (!label) continue;
    await expect(button).toHaveText(label);
    await button.click();
  }
  await expect.poll(() => reviewActions(page)).toEqual(Array(3).fill({ type: 'ofca.ui.reopen-background-tab' }));
  await page.evaluate(value => window.__surfaceFixture.change(value), observing('known'));
  await expect(page.locator('#journey-title')).toHaveText('Browser access is ready');
  await expect(page.locator('#journey-body')).toHaveText('Continue in the desktop app.');
  await expect(page.locator('main')).toHaveAttribute('data-requirement', 'browser-access-ready');
  await expect(button).toHaveText('Open desktop app');
  expect.soft(await places(), 'known').toEqual(start);
});

for (const [name, state, next] of [
  ['while the app connects', { ...withoutAccount, transport: 'disconnected', reachable: true }, { transport: 'connecting', ...observing('known') }],
  ['while the app is closed', { ...withoutAccount, transport: 'disconnected' }, observing('known')],
  ['before the app is connected', { ...SURFACE_STATES.desktop_app_needed, phase: 'identity', ...observing('missing') }, observing('known')],
]) for (const width of [1100, 390, 320]) test(`opening OnlyFans moves nothing on the page, ${name}, ${width}`, async ({ page }) => {
  await page.setViewportSize({ width, height: 900 });
  await renderSurfaceState(page, state);
  const button = page.locator('#open-desktop');
  const places = () => page.evaluate(() => Object.fromEntries([...document.querySelectorAll('main, #desktop-entry, #desktop-entry-icon, #desktop-entry-title, #desktop-entry .journey-actions, #desktop-entry .journey-actions > *, #full-status, #full-status > *, footer')]
    .filter(node => node.getClientRects().length).map((node, index) => {
      const { left, top, width, height } = node.getBoundingClientRect();
      // A shorter heading leaves its own row empty. The row itself is the card's.
      return [node.id || node.className || index, node.id === 'desktop-entry-title' ? [left, top] : [left, top, width, height]];
    })));
  await expect(page.locator('#desktop-entry-title')).toHaveText('The app doesn’t see your OnlyFans account');
  await expect(page.locator('#desktop-entry-body')).toHaveText('Check that you’re signed in to OnlyFans.');
  await expect(button).toHaveText('Open the OnlyFans tab');
  await button.click();
  await expect.poll(() => reviewActions(page)).toEqual([{ type: 'ofca.ui.reopen-background-tab' }]);
  const start = await places();
  for (const [change, title, label] of [
    ...accountWords.map(([account, words, , press]) => [observing(account), words, press]),
    [next, null, undefined],
  ]) {
    await page.evaluate(value => window.__surfaceFixture.change(value), change);
    if (title) await expect(page.locator('#desktop-entry-title')).toHaveText(title);
    else await expect(page.locator('#desktop-entry-title')).not.toHaveText('Opening OnlyFans…');
    if (label === null) {
      await expect(page.locator('#desktop-entry-body')).toBeEmpty();
      await expect(page.locator('#desktop-entry .journey-actions button:visible')).toHaveCount(0);
      await expect(page.locator('#desktop-setup-code')).toBeHidden();
      await expect(page.locator('#desktop-icon-mark')).toHaveAttribute('data-icon', 'pending');
    } else if (label) await expect(button).toHaveText(label);
    expect.soft(await places(), `${title}`).toEqual(start);
  }
});

test('a connected browser without an account has one button that opens OnlyFans', async ({ page }) => {
  await renderSurfaceState(page, withoutAccount);
  const open = page.locator('#open-desktop');
  await expect(open).toHaveText('Open the OnlyFans tab');
  await open.click();
  await expect.poll(() => reviewActions(page)).toEqual([{ type: 'ofca.ui.reopen-background-tab' }]);
  await page.evaluate(() => window.__surfaceFixture.change({ observer: { attachment: 'checking', closed: true, account: 'missing' } }));
  await expect(page.locator('#full-status-body')).toBeVisible();
  await expect(page.locator('#reopen-full-tab')).toBeHidden();
  await page.evaluate(() => window.__surfaceFixture.change({ observer: { attachment: 'checking', closed: true, account: 'known' } }));
  await expect(open).toHaveText('Open desktop app');
  await expect(page.locator('#reopen-full-tab')).toBeVisible();
});

test('the workspace keeps its Full summary, primary action and disclosure', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.full_ready);
  await expect(page.locator('#desktop-entry-title')).toHaveText('Full analytics is on');
  await expect(page.locator('#desktop-status')).toHaveText('Connected');
  await expect(page.locator('#full-status-body')).toBeHidden();
  const action = page.locator('#open-desktop');
  await expect(action).toHaveText('Open desktop app');
  await expect(page.locator('footer')).toContainText('Use only with a creator account you are authorized to analyze.');
  await expect(page.locator('footer')).toContainText(/Independent software\. It is not affiliated with or endorsed by /u);
  await expect(page.locator('footer #privacy-link')).toHaveText('Extension Privacy Notice');
  expect((await action.boundingBox()).y).toBeLessThan((await page.locator('footer').boundingBox()).y);
  expect(await page.locator('body').evaluate((body) => body.scrollHeight)).toBeGreaterThanOrEqual(await page.locator('body').evaluate((body) => body.clientHeight));
  expect(await page.evaluate(() => document.scrollingElement === document.documentElement)).toBe(true);
  expect(await page.locator('main').evaluateAll((nodes) => nodes.some(node => {
    const style = getComputedStyle(node);
    return ['auto', 'scroll'].includes(style.overflowY) && node.scrollHeight > node.clientHeight;
  }))).toBe(false);
});

test('unknown extension connection does not ask for another creator sign-in', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.extension_connection_unknown, surface: 'setup' });
  await expect(page.locator('#desktop-entry-title')).toHaveText('Can’t check the connection right now.');
  await expect(page.locator('#desktop-status')).toBeEmpty();
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await expect(page.locator('main')).not.toContainText('The app doesn’t see your OnlyFans account');
  await page.locator('#open-connection').click();
  expect(await reviewActions(page)).toEqual([{ type: 'ofca.ui.open-surface', surface: 'options', section: 'connection' }]);
});

test('consent revocation shows analytics off without restoring it automatically', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.full_access_revoked);
  await expect(page.locator('#journey-title')).toHaveText('Analytics is off');
  await expect(page.locator('#journey-badge')).toHaveText('');
  await expect(page.locator('#journey-icon .onboarding-icon')).toHaveAttribute('data-icon', 'pause');
  await expect(page.locator('#mode-choice')).toBeHidden();
  await expect(page.locator('#journey-primary')).toHaveText('Choose how to start');
  await expect(page.locator('#journey-primary')).toHaveAttribute('data-action', 'choose_mode');
  expect((await calls(page)).some(call => call.type === 'permission')).toBe(false);
});

test('refused permission preserves the blocked state and never claims readiness', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.permission_required, permissionGranted: false });
  await expect(page.locator('#access-card')).toBeVisible();
  await page.locator('#restore-access').click();
  await expect(page.locator('#feedback')).toContainText('Site access was not allowed');
  await expect(page.locator('#access-title')).toHaveText('Allow access to onlyfans.com');
  await expect(page.locator('#access-body')).toHaveText('Preview needs access to count your messages.');
  await expect(page.locator('#step-summary')).toHaveText('Allow access to onlyfans.com');
  await expect(page.locator('#restore-access')).toBeEnabled();
  await expect(page.locator('#preview-metrics')).toBeHidden();
  expect((await calls(page)).filter(call => call.type === 'permission').map(call => call.userGesture)).toEqual([true]);
  expect((await calls(page)).some((call) => call.type === 'ofca.ui.transition')).toBe(false);
});

test('Full handoff keeps one nonvisual status announcement as runtime facts change', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.activation_required);
  const announcement = page.locator('#step-summary');
  await expect(announcement).toHaveAttribute('role', 'status');
  await expect(announcement).toHaveAttribute('aria-live', 'polite');
  await expect(announcement).toHaveAttribute('aria-atomic', 'true');
  await expect(announcement).toHaveClass(/visually-hidden/);
  await expect(announcement).toHaveText('Set up Full analytics');
  await page.evaluate(() => {
    window.__announcementChanges = 0;
    new MutationObserver(() => { window.__announcementChanges++; })
      .observe(document.querySelector('#step-summary'), { childList: true, characterData: true, subtree: true });
    window.__surfaceFixture.change({ commercial: 'active', ready: true });
  });
  await expect(announcement).toHaveText('Full analytics is on');
  await expect(page.locator('#desktop-entry')).toBeVisible();
  const initial = await page.evaluate(() => window.__announcementChanges);
  await page.evaluate(() => window.__surfaceFixture.change({}));
  await expect.poll(async () => page.evaluate(() => window.__announcementChanges)).toBe(initial);
});

test('workspace announces a changed connection status only once', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.full_ready);
  const announcement = page.locator('#step-summary');
  await expect(announcement).toHaveAttribute('role', 'status');
  await expect(announcement).toHaveAttribute('aria-live', 'polite');
  await expect(announcement).toHaveAttribute('aria-atomic', 'true');
  await expect(announcement).toHaveText('Full analytics is on');
  await page.evaluate(() => {
    window.__workspaceAnnouncements = 0;
    new MutationObserver(() => { window.__workspaceAnnouncements++; })
      .observe(document.querySelector('#step-summary'), { childList: true, characterData: true, subtree: true });
    window.__surfaceFixture.change({ reachable: false });
  });
  await expect(announcement).toHaveText('Connection not confirmed');
  const changes = await page.evaluate(() => window.__workspaceAnnouncements);
  await page.evaluate(() => window.__surfaceFixture.change({}));
  await expect.poll(async () => page.evaluate(() => window.__workspaceAnnouncements)).toBe(changes);
});

test('workspace reports an unavailable status without claiming reconnection is still running', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.runtime_unavailable, surface: 'setup' });
  await expect(page.locator('#runtime-title')).toHaveText('The extension isn’t responding');
  await expect(page.locator('#runtime-body')).toHaveText('Open this page again from the browser toolbar.');
  await expect(page.locator('#runtime-retry')).toBeHidden();
});

test('options keeps its unavailable heading without offering a retry action', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, surface: 'options', runtimeUnavailable: true });
  await expect(page.locator('#runtime-unavailable')).toBeVisible();
  await expect(page.locator('#runtime-title')).toHaveText('Extension status is unavailable');
  for (const id of ['clear-preview', 'delete-local-data']) {
    await expect(page.locator('#' + id)).toBeVisible();
    await expect(page.locator('#' + id)).toBeEnabled();
  }
  await expect(page.locator('#runtime-unavailable button, #runtime-unavailable p')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Try again', exact: true })).toHaveCount(0);
});

test('options describes reconnection only while the current port recovery is running', async ({ page }) => {
  await page.clock.install();
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, runtimeUnavailable: true, portUnavailable: true });
  const title = page.locator('#runtime-title');
  await expect(title).toHaveText('The extension is reconnecting');
  await page.clock.runFor(1700);
  await expect(title).toHaveText('Extension status is unavailable');
  await expect(page.locator('#runtime-unavailable button')).toHaveCount(0);
});

test('workspace uses pause and resume commands without changing the selected mode', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.preview, surface: 'setup' });
  await page.locator('#pause').click();
  await expect(page.locator('#journey-badge')).toHaveText('Paused');
  await expect(page.locator('#journey-primary')).toHaveText('Resume');
  expect((await reviewSnapshot(page)).consent).toMatchObject({ mode: 'paused', resume_mode: 'preview' });
  await page.locator('#journey-primary').click();
  await expect(page.locator('#journey-badge')).toHaveText('Preview');
  await expect(page.locator('#pause')).toBeVisible();
  expect((await reviewSnapshot(page)).consent).toMatchObject({ mode: 'preview', resume_mode: null });
  expect((await calls(page)).filter((call) => call.type === 'ofca.ui.transition').map((call) => call.mode))
    .toEqual(['pause', 'resume']);
});

for (const [name, state] of Object.entries(SURFACE_STATES).slice(0, 8)) {
  test(`workspace keyboard order follows its content layout (${name})`, async ({ page }) => {
    await renderSurfaceState(page, state);
    const stops = [];
    for (let index = 0; index < 12; index++) {
      await page.keyboard.press('Tab');
      const stop = await page.evaluate(() => {
        const node = document.activeElement;
        if (!node || node === document.body) return null;
        const content = node.closest('main');
        // A checkbox and the link inside its label share one visual row.
        const row = node.closest('.check-row') ?? node;
        const top = content ? Math.round(row.getBoundingClientRect().top - content.getBoundingClientRect().top) : null;
        return { key: node.id || node.outerHTML, top, left: node.getBoundingClientRect().left };
      });
      if (!stop || stops.some((seen) => seen.key === stop.key)) break;
      stops.push(stop);
    }
    const content = stops.filter((stop) => stop.top !== null);
    expect(content.length).toBeGreaterThan(0);
    expect(content).toEqual([...content].sort((a, b) => a.top - b.top || a.left - b.left));
  });
}

test('while the desktop app controls this browser, the workspace explains where pause moved', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.desktop_controlled);
  await expect(page.locator('#pause')).toBeHidden();
  await expect(page.locator('#pause-full')).toBeHidden();
  await expect(page.locator('#resume-full')).toBeHidden();
  await expect(page.locator('#desktop-control-note')).toBeVisible();
});

test('the workspace shows no desktop pause note while it owns pause itself', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.full_ready);
  await expect(page.locator('#desktop-control-note')).toBeHidden();
});

test('persistent setup sends paused Full to desktop control instead of duplicating Resume', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.desktop_controlled_paused, surface: 'setup' });
  await expect(page.locator('#pause')).toBeHidden();
  await expect(page.locator('#resume-full')).toBeHidden();
  await expect(page.locator('#open-desktop')).toHaveText('Open desktop app');
  await page.evaluate(() => {
    const send = chrome.runtime.sendMessage;
    chrome.runtime.sendMessage = async (message) => {
      const reply = await send(message);
      // Exercise the handoff command without dispatching a native app link.
      return message.action === 'prepare_launch' ? { ok: false } : reply;
    };
  });
  await page.locator('#open-desktop').click();
  await expect(page.locator('#desktop-entry')).toHaveAttribute('data-launch-state', 'unconfirmed');
  expect((await calls(page)).filter(call => call.action === 'prepare_launch'))
    .toEqual([{ type: 'ofca.workspace.v1', action: 'prepare_launch' }]);
  expect((await calls(page)).filter((call) => call.type === 'ofca.ui.transition')).toEqual([]);
});

test('paused Preview keeps Resume in the extension even with an existing desktop channel', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.desktop_controlled_paused, surface: 'setup', resume: 'preview' });
  await expect(page.locator('#journey-primary')).toHaveText('Resume');
  await page.locator('#journey-primary').click();
  await expect.poll(async () => (await calls(page)).filter((call) => call.type === 'ofca.ui.transition').length).toBe(1);
});

test('standalone Full setup starts and cancels its own manual comparison', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 760 });
  await renderSurfaceState(page, { ...SURFACE_STATES.pairing_required, hash: '', reachable: false });
  await page.evaluate(() => { document.documentElement.style.fontSize = '32px'; });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(320);
  const start = page.getByRole('button', { name: 'Compare connection codes' });
  const cancel = page.getByRole('button', { name: 'Cancel comparison' });
  const pairingCommands = async () => (await calls(page)).filter(call => ['pair', 'cancel'].includes(call.type));
  await expect(start).toBeEnabled();
  expect(await pairingCommands()).toEqual([]);
  await start.click();
  await expect(page.getByLabel('Connection code', { exact: true })).toHaveText('483 217');
  await expect(cancel).toBeVisible();
  expect(await pairingCommands()).toEqual([{ type: 'pair' }]);
  await cancel.click();
  await expect(start).toBeVisible();
  await expect(page.getByLabel('Connection code', { exact: true })).toBeHidden();
  expect(await pairingCommands()).toEqual([{ type: 'pair' }, { type: 'cancel' }]);
});

test('manual comparison respects consent, browser access and attempt ownership', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.pairing_required, hash: '', reachable: false });
  const start = page.getByRole('button', { name: 'Compare connection codes' });
  const cancel = page.getByRole('button', { name: 'Cancel comparison' });
  for (const state of [
    { localPermissionGranted: false }, { permissionGranted: false }, { reauthorization: true },
    { mode: 'paused', resume: 'full' }, { desktopAttempt: true }, { desktopControl: true },
    { pairing: 'compare', otherPairingOwner: true }, { pairing: 'paired', paired: true },
  ]) {
    await expect(start).toBeVisible();
    await page.evaluate(next => window.__surfaceFixture.change(next), state);
    await expect(start).toBeHidden();
    await expect(cancel).toBeHidden();
    await page.evaluate(() => window.__surfaceFixture.change({
      mode: 'full', pairing: 'unpaired', paired: false, permissionGranted: true, localPermissionGranted: true,
      reauthorization: false, desktopAttempt: false, desktopControl: false, otherPairingOwner: false,
    }));
  }
  expect((await calls(page)).filter(call => ['pair', 'cancel'].includes(call.type))).toEqual([]);
});

test('the compact setup window for the desktop app shows only its task', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.pairing_required, browserTask: true });
  await expect(page.locator('#journey-title')).toHaveText('Browser access is ready');
  await expect(page.locator('main')).toHaveAttribute('data-requirement', 'browser-access-ready');
  await expect(page.locator('#setup-progress, #pairing-code')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Compare connection codes' })).toBeHidden();
});

test('the first setup shows a pause with its button, and is ready again only with an account', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.browser_access_ready, mode: 'paused', resume: 'full', ...observing('silent') });
  const title = page.locator('#journey-title'), button = page.locator('#journey-primary');
  for (const account of ['silent', 'known']) {
    await page.evaluate(value => window.__surfaceFixture.change(value), observing(account));
    await expect(title).toHaveText('Full analytics is paused');
    await expect(page.locator('main')).toHaveAttribute('data-requirement', 'paused');
    await expect(page.locator('#journey-card button:visible')).toHaveText(['Resume']);
  }
  await page.evaluate(value => window.__surfaceFixture.change(value), observing('silent'));
  await button.click();
  await expect(title).toHaveText('The extension can’t read the OnlyFans tab');
  await expect(button).toHaveText('Open the OnlyFans tab');
  await page.evaluate(value => window.__surfaceFixture.change(value), observing('known'));
  await expect(title).toHaveText('Browser access is ready');
});

test('Full controls return only after offline ownership is confirmed', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.desktop_controlled_paused);
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await expect(page.locator('#desktop-control-note')).toHaveText('Resume in the desktop app.');
  await expect(page.locator('#desktop-control-note')).toBeVisible();
  await expect(page.locator('#open-desktop')).toHaveAttribute('data-action', 'open_desktop');
  await expect(page.locator('#resume-full')).toBeHidden();
  await page.evaluate(() => window.__surfaceFixture.change({ desktopControl: false, pairing: 'unavailable' }));
  await expect(page.locator('#desktop-control-note')).toBeHidden();
  await expect(page.locator('#desktop-entry-title')).toHaveText('Full analytics is paused');
  await expect(page.locator('#desktop-status')).toHaveText('Can’t check the connection right now.');
  await expect(page.locator('#resume-full')).toBeHidden();
  expect((await calls(page)).filter((call) => call.type === 'ofca.ui.transition')).toEqual([]);
  await page.evaluate(() => window.__surfaceFixture.change({ pairing: 'paired', reachable: false }));
  await page.locator('#resume-full').click();
  await expect(page.locator('#resume-full')).toBeHidden();
  await page.locator('#pause-full').click();
  await expect(page.locator('#resume-full')).toBeVisible();
  expect((await calls(page)).filter(call => call.type === 'ofca.ui.transition').map(call => call.mode))
    .toEqual(['resume', 'pause']);
});

for (const [name, visible] of [['connection', true], ['connection_desktop_controlled', false]]) {
  test(`options ${visible ? 'offers' : 'leaves to the desktop app'} forgetting the connection (${name})`, async ({ page }) => {
    await renderSurfaceState(page, SURFACE_STATES[name]);
    await expect(page.locator('#forget-companion')).toBeVisible({ visible });
  });
}

test('extension settings opens an independent comparison page from Connection details', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, paired: false, reachable: false });
  await page.evaluate(() => { document.documentElement.style.fontSize = '32px'; });
  await expect(page.getByRole('button', { name: 'Setup', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Connection details' }).click();
  const dialog = page.getByRole('dialog', { name: 'Connection details' });
  const start = dialog.getByRole('button', { name: 'Open code comparison' });
  await expect(start).toBeEnabled();
  for (const state of [{ localPermissionGranted: false }, { reauthorization: true }, { desktopAttempt: true }]) {
    await page.evaluate(value => window.__surfaceFixture.change(value), state);
    await expect(start).toBeHidden();
    await page.evaluate(() => window.__surfaceFixture.change({
      localPermissionGranted: true, reauthorization: false, desktopAttempt: false,
    }));
    await expect(start).toBeEnabled();
  }
  await start.click();
  const setupUrl = new URL('/setup.html', page.url()).href;
  await expect.poll(async () => (await calls(page)).filter(call => call.type === 'tab'))
    .toEqual([{ type: 'tab', url: setupUrl }]);
  expect((await calls(page)).some(call => ['pair', 'cancel', 'ofca.ui.open-surface'].includes(call.type))).toBe(false);
  const setup = await page.context().newPage();
  try {
    await renderSurfaceState(setup, { ...SURFACE_STATES.pairing_required, hash: '', reachable: false });
    await expect(setup).toHaveURL(setupUrl);
    await setup.getByRole('button', { name: 'Compare connection codes' }).click();
    await expect(setup.getByLabel('Connection code', { exact: true })).toHaveText('483 217');
    expect((await calls(setup)).filter(call => call.type === 'pair')).toEqual([{ type: 'pair' }]);
  } finally {
    await setup.close();
  }
});

test('history recovery does not promise collection is ready after waking the tab', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, sleeping: true });
  await expect(page.locator('#history-health')).toHaveText('Your browser paused the creator site. Open the tab to continue.');
  await expect(page.locator('#history-health')).not.toContainText('automatically');
});

test('options offers no second pause control', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.preview, surface: 'options' });
  await expect(page.locator('#pause')).toHaveCount(0);
});

test('settings tracks the separate desktop history choice, including withdrawal with a browser grant', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.connection);
  const action = page.locator('#history');
  const status = page.locator('#history-status');
  await expect(action).toBeHidden();
  await expect(status).toHaveText('Browser access not allowed.');
  await page.evaluate(() => window.__surfaceFixture.change({ historyChoice: 'choice-A' }));
  await expect(action).toBeVisible();
  await page.evaluate(() => window.__surfaceFixture.change({ historyPermission: true }));
  await expect(status).toHaveText('Browser access allowed.');
  await expect(action).toBeHidden();
  await page.evaluate(() => window.__surfaceFixture.change({ historyChoice: null, historyDisabled: true }));
  await expect(status).toHaveText('Off in the desktop app. Browser access allowed.');
  await page.evaluate(() => window.__surfaceFixture.change({ historyDisabled: false }));
  await expect(status).toHaveText('Browser access allowed.');
  await expect(action).toBeHidden();
});

test('options history permission uses the approved copy and preserves denied access state', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, hash: 'history', historyChoice: 'choice-A', permissionGranted: false });
  await expect(page.locator('#history-status')).toHaveText('You turned on message history in the desktop app. The extension needs permission to request older chats and messages from OnlyFans.');
  await expect(page.locator('#history')).toHaveText('Allow browser access');
  await expect(page.locator('#history')).toBeVisible();
  await expect(page.locator('#history-row')).not.toHaveClass(/reserved-empty/u);
  await page.locator('#history').click();
  await expect(page.locator('#feedback')).toContainText('Message history access was not allowed');
  await expect(page.locator('#history-status')).toHaveText('You turned on message history in the desktop app. The extension needs permission to request older chats and messages from OnlyFans.');
  const permission = (await calls(page)).find(call => call.type === 'permission');
  expect(permission.request).toEqual({ permissions: ['webRequest'], origins: ['https://onlyfans.com/*'] });
  expect(permission.userGesture).toBe(true);
});

for (const width of [1440, 390]) {
  test(`history handoff checking uses a busy placeholder and no tall empty row at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.addInitScript(() => { location.hash = '#history'; });
    const rendering = renderSurfaceState(page, { ...SURFACE_STATES.connection, hash: undefined, historyChoice: 'choice-A', initialRequestHold: 'ofca.ui.snapshot' });
    await page.waitForFunction(() => typeof window.__releaseInitialRequest === 'function');
    await expect(page.locator('#loading')).toBeHidden();
    await expect(page.locator('#connection')).toBeVisible();
    const status = page.locator('#history-status');
    const state = status.locator('..');
    await expect(state).toHaveAttribute('aria-busy', 'true');
    await expect(status).toBeEmpty();
    const placeholder = await status.evaluate((node) => ({
      content: getComputedStyle(node, '::before').content,
      height: parseFloat(getComputedStyle(node, '::before').height),
      width: parseFloat(getComputedStyle(node, '::before').width),
      lineHeight: parseFloat(getComputedStyle(node.parentElement).lineHeight),
    }));
    expect(placeholder.content).not.toBe('none');
    expect(placeholder.height).toBeLessThanOrEqual(placeholder.lineHeight);
    expect(placeholder.width).toBeGreaterThan(0);
    const rowCopy = await state.evaluate((node) => ({ height: node.getBoundingClientRect().height,
      lineHeight: parseFloat(getComputedStyle(node).lineHeight) }));
    expect(rowCopy.height).toBeLessThanOrEqual(rowCopy.lineHeight * 2 + 1);
    await page.evaluate(() => window.__releaseInitialRequest());
    await rendering;
    await expect(state).not.toHaveAttribute('aria-busy', 'true');
    await expect(status).toHaveText('You turned on message history in the desktop app. The extension needs permission to request older chats and messages from OnlyFans.');
  });
}

for (const [name, state] of [['connection', SURFACE_STATES.connection], ['manage', SURFACE_STATES.manage],
  ['permission_required', { ...SURFACE_STATES.connection, phase: 'permission_required' }]]) {
  test(`options frames show their whole cards (${name})`, async ({ page }) => {
    await renderSurfaceState(page, state);
    await expect(page.locator('#restore-access')).toBeVisible({ visible: name === 'permission_required' });
    for (const width of [1280, 601, 600, 390, 360, 359, 320]) {
      await page.setViewportSize({ width, height: 900 });
      const cut = await page.locator('.options-frame').evaluateAll((frames) => frames.map((frame) => frame.scrollHeight - frame.clientHeight));
      expect(cut, `${width}px`).toEqual([0, 0, 0]);
    }
  });
}

for (const width of [320, 1280]) {
  test(`a delivery gap is readable alongside the desktop action at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await renderSurfaceState(page, { ...SURFACE_STATES.connection, reachable: true, delivery: { missing_message_count: 1 } });
    const button = page.locator('#open-dashboard');
    const status = page.locator('#brain-status');
    await expect(button).toBeVisible();
    await expect(status).toHaveText('Some messages may be missing from the desktop app.');
    const [text, press] = await Promise.all([status.boundingBox(), button.boundingBox()]);
    expect(text.x + text.width <= press.x || press.y + press.height <= text.y, 'the notice and the button never overlap').toBe(true);
  });
}

test('pending delivery gives an action only while there is time to sync', async ({ page }) => {
  const update = delivery => page.evaluate(value => window.__surfaceFixture.change({ delivery: value }), delivery);
  const status = page.locator('#brain-status');
  const now = Date.parse('2026-12-27T13:00:00Z');
  await page.clock.setFixedTime(new Date(now));
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, hash: '', reachable: false,
    transport: 'disconnected', delivery: { pending_entries: 2, pending_expires_at: now + 86_400_000 } });
  await expect(status).toHaveText(/Open the desktop app before .+ to finish syncing\./);
  await expect(page.locator('#open-dashboard')).toBeHidden();
  await expect(page.locator('#open-dashboard')).toBeDisabled();
  await update({ pending_entries: 1, pending_expires_at: now + 30_000, missing_message_count: 1 });
  await expect(status).toHaveText('Open the desktop app now to finish syncing. Some messages may be missing from the desktop app.');
  await update({ pending_entries: 1, pending_expires_at: now + 30_000 });
  await expect(status).toHaveText('Open the desktop app now to finish syncing.');
  await update({ pending_entries: 1, pending_expires_at: now });
  await expect(status).toHaveText('Some messages may be missing from the desktop app.');
  await update({ pending_entries: 0, missing_message_count: 1 });
  await expect(status).toHaveText('Some messages may be missing from the desktop app.');
  await update({ pending_entries: null });
  await expect(status).not.toContainText('missing');
  await page.locator('#open-connection-details').click();
  await expect(page.locator('#pending-count')).toHaveText('Unknown');
  await update({ pending_entries: 0 });
  await expect(page.locator('#pending-count')).toHaveText('0');
});

for (const width of [320, 390, 600]) {
  for (const scale of [1.25, 1.5, 2]) {
    test(`connection details status slots stay fixed at ${width}px and ${scale * 100}% text`, async ({ page }) => {
      await page.setViewportSize({ width, height: 640 });
      await renderSurfaceState(page, { ...SURFACE_STATES.connection, hash: '' });
      await page.evaluate(async (factor) => {
        document.documentElement.style.fontSize = `${parseFloat(getComputedStyle(document.documentElement).fontSize) * factor}px`;
        await document.fonts.ready;
        const sendMessage = chrome.runtime.sendMessage;
        window.__dialogDelivery = {};
        chrome.runtime.sendMessage = async (message) => {
          const response = await sendMessage(message);
          if (message.type === 'ofca.ui.snapshot') Object.assign(response.result.status.delivery, window.__dialogDelivery);
          return response;
        };
      }, scale);
      await page.locator('#open-connection-details').click();
      const dialog = page.locator('#connection-details-dialog');
      await expect(page.locator('#capture-health + .reserved-empty')).toHaveText('Full analytics could not start. Open the desktop app.');
      const boxes = () => dialog.evaluate((node) => [node, ...node.querySelectorAll('h2, dl, dt, dd, p, form, button')]
        .map((element) => {
          const rect = element.getBoundingClientRect();
          return [rect.x, rect.y, rect.width, rect.height];
        }));
      const initial = await boxes();
      const captureStates = [
        [{ startup_error_code: null, capture_drop_counts: {} }, 'No capture issues reported.'],
        [{ startup_error_code: null, capture_drop_counts: { unavailable: Number.MAX_SAFE_INTEGER } },
          `${new Intl.NumberFormat('en-US').format(Number.MAX_SAFE_INTEGER)} updates could not be recorded.`],
        [{ startup_error_code: 'startup_failed', capture_drop_counts: {} },
          'Full analytics could not start. Open the desktop app.'],
        [{ startup_error_code: 'incompatible_ingestion_storage', capture_drop_counts: {} },
          'Your data is still saved here, but this version can’t read it. Use a new browser profile to continue.'],
      ];
      const historyStates = [
        [{ browser_tab_sleeping: false, history_error_code: null }, ''],
        [{ browser_tab_sleeping: false, history_error_code: 'history_unavailable' }, 'Message history needs attention in the desktop app.'],
        [{ browser_tab_sleeping: true, history_error_code: 'history_unavailable' }, 'Your browser paused the creator site. Open the tab to continue.'],
      ];
      for (const [capture, captureText] of captureStates) for (const [history, historyText] of historyStates) {
        for (const pending of [0, 999, Number.MAX_SAFE_INTEGER]) {
          await page.evaluate((delivery) => {
            window.__dialogDelivery = delivery;
            window.__surfaceFixture.change({});
          }, { ...capture, ...history, pending_entries: pending });
          await expect(page.locator('#capture-health')).toHaveText(captureText);
          await expect(page.locator('#history-health')).toHaveText(historyText);
          await expect(dialog).toHaveAccessibleDescription(captureText);
          await expect(page.locator('#pending-count')).toHaveText(capture.startup_error_code === 'incompatible_ingestion_storage'
            ? 'Unknown' : new Intl.NumberFormat('en-US').format(pending));
          expect.soft(await boxes(), JSON.stringify({ capture, history, pending })).toEqual(initial);
        }
      }
      await page.evaluate(() => {
        window.__dialogDelivery = {};
        window.__surfaceFixture.change({});
      });
      await expect(page.locator('#capture-health')).toHaveText('No capture issues reported.');
      await expect(page.locator('#history-health')).toBeEmpty();
      await expect(page.locator('#pending-count')).toHaveText('0');
      expect(await boxes(), 'cleared status').toEqual(initial);
      const closeAction = dialog.getByRole('button', { name: 'Close', exact: true });
      await closeAction.scrollIntoViewIfNeeded();
      const close = await closeAction.boundingBox();
      expect(close.y).toBeGreaterThanOrEqual(0);
      expect(close.y + close.height).toBeLessThanOrEqual(641);
      await closeAction.click();
      await expect(dialog).not.toBeVisible();
    });

    test(`options state slots stay fixed at ${width}px and ${scale * 100}% text`, async ({ page }) => {
      await page.setViewportSize({ width, height: 640 });
      const rendering = renderSurfaceState(page, { ...SURFACE_STATES.connection, hash: '', initialRequestHold: 'ofca.ui.snapshot' });
      await page.waitForFunction(() => typeof window.__releaseInitialRequest === 'function');
      await page.evaluate(async (factor) => {
        document.documentElement.style.fontSize = `${parseFloat(getComputedStyle(document.documentElement).fontSize) * factor}px`;
        await document.fonts.ready;
      }, scale);
      const boxes = () => page.evaluate(() => Object.fromEntries([
        ...document.querySelectorAll('.options-frame, .reserved-status, footer'),
        ...document.querySelectorAll('.options-frame h2, .options-frame h3, .options-frame .settings-row, #open-dashboard, #open-connection-details'),
      ].map((node, index) => {
        const rect = node.getBoundingClientRect();
        return [node.id || `${node.className}:${index}`, [rect.x, rect.y + window.scrollY, rect.width, rect.height]];
      })));
      const loading = await boxes();
      for (const id of ['capture', 'connection', 'data']) await expect(page.locator(`#${id}`)).toBeHidden();
      await page.evaluate(() => window.__releaseInitialRequest());
      await rendering;
      await expect(page.locator('#analysis-status')).toHaveText('Ready');
      const loaded = await boxes();
      expect.soft(loaded, 'loading to loaded').toEqual(loading);
      await page.evaluate(() => window.__surfaceFixture.change({ reachable: false }));
      await expect(page.locator('#delivery-status')).toHaveText('Connection not confirmed');
      expect.soft(await boxes(), 'connection loss').toEqual(loaded);
      await page.evaluate(() => window.__surfaceFixture.change({ reachable: true }));
      await expect(page.locator('#analysis-status')).toHaveText('Ready');
      expect.soft(await boxes(), 'reconnection').toEqual(loaded);
      await page.evaluate(() => window.__surfaceFixture.change({ runtimeUnavailable: true }));
      await expect(page.locator('#runtime-unavailable')).toBeVisible();
      expect.soft(await boxes(), 'runtime unavailable').toEqual(loaded);
      await page.evaluate(() => window.__surfaceFixture.change({ runtimeUnavailable: false }));
      await expect(page.locator('#analysis-status')).toHaveText('Ready');
      expect.soft(await boxes(), 'runtime recovered').toEqual(loaded);
    });

    for (const surface of ['setup', 'options']) {
      test(`${surface} real feedback keeps task controls anchored at ${width}px and ${scale * 100}% text`, async ({ page }) => {
        await page.setViewportSize({ width, height: 640 });
        await renderSurfaceState(page, surface === 'setup' ? SURFACE_STATES.activation_required : SURFACE_STATES.manage);
        await page.evaluate((factor) => {
          document.documentElement.style.fontSize = `${parseFloat(getComputedStyle(document.documentElement).fontSize) * factor}px`;
        }, scale);
        const sources = ['../ui/actions.mts', '../ui/surface-client.mts', '../setup.mts']
          .map((name) => readFileSync(new URL(name, import.meta.url), 'utf8')).join('\n');
        const messages = [...sources.matchAll(/new NoticeError\('([^']+)'\)/gu)].map((match) => match[1]);
        messages.push('That did not complete. Try again.', 'The desktop connection has been removed.', 'Check both boxes to continue.');
        const layout = () => page.evaluate(() => {
          const slot = document.querySelector('.reserved-status');
          const following = document.querySelector('nav.menu') || document.querySelector('footer');
          const rect = following.getBoundingClientRect();
          const feedback = slot.querySelector('.feedback');
          const action = document.querySelector('#open-desktop')?.getBoundingClientRect();
          return { slot: slot.getBoundingClientRect().toJSON(), feedback: feedback.getBoundingClientRect().toJSON(),
            action: action && [action.x, action.y + window.scrollY, action.width, action.height],
            slotLineHeight: parseFloat(getComputedStyle(slot).lineHeight),
            following: [rect.x, rect.y + window.scrollY, rect.width, rect.height] };
        });
        const empty = await layout();
        if (surface === 'setup') expect(empty.slot.height).toBeLessThanOrEqual(empty.slotLineHeight);
        for (const [index, message] of messages.entries()) {
          await page.locator('#feedback').evaluate((node, value) => { node.textContent = value; }, message);
          const filled = await layout();
          if (surface === 'setup') {
            expect.soft(filled.action, `message ${index}`).toEqual(empty.action);
            expect.soft(filled.following[1], `message ${index}`).toBeGreaterThanOrEqual(empty.following[1]);
            expect.soft(filled.following[1], `message ${index}`).toBeGreaterThanOrEqual(filled.slot.bottom);
          } else {
            expect.soft(filled.following, `message ${index}`).toEqual(empty.following);
            expect.soft(filled.slot.height, `message ${index}`).toBe(empty.slot.height);
          }
          expect.soft(filled.feedback.bottom, `message ${index}`).toBeLessThanOrEqual(filled.slot.bottom + 1);
          await page.locator('#feedback').evaluate((node) => { node.textContent = ''; });
          expect.soft((await layout()).following, `cleared ${index}`).toEqual(empty.following);
        }
      });
    }

    test(`options controls use page scrolling at ${width}px and ${scale * 100}% text`, async ({ page }) => {
      await page.setViewportSize({ width, height: 640 });
      await renderSurfaceState(page, SURFACE_STATES.connection);
      await page.evaluate((factor) => {
        document.documentElement.style.fontSize = `${parseFloat(getComputedStyle(document.documentElement).fontSize) * factor}px`;
      }, scale);
      const frames = page.locator('.options-frame');
      const frameLayout = await frames.evaluateAll((elements) => elements.map((frame) => ({
        overflow: getComputedStyle(frame).overflowY,
        excess: frame.scrollHeight - frame.clientHeight,
      })));
      expect(frameLayout, `${width}px at ${scale * 100}%`).toEqual([
        { overflow: 'auto', excess: 0 },
        { overflow: 'auto', excess: 0 },
        { overflow: 'auto', excess: 0 },
      ]);
      const unfilled = await frames.evaluateAll((elements) => elements.map((frame) =>
        frame.getBoundingClientRect().height - parseFloat(getComputedStyle(frame).paddingBottom)
          - frame.querySelector(':scope > section').getBoundingClientRect().height));
      expect(unfilled.every((gap) => Math.abs(gap) < 1), `${width}px at ${scale * 100}%: ${unfilled}`).toBe(true);
      const controls = frames.locator('button:visible');
      expect(await controls.count()).toBeGreaterThan(0);
      for (const control of await controls.all()) {
        await control.scrollIntoViewIfNeeded();
        const bounds = await control.boundingBox();
        expect(bounds.y, await control.getAttribute('id')).toBeGreaterThanOrEqual(0);
        expect(bounds.y + bounds.height, await control.getAttribute('id')).toBeLessThanOrEqual(641);
      }
      expect(await page.evaluate(() => window.scrollY)).toBeGreaterThan(0);
      const frameTops = () => frames.evaluateAll((elements) => elements.map((frame) => frame.getBoundingClientRect().top + window.scrollY));
      const before = await frameTops();
      await page.evaluate(() => window.__surfaceFixture.change({ phase: 'permission_required' }));
      const restoreAccess = page.locator('#restore-access');
      await expect(restoreAccess).toBeVisible();
      expect(await frameTops()).toEqual(before);
      await restoreAccess.scrollIntoViewIfNeeded();
      const restoreBounds = await restoreAccess.boundingBox();
      expect(restoreBounds.y).toBeGreaterThanOrEqual(0);
      expect(restoreBounds.y + restoreBounds.height).toBeLessThanOrEqual(641);
    });

    for (const surface of ['setup', 'options']) {
      test(`${surface} feedback stays clear of the following content at ${width}px and ${scale * 100}% text`, async ({ page }) => {
        await page.setViewportSize({ width, height: 640 });
        const state = surface === 'setup' ? SURFACE_STATES.activation_required : SURFACE_STATES.manage;
        await renderSurfaceState(page, state);
        await page.evaluate((factor) => {
          document.documentElement.style.fontSize = `${parseFloat(getComputedStyle(document.documentElement).fontSize) * factor}px`;
        }, scale);
        const layout = () => page.evaluate(() => {
          const status = document.querySelector('.reserved-status');
          const feedback = status.querySelector('.feedback');
          const following = document.querySelector('body[data-surface="options"] footer')
            || document.querySelector('body[data-surface="setup"] footer');
          return {
            status: status.getBoundingClientRect().toJSON(),
            feedback: feedback.getBoundingClientRect().toJSON(),
            following: following.getBoundingClientRect().toJSON(),
            lineHeight: parseFloat(getComputedStyle(feedback).lineHeight),
            fontSize: parseFloat(getComputedStyle(feedback).fontSize),
          };
        });
        const empty = await layout();
        await page.locator('#feedback').evaluate((element) => { element.innerHTML = 'Status ready.<br>Try again.'; });
        const filled = await layout();
        expect(filled.lineHeight).toBeGreaterThanOrEqual(filled.fontSize * 1.4);
        expect(filled.feedback.height).toBeGreaterThanOrEqual(filled.lineHeight * 2 - 1);
        expect(filled.status.bottom).toBeGreaterThanOrEqual(filled.feedback.bottom - 1);
        expect(filled.following.top).toBeGreaterThanOrEqual(filled.feedback.bottom - 1);
        if (surface === 'setup') expect(filled.status.top).toBe(empty.status.top);
        else expect(filled.following.top).toBeCloseTo(empty.following.top, 0);
      });
    }
  }
}

for (const width of [1280, 390, 320]) {
  for (const state of ['manage', 'connection']) {
    test(`options notice band holds the loading line at ${width}px and the visible frames keep their place in ${state}`, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 });
      const rendering = renderSurfaceState(page, { ...SURFACE_STATES[state], initialRequestHold: 'ofca.ui.snapshot' });
      await page.waitForFunction(() => typeof window.__releaseInitialRequest === 'function');
      await expect(page.locator('#loading')).toBeVisible();
      const band = await page.locator('.reserved-notice').boundingBox();
      const loading = await page.locator('#loading').boundingBox();
      expect(Math.abs(loading.y - band.y)).toBeLessThan(0.5);
      expect(Math.abs(loading.height - band.height)).toBeLessThan(0.5);
      const frameTops = () => page.locator('.options-frame:visible').evaluateAll((frames) => frames.map((frame) => frame.getBoundingClientRect().top + window.scrollY));
      const before = await frameTops();
      await page.evaluate(() => window.__releaseInitialRequest());
      await rendering;
      await expect(page.locator('#loading')).toBeHidden();
      expect(before).toHaveLength(3);
      expect(await frameTops()).toEqual(before);
    });
  }
}

test('only the admitted task presents Full consent and permission actions', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.software_activation, browserTask: true });
  await expect(page.locator('#setup-progress')).toHaveCount(0);
  await expect(page.locator('#pre-mode')).toBeVisible();
  await page.locator('#terms-accepted').check();
  await page.locator('#risk-acknowledged').check();
  await page.locator('#enable-full').click();
  await expect(page.locator('#journey-title')).toHaveText('Browser access is ready');
  await expect(page.locator('#pairing-code')).toHaveCount(0);
  expect((await calls(page)).some(call => call.type === 'pair')).toBe(false);
});

test('activation changes leave Full continuation in the desktop app', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.activation_required);
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await page.evaluate(() => window.__surfaceFixture.change({ commercial: 'active', ready: true }));
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await expect(page.locator('#open-desktop')).toBeEnabled();
  await expect(page.locator('#setup-progress, #pairing-code')).toHaveCount(0);
  expect((await calls(page)).some(call => call.type === 'retry_readiness')).toBe(false);
});

test('blocked analysis offers the desktop app without a competing repair workflow', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.activation_active);
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await expect(page.locator('#open-desktop')).toBeEnabled();
  await expect(page.locator('#journey-card')).toBeHidden();
});

test('a failed workspace command reports the failure without a generic retry instruction', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.full_ready);
  await page.evaluate(() => {
    const send = chrome.runtime.sendMessage;
    chrome.runtime.sendMessage = async (message) => message.type === 'ofca.ui.open-surface'
      ? { ok: false } : send(message);
  });
  await page.locator('#open-connection').click();
  await expect(page.locator('#feedback')).toHaveText('That did not complete.');
});

test('unavailable workspace activation keeps its connection route and never offers a retry', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.full_ready, commercial: 'unavailable', ready: false });
  await expect(page.locator('#desktop-entry')).toHaveAttribute('data-journey-state', 'activation_unavailable');
  await expect(page.locator('#desktop-entry-title')).toHaveText('Can’t check Full analytics right now');
  await expect(page.locator('#desktop-status')).toHaveText('Connected');
  await expect(page.getByRole('button', { name: 'Check again', exact: true })).toHaveCount(0);
  await expect(page.locator('#desktop-entry')).toBeVisible();
  await page.locator('#open-connection').click();
  expect((await calls(page)).filter(call => call.type === 'ofca.ui.open-surface')).toEqual([
    { type: 'ofca.ui.open-surface', surface: 'options', section: 'connection' },
  ]);
});

test('workspace readiness follows connection loss without leaving a stale ready claim', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.full_ready);
  await expect(page.locator('#ready-details')).toBeVisible();
  await expect(page.locator('#desktop-status')).toHaveText('Connected');
  await expect(page.locator('#desktop-entry')).toHaveAttribute('data-journey-state', 'full_ready');
  await expect(page.locator('#desktop-entry-title')).toHaveText('Full analytics is on');
  await expect(page.locator('#desktop-entry-body')).toHaveText('Insights appear in the desktop app.');
  await page.evaluate(() => {
    window.__surfaceFixture.change({ reachable: false });
    window.dispatchEvent(new Event('focus'));
  });
  await expect(page.locator('#desktop-entry')).toHaveAttribute('data-journey-state', 'desktop_app_unavailable');
  await expect(page.locator('#desktop-entry-title')).toHaveText('Connection not confirmed');
  await expect(page.locator('#desktop-status')).toBeEmpty();
  await expect(page.locator('#desktop-entry-body')).toHaveText('Open the desktop app to finish connecting.');
  await page.evaluate(() => window.__surfaceFixture.change({ paired: false }));
  await expect(page.locator('#desktop-status')).toHaveText('Not connected');
  await expect(page.locator('#desktop-entry')).toHaveAttribute('data-journey-state', 'desktop_app_needed');
  await expect(page.locator('#desktop-entry-title')).not.toHaveText('Full analytics is on');
});

test('settings opens only configured support destinations on request', async ({ page }) => {
  const supportChannels = { telegram: 'https://chat.example.com/support', tiktok: 'http://example.com/', unknown: 'https://other.example.com/' };
  await renderSurfaceState(page, { ...SURFACE_STATES.manage, supportChannels });
  const links = page.locator('#support a');
  await expect(links).toHaveCount(1);
  await expect(links).toHaveText('Telegram');
  await expect(links).toHaveAttribute('href', supportChannels.telegram);
  await expect(links).toHaveAttribute('target', '_blank');
  await expect(links).toHaveAttribute('rel', 'noopener noreferrer');
  expect(page.context().pages()).toHaveLength(1);
});

test('setup sends an incomplete deletion to Settings instead of suggesting a reload', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.start_choice, deletePending: true });
  await expect(page.locator('#runtime-title')).toHaveText('Some extension data may remain');
  await expect(page.locator('#runtime-body')).toHaveText('Open Settings to retry deletion.');
  await expect(page.locator('#runtime-retry')).toBeHidden();
  await page.locator('#open-options').click();
  expect(await calls(page)).toContainEqual({ type: 'ofca.ui.open-surface', surface: 'options', section: '' });
});

test('settings can retry incomplete deletion after reload without another confirmation', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.manage, deleteFailed: true });
  await expect(page.locator('#support')).toBeHidden();
  await page.locator('#delete-local-data').click();
  await expect(page.locator('#confirm-body')).toContainText('Messages the desktop app hasn’t saved may be lost.');
  await page.keyboard.press('Escape');
  await expect(page.locator('#delete-local-data')).toBeFocused();
  await page.locator('#delete-local-data').click();
  await page.locator('#confirm-action').click();
  await expect(page.locator('#retry-deletion')).toBeVisible();
  await expect(page.locator('#feedback')).not.toHaveText('Extension data deleted.');
  await expect(page.locator('#capture')).toBeHidden();
  const next = await page.context().newPage();
  try {
    await renderSurfaceState(next, { ...SURFACE_STATES.manage, deletePending: true });
    await expect(next.locator('#delete-warning')).toBeFocused();
    await next.locator('#retry-deletion').click();
    await expect(next.locator('#feedback')).toHaveText('Extension data deleted.');
    await expect(next.locator('#retry-deletion')).toBeHidden();
    expect((await calls(next)).filter(item => item.type === 'ofca.ui.delete-local-data'))
      .toEqual([{ type: 'ofca.ui.delete-local-data', retry: true }]);
  } finally { await next.close(); }
});

test('settings clear names all accounts and leaves Preview enabled', async ({ page }) => {
  await renderSurfaceState(page, SURFACE_STATES.manage);
  await expect(page.locator('.settings-row').filter({ has: page.locator('#clear-preview') })).toContainText('every creator account in this browser profile');
  await page.locator('#clear-preview').click();
  await expect(page.locator('#feedback')).toHaveText('Preview counts cleared.');
  await expect(page.locator('#mode-label')).toHaveText('Preview on');
  expect((await calls(page)).filter(item => item.type === 'ofca.ui.clear-preview')).toHaveLength(1);
});

for (const popup of [true, false]) {
  test(`history permission closes only the recorded handoff popup (popup=${popup})`, async ({ page }) => {
    await renderSurfaceState(page, { ...SURFACE_STATES.connection, historyChoice: 'choice-A', hash: 'history', handoffPopup: popup });
    await page.evaluate(() => chrome.storage.session.set({ desktop_handoff_window_v1: { window_id: 12, url: location.href } }));
    const closes = async () => (await calls(page)).filter(item => item.type === 'close-window');
    expect(await closes()).toEqual([]);
    await page.locator('#history').click();
    await expect(page.locator('#history-status')).toHaveText('Browser access allowed.');
    if (popup) await expect.poll(closes).toEqual([{ type: 'close-window', id: 12 }]);
    await page.evaluate(() => window.__surfaceFixture.change({ ready: false }));
    await expect(page.locator('#history')).toBeHidden();
    expect(await closes()).toHaveLength(popup ? 1 : 0);
  });
}

test('settings never reports a lost removal reply as confirmed', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.manage, lostResponse: 'ofca.ui.transition' });
  await page.locator('#revoke').click();
  await expect(page.locator('#confirm-title')).toHaveText('Remove browser access to OnlyFans?');
  await page.locator('#confirm-action').click();
  await expect(page.locator('#feedback')).toHaveText('We couldn’t confirm the change. Check Settings before trying again.');
  await expect(page.locator('#site-access')).toHaveText('Not allowed');
  await expect(page.locator('#revoke')).toBeHidden();
  expect((await calls(page)).filter(item => item.type === 'ofca.ui.transition'))
    .toEqual([{ type: 'ofca.ui.transition', mode: 'revoked' }]);
});

test('settings can remove access left behind while analytics is off', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.manage, mode: 'revoked', historyPermission: true });
  await expect(page.locator('#mode-label')).toHaveText('Analytics is off');
  await expect(page.locator('#site-access')).toHaveText('Allowed');
  await page.locator('#revoke').click();
  await page.locator('#confirm-action').click();
  await expect(page.locator('#feedback')).toHaveText('Browser access removed.');
  await expect(page.locator('#site-access')).toHaveText('Not allowed');
  await expect(page.locator('#history-status')).toHaveText('Browser access not allowed.');
});

test('settings identifies and removes a remaining message history permission', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  await renderSurfaceState(page, { ...SURFACE_STATES.manage, mode: 'revoked', permissionGranted: false, historyPermission: true });
  await expect(page.locator('#site-access')).toContainText('Message history permission is still granted.');
  await expect(page.locator('#history-status')).toHaveText('Site access is required.');
  await page.getByRole('button', { name: 'Remove browser access' }).click();
  await expect(page.locator('#confirm-body')).toContainText('site and message history permissions');
  await page.locator('#confirm-action').click();
  await expect(page.locator('#feedback')).toHaveText('Browser access removed.');
  await expect(page.locator('#revoke')).toBeHidden();
});

test('turning off analytics with no permissions does not claim to remove access', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.manage, phase: 'permission_required', permissionGranted: false });
  await page.getByRole('button', { name: 'Turn off analytics' }).click();
  await expect(page.locator('#confirm-title')).toHaveText('Turn off analytics?');
  await page.locator('#confirm-action').click();
  await expect(page.locator('#feedback')).toHaveText('Analytics turned off.');
});

test('the history handoff needs both permissions before it can return', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, historyChoice: 'choice-A', hash: 'history',
    permissionGranted: false, historyPermission: true, permissionOutcome: 'granted' });
  await expect(page.locator('#history')).toBeVisible();
  expect((await calls(page)).some(item => item.type === 'close-window')).toBe(false);
  await page.locator('#history').click();
  await expect(page.locator('#history-status')).toHaveText('Browser access allowed.');
  expect((await calls(page)).filter(item => item.type === 'permission')).toHaveLength(1);
});

test('settings explain when Preview does not need the desktop and show the connection in Full', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.manage, reachable: false, pairing: 'unavailable' });
  const connection = page.locator('#delivery-status');
  await expect(connection).toHaveText('Not needed for Preview');
  await expect(page.locator('#brain-status')).toBeEmpty();
  await page.evaluate(() => window.__surfaceFixture.change({ mode: 'paused', resume: 'preview' }));
  await expect(page.locator('#mode-label')).toHaveText('Analytics paused');
  await expect(connection).toHaveText('Not needed for Preview');
  await page.evaluate(state => window.__surfaceFixture.change(state, true), SURFACE_STATES.connection);
  await expect(connection).toBeVisible();
  await expect(connection).toHaveText('Connected');
});

test('settings disconnects the browser without removing site access or deleting data', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, reachable: false });
  await expect(page.locator('#open-dashboard')).toBeHidden();
  await expect(page.locator('#manage-desktop-data')).toBeHidden();
  await page.locator('#forget-companion').click();
  await expect(page.locator('#confirm-title')).toHaveText('Forget the desktop app?');
  await page.locator('#confirm-action').click();
  await expect(page.locator('#feedback')).toHaveText('This browser is disconnected from the desktop app.');
  await expect(page.locator('#delivery-status')).toHaveText('Not connected');
  await expect(page.locator('#site-access')).toHaveText('Allowed');
  expect((await calls(page)).filter(item => ['ofca.ui.transition', 'ofca.ui.delete-local-data'].includes(item.type))).toEqual([]);
});

for (const granted of [true, false]) {
  test(`history handoff returns to settings after permission response (granted=${granted})`, async ({ page }) => {
    await renderSurfaceState(page, { ...SURFACE_STATES.connection, historyChoice: 'choice-A', hash: 'history', permissionGranted: granted });
    await page.locator('#history').click();
    await expect(page.locator(granted ? '#history-status' : '#feedback')).toContainText(granted ? 'Browser access allowed.' : 'not allowed');
    await page.getByRole('link', { name: 'Go to Settings' }).click();
    await expect(page.locator('#capture')).toBeVisible();
    await expect(page.locator('#data')).toBeVisible();
    await expect(page.locator('#history-settings')).toBeHidden();
    expect((await calls(page)).filter(item => item.type === 'permission')).toHaveLength(1);
    expect((await calls(page)).some(item => item.type === 'close-window')).toBe(false);
  });
}

test('settings explains a saved connection waiting for the account after a restart', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, phase: 'identity', reachable: false, transport: 'disconnected', ...observing('missing') });
  await expect(page.locator('#mode-label')).toHaveText('Not connected');
  await expect(page.locator('#brain-status')).toHaveText('The app doesn’t see your OnlyFans account.');
  await page.evaluate(() => {
    window.__surfaceFixture.change({ phase: 'full', reachable: true, transport: 'authenticated' });
    window.dispatchEvent(new Event('focus'));
  });
  await expect(page.locator('#delivery-status')).toHaveText('Connected');
  await expect(page.locator('#mode-label')).toHaveText('Full analytics');
  await expect(page.locator('#brain-status')).toBeEmpty();
});

for (const width of [1100, 577, 576, 520, 513, 390, 320]) test(`settings opens OnlyFans from the row that names what is missing, ${width}`, async ({ page }) => {
  await page.setViewportSize({ width, height: 900 });
  await renderSurfaceState(page, { ...SURFACE_STATES.connection, phase: 'identity', reachable: false, transport: 'disconnected', ...observing('missing') });
  const button = page.locator('#open-dashboard');
  const places = () => page.locator('.options-frame, .options-frame h2, .options-frame h3, .settings-row, footer').evaluateAll(nodes => nodes
    .map(node => node.getBoundingClientRect()).map(({ left, top, width: across, height }) => [left, top + window.scrollY, across, height]));
  const start = await places();
  // Beside the button the sentence stays centred. Below the button its last line stays.
  const line = () => page.locator('#brain-status').evaluate(node => {
    const range = document.createRange();
    range.selectNodeContents(node);
    const { top, bottom } = range.getBoundingClientRect();
    return (window.innerWidth > 576 ? (top + bottom) / 2 : bottom) + window.scrollY;
  });
  const startLine = await line();
  const online = { phase: 'full', reachable: true, transport: 'authenticated', delivery: {} };
  const pending_expires_at = Date.now() + 3_600_000;
  for (const [change, sentence, label] of [
    ...accountWords.map(([account, title, , press]) => [observing(account), press ? `${title}.` : title, press]),
    [observing('known'), 'Open the desktop app on this computer.', null],
    [{ pairing: 'desktop_update_needed' }, 'Update the desktop app on this computer.', null],
    [{ pairing: 'paired', delivery: { pending_expires_at } }, /^Open the desktop app before .+ to finish syncing\.$/, null],
    [{ delivery: { pending_expires_at, missing_message_count: 2 } }, /to finish syncing\. Some messages may be missing from the desktop app\.$/, null],
    [online, '', 'Open desktop app'],
    [{ delivery: { missing_message_count: 2 } }, 'Some messages may be missing from the desktop app.', 'Open desktop app'],
  ]) {
    await page.evaluate(value => window.__surfaceFixture.change(value), change);
    await expect(page.locator('#brain-status')).toHaveText(sentence);
    await expect(button).toBeVisible({ visible: label !== null });
    expect.soft(await places(), String(sentence)).toEqual(start);
    if (sentence) expect.soft(await line(), String(sentence)).toBeCloseTo(startLine, 0);
    if (label === null) continue;
    await expect(button).toHaveText(label);
    if (!sentence) continue;
    const [text, press] = await Promise.all([page.locator('#brain-status').boundingBox(), button.boundingBox()]);
    expect(text.x + text.width <= press.x || press.y + press.height <= text.y).toBe(true);
    if (label !== 'Open desktop app') await button.click();
  }
  await expect.poll(() => reviewActions(page)).toEqual(Array(3).fill({ type: 'ofca.ui.reopen-background-tab' }));
});

test('settings reports a live desktop control connection while Full is paused', async ({ page }) => {
  await renderSurfaceState(page, { ...SURFACE_STATES.connection_desktop_controlled, mode: 'paused', resume: 'full', transport: 'disconnected' });
  await expect(page.locator('#delivery-status')).toHaveText('Connected');
  await expect(page.locator('#analysis-status')).toHaveText('Paused');
  await expect(page.locator('#brain-status')).toBeEmpty();
  await expect(page.locator('#open-dashboard')).toBeEnabled();
});
