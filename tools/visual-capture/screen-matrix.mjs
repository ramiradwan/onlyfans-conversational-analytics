import assert from 'node:assert/strict';
import { openActivationReview, publishActivation } from './desktop-decision-fixtures.mjs';
import { assertFanCard, FAN_CARD_SCREENS, prepareFanCard, showFanCard } from './fan-card-fixtures.mjs';

export const FIXED_NOW = '2026-06-30T12:05:00.000Z';
export const MODES = ['light', 'dark'];
export const VIEWPORTS = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'narrow', width: 390, height: 844 },
  { name: 'tablet', width: 820, height: 900, targetedOnly: true },
  { name: 'narrow-2x', width: 320, height: 900, targetedOnly: true },
];

const heading = (name) => (page) => page.getByRole('heading', { level: 1, name });
const text = (value) => (page) => page.getByText(value, { exact: true }).first();
const status = (label) => (page) => page.getByRole('button', { name: `Status: ${label}` });
const openPairingComparison = async page => {
  await page.getByRole('button', { name: 'Connection options', exact: true }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Compare connection codes', exact: true }).click();
};

const findingHeadline = 'What your fans talk about';
const longFinding = 'Custom content requests, pricing details, and delivery expectations for scheduled sessions';
const findingsDialog = page => page.getByRole('dialog', { name: 'All topics', exact: true });
const findingsTrigger = page => page.getByRole('button', { name: 'See all topics', exact: true });

export async function prepareFindings(page, doubleNarrow = true) {
  if (!doubleNarrow) return;
  await page.addInitScript(() => {
    if (innerWidth === 320) {
      const root = new MutationObserver(() => {
        if (!document.documentElement) return;
        document.documentElement.style.fontSize = '200%';
        root.disconnect();
      });
      root.observe(document, { childList: true, subtree: true });
    }
  });
}

async function assertFindingTitle(locator, viewport) {
  const layout = await locator.evaluate(node => {
    const css = getComputedStyle(node);
    const range = document.createRange();
    range.selectNodeContents(node);
    return { lines: new Set([...range.getClientRects()].map(rect => rect.top)).size,
      width: node.clientWidth, font: css.fontFamily, fontSize: parseFloat(css.fontSize), clamp: css.webkitLineClamp };
  });
  if (!layout.font.includes('Inter Variable') || layout.clamp !== 'none') throw new Error('Finding title lost its wrapping or font');
  if (viewport.width === 1440 && layout.lines > 2) throw new Error('Headline must fit the title column in two lines');
  if (viewport.width === 320 && (layout.lines < 2 || layout.fontSize < 48)) throw new Error('Finding title did not wrap at 2×');
}

export async function measureFindingCopy(page, viewport, state = 'first') {
  const card = page.getByRole('region', { name: state === 'first' ? 'Your first insights are ready' : 'Insights', exact: true });
  const measure = async locator => {
    assert.equal(await locator.count(), 1, 'Expected one findings text element');
    assert(await locator.isVisible(), 'Findings text must be visible');
    return locator.evaluate(node => {
      const css = getComputedStyle(node);
      const range = document.createRange();
      range.selectNodeContents(node);
      const rects = [...range.getClientRects()];
      const bounds = node.getBoundingClientRect();
      const card = node.closest('[data-visual="findings-summary"]').getBoundingClientRect();
      const fits = rects.length > 0 && rects.every(rect => rect.left >= Math.max(0, bounds.left, card.left) - 0.5
        && rect.right <= Math.min(innerWidth, bounds.right, card.right) + 0.5
        && rect.top >= bounds.top - 0.5 && rect.bottom <= bounds.bottom + 0.5);
      return { text: node.textContent, lines: new Set(rects.map(rect => rect.top)).size,
        x: bounds.x, y: bounds.y + scrollY, width: bounds.width, height: bounds.height,
        fits, font: css.fontFamily, fontSize: parseFloat(css.fontSize), clamp: css.webkitLineClamp,
        overflow: css.overflow, ellipsis: css.textOverflow, color: css.color, lineHeight: parseFloat(css.lineHeight) };
    });
  };
  const check = (measurement, label, budget) => {
    assert(measurement.fits && measurement.font.includes('Inter Variable') && measurement.clamp === 'none'
      && measurement.overflow === 'visible' && measurement.ellipsis === 'clip', `${label} lost readable wrapping`);
    if (viewport.width === 1440) {
      assert(measurement.lines <= budget, `${label} uses ${measurement.lines} lines in ${measurement.width}px (budget ${budget})`);
    }
  };
  const heading = card.getByRole('heading', { level: 2 });
  await heading.waitFor({ state: 'visible' });
  const title = await measure(heading);
  check(title, 'Findings title', 1);
  if (state === 'pending') {
    const status = await measure(card.getByText('Your topics aren’t ready yet.', { exact: true }));
    check(status, 'Pending findings status', 1);
    assert.equal(await card.locator('[data-visual="finding-bar"], [role="progressbar"]').count(), 0);
    assert.doesNotMatch(await card.innerText(), /\d\s*%|fully read|being updated|updates by itself/i);
    return { title, status };
  }
  const finding = await measure(card.getByText(longFinding, { exact: true }));
  check(finding, 'Long finding', 5);
  const headline = card.getByRole('heading', { name: findingHeadline, exact: true });
  await assertFindingTitle(headline, viewport);
  const basis = await measure(card.locator('[data-visual="counting-line"]'));
  check(basis, 'Messages counted', 3);
  assert.match(basis.text, /^Based on 1,284 messages from fans[.] How this is counted$/);
  assert.equal(basis.color, title.color);
  if (viewport.width === 320) assert(finding.lines > 2 && finding.fontSize >= 24, 'Long finding did not wrap at 2×');
  const share = await card.getByRole('listitem').filter({ hasText: longFinding }).locator('[aria-hidden] + .MuiTypography-root').first().boundingBox();
  assert(share && (finding.x + finding.width <= share.x + 0.5 || finding.y + finding.height <= share.y + 0.5), 'Long finding overlaps its share');
  return { title, headline: await measure(headline), finding, basis };
}

export async function checkAllTopics(page) {
  const dialog = findingsDialog(page);
  const first = dialog.getByRole('radio', { name: 'Topics', exact: true });
  await first.waitFor();
  assert(await first.evaluate(el => el === document.activeElement), 'All topics must focus its first control');
  assert.match(await dialog.locator('[data-visual="counting-line"]').innerText(), /Based on 1,284 messages from fans[.]/);
  assert.equal(await dialog.locator('table').count(), 0);
  assert.deepEqual(await dialog.evaluate(el => [el, ...el.querySelectorAll('*')].filter(n => {
    const css = getComputedStyle(n);
    return css.visibility !== 'hidden' && n.clientWidth > 1 && (n.scrollWidth > n.clientWidth + 1
      || css.textOverflow === 'ellipsis' && n.scrollWidth > n.clientWidth || css.webkitLineClamp !== 'none');
  }).map(n => n.tagName)), [], 'Clipped or scrolling text');
  await page.keyboard.press('Shift+Tab');
  const close = dialog.getByRole('button', { name: 'Close', exact: true });
  assert(await close.evaluate(node => node === document.activeElement && node.matches(':focus-visible')), 'Tab must stay in the dialog');
  await page.keyboard.press('Tab');
  assert(await first.evaluate(node => node === document.activeElement && node.matches(':focus-visible')));
}

/** Each screen names the locator that proves its state rendered before capture. */
export function createScreens({ assertMaxWidth, assertCentered, assertSummaryGeometry, assertCountedDays, assertMetricHierarchy } = {}) {
return [
  {
    workspace: 'findings', state: 'first-insights', viewports: ['desktop', 'narrow', 'narrow-2x'],
    query: { stability: 'findings', state: 'long' }, prepare: page => prepareFindings(page),
    ready: page => page.getByRole('heading', { name: findingHeadline, exact: true }),
    assert: async (page, viewport) => {
      await measureFindingCopy(page, viewport);
      const bar = await page.locator('[data-visual="finding-bar"]').first().evaluate(node => ({
        animation: getComputedStyle(node).animationName,
        fill: node.getBoundingClientRect().width / node.parentElement.getBoundingClientRect().width,
      }));
      if (bar.animation !== 'none' || Math.abs(bar.fill - 310 / 1284) > 0.005) throw new Error('Finding bar missed its reduced-motion end state');
    },
  },
  ...Object.entries({ normal: 'Fans talk most about Custom requests', reading: 'So far, fans talk most about Custom requests',
    partly: 'Fans talk most about Custom requests', empty: 'No topics found in these messages', failed: 'Insights aren’t available right now. The app keeps trying.' })
    .map(([state, name]) => ({ workspace: 'findings', state, query: { stability: 'findings' },
      viewports: ['desktop', 'narrow', 'narrow-2x'], prepare: page => prepareFindings(page),
      ready: page => state === 'failed' ? page.getByText(name, { exact: true }) : page.getByRole('heading', { name, exact: true }),
      assert: async page => {
        if (state !== 'failed') {
          const line = await page.locator('[data-visual="counting-line"]').innerText();
          const totals = { normal: '1,284', empty: '38', reading: '412 of 1,284', partly: '1,180 of 1,284' };
          assert(line.includes('Based on ' + totals[state] + ' messages from fans.'));
        }
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      },
    })),
  {
    workspace: 'findings', state: 'all-topics', viewports: ['desktop', 'narrow', 'narrow-2x'],
    query: { stability: 'findings' }, prepare: page => prepareFindings(page),
    act: async page => {
      await findingsTrigger(page).press('Enter');
      const close = findingsDialog(page).getByRole('button', { name: 'Close', exact: true });
      await close.waitFor({ state: 'visible' });
      await page.keyboard.press('Escape');
      await findingsDialog(page).waitFor({ state: 'hidden' });
      if (!await findingsTrigger(page).evaluate(node => node === document.activeElement && node.matches(':focus-visible'))) {
        throw new Error('All topics did not return keyboard focus');
      }
      await page.keyboard.press('Enter');
    },
    ready: findingsDialog,
    assert: checkAllTopics,
  },
  ...['current', 'pending', 'unavailable', 'degraded'].map((state) => ({ workspace: 'graph', state,
    ready: heading('Graph explorer'), act: (page) => page.evaluate((status) => window.__workspaceFixture.projection(status), state) })),
  { workspace: 'home', state: 'loading', ready: (page) => page.getByRole('region', { name: 'Overview', busy: true }) },
  {
    workspace: 'home',
    state: 'fresh',
    ready: (page) => page.getByRole('link', { name: 'Continue in browser' }),
    assert: async (page, viewport) => {
      if (viewport.name !== 'desktop') return;
      const prompt = page.locator('[data-visual="setup-prompt"]');
      await assertMaxWidth(prompt, 560);
      const [card, title] = await Promise.all([prompt.boundingBox(), heading('Dashboard')(page).boundingBox()]);
      if (!card || !title || card.x !== title.x) throw new Error('Setup prompt and dashboard title must share a left edge');
    },
  },
  { workspace: 'home', state: 'syncing', ready: (page) => page.getByRole('progressbar', { name: /History \d+% synced/ }) },
  { workspace: 'home', state: 'populated', ready: (page) => page.getByRole('region', { name: 'Overview' }) },
  {
    workspace: 'dashboard-continuation',
    state: 'waiting-for-messages',
    act: (page) => page.getByRole('button', { name: 'Not now', exact: true }).click(),
    ready: (page) => page.getByRole('heading', { name: 'Waiting for messages', exact: true }),
    assert: async (page) => {
      if (await page.getByRole('heading', { name: 'Add older conversations', exact: true }).count()) {
        throw new Error('Dismissed message history prompt remained visible');
      }
    },
  },
  {
    workspace: 'dashboard-continuation',
    state: 'allow-message-collection',
    ready: (page) => page.getByRole('heading', { name: 'Allow OnlyFans activity collection', exact: true }),
    assert: async (page) => {
      await page.getByRole('button', { name: 'Review in browser', exact: true }).waitFor({ state: 'visible' });
    },
  },
  {
    workspace: 'dashboard-continuation',
    state: 'allow-onlyfans-access',
    ready: (page) => page.getByRole('heading', { name: 'Allow site access', exact: true }),
    assert: async (page) => {
      await page.getByRole('button', { name: 'Review in browser', exact: true }).waitFor({ state: 'visible' });
      await page.getByRole('region', { name: 'Overview' }).waitFor({ state: 'visible' });
    },
  },
  {
    workspace: 'dashboard-continuation',
    state: 'message-collection-off',
    ready: (page) => page.getByRole('heading', { name: 'OnlyFans activity collection is off', exact: true }),
    assert: async (page) => {
      await page.getByRole('button', { name: 'Review in browser', exact: true }).waitFor({ state: 'visible' });
    },
  },
  {
    workspace: 'dashboard-continuation',
    state: 'message-collection-paused',
    ready: (page) => page.getByRole('heading', { name: 'Paused by you', exact: true }),
    assert: async (page) => {
      await page.getByRole('button', { name: 'Review in browser', exact: true }).waitFor({ state: 'visible' });
    },
  },
  {
    workspace: 'dashboard-continuation',
    state: 'add-older-conversations',
    ready: (page) => page.getByRole('heading', { name: 'Add older conversations', exact: true }),
    assert: async (page) => {
      await page.getByRole('button', { name: 'Review message history', exact: true }).waitFor({ state: 'visible' });
    },
  },
  {
    workspace: 'dashboard-continuation',
    state: 'add-older-conversations',
    variant: 'review-dialog',
    act: (page) => page.getByRole('button', { name: 'Review message history', exact: true }).click(),
    ready: (page) => page.getByRole('dialog', { name: 'Add older conversations' }).getByRole('button', { name: 'Allow message history', exact: true }),
  },
  {
    workspace: 'dashboard-continuation',
    state: 'activating-full-analytics',
    ready: text('Checking your activation…'),
  },
  {
    workspace: 'dashboard-continuation',
    state: 'full-analytics-unavailable',
    ready: text("New messages aren’t being analyzed"),
  },
  {
    workspace: 'dashboard-continuation',
    state: 'activation-unavailable',
    ready: (page) => page.getByRole('heading', { name: 'Full analytics isn’t on', exact: true }),
    assert: (page) => text('Activation couldn’t finish.')(page).waitFor({ state: 'visible' }),
  },
  {
    workspace: 'analytics',
    state: 'loading',
    ready: status('Getting your analytics ready…'),
    assert: assertSummaryGeometry,
  },
  {
    workspace: 'analytics',
    state: 'counting',
    ready: status('Getting your analytics ready…'),
    assert: async (page, viewport) => {
      await assertSummaryGeometry(page, viewport);
      await assertCountedDays(page);
    },
  },
  {
    workspace: 'analytics',
    state: 'disk-full',
    ready: status('Disk full · free some space'),
    assert: async (page, viewport) => {
      await assertSummaryGeometry(page, viewport);
      await assertCountedDays(page);
    },
  },
  { workspace: 'analytics', state: 'building', ready: status('Updating your analytics…') },
  { workspace: 'analytics', state: 'unavailable', ready: text('No messages to show yet') },
  {
    workspace: 'analytics',
    state: 'model',
    ready: (page) => page.getByRole('region', { name: 'Your replies' }),
    assert: async (page, viewport) => {
      await assertSummaryGeometry(page, viewport);
      await assertMetricHierarchy(page);
      if (viewport.name === 'desktop') {
        const replies = page.getByRole('region', { name: 'Your replies' });
        const box = await replies.boundingBox();
        if (!box || box.width < 280) throw new Error('Your replies panel became too narrow');
      }
    },
  },
  {
    workspace: 'analytics',
    state: 'error',
    ready: (page) => page.getByRole('main').getByRole('alert').getByRole('heading', { name: 'Analytics couldn’t load' }),
    assert: async (page, viewport) => {
      const state = page.locator('[data-visual="state-card"]');
      // The app repeats this read by itself, so there is nothing to press.
      assert.equal(await state.textContent(), 'Analytics couldn’t loadThe app keeps trying.');
      await assertMaxWidth(state, 640);
      if (viewport.name === 'desktop') await assertCentered(state, page.getByRole('main'));
    },
  },
  ...['loading', 'fresh', 'syncing', 'populated'].map((state) => ({ workspace: 'inbox', state, ready: heading('Inbox') })),
  {
    workspace: 'inbox', state: 'waiting-for-messages', viewports: ['desktop', 'narrow'],
    ready: text('Conversations will appear when the app receives messages.'),
  },
  ...Object.entries(FAN_CARD_SCREENS).map(([name, ready]) => ({
    workspace: 'inbox', state: 'populated', variant: `fan-${name}`, query: { workspace: 'inbox', stability: 'subjects' },
    prepare: page => prepareFanCard(page, name), act: page => showFanCard(page, name), ready, assert: page => assertFanCard(page, name),
  })),
  ...['loading', 'fresh', 'syncing', 'populated'].map((state) => ({
    workspace: 'settings',
    state,
    ready: (page) => state === 'loading' ? page.getByText('Loading…', { exact: true }).first() : page.getByRole('heading', { name: 'Stored messages' }),
    assert: async (page, viewport) => {
      if (viewport.name !== 'desktop') return;
      // The settings keep a readable width. The section index sits beside them on desktop.
      const frame = page.locator('[data-visual="settings-frame"]');
      await assertMaxWidth(page.locator('[data-visual="settings-content"]'), 880);
      await assertCentered(frame, page.getByRole('main'));
    },
  })),
  { workspace: 'passkey', state: 'resting', ready: heading('Confirm it’s you') },
  {
    workspace: 'passkey', state: 'cancelled',
    act: (page) => page.getByRole('button', { name: 'Sign in with passkey' }).click(),
    ready: (page) => page.getByRole('alert').filter({ hasText: 'Sign-in didn’t finish.' }),
  },
  {
    workspace: 'analytics', state: 'model', variant: 'date-popover', viewports: ['desktop', 'narrow'],
    act: (page) => page.getByRole('button', { name: 'Change dates' }).click(),
    ready: (page) => page.getByRole('dialog', { name: 'Show messages from' }).getByLabel('Start date'),
  },
  {
    workspace: 'analytics', state: 'model', variant: 'tone-table', viewports: ['narrow'], modes: ['light'],
    act: (page) => page.getByRole('button', { name: 'Table', exact: true }).click(),
    ready: (page) => page.getByRole('table', { name: 'Message tone over time data' }),
  },
  {
    workspace: 'inbox', state: 'populated', variant: 'selected-conversation', viewports: ['narrow'],
    act: (page) => page.getByRole('list', { name: 'Conversation list' }).getByRole('button').first().click(),
    ready: (page) => page.getByRole('button', { name: 'Back to conversations' }),
  },
  {
    workspace: 'inbox', state: 'populated', variant: 'tablet-list', viewports: ['tablet'], modes: ['light'],
    ready: (page) => page.getByRole('list', { name: 'Conversation list' }),
  },
  {
    workspace: 'inbox', state: 'populated', variant: 'tablet-selected-conversation', viewports: ['tablet'], modes: ['light'],
    act: (page) => page.getByRole('list', { name: 'Conversation list' }).getByRole('button').first().click(),
    ready: (page) => page.getByRole('button', { name: 'Back to conversations' }),
  },
  {
    workspace: 'home', state: 'populated', variant: 'mobile-navigation-open', viewports: ['narrow'], modes: ['light'],
    act: (page) => page.getByRole('button', { name: 'Open navigation' }).click(),
    ready: (page) => page.locator('#mobile-navigation'),
  },
  {
    workspace: 'home', state: 'populated', variant: 'status-open', viewports: ['narrow'], modes: ['light'],
    act: (page) => page.getByRole('button', { name: /Status: .*Show details/ }).click(),
    ready: (page) => page.getByRole('dialog', { name: 'Status details' }),
  },
  {
    workspace: 'settings', state: 'fresh', variant: 'activation-review', viewports: ['narrow'], modes: ['light', 'dark'],
    act: page => openActivationReview(page),
    ready: page => page.getByRole('button', { name: 'Activate for free' }),
  },
  {
    workspace: 'settings', state: 'fresh', variant: 'activation-waiting', viewports: ['narrow'], modes: ['light', 'dark'],
    act: async (page) => {
      await publishActivation(page, 'waiting');
      await page.evaluate(() => window.dispatchEvent(new Event('pageshow')));
    },
    ready: page => page.getByText('Finish signing in in your browser.', { exact: true }),
    assert: async (page) => {
      if (await page.getByRole('button', { name: 'Activate for free' }).count()) throw new Error('Authentication must precede consent');
      if ((await page.evaluate(() => window.__workspaceFixture.desktopActions())).length) throw new Error('Returning from Chrome must not submit a decision');
    },
  },
  {
    workspace: 'settings', state: 'fresh', variant: 'activation-error', viewports: ['narrow'], modes: ['light'],
    act: async (page) => {
      await openActivationReview(page);
      await page.evaluate(() => window.__workspaceFixture.desktopActionError('reply_lost'));
      await page.getByRole('button', { name: 'Activate for free' }).click();
    },
    ready: page => page.getByRole('alert').filter({ hasText: 'Activation could not be confirmed.' }),
  },
  {
    workspace: 'settings', state: 'fresh', variant: 'activation-provider-selection', viewports: ['narrow'], modes: ['light', 'dark'],
    act: page => publishActivation(page, 'selection'),
    ready: page => page.getByRole('group', { name: 'Sign-in options' }),
  },
  {
    workspace: 'settings', state: 'fresh', variant: 'pairing-comparison', viewports: ['narrow'], modes: ['light'],
    act: openPairingComparison,
    ready: (page) => page.getByRole('heading', { name: 'Confirm the connection', exact: true }),
  },
  {
    workspace: 'settings', state: 'fresh', variant: 'history-consent', viewports: ['narrow'], modes: ['light'],
    act: async (page) => {
      await openPairingComparison(page);
      await page.getByRole('heading', { name: 'Confirm the connection', exact: true }).waitFor({ state: 'visible' });
      await page.getByRole('checkbox', { name: 'The codes match' }).check();
      await page.getByRole('button', { name: 'Confirm connection' }).click();
      // Settings asks for consent in a dialog opened from the history switch.
      await page.locator('#message-history').getByRole('switch', { name: 'Add older messages', exact: true }).click();
    },
    ready: (page) => page.getByRole('dialog').getByRole('checkbox', { name: /I allow read-only syncing/ }),
  },
  {
    workspace: 'settings', state: 'fresh', variant: 'archive-dialog', viewports: ['narrow'], modes: ['light'],
    act: (page) => page.getByRole('switch', { name: 'Archive', exact: true }).click(),
    ready: (page) => page.getByRole('dialog', { name: 'Turn on archive' }).getByRole('spinbutton', { name: 'Days to keep' }),
  },
  {
    workspace: 'settings', state: 'populated', variant: 'delete-confirmation', viewports: ['narrow'], modes: ['light'],
    act: (page) => page.getByRole('button', { name: 'Delete all messages' }).click(),
    ready: (page) => page.getByRole('dialog').filter({ hasText: 'Delete all messages?' }),
  },
  {
    // Pushed browser state and its controls stack under their text at narrow widths.
    workspace: 'settings', state: 'populated', variant: 'browser-controls', viewports: ['narrow'], modes: ['light', 'dark'],
    ready: text('Message collection is on.'),
  },
  {
    workspace: 'settings', state: 'populated', variant: 'linked-reconnecting', viewports: ['narrow'], modes: ['light'],
    act: (page) => page.evaluate(async () => {
      const { bridgeTransportStore } = await import('/src/store/transportStore.ts');
      const fixture = window.__workspaceFixture;
      // Only a session with a binding outlives its connection.
      bridgeTransportStore.acceptSession({ ...fixture.state().session, binding: 'fixture' });
      fixture.snapshot('populated');
      fixture.agent(fixture.agentSample());
      bridgeTransportStore.markDisconnected();
    }),
    // The link and its last status stay, and only the header says what is wrong.
    ready: (page) => page.getByRole('button', { name: /^Status: Reconnecting/ }),
    assert: async (page) => {
      const section = page.locator('[data-journey-state="desktop.extension_pairing"]');
      await section.getByRole('button', { name: 'Browser extension options', exact: true }).waitFor();
      if (!await section.locator('[data-settings-status]').count()) throw new Error('A lost connection took the status of the extension away');
    },
  },
];
}
