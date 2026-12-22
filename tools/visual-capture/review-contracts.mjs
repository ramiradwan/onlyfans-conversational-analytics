import assert from 'node:assert/strict';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { reviewCases } from './ci/inventory.mjs';
import { activationDecision, openActivationReview } from './desktop-decision-fixtures.mjs';
import { measureFindingCopy, prepareFindings } from './screen-matrix.mjs';

export function contrastAgainst(foreground, backdrop) {
  const rgb = foreground.slice(0, 3).map((c, i) => (c * foreground[3] + backdrop[i] * (1 - foreground[3])) / 255);
  const luminance = (channels) => channels.map((c) => c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4)
    .reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
  const a = luminance(rgb), b = luminance(backdrop.slice(0, 3).map((c) => c / 255));
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}
export function assertStateHierarchy(rest, hovered, selected, paper) {
  for (const property of ['fill', 'ink']) {
    const ranks = [rest, hovered, selected].map((state) => contrastAgainst(state[property], paper));
    assert(ranks[2] > ranks[1] && ranks[1] > ranks[0], `${property}: selected > hover > rest failed: ${ranks}`);
  }
}

const tokenReference = /^\{([^{}]+)\}$/;
export function resolveAuthoredToken(tokens, value, seen = []) {
  const match = typeof value === 'string' ? tokenReference.exec(value) : null;
  if (!match) return value;
  if (seen.includes(match[1])) throw new Error(`Token reference cycle: ${[...seen, match[1]].join(' -> ')}`);
  const target = match[1].split('.').reduce((node, key) => node?.[key], tokens);
  if (target === undefined) throw new Error(`Unresolved token reference: ${match[1]}`);
  return resolveAuthoredToken(tokens, target, [...seen, match[1]]);
}
export async function measureOfferPrice(dialog, mode) {
  const authored = JSON.parse(await readFile(new URL('../../frontend/src/theme/tokens.json', import.meta.url), 'utf8'));
  const measurement = await dialog.evaluate((node, expected) => {
    const label = [...node.querySelectorAll('dt')].find(dt => dt.textContent === 'Price');
    const field = label?.nextElementSibling;
    if (field?.tagName !== 'DD' || field.children.length !== 2) throw new Error('Expected a price and credit count in the Price definition');
    const [value, credits] = field.children;
    const probe = document.createElement('span');
    probe.hidden = true;
    node.append(probe);
    const srgb = color => {
      probe.style.color = `color(from ${color} srgb r g b / alpha)`;
      const resolved = getComputedStyle(probe).color;
      const match = /^color\(srgb ([\d.e+-]+) ([\d.e+-]+) ([\d.e+-]+)(?: \/ ([\d.e+-]+))?\)$/.exec(resolved);
      if (!match) throw new Error('Expected computed sRGB for the offer field');
      return [...match.slice(1, 4).map(channel => Number(channel) * 255), Number(match[4] ?? 1)];
    };
    try {
      const style = getComputedStyle(value), quiet = getComputedStyle(credits);
      const fieldStyle = getComputedStyle(field), paper = getComputedStyle(node);
      const box = value.getBoundingClientRect(), caption = credits.getBoundingClientRect(), area = field.getBoundingClientRect();
      const text = document.createRange();
      text.selectNodeContents(value);
      return {
        value: value.textContent, credits: credits.textContent,
        ink: srgb(style.color), fill: srgb(style.backgroundColor),
        expected: expected && { ink: srgb(expected.ink), fill: srgb(expected.fill) },
        creditInk: srgb(quiet.color), creditFill: srgb(quiet.backgroundColor),
        labelInk: srgb(getComputedStyle(label).color),
        fieldFill: srgb(fieldStyle.backgroundColor), paper: srgb(paper.backgroundColor),
        fieldGradient: fieldStyle.backgroundImage, paperGradient: paper.backgroundImage,
        valueGradient: style.backgroundImage, creditGradient: quiet.backgroundImage,
        fits: box.left >= area.left && box.right <= area.right && box.bottom <= caption.top
          && credits.scrollWidth <= credits.clientWidth,
        padding: box.width - text.getBoundingClientRect().width,
        cursor: style.cursor, decoration: style.textDecorationLine,
        noninteractive: value.tagName === 'SPAN'
          && !field.querySelector('a, button, input, select, textarea, [role], [tabindex], [contenteditable]'),
      };
    } finally { probe.remove(); }
  }, authored.tier3.offerPrice?.[mode] && Object.fromEntries(['ink', 'fill']
    .map(key => [key, resolveAuthoredToken(authored, authored.tier3.offerPrice[mode][key])])));
  assert.equal(measurement.value, 'Free');
  assert.equal(measurement.credits, `Uses ${activationDecision.offer.pilot_credit_cost} pilot credit`);
  assert.equal(measurement.fill[3], 1, 'Price value must have an opaque fill');
  assert.equal(measurement.ink[3], 1);
  assert.equal(measurement.paper[3], 1);
  assert.equal(measurement.creditFill[3], 0, 'Credits must sit on paper');
  assert.equal(measurement.fieldFill[3], 0, 'The Price definition must sit on paper');
  for (const key of ['fieldGradient', 'paperGradient', 'valueGradient', 'creditGradient']) assert.equal(measurement[key], 'none');
  assert.deepEqual(measurement.creditInk, measurement.labelInk, 'Credit text must use the surrounding muted ink');
  assert(measurement.fits && measurement.padding > 0 && measurement.padding <= 16, 'Price value and credit count fit separately');
  assert(measurement.noninteractive && measurement.cursor === 'auto' && measurement.decoration === 'none', 'Price is display-only');
  const priceContrast = contrastAgainst(measurement.ink, measurement.fill);
  const creditContrast = contrastAgainst(measurement.creditInk, measurement.paper);
  assert(priceContrast >= 11, `${mode} offer price field contrast ${priceContrast}:1 is below 11:1`);
  assert(creditContrast >= 4.5, `${mode} offer credit text contrast ${creditContrast}:1 is below 4.5:1`);
  const { expected, ...rendered } = measurement;
  assert.deepEqual({ ink: rendered.ink, fill: rendered.fill }, expected, `Offer price must render the ${mode} pair`);
  return { mode, ...rendered, priceContrast, creditContrast };
}
export const near = (value, expected, label, tolerance = 0.6) => assert(Math.abs(value - expected) <= tolerance, `${label}: ${value}, expected ${expected}`);
async function appearance(locator) {
  return locator.evaluate((element) => {
    const css = getComputedStyle(element), r = element.getBoundingClientRect();
    const rgba = (color) => {
      const canvas = document.createElement('canvas'); canvas.width = canvas.height = 1;
      const context = canvas.getContext('2d'); context.fillStyle = color; context.fillRect(0, 0, 1, 1);
      const [r, g, b, a] = context.getImageData(0, 0, 1, 1).data; return [r, g, b, a / 255];
    };
    return { x: r.x, y: r.y, width: r.width, height: r.height, canvas: rgba(css.getPropertyValue('--bridge-palette-background-default') || getComputedStyle(document.body).backgroundColor), fill: rgba(css.backgroundColor), ink: rgba(css.color),
      background: css.backgroundColor, gradient: css.backgroundImage, filter: css.backdropFilter, radius: css.borderRadius, font: css.fontFamily,
      fontSize: parseFloat(css.fontSize), spacing: css.letterSpacing, border: css.borderWidth, animation: css.animationName,
      duration: css.animationDuration, delay: css.animationDelay, iterations: css.animationIterationCount,
      outlineWidth: css.outlineWidth, outlineStyle: css.outlineStyle, outlineOffset: css.outlineOffset, focusVisible: element.matches(':focus-visible') };
  });
}
async function centerPixel(page, locator) {
  // Isolate the shared background from the two SVG renderers for the pixel comparison.
  const old = await locator.locator('svg').evaluateAll((nodes) => nodes.map((n) => { const value = n.style.visibility; n.style.visibility = 'hidden'; return value; }));
  const png = await locator.screenshot({ animations: 'disabled' });
  await locator.locator('svg').evaluateAll((nodes, values) => nodes.forEach((n, i) => { n.style.visibility = values[i]; }), old);
  return page.evaluate(async (encoded) => {
    const image = new Image(); image.src = 'data:image/png;base64,' + encoded; await image.decode();
    const c = document.createElement('canvas'); c.width = image.width; c.height = image.height;
    const ctx = c.getContext('2d'); ctx.drawImage(image, 0, 0);
    return [...ctx.getImageData(Math.floor(c.width / 2), Math.floor(c.height / 2), 1, 1).data];
  }, png.toString('base64'));
}
export function assertTrustAnchors(before, after) {
  for (const [name, box] of Object.entries(before)) {
    near(after[name].x, box.x, name + ' x');
    near(after[name].y, box.y, name + ' y');
  }
}

