import assert from 'node:assert/strict';
import { mkdir, readFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { extname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import { chromium } from 'playwright';
import { onboardingStaticAssets, onboardingStaticFixtures } from './onboarding-static-fixtures.mjs';

const supportChannels = [
  ['whatsapp', 'WhatsApp', 'https://msg.example.com/setup'],
  ['telegram', 'Telegram', 'https://chat.example.com/setup-help-with-a-long-address/a&b'],
  ['tiktok', 'TikTok', 'https://video.example.com/setup'],
];
const supportProjection = Object.fromEntries(supportChannels.map(([key, , address]) => [key, address]));

const entries = ['2027-01-02T07:41:03Z 1.0.13.0 app child_stopped exit_1 - x1 77aa0102',
  '2027-01-02T08:01:22Z 1.0.13.0 inbox inbox_damaged ProjectionDamaged app.transport.manager:1158 x2 4f2a9c01'];
const failed = (page, code, more = {}) => ({ version: '1.0.13.0', entries,
  failure: { page, code, time: '2027-01-02T08:01:22Z', ref: '4f2a9c01', newest: 'unknown', ...more } });
// Each page of a failure, and the words that stand on it. `help` is on the page where nothing else is left to do.
const failurePages = [
  { name: 'start', details: failed('start', 'listener_unavailable'), help: true, title: 'Conversation Analytics can’t start' },
  { name: 'stops', details: failed('stops', 'child_stopped'), help: true, title: 'Conversation Analytics keeps stopping' },
  { name: 'program', details: failed('program', 'port_taken', { program: 'Sample Development Server for Windows' }),
    title: 'Close Sample Development Server for Windows to open Conversation Analytics', line: 'They can’t run at the same time.' },
  { name: 'account', details: failed('account', 'port_taken_other_account'),
    title: 'The app is already open in another Windows account', line: 'Restart this PC to close it there.' },
  { name: 'newer', details: failed('newer', 'saved_data_newer', { newest: 'address' }), title: 'Your saved data needs a newer version of the app',
    line: 'Download it, then open the file.', button: 'Get the newest version', action: 'newest_version' },
  { name: 'newer-store', details: failed('newer', 'saved_data_newer', { newest: 'store' }), title: 'Your saved data needs a newer version of the app',
    line: 'Look for an update in the Microsoft Store.' },
  { name: 'newer-unknown', details: failed('newer', 'saved_data_newer'), title: 'Your saved data needs a newer version of the app' },
  { name: 'saved', details: failed('saved', 'messages_unreadable'), help: true, title: 'Your saved data can’t be opened' },
  { name: 'room', details: failed('room', 'upgrade_space_insufficient', { size: '3 GB', drive: 'D' }),
    title: 'Free up 3 GB on drive D to open Conversation Analytics', button: 'Open Windows settings', action: 'storage_settings' },
];

async function supportGeometry(page, title, body, status) {
  return page.evaluate(({ title, body, status }) => {
    const measure = selector => {
      const node = selector && document.querySelector(selector);
      if (!node || !node.textContent.trim()) return null;
      const range = document.createRange();
      range.selectNodeContents(node);
      return { rect: node.getBoundingClientRect().toJSON(),
        lines: new Set([...range.getClientRects()].map(rect => rect.top)).size };
    };
    return { title: measure(title), body: measure(body), status: measure(status),
      header: document.querySelector('header').getBoundingClientRect().toJSON(),
      overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth,
        document.body.scrollWidth - document.documentElement.clientWidth) };
  }, { title, body, status });
}

test('failure pages and terminal support fit the title column with native Close', async () => {
  const desktop = new URL('../../desktop/', import.meta.url);
  const source = await readFile(new URL('startup-help.js', desktop), 'utf8');
  const windowFrame = await readFile(new URL('window-frame.js', desktop), 'utf8');
  const shell = Object.fromEntries(await Promise.all([
    'index.html', 'unavailable.html', 'failure.js', 'shell.css', 'start-line.js',
    'onboarding-theme.css', 'inter-latin-opsz-normal.woff2',
  ].map(async name => ['/' + name, {
    body: await readFile(new URL('shell/' + name, desktop)),
    contentType: { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.woff2': 'font/woff2' }[extname(name)],
  }])));
  const staticAssets = await onboardingStaticAssets();
  const fixtures = await onboardingStaticFixtures();
  const screenshotDirectory = process.env.OFCA_TERMINAL_HELP_SCREENSHOTS;
  if (screenshotDirectory) await mkdir(screenshotDirectory, { recursive: true });
  const browser = await chromium.launch();
  const routes = [
    ...failurePages.map(page => ({ ...page, name: `native-${page.name}`, path: '/unavailable.html',
      origin: 'http://tauri.localhost', shell: true, everySize: ['start', 'program', 'room'].includes(page.name) })),
    { ...fixtures.find(f => f.surface === 'desktop-onboarding'), path: '/onboarding/index.html',
      name: 'desktop-unavailable', origin: 'http://setup-fixture.test', state: { snapshot: null, connected: false, error: 'invalid_snapshot' } },
    ...['invariant_failed', 'authorization_refused'].map(recovery => ({
      ...fixtures.find(f => f.surface === 'browser-task'), name: `chrome-${recovery}`, path: '/browser-tasks/index.html',
      origin: 'http://setup-fixture.test', state: { state: 'service_unavailable', recovery, payload: null },
    })),
  ];
  try {
    for (const colorScheme of ['light', 'dark']) {
      for (const [width, scale] of [[1440, 1], [1440, 2], [640, 1], [390, 1], [390, 2], [320, 1], [320, 2]]) {
        const context = await browser.newContext({ colorScheme, viewport: { width, height: width === 640 ? 480 : 810 } });
        try {
          for (const route of routes) {
            if (!route.shell && (width === 640 || (width === 1440 && scale === 2))) continue;
            // The other pages have the same parts as these. They are measured in the smallest window and the narrowest one.
            if (route.shell && !route.everySize && width !== 640 && !(width === 320 && scale === 2)) continue;
            const browserTask = route.surface === 'browser-task';
            const anchors = [];
            for (const configured of [false, true]) {
              const showHelp = configured && !browserTask && (!route.shell || Boolean(route.help));
              const helpInBar = configured && route.shell && !route.help;
              // The window is at least 640 px wide. The bar with help has no room at 320 px with text twice as large.
              if (helpInBar && width === 320 && scale === 2) continue;
              const page = await context.newPage();
              const otherRequests = [];
              await page.addInitScript(({ size, state, native, details }) => {
                if (native) {
                  window.nativeCalls = [];
                  window.nativeShifts = [];
                  window.__TAURI__ = { core: { invoke: async (command, args) => {
                    window.nativeCalls.push([command, args.action]);
                    return args.action === 'details' ? details : false;
                  } } };
                  new PerformanceObserver(list => {
                    window.nativeShifts.push(...list.getEntries().filter(entry => !entry.hadRecentInput && entry.value > 0));
                  }).observe({ type: 'layout-shift', buffered: true });
                  function sampleFrame() {
                    const header = document.querySelector('.setup-header');
                    if (!header || getComputedStyle(header).display !== 'flex') {
                      requestAnimationFrame(sampleFrame);
                      return;
                    }
                    const root = header.querySelector('desktop-window-controls')?.shadowRoot;
                    window.firstNativeFrame = [...(root?.querySelectorAll('button') ?? [])]
                      .map(button => button.getAttribute('aria-label'));
                  }
                  requestAnimationFrame(sampleFrame);
                }
                window.__staticSurfaceFixture = state;
                document.addEventListener('DOMContentLoaded', () => { document.documentElement.style.fontSize = size + 'px'; });
              }, { size: scale * 16, state: route.state ?? null, native: route.shell ?? false, details: route.details ?? null });
              if (route.shell) {
                await page.addInitScript({ content: windowFrame });
                // Without a channel the host adds no script.
                if (configured) await page.addInitScript({ content: `(${source})(${JSON.stringify(supportProjection)});` });
              }
              await page.route('**/*', request => {
                const url = new URL(request.request().url());
                const path = url.pathname;
                if (url.origin === route.origin) {
                  if (route.shell && shell[path]) return request.fulfill(shell[path]);
                  if (!route.shell && path === route.path) {
                    let body = route.html;
                    if (configured) {
                      const template = '<template id="support-channels">';
                      const entries = supportChannels.map(([key, , address]) =>
                        '<span data-channel="' + key + '">' + address.replaceAll('&', '&amp;') + '</span>').join('');
                      body = body.includes(template) ? body.replace(template, template + entries)
                        : body.replace('</body>', template + entries + '</template></body>');
                    }
                    return request.fulfill({ contentType: 'text/html', body });
                  }
                  if (path === `/${route.surface}.js`) return request.fulfill({ contentType: 'text/javascript', body: route.script });
                  if (staticAssets[path]) return request.fulfill(staticAssets[path]);
                }
                otherRequests.push(url.origin);
                return request.abort();
              });
              await page.goto(route.origin + route.path);
              await page.evaluate(async () => {
                await document.fonts.ready;
                const arriving = document.getAnimations().filter(animation => Number.isFinite(animation.effect.getComputedTiming().endTime));
                await Promise.all(arriving.map(animation => animation.finished));
              });
              if (route.shell) await page.locator('.startup-card').waitFor();
              const help = page.locator('[data-support-help]').filter({ visible: true });
              assert.equal(await help.count(), Number(showHelp), route.name);
              if (showHelp) {
                assert.equal(await help.locator('h2').textContent(), 'Get help');
                assert.deepEqual(await help.getByRole('listitem').allTextContents(),
                  supportChannels.map(([, label, address]) => route.shell ? label : label + ' ' + address));
                assert.equal(await help.locator('a, button, input').count(), route.shell ? 3 : 0);
                if (route.shell) assert.equal(await help.locator('p').textContent(), 'Copy the details into your message.');
                assert.deepEqual(await help.evaluate(element => {
                  const title = document.querySelector('h1').getBoundingClientRect();
                  const heading = element.querySelector('h2');
                  const rows = [...element.querySelectorAll('li')].map(node => node.getBoundingClientRect());
                  const first = rows.filter((row, index) => row.top !== rows[index - 1]?.top);
                  return {
                    rows: first.length,
                    weight: getComputedStyle(heading).fontWeight,
                    markers: getComputedStyle(element.querySelector('ul')).listStyleType,
                    offsets: [heading.getBoundingClientRect(), ...first].map(rect => rect.left - title.left).filter(Boolean),
                    selection: [...element.querySelectorAll('li span')].map(node => getComputedStyle(node).userSelect),
                  };
                }), { weight: '600', markers: 'none', offsets: [], selection: route.shell ? [] : ['text', 'text', 'text'],
                  // The links stand in one row in every window that the app can have.
                  rows: !route.shell ? 3 : width >= 640 ? 1 : width === 390 ? scale : scale + 1 }, `${route.name} ${width} ${scale}`);
              }
              const position = await supportGeometry(page, 'h1', route.shell ? '#failure-line' : '#task-description',
                route.surface === 'browser-task' ? '#task-message' : '#task-status');
              if (browserTask) {
                const actionSlot = page.locator('.task-actions-slot > [data-region-content]');
                assert.equal((await actionSlot.boundingBox()).height, 0);
                assert.equal(await actionSlot.locator('a:visible, button:visible').count(), 0);
                assert.equal(await page.locator('#desktop-return').getAttribute('href'), null);
                assert.equal(await page.locator('h1').textContent(), 'Continue in the desktop app');
                assert.equal(await page.locator('#task-message').textContent(), route.state.recovery === 'invariant_failed'
                  ? 'This step couldn’t finish.' : 'This page can’t continue setup.');
                assert.equal(page.url(), route.origin + route.path);
                assert.equal(context.pages().length, 1);
              }
              assert.equal(position.overflow, 0, route.path);
              if (width === 1440 && scale === 1) {
                assert.equal(position.title.lines, route.name === 'native-program' ? 2 : 1, route.name);
                assert.ok((position.body?.lines ?? 0) <= 2, route.path);
                assert.ok((position.status?.lines ?? 0) <= 1, route.path);
              }
              if (route.shell) {
                assert.equal(await page.locator('h1').textContent(), route.title);
                assert.equal(await page.locator('#failure-line').textContent(), route.line ?? '');
                assert.deepEqual(await page.locator('main button:visible').allTextContents(),
                  [route.button, ...(showHelp ? supportChannels.map(([, label]) => label) : []), 'Show detailsHide details', 'CopyCopied'].filter(Boolean));
                // Help stands once: on the page or in the bar of the window.
                assert.equal(await page.getByRole('button', { name: 'Get help', exact: true }).count(), Number(helpInBar), route.name);
                await page.waitForFunction(() => window.firstNativeFrame !== undefined);
                assert.deepEqual(await page.evaluate(() => window.firstNativeFrame),
                  ['Minimize', 'Maximize', 'Close window'], route.path);
                const shifts = await page.evaluate(() => window.nativeShifts.map(entry => ({
                  value: entry.value,
                  sources: entry.sources.map(source => source.node?.className || source.node?.nodeName),
                })));
                assert.deepEqual(shifts, [], `${route.path} ${colorScheme} ${width} ${scale}x help=${configured}`);
                const close = page.getByRole('button', { name: 'Close window', exact: true });
                const { x, y, width: targetWidth, height: targetHeight } = await close.boundingBox();
                assert.deepEqual([targetWidth, targetHeight], [44, 40]);
                assert.equal(x + targetWidth, position.header.right - (width <= 600 ? 8 : 24));
                assert.equal(y, (position.header.height - targetHeight - 1) / 2);
                if (scale === 1 || (width <= 600 && !helpInBar)) assert.equal(position.header.height, 72);
                assert.equal(await page.evaluate(() => document.fonts.check('16px "Inter Variable"')), true);
                assert.deepEqual(await page.evaluate(() => window.nativeCalls.filter(([, action]) => action !== 'state')),
                  [['desktop_window', 'details']]);
                if (helpInBar) await page.keyboard.press('Tab');
                for (const name of ['Minimize', 'Maximize', 'Close window']) {
                  await page.keyboard.press('Tab');
                  assert.equal(await page.getByRole('button', { name, exact: true }).evaluate(button =>
                    button === button.getRootNode().activeElement && button.matches(':focus-visible')), true, name);
                }
                await page.keyboard.press('Enter');
                assert.deepEqual(await page.evaluate(() => window.nativeCalls.filter(([, action]) => action !== 'state')),
                  [['desktop_window', 'details'], ['desktop_window', 'close']]);
                assert.equal(page.url(), route.origin + route.path);
                assert.equal(context.pages().length, 1);
              }
              if (showHelp) {
                await help.scrollIntoViewIfNeeded();
                if (route.shell) {
                  assert.ok(await help.evaluate(node =>
                    node.scrollWidth === node.clientWidth && node.scrollHeight === node.clientHeight), route.path);
                  for (const row of await help.getByRole('listitem').all()) {
                    await row.scrollIntoViewIfNeeded();
                    assert.ok(await row.evaluate(node => {
                      const range = document.createRange();
                      range.selectNodeContents(node);
                      return [...range.getClientRects()].every(rect => rect.left >= 0 &&
                        rect.right <= innerWidth && rect.top >= 0 && rect.bottom <= innerHeight);
                    }), route.path);
                  }
                }
              }
              if (screenshotDirectory && configured) {
                await page.screenshot({ path: join(screenshotDirectory, `${route.name}-${colorScheme}-${width}-${scale}x.png`), fullPage: true });
              }
              if (route.shell && configured && width === 1440) {
                await page.goto(route.origin + route.path + '?unsupported=1');
                assert.equal(await help.count(), 0);
                assert.equal(await page.getByRole('button', { name: 'Close window', exact: true }).count(), 0);
                await page.goto(route.origin + '/index.html');
                assert.equal(await help.count(), 0);
              }
              assert.deepEqual(otherRequests, []);
              anchors.push(position);
              await page.close();
            }
            // Help in the bar of the window can make the header higher with large text.
            if (!route.shell || route.help) assert.deepEqual(anchors[1], anchors[0], route.name);
          }
        } finally { await context.close(); }
      }
    }
  } finally { await browser.close(); }
});

test('the details of a failure open in place, and a press passes on only a name that the host knows', async () => {
  const desktop = new URL('../../desktop/', import.meta.url);
  const config = JSON.parse(await readFile(new URL('src-tauri/tauri.conf.json', desktop), 'utf8'));
  const [source, windowFrame] = await Promise.all(['startup-help.js', 'window-frame.js'].map(name => readFile(new URL(name, desktop), 'utf8')));
  const types = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.woff2': 'font/woff2' };
  const browser = await chromium.launch();
  try {
    for (const route of failurePages) {
      const context = await browser.newContext({ viewport: { width: 640, height: 480 }, timezoneId: 'UTC' });
      const page = await context.newPage();
      const errors = [];
      page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
      page.on('pageerror', error => errors.push(String(error)));
      await page.addInitScript(details => {
        window.nativeCalls = [];
        window.copied = [];
        window.failureDetails = details;
        Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => {
          if (window.clipboardRefuses) throw new DOMException('Denied', 'NotAllowedError');
          window.copied.push(text);
        } } });
        window.__TAURI__ = { core: { invoke: async (command, args) => {
          window.nativeCalls.push([command, args]);
          return args.action === 'details' ? window.failureDetails : false;
        } } };
      }, route.details);
      await page.addInitScript({ content: windowFrame });
      await page.addInitScript({ content: `(${source})(${JSON.stringify(supportProjection)});` });
      await page.route('http://tauri.localhost/**', async request => {
        const name = new URL(request.request().url()).pathname.slice(1);
        await request.fulfill({ contentType: types[extname(name)], body: await readFile(new URL('shell/' + name, desktop)),
          headers: { 'content-security-policy': config.app.security.csp } });
      });
      await page.goto('http://tauri.localhost/unavailable.html');
      await page.locator('.startup-card').waitFor();
      await page.evaluate(() => document.fonts.ready);
      const places = () => page.evaluate(() => [...document.querySelectorAll('.spot-tile, h1, #failure-line, .failure-actions, [data-support-help], [data-support], #details-toggle, #details-copy')]
        .filter(node => node.checkVisibility())
        .map(node => { const { x, y, width, height } = node.getBoundingClientRect(); return [x, y + scrollY, width, height].join(); }));
      const before = await places();
      const text = page.locator('#details-text');
      const copyDetails = page.getByRole('button', { name: 'Copy', exact: true });
      assert.equal(await text.isVisible(), false);
      assert.equal(await page.evaluate(() => document.documentElement.scrollHeight <= innerHeight), true, `${route.name}: the closed page fits the smallest window`);
      // The details can be copied before they are open. Without the clipboard they open, ready to be copied by hand.
      await page.evaluate(() => { window.clipboardRefuses = true; });
      await copyDetails.click();
      assert.equal(await text.isVisible(), true);
      assert.match(await page.evaluate(() => getSelection().toString()), new RegExp(route.details.failure.code));
      await page.evaluate(() => { window.clipboardRefuses = false; getSelection().removeAllRanges(); });
      await page.getByRole('button', { name: 'Hide details' }).click();
      await copyDetails.click();
      assert.equal(await text.isVisible(), false);
      assert.deepEqual(await places(), before);
      await page.getByRole('button', { name: 'Show details' }).click();
      assert.deepEqual(await places(), before, `${route.name}: nothing moves when the details open`);
      // The words of the button fill it, so it never looks like an empty field.
      assert.ok(await page.locator('#details-toggle').evaluate(button => {
        const range = document.createRange();
        range.selectNodeContents(button.querySelector('span:last-child'));
        const word = range.getBoundingClientRect(), box = button.getBoundingClientRect();
        return Math.abs((box.right - word.right) - (word.left - box.left)) < 8;
      }), route.name);
      // The bar of the window stays when the page is scrolled to its end.
      assert.equal(await page.evaluate(() => {
        scrollTo(0, document.documentElement.scrollHeight);
        const bar = document.querySelector('.setup-header').getBoundingClientRect();
        const end = document.querySelector('.startup-card').getBoundingClientRect().bottom;
        const close = document.elementFromPoint(innerWidth - 40, 36)?.localName;
        scrollTo(0, 0);
        return [bar.top, end <= innerHeight, close].join();
      }), '0,true,desktop-window-controls');
      assert.equal(await page.locator('#details-code').textContent(), `${route.details.failure.code} · 2 Jan, 08:01 · version 1.0.13.0`);
      assert.equal(await page.locator('#details-entries').textContent(), entries.join('\n'));
      assert.equal(await page.locator('#details-status').textContent(), 'Copied');
      const copied = (await page.evaluate(() => window.copied.join('\n\n'))).split('\n');
      assert.deepEqual(copied.filter(line => !line.startsWith('Copied: ')), [`Conversation Analytics: ${route.details.failure.code}`,
        'Since: 2027-01-02 08:01 UTC', 'Version: 1.0.13.0', 'Last entries:', ...entries]);
      await page.getByRole('button', { name: 'Hide details' }).click();
      assert.deepEqual(await places(), before);
      assert.equal(await text.isVisible(), false);
      const pressed = async button => {
        await page.evaluate(() => { window.nativeCalls.length = 0; });
        await button.click();
        return page.evaluate(() => window.nativeCalls);
      };
      if (route.button) {
        assert.deepEqual(await pressed(page.getByRole('button', { name: route.button })), [['desktop_window', { action: route.action }]]);
      }
      if (route.help) for (const [key, label] of supportChannels) {
        assert.deepEqual(await pressed(page.getByRole('link', { name: label })), [['desktop_window', { action: `support_${key}` }]]);
      }
      // The host names what it found later on the same page, without loading it again.
      await page.evaluate(next => { window.failureDetails = next; window.dispatchEvent(new Event('desktop-failure')); }, failurePages[0].details);
      await page.getByRole('heading', { name: failurePages[0].title }).waitFor();
      assert.equal(await page.locator('#failure-action').isVisible(), false);
      assert.deepEqual(errors, []);
      await context.close();
    }
  } finally { await browser.close(); }
});

