import { randomBytes, randomUUID } from 'node:crypto';
import { cp, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test } from '@playwright/test';

import { EXTENSION_DIST, assertBuiltExtension } from '../lib/paths.mjs';
import { launchUnattachedBrowser } from '../lib/unattached-browser.mjs';

const SITE = 'https://onlyfans.com';
const EXTENSION = 'chrome-extension://mldllkjpnnjhdccpofhebhlhigpefcba';
const ACCOUNT = 'synthetic-preload-creator';

let root;
let browser;

test.beforeEach(async () => {
  assertBuiltExtension();
  root = await mkdtemp(path.join(tmpdir(), 'preloaded-page-'));
  await cp(EXTENSION_DIST, path.join(root, 'extension'), { recursive: true });
  // The permission dialog needs a window. This copy has the site access from the start.
  const manifest = JSON.parse(await readFile(path.join(root, 'extension', 'manifest.json'), 'utf8'));
  manifest.host_permissions = [...(manifest.host_permissions ?? []), ...(manifest.optional_host_permissions ?? [])];
  delete manifest.optional_host_permissions;
  await writeFile(path.join(root, 'extension', 'manifest.json'), JSON.stringify(manifest));
});

test.afterEach(async () => {
  await browser?.close();
  browser = undefined;
  await rm(root, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
});

/** Gives full agreement the way a user does, from the setup page. */
async function agree() {
  await browser.open(`${EXTENSION}/options.html`);
  const options = await browser.page(`${EXTENSION}/options.html`);
  await expect.poll(() => options(() => document.querySelector('main')?.dataset.ready)).toBe('true');
  await options(() => document.querySelector('#open-setup').click());
  const setup = await browser.page(`${EXTENSION}/setup.html`);
  const press = async (selector) => {
    await expect.poll(() => setup((id) => {
      const control = document.querySelector(id);
      return Boolean(control && !control.disabled && control.checkVisibility());
    }, selector), selector).toBe(true);
    await setup((id) => document.querySelector(id).click(), selector);
  };
  const shows = (selector, text) => expect.poll(() => setup((id) => document.querySelector(id).textContent, selector)).toBe(text);
  await press('#start-full');
  await setup(async (task) => {
    const { result } = await chrome.runtime.sendMessage({ type: 'ofca.workspace.v1', action: 'snapshot' });
    await chrome.storage.session.set({ browser_task_entry_v1: {
      task: { ...task, journey_id: result.record.journey_id }, draft_scope: result.record.draft_scope } });
  }, { task_id: randomUUID(), operation_id: randomUUID(), purpose: 'browser.access', scope_digest: randomBytes(32).toString('hex'),
    source_revision: 0, admission_generation: randomUUID(), state: 'accepted', expires_at: Date.now() / 1000 + 300 });
  await press('#terms-accepted');
  await shows('#terms-recorded', 'Recorded');
  await press('#risk-acknowledged');
  await shows('#risk-recorded', 'Recorded');
  await press('#enable-full');
  return setup;
}

test('a page Chromium has preloaded confirms the account only with an answer that came after it was shown', async () => {
  const seen = [];
  const order = Object.fromEntries(['click/heard', 'click/asked', 'answer'].map((name) => [name, Promise.withResolvers()]));
  // Like the site, a page asks for the account once, while it loads.
  const document = ({ pathname }) => `<!doctype html><title>Synthetic page</title>
    ${pathname.startsWith('/start/') ? `<script type="speculationrules">{"prerender":[{"source":"list","urls":["/${pathname.slice(7)}"],"eagerness":"immediate"}]}</script>
      <a href="/${pathname.slice(7)}">Open</a>
      <script>fetch('/order/click/${pathname.slice(7)}').then(() => document.querySelector('a').click());</script>` : ''}
    <script>
      const tell = (what) => fetch('/' + what + '?' + location.pathname + (document.prerendering ? ' hidden' : ''));
      document.addEventListener('prerenderingchange', () => tell('shown'));
      fetch('/api2/v2/users/me?' + location.pathname).then((answer) => answer.json()).then(() => tell('answered'));
    </script>`;
  browser = await launchUnattachedBrowser(path.join(root, 'profile'), path.join(root, 'extension'), SITE, async (url) => {
    const request = decodeURI(url.pathname + url.search);
    seen.push(request);
    if (url.pathname === '/api2/v2/users/me') {
      if (request.endsWith('?/asked')) await order.answer.promise;
      return { body: JSON.stringify({ id: ACCOUNT }) };
    }
    if (['/answered', '/shown'].includes(url.pathname)) return { body: '{}' };
    if (url.pathname.startsWith('/order/')) {
      await order[url.pathname.slice('/order/'.length)].promise;
      return { body: '{}' };
    }
    return { type: 'text/html', body: document(url) };
  });
  const setup = await agree();
  const account = () => setup(async () => (await chrome.runtime.sendMessage({ type: 'ofca.ui.snapshot' })).result.status.observer?.account);
  const named = (pathname) => setup(async (url) => {
    const [tab] = await chrome.tabs.query({ url });
    const { provisioning_authenticated_profile_v1: state } = await chrome.storage.session.get('provisioning_authenticated_profile_v1');
    return state?.contexts.find((context) => context.tab_id === tab?.id)?.observed_platform_id;
  }, SITE + pathname);
  await expect.poll(account).toBe('known');

  await browser.open(`${SITE}/start/heard`);
  await expect.poll(() => seen).toContain('/answered?/heard hidden');
  order['click/heard'].resolve();
  await expect.poll(() => seen).toContain('/shown?/heard');
  await expect.poll(() => named('/heard')).toBe(null);
  expect(await account()).toBe('known');

  await browser.open(`${SITE}/start/asked`);
  await expect.poll(() => seen).toContain('/api2/v2/users/me?/asked');
  order['click/asked'].resolve();
  await expect.poll(() => seen).toContain('/shown?/asked');
  expect(await named('/asked')).toBe(undefined);
  order.answer.resolve();
  await expect.poll(() => named('/asked')).toBe(ACCOUNT);
  expect(await account()).toBe('known');
});