export async function measureTrustPasskeys(page, open, mode, screenshot) {
  const measurements = [];
  const targets = [
    { width: 1440, height: 900, scale: 1 },
    { width: 390, height: 844, scale: 1 },
    { width: 320, height: 900, scale: 2 },
  ];
  for (const { width, height, scale } of targets) {
    await page.setViewportSize({ width, height });
    await open('home');
    const homeBrand = await appearance(page.locator('[data-visual="brand-tile"]').first());
    await open('passkey', 'resting&transitions=1');
    if (scale === 2) await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
    const main = page.getByRole('main');
    const card = main.locator('[data-composition="trust"]');
    const brand = page.locator('[data-visual="brand-tile"]').filter({ visible: true });
    const heading = card.getByRole('heading', { level: 1, name: 'Confirm it’s you' });
    const tile = card.locator('[data-visual="passkey-lock"] .onboarding-spot');
    const signIn = card.getByRole('button', { name: 'Sign in with passkey', exact: true });
    const setup = card.getByRole('button', { name: 'Set up a passkey', exact: true });
    const footer = page.getByRole('contentinfo');
    const banner = page.getByRole('banner');
    const feedback = card.locator('[data-visual="passkey-feedback"]');
    await heading.waitFor();
    assert.equal(await brand.count(), 1);
    assert.equal(await main.getByRole('banner').count(), 0);
    assert.equal(await card.locator('.MuiButton-contained').count(), 1);
    assert(await signIn.evaluate(node => node.classList.contains('MuiButton-contained')));
    assert.equal(await card.locator('[data-visual="brand-tile"]').count(), 0);
    const [brandBox, headerBox, cardBox, tileBox, titleBox, mainBox] = await Promise.all(
      [brand, banner, card, tile, heading, main].map(appearance),
    );
    near(brandBox.width, 32, 'passkey brand width');
    near(brandBox.height, 32, 'passkey brand height');
    assert(headerBox.y + headerBox.height <= cardBox.y);
    assert(brandBox.x >= headerBox.x && brandBox.y >= headerBox.y
      && brandBox.x + brandBox.width <= headerBox.x + headerBox.width
      && brandBox.y + brandBox.height <= headerBox.y + headerBox.height, 'The brand must fit the header');
    assert(cardBox.x >= mainBox.x && cardBox.x + cardBox.width <= mainBox.x + mainBox.width);
    near(tileBox.width, 40, 'passkey spot width');
    near(tileBox.height, 40, 'passkey spot height');
    assert.equal(tileBox.radius, '12px');
    assert(tileBox.x > cardBox.x && tileBox.y > cardBox.y && tileBox.y + tileBox.height <= titleBox.y);
    assert(contrastAgainst(tileBox.ink, tileBox.fill) >= 3, 'passkey spot contrast');
    near(titleBox.fontSize, width > 600 ? 24 : 22 * scale, 'passkey title');
    assert(titleBox.font.includes('Inter'));
    near((await appearance(feedback)).height, 0, 'empty feedback height');
    for (let index = 0; index < 4 && !await setup.evaluate(node => document.activeElement === node); index++) {
      await page.keyboard.press('Tab');
    }
    await page.waitForFunction(node => node.matches(':focus-visible') && getComputedStyle(node).outlineWidth === '2px',
      await setup.elementHandle(), { timeout: 3000 });
    near(parseFloat((await appearance(setup)).outlineWidth), 2, 'setup keyboard focus ring');
    if (scale === 1) await screenshot(page, `passkey-layout-${mode}-${width}.png`);

    const anchors = async () => {
      const scrollTop = await page.evaluate(() => window.scrollY);
      const fixed = { brand, banner, footer };
      const inCard = { heading, tile, action: card.locator('.onboarding-action-content'), body: card.locator('.onboarding-surface-body') };
      return Object.fromEntries(await Promise.all(Object.entries({ ...fixed, ...inCard }).map(async ([name, locator]) => {
        const box = await appearance(locator);
        box.y += scrollTop;
        return [name, box];
      })));
    };
    const rest = await anchors();
    await signIn.click();
    const pending = card.getByRole('status').filter({ hasText: 'Waiting for your passkey…' });
    await pending.waitFor();
    const pendingBoxes = await anchors();
    assertTrustAnchors(rest, pendingBoxes);
    near(pendingBoxes.action.height, rest.action.height, 'pending action height');
    near((await appearance(pending)).height, rest.action.height, 'pending status row height');
    assert.equal(await signIn.count(), 0);
    assert.equal((await appearance(pending.locator('svg'))).animation, 'none', 'reduced-motion pending arc');
    assert.equal((await appearance(card.locator('[data-swap]'))).animation, 'none', 'reduced-motion action swap');
    await page.evaluate(() => window.__workspaceFixture.reject('passkey.login', 'NotAllowedError'));
    const summary = feedback.getByRole('alert');
    await summary.waitFor();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const failed = await anchors();
    const { footer: restingFooter, ...restContent } = rest;
    assertTrustAnchors(restContent, failed);
    near(failed.action.height, rest.action.height, 'restored action height');
    const feedbackBox = await appearance(feedback);
    const summaryStyle = await appearance(summary);
    const failedCard = await appearance(card);
    const liveAction = await appearance(card.locator('.onboarding-action-content'));
    assert(feedbackBox.y >= liveAction.y + liveAction.height && feedbackBox.y + feedbackBox.height < failedCard.y + failedCard.height);
    const flow = await main.evaluate(node => ({
      cardBottom: node.querySelector('[data-composition="trust"]').getBoundingClientRect().bottom + window.scrollY,
      footerTop: document.querySelector('footer').getBoundingClientRect().top + window.scrollY,
      padding: parseFloat(getComputedStyle(node.parentElement).paddingBottom),
    }));
    near(failed.footer.x, restingFooter.x, 'footer x');
    near(flow.footerTop, Math.max(restingFooter.y, flow.cardBottom + flow.padding), 'footer follows card');
    near(failed.footer.height, restingFooter.height, 'footer height');
    assert(contrastAgainst(summaryStyle.ink, cardBox.fill) >= 4.5, 'passkey error text contrast');
    assert.equal(await summary.innerText(), 'Sign-in didn’t finish.');
    assert.equal((await appearance(summary.locator('[data-arrive]'))).animation, 'none', 'reduced-motion status end state');
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await summary.scrollIntoViewIfNeeded();
    const visibleFeedback = await appearance(summary);
    assert(visibleFeedback.y >= 0 && visibleFeedback.y + visibleFeedback.height <= height
      && visibleFeedback.y + visibleFeedback.height <= (await appearance(footer)).y, 'Passkey feedback can scroll into view above the footer');
    if (width === 1440) {
      for (const [locator, limit] of [[heading, 1], [card.locator('.onboarding-surface-body'), 2], [summary.locator('.onboarding-status span'), 1]]) {
        assert(await locator.evaluate((node, max) => {
          const range = document.createRange();
          range.selectNodeContents(node);
          return new Set([...range.getClientRects()].map(rect => rect.top)).size <= max;
        }, limit), 'passkey desktop copy budget');
      }
      await footer.evaluate(node => {
        node.style.position = 'relative';
        node.style.insetBlockStart = '2px';
      });
      try {
        const displaced = await anchors();
        assert.throws(() => assertTrustAnchors(failed, displaced), /footer y/);
      } finally {
        await footer.evaluate(node => {
          node.style.removeProperty('position');
          node.style.removeProperty('inset-block-start');
        });
      }
    }
    if (scale === 1) await screenshot(page, `passkey-error-${mode}-${width}.png`);
    measurements.push({ width, height, scale, homeBrand, cardBox, tileBox, titleBox, rest, pendingBoxes, failed, feedbackBox, summaryStyle });
  }
  return measurements;
}

