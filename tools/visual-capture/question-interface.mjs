import assert from 'node:assert/strict';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { chromium } from 'playwright';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const output = process.argv[2];
if (!output) throw new Error('Provide a new output directory.');
await mkdir(output, { recursive: false });
const browser = await chromium.launch({ headless: true });
const results = [];
const heldResponses = new Set();
async function bounds(locator) {
  return locator.evaluate(async (element) => {
    await Promise.all(element.getAnimations().map((animation) => animation.finished.catch(() => {})));
    const { x, y, width, height } = element.getBoundingClientRect();
    return { x, y, width, height };
  });
}
try {
  for (const width of [375, 1280]) {
    const page = await browser.newPage({ viewport: { width, height: 900 }, timezoneId: 'Europe/Helsinki' });
    page.setDefaultTimeout(15_000);
    await page.clock.setFixedTime(new Date('2026-09-19T12:00:00Z'));
    let mode = 'rows', cardReads = 0;
    const delayed = new Map();
    const geometry = [];
    function hold(kind) {
      assert.equal(delayed.has(kind), false);
      let entered, rejectEntered, release;
      const wait = { entered: new Promise((resolve, reject) => { entered = resolve; rejectEntered = reject; }),
        released: new Promise((resolve) => { release = resolve; }),
        enter: () => { clearTimeout(timer); entered(); }, release: () => { clearTimeout(timer); release(); } };
      const timer = setTimeout(() => { rejectEntered(new Error(`${kind} request did not arrive`)); release(); }, 15_000);
      delayed.set(kind, wait);
      heldResponses.add(wait);
      return wait;
    }
    function unchanged(before, after, state) {
      for (const control of Object.keys(before)) {
        for (const axis of ['x', 'y', 'width', 'height']) {
          assert.ok(Math.abs(before[control][axis] - after[control][axis]) <= 0.75,
            `${width}px ${state}: ${control} ${axis} moves from ${before[control][axis]} to ${after[control][axis]}`);
        }
      }
      geometry.push({ state, before, after });
    }
    await page.route('**/api/**', async (route) => {
      const url = new URL(route.request().url());
      const method = route.request().method();
      let json, kind;
      let status = 200;
      if (url.pathname === '/api/v1/insights/questions' && method === 'GET') {
        kind = 'catalog';
        json = { questions: [{ question: 'no_later_creator_reply.v1', enabled: true },
          { question: 'pricing_discussions.v1', enabled: false, reason: 'analytics_pricing_not_qualified' }] };
      } else if (url.pathname === '/api/v1/insights/questions' && method === 'POST') {
        kind = 'answer';
        assert.equal(route.request().headers()['x-csrf-token'], 'synthetic-question-csrf');
        const input = route.request().postDataJSON();
        assert.equal('account' in input || 'creator_account_id' in input, false);
        json = await page.evaluate(async (p) => (await import('/tests/questionFixture.ts')).answer(p, p.cursor ? 2 : 1), input);
        json.page.total_matching_conversations = 2;
        json.page.has_more = !input.cursor;
        json.next_cursor = input.cursor ? null : 'synthetic-next';
        if (mode === 'unknown') {
          json.page.rows = []; json.page.total_matching_conversations = 0;
          json.page.evaluated_conversation_count = 2; json.page.undetermined_conversation_count = 2;
          json.page.has_more = false; json.next_cursor = null;
        }
        if (mode === 'error') {
          status = 503;
          json = { detail: { availability: 'error' } };
        }
        if (mode === 'stale') {
          status = 404;
          json = { detail: { code: 'analytics_question_cursor_stale' } };
        }
      } else if (url.pathname === '/api/v1/insights/questions/evidence/context' && method === 'POST') {
        kind = 'evidence';
        cardReads++;
        assert.equal(route.request().headers()['x-csrf-token'], 'synthetic-question-csrf');
        const { reference, ...options } = route.request().postDataJSON();
        assert.deepEqual(options, { request_version: 'analytics-findings-request.v1', before: 5, after: 5, include_reply: true });
        if (mode === 'refused') {
          status = 404;
          json = { detail: { code: 'analytics_evidence_unavailable' } };
        } else {
          json = await page.evaluate(async () => (await import('/tests/questionFixture.ts')).evidence());
          json.reference = reference;
          json.items[0].reference = reference;
          const [current, next] = json.items;
          next.reference.conversation_ref = reference.conversation_ref;
          const original = { ...next, text: 'Synthetic earlier message', reference: { ...reference,
            message_ref: 'm1:' + '4'.repeat(64), sent_at: '2026-09-18T09:00:00Z' } };
          if (mode === 'older') json.reply_to = original;
          else {
            json.items = [original, current, next];
            json.anchor_index = 1;
            json.reply_to = 0;
          }
        }
      } else { await route.abort(); return; }
      const wait = delayed.get(kind);
      if (wait) {
        delayed.delete(kind);
        wait.enter();
        await wait.released;
        heldResponses.delete(wait);
      }
      await route.fulfill({ status, json, headers: { 'Cache-Control': 'no-store' } });
    });
    const catalogWait = hold('catalog');
    await page.goto('http://127.0.0.1:5187/tests/question-browser.html');
    await catalogWait.entered;
    await page.evaluate(async () => {
      await document.fonts.ready;
      await Promise.all(document.getAnimations().filter(animation => Number.isFinite(animation.effect.getComputedTiming().endTime))
        .map(animation => animation.finished.catch(() => {})));
    });
    const run = page.locator('button[type="submit"]');
    async function controls() {
      return { question: await bounds(page.getByRole('combobox', { name: 'Question' })),
        start: await bounds(page.getByLabel('Start date')), end: await bounds(page.getByLabel('End date')),
        run: await bounds(run), form: await bounds(page.locator('form')),
        guidance: await bounds(page.getByText(/^This checks saved messages only\./)) };
    }
    const initialControls = await controls();
    catalogWait.release();
    await page.waitForFunction(() => !document.querySelector('button[type="submit"]').disabled);
    unchanged(initialControls, await controls(), 'catalog ready');
    await page.getByLabel('Start date').fill('2026-09-19');
    await page.getByLabel('End date').fill('2026-09-18');
    await run.click();
    await page.getByRole('alert').filter({ hasText: /Choose an end date/ }).waitFor();
    unchanged(initialControls, await controls(), 'invalid dates');
    await page.getByLabel('Start date').fill('2026-09-13');
    await page.getByLabel('End date').fill('2026-09-19');
    const answerWait = hold('answer');
    await run.focus(); await run.press('Enter');
    await answerWait.entered;
    unchanged(initialControls, await controls(), 'answer pending');
    assert.equal(await page.getByRole('table').count(), 0);
    answerWait.release();
    await page.getByRole('table').waitFor();
    unchanged(initialControls, await controls(), 'answer ready');
    await page.screenshot({ path: path.join(output, `questions-${width}.png`), fullPage: true, animations: 'disabled' });
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.evaluate(() => window.dispatchEvent(new Event('synthetic-question-offline')));
    await page.getByText('You can’t run a question right now.').waitFor();
    assert.equal(await run.isDisabled(), true);
    assert.equal(await page.getByRole('table').isVisible(), true);
    unchanged(initialControls, await controls(), 'reconnecting');
    await page.screenshot({ path: path.join(output, `reconnecting-${width}.png`), fullPage: true, animations: 'disabled' });
    await page.evaluate(() => window.dispatchEvent(new Event('synthetic-question-online')));
    await page.waitForFunction(() => !document.querySelector('button[type="submit"]').disabled);
    assert.equal(await page.getByRole('table').isVisible(), true);
    unchanged(initialControls, await controls(), 'reconnected');
    mode = 'error';
    const errorWait = hold('answer');
    await run.click();
    await errorWait.entered;
    assert.equal(await page.getByRole('table').count(), 0);
    unchanged(initialControls, await controls(), 'replacement pending');
    errorWait.release();
    await page.getByRole('button', { name: /The answer couldn’t load/ }).waitFor();
    unchanged(initialControls, await controls(), 'answer error');
    mode = 'stale';
    await page.getByText('We couldn’t answer this question.', { exact: true }).waitFor();
    unchanged(initialControls, await controls(), 'longest request guidance');
    assert.equal(await page.locator('[data-question-status]').evaluate(el => getComputedStyle(el).overflow), 'clip');
    mode = 'rows';
    await run.click();
    await page.getByRole('table').waitFor();
    await page.getByRole('button', { name: 'Next page' }).click();
    await page.getByText('Page 2', { exact: true }).waitFor();
    const sourceWait = hold('evidence');
    const trigger = page.getByRole('button', { name: /View source 1/ });
    await trigger.press('Enter');
    await sourceWait.entered;
    const dialog = page.getByRole('dialog');
    const close = dialog.getByRole('button', { name: 'Close', exact: true });
    const open = dialog.getByRole('link', { name: 'Open chat', exact: true });
    const history = dialog.getByRole('region', { name: 'Messages' });
    const anchor = history.locator('[aria-current=true]');
    async function dialogControls(ready = false) {
      const value = { dialog: await bounds(dialog), close: await bounds(close) };
      if (ready) value.open = await bounds(open);
      return value;
    }
    await page.getByRole('dialog', { name: 'Saved message' }).waitFor();
    const sourceControls = await dialogControls();
    await page.screenshot({ path: path.join(output, `opening-${width}.png`), fullPage: true, animations: 'disabled' });
    sourceWait.release();
    await page.getByRole('dialog', { name: 'Riley Morgan', exact: true }).waitFor();
    await anchor.getByText('Synthetic', { exact: true }).waitFor();
    await history.getByText('Synthetic saved conversation', { exact: true }).waitFor();
    await anchor.locator('blockquote').getByText('Synthetic earlier message', { exact: true }).waitFor();
    assert.equal(await history.getByRole('article').count(), 3);
    assert.equal(cardReads, 1);
    assert.equal(await dialog.locator('img').count(), 0);
    assert.equal(await open.getAttribute('href'), '/inbox?conversation=synthetic-chat&message=synthetic-message');
    assert.equal(await history.evaluate(el => el.scrollWidth <= el.clientWidth), true);
    unchanged(sourceControls, await dialogControls(), 'message and context ready');
    const historyControls = await dialogControls(true);
    await page.screenshot({ path: path.join(output, `source-${width}.png`), fullPage: true, animations: 'disabled' });
    const axeSource = await readFile(path.join(root, 'frontend/node_modules/axe-core/axe.min.js'), 'utf8');
    await page.addScriptTag({ content: axeSource });
    const audit = await page.evaluate(() => globalThis.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa'] }));
    assert.deepEqual(audit.violations.map((v) => v.id), []);
    await page.keyboard.press('Escape');
    await dialog.waitFor({ state: 'hidden' });
    assert.equal(await trigger.evaluate(el => document.activeElement === el), true);
    mode = 'older';
    await trigger.press('Enter');
    await anchor.waitFor();
    await history.getByLabel('Gap in messages').waitFor();
    await anchor.locator('blockquote').getByText('Synthetic earlier message', { exact: true }).waitFor();
    await page.screenshot({ path: path.join(output, `older-${width}.png`), fullPage: true, animations: 'disabled' });
    assert.equal(cardReads, 2);
    unchanged(historyControls, await dialogControls(true), 'reopened by keyboard');
    const recheck = hold('evidence');
    await page.evaluate(() => window.dispatchEvent(new Event('synthetic-question-change')));
    await recheck.entered;
    assert.equal(await history.getByRole('article').count(), 3);
    unchanged(historyControls, await dialogControls(true), 'checking source after arrival');
    await page.screenshot({ path: path.join(output, `checking-source-${width}.png`), fullPage: true, animations: 'disabled' });
    const checked = page.waitForEvent('requestfinished', request => request.url().endsWith('/questions/evidence/context'));
    recheck.release();
    await checked;
    unchanged(historyControls, await dialogControls(true), 'messages arrived');
    await page.evaluate(() => window.dispatchEvent(new Event('synthetic-question-resync')));
    await history.waitFor({ state: 'hidden' });
    assert.equal(await dialog.getByRole('article').count(), 0);
    unchanged(sourceControls, await dialogControls(), 'resync');
    await page.screenshot({ path: path.join(output, `resync-${width}.png`), fullPage: true, animations: 'disabled' });
    const fresh = hold('evidence');
    await page.evaluate(() => window.dispatchEvent(new Event('synthetic-question-online')));
    await fresh.entered;
    assert.equal(await dialog.getByRole('article').count(), 0);
    unchanged(sourceControls, await dialogControls(), 'rechecking hidden source');
    fresh.release();
    await history.waitFor();
    unchanged(historyControls, await dialogControls(true), 'history after resync');
    mode = 'refused';
    await page.evaluate(() => window.dispatchEvent(new Event('synthetic-question-change')));
    await dialog.getByText('This message is no longer available.', { exact: true }).waitFor();
    assert.equal(await open.count(), 0);
    assert.equal(await dialog.getByRole('button', { name: 'Try again' }).count(), 0);
    assert.equal(await dialog.getByRole('article').count(), 0);
    unchanged(sourceControls, await dialogControls(), 'recheck refused');
    await page.screenshot({ path: path.join(output, `refused-${width}.png`), fullPage: true, animations: 'disabled' });
    await page.evaluate(() => window.dispatchEvent(new Event('synthetic-question-switch')));
    await page.getByRole('dialog').waitFor({ state: 'hidden' });
    assert.equal(await page.getByRole('table').count(), 0);
    mode = 'unknown';
    await page.reload();
    await run.click();
    await page.getByText(/Reply status could not be determined/).waitFor();
    await page.screenshot({ path: path.join(output, `undetermined-${width}.png`), fullPage: true, animations: 'disabled' });
    results.push({ width, pagination: true, source: true, openChat: true, keyboardFocusRestored: true,
      arrivalPreserved: true, reconnectPreserved: true, accountSwitchCleared: true, noPageOverflow: true, accessibilityViolations: audit.violations.length, geometry });
    await page.close();
  }
  await writeFile(path.join(output, 'report.json'), JSON.stringify({ synthetic: true, results }, null, 2));
  console.log(JSON.stringify(results.map(({ geometry, ...result }) => ({ ...result, geometryChecks: geometry.length }))));
} finally {
  for (const wait of heldResponses) wait.release();
  await browser.close();
}