test('native startup documents expose settled copy and preserve native semantics', async () => {
  const root = new URL('../../desktop/shell/', import.meta.url);
  const files = await Promise.all([
    'index.html', 'unavailable.html', 'shell.css', 'onboarding-theme.css'
  ].map(async name => [name, await readFile(new URL(name, root), 'utf8')])).then(entries => Object.fromEntries(entries));
  const waiting = files['index.html'];
  const unavailable = files['unavailable.html'];
  const css = files['shell.css'];
  const theme = files['onboarding-theme.css'];
  assert.match(waiting, /<h1 id="startup-title">Opening Conversation Analytics<\/h1>/);
  // The line is empty until a step takes longer, and keeps its height.
  assert.match(waiting, /role="status"[^>]*><\/p>/);
  // The page has no words of its own, so none can show before the host has said which failure it is.
  assert.match(unavailable, /role="alert"><h1 id="failure-title"><\/h1><p id="failure-line"><\/p>/);
  assert.match(unavailable, /<section class="startup-card"[^>]* hidden>/);
  for (const html of [waiting, unavailable]) {
    assert.match(html, /class="setup-header"/);
    assert.match(html, /class="brand-mark"/);
    assert.match(html, /class="spot-tile"[^>]*aria-hidden="true"><svg[^>]+width="20"[^>]+height="20"/);
  }
  assert.match(waiting, /class="status-icon"[^>]*aria-hidden="true"><svg[^>]*class="si-pending"/);
  assert.match(css, /--dipsy-intent-surface-dominant-border/);
  assert.match(css, /--dipsy-intent-surface-dominant-elevation/);
  assert.match(css, /font-size:\s*clamp\(1\.375rem,\s*1\.1rem\s*\+\s*\.9vw,\s*1\.75rem\)/);
  assert.match(css, /prefers-reduced-motion/);
  assert.match(waiting, /data-desktop-drag-region/);
  assert.match(waiting, /<desktop-window-controls><\/desktop-window-controls>/);
  assert.match(css, /onboarding-theme\.css/);
  assert.match(css, /prefers-reduced-motion/);
  assert.match(theme, /prefers-color-scheme: dark/);
  assert.match(theme, /inter-latin-opsz-normal\.woff2/);
});