async function textLines(locator) {
  return locator.evaluate((element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    const text = [...range.getClientRects()];
    const bounds = element.getBoundingClientRect();
    return {
      count: new Set(text.map(rect => rect.top)).size,
      fits: text.every(rect => rect.left >= bounds.left - 0.5 && rect.right <= bounds.right + 0.5
        && rect.top >= bounds.top - 0.5 && rect.bottom <= bounds.bottom + 0.5),
    };
  });
}

export async function checkReadingPositions(page) {
  const card = page.locator('[data-visual="findings-summary"]');
  const row = card.getByRole('button', { name: /^Custom requests / });
  await row.waitFor();
  await page.evaluate(() => document.fonts.ready);
  const position = () => row.evaluate(el => el.getBoundingClientRect().top + scrollY);
  const initial = await position();
  for (const [detail, text] of [['reading', '412 of'], ['partly', '1,180 of'], ['normal', 'Based on 1,284 messages']]) {
    await page.evaluate(state => window.dispatchEvent(new CustomEvent('findings:publish', { detail: state })), detail);
    await card.locator('[data-visual="counting-line"]').filter({ hasText: text }).waitFor();
    assert.equal(await position(), initial, 'First topic moved during ' + detail);
  }
}

export async function measureFindingsStates(page, base, mode, viewport) {
  const open = async state => {
    await page.goto(`${base}?stability=findings&state=${state}&mode=${mode}`);
    await page.evaluate(() => document.fonts.ready);
  };
  await open('long');
  const first = await measureFindingCopy(page, viewport);
  const card = page.locator('[data-visual="findings-summary"]');
  const cardAnchor = () => card.evaluate(node => {
    const { x, y, width } = node.getBoundingClientRect();
    return { x, y: y + scrollY, width };
  });
  const firstCard = await cardAnchor();
  const publish = state => page.evaluate(detail => window.dispatchEvent(new CustomEvent('findings:publish', { detail })), state);
  await publish('long');
  const seen = await measureFindingCopy(page, viewport, 'seen');
  const seenCard = await cardAnchor();
  for (const axis of ['x', 'y', 'width']) near(seenCard[axis], firstCard[axis], `Seen findings card ${axis}`);
  for (const part of Object.keys(first)) {
    near(seen[part].x, first[part].x, `Seen findings ${part} x`);
    near(seen[part].y, first[part].y, `Seen findings ${part} y`);
  }
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await open('normal');
  await checkReadingPositions(page);
  await open('pending');
  const pending = await measureFindingCopy(page, viewport, 'pending');
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  return { width: viewport.width, first, seen, pending };
}

