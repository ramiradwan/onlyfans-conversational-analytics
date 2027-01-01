import assert from 'node:assert/strict';
import { assertNumericTypography, repeatedWords } from './appearance-contracts.mjs';
import { randomUUID } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { after, before, test } from 'node:test';
import { chromium } from 'playwright';
import { FIXED_NOW, startHarness } from './capture.mjs';
import { auditScrolling, installWatcher, readWatcher } from './shift-watcher.mjs';
import { renderSurfaceState, SURFACE_STATES } from '../../extension/qualification/surface-fixtures.mjs';
import { openActivationReview, publishActivation } from './desktop-decision-fixtures.mjs';
import { FAN_CARD_SCREENS, failFanCard, fanCard, mendFanCard, prepareFanCard, showFanCard } from './fan-card-fixtures.mjs';
import { checkReadingPositions, measureDashboardMismatch, measureFindingsStates, measureOfferPrice } from './review-contracts.mjs';
import { checkAllTopics, prepareFindings } from './screen-matrix.mjs';

let browser, harness;
before(async () => { browser = await chromium.launch(); harness = await startHarness(); });
after(async () => { await browser?.close(); harness?.vite.kill(); });
const settle = (page) => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));

test('parallel visual harnesses use separate Vite dependency caches', async () => {
  const second = await startHarness();
  try {
    const dependencyPath = async ({ base }) => {
      const response = await fetch(new URL('/src/story-only/VisualHarness.tsx', base));
      assert.equal(response.status, 200);
      const match = (await response.text()).match(/"([^"]+\/deps\/react-dom_client\.js)\?/u);
      assert(match, 'The harness entry must import the optimized React dependency');
      return new URL(match[1], base).pathname;
    };
    const [firstPath, secondPath] = await Promise.all([dependencyPath(harness), dependencyPath(second)]);
    assert.notEqual(firstPath, secondPath, 'Concurrent Vite servers share an optimizer cache');
  } finally {
    second.vite.kill();
  }
});

for (const mode of ['light', 'dark']) for (const reducedMotion of ['reduce', 'no-preference']) {
  for (const [width, height] of [[1440, 900], [390, 844], [320, 900]]) {
    test(`first and seen findings copy fits at ${width} in ${mode} with motion ${reducedMotion}`, async () => {
      const viewport = { width, height };
      const page = await browser.newPage({ viewport, colorScheme: mode, reducedMotion, locale: 'en-US', timezoneId: 'UTC' });
      try {
        await prepareFindings(page, true);
        await measureFindingsStates(page, harness.base, mode, viewport);
      } finally { await page.close(); }
    });
  }
}

for (const mode of ['light', 'dark']) for (const scale of [1, 1.5]) {
  test(`native window controls and compact Settings fit 640x480 in ${mode} at ${scale}x text`, async () => {
    const context = await browser.newContext({ viewport: { width: 640, height: 480 }, colorScheme: mode,
      reducedMotion: 'reduce', deviceScaleFactor: scale });
    try {
      const frame = await readFile(new URL('../../desktop/window-frame.js', import.meta.url), 'utf8');
      await context.addInitScript({ content: 'window.__TAURI__ = {core: {invoke: async () => false}};\n' + frame });
      // Intercept the exact native origin without starting or using a local Brain.
      await context.route('http://bridge.localhost:17871/**', async route => {
        const url = new URL(route.request().url());
        const path = url.pathname === '/' ? '/visual-harness.html' : url.pathname;
        await route.fulfill({ response: await route.fetch({ url: new URL(path + url.search, harness.base).href }) });
      });
      const page = await context.newPage();
      await page.goto(`http://bridge.localhost:17871/?workspace=settings&state=populated&mode=${mode}`);
      await page.waitForFunction(() => window.__workspaceFixture);
      await page.evaluate(async factor => { await document.fonts.ready; document.documentElement.style.fontSize = `${16 * factor}px`; }, scale);
      await page.getByRole('heading', { name: 'Stored messages', exact: true }).waitFor();
      await page.waitForTimeout(250);
      const controls = await page.locator('desktop-window-controls button').evaluateAll(nodes => nodes.map(node => {
        const bounds = node.getBoundingClientRect();
        return { label: node.getAttribute('aria-label'), x: bounds.x, y: bounds.y, right: bounds.right, bottom: bounds.bottom };
      }));
      assert.deepEqual(controls.map(control => control.label), ['Minimize', 'Maximize', 'Close window']);
      assert(controls.every(control => control.x >= 0 && control.y >= 0 && control.right <= 640 && control.bottom <= 480));
      const measure = () => page.locator('#full-analytics').evaluate(node => node.getBoundingClientRect().y);
      const baseline = await measure();
      await page.evaluate(() => window.__workspaceFixture.browser({ capture: 'paused' }));
      await settle(page);
      assert.equal(await measure(), baseline, 'A capture-status push must not move the next section');
      await page.evaluate(() => window.__workspaceFixture.disconnected());
      await settle(page);
      assert.equal(await measure(), baseline, 'A connection-status push must not move the next section');
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    } finally { await context.close(); }
  });
}

for (const painted of [false, true]) test(`the region watcher ${painted ? 'rejects a painted' : 'ignores an unpainted'} intermediate layout`, async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 900 } });
  try {
    await installWatcher(page, { requiredRegions: ['task'] });
    await page.goto('data:text/html,<main data-reserved-region="task" style="width:280px"><div data-region-content>Setup</div></main>');
    await settle(page);
    await page.evaluate(async painted => {
      const task = document.querySelector('main');
      task.style.marginTop = '20px';
      task.firstElementChild.style.width = '600px';
      if (painted) await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      task.style.marginTop = '';
      task.firstElementChild.style.width = '';
    }, painted);
    await settle(page);
    const { failures } = await readWatcher(page);
    if (painted) {
      assert(failures.includes('task: moved or resized'), 'Movement visible for a browser frame must be caught');
      assert(failures.includes('task: overflow'), 'Overflow visible for a browser frame must be caught');
    } else assert.deepEqual(failures, []);
  } finally { await page.close(); }
});

for (const width of [320, 390, 1440]) for (const fontScale of [1, 2]) for (const group of [
  { requirement: 'activation', states: ['activation_checking', 'activation_required', 'activation_unavailable', 'activation_checking'] },
  { requirement: 'pairing', states: ['pairing_waiting', 'pairing_failed', 'pairing_waiting', 'desktop_update_needed', 'pairing_waiting'] },
  { requirement: 'desktop-connection', states: ['desktop_app_needed', 'desktop_app_unavailable', 'full_disconnected', 'desktop_app_needed'] },
]) test(`passive ${group.requirement} updates preserve setup at ${width} and ${fontScale}x text`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce' });
  try {
    await installWatcher(page, { requiredRegions: ['extension-stage', 'surface-feedback'], taskTransitions: true });
    await page.addInitScript(fontScale => { new MutationObserver(() => {
      if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = `${16 * fontScale}px`;
    }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await renderSurfaceState(page, SURFACE_STATES[group.states[0]]); await settle(page);
    await page.locator('#desktop-entry-title').focus();
    const focus = await page.evaluate(() => document.activeElement.id);
    assert.equal(focus, 'desktop-entry-title');
    for (const name of group.states.slice(1)) {
      await page.evaluate(state => window.__surfaceFixture.change(state, true), name === 'full_disconnected'
        ? { ...SURFACE_STATES.full_unavailable, transport: 'disconnected' } : SURFACE_STATES[name]);
      await settle(page);
      assert.equal(await page.locator('main').getAttribute('data-requirement'), 'desktop-handoff');
      assert.equal(await page.evaluate(() => document.activeElement.id), focus, 'A passive status change cannot steal focus');
    }
    assert.deepEqual((await readWatcher(page)).failures, []);
  } finally { await page.close(); }
});

for (const width of [320, 390, 1440]) for (const fontScale of [1, 2]) {
  test(`the desktop card keeps its buttons in place when the app needs an update at ${width} and ${fontScale}x text`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce' });
    try {
      const state = pairing => ({ ...SURFACE_STATES.desktop_update_needed, pairing });
      await renderSurfaceState(page, state('pairing'));
      await page.evaluate(size => { document.documentElement.style.fontSize = size; }, `${16 * fontScale}px`);
      const buttons = [];
      for (const pairing of ['pairing', 'pairing_failed', 'desktop_update_needed']) {
        await page.evaluate(next => window.__surfaceFixture.change(next, true), state(pairing));
        await settle(page);
        buttons.push(await page.locator('#desktop-entry button:visible').evaluateAll(nodes => nodes.map(node => {
          const { x, y, width, height } = node.getBoundingClientRect();
          return [node.id, x + scrollX, y + scrollY, width, height];
        })));
      }
      assert(buttons[0].length > 2, 'The rows below the two actions must be measured as well');
      assert.deepEqual(buttons[1], buttons[0]);
      assert.deepEqual(buttons[2], buttons[0]);
    } finally { await page.close(); }
  });
}

for (const width of [320, 1280]) for (const [state, review] of [
  [{ ...SURFACE_STATES.software_activation, fullIntent: true, browserTask: true }, 'initial review'],
  [SURFACE_STATES.full_review, 'Preview upgrade'],
]) test(`approved copy sections sit under the ${review} title at ${width}`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 } });
  try {
    await renderSurfaceState(page, state);
    const questions = await page.locator('#start-disclosure h3:visible').evaluateAll(nodes => {
      const title = document.getElementById('activation-title');
      return nodes.map(node => ({
        underTitle: parseFloat(getComputedStyle(node).fontSize) < parseFloat(getComputedStyle(title).fontSize),
        icon: Boolean(node.querySelector('.onboarding-icon')?.getClientRects().length),
        answer: node.nextElementSibling.tagName,
        gap: node.nextElementSibling.getBoundingClientRect().top - node.getBoundingClientRect().bottom,
      }));
    });
    assert.equal(questions.length, 3);
    await page.locator('#review-details').click();
    const levels = await page.locator('#mode-details:modal').evaluate(dialog => {
      const size = node => parseFloat(getComputedStyle(node).fontSize);
      const top = node => node.getBoundingClientRect().top, bottom = node => node.getBoundingClientRect().bottom;
      const heading = dialog.querySelector('form h2');
      const content = [...dialog.querySelectorAll('.points > :is(h2, p)')].filter(node => node.getClientRects().length);
      const sections = content.filter(node => node.matches('h2'));
      const copy = sections[0].nextElementSibling;
      return { title: size(heading), labels: sections.map(node => node.textContent), sizes: sections.map(size),
        paragraph: top(copy.nextElementSibling) - bottom(copy),
        below: sections.map(node => top(node.nextElementSibling) - bottom(node)),
        above: sections.slice(1).map(node => top(node) - bottom(content[content.indexOf(node) - 1])) };
    });
    assert(questions.every(row => row.underTitle && row.icon && row.answer === 'P' && row.gap >= 0 && row.gap < levels.paragraph));
    assert.deepEqual(levels.labels, ['Full analytics', 'In both modes', 'Separate choices']);
    assert(levels.sizes.every(size => size < levels.title), 'Approved copy headings must sit under the title');
    assert(levels.below.every(gap => gap < levels.paragraph), 'A section heading must sit closer to its copy than paragraphs do');
    assert(levels.above.length && levels.above.every(gap => gap > levels.paragraph), 'A new section must start further away than the next paragraph');
  } finally { await page.close(); }
});

const workspaceBoxes = (page, selectors) => page.evaluate((selectors) => selectors.map((selector) => {
  const { top, bottom } = document.querySelector(selector).getBoundingClientRect();
  return `${selector} ${top + scrollY}-${bottom + scrollY}`;
}), selectors);