test('native startup first paint uses local assets and fits narrow 2x viewports in both schemes', async () => {
  const root = resolve(fileURLToPath(new URL('../../desktop/shell/', import.meta.url)));
  const seen = [];
  const types = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.woff2': 'font/woff2' };
  const server = createServer(async (request, response) => {
    seen.push(request.url);
    const name = request.url?.slice(1) ?? '';
    if (!['index.html', 'unavailable.html', 'failure.js', 'shell.css', 'start-line.js', 'onboarding-theme.css', 'inter-latin-opsz-normal.woff2'].includes(name)) {
      response.writeHead(404).end(); return;
    }
    response.setHeader('content-type', types[extname(name)]);
    response.end(await readFile(resolve(root, name)));
  });
  await new Promise(done => server.listen(0, '127.0.0.1', done));
  const browser = await chromium.launch();
  try {
    const address = server.address();
    for (const scheme of ['light', 'dark']) {
      const context = await browser.newContext({ colorScheme: scheme, viewport: { width: 320, height: 640 }, deviceScaleFactor: 2 });
      const page = await context.newPage();
      await page.addInitScript(details => {
        customElements.define('desktop-window-controls', class extends HTMLElement {});
        window.__TAURI__ = { core: { invoke: async () => details } };
      }, failurePages[0].details);
      const errors = [];
      page.on('request', request => { if (new URL(request.url()).origin !== `http://127.0.0.1:${address.port}`) errors.push('external request'); });
      await page.goto(`http://127.0.0.1:${address.port}/index.html`, { waitUntil: 'networkidle' });
      await page.evaluate(() => document.fonts.ready);
      const metrics = await page.evaluate(() => ({
        overflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - innerWidth,
        bg: getComputedStyle(document.body).backgroundColor,
        text: getComputedStyle(document.body).color,
        font: document.fonts.check('16px "Inter Variable"'),
        heading: document.querySelector('h1').getBoundingClientRect().height,
        role: document.querySelector('[role="status"]')?.textContent,
        headerHeight: document.querySelector('header').getBoundingClientRect().height,
        tile: document.querySelector('.spot-tile').getBoundingClientRect().width,
        titleSize: parseFloat(getComputedStyle(document.querySelector('h1')).fontSize),
        bodySize: parseFloat(getComputedStyle(document.querySelector('body')).fontSize),
        pendingAnimation: getComputedStyle(document.querySelector('.si-pending')).animationName,
        statusColor: getComputedStyle(document.querySelector('[role="status"]')).color,
        ink: getComputedStyle(document.body).color,
        statusHeight: document.querySelector('.status-line').getBoundingClientRect().height,
        statusTop: document.querySelector('.status-line').getBoundingClientRect().top,
        titleBottom: document.querySelector('h1').getBoundingClientRect().bottom,
      }));
      assert.ok(metrics.overflow <= 1, `${scheme} 320px overflow: ${metrics.overflow}`);
      assert.ok(metrics.font, 'local Inter font must load');
      assert.ok(metrics.bg && metrics.text && metrics.heading > 0);
      assert.equal(metrics.role, '');
      assert.equal(metrics.headerHeight, 72);
      assert.equal(metrics.tile, 40);
      assert.equal(metrics.statusColor, metrics.ink);
      assert.equal(metrics.pendingAnimation, 'status-rotate');
      assert.ok(metrics.statusHeight >= 44);
      assert.ok(metrics.statusTop - metrics.titleBottom >= 15);
      await page.emulateMedia({ reducedMotion: 'reduce' });
      assert.equal(await page.locator('.si-pending').evaluate(node => getComputedStyle(node).animationName), 'none');
      await page.emulateMedia({ reducedMotion: 'no-preference' });
      await page.addStyleTag({ content: 'html { font-size: 32px !important; }' });
      const zoomed = await page.evaluate(() => ({
        title: parseFloat(getComputedStyle(document.querySelector('h1')).fontSize),
        body: parseFloat(getComputedStyle(document.body).fontSize),
        header: parseFloat(getComputedStyle(document.querySelector('.brand-name')).fontSize),
        overflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - innerWidth,
      }));
      assert.ok(zoomed.title >= 44, `title must scale with text size: ${zoomed.title}`);
      assert.equal(zoomed.body, 32);
      assert.equal(zoomed.header, 32);
      assert.ok(zoomed.overflow <= 1, `320px 2x text overflow: ${zoomed.overflow}`);
      assert.deepEqual(errors, []);
      for (const path of ['index.html', 'unavailable.html']) {
        await page.setViewportSize({ width: 320, height: 640 });
        await page.goto(`http://127.0.0.1:${address.port}/${path}`, { waitUntil: 'networkidle' });
        await page.addStyleTag({ content: 'html { font-size: 32px !important; }' });
        const narrow = await page.evaluate(() => ({
          overflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - innerWidth,
          title: parseFloat(getComputedStyle(document.querySelector('h1')).fontSize),
        }));
        assert.ok(narrow.overflow <= 1, `${scheme} ${path} 320px 2x text overflow: ${narrow.overflow}`);
        assert.ok(narrow.title >= 44, `${scheme} ${path} title did not scale: ${narrow.title}`);
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto(`http://127.0.0.1:${address.port}/${path}`, { waitUntil: 'networkidle' });
        const titleLines = await page.locator('h1').evaluate(node => {
          const range = document.createRange(); range.selectNodeContents(node);
          return range.getClientRects().length;
        });
        assert.equal(titleLines, 1, `${scheme} ${path} title must occupy one line at 1440px`);
      }
      await context.close();
    }
    assert.ok(seen.includes('/inter-latin-opsz-normal.woff2'), 'the packaged font asset must be requested');
  } finally {
    await browser.close();
    await new Promise(done => server.close(done));
  }
});