export async function measureDashboardMismatch(page, open, width, scale) {
  await page.setViewportSize({ width, height: 900 });
  await open('home');
  await page.evaluate(value => { document.documentElement.style.fontSize = `${value * 100}%`; }, scale);
  const overview = page.getByRole('region', { name: 'Overview', exact: true });
  const overviewBefore = await appearance(overview);
  const dashboard = page.getByRole('heading', { name: 'Dashboard', level: 1, exact: true });
  const dashboardBefore = await appearance(dashboard);
  const task = page.locator('[data-reserved-region="dashboard-setup"] [data-dashboard-task-part^="activation:"]');
  const heading = task.getByRole('heading', { name: 'Full analytics unavailable', exact: true });
  const status = task.locator('.onboarding-status[role="status"]');
  const metrics = [];
  for (const [account, message] of [
    ['verified', 'Switch to the OnlyFans account you used for setup.'],
    ['unknown', 'Sign in to the OnlyFans account you want to connect.'],
  ]) {
    await page.evaluate(account => window.__workspaceFixture.desktopSnapshot({
      facts: { account }, creator_label: null, decision: null, decision_status: null, allowed_actions: ['activation.review'],
      analysis_readiness: { availability: 'current', creator_account_id: window.__workspaceFixture.state().creatorAccountId,
        value: { schema: 'ofca-analysis-readiness/v1', commercial_authority: 'required', analysis_admission: 'blocked' } },
      pending_operations: [{ operation_id: '22222222-2222-4222-8222-222222222222', action: 'activation.review',
        state: 'outcome_unknown', reason: 'account_mismatch' }],
    }), account);
    await heading.waitFor({ timeout: 5000 });
    const messageNode = status.getByText(message, { exact: true });
    await messageNode.waitFor();
    const titleLines = await textLines(heading);
    const body = await task.locator(':scope > p').all();
    const bodies = await Promise.all(body.map(textLines));
    const bodyLines = bodies.reduce((sum, lines) => sum + lines.count, 0);
    const statusLines = await textLines(messageNode);
    assert(titleLines.fits && bodies.every(lines => lines.fits) && statusLines.fits, 'Dashboard mismatch copy clips');
    assert(await status.evaluate(node => node.scrollWidth <= node.clientWidth && node.scrollHeight <= node.clientHeight), 'Dashboard mismatch status clips');
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'Dashboard mismatch overflows the page');
    assert.equal(await task.getByRole('button').count(), 0);
    near((await appearance(task)).x, dashboardBefore.x, 'Mismatch card left edge');
    const overviewAfter = await appearance(overview);
    const dashboardAfter = await appearance(dashboard);
    for (const dimension of ['x', 'y', 'width', 'height']) {
      near(overviewAfter[dimension], overviewBefore[dimension], `Overview ${dimension} after mismatch`);
      near(dashboardAfter[dimension], dashboardBefore[dimension], `Dashboard heading ${dimension} after mismatch`);
    }
    if (width === 1440) {
      assert.equal(titleLines.count, 1);
      assert(bodyLines <= 2);
      assert.equal(statusLines.count, 1);
    } else if (scale === 2) assert(statusLines.count > 1, 'Narrow Dashboard mismatch must wrap');
    metrics.push({ account, title: titleLines.count, body: bodyLines, status: statusLines.count });
  }
  return metrics;
}

function publishCounts(page, counts = {}) {
  return page.evaluate(values => {
    const fixture = window.__workspaceFixture;
    const { analytics } = fixture.sample();
    for (const [name, value] of Object.entries(values)) analytics[name].value = value;
    const { inbound_messages, outbound_messages } = analytics;
    inbound_messages.sample_size = outbound_messages.sample_size = inbound_messages.value + outbound_messages.value;
    fixture.snapshot('populated', { analytics, view_revision: fixture.state().viewRevision + 1 });
  }, counts);
}