for (const width of [320, 390]) for (const fontScale of [1, 2]) test(`workspace sections stack in one page scroll at ${width} and ${fontScale}x text`, async () => {
  for (const name of ['off', 'preview', 'paused', 'connect', 'comparing', 'full_ready', 'desktop_controlled', 'desktop_controlled_paused']) {
    const state = SURFACE_STATES[name];
    const page = await browser.newPage({ viewport: { width, height: 600 }, reducedMotion: 'reduce' });
    try {
      await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
      await renderSurfaceState(page, state);
      await settle(page);
      const layout = await page.evaluate(() => {
        const nested = [...document.querySelectorAll('body *')].filter((node) => {
          if (!/(auto|scroll)/.test(getComputedStyle(node).overflowY)) return false;
          const start = node.scrollTop;
          node.scrollTop = start + 40;
          const moved = node.scrollTop !== start;
          node.scrollTop = start;
          return moved;
        }).map((node) => node.id || node.getAttribute('class') || node.localName);
        const sections = [...document.querySelectorAll('header, .extension-stage > [data-region-content] > *, footer')]
          .filter((node) => node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden' && !['absolute', 'fixed'].includes(getComputedStyle(node).position))
          .map((node) => ({ name: node.id || node.dataset.reservedRegion || node.localName, top: node.getBoundingClientRect().top, bottom: node.getBoundingClientRect().bottom }));
        const overlaps = sections.slice(1).flatMap((section, index) => section.top < sections[index].bottom - 0.5 ? [`${sections[index].name} and ${section.name}`] : []);
        const actions = [...document.querySelectorAll('main button')].filter(node => node.getClientRects().length);
        const spill = Math.max(0, ...actions.map(node => node.getBoundingClientRect().bottom - node.parentElement.getBoundingClientRect().bottom));
        return { nested, overlaps, spill };
      });
      assert.deepEqual(layout.nested, [], `The ${name} workspace scrolls inside the page`);
      assert.deepEqual(layout.overlaps, [], `The ${name} workspace overlaps its sections`);
      assert(layout.spill <= 0.5, `The ${name} workspace's status action extends ${layout.spill}px past its slot`);
    } finally { await page.close(); }
  }
});

// Pausing changes the status copy and removes Pause. The workspace origin
// and the spacing within the two Preview summaries must stay in place.
const previewLayout = page => page.evaluate(() => {
  const box = selector => document.querySelector(selector).getBoundingClientRect();
  const metrics = box('#preview-metrics');
  const summary = box('#preview-summary');
  return {
    card: box('#journey-card').top + scrollY,
    heading: box('#journey-title').top + scrollY,
    metrics: metrics.height, summary: summary.height, gap: summary.top - metrics.bottom,
  };
});

for (const width of [320, 390]) for (const fontScale of [1, 2]) test(`pausing and resuming Preview preserve workspace layout at ${width} and ${fontScale}x text`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 600 }, reducedMotion: 'reduce' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await renderSurfaceState(page, SURFACE_STATES.preview);
    await settle(page);
    const selectors = ['#journey-card', '#preview-metrics', '#preview-summary', '[data-reserved-region="surface-feedback"]', 'footer'];
    const initial = await workspaceBoxes(page, selectors);
    const preview = await previewLayout(page);
    await page.locator('#pause').focus();
    await page.keyboard.press('Enter');
    await page.locator('main[aria-busy="false"]').waitFor({ state: 'attached' });
    await page.locator('#pause').waitFor({ state: 'hidden' });
    await settle(page);
    assert.deepEqual(await previewLayout(page), preview, 'Pausing moves the workspace or resizes Preview summaries');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'journey-title', 'Pausing must move focus to the status heading');
    await page.locator('#journey-primary').click();
    await page.locator('main[aria-busy="false"]').waitFor({ state: 'attached' });
    await page.locator('#pause').waitFor();
    await settle(page);
    assert.deepEqual(await workspaceBoxes(page, selectors), initial, 'Resuming must restore the Preview layout');
  } finally { await page.close(); }
});

for (const width of [320, 390]) test(`the desktop control note takes the Pause slot at ${width}`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 600 }, reducedMotion: 'reduce' });
  try {
    await renderSurfaceState(page, SURFACE_STATES.full_ready);
    await settle(page);
    const selectors = ['#desktop-entry', '#full-status', '#ready-details', '[data-reserved-region="surface-feedback"]', 'footer'];
    await page.locator('#pause-full').waitFor();
    const initial = await workspaceBoxes(page, selectors);
    await page.evaluate((state) => window.__surfaceFixture.change(state, true), SURFACE_STATES.desktop_controlled);
    await page.locator('#desktop-control-note').waitFor();
    await settle(page);
    assert.equal(await page.locator('#pause-full').isVisible(), false);
    assert.deepEqual(await workspaceBoxes(page, selectors), initial, 'Desktop control moves the workspace');
    await page.evaluate((state) => window.__surfaceFixture.change(state, true), SURFACE_STATES.full_ready);
    await page.locator('#pause-full').waitFor();
    await settle(page);
    assert.equal(await page.locator('#desktop-control-note').isVisible(), false);
    assert.deepEqual(await workspaceBoxes(page, selectors), initial, 'Releasing desktop control moves the workspace');
  } finally { await page.close(); }
});

for (const width of [390, 1440]) {
  for (const content of ['unseen', 'wide']) test(`feedback contains ${content} text at ${width}`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 900 } });
    try {
      await installWatcher(page);
      await page.goto(`${harness.base}?stability=notice&mode=light`);
      const text = content === 'wide' ? '界'.repeat(width === 390 ? 60 : 160) : `${randomUUID()}${'x'.repeat(4096)} 界文字 `.repeat(2);
      await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('notice-fixture', { detail })), text);
      await settle(page);
      assert.deepEqual((await readWatcher(page)).failures, []);
      assert.equal(await page.getByRole('button', { name: 'Show details', exact: true }).count(), 2);
      await page.getByRole('button', { name: 'Show details', exact: true }).first().click();
      assert((await page.getByRole('dialog').textContent()).includes(text));
    } finally { await page.close(); }
  });
}


for (const [width, scale] of [[320, 1], [390, 1], [320, 2]]) test('All topics has no sideways scroll or clipped text at ' + width + ' × ' + scale, async () => {
  const page = await browser.newPage({ viewport: { width, height: 844 }, reducedMotion: 'reduce' });
  try {
    await prepareFindings(page, scale === 2);
    await page.goto(harness.base + '?stability=findings&mode=light');
    await checkReadingPositions(page);
    const trigger = page.getByRole('button', { name: 'See all topics' });
    await trigger.press('Enter');
    await checkAllTopics(page);
    const link = page.getByRole('dialog').getByRole('button', { name: 'How this is counted' });
    await link.press('Enter');
    await page.getByRole('dialog', { name: 'How this is counted' }).waitFor();
    await page.keyboard.press('Escape');
    await page.getByRole('dialog', { name: 'How this is counted' }).waitFor({ state: 'hidden' });
    assert(await link.evaluate(el => el === document.activeElement));
    await page.keyboard.press('Escape');
    await page.getByRole('dialog').waitFor({ state: 'hidden' });
    assert(await trigger.evaluate(el => el === document.activeElement));
  } finally { await page.close(); }
});

for (const [width, mode] of [[1200, 'light'], [390, 'dark']]) {
  test(`recurring phrases stay put on arrival and completion at ${width}px`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 844 }, colorScheme: mode, reducedMotion: 'reduce', timezoneId: 'UTC' });
    try {
      await page.goto(`${harness.base}?stability=recurring&state=reading&mode=${mode}#recurring-report`);
      const report = page.locator('[data-journey-state="textanalysis.report"]');
      const phrases = report.getByRole('button').filter({ hasText: /\d+ fans/ });
      const phrase = phrases.filter({ hasText: /studio workshop/ });
      const publish = state => page.evaluate(detail => window.dispatchEvent(new CustomEvent('recurring:publish', { detail })), state);
      const positions = () => phrases
        .evaluateAll(rows => rows.map(row => {
          const { x, y, width, height } = row.getBoundingClientRect();
          return { x, y, width, height };
        }));
      await phrase.waitFor();
      await page.evaluate(() => document.fonts.ready);
      await phrase.focus();
      const reading = await positions();
      assert.equal(reading.length, 4);
      await publish('arrival');
      await report.getByRole('button', { name: 'Show 1 new phrase' }).waitFor();
      await settle(page);
      assert.deepEqual(await positions(), reading);
      assert.equal(await report.getByText('Lisbon', { exact: true }).count(), 0);
      assert(await phrase.evaluate(el => el === document.activeElement));
      await publish('done');
      await report.getByText('Your report is ready', { exact: true }).waitFor();
      await settle(page);
      assert.deepEqual(await positions(), reading);
      assert(await phrase.evaluate(el => el === document.activeElement));
      await report.getByRole('button', { name: /Show .* new phrases/ }).press('Enter');
      await report.getByText('Lisbon', { exact: true }).first().waitFor();
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      if (width < 900) await phrase.press('Enter');
      const message = report.getByRole('button').filter({ hasText: /Are you doing another/ }).last();
      await message.press('Enter');
      const card = page.getByRole('dialog', { name: 'Riley 🌙 night shift' });
      await card.locator('[aria-current=true] mark').waitFor();
      await page.keyboard.press('Escape');
      await card.waitFor({ state: 'hidden' });
      assert(await message.evaluate(el => el === document.activeElement));
      if (width < 900) {
        await report.getByRole('button', { name: 'Back to phrases' }).press('Enter');
        await phrase.waitFor();
        assert(await phrase.evaluate(el => el === document.activeElement));
      }
    } finally { await page.close(); }
  });
}

test('a long phrase list supports keyboard search and wraps the selected phrase', async () => {
  const page = await browser.newPage({ viewport: { width: 320, height: 900 }, reducedMotion: 'reduce', timezoneId: 'UTC' });
  try {
    await page.goto(harness.base + '?stability=recurring&state=many&mode=light#recurring-report');
    await page.getByRole('button', { name: 'Search phrases on this page', exact: true }).press('Enter');
    const search = page.getByRole('textbox', { name: 'Search phrases on this page', exact: true });
    await search.fill('pottery');
    const phrase = 'autumn painting and pottery retreat';
    await page.getByRole('button').filter({ hasText: phrase }).press('Enter');
    const title = page.getByRole('heading', { name: phrase, exact: true });
    await title.waitFor();
    assert(await title.evaluate(node => node.scrollWidth <= node.clientWidth));
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  } finally { await page.close(); }
});

test('the first partly read layout keeps the first topic in place under reduced motion', async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion: 'reduce', locale: 'en-US' });
  try {
    await page.goto(harness.base + '?stability=findings&state=reading&mode=light');
    const card = page.locator('[data-visual="findings-summary"]');
    await card.getByRole('button', { name: /^Custom requests / }).waitFor();
    await page.evaluate(() => document.fonts.ready);
    const positions = await card.evaluateHandle(node => {
      const top = () => node.querySelector('li button').getBoundingClientRect().top + scrollY;
      const sample = { before: top() };
      const observer = new MutationObserver(() => {
        if (!node.querySelector('[data-visual="counting-line"]')?.textContent.includes('1,180 of')) return;
        observer.disconnect();
        sample.first = top();
      });
      observer.observe(node, { childList: true, characterData: true, subtree: true });
      window.dispatchEvent(new CustomEvent('findings:publish', { detail: 'partly' }));
      return sample;
    });
    await card.locator('[data-visual="counting-line"]').filter({ hasText: '1,180 of' }).waitFor();
    const { before, first } = await positions.jsonValue();
    assert.equal(first, before, 'First topic moved during partly');
  } finally { await page.close(); }
});

test('the movement check rejects a missing reserve', async () => {
  const page = await browser.newPage({ viewport: { width: 320, height: 844 } });
  try {
    await page.goto(harness.base + '?stability=findings&mode=light');
    await page.addStyleTag({ content: '[data-findings-reserve] { display: none !important }' });
    await assert.rejects(() => checkReadingPositions(page), /First topic moved/);
  } finally { await page.close(); }
});

test('notice keeps the message visible at 320 with larger text', async () => {
  const page = await browser.newPage({ viewport: { width: 320, height: 900 } });
  try {
    await page.goto(harness.base + '?stability=notice&mode=light');
    await page.evaluate(() => { document.documentElement.style.fontSize = '125%'; });
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    const band = page.locator('[data-reserved-region="notice"]');
    const before = await band.boundingBox();
    const title = 'Your last results are early estimates.';
    for (const detail of [title, title.repeat(12)]) {
      await page.evaluate(value => window.dispatchEvent(new CustomEvent('notice-fixture', { detail: value })), detail);
      await settle(page);
      const visible = await band.locator('p').filter({ visible: true }).innerText();
      if (detail === title) assert.equal(visible, title);
      else assert(visible.startsWith('Your last') && visible.endsWith('…'));
      assert.deepEqual(await band.boundingBox(), before);
      await band.getByRole('button').press('Enter');
      assert((await page.getByRole('dialog').innerText()).includes(detail));
      await page.keyboard.press('Escape');
      await page.getByRole('dialog').waitFor({ state: 'hidden' });
    }
  } finally { await page.close(); }
});

test('watcher ignores transparent decorative text but detects the same clipping when visible', async () => {
  const page = await browser.newPage();
  try {
    await installWatcher(page, { requiredRegions: ['slot'] });
    await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '<div data-reserved-region="slot" data-region-role="scroll" style="height:100px;width:200px;overflow:auto"><span data-region-content style="display:block;width:12px;overflow:hidden;white-space:nowrap;opacity:0">Decorative label</span></div>' }));
    await page.goto('http://watcher-fixture.localhost/');
    await settle(page);
    assert.deepEqual((await readWatcher(page)).failures, []);
    await page.evaluate(() => { document.querySelector('span').style.opacity = '1'; });
    await settle(page);
    assert((await readWatcher(page)).failures.some(failure => failure.includes('overflow')));
  } finally { await page.close(); }
});

for (const attack of ['horizontal reading overflow', 'clipped reading text', 'unreachable reading action', 'overlapping reading actions', 'late reservation', 'unmarked neighbor']) test(`watcher rejects ${attack}`, async () => {
  const page = await browser.newPage();
  try {
    await installWatcher(page, { requiredRegions: ['slot'] });
    await page.route('**/*', (route) => route.fulfill({ contentType: 'text/html', body: `<main><div id="slot" ${attack === 'late reservation' ? '' : 'data-reserved-region="slot"'} data-region-role="scroll" style="height:100px;width:200px;overflow:auto"><span data-region-content>Short text</span></div><button>Neighbor</button></main>` }));
    await page.goto('http://watcher-fixture.localhost/');
    await settle(page);
    await page.evaluate((attack) => {
      if (attack === 'horizontal reading overflow') document.querySelector('span').style.cssText = 'display:block;width:2000px';
      if (attack === 'clipped reading text') document.querySelector('span').style.cssText = 'display:block;width:12px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis';
      if (attack === 'unreachable reading action') { const button = document.createElement('button'); button.textContent = 'Action'; button.style.cssText = 'position:relative;top:-200px'; document.querySelector('#slot').append(button); }
      if (attack === 'overlapping reading actions') {
        const slot = document.querySelector('#slot'); slot.style.position = 'relative';
        for (let index = 0; index < 2; index++) { const button = document.createElement('button'); button.textContent = 'Action'; button.style.cssText = 'position:absolute;top:30px;left:0'; slot.append(button); }
      }
      if (attack === 'late reservation') document.querySelector('#slot').dataset.reservedRegion = 'slot';
      if (attack === 'unmarked neighbor') document.querySelector('button').style.transform = 'translateX(0.5px)';
    }, attack);
    await settle(page);
    if (attack === 'unmarked neighbor') { await page.evaluate(() => { document.querySelector('button').style.transform = ''; }); await settle(page); }
    assert((await readWatcher(page)).failures.length, 'Invalid geometry was accepted');
  } finally { await page.close(); }
});