test('the waiting window names a longer step in place and says nothing extra for a short one', async () => {
  const root = new URL('../../desktop/shell/', import.meta.url);
  const config = JSON.parse(await readFile(new URL('../../desktop/src-tauri/tauri.conf.json', import.meta.url), 'utf8'));
  const types = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.woff2': 'font/woff2' };
  // The line is empty until a step takes longer.
  const general = '';
  const screenshots = process.env.OFCA_START_LINE_SCREENSHOTS;
  if (screenshots) await mkdir(screenshots, { recursive: true });
  const browser = await chromium.launch();
  try {
    for (const scheme of ['light', 'dark']) {
      // The window is at least 640 px wide. 390 px shows that the lines have room to spare.
      for (const viewport of [{ width: 390, height: 640 }, { width: 640, height: 480 }, { width: 1180, height: 800 }]) {
        const context = await browser.newContext({ colorScheme: scheme, viewport });
        const page = await context.newPage();
        await page.clock.install({ time: 0 });
        await page.addInitScript(() => customElements.define('desktop-window-controls', class extends HTMLElement {}));
        await page.route('http://tauri.localhost/**', async route => {
          const name = new URL(route.request().url()).pathname.slice(1);
          await route.fulfill({ contentType: types[extname(name)], body: await readFile(new URL(name, root)),
            headers: { 'content-security-policy': config.app.security.csp } });
        });
        const errors = [];
        page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
        page.on('pageerror', error => errors.push(String(error)));
        await page.goto('http://tauri.localhost/index.html', { waitUntil: 'networkidle' });
        await page.evaluate(() => document.fonts.ready);
        const line = page.locator('.status-line [role="status"]');
        // From here the page's time moves only when the test moves it.
        await page.clock.pauseAt(600_000);
        const box = () => page.evaluate(() => {
          const range = document.createRange();
          range.selectNodeContents(document.querySelector('.status-line [role="status"]'));
          const rows = new Set([...range.getClientRects()].map(rect => rect.top)).size;
          return { short: rows <= 1, boxes: ['.startup-card', '.status-line', '.status-icon', 'h1']
            .map(selector => JSON.stringify(document.querySelector(selector).getBoundingClientRect())) };
        });
        // The host's own script (`Host::start_phase_script`), which checks its document for itself.
        const report = (phase, updated = false) => page.evaluate(
          `if(['http://tauri.localhost/index.html','http://tauri.localhost/'].includes(location.href))`
          + `window.dispatchEvent(new CustomEvent('desktop-start-phase',{detail:{phase:'${phase}',updated:${updated}}}))`);
        const said = [];
        const still = await box();
        assert.ok(still.short);
        const shot = async name => {
          said.push(await line.textContent());
          assert.deepEqual(await box(), still, `${name}: one row, and nothing moves when the line changes`);
          if (screenshots) await page.screenshot({ path: join(screenshots, `window-${name}-${scheme}-${viewport.width}.png`) });
        };
        await shot('general');
        // A start without an update: no phase lasts two seconds, and the line never changes.
        for (const phase of ['starting', 'checking', 'validating']) {
          await report(phase);
          await page.clock.runFor(1900);
          assert.equal(await line.textContent(), general, phase);
        }
        await page.clock.runFor(60_000);
        assert.equal(await line.textContent(), general, 'a start without an update names no step after its check');
        // A start with a long check and an update.
        await report('starting');
        await report('checking');
        await page.clock.runFor(1999);
        assert.equal(await line.textContent(), general);
        await page.clock.runFor(1);
        await shot('checking');
        await report('checkpointing', true);
        assert.equal(await line.textContent(), said.at(-1), 'a line stays for its second');
        await page.clock.runFor(1000);
        assert.equal(await line.textContent(), general);
        await page.clock.runFor(1000);
        await shot('checkpointing');
        await report('migrating', true);
        await page.clock.runFor(2000);
        await shot('migrating');
        await report('migrating', true);
        await page.clock.runFor(300_000);
        assert.equal(await line.textContent(), said.at(-1), 'a heartbeat keeps the line');
        await report('validating', true);
        await page.clock.runFor(2000);
        await shot('finishing');
        await report('ready-to-check-listener', true);
        await page.clock.runFor(1000);
        assert.equal(await line.textContent(), general);
        // An unknown name changes nothing.
        await report('authorized', true);
        await page.clock.runFor(5000);
        assert.equal(await line.textContent(), general);
        assert.deepEqual(said, [general, 'Checking your saved data…', 'Saving a copy before the update…',
          'Updating your saved data…', 'Finishing the update…']);
        // The update and its end can arrive in one read, and a document can load after them.
        await report('validating', true);
        await page.clock.runFor(2000);
        assert.equal(await line.textContent(), 'Finishing the update…');
        // The same step ends and begins again within the line's second: the line stays, and stays on.
        await report('starting');
        await page.clock.runFor(1000);
        await report('checking');
        await page.clock.runFor(2000);
        assert.equal(await line.textContent(), 'Checking your saved data…');
        await page.clock.runFor(100);
        await report('starting');
        await page.clock.runFor(200);
        await report('checking');
        // At the end of the line's second, just before the step's second run is two seconds old, and after it.
        for (const ms of [700, 1299, 5000]) {
          await page.clock.runFor(ms);
          assert.equal(await line.textContent(), 'Checking your saved data…', `repeated step after ${ms} ms more`);
        }
        // The system clock has no part in it.
        await report('starting');
        await page.clock.runFor(1000);
        await report('checking');
        await page.evaluate(() => { Date.now = () => 8.64e15; });
        await report('checking');
        await page.clock.runFor(1999);
        assert.equal(await line.textContent(), general);
        await page.clock.runFor(1);
        assert.equal(await line.textContent(), 'Checking your saved data…');
        await report('starting');
        await page.clock.runFor(1000);
        assert.deepEqual(await box(), still, 'nothing moves when the line changes');
        assert.equal(await line.getAttribute('aria-live'), 'polite');
        for (const text of said) assert.doesNotMatch(text, /database|migrat|integrity|validat|retention|engine|report|safe|worry|;|Try again/i);
        assert.deepEqual(errors, []);
        await context.close();
      }
    }
  } finally { await browser.close(); }
});