export async function measureDashboardOnboarding(page, open) {
  const layouts = [];
  for (const [width, scale] of [[1440, 1], [390, 1], [320, 2]]) {
    await page.setViewportSize({ width, height: 900 });
    const dashboard = page.getByRole('heading', { name: 'Dashboard', level: 1, exact: true });
    await open('home', 'fresh');
    await page.evaluate(value => { document.documentElement.style.fontSize = `${value * 100}%`; }, scale);
    const setup = page.locator('[data-visual="setup-prompt"]');
    const title = setup.getByRole('heading', { name: 'Set up your browser to see your message counts', exact: true });
    await title.waitFor();
    near((await appearance(setup)).x, (await appearance(dashboard)).x, 'Setup card left edge');
    const titleLines = await textLines(title);
    const bodyLines = await textLines(setup.locator('.onboarding-surface-body'));
    assert(titleLines.fits && bodyLines.fits, 'Dashboard setup copy clips');
    if (width === 1440) {
      assert.equal(titleLines.count, 1);
      assert(bodyLines.count <= 2);
    } else if (scale === 2) assert(titleLines.count > 1 && bodyLines.count > 2, 'Narrow dashboard setup copy must wrap');
    assert.equal(await setup.getByRole('link', { name: 'Continue in browser', exact: true }).getAttribute('href'), '/settings#browser-extension');

    await open('home');
    await page.evaluate(value => { document.documentElement.style.fontSize = `${value * 100}%`; }, scale);
    await publishCounts(page);
    const basis = page.locator('[data-dashboard-saved-basis]');
    await basis.waitFor();
    assert.match(await basis.innerText(), /^Based on [\d,]+ messages saved on this computer so far\.$/u);
    const sent = page.locator('[data-reserved-region="metric-Sent"]');
    assert((await sent.boundingBox()).y < (await basis.boundingBox()).y, 'The saved basis must follow the counts');
    near((await appearance(basis)).x, (await appearance(dashboard)).x, 'Saved basis left edge');
    const count = page.locator('[data-visual="message-total"] [data-region-content]');
    assert.equal((await appearance(count)).animation, 'none');

    const connectionPill = page.getByRole('region', { name: 'Connection', exact: true })
      .locator('.onboarding-pill').filter({ hasText: /^Connected$/u }).first();
    const pillStyle = await appearance(connectionPill);
    const dotStyle = await appearance(connectionPill.locator('.onboarding-tone-dot'));
    near(dotStyle.width, 6, 'Connection status dot');
    assert.equal(await connectionPill.getAttribute('data-tone'), 'progress');
    assert.equal(pillStyle.fontSize, 12 * scale);

    const details = page.getByRole('button', { name: 'Details', exact: true });
    const basisBox = await basis.boundingBox();
    const detailsBox = await details.boundingBox();
    if (width < 600) {
      assert(detailsBox.y >= basisBox.y + basisBox.height, 'Details must follow the basis caption on narrow screens');
      near(detailsBox.x, basisBox.x, 'Details left edge on narrow screens');
    } else {
      assert(detailsBox.x >= basisBox.x + basisBox.width, 'Details must follow the caption in the same row');
      assert(detailsBox.y < basisBox.y + basisBox.height && detailsBox.y + detailsBox.height > basisBox.y, 'Details and the caption must share a row');
      const basisRegion = await basis.locator('xpath=ancestor::*[@data-reserved-region="dashboard-basis"]').boundingBox();
      near(detailsBox.x + detailsBox.width, basisRegion.x + basisRegion.width, 'Details right edge');
    }
    await page.keyboard.press('Tab');
    await details.focus();
    assert((await appearance(details)).focusVisible);
    await page.keyboard.press('Enter');
    await page.getByRole('dialog', { name: 'How these numbers are counted' }).waitFor();
    await page.keyboard.press('Escape');
    await page.waitForFunction(node => document.activeElement === node, await details.elementHandle());

    const overview = page.getByRole('region', { name: 'Overview', exact: true });
    const beforePause = await appearance(overview);
    await page.evaluate(() => window.__workspaceFixture.browser({ capture: 'paused' }));
    const pause = page.getByRole('region', { name: 'Paused by you', exact: true });
    await pause.waitFor();
    near((await appearance(overview)).y, beforePause.y, 'Overview y after pushed pause');
    near((await appearance(pause)).x, beforePause.x, 'Pause card left edge');
    assert((await appearance(pause)).width <= 760, 'Pause card exceeds its guided width');
    assert.match(await basis.innerText(), / Last updated .+\.$/u);
    assert.equal(await page.getByRole('button', { name: 'Review in browser', exact: true }).count(), 1);
    const basisLines = await textLines(basis);
    assert(basisLines.fits);
    if (width === 1440) assert.equal(basisLines.count, 1);

    if (scale === 2) {
      await publishCounts(page, { total_conversations: 1_234_567, total_messages: 9_999_999 });
      for (const [name, value] of [['conversation-total', '1,234,567'], ['message-total', '9,999,999']]) {
        const numeral = page.locator(`[data-visual="${name}"]`);
        await numeral.getByText(value, { exact: true }).waitFor();
        assert((await textLines(numeral)).fits, `${value} escapes its count row`);
      }
    } else {
      const status = page.locator('[data-reserved-region="dashboard-notice"] .onboarding-status');
      const verifyStatus = async (text, tone) => {
        const label = status.getByText(text, { exact: true });
        await label.waitFor();
        assert.equal(await status.getAttribute('data-tone'), tone);
        const mark = await appearance(status.locator('svg'));
        near(mark.width, 20, 'Freshness icon width');
        near(mark.height, 20, 'Freshness icon height');
        const labelBox = await appearance(label);
        assert.deepEqual(labelBox.ink, (await appearance(dashboard)).ink);
        assert((await basis.boundingBox()).y < labelBox.y, 'Freshness must follow the count basis');
        assert(labelBox.y + labelBox.height <= 900, 'Freshness must be above the fold');
        if (width === 1440) assert.equal((await textLines(label)).count, 1);
        if (tone === 'pending') assert.equal(mark.animation, 'none');
      };
      const band = page.locator('[data-reserved-region="issue-band"]');
      const bandBefore = await appearance(band);
      const saved = await count.innerText();
      await page.evaluate(() => { window.__workspaceFixture.disconnected(); window.__workspaceFixture.connection('reconnecting'); });
      await page.getByRole('button', { name: /^Status: Reconnecting/ }).waitFor();
      assert.equal(await band.innerText(), '');
      assert.equal(await count.innerText(), saved);
      await page.evaluate(() => window.__workspaceFixture.connection('disconnected'));
      await band.getByText('Connection interrupted', { exact: true }).waitFor();
      near((await appearance(band)).height, bandBefore.height, 'Reserved interruption line');
      near((await appearance(overview)).y, beforePause.y, 'Overview y during interruption');
      assert.equal(await status.count(), 0);
      assert.equal(await count.innerText(), saved);
      assert.match(await basis.innerText(), / Last updated .+\.$/u);
      await page.evaluate(() => window.__workspaceFixture.connection('connected'));
      await band.getByText('Connection interrupted').waitFor({ state: 'hidden' });
      assert.equal(await band.innerText(), '');
      near((await appearance(overview)).y, beforePause.y, 'Overview y while rechecking');
      await verifyStatus('Couldn’t check the latest update. Showing your saved counts.', 'attention');
      await publishCounts(page);
      await band.getByText('Connection interrupted').waitFor({ state: 'hidden' });
      assert.equal(await band.innerText(), '');
      await page.evaluate(() => window.__workspaceFixture.browser({ history_error_code: 'software_update_required' }));
      await verifyStatus('Update Conversation Analytics to continue.', 'attention');
    }
    const mismatch = await measureDashboardMismatch(page, open, width, scale);
    layouts.push({ width, scale, titleLines, bodyLines, basisLines, mismatch });
  }

  await page.emulateMedia({ reducedMotion: 'no-preference' });
  try {
    await page.setViewportSize({ width: 1440, height: 900 });
    await open('home', 'loading');
    const overview = page.getByRole('region', { name: 'Overview', exact: true });
    await page.getByRole('region', { name: 'Overview', busy: true }).waitFor();
    const loadingOverview = await appearance(overview);
    const connection = page.locator('[data-reserved-region="dashboard-connection"]');
    const loadingConnection = await appearance(connection);
    await page.evaluate(() => window.__workspaceFixture.snapshot('populated'));
    await page.getByRole('region', { name: 'Overview', busy: false }).waitFor();
    const count = page.locator('[data-visual="message-total"] [data-region-content]');
    const populatedOverview = await appearance(overview);
    const motion = await appearance(count);
    assert.notEqual(motion.animation, 'none');
    assert.equal(motion.duration, '0.2s');
    assert.equal(motion.iterations, '1');
    for (const label of ['Received', 'Sent']) {
      const numeral = page.locator(`[data-reserved-region="metric-${label}"] [data-region-content]`);
      const style = await appearance(numeral);
      assert.equal(style.duration, '0.2s');
      assert(parseFloat(style.delay) <= 0.08, `${label} arrives too late`);
    }
    const animationStart = () => count.evaluate(async node => {
      const [animation] = node.getAnimations();
      await animation.ready;
      return animation.startTime;
    });
    const start = await animationStart();
    await publishCounts(page, { total_messages: 18_407 });
    await page.locator('[data-visual="message-total"]').getByText('18,407', { exact: true }).waitFor();
    assert.equal(await animationStart(), start, 'An updated count must not replay its arrival');
    await page.evaluate(() => {
      const fixture = window.__workspaceFixture;
      fixture.connection('connected');
      fixture.agent(fixture.agentSample());
      fixture.resolve('onboarding.readiness', { schema: 'ofca-analysis-readiness/v1',
        commercial_authority: 'active', analysis_admission: 'admitted' });
    });
    await page.getByRole('region', { name: 'Connection', exact: true }).waitFor();
    near((await appearance(overview)).y, populatedOverview.y, 'Overview y after readiness');
    const loadedConnection = await appearance(connection);
    near((await appearance(overview)).y, loadingOverview.y + loadedConnection.height - loadingConnection.height,
      'Overview follows the connection summary after the first snapshot');
    return { layouts, motion: { duration: motion.duration, delay: motion.delay, iterations: motion.iterations } };
  } finally {
    await page.emulateMedia({ reducedMotion: 'reduce' });
  }
}