const menu = '<ul role="menu"><li role="menuitem">Disconnect</li></ul>';
for (const [name, layer] of Object.entries({
  'treats a closed menu layer as an overlay': { style: 'position:fixed;inset:0', html: menu, overlay: true },
  'flags a removed neighbor layer': { style: 'position:fixed;inset:0', html: '<p>Layer</p>', overlay: false },
  'flags a removed page wrapper that holds a menu': { style: '', html: `<p>Content</p>${menu}`, overlay: false },
})) test(`watcher ${name}`, async () => {
  const page = await browser.newPage();
  try {
    await installWatcher(page, { requiredRegions: ['slot'] });
    await page.route('**/*', (route) => route.fulfill({ contentType: 'text/html', body: '<main><div data-reserved-region="slot" style="height:100px;width:200px"><span data-region-content>Short text</span></div></main>' }));
    await page.goto('http://watcher-fixture.localhost/');
    await settle(page);
    await page.evaluate(({ style, html }) => {
      const node = document.createElement('div');
      node.id = 'layer';
      node.style.cssText = style;
      node.innerHTML = html;
      document.body.append(node);
    }, layer);
    await settle(page);
    await page.evaluate(() => document.querySelector('#layer').remove());
    await settle(page);
    const { failures } = await readWatcher(page);
    if (layer.overlay) assert.deepEqual(failures, []);
    else assert(failures.some((failure) => failure.endsWith(': removed')), 'A removed neighbor must be flagged: ' + JSON.stringify(failures));
  } finally { await page.close(); }
});

test('the check sees words that stand twice', async () => {
  const page = await browser.newPage();
  try {
    await page.setContent(`<!doctype html><style>span{position:absolute;width:1px;height:1px;overflow:hidden}</style>
      <main><div>Raised 5 times</div><div>Raised <b>1,204</b> times</div><p>Ada on 12 Jun, see it</p>
      <p>Ada today, see it</p><p>See the lake</p><p>×2</p><p>×3+</p><p>Heard</p><span>Heard</span></main>`);
    assert.deepEqual(await repeatedWords(page.locator('main'), ['Ada', 'See the lake']), [['raised', 2], ['times', 2], ['see it', 2]]);
  } finally { await page.close(); }
});

test('reading audit follows the document scroll owner', async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 600 } });
  try {
    await page.setContent('<!doctype html><style>body{max-height:600px;overflow-y:auto;margin:0}main{height:800px}</style><main>Reading content</main>');
    const reports = await auditScrolling(page);
    assert(reports.length);
    assert(reports.every((entry) => entry.positions.at(-1).endReached));
  } finally { await page.close(); }
});

for (const state of ['loading', 'fresh', 'syncing', 'populated']) test('numeric baselines follow inline glyphs during ' + state, async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  try {
    await page.goto(harness.base + '?workspace=home&state=' + state);
    if (state === 'fresh') {
      await page.getByRole('heading', { name: 'Set up your browser to see your message counts', exact: true }).waitFor();
      assert.equal(await page.locator('[data-visual="conversation-total"]').count(), 0);
      await page.evaluate(() => window.__workspaceFixture.snapshot('populated'));
    }
    await page.locator('[data-visual="conversation-total"]').waitFor();
    await page.evaluate(() => document.fonts.ready);
    await assertNumericTypography(page, { width: 1440 });
    await page.locator('[data-visual="message-total"]').evaluate((element) => { element.style.transform = 'translateY(2px)'; });
    await assert.rejects(() => assertNumericTypography(page, { width: 1440 }), /baselines diverged/);
  } finally { await page.close(); }
});

for (const width of [390, 1440]) for (const fontScale of [1, 1.25]) test(`activation status retains its geometry on a showing page at ${width} with scale ${fontScale}`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await page.goto(harness.base + '?workspace=settings&state=loading&transitions=1');
    await page.waitForFunction(() => window.__workspaceFixture);
    const push = (method, ...args) => page.evaluate(({ method, args }) => window.__workspaceFixture[method](...args), { method, args });
    await push('snapshot', 'populated');
    await push('connection', 'connected');
    for (const key of await push('pending')) await push('release', key, 'populated');
    const section = page.locator('[data-reserved-region="settings-activation"]');
    const shown = section.locator('[data-settings-status] > span:last-child');
    await shown.waitFor();
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    let initial, initialShown;
    for (const [commercial_authority, analysis_admission, label] of [
      ['active', 'admitted', 'On'], ['active', 'blocked', 'Needs attention'], ['required', 'blocked', 'Off'],
      ['unavailable', 'blocked', null], ['active', 'admitted', 'On'],
    ]) {
      await push('refresh');
      await settle(page);
      for (const key of await push('pending')) await push('release', key, 'populated', key === 'onboarding.readiness'
        ? { schema: 'ofca-analysis-readiness/v1', commercial_authority, analysis_admission } : undefined);
      await settle(page);
      const geometry = await section.getByRole('heading', { name: 'Full analytics', exact: true }).boundingBox();
      initial ??= geometry;
      assert.deepEqual(geometry, initial, 'Status changes move the persistent heading');
      const bounds = await section.boundingBox();
      const content = await section.getByRole('status').or(section.getByRole('alert')).or(section.getByRole('button')).all();
      assert(content.length > 0, 'The section needs visible status or an available action');
      for (const row of content) {
        const summary = await row.boundingBox();
        assert(summary.y >= bounds.y && summary.y + summary.height <= bounds.y + bounds.height, 'Content escapes the section');
      }
      if (label) {
        assert.equal(await shown.innerText(), label);
        const { x, y, width, height } = await shown.boundingBox();
        assert(x >= bounds.x && x + width <= bounds.x + bounds.width, 'The status escapes the section');
        assert(Math.abs(bounds.x + bounds.width - x - width - 24) < 1, 'The status must align to the card inset');
        assert(y < geometry.y + geometry.height && y + height > geometry.y, 'The status must share the heading row');
        initialShown ??= { y, height };
        assert.deepEqual({ y, height }, initialShown, 'Statuses change vertical geometry');
      } else assert.equal(await shown.count(), 0);
    }
  } finally { await page.close(); }
});

for (const [width, fontScale] of [[320, 1], [360, 1], [390, 1], [390, 1.25], [1440, 1]]) for (const total of [18_406, 1_234_567]) test(`what the numbers are based on moves nothing when it gets longer or an update fails at ${width} and ${fontScale}x text with ${total} messages`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await page.goto(harness.base + '?workspace=home&state=populated');
    await page.waitForFunction(() => window.__workspaceFixture);
    await page.evaluate(total => {
      const fixture = window.__workspaceFixture;
      const { analytics } = fixture.sample();
      const { total_messages, inbound_messages, outbound_messages } = analytics;
      inbound_messages.value = total - outbound_messages.value;
      total_messages.value = inbound_messages.sample_size = outbound_messages.sample_size = total;
      fixture.snapshot('populated', { analytics, view_revision: fixture.state().viewRevision + 1 });
    }, total);
    const region = page.locator('[data-reserved-region="dashboard-basis"]');
    const text = `Based on ${total.toLocaleString('en-US')} messages saved on this computer so far.`;
    await region.getByText(text, { exact: true }).waitFor();
    await page.evaluate(() => document.fonts.ready);
    const places = async () => {
      await settle(page);
      const { x } = await region.getByRole('button', { name: 'Details', exact: true }).boundingBox();
      return { details: x, list: (await page.locator('[data-reserved-region="dashboard-recent"]').boundingBox()).y };
    };
    const before = await places();
    await page.evaluate(() => { window.__workspaceFixture.disconnected(); window.__workspaceFixture.connection('disconnected'); });
    await region.getByText(text + ' Last updated').waitFor();
    assert.deepEqual(await places(), before);
    await page.evaluate(() => window.__workspaceFixture.connection('connected'));
    await settle(page);
    assert.equal(await region.getByRole('alert').count(), 0);
    assert.deepEqual(await places(), before);
  } finally { await page.close(); }
});

for (const width of [320, 390, 1440]) for (const fontScale of [1, 2]) test(`recent conversations show four rows without scrolling at ${width} and ${fontScale}x text`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await page.clock.setFixedTime(FIXED_NOW);
    await page.goto(harness.base + '?workspace=home&state=populated');
    const region = page.locator('[data-reserved-region="dashboard-recent"]');
    await region.locator('li').nth(3).waitFor();
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    assert.equal(await region.locator('li').count(), 4);
    const { content, client } = await region.evaluate((node) => ({ content: node.scrollHeight, client: node.clientHeight }));
    assert(content <= client, `Recent conversations scroll by ${content - client}px`);
  } finally { await page.close(); }
});

for (const [times, now] of Object.entries({ today: FIXED_NOW, 'same-year': '2026-07-01T12:05:00.000Z', 'earlier-year': '2027-01-15T12:05:00.000Z' })) for (const width of [320, 390]) for (const fontScale of [1, 1.25, 2]) test(`recent conversation rows keep names, times and previews apart at ${width} and ${fontScale}x text with ${times} times`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce', timezoneId: 'UTC' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await page.clock.setFixedTime(now);
    await page.goto(harness.base + '?workspace=home&state=populated');
    const region = page.locator('[data-reserved-region="dashboard-recent"]');
    await region.locator('li').nth(3).waitFor();
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    assert.equal(await region.locator('li').count(), 4);
    const failures = await region.evaluate((node) => {
      const rects = (target) => { const range = document.createRange(); range.selectNodeContents(target); return [...range.getClientRects()].filter((rect) => rect.width > 0 && rect.height > 0); };
      const card = node.querySelector('section').getBoundingClientRect();
      const inside = (rect) => rect.left >= card.left - 0.5 && rect.right <= card.right + 0.5;
      const hit = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
      const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
      const failures = [];
      const link = [...node.querySelectorAll('a')].find((element) => element.textContent.trim() === 'Open inbox');
      const label = [...link.childNodes].find((child) => child.nodeType === Node.TEXT_NODE && child.textContent.trim());
      const lines = new Set(rects(label).map((rect) => Math.round(rect.top))).size;
      if (lines !== 1) failures.push(`Open inbox takes ${lines} lines`);
      if (!inside(link.getBoundingClientRect())) failures.push('Open inbox leaves the card');
      for (const item of node.querySelectorAll('li')) {
        const [name, preview] = item.querySelectorAll('[data-region-content]');
        const badge = item.querySelector('span[aria-hidden="true"]')?.parentElement;
        const parts = Object.entries({ name: rects(name), time: rects(item.querySelector('time')), preview: rects(preview), badge: badge ? [badge.getBoundingClientRect()] : [] });
        parts.forEach(([first, a], index) => parts.slice(index + 1).forEach(([second, b]) => {
          if (a.some((p) => b.some((q) => hit(p, q)))) failures.push(`${name.textContent}: ${first} overlaps ${second}`);
        }));
        if (parts.some(([, list]) => list.some((rect) => !inside(rect)))) failures.push(`${name.textContent}: text leaves the card`);
        const column = name.parentElement.getBoundingClientRect();
        const overrun = Math.max(...rects(name).map((rect) => rect.right)) - column.right;
        if (overrun > 0.5) failures.push(`${name.textContent}: name runs ${Math.round(overrun)}px past its column`);
        const row = item.firstElementChild;
        const space = Math.min(8 * rem, row.getBoundingClientRect().right - parseFloat(getComputedStyle(row).paddingRight) - column.left);
        if (column.width < space - 0.5) failures.push(`${name.textContent}: name keeps ${Math.round(column.width)}px of ${Math.round(space)}px`);
      }
      return failures;
    });
    assert.deepEqual(failures, []);
  } finally { await page.close(); }
});

for (const fontScale of [1, 2]) test(`inbox pane headers share one height and title line at ${fontScale}x text`, async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await page.clock.setFixedTime(FIXED_NOW);
    await page.goto(harness.base + '?workspace=inbox&state=populated');
    await page.locator('#message-stream-title').waitFor();
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    const [list, stream] = await page.evaluate(() => ['conversations-title', 'message-stream-title'].map((id) => {
      const title = document.getElementById(id);
      const header = title.closest('[data-reserved-region]').firstElementChild.getBoundingClientRect();
      const text = document.createRange();
      text.selectNodeContents(title);
      return { height: header.height, bottom: header.bottom, line: text.getClientRects()[0].top };
    }));
    assert(Math.abs(list.height - stream.height) < 0.5, `Pane headers are ${list.height}px and ${stream.height}px tall`);
    assert(Math.abs(list.bottom - stream.bottom) < 0.5, 'Pane header dividers do not line up');
    assert(Math.abs(list.line - stream.line) < 0.5, `Pane titles sit ${stream.line - list.line}px apart`);
  } finally { await page.close(); }
});

