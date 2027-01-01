import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { chromium } from 'playwright';
import { startHarness } from './capture.mjs';

let browser, harness;
before(async () => { browser = await chromium.launch(); harness = await startHarness(); });
after(async () => { await browser?.close(); harness?.vite.kill(); });

function check(name, run, reducedMotion = 'no-preference') {
  test(name, async () => {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion, timezoneId: 'UTC' });
    page.setDefaultTimeout(7500);
    const open = async (workspace, state) => {
      await page.goto(harness.base + '?mode=light&workspace=' + workspace + '&state=' + state);
      await page.waitForFunction(() => window.__workspaceFixture);
      await page.evaluate(() => document.fonts.ready);
    };
    try { await run(page, open); } finally { await page.close(); }
  });
}
const shape = (page, kind) => page.locator('[data-placeholder="' + kind + '"]').first();
const sign = page => page.locator('button[data-phase]:visible');
const status = page => page.locator('header [data-tone]:visible').allTextContents();
const style = (element, key) => element.evaluate((node, key) => getComputedStyle(node)[key], key);
const change = (page, state) => page.evaluate(state => window.__workspaceFixture.analytics(state), state);
const rect = locator => locator.evaluate(node => {
  const { x, y, width, height } = node.getBoundingClientRect();
  return { x, y, width, height };
});

check('known labels and axes remain and empty view controls are disabled at half opacity', async (page, open) => {
  await open('analytics', 'loading');
  await page.getByText('Average reply time', { exact: true }).waitFor();
  assert.equal(await page.locator('[data-visual="tone-baseline"]').count(), 1);
  const choice = page.getByRole('group', { name: 'View' });
  assert.equal(await choice.locator('button:disabled').count(), 2);
  assert.equal(await style(choice, 'opacity'), '0.5');
  await change(page, 'model');
  assert.equal(await choice.locator('button:disabled').count(), 0);
});