/** Separate interaction probes; they never alter a standard capture's state. */
export async function captureReviewChecks(browser, base, outDir, recorder = null) {
  const directory = join(outDir, 'review'); await mkdir(directory, { recursive: true });
  const checks = [], failures = [];
  let capturedFiles = [];
  const screenshot = async (page, filename) => {
    await page.screenshot({ path: join(directory, filename), animations: 'disabled' });
    capturedFiles.push('review/' + filename);
  };
  const record = async (name, action) => {
    const definition = reviewCases().find(value => value.name === name);
    const finish = recorder?.begin(`review-${definition?.mode}-${definition?.key}`, { mode: definition?.mode, name });
    capturedFiles = ['review/acceptance.json'];
    let passed = false;
    try { checks.push({ name, result: 'passed', measurements: await action() }); passed = true; }
    catch (error) { failures.push(`${name}: ${error.message}`); }
    finally { finish?.({ outcome: passed ? 'passed' : 'failed', observations: passed ? [name] : [], files: capturedFiles }); }
  };
  const setupHtml = (await readFile(new URL('../../extension/setup.html', import.meta.url), 'utf8'))
    .replace('<link rel="stylesheet" href="popup.css">', `<style>${await readFile(new URL('../../extension/popup.css', import.meta.url), 'utf8')}</style>`)
    .replace('<link rel="stylesheet" href="setup.css">', `<style>${await readFile(new URL('../../extension/setup.css', import.meta.url), 'utf8')}</style>`)
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>/g, '');
  for (const mode of ['light', 'dark']) {
    const context = await browser.newContext({ colorScheme: mode, locale: 'en-US', reducedMotion: 'reduce', timezoneId: 'UTC', viewport: { width: 1440, height: 900 } });
    const page = await context.newPage();
    // Review the settled status between the sample observation and its expiry.
    await page.clock.setFixedTime('2026-06-30T12:01:00.000Z');
    const open = async (workspace, state = 'populated') => {
      await page.goto(`${base}?workspace=${workspace}&state=${state}&mode=${mode}`, { waitUntil: 'networkidle' });
      await page.evaluate(() => document.fonts.ready);
    };
    try {
      await record(`${mode}: rail geometry, state hierarchy, tooltip and focus`, async () => {
        await open('home');
        const rail = page.getByLabel('Desktop navigation', { exact: true });
        const paper = await appearance(rail), canvas = { fill: paper.canvas };
        const tokens = JSON.parse(await readFile(new URL('../../frontend/src/theme/tokens.json', import.meta.url), 'utf8'));
        // Tier 3 names the tier 1 value it uses, as {tier1.path}.
        const token = (value) => typeof value === 'string' && /^\{[^}]+\}$/u.test(value)
          ? token(value.slice(1, -1).split('.').reduce((node, key) => node?.[key], tokens)) : value;
        const desktopRailWidth = token(tokens.tier3.shell.desktopRailWidth);
        assert.equal(typeof desktopRailWidth, 'number', 'rail width token');
        const itemWidth = 44;
        const borderWidth = 1;
        const sideInset = (desktopRailWidth - borderWidth - itemWidth) / 2;
        near(paper.x, 0, 'rail left edge');
        near(paper.width, desktopRailWidth, 'rail width');
        const links = rail.getByRole('link'); const boxes = [];
        for (const link of await links.all()) {
          const box = await appearance(link); boxes.push(box);
          near(box.width, itemWidth, 'rail item width'); near(box.height, 44, 'rail item height');
          near(box.x - paper.x, sideInset, 'left inset'); near(paper.x + paper.width - box.x - box.width, sideInset + borderWidth, 'right inset');
        }
        const header = await appearance(page.getByRole('banner'));
        const heading = await appearance(page.locator('main h1').first());
        near(paper.y - header.y - header.height, 0, 'rail gap below header');
        near(page.viewportSize().height - paper.y - paper.height, 0, 'rail bottom inset');
        near(heading.y - header.y - header.height, 20, 'heading gap below header');
        near(boxes[0].y - paper.y, 12, 'top inset'); assert.equal(paper.filter, 'none'); assert.equal(paper.fill[3], 1);
        if (mode === 'dark') assert(paper.fill.slice(0, 3).every((channel, i) => channel > canvas.fill[i]), 'rail must be lighter than canvas');
        const inbox = rail.getByRole('link', { name: 'Inbox', exact: true }); const rest = await appearance(inbox);
        const selected = await appearance(links.first()); await inbox.hover();
        await page.locator('.MuiTooltip-tooltip').waitFor({ state: 'visible' });
        const hovered = await appearance(inbox), tooltip = await appearance(page.locator('.MuiTooltip-tooltip'));
        assertStateHierarchy(rest, hovered, selected, paper.fill); near(tooltip.fontSize, 12, 'tooltip size');
        assert(contrastAgainst(tooltip.ink, [...tooltip.fill.slice(0, 3).map((c, i) => c * tooltip.fill[3] + paper.fill[i] * (1 - tooltip.fill[3])), 1]) >= 4.5, 'tooltip text contrast');
        await screenshot(page, `rail-hover-${mode}.png`);
        await page.mouse.move(400, 400); await page.keyboard.press('Tab'); await inbox.focus();
        await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
        const focus = await appearance(inbox); assert.deepEqual(focus.fill, hovered.fill); assert.notEqual(focus.background, 'rgba(0, 0, 0, 0.12)');
        assert(focus.focusVisible, 'keyboard focus is missing');
        assert.equal(focus.outlineWidth, '2px'); assert.equal(focus.outlineStyle, 'solid'); assert.equal(focus.outlineOffset, '-2px');
        await screenshot(page, `rail-focus-${mode}.png`);
        return { paper, canvas, header, heading, sideInset, boxes, rest, hovered, selected, focus, tooltip };
      });
      await record(`${mode}: setup and app brand pixels`, async () => {
        await open('home');
        const app = page.locator('[data-visual="brand-tile"]').first();
        const appPixel = await centerPixel(page, app), appStyle = await appearance(app);
        const setup = await context.newPage();
        try {
          await setup.setContent(setupHtml);
          const tile = setup.locator('.brand-mark'); const setupStyle = await appearance(tile);
          const setupPixel = await centerPixel(setup, tile);
          assert.equal(setupStyle.gradient, appStyle.gradient); assert.deepEqual(setupStyle.ink, appStyle.ink);
          // The setup tile sits on a fractional CSS pixel; a gradient sample can round by one channel level.
          assert(setupPixel.every((channel, i) => Math.abs(channel - appPixel[i]) <= 1), 'brand center differs beyond raster rounding');
          return { appPixel, setupPixel, appStyle, setupStyle };
        } finally { await setup.close(); }
      });
      await record(`${mode}: narrow navigation and restored keyboard focus`, async () => {
        await page.setViewportSize({ width: 390, height: 844 }); await open('home');
        const menu = page.getByRole('button', { name: 'Open navigation' });
        const box = await appearance(menu); assert(box.x >= 0, 'menu button clips the viewport');
        await page.keyboard.press('Tab'); await menu.focus(); await page.keyboard.press('Enter');
        const drawer = page.getByLabel('Mobile navigation', { exact: true });
        await drawer.waitFor({ state: 'visible' }); const drawerStyle = await appearance(drawer);
        assert.equal(drawerStyle.radius, '0px 20px 20px 0px');
        await screenshot(page, `mobile-drawer-${mode}.png`);
        await page.waitForFunction(() => document.querySelector('#mobile-navigation').contains(document.activeElement));
        await page.keyboard.press('Escape'); await drawer.waitFor({ state: 'hidden' });
        assert(await menu.evaluate((node) => document.activeElement === node), 'Escape lost menu focus');
        const focus = await appearance(menu); assert.notEqual(focus.background, 'rgba(0, 0, 0, 0.12)');
        assert(focus.focusVisible, 'restored menu focus is not visible'); assert.equal(focus.outlineWidth, '2px');
        assert.equal(await menu.locator('.MuiTouchRipple-childPulsate').count(), 0, 'default keyboard ripple obscures the authored focus fill');
        await screenshot(page, `mobile-focus-${mode}.png`);
        return { box, drawer: drawerStyle, focus };
      });
      for (const width of [1440, 820, 390]) {
        await record(`${mode}: analytics typography and tracks at ${width}px`, async () => {
          await page.setViewportSize({ width, height: 900 }); await open('analytics', 'model');
          const numeral = await appearance(page.locator('.MuiTypography-insight'));
          near(numeral.fontSize, 46, 'latest tone size'); near(parseFloat(numeral.spacing), -1.38, 'latest tone tracking');
          const units = await page.locator('[data-metric-unit]').evaluateAll((nodes) => nodes.map((n) => ({ text: n.textContent, size: parseFloat(getComputedStyle(n).fontSize) })));
          assert(units.some((unit) => unit.text === 'min')); assert(units.some((unit) => unit.text === '%'));
          units.forEach((unit) => near(unit.size, 20, 'unit size'));
          const coverage = await appearance(page.locator('[data-visual="reply-coverage-track"]'));
          const fill = await appearance(page.locator('[data-visual="reply-coverage-fill"]'));
          near(coverage.height, 8, 'coverage height'); near(fill.width / coverage.width, 0.75, 'coverage ratio', 0.005);
          const tracks = [];
          for (const track of await page.locator('[data-visual="topic-track"]:visible').all()) tracks.push(await appearance(track));
          assert.equal(tracks.length, 8);
          for (const track of tracks) { near(track.x, tracks[0].x, 'topic track start'); near(track.x + track.width, tracks[0].x + tracks[0].width, 'topic track end'); near(track.height, 7, 'topic track height'); }
          const toggle = await appearance(page.getByRole('button', { name: 'Chart', exact: true })); near(toggle.fontSize, 12, 'toggle size');
          const baseline = page.locator('[data-visual="tone-baseline"]'); assert.equal(await baseline.getAttribute('stroke-dasharray'), '4 4');
          assert.equal(await baseline.getAttribute('stroke-width'), '1');
          const endpoint = page.locator('[data-endpoint="true"]'); assert.equal(await endpoint.getAttribute('data-hit-target'), '24');
          assert.equal(await endpoint.locator('.chart-marker-symbol').textContent(), '+');
          await endpoint.focus(); await page.getByRole('tooltip').waitFor({ state: 'visible' }); assert(await page.getByRole('tooltip').isVisible(), 'endpoint has no keyboard tooltip');
          await page.keyboard.press('Escape');
          await page.getByRole('button', { name: 'Table', exact: true }).click();
          assert(await page.getByRole('table', { name: 'Message tone over time data' }).isVisible());
          return { numeral, units, coverage, fill, tracks, toggle };
        });
      }
      await record(`${mode}: recent rows, status and passkey`, async () => {
        await page.setViewportSize({ width: 390, height: 844 }); await open('home');
        const avatar = await appearance(page.locator('.MuiAvatar-root').first()); near(avatar.width, 34, 'avatar width');
        assert.equal(avatar.radius, '11px'); near(avatar.fontSize, 13, 'avatar label');
        const timestamp = await appearance(page.locator('time').first()); assert(timestamp.font.includes('Space Grotesk')); near(timestamp.fontSize, 12, 'timestamp size');
        const status = await appearance(page.getByRole('button', { name: /^Status:/ }));
        near(status.width, 280, 'status width'); near(status.height, 24, 'status height'); near(status.fontSize, 14, 'status size');
        const current = page.getByRole('button', { name: 'Status: Up to date. Show details' });
        assert.equal((await appearance(current.locator('[data-freshness-glyph="dot"]'))).animation, 'none');
        const passkeyLayouts = await measureTrustPasskeys(page, open, mode, screenshot);
        const dashboardLayouts = await measureDashboardOnboarding(page, open);
        const offerPrices = [];
        const previousViewport = page.viewportSize();
        for (const [width, height, scale] of [[1440, 900, 1], [390, 844, 1], [320, 900, 2]]) {
          await page.setViewportSize({ width, height });
          await open('settings', 'fresh');
          if (scale === 2) await page.evaluate(() => { document.documentElement.style.fontSize = '200%'; });
          await openActivationReview(page);
          const dialog = page.getByRole('dialog', { name: 'Activate Full analytics' });
          offerPrices.push({ width, height, scale, ...await measureOfferPrice(dialog, mode) });
        }
        await page.setViewportSize(previousViewport);
        return { avatar, timestamp, status, passkeyLayouts, dashboardLayouts, offerPrices };
      });
      await record(`${mode}: bounded motion and reduced-motion suppression`, async () => {
        await page.emulateMedia({ reducedMotion: 'no-preference' }); await open('analytics', 'model');
        const selectors = ['[data-surface-emphasis="dominant"]', '[data-visual="reply-coverage-fill"]']; const animations = [];
        for (const selector of selectors) { const style = await appearance(page.locator(selector).first()); animations.push(style);
          assert.notEqual(style.animation, 'none'); assert.equal(style.iterations, '1');
          assert(parseFloat(style.duration) + parseFloat(style.delay) <= 0.321, 'motion exceeds spatial duration'); }
        await page.emulateMedia({ reducedMotion: 'reduce' });
        for (const selector of selectors) assert.equal((await appearance(page.locator(selector).first())).animation, 'none');
        const findings = [];
        await prepareFindings(page, true);
        for (const [width, height] of [[1440, 900], [390, 844], [320, 900]]) {
          const viewport = { width, height };
          await page.setViewportSize(viewport);
          findings.push(await measureFindingsStates(page, base, mode, viewport));
        }
        return { animations, findings };
      });
    } finally { await context.close(); }
  }
  const report = { revision: process.env.VISUAL_CAPTURE_REVISION ?? null, checks, failures };
  await writeFile(join(directory, 'acceptance.json'), JSON.stringify(report, null, 2) + '\n');
  return report;
}