test('a message in an opened subject leads to the chat from everywhere in its tile, and a link in it only opens the link', async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce', timezoneId: 'UTC' });
  try {
    await page.clock.setFixedTime(FIXED_NOW);
    await page.context().route('https://example.com/**', route => route.fulfill({ contentType: 'text/html', body: 'The linked page' }));
    await prepareFanCard(page, 'detail', text => text.replace('a week or two', '<a href="https://example.com/">a week or two</a>'));
    await page.goto(harness.base + '?workspace=inbox&state=populated&stability=subjects');
    await showFanCard(page, 'detail');
    await FAN_CARD_SCREENS.detail(page).waitFor();
    const card = fanCard(page), chat = page.locator('[data-message-scroll]');
    const opened = async (day) => {
      await chat.locator(`[data-message-id="full-set-${day}-fan"] mark`).waitFor();
      assert.equal(await chat.locator('mark').count(), 1, 'The chat marks another message as well');
    };
    const [popup] = await Promise.all([page.waitForEvent('popup'), card.getByRole('link', { name: 'a week or two' }).click()]);
    assert.equal(popup.url(), 'https://example.com/');
    await popup.close();
    await settle(page);
    assert.equal(await chat.locator('mark').count(), 0, 'A link also leads to the chat');
    // The words lie above the button, and the click goes through them.
    const click = async (part) => {
      const { x, y, width, height } = await part.boundingBox();
      await page.mouse.click(x + width / 2, y + height / 2);
    };
    const exchange = words => card.getByRole('listitem').filter({ hasText: words });
    await click(exchange('Is there a full set').getByText('full set', { exact: true }));
    await opened('05-28');
    await click(card.getByText('Almost! I’ll post it on Sunday.', { exact: true }));
    await opened('06-12');
    for (const [key, words, day] of [['Enter', 'Is there a full set', '05-28'], ['Space', 'Did you ever finish', '06-12']]) {
      await exchange(words).getByRole('button').press(key);
      await opened(day);
    }
    await page.setViewportSize({ width: 1440, height: 600 });
    await card.getByRole('button', { name: 'Show earlier messages', exact: true }).focus();
    // Back over the link and the three tiles, which come into view below the opened subject.
    for (const name of [/^a week/, /^28 May/, /^12 Jun/, /^Today/]) {
      await page.keyboard.press('Shift+Tab');
      await settle(page);
      const focused = page.locator(':focus');
      assert.match(await focused.evaluate(node => node.ariaLabel ?? node.textContent), name);
      const subject = await card.getByText('Raised 5 times', { exact: true }).boundingBox();
      assert((await focused.boundingBox()).y > subject.y + subject.height, 'A focused tile is behind the opened subject');
    }
  } finally { await page.close(); }
});

for (const [name, width, height, stays] of [['high', 1440, 900, true], ['low', 390, 844, false], ['very low', 1000, 600, false]]) {
  test(`in a ${name} card, an opened subject ${stays ? 'stays above' : 'scrolls away with'} its messages`, async () => {
    const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce', timezoneId: 'UTC' });
    try {
      await page.clock.setFixedTime(FIXED_NOW);
      await prepareFanCard(page, 'detail');
      await page.goto(harness.base + '?workspace=inbox&state=populated&stability=subjects');
      await showFanCard(page, 'detail');
      await FAN_CARD_SCREENS.detail(page).waitFor();
      const count = fanCard(page).getByText('Raised 5 times', { exact: true }), last = fanCard(page).getByRole('listitem').last();
      assert(await count.isVisible());
      await last.evaluate(node => node.scrollIntoView({ block: 'end' }));
      await settle(page);
      const seen = await fanCard(page).locator('[data-reading-viewport]').evaluate((area, names) => {
        const { top, bottom } = area.getBoundingClientRect();
        const heading = [...area.querySelectorAll('span, p, div, h2')].findLast(node => node.textContent === names).getBoundingClientRect();
        return { heading: heading.bottom > top, free: bottom - Math.max(top, heading.bottom) };
      }, 'Raised 5 times');
      assert.equal(seen.heading, stays);
      assert(seen.free >= 180, `Only ${seen.free}px are left for the messages`);
    } finally { await page.close(); }
  });
}

test('in a narrow window, only someone opening or leaving a chat may move the inbox', async () => {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion: 'reduce', timezoneId: 'UTC' });
  try {
    await page.clock.setFixedTime(FIXED_NOW);
    await installWatcher(page, { requiredRegions: ['inbox-content'], taskTransitions: 'inbox' });
    await page.goto(harness.base + '?workspace=inbox&state=populated');
    const chat = page.getByRole('button', { name: /^Conversation with/ }).first(), back = page.getByRole('button', { name: 'Back to conversations' });
    const tasks = [];
    const step = async (act) => { await act(); await settle(page); tasks.push((await readWatcher(page)).frames.at(-1).task); };
    await step(() => chat.click());
    await step(() => back.click());
    await step(() => chat.click());
    // The app takes the chat away by itself.
    await step(() => page.evaluate(() => window.__workspaceFixture.protocolError({ code: 'internal_error', message: 'fixture', fatal: true })));
    assert.equal(await back.count(), 0);
    assert.deepEqual(tasks, ['chat', 'list', 'chat', 'chat']);
    assert.deepEqual((await readWatcher(page)).failures, []);
  } finally { await page.close(); }
});

for (const reducedMotion of ['reduce', 'no-preference']) {
  test(`after a failed start, the focus is back on the conversation that had it (motion: ${reducedMotion})`, async () => {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion, timezoneId: 'UTC' });
    try {
      await page.clock.setFixedTime(FIXED_NOW);
      await page.goto(harness.base + '?workspace=inbox&state=populated');
      const start = async (inbox) => {
        await page.evaluate(async (inbox) => {
          const { acceptReadiness, startReadiness } = await import('/src/services/startupReadiness.ts');
          startReadiness(() => {}, 'fixture');
          acceptReadiness({ binding: 'fixture', inbox, findings: 'ready', analytics: 'ready' });
        }, inbox);
        await settle(page);
      };
      const chat = page.getByRole('button', { name: /^Conversation with/ }).nth(1);
      const name = await chat.getAttribute('aria-label');
      const focused = () => page.evaluate(() => document.activeElement.getAttribute('aria-label') ?? document.activeElement.textContent.trim());
      await start('ready');
      await chat.focus();
      await start('unavailable');
      const sign = page.getByRole('button', { name: /^Conversations couldn’t load/ });
      assert(await sign.evaluate(node => document.activeElement.contains(node)));
      await start('starting');
      await start('ready');
      assert.equal(await focused(), name);
    } finally { await page.close(); }
  });
}

test('messages of one line take the places of their shapes in an opened subject', async () => {
  const page = await browser.newPage({ viewport: { width: 1920, height: 900 }, reducedMotion: 'reduce', timezoneId: 'UTC' });
  try {
    await page.clock.setFixedTime(FIXED_NOW);
    await prepareFanCard(page, 'nothing-after');
    await page.goto(harness.base + '?workspace=inbox&state=populated&stability=subjects');
    await showFanCard(page, 'nothing-after');
    await FAN_CARD_SCREENS['nothing-after'](page).waitFor();
    let answer;
    const answered = new Promise(resolve => { answer = resolve; });
    await page.route('**/evidence/context', async (route) => { await answered; await route.fallback(); });
    await fanCard(page).getByRole('button', { name: /Full set/ }).click();
    const places = part => part.evaluateAll(nodes => nodes.map((node) => {
      const { x, y, width, height } = node.getBoundingClientRect();
      return { x, y, width, height };
    }));
    const shapes = fanCard(page).locator('[data-placeholder="bar"], [data-placeholder="message"]:not([data-placeholder="bar"] ~ *)'), exchanges = fanCard(page).getByRole('listitem');
    await shapes.nth(2).waitFor();
    const waiting = await places(shapes);
    answer();
    await exchanges.nth(2).waitFor();
    assert.deepEqual(await places(exchanges), waiting);
  } finally { await page.close(); }
});

/** Opens the inbox at the newest message with the card closed, and with sixty earlier messages where the chat has to scroll. */
for (const [width, height] of [[1440, 900], [390, 844]]) for (const name of ['failed-more', 'failed-earlier', 'failed-refresh']) {
  test(`after ${name}, the card keeps the details in reach and moves nothing at ${width}`, async () => {
    const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce', timezoneId: 'UTC' });
    try {
      await page.clock.setFixedTime(FIXED_NOW);
      await prepareFanCard(page, name);
      await page.goto(harness.base + '?workspace=inbox&state=populated&stability=subjects');
      const before = name === 'failed-earlier' ? 'detail' : 'list';
      await showFanCard(page, before);
      await FAN_CARD_SCREENS[before](page).waitFor();
      const card = fanCard(page), area = card.locator('[data-reading-viewport]');
      if (name !== 'failed-refresh') {
        await card.getByRole('button', { name: /^Show (more|earlier messages)$/ }).evaluate(node => node.scrollIntoView({ block: 'end' }));
      }
      await settle(page);
      const places = () => area.evaluate(node => [...node.querySelectorAll('li, h3')].map(item => [item.textContent, Math.round(item.getBoundingClientRect().top)]));
      const first = await places();
      assert(first.length > 2);
      await failFanCard(page, name);
      const mark = FAN_CARD_SCREENS[name](page);
      await mark.waitFor();
      await settle(page);
      assert.equal(await card.getByRole('button', { name: /Try again/ }).count(), 0);
      if (name !== 'failed-refresh') {
        const box = await mark.boundingBox();
        assert(box.height >= 32 && box.width >= 32 && box.y >= 0 && box.y + box.height <= height);
      }
      assert.deepEqual(await places(), first, 'The failure moves what the card shows');
      if (name !== 'failed-refresh') return;
      await mark.focus();
      if (width === 390) {
        await mark.press('Enter');
        await page.getByRole('button', { name: 'Copy details' }).focus();
      }
      mendFanCard(page);
      await mark.waitFor({ state: 'hidden' });
      await settle(page);
      assert(await card.evaluate(node => node.contains(document.activeElement)), 'Focus left the recovered card');
      assert.deepEqual(await places(), first, 'The newer subjects move although they are the same');
    } finally { await page.close(); }
  });
}

async function openInbox(width, { long = false, height = 900 } = {}) {
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce', timezoneId: 'UTC' });
  await page.clock.setFixedTime(FIXED_NOW);
  await prepareFanCard(page, 'list');
  await page.goto(harness.base + '?workspace=inbox&state=populated&stability=subjects');
  await showFanCard(page, 'list');
  await FAN_CARD_SCREENS.list(page).waitFor();
  if (long) await page.evaluate(async () => {
    const fixture = window.__workspaceFixture, conversation_id = 'story-fan-1-conversation';
    const page = await fixture.messageSample(conversation_id);
    const { items } = fixture.state().messagePages[conversation_id];
    const words = ['Good morning!', 'The light was so good today that I went out before breakfast with the camera and stayed at the harbour for two hours.'];
    const earlier = Array.from({ length: 60 }, (_, index) => ({ ...items.at(-1), message_id: `earlier-${index}`, text: words[index % 2],
      direction: index % 2 ? 'outbound' : 'inbound', sent_at: new Date(Date.UTC(2026, 4, 1, index)).toISOString() }));
    fixture.messagePage({ ...page, items: [...earlier, ...items] }, 'replace');
  });
  await page.evaluate(() => document.fonts.ready);
  await turnCard(page, false);
  await page.locator('[data-message-scroll]').evaluate((stream) => { stream.scrollTop = stream.scrollHeight; });
  await settle(page);
  return page;
}

/** Opens or closes the card, which is beside the chat or below it. */
async function turnCard(page, open) {
  await page.getByRole('button', { name: open ? 'What you’ve talked about' : 'Hide what you’ve talked about', exact: true }).click();
  await settle(page);
}

/** How far below the view the newest message ends, and where a message is in it. Without an id, that is the first one that begins in the view. */
const chatPlace = (page, id) => page.locator('[data-message-scroll]').evaluate((stream, id) => {
  const { top, bottom } = stream.getBoundingClientRect();
  const messages = [...stream.querySelectorAll('[data-message-id]')].map(node => ({ id: node.dataset.messageId, box: node.getBoundingClientRect() }));
  const message = messages.find(item => id ? item.id === id : item.box.top >= top);
  return { below: Math.max(0, Math.round(messages.at(-1).box.bottom - bottom)), id: message.id, offset: Math.round(message.box.top - top) };
}, id);