check('strokes fade from jade and warm neutral and the message surface stays closed', async (page, open) => {
  await open('home', 'loading');
  for (const [kind, color] of [['number', '85.6521'], ['bar', '85.6521'], ['text', '88.3958']]) {
    const gradient = await style(shape(page, kind), 'backgroundImage');
    assert.match(gradient, /linear-gradient/);
    assert(gradient.includes(color) || gradient.includes(String(Number(color) / 100).slice(0, 6)), gradient);
    assert.match(gradient, /transparent|0, 0, 0, 0/);
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  await open('inbox', 'loading');
  const bubble = shape(page, 'message');
  assert.equal(await style(bubble, 'backgroundImage'), 'none');
  assert.equal(await style(bubble, 'borderTopWidth'), '1px');
  assert.match(await style(bubble.locator('i').first(), 'backgroundImage'), /linear-gradient/);
  assert.notEqual(await style(bubble, 'backgroundColor'), await style(page.locator('[data-outgoing]').first(), 'backgroundColor'));
});

check('the delay and stagger belong to one pass of light down the card', async (page, open) => {
  await open('home', 'loading');
  const timings = await page.locator('[data-placeholder="number"]').evaluateAll(nodes => nodes.map(node =>
    node.getAnimations().map(anim => [anim.animationName, anim.effect.getTiming().delay, anim.effect.getTiming().duration])));
  assert.deepEqual(timings[0].find(([name]) => name === 'read-delay'), ['read-delay', 300, 0]);
  const pass = timings.map(items => items.find(([name]) => name === 'read-pass'));
  assert.equal(pass[0][2], 2400);
  assert.equal(Math.round(pass[1][1] - pass[0][1]), 130);
  const glow = page.locator('[data-read-glow]').first();
  assert.notEqual(await glow.evaluate(node => getComputedStyle(node, '::after').backgroundImage), 'none');
});

check('a failed attempt extinguishes the glow and leaves the same half-lit shapes', async (page, open) => {
  await open('analytics', 'loading');
  const part = await shape(page, 'number').elementHandle();
  await change(page, 'error');
  await sign(page).waitFor();
  assert.equal(await style(page.locator('[data-read="resting"]').first(), 'transitionDuration'), '0.7s');
  await page.waitForFunction(node => getComputedStyle(node).getPropertyValue('--read-light') === '0', part);
  assert.equal(await style(part, 'opacity'), '0.5');
  assert.equal(await page.locator('[data-read-glow]').first().evaluate(node => getComputedStyle(node, '::after').opacity), '0');
});

async function failedChat(page, open) {
  await open('inbox', 'populated');
  await page.evaluate(() => history.replaceState(null, '', '/inbox' + location.search));
  await page.clock.install({ time: new Date('2026-06-30T14:54:50Z') });
  await page.clock.pauseAt(new Date('2026-06-30T14:55:00Z'));
  await page.evaluate(() => window.__workspaceFixture.hold(true));
  await page.getByRole('button', { name: /^Conversation with/ }).nth(1).click();
  const fail = async () => {
    await page.waitForFunction(() => window.__workspaceFixture.pending().includes('message.getPage'), null, { polling: 50 });
    await page.evaluate(() => window.__workspaceFixture.reject('message.getPage', 'Error'));
  };
  await fail();
  await page.clock.runFor(2000);
  await fail();
  await page.clock.runFor(999);
  assert.equal(await sign(page).count(), 0);
  await page.clock.runFor(1);
  await sign(page).waitFor();
}

check('the sign waits three seconds and never turns with an exclamation mark', async (page, open) => {
  await failedChat(page, open);
  const button = sign(page);
  assert.equal((await rect(button)).width, 44);
  assert.equal((await rect(button.locator('svg'))).width, 28);
  assert.equal(await button.locator('path').count(), 1);
  assert.equal(await style(button.locator('.read-ring'), 'animationName'), 'read-fill');
  await page.clock.runFor(3000);
  assert.equal(await button.locator('path').count(), 0);
  assert.equal(await style(button.locator('g'), 'animationName'), 'read-turn');
  assert.equal(await page.locator('[data-read="lit"] [data-placeholder="message"]').count(), 7);
});

check('one read for three panels reserves one sign beside the page title', async (page, open) => {
  await open('analytics', 'loading');
  const title = page.getByRole('heading', { name: 'Analytics', exact: true });
  const position = await rect(title);
  await change(page, 'error');
  await sign(page).waitFor();
  assert.equal(await sign(page).count(), 1);
  assert.deepEqual(await rect(title), position);
  assert(Math.abs((await rect(sign(page))).x - position.x - position.width) < 1);
  assert.equal(await sign(page).getAttribute('data-phase'), 'closed');

  await open('home', 'loading');
  await page.evaluate(() => {
    window.__workspaceFixture.connection('connected');
    window.__workspaceFixture.preparation(false);
  });
  const button = sign(page);
  await button.waitFor();
  assert.match(await button.getAttribute('aria-label'), /^Your numbers couldn’t load/);
  for (const width of [390, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    const panel = page.getByRole('region', { name: 'Overview', exact: true });
    const label = await rect(panel.getByText('Conversations', { exact: true }));
    const target = await rect(button);
    const card = await rect(panel);
    assert(Math.abs(label.y + label.height / 2 - target.y - target.height / 2) < 2);
    assert(Math.abs(label.x - card.x - (card.x + card.width - target.x - target.width)) < 2);
  }
});

check('details fit a phone, use a single countdown sentence and show only safe facts', async (page, open) => {
  await failedChat(page, open);
  await sign(page).press('Enter');
  await page.clock.runFor(300);
  const details = page.getByRole('dialog', { name: 'Messages couldn’t load.' });
  await details.evaluate(node => Promise.allSettled(node.getAnimations().map(anim => anim.finished)));
  const box = await rect(details);
  assert(box.width === 316 && box.x >= 0 && box.x + box.width <= 390 && box.y + box.height <= 844, JSON.stringify(box));
  assert(box.y >= (await rect(sign(page))).y + 44);
  assert.match(await details.innerText(), /Messages couldn’t load\.\s*Loading took too long\. Next try in 3 s\.\s*no_answer · \d\d:\d\d/);
  assert.equal(await details.getByRole('button').innerText(), 'Copy');
  await page.clock.runFor(3000);
  assert.doesNotMatch(await details.innerText(), /Next try/);
});

check('seven messages end at the bottom and the chart ribbon straddles zero', async (page, open) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await open('inbox', 'loading');
  const bubbles = page.locator('[data-placeholder="message"]');
  await bubbles.first().waitFor({ state: 'attached' });
  assert.equal(await bubbles.count(), 7);
  const bottom = await rect(bubbles.last());
  const pane = await rect(page.locator('[data-message-scroll]'));
  assert(Math.abs(pane.y + pane.height - bottom.y - bottom.height - 24) < 1);
  assert.match(await style(bubbles.last().locator('..'), 'maskImage'), /linear-gradient/);
  await open('analytics', 'loading');
  const ribbon = await rect(shape(page, 'chart'));
  const axis = await rect(page.locator('[data-visual="tone-baseline"]'));
  assert(Math.abs(ribbon.y + ribbon.height / 2 - axis.y) < 1);
  assert(Math.abs(ribbon.width - axis.width) < 1);
});

check('the arriving number rises ten pixels inside its original reservation', async (page, open) => {
  await open('home', 'loading');
  const box = page.locator('[data-visual="message-total"]');
  const place = await rect(box);
  await page.evaluate(() => window.__workspaceFixture.snapshot('populated'));
  const value = box.locator('[data-arriving]');
  const frame = await value.evaluate(node => node.getAnimations().find(a => a.animationName === 'read-arrival')?.effect.getKeyframes()[0]);
  assert(frame);
  assert.equal(frame.opacity, '0');
  assert.match(frame.transform, /translateY\(10px\)/);
  assert.deepEqual(await rect(box), place);
});

check('a local sign does not replace the status of the program', async (page, open) => {
  await open('analytics', 'model');
  const before = await status(page);
  await change(page, 'error');
  await sign(page).waitFor();
  assert.deepEqual(await status(page), before);
  assert.doesNotMatch(before.join(''), /Some things couldn’t load/);
});

check('reduced motion keeps the light steady and the ring still', async (page, open) => {
  await failedChat(page, open);
  const bubble = shape(page, 'message');
  assert.equal(await style(bubble, 'opacity'), '0.5');
  assert.equal(await style(sign(page).locator('.read-ring'), 'animationName'), 'none');
  await page.clock.runFor(3000);
  assert.equal(await style(bubble, 'opacity'), '1');
  assert.equal(await style(sign(page).locator('g'), 'animationName'), 'none');
  assert.doesNotMatch(await style(bubble, 'animationName'), /read-pass/);
}, 'reduce');