test('native onboarding primitives render under the shell CSP', async () => {
  const root = new URL('../../desktop/shell/', import.meta.url);
  const config = JSON.parse(await readFile(new URL('../../desktop/src-tauri/tauri.conf.json', import.meta.url), 'utf8'));
  const layout = await readFile(new URL('../../frontend/src/theme/onboarding.css', import.meta.url), 'utf8');
  const icons = [...layout.matchAll(/^\.onboarding-icon\[data-icon="([a-z-]+)"\].*?url\("data:image\/svg\+xml,/gm)]
    .map(([, name]) => name);
  assert.equal(icons.length, 19);
  const icon = name => `<span class="onboarding-icon" data-icon="${name}" aria-hidden="true"></span>`;
  const document = scaled => `<!doctype html><html data-large="${scaled}"><head>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="stylesheet" href="/shell.css"><link rel="stylesheet" href="/fixture.css">
    </head><body><section class="onboarding-surface" data-composition="static">
    <div class="onboarding-surface-head"><span class="onboarding-spot">${icon('passkey')}</span>Device setup</div>
    <h1 class="onboarding-surface-title">Prepare this computer</h1>
    <div class="onboarding-surface-body">Follow the setup instructions.</div>
    <div class="onboarding-status" data-tone="attention">${icon('attention')}<span>The status stays readable when the message wraps onto another line.</span></div>
    <div class="onboarding-status" data-tone="neutral">${icon('info')}<span>Setup is ready.</span></div>
    </section><div aria-hidden="true">${icons.map(icon).join('')}</div>
    <span class="reference-secondary"></span><span class="reference-primary"></span>
    </body></html>`;
  const origin = 'http://native-onboarding.test';
  const types = { '.css': 'text/css', '.woff2': 'font/woff2', '.svg': 'image/svg+xml' };
  const browser = await chromium.launch();
  try {
    for (const colorScheme of ['light', 'dark']) for (const width of [1440, 390, 320]) {
      const page = await browser.newPage({ colorScheme, viewport: { width, height: 900 }, reducedMotion: 'reduce' });
      const loadedIcons = new Set();
      try {
        await page.addInitScript(() => {
          window.imageCspViolations = [];
          document.addEventListener('securitypolicyviolation', event => {
            if (event.effectiveDirective === 'img-src') window.imageCspViolations.push(event.blockedURI);
          });
        });
        await page.route(origin + '/**', async route => {
          const { pathname } = new URL(route.request().url());
          if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: document(width === 320),
            headers: { 'content-security-policy': config.app.security.csp } });
          if (pathname === '/fixture.css') return route.fulfill({ contentType: 'text/css', body: `
            [data-large="true"] { font-size: 200%; }
            .reference-secondary { color: var(--dipsy-color-text-secondary); }
            .reference-primary { color: var(--dipsy-color-text); }
            body > [aria-hidden] { position: absolute; inset-inline-start: 0; }
            body > [aria-hidden] > .onboarding-icon { inline-size: 1px; block-size: 1px; }
          ` });
          const name = pathname.slice(1);
          if (!['shell.css', 'onboarding-theme.css', 'inter-latin-opsz-normal.woff2'].includes(name)
            && !icons.some(iconName => name === `onboarding-icons/${iconName}.svg`)) return route.abort();
          const body = await readFile(new URL(name, root));
          await route.fulfill({ contentType: types[extname(name)], body });
          if (name.endsWith('.svg')) loadedIcons.add(name);
        });
        await page.goto(origin, { waitUntil: 'networkidle' });
        assert.deepEqual(await page.evaluate(() => window.imageCspViolations), []);
        assert.deepEqual([...loadedIcons].sort(), icons.map(name => `onboarding-icons/${name}.svg`).sort());
        const sizes = await page.evaluate(() => {
          const style = selector => getComputedStyle(document.querySelector(selector));
          const status = document.querySelector('.onboarding-status');
          const [mark, text] = status.children;
          const markRect = mark.getBoundingClientRect();
          return {
            head: ['fontSize', 'fontWeight', 'lineHeight', 'letterSpacing', 'textTransform'].map(key => style('.onboarding-surface-head')[key]),
            secondary: style('.reference-secondary').color,
            primary: style('.reference-primary').color,
            copy: getComputedStyle(text).color,
            secondaryInk: ['.onboarding-surface-head', '.onboarding-surface-body', '.onboarding-spot',
              '.onboarding-status .onboarding-icon', '.onboarding-status[data-tone="neutral"]'].map(selector => style(selector).color),
            firstLineDelta: markRect.top + markRect.height / 2 - text.getBoundingClientRect().top
              - parseFloat(getComputedStyle(text).lineHeight) / 2,
            overflow: document.documentElement.scrollWidth - innerWidth,
          };
        });
        const small = width === 320 ? 24 : 12;
        assert.deepEqual(sizes.head, [small + 'px', '600', width === 320 ? '33.6px' : '16.8px',
          width === 320 ? '1.92px' : '0.96px', 'uppercase']);
        assert.deepEqual(sizes.secondaryInk, Array(5).fill(sizes.secondary));
        assert.equal(sizes.copy, sizes.primary);
        assert.ok(Math.abs(sizes.firstLineDelta) < 0.1);
        // The room of the scrollbar is on both sides.
        assert.ok(sizes.overflow <= 0);
      } finally {
        await page.close();
      }
    }
  } finally {
    await browser.close();
  }
});

for (const [selected, system] of [['dark', 'light'], ['light', 'dark'], ['system', 'dark'], ['system', 'light']]) {
  for (const [surface, relative] of [
    ['desktop', '../../app/static/dist/onboarding/index.html'],
    ['browser', '../../app/static/dist/browser-tasks/index.html'],
    ['setup code', '../../app/static/dist/setup-code/index.html'],
    ['admission', '../../app/onboarding/entry.html'],
  ]) {
    test('saved ' + selected + ' setup theme on ' + surface + ' with ' + system + ' system selects the canvas before CSS arrives', async () => {
      const browser = await chromium.launch();
      let release;
      const delayedStyles = new Promise(resolve => { release = resolve; });
      try {
        const context = await browser.newContext({ colorScheme: system });
        const page = await context.newPage();
        await page.addInitScript(theme => localStorage.setItem('mui-mode', theme), selected);
        const document = await readFile(new URL(relative, import.meta.url), 'utf8');
        assert.ok(document.includes('<script data-setup-first-paint>'));
        assert.ok(!document.includes('src="/static/dist/setup-theme-init.js"'));
        await page.route('http://127.0.0.1:17899/**', async route => {
          const path = new URL(route.request().url()).pathname;
          if (path === '/onboarding') return route.fulfill({ contentType: 'text/html', body: document });
          assert.notEqual(path, '/static/dist/setup-theme-init.js', 'no external theme initializer');
          if (path.endsWith('.css')) await delayedStyles;
          return route.fulfill({ contentType: path.endsWith('.css') ? 'text/css' : 'text/javascript', body: '' });
        });
        await page.goto('http://127.0.0.1:17899/onboarding', { waitUntil: 'commit' });
        await page.waitForFunction(theme => document.documentElement.dataset.colorScheme === theme
          || theme === 'system' && document.querySelector('style[data-setup-first-paint]')?.sheet, selected);
        const early = await page.evaluate(() => ({
          scheme: document.querySelector('meta[name="color-scheme"]').content,
          stylesheets: [...document.styleSheets].map(sheet => sheet.ownerNode?.hasAttribute('data-setup-first-paint')),
          background: getComputedStyle(document.documentElement).backgroundColor,
          resolved: getComputedStyle(document.documentElement).colorScheme,
        }));
        const expected = selected === 'system' ? system : selected;
        assert.deepEqual(early.stylesheets, [true], 'only inline critical CSS has arrived');
        assert.match(early.background, /^oklch\(/);
        assert.equal(early.resolved, expected);
        assert.equal(early.scheme, selected === 'system' ? 'light dark' : selected);
      } finally {
        release();
        await browser.close();
      }
    });
  }
}