for (const width of [900, 1000, 1200, 1440]) test(`the card changes only the width of the chat at ${width}`, async () => {
  const page = await openInbox(width, { long: true });
  try {
    const measure = () => page.evaluate(() => {
      const box = (node) => { const { left, right } = node.getBoundingClientRect(); return { left, right }; };
      const chat = document.querySelector('[data-reserved-region="message-stream"]'), card = document.querySelector('section[aria-label="What you’ve talked about"]');
      const header = chat.firstElementChild, button = header.lastElementChild.querySelector('button');
      const text = (node) => { const range = document.createRange(); range.selectNodeContents(node); return range; };
      // The button has no edge of its own, so its words count.
      const control = button && text(button.lastChild);
      const lines = [...chat.querySelectorAll('[data-message-id] p')].filter(node => node.textContent.length > 80 && node.clientWidth).map(node => node.clientWidth);
      return { shown: Boolean(card?.checkVisibility()), list: box(document.querySelector('[data-reserved-region="chat-list"]')), left: box(chat).left, right: Math.max(box(chat).right, card ? box(card).right : 0),
        line: Math.min(...lines), title: text(document.getElementById('message-stream-title')).getClientRects().length, end: control && box(header).right - box(control).right };
    });
    const closed = await measure();
    const faults = [];
    for (const open of [true, false]) {
      await turnCard(page, open);
      const { shown, list, left, right, line, title, end } = await measure();
      if (shown !== open) faults.push(`The card is ${shown ? 'in view after it was closed' : 'not in view after it was opened'}`);
      for (const [what, place, before] of [['The list starts', list.left, closed.list.left], ['The list ends', list.right, closed.list.right],
        ['The chat starts', left, closed.left], ['The page ends', right, closed.right]]) {
        if (Math.abs(place - before) > 0.5) faults.push(`${what} at ${place} px and not at ${before} px`);
      }
      if (line < 240) faults.push(`A long message has only ${line} px for a line`);
      if (title !== 1) faults.push('The name of the fan wraps');
      if (end !== null && Math.abs(end - 16) > 0.5) faults.push(`The control for the card ends ${end} px from the edge of the header`);
    }
    assert.deepEqual([...new Set(faults)], []);
  } finally { await page.close(); }
});

for (const width of [900, 1000, 1200, 1440]) test(`a chat stays where it was read while the card opens and closes at ${width}`, async () => {
  for (const long of [false, true]) {
    const page = await openInbox(width, { long });
    try {
      for (const open of [true, false, true, false]) {
        await turnCard(page, open);
        assert.equal((await chatPlace(page)).below, 0, 'The newest message leaves the view');
      }
      if (!long) continue;
      await page.locator('[data-message-scroll]').evaluate((stream) => { stream.scrollTop = stream.scrollHeight / 2; });
      await settle(page);
      const read = await chatPlace(page);
      assert(read.below > 1000, 'The chat is still at its end');
      for (const open of [true, false, true, false]) {
        await turnCard(page, open);
        assert.equal((await chatPlace(page, read.id)).offset, read.offset, 'The message that was read moves');
      }
    } finally { await page.close(); }
  }
});

test('a chat stays where it was read while the window gets narrow and wide', async () => {
  for (const long of [false, true]) {
    const page = await openInbox(1440, { long });
    try {
      // Only a conversation that was opened stays open on a narrow window.
      await page.getByRole('list', { name: 'Conversation list' }).getByRole('button').first().click();
      await settle(page);
      if (long) {
        await page.locator('[data-message-scroll]').evaluate((stream) => { stream.scrollTop = stream.scrollHeight / 2; });
        await settle(page);
      }
      const read = await chatPlace(page);
      for (const width of [1200, 1000, 700, 390, 700, 1000, 1200, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        await page.waitForFunction((width) => window.innerWidth === width, width);
        await settle(page);
        const { below, offset } = await chatPlace(page, read.id);
        if (long) assert.equal(offset, read.offset, `The message that was read moves at ${width}`);
        else assert.equal(below, 0, `The newest message leaves the view at ${width}`);
      }
    } finally { await page.close(); }
  }
});

for (const width of [1180, 1440]) test(`the card opens and closes by mouse and keyboard and leaves the name of the fan on one line at ${width}`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce', timezoneId: 'UTC' });
  try {
    await page.clock.setFixedTime(FIXED_NOW);
    await prepareFanCard(page, 'list');
    await page.goto(harness.base + '?workspace=inbox&state=populated&stability=subjects');
    await showFanCard(page, 'list');
    await FAN_CARD_SCREENS.list(page).waitFor();
    await page.evaluate(() => document.fonts.ready);
    const button = name => page.getByRole('button', { name, exact: true });
    const show = button('What you’ve talked about'), hide = button('Hide what you’ve talked about'), back = button('All subjects');
    /** The place of the one control for the card, which has the focus after it was used. */
    const check = async (control, titles) => {
      await settle(page);
      assert.equal(await show.count() + await hide.count(), 1, 'The card has two controls');
      const lines = await page.getByText('What you’ve talked about', { exact: true }).evaluateAll(nodes => nodes.map((node) => {
        const words = document.createRange();
        words.selectNodeContents(node.lastChild);
        return words.getClientRects().length;
      }));
      assert.deepEqual(lines, Array(titles).fill(1), 'The words stand twice or wrap');
      const name = await page.locator('#message-stream-title').evaluate((node) => {
        const words = document.createRange();
        words.selectNodeContents(node);
        return { lines: words.getClientRects().length, right: words.getBoundingClientRect().right, end: node.getBoundingClientRect().right };
      });
      const box = await control.boundingBox();
      assert.equal(name.lines, 1, 'The name of the fan wraps');
      assert(name.right <= Math.min(name.end, box.x) + 0.5, 'The name of the fan runs out of its place');
      return { ...box, middle: box.y + box.height / 2, right: box.x + box.width };
    };
    const use = async (action, control, other, titles) => {
      await action(control);
      const box = await check(other, titles);
      assert.deepEqual(await other.evaluate(node => ({ focused: node === document.activeElement, shown: node.matches(':focus-visible') })),
        { focused: true, shown: action === enter }, 'The focus is lost, or its ring is wrong');
      return box;
    };
    const click = control => control.click(), enter = control => control.press('Enter');
    const press = (...controls) => use(enter, ...controls);
    const closing = await check(hide, 1);
    await use(click, hide, show, 1);
    await use(click, show, hide, 1);
    const opening = await press(hide, show, 1);
    assert(closing.x > opening.x && closing.right <= opening.right && Math.abs(closing.middle - opening.middle) < 0.5,
      'The button does not stand where the card was closed');
    assert.deepEqual(await press(show, hide, 1), closing);
    await fanCard(page).getByRole('button', { name: /Full set/i }).click();
    assert.deepEqual(await check(hide, 0), closing, 'The close button moves when a subject is opened');
    const row = await back.boundingBox();
    assert(closing.x > row.x + row.width && Math.abs(closing.middle - row.y - row.height / 2) < 0.5, 'The close button is out of line with the way back');
    await press(hide, show, 1);
    await press(show, hide, 0);
    for (const control of [hide, back]) {
      await control.focus();
      await settle(page);
      const focused = await control.evaluate((node) => {
        const { color, outlineColor, outlineStyle, backgroundColor } = getComputedStyle(node);
        return { ring: outlineStyle === 'solid' && outlineColor === color, field: backgroundColor };
      });
      assert.deepEqual(focused, { ring: true, field: 'rgba(0, 0, 0, 0)' }, 'A focused button does not have the colours of the tile');
    }
  } finally { await page.close(); }
});

for (const [times, now] of Object.entries({ today: FIXED_NOW, 'earlier-year': '2027-01-15T12:05:00.000Z' })) for (const width of [320, 390]) for (const fontScale of [1.25, 2]) test(`inbox rows keep names, times and previews inside narrow panes at ${width} and ${fontScale}x text with ${times} times`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce', timezoneId: 'UTC' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await page.clock.setFixedTime(now);
    await page.goto(harness.base + '?workspace=inbox&state=populated');
    const pane = page.locator('[data-reserved-region="chat-list"]');
    await pane.locator('li').nth(4).waitFor();
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    const failures = await pane.evaluate((node) => {
      const rects = (target) => { const range = document.createRange(); range.selectNodeContents(target); return [...range.getClientRects()].filter((rect) => rect.width > 0 && rect.height > 0); };
      const bounds = node.getBoundingClientRect();
      const inside = (rect) => rect.left >= bounds.left - 0.5 && rect.right <= bounds.right + 0.5;
      const hit = (a, b) => a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5;
      const failures = [];
      if (bounds.left < -0.5 || bounds.right > innerWidth + 0.5) failures.push('pane leaves the viewport');
      for (const item of node.querySelectorAll('li')) {
        const [name, preview] = item.querySelectorAll('[data-region-content]');
        const time = item.querySelector('time');
        if (!name?.textContent?.trim() || !preview?.textContent?.trim() || !time?.textContent?.trim()) failures.push('row text is missing');
        const parts = Object.entries({ name: rects(name), time: rects(time), preview: rects(preview) });
        for (const [label, list] of parts) if (list.some((rect) => !inside(rect))) failures.push(`${label} leaves the pane`);
        parts.forEach(([first, a], index) => parts.slice(index + 1).forEach(([second, b]) => {
          if (a.some((p) => b.some((q) => hit(p, q)))) failures.push(`${first} overlaps ${second}`);
        }));
      }
      return failures;
    });
    assert.deepEqual(failures, []);
    const stamps = await pane.locator('time').allTextContents();
    assert(stamps.every((stamp) => times === 'today' ? /^\d{2}:\d{2}$/.test(stamp) : stamp.includes('2026')));
  } finally { await page.close(); }
});

for (const width of [320, 600, 900, 1440]) for (const fontScale of [1, 2]) test(`analytics results fit their region without scrolling at ${width} and ${fontScale}x text`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await page.clock.setFixedTime(FIXED_NOW);
    await page.goto(harness.base + '?workspace=analytics&state=model');
    const region = page.locator('[data-reserved-region="analytics-content"]');
    await region.locator('[data-reserved-region="topics-list"]').waitFor();
    await page.evaluate(() => document.fonts.ready);
    for (const state of ['model', 'counting']) {
      await page.evaluate((key) => window.__workspaceFixture.analytics(key), state);
      await settle(page);
      const { content, client } = await region.evaluate((node) => ({ content: node.scrollHeight, client: node.clientHeight }));
      assert(content <= client, `Analytics results scroll by ${content - client}px in ${state}`);
    }
  } finally { await page.close(); }
});

for (const width of [390, 600, 900, 1440]) for (const fontScale of [1, 1.1, 1.25, 1.5, 2]) test(`a scrolling topics list shows part of its next row at ${width} and ${fontScale}x text`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await page.clock.setFixedTime(FIXED_NOW);
    await page.goto(harness.base + '?workspace=analytics&state=model');
    const region = page.locator('[data-reserved-region="topics-list"]');
    await region.waitFor();
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    const cut = await region.evaluate((node) => {
      const bottom = node.getBoundingClientRect().top + node.clientHeight;
      const row = [...node.querySelectorAll('li, tbody tr')].map((item) => item.getBoundingClientRect()).find((rect) => rect.height > 0 && rect.bottom > bottom + 0.5);
      return row ? (bottom - row.top) / row.height : null;
    });
    if (cut !== null) assert(cut >= 0.2 && cut <= 0.8, `The topics list cuts a row at ${Math.round(cut * 100)}% of its height`);
  } finally { await page.close(); }
});

for (const width of [320, 600, 700, 900, 1440]) for (const fontScale of [1, 1.25, 2]) test(`topics fit their panel without scrolling sideways at ${width} and ${fontScale}x text`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce' });
  try {
    await page.addInitScript((scale) => { new MutationObserver(() => { if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = (16 * scale) + 'px'; }).observe(document, { childList: true, subtree: true }); }, fontScale);
    await page.clock.setFixedTime(FIXED_NOW);
    await page.goto(harness.base + '?workspace=analytics&state=model');
    const region = page.locator('[data-reserved-region="topics-list"]');
    await region.waitFor();
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    const { shown, sideways, spills } = await region.evaluate((node) => {
      const layouts = [...node.querySelectorAll(':scope > [data-region-content]')].filter((item) => getComputedStyle(item).display !== 'none');
      const sideways = [node, ...layouts, ...layouts.flatMap((item) => [...item.querySelectorAll('table')])]
        .filter((item) => item.scrollWidth > item.clientWidth).map((item) => `${item.tagName.toLowerCase()} by ${item.scrollWidth - item.clientWidth}px`);
      const spills = new Set();
      for (const layout of layouts) {
        const walker = document.createTreeWalker(layout, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
          const text = walker.currentNode;
          const cell = text.parentElement.closest('th, td, li');
          if (!text.textContent.trim() || !cell) continue;
          const box = cell.getBoundingClientRect(), style = getComputedStyle(cell);
          const left = box.left + parseFloat(style.borderLeftWidth) + parseFloat(style.paddingLeft);
          const right = box.right - parseFloat(style.borderRightWidth) - parseFloat(style.paddingRight);
          const range = document.createRange();
          range.selectNodeContents(text);
          if ([...range.getClientRects()].some((rect) => rect.left < left - 0.5 || rect.right > right + 0.5)) spills.add(text.textContent.trim());
        }
      }
      return { shown: layouts.length, sideways, spills: [...spills] };
    });
    assert.equal(shown, 1, `The topics region shows ${shown} layouts`);
    assert.deepEqual(sideways, [], 'Topics scroll sideways');
    assert.deepEqual(spills, [], 'Topic text spills out of its cell');
  } finally { await page.close(); }
});

for (const width of [320, 390]) test(`combined browser recovery follows its controls at ${width} with doubled text`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 1000 }, reducedMotion: 'reduce' });
  try {
    await page.goto(harness.base + '?workspace=settings&state=loading&transitions=1&mode=light');
    await page.waitForFunction(() => window.__workspaceFixture);
    const push = (method, ...args) => page.evaluate(({ method, args }) => window.__workspaceFixture[method](...args), { method, args });
    await push('snapshot', 'populated');
    await push('connection', 'connected');
    for (const key of await push('pending')) await push('release', key, 'populated');
    await push('browser', { capture: 'active', site_access: 'needs_approval', history_permission: 'missing' });
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await page.getByRole('switch', { name: 'Collect new messages', exact: true }).click();
    await push('resolve', 'browser.setCapture', 'unreachable');
    const feedback = page.locator('[data-reserved-region="browser-feedback"]');
    await feedback.locator('[data-region-content]').waitFor({ state: 'visible' });
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    await feedback.scrollIntoViewIfNeeded();
    assert(await page.getByRole('button', { name: 'Allow in extension', exact: true }).first().isVisible());
    // The connection facts sit in the section header as its status, beside its options menu.
    const header = page.locator('#browser-extension [data-settings-section-header] [data-settings-status]').first();
    assert(await header.isVisible(), 'The connection status must stay visible');
    assert((await header.innerText()).trim(), 'The connection status must name the connection');
    const geometry = await feedback.evaluate((node) => {
      const bounds = node.getBoundingClientRect();
      const section = node.closest('[data-journey-state="desktop.extension_pairing"]');
      const facts = section.querySelector('[data-reserved-region="browser-facts"]');
      const textBoxes = (element) => {
        const boxes = [];
        const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
        while (walker.nextNode()) {
          const text = walker.currentNode;
          if (!text.textContent.trim() || getComputedStyle(text.parentElement).visibility !== 'visible') continue;
          const range = document.createRange(); range.selectNodeContents(text);
          boxes.push(...range.getClientRects());
        }
        return boxes;
      };
      const contains = (outer, inner) => inner.left >= outer.left - 1 && inner.right <= outer.right + 1 && inner.top >= outer.top - 1 && inner.bottom <= outer.bottom + 1;
      const controls = facts.querySelector('[data-browser-controls="available"]');
      const rows = [...controls.children].slice(0, 2);
      return {
        instructionsBefore: rows.every((element) => textBoxes(element).every((box) => box.bottom <= bounds.top + 1)),
        rowsFit: rows.every((row) => textBoxes(row).every((box) => contains(row.getBoundingClientRect(), box))),
        guidanceBottom: rows.at(-1).getBoundingClientRect().bottom,
        feedback: bounds.toJSON(),
        feedbackFits: textBoxes(node).every((box) => contains(bounds, box)),
        sectionBottom: section.getBoundingClientRect().bottom,
        horizontalOverflow: section.scrollWidth > section.clientWidth,
      };
    });
    assert(geometry.instructionsBefore && geometry.rowsFit, 'Browser instructions and control labels must fit their rows and finish before recovery');
    assert(geometry.feedbackFits && !geometry.horizontalOverflow, 'All recovery text must remain visible without horizontal scrolling: ' + JSON.stringify(geometry));
    assert(geometry.guidanceBottom <= geometry.feedback.top, 'Browser-location guidance must finish before recovery');
    assert(geometry.feedback.bottom <= geometry.sectionBottom + 1, 'The combined browser section must contain recovery');
    const previous = await header.boundingBox();
    assert(previous && previous.y + previous.height <= geometry.feedback.top, 'Connection facts must finish before shared feedback');
    const next = await page.locator('#full-analytics').boundingBox();
    assert(next && next.y >= geometry.feedback.bottom, 'The next section must follow recovery');
    const details = feedback.getByRole('button', { name: 'Browser alert' });
    if (await details.count()) {
      await details.click();
      assert.equal(await page.getByRole('dialog').getByRole('alert').innerText(), 'The browser extension is not connected right now.');
      await page.getByRole('dialog').getByRole('button', { name: 'Close', exact: true }).click();
    } else assert.equal(await feedback.getByRole('alert').innerText(), 'The browser extension is not connected right now.');
  } finally { await page.close(); }
});

for (const width of [320, 390, 600]) test(`essential activation content stays separated and can grow at ${width} with doubled text`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 1000 }, reducedMotion: 'reduce' });
  try {
    await page.goto(harness.base + '?workspace=settings&state=loading&transitions=1&mode=light');
    await page.waitForFunction(() => window.__workspaceFixture);
    const push = (method, ...args) => page.evaluate(({ method, args }) => window.__workspaceFixture[method](...args), { method, args });
    await push('snapshot', 'populated');
    await push('connection', 'connected');
    for (const key of await push('pending')) await push('release', key, 'populated', key === 'onboarding.readiness'
      ? { schema: 'ofca-analysis-readiness/v1', commercial_authority: 'active', analysis_admission: 'blocked' } : undefined);
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    const section = page.locator('[data-reserved-region="settings-activation"]');
    const notice = section.getByRole('status');
    await notice.waitFor();
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    assert.equal(await notice.innerText(), "New messages aren’t being analyzed");
    assert.equal(await section.getByRole('button').count(), 0, 'A confirmed analysis block must not offer a status retry that cannot resolve it');
    const geometry = await section.evaluate((node) => {
      const bounds = node.getBoundingClientRect();
      const content = node.querySelector('[data-region-content]').getBoundingClientRect();
      // Sections an installation doesn't offer stay mounted but unrendered, so the next one is the next rendered one.
      const sections = [...document.querySelectorAll('[data-settings-section]')].filter((section) => section.getClientRects().length > 0);
      const next = sections[sections.indexOf(node.closest('[data-settings-section]')) + 1].getBoundingClientRect();
      const notice = node.querySelector('[role="status"]').getBoundingClientRect();
      const title = node.querySelector('h2');
      const header = title.closest('[data-settings-section-header]');
      const status = header.querySelector('[data-settings-status]').getBoundingClientRect();
      const range = document.createRange(); range.selectNodeContents(header);
      const titleRange = document.createRange(); titleRange.selectNodeContents(title);
      return { minimum: parseFloat(getComputedStyle(node).minBlockSize), height: bounds.height, bottom: bounds.bottom,
        contentBottom: content.bottom, nextTop: next.top, horizontalOverflow: node.scrollWidth > node.clientWidth,
        headerBeforeNotice: [...range.getClientRects()].every((box) => box.bottom <= notice.top) && status.bottom <= notice.top,
        statusFits: status.left >= bounds.left && status.right <= bounds.right,
        titleStatusSeparate: [...titleRange.getClientRects()].every((box) => box.bottom <= status.top || box.top >= status.bottom || box.right <= status.left || box.left >= status.right) };
    });
    assert(geometry.height >= geometry.minimum, 'Essential content must preserve its minimum and remain free to grow');
    assert(geometry.contentBottom <= geometry.bottom + 1 && geometry.nextTop >= geometry.contentBottom,
      'The full notice must fit before the next Settings section');
    assert(geometry.headerBeforeNotice, 'The heading and summary must finish before the warning');
    assert(geometry.statusFits && geometry.titleStatusSeparate, 'The status must fit the section and remain separate from its title');
    assert(!geometry.horizontalOverflow, 'Expanded essential copy must not require horizontal scrolling');
    assert.equal(await notice.getByRole('button', { name: 'Show details' }).count(), 0);
  } finally { await page.close(); }
});

for (const mode of ['light', 'dark']) for (const [width, scale] of [[1440, 1], [390, 1], [320, 2]]) {
  test(`Dashboard mismatch V03 at ${width} with ${scale}x text in ${mode}`, async t => {
    const page = await browser.newPage({ colorScheme: mode, reducedMotion: 'reduce' });
    try {
      await page.addInitScript(value => {
        const setFontSize = () => {
          const root = document.documentElement;
          if (!root) return;
          root.style.fontSize = `${value * 100}%`;
          observer.disconnect();
        };
        const observer = new MutationObserver(setFontSize);
        observer.observe(document, { childList: true });
        setFontSize();
      }, scale);
      const open = async workspace => {
        await page.goto(harness.base + `?workspace=${workspace}&mode=${mode}`);
        await page.waitForFunction(() => window.__workspaceFixture);
        await page.evaluate(() => document.fonts.ready);
        await settle(page);
      };
      t.diagnostic(JSON.stringify(await measureDashboardMismatch(page, open, width, scale)));
    } finally { await page.close(); }
  });
}

test('a new status in the Dashboard rows moves nothing beside it', async () => {
  const page = await browser.newPage({ reducedMotion: 'reduce' });
  try {
    await page.goto(harness.base + '?workspace=home&state=populated');
    const row = page.getByRole('region', { name: 'Browser extension', exact: true });
    await row.getByText('Catching up', { exact: true }).waitFor();
    await page.evaluate(() => document.fonts.ready);
    const places = () => row.evaluate(node => [node, ...node.querySelectorAll('p, a, button')].map(element => {
      const { x, y, width, height } = element.getBoundingClientRect();
      return [x, y, width, height];
    }));
    const before = await places();
    await page.evaluate(() => window.__workspaceFixture.disconnected());
    await page.getByRole('button', { name: /^Status: (Updated |Some things couldn’t load)/ }).waitFor();
    assert.equal(await row.getByText('Catching up', { exact: true }).count(), 0, 'Only the program knows the current extension status');
    assert.deepEqual(await places(), before);
    await page.evaluate(() => { const fixture = window.__workspaceFixture; fixture.agent({ ...fixture.agentSample(), status: 'disconnected' }); });
    await row.getByText('Catching up', { exact: true }).waitFor({ state: 'detached' });
    assert.deepEqual(await places(), before);
  } finally { await page.close(); }
});

for (const mode of ['light', 'dark']) {
  test(`a tap leaves no control of the app looking pointed at in ${mode}`, async () => {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: mode, reducedMotion: 'reduce', hasTouch: true, isMobile: true });
    try {
      const page = await context.newPage();
      await page.clock.setFixedTime(FIXED_NOW);
      await page.goto(`${harness.base}?workspace=inbox&state=populated&mode=${mode}`, { waitUntil: 'networkidle' });
      assert(await page.evaluate(() => matchMedia('(hover: none)').matches));
      // The tap itself is what counts here, not what the control does.
      await page.evaluate(() => addEventListener('click', event => { event.preventDefault(); event.stopImmediatePropagation(); }, true));
      for (const [name, control] of Object.entries({
        'the chosen segment': page.getByRole('button', { name: /^All/, pressed: true }),
        'its neighbour': page.getByRole('button', { name: /^Unread/, pressed: false }),
        'a section': page.getByRole('link', { name: 'Settings', exact: true }),
      })) {
        const look = () => control.evaluate(node => { const { color, backgroundColor, backgroundImage } = getComputedStyle(node); return [color, backgroundColor, backgroundImage]; });
        const rest = await look();
        await control.tap();
        assert(await control.evaluate(node => node.matches(':hover')), `The tap didn't reach ${name}`);
        await page.waitForTimeout(500);
        assert.deepEqual(await look(), rest, name);
      }
    } finally { await context.close(); }
  });
}

test('activation Dashboard prompt uses Guided task geometry at 1440', async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce' });
  try {
    await page.goto(harness.base + '?workspace=dashboard-continuation&state=activating-full-analytics');
    await page.waitForFunction(() => window.__workspaceFixture);
    await publishActivation(page, 'review');
    const prompt = page.getByRole('region', { name: 'Turn on Full analytics' });
    await prompt.waitFor();
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    const geometry = await prompt.evaluate(node => {
      const title = node.querySelector('h2');
      const body = node.querySelector('p');
      const action = node.querySelector('.onboarding-action');
      const style = getComputedStyle(title);
      return {
        width: node.getBoundingClientRect().width,
        padding: getComputedStyle(node).padding,
        fontSize: style.fontSize,
        titleLines: title.getClientRects().length,
        titleHeight: parseFloat(style.height),
        lineHeight: parseFloat(style.lineHeight),
        actionGap: action.getBoundingClientRect().top - body.getBoundingClientRect().bottom,
      };
    });
    assert.equal(geometry.width, 760);
    assert.equal(geometry.padding, '32px');
    assert.equal(geometry.fontSize, '22px');
    assert.equal(geometry.titleLines, 1);
    assert.equal(geometry.titleHeight, geometry.lineHeight);
    assert.equal(geometry.actionGap, 24);
  } finally { await page.close(); }
});

for (const mode of ['light', 'dark']) for (const width of [320, 390, 1440]) {
  test(`Dashboard collection continuation uses Guided task geometry at ${width} in ${mode}`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 900 }, colorScheme: mode, reducedMotion: 'reduce' });
    try {
      for (const [state, title] of [
        ['allow-message-collection', 'Allow OnlyFans activity collection'],
        ['allow-onlyfans-access', 'Allow site access'],
        ['message-collection-off', 'OnlyFans activity collection is off'],
      ]) {
        await page.goto(harness.base + `?workspace=dashboard-continuation&state=${state}&mode=${mode}`);
        if (width === 320) await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
        const task = page.getByRole('region', { name: title, exact: true });
        await task.waitFor();
        await page.evaluate(() => document.fonts.ready);
        const geometry = await task.evaluate(node => {
          const title = node.querySelector('h2');
          const headingStyle = getComputedStyle(title);
          const bounds = node.getBoundingClientRect();
          const spot = node.querySelector('.onboarding-spot')?.getBoundingClientRect();
          const region = node.closest('[data-reserved-region="dashboard-setup"]').getBoundingClientRect();
          return { width: bounds.width, left: bounds.left, regionLeft: region.left, spot: spot?.width,
            padding: getComputedStyle(node).padding, fontSize: headingStyle.fontSize,
            titleHeight: title.getBoundingClientRect().height, lineHeight: parseFloat(headingStyle.lineHeight),
            fits: node.scrollWidth <= node.clientWidth && bounds.right <= innerWidth && document.documentElement.scrollWidth <= innerWidth };
        });
        assert.equal(geometry.spot, 40);
        assert.equal(geometry.left, geometry.regionLeft);
        assert(geometry.fits);
        assert.equal(await task.getByRole('button', { name: 'Review in browser', exact: true }).count(), 1);
        if (width === 1440) {
          assert.equal(geometry.width, 760);
          assert.equal(geometry.padding, '32px');
          assert.equal(geometry.fontSize, '22px');
          assert.equal(geometry.titleHeight, geometry.lineHeight);
        }
      }
    } finally { await page.close(); }
  });
}

for (const mode of ['light', 'dark']) for (const width of [320, 390, 1440]) test(`activation offer scroll and styling at ${width} in ${mode}`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 640 }, reducedMotion: 'reduce', colorScheme: mode });
  try {
    await page.goto(harness.base + `?workspace=settings&state=fresh&mode=${mode}`);
    await page.waitForFunction(() => window.__workspaceFixture);
    if (width === 320) await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await openActivationReview(page);
    const offer = page.getByRole('dialog', { name: 'Activate Full analytics' });
    await page.evaluate(() => document.fonts.ready);
    await settle(page);
    const geometry = await offer.evaluate(node => {
      const content = node.querySelector('.MuiDialogContent-root');
      const rows = [...node.querySelectorAll('dl > div')];
      const price = rows[1].querySelector('dd');
      const caption = price.lastElementChild;
      const quiet = [...node.querySelectorAll('.MuiButton-text')];
      const style = getComputedStyle(node);
      return {
        clipped: content.scrollHeight > content.clientHeight,
        shadow: style.boxShadow,
        spot: node.querySelector('.onboarding-spot')?.getBoundingClientRect().width,
        rowCount: rows.length,
        valueAlignments: rows.map(row => getComputedStyle(row.querySelector('dd')).textAlign),
        valuesShareLeftEdge: rows.every(row => row.querySelector('dt').getBoundingClientRect().left
          === row.querySelector('dd').getBoundingClientRect().left),
        valueStyle: [getComputedStyle(price).fontWeight, getComputedStyle(price).fontVariantNumeric, getComputedStyle(price).textAlign],
        captionStyle: [getComputedStyle(caption).color, getComputedStyle(caption).display, getComputedStyle(caption).fontWeight],
        secondaryInk: getComputedStyle(rows[0].querySelector('dt')).color,
        trailingDivider: getComputedStyle(rows.at(-1)).borderBottomWidth,
        quiet: quiet.map(button => [getComputedStyle(button).color, getComputedStyle(button).paddingInlineStart, getComputedStyle(button).textAlign]),
        ink: getComputedStyle(price).color,
        fits: node.getBoundingClientRect().left >= 0 && node.getBoundingClientRect().right <= innerWidth && node.scrollWidth <= node.clientWidth,
      };
    });
    assert(!geometry.clipped, 'The offer content must scroll with the title and actions');
    assert.notEqual(geometry.shadow, 'none');
    assert.equal(geometry.spot, 40);
    assert.equal(geometry.rowCount, 5);
    assert.deepEqual(geometry.valueStyle, ['600', 'tabular-nums', width === 320 ? 'start' : 'end']);
    assert(geometry.valueAlignments.every(align => align === (width === 320 ? 'start' : 'end')));
    assert.deepEqual(geometry.captionStyle, [geometry.secondaryInk, 'block', '400']);
    assert.notEqual(geometry.secondaryInk, geometry.ink);
    assert.equal(geometry.trailingDivider, '0px');
    assert(geometry.quiet.length >= 2 && geometry.quiet.every(([color, padding, align]) => color === geometry.ink && padding === '0px' && align === 'start'));
    assert(geometry.fits);
    await measureOfferPrice(offer, mode);
    if (width === 320) {
      assert(geometry.valuesShareLeftEdge);
      const title = offer.getByRole('heading');
      const before = await title.boundingBox();
      await offer.getByRole('button', { name: 'Use an activation code' }).scrollIntoViewIfNeeded();
      assert((await title.boundingBox()).y < before.y, 'Scrolling to the code entry moves the title with the rest of the offer');
    }
    await offer.getByRole('button', { name: 'Activate for free' }).focus();
    for (const name of ['Not now', 'Use an activation code']) {
      await page.keyboard.press('Tab');
      assert(await offer.getByRole('button', { name }).evaluate(button => button === document.activeElement));
    }
    await offer.getByRole('button', { name: 'Use an activation code' }).click();
    const code = page.getByRole('dialog', { name: 'Use an activation code' });
    assert.equal(await code.locator('.onboarding-spot').count(), 1);
    assert(await code.getByRole('textbox', { name: 'Activation code' }).evaluate(input => input === document.activeElement));
  } finally { await page.close(); }
});

for (const width of [320, 390, 600]) test(`supported activation recovery grows beyond its minimum at ${width} with doubled text`, async () => {
  const page = await browser.newPage({ viewport: { width, height: 1000 }, reducedMotion: 'reduce' });
  try {
    await page.goto(harness.base + '?workspace=settings&state=loading&transitions=1&mode=light');
    await page.waitForFunction(() => window.__workspaceFixture);
    const push = (method, ...args) => page.evaluate(({ method, args }) => window.__workspaceFixture[method](...args), { method, args });
    await push('snapshot', 'fresh'); await push('connection', 'connected');
    for (const key of await push('pending')) await push('release', key, 'fresh');
    await openActivationReview(page);
    await push('desktopActionError', 'reply_lost');
    await page.getByRole('button', { name: 'Activate for free' }).click();
    const expected = 'Activation could not be confirmed.';
    await push('release', 'onboarding.readiness', 'fresh');
    await page.getByRole('alert').filter({ hasText: expected }).waitFor();
    await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    await page.evaluate(() => document.fonts.ready); await settle(page);
    const section = page.getByRole('dialog');
    const notice = section.getByRole('alert');
    assert.equal(await notice.innerText(), expected);
    await notice.scrollIntoViewIfNeeded();
    await settle(page);
    const geometry = await section.evaluate(node => {
      const notice = node.querySelector('[role="alert"]');
      const box = notice.getBoundingClientRect();
      const action = node.querySelector('.MuiDialogActions-root').getBoundingClientRect();
      const range = document.createRange(); range.selectNodeContents(notice);
      return { height: box.height,
        fits: [...range.getClientRects()].every(text => text.left >= box.left && text.right <= box.right && text.bottom <= box.bottom),
        actionPrecedes: action.bottom <= box.top && box.bottom <= node.getBoundingClientRect().bottom,
        modalFits: node.getBoundingClientRect().left >= 0 && node.getBoundingClientRect().right <= innerWidth,
        pageFits: document.documentElement.scrollWidth <= innerWidth + 1 };
    });
    assert(geometry.height > 0, 'Recovery must occupy a readable row');
    assert(geometry.fits && geometry.actionPrecedes && geometry.modalFits && geometry.pageFits, 'The complete modal recovery and its action must remain separate and reachable: ' + JSON.stringify(geometry));
    assert.equal(await notice.getByRole('button', { name: 'Show details' }).count(), 0);
  } finally { await page.close(); }
});

for (const width of [320, 390]) for (const mode of ['light', 'dark']) test(`passkey pending and recovery fit at ${width} with doubled text in ${mode}`, async () => {
  const height = width === 320 ? 640 : 900;
  const page = await browser.newPage({ viewport: { width, height }, reducedMotion: 'reduce', colorScheme: mode });
  try {
    await page.addInitScript(() => { new MutationObserver(() => {
      if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = '200%';
    }).observe(document, { childList: true, subtree: true }); });
    await page.goto(harness.base + `?workspace=passkey&state=loading&transitions=1&mode=${mode}`);
    await page.waitForFunction(() => window.__workspaceFixture);
    await page.evaluate(() => document.fonts.ready); await settle(page);
    const main = page.getByRole('main');
    const action = main.getByRole('button', { name: 'Sign in with passkey', exact: true });
    const flowBox = locator => locator.evaluate(node => {
      const { x, y, width, height } = node.getBoundingClientRect();
      return { x, y: y + window.scrollY, width, height };
    });
    const anchors = () => Promise.all([
      main.getByRole('heading', { level: 1 }), main.locator('.onboarding-surface-body'),
      main.locator('.onboarding-action-content'), main.getByRole('button', { name: 'Set up a passkey', exact: true }),
      page.getByRole('banner'),
    ].map(flowBox));
    const footer = page.getByRole('contentinfo');
    const restingFooter = await flowBox(footer);
    const before = await anchors();
    const buttonBox = await flowBox(action);
    const card = main.locator('[data-composition="trust"]');
    const restCard = await flowBox(card);
    const feedback = main.locator('[data-visual="passkey-feedback"]');
    assert.equal((await flowBox(feedback)).height, 0, 'Resting feedback has no reserved height');
    await action.click();
    const pendingRow = main.getByRole('status').filter({ hasText: 'Waiting for your passkey…' });
    await pendingRow.waitFor();
    await settle(page);
    assert.equal(await action.count(), 0, 'The pending row replaces the button');
    const pendingBox = await flowBox(pendingRow);
    assert.deepEqual([pendingBox.x, pendingBox.y, pendingBox.height], [buttonBox.x, buttonBox.y, buttonBox.height],
      'The pending row must start where the button starts and occupy its height');
    assert.deepEqual(await anchors(), before, 'Pending feedback must preserve layout anchors');
    assert.deepEqual(await flowBox(card), restCard, 'The pending row must preserve the card geometry');
    assert.deepEqual(await flowBox(footer), restingFooter, 'The pending row must preserve the footer geometry');
    assert.equal((await flowBox(feedback)).height, 0, 'Pending feedback has no reserved height');
    await page.evaluate(() => window.__workspaceFixture.reject('passkey.login', 'NotAllowedError'));
    await page.getByRole('alert').filter({ hasText: 'Sign-in didn’t finish.' }).waitFor(); await settle(page);
    assert.deepEqual(await anchors(), before, 'Incomplete sign-in must preserve layout anchors');
    assert.deepEqual(await flowBox(action), buttonBox, 'The restored action must return to its original geometry');
    const feedbackBox = await flowBox(feedback);
    assert(feedbackBox.height > 0 && feedbackBox.y >= before[3].y + before[3].height
      && await feedback.evaluate(node => node === node.parentElement.lastElementChild),
      'Visible feedback follows the content at the end of the card');
    const finalCard = await flowBox(card);
    const padding = await main.evaluate(node => parseFloat(getComputedStyle(node.parentElement).paddingBottom));
    assert.deepEqual(await flowBox(footer), { ...restingFooter,
      y: Math.max(restingFooter.y, finalCard.y + finalCard.height + padding) },
    'The footer stays at the viewport foot or follows the enlarged card');
    const geometry = await page.locator('[data-reserved-region="passkey-card"]').evaluate(node => {
      const box = node.getBoundingClientRect();
      const alert = node.querySelector('[role="alert"]');
      const range = document.createRange(); range.selectNodeContents(alert);
      return { textFits: [...range.getClientRects()].every(text => text.left >= box.left && text.right <= box.right && text.bottom <= box.bottom),
        pageFits: document.documentElement.scrollWidth <= innerWidth + 1 };
    });
    assert(geometry.textFits && geometry.pageFits, 'Passkey recovery must remain fully visible without horizontal scrolling');
    await page.getByRole('alert').scrollIntoViewIfNeeded();
    const box = await page.getByRole('alert').boundingBox();
    assert(box.y >= 0 && box.y + box.height <= height + 1, 'Passkey recovery must be reachable by scrolling');
    if (width === 320) assert(await page.evaluate(() => window.scrollY > 0), 'Overflowing recovery scrolls the document');
  } finally { await page.close(); }
});

for (const width of [320, 390]) for (const mode of ['light', 'dark']) for (const outcome of [true, false, 'unavailable']) {
  test(`delayed passkey status ${outcome} preserves the task at ${width} with doubled text in ${mode}`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce', colorScheme: mode });
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    let protectedRequests = 0, statusReads = 0;
    try {
      await installWatcher(page, { requiredRegions: ['passkey-card', 'passkey-feedback'], taskTransitions: 'passkey' });
      await page.addInitScript(() => { new MutationObserver(() => {
        if (document.documentElement && !document.documentElement.style.fontSize) document.documentElement.style.fontSize = '200%';
      }).observe(document, { childList: true, subtree: true }); });
      await page.route('**/*', async route => {
        const path = new URL(route.request().url()).pathname.replace(/^\/static\/dist(?=\/)/u, '');
        if (path === '/api/v1/saved-data/available' && route.request().method() === 'POST') return route.fulfill({ json: { available: false } });
        if (route.request().method() === 'POST') protectedRequests++;
        if (path === '/api/v1/webauthn/session-state') {
          statusReads++;
          await pending;
          return route.fulfill({ status: outcome === 'unavailable' ? 503 : 200, contentType: 'application/json',
            body: JSON.stringify({ enrolled: outcome, authenticated: false, csrf_token: null }) });
        }
        if (path.startsWith('/api/')) return route.fulfill({ status: 503, contentType: 'application/json', body: '{}' });
        if (!/^\/(assets\/[\w.-]+|index.html)?$/.test(path)) return route.abort();
        const body = await readFile(new URL(path === '/' ? 'index.html' : path.slice(1), new URL('../../app/static/dist/', import.meta.url)));
        return route.fulfill({ body, contentType: path.endsWith('.js') ? 'text/javascript' : path.endsWith('.css') ? 'text/css' : path.endsWith('.woff2') ? 'font/woff2' : 'text/html' });
      });
      await page.goto('http://production-status.localhost/', { waitUntil: 'domcontentloaded' });
      await page.getByRole('heading', { name: 'Checking for a passkey…', exact: true }).waitFor();
      await page.evaluate(() => document.fonts.ready); await settle(page);
      const title = page.getByRole('heading', { level: 1 });
      const start = await title.boundingBox();
      assert.equal(await page.getByRole('button').count(), 0, 'Unknown status cannot expose a passkey ceremony');
      release();
      await page.getByRole('heading', { name: outcome === false ? 'Set up a passkey'
        : outcome === true ? 'Confirm it’s you' : 'Can’t check your passkey right now', exact: true }).waitFor();
      if (outcome === 'unavailable') {
        await page.waitForTimeout(1000);
        await page.getByRole('heading', { name: 'Can’t check your passkey right now', exact: true }).waitFor();
      }
      await settle(page);
      const end = await title.boundingBox();
      assert.deepEqual([end.x, end.y, end.width], [start.x, start.y, start.width], 'A delayed status result retains the heading anchor');
      assert.equal(await page.getByRole('button').count(), outcome === 'unavailable' ? 0 : 1,
        outcome === 'unavailable' ? 'Unavailable status must not expose a ceremony or manual retry button' : 'Only one passkey action is focusable');
      const geometry = await page.locator('[data-reserved-region="passkey-card"]').evaluate(node => {
        const bounds = node.getBoundingClientRect();
        const range = document.createRange(); range.selectNodeContents(node);
        return { fits: [...range.getClientRects()].every(box => box.left >= bounds.left && box.right <= bounds.right && box.bottom <= bounds.bottom),
          pageFits: document.documentElement.scrollWidth <= innerWidth + 1 };
      });
      assert(geometry.fits && geometry.pageFits, 'All passkey text must fit naturally without horizontal scrolling');
      assert.equal(protectedRequests, 0, 'A status read cannot start enrollment or sign-in');
      assert.equal(statusReads, outcome === 'unavailable' ? 4 : 1);
      assert.deepEqual((await readWatcher(page)).failures, []);
    } finally { release(); await page.close(); }
  });
}

for (const width of [320, 390, 1440]) for (const mode of ['light', 'dark']) for (const motion of ['reduce', 'no-preference']) {
  test(`passkey arrival stays stationary at ${width} in ${mode} with ${motion} motion`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: motion, colorScheme: mode });
    let protectedRequests = 0, statusReads = 0;
    try {
      await installWatcher(page, { requiredRegions: ['passkey-card', 'passkey-feedback'], taskTransitions: 'passkey' });
      await page.route('**/*', async route => {
        const path = new URL(route.request().url()).pathname.replace(/^\/static\/dist(?=\/)/u, '');
        if (path === '/api/v1/saved-data/available' && route.request().method() === 'POST') return route.fulfill({ json: { available: false } });
        if (route.request().method() === 'POST') protectedRequests++;
        if (path === '/api/v1/webauthn/session-state') {
          statusReads++;
          return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ enrolled: true, authenticated: false, csrf_token: null }) });
        }
        if (path.startsWith('/api/')) return route.fulfill({ status: 503, contentType: 'application/json', body: '{}' });
        if (!/^\/(assets\/[\w.-]+|index.html)?$/.test(path)) return route.abort();
        const body = await readFile(new URL(path === '/' ? 'index.html' : path.slice(1), new URL('../../app/static/dist/', import.meta.url)));
        return route.fulfill({ body, contentType: path.endsWith('.js') ? 'text/javascript' : path.endsWith('.css') ? 'text/css' : path.endsWith('.woff2') ? 'font/woff2' : 'text/html' });
      });
      await page.goto('http://production-arrival.localhost/', { waitUntil: 'domcontentloaded' });
      await page.getByRole('heading', { name: 'Confirm it’s you', exact: true }).waitFor();
      assert.equal(await page.locator('main').evaluate(node => getComputedStyle(node).animationName), 'none');
      await page.waitForTimeout(350);
      await settle(page);
      const observation = await readWatcher(page);
      assert(observation.frames.some(frame => frame.regions.some(region => region.id === 'passkey-card')), 'The first visible task must be measured');
      assert.deepEqual(observation.failures, [], 'Initial task arrival must preserve its painted geometry');
      assert.equal(protectedRequests, 0, 'Task arrival cannot start a passkey ceremony');
      assert.equal(statusReads, 1);
    } finally { await page.close(); }
  });
}

for (const width of [320, 390]) for (const mode of ['light', 'dark']) for (const fonts of ['delayed', 'missing', 'late']) {
  test(`passkey ${fonts} fonts keep the first visible task stable at ${width} in ${mode}`, async () => {
    const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: 'reduce', colorScheme: mode });
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    let protectedRequests = 0, statusReads = 0;
    try {
      await installWatcher(page, { requiredRegions: ['passkey-card', 'passkey-feedback'], taskTransitions: 'passkey' });
      await page.route('**/*', async route => {
        const path = new URL(route.request().url()).pathname.replace(/^\/static\/dist(?=\/)/u, '');
        if (path === '/api/v1/saved-data/available' && route.request().method() === 'POST') return route.fulfill({ json: { available: false } });
        if (route.request().method() === 'POST') protectedRequests++;
        if (path === '/api/v1/webauthn/session-state') {
          statusReads++;
          return route.fulfill({ contentType: 'application/json', body: JSON.stringify({ enrolled: true, authenticated: false, csrf_token: null }) });
        }
        if (path.startsWith('/api/')) return route.fulfill({ status: 503, contentType: 'application/json', body: '{}' });
        if (!/^\/(assets\/[\w.-]+|index.html)?$/.test(path)) return route.abort();
        if (path.endsWith('.woff2')) {
          if (fonts === 'missing') return route.fulfill({ status: 404 });
          await pending;
        }
        const body = await readFile(new URL(path === '/' ? 'index.html' : path.slice(1), new URL('../../app/static/dist/', import.meta.url)));
        return route.fulfill({ body, contentType: path.endsWith('.js') ? 'text/javascript' : path.endsWith('.css') ? 'text/css' : path.endsWith('.woff2') ? 'font/woff2' : 'text/html' });
      });
      await page.goto('http://production-fonts.localhost/', { waitUntil: 'domcontentloaded' });
      if (fonts !== 'missing') {
        await page.waitForFunction(() => document.querySelector('[data-passkey-font]')?.dataset.passkeyFont === 'loading');
        assert.equal(await page.getByRole('button').count(), 0, 'Hidden setup controls cannot be exposed to assistive technology');
        assert.equal(await page.getByRole('heading', { level: 1 }).count(), 0);
        await page.keyboard.press('Tab');
        assert(await page.evaluate(() => !document.activeElement.closest('[data-passkey-font]')), 'Hidden setup cannot receive keyboard focus');
        await page.waitForTimeout(250);
        assert.equal(statusReads, 1, 'Font loading cannot delay the existing context request');
        if (fonts === 'delayed') release();
      }
      const expected = fonts === 'delayed' ? 'ready' : 'fallback';
      await page.waitForFunction(expected => document.querySelector('[data-passkey-font]')?.dataset.passkeyFont === expected, expected);
      await page.getByRole('heading', { name: 'Confirm it’s you', exact: true }).waitFor();
      await settle(page);
      const action = page.getByRole('button', { name: 'Sign in with passkey', exact: true });
      const bounds = () => Promise.all([page.locator('header'), page.getByRole('heading', { level: 1 }), action,
        page.locator('[data-reserved-region="passkey-feedback"]'), page.locator('footer')].map(node => node.boundingBox()));
      const before = await bounds();
      await action.focus();
      if (fonts === 'late') {
        release(); await page.evaluate(() => document.fonts.ready); await settle(page);
        assert.equal(await page.locator('[data-passkey-font]').getAttribute('data-passkey-font'), 'fallback');
        assert.deepEqual(await bounds(), before, 'Late resource success must not move the visible fallback task');
        assert(await action.evaluate(node => document.activeElement === node), 'Late resource success must preserve action focus');
      }
      const family = await page.getByRole('heading', { level: 1 }).evaluate(node => getComputedStyle(node).fontFamily);
      assert(family.includes(expected === 'ready' ? 'Inter' : 'Arial'));
      assert.equal(await page.getByRole('button').count(), 1);
      assert.equal(protectedRequests, 0, 'Resource readiness cannot start a passkey ceremony');
      assert.equal(statusReads, 1);
      const observation = await readWatcher(page);
      const firstTaskFrame = observation.frames.find(frame => frame.task?.startsWith('passkey:'));
      assert(firstTaskFrame?.regions.some(region => region.id === 'passkey-heading'), 'The heading must be visible on the first task frame');
      assert.deepEqual(observation.failures, []);
    } finally { release(); await page.close(); }
  });
}

for (const workspace of ['home', 'inbox', 'settings']) {
  test('signed out workspace opens sign-in on ' + workspace, async () => {
    const page = await browser.newPage();
    try {
      await page.goto(harness.base + '?workspace=' + workspace + '&state=populated');
      await page.waitForFunction(() => window.__workspaceFixture);
      await page.evaluate(() => window.__workspaceFixture.protocolError({
        code: 'unauthorized', fatal: true, retryable: false, related_message_id: null, detail: 'Session ended',
      }));
      await settle(page);
      await page.getByRole('button', { name: 'Sign in with passkey' }).waitFor({ timeout: 4000 });
      assert.equal(await page.getByText('You were signed out.', { exact: true }).count(), 1);
      assert.deepEqual(await page.getByRole('button').allTextContents(), ['Sign in with passkey']);
      assert.equal(await page.locator('#main-content').count(), 0);
    } finally { await page.close(); }
  });
}

for (const workspace of ['inbox', 'settings', 'home']) {
  for (const width of [390, 1200]) test('only the header names a lost connection on ' + workspace + ' at ' + width, async () => {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    try {
      await page.goto(harness.base + '?workspace=' + workspace + '&state=populated');
      await page.waitForFunction(() => window.__workspaceFixture);
      await page.waitForLoadState('networkidle');
      await page.evaluate(() => document.fonts.ready);
      await page.clock.install();
      const next = page.locator(workspace === 'settings' ? 'nav[aria-label="Settings sections"]:visible, [data-reserved-region="settings-browser"]'
        : workspace === 'home' ? '[data-reserved-region="dashboard-overview"]' : '[data-reserved-region="inbox-content"]').first();
      const start = await next.boundingBox();
      await page.evaluate(() => window.__workspaceFixture.disconnected());
      await page.clock.fastForward(3100);
      await settle(page);
      const status = page.locator('[data-reserved-region="freshness-status"]:visible button');
      assert.equal(await status.getAttribute('data-tone'), 'unknown');
      assert.match(await status.getAttribute('aria-label'), /^Status: (Updated |Some things couldn’t load)/);
      assert.equal(await page.locator('main').getByText(/reconnecting|interrupted/i).count(), 0);
      assert.deepEqual(await next.boundingBox(), start);
    } finally { await page.close(); }
  });
}
for (const workspace of ['inbox', 'settings', 'home']) test('unverified collection on ' + workspace, async () => {
  const page = await browser.newPage();
  try {
    await page.goto(harness.base + '?workspace=' + workspace + '&state=populated');
    await page.waitForFunction(() => window.__workspaceFixture);
    await page.evaluate(() => {
      const fixture = window.__workspaceFixture;
      const snapshot = fixture.sample();
      snapshot.projection.canonical_revision++;
      fixture.snapshot('populated', snapshot);
      fixture.browser({ capture: 'active' });
    });
    await settle(page);
    assert.equal(await page.locator('[data-reserved-region="freshness-status"]:visible').innerText(), 'Catching up');
    assert.equal(await page.getByText(/New messages are saved as they arrive|can’t be (shown|counted) right now/).count(), 0);
    if (workspace !== 'inbox') assert(await page.locator('main').getByText('Catching up').count() > 0);
    await page.evaluate(() => window.__workspaceFixture.browser(null));
    await settle(page);
    assert.equal(await page.getByText(/Not checked|hasn’t been checked|Waiting for extension settings/).count(), 0);
  } finally { await page.close(); }
});

for (const width of [390, 1200]) {
  test('visible home next step and clear digits at ' + width, async () => {
    const page = await browser.newPage({ viewport: { width, height: 844 } });
    try {
      await page.goto(harness.base + '?workspace=home&state=populated');
      await page.waitForFunction(() => window.__workspaceFixture);
      await page.waitForLoadState('networkidle');
      await page.evaluate(() => document.fonts.ready);
      const overview = page.locator('[data-reserved-region="dashboard-overview"]');
      const start = await overview.boundingBox();
      for (const capture of ['off', 'paused', 'active']) {
        await page.evaluate(capture => window.__workspaceFixture.browser({ capture }), capture);
        await settle(page);
        const box = await page.locator('[data-reserved-region="dashboard-connection"]').boundingBox();
        assert(box.height > 0 && box.y + box.height <= start.y + 1 && box.y + box.height <= 844);
        assert.deepEqual(await overview.boundingBox(), start);
      }
      const total = page.locator('[data-visual="message-total"]');
      assert.equal(await total.innerText(), '18,406');
      assert.match(await total.locator('span').evaluate(el => getComputedStyle(el, '::first-letter').fontFamily), /^.Inter Variable/);
    } finally { await page.close(); }
  });
}
